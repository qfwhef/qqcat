"""Record one delivery attempt per chunk. Only confirmed messages enter history."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from uuid import uuid4

from nonebot.adapters.onebot.v11 import Event, Message
from nonebot.adapters.onebot.v11.exception import ActionFailed

from ..adapters.onebot.message_renderer import is_valid_platform_message_id, strip_reply_segment
from ..core.async_blocking import run_blocking
from ..core.constants import normalize_bot_display_name
from ..core.logging import get_logger
from ..infrastructure.session_store import SessionStore, normalize_display_name

logger = get_logger("消息投递")
_BOT_SENDER_CACHE_TTL_SECONDS = 300.0
_BOT_SENDER_CACHE_MAX_KEYS = 1024
_BOT_SENDER_CACHE: dict[tuple[int, str, int], tuple[float, int, str | None, str | None]] = {}
_BOT_GLOBAL_NICKNAME: dict[int, str] = {}


def clear_bot_sender_cache() -> None:
    """Clear in-memory bot identity cache (primarily for tests)."""
    _BOT_SENDER_CACHE.clear()
    _BOT_GLOBAL_NICKNAME.clear()


def bot_sender_kwargs(
    sender_user_id: int | None,
    sender_nickname: str | None,
    sender_card: str | None,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {}
    if sender_user_id is not None:
        kwargs["sender_user_id"] = sender_user_id
    if sender_nickname:
        kwargs["sender_nickname"] = sender_nickname
    if sender_card:
        kwargs["sender_card"] = sender_card
    return kwargs


async def _lookup_stored_display_name(
    store: SessionStore | None,
    *,
    session_type: str,
    session_id: int,
    user_id: int,
) -> str:
    if store is None or session_id <= 0 or user_id <= 0:
        return ""
    try:
        value = await run_blocking(
            store.get_latest_sender_display_name,
            session_type=session_type,
            session_id=int(session_id),
            user_id=int(user_id),
        )
    except Exception:
        return ""
    return normalize_display_name(value) if isinstance(value, str) else ""


async def resolve_bot_sender(
    bot: Any | None,
    *,
    session_type: str,
    session_id: int,
    store: SessionStore | None = None,
) -> tuple[int | None, str | None, str | None]:
    """Resolve the bot's real QQ nickname/group card with a short TTL cache."""
    if bot is None:
        return None, None, None
    try:
        self_id = int(getattr(bot, "self_id", 0) or 0)
    except (TypeError, ValueError):
        return None, None, None
    if self_id <= 0:
        return None, None, None

    sid = int(session_id or 0)
    cache_key = (self_id, session_type, sid)
    now = time.monotonic()
    cached = _BOT_SENDER_CACHE.get(cache_key)
    if cached is not None and now - cached[0] <= _BOT_SENDER_CACHE_TTL_SECONDS:
        return cached[1], cached[2], cached[3]

    if session_type == "group" and sid > 0:
        card = ""
        nickname = ""
        getter = getattr(bot, "get_group_member_info", None)
        if callable(getter):
            try:
                info = await asyncio.wait_for(
                    getter(group_id=sid, user_id=self_id, no_cache=False),
                    timeout=2.0,
                )
                if isinstance(info, Mapping):
                    card = normalize_bot_display_name(info.get("card"))
                    nickname = normalize_bot_display_name(info.get("nickname"))
            except Exception:
                pass
        if not card:
            card = normalize_bot_display_name(
                await _lookup_stored_display_name(
                    store, session_type="group", session_id=sid, user_id=self_id,
                )
            )
        if not nickname and not card:
            nickname = _BOT_GLOBAL_NICKNAME.get(self_id, "")
        display_nick = nickname or card or None
        display_card = card or nickname or None
        if display_nick:
            _BOT_GLOBAL_NICKNAME[self_id] = display_nick
        if display_nick or display_card:
            if len(_BOT_SENDER_CACHE) >= _BOT_SENDER_CACHE_MAX_KEYS:
                _BOT_SENDER_CACHE.clear()
            _BOT_SENDER_CACHE[cache_key] = (now, self_id, display_nick, display_card)
        return self_id, display_nick, display_card

    nick = _BOT_GLOBAL_NICKNAME.get(self_id, "")
    if not nick:
        login_getter = getattr(bot, "get_login_info", None)
        if callable(login_getter):
            try:
                info = await asyncio.wait_for(login_getter(), timeout=2.0)
                if isinstance(info, Mapping):
                    candidate = normalize_bot_display_name(info.get("nickname"))
                    if candidate and candidate != str(self_id):
                        nick = candidate
            except Exception:
                pass
    if not nick:
        nick = normalize_bot_display_name(
            await _lookup_stored_display_name(
                store, session_type="private", session_id=sid, user_id=self_id,
            )
        )
    if nick:
        _BOT_GLOBAL_NICKNAME[self_id] = nick
        if len(_BOT_SENDER_CACHE) >= _BOT_SENDER_CACHE_MAX_KEYS:
            _BOT_SENDER_CACHE.clear()
        _BOT_SENDER_CACHE[cache_key] = (now, self_id, nick, None)
    return self_id, nick or None, None


