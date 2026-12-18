"""Chat orchestration service."""

from __future__ import annotations

import asyncio
import base64
import contextvars
import random
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TypeVar
from weakref import WeakValueDictionary

from nonebot.adapters.onebot.v11 import Bot, Event, Message, MessageSegment
from nonebot.exception import FinishedException

from ..adapters.onebot import MessageParser, build_text_messages, enrich_reply_context
from ..core.async_blocking import run_blocking
from ..core.config import settings
from ..core.constants import is_official_qq_bot
from ..core.logging import get_logger
from ..domain.models import ChatHandleResult, SessionScope
from ..infrastructure.image_cache_store import ImageCacheStore
from ..infrastructure.session_store import SessionStore, normalize_display_name
from .admin_auth_service import AdminAuthService
from .ai_service import AIService
from .chat_export_service import ChatExportService
from .command_service import CommandService
from .delivery import (
    bot_sender_kwargs,
    deliver_reply,
    resolve_bot_display_name,
    resolve_bot_sender,
)

logger = get_logger("聊天服务")
_T = TypeVar("_T")
_QUEUE_LATEST_CHECKER: contextvars.ContextVar[Callable[[], bool] | None] = contextvars.ContextVar(
    "queue_latest_checker",
    default=None,
)


@dataclass(slots=True)
class _SyntheticSender:
    nickname: str
    card: str | None = None


class _SyntheticNoticeEvent:
    def __init__(
        self,
        *,
        session_type: str,
        session_id: int,
        user_id: int,
        user_name: str,
        group_name: str | None = None,
    ) -> None:
        self.user_id = int(user_id)
        self.group_id = int(session_id) if session_type == "group" else None
        self.group_name = group_name
        self.message_id = f"poke-{time.time_ns()}"
        self.message = []
        self.reply = None
        self.sender = _SyntheticSender(nickname=user_name, card=user_name)


@dataclass(slots=True)
class _ReplyDecision:
    should_reply: bool
    reason: str
    priority: int = 0




