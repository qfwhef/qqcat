"""Exercise real application methods without a live model, QQ or database."""

import asyncio
import json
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

from xiaomiao_bot.adapters.onebot import MessageParser, build_text_messages
from xiaomiao_bot.application import scheduled_task_service as scheduler
from xiaomiao_bot.application.ai_service import AIService
from xiaomiao_bot.application.chat_service import ChatService
from xiaomiao_bot.application.command_service import CommandService
from xiaomiao_bot.application.delivery import (
    MissingReceipt,
    clear_bot_sender_cache,
    deliver_reply,
    is_bot_ready,
    resolve_bot_display_name,
    resolve_bot_sender,
)
from xiaomiao_bot.domain.models import GeneratedReply, SummaryState
from xiaomiao_bot.infrastructure.runtime_config_store import RuntimeConfigStore
from xiaomiao_bot.infrastructure.session_store import SessionStore, normalize_display_name
from xiaomiao_bot.tools.registry import ToolRegistry


def api_error(message, status=400):
    response = httpx.Response(status, request=httpx.Request("POST", "http://local.test"))
    return APIStatusError(message, response=response, body=None)


def make_ai():
    clear_bot_sender_cache()
    store = Mock(spec=SessionStore)
    store.get_scope = SessionStore.get_scope
    store.chat_settings.return_value = False, True, 100
    store.append_user_message.side_effect = lambda event, *args, **kwargs: event.message_id
    store.get_chat_context.return_value = ([], "memory")
    store.get_latest_sender_display_name.return_value = None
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


