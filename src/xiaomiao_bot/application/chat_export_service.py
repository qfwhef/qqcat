"""Chat history export service (CSV / JSON / Markdown)."""

from __future__ import annotations

import csv
import io
import json
import re
import shlex
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..infrastructure.session_store import SessionStore

ALLOWED_EXPORT_FORMATS = {"md", "csv", "json"}
FORMAT_ALIASES = {
    "md": "md",
    "markdown": "md",
    "csv": "csv",
    "json": "json",
}
FORMAT_MEDIA_TYPES = {
    "md": "text/markdown; charset=utf-8",
    "csv": "text/csv; charset=utf-8",
    "json": "application/json; charset=utf-8",
}

_DATETIME_PATTERNS: tuple[tuple[str, bool], ...] = (
    ("%Y-%m-%d %H:%M:%S", False),
    ("%Y-%m-%d %H:%M", False),
    ("%Y-%m-%d", True),
    ("%Y/%m/%d %H:%M:%S", False),
    ("%Y/%m/%d %H:%M", False),
    ("%Y/%m/%d", True),
)
_RELATIVE_DURATION_RE = re.compile(r"^(\d+)([hd])$", re.IGNORECASE)
_SESSION_TARGET_RE = re.compile(r"^(group|private|群|私聊):(\d+)$", re.IGNORECASE)
_FILENAME_UNSAFE_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


@dataclass(slots=True)
class ExportedChatFile:
    """Rendered chat export file with metadata."""

    filename: str
    ascii_filename: str
    media_type: str
    export_format: str
    content_bytes: bytes
    session_type: str
    session_id: int
    session_name: str
    total_matched: int
    exported_count: int
    truncated: bool
    start_at: str
    end_at: str


