"""Record one delivery attempt per chunk. Only confirmed messages enter history."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from uuid import uuid4

from nonebot.adapters.onebot.v11 import Event, Message
from nonebot.adapters.onebot.v11.exception import ActionFailed

from ..core.async_blocking import run_blocking
from ..core.logging import get_logger
from ..infrastructure.session_store import SessionStore

logger = get_logger("消息投递")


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
        if segment.type == "text":
            parts.append(segment.data["text"])
        elif segment.type == "at":
            parts.append(f"[@{segment.data['qq']}]")
        else:
            parts.append(f"[{segment.type}]")
    return "".join(parts)


async def deliver_reply(
    store: SessionStore,
    event: Event,
    messages: list[Message],
    model: str,
    send: Callable[[Message], Awaitable[Any]],
    *,
    image_description: str | None = None,
    on_first_confirmed: Callable[[], None] | None = None,
) -> None:
    chunks = [message for message in messages if message]
    if not chunks:
        raise ValueError("没有可发送的消息段")
    reply_id = uuid4().hex
    for index, message in enumerate(chunks, 1):
        content = image_description or _history_text(message)
        await run_blocking(store.begin_delivery, event, reply_id, index, len(chunks), model)
        try:
            receipt = await send(message)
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
            await run_blocking(
                store.append_assistant_message,
                event,
                content,
                model_name=model,
                platform_message_id=str(mid),
                delivery=(reply_id, index),
            )
        except Exception:
            logger.exception(
                "QQ 已确认但历史写入失败 reply=%s chunk=%s message_id=%s", reply_id, index, mid
            )
            raise
        logger.info(
            "投递已确认 reply=%s chunk=%s/%s message_id=%s", reply_id, index, len(chunks), mid
        )
