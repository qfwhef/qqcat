"""QQ 图片 URL 本地落盘缓存（自动保存、按 TTL 与容量清理、支持后台预览与模型读取）。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import mimetypes
import os
import threading
import time
import uuid
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from ..core.logging import get_logger

logger = get_logger("ImageCacheStore")

_KEY_HEX_CHARS = frozenset("0123456789abcdef")
_STALE_TMP_SECONDS = 600
_VALID_SCOPES = frozenset({"all", "group", "private"})


class ImageCacheStore:
    """按 URL 自动下载并落盘缓存图片，提供定时清理、后台直出与多模态 data URL 解析。"""

    def __init__(
        self,
        *,
        cache_dir: str | Path,
        enabled: bool = True,
        scope: str = "all",
        ttl_seconds: int = 3 * 24 * 60 * 60,
        max_bytes: int = 10 * 1024 * 1024,
        model_max_bytes: int = 2 * 1024 * 1024,
        max_total_bytes: int = 500 * 1024 * 1024,
        cleanup_interval_seconds: int = 3600,
        timeout_seconds: int = 12,
        max_concurrency: int = 4,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.enabled = bool(enabled)
        self.scope = self._normalize_scope(scope)
        self.ttl_seconds = max(60, int(ttl_seconds))
        self.max_bytes = max(64 * 1024, int(max_bytes))
        self._default_model_max_bytes = max(64 * 1024, int(model_max_bytes))
        self.model_max_bytes = max(64 * 1024, min(self._default_model_max_bytes, self.max_bytes))
        self.max_total_bytes = max(self.max_bytes, int(max_total_bytes))
        self.cleanup_interval_seconds = max(300, int(cleanup_interval_seconds))
        self.timeout_seconds = max(3, int(timeout_seconds))
        self._max_concurrency = max(1, int(max_concurrency))

        self._last_cleanup_at = 0.0
        self._cleanup_lock = threading.Lock()
        self._key_locks_guard = threading.Lock()
        self._key_locks: dict[str, threading.Lock] = {}

        self._sem_loop: asyncio.AbstractEventLoop | None = None
        self._download_semaphore: asyncio.Semaphore | None = None
        self._inflight_tasks: dict[str, asyncio.Task[dict[str, Any] | None]] = {}
        self._background_tasks: set[asyncio.Task[Any]] = set()

    @staticmethod
    def _normalize_scope(scope: str | None) -> str:
        normalized = str(scope or "all").strip().lower()
        return normalized if normalized in _VALID_SCOPES else "all"

    def apply_runtime_config(
        self,
        *,
        enabled: bool | None = None,
        scope: str | None = None,
        ttl_days: int | None = None,
        max_mb: int | None = None,
        max_total_mb: int | None = None,
        cleanup_interval_minutes: int | None = None,
    ) -> None:
        """热更新图片缓存策略参数，立即对后续下载、预览及清理生效。"""
        if enabled is not None:
            self.enabled = bool(enabled)
        if scope is not None:
            self.scope = self._normalize_scope(scope)
        if ttl_days is not None:
            self.ttl_seconds = max(1, min(365, int(ttl_days))) * 86400
        if max_mb is not None:
            self.max_bytes = max(1, min(100, int(max_mb))) * 1024 * 1024
            self.model_max_bytes = max(
                64 * 1024,
                min(self._default_model_max_bytes, self.max_bytes),
            )
            if self.max_total_bytes < self.max_bytes:
                self.max_total_bytes = self.max_bytes
        if max_total_mb is not None:
            target_total = max(50, min(10240, int(max_total_mb))) * 1024 * 1024
            self.max_total_bytes = max(self.max_bytes, target_total)
        if cleanup_interval_minutes is not None:
            self.cleanup_interval_seconds = max(5, min(1440, int(cleanup_interval_minutes))) * 60

    def should_cache_session(self, session_type: str | None = None) -> bool:
        """判断当前会话类型是否开启了图片自动落盘缓存。"""
        if not self.enabled:
            return False
        if self.scope == "all":
            return True
        if session_type in {"group", "private"}:
            return session_type == self.scope
        return True

    @staticmethod
    def normalize_url(url: str) -> str:
        return str(url or "").strip()

    @classmethod
    def is_http_url(cls, url: str) -> bool:
        normalized = cls.normalize_url(url)
        if not normalized:
            return False
        parsed = urlparse(normalized)
        return parsed.scheme in {"http", "https"} and bool(parsed.netloc)

    @classmethod
    def cache_key_for_url(cls, url: str) -> str:
        return hashlib.sha256(cls.normalize_url(url).encode("utf-8")).hexdigest()

    @staticmethod
    def is_valid_cache_key(cache_key: str) -> bool:
        return len(cache_key) == 64 and all(ch in _KEY_HEX_CHARS for ch in cache_key)

    def get_cached_record(self, url: str) -> dict[str, Any] | None:
        """按图片 URL 查询未过期的本地缓存记录。"""
        normalized = self.normalize_url(url)
        if not normalized:
            return None
        return self.get_cached_record_by_key(self.cache_key_for_url(normalized))

    def get_cached_record_by_key(self, cache_key: str) -> dict[str, Any] | None:
        """按 SHA-256 缓存键查询未过期的本地缓存记录。"""
        if not self.is_valid_cache_key(cache_key):
            return None
        meta_path = self.cache_dir / f"{cache_key}.json"
        meta = self._load_meta(meta_path)
        if not meta:
            return None
        file_name = str(meta.get("file_name") or "").strip()
        if not file_name or Path(file_name).name != file_name:
            return None
        saved_at = float(meta.get("saved_at") or 0)
        if time.time() - saved_at > self.ttl_seconds:
            return None
        data_path = self.cache_dir / file_name
        if not data_path.is_file():
            return None
        try:
            size_bytes = int(meta.get("size_bytes") or data_path.stat().st_size)
        except OSError:
            return None
        if size_bytes <= 0:
            return None
        mime_type = str(meta.get("mime_type") or "").strip().lower()
        return {
            "cache_key": cache_key,
            "url": str(meta.get("url") or ""),
            "file_name": file_name,
            "path": data_path,
            "mime_type": mime_type or "image/png",
            "saved_at": saved_at,
            "size_bytes": size_bytes,
        }

    def schedule_cache_urls(
        self,
        urls: Iterable[str],
        *,
        session_type: str | None = None,
    ) -> list[asyncio.Task[Any]]:
        """在后台异步下载并落盘保存指定图片 URL 列表，不阻塞主链路。"""
        if not self.should_cache_session(session_type):
            return []
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return []

        tasks: list[asyncio.Task[Any]] = []
        seen: set[str] = set()
        for raw_url in urls:
            normalized = self.normalize_url(raw_url)
            if not normalized or normalized in seen or not self.is_http_url(normalized):
                continue
            seen.add(normalized)
            if self.get_cached_record(normalized) is not None:
                continue
            task = asyncio.create_task(self._cache_url_quietly(normalized))
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
            tasks.append(task)
        return tasks

    async def cache_url(self, url: str) -> dict[str, Any] | None:
        """确保图片已落盘缓存并返回元数据记录；失败返回 None。"""
        normalized = self.normalize_url(url)
        if not self.is_http_url(normalized):
            return None

        existing = self.get_cached_record(normalized)
        if existing is not None:
            return existing

        cache_key = self.cache_key_for_url(normalized)
        inflight = self._inflight_tasks.get(cache_key)
        if inflight is not None and not inflight.done():
            return await asyncio.shield(inflight)

        async def _runner() -> dict[str, Any] | None:
            semaphore = self._get_semaphore()
            async with semaphore:
                try:
                    return await asyncio.to_thread(self.ensure_cached_sync, normalized)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("图片下载落盘失败: url=%s err=%s", normalized, exc)
                    return None

        task = asyncio.create_task(_runner())
        self._inflight_tasks[cache_key] = task
        try:
            return await asyncio.shield(task)
        finally:
            if self._inflight_tasks.get(cache_key) is task:
                self._inflight_tasks.pop(cache_key, None)

    async def resolve_for_model(self, url: str) -> str | None:
        """将图片 URL 解析成可复用的 data URL（供多模态模型使用）。"""
        normalized = self.normalize_url(url)
        if not normalized:
            return None
        try:
            existing = self.get_cached_record(normalized)
            if existing is not None:
                return await asyncio.to_thread(self._read_record_as_data_url, existing, normalized)
            if not self.enabled:
                return await asyncio.to_thread(self._download_for_model_in_memory, normalized)
            record = await self.cache_url(normalized)
            if not record:
                return None
            return await asyncio.to_thread(self._read_record_as_data_url, record, normalized)
        except Exception as exc:  # noqa: BLE001
            logger.warning("图片缓存解析失败，回退原始 URL: %s, err=%s", normalized, exc)
            return None

    def ensure_cached_sync(self, url: str) -> dict[str, Any]:
        """同步下载并原子写入缓存文件与元数据。"""
        normalized = self.normalize_url(url)
        if not self.is_http_url(normalized):
            raise ValueError("仅支持 http/https 图片链接")

        self._cleanup_expired_if_needed()
        cache_key = self.cache_key_for_url(normalized)
        key_lock = self._get_key_lock(cache_key)
        with key_lock:
            existing = self.get_cached_record_by_key(cache_key)
            if existing is not None:
                return existing

            payload, mime_type = self._download_image(normalized)
            now = time.time()
            extension = self._guess_extension(mime_type, normalized)
            file_name = f"{cache_key}{extension}"
            data_path = self.cache_dir / file_name
            meta_path = self.cache_dir / f"{cache_key}.json"

            self._atomic_write_bytes(data_path, payload)
            self._atomic_write_text(
                meta_path,
                json.dumps(
                    {
                        "url": normalized,
                        "file_name": file_name,
                        "mime_type": mime_type,
                        "saved_at": now,
                        "size_bytes": len(payload),
                    },
                    ensure_ascii=False,
                ),
            )
            return {
                "cache_key": cache_key,
                "url": normalized,
                "file_name": file_name,
                "path": data_path,
                "mime_type": mime_type,
                "saved_at": now,
                "size_bytes": len(payload),
            }

    async def cleanup_expired_async(self, *, force: bool = True) -> dict[str, int]:
        """异步执行过期与超容量图片清理。"""
        return await asyncio.to_thread(self.cleanup_expired, force=force)

    async def get_stats_async(self) -> dict[str, Any]:
        """异步获取图片缓存占用与策略统计。"""
        return await asyncio.to_thread(self.get_stats)

    def get_stats(self) -> dict[str, Any]:
        """扫描缓存目录，返回图片数量、占用空间、过期数量与当前生效策略。"""
        now = time.time()
        self.cache_dir.mkdir(parents=True, exist_ok=True)

        valid_count = 0
        valid_bytes = 0
        expired_count = 0
        expired_bytes = 0
        orphan_count = 0
        orphan_bytes = 0
        referenced_names: set[str] = set()

        for meta_path in list(self.cache_dir.glob("*.json")):
            referenced_names.add(meta_path.name)
            meta = self._load_meta(meta_path)
            if not meta:
                orphan_count += 1
                continue
            file_name = str(meta.get("file_name") or "").strip()
            safe_name = Path(file_name).name if file_name else ""
            data_path = (self.cache_dir / safe_name) if safe_name else None
            if data_path is None or not data_path.is_file():
                orphan_count += 1
                continue
            referenced_names.add(data_path.name)
            size_bytes = self._safe_file_size(data_path)
            saved_at = float(meta.get("saved_at") or 0)
            if now - saved_at > self.ttl_seconds:
                expired_count += 1
                expired_bytes += size_bytes
            else:
                valid_count += 1
                valid_bytes += size_bytes

        for entry in list(self.cache_dir.iterdir()):
            if not entry.is_file() or entry.name in referenced_names:
                continue
            orphan_count += 1
            orphan_bytes += self._safe_file_size(entry)

        total_bytes = valid_bytes + expired_bytes + orphan_bytes
        usage_percent = (
            round(min(100.0, (total_bytes / self.max_total_bytes) * 100.0), 1)
            if self.max_total_bytes > 0
            else 0.0
        )
        last_cleanup_at = (
            datetime.fromtimestamp(self._last_cleanup_at).strftime("%Y-%m-%d %H:%M:%S")
            if self._last_cleanup_at > 0
            else None
        )
        return {
            "cache_dir": str(self.cache_dir),
            "enabled": bool(self.enabled),
            "scope": self.scope,
            "ttl_days": max(1, round(self.ttl_seconds / 86400)),
            "max_mb": max(1, round(self.max_bytes / (1024 * 1024))),
            "max_total_mb": max(1, round(self.max_total_bytes / (1024 * 1024))),
            "cleanup_interval_minutes": max(1, round(self.cleanup_interval_seconds / 60)),
            "file_count": valid_count,
            "expired_count": expired_count,
            "orphan_count": orphan_count,
            "valid_bytes": valid_bytes,
            "total_bytes": total_bytes,
            "max_total_bytes": self.max_total_bytes,
            "usage_percent": usage_percent,
            "last_cleanup_at": last_cleanup_at,
        }

    async def clear_all_async(self) -> dict[str, int]:
        """异步清空全部本地图片缓存。"""
        return await asyncio.to_thread(self.clear_all)

    def clear_all(self) -> dict[str, int]:
        """清空缓存目录中的全部图片与元数据文件。"""
        with self._cleanup_lock:
            self._last_cleanup_at = time.time()
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            removed_count = 0
            freed_bytes = 0
            referenced_names: set[str] = set()

            for meta_path in list(self.cache_dir.glob("*.json")):
                referenced_names.add(meta_path.name)
                try:
                    meta = self._load_meta(meta_path)
                    file_name = str(meta.get("file_name") or "").strip() if meta else ""
                    safe_name = Path(file_name).name if file_name else ""
                    data_path = (self.cache_dir / safe_name) if safe_name else None
                    if data_path is not None and data_path.is_file() and not data_path.is_symlink():
                        referenced_names.add(data_path.name)
                        freed_bytes += self._safe_file_size(data_path)
                        data_path.unlink(missing_ok=True)
                    if not meta_path.is_symlink():
                        meta_path.unlink(missing_ok=True)
                    removed_count += 1
                except OSError:
                    continue

            for entry in list(self.cache_dir.iterdir()):
                if entry.name in referenced_names or entry.is_symlink() or not entry.is_file():
                    continue
                try:
                    freed_bytes += self._safe_file_size(entry)
                    entry.unlink(missing_ok=True)
                    removed_count += 1
                except OSError:
                    continue

            logger.info(
                "已清空全部图片缓存: removed=%s freed=%.2fMB",
                removed_count,
                freed_bytes / (1024 * 1024),
            )
            return {
                "removed_count": removed_count,
                "freed_bytes": freed_bytes,
                "remaining_count": 0,
                "remaining_bytes": 0,
            }

    def cleanup_expired(self, *, force: bool = False) -> dict[str, int]:
        """清理超过 TTL 的图片、孤儿文件，并在超出总容量上限时淘汰最旧缓存。"""
        now = time.time()
        if not force and now - self._last_cleanup_at < 300:
            return {"removed_count": 0, "freed_bytes": 0, "remaining_count": 0, "remaining_bytes": 0}

        with self._cleanup_lock:
            now = time.time()
            if not force and now - self._last_cleanup_at < 300:
                return {
                    "removed_count": 0,
                    "freed_bytes": 0,
                    "remaining_count": 0,
                    "remaining_bytes": 0,
                }
            self._last_cleanup_at = now
            self.cache_dir.mkdir(parents=True, exist_ok=True)

            removed_count = 0
            freed_bytes = 0
            referenced_names: set[str] = set()
            valid_entries: list[tuple[float, int, Path, Path]] = []

            for meta_path in list(self.cache_dir.glob("*.json")):
                try:
                    meta = self._load_meta(meta_path)
                    if not meta:
                        meta_path.unlink(missing_ok=True)
                        removed_count += 1
                        continue

                    file_name = str(meta.get("file_name") or "").strip()
                    saved_at = float(meta.get("saved_at") or 0)
                    safe_name = Path(file_name).name if file_name else ""
                    data_path = (self.cache_dir / safe_name) if safe_name else None

                    expired = now - saved_at > self.ttl_seconds
                    missing_data = data_path is None or not data_path.is_file()
                    if expired or missing_data:
                        if data_path is not None and data_path.is_file():
                            freed_bytes += self._safe_file_size(data_path)
                            data_path.unlink(missing_ok=True)
                        meta_path.unlink(missing_ok=True)
                        removed_count += 1
                        continue

                    size_bytes = self._safe_file_size(data_path)
                    referenced_names.add(meta_path.name)
                    referenced_names.add(data_path.name)
                    valid_entries.append((saved_at, size_bytes, meta_path, data_path))
                except Exception:  # noqa: BLE001
                    continue

            # 清理孤儿文件或残留临时文件
            for entry in list(self.cache_dir.iterdir()):
                if not entry.is_file() or entry.name in referenced_names:
                    continue
                try:
                    stat = entry.stat()
                    age = now - stat.st_mtime
                    if entry.name.endswith(".tmp"):
                        if age > _STALE_TMP_SECONDS:
                            freed_bytes += stat.st_size
                            entry.unlink(missing_ok=True)
                            removed_count += 1
                    elif age > self.ttl_seconds:
                        freed_bytes += stat.st_size
                        entry.unlink(missing_ok=True)
                        removed_count += 1
                except OSError:
                    continue

            # 总容量保护：超过上限时按最早 saved_at 淘汰
            total_bytes = sum(item[1] for item in valid_entries)
            if total_bytes > self.max_total_bytes:
                valid_entries.sort(key=lambda item: item[0])
                kept: list[tuple[float, int, Path, Path]] = []
                for saved_at, size_bytes, meta_path, data_path in valid_entries:
                    if total_bytes > self.max_total_bytes:
                        try:
                            data_path.unlink(missing_ok=True)
                            meta_path.unlink(missing_ok=True)
                            total_bytes -= size_bytes
                            freed_bytes += size_bytes
                            removed_count += 1
                        except OSError:
                            kept.append((saved_at, size_bytes, meta_path, data_path))
                    else:
                        kept.append((saved_at, size_bytes, meta_path, data_path))
                valid_entries = kept

            stats = {
                "removed_count": removed_count,
                "freed_bytes": freed_bytes,
                "remaining_count": len(valid_entries),
                "remaining_bytes": sum(item[1] for item in valid_entries),
            }
            if removed_count > 0:
                logger.info(
                    "图片缓存清理完成: removed=%s freed=%.2fMB remaining=%s total=%.2fMB",
                    stats["removed_count"],
                    stats["freed_bytes"] / (1024 * 1024),
                    stats["remaining_count"],
                    stats["remaining_bytes"] / (1024 * 1024),
                )
            return stats

    async def _cache_url_quietly(self, url: str) -> None:
        try:
            await self.cache_url(url)
        except Exception as exc:  # noqa: BLE001
            logger.debug("后台图片落盘异常: url=%s err=%s", url, exc)

    def _read_record_as_data_url(self, record: dict[str, Any], url: str) -> str | None:
        data_path = Path(record["path"])
        if not data_path.is_file():
            return None
        payload = data_path.read_bytes()
        if not payload:
            return None
        if len(payload) > self.model_max_bytes:
            logger.info(
                "缓存图片超过模型单图上限(%s > %s bytes)，回退原始 URL: %s",
                len(payload),
                self.model_max_bytes,
                url,
            )
            return None
        mime_type = str(record.get("mime_type") or "").strip().lower()
        return self._to_data_url(payload, mime_type or self._guess_mime(payload, url))

    def _get_semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._download_semaphore is None or self._sem_loop is not loop:
            self._download_semaphore = asyncio.Semaphore(self._max_concurrency)
            self._sem_loop = loop
        return self._download_semaphore

    def _get_key_lock(self, cache_key: str) -> threading.Lock:
        with self._key_locks_guard:
            if len(self._key_locks) > 2048:
                idle_keys = [k for k, lk in self._key_locks.items() if not lk.locked()]
                for k in idle_keys[:1024]:
                    self._key_locks.pop(k, None)
            lock = self._key_locks.get(cache_key)
            if lock is None:
                lock = threading.Lock()
                self._key_locks[cache_key] = lock
            return lock

    def _download_for_model_in_memory(self, url: str) -> str | None:
        if not self.is_http_url(url):
            return None
        payload, mime_type = self._download_image(url, max_bytes=self.model_max_bytes)
        return self._to_data_url(payload, mime_type)

    def _download_image(self, url: str, *, max_bytes: int | None = None) -> tuple[bytes, str]:
        limit_bytes = max(64 * 1024, int(max_bytes if max_bytes is not None else self.max_bytes))
        request = Request(
            url=url,
            headers={
                "User-Agent": "Mozilla/5.0 (compatible; QQCatBot/1.0)",
                "Accept": "image/*,*/*;q=0.8",
            },
            method="GET",
        )
        with urlopen(request, timeout=self.timeout_seconds) as response:
            payload = response.read(limit_bytes + 1)
            if len(payload) > limit_bytes:
                raise ValueError(f"图片过大，超过限制 {limit_bytes} bytes")
            if not payload:
                raise ValueError("下载内容为空")
            content_type = str(response.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        mime_type = content_type if content_type.startswith("image/") else self._guess_mime(payload, url)
        if not mime_type.startswith("image/"):
            raise ValueError(f"非图片内容: content_type={content_type or 'unknown'}")
        return payload, mime_type

    def _atomic_write_bytes(self, target: Path, payload: bytes) -> None:
        tmp_path = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            tmp_path.write_bytes(payload)
            os.replace(tmp_path, target)
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

    def _atomic_write_text(self, target: Path, content: str) -> None:
        tmp_path = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            tmp_path.write_text(content, encoding="utf-8")
            os.replace(tmp_path, target)
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

    @staticmethod
    def _safe_file_size(path: Path) -> int:
        try:
            return path.stat().st_size
        except OSError:
            return 0

    @staticmethod
    def _load_meta(meta_path: Path) -> dict[str, Any] | None:
        if not meta_path.exists():
            return None
        try:
            raw = meta_path.read_text(encoding="utf-8").strip()
            parsed = json.loads(raw) if raw else {}
            return parsed if isinstance(parsed, dict) else None
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _guess_mime(payload: bytes, url: str) -> str:
        if payload.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        if payload.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if payload.startswith(b"GIF87a") or payload.startswith(b"GIF89a"):
            return "image/gif"
        if payload[:4] == b"RIFF" and payload[8:12] == b"WEBP":
            return "image/webp"
        if payload.startswith(b"BM"):
            return "image/bmp"
        guessed, _ = mimetypes.guess_type(url)
        return str(guessed or "application/octet-stream").lower()

    @staticmethod
    def _guess_extension(mime_type: str, url: str) -> str:
        if mime_type == "image/jpeg":
            return ".jpg"
        if mime_type == "image/webp":
            return ".webp"
        ext = mimetypes.guess_extension(mime_type or "", strict=False)
        if ext:
            return ".jpg" if ext in {".jpe", ".jpeg"} else ext
        from_url = os.path.splitext(url.split("?", 1)[0])[1]
        return from_url if from_url else ".img"

    @staticmethod
    def _to_data_url(payload: bytes, mime_type: str) -> str:
        encoded = base64.b64encode(payload).decode("ascii")
        safe_mime = mime_type if mime_type.startswith("image/") else "image/png"
        return f"data:{safe_mime};base64,{encoded}"

    def _cleanup_expired_if_needed(self) -> None:
        self.cleanup_expired(force=False)