class ChatExportService:
    """Export chat history for a session within a specified time range."""

    DEFAULT_ADMIN_MAX_ROWS = 50000
    DEFAULT_COMMAND_MAX_ROWS = 10000

    def __init__(self, session_store: SessionStore) -> None:
        self.session_store = session_store

    @staticmethod
    def normalize_format(raw: str | None, *, default: str = "md") -> str:
        text = str(raw or "").strip().lower()
        if not text:
            return default
        fmt = FORMAT_ALIASES.get(text)
        if not fmt:
            raise ValueError("导出格式仅支持 md、csv、json")
        return fmt

    @staticmethod
    def normalize_order(raw: str | None, *, default: str = "asc") -> str:
        text = str(raw or "").strip().lower()
        if not text:
            return default
        if text not in {"asc", "desc"}:
            raise ValueError("排序方式仅支持 asc 或 desc")
        return text

    @staticmethod
    def normalize_datetime_bound(value: str | None, *, is_end: bool = False) -> str:
        text = str(value or "").strip()
        if not text:
            return ""
        normalized = text.replace("T", " ").replace("t", " ")
        normalized = re.sub(r"\s+", " ", normalized)
        for fmt, is_date_only in _DATETIME_PATTERNS:
            try:
                dt = datetime.strptime(normalized, fmt)
            except ValueError:
                continue
            if is_date_only:
                if is_end:
                    dt = dt.replace(hour=23, minute=59, second=59)
                else:
                    dt = dt.replace(hour=0, minute=0, second=0)
            elif fmt.endswith("%M") and is_end:
                dt = dt.replace(second=59)
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        raise ValueError(
            f"时间格式无效：{text}（支持 YYYY-MM-DD、YYYY-MM-DD HH:MM 或 YYYY-MM-DD HH:MM:SS）"
        )

    def export_messages(
        self,
        *,
        session_type: str,
        session_id: int,
        export_format: str = "md",
        start_at: str = "",
        end_at: str = "",
        sender_user_id: int | None = None,
        role: str = "",
        keyword: str = "",
        is_reply: bool | None = None,
        is_tool: bool | None = None,
        is_deleted: bool | None = False,
        order: str = "asc",
        max_rows: int = DEFAULT_ADMIN_MAX_ROWS,
    ) -> ExportedChatFile:
        if session_type not in {"group", "private"}:
            raise ValueError("会话类型仅支持 group 或 private")
        fmt = self.normalize_format(export_format)
        safe_order = self.normalize_order(order)
        norm_start = self.normalize_datetime_bound(start_at, is_end=False)
        norm_end = self.normalize_datetime_bound(end_at, is_end=True)
        if norm_start and norm_end and norm_start > norm_end:
            raise ValueError("开始时间不能晚于结束时间")

        result = self.session_store.export_messages_for_admin(
            session_type=session_type,
            session_id=int(session_id),
            sender_user_id=sender_user_id,
            role=role,
            keyword=keyword,
            start_at=norm_start,
            end_at=norm_end,
            is_reply=is_reply,
            is_tool=is_tool,
            is_deleted=is_deleted,
            order=safe_order,
            max_rows=max_rows,
        )
        items: list[dict[str, Any]] = result["items"]
        total = int(result["total"])
        exported = int(result["exported"])
        truncated = bool(result["truncated"])
        session_name = str(result["session_name"])
        if total == 0 or not items:
            raise LookupError("指定时间段内没有符合条件的聊天记录")

        exported_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        meta = {
            "exported_at": exported_at,
            "session_type": session_type,
            "session_id": int(session_id),
            "session_name": session_name,
            "start_at": norm_start,
            "end_at": norm_end,
            "order": safe_order,
            "filters": {
                "sender_user_id": sender_user_id,
                "role": role or None,
                "keyword": keyword.strip() or None,
                "is_reply": is_reply,
                "is_tool": is_tool,
                "is_deleted": is_deleted,
            },
            "total": total,
            "exported": exported,
            "truncated": truncated,
        }

        if fmt == "csv":
            content_bytes = self._render_csv(items, session_type=session_type)
        elif fmt == "json":
            content_bytes = self._render_json(items, meta=meta)
        else:
            content_bytes = self._render_markdown(items, meta=meta)

        filename, ascii_filename = self._build_filenames(
            session_type=session_type,
            session_id=int(session_id),
            session_name=session_name,
            start_at=norm_start,
            end_at=norm_end,
            export_format=fmt,
        )
        return ExportedChatFile(
            filename=filename,
            ascii_filename=ascii_filename,
            media_type=FORMAT_MEDIA_TYPES[fmt],
            export_format=fmt,
            content_bytes=content_bytes,
            session_type=session_type,
            session_id=int(session_id),
            session_name=session_name,
            total_matched=total,
            exported_count=exported,
            truncated=truncated,
            start_at=norm_start,
            end_at=norm_end,
        )

    def parse_command_args(
        self,
        args: str | None,
        *,
        default_session_type: str,
        default_session_id: int,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        raw = str(args or "").strip()
        if not raw:
            return {"show_help": True}
        try:
            tokens = shlex.split(raw)
        except ValueError:
            tokens = raw.split()
        if not tokens:
            return {"show_help": True}

        first_lower = tokens[0].strip().lower()
        if first_lower in {"help", "-h", "--help", "帮助", "?"}:
            return {"show_help": True}

        current_time = now or datetime.now()
        session_type = default_session_type
        session_id = int(default_session_id)
        export_format = "md"
        order = "asc"
        is_deleted: bool | None = False
        is_tool: bool | None = False
        start_at = ""
        end_at = ""
        date_tokens: list[str] = []
        used_preset = False

        idx = 0
        while idx < len(tokens):
            token = tokens[idx].strip()
            lower = token.lower()
            if not token:
                idx += 1
                continue
            if lower in FORMAT_ALIASES:
                export_format = FORMAT_ALIASES[lower]
                idx += 1
                continue
            if lower in {"asc", "desc"}:
                order = lower
                idx += 1
                continue
            if lower in {"--include-deleted", "include-deleted", "含已删除", "全部状态"}:
                is_deleted = None
                idx += 1
                continue
            if lower in {"--only-deleted", "仅已删除"}:
                is_deleted = True
                idx += 1
                continue
            if lower in {"--include-tools", "include-tools", "含工具", "tools"}:
                is_tool = None
                idx += 1
                continue

            target_match = _SESSION_TARGET_RE.match(token)
            if target_match:
                prefix = target_match.group(1).lower()
                session_type = "group" if prefix in {"group", "群"} else "private"
                session_id = int(target_match.group(2))
                idx += 1
                continue

            if lower in {"all", "全部"}:
                start_at = ""
                end_at = ""
                used_preset = True
                idx += 1
                continue
            if lower in {"today", "今天", "今日"}:
                day_start = current_time.replace(hour=0, minute=0, second=0, microsecond=0)
                start_at = day_start.strftime("%Y-%m-%d %H:%M:%S")
                end_at = current_time.strftime("%Y-%m-%d %H:%M:%S")
                used_preset = True
                idx += 1
                continue
            if lower in {"yesterday", "昨天", "昨日"}:
                yday = current_time - timedelta(days=1)
                start_at = yday.strftime("%Y-%m-%d 00:00:00")
                end_at = yday.strftime("%Y-%m-%d 23:59:59")
                used_preset = True
                idx += 1
                continue

            rel_match = _RELATIVE_DURATION_RE.match(lower)
            if rel_match:
                amount = int(rel_match.group(1))
                unit = rel_match.group(2).lower()
                if amount <= 0 or (unit == "d" and amount > 3650) or (unit == "h" and amount > 24 * 365):
                    raise ValueError("快捷时间跨度超出合理范围")
                delta = timedelta(hours=amount) if unit == "h" else timedelta(days=amount)
                start_at = (current_time - delta).strftime("%Y-%m-%d %H:%M:%S")
                end_at = current_time.strftime("%Y-%m-%d %H:%M:%S")
                used_preset = True
                idx += 1
                continue

            # Support unquoted "YYYY-MM-DD HH:MM[:SS]" split into two tokens
            if (
                re.fullmatch(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}", token)
                and idx + 1 < len(tokens)
                and re.fullmatch(r"\d{1,2}:\d{2}(:\d{2})?", tokens[idx + 1].strip())
            ):
                date_tokens.append(f"{token} {tokens[idx + 1].strip()}")
                idx += 2
                continue

            if re.match(r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}", token):
                date_tokens.append(token)
                idx += 1
                continue

            raise ValueError(f"无法识别的参数：{token}（发送 /export help 查看用法）")

        if date_tokens:
            if len(date_tokens) == 1:
                start_at = self.normalize_datetime_bound(date_tokens[0], is_end=False)
                end_at = self.normalize_datetime_bound(date_tokens[0], is_end=True)
            elif len(date_tokens) == 2:
                start_at = self.normalize_datetime_bound(date_tokens[0], is_end=False)
                end_at = self.normalize_datetime_bound(date_tokens[1], is_end=True)
            else:
                raise ValueError("最多只能指定开始时间和结束时间两个时间参数")
        elif not used_preset:
            raise ValueError("请指定导出时间范围（例如 24h、7d、today、all 或 2026-12-01 2026-12-14）")

        if start_at and end_at and start_at > end_at:
            raise ValueError("开始时间不能晚于结束时间")

        return {
            "show_help": False,
            "session_type": session_type,
            "session_id": session_id,
            "export_format": export_format,
            "order": order,
            "start_at": start_at,
            "end_at": end_at,
            "is_deleted": is_deleted,
            "is_tool": is_tool,
        }

    @staticmethod
    def build_help_text() -> str:
        return (
            "聊天记录导出命令（仅管理员）：\n"
            "• /export 24h [md|csv|json] — 导出最近24小时\n"
            "• /export 7d [md|csv|json] — 导出最近7天（支持 Nh / Nd / today / yesterday / all）\n"
            "• /export 2026-12-01 [md|csv|json] — 导出指定日期全天\n"
            "• /export 2026-12-01 2026-12-14 [md|csv|json] — 导出指定日期区间\n"
            "• /export 2026-12-01 08:00 2026-12-14 20:00 csv — 精确到时分秒\n"
            "可选参数：\n"
            "• group:群号 / private:QQ号 — 跨会话导出指定群或私聊\n"
            "• 含已删除 / 含工具 / desc — 包含已删除消息、包含工具消息或倒序导出"
        )

    @staticmethod
    def _format_timestamp(value: Any) -> str:
        if isinstance(value, datetime):
            return value.strftime("%Y-%m-%d %H:%M:%S")
        return str(value or "")

    @staticmethod
    def _sender_display(row: dict[str, Any]) -> str:
        card = str(row.get("sender_card") or "").strip()
        nickname = str(row.get("sender_nickname") or "").strip()
        if card and nickname and card != nickname:
            return f"{card} ({nickname})"
        if card:
            return card
        if nickname:
            return nickname
        role = str(row.get("role") or "")
        if role == "assistant":
            return "小喵"
        if role == "tool":
            return f"工具:{row.get('tool_name') or 'unknown'}"
        if role == "system":
            return "系统"
        sender_id = row.get("sender_user_id")
        return str(sender_id) if sender_id else "未知用户"

    def _render_csv(self, items: list[dict[str, Any]], *, session_type: str) -> bytes:
        buf = io.StringIO()
        writer = csv.writer(buf)
        if session_type == "group":
            writer.writerow(
                [
                    "消息ID",
                    "平台消息ID",
                    "发送时间",
                    "角色",
                    "发送者QQ",
                    "发送者昵称",
                    "群名片",
                    "消息类型",
                    "内容",
                    "是否引用",
                    "被引用发送者",
                    "引用内容",
                    "工具名",
                    "模型名",
                    "状态",
                    "删除时间",
                ]
            )
            for row in items:
                writer.writerow(
                    [
                        row.get("id", ""),
                        row.get("platform_message_id") or "",
                        self._format_timestamp(row.get("created_at")),
                        row.get("role") or "",
                        row.get("sender_user_id") or "",
                        row.get("sender_nickname") or "",
                        row.get("sender_card") or "",
                        row.get("message_type") or "",
                        row.get("content_text") or "",
                        "是" if row.get("is_reply") else "否",
                        row.get("quoted_sender_nickname") or "",
                        row.get("quoted_text") or "",
                        row.get("tool_name") or "",
                        row.get("model_name") or "",
                        "已删除" if row.get("is_deleted") else "正常",
                        row.get("deleted_at") or "",
                    ]
                )
        else:
            writer.writerow(
                [
                    "消息ID",
                    "平台消息ID",
                    "发送时间",
                    "角色",
                    "发送者QQ",
                    "发送者昵称",
                    "消息类型",
                    "内容",
                    "是否引用",
                    "被引用发送者",
                    "引用内容",
                    "工具名",
                    "模型名",
                    "状态",
                    "删除时间",
                ]
            )
            for row in items:
                writer.writerow(
                    [
                        row.get("id", ""),
                        row.get("platform_message_id") or "",
                        self._format_timestamp(row.get("created_at")),
                        row.get("role") or "",
                        row.get("sender_user_id") or "",
                        row.get("sender_nickname") or "",
                        row.get("message_type") or "",
                        row.get("content_text") or "",
                        "是" if row.get("is_reply") else "否",
                        row.get("quoted_sender_nickname") or "",
                        row.get("quoted_text") or "",
                        row.get("tool_name") or "",
                        row.get("model_name") or "",
                        "已删除" if row.get("is_deleted") else "正常",
                        row.get("deleted_at") or "",
                    ]
                )
        return buf.getvalue().encode("utf-8-sig")

    def _render_json(self, items: list[dict[str, Any]], *, meta: dict[str, Any]) -> bytes:
        serialized_items: list[dict[str, Any]] = []
        for row in items:
            entry = dict(row)
            entry["created_at"] = self._format_timestamp(entry.get("created_at"))
            if entry.get("deleted_at"):
                entry["deleted_at"] = self._format_timestamp(entry.get("deleted_at"))
            if entry.get("raw_message_json") is not None and isinstance(entry["raw_message_json"], str):
                try:
                    entry["raw_message_json"] = json.loads(entry["raw_message_json"])
                except (TypeError, ValueError):
                    pass
            entry["is_reply"] = bool(entry.get("is_reply"))
            if "is_at_bot" in entry:
                entry["is_at_bot"] = bool(entry.get("is_at_bot"))
            serialized_items.append(entry)
        payload = {
            **meta,
            "messages": serialized_items,
        }
        return json.dumps(payload, ensure_ascii=False, indent=2, default=str).encode("utf-8")

    def _render_markdown(self, items: list[dict[str, Any]], *, meta: dict[str, Any]) -> bytes:
        session_label = "群聊" if meta["session_type"] == "group" else "私聊"
        time_range = self._format_time_range(meta["start_at"], meta["end_at"])
        lines: list[str] = [
            f"# {session_label}聊天记录：{meta['session_name']} ({meta['session_id']})",
            "",
            f"- 导出时间：{meta['exported_at']}",
            f"- 时间范围：{time_range}",
            f"- 导出条数：{meta['exported']} / 命中总数：{meta['total']}",
            f"- 排序方式：{'按时间正序' if meta['order'] == 'asc' else '按时间倒序'}",
        ]
        if meta["truncated"]:
            lines.append("- 注意：命中消息超过单次导出上限，已按排序截断，可缩小时间范围分批导出。")
        lines.extend(["", "---", ""])

        current_day = ""
        for row in items:
            ts = self._format_timestamp(row.get("created_at"))
            day = ts[:10] if len(ts) >= 10 else "未知日期"
            time_part = ts[11:] if len(ts) >= 19 else ts
            if day != current_day:
                current_day = day
                lines.append(f"## {day}")
                lines.append("")

            sender = self._sender_display(row)
            sender_uid = row.get("sender_user_id")
            role = str(row.get("role") or "")
            tags: list[str] = []
            if role == "assistant":
                tags.append("AI")
            elif role == "tool":
                tags.append(f"工具:{row.get('tool_name') or 'tool'}")
            elif role == "system":
                tags.append("系统")
            if row.get("is_deleted"):
                tags.append("已删除")
            tag_suffix = f" `{' / '.join(tags)}`" if tags else ""
            uid_suffix = f" ({sender_uid})" if sender_uid else ""

            lines.append(f"### [{time_part}] {sender}{uid_suffix}{tag_suffix}")
            lines.append("")

            if row.get("is_reply") and row.get("quoted_text"):
                q_sender = str(row.get("quoted_sender_nickname") or "某人").strip()
                q_text = str(row.get("quoted_text") or "").strip()
                q_lines = [f"> 回复 {q_sender}："]
                for q_line in q_text.splitlines() or [""]:
                    q_lines.append(f"> {q_line}")
                lines.extend(q_lines)
                lines.append("")

            content = str(row.get("content_text") or "").strip()
            lines.append(content if content else "（空消息）")
            lines.append("")

        return "\n".join(lines).encode("utf-8")

    @staticmethod
    def _format_time_range(start_at: str, end_at: str) -> str:
        if start_at and end_at:
            return f"{start_at} ~ {end_at}"
        if start_at:
            return f"{start_at} 至今"
        if end_at:
            return f"最早 ~ {end_at}"
        return "全部时间"

    @staticmethod
    def _compact_time_tag(value: str) -> str:
        digits = re.sub(r"\D+", "", value or "")
        if len(digits) >= 8:
            return digits[:8]
        return ""

    def _build_filenames(
        self,
        *,
        session_type: str,
        session_id: int,
        session_name: str,
        start_at: str,
        end_at: str,
        export_format: str,
    ) -> tuple[str, str]:
        start_tag = self._compact_time_tag(start_at)
        end_tag = self._compact_time_tag(end_at)
        if start_tag and end_tag:
            range_tag = start_tag if start_tag == end_tag else f"{start_tag}-{end_tag}"
        elif start_tag:
            range_tag = f"from_{start_tag}"
        elif end_tag:
            range_tag = f"until_{end_tag}"
        else:
            range_tag = f"all_{datetime.now().strftime('%Y%m%d')}"

        clean_name = _FILENAME_UNSAFE_RE.sub("_", (session_name or "").strip()).strip(" ._")
        if len(clean_name) > 24:
            clean_name = clean_name[:24].rstrip(" ._")
        prefix = "群聊" if session_type == "group" else "私聊"
        if clean_name and str(session_id) not in clean_name:
            display_part = f"{prefix}_{clean_name}_{session_id}"
        elif clean_name:
            display_part = f"{prefix}_{clean_name}"
        else:
            display_part = f"{prefix}_{session_id}"

        filename = f"{display_part}_{range_tag}.{export_format}"
        ascii_filename = f"chat_{session_type}_{session_id}_{range_tag}.{export_format}"
        return filename, ascii_filename
