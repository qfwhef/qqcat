"""MySQL access helpers."""

from __future__ import annotations

import json
import time
from contextlib import contextmanager
from datetime import date, datetime
from queue import Empty, LifoQueue
from typing import Any, Generator

import pymysql

from ..core.config import settings


class MySQLDatabase:
    """Thin synchronous MySQL wrapper."""

    def __init__(self, pool_size: int = 8) -> None:
        if pool_size < 1:
            raise ValueError("pool_size must be positive")
        self._slots = LifoQueue(pool_size)
        for _ in range(pool_size):
            self._slots.put(None)

    @staticmethod
    def _connect() -> pymysql.connections.Connection:
        return pymysql.connect(
            host=settings.mysql_host,
            port=settings.mysql_port,
            user=settings.mysql_user,
            password=settings.mysql_password,
            database=settings.mysql_db,
            charset="utf8mb4",
            autocommit=True,
            cursorclass=pymysql.cursors.DictCursor,
            init_command="SET time_zone = '+08:00'",
            connect_timeout=5,
        )

    @contextmanager
    def connection(self) -> Generator[pymysql.connections.Connection, None, None]:
        # Each slot is exclusively leased until the caller finishes its entire operation.
        try:
            slot = self._slots.get(timeout=5)
        except Empty as exc:
            raise TimeoutError("MySQL connection pool exhausted") from exc
        conn = None
        try:
            if slot is not None:
                conn, last_used = slot
                if time.monotonic() - last_used >= 15:
                    try:
                        conn.ping(reconnect=False)
                    except pymysql.Error:
                        if conn.open:
                            conn.close()
                        conn = None
            if conn is None:
                conn = self._connect()
            yield conn
        except BaseException:
            if conn is not None and conn.open:
                conn.close()
            raise
        finally:
            self._slots.put((conn, time.monotonic()) if conn is not None and conn.open else None)

    @contextmanager
    def transaction(self) -> Generator[pymysql.cursors.DictCursor, None, None]:
        with self.connection() as conn:
            conn.begin()
            try:
                with conn.cursor() as cursor:
                    yield cursor
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    def fetch_one(self, sql: str, params: tuple[Any, ...]) -> dict[str, Any] | None:
        with self.connection() as conn:
            with conn.cursor() as cursor:
                cursor.execute(sql, params)
                row = cursor.fetchone()
                return dict(row) if row else None

    def fetch_all(self, sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        with self.connection() as conn:
            with conn.cursor() as cursor:
                cursor.execute(sql, params)
                rows = cursor.fetchall() or []
                return [dict(row) for row in rows]

    def execute(self, sql: str, params: tuple[Any, ...]) -> int:
        with self.connection() as conn:
            with conn.cursor() as cursor:
                affected = cursor.execute(sql, params)
                return int(affected)

    def insert(self, sql: str, params: tuple[Any, ...]) -> int:
        with self.connection() as conn:
            with conn.cursor() as cursor:
                cursor.execute(sql, params)
                return int(cursor.lastrowid or 0)

    def execute_many(self, sql: str, params_list: list[tuple[Any, ...]]) -> int:
        with self.connection() as conn:
            with conn.cursor() as cursor:
                affected = cursor.executemany(sql, params_list)
                return int(affected)


def _json_default(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    raise TypeError(f"Object of type {value.__class__.__name__} is not JSON serializable")


def dumps_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=_json_default)


def loads_json(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


database = MySQLDatabase()
