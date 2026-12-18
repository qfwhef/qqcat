"""Session persistence in MySQL V2 schema."""

from __future__ import annotations

import json
import re
from datetime import datetime
from threading import Lock
from typing import Any

from nonebot.adapters.onebot.v11 import Event, GroupMessageEvent
from pymysql.err import IntegrityError

from ..core.config import settings
from ..core.constants import normalize_bot_display_name, normalize_display_name
from ..core.logging import get_logger
from ..domain.models import HistoryItem, SessionScope, SummaryState
from ..infrastructure.database import database, dumps_json
from ..infrastructure.runtime_config_store import runtime_config_store

logger = get_logger("会话存储")

_SAFE_TABLE_NAME_RE = re.compile(r"^[A-Za-z0-9_]+$")


class SessionStore:
    """MySQL-backed session state and memory."""

    def __init__(self) -> None:
        self._schema_lock = Lock()
        self._registry_schema_ready = False
        self._delivery_schema_ready = False
        self._known_tables: set[str] = set()

    @staticmethod
    def get_scope(event: Event | SessionScope) -> SessionScope:
        if isinstance(event, SessionScope):
            return event
        if isinstance(event, GroupMessageEvent):
            return SessionScope(session_type="group", session_id=int(event.group_id))
        if getattr(event, "group_id", None) not in {None, ""}:
            return SessionScope(session_type="group", session_id=int(getattr(event, "group_id")))
        return SessionScope(session_type="private", session_id=int(getattr(event, "user_id")))

    def chat_settings(self, event: Event) -> tuple[bool, bool, int | None]:
        row = self._get_config_row(self.get_scope(event)) or {}
        ai = row.get("enable_ai")
        return bool(row.get("is_sleeping")), ai is None or bool(ai), row.get("reply_rate")

    def is_sleeping(self, event: Event) -> bool:
        row = self._get_config_row(self.get_scope(event))
        return bool(row and row.get("is_sleeping"))

    def is_ai_enabled(self, event: Event) -> bool:
        row = self._get_config_row(self.get_scope(event))
        if not row or row.get("enable_ai") is None:
            return True
        return bool(row.get("enable_ai"))

    def is_summary_enabled(self, event: Event) -> bool:
        row = self._get_config_row(self.get_scope(event))
        if not row or row.get("enable_summary") is None:
            return True
        return bool(row.get("enable_summary"))

    def set_sleeping(self, event: Event, sleeping: bool) -> None:
        scope = self.get_scope(event)
        if scope.session_type == "group":
            database.execute(
                """
                INSERT INTO bot_group_config(group_id, reply_rate, is_sleeping, enable_ai, enable_summary)
                VALUES(%s, %s, %s, 1, 1)
                ON DUPLICATE KEY UPDATE is_sleeping=VALUES(is_sleeping)
                """,
                (scope.session_id, self.get_reply_rate(event, 100), 1 if sleeping else 0),
            )
        else:
            database.execute(
                """
                INSERT INTO bot_private_config(user_id, user_nickname, reply_rate, is_sleeping, enable_ai, enable_summary)
                VALUES(%s, %s, %s, %s, 1, 1)
                ON DUPLICATE KEY UPDATE user_nickname=VALUES(user_nickname), is_sleeping=VALUES(is_sleeping)
                """,
                (
                    scope.session_id,
                    self._get_user_nickname(event),
                    self.get_reply_rate(event, 100),
                    1 if sleeping else 0,
                ),
            )
        logger.info("写入睡眠状态: session=%s:%s sleeping=%s", scope.session_type, scope.session_id, sleeping)

    def get_reply_rate(self, event: Event, fallback: int) -> int:
        row = self._get_config_row(self.get_scope(event))
        try:
            return int(row["reply_rate"]) if row and row.get("reply_rate") is not None else fallback
        except Exception:
            return fallback

    def set_reply_rate(self, event: Event, rate: int) -> None:
        scope = self.get_scope(event)
        if scope.session_type == "group":
            database.execute(
                """
                INSERT INTO bot_group_config(group_id, reply_rate, is_sleeping, enable_ai, enable_summary)
                VALUES(%s, %s, %s, 1, 1)
                ON DUPLICATE KEY UPDATE reply_rate=VALUES(reply_rate)
                """,
                (scope.session_id, int(rate), 1 if self.is_sleeping(event) else 0),
            )
        else:
            database.execute(
                """
                INSERT INTO bot_private_config(user_id, user_nickname, reply_rate, is_sleeping, enable_ai, enable_summary)
                VALUES(%s, %s, %s, %s, 1, 1)
                ON DUPLICATE KEY UPDATE user_nickname=VALUES(user_nickname), reply_rate=VALUES(reply_rate)
                """,
                (
                    scope.session_id,
                    self._get_user_nickname(event),
                    int(rate),
                    1 if self.is_sleeping(event) else 0,
                ),
            )
        logger.info("写入回复率: session=%s:%s rate=%s", scope.session_type, scope.session_id, rate)

    def append_user_message(self, event: Event, content: str, *, is_at_bot: bool) -> int:
        scope = self.get_scope(event)
        self._ensure_session_config(scope, event)
        row = self._build_user_message_row(event, scope, content, is_at_bot=is_at_bot)
        try:
            row_id = self._insert_message_row(scope, row, display_name=self._scope_display_name(scope, event))
        except IntegrityError as exc:
            if exc.args[0] == 1062 and "uk_platform_message" in str(exc) and row[0]:
                return 0  # This exact platform event was already processed.
            raise
        logger.info("写入用户消息: session=%s:%s row_id=%s", scope.session_type, scope.session_id, row_id)
        return row_id

    def begin_delivery(
        self, event: Event, reply_id: str, index: int, count: int, model_name: str,
    ) -> None:
        if not self._delivery_schema_ready:
            with self._schema_lock:
                if not self._delivery_schema_ready:
                    database.execute("""
                        CREATE TABLE IF NOT EXISTS bot_reply_delivery (
                            reply_id CHAR(32) NOT NULL,
                            chunk_index INT UNSIGNED NOT NULL,
                            chunk_count INT UNSIGNED NOT NULL,
                            session_type VARCHAR(16) NOT NULL,
                            session_id BIGINT NOT NULL,
                            source_message_id VARCHAR(64) NULL,
                            model_name VARCHAR(128) NULL,
                            status VARCHAR(16) NOT NULL,
                            platform_message_id VARCHAR(64) NULL,
                            error_code VARCHAR(64) NULL,
                            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                            PRIMARY KEY (reply_id, chunk_index),
                            KEY idx_delivery_status (status, created_at),
                            KEY idx_delivery_session (session_type, session_id, created_at)
                        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                    """, ())
                    self._delivery_schema_ready = True
        scope = self.get_scope(event)
        database.execute(
            """INSERT INTO bot_reply_delivery(
                   reply_id, chunk_index, chunk_count, session_type, session_id,
                   source_message_id, model_name, status
               ) VALUES(%s, %s, %s, %s, %s, %s, %s, 'pending')""",
            (reply_id, index, count, scope.session_type, scope.session_id,
             getattr(event, "message_id", None), model_name),
        )

    def fail_delivery(self, reply_id: str, index: int, status: str, error_code: str) -> None:
        if status not in {"failed", "unknown"}:
            raise ValueError("invalid delivery status")
        database.execute(
            """UPDATE bot_reply_delivery SET status=%s, error_code=%s
               WHERE reply_id=%s AND chunk_index=%s AND status='pending'""",
            (status, error_code[:64], reply_id, index),
        )

    def append_assistant_message(
        self, event: Event, content: str, *, model_name: str | None = None,
        platform_message_id: str | None = None, delivery: tuple[str, int] | None = None,
        reply_to_message_id: str | None = None,
        sender_user_id: int | None = None,
        sender_nickname: str | None = None,
        sender_card: str | None = None,
    ) -> int:
        scope = self.get_scope(event)
        row = self._build_assistant_message_row(
            event,
            scope,
            content,
            model_name=model_name,
            platform_message_id=platform_message_id,
            reply_to_message_id=reply_to_message_id,
            sender_user_id=sender_user_id,
            sender_nickname=sender_nickname,
            sender_card=sender_card,
        )
        row_id = self._insert_message_row(
            scope, row, display_name=self._scope_display_name(scope, event), delivery=delivery,
        )
        logger.info(
            "写入AI回复消息: session=%s:%s row_id=%s model=%s",
            scope.session_type,
            scope.session_id,
            row_id,
            model_name or "",
        )
        return row_id

    def append_tool_message(
        self,
        event: Event,
        *,
        tool_name: str,
        tool_args: dict[str, Any] | None,
        tool_result: dict[str, Any],
    ) -> int:
        scope = self.get_scope(event)
        row = self._build_tool_message_row(
            event,
            scope,
            tool_name=tool_name,
            tool_args=tool_args,
            tool_result=tool_result,
        )
        row_id = self._insert_message_row(scope, row, display_name=self._scope_display_name(scope, event))
        logger.info(
            "写入工具消息: session=%s:%s row_id=%s tool=%s",
            scope.session_type,
            scope.session_id,
            row_id,
            tool_name,
        )
        return row_id

    def log_ai_call(
        self,
        event: Event,
        *,
        stage: str,
        model_name: str,
        fallback_index: int,
        allow_tools: bool,
        is_success: bool,
        failure_reason: str | None = None,
        latency_ms: int | None = None,
        request_excerpt: str | None = None,
        message_row_id: int | None = None,
    ) -> int:
        scope = self.get_scope(event)
        message_table = self.get_message_table_name(scope.session_type, scope.session_id) or self._compose_message_table_name(scope)
        return database.insert(
            """
            INSERT INTO bot_ai_call_log(
                session_type, session_id, message_table, message_row_id, stage,
                model_name, fallback_index, allow_tools, failure_reason, is_success,
                latency_ms, request_excerpt
            ) VALUES(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                scope.session_type,
                scope.session_id,
                message_table,
                message_row_id,
                stage,
                model_name,
                int(fallback_index),
                1 if allow_tools else 0,
                failure_reason,
                1 if is_success else 0,
                latency_ms,
                (request_excerpt or "")[:500] or None,
            ),
        )

    def get_history_entries(self, event: Event) -> list[dict[str, Any]]:
        scope = self.get_scope(event)
        table_name = self._message_table(scope)
        if not table_name:
            return []
        state = self.get_summary_state(event)
        rows = database.fetch_all(
            f"""
            SELECT id, role, content_text, model_name, created_at
            FROM (
                SELECT id, role, content_text, model_name, created_at
                FROM {self._quoted_table_name(table_name)}
                WHERE id > %s AND is_deleted = 0
                ORDER BY id DESC
                LIMIT %s
            ) recent
            ORDER BY id ASC
            """,
            (
                state.last_summary_message_id,
                int(runtime_config_store.get_runtime_snapshot().get("max_history", settings.max_history)) * 2,
            ),
        )
        return rows

    def get_history(self, event: Event) -> list[HistoryItem]:
        return [
            {"role": str(row["role"]), "content": str(row["content_text"])}
            for row in self.get_history_entries(event)
        ]

    def save_history(self, event: Event, history: list[HistoryItem], max_history: int) -> None:
        scope = self.get_scope(event)
        logger.warning("save_history 仍被调用，已退化为兼容模式: session=%s:%s", scope.session_type, scope.session_id)
        current = self.get_history(event)
        if history == current:
            return
        table_name = self._message_table(scope, create=True, display_name=self._scope_display_name(scope, event))
        active_ids = [int(row["id"]) for row in self.get_history_entries(event)]
        if active_ids:
            database.execute(
                f"UPDATE {self._quoted_table_name(table_name)} SET is_deleted = 1, deleted_at = CURRENT_TIMESTAMP WHERE id >= %s AND id <= %s",
                (min(active_ids), max(active_ids)),
            )
        trimmed = history[-(max_history * 2) :]
        for item in trimmed:
            role = str(item.get('role', 'user'))
            content = str(item.get('content', ''))
            if role == "assistant":
                self.append_assistant_message(event, content)
            else:
                self.append_user_message(event, content, is_at_bot="@小喵" in content)

    def clear_history(self, event: Event) -> None:
        scope = self.get_scope(event)
        logger.info("逻辑清空历史记录: session=%s:%s", scope.session_type, scope.session_id)
        message_table = self._message_table(scope)
        summary_table, summary_key = self._summary_table(scope)
        state_table, state_key = self._state_table(scope)
        if message_table:
            database.execute(
                f"UPDATE {self._quoted_table_name(message_table)} SET is_deleted = 1, deleted_at = CURRENT_TIMESTAMP WHERE is_deleted = 0",
                (),
            )
        database.execute(f"UPDATE {summary_table} SET is_active = 0 WHERE {summary_key} = %s", (scope.session_id,))
        database.execute(
            f"""
            UPDATE {state_table}
            SET last_message_id = NULL, last_summary_message_id = NULL, summary_version = 0, summary_cooldown_until = NULL
            WHERE {state_key} = %s
            """,
            (scope.session_id,),
        )
        logger.info("历史记录已逻辑清空: session=%s:%s", scope.session_type, scope.session_id)

    def get_summary(self, event: Event) -> str:
        scope = self.get_scope(event)
        summary_table, summary_key = self._summary_table(scope)
        row = database.fetch_one(
            f"""
            SELECT summary_text
            FROM {summary_table}
            WHERE {summary_key}=%s AND is_active=1
            ORDER BY summary_version DESC, id DESC
            LIMIT 1
            """,
            (scope.session_id,),
        )
        return str(row["summary_text"]).strip() if row else ""

    def get_chat_context(self, event: Event, current_id: int) -> tuple[list[HistoryItem], str] | None:
        """Read the cursor, its matching summary and the conversation in one snapshot."""
        scope = self.get_scope(event)
        table = self._message_table(scope)
        if not table:
            return None
        summary, key = self._summary_table(scope)
        state, state_key = self._state_table(scope)
        limit = max(1, int(runtime_config_store.get_runtime_snapshot()["max_history"]) * 2)
        with database.transaction() as cursor:
            cursor.execute(
                f"""SELECT s.last_summary_message_id, m.summary_text FROM {state} s
                    LEFT JOIN {summary} m ON m.{key}=s.{state_key} AND m.is_active=1
                    WHERE s.{state_key}=%s AND EXISTS (
                        SELECT 1 FROM {self._quoted_table_name(table)} WHERE id=%s AND is_deleted=0
                    ) ORDER BY m.summary_version DESC LIMIT 1""",
                (scope.session_id, current_id),
            )
            memory = cursor.fetchone()
            if not memory:
                return None
            cursor.execute(
                f"""SELECT role, content_text AS content FROM {self._quoted_table_name(table)}
                    WHERE id > %s AND id <> %s AND is_deleted=0 ORDER BY id DESC LIMIT %s""",
                (memory.get("last_summary_message_id") or 0, current_id, limit),
            )
            return list(reversed(cursor.fetchall())), str(memory.get("summary_text") or "")

    def get_latest_sender_display_name(
        self,
        *,
        session_type: str,
        session_id: int,
        user_id: int,
    ) -> str | None:
        """Return the latest non-blank sender name/card from regular chat messages."""
        uid = int(user_id or 0)
        if uid <= 0:
            return None
        table_name = self.get_message_table_name(session_type, int(session_id))
        if not table_name:
            return None
        quoted = self._quoted_table_name(table_name)
        if session_type == "group":
            rows = database.fetch_all(
                f"""
                SELECT sender_card, sender_nickname
                FROM {quoted}
                WHERE sender_user_id=%s
                  AND is_deleted=0
                  AND role IN ('user', 'assistant')
                  AND (platform_message_id IS NULL
                       OR (platform_message_id NOT LIKE %s AND platform_message_id NOT LIKE %s))
                ORDER BY created_at DESC, id DESC
                LIMIT 10
                """,
                (uid, "poke-%", "task-%"),
            )
            for row in rows:
                name = normalize_display_name(row.get("sender_card")) or normalize_display_name(
                    row.get("sender_nickname")
                )
                if name:
                    return name
            return None
        rows = database.fetch_all(
            f"""
            SELECT sender_nickname
            FROM {quoted}
            WHERE sender_user_id=%s
              AND is_deleted=0
              AND role IN ('user', 'assistant')
              AND (platform_message_id IS NULL
                   OR (platform_message_id NOT LIKE %s AND platform_message_id NOT LIKE %s))
            ORDER BY created_at DESC, id DESC
            LIMIT 10
            """,
            (uid, "poke-%", "task-%"),
        )
        for row in rows:
            name = normalize_display_name(row.get("sender_nickname"))
            if name and name != "定时任务":
                return name
        return None

    def get_recent_quotable_messages(
        self,
        event: Event,
        *,
        limit: int = 12,
    ) -> list[dict[str, Any]]:
        scope = self.get_scope(event)
        table = self._message_table(scope)
        if not table:
            return []
        safe_limit = max(1, min(int(limit), 30))
        columns = "id, platform_message_id, role, sender_user_id, sender_nickname, content_text"
        if scope.session_type == "group":
            columns = (
                "id, platform_message_id, role, sender_user_id, sender_nickname, sender_card, content_text"
            )
        rows = database.fetch_all(
            f"""
            SELECT {columns}
            FROM (
                SELECT {columns}
                FROM {self._quoted_table_name(table)}
                WHERE is_deleted=0
                  AND role IN ('user', 'assistant')
                  AND platform_message_id IS NOT NULL
                  AND platform_message_id <> ''
                ORDER BY id DESC
                LIMIT %s
            ) recent
            ORDER BY id ASC
            """,
            (safe_limit,),
        )
        return list(rows)

    def summary_batch(
        self, event: Event, after: int, threshold: int, limit: int,
    ) -> list[dict[str, Any]]:
        table = self._message_table(self.get_scope(event))
        if not table:
            return []
        table = self._quoted_table_name(table)
        # Probe only IDs before fetching potentially large message contents.
        if not database.fetch_one(
            f"SELECT id FROM {table} WHERE id>%s AND is_deleted=0 ORDER BY id LIMIT 1 OFFSET %s",
            (after, threshold),
        ):
            return []
        return database.fetch_all(
            f"""SELECT id, role, content_text AS content FROM {table}
                WHERE id>%s AND is_deleted=0 ORDER BY id ASC LIMIT %s""",
            (after, limit),
        )

    def save_summary(
        self, event: Event, summary: str, *, previous: SummaryState,
        source: list[dict[str, Any]], cooldown_until: int,
    ) -> bool:
        scope = self.get_scope(event)
        table = self._message_table(scope)
        if not table or not source:
            return False
        summary_table, key = self._summary_table(scope)
        state_table, state_key = self._state_table(scope)
        name_column, name = (("group_name", self._get_group_name(event)) if scope.session_type == "group"
                             else ("peer_nickname", self._get_user_nickname(event)))
        start, end = source[0]["id"], source[-1]["id"]
        with database.transaction() as cursor:
            cursor.execute(
                f"""SELECT summary_version, last_summary_message_id FROM {state_table}
                    WHERE {state_key}=%s FOR UPDATE""", (scope.session_id,),
            )
            state = cursor.fetchone()
            if (not state or state["summary_version"] != previous.summary_version
                    or (state["last_summary_message_id"] or 0) != previous.last_summary_message_id):
                return False
            # Ignore stale completions after a clear, edit or deletion during generation.
            cursor.execute(
                f"""SELECT id, role, content_text AS content FROM {self._quoted_table_name(table)}
                    WHERE id>%s AND id<=%s AND is_deleted=0 ORDER BY id""",
                (previous.last_summary_message_id, end),
            )
            if list(cursor.fetchall()) != source:
                return False
            cursor.execute(
                f"SELECT MAX(summary_version) AS version FROM {summary_table} WHERE {key}=%s",
                (scope.session_id,),
            )
            version = max(previous.summary_version, cursor.fetchone()["version"] or 0) + 1
            cursor.execute(
                f"UPDATE {summary_table} SET is_active=0 WHERE {key}=%s AND is_active=1",
                (scope.session_id,),
            )
            cursor.execute(
                f"""INSERT INTO {summary_table}({key}, {name_column}, summary_version, summary_text,
                    source_start_message_id, source_end_message_id, source_message_count, is_active)
                    VALUES(%s, %s, %s, %s, %s, %s, %s, 1)""",
                (scope.session_id, name, version, summary, start, end, len(source)),
            )
            cursor.execute(
                f"""UPDATE {state_table} SET summary_version=%s, last_summary_message_id=%s,
                    summary_cooldown_until=%s WHERE {state_key}=%s""",
                (version, end, datetime.fromtimestamp(cooldown_until), scope.session_id),
            )
        return True

    def get_history_version(self, event: Event) -> int:
        scope = self.get_scope(event)
        table_name = self._message_table(scope)
        if not table_name:
            return 0
        row = database.fetch_one(
            f"SELECT COUNT(*) AS total FROM {self._quoted_table_name(table_name)}",
            (),
        )
        return int(row["total"] or 0) if row else 0

    def get_summary_state(self, event: Event) -> SummaryState:
        scope = self.get_scope(event)
        state_table, state_key = self._state_table(scope)
        row = database.fetch_one(
            f"""
            SELECT summary_version, last_summary_message_id, summary_cooldown_until
            FROM {state_table}
            WHERE {state_key}=%s
            """,
            (scope.session_id,),
        )
        if not row:
            return SummaryState()
        return SummaryState(
            summary_version=int(row.get("summary_version") or 0),
            last_summary_message_id=int(row.get("last_summary_message_id") or 0),
            cooldown_until=self._datetime_to_timestamp(row.get("summary_cooldown_until")),
        )

    def ensure_message_registry_schema(self) -> None:
        if self._registry_schema_ready:
            return
        with self._schema_lock:
            if self._registry_schema_ready:
                return
            database.execute(
                """
                CREATE TABLE IF NOT EXISTS bot_message_session_registry (
                    session_type VARCHAR(16) NOT NULL COMMENT '会话类型：group/private',
                    session_id BIGINT NOT NULL COMMENT '群号或QQ号',
                    table_name VARCHAR(64) NOT NULL COMMENT '实际消息表名',
                    display_name VARCHAR(255) NULL COMMENT '会话展示名',
                    total_messages BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '累计消息数',
                    last_message_id BIGINT NULL COMMENT '最新消息主键',
                    last_message_at DATETIME NULL COMMENT '最新消息时间',
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
                    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
                    PRIMARY KEY (session_type, session_id),
                    UNIQUE KEY uk_message_session_table (table_name),
                    KEY idx_message_session_last_time (session_type, last_message_at)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='消息分表注册表'
                """,
                (),
            )
            try:
                registered_tables = database.fetch_all("SELECT table_name FROM bot_message_session_registry", ())
                for reg in registered_tables:
                    tname = reg.get("table_name")
                    if tname:
                        self._ensure_table_columns_exist(str(tname))
            except Exception as exc:
                logger.warning("检查并升级历史会话消息表字段异常: %s", exc)
            self._registry_schema_ready = True

    def _ensure_table_columns_exist(self, table_name: str) -> None:
        safe_name = self._safe_table_name(table_name)
        try:
            col_rows = database.fetch_all(
                """
                SELECT COLUMN_NAME
                FROM information_schema.COLUMNS
                WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s
                """,
                (safe_name,),
            )
            existing_cols = {row["COLUMN_NAME"] for row in col_rows}
            if not existing_cols:
                return
            if "is_deleted" not in existing_cols:
                try:
                    database.execute(
                        f"ALTER TABLE {self._quoted_table_name(safe_name)} ADD COLUMN is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '是否逻辑删除'",
                        (),
                    )
                    logger.info("已为动态表 %s 补充字段 is_deleted", safe_name)
                except Exception as exc:
                    logger.warning("为表 %s 添加字段 is_deleted 失败: %s", safe_name, exc)
            if "deleted_at" not in existing_cols:
                try:
                    database.execute(
                        f"ALTER TABLE {self._quoted_table_name(safe_name)} ADD COLUMN deleted_at DATETIME NULL COMMENT '逻辑删除时间'",
                        (),
                    )
                    logger.info("已为动态表 %s 补充字段 deleted_at", safe_name)
                except Exception as exc:
                    logger.warning("为表 %s 添加字段 deleted_at 失败: %s", safe_name, exc)
        except Exception as exc:
            logger.warning("查询表 %s 字段信息失败: %s", safe_name, exc)


    def get_message_table_name(self, session_type: str, session_id: int) -> str | None:
        self.ensure_message_registry_schema()
        row = database.fetch_one(
            """
            SELECT table_name
            FROM bot_message_session_registry
            WHERE session_type=%s AND session_id=%s
            """,
            (session_type, int(session_id)),
        )
        return str(row["table_name"]) if row and row.get("table_name") else None

    def list_registered_sessions(self, session_type: str, *, keyword: str = "") -> list[dict[str, Any]]:
        self.ensure_message_registry_schema()
        filters = ["session_type=%s"]
        params: list[Any] = [session_type]
        if keyword.strip():
            filters.append("(CAST(session_id AS CHAR) LIKE %s OR display_name LIKE %s)")
            like = f"%{keyword.strip()}%"
            params.extend([like, like])
        where_sql = f"WHERE {' AND '.join(filters)}"
        return database.fetch_all(
            f"""
            SELECT session_id, display_name, table_name, total_messages, last_message_id, last_message_at, updated_at
            FROM bot_message_session_registry
            {where_sql}
            ORDER BY last_message_at DESC, session_id DESC
            """,
            tuple(params),
        )

    def count_recent_messages(self, *, session_type: str, since: datetime, role: str | None = None) -> int:
        total = 0
        for registry in self.list_registered_sessions(session_type):
            table_name = self._safe_table_name(str(registry["table_name"]))
            sql = f"SELECT COUNT(*) AS total FROM {self._quoted_table_name(table_name)} WHERE created_at >= %s AND is_deleted = 0"
            params: tuple[Any, ...] = (since,)
            if role:
                sql += " AND role=%s"
                params = (since, role)
            row = database.fetch_one(sql, params)
            total += int(row["total"] or 0) if row else 0
        return total

    @staticmethod
    def _build_admin_message_filters(
        *,
        sender_user_id: int | None = None,
        role: str = "",
        keyword: str = "",
        start_at: str = "",
        end_at: str = "",
        is_reply: bool | None = None,
        is_tool: bool | None = None,
        is_deleted: bool | None = None,
    ) -> tuple[str, list[Any]]:
        filters: list[str] = []
        params: list[Any] = []
        if sender_user_id is not None:
            filters.append("sender_user_id=%s")
            params.append(sender_user_id)
        if role:
            filters.append("role=%s")
            params.append(role)
        if keyword.strip():
            filters.append("(content_text LIKE %s OR quoted_text LIKE %s OR tool_name LIKE %s)")
            like = f"%{keyword.strip()}%"
            params.extend([like, like, like])
        if start_at:
            filters.append("created_at >= %s")
            params.append(start_at)
        if end_at:
            filters.append("created_at <= %s")
            params.append(end_at)
        if is_reply is not None:
            filters.append("is_reply=%s")
            params.append(1 if is_reply else 0)
        if is_tool is True:
            filters.append("role=%s")
            params.append("tool")
        elif is_tool is False:
            filters.append("role<>%s")
            params.append("tool")
        if is_deleted is not None:
            filters.append("is_deleted=%s")
            params.append(1 if is_deleted else 0)
        where_sql = f" WHERE {' AND '.join(filters)}" if filters else ""
        return where_sql, params

    @staticmethod
    def _admin_message_columns(session_type: str) -> str:
        return (
            "id, platform_message_id, role, message_type, content_text, raw_message_json, "
            "sender_user_id, sender_nickname, "
            + ("sender_card, group_name, is_at_bot, " if session_type == "group" else "peer_nickname, ")
            + "is_reply, quoted_platform_message_id, quoted_role, quoted_sender_user_id, "
            "quoted_sender_nickname, quoted_text, tool_name, tool_args_json, model_name, created_at, "
            "is_deleted, deleted_at"
        )

    def _hydrate_admin_message_rows(
        self,
        rows: list[dict[str, Any]],
        *,
        session_type: str,
        session_id: int,
        display_name: str | None,
    ) -> list[dict[str, Any]]:
        for item in rows:
            if item.get("tool_args_json") is not None:
                item["tool_args_json"] = self._load_json_like(item["tool_args_json"], {})
            item["is_deleted"] = bool(item.get("is_deleted"))
            if item.get("deleted_at"):
                item["deleted_at"] = str(item["deleted_at"])
            if session_type == "group":
                item["group_id"] = int(session_id)
                item["group_name"] = item.get("group_name") or display_name
            else:
                item["peer_user_id"] = int(session_id)
                item["peer_nickname"] = item.get("peer_nickname") or display_name
        return rows

    def list_messages_for_admin(
        self,
        *,
        session_type: str,
        session_id: int,
        page: int,
        page_size: int,
        sender_user_id: int | None = None,
        role: str = "",
        keyword: str = "",
        start_at: str = "",
        end_at: str = "",
        is_reply: bool | None = None,
        is_tool: bool | None = None,
        is_deleted: bool | None = None,
    ) -> dict[str, Any]:
        table_name = self.get_message_table_name(session_type, session_id)
        safe_page = max(1, page)
        safe_page_size = max(1, min(page_size, 200))
        if not table_name:
            return {"items": [], "page": safe_page, "page_size": safe_page_size, "total": 0}
        where_sql, params = self._build_admin_message_filters(
            sender_user_id=sender_user_id,
            role=role,
            keyword=keyword,
            start_at=start_at,
            end_at=end_at,
            is_reply=is_reply,
            is_tool=is_tool,
            is_deleted=is_deleted,
        )
        registry = self._registry_row(SessionScope(session_type=session_type, session_id=int(session_id))) or {}
        columns = self._admin_message_columns(session_type)
        count_row = database.fetch_one(
            f"SELECT COUNT(*) AS total FROM {self._quoted_table_name(table_name)}{where_sql}",
            tuple(params),
        )
        rows = database.fetch_all(
            f"""
            SELECT {columns}
            FROM {self._quoted_table_name(table_name)}
            {where_sql}
            ORDER BY created_at DESC, id DESC
            LIMIT %s OFFSET %s
            """,
            tuple([*params, safe_page_size, (safe_page - 1) * safe_page_size]),
        )
        self._hydrate_admin_message_rows(
            rows,
            session_type=session_type,
            session_id=session_id,
            display_name=registry.get("display_name"),
        )
        return {
            "items": rows,
            "page": safe_page,
            "page_size": safe_page_size,
            "total": int(count_row["total"] or 0) if count_row else 0,
        }

    def export_messages_for_admin(
        self,
        *,
        session_type: str,
        session_id: int,
        sender_user_id: int | None = None,
        role: str = "",
        keyword: str = "",
        start_at: str = "",
        end_at: str = "",
        is_reply: bool | None = None,
        is_tool: bool | None = None,
        is_deleted: bool | None = None,
        order: str = "asc",
        max_rows: int = 50000,
    ) -> dict[str, Any]:
        scope = SessionScope(session_type=session_type, session_id=int(session_id))
        registry = self._registry_row(scope) or {}
        fallback_name = f"群聊 {session_id}" if session_type == "group" else f"QQ {session_id}"
        session_name = str(registry.get("display_name") or "").strip() or fallback_name
        table_name = self.get_message_table_name(session_type, session_id)
        if not table_name:
            return {
                "items": [],
                "total": 0,
                "exported": 0,
                "truncated": False,
                "session_name": session_name,
            }
        safe_limit = max(1, min(int(max_rows), 100000))
        direction = "DESC" if str(order).strip().lower() == "desc" else "ASC"
        where_sql, params = self._build_admin_message_filters(
            sender_user_id=sender_user_id,
            role=role,
            keyword=keyword,
            start_at=start_at,
            end_at=end_at,
            is_reply=is_reply,
            is_tool=is_tool,
            is_deleted=is_deleted,
        )
        columns = self._admin_message_columns(session_type)
        count_row = database.fetch_one(
            f"SELECT COUNT(*) AS total FROM {self._quoted_table_name(table_name)}{where_sql}",
            tuple(params),
        )
        total = int(count_row["total"] or 0) if count_row else 0
        if total == 0:
            return {
                "items": [],
                "total": 0,
                "exported": 0,
                "truncated": False,
                "session_name": session_name,
            }
        rows = database.fetch_all(
            f"""
            SELECT {columns}
            FROM {self._quoted_table_name(table_name)}
            {where_sql}
            ORDER BY created_at {direction}, id {direction}
            LIMIT %s
            """,
            tuple([*params, safe_limit]),
        )
        self._hydrate_admin_message_rows(
            rows,
            session_type=session_type,
            session_id=session_id,
            display_name=session_name,
        )
        return {
            "items": rows,
            "total": total,
            "exported": len(rows),
            "truncated": total > len(rows),
            "session_name": session_name,
        }

    def get_message_for_admin(
        self,
        *,
        session_type: str,
        session_id: int,
        message_id: int,
    ) -> dict[str, Any] | None:
        table_name = self.get_message_table_name(session_type, session_id)
        if not table_name:
            return None
        columns = (
            "id, platform_message_id, role, message_type, content_text, raw_message_json, "
            "sender_user_id, sender_nickname, "
            + ("sender_card, group_name, is_at_bot, " if session_type == "group" else "peer_nickname, ")
            + "is_reply, quoted_platform_message_id, quoted_role, quoted_sender_user_id, "
            "quoted_sender_nickname, quoted_text, tool_name, tool_args_json, model_name, created_at, "
            "is_deleted, deleted_at"
        )
        row = database.fetch_one(
            f"""
            SELECT {columns}
            FROM {self._quoted_table_name(table_name)}
            WHERE id=%s
            LIMIT 1
            """,
            (int(message_id),),
        )
        if not row:
            return None
        if row.get("tool_args_json") is not None:
            row["tool_args_json"] = self._load_json_like(row["tool_args_json"], {})
        row["is_deleted"] = bool(row.get("is_deleted"))
        if row.get("deleted_at"):
            row["deleted_at"] = str(row["deleted_at"])
        if session_type == "group":
            row["group_id"] = int(session_id)
        else:
            row["peer_user_id"] = int(session_id)
        return row

    def update_message_for_admin(
        self,
        *,
        session_type: str,
        session_id: int,
        message_id: int,
        payload: dict[str, Any],
    ) -> dict[str, Any] | None:
        table_name = self.get_message_table_name(session_type, session_id)
        if not table_name:
            return None
        updates: list[str] = []
        params: list[Any] = []
        allowed_fields = [
            "sender_user_id",
            "sender_nickname",
            "role",
            "message_type",
            "content_text",
            "tool_name",
            "model_name",
        ]
        if session_type == "group":
            allowed_fields.extend(["sender_card", "group_name", "is_at_bot"])
        else:
            allowed_fields.append("peer_nickname")
        for field in allowed_fields:
            if field not in payload:
                continue
            value = payload[field]
            if field in {"sender_user_id"} and value is not None:
                value = int(value)
            if field == "is_at_bot":
                value = 1 if bool(value) else 0
            updates.append(f"{field}=%s")
            params.append(value)
        if "tool_args_json" in payload:
            updates.append("tool_args_json=%s")
            params.append(dumps_json(payload["tool_args_json"]) if payload["tool_args_json"] is not None else None)
        if "quoted_text" in payload:
            updates.append("quoted_text=%s")
            params.append(payload["quoted_text"])
        if "is_reply" in payload:
            updates.append("is_reply=%s")
            params.append(1 if bool(payload["is_reply"]) else 0)
        if not updates:
            return self.get_message_for_admin(
                session_type=session_type,
                session_id=session_id,
                message_id=message_id,
            )
        params.append(int(message_id))
        affected = database.execute(
            f"UPDATE {self._quoted_table_name(table_name)} SET {', '.join(updates)} WHERE id=%s",
            tuple(params),
        )
        if affected == 0:
            return None
        return self.get_message_for_admin(
            session_type=session_type,
            session_id=session_id,
            message_id=message_id,
        )

    def delete_messages_for_admin(
        self,
        *,
        session_type: str,
        session_id: int,
        message_ids: list[int],
    ) -> int:
        table_name = self.get_message_table_name(session_type, session_id)
        unique_ids = sorted({int(message_id) for message_id in message_ids if message_id is not None})
        if not table_name or not unique_ids:
            return 0
        placeholders = ", ".join(["%s"] * len(unique_ids))
        affected = database.execute(
            f"UPDATE {self._quoted_table_name(table_name)} SET is_deleted=1, deleted_at=CURRENT_TIMESTAMP WHERE id IN ({placeholders}) AND is_deleted=0",
            tuple(unique_ids),
        )
        if affected:
            scope = SessionScope(session_type=session_type, session_id=int(session_id))
            self._refresh_or_clear_last_message_state(scope)
        return int(affected)

    def restore_messages_for_admin(
        self,
        *,
        session_type: str,
        session_id: int,
        message_ids: list[int],
    ) -> int:
        table_name = self.get_message_table_name(session_type, session_id)
        unique_ids = sorted({int(message_id) for message_id in message_ids if message_id is not None})
        if not table_name or not unique_ids:
            return 0
        placeholders = ", ".join(["%s"] * len(unique_ids))
        affected = database.execute(
            f"UPDATE {self._quoted_table_name(table_name)} SET is_deleted=0, deleted_at=NULL WHERE id IN ({placeholders}) AND is_deleted=1",
            tuple(unique_ids),
        )
        if affected:
            scope = SessionScope(session_type=session_type, session_id=int(session_id))
            self._refresh_or_clear_last_message_state(scope)
        return int(affected)

    def clear_session_for_admin(
        self,
        *,
        session_type: str,
        session_id: int,
    ) -> int:
        scope = SessionScope(session_type=session_type, session_id=int(session_id))
        table_name = self.get_message_table_name(session_type, session_id)
        summary_table, summary_key = self._summary_table(scope)
        state_table, state_key = self._state_table(scope)
        deleted_count = 0
        if table_name:
            row = database.fetch_one(
                f"SELECT COUNT(*) AS total FROM {self._quoted_table_name(table_name)} WHERE is_deleted=0",
                (),
            )
            deleted_count = int(row["total"] or 0) if row else 0
            database.execute(
                f"UPDATE {self._quoted_table_name(table_name)} SET is_deleted=1, deleted_at=CURRENT_TIMESTAMP WHERE is_deleted=0",
                (),
            )
        database.execute(f"UPDATE {summary_table} SET is_active=0 WHERE {summary_key}=%s", (scope.session_id,))
        database.execute(
            f"""
            UPDATE {state_table}
            SET last_message_id=NULL, last_summary_message_id=NULL, summary_version=0, summary_cooldown_until=NULL
            WHERE {state_key}=%s
            """,
            (scope.session_id,),
        )
        self._refresh_or_clear_last_message_state(scope)
        return deleted_count

    def delete_session_for_admin(
        self,
        *,
        session_type: str,
        session_id: int,
    ) -> dict[str, Any]:
        scope = SessionScope(session_type=session_type, session_id=int(session_id))
        table_name = self.get_message_table_name(session_type, session_id) or self._compose_message_table_name(scope)
        summary_table, summary_key = self._summary_table(scope)
        state_table, state_key = self._state_table(scope)

        message_count = 0
        if self._dynamic_table_exists(table_name):
            row = database.fetch_one(
                f"SELECT COUNT(*) AS total FROM {self._quoted_table_name(table_name)}",
                (),
            )
            message_count = int(row["total"] or 0) if row else 0
            database.execute(f"DROP TABLE IF EXISTS {self._quoted_table_name(table_name)}", ())
            self._known_tables.discard(self._safe_table_name(table_name))

        database.execute(
            "DELETE FROM bot_message_session_registry WHERE session_type=%s AND session_id=%s",
            (session_type, int(session_id)),
        )
        database.execute(
            "DELETE FROM bot_ai_call_log WHERE session_type=%s AND session_id=%s",
            (session_type, int(session_id)),
        )
        if session_type == "group":
            database.execute("DELETE FROM bot_group_config WHERE group_id=%s", (scope.session_id,))
        else:
            database.execute("DELETE FROM bot_private_config WHERE user_id=%s", (scope.session_id,))
        database.execute(f"DELETE FROM {summary_table} WHERE {summary_key}=%s", (scope.session_id,))
        database.execute(f"DELETE FROM {state_table} WHERE {state_key}=%s", (scope.session_id,))
        return {
            "deleted": True,
            "session_type": session_type,
            "session_id": int(session_id),
            "message_count": message_count,
            "table_name": table_name,
        }

    @staticmethod
    def _summary_table(scope: SessionScope) -> tuple[str, str]:
        if scope.session_type == "group":
            return "bot_group_summary", "group_id"
        return "bot_private_summary", "peer_user_id"

    @staticmethod
    def _state_table(scope: SessionScope) -> tuple[str, str]:
        if scope.session_type == "group":
            return "bot_group_session_state", "group_id"
        return "bot_private_session_state", "user_id"

    def _ensure_session_config(self, scope: SessionScope, event: Event) -> None:
        default_reply_rate = runtime_config_store.get_int("default_reply_rate", settings.default_reply_rate)
        if scope.session_type == "group":
            database.execute(
                """
                INSERT INTO bot_group_config(group_id, group_name, reply_rate, is_sleeping, enable_ai, enable_summary)
                VALUES(%s, %s, %s, 0, 1, 1)
                ON DUPLICATE KEY UPDATE
                    group_name=COALESCE(NULLIF(VALUES(group_name), ''), group_name)
                """,
                (
                    scope.session_id,
                    self._get_group_name(event),
                    int(default_reply_rate),
                ),
            )
            return
        database.execute(
            """
            INSERT INTO bot_private_config(user_id, user_nickname, reply_rate, is_sleeping, enable_ai, enable_summary)
            VALUES(%s, %s, %s, 0, 1, 1)
            ON DUPLICATE KEY UPDATE
                user_nickname=COALESCE(NULLIF(VALUES(user_nickname), ''), user_nickname)
            """,
            (
                scope.session_id,
                self._get_user_nickname(event),
                int(default_reply_rate),
            ),
        )

    def _get_config_row(self, scope: SessionScope) -> dict[str, Any] | None:
        if scope.session_type == "group":
            return database.fetch_one(
                "SELECT * FROM bot_group_config WHERE group_id=%s",
                (scope.session_id,),
            )
        return database.fetch_one(
            "SELECT * FROM bot_private_config WHERE user_id=%s",
            (scope.session_id,),
        )

    def _insert_message_row(
        self, scope: SessionScope, row: tuple[Any, ...], *, display_name: str | None,
        delivery: tuple[str, int] | None = None,
    ) -> int:
        table_name = self._message_table(scope, create=True, display_name=display_name)
        if scope.session_type == "group":
            sql = f"""
                INSERT INTO {self._quoted_table_name(table_name)}(
                    platform_message_id, group_name, sender_user_id, sender_nickname, sender_card,
                    role, message_type, content_text, raw_message_json, is_at_bot, is_reply,
                    quoted_platform_message_id, quoted_role, quoted_sender_user_id, quoted_sender_nickname,
                    quoted_text, tool_name, tool_args_json, model_name, created_at
                ) VALUES(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """
        else:
            sql = f"""
                INSERT INTO {self._quoted_table_name(table_name)}(
                    platform_message_id, peer_nickname, sender_user_id, sender_nickname,
                    role, message_type, content_text, raw_message_json, is_reply,
                    quoted_platform_message_id, quoted_role, quoted_sender_user_id, quoted_sender_nickname,
                    quoted_text, tool_name, tool_args_json, model_name, created_at
                ) VALUES(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """
        # DDL above must complete before BEGIN. The registry counts physical rows,
        # including soft-deleted messages, as it did with COUNT(*).
        state_table, state_key = self._state_table(scope)
        with database.transaction() as cursor:
            cursor.execute(sql, row)
            row_id = int(cursor.lastrowid)
            cursor.execute(
                f"""INSERT INTO {state_table}({state_key}, last_message_id) VALUES(%s, %s)
                    ON DUPLICATE KEY UPDATE last_message_id=GREATEST(
                        COALESCE(last_message_id, 0), VALUES(last_message_id))""",
                (scope.session_id, row_id),
            )
            cursor.execute(
                """UPDATE bot_message_session_registry
                   SET total_messages=total_messages+1,
                       last_message_id=GREATEST(COALESCE(last_message_id, 0), %s),
                       last_message_at=GREATEST(COALESCE(last_message_at, %s), %s),
                       display_name=COALESCE(NULLIF(%s, ''), display_name)
                   WHERE session_type=%s AND session_id=%s AND table_name=%s""",
                (row_id, row[-1], row[-1], display_name, scope.session_type, scope.session_id, table_name),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("message registry changed during insert")
            if delivery is not None:
                cursor.execute(
                    """UPDATE bot_reply_delivery SET status='confirmed', platform_message_id=%s
                       WHERE reply_id=%s AND chunk_index=%s AND status='pending'""",
                    (row[0], *delivery),
                )
                if cursor.rowcount != 1:
                    raise RuntimeError("delivery is no longer pending")
        return row_id

    def _build_user_message_row(
        self,
        event: Event,
        scope: SessionScope,
        content: str,
        *,
        is_at_bot: bool,
    ) -> tuple[Any, ...]:
        reply_meta = self._extract_reply_metadata(event, scope)
        platform_message_id = str(getattr(event, "message_id", "") or "") or None
        sender_user_id = int(getattr(event, "user_id", 0) or 0) or None
        sender_nickname = self._get_user_nickname(event)
        sender_card = self._get_user_card(event)
        raw_message_json = dumps_json(
            {
                "message_id": getattr(event, "message_id", None),
                "raw_message": str(getattr(event, "message", "")),
                "plain_text": str(getattr(event, "get_plaintext", lambda: "")() or ""),
            }
        )
        message_type = self._detect_message_type(content)
        created_at = datetime.now()
        if scope.session_type == "group":
            return (
                platform_message_id,
                self._get_group_name(event),
                sender_user_id,
                sender_nickname,
                sender_card,
                "user",
                message_type,
                content,
                raw_message_json,
                1 if is_at_bot else 0,
                1 if reply_meta["quoted_platform_message_id"] else 0,
                reply_meta["quoted_platform_message_id"],
                reply_meta["quoted_role"],
                reply_meta["quoted_sender_user_id"],
                reply_meta["quoted_sender_nickname"],
                reply_meta["quoted_text"],
                None,
                None,
                None,
                created_at,
            )
        return (
            platform_message_id,
            self._get_user_nickname(event),
            sender_user_id,
            sender_nickname,
            "user",
            message_type,
            content,
            raw_message_json,
            1 if reply_meta["quoted_platform_message_id"] else 0,
            reply_meta["quoted_platform_message_id"],
            reply_meta["quoted_role"],
            reply_meta["quoted_sender_user_id"],
            reply_meta["quoted_sender_nickname"],
            reply_meta["quoted_text"],
            None,
            None,
            None,
            created_at,
        )

    def _build_assistant_message_row(
        self,
        event: Event,
        scope: SessionScope,
        content: str,
        *,
        model_name: str | None,
        platform_message_id: str | None,
        reply_to_message_id: str | None = None,
        sender_user_id: int | None = None,
        sender_nickname: str | None = None,
        sender_card: str | None = None,
    ) -> tuple[Any, ...]:
        created_at = datetime.now()
        message_type = self._detect_message_type(content)
        quoted_platform_id = str(reply_to_message_id).strip() if reply_to_message_id else None
        quoted_role = None
        quoted_sender_user_id = None
        quoted_sender_nickname = None
        quoted_text = None
        norm_sender_uid = int(sender_user_id) if sender_user_id not in {None, ""} else None
        norm_sender_nick = normalize_bot_display_name(sender_nickname) or None
        norm_sender_card = normalize_bot_display_name(sender_card) or None
        if quoted_platform_id:
            db_row = self._find_message_by_platform_id(scope, quoted_platform_id)
            if db_row:
                quoted_role = db_row.get("role")
                quoted_sender_user_id = db_row.get("sender_user_id")
                if quoted_role == "assistant":
                    quoted_sender_nickname = (
                        normalize_bot_display_name(db_row.get("sender_card"))
                        or normalize_bot_display_name(db_row.get("sender_nickname"))
                        or norm_sender_card
                        or norm_sender_nick
                        or None
                    )
                else:
                    quoted_sender_nickname = (
                        normalize_display_name(db_row.get("sender_card"))
                        or normalize_display_name(db_row.get("sender_nickname"))
                        or None
                    )
                quoted_text = db_row.get("content_text")
        is_reply = 1 if quoted_platform_id else 0
        if scope.session_type == "group":
            return (
                platform_message_id,
                self._get_group_name(event),
                norm_sender_uid,
                norm_sender_nick,
                norm_sender_card,
                "assistant",
                message_type,
                content,
                None,
                0,
                is_reply,
                quoted_platform_id,
                quoted_role,
                quoted_sender_user_id,
                quoted_sender_nickname,
                quoted_text,
                None,
                None,
                model_name,
                created_at,
            )
        return (
            platform_message_id,
            self._get_user_nickname(event),
            norm_sender_uid,
            norm_sender_nick,
            "assistant",
            message_type,
            content,
            None,
            is_reply,
            quoted_platform_id,
            quoted_role,
            quoted_sender_user_id,
            quoted_sender_nickname,
            quoted_text,
            None,
            None,
            model_name,
            created_at,
        )

    def _build_tool_message_row(
        self,
        event: Event,
        scope: SessionScope,
        *,
        tool_name: str,
        tool_args: dict[str, Any] | None,
        tool_result: dict[str, Any],
    ) -> tuple[Any, ...]:
        created_at = datetime.now()
        content = dumps_json(tool_result)
        tool_args_json = dumps_json(tool_args or {})
        if scope.session_type == "group":
            return (
                None,
                self._get_group_name(event),
                None,
                None,
                None,
                "tool",
                "tool",
                content,
                None,
                0,
                0,
                None,
                None,
                None,
                None,
                None,
                tool_name,
                tool_args_json,
                None,
                created_at,
            )
        return (
            None,
            self._get_user_nickname(event),
            None,
            None,
            "tool",
            "tool",
            content,
            None,
            0,
            None,
            None,
            None,
            None,
            None,
            tool_name,
            tool_args_json,
            None,
            created_at,
        )

    def _refresh_or_clear_last_message_state(self, scope: SessionScope) -> None:
        state_table, state_key = self._state_table(scope)
        database.execute(
            f"""INSERT INTO {state_table}({state_key}, last_message_id) VALUES(%s, %s)
                ON DUPLICATE KEY UPDATE last_message_id=VALUES(last_message_id)""",
            (scope.session_id, self._get_last_message_id(scope)),
        )

    def _get_last_message_id(self, scope: SessionScope) -> int | None:
        table_name = self._message_table(scope)
        if not table_name:
            return None
        row = database.fetch_one(
            f"SELECT MAX(id) AS last_id FROM {self._quoted_table_name(table_name)} WHERE is_deleted = 0",
            (),
        )
        if not row or row.get("last_id") is None:
            return None
        return int(row["last_id"])

    @staticmethod
    def _detect_message_type(content: str) -> str:
        has_image = "[图片" in content
        has_text = bool(re.sub(r"\[图片:[^\]]+\]|\[图片\]", "", content).strip())
        if has_image and has_text:
            return "mixed"
        if has_image:
            return "image"
        return "text"

    def _extract_reply_metadata(self, event: Event, scope: SessionScope) -> dict[str, Any]:
        reply_obj = getattr(event, "reply", None)
        if not reply_obj:
            return {
                "quoted_platform_message_id": None,
                "quoted_role": None,
                "quoted_sender_user_id": None,
                "quoted_sender_nickname": None,
                "quoted_text": None,
            }
        is_dict = isinstance(reply_obj, dict)
        sender = (reply_obj.get("sender") if is_dict else getattr(reply_obj, "sender", None)) or {}
        sender_user_id = getattr(sender, "user_id", None) if not isinstance(sender, dict) else sender.get("user_id")
        raw_card = getattr(sender, "card", None) if not isinstance(sender, dict) else sender.get("card")
        raw_nick = getattr(sender, "nickname", None) if not isinstance(sender, dict) else sender.get("nickname")
        is_quoted_bot = bool(
            sender_user_id and str(sender_user_id) == str(getattr(event, "self_id", None))
        )
        sender_nickname = (
            (normalize_bot_display_name(raw_card) or normalize_bot_display_name(raw_nick))
            if is_quoted_bot
            else (normalize_display_name(raw_card) or normalize_display_name(raw_nick))
        )
        quoted_text = str(
            (reply_obj.get("message") if is_dict else getattr(reply_obj, "message", ""))
            or (reply_obj.get("raw_message") if is_dict else getattr(reply_obj, "raw_message", ""))
            or ""
        ).strip() or None
        if quoted_text:
            quoted_text = re.sub(r"\[CQ:[^\]]+\]", "[CQ消息]", quoted_text)
        result = {
            "quoted_platform_message_id": str(
                (reply_obj.get("message_id") if is_dict else getattr(reply_obj, "message_id", None))
                or (reply_obj.get("id") if is_dict else getattr(reply_obj, "id", None))
                or ""
            )
            or None,
            "quoted_role": "assistant" if is_quoted_bot else "user",
            "quoted_sender_user_id": int(sender_user_id) if sender_user_id else None,
            "quoted_sender_nickname": sender_nickname or None,
            "quoted_text": quoted_text,
        }
        quoted_platform_message_id = result["quoted_platform_message_id"]
        if quoted_platform_message_id:
            db_row = self._find_message_by_platform_id(scope, quoted_platform_message_id)
            if db_row:
                result["quoted_role"] = db_row.get("role") or result["quoted_role"]
                result["quoted_sender_user_id"] = (
                    db_row.get("sender_user_id") or result["quoted_sender_user_id"]
                )
                if result["quoted_role"] == "assistant":
                    result["quoted_sender_nickname"] = (
                        normalize_bot_display_name(db_row.get("sender_card"))
                        or normalize_bot_display_name(db_row.get("sender_nickname"))
                        or normalize_bot_display_name(result["quoted_sender_nickname"])
                        or None
                    )
                else:
                    result["quoted_sender_nickname"] = (
                        normalize_display_name(db_row.get("sender_card"))
                        or normalize_display_name(db_row.get("sender_nickname"))
                        or result["quoted_sender_nickname"]
                    )
                result["quoted_text"] = db_row.get("content_text") or result["quoted_text"]
        if result["quoted_role"] == "assistant" and not result["quoted_sender_nickname"]:
            lookup_uid = result["quoted_sender_user_id"] or getattr(event, "self_id", None)
            if lookup_uid:
                result["quoted_sender_nickname"] = (
                    normalize_bot_display_name(
                        self.get_latest_sender_display_name(
                            session_type=scope.session_type,
                            session_id=scope.session_id,
                            user_id=int(lookup_uid),
                        )
                    )
                    or None
                )
        return result

    def _find_message_by_platform_id(
        self,
        scope: SessionScope,
        platform_message_id: str,
    ) -> dict[str, Any] | None:
        table_name = self._message_table(scope)
        if not table_name:
            return None
        columns = "role, sender_user_id, sender_nickname, content_text"
        if scope.session_type == "group":
            columns = "role, sender_user_id, sender_nickname, sender_card, content_text"
        return database.fetch_one(
            f"""
            SELECT {columns}
            FROM {self._quoted_table_name(table_name)}
            WHERE platform_message_id=%s AND is_deleted=0
            LIMIT 1
            """,
            (platform_message_id,),
        )

    def _message_table(
        self,
        scope: SessionScope,
        *,
        create: bool = False,
        display_name: str | None = None,
    ) -> str | None:
        registry = self._registry_row(scope)
        if registry and registry.get("table_name"):
            table_name = self._safe_table_name(str(registry["table_name"]))
            if create:
                self._ensure_dynamic_message_table(scope, table_name)
            return table_name
        fallback_table_name = self._compose_message_table_name(scope)
        if not create:
            return fallback_table_name if self._dynamic_table_exists(fallback_table_name) else None
        self._ensure_dynamic_message_table(scope, fallback_table_name)
        self._register_message_table(scope, display_name=display_name, table_name=fallback_table_name)
        return fallback_table_name

    def _registry_row(self, scope: SessionScope) -> dict[str, Any] | None:
        self.ensure_message_registry_schema()
        return database.fetch_one(
            """
            SELECT session_type, session_id, table_name, display_name, total_messages, last_message_id, last_message_at
            FROM bot_message_session_registry
            WHERE session_type=%s AND session_id=%s
            """,
            (scope.session_type, scope.session_id),
        )

    def _ensure_dynamic_message_table(self, scope: SessionScope, table_name: str) -> None:
        self.ensure_message_registry_schema()
        safe_name = self._safe_table_name(table_name)
        if safe_name in self._known_tables:
            return
        with self._schema_lock:
            if safe_name in self._known_tables:
                return
            if scope.session_type == "group":
                database.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {self._quoted_table_name(safe_name)} (
                        id BIGINT NOT NULL AUTO_INCREMENT COMMENT '主键',
                        platform_message_id VARCHAR(64) NULL COMMENT '平台原始消息ID',
                        group_name VARCHAR(255) NULL COMMENT '群昵称',
                        sender_user_id BIGINT NULL COMMENT '发送者QQ',
                        sender_nickname VARCHAR(255) NULL COMMENT '发送者昵称',
                        sender_card VARCHAR(255) NULL COMMENT '发送者群昵称',
                        role VARCHAR(16) NOT NULL COMMENT '消息角色：user/assistant/system/tool',
                        message_type VARCHAR(32) NOT NULL DEFAULT 'text' COMMENT '消息类型：text/image/mixed/tool',
                        content_text LONGTEXT NOT NULL COMMENT '标准化后的消息文本',
                        raw_message_json LONGTEXT NULL COMMENT '原始消息 JSON',
                        is_at_bot TINYINT(1) NOT NULL DEFAULT 0 COMMENT '是否@机器人',
                        is_reply TINYINT(1) NOT NULL DEFAULT 0 COMMENT '是否为引用消息',
                        quoted_platform_message_id VARCHAR(64) NULL COMMENT '被引用的平台消息ID',
                        quoted_role VARCHAR(16) NULL COMMENT '被引用消息角色',
                        quoted_sender_user_id BIGINT NULL COMMENT '被引用消息发送者QQ',
                        quoted_sender_nickname VARCHAR(255) NULL COMMENT '被引用消息发送者昵称',
                        quoted_text LONGTEXT NULL COMMENT '被引用消息文本',
                        tool_name VARCHAR(64) NULL COMMENT '工具名称',
                        tool_args_json JSON NULL COMMENT '工具参数',
                        model_name VARCHAR(128) NULL COMMENT '本条消息使用的模型',
                        is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '是否逻辑删除',
                        deleted_at DATETIME NULL COMMENT '逻辑删除时间',
                        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '消息时间',
                        PRIMARY KEY (id),
                        UNIQUE KEY uk_platform_message (platform_message_id),
                        KEY idx_message_time (created_at),
                        KEY idx_deleted_time (is_deleted, created_at),
                        KEY idx_sender_time (sender_user_id, created_at),
                        KEY idx_role_time (role, created_at)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='群聊动态消息表'
                    """,
                    (),
                )
            else:
                database.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {self._quoted_table_name(safe_name)} (
                        id BIGINT NOT NULL AUTO_INCREMENT COMMENT '主键',
                        platform_message_id VARCHAR(64) NULL COMMENT '平台原始消息ID',
                        peer_nickname VARCHAR(255) NULL COMMENT '私聊对端昵称',
                        sender_user_id BIGINT NULL COMMENT '发送方QQ',
                        sender_nickname VARCHAR(255) NULL COMMENT '发送方昵称',
                        role VARCHAR(16) NOT NULL COMMENT '消息角色：user/assistant/system/tool',
                        message_type VARCHAR(32) NOT NULL DEFAULT 'text' COMMENT '消息类型：text/image/mixed/tool',
                        content_text LONGTEXT NOT NULL COMMENT '标准化后的消息文本',
                        raw_message_json LONGTEXT NULL COMMENT '原始消息 JSON',
                        is_reply TINYINT(1) NOT NULL DEFAULT 0 COMMENT '是否为引用消息',
                        quoted_platform_message_id VARCHAR(64) NULL COMMENT '被引用的平台消息ID',
                        quoted_role VARCHAR(16) NULL COMMENT '被引用消息角色',
                        quoted_sender_user_id BIGINT NULL COMMENT '被引用消息发送者QQ',
                        quoted_sender_nickname VARCHAR(255) NULL COMMENT '被引用消息发送者昵称',
                        quoted_text LONGTEXT NULL COMMENT '被引用消息文本',
                        tool_name VARCHAR(64) NULL COMMENT '工具名称',
                        tool_args_json JSON NULL COMMENT '工具参数',
                        model_name VARCHAR(128) NULL COMMENT '本条消息使用的模型',
                        is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '是否逻辑删除',
                        deleted_at DATETIME NULL COMMENT '逻辑删除时间',
                        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '消息时间',
                        PRIMARY KEY (id),
                        UNIQUE KEY uk_platform_message (platform_message_id),
                        KEY idx_message_time (created_at),
                        KEY idx_deleted_time (is_deleted, created_at),
                        KEY idx_sender_time (sender_user_id, created_at),
                        KEY idx_role_time (role, created_at)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='私聊动态消息表'
                    """,
                    (),
                )
            self._ensure_table_columns_exist(safe_name)
            self._known_tables.add(safe_name)

    def _register_message_table(
        self, scope: SessionScope, *, display_name: str | None, table_name: str,
    ) -> None:
        # Bootstrap an unregistered legacy table once. A concurrent registrar may
        # already have started appending messages, so never overwrite its count.
        stats = database.fetch_one(
            f"""
            SELECT COUNT(*) AS total_messages, MAX(id) AS last_message_id, MAX(created_at) AS last_message_at
            FROM {self._quoted_table_name(table_name)}
            """,
            (),
        ) or {}
        final_display_name = display_name or str(scope.session_id)
        database.execute(
            """
            INSERT INTO bot_message_session_registry(
                session_type, session_id, table_name, display_name, total_messages, last_message_id, last_message_at
            ) VALUES(%s, %s, %s, %s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE table_name=table_name
            """,
            (
                scope.session_type,
                scope.session_id,
                table_name,
                final_display_name,
                int(stats.get("total_messages") or 0),
                stats.get("last_message_id"),
                stats.get("last_message_at"),
            ),
        )

    def _dynamic_table_exists(self, table_name: str) -> bool:
        safe_name = self._safe_table_name(table_name)
        if safe_name in self._known_tables:
            return True
        row = database.fetch_one(
            """
            SELECT COUNT(*) AS total
            FROM information_schema.tables
            WHERE table_schema = DATABASE() AND table_name = %s
            """,
            (safe_name,),
        )
        exists = bool(row and int(row.get("total") or 0) > 0)
        if exists:
            self._known_tables.add(safe_name)
        return exists

    @staticmethod
    def _compose_message_table_name(scope: SessionScope) -> str:
        prefix = "bot_group_message_" if scope.session_type == "group" else "bot_private_message_"
        return f"{prefix}{scope.session_id}"

    @staticmethod
    def _safe_table_name(name: str) -> str:
        if not _SAFE_TABLE_NAME_RE.fullmatch(name):
            raise ValueError(f"非法表名: {name}")
        return name

    @classmethod
    def _quoted_table_name(cls, name: str) -> str:
        return f"`{cls._safe_table_name(name)}`"

    @staticmethod
    def _datetime_to_timestamp(value: Any) -> int:
        if value is None:
            return 0
        if isinstance(value, datetime):
            return int(value.timestamp())
        if isinstance(value, str):
            try:
                return int(datetime.fromisoformat(value).timestamp())
            except Exception:
                return 0
        return 0

    @staticmethod
    def _load_json_like(raw: Any, default: Any) -> Any:
        if raw is None:
            return default
        if isinstance(raw, (dict, list)):
            return raw
        try:
            return json.loads(str(raw))
        except Exception:
            return default

    @staticmethod
    def _get_user_nickname(event: Event) -> str | None:
        sender = getattr(event, "sender", None)
        return (
            getattr(sender, "nickname", None)
            or getattr(sender, "card", None)
            or str(getattr(event, "user_id", "")) or None
        )

    @staticmethod
    def _get_user_card(event: Event) -> str | None:
        sender = getattr(event, "sender", None)
        return getattr(sender, "card", None) or getattr(sender, "nickname", None) or None

    @staticmethod
    def _get_group_name(event: Event) -> str | None:
        return getattr(event, "group_name", None) or None

    def _scope_display_name(self, scope: SessionScope, event: Event) -> str:
        if scope.session_type == "group":
            return self._get_group_name(event) or f"群聊 {scope.session_id}"
        return self._get_user_nickname(event) or f"QQ {scope.session_id}"


session_store = SessionStore()
