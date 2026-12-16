"""Exercise real application methods without a live model, QQ or database."""

import asyncio
import time
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

import httpx
from nonebot.adapters.onebot.v11 import Message, MessageSegment
from nonebot.adapters.onebot.v11.exception import ActionFailed
from openai import APIStatusError

from xiaomiao_bot.adapters.onebot import MessageParser
from xiaomiao_bot.application import scheduled_task_service as scheduler
from xiaomiao_bot.application.ai_service import AIService
from xiaomiao_bot.application.chat_service import ChatService
from xiaomiao_bot.application.delivery import MissingReceipt, deliver_reply, is_bot_ready
from xiaomiao_bot.domain.models import GeneratedReply, SummaryState
from xiaomiao_bot.infrastructure.runtime_config_store import RuntimeConfigStore
from xiaomiao_bot.infrastructure.session_store import SessionStore


def api_error(message, status=400):
    response = httpx.Response(status, request=httpx.Request("POST", "http://local.test"))
    return APIStatusError(message, response=response, body=None)


def make_ai():
    store = Mock(spec=SessionStore)
    store.get_scope = SessionStore.get_scope
    store.chat_settings.return_value = False, True, 100
    store.append_user_message.side_effect = lambda event, *args, **kwargs: event.message_id
    store.get_chat_context.return_value = ([], "memory")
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
    async def test_partial_reply(self):
        messages = [
            Message(MessageSegment.text("part") + MessageSegment.at(12345)),
            Message("two"),
            Message("three"),
        ]
        for error, status in [
            (ActionFailed(retcode=16), "failed"),
            (ActionFailed(retcode=1504), "unknown"),
            (TimeoutError(), "unknown"),
            (asyncio.CancelledError(), "unknown"),
        ]:
            store = Mock()
            confirmed = Mock()
            send = AsyncMock(side_effect=[{"message_id": 100}, error])
            with self.assertRaises(type(error)):
                await deliver_reply(
                    store, None, messages, "model", send, on_first_confirmed=confirmed
                )
            self.assertEqual(send.await_count, 2)
            confirmed.assert_called_once()
            store.append_assistant_message.assert_called_once()
            call = store.append_assistant_message.call_args
            self.assertEqual(call.args[1], "part[@12345]")
            self.assertEqual(call.kwargs["platform_message_id"], "100")
            self.assertEqual(
                store.fail_delivery.call_args.args[:3], (call.kwargs["delivery"][0], 2, status)
            )

    async def test_invalid_receipts(self):
        for receipt in (None, {}, {"message_id": 0}, {"message_id": True}, {"message_id": "bad"}):
            store = Mock()
            with self.assertRaises(MissingReceipt):
                await deliver_reply(
                    store, None, [Message("hi")], "model", AsyncMock(return_value=receipt)
                )
            store.append_assistant_message.assert_not_called()
            self.assertEqual(store.fail_delivery.call_args.args[2], "unknown")

    async def test_image_stores_description_only(self):
        store = Mock()
        image = Message(MessageSegment.image("base64://dummy"))
        await deliver_reply(
            store,
            None,
            [image],
            "image",
            AsyncMock(return_value={"message_id": 1}),
            image_description="[图片:AI生成]",
        )
        self.assertEqual(store.append_assistant_message.call_args.args[1], "[图片:AI生成]")

    async def test_reuse_adapter_quote(self):
        bot = Obj(get_msg=AsyncMock(), self_id=1)
        event = Obj(
            message=Message("question"),
            reply=Obj(message_id=55, raw_message="answer", sender={"nickname": "u"}),
        )
        parsed = await MessageParser().parse_message(bot, event)
        self.assertIn("answer", parsed)
        bot.get_msg.assert_not_awaited()

    async def test_group_debounce_and_confirmed_history(self):
        ai = make_ai()
        store = ai.session_store
        calls = []

        async def complete(*args, **kwargs):
            calls.append(kwargs["message_row_id"])
            return Obj(choices=[Obj(message=Obj(content="收到", tool_calls=[]))])

        ai._create_completion_with_audit = complete
        commands = Mock()
        commands.parse_command.return_value = (None, None)
        service = ChatService(ai.parser, store, commands, ai)
        bot = Obj(
            self_id="99", send=AsyncMock(side_effect=[{"message_id": 101}, {"message_id": 102}])
        )
        events = [
            Obj(
                user_id=user,
                group_id=123,
                message_id=i,
                is_tome=lambda: True,
                message=Message(f"hi {i}"),
                reply=None,
            )
            for i, user in [(1, 11), (2, 22), (3, 11)]
        ]
        await asyncio.gather(*(service.handle_event(bot, e) for e in events))
        self.assertEqual(store.append_user_message.call_count, 3)
        self.assertCountEqual(calls, [2, 3])
        self.assertEqual(bot.send.await_count, 2)
        self.assertEqual(store.append_assistant_message.call_count, 2)
        self.assertFalse(service._session_latest_tokens)

    async def test_deleted_trigger_does_not_reach_model(self):
        ai = make_ai()
        ai.session_store.get_chat_context.return_value = None
        ai._create_completion_with_audit = AsyncMock()
        event = Obj(user_id=1, message_id=15, message=[])
        self.assertIsNone(await ai.process_message(event, "prompt", "user", True))
        ai._create_completion_with_audit.assert_not_awaited()

    async def test_generation_alone_does_not_write_history(self):
        ai = make_ai()
        ai._create_completion_with_audit = AsyncMock(
            return_value=Obj(choices=[Obj(message=Obj(content="ok"))])
        )
        event = Obj(user_id=1, message_id=15, message=[])
        reply = await ai.process_message(event, "prompt", "user", True)
        self.assertEqual(reply, GeneratedReply("ok", "mock"))
        ai.session_store.append_assistant_message.assert_not_called()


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

    async def test_summary_oldest_first_and_background_coalescing(self):
        ai = make_ai()
        store = ai.session_store
        ai.runtime_config_store.get_runtime_snapshot.return_value = dict(
            enable_summary_memory=True,
            summary_only_group=True,
            summary_trigger_rounds=200,
            summary_keep_recent_messages=16,
            summary_min_new_messages=12,
            max_history=200,
            summary_cooldown_seconds=90,
        )
        event = Obj(group_id=1)
        store.get_summary_state.return_value = SummaryState(last_summary_message_id=20)
        store.get_summary.return_value = "old memory"
        rows = [dict(id=i, role="user", content=f"msg{i}.") for i in range(21, 452)]
        store.summary_batch.side_effect = lambda ev, after, threshold, limit: [
            r for r in rows if r["id"] > after
        ][:limit]
        ai._create_summary_with_fallback = AsyncMock(return_value="merged")
        await ai.maybe_summarize_memory(event)
        await ai.maybe_summarize_memory(event)
        await asyncio.gather(*ai._summary_tasks.values())
        ai._create_summary_with_fallback.assert_awaited_once()
        prompt = ai._create_summary_with_fallback.await_args.args[1][1]["content"]
        self.assertIn("old memory", prompt)
        self.assertIn("msg21.", prompt)
        self.assertNotIn("msg405.", prompt)
        self.assertEqual(store.save_summary.call_args.kwargs["source"], rows[:384])

    async def test_summary_outage(self):
        ai = make_ai()
        ai._create_completion_with_audit = AsyncMock(side_effect=api_error("down"))
        self.assertFalse(
            await ai._create_summary_with_fallback(None, [], message_row_id=1, request_excerpt="")
        )
        self.assertEqual(ai._create_completion_with_audit.await_count, 2)
        ai.session_store.save_summary.assert_not_called()

    def test_local_config_write_invalidates_cache(self):
        store = RuntimeConfigStore()
        store._read_runtime_row = Mock(side_effect=[{"enable_tools": 1}, {"enable_tools": 0}])
        store._write_runtime_row = Mock()
        self.assertTrue(store.get_bool("enable_tools", False))
        self.assertTrue(store.get_bool("enable_tools", False))
        store.set("enable_tools", False)
        self.assertFalse(store.get_bool("enable_tools", True))
        self.assertEqual(store._read_runtime_row.call_count, 2)


class SchedulerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.service = scheduler.ScheduledTaskService.__new__(scheduler.ScheduledTaskService)
        self.service.timezone = ZoneInfo("Asia/Shanghai")
        self.service.scheduler = Mock()
        self.service.scheduler.get_job.return_value = None

    @patch.object(scheduler, "database")
    async def test_target_failure_does_not_skip_next_target(self, db):
        db.fetch_one.return_value = dict(
            status="active", target_ids_json=[1, 2, 3, 3], schedule_type="once"
        )
        self.service._wait_for_bot = AsyncMock()
        self.service._send_target = AsyncMock(side_effect=[None, ActionFailed(retcode=16), None])
        await self.service._dispatch_task(1, ignore_status=False)
        self.assertEqual([c.args[2] for c in self.service._send_target.await_args_list], [1, 2, 3])
        result = db.execute.call_args.args[1]
        self.assertEqual(result[2], "failed")
        self.assertIn("2:", result[3])
        self.assertEqual(result[4], "paused")

    @patch.object(scheduler, "database")
    def test_expired_job_is_not_replayed(self, db):
        past = datetime.now(self.service.timezone) - timedelta(hours=1)
        row = dict(
            id=1,
            name="expired",
            schedule_type="once",
            run_at=past,
            target_type="group",
            target_ids=[1],
            message_content="msg",
        )
        with self.assertRaisesRegex(ValueError, "时间必须晚于"):
            self.service._validate_payload(row)
        self.service._schedule_row(row)
        self.service.scheduler.add_job.assert_not_called()
        self.assertIn("missed", db.execute.call_args.args[0])

    async def test_bot_recovery_before_sending(self):
        bot = Obj(get_status=AsyncMock(return_value=dict(online=True, good=True)))
        with (
            patch.object(scheduler, "get_bot", side_effect=[ValueError(), bot]),
            patch.object(asyncio, "sleep", new=AsyncMock()),
        ):
            self.assertIs(
                await self.service._wait_for_bot(asyncio.get_running_loop().time() + 1), bot
            )
        bot.get_status.return_value = dict(online=False, good=True)
        self.assertFalse(await is_bot_ready(bot))
