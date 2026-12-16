"""Exercise real application methods without a live model, QQ or database."""

import unittest
from unittest.mock import Mock


from xiaomiao_bot.infrastructure.runtime_config_store import RuntimeConfigStore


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
