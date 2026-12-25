from __future__ import annotations

import asyncio
import html
import ipaddress
import json
import logging
import os
from contextlib import asynccontextmanager
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import (
    FastAPI,
    HTTPException,
    Request,
    Response,
)
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
)
from fastapi.staticfiles import StaticFiles
from starlette.requests import ClientDisconnect
from wharttest_contracts import ServiceError, resolve_repo_root, resolve_web_dist_dir
from wharttest_licensing import LicenseError
from wharttest_services import (
    DatabasePersistenceManager,
    bind_request_context,
    derive_module,
    reset_request_context,
)
from wharttest_services.notifications import (
    needs_members_after,
    single_object_route,
    subject_capture_route,
)
from wharttest_services.oplogs import (
    body_detail,
    is_body_omitted_path,
    query_params,
)

from .plugin_packages import effective_max_plugin_upload_bytes
from .runtime import PlatformRuntime

logger = logging.getLogger("wharttest_server.persistence")
_LOGGING_CONFIGURED = False


def _configure_app_logging() -> None:
    """让持久化状态日志在 uvicorn 默认日志配置下也写进服务日志。"""
    global _LOGGING_CONFIGURED
    if _LOGGING_CONFIGURED:
        return
    _LOGGING_CONFIGURED = True
    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        )


def _log_persistence_status(persistence: DatabasePersistenceManager) -> None:
    """启动时打一行可观测日志：backend + 脱敏后的目标。"""
    if persistence.backend == "postgresql":
        logger.info("持久化已启用 backend=postgresql target=%s", persistence.display_target)
    elif persistence.backend == "postgresql-unavailable":
        logger.error(
            "持久化不可用 backend=postgresql-unavailable target=%s error=%s："
            "项目/模型配置/会话等数据不会落盘，重启后会丢失。",
            persistence.display_target,
            persistence.error,
        )
    else:
        logger.warning(
            "持久化已关闭 backend=memory（显式内存模式）：数据不会落盘，重启即丢失，仅用于测试/演示。"
        )

# React 生产前端（apps/web/app.html -> vite build -> apps/web/dist/app.html）。
# 静态页（apps/web/pages、apps/web/assets）已移除，React 是唯一前端入口。
#
# 根目录同样走 wharttest_contracts.paths 的共享解析，不再用「相对包文件数父目录」的启发式；
# 容器里包装在 site-packages 时旧写法会落到 /usr/local/... 下，前端整片失效。
# apps/server/src/wharttest_server/app.py：旧表达式 parents[3] 是 apps/，仓库根是 parents[4]。
MONOREPO_ROOT = resolve_repo_root(package_file=__file__, editable_parents=4)
WEB_APP_DIR = MONOREPO_ROOT / "apps" / "web"
WEB_DIST_DIR = resolve_web_dist_dir(MONOREPO_ROOT)
SPA_ENTRY = WEB_DIST_DIR / "app.html"
SPA_ASSETS_DIR = WEB_DIST_DIR / "assets"
SPA_ASSETS_SUBPATH = "app/assets/"

_PUBLIC_API_EXACT = frozenset(
    {
        "/api/health",
        "/api/v1/auth/login",
        "/api/v1/auth/logout",
        "/api/v1/auth/forgot-password",
        "/api/v1/auth/mfa/verify",
        "/api/v1/auth/sso/providers",
        "/api/v1/api-keys/verify",
        # OAuth 回调由浏览器直接跳转（没有登录态），安全性由一次性 state 保证。
        "/api/v1/ai/mcp/oauth/callback",
        # 平台 MCP Streamable HTTP 端点使用独立的 wht_live_* Bearer Token 鉴权。
        "/api/v1/mcp",
        # 宿主机节点注册端点使用一次性注册令牌鉴权（CONTRACTS-v1 C8）。
        "/api/v1/nodes/register",
    }
)
# 版本 Webhook 的公共前缀：通知入口 POST /api/v1/hooks/versions/{hook_id} 靠请求头里的令牌认证（见 project_hooks_routes.py），
# 前缀下只注册了这一条 POST、处理器自己只回 202 / 401 / 413 / 503——这个前缀上的 404 / 405 一定是没进处理器的探测，
# 中间件据此补匿名留痕；成功后不落整份 L1 快照、只落 audit（见下方 is_webhook_post）。同前缀新增写路由前先想清楚。
_WEBHOOK_API_PREFIX = "/api/v1/hooks/"
# 按前缀放行的公开端点：SSO 登录跳转，以及上面的 Webhook 通知入口。前缀下别的 method / 子路径没有路由：GET 落到
# SPA 兜底按 /api 回 404，其余 method 回 405。
_PUBLIC_API_PREFIXES = ("/api/v1/auth/sso/", _WEBHOOK_API_PREFIX, "/api/v1/nodes/env-package-files/")
# 节点环境初始化包的下载端点（/api/v1/nodes/env-package-files/{id}/download，GET 一条）：无会话态，
# 靠节点令牌 Bearer 认证（处理器内 verify_node_token_async，失败一律 401 同一静态文案）；该前缀下
# 禁止再注册任何写路由——放行即免会话鉴权（见 node_env_package_routes.py）。

# 操作日志旁路缓存的请求体 / 响应体上限（字节）：超出部分不缓存，详情里只记体积。
_OPLOG_BODY_CAP = 64 * 1024
_OPLOG_RESPONSE_CAP = 16 * 1024

# 用 POST 表达的只读出网解析（项目配置的 POST /repos/refs、POST /repos/commits、POST /versions/{id}/anchors）：用 POST
# 只为沿用写请求的留痕与「归档项目拒绝」判定，自身不改任何 L1 服务状态，成功后不必落 L1 快照。
# 新增以这些后缀结尾的写路由前先想清楚：它同样会被免除落盘（tests/test_project_config_contracts.py 锁着路由集合）。
_READ_ONLY_POST_SUFFIXES = ("/repos/refs", "/repos/commits", "/anchors", "/database/test")


def _response_error(raw: bytes) -> dict[str, Any]:
    """从失败的 JSON 响应里取"为什么失败"：业务错误取 code/message，校验错误只留定位与原因。

    FastAPI 的校验错误会带回 input（整包请求体的回显），不能原样入库。
    """
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    if not isinstance(body, dict):
        return {}
    if isinstance(body.get("detail"), list):
        errors = [
            {"loc": item.get("loc"), "msg": item.get("msg"), "type": item.get("type")}
            for item in body["detail"]
            if isinstance(item, dict)
        ]
        return {"errors": errors[:20]}
    if body.get("code") or body.get("message"):
        return {"error": {"code": body.get("code"), "message": body.get("message")}}
    return {}


# 校验错误回显的 input 可能是超深请求体（上万层嵌套数组）：FastAPI 默认处理器用递归的
# jsonable_encoder 序列化它会打穿递归栈，把本该 422 的校验失败翻成 500。这里在编码前对每个
# 错误字段做迭代深度封顶——超深值换占位串，浅值（loc/msg/type 与正常 input）原样保留，
# 422 语义与可用错误信息都不丢。
_VALIDATION_INPUT_MAX_DEPTH = 12


def _validation_input_too_deep(value: Any, limit: int) -> bool:
    """迭代探测嵌套深度，超过 limit 即 True；不递归，避免探测超深值时自己打穿栈。"""
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        node, depth = stack.pop()
        if depth > limit:
            return True
        if isinstance(node, dict):
            stack.extend((item, depth + 1) for item in node.values())
        elif isinstance(node, (list, tuple, set)):
            stack.extend((item, depth + 1) for item in node)
    return False