async def resolve_bot_display_name(
    bot: Any | None,
    *,
    session_type: str,
    session_id: int,
    store: SessionStore | None = None,
    fallback: str = "",
) -> str:
    """Return the bot's real display name (group card > nickname > fallback/QQ)."""
    sender_uid, sender_nick, sender_card = await resolve_bot_sender(
        bot,
        session_type=session_type,
        session_id=session_id,
        store=store,
    )
    name = (sender_card or sender_nick) if session_type == "group" else (sender_nick or sender_card)
    if name:
        return name
    if fallback:
        return fallback
    return str(sender_uid) if sender_uid is not None else ""


class MissingReceipt(RuntimeError):
    """The API returned without a usable message ID."""


async def is_bot_ready(bot: Any) -> bool:
    try:
        status = await asyncio.wait_for(bot.get_status(), timeout=2)
        return (
            isinstance(status, Mapping)
            and status.get("online") is True
            and status.get("good") is True
        )
    except Exception:
        return False


def _history_text(message: Message) -> str:
    parts = []
    for segment in message:
        if segment.type == "reply":
            continue
        if segment.type == "text":
            parts.append(segment.data["text"])
        elif segment.type == "at":
            parts.append(f"[@{segment.data['qq']}]")
        else:
            parts.append(f"[{segment.type}]")
    return "".join(parts)


def _extract_reply_target_id(message: Message) -> str | None:
    for segment in message:
        if segment.type == "reply":
            raw_id = segment.data.get("id")
            if is_valid_platform_message_id(raw_id):
                return str(raw_id).strip()
    return None


async def deliver_reply(
    store: SessionStore,
    event: Event,
    messages: list[Message],
    model: str,
    send: Callable[[Message], Awaitable[Any]],
    *,
    image_description: str | None = None,
    on_first_confirmed: Callable[[], None] | None = None,
    bot: Any | None = None,
) -> None:
    chunks = [message for message in messages if message]
    if not chunks:
        raise ValueError("没有可发送的消息段")
    sender_kwargs: dict[str, Any] = {}
    if bot is not None and event is not None:
        scope = SessionStore.get_scope(event)
        sender_uid, sender_nick, sender_card = await resolve_bot_sender(
            bot,
            session_type=scope.session_type,
            session_id=scope.session_id,
            store=store,
        )
        sender_kwargs = bot_sender_kwargs(sender_uid, sender_nick, sender_card)
    reply_id = uuid4().hex
    for index, message in enumerate(chunks, 1):
        content = image_description or _history_text(message)
        reply_target = _extract_reply_target_id(message)
        await run_blocking(store.begin_delivery, event, reply_id, index, len(chunks), model)
        try:
            try:
                receipt = await send(message)
            except ActionFailed as send_exc:
                send_code = send_exc.info.get("retcode") if isinstance(send_exc.info, Mapping) else None
                if reply_target and str(send_code) == "1404":
                    plain_message = strip_reply_segment(message)
                    if plain_message:
                        logger.warning(
                            "引用目标不在网关缓存中，降级为普通消息发送 reply=%s chunk=%s target=%s",
                            reply_id,
                            index,
                            reply_target,
                        )
                        reply_target = None
                        receipt = await send(plain_message)
                    else:
                        raise
                else:
                    raise
            mid = receipt.get("message_id") if isinstance(receipt, Mapping) else None
            if (
                type(mid) not in (int, str)
                or not re.fullmatch(r"-?[0-9]{1,20}", str(mid))
                or not int(mid)
            ):
                raise MissingReceipt("QQ 未返回有效的消息 ID")
        except (Exception, asyncio.CancelledError) as exc:
            code = exc.info.get("retcode") if isinstance(exc, ActionFailed) else None
            # Gateway 1504, network loss, cancellation and malformed replies may
            # all occur after QQ received the message. Do not retry any chunk.
            status = "failed" if code is not None and str(code) not in {"0", "1504"} else "unknown"
            logger.warning(
                "投递未确认 reply=%s chunk=%s status=%s code=%s", reply_id, index, status, code
            )
            try:
                await run_blocking(
                    store.fail_delivery, reply_id, index, status, str(code or type(exc).__name__)
                )
            except Exception:
                logger.exception("投递状态更新失败 reply=%s chunk=%s", reply_id, index)
            raise
        if index == 1 and on_first_confirmed:
            on_first_confirmed()
        try:
            append_kwargs: dict[str, Any] = {
                "model_name": model,
                "platform_message_id": str(mid),
                "delivery": (reply_id, index),
                **sender_kwargs,
            }
            if reply_target:
                append_kwargs["reply_to_message_id"] = reply_target
            await run_blocking(
                store.append_assistant_message,
                event,
                content,
                **append_kwargs,
            )
        except Exception:
            logger.exception(
                "QQ 已确认但历史写入失败 reply=%s chunk=%s message_id=%s", reply_id, index, mid
            )
            raise
        logger.info(
            "投递已确认 reply=%s chunk=%s/%s message_id=%s", reply_id, index, len(chunks), mid
        )