class PokeAndQuoteTests(unittest.IsolatedAsyncioTestCase):
    def _make_registry(self) -> ToolRegistry:
        registry = ToolRegistry.__new__(ToolRegistry)
        registry._builtin_tools = {}
        registry._poke_cooldowns = {}
        registry.poke_cooldown_seconds = 10.0
        registry._poke_back_history = {}
        registry._poke_back_cooldown_until = {}
        registry.poke_back_window_seconds = 120.0
        registry.poke_back_max_per_window = 3
        registry.poke_back_loop_cooldown_seconds = 180.0
        registry._poke_tracking_max_keys = 512
        registry._poke_echo_waiters = {}
        registry.poke_echo_timeout_seconds = 0.0
        registry._register_builtin_tools()
        registry._get_runtime_tools = lambda: dict(registry._builtin_tools)
        return registry

    async def test_poke_tool_group_private_guards_and_fallback(self):
        registry = self._make_registry()
        bot = Obj(
            self_id="999888",
            call_api=AsyncMock(side_effect=[ActionFailed(retcode=1404), None, None]),
        )
        group_event = Obj(group_id=666, user_id=123456, self_id="999888")
        res = await registry.execute("poke_user", '{"user_id": "222333"}', group_event, bot=bot)
        self.assertTrue(res["ok"])
        self.assertEqual(bot.call_api.await_args_list[0].args, ("send_poke",))
        self.assertEqual(bot.call_api.await_args_list[1].args, ("group_poke",))
        self.assertEqual(
            bot.call_api.await_args_list[1].kwargs,
            {"user_id": 222333, "group_id": 666},
        )

        # Cooldown blocks immediate repeat poke to same target.
        again = await registry.execute("poke_user", '{"user_id": "222333"}', group_event, bot=bot)
        self.assertFalse(again["ok"])
        self.assertIn("刚刚拍过", again["error"])

        # Official QQ bot and self are refused.
        official = await registry.execute(
            "poke_user", '{"user_id": "2854196310"}', group_event, bot=bot
        )
        self.assertFalse(official["ok"])
        self_poke = await registry.execute(
            "poke_user", '{"user_id": "999888"}', group_event, bot=bot
        )
        self.assertFalse(self_poke["ok"])

        # Private chat always pokes the peer regardless of requested user_id.
        priv_event = Obj(user_id=555666, self_id="999888")
        priv_res = await registry.execute("poke_user", '{"user_id": "777888"}', priv_event, bot=bot)
        self.assertTrue(priv_res["ok"])
        self.assertEqual(bot.call_api.await_args_list[2].args, ("send_poke",))
        self.assertEqual(bot.call_api.await_args_list[2].kwargs, {"user_id": 555666})

    async def test_poke_slash_command_targets_and_toggle(self):
        ai = make_ai()
        ai.tools = self._make_registry()
        service = ChatService(ai.parser, ai.session_store, CommandService(ai.session_store, 100), ai)
        bot = Obj(
            self_id="999888",
            call_api=AsyncMock(return_value=None),
            get_group_member_info=AsyncMock(return_value={"card": "Alice"}),
        )

        # /poke @member in group
        at_event = Obj(
            group_id=100,
            user_id=111111,
            message_id=10,
            self_id="999888",
            is_tome=lambda: False,
            reply=None,
            message=Message(MessageSegment.text("/poke ") + MessageSegment.at(222222)),
            sender=Obj(card="Caller", nickname="Caller"),
        )
        result = await service.handle_event(bot, at_event)
        self.assertFalse(result.should_finish)
        bot.call_api.assert_awaited_once_with("send_poke", user_id=222222, group_id=100)

        # Reply to another member + /poke
        bot.call_api.reset_mock()
        reply_event = Obj(
            group_id=100,
            user_id=111111,
            message_id=11,
            self_id="999888",
            is_tome=lambda: False,
            reply=Obj(message_id=9, raw_message="hi", sender={"user_id": 333333, "nickname": "Bob"}),
            message=Message("/poke"),
            sender=Obj(card="Caller", nickname="Caller"),
        )
        result = await service.handle_event(bot, reply_event)
        self.assertFalse(result.should_finish)
        bot.call_api.assert_awaited_once_with("send_poke", user_id=333333, group_id=100)

        # Disabled in tool registry blocks /poke cleanly
        ai.tools._get_runtime_tools = dict
        disabled = await service.handle_event(bot, reply_event)
        self.assertTrue(disabled.should_finish)
        self.assertIn("已", disabled.finish_text)

    async def test_quote_directive_group_default_specific_and_private(self):
        ai = make_ai()
        ai.session_store.get_recent_quotable_messages.return_value = [
            {
                "id": 1,
                "platform_message_id": "1001",
                "role": "user",
                "sender_user_id": 11,
                "sender_card": "Alice",
                "content_text": "[2026-12-17 09:00:00][Alice|11]: 晚上吃什么",
            },
            {
                "id": 2,
                "platform_message_id": "1002",
                "role": "user",
                "sender_user_id": 22,
                "sender_card": "Bob",
                "content_text": "[2026-12-17 09:01:00][Bob|22]: 明天几点开会",
            },
        ]
        group_event = Obj(user_id=22, group_id=123, message_id=1002, message=[])

        # Group default: no directive -> quotes current trigger message 1002
        ai._create_completion_with_audit = AsyncMock(
            return_value=Obj(choices=[Obj(message=Obj(content="十点开会喵", tool_calls=[]))])
        )
        reply = await ai.process_message(group_event, "明天几点开会", "Bob", True)
        self.assertEqual(reply, GeneratedReply("十点开会喵", "mock", reply_to_message_id="1002"))

        # Group explicit quote of earlier message #1 -> quotes 1001 and strips tag
        ai._create_completion_with_audit = AsyncMock(
            return_value=Obj(choices=[Obj(message=Obj(content="[quote:1] 吃火锅吧喵", tool_calls=[]))])
        )
        reply = await ai.process_message(group_event, "明天几点开会", "Bob", True)
        self.assertEqual(reply, GeneratedReply("吃火锅吧喵", "mock", reply_to_message_id="1001"))

        # Group explicit opt-out [quote:none]
        ai._create_completion_with_audit = AsyncMock(
            return_value=Obj(choices=[Obj(message=Obj(content="[quote:none] 大家早安", tool_calls=[]))])
        )
        reply = await ai.process_message(group_event, "明天几点开会", "Bob", True)
        self.assertEqual(reply, GeneratedReply("大家早安", "mock", reply_to_message_id=None))

        # Invalid/hallucinated ref is stripped and falls back to default
        ai._create_completion_with_audit = AsyncMock(
            return_value=Obj(choices=[Obj(message=Obj(content="[quote:999] 随便聊聊", tool_calls=[]))])
        )
        reply = await ai.process_message(group_event, "明天几点开会", "Bob", True)
        self.assertEqual(reply, GeneratedReply("随便聊聊", "mock", reply_to_message_id="1002"))

        # Private chat: default None, explicit [quote:1] quotes 1001
        priv_event = Obj(user_id=22, message_id=1002, message=[])
        ai._create_completion_with_audit = AsyncMock(
            return_value=Obj(choices=[Obj(message=Obj(content="直接回复", tool_calls=[]))])
        )
        reply = await ai.process_message(priv_event, "你好", "Bob", True)
        self.assertEqual(reply, GeneratedReply("直接回复", "mock", reply_to_message_id=None))

        ai._create_completion_with_audit = AsyncMock(
            return_value=Obj(choices=[Obj(message=Obj(content="[quote:1] 你刚问的火锅", tool_calls=[]))])
        )
        reply = await ai.process_message(priv_event, "你好", "Bob", True)
        self.assertEqual(reply, GeneratedReply("你刚问的火锅", "mock", reply_to_message_id="1001"))

    async def test_reply_delivery_first_chunk_only_and_1404_degradation(self):
        chunks = build_text_messages("abcd", max_chars=2, parse_at=False, reply_to_message_id="1001")
        self.assertEqual(len(chunks), 2)
        self.assertEqual(chunks[0][0].type, "reply")
        self.assertEqual(chunks[0][0].data["id"], "1001")
        self.assertTrue(all(seg.type != "reply" for seg in chunks[1]))

        # Confirmed quoted reply: history text excludes [reply], reply_to_message_id passed on chunk 1 only
        store = Mock()
        send = AsyncMock(side_effect=[{"message_id": 2001}, {"message_id": 2002}])
        await deliver_reply(store, None, chunks, "mock", send)
        first_call = store.append_assistant_message.call_args_list[0]
        second_call = store.append_assistant_message.call_args_list[1]
        self.assertEqual(first_call.args[1], "ab")
        self.assertEqual(first_call.kwargs["reply_to_message_id"], "1001")
        self.assertEqual(second_call.args[1], "cd")
        self.assertNotIn("reply_to_message_id", second_call.kwargs)

        # 1404 (reply target missing in gateway cache) degrades once without reply segment
        store2 = Mock()
        send2 = AsyncMock(side_effect=[ActionFailed(retcode=1404), {"message_id": 2003}])
        await deliver_reply(store2, None, [chunks[0]], "mock", send2)
        self.assertEqual(send2.await_count, 2)
        self.assertTrue(all(seg.type != "reply" for seg in send2.await_args_list[1].args[0]))
        self.assertNotIn("reply_to_message_id", store2.append_assistant_message.call_args.kwargs)

    async def test_scheduled_task_excludes_poke_and_self_poke_notice_ignored(self):
        ai = make_ai()
        ai.tools = self._make_registry()
        task_event = Obj(group_id=100, user_id=0, message_id="task-abc")
        allowed = ai._select_allowed_tool_names(task_event, "早安", is_at_me=False, is_poke=False)
        self.assertNotIn("poke_user", allowed)

        chat_event = Obj(group_id=100, user_id=123, message_id=99)
        allowed_chat = ai._select_allowed_tool_names(chat_event, "拍我一下", is_at_me=True, is_poke=False)
        self.assertIn("poke_user", allowed_chat)

        poke_event = Obj(group_id=100, user_id=123, message_id="poke-1")
        allowed_poke = ai._select_allowed_tool_names(poke_event, "“Alice”拍了拍“小喵”", is_at_me=False, is_poke=True)
        self.assertIn("poke_user", allowed_poke)

        service = ChatService(ai.parser, ai.session_store, Mock(), ai)
        bot = Obj(self_id="999888")
        self_poke_notice = Obj(
            notice_type="notify",
            sub_type="poke",
            user_id=999888,
            target_id=999888,
            group_id=100,
        )
        self.assertFalse(service.should_queue_poke_event(bot, self_poke_notice))

    async def test_ai_driven_poke_back_anti_loop_and_chat_tool_call(self):
        ai = make_ai()
        ai.tools = self._make_registry()
        ai.runtime_config_store.get_bool.return_value = True
        service = ChatService(ai.parser, ai.session_store, Mock(), ai)
        bot = Obj(
            self_id="999888",
            call_api=AsyncMock(return_value=None),
            send=AsyncMock(return_value={"message_id": 3001}),
            get_group_member_info=AsyncMock(return_value={"card": "Alice"}),
        )
        poke_notice = Obj(
            notice_type="notify",
            sub_type="poke",
            user_id=123456,
            target_id=999888,
            group_id=666,
            raw_info=[],
        )

        # 1. AI chooses NOT to call poke_user: no hardcoded auto poke-back happens.
        ai._create_completion_with_audit = AsyncMock(
            return_value=Obj(choices=[Obj(message=Obj(content="干嘛拍我喵？", tool_calls=[]))])
        )
        await service.handle_poke_event(bot, poke_notice)
        bot.call_api.assert_not_awaited()
        bot.send.assert_awaited_once()
        sent_msg = bot.send.await_args.kwargs["message"]
        self.assertTrue(all(seg.type != "reply" for seg in sent_msg))
        self.assertEqual(str(sent_msg), "干嘛拍我喵？")

        # 2. AI decides to call poke_user (omitting user_id defaults to actor): pokes back & replies.
        poke_back_call = Obj(
            id="call_poke_back_1",
            type="function",
            function=Obj(name="poke_user", arguments="{}"),
        )
        ai._create_completion_with_audit = AsyncMock(
            side_effect=[
                Obj(choices=[Obj(message=Obj(content="", tool_calls=[poke_back_call]))]),
                Obj(choices=[Obj(message=Obj(content="哼，拍回去啦喵", tool_calls=[]))]),
            ]
        )
        await service.handle_poke_event(bot, poke_notice)
        bot.call_api.assert_awaited_once_with("send_poke", user_id=123456, group_id=666)
        self.assertEqual(bot.send.await_count, 2)
        self.assertEqual(str(bot.send.await_args.kwargs["message"]), "哼，拍回去啦喵")

        # 3. Immediate second poke_user call hits 10s cooldown: tool returns error, AI still replies in text.
        ai._create_completion_with_audit = AsyncMock(
            side_effect=[
                Obj(choices=[Obj(message=Obj(content="", tool_calls=[poke_back_call]))]),
                Obj(choices=[Obj(message=Obj(content="刚拍过你啦，先不拍了喵", tool_calls=[]))]),
            ]
        )
        await service.handle_poke_event(bot, poke_notice)
        self.assertEqual(bot.call_api.await_count, 1)
        self.assertEqual(bot.send.await_count, 3)

        # 4. Anti-loop guard blocks further poke-backs on poke-* events after max_per_window hits.
        ai.tools._poke_cooldowns.clear()
        ai.tools.poke_cooldown_seconds = 0.0
        ai.tools.poke_back_max_per_window = 2
        ai._create_completion_with_audit = AsyncMock(
            side_effect=[
                Obj(choices=[Obj(message=Obj(content="", tool_calls=[poke_back_call]))]),
                Obj(choices=[Obj(message=Obj(content="再拍一下喵", tool_calls=[]))]),
                Obj(choices=[Obj(message=Obj(content="", tool_calls=[poke_back_call]))]),
                Obj(choices=[Obj(message=Obj(content="不跟你互拍啦喵", tool_calls=[]))]),
            ]
        )
        await service.handle_poke_event(bot, poke_notice)
        self.assertEqual(bot.call_api.await_count, 2)
        await service.handle_poke_event(bot, poke_notice)
        self.assertEqual(bot.call_api.await_count, 2)
        self.assertEqual(bot.send.await_count, 5)

        # 5. Normal chat turn can still call poke_user via native tool calling (not blocked by poke-back loop).
        tool_call = Obj(
            id="call_poke_chat",
            type="function",
            function=Obj(name="poke_user", arguments='{"user_id": "777888"}'),
        )
        ai._create_completion_with_audit = AsyncMock(
            side_effect=[
                Obj(choices=[Obj(message=Obj(content="", tool_calls=[tool_call]))]),
                Obj(choices=[Obj(message=Obj(content="拍完啦喵", tool_calls=[]))]),
            ]
        )
        chat_event = Obj(group_id=666, user_id=123456, message_id=4001, message=[])
        reply = await ai.process_message(chat_event, "@小喵 拍一下777888", "Alice", True, bot=bot)
        self.assertEqual(reply, GeneratedReply("拍完啦喵", "mock", reply_to_message_id="4001"))
        self.assertEqual(
            bot.call_api.await_args_list[-1].kwargs,
            {"user_id": 777888, "group_id": 666},
        )

    async def test_poke_back_echo_joins_tool_context_and_history_as_assistant(self):
        ai = make_ai()
        ai.tools = self._make_registry()
        ai.tools.poke_echo_timeout_seconds = 0.5
        ai.runtime_config_store.get_bool.return_value = True
        service = ChatService(ai.parser, ai.session_store, Mock(), ai)
        echo_tasks: list[asyncio.Task[object]] = []

        async def fake_call_api(action: str, **kwargs):
            self.assertEqual(action, "send_poke")
            echo_notice = Obj(
                notice_type="notify",
                sub_type="poke",
                user_id=999888,
                target_id=kwargs["user_id"],
                group_id=kwargs.get("group_id"),
                raw_info=[
                    {"type": "qq", "uid": "999888"},
                    {"type": "nor", "txt": "捏了捏"},
                    {"type": "qq", "uid": str(kwargs["user_id"])},
                    {"type": "nor", "txt": "的小肚子"},
                ],
            )
            echo_tasks.append(asyncio.create_task(service.handle_poke_event(bot, echo_notice)))
            return None

        bot = Obj(
            self_id="999888",
            call_api=AsyncMock(side_effect=fake_call_api),
            send=AsyncMock(return_value={"message_id": 3101}),
            get_group_member_info=AsyncMock(
                side_effect=lambda group_id, user_id, no_cache=False: (
                    {"card": "啾比啾比"} if user_id == 999888 else {"card": "Alice"}
                )
            ),
        )
        poke_back_call = Obj(
            id="call_echo_1",
            type="function",
            function=Obj(name="poke_user", arguments="{}"),
        )
        captured_round_messages: list[list[dict[str, object]]] = []

        async def fake_completion(event, messages, **kwargs):
            captured_round_messages.append([dict(m) for m in messages])
            if kwargs.get("stage") == "chat":
                return Obj(choices=[Obj(message=Obj(content="", tool_calls=[poke_back_call]))])
            # Let the concurrent echo handler finish persisting before the instant mock reply is delivered.
            await asyncio.gather(*echo_tasks)
            return Obj(choices=[Obj(message=Obj(content="嘿嘿捏到小肚子啦喵", tool_calls=[]))])

        ai._create_completion_with_audit = AsyncMock(side_effect=fake_completion)
        write_order: list[str] = []
        ai.session_store.append_tool_message.side_effect = (
            lambda *args, **kwargs: write_order.append(f"tool:{kwargs.get('tool_name')}")
        )
        ai.session_store.append_assistant_message.side_effect = (
            lambda event, content, **kwargs: write_order.append(f"assistant:{content}")
        )
        incoming_poke = Obj(
            notice_type="notify",
            sub_type="poke",
            user_id=123456,
            target_id=999888,
            group_id=666,
            raw_info=[],
        )
        await service.handle_poke_event(bot, incoming_poke)
        await asyncio.gather(*echo_tasks)

        self.assertEqual(len(captured_round_messages), 2)
        tool_msg = captured_round_messages[1][-1]
        self.assertEqual(tool_msg["role"], "tool")
        tool_payload = json.loads(str(tool_msg["content"]))
        self.assertTrue(tool_payload["ok"])
        self.assertEqual(
            tool_payload["result"],
            {
                "session_type": "group",
                "group_id": 666,
                "target_user_id": 123456,
                "echo_received": True,
                "poke_text": "“啾比啾比”捏了捏“Alice”的小肚子",
                "target_name": "Alice",
                "action": "捏了捏",
                "suffix": "的小肚子",
            },
        )
        # Incoming poke and self-poke echo both use the bot's real display name, persisted after tool row.
        ai.session_store.append_user_message.assert_called_once()
        incoming_text = ai.session_store.append_user_message.call_args.args[1]
        self.assertIn("“Alice”戳了戳“啾比啾比”", incoming_text)
        self.assertNotIn("小喵", incoming_text)
        self.assertEqual(
            write_order,
            [
                "tool:poke_user",
                "assistant:[拍一拍] “啾比啾比”捏了捏“Alice”的小肚子",
                "assistant:嘿嘿捏到小肚子啦喵",
            ],
        )
        echo_kwargs = ai.session_store.append_assistant_message.call_args_list[0].kwargs
        reply_kwargs = ai.session_store.append_assistant_message.call_args_list[1].kwargs
        self.assertEqual(echo_kwargs["sender_user_id"], 999888)
        self.assertEqual(echo_kwargs["sender_nickname"], "啾比啾比")
        self.assertEqual(echo_kwargs["sender_card"], "啾比啾比")
        self.assertEqual(reply_kwargs["sender_user_id"], 999888)
        self.assertEqual(reply_kwargs["sender_card"], "啾比啾比")
        self.assertEqual(ai.tools._poke_echo_waiters, {})

        # Private self-poke echo (unclaimed) routes to the peer's session and records bot's cached real nickname.
        ai.session_store.append_assistant_message.reset_mock()
        private_echo = Obj(
            notice_type="notify",
            sub_type="poke",
            user_id=999888,
            target_id=123456,
            group_id=None,
            raw_info=[
                {"type": "qq", "uid": "999888"},
                {"type": "nor", "txt": "拍了拍"},
                {"type": "qq", "uid": "123456"},
            ],
        )
        await service.handle_poke_event(bot, private_echo)
        ai.session_store.append_assistant_message.assert_called_once()
        priv_event, priv_text = ai.session_store.append_assistant_message.call_args.args[:2]
        priv_kwargs = ai.session_store.append_assistant_message.call_args.kwargs
        self.assertEqual(SessionStore.get_scope(priv_event).session_type, "private")
        self.assertEqual(SessionStore.get_scope(priv_event).session_id, 123456)
        self.assertEqual(priv_event.sender.nickname, "123456")
        self.assertEqual(priv_text, "[拍一拍] “啾比啾比”拍了拍“123456”")
        self.assertEqual(priv_kwargs["sender_user_id"], 999888)
        self.assertEqual(priv_kwargs["sender_nickname"], "啾比啾比")

    async def test_poke_name_normalization_and_history_fallback(self):
        ai = make_ai()
        service = ChatService(ai.parser, ai.session_store, Mock(), ai)
        event = Obj(group_id=666, user_id=123456)

        self.assertEqual(normalize_display_name("\u3000\u3000"), "")
        self.assertEqual(normalize_display_name(" \u200b群名片A\ufeff "), "群名片A")

        # 1. Empty card + full-width space nickname falls back to recent group history card.
        ai.session_store.get_latest_sender_display_name.return_value = "群名片A"
        bot_blank = Obj(
            self_id="999888",
            get_group_member_info=AsyncMock(return_value={"card": "", "nickname": "\u3000\u3000"}),
        )
        self.assertEqual(await service._resolve_poke_name(bot_blank, event, 123456), "群名片A")

        # 2. Empty card + raw nickname prefers recent group history card (e.g. 0xFE7_3 missing card).
        ai.session_store.get_latest_sender_display_name.return_value = "群名片B"
        bot_nick_only = Obj(
            self_id="999888",
            get_group_member_info=AsyncMock(return_value={"card": "", "nickname": "原昵称B"}),
        )
        self.assertEqual(await service._resolve_poke_name(bot_nick_only, event, 234567), "群名片B")

        # 3. Without history, falls back to non-blank nickname; blank nickname falls back to QQ.
        ai.session_store.get_latest_sender_display_name.return_value = None
        self.assertEqual(await service._resolve_poke_name(bot_nick_only, event, 234567), "原昵称B")
        self.assertEqual(await service._resolve_poke_name(bot_blank, event, 123456), "123456")

        # 4. Non-blank gateway card wins immediately without consulting history.
        ai.session_store.get_latest_sender_display_name.reset_mock()
        bot_card = Obj(
            self_id="999888",
            get_group_member_info=AsyncMock(return_value={"card": "新名片", "nickname": "旧昵称"}),
        )
        self.assertEqual(await service._resolve_poke_name(bot_card, event, 123456), "新名片")
        ai.session_store.get_latest_sender_display_name.assert_not_called()

        # 5. resolve_bot_sender ignores qq-gateway placeholder nickname 'QQBot'.
        clear_bot_sender_cache()
        priv_bot = Obj(
            self_id="999888",
            get_login_info=AsyncMock(return_value={"user_id": 999888, "nickname": "QQBot"}),
        )
        uid, nick, card = await resolve_bot_sender(priv_bot, session_type="private", session_id=123, store=ai.session_store)
        self.assertEqual((uid, nick, card), (999888, None, None))

    async def test_poke_echo_timeout_and_slash_command_skip_wait(self):
        registry = self._make_registry()
        registry.poke_echo_timeout_seconds = 0.02
        bot = Obj(self_id="999888", call_api=AsyncMock(return_value=None))
        group_event = Obj(group_id=666, user_id=123456, self_id="999888")

        res = await registry.execute("poke_user", '{"user_id": "222333"}', group_event, bot=bot)
        self.assertTrue(res["ok"])
        self.assertFalse(res["result"]["echo_received"])
        self.assertNotIn("poke_text", res["result"])
        self.assertEqual(registry._poke_echo_waiters, {})

        # wait_for_echo=False (used by /poke command) skips waiting even with a huge timeout.
        registry.poke_echo_timeout_seconds = 30.0
        started = time.monotonic()
        cmd_res = await registry.poke_user(
            bot=bot,
            event=group_event,
            target_user_id=333444,
            wait_for_echo=False,
        )
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertFalse(cmd_res["echo_received"])
        self.assertEqual(registry._poke_echo_waiters, {})

    async def test_filters_official_service_accounts_and_empty_private_notifications(self):
        ai = make_ai()
        ai._create_completion_with_audit = AsyncMock()
        commands = Mock()
        commands.parse_command.return_value = (None, None)
        service = ChatService(ai.parser, ai.session_store, commands, ai)
        bot = Obj(self_id="999888", send=AsyncMock())

        # QQ Game Center (2747277822) is blocked even if it sends text.
        game_center_event = Obj(
            user_id=2747277822,
            message_id=5001,
            is_tome=lambda: True,
            reply=None,
            message=Message("游戏礼包提醒"),
            sender=Obj(nickname="QQ游戏中心"),
        )
        await service.handle_event(bot, game_center_event)

        # Any private empty/LightApp notification card (msg == "") must be ignored,
        # not turned into "@小喵" and sent to AI.
        empty_card_event = Obj(
            user_id=123456789,
            message_id=5002,
            is_tome=lambda: True,
            reply=None,
            message=Message(),
            sender=Obj(nickname="某官方服务号"),
        )
        await service.handle_event(bot, empty_card_event)

        ai.session_store.append_user_message.assert_not_called()
        ai._create_completion_with_audit.assert_not_awaited()
        bot.send.assert_not_awaited()

    async def test_bot_mention_reply_and_quote_catalog_use_real_bot_name(self):
        ai = make_ai()
        ai.tools = self._make_registry()
        ai.session_store.get_recent_quotable_messages.return_value = [
            {
                "id": 10,
                "platform_message_id": "2001",
                "role": "assistant",
                "sender_user_id": 999888,
                "sender_card": None,
                "sender_nickname": "QQBot",
                "content_text": "上一条回复",
            }
        ]
        captured_prompts: list[str] = []

        async def fake_completion(event, messages, **kwargs):
            captured_prompts.append(str(messages[0]["content"]))
            return Obj(choices=[Obj(message=Obj(content="收到啦", tool_calls=[]))])

        ai._create_completion_with_audit = AsyncMock(side_effect=fake_completion)
        commands = CommandService(ai.session_store, 100)
        service = ChatService(ai.parser, ai.session_store, commands, ai)
        bot = Obj(
            self_id="999888",
            call_api=AsyncMock(return_value=None),
            send=AsyncMock(return_value={"message_id": 3201}),
            get_group_member_info=AsyncMock(
                side_effect=lambda group_id, user_id, no_cache=False: (
                    {"card": "", "nickname": "测试昵称"} if user_id == 999888 else {"card": "成员A"}
                )
            ),
        )

        # 1. @bot + reply to bot message (gateway placeholder QQBot) uses real bot nickname everywhere.
        event = Obj(
            group_id=666,
            user_id=123456,
            message_id=6001,
            self_id="999888",
            is_tome=lambda: True,
            reply=Obj(
                message_id=2001,
                raw_message="上一条回复",
                sender={"user_id": 999888, "nickname": "QQBot", "card": ""},
            ),
            message=Message(MessageSegment.at(999888) + MessageSegment.text(" 你好呀")),
            sender=Obj(card="成员A", nickname="成员A"),
        )
        await service.handle_event(bot, event)
        stored_content = ai.session_store.append_user_message.call_args.args[1]
        self.assertIn("@测试昵称", stored_content)
        self.assertIn("[回复消息 [测试昵称] 上一条回复]", stored_content)
        self.assertNotIn("@小喵", stored_content)
        self.assertNotIn("QQBot", stored_content)
        self.assertEqual(len(captured_prompts), 1)
        self.assertIn("#1 [你] 测试昵称: 上一条回复", captured_prompts[0])
        self.assertIn("「测试昵称」（QQ号：999888）", captured_prompts[0])
        self.assertNotIn("[小喵]", captured_prompts[0])

        # 2. Leading @real_bot_name is stripped before command parsing (/poke).
        cmd_event = Obj(
            group_id=666,
            user_id=123456,
            message_id=6002,
            self_id="999888",
            is_tome=lambda: True,
            reply=None,
            message=Message(MessageSegment.at(999888) + MessageSegment.text(" /poke 222333")),
            sender=Obj(card="成员A", nickname="成员A"),
        )
        await service.handle_event(bot, cmd_event)
        bot.call_api.assert_awaited_once_with("send_poke", user_id=222333, group_id=666)

        # 3. Group placeholder QQBot is ignored and falls back to QQ (not "QQBot") when cache is empty.
        clear_bot_sender_cache()
        ai.session_store.get_latest_sender_display_name.return_value = "QQBot"
        placeholder_bot = Obj(
            self_id="999888",
            get_group_member_info=AsyncMock(return_value={"card": "", "nickname": "QQBot"}),
        )
        self.assertEqual(
            await resolve_bot_display_name(
                placeholder_bot, session_type="group", session_id=777, store=ai.session_store
            ),
            "999888",
        )

        # 4. SessionStore reply metadata drops QQBot and assistant row avoids hardcoded 小喵 fallback.
        store = SessionStore()
        scope = SessionStore.get_scope(event)
        store._find_message_by_platform_id = Mock(
            return_value={
                "role": "assistant",
                "sender_user_id": 999888,
                "sender_card": None,
                "sender_nickname": None,
                "content_text": "上一条回复",
            }
        )
        store.get_latest_sender_display_name = Mock(return_value="测试昵称")
        meta = store._extract_reply_metadata(event, scope)
        self.assertEqual(meta["quoted_sender_nickname"], "测试昵称")
        row = store._build_assistant_message_row(
            event,
            scope,
            "新回复",
            model_name="mock",
            platform_message_id="6003",
            reply_to_message_id="2001",
            sender_user_id=999888,
            sender_nickname="测试昵称",
            sender_card="测试昵称",
        )
        self.assertEqual(row[14], "测试昵称")