def _extract_cookie(cookie_header: str | None, name: str) -> str | None:
    if not cookie_header:
        return None
    jar: SimpleCookie[str] = SimpleCookie()
    try:
        jar.load(cookie_header)
    except Exception:  # noqa: BLE001
        return None
    morsel = jar.get(name)
    return morsel.value.strip() if morsel and morsel.value else None


def _plugin_trace_pid_from_path(req_path: str) -> str:
    """``/api/v1/plugin-trace/{pid}/artifact/{filename}`` → ``{pid}``；其余形态回空串（verify 侧 401）。"""
    rest = req_path.removeprefix("/api/v1/plugin-trace/")
    parts = rest.split("/", 2)
    if len(parts) < 3 or parts[1] != "artifact" or not parts[0]:
        return ""
    return parts[0]


_TRUTHY_VALUES = frozenset({"1", "true", "yes", "on", "y", "t"})
# multipart 信封（boundary、part 头、字段）的固定余量：Content-Length 预检只放行
# 「文件本身不超过上限」的请求，避免按 50MB 卡死后合法上传被信封开销挡掉。
_MULTIPART_ENVELOPE_ALLOWANCE = 1024 * 1024


def _reject_oversized_multipart(headers: Any) -> None:
    """Declared-length guard for multipart uploads, before request.form() spools them.

    Starlette spools a multipart body to a temp file as it parses, so an oversized
    upload must be rejected from its `Content-Length` header instead of after the whole
    body has been parsed.
    """
    declared = headers.get("content-length") if headers is not None else None
    if declared is None:
        # chunked 上传没有声明长度：先读再判等于放过无上限的 spool，直接要求长度。
        raise ServiceError(
            "upload_length_required",
            "插件包上传必须声明 Content-Length（不支持 chunked 无长度上传）",
            http_status=411,
        )
    try:
        declared_len = int(str(declared).strip())
    except (TypeError, ValueError) as exc:
        raise ServiceError("invalid_content_length", "Content-Length 头部无效", http_status=400) from exc
    max_upload_bytes = effective_max_plugin_upload_bytes()
    if declared_len > max_upload_bytes + _MULTIPART_ENVELOPE_ALLOWANCE:
        raise ServiceError(
            "offline_package_too_large",
            f"插件包体积超过 {max_upload_bytes // (1024 * 1024)}MB 上限",
            http_status=400,
        )

# 操作日志 UI 默认按 20 条翻页；超过该值的列表读取按批量读留痕，接口仍允许更大 page_size（见 oplogs.MAX_PAGE_SIZE）。
_OPLOG_UI_PAGE_SIZE = 20


def _to_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _trusted_networks() -> tuple[Any, ...]:
    """可信反代网段：`WHARTTEST_TRUSTED_PROXIES`（逗号分隔的 IP 或 CIDR）；未配置时只信任本机回环。

    多级反代要把每一跳的地址都列进来，解析来源 IP 时才会逐跳回溯到真实客户端。
    无法解析的条目只告警并忽略，不让一个写错的配置让整个服务起不来。
    """
    raw = os.environ.get("WHARTTEST_TRUSTED_PROXIES", "").strip()
    entries = [part.strip() for part in raw.split(",") if part.strip()]
    if not entries:
        entries = ["127.0.0.0/8", "::1/128"]
    networks: list[Any] = []
    for entry in entries:
        candidate = "127.0.0.1" if entry.lower() == "localhost" else entry
        try:
            networks.append(ipaddress.ip_network(candidate, strict=False))
        except ValueError:
            logger.warning("WHARTTEST_TRUSTED_PROXIES 含无法解析的地址，已忽略：%s", entry[:64])
    return tuple(networks)


def _parse_ip(value: str) -> Any:
    """把一个地址字面量解析成 IP 地址对象；支持 `[v6]:port` / `v4:port`，IPv4-mapped IPv6 归一成 IPv4。

    其余（unknown、host:port、域名、空串）返回 None——不把垃圾写进安全日志。
    """
    text = value.strip()
    if not text:
        return None
    if text.startswith("["):
        host, _, rest = text[1:].partition("]")
        if not (rest.startswith(":") and rest[1:].isdigit()):
            return None
        text = host
    elif text.count(":") == 1:
        host, _, port = text.partition(":")
        if port.isdigit():
            text = host
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return None
    return getattr(address, "ipv4_mapped", None) or address


def _is_trusted_proxy(address: Any, networks: tuple[Any, ...]) -> bool:
    return any(address in network for network in networks if network.version == address.version)


def _trace_id(value: str) -> str:
    """上游 trace 头只保留安全字符；缺失时生成请求级 ID（会回写到响应头，不能带控制字符）。"""
    cleaned = "".join(ch for ch in (value or "") if ch.isalnum() or ch in "._:-")[:120]
    return cleaned or f"tr-{uuid4().hex[:12]}"


def _share_trace_id(scope: dict[str, Any], trace_id: str) -> None:
    """把中间件生成的 trace 写进请求级 state：路由内的显式留痕与 500 响应都读同一个值。"""
    state = scope.get("state")
    if not isinstance(state, dict):
        state = {}
        scope["state"] = state
    state["oplog_trace_id"] = trace_id


def _client_ip(forwarded_for: str, peer: str, *, networks: tuple[Any, ...] | None = None) -> str:
    """解析来源 IP：仅当直连对端是可信代理时才采信 X-Forwarded-For。

    反代会把链路上每一跳**追加**到 X-Forwarded-For，最左边一段由客户端自报、可以伪造；
    所以从右往左跳过所有可信代理，取第一个不可信地址。遇到无法解析的条目立即停止：
    它左侧的内容一律不可信。docker-compose 直接发布端口、不带反代时对端不是可信代理，
    任何客户端都无法用伪造的 XFF 头污染安全日志的 ip 字段。
    """
    trusted = _trusted_networks() if networks is None else networks
    peer_address = _parse_ip(peer or "")
    peer_ip = str(peer_address) if peer_address else ""
    if not peer_address or not _is_trusted_proxy(peer_address, trusted):
        return peer_ip
    for hop in reversed(forwarded_for.split(",")):
        hop_address = _parse_ip(hop)
        if hop_address is None or not _is_trusted_proxy(hop_address, trusted):
            return str(hop_address) if hop_address else peer_ip
    return peer_ip


def _client_ip_from_headers(headers_dict: dict[str, str], scope: dict[str, Any]) -> str:
    client = scope.get("client") or ()
    return _client_ip(headers_dict.get("x-forwarded-for", ""), str(client[0]) if client else "")


def _request_client_ip(request: Request) -> str:
    peer = request.client.host if request.client else ""
    return _client_ip(request.headers.get("x-forwarded-for", ""), peer)


def _request_user_agent(request: Request) -> str:
    return (request.headers.get("user-agent") or "")[:300]


def _request_trace_id(request: Request) -> str:
    """路由内显式留痕用：与中间件、响应头是同一个 trace。"""
    return getattr(request.state, "oplog_trace_id", "")


