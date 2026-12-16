"""Exercise real application methods without a live model, QQ or database."""

import time
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock

import httpx
from nonebot.adapters.onebot.v11 import Message
from openai import APIStatusError

from xiaomiao_bot.adapters.onebot import MessageParser
from xiaomiao_bot.application.ai_service import AIService
from xiaomiao_bot.infrastructure.runtime_config_store import RuntimeConfigStore
from xiaomiao_bot.infrastructure.session_store import SessionStore


def api_error(message, status=400):
    response = httpx.Response(status, request=httpx.Request("POST", "http://local.test"))
    return APIStatusError(message, response=response, body=None)


def make_ai():
    store = Mock(spec=SessionStore)
    store.get_scope = SessionStore.get_scope
    store.append_user_message.side_effect = lambda event, *args, **kwargs: event.message_id
    runtime = Mock()
    runtime.get_runtime_snapshot.return_value = {
        "enable_thinking": True,
        "enable_summary_memory": False,
    }
    runtime.get_bool.return_value = False
    runtime.get_text_model.return_value = "mock"
    runtime.get_text_model_fallback.return_value = ["second"]
    cache = Mock()
    cache.should_cache_session.return_value = False
    return AIService(store, runtime, MessageParser(), Mock(), image_cache_store=cache)


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_reuse_adapter_quote(self):
        bot = Obj(get_msg=AsyncMock(), self_id=1)
        event = Obj(
            message=Message("question"),
            reply=Obj(message_id=55, raw_message="answer", sender={"nickname": "u"}),
        )
        parsed = await MessageParser().parse_message(bot, event)
        self.assertIn("answer", parsed)
        bot.get_msg.assert_not_awaited()


class ModelTests(unittest.IsolatedAsyncioTestCase):
    async def test_reasoning_fallback_is_bounded(self):
        for limit in (0, 1, 3):
            ai = make_ai()
            create = AsyncMock(side_effect=api_error("rejected reasoning"))
            ai._get_openai_client = lambda: Obj(chat=Obj(completions=Obj(create=create)))
            with self.assertRaises(APIStatusError):
                await ai._create_completion([], model="m", allow_tools=False, max_retries=limit)
            self.assertEqual(
                ["extra_body" in c.kwargs for c in create.await_args_list],
                [True] if not limit else [True, False],
            )

    async def test_tool_switch_and_cooldown_are_independent(self):
        ai = make_ai()
        ai._tools_disabled_until["old"] = time.monotonic() - 10
        self.assertFalse(ai._tools_available("old"))
        ai.runtime_config_store.get_bool.return_value = True
        ai._tools_disabled_until["old"] = time.monotonic() + 10
        self.assertFalse(ai._tools_available("old"))
        self.assertTrue(ai._tools_available("other"))

    async def test_invalid_image_path_falls_back_once(self):
        ai = make_ai()
        images = Obj(generate=AsyncMock(side_effect=api_error("invalid_path")))
        responses = Obj(create=AsyncMock(return_value="image"))
        ai._get_openai_client = lambda: Obj(images=images, responses=responses)
        self.assertEqual(await ai._create_image_generation(prompt="moon", model="paint"), "image")
        images.generate.assert_awaited_once()
        responses.create.assert_awaited_once()

    def test_local_config_write_invalidates_cache(self):
        store = RuntimeConfigStore()
        store._read_runtime_row = Mock(side_effect=[{"enable_tools": 1}, {"enable_tools": 0}])
        store._write_runtime_row = Mock()
        self.assertTrue(store.get_bool("enable_tools", False))
        self.assertTrue(store.get_bool("enable_tools", False))
        store.set("enable_tools", False)
        self.assertFalse(store.get_bool("enable_tools", True))
        self.assertEqual(store._read_runtime_row.call_count, 2)
