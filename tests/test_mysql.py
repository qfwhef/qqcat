"""Optional disposable MySQL regression test. QQCAT_TEST_MYSQLD points to mysqld."""

import os
import socket
import subprocess
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pymysql

from xiaomiao_bot.core.config import settings
from xiaomiao_bot.infrastructure.database import MySQLDatabase
from xiaomiao_bot.infrastructure.session_store import SessionStore


@unittest.skipUnless(os.getenv("QQCAT_TEST_MYSQLD"), "requires a disposable MySQL server")
class MySQLTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(prefix="qqcat-mysql-")
        cls.addClassCleanup(tmp.cleanup)
        root = Path(tmp.name)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        command = [
            os.environ["QQCAT_TEST_MYSQLD"],
            "--no-defaults",
            f"--datadir={root / 'db'}",
            "--mysqlx=OFF",
            "--skip-log-bin",
            "--innodb-buffer-pool-size=32M",
        ]
        subprocess.run(command + ["--initialize-insecure"], check=True, timeout=60)
        proc = subprocess.Popen(
            command + ["--bind-address=127.0.0.1", f"--port={port}", "--default-time-zone=+08:00"]
        )
        cls.addClassCleanup(cls.stop_server, proc)
        for _ in range(150):
            if proc.poll() is not None:
                raise RuntimeError("test mysqld exited")
            try:
                conn = pymysql.connect(host="127.0.0.1", port=port, user="root", connect_timeout=1)
                break
            except pymysql.OperationalError:
                time.sleep(0.1)
        else:
            raise TimeoutError("test mysqld did not start")
        cls.addClassCleanup(conn.close)
        with conn.cursor() as cursor:
            cursor.execute("SELECT @@datadir")
            assert Path(cursor.fetchone()[0]).resolve() == (root / "db").resolve()
            cursor.execute("CREATE DATABASE qqcat_test CHARACTER SET utf8mb4")
            cursor.execute("USE qqcat_test")
            schema = (Path(__file__).parents[1] / "sql/schema.sql").read_text(encoding="utf8")
            for statement in schema.split(";\n"):
                if statement.strip():
                    cursor.execute(statement)
        cls.addClassCleanup(cls.shutdown_database, conn)
        for name, value in dict(
            mysql_host="127.0.0.1",
            mysql_user="root",
            mysql_password="",
            mysql_db="qqcat_test",
            mysql_port=port,
        ).items():
            override = patch.object(settings, name, value)
            override.start()
            cls.addClassCleanup(override.stop)
        cls.db = MySQLDatabase(pool_size=4)
        for name in ("session_store", "runtime_config_store"):
            override = patch(f"xiaomiao_bot.infrastructure.{name}.database", cls.db)
            override.start()
            cls.addClassCleanup(override.stop)

    @staticmethod
    def shutdown_database(conn):
        with conn.cursor() as cursor:
            cursor.execute("SHUTDOWN")

    @staticmethod
    def stop_server(proc):
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.terminate()
            proc.wait(timeout=10)

    def test_group_and_private_delivery_and_rollback(self):
        store = SessionStore()
        for group in (None, 125):
            event = SimpleNamespace(user_id=23, group_id=group, message_id=11)
            scope = store.get_scope(event)
            self.assertEqual(store.append_user_message(event, "hello", is_at_bot=True), 1)
            self.assertEqual(store.append_user_message(event, "duplicate", is_at_bot=True), 0)
            rid = scope.session_type
            store.begin_delivery(event, rid, 1, 2, "mock")
            store.append_assistant_message(
                event, "one", platform_message_id="10001", delivery=(rid, 1)
            )
            store.begin_delivery(event, rid, 2, 2, "mock")
            store.fail_delivery(rid, 2, "unknown", "1504")
            with self.assertRaises(RuntimeError):
                store.append_assistant_message(
                    event, "unconfirmed", platform_message_id="10002", delivery=(rid, 2)
                )
            statuses = self.db.fetch_all(
                "SELECT status FROM bot_reply_delivery WHERE reply_id=%s ORDER BY chunk_index",
                (rid,),
            )
            self.assertEqual([x["status"] for x in statuses], ["confirmed", "unknown"])
            self.assertEqual(store._registry_row(scope)["total_messages"], 2)
            self.assertEqual(
                store._find_message_by_platform_id(scope, "10001")["role"], "assistant"
            )
            history, _ = store.get_chat_context(event, 1)
            self.assertEqual(history, [{"role": "assistant", "content": "one"}])
            state = store.get_summary_state(event)
            batch = store.summary_batch(event, 0, 1, 3)
            self.assertEqual(len(batch), 2)
            self.assertTrue(
                store.save_summary(
                    event,
                    "first",
                    previous=state,
                    source=batch[:1],
                    cooldown_until=int(time.time()),
                )
            )
            self.assertFalse(
                store.save_summary(
                    event, "stale", previous=state, source=batch, cooldown_until=int(time.time())
                )
            )
            self.assertEqual(store.get_summary_state(event).last_summary_message_id, 1)
            self.assertEqual(store.get_chat_context(event, batch[1]["id"]), ([], "first"))
            store.clear_history(event)
            self.assertIsNone(store.get_chat_context(event, 1))
            self.assertFalse(
                store.save_summary(
                    event, "stale", previous=state, source=batch, cooldown_until=int(time.time())
                )
            )
            self.assertEqual(store.get_summary(event), "")

    def test_steady_state_does_not_recount_history(self):
        store = SessionStore()
        event = SimpleNamespace(user_id=43, group_id=801, message_id=55)
        store.append_user_message(event, "first", is_at_bot=False)
        event.message_id += 1
        original = pymysql.cursors.DictCursor.execute
        statements = []

        def trace(cursor, sql, params=None):
            statements.append(sql.upper())
            return original(cursor, sql, params)

        with patch.object(pymysql.cursors.DictCursor, "execute", trace):
            store.append_user_message(event, "second", is_at_bot=False)
        self.assertFalse(any("COUNT(" in s or "MAX(" in s for s in statements), statements)
        self.assertEqual(store._registry_row(store.get_scope(event))["total_messages"], 2)

    def test_concurrent_writes(self):
        store = SessionStore()

        def append(i):
            event = SimpleNamespace(user_id=i, group_id=880, message_id=i)
            return store.append_user_message(event, str(i), is_at_bot=False)

        with ThreadPoolExecutor(max_workers=8) as workers:
            ids = list(workers.map(append, range(1, 101)))
        row = store._registry_row(store.get_scope(SimpleNamespace(group_id=880)))
        self.assertEqual(row["total_messages"], 100)
        self.assertEqual(row["last_message_id"], max(ids))
        self.assertEqual(self.db.fetch_one("SELECT @@time_zone AS tz", ())["tz"], "+08:00")