def _resolve_require_auth(require_auth: bool | None) -> bool:
    if require_auth is not None:
        return require_auth
    raw = os.environ.get("WHARTTEST_REQUIRE_AUTH", "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _oauth_result_page(*, ok: bool, message: str) -> str:
    """OAuth 回调结果页（极简两态，中文，绝不回显令牌或 code）。"""
    title = "授权成功" if ok else "授权失败"
    accent = "#00b42a" if ok else "#f53f3f"
    return (
        '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{title} · WHartTest</title>"
        "<style>"
        "body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;"
        "font:14px/1.6 system-ui,-apple-system,'Segoe UI',sans-serif;background:#f7f8fa;color:#1d2129}"
        ".card{background:#fff;border-radius:12px;padding:32px 36px;max-width:420px;"
        "box-shadow:0 2px 12px rgba(0,0,0,.06)}"
        f"h1{{font-size:18px;margin:0 0 8px;font-weight:600;color:{accent}}}"
        "p{margin:0;color:#4e5969}"
        '</style></head><body><main class="card">'
        f"<h1>{title}</h1><p>{html.escape(message)}</p>"
        "</main></body></html>"
    )


async def _send_json_error(
    send_fn: Any,
    *,
    status: int,
    code: str,
    message: str,
    trace_id: str,
    clear_cookie: bool = False,
) -> None:
    payload = json.dumps(
        {"code": code, "message": message, "detail": f"{code}: {message}"},
        ensure_ascii=False,
    ).encode("utf-8")
    headers = [
        (b"content-type", b"application/json; charset=utf-8"),
        (b"content-length", str(len(payload)).encode("ascii")),
        (b"x-trace-id", trace_id.encode("latin-1")),
    ]
    if clear_cookie:
        headers.append(
            (b"set-cookie", b"wharttest_session=; HttpOnly; Path=/; SameSite=Lax; Max-Age=0")
        )
    await send_fn({"type": "http.response.start", "status": status, "headers": headers})
    await send_fn({"type": "http.response.body", "body": payload, "more_body": False})


def create_app(
    runtime_instance: PlatformRuntime | None = None,
    *,
    database_url: str | None = None,
    require_auth: bool | None = None,
) -> FastAPI:
    _configure_app_logging()
    rt = runtime_instance or PlatformRuntime(database_url=database_url)
    effective_require_auth = _resolve_require_auth(require_auth)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await rt.start()
        # 老库快照恢复后仍保证存在默认根组织（新库初始化已内置，此处幂等）。
        rt.core.identity.ensure_default_organization()
        # 启动期对账：上一进程遗留的「只有提问、没有回复」的插件系统会话（换 pod / 崩溃打断了
        # begin → finish 之间的后台回合）补成「已停止」——登记表此刻必为空，不会误伤在跑回合；
        # 修复立即随本次落盘持久化，面板不再对着一根孤零零的提问显示空白。
        repaired_sessions = rt.core.chat.finalize_interrupted_plugin_ai_turns()
        if repaired_sessions:
            try:
                rt.persist_state(only="chat")
            except Exception as exc:  # noqa: BLE001 - 对账落盘失败不影响启动，内存态已正确
                logger.warning("启动期中断会话对账落盘失败：%s", type(exc).__name__)
            logger.info("启动期对账：已把 %d 条中断的插件系统会话收成「已停止」", repaired_sessions)
        # Server-driven plugin AI jobs survive navigation / reloads / restarts: resume whatever the
        # previous process left unfinished (docs/FRONTEND-PLUGIN-CONTRACT.md §8).
        from .plugin_ai_jobs import get_plugin_ai_job_runner

        job_runner = get_plugin_ai_job_runner(rt)
        recovery = asyncio.create_task(job_runner.recover(), name="plugin-ai-job-recovery")
        try:
            yield
        finally:
            recovery.cancel()
            try:
                await recovery
            except (asyncio.CancelledError, Exception):  # noqa: BLE001 - shutdown must not fail
                pass
            await job_runner.shutdown()
            await rt.stop()

    app = FastAPI(
        title="WHartTest 3.0 Control Plane API",
        version="3.0.0",
        lifespan=lifespan,
        openapi_url="/api/v1/openapi.json",
    )
    app.state.runtime = rt
    _log_persistence_status(rt.persistence)

    @app.exception_handler(ServiceError)
    async def _handle_service_error(_req: Request, exc: ServiceError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.http_status,
            content={
                "code": exc.code,
                "message": exc.message,
                "detail": f"{exc.code}: {exc.message}",
                **({"data": exc.data} if exc.data else {}),
            },
        )

    @app.exception_handler(LicenseError)
    async def _handle_license_error(_req: Request, exc: LicenseError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.http_status,
            content={
                "code": exc.code,
                "message": exc.message,
                "detail": f"{exc.code}: {exc.message}",
            },
        )

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(_req: Request, exc: RequestValidationError) -> JSONResponse:
        """422 校验失败：超深 input 深度封顶后再编码，避免递归把校验错误翻成 500（不吞校验错误）。"""
        errors: list[Any] = []
        for err in exc.errors():
            safe: dict[str, Any] = {}
            for key, val in err.items():
                if _validation_input_too_deep(val, _VALIDATION_INPUT_MAX_DEPTH):
                    safe[key] = "<nested value too deep to echo>"
                else:
                    safe[key] = val
            errors.append(safe)
        return JSONResponse(status_code=422, content={"detail": jsonable_encoder(errors)})

    class ForcedAuditMiddleware:
        """Pure ASGI forced audit middleware (cannot be disabled by plugins)."""

        def __init__(self, inner_app: Any) -> None:
            self.inner_app = inner_app

        async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
            if scope["type"] != "http":
                await self.inner_app(scope, receive, send)
                return

            req_path = scope.get("path", "/")
            if req_path == "/" or req_path.startswith("/app"):
                scope = {
                    **scope,
                    "headers": [
                        (k, v)
                        for k, v in scope.get("headers", [])
                        if k.lower() not in (b"if-none-match", b"if-modified-since")
                    ],
                }
            headers_dict = {
                k.decode("latin-1"): v.decode("latin-1")
                for k, v in scope.get("headers", [])
            }
            # 没有上游 trace 时生成一个请求级 ID，并回写到响应头：日志与响应可互相定位。
            trace_id = _trace_id(headers_dict.get("x-trace-id", ""))
            # 路由内的显式留痕（公开认证端点、OAuth 回调）与 500 响应读同一个 ID：
            # 一条请求在操作日志、审计日志、响应头三处只有一个 trace。
            _share_trace_id(scope, trace_id)
            client_ip = _client_ip_from_headers(headers_dict, scope)
            req_user_agent = headers_dict.get("user-agent", "")[:300]
            status_code = 200
            response_started = False

            method = scope.get("method", "GET")
            is_api_req = req_path == "/api" or req_path.startswith("/api/")
            is_platform_mcp = req_path in ("/mcp", "/api/v1/mcp")
            is_write = method in ("POST", "PUT", "PATCH", "DELETE")
            request_query = query_params(scope.get("query_string") or b"")
            # 导出类 GET 会把整批数据带出系统；MCP 工具列表的 refresh 会触发远端探测 —— 与写操作同等留痕。
            is_export = method == "GET" and req_path.endswith("/export")
            # 真值集合与 FastAPI 解析 bool 查询参数的口径一致（refresh=on / y / t 也是真）。
            is_side_effect_get = (
                method == "GET"
                and req_path.endswith("/tools")
                and str(request_query.get("refresh", "")).strip().lower() in _TRUTHY_VALUES
            )
            # 操作日志 UI 默认按 20 条翻页；更大的 page_size 视为批量读。
            # 导出有留痕，这条同样能把整张日志带走的通道不能没有。
            is_bulk_read = method == "GET" and req_path in (
                "/api/v1/security/oplogs",
                "/api/v1/notifications/deliveries",
            ) and _to_int(request_query.get("page_size"), 0) > _OPLOG_UI_PAGE_SIZE
            # 节点列表枚举暴露宿主机环境与目录，按安全审计留痕（不记录未启用节点列表的匿名探测之外无痕读取）。
            is_node_inventory_get = method == "GET" and req_path == "/api/v1/nodes"
            is_logged = is_write or is_export or is_side_effect_get or is_bulk_read or is_node_inventory_get
            # 成功后不整份落 L1 快照的 POST（审计与操作日志照常，见下方 status_code < 400 的分支）：都不改任何 L1 服务
            # 状态——只读的出网解析按路径后缀判定；公开的 Webhook 通知入口按前缀判定，它只写操作日志、触发的同步直写
            # core_project_* 表，高频通知下每次整份落盘是纯浪费。
            is_read_only_post = (
                method == "POST" and is_api_req and req_path.endswith(_READ_ONLY_POST_SUFFIXES)
            )
            is_webhook_post = (
                method == "POST" and is_api_req and req_path.startswith(_WEBHOOK_API_PREFIX)
            )
            # 跨插件接口转发（/bridge/call）：不改动核心 L1 快照服务，成功后只落 audit 命名空间（与 Webhook 同口径），
            # 避免高频翻页读触发整库级 L1 Pickle 快照落盘风暴（PLUGIN-INTEROP-CONTRACT §3.2）。
            is_interop_call_post = (
                method == "POST" and is_api_req and req_path.endswith("/bridge/call")
            )
            # 用户级 UI 偏好（/api/v1/me/ui-prefs/*，侧栏菜单顺序等纯界面记忆）：直写 core_user_ui_prefs、
            # 不改任何 L1 服务状态；拖拽 / 键盘换序每次落位都是一笔 PUT，高频写路径与 Webhook / interop
            # 同口径——成功后只落 audit 命名空间，不整份落 L1 快照（WHTEST-1623）。
            is_ui_prefs_write = (
                method == "PUT" and is_api_req and req_path.startswith("/api/v1/me/ui-prefs/")
            )
            # 平台 MCP OAuth 2.1 公开端点（/oauth/register, /oauth/token, /oauth/revoke）直写 PG，
            # 不改动 L1 快照；与 Webhook 同口径，成功后只落 audit 命名空间且匿名归属，不记到默认管理员名下。
            is_public_oauth_post = method == "POST" and req_path in (
                "/oauth/register",
                "/oauth/token",
                "/oauth/revoke",
            )
            is_public_path = req_path in _PUBLIC_API_EXACT or req_path.startswith(_PUBLIC_API_PREFIXES)

            # 操作日志详情：旁路缓存 JSON 请求体与响应体（各有上限），业务侧照常读原始流。
            # 只缓存 JSON：上传包 / 表单 / 二进制体积大且没有排障价值。
            content_type = headers_dict.get("content-type", "").split(";")[0].strip().lower()
            capture_body = is_write and (is_api_req or is_platform_mcp) and content_type == "application/json"
            # 整包都是凭据的端点（项目密钥）：仍累计体积，只是不再缓存请求体——操作日志与通知旁路都拿不到明文。
            store_body = capture_body and not is_body_omitted_path(req_path)
            body_buf = bytearray()
            body_total = 0
            resp_buf = bytearray()

            async def receive_tee() -> dict[str, Any]:
                nonlocal body_total
                message = await receive()
                if capture_body and message.get("type") == "http.request":
                    chunk = message.get("body", b"")
                    body_total += len(chunk)
                    if store_body:
                        body_buf.extend(chunk[: _OPLOG_BODY_CAP - len(body_buf)])
                return message

            async def send_wrapper(message: dict[str, Any]) -> None:
                nonlocal status_code, response_started
                if message["type"] == "http.response.start":
                    status_code = int(message["status"])
                    response_started = True
                    raw_headers = list(message.get("headers", []))
                    raw_headers.append((b"x-trace-id", trace_id.encode("latin-1")))
                    if req_path == "/" or req_path.startswith("/app"):
                        raw_headers = [
                            (k, v)
                            for k, v in raw_headers
                            if k.lower() not in (b"cache-control", b"etag", b"last-modified")
                        ]
                        raw_headers.append(
                            (b"cache-control", b"no-store, no-cache, must-revalidate, max-age=0")
                        )
                    message = {**message, "headers": raw_headers}
                elif message["type"] == "http.response.body" and is_logged:
                    resp_buf.extend(message.get("body", b"")[: _OPLOG_RESPONSE_CAP - len(resp_buf)])
                await send(message)

            def _audit_attribution() -> tuple[str, str]:
                """写请求审计事件的 ``(tenant_id, actor)``。

                公开的 Webhook 入口与平台 MCP 端点没有依赖全局中间件绑定身份：由路由认证通过后将
                actor/tenant 写进请求级 ``state``；没写到（认证失败、没进处理器）一律按 anonymous 记，
                绝不记到回落出来的默认管理员名下。
                """
                if is_public_oauth_post:
                    return rt.core.identity.current_tenant_id, "anonymous"
                state = scope.get("state")
                if is_platform_mcp:
                    published_actor = state.get("audit_actor") if isinstance(state, dict) else None
                    published_tenant = state.get("audit_tenant_id") if isinstance(state, dict) else None
                    tenant_id = (
                        published_tenant
                        if isinstance(published_tenant, str) and published_tenant
                        else rt.core.identity.current_tenant_id
                    )
                    actor = (
                        published_actor
                        if isinstance(published_actor, str) and published_actor
                        else "anonymous"
                    )
                    return tenant_id, actor
                if not req_path.startswith(_WEBHOOK_API_PREFIX):
                    return rt.core.identity.current_tenant_id, rt.core.identity.current_user_id
                published = state.get("audit_tenant_id") if isinstance(state, dict) else None
                tenant_id = rt.core.identity.current_tenant_id
                if isinstance(published, str) and published:
                    tenant_id = published
                return tenant_id, "anonymous"

            async def _record_operation_log(
                *,
                actor: str,
                actor_name: str = "",
                tenant_id: str | None = None,
                error: dict[str, Any] | None = None,
                anonymous: bool = False,
                status: str | None = None,
            ) -> None:
                """把一次操作落入操作日志（安全 · oplog.read）。

                认证失败分支没有可信身份，actor 记为 anonymous；成功分支用当前请求上下文
                （require_auth=False 的开发/测试模式下回落默认管理员，与平台口径一致）。
                action 用路由模板（/api/v1/users/{user_id}）而不是带真实 ID 的路径，便于按动作聚合；
                真实路径留在 path。公开认证端点（login/sso/logout）不在此记，由各自路由显式记录真实操作人。
                PG 落库在工作线程上完成：先于响应返回，但不占用事件循环。
                """
                template = getattr(scope.get("route"), "path_format", None)
                try:
                    await rt.core.oplogs.record_async(
                        tenant_id=tenant_id or rt.core.identity.current_tenant_id,
                        actor=actor,
                        actor_name=actor_name,
                        module=derive_module(req_path),
                        action=f"{method} {template or req_path}",
                        path=req_path,
                        status=status or ("success" if status_code < 400 else "failure"),
                        status_code=status_code,
                        ip=client_ip,
                        user_agent=req_user_agent,
                        trace_id=trace_id,
                        detail=_operation_detail(error=error),
                        anonymous=anonymous,
                    )
                except Exception as exc:  # noqa: BLE001 - 留痕失败绝不能影响业务响应
                    logger.warning("操作日志留痕失败，已丢弃（%s）", type(exc).__name__)

            def _operation_detail(*, error: dict[str, Any] | None = None) -> dict[str, Any]:
                """组装这次操作的详情：路径参数、查询参数、请求体、变更摘要、失败原因。

                脱敏、清洗与按预算裁剪都在 ``record()`` 内完成，这里只负责采集。
                """
                detail: dict[str, Any] = {}
                if auth_method:
                    detail["auth"] = auth_method
                params = scope.get("path_params")
                if isinstance(params, dict) and params:
                    detail["params"] = params
                if request_query:
                    detail["query"] = request_query
                if body_total:
                    try:
                        request: Any = json.loads(bytes(body_buf))
                    # 深层嵌套的 JSON 让 json 解码器抛 RecursionError（不是 ValueError）：
                    # 响应此时已经是 400，这里必须同样落到"只记体积"，否则这次失败写请求会不留痕。
                    except (ValueError, RecursionError):
                        request = None
                    if request is None or body_total > len(body_buf):
                        request = {"_omitted": True, "bytes": body_total}
                    detail["request"] = body_detail(req_path, request, body_total)
                state = scope.get("state")
                changes = state.get("oplog_changes") if isinstance(state, dict) else None
                if isinstance(changes, dict) and changes:
                    detail["changes"] = changes
                if error is not None:
                    detail["error"] = error
                elif status_code >= 400 and resp_buf:
                    detail.update(_response_error(bytes(resp_buf)))
                return detail

            async def _notify_operation() -> None:
                """写操作成功后交给通知服务分发（服务 · 通知管理）：默认流转 + 事件规则。

                先做纯内存预判：没有任何启用的规则订阅、且该路由也不会产生带默认受众的事件时立即返回。
                命中后才解析请求体、构造事件列表：带默认受众的事件走默认流转（发给当事人，规则可再追加
                目的地），其余事件只按规则分发——未命中的写请求零开销。
                """
                service = rt.core.notifications
                route = scope.get("route")
                template = getattr(route, "path_format", None) if route is not None else None
                if not template or not service.cares_about(method, str(template)):
                    return
                try:
                    request_body: Any = json.loads(bytes(body_buf)) if body_buf else {}
                except (ValueError, RecursionError):
                    request_body = {}
                # 新建项目请求体内联成员：项目 id 只在成功响应里（请求没带 key 时服务端随机生成），
                # 取出来才能按它读成员名单、合成「被加入项目」。
                created_project_id = ""
                if (
                    str(template) == "/api/v1/projects"
                    and isinstance(request_body, dict)
                    and isinstance(request_body.get("members"), list)
                ):
                    try:
                        created: Any = json.loads(bytes(resp_buf)) if resp_buf else {}
                    except (ValueError, RecursionError):
                        created = {}
                    if isinstance(created, dict):
                        created_project_id = str(created.get("id") or "")
                # 整份写入成员的路由（新建项目、PUT …/members、PUT 项目带 members）成功后再取一次
                # 名单、负责人与成员角色，供差分集合成增删 / 换负责人 / 角色变更事件。
                members_after: dict[str, dict[str, str]] = {}
                owners_after: dict[str, str] = {}
                member_roles_after: dict[str, dict[str, str]] = {}
                if needs_members_after(str(template)):
                    project_ids = [*members_before]
                    if created_project_id:
                        project_ids.append(created_project_id)
                    members_after = {
                        pid: rt.core.notifications.project_members(pid) for pid in project_ids
                    }
                    owners_after = {
                        pid: rt.core.notifications.project_owner(pid) for pid in project_ids
                    }
                    member_roles_after = {
                        pid: rt.core.notifications.project_member_roles(pid) for pid in project_ids
                    }
                await service.observe_operation(
                    {
                        "method": method,
                        "template": str(template),
                        "path": req_path,
                        "params": scope.get("path_params") or {},
                        "body": request_body,
                        "tenant_id": rt.core.identity.current_tenant_id,
                        "actor_id": rt.core.identity.current_user_id,
                        "actor_name": rt.core.identity.current_display_name,
                        "trace_id": trace_id,
                        "ip": client_ip,
                        "prior_names": prior_names,
                        "members_before": members_before,
                        "members_after": members_after,
                        "owners_before": owners_before,
                        "owners_after": owners_after,
                        "member_roles_before": member_roles_before,
                        "member_roles_after": member_roles_after,
                        "created_project_id": created_project_id,
                    }
                )

            ctx_token = None
            auth_method = ""
            # 插件静态资源令牌（15–30 分钟有效）走的是短寿命签名校验，与用户会话是两条
            # 独立的凭证链路：令牌过期只应让这一次资源请求 401，绝不能顺手清掉用户
            # 正常登录的 wharttest_session Cookie（否则挂机中的插件 iframe 或旧链接会把
            # 用户登出）。只有 Cookie 会话本身失效（resolve_cookie_session 失败）才清。
            asset_token_attempt = False
            try:
                if is_api_req:
                    auth_hdr = headers_dict.get("authorization", "")
                    cookie_sid = _extract_cookie(headers_dict.get("cookie"), "wharttest_session")
                    is_public = req_path in _PUBLIC_API_EXACT or req_path.startswith(_PUBLIC_API_PREFIXES)
                    if not is_public:
                        try:
                            if method in ("GET", "HEAD") and req_path.startswith("/api/v1/plugin-assets/s/"):
                                asset_token_attempt = True
                                await rt.verify_plugin_asset_request_path_async(
                                    req_path, cookie_session_id=cookie_sid
                                )
                                auth_method = "plugin_asset_token"
                            elif method in ("GET", "HEAD") and req_path.startswith("/api/v1/plugin-studio/drafts/s/"):
                                asset_token_attempt = True
                                rt.plugin_studio.verify_draft_asset_request_path(req_path)
                                auth_method = "plugin_draft_asset_token"
                            elif (
                                method in ("GET", "HEAD")
                                and req_path.startswith("/api/v1/plugin-trace/")
                                and "/viewer/" in req_path
                            ):
                                # 插件 trace viewer 静态资源公开可读（playwright 框架自有代码，无用户数据）；
                                # path jail / mime 白名单由 plugin_trace_routes 收口，这里只放行认证。
                                asset_token_attempt = True
                                auth_method = "plugin_trace_viewer_public"
                            elif (
                                method in ("GET", "HEAD")
                                and req_path.startswith("/api/v1/plugin-trace/")
                                and "/artifact/" in req_path
                                and not cookie_sid
                                and str(request_query.get("bridge") or "").strip()
                            ):
                                # 无会话 Cookie 的插件上下文（沙箱内嵌 / 免登录打开）：只认
                                # ?bridge=<T2 桥令牌>（HMAC 绑定 user/tenant/project/plugin）。
                                # 归属校验在路由内按令牌 claims 收口；失败统一 401，不泄路径。
                                asset_token_attempt = True
                                rt.verify_plugin_trace_bridge_token(
                                    str(request_query.get("bridge") or "").strip(),
                                    plugin_id=_plugin_trace_pid_from_path(req_path),
                                )
                                auth_method = "plugin_trace_bridge"
                            elif auth_hdr.startswith("Bearer "):
                                raw_tok = auth_hdr.removeprefix("Bearer ").strip()
                                # PG 模式下按哈希查 core_api_keys、节流回写 last_used_at，这些同步 IO
                                # 在 _async 包装里挪到工作线程，不占事件循环。
                                ctx_token = bind_request_context(
                                    await rt.core.identity.resolve_bearer_token_async(raw_tok)
                                )
                                auth_method = "api_key"
                            elif cookie_sid:
                                ctx_token = bind_request_context(
                                    rt.core.identity.resolve_cookie_session(cookie_sid)
                                )
                                auth_method = "session"
                            elif req_path != "/api/v1/auth/me" and effective_require_auth:
                                raise ServiceError(
                                    "unauthenticated",
                                    "未登录或会话已失效，请重新登录",
                                    http_status=401,
                                )
                        except ServiceError as exc:
                            status_code = exc.http_status
                            await _send_json_error(
                                send,
                                status=exc.http_status,
                                code=exc.code,
                                message=exc.message,
                                trace_id=trace_id,
                                clear_cookie=bool(
                                    cookie_sid and exc.http_status == 401 and not asset_token_attempt
                                ),
                            )
                            if is_write:
                                rt.core.audit.record(
                                    tenant_id=rt.core.identity.current_tenant_id,
                                    # 没通过认证就没有可信操作人：不能记成回落出来的默认管理员。
                                    actor=rt.core.identity.current_user_id if ctx_token is not None else "anonymous",
                                    action=f"{method} {req_path}",
                                    resource=req_path,
                                    decision="deny",
                                    reason=f"status={status_code}",
                                    trace_id=trace_id,
                                )
                            if is_logged and not is_public_path:
                                await _record_operation_log(
                                    actor="anonymous", error={"code": exc.code}, anonymous=True
                                )
                            return

                # 单对象路由（更新 / 删除成员、角色、组织、项目）执行后对象可能已经不存在：
                # 有启用的规则订阅这类路由时，先在请求执行前把对象名称取出来，通知里才能写
                # 「删除了成员 张三」而不是一串 ID。没有规则订阅时不做任何查询。
                prior_names: dict[str, str] = {}
                single_route = single_object_route(method, req_path)
                if single_route is not None and rt.core.notifications.cares_about(
                    method, single_route[0]
                ):
                    _, object_kind, object_id = single_route
                    prior_names[object_id] = rt.core.notifications.resolve_name(object_kind, object_id)

                # 带默认受众的项目事件（成员增删、项目归档 / 删除）要在请求执行前拿到成员名单：操作执行完名单可能已经不在。
                members_before: dict[str, dict[str, str]] = {}
                # 整份写入成员的路由还要在请求前记下负责人与成员角色：请求后换了人 / 改了角色才能补发对应事件。
                owners_before: dict[str, str] = {}
                member_roles_before: dict[str, dict[str, str]] = {}
                subject_route = subject_capture_route(method, req_path)
                if subject_route is not None and rt.core.notifications.cares_about(
                    method, subject_route[0]
                ):
                    _, subject_project_id = subject_route
                    members_before[subject_project_id] = rt.core.notifications.project_members(
                        subject_project_id
                    )
                    if needs_members_after(subject_route[0]):
                        owners_before[subject_project_id] = rt.core.notifications.project_owner(
                            subject_project_id
                        )
                        member_roles_before[subject_project_id] = (
                            rt.core.notifications.project_member_roles(subject_project_id)
                        )

                try:
                    await self.inner_app(scope, receive_tee, send_wrapper)
                except Exception as exc:
                    # 处理器抛出未捕获异常时，Starlette 的外层 ServerErrorMiddleware 会把
                    # 响应变成 500，但本中间件的收尾代码不会执行——最严重的失败反而会
                    # 从审计与操作日志里消失。这里先留痕再原样抛出。
                    aborted = response_started
                    # 响应头已经发出后才出错：OSError / ClientDisconnect 是客户端中途断开（取消对话流、关页面），
                    # 不是这次操作失败——保留实际发出的状态码，只在详情里标记 aborted。
                    client_gone = aborted and isinstance(exc, (OSError, ClientDisconnect))
                    status_code = status_code if aborted else 500
                    if is_write:
                        audit_tenant_id, audit_actor = _audit_attribution()
                        rt.core.audit.record(
                            tenant_id=audit_tenant_id,
                            actor=audit_actor,
                            action=f"{method} {req_path}",
                            resource=req_path,
                            decision="allow" if client_gone else "deny",
                            reason=f"status={status_code}" + (" client_disconnected" if client_gone else ""),
                            trace_id=trace_id,
                        )
                    # 公开端点与导出 / 探测类 GET 以及平台 MCP 的崩溃同样必须留痕：它们没有路由内的显式记录来兜底。
                    if (is_api_req or is_platform_mcp) and (is_write or is_logged):
                        if is_platform_mcp:
                            mcp_tenant, mcp_actor = _audit_attribution()
                            state = scope.get("state")
                            mcp_actor_name = (
                                str(state.get("audit_actor_name") or "")
                                if isinstance(state, dict) and mcp_actor != "anonymous"
                                else ""
                            )
                            actor, actor_name = mcp_actor, mcp_actor_name
                            anonymous = mcp_actor == "anonymous"
                            op_tenant_id: str | None = mcp_tenant
                        elif is_public_path:
                            actor, actor_name, anonymous = "anonymous", "", True
                            op_tenant_id = None
                        else:
                            actor = rt.core.identity.current_user_id
                            actor_name = rt.core.identity.current_display_name
                            anonymous = False
                            op_tenant_id = None
                        error: dict[str, Any] = {"type": type(exc).__name__}
                        if client_gone:
                            error["aborted"] = "client_disconnected"
                        await _record_operation_log(
                            actor=actor,
                            actor_name=actor_name,
                            tenant_id=op_tenant_id,
                            anonymous=anonymous,
                            error=error,
                            status=None if client_gone else "failure",
                        )
                    raise
                # 公开路径上请求没进路由处理器的失败，路由内的显式留痕不会执行，由中间件补一条匿名记录（畸形请求探测
                # 同样需要可追溯）：参数校验失败（422）在所有公开路径上都是路由层拒绝；404 / 405 只在 Webhook 前缀上算——
                # 别处的 404 / 405 可能是处理器自己抛的且路由内已显式留痕（如 SSO 登录的 provider 不存在），再补就双记。
                public_handler_skipped = is_api_req and is_public_path and (
                    status_code == 422
                    or (status_code in (404, 405) and req_path.startswith(_WEBHOOK_API_PREFIX))
                )
                if public_handler_skipped:
                    await _record_operation_log(actor="anonymous", anonymous=True)
                if is_write:
                    audit_tenant_id, audit_actor = _audit_attribution()
                    rt.core.audit.record(
                        tenant_id=audit_tenant_id,
                        actor=audit_actor,
                        action=f"{method} {req_path}",
                        resource=req_path,
                        decision="allow" if status_code < 400 else "deny",
                        reason=f"status={status_code}",
                        trace_id=trace_id,
                    )
                    # 操作日志：平台 MCP 按路由发布的真实操作人留痕；公开路径由路由显式记录真实操作人，此处跳过避免双记。
                    if is_platform_mcp:
                        mcp_tenant, mcp_actor = _audit_attribution()
                        state = scope.get("state")
                        mcp_actor_name = (
                            str(state.get("audit_actor_name") or "")
                            if isinstance(state, dict) and mcp_actor != "anonymous"
                            else ""
                        )
                        await _record_operation_log(
                            actor=mcp_actor,
                            actor_name=mcp_actor_name,
                            tenant_id=mcp_tenant,
                            anonymous=(mcp_actor == "anonymous"),
                        )
                    elif is_api_req and not is_public_path:
                        await _record_operation_log(
                            actor=rt.core.identity.current_user_id,
                            actor_name=rt.core.identity.current_display_name,
                        )
                    if status_code < 400:
                        # PG 模式下这是一次整份 L1 快照落盘，不改任何 L1 服务状态的写请求免掉。Webhook / OAuth /
                        # interop / 平台 MCP / 用户 UI 偏好入口只落 audit：审计事件只靠快照落库，同时避免高频
                        # 写触发整份落盘。落盘是旁路能力（WHTEST-1002）：PG 瞬断不得把已经成功的业务响应变成
                        # 5xx / ASGI 异常；失败详情由 persistence.error 承载（/api/health 可查），下一次成功
                        # 写入会重新落盘。
                        try:
                            if (
                                is_webhook_post
                                or is_public_oauth_post
                                or is_interop_call_post
                                or is_platform_mcp
                                or is_ui_prefs_write
                            ):
                                await rt.persist_state_async(only="audit")
                            elif not is_read_only_post:
                                await rt.persist_state_async()
                        except Exception as exc:  # noqa: BLE001 - 落盘失败绝不影响已成功的业务响应
                            logger.warning(
                                "写请求已成功但状态落盘失败，已忽略（%s）", type(exc).__name__
                            )
                        # 通知是旁路能力：任何失败只告警，绝不能改变已经成功的业务响应。
                        try:
                            await _notify_operation()
                        except Exception as exc:  # noqa: BLE001
                            logger.warning("操作事件通知失败，已忽略（%s）", type(exc).__name__)
                elif (
                    is_logged
                    and is_api_req
                    and auth_method != "plugin_asset_token"
                    and not public_handler_skipped
                ):
                    await _record_operation_log(
                        actor=rt.core.identity.current_user_id,
                        actor_name=rt.core.identity.current_display_name,
                    )
            finally:
                if ctx_token is not None:
                    reset_request_context(ctx_token)

    app.add_middleware(ForcedAuditMiddleware)

    async def _unhandled_exception_response(request: Request, exc: Exception) -> JSONResponse:
        """未捕获异常的 500 响应。

        它由外层 ServerErrorMiddleware 生成，ForcedAuditMiddleware 拦不到，所以在这里补回
        同一个 trace id：客户端拿它就能在操作日志 / 审计里找到这条 failure 记录。绝不回显异常内容。
        """
        trace = _request_trace_id(request)
        return JSONResponse(
            status_code=500,
            content={"code": "internal_error", "message": "服务器内部错误，请稍后重试"},
            headers={"x-trace-id": trace} if trace else None,
        )

    app.add_exception_handler(Exception, _unhandled_exception_response)

    def _raise_permission_error(message: str) -> None:
        if not rt.core.identity.current_role_exists():
            raise ServiceError(
                "role_missing",
                "当前账号绑定的角色已不存在，请管理员重新分配角色",
                data={"role": rt.core.identity.current_role},
                http_status=403,
            )
        raise ServiceError("permission_denied", message, http_status=403)

    def _require_permission(point: str) -> None:
        if not rt.allowed(point):
            _raise_permission_error(f"permission denied: {point}")

    def _require_any_permission(*points: str) -> None:
        if any(rt.allowed(point) for point in points):
            return
        _raise_permission_error(f"permission denied: any of {', '.join(points)}")

    def _is_plugin_active(plugin_id: str) -> bool:
        if not rt.host:
            return False
        return any(e.id == plugin_id and e.state == "active" for e in rt.host.entries)

    async def _log_operation(
        request: Request,
        *,
        actor: str,
        module: str,
        action: str,
        path: str,
        status: str,
        status_code: int,
        detail: dict[str, Any] | None = None,
        actor_name: str = "",
        tenant_id: str | None = None,
        anonymous: bool = False,
    ) -> None:
        """路由内显式留痕的统一入口（公开端点没有请求级身份上下文，中间件记不到真实操作人）。

        自动补齐来源 IP / User-Agent / trace；PG 落库在工作线程上完成，不占用事件循环。
        """
        await rt.core.oplogs.record_async(
            tenant_id=tenant_id if tenant_id is not None else rt.core.identity.current_tenant_id,
            actor=actor,
            actor_name=actor_name,
            module=module,
            action=action,
            path=path,
            status=status,
            status_code=status_code,
            ip=_request_client_ip(request),
            user_agent=_request_user_agent(request),
            trace_id=_request_trace_id(request),
            detail=detail,
            anonymous=anonymous,
        )

    from .ai_gateway_routes import build_ai_gateway_router
    from .auth_apikeys_routes import build_auth_apikeys_router
    from .chat_routes import build_chat_router
    from .files_routes import build_files_router
    from .identity_ui_routes import build_identity_ui_router
    from .mcp_oauth_routes import build_mcp_oauth_router
    from .model_pool_routes import build_model_pool_router
    from .notifications_routes import build_notifications_router
    from .plugins_market_routes import build_plugins_market_router
    from .project_routes import build_project_router, build_projects_core_router
    from .security_audit_routes import build_security_audit_router
    from .sso_system_routes import build_sso_system_router

    app.include_router(
        build_auth_apikeys_router(
            rt,
            effective_require_auth=effective_require_auth,
            require_permission=_require_permission,
            is_plugin_active=_is_plugin_active,
            log_operation=_log_operation,
            request_client_ip=_request_client_ip,
            request_trace_id=_request_trace_id,
        )
    )
    app.include_router(
        build_identity_ui_router(
            rt,
            require_permission=_require_permission,
            require_any_permission=_require_any_permission,
        )
    )
    app.include_router(
        build_plugins_market_router(
            rt,
            require_permission=_require_permission,
            is_plugin_active=_is_plugin_active,
            extract_cookie=_extract_cookie,
            reject_oversized_multipart=_reject_oversized_multipart,
        )
    )
    app.include_router(
        build_projects_core_router(
            rt,
            require_permission=_require_permission,
            require_any_permission=_require_any_permission,
        )
    )
    app.include_router(
        build_security_audit_router(
            rt,
            require_permission=_require_permission,
        )
    )
    app.include_router(
        build_notifications_router(
            rt,
            require_permission=_require_permission,
        )
    )
    app.include_router(
        build_sso_system_router(
            rt,
            require_permission=_require_permission,
            require_any_permission=_require_any_permission,
            is_plugin_active=_is_plugin_active,
        )
    )
    app.include_router(
        build_ai_gateway_router(
            rt,
            require_permission=_require_permission,
            require_any_permission=_require_any_permission,
            raise_permission_error=_raise_permission_error,
            log_operation=_log_operation,
            oauth_result_page=_oauth_result_page,
        )
    )
    app.include_router(
        build_model_pool_router(
            rt,
            require_permission=_require_permission,
            require_any_permission=_require_any_permission,
        )
    )
    app.include_router(
        build_mcp_oauth_router(
            rt,
            require_permission=_require_permission,
            request_client_ip=_request_client_ip,
            log_operation=_log_operation,
        )
    )
    app.include_router(
        build_chat_router(
            rt,
            require_permission=_require_permission,
            require_any_permission=_require_any_permission,
            request_trace_id=_request_trace_id,
        )
    )

    app.include_router(build_files_router(rt, require_permission=_require_permission))

    # ------------------------------------------------------------------
    # React 生产前端托管（apps/web/dist）：唯一前端入口。
    # - /                  -> React 入口（dist/app.html）
    # - /app、/app/*      -> history 深链一律回落 React 入口，静态资源走 /app/assets
    # 旧静态页（/pages/*.html、/assets/js/*）已删除，访问返回 404。
    # ------------------------------------------------------------------
    def _spa_document() -> str:
        """返回 React 入口文档；dist 未构建时给出可操作的构建提示。"""
        if SPA_ENTRY.exists():
            return SPA_ENTRY.read_text(encoding="utf-8")
        return (
            "<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            "<title>WHartTest 3.0</title></head><body>"
            "<h1>WHartTest 3.0 Control Plane</h1>"
            "<p>前端尚未构建：请先执行 <code>pnpm -C apps/web run build</code> 生成 "
            "<code>apps/web/dist</code>。</p></body></html>"
        )

    def _dist_file(relative: str) -> Path | None:
        """解析 dist 内的文件，越界或不存在时返回 None。"""
        dist_root = WEB_DIST_DIR.resolve()
        candidate = (WEB_DIST_DIR / relative).resolve()
        if candidate != dist_root and dist_root not in candidate.parents:
            return None
        return candidate if candidate.is_file() else None

    if SPA_ASSETS_DIR.exists():
        app.mount(
            "/app/assets",
            StaticFiles(directory=str(SPA_ASSETS_DIR)),
            name="app-assets",
        )

    if WEB_DIST_DIR.exists():

        @app.get("/app", response_class=HTMLResponse)
        @app.get("/app/{spa_path:path}", response_class=HTMLResponse)
        async def app_spa(spa_path: str = "") -> Response:
            # 历史深链 /app/langgraph-chat(/*)：LLM 对话页现行路径是 /app/chat，
            # 这里做 307 重定向，既保证旧链接 / 旧书签可用，也让地址栏回到规范路径。
            if spa_path == "langgraph-chat" or spa_path.startswith("langgraph-chat/"):
                return RedirectResponse(f"/app/chat{spa_path[len('langgraph-chat'):]}", status_code=307)
            if spa_path:
                # 非 /app/assets 前缀的静态文件（如 dist 根上的 favicon）直接返回文件。
                resolved = _dist_file(spa_path)
                if resolved is not None and not spa_path.startswith(SPA_ASSETS_SUBPATH):
                    return FileResponse(resolved)
            return HTMLResponse(_spa_document(), headers={"Cache-Control": "no-cache"})

    @app.get("/", response_class=HTMLResponse)
    async def web_entry_html() -> Response:
        # React 是唯一前端入口。
        return HTMLResponse(_spa_document(), headers={"Cache-Control": "no-cache"})

    @app.get("/index.html", response_class=HTMLResponse)
    async def web_index_html() -> Response:
        # 旧的静态入口 index.html 已删除，旧链接统一回到 React 入口。
        return RedirectResponse("/", status_code=307)

    from .node_env_package_routes import build_node_env_package_router
    from .nodes_routes import build_nodes_router
    from .platform_control_routes import build_platform_control_router
    from .plugin_bridge_routes import build_plugin_bridge_router
    from .plugin_interop_routes import build_plugin_interop_router
    from .plugin_nav_routes import build_plugin_nav_router
    from .plugin_studio_routes import build_plugin_studio_router
    from .project_config_routes import build_project_secrets_router
    from .project_environments_routes import build_project_environments_router
    from .project_models_routes import build_project_models_router
    from .quickchat_routes import build_quickchat_router
    from .runtime_env_routes import build_runtime_env_router
    from .skills_routes import build_skills_router
    from .sop_routes import build_sop_router

    app.include_router(
        build_nodes_router(
            rt,
            require_permission=_require_permission,
            require_any_permission=_require_any_permission,
        )
    )
    app.include_router(
        build_node_env_package_router(
            rt,
            require_any_permission=_require_any_permission,
            packages=rt.node_env_packages,
            log_operation=_log_operation,
        )
    )
    app.include_router(build_project_router(rt))
    app.include_router(
        build_project_secrets_router(
            rt,
            require_permission=_require_permission,
            require_any_permission=_require_any_permission,
        )
    )
    app.include_router(
        build_project_environments_router(
            rt,
            require_permission=_require_permission,
            require_any_permission=_require_any_permission,
        )
    )
    app.include_router(build_project_models_router(rt, require_permission=_require_permission))
    app.include_router(
        build_quickchat_router(
            rt,
            require_permission=_require_permission,
        )
    )
    app.include_router(
        build_sop_router(
            rt,
            require_permission=_require_permission,
        )
    )
    app.include_router(
        build_skills_router(
            rt,
            require_permission=_require_permission,
        )
    )
    app.include_router(
        build_runtime_env_router(
            rt,
            require_permission=_require_permission,
            require_any_permission=_require_any_permission,
        )
    )
    app.include_router(
        build_plugin_bridge_router(
            rt,
            require_permission=_require_permission,
        )
    )
    app.include_router(
        build_plugin_interop_router(
            rt,
            require_permission=_require_permission,
        )
    )
    app.include_router(
        build_plugin_studio_router(
            rt,
            require_permission=_require_permission,
        )
    )
    app.include_router(
        build_plugin_nav_router(
            rt,
            require_permission=_require_permission,
        )
    )
    # 插件 trace 在线回放的两条只读路由（viewer 静态资源 + 登记 zip）：fail-closed，见模块 docstring。
    from .plugin_trace_routes import build_plugin_trace_router

    app.include_router(build_plugin_trace_router(rt, require_permission=_require_permission))

    from .llm_logs_routes import build_llm_logs_router
    from .project_change_doc_routes import build_project_change_doc_router
    from .project_hooks_routes import build_project_hooks_router
    from .project_overview_routes import build_project_overview_router
    from .project_repos_routes import build_project_repos_router
    from .project_versions_routes import build_project_versions_router
    from .search_routes import build_search_router
    from .user_prefs_routes import build_user_prefs_router
    from .wakeup_routes import build_wakeup_router

    app.include_router(
        build_project_repos_router(
            rt,
            require_permission=_require_permission,
            require_any_permission=_require_any_permission,
        )
    )
    # 版本变更集的 GET 会出站取数：真的取了数才留痕，由路由显式记录（中间件不留 GET）。
    app.include_router(
        build_project_versions_router(
            rt,
            require_permission=_require_permission,
            log_operation=_log_operation,
        )
    )
    # 版本差异说明：GET 同变更集的 GET（真的取了变更集才留痕）；POST 造一次性模型调用交给服务，由中间件留痕。
    app.include_router(
        build_project_change_doc_router(
            rt,
            require_permission=_require_permission,
            log_operation=_log_operation,
        )
    )
    app.include_router(build_project_overview_router(rt, require_permission=_require_permission))
    # 公开的 Webhook 入口：没有请求级身份上下文，留痕由路由显式记录（匿名）。
    app.include_router(build_project_hooks_router(rt, log_operation=_log_operation))
    app.include_router(build_search_router(rt))
    app.include_router(build_llm_logs_router(rt, require_permission=_require_permission))
    app.include_router(build_wakeup_router(rt, require_permission=_require_permission))
    # 用户级 UI 偏好（按账号持久化侧栏菜单顺序等）：只读写本人偏好，登录即可、不需要权限点。
    app.include_router(build_user_prefs_router(rt))

    app.include_router(
        build_platform_control_router(
            rt,
            effective_require_auth=effective_require_auth,
            require_permission=_require_permission,
            require_any_permission=_require_any_permission,
        )
    )

    # ------------------------------------------------------------------
    # React SPA 深链回落：注册在所有 /api 路由之后，避免遮蔽接口路由。
    # 只接管未被任何 API / 静态挂载命中的 GET 路径；/api 下仍返回 404。
    # ------------------------------------------------------------------
    if WEB_DIST_DIR.exists():

        @app.get("/{spa_path:path}", response_class=HTMLResponse)
        async def web_spa_fallback(spa_path: str = "") -> Response:
            # /api 与已删除的静态页前缀（pages/、assets/）不参与 SPA 回落，保持 404。
            if spa_path.startswith(("api/", "pages/", "assets/", "app/")):
                raise HTTPException(status_code=404, detail=f"Not Found: /{spa_path}")
            return HTMLResponse(_spa_document())

    return app


app = create_app()