class ChatService:
    """Coordinate parsing, commands, storage and AI response."""

    BOT_ALIASES = ("小喵", "小猫", "猫娘", "喵喵", "qqcat", "QQcat")
    QUIET_PATTERNS = (
        r"^[哈啊嘿呵]{2,}[哈啊嘿呵]*$",
        r"^(6|66|666|草|艹|笑死|乐|哦|噢|嗯|好|ok|OK|1|对|是)$",
        r"^[。.!！?？~～\s]+$",
    )
    QUESTION_HINTS = (
        "吗",
        "嘛",
        "么",
        "呢",
        "咋",
        "怎么",
        "如何",
        "为什么",
        "为啥",
        "求助",
        "帮忙",
        "有没有",
        "谁知道",
    )
    DISCUSSION_HINTS = ("建议", "推荐", "方案", "规划", "问题", "报错", "失败", "咋办", "怎么办")

    def __init__(
        self,
        parser: MessageParser,
        session_store: SessionStore,
        command_service: CommandService,
        ai_service: AIService,
        image_cache_store: ImageCacheStore | None = None,
        chat_export_service: ChatExportService | None = None,
        admin_auth_service: AdminAuthService | None = None,
    ) -> None:
        self.parser = parser
        self.session_store = session_store
        self.command_service = command_service
        self.ai_service = ai_service
        self.image_cache_store = image_cache_store or ai_service.image_cache_store
        self.chat_export_service = chat_export_service or ChatExportService(session_store)
        self.admin_auth_service = admin_auth_service
        self._session_queue_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._ingest_locks: WeakValueDictionary[tuple[str, int], asyncio.Lock] = WeakValueDictionary()
        self._session_latest_tokens: dict[str, int] = {}
        self._session_token_counter = 0
        self._last_group_auto_reply_at: dict[int, datetime] = {}
        self.group_auto_reply_cooldown_seconds = 90
        self._group_user_repeat_history: dict[tuple[int, int], list[tuple[float, str]]] = {}
        self._group_user_loop_cooldown_until: dict[tuple[int, int], float] = {}
        self.loop_repeat_window_seconds = 120.0
        self.loop_repeat_threshold = 2
        self.loop_cooldown_seconds = 180.0
        self._loop_tracking_max_keys = 512

    def should_queue_poke_event(self, bot: Bot, event: Event) -> bool:
        """拍机器人本体会触发回复，也需要与普通 @ 回复串行。"""
        if (
            getattr(event, "notice_type", "") != "notify"
            or getattr(event, "sub_type", "") != "poke"
        ):
            return False
        actor_id = int(getattr(event, "user_id", 0) or 0)
        if is_official_qq_bot(actor_id) or actor_id == int(bot.self_id):
            return False
        return int(getattr(event, "target_id", 0) or 0) == int(bot.self_id)

    async def run_in_session_queue(
        self,
        event: Event,
        action: Callable[[], Awaitable[_T]],
        *,
        coalesce: bool = True,
        debounce_seconds: float = 1.2,
        stale_result_factory: Callable[[], _T] | None = None,
    ) -> _T:
        scope = self.session_store.get_scope(event)
        queue_key = f"{scope.session_type}:{scope.session_id}"
        # Debounce the same sender only. Replies still serialize across the group,
        # including the actual QQ send and its database confirmation.
        sender_key = f"{queue_key}:{event.user_id}:{getattr(event, 'notice_type', 'chat')}"
        self._session_token_counter += 1
        token = self._session_token_counter
        if coalesce:
            self._session_latest_tokens[sender_key] = token

        def latest() -> bool:
            return not coalesce or self._session_latest_tokens.get(sender_key) == token

        try:
            if coalesce and debounce_seconds > 0:
                await asyncio.sleep(debounce_seconds)
            if not latest():
                return self._stale_result(stale_result_factory)
            lock = self._session_queue_locks.setdefault(queue_key, asyncio.Lock())
            async with lock:
                if not latest():
                    return self._stale_result(stale_result_factory)
                checker_token = _QUEUE_LATEST_CHECKER.set(latest)
                try:
                    return await action()
                finally:
                    _QUEUE_LATEST_CHECKER.reset(checker_token)
        finally:
            if coalesce and latest():
                self._session_latest_tokens.pop(sender_key, None)

    @staticmethod
    def _stale_result(stale_result_factory: Callable[[], _T] | None) -> _T:
        if stale_result_factory is None:
            raise RuntimeError("stale_result_factory is required when coalescing queued actions")
        return stale_result_factory()

    @staticmethod
    def _current_queue_is_latest() -> bool:
        checker = _QUEUE_LATEST_CHECKER.get()
        return checker() if checker is not None else True

    async def handle_event(self, bot: Bot, event: Event) -> ChatHandleResult:
        sender_id = int(getattr(event, "user_id", 0) or 0)
        if is_official_qq_bot(sender_id):
            logger.info(
                "🤖 忽略 QQ 官方机器人消息: user_id=%s group_id=%s",
                sender_id,
                getattr(event, "group_id", "private"),
            )
            return ChatHandleResult()

        is_private = self._is_private_event(event)
        is_at_me = self.parser.check_at_bot(bot, event)
        bot_name: str | None = None
        has_reply = getattr(event, "reply", None) is not None or any(
            getattr(seg, "type", "") == "reply" for seg in (getattr(event, "message", None) or [])
        )
        if is_at_me or has_reply:
            msg_scope = self.session_store.get_scope(event)
            bot_name = (
                await resolve_bot_display_name(
                    bot,
                    session_type=msg_scope.session_type,
                    session_id=msg_scope.session_id,
                    store=self.session_store,
                )
                or None
            )
        msg = await self.parser.parse_message(bot, event, bot_name=bot_name)
        msg = await enrich_reply_context(bot, event, msg, bot_name=bot_name)
        self._schedule_received_image_caching(event, msg)
        logger.info(
            "📨 收到消息: user_id=%s group_id=%s at_me=%s content=%s",
            getattr(event, "user_id", ""),
            getattr(event, "group_id", "private"),
            is_at_me,
            msg[:200],
        )
        if not msg and (is_private or not is_at_me):
            logger.info("ℹ️ 消息解析后为空（系统/卡片通知或无有效内容），跳过处理")
            return ChatHandleResult()
        mention_tag = f"@{bot_name}" if bot_name else f"@{getattr(bot, 'self_id', '')}"
        if not is_private and is_at_me and mention_tag != "@" and mention_tag not in msg and "@小喵" not in msg:
            msg = mention_tag if not msg else f"{mention_tag} {msg}".strip()

        user_name = self.parser.get_user_name(event)
        command_msg = self._strip_leading_bot_mention(
            self._strip_leading_reply_prefix(self._strip_leading_bot_mention(msg, bot_name=bot_name)),
            bot_name=bot_name,
        )
        cmd, args = self.command_service.parse_command(command_msg)
        if cmd:
            if cmd in {"image", "img", "生图", "画图"}:
                if not await self._should_continue_ai_reply(event):
                    logger.info("🔕 当前会话已关闭 AI 或处于睡眠状态，跳过生图命令")
                    return ChatHandleResult()
                return await self.run_in_session_queue(
                    event, lambda: self._handle_image_command(bot, event, args, user_name, is_at_me),
                    coalesce=False,
                )
            if cmd in {"export", "导出", "导出记录"}:
                return await self._handle_export_command(bot, event, args)
            if cmd in {"poke", "拍", "拍一拍", "戳", "戳一戳"}:
                return await self._handle_poke_command(bot, event, args)
            try:
                reply = await self.run_in_session_queue(
                    event, lambda: self.command_service.execute(event, cmd, args), coalesce=False,
                )
                if reply is not None:
                    return ChatHandleResult(should_finish=True, finish_text=reply)
            except FinishedException:
                raise

        sleeping, enabled, rate = await run_blocking(self.session_store.chat_settings, event)
        if sleeping:
            logger.info("😴 当前会话处于睡眠状态，跳过回复")
            return ChatHandleResult()

        scope = self.session_store.get_scope(event)
        lock = self._ingest_locks.setdefault((scope.session_type, scope.session_id), asyncio.Lock())
        async with lock:
            stored = await self.ai_service.record_message(event, msg, user_name, is_at_me)
        if not stored[0]:
            return ChatHandleResult()
        if not enabled:
            logger.info("🔕 当前会话已关闭 AI 对话，跳过回复")
            await self.ai_service.maybe_summarize_memory(event)
            return ChatHandleResult()

        decision = self._decide_reply(bot, event, msg, is_at_me)
        if not decision.should_reply:
            logger.info("🤫 普通群聊未触发回复: reason=%s priority=%s", decision.reason, decision.priority)
            await self.ai_service.maybe_summarize_memory(event)
            return ChatHandleResult()

        if not is_at_me:
            reply_rate = int(rate) if rate is not None else await run_blocking(self.ai_service.get_default_reply_rate)
            if reply_rate == 0 or random.randint(1, 100) > reply_rate:
                logger.info("🎲 未命中回复率，本次不回复，仅写入历史。reply_rate=%s%%", reply_rate)
                await self.ai_service.maybe_summarize_memory(event)
                return ChatHandleResult()

        group_id = int(getattr(event, "group_id", 0) or 0)
        loop_signature = self._normalize_loop_signature(msg, bot_name=bot_name)
        if group_id > 0 and sender_id > 0:
            if self._is_group_user_loop_blocked(group_id, sender_id, loop_signature, time.monotonic()):
                logger.warning(
                    "🔁 检测到疑似循环对话，已熔断冷却: group_id=%s user_id=%s",
                    group_id,
                    sender_id,
                )
                await self.ai_service.maybe_summarize_memory(event)
                return ChatHandleResult()

        async def respond() -> ChatHandleResult:
            if not await self._should_continue_ai_reply(event):
                return ChatHandleResult()
            reply = await self.ai_service.process_message(
                event,
                msg,
                user_name,
                is_at_me,
                stored_message=stored,
                should_continue=lambda: self._should_continue_ai_reply(event),
                bot=bot,
            )
            if not reply or not await self._should_continue_ai_reply(event):
                return ChatHandleResult()
            messages = [
                m
                for m in self._build_reply_messages(
                    event,
                    reply.text,
                    reply_to_message_id=reply.reply_to_message_id,
                )
                if m
            ]

            def confirmed() -> None:
                self._remember_group_auto_reply(event, is_at_me)
                if group_id > 0 and sender_id > 0:
                    self._record_group_user_reply(group_id, sender_id, loop_signature, time.monotonic())

            if messages:
                await deliver_reply(
                    self.session_store, event, messages, reply.model,
                    lambda message: bot.send(event=event, message=message), on_first_confirmed=confirmed,
                    bot=bot,
                )
            return ChatHandleResult()

        return await self.run_in_session_queue(
            event, respond, coalesce=is_at_me or self._is_private_event(event),
            stale_result_factory=ChatHandleResult,
        )

    @staticmethod
    def _is_private_event(event: Event) -> bool:
        return getattr(event, "group_id", None) in {None, ""}

    def _schedule_received_image_caching(self, event: Event, msg: str) -> None:
        session_type = "private" if self._is_private_event(event) else "group"
        if not self.image_cache_store.should_cache_session(session_type):
            return
        urls: list[str] = []
        for url in self.parser.extract_image_urls(event):
            if url not in urls:
                urls.append(url)
        for url in re.findall(r"\[图片:(https?://[^\]]+)\]", msg or ""):
            normalized = url.strip()
            if normalized and normalized not in urls:
                urls.append(normalized)
        if urls:
            self.image_cache_store.schedule_cache_urls(urls, session_type=session_type)

    @staticmethod
    def _strip_leading_reply_prefix(msg: str) -> str:
        text = (msg or "").lstrip()
        if not text.startswith("[回复消息"):
            return text
        depth = 0
        for idx, ch in enumerate(text):
            if ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    return text[idx + 1 :].lstrip()
        return text

    @staticmethod
    def _strip_leading_bot_mention(msg: str, bot_name: str | None = None) -> str:
        names = ["小喵"]
        if bot_name:
            names.insert(0, bot_name)
        pattern = "|".join(re.escape(name) for name in dict.fromkeys(names))
        return re.sub(rf"^\s*@(?:{pattern})\s*", "", msg, count=1).strip()

    def _decide_reply(self, bot: Bot, event: Event, msg: str, is_at_me: bool) -> _ReplyDecision:
        """Decide whether a normal message deserves an AI response."""
        if self._is_private_event(event):
            return _ReplyDecision(True, "private", 100)
        if is_at_me:
            return _ReplyDecision(True, "at_bot", 100)
        if self._is_reply_to_bot(bot, event):
            return _ReplyDecision(True, "reply_to_bot", 95)

        cleaned = self._clean_decision_text(msg)
        if not cleaned:
            return _ReplyDecision(False, "empty_group_message", 0)
        if self._mentions_bot_alias(cleaned):
            return _ReplyDecision(True, "mentions_bot_alias", 90)
        if self._is_quiet_group_message(cleaned):
            return _ReplyDecision(False, "lightweight_chatter", 5)

        group_id = int(getattr(event, "group_id", 0) or 0)
        if self._is_group_auto_reply_on_cooldown(group_id):
            return _ReplyDecision(False, "auto_reply_cooldown", 10)

        priority = self._group_reply_priority(cleaned)
        if priority <= 0:
            return _ReplyDecision(False, "no_clear_invitation", 0)
        if random.randint(1, 100) > priority:
            return _ReplyDecision(False, "low_priority_roll", priority)
        return _ReplyDecision(True, "group_context_match", priority)

    def _remember_group_auto_reply(self, event: Event, is_at_me: bool) -> None:
        if is_at_me or self._is_private_event(event):
            return
        group_id = int(getattr(event, "group_id", 0) or 0)
        if group_id > 0:
            self._last_group_auto_reply_at[group_id] = datetime.now()

    async def _should_continue_ai_reply(self, event: Event) -> bool:
        if not self._current_queue_is_latest():
            return False
        sleeping, enabled, _ = await run_blocking(self.session_store.chat_settings, event)
        return self._current_queue_is_latest() and not sleeping and enabled

    @classmethod
    def _normalize_loop_signature(cls, msg: str, bot_name: str | None = None) -> str:
        text = cls._strip_leading_bot_mention(msg, bot_name=bot_name)
        return re.sub(r"\s+", " ", text).strip()[:200]

    def _prune_loop_tracking(self, now: float) -> None:
        expired_cooldowns = [
            key for key, until in self._group_user_loop_cooldown_until.items() if now >= until
        ]
        for key in expired_cooldowns:
            self._group_user_loop_cooldown_until.pop(key, None)

        cutoff = now - self.loop_repeat_window_seconds
        stale_keys: list[tuple[int, int]] = []
        for key, entries in self._group_user_repeat_history.items():
            fresh = [(ts, sig) for ts, sig in entries if ts >= cutoff]
            if fresh:
                self._group_user_repeat_history[key] = fresh[-8:]
            else:
                stale_keys.append(key)
        for key in stale_keys:
            self._group_user_repeat_history.pop(key, None)

        while len(self._group_user_repeat_history) > self._loop_tracking_max_keys:
            oldest_key = next(iter(self._group_user_repeat_history))
            self._group_user_repeat_history.pop(oldest_key, None)

    def _is_group_user_loop_blocked(
        self,
        group_id: int,
        user_id: int,
        signature: str,
        now: float,
    ) -> bool:
        self._prune_loop_tracking(now)
        key = (group_id, user_id)
        if now < self._group_user_loop_cooldown_until.get(key, 0.0):
            return True
        if not signature:
            return False
        entries = self._group_user_repeat_history.get(key, [])
        repeat_count = sum(1 for _, prev_sig in entries if prev_sig == signature)
        if repeat_count >= self.loop_repeat_threshold:
            self._group_user_loop_cooldown_until[key] = now + self.loop_cooldown_seconds
            return True
        return False

    def _record_group_user_reply(
        self,
        group_id: int,
        user_id: int,
        signature: str,
        now: float,
    ) -> None:
        if not signature:
            return
        self._prune_loop_tracking(now)
        key = (group_id, user_id)
        entries = self._group_user_repeat_history.setdefault(key, [])
        entries.append((now, signature))
        if len(entries) > 8:
            del entries[:-8]

    def _is_group_auto_reply_on_cooldown(self, group_id: int) -> bool:
        last_at = self._last_group_auto_reply_at.get(group_id)
        if not last_at:
            return False
        elapsed = (datetime.now() - last_at).total_seconds()
        return elapsed < self.group_auto_reply_cooldown_seconds

    @classmethod
    def _clean_decision_text(cls, msg: str) -> str:
        text = re.sub(r"\[回复消息[^\]]*(?:\][^\[]*)?\]", "", msg)
        text = re.sub(r"\[[^\]]+\]", "", text)
        return re.sub(r"\s+", " ", text).strip()

    @classmethod
    def _mentions_bot_alias(cls, text: str) -> bool:
        lowered = text.lower()
        return any(alias.lower() in lowered for alias in cls.BOT_ALIASES)

    @classmethod
    def _is_quiet_group_message(cls, text: str) -> bool:
        if len(text) <= 2:
            return True
        return any(re.fullmatch(pattern, text.strip()) for pattern in cls.QUIET_PATTERNS)

    @classmethod
    def _group_reply_priority(cls, text: str) -> int:
        priority = 0
        if "?" in text or "？" in text:
            priority += 25
        if any(hint in text for hint in cls.QUESTION_HINTS):
            priority += 25
        if any(hint in text for hint in cls.DISCUSSION_HINTS):
            priority += 15
        if len(text) >= 16:
            priority += 10
        return min(priority, 45)

    @staticmethod
    def _is_reply_to_bot(bot: Bot, event: Event) -> bool:
        reply_obj = getattr(event, "reply", None)
        if not reply_obj:
            return False
        sender = reply_obj.get("sender") if isinstance(reply_obj, dict) else getattr(reply_obj, "sender", None)
        sender = sender or {}
        user_id = sender.get("user_id") if isinstance(sender, dict) else getattr(sender, "user_id", None)
        try:
            return int(user_id or 0) == int(bot.self_id)
        except Exception:
            return False

    async def handle_poke_event(self, bot: Bot, event: Event) -> ChatHandleResult:
        if getattr(event, "notice_type", "") != "notify" or getattr(event, "sub_type", "") != "poke":
            return ChatHandleResult()

        actor_id = int(getattr(event, "user_id", 0) or 0)
        if is_official_qq_bot(actor_id):
            return ChatHandleResult()

        self_id = int(bot.self_id)
        is_self_actor = actor_id == self_id
        target_id = int(getattr(event, "target_id", 0) or 0)
        raw_group_id = getattr(event, "group_id", None)
        if raw_group_id not in {None, ""} and int(raw_group_id) > 0:
            scope = SessionScope(session_type="group", session_id=int(raw_group_id))
        elif is_self_actor:
            if target_id <= 0:
                return ChatHandleResult()
            # Private self-poke echoes carry user_id=self_id; route to the peer's session.
            scope = SessionScope(session_type="private", session_id=target_id)
        else:
            scope = self.session_store.get_scope(event)

        actor_name = await self._resolve_poke_target_name(bot, event, actor_id, scope=scope)
        target_name = await self._resolve_poke_target_name(bot, event, target_id, scope=scope)
        poke_text, action, suffix = self._extract_poke_details(event, actor_name, target_name)
        logger.info(
            "👆 收到拍一拍: session=%s:%s actor=%s target=%s content=%s",
            scope.session_type,
            scope.session_id,
            actor_name,
            target_name,
            poke_text,
        )

        echo_claimed = False
        if is_self_actor and target_id > 0:
            echo_claimed = bool(
                self.ai_service.tools.notify_poke_echo(
                    session_type=scope.session_type,
                    session_id=scope.session_id,
                    target_user_id=target_id,
                    poke_text=poke_text,
                    target_name=target_name,
                    action=action,
                    suffix=suffix,
                )
            )

        synthetic_event = _SyntheticNoticeEvent(
            session_type=scope.session_type,
            session_id=scope.session_id,
            user_id=target_id if (is_self_actor and scope.session_type == "private") else actor_id,
            user_name=target_name if (is_self_actor and scope.session_type == "private") else actor_name,
            group_name=getattr(event, "group_name", None),
        )
        if is_self_actor:
            if not echo_claimed:
                sender_uid, sender_nick, sender_card = await resolve_bot_sender(
                    bot,
                    session_type=scope.session_type,
                    session_id=scope.session_id,
                    store=self.session_store,
                )
                await run_blocking(
                    self.session_store.append_assistant_message,
                    synthetic_event,
                    f"[拍一拍] {poke_text}",
                    **bot_sender_kwargs(sender_uid, sender_nick, sender_card),
                )
                await self.ai_service.maybe_summarize_memory(synthetic_event)
            return ChatHandleResult()

        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if scope.session_type == "group":
            context_msg = f"[{timestamp}][{actor_name}|{getattr(event, 'user_id', '')}]: {poke_text}"
        else:
            context_msg = f"[{timestamp}][{actor_name}]: {poke_text}"

        sleeping, enabled, _ = await run_blocking(self.session_store.chat_settings, synthetic_event)
        if sleeping or not enabled or target_id != self_id:
            await run_blocking(
                self.session_store.append_user_message, synthetic_event, context_msg, is_at_bot=False,
            )
            await self.ai_service.maybe_summarize_memory(synthetic_event)
            return ChatHandleResult()

        reply = await self.ai_service.process_message(
            synthetic_event,
            poke_text,
            actor_name,
            False,
            is_poke=True,
            should_continue=lambda: self._should_continue_ai_reply(synthetic_event),
            bot=bot,
        )
        if reply and await self._should_continue_ai_reply(synthetic_event):
            messages = [
                m
                for m in self._build_reply_messages(
                    synthetic_event,
                    reply.text,
                    reply_to_message_id=reply.reply_to_message_id,
                )
                if m
            ]
            if messages:
                await deliver_reply(
                    self.session_store, synthetic_event, messages, reply.model,
                    lambda message: bot.send(event=event, message=message),
                    bot=bot,
                )
        return ChatHandleResult()

    def _build_reply_messages(
        self,
        event: Event,
        reply_content: str,
        *,
        reply_to_message_id: str | None = None,
    ) -> list[Message]:
        messages = build_text_messages(
            reply_content,
            max_chars=settings.qq_message_chunk_chars,
            parse_at=not self._is_private_event(event),
            reply_to_message_id=reply_to_message_id,
        )
        if len(messages) > 1:
            logger.info(
                "QQ回复已按长度分段: chars=%s chunks=%s max_chars=%s",
                len(reply_content),
                len(messages),
                settings.qq_message_chunk_chars,
            )
        return messages

    def _is_admin_user(self, event: Event) -> bool:
        user_id = int(getattr(event, "user_id", 0) or 0)
        if user_id <= 0:
            return False
        if self.admin_auth_service is not None:
            return self.admin_auth_service.is_admin_user(user_id)
        return user_id == int(settings.admin_uid or 0)

    async def _handle_poke_command(
        self,
        bot: Bot,
        event: Event,
        args: str | None,
    ) -> ChatHandleResult:
        if not await run_blocking(self.ai_service.tools.is_tool_enabled, "poke_user"):
            return ChatHandleResult(
                should_finish=True,
                finish_text="拍一拍功能已在后台关闭。",
            )
        target_qq = self._extract_poke_command_target(bot, event, args)
        try:
            await self.ai_service.tools.poke_user(
                bot=bot,
                event=event,
                target_user_id=target_qq,
                wait_for_echo=False,
            )
        except ValueError as exc:
            return ChatHandleResult(should_finish=True, finish_text=str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.error("执行拍一拍命令失败: target=%s error=%s", target_qq, exc)
            return ChatHandleResult(
                should_finish=True,
                finish_text="拍一拍失败了，请稍后再试。",
            )
        return ChatHandleResult()

    def _extract_poke_command_target(
        self,
        bot: Bot,
        event: Event,
        args: str | None,
    ) -> int | str | None:
        sender_id = int(getattr(event, "user_id", 0) or 0)
        if self._is_private_event(event):
            return sender_id

        self_id_str = str(getattr(bot, "self_id", "") or "")
        for segment in getattr(event, "message", []) or []:
            if getattr(segment, "type", "") != "at":
                continue
            data = getattr(segment, "data", {}) or {}
            qq = str(data.get("qq") or "").strip()
            if qq.isdigit() and qq != self_id_str:
                return int(qq)

        if args:
            match = re.search(r"(\d{5,20})", args)
            if match:
                return int(match.group(1))
            if args.strip().isdigit():
                return int(args.strip())

        reply_obj = getattr(event, "reply", None)
        if reply_obj is not None:
            sender = (
                reply_obj.get("sender")
                if isinstance(reply_obj, dict)
                else getattr(reply_obj, "sender", None)
            ) or {}
            replied_uid = (
                sender.get("user_id")
                if isinstance(sender, dict)
                else getattr(sender, "user_id", None)
            )
            try:
                replied_int = int(replied_uid or 0)
                if replied_int > 0 and str(replied_int) != self_id_str:
                    return replied_int
            except Exception:
                pass

        return sender_id

    async def _handle_export_command(
        self,
        bot: Bot,
        event: Event,
        args: str | None,
    ) -> ChatHandleResult:
        if not self._is_admin_user(event):
            return ChatHandleResult(
                should_finish=True,
                finish_text="仅管理员可使用聊天记录导出命令。",
            )
        scope = self.session_store.get_scope(event)
        try:
            parsed = self.chat_export_service.parse_command_args(
                args,
                default_session_type=scope.session_type,
                default_session_id=scope.session_id,
            )
        except ValueError as exc:
            return ChatHandleResult(should_finish=True, finish_text=str(exc))

        if parsed.get("show_help"):
            return ChatHandleResult(
                should_finish=True,
                finish_text=self.chat_export_service.build_help_text(),
            )

        try:
            exported = await run_blocking(
                self.chat_export_service.export_messages,
                session_type=str(parsed["session_type"]),
                session_id=int(parsed["session_id"]),
                export_format=str(parsed["export_format"]),
                start_at=str(parsed["start_at"]),
                end_at=str(parsed["end_at"]),
                order=str(parsed["order"]),
                is_deleted=parsed["is_deleted"],
                is_tool=parsed["is_tool"],
                max_rows=self.chat_export_service.DEFAULT_COMMAND_MAX_ROWS,
            )
        except (ValueError, LookupError) as exc:
            return ChatHandleResult(should_finish=True, finish_text=str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.error("导出聊天记录失败: %s", exc)
            return ChatHandleResult(
                should_finish=True,
                finish_text="导出聊天记录失败，请稍后重试或在管理后台导出。",
            )

        max_qq_upload_bytes = 15 * 1024 * 1024
        if len(exported.content_bytes) > max_qq_upload_bytes:
            size_mb = len(exported.content_bytes) / (1024 * 1024)
            return ChatHandleResult(
                should_finish=True,
                finish_text=(
                    f"导出文件体积为 {size_mb:.2f} MB（共 {exported.exported_count} 条），"
                    "超过 QQ 端单次传输上限（15 MB），请缩短时间范围或前往管理后台下载。"
                ),
            )

        encoded_file = f"base64://{base64.b64encode(exported.content_bytes).decode('ascii')}"
        try:
            if self._is_private_event(event):
                await bot.call_api(
                    "upload_private_file",
                    user_id=int(getattr(event, "user_id", 0)),
                    file=encoded_file,
                    name=exported.filename,
                )
            else:
                await bot.call_api(
                    "upload_group_file",
                    group_id=int(getattr(event, "group_id", 0)),
                    file=encoded_file,
                    name=exported.filename,
                )
        except Exception as exc:  # noqa: BLE001
            logger.error("上传导出聊天记录文件到 QQ 失败: filename=%s error=%s", exported.filename, exc)
            return ChatHandleResult(
                should_finish=True,
                finish_text=f"聊天记录已生成（{exported.exported_count} 条），但上传 QQ 文件失败：{exc}。建议前往管理后台直接下载。",
            )

        range_text = (
            f"{exported.start_at} ~ {exported.end_at}"
            if exported.start_at and exported.end_at
            else (
                f"{exported.start_at} 至今"
                if exported.start_at
                else (f"最早 ~ {exported.end_at}" if exported.end_at else "全部时间")
            )
        )
        truncate_note = (
            f"（命中 {exported.total_matched} 条，已按单次上限截断为 {exported.exported_count} 条）"
            if exported.truncated
            else ""
        )
        logger.info(
            "📤 QQ命令导出聊天记录成功: target=%s:%s format=%s count=%s filename=%s",
            exported.session_type,
            exported.session_id,
            exported.export_format,
            exported.exported_count,
            exported.filename,
        )
        return ChatHandleResult(
            should_finish=True,
            finish_text=(
                f"已导出并上传文件：{exported.filename}\n"
                f"会话：{exported.session_name}（{exported.session_id}）\n"
                f"时间范围：{range_text}\n"
                f"记录条数：{exported.exported_count} 条{truncate_note}"
            ),
        )

    async def _handle_image_command(
        self,
        bot: Bot,
        event: Event,
        args: str | None,
        user_name: str,
        is_at_me: bool,
    ) -> ChatHandleResult:
        if not self._is_private_event(event) and not self.ai_service.is_image_group_enabled():
            return ChatHandleResult(
                should_finish=True,
                finish_text="群聊已关闭生图功能，请私聊使用 /image 命令",
            )
        prompt = (args or "").strip()
        if not prompt:
            return ChatHandleResult(
                should_finish=True,
                finish_text="请在 /image 后面写提示词，例如：/image 一只坐在月亮上的白猫",
            )
        try:
            image_file, model = await self.ai_service.generate_image(
                event,
                prompt,
                user_name,
                is_at_me,
            )
        except Exception as exc:
            logger.error("处理 /image 命令失败: %s", exc)
            return ChatHandleResult(
                should_finish=True,
                finish_text="生图失败了，请稍后再试或检查生图模型配置。",
            )
        if image_file and await self._should_continue_ai_reply(event):
            await deliver_reply(
                self.session_store, event, [self._build_image_message(image_file)], model,
                lambda message: bot.send(event=event, message=message),
                image_description=f"[图片:AI生成] 提示词：{prompt}",
                bot=bot,
            )
        return ChatHandleResult()

    @staticmethod
    def _build_image_message(image_file: str) -> Message:
        msg = Message()
        msg += MessageSegment.text("生成好了：\n")
        msg += MessageSegment.image(image_file)
        return msg

    async def _lookup_history_sender_name(self, session_type: str, session_id: int, qq: int) -> str:
        if session_id <= 0 or qq <= 0:
            return ""
        try:
            cached = await run_blocking(
                self.session_store.get_latest_sender_display_name,
                session_type=session_type,
                session_id=session_id,
                user_id=qq,
            )
        except Exception:
            return ""
        return normalize_display_name(cached) if isinstance(cached, str) else ""

    async def _resolve_poke_name(self, bot: Bot, event: Event, qq: int) -> str:
        if qq <= 0:
            return "未知用户"
        group_id = getattr(event, "group_id", None)
        if group_id not in {None, ""}:
            gid = int(group_id)
            card = ""
            nickname = ""
            try:
                info = await bot.get_group_member_info(group_id=gid, user_id=qq, no_cache=False)
                if isinstance(info, Mapping):
                    card = normalize_display_name(info.get("card"))
                    nickname = normalize_display_name(info.get("nickname"))
            except Exception:
                pass
            if card:
                return card
            history_name = await self._lookup_history_sender_name("group", gid, qq)
            if history_name:
                return history_name
            if nickname:
                return nickname
            return str(qq)
        history_name = await self._lookup_history_sender_name("private", qq, qq)
        if history_name:
            return history_name
        return str(qq)

    async def _resolve_poke_target_name(
        self,
        bot: Bot,
        event: Event,
        qq: int,
        *,
        scope: SessionScope | None = None,
    ) -> str:
        if qq == int(bot.self_id):
            target_scope = scope or self.session_store.get_scope(event)
            return await resolve_bot_display_name(
                bot,
                session_type=target_scope.session_type,
                session_id=target_scope.session_id,
                store=self.session_store,
                fallback=str(qq),
            )
        return await self._resolve_poke_name(bot, event, qq)

    @classmethod
    def _build_poke_text(cls, event: Event, actor_name: str, target_name: str) -> str:
        content, _, _ = cls._extract_poke_details(event, actor_name, target_name)
        return content

    @staticmethod
    def _extract_poke_details(event: Event, actor_name: str, target_name: str) -> tuple[str, str, str]:
        raw_info = getattr(event, "raw_info", None) or []
        parts: list[str] = []
        action_parts: list[str] = []
        suffix_parts: list[str] = []
        qq_index = 0
        for item in raw_info:
            if not isinstance(item, dict):
                continue
            item_type = str(item.get("type", "")).strip()
            if item_type == "qq":
                name = actor_name if qq_index == 0 else target_name
                parts.append(f"“{name}”")
                qq_index += 1
            elif item_type == "nor":
                text = str(item.get("txt", "")).strip()
                if text:
                    parts.append(text)
                    if qq_index == 1:
                        action_parts.append(text)
                    elif qq_index >= 2:
                        suffix_parts.append(text)
        content = "".join(parts).strip()
        if not content:
            return f"“{actor_name}”戳了戳“{target_name}”", "戳了戳", ""
        return content, "".join(action_parts), "".join(suffix_parts)
