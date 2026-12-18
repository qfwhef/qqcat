"""Admin routes."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response, status
from fastapi.responses import FileResponse
from nonebot import get_bots
from pydantic import BaseModel, Field

from ...application.chat_export_service import ExportedChatFile
from ...application.delivery import resolve_bot_sender
from ...application.prompt_defaults import (
    DEFAULT_PROMPT_BASE,
    DEFAULT_PROMPT_LOGIC_AT_ME,
    DEFAULT_PROMPT_LOGIC_GROUP,
    DEFAULT_PROMPT_LOGIC_POKE,
    DEFAULT_PROMPT_LOGIC_PRIVATE,
    DEFAULT_PROMPT_SUMMARY_SYSTEM,
)
from ...bootstrap.container import get_container
from ...core.async_blocking import run_blocking
from ...infrastructure.session_store import normalize_display_name

router = APIRouter(prefix="/admin", tags=["admin"])

ADMIN_MENUS = [
    {"key": "overview", "label": "概览", "path": "/admin-ui/overview"},
    {"key": "health", "label": "系统检测", "path": "/admin-ui/health"},
    {"key": "runtime", "label": "AI 运行配置", "path": "/admin-ui/runtime"},
    {"key": "tools", "label": "工具管理", "path": "/admin-ui/tools"},
    {"key": "mcp", "label": "MCP 服务", "path": "/admin-ui/mcp"},
    {"key": "scheduled-tasks", "label": "定时任务", "path": "/admin-ui/scheduled-tasks"},
    {"key": "prompts", "label": "提示词", "path": "/admin-ui/prompts"},
    {"key": "access", "label": "访问控制", "path": "/admin-ui/access"},
    {"key": "session-configs", "label": "会话配置", "path": "/admin-ui/session-configs"},
    {"key": "messages", "label": "消息查询", "path": "/admin-ui/messages"},
    {"key": "summaries", "label": "摘要查询", "path": "/admin-ui/summaries"},
    {"key": "ai-calls", "label": "AI 调用日志", "path": "/admin-ui/ai-calls"},
]


class AdminLoginPayload(BaseModel):
    qq: int
    token: str = ""


class ReplyRatePayload(BaseModel):
    default_reply_rate: int = Field(ge=0, le=100)


class RuntimeConfigPayload(BaseModel):
    ai_base_url: str | None = None
    text_model: str | None = None
    vision_model: str | None = None
    image_model: str | None = None
    text_model_fallback: list[str] | None = None
    vision_model_fallback: list[str] | None = None
    default_reply_rate: int | None = Field(default=None, ge=0, le=100)
    enable_tools: bool | None = None
    enable_image_group: bool | None = None
    enable_thinking: bool | None = None
    max_tokens: int | None = Field(default=None, ge=64, le=32768)
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    top_p: float | None = Field(default=None, ge=0.0, le=1.0)
    presence_penalty: float | None = Field(default=None, ge=-2.0, le=2.0)
    frequency_penalty: float | None = Field(default=None, ge=-2.0, le=2.0)
    enable_summary_memory: bool | None = None
    summary_only_group: bool | None = None
    summary_trigger_rounds: int | None = Field(default=None, ge=1, le=2000)
    summary_keep_recent_messages: int | None = Field(default=None, ge=1, le=500)
    summary_cooldown_seconds: int | None = Field(default=None, ge=0, le=86400)
    summary_min_new_messages: int | None = Field(default=None, ge=1, le=500)
    minecraft_notify_groups: list[int] | None = None
    max_history: int | None = Field(default=None, ge=1, le=500)
    enable_image_cache: bool | None = None
    image_cache_scope: str | None = None
    image_cache_ttl_days: int | None = Field(default=None, ge=1, le=365)
    image_cache_max_mb: int | None = Field(default=None, ge=1, le=100)
    image_cache_max_total_mb: int | None = Field(default=None, ge=50, le=10240)
    image_cache_cleanup_interval_minutes: int | None = Field(default=None, ge=5, le=1440)
    log_level: str | None = None


class RuntimeTestPayload(BaseModel):
    ai_base_url: str | None = None
    text_model: str | None = None
    enable_tools: bool | None = None


class BlocklistPayload(BaseModel):
    blocked_groups: list[int] | None = None
    blocked_users: list[int] | None = None


class FeaturePayload(BaseModel):
    enable_summary_memory: bool | None = None
    summary_only_group: bool | None = None
    enable_tools: bool | None = None
    enable_image_group: bool | None = None


class PromptPayload(BaseModel):
    prompt_base: str | None = None
    prompt_logic_private: str | None = None
    prompt_logic_at_me: str | None = None
    prompt_logic_poke: str | None = None
    prompt_logic_group: str | None = None
    prompt_summary_system: str | None = None


class SecretUpdatePayload(BaseModel):
    secret_value: str
    value_hint: str | None = None


class HttpToolCreatePayload(BaseModel):
    tool_name: str
    display_name: str | None = None
    description: str
    parameters_json: dict[str, Any] | None = None
    method: str = "GET"
    url: str
    headers_json: dict[str, Any] | None = None
    body_template: str | None = None
    timeout_seconds: int = Field(default=15, ge=1, le=300)
    is_enabled: bool = True


class PythonToolCreatePayload(BaseModel):
    tool_name: str
    display_name: str | None = None
    description: str
    parameters_json: dict[str, Any] | None = None
    python_code: str
    python_entry: str = "main"
    python_allow_network: bool = False
    python_timeout_seconds: int = Field(default=8, ge=1, le=60)
    is_enabled: bool = True


class ScheduledTaskCreatePayload(BaseModel):
    name: str
    description: str | None = None
    status: str = "active"
    schedule_type: str
    cron_expression: str | None = None
    run_at: str | None = None
    interval_seconds: int | None = Field(default=None, ge=1, le=31536000)
    target_type: str
    target_ids: list[int]
    message_content: str


class ScheduledTaskUpdatePayload(BaseModel):
    name: str | None = None
    description: str | None = None
    status: str | None = None
    schedule_type: str | None = None
    cron_expression: str | None = None
    run_at: str | None = None
    interval_seconds: int | None = Field(default=None, ge=1, le=31536000)
    target_type: str | None = None
    target_ids: list[int] | None = None
    message_content: str | None = None


class ToolUpdatePayload(BaseModel):
    display_name: str | None = None
    description: str | None = None
    parameters_json: dict[str, Any] | None = None
    method: str | None = None
    url: str | None = None
    headers_json: dict[str, Any] | None = None
    body_template: str | None = None
    timeout_seconds: int | None = Field(default=None, ge=1, le=300)
    python_code: str | None = None
    python_entry: str | None = None
    python_allow_network: bool | None = None
    python_timeout_seconds: int | None = Field(default=None, ge=1, le=60)
    is_enabled: bool | None = None


class McpServerCreatePayload(BaseModel):
    server_name: str
    display_name: str | None = None
    transport: str
    command: str | None = None
    args_json: list[Any] | None = None
    env_json: dict[str, Any] | None = None
    url: str | None = None
    headers_json: dict[str, Any] | None = None
    timeout_seconds: int = Field(default=15, ge=1, le=120)
    is_enabled: bool = True
    admin_only: bool = True


class McpServerUpdatePayload(BaseModel):
    display_name: str | None = None
    transport: str | None = None
    command: str | None = None
    args_json: list[Any] | None = None
    env_json: dict[str, Any] | None = None
    url: str | None = None
    headers_json: dict[str, Any] | None = None
    timeout_seconds: int | None = Field(default=None, ge=1, le=120)
    is_enabled: bool | None = None
    admin_only: bool | None = None


class McpToolUpdatePayload(BaseModel):
    display_name: str | None = None
    description: str | None = None
    parameters_json: dict[str, Any] | None = None
    is_enabled: bool | None = None
    admin_only: bool | None = None


class McpNpmDownloadPayload(BaseModel):
    package_name: str = Field(min_length=1, max_length=214)


class AdminUserCreatePayload(BaseModel):
    user_id: int
    nickname: str | None = None
    is_active: bool = True


class AdminUserUpdatePayload(BaseModel):
    nickname: str | None = None
    is_active: bool | None = None


class GroupConfigPayload(BaseModel):
    group_name: str | None = None
    reply_rate: int | None = Field(default=None, ge=0, le=100)
    is_sleeping: bool | None = None
    enable_ai: bool | None = None
    enable_summary: bool | None = None


class PrivateConfigPayload(BaseModel):
    user_nickname: str | None = None
    reply_rate: int | None = Field(default=None, ge=0, le=100)
    is_sleeping: bool | None = None
    enable_ai: bool | None = None
    enable_summary: bool | None = None


class MessageUpdatePayload(BaseModel):
    sender_user_id: int | None = None
    sender_nickname: str | None = None
    sender_card: str | None = None
    group_name: str | None = None
    peer_nickname: str | None = None
    role: str | None = None
    message_type: str | None = None
    content_text: str | None = None
    tool_name: str | None = None
    tool_args_json: dict[str, Any] | None = None
    model_name: str | None = None
    quoted_text: str | None = None
    is_reply: bool | None = None
    is_at_bot: bool | None = None


class MessageBatchDeletePayload(BaseModel):
    message_ids: list[int] = Field(default_factory=list)


class SummaryCreatePayload(BaseModel):
    session_id: int
    session_name: str | None = None
    summary_text: str
    summary_json: dict[str, Any] | None = None
    source_start_message_id: int | None = None
    source_end_message_id: int | None = None
    source_message_count: int | None = None
    created_by_model: str | None = None
    is_active: bool = True


class SummaryUpdatePayload(BaseModel):
    session_name: str | None = None
    summary_text: str | None = None
    summary_json: dict[str, Any] | None = None
    source_start_message_id: int | None = None
    source_end_message_id: int | None = None
    source_message_count: int | None = None
    created_by_model: str | None = None
    is_active: bool | None = None


def _model_dump(model: BaseModel, *, exclude_none: bool = True) -> dict[str, Any]:
    dump_kwargs: dict[str, Any] = {"exclude_none": True} if exclude_none else {"exclude_unset": True}
    if hasattr(model, "model_dump"):
        return dict(model.model_dump(**dump_kwargs))
    return dict(model.dict(**dump_kwargs))


def _get_current_admin(request: Request, x_admin_token: str | None) -> dict[str, Any]:
    container = get_container()
    try:
        return container.admin_auth_service.get_current_admin(
            session_cookie=request.cookies.get(container.admin_auth_service.session_cookie_name),
            x_admin_token=x_admin_token,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc


def _changed_by(admin: dict[str, Any]) -> str:
    user_id = admin.get("user_id")
    nickname = str(admin.get("nickname") or "admin")
    return f"{nickname}({user_id})" if user_id is not None else nickname


def _page_result(items: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "items": items,
        "page": 1,
        "page_size": len(items),
        "total": len(items),
    }


def _legacy_config() -> dict[str, Any]:
    container = get_container()
    runtime_config = container.admin_service.get_runtime_config()
    prompts = container.admin_service.get_prompts()
    blocklist = container.admin_service.get_blocklist()
    return {
        **runtime_config,
        **prompts,
        **blocklist,
    }


@router.post("/auth/login")
async def admin_login(payload: AdminLoginPayload, response: Response) -> dict[str, Any]:
    container = get_container()
    try:
        admin_user = container.admin_auth_service.login(payload.qq, payload.token)
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    session_cookie = container.admin_auth_service.create_session_cookie(
        admin_user["user_id"],
        admin_user["nickname"],
    )
    response.set_cookie(
        key=container.admin_auth_service.session_cookie_name,
        value=session_cookie,
        httponly=True,
        samesite="lax",
        max_age=container.admin_auth_service.session_max_age_seconds,
        path="/",
    )
    return {
        "user": {
            **admin_user,
            "auth_mode": "cookie",
        },
        "menus": ADMIN_MENUS,
    }


@router.post("/auth/logout")
async def admin_logout(response: Response) -> dict[str, Any]:
    response.delete_cookie(key=get_container().admin_auth_service.session_cookie_name, path="/")
    return {"status": "ok"}


@router.get("/auth/me")
async def admin_me(
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    return {
        "user": admin,
        "menus": ADMIN_MENUS,
    }


@router.get("/overview")
async def get_overview(
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    _get_current_admin(request, x_admin_token)
    return get_container().admin_service.get_overview()


@router.get("/health")
async def get_health(
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    _get_current_admin(request, x_admin_token)
    return await get_container().admin_service.get_health(run_ai_check=False)


@router.post("/health/check")
async def check_health(
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    _get_current_admin(request, x_admin_token)
    return await get_container().admin_service.get_health(run_ai_check=True)


@router.get("/runtime-config")
async def get_runtime_config(
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    _get_current_admin(request, x_admin_token)
    return get_container().admin_service.get_runtime_config()


@router.put("/runtime-config")
async def update_runtime_config(
    payload: RuntimeConfigPayload,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    try:
        return get_container().admin_service.update_runtime_config(
            _model_dump(payload, exclude_none=False),
            changed_by=_changed_by(admin),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/image-cache/stats")
async def get_image_cache_stats(
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    _get_current_admin(request, x_admin_token)
    return await get_container().admin_service.get_image_cache_stats()


@router.post("/image-cache/cleanup")
async def cleanup_image_cache(
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    return await get_container().admin_service.cleanup_image_cache(
        changed_by=_changed_by(admin),
    )


@router.post("/image-cache/clear")
async def clear_image_cache(
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    return await get_container().admin_service.clear_image_cache(
        changed_by=_changed_by(admin),
    )


@router.post("/runtime-config/test-ai")
async def test_runtime_ai(
    payload: RuntimeTestPayload,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    _get_current_admin(request, x_admin_token)
    return await get_container().admin_service.test_ai_connection(_model_dump(payload))


@router.get("/prompts")
async def get_prompts(
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    _get_current_admin(request, x_admin_token)
    return get_container().admin_service.get_prompts()


@router.get("/prompts/defaults")
async def get_prompt_defaults(
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    _get_current_admin(request, x_admin_token)
    return {
        "prompt_base": DEFAULT_PROMPT_BASE,
        "prompt_logic_private": DEFAULT_PROMPT_LOGIC_PRIVATE,
        "prompt_logic_at_me": DEFAULT_PROMPT_LOGIC_AT_ME,
        "prompt_logic_poke": DEFAULT_PROMPT_LOGIC_POKE,
        "prompt_logic_group": DEFAULT_PROMPT_LOGIC_GROUP,
        "prompt_summary_system": DEFAULT_PROMPT_SUMMARY_SYSTEM,
    }


@router.put("/prompts")
async def update_prompts(
    payload: PromptPayload,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    return get_container().admin_service.update_prompts(
        _model_dump(payload),
        changed_by=_changed_by(admin),
    )


@router.get("/secrets")
async def list_secrets(
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    _get_current_admin(request, x_admin_token)
    return _page_result(get_container().admin_service.list_secrets())


@router.put("/secrets/{secret_key}")
async def update_secret(
    secret_key: str,
    payload: SecretUpdatePayload,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    return get_container().admin_service.update_secret(
        secret_key=secret_key,
        secret_value=payload.secret_value,
        value_hint=payload.value_hint,
        changed_by=_changed_by(admin),
    )


@router.get("/scheduled-tasks")
async def list_scheduled_tasks(
    request: Request,
    x_admin_token: str | None = Header(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    keyword: str = Query(default=""),
    status: str = Query(default=""),
    target_type: str = Query(default=""),
) -> dict[str, Any]:
    _get_current_admin(request, x_admin_token)
    return get_container().admin_service.list_scheduled_tasks(
        page=page,
        page_size=page_size,
        keyword=keyword,
        status=status,
        target_type=target_type,
    )


@router.post("/scheduled-tasks")
async def create_scheduled_task(
    payload: ScheduledTaskCreatePayload,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    try:
        return get_container().admin_service.create_scheduled_task(
            _model_dump(payload),
            changed_by=_changed_by(admin),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.put("/scheduled-tasks/{task_id}")
async def update_scheduled_task(
    task_id: int,
    payload: ScheduledTaskUpdatePayload,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    try:
        return get_container().admin_service.update_scheduled_task(
            task_id,
            _model_dump(payload),
            changed_by=_changed_by(admin),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.delete("/scheduled-tasks/{task_id}")
async def delete_scheduled_task(
    task_id: int,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    try:
        return get_container().admin_service.delete_scheduled_task(
            task_id,
            changed_by=_changed_by(admin),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/scheduled-tasks/{task_id}/run")
async def run_scheduled_task_now(
    task_id: int,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    try:
        return await get_container().admin_service.run_scheduled_task_now(
            task_id,
            changed_by=_changed_by(admin),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/tools")
async def list_tools(
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    _get_current_admin(request, x_admin_token)
    return _page_result(get_container().admin_service.list_tools())


@router.post("/tools/http")
async def create_http_tool(
    payload: HttpToolCreatePayload,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    try:
        return get_container().admin_service.create_http_tool(
            _model_dump(payload),
            changed_by=_changed_by(admin),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/tools/python")
async def create_python_tool(
    payload: PythonToolCreatePayload,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    try:
        return get_container().admin_service.create_python_tool(
            _model_dump(payload),
            changed_by=_changed_by(admin),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.put("/tools/{tool_name}")
async def update_tool(
    tool_name: str,
    payload: ToolUpdatePayload,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    try:
        return get_container().admin_service.update_tool(
            tool_name,
            _model_dump(payload),
            changed_by=_changed_by(admin),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.delete("/tools/{tool_name}")
async def delete_tool(
    tool_name: str,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    try:
        return get_container().admin_service.delete_tool(
            tool_name,
            changed_by=_changed_by(admin),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/mcp-servers")
async def list_mcp_servers(
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    _get_current_admin(request, x_admin_token)
    return _page_result(get_container().admin_service.list_mcp_servers())


@router.post("/mcp-servers")
async def create_mcp_server(
    payload: McpServerCreatePayload,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    try:
        return get_container().admin_service.create_mcp_server(
            _model_dump(payload),
            changed_by=_changed_by(admin),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.put("/mcp-servers/{server_name}")
async def update_mcp_server(
    server_name: str,
    payload: McpServerUpdatePayload,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    try:
        return get_container().admin_service.update_mcp_server(
            server_name,
            _model_dump(payload),
            changed_by=_changed_by(admin),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.delete("/mcp-servers/{server_name}")
async def delete_mcp_server(
    server_name: str,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    try:
        return get_container().admin_service.delete_mcp_server(
            server_name,
            changed_by=_changed_by(admin),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/mcp-servers/{server_name}/test")
async def test_mcp_server(
    server_name: str,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    _get_current_admin(request, x_admin_token)
    try:
        return await get_container().admin_service.test_mcp_server(server_name)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/mcp-servers/{server_name}/refresh-tools")
async def refresh_mcp_tools(
    server_name: str,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    try:
        return await get_container().admin_service.refresh_mcp_tools(
            server_name,
            changed_by=_changed_by(admin),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/mcp-presets/{preset_name}/install")
async def install_mcp_preset(
    preset_name: str,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    try:
        return await get_container().admin_service.install_mcp_preset(
            preset_name,
            changed_by=_changed_by(admin),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/mcp-downloads/npm")
async def download_mcp_npm_package(
    payload: McpNpmDownloadPayload,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    try:
        return get_container().admin_service.download_mcp_npm_package(
            _model_dump(payload),
            changed_by=_changed_by(admin),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/mcp-tools")
async def list_mcp_tools(
    request: Request,
    x_admin_token: str | None = Header(default=None),
    server_name: str = Query(default=""),
) -> dict[str, Any]:
    _get_current_admin(request, x_admin_token)
    return _page_result(get_container().admin_service.list_mcp_tools(server_name=server_name))


@router.get("/mcp-tool-call-logs")
async def list_mcp_tool_call_logs(
    request: Request,
    x_admin_token: str | None = Header(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    server_name: str = Query(default=""),
    exposed_tool_name: str = Query(default=""),
    session_type: str = Query(default=""),
    session_id: int | None = Query(default=None),
    is_success: bool | None = Query(default=None),
    start_at: str = Query(default=""),
    end_at: str = Query(default=""),
) -> dict[str, Any]:
    _get_current_admin(request, x_admin_token)
    return get_container().admin_service.list_mcp_tool_call_logs(
        page=page,
        page_size=page_size,
        server_name=server_name,
        exposed_tool_name=exposed_tool_name,
        session_type=session_type,
        session_id=session_id,
        is_success=is_success,
        start_at=start_at,
        end_at=end_at,
    )


@router.put("/mcp-tools/{exposed_tool_name}")
async def update_mcp_tool(
    exposed_tool_name: str,
    payload: McpToolUpdatePayload,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    try:
        return get_container().admin_service.update_mcp_tool(
            exposed_tool_name,
            _model_dump(payload),
            changed_by=_changed_by(admin),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/admin-users")
async def list_admin_users(
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    _get_current_admin(request, x_admin_token)
    return _page_result(get_container().admin_service.list_admin_users())


@router.post("/admin-users")
async def create_admin_user(
    payload: AdminUserCreatePayload,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    return get_container().admin_service.create_admin_user(
        user_id=payload.user_id,
        nickname=payload.nickname,
        is_active=payload.is_active,
        changed_by=_changed_by(admin),
    )


@router.put("/admin-users/{user_id}")
async def update_admin_user(
    user_id: int,
    payload: AdminUserUpdatePayload,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    try:
        return get_container().admin_service.update_admin_user(
            user_id=user_id,
            nickname=payload.nickname,
            is_active=payload.is_active,
            changed_by=_changed_by(admin),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/blocklist")
async def get_blocklist(
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    _get_current_admin(request, x_admin_token)
    return get_container().admin_service.get_blocklist()


@router.put("/blocklist")
async def update_blocklist(
    payload: BlocklistPayload,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    return get_container().admin_service.update_blocklist(
        blocked_groups=payload.blocked_groups,
        blocked_users=payload.blocked_users,
        changed_by=_changed_by(admin),
    )


@router.get("/group-configs")
async def list_group_configs(
    request: Request,
    x_admin_token: str | None = Header(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    keyword: str = Query(default=""),
) -> dict[str, Any]:
    _get_current_admin(request, x_admin_token)
    return get_container().admin_service.list_group_configs(
        page=page,
        page_size=page_size,
        keyword=keyword,
    )


@router.put("/group-configs/{group_id}")
async def update_group_config(
    group_id: int,
    payload: GroupConfigPayload,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    return get_container().admin_service.update_group_config(
        group_id,
        _model_dump(payload),
        changed_by=_changed_by(admin),
    )


@router.get("/private-configs")
async def list_private_configs(
    request: Request,
    x_admin_token: str | None = Header(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    keyword: str = Query(default=""),
) -> dict[str, Any]:
    _get_current_admin(request, x_admin_token)
    return get_container().admin_service.list_private_configs(
        page=page,
        page_size=page_size,
        keyword=keyword,
    )


@router.put("/private-configs/{user_id}")
async def update_private_config(
    user_id: int,
    payload: PrivateConfigPayload,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    return get_container().admin_service.update_private_config(
        user_id,
        _model_dump(payload),
        changed_by=_changed_by(admin),
    )


async def _fill_missing_assistant_sender(
    payload: dict[str, Any],
    *,
    session_type: str,
    session_id: int | None,
) -> dict[str, Any]:
    items = payload.get("items")
    if not isinstance(items, list) or not items or session_id is None:
        return payload
    missing = [
        item
        for item in items
        if isinstance(item, dict)
        and item.get("role") == "assistant"
        and not normalize_display_name(item.get("sender_card"))
        and not normalize_display_name(item.get("sender_nickname"))
    ]
    if not missing:
        return payload
    bots = list(get_bots().values())
    bot = bots[0] if bots else None
    sender_uid, sender_nick, sender_card = await resolve_bot_sender(
        bot,
        session_type=session_type,
        session_id=int(session_id),
        store=get_container().session_store,
    )
    for item in missing:
        if item.get("sender_user_id") is None and sender_uid is not None:
            item["sender_user_id"] = sender_uid
        if sender_nick:
            item["sender_nickname"] = sender_nick
        if session_type == "group" and sender_card:
            item["sender_card"] = sender_card
    return payload


@router.get("/messages/group")
async def list_group_messages(
    request: Request,
    x_admin_token: str | None = Header(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    session_id: int | None = Query(default=None),
    sender_user_id: int | None = Query(default=None),
    role: str = Query(default=""),
    keyword: str = Query(default=""),
    start_at: str = Query(default=""),
    end_at: str = Query(default=""),
    is_reply: bool | None = Query(default=None),
    is_tool: bool | None = Query(default=None),
    is_deleted: bool | None = Query(default=None),
) -> dict[str, Any]:
    _get_current_admin(request, x_admin_token)
    result = get_container().admin_service.list_messages(
        session_type="group",
        page=page,
        page_size=page_size,
        session_id=session_id,
        sender_user_id=sender_user_id,
        role=role,
        keyword=keyword,
        start_at=start_at,
        end_at=end_at,
        is_reply=is_reply,
        is_tool=is_tool,
        is_deleted=is_deleted,
    )
    return await _fill_missing_assistant_sender(result, session_type="group", session_id=session_id)


def _build_export_response(exported: ExportedChatFile) -> Response:
    encoded_name = quote(exported.filename, safe="")
    headers = {
        "Content-Disposition": (
            f'attachment; filename="{exported.ascii_filename}"; '
            f"filename*=UTF-8''{encoded_name}"
        ),
        "Cache-Control": "no-store",
        "X-Export-Count": str(exported.exported_count),
        "X-Export-Total": str(exported.total_matched),
        "X-Export-Truncated": "1" if exported.truncated else "0",
    }
    return Response(
        content=exported.content_bytes,
        media_type=exported.media_type,
        headers=headers,
    )


@router.get("/messages/group/{session_id}/export")
async def export_group_messages(
    session_id: int,
    request: Request,
    x_admin_token: str | None = Header(default=None),
    export_format: str = Query(default="md", alias="format"),
    start_at: str = Query(default=""),
    end_at: str = Query(default=""),
    order: str = Query(default="asc"),
    sender_user_id: int | None = Query(default=None),
    role: str = Query(default=""),
    keyword: str = Query(default=""),
    is_reply: bool | None = Query(default=None),
    is_tool: bool | None = Query(default=None),
    is_deleted: bool | None = Query(default=None),
) -> Response:
    _get_current_admin(request, x_admin_token)
    try:
        exported = await run_blocking(
            get_container().admin_service.export_messages,
            session_type="group",
            session_id=session_id,
            export_format=export_format,
            start_at=start_at,
            end_at=end_at,
            order=order,
            sender_user_id=sender_user_id,
            role=role,
            keyword=keyword,
            is_reply=is_reply,
            is_tool=is_tool,
            is_deleted=is_deleted,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return _build_export_response(exported)


@router.get("/messages/group/{session_id}/{message_id}")
async def get_group_message_detail(
    session_id: int,
    message_id: int,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    _get_current_admin(request, x_admin_token)
    try:
        detail = get_container().admin_service.get_message_detail(
            session_type="group",
            session_id=session_id,
            message_id=message_id,
        )
        await _fill_missing_assistant_sender({"items": [detail]}, session_type="group", session_id=session_id)
        return detail
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/messages/group/{session_id}/{message_id}/images/{image_index}")
async def get_group_message_image(
    session_id: int,
    message_id: int,
    image_index: int,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> FileResponse:
    _get_current_admin(request, x_admin_token)
    try:
        file_path, mime_type = await get_container().admin_service.get_message_image_file(
            session_type="group",
            session_id=session_id,
            message_id=message_id,
            image_index=image_index,
        )
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return FileResponse(
        path=file_path,
        media_type=mime_type,
        headers={"Cache-Control": "private, max-age=3600"},
    )


@router.put("/messages/group/{session_id}/{message_id}")
async def update_group_message(
    session_id: int,
    message_id: int,
    payload: MessageUpdatePayload,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    try:
        return get_container().admin_service.update_message(
            session_type="group",
            session_id=session_id,
            message_id=message_id,
            payload=_model_dump(payload),
            changed_by=_changed_by(admin),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/messages/group/{session_id}/batch-delete")
async def delete_group_messages(
    session_id: int,
    payload: MessageBatchDeletePayload,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    return get_container().admin_service.delete_messages(
        session_type="group",
        session_id=session_id,
        message_ids=payload.message_ids,
        changed_by=_changed_by(admin),
    )


@router.post("/messages/group/{session_id}/restore")
async def restore_group_messages(
    session_id: int,
    payload: MessageBatchDeletePayload,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    return get_container().admin_service.restore_messages(
        session_type="group",
        session_id=session_id,
        message_ids=payload.message_ids,
        changed_by=_changed_by(admin),
    )


@router.post("/messages/group/{session_id}/clear")
async def clear_group_messages(
    session_id: int,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    return get_container().admin_service.clear_session_messages(
        session_type="group",
        session_id=session_id,
        changed_by=_changed_by(admin),
    )


@router.get("/message-sessions/group")
async def list_group_message_sessions(
    request: Request,
    x_admin_token: str | None = Header(default=None),
    keyword: str = Query(default=""),
) -> dict[str, Any]:
    _get_current_admin(request, x_admin_token)
    return _page_result(
        get_container().admin_service.list_message_sessions(
            session_type="group",
            keyword=keyword,
        )
    )


@router.delete("/message-sessions/group/{session_id}")
async def delete_group_message_session(
    session_id: int,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    return get_container().admin_service.delete_message_session(
        session_type="group",
        session_id=session_id,
        changed_by=_changed_by(admin),
    )


@router.get("/messages/private")
async def list_private_messages(
    request: Request,
    x_admin_token: str | None = Header(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    session_id: int | None = Query(default=None),
    sender_user_id: int | None = Query(default=None),
    role: str = Query(default=""),
    keyword: str = Query(default=""),
    start_at: str = Query(default=""),
    end_at: str = Query(default=""),
    is_reply: bool | None = Query(default=None),
    is_tool: bool | None = Query(default=None),
    is_deleted: bool | None = Query(default=None),
) -> dict[str, Any]:
    _get_current_admin(request, x_admin_token)
    result = get_container().admin_service.list_messages(
        session_type="private",
        page=page,
        page_size=page_size,
        session_id=session_id,
        sender_user_id=sender_user_id,
        role=role,
        keyword=keyword,
        start_at=start_at,
        end_at=end_at,
        is_reply=is_reply,
        is_tool=is_tool,
        is_deleted=is_deleted,
    )
    return await _fill_missing_assistant_sender(result, session_type="private", session_id=session_id)


@router.get("/messages/private/{session_id}/export")
async def export_private_messages(
    session_id: int,
    request: Request,
    x_admin_token: str | None = Header(default=None),
    export_format: str = Query(default="md", alias="format"),
    start_at: str = Query(default=""),
    end_at: str = Query(default=""),
    order: str = Query(default="asc"),
    sender_user_id: int | None = Query(default=None),
    role: str = Query(default=""),
    keyword: str = Query(default=""),
    is_reply: bool | None = Query(default=None),
    is_tool: bool | None = Query(default=None),
    is_deleted: bool | None = Query(default=None),
) -> Response:
    _get_current_admin(request, x_admin_token)
    try:
        exported = await run_blocking(
            get_container().admin_service.export_messages,
            session_type="private",
            session_id=session_id,
            export_format=export_format,
            start_at=start_at,
            end_at=end_at,
            order=order,
            sender_user_id=sender_user_id,
            role=role,
            keyword=keyword,
            is_reply=is_reply,
            is_tool=is_tool,
            is_deleted=is_deleted,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return _build_export_response(exported)


@router.get("/messages/private/{session_id}/{message_id}")
async def get_private_message_detail(
    session_id: int,
    message_id: int,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    _get_current_admin(request, x_admin_token)
    try:
        detail = get_container().admin_service.get_message_detail(
            session_type="private",
            session_id=session_id,
            message_id=message_id,
        )
        await _fill_missing_assistant_sender({"items": [detail]}, session_type="private", session_id=session_id)
        return detail
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/messages/private/{session_id}/{message_id}/images/{image_index}")
async def get_private_message_image(
    session_id: int,
    message_id: int,
    image_index: int,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> FileResponse:
    _get_current_admin(request, x_admin_token)
    try:
        file_path, mime_type = await get_container().admin_service.get_message_image_file(
            session_type="private",
            session_id=session_id,
            message_id=message_id,
            image_index=image_index,
        )
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return FileResponse(
        path=file_path,
        media_type=mime_type,
        headers={"Cache-Control": "private, max-age=3600"},
    )


@router.put("/messages/private/{session_id}/{message_id}")
async def update_private_message(
    session_id: int,
    message_id: int,
    payload: MessageUpdatePayload,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    try:
        return get_container().admin_service.update_message(
            session_type="private",
            session_id=session_id,
            message_id=message_id,
            payload=_model_dump(payload),
            changed_by=_changed_by(admin),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/messages/private/{session_id}/batch-delete")
async def delete_private_messages(
    session_id: int,
    payload: MessageBatchDeletePayload,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    return get_container().admin_service.delete_messages(
        session_type="private",
        session_id=session_id,
        message_ids=payload.message_ids,
        changed_by=_changed_by(admin),
    )


@router.post("/messages/private/{session_id}/restore")
async def restore_private_messages(
    session_id: int,
    payload: MessageBatchDeletePayload,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    return get_container().admin_service.restore_messages(
        session_type="private",
        session_id=session_id,
        message_ids=payload.message_ids,
        changed_by=_changed_by(admin),
    )


@router.post("/messages/private/{session_id}/clear")
async def clear_private_messages(
    session_id: int,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    return get_container().admin_service.clear_session_messages(
        session_type="private",
        session_id=session_id,
        changed_by=_changed_by(admin),
    )


@router.get("/message-sessions/private")
async def list_private_message_sessions(
    request: Request,
    x_admin_token: str | None = Header(default=None),
    keyword: str = Query(default=""),
) -> dict[str, Any]:
    _get_current_admin(request, x_admin_token)
    return _page_result(
        get_container().admin_service.list_message_sessions(
            session_type="private",
            keyword=keyword,
        )
    )


@router.delete("/message-sessions/private/{session_id}")
async def delete_private_message_session(
    session_id: int,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    return get_container().admin_service.delete_message_session(
        session_type="private",
        session_id=session_id,
        changed_by=_changed_by(admin),
    )


@router.get("/summaries/group")
async def list_group_summaries(
    request: Request,
    x_admin_token: str | None = Header(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    session_id: int | None = Query(default=None),
    is_active: bool | None = Query(default=None),
) -> dict[str, Any]:
    _get_current_admin(request, x_admin_token)
    return get_container().admin_service.list_summaries(
        session_type="group",
        page=page,
        page_size=page_size,
        session_id=session_id,
        is_active=is_active,
    )


@router.post("/summaries/group")
async def create_group_summary(
    payload: SummaryCreatePayload,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    return get_container().admin_service.create_summary(
        session_type="group",
        payload=_model_dump(payload),
        changed_by=_changed_by(admin),
    )


@router.put("/summaries/group/{summary_id}")
async def update_group_summary(
    summary_id: int,
    payload: SummaryUpdatePayload,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    try:
        return get_container().admin_service.update_summary(
            session_type="group",
            summary_id=summary_id,
            payload=_model_dump(payload),
            changed_by=_changed_by(admin),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.delete("/summaries/group/{summary_id}")
async def delete_group_summary(
    summary_id: int,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    try:
        return get_container().admin_service.delete_summary(
            session_type="group",
            summary_id=summary_id,
            changed_by=_changed_by(admin),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/summaries/private")
async def list_private_summaries(
    request: Request,
    x_admin_token: str | None = Header(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    session_id: int | None = Query(default=None),
    is_active: bool | None = Query(default=None),
) -> dict[str, Any]:
    _get_current_admin(request, x_admin_token)
    return get_container().admin_service.list_summaries(
        session_type="private",
        page=page,
        page_size=page_size,
        session_id=session_id,
        is_active=is_active,
    )


@router.post("/summaries/private")
async def create_private_summary(
    payload: SummaryCreatePayload,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    return get_container().admin_service.create_summary(
        session_type="private",
        payload=_model_dump(payload),
        changed_by=_changed_by(admin),
    )


@router.put("/summaries/private/{summary_id}")
async def update_private_summary(
    summary_id: int,
    payload: SummaryUpdatePayload,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    try:
        return get_container().admin_service.update_summary(
            session_type="private",
            summary_id=summary_id,
            payload=_model_dump(payload),
            changed_by=_changed_by(admin),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.delete("/summaries/private/{summary_id}")
async def delete_private_summary(
    summary_id: int,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    try:
        return get_container().admin_service.delete_summary(
            session_type="private",
            summary_id=summary_id,
            changed_by=_changed_by(admin),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/ai-call-logs")
async def list_ai_call_logs(
    request: Request,
    x_admin_token: str | None = Header(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    session_type: str = Query(default=""),
    session_id: int | None = Query(default=None),
    stage: str = Query(default=""),
    model_name: str = Query(default=""),
    failure_reason: str = Query(default=""),
    is_success: bool | None = Query(default=None),
    start_at: str = Query(default=""),
    end_at: str = Query(default=""),
) -> dict[str, Any]:
    _get_current_admin(request, x_admin_token)
    return get_container().admin_service.list_ai_call_logs(
        page=page,
        page_size=page_size,
        session_type=session_type,
        session_id=session_id,
        stage=stage,
        model_name=model_name,
        failure_reason=failure_reason,
        is_success=is_success,
        start_at=start_at,
        end_at=end_at,
    )


@router.get("/config")
async def get_legacy_runtime_config(
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    _get_current_admin(request, x_admin_token)
    return _legacy_config()


@router.put("/config/reply-rate")
async def update_legacy_reply_rate(
    payload: ReplyRatePayload,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    get_container().admin_service.update_runtime_config(
        {"default_reply_rate": payload.default_reply_rate},
        changed_by=_changed_by(admin),
    )
    return _legacy_config()


@router.put("/config/blocklist")
async def update_legacy_blocklist(
    payload: BlocklistPayload,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    get_container().admin_service.update_blocklist(
        blocked_groups=payload.blocked_groups,
        blocked_users=payload.blocked_users,
        changed_by=_changed_by(admin),
    )
    return _legacy_config()


@router.put("/config/features")
async def update_legacy_features(
    payload: FeaturePayload,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    get_container().admin_service.update_runtime_config(
        _model_dump(payload),
        changed_by=_changed_by(admin),
    )
    return _legacy_config()


@router.put("/config/prompts")
async def update_legacy_prompts(
    payload: PromptPayload,
    request: Request,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    admin = _get_current_admin(request, x_admin_token)
    get_container().admin_service.update_prompts(
        _model_dump(payload),
        changed_by=_changed_by(admin),
    )
    return _legacy_config()
