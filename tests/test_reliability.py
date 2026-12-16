"""Exercise real application methods without a live model, QQ or database."""

import unittest
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock

from nonebot.adapters.onebot.v11 import Message

from xiaomiao_bot.adapters.onebot import MessageParser
from xiaomiao_bot.infrastructure.runtime_config_store import RuntimeConfigStore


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
    def test_local_config_write_invalidates_cache(self):
        store = RuntimeConfigStore()
        store._read_runtime_row = Mock(side_effect=[{"enable_tools": 1}, {"enable_tools": 0}])
        store._write_runtime_row = Mock()
        self.assertTrue(store.get_bool("enable_tools", False))
        self.assertTrue(store.get_bool("enable_tools", False))
        store.set("enable_tools", False)
        self.assertFalse(store.get_bool("enable_tools", True))
        self.assertEqual(store._read_runtime_row.call_count, 2)
