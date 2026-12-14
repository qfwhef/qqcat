"""Dependency container."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..adapters.onebot import MessageParser
from ..application.admin_auth_service import AdminAuthService
from ..application.admin_service import AdminService
from ..application.ai_service import AIService
from ..application.chat_export_service import ChatExportService
from ..application.chat_service import ChatService
from ..application.command_service import CommandService
from ..application.config_service import ConfigService
from ..application.minecraft_service import MinecraftService
from ..application.secret_service import SecretService, secret_service
from ..application.scheduled_task_service import ScheduledTaskService
from ..core.config import settings
from ..infrastructure.image_cache_store import ImageCacheStore
from ..infrastructure.runtime_config_store import RuntimeConfigStore, runtime_config_store
from ..infrastructure.session_store import SessionStore, session_store
from ..tools import ToolRegistry


@dataclass(slots=True)
class AppContainer:
    parser: MessageParser
    image_cache_store: ImageCacheStore
    session_store: SessionStore
    runtime_config_store: RuntimeConfigStore
    secret_service: SecretService
    tools: ToolRegistry
    command_service: CommandService
    chat_export_service: ChatExportService
    ai_service: AIService
    chat_service: ChatService
    config_service: ConfigService
    minecraft_service: MinecraftService
    scheduled_task_service: ScheduledTaskService
    admin_auth_service: AdminAuthService
    admin_service: AdminService


_container: AppContainer | None = None


def _build_image_cache_store() -> ImageCacheStore:
    project_root = Path(__file__).resolve().parents[3]
    cache_dir = Path(settings.image_cache_dir)
    if not cache_dir.is_absolute():
        cache_dir = project_root / cache_dir
    store = ImageCacheStore(
        cache_dir=cache_dir,
        enabled=settings.enable_image_cache,
        scope=settings.image_cache_scope,
        ttl_seconds=settings.image_cache_ttl_seconds,
        max_bytes=settings.image_cache_max_bytes,
        model_max_bytes=settings.image_model_max_bytes,
        max_total_bytes=settings.image_cache_max_total_bytes,
        cleanup_interval_seconds=settings.image_cache_cleanup_interval_seconds,
        timeout_seconds=settings.image_download_timeout_seconds,
    )
    try:
        snapshot = runtime_config_store.get_runtime_snapshot()
        store.apply_runtime_config(
            enabled=bool(snapshot.get("enable_image_cache", True)),
            scope=str(snapshot.get("image_cache_scope") or "all"),
            ttl_days=int(snapshot.get("image_cache_ttl_days") or 3),
            max_mb=int(snapshot.get("image_cache_max_mb") or 10),
            max_total_mb=int(snapshot.get("image_cache_max_total_mb") or 500),
            cleanup_interval_minutes=int(snapshot.get("image_cache_cleanup_interval_minutes") or 60),
        )
    except Exception:  # noqa: BLE001
        pass
    return store


def get_container() -> AppContainer:
    global _container
    if _container is not None:
        return _container

    parser = MessageParser()
    image_cache_store = _build_image_cache_store()
    admin_auth_service = AdminAuthService(secret_service)
    admin_auth_service.bootstrap()
    tools = ToolRegistry(secret_service)
    command_service = CommandService(
        session_store=session_store,
        default_reply_rate=settings.default_reply_rate,
    )
    chat_export_service = ChatExportService(session_store=session_store)
    ai_service = AIService(
        session_store=session_store,
        runtime_config_store=runtime_config_store,
        parser=parser,
        tools=tools,
        secret_service_instance=secret_service,
        image_cache_store=image_cache_store,
    )
    chat_service = ChatService(
        parser=parser,
        session_store=session_store,
        command_service=command_service,
        ai_service=ai_service,
        image_cache_store=image_cache_store,
        chat_export_service=chat_export_service,
        admin_auth_service=admin_auth_service,
    )
    config_service = ConfigService(runtime_config_store=runtime_config_store)
    minecraft_service = MinecraftService(secret_service)
    scheduled_task_service = ScheduledTaskService(
        ai_service=ai_service,
        image_cache_store=image_cache_store,
    )
    admin_service = AdminService(
        runtime_config_store=runtime_config_store,
        secret_service=secret_service,
        admin_auth_service=admin_auth_service,
        minecraft_service=minecraft_service,
        scheduled_task_service=scheduled_task_service,
        tools=tools,
        image_cache_store=image_cache_store,
        chat_export_service=chat_export_service,
    )

    _container = AppContainer(
        parser=parser,
        image_cache_store=image_cache_store,
        session_store=session_store,
        runtime_config_store=runtime_config_store,
        secret_service=secret_service,
        tools=tools,
        command_service=command_service,
        chat_export_service=chat_export_service,
        ai_service=ai_service,
        chat_service=chat_service,
        config_service=config_service,
        minecraft_service=minecraft_service,
        scheduled_task_service=scheduled_task_service,
        admin_auth_service=admin_auth_service,
        admin_service=admin_service,
    )
    return _container
