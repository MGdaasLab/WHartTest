"""Dedicated FastAPI router for Platform MCP OAuth 2.1 Server & Grant List.

Implements:
- RFC 9728 OAuth 2.0 Protected Resource Metadata (`/.well-known/oauth-protected-resource*`)
- RFC 8414 OAuth 2.0 Authorization Server Metadata (`/.well-known/oauth-authorization-server`)
- RFC 7591 Dynamic Client Registration (`POST /oauth/register`)
- OAuth 2.1 + PKCE S256 Authorization & Token Issuance (`GET /oauth/authorize`, `POST /oauth/token`, `POST /oauth/revoke`)
- Authenticated Consent & Authorization List APIs (`/api/v1/ai/mcp/platform/oauth/*`, `/api/v1/ai/mcp/platform/grants*`)
"""

from __future__ import annotations

import base64
import html
import json
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field
from wharttest_contracts import ServiceError
from wharttest_services.mcp_oauth_server import (
    ALLOWED_TTL_DAYS,
    DEFAULT_TTL_DAYS,
    SUPPORTED_SCOPES,
    append_query_params,
)

from .runtime import PlatformRuntime

_MAX_FORM_BODY_BYTES = 64 * 1024
_NO_STORE_HEADERS = {"Cache-Control": "no-store", "Pragma": "no-cache"}


class OAuthDecisionBody(BaseModel):
    responseType: str = Field(default="code")
    clientId: str = Field(..., min_length=1, max_length=128)
    redirectUri: str = Field(..., min_length=1, max_length=512)
    codeChallenge: str = Field(..., min_length=43, max_length=128)
    codeChallengeMethod: str = Field(default="S256")
    scope: str = Field(default="")
    state: str = Field(default="", max_length=512)
    resource: str = Field(default="", max_length=512)
    decision: str = Field(..., pattern="^(approve|deny)$")
    ttlDays: int = Field(default=DEFAULT_TTL_DAYS)
    allowedTools: list[str] | None = None


_TOOL_SCOPE_PLUGIN_IDS = {
    "api_testing": "com.wharttest.api-testing",
    "requirements": "com.wharttest.requirements",
    "requirement": "com.wharttest.requirements",
    "test_cases": "com.wharttest.test-cases",
    "test_case": "com.wharttest.test-cases",
    "ui_automation": "com.wharttest.ui-automation",
    "ui": "com.wharttest.ui-automation",
}


def _available_exposed_tools(rt: PlatformRuntime) -> list[dict[str, Any]]:
    host = getattr(rt, "host", None)
    entries = getattr(host, "entries", ()) if host is not None else ()
    active = {
        str(getattr(entry, "id", "") or "")
        for entry in entries
        if str(getattr(entry, "state", "") or "") == "active"
    }
    disabled = {
        str(getattr(entry, "id", "") or "")
        for entry in entries
        if str(getattr(entry, "id", "") or "")
        and str(getattr(entry, "state", "") or "") != "active"
    }
    if entries:
        disabled.update(
            plugin_id for plugin_id in set(_TOOL_SCOPE_PLUGIN_IDS.values()) if plugin_id not in active
        )
    out: list[dict[str, Any]] = []
    for tool in rt.core.ai_gateway.platform_tools():
        if not tool.get("exposed"):
            continue
        scope = str(tool.get("scope") or "").strip()
        domain = str(tool.get("domain") or "").strip().lower()
        plugin_id = _TOOL_SCOPE_PLUGIN_IDS.get(scope) or _TOOL_SCOPE_PLUGIN_IDS.get(domain, "")
        if plugin_id and plugin_id in disabled:
            continue
        out.append(tool)
    return out


class PlatformGrantUpdateBody(BaseModel):
    scope: str = Field(..., pattern="^(mcp:read|mcp:tools)$")
    allowedTools: list[str] = Field(default_factory=list)


def _request_origin(rt: PlatformRuntime, request: Request) -> tuple[str, str]:
    """Return `(origin, mcp_endpoint)` aligned with Platform MCP endpoint resolution."""
    proto = (
        (request.headers.get("x-forwarded-proto") or request.url.scheme or "http")
        .split(",")[0]
        .strip()
    )
    host = (
        (
            request.headers.get("x-forwarded-host")
            or request.headers.get("host")
            or request.url.netloc
            or ""
        )
        .split(",")[0]
        .strip()
    )
    base_hint = f"{proto}://{host}" if host else None
    endpoint = rt.core.ai_gateway._resolve_platform_mcp_endpoint(base_hint)
    parsed = urlparse(endpoint)
    origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else endpoint.rstrip("/")
    return origin, endpoint


def _oauth_error_response(error: str, description: str, *, status_code: int = 400) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        headers=_NO_STORE_HEADERS,
        content={
            "error": error,
            "error_description": description,
        },
    )


def _authorize_error_html(title: str, message: str, *, status_code: int = 400) -> HTMLResponse:
    safe_title = html.escape(title)
    safe_msg = html.escape(message)
    body = (
        "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{safe_title} - WHartTest</title>"
        "<style>"
        "body{margin:0;min-height:100vh;display:grid;place-items:center;"
        "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;"
        "background:#f6f7f9;color:#111827;padding:20px;box-sizing:border-box}"
        ".card{max-width:440px;width:100%;background:#fff;border:1px solid #e5e7eb;"
        "border-radius:14px;padding:24px;box-shadow:0 8px 28px rgba(15,23,42,.06)}"
        "h1{margin:0 0 8px;font-size:17px;font-weight:600}"
        "p{margin:0;font-size:13.5px;line-height:1.6;color:#4b5563}"
        "</style></head><body><main class='card'>"
        f"<h1>{safe_title}</h1><p>{safe_msg}</p>"
        "</main></body></html>"
    )
    return HTMLResponse(status_code=status_code, content=body, headers=_NO_STORE_HEADERS)


async def _parse_oauth_body(request: Request) -> dict[str, str]:
    raw = await request.body()
    if len(raw) > _MAX_FORM_BODY_BYTES:
        raise ServiceError("invalid_request", "请求体超出上限", http_status=413)
    if not raw:
        return {}
    ctype = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if ctype == "application/json":
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ServiceError("invalid_request", "请求体 JSON 格式无效", http_status=400) from exc
        if not isinstance(parsed, dict):
            raise ServiceError("invalid_request", "请求体必须是对象", http_status=400)
        return {str(k): "" if v is None else str(v) for k, v in parsed.items()}
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ServiceError("invalid_request", "请求体编码必须是 UTF-8", http_status=400) from exc
    return {k: v for k, v in parse_qsl(decoded, keep_blank_values=True)}


def _extract_basic_client_credentials(auth_header: str | None) -> tuple[str | None, str | None]:
    raw = str(auth_header or "").strip()
    if not raw.lower().startswith("basic "):
        return None, None
    encoded = raw[6:].strip()
    try:
        decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
    except Exception:  # noqa: BLE001
        return None, None
    if ":" not in decoded:
        return None, None
    cid, secret = decoded.split(":", 1)
    return cid, secret


def build_mcp_oauth_router(
    rt: PlatformRuntime,
    *,
    require_permission: Callable[[str], None],
    request_client_ip: Callable[[Request], str],
    log_operation: Callable[..., Any],
) -> APIRouter:
    router = APIRouter()

    # ------------------------------------------------------------------
    # Discovery Metadata (RFC 9728 + RFC 8414)
    # ------------------------------------------------------------------
    @router.get("/.well-known/oauth-protected-resource")
    @router.get("/.well-known/oauth-protected-resource/mcp")
    async def oauth_protected_resource_metadata(request: Request) -> JSONResponse:
        origin, endpoint = _request_origin(rt, request)
        return JSONResponse(
            status_code=200,
            content={
                "resource": endpoint,
                "authorization_servers": [origin],
                "scopes_supported": list(SUPPORTED_SCOPES),
                "bearer_methods_supported": ["header"],
            },
        )

    @router.get("/.well-known/oauth-authorization-server")
    async def oauth_authorization_server_metadata(request: Request) -> JSONResponse:
        origin, _ = _request_origin(rt, request)
        return JSONResponse(
            status_code=200,
            content={
                "issuer": origin,
                "authorization_endpoint": f"{origin}/oauth/authorize",
                "token_endpoint": f"{origin}/oauth/token",
                "registration_endpoint": f"{origin}/oauth/register",
                "revocation_endpoint": f"{origin}/oauth/revoke",
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": ["none", "client_secret_post"],
                "scopes_supported": list(SUPPORTED_SCOPES),
            },
        )

    # ------------------------------------------------------------------
    # RFC 7591 Dynamic Client Registration
    # ------------------------------------------------------------------
    @router.post("/oauth/register")
    async def oauth_register_client(request: Request) -> JSONResponse:
        raw = await request.body()
        if len(raw) > _MAX_FORM_BODY_BYTES:
            return _oauth_error_response("invalid_client_metadata", "注册报文过大", status_code=413)
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, ValueError):
            return _oauth_error_response("invalid_client_metadata", "无效的 JSON 请求体", status_code=400)
        if not isinstance(payload, dict):
            return _oauth_error_response("invalid_client_metadata", "请求体必须是 JSON 对象", status_code=400)
        try:
            created = await rt.core.mcp_oauth.register_client_async(
                payload,
                client_ip=request_client_ip(request),
            )
        except ServiceError as exc:
            return _oauth_error_response(exc.code, exc.message, status_code=exc.http_status)
        return JSONResponse(status_code=201, headers=_NO_STORE_HEADERS, content=created)

    # ------------------------------------------------------------------
    # OAuth 2.1 Browser Authorization Entry
    # ------------------------------------------------------------------
    @router.get("/oauth/authorize")
    async def oauth_authorize_entry(
        request: Request,
        response_type: str = Query(default=""),
        client_id: str = Query(default=""),
        redirect_uri: str = Query(default=""),
        code_challenge: str = Query(default=""),
        code_challenge_method: str = Query(default=""),
        scope: str = Query(default=""),
        state: str = Query(default=""),
        resource: str = Query(default=""),
    ) -> Any:
        # WHTEST-808：公开授权入口先按来源 IP 限流，匿名刷 client_id 不再每次持锁查库；
        # 纯内存窗口判定，无 IO，可直接在事件循环上执行。
        try:
            rt.core.mcp_oauth.enforce_authorize_rate_limit(request_client_ip(request))
        except ServiceError as exc:
            # WHTEST-1012: 限流 429 同样渲染友好 HTML 错误页（与其它不可信参数错误体验一致），
            # 不再返回裸 JSON；状态码保持 429，客户端仍能识别限流语义。
            return _authorize_error_html("授权请求过于频繁", exc.message, status_code=exc.http_status)
        # RFC 6749 §4.1.2.1：client_id / redirect_uri 不可信时绝不能重定向（防开放重定向），
        # 只能展示错误页；二者可信后，其余参数错误要以 error 回调告知客户端而不是展示 HTML。
        try:
            trusted = await rt.core.mcp_oauth.validate_authorize_trust_async(
                client_id=client_id,
                redirect_uri=redirect_uri,
            )
        except ServiceError as exc:
            return _authorize_error_html("授权请求无效", exc.message)
        try:
            validated = await rt.core.mcp_oauth.validate_authorize_request_async(
                response_type=response_type,
                client_id=client_id,
                redirect_uri=redirect_uri,
                code_challenge=code_challenge,
                code_challenge_method=code_challenge_method,
                scope=scope,
                state=state,
                resource=resource,
            )
        except ServiceError as exc:
            return RedirectResponse(
                url=append_query_params(
                    trusted["redirectUri"],
                    {"error": exc.code, "error_description": exc.message, "state": state.strip()},
                ),
                status_code=302,
                headers=_NO_STORE_HEADERS,
            )

        query_params = [
            ("response_type", "code"),
            ("client_id", validated["clientId"]),
            ("redirect_uri", validated["redirectUri"]),
            ("code_challenge", validated["codeChallenge"]),
            ("code_challenge_method", "S256"),
            ("scope", validated["scope"]),
        ]
        if validated["state"]:
            query_params.append(("state", validated["state"]))
        if validated["resource"]:
            query_params.append(("resource", validated["resource"]))
        return RedirectResponse(
            url=f"/app/oauth/authorize?{urlencode(query_params)}",
            status_code=302,
            headers=_NO_STORE_HEADERS,
        )

    # ------------------------------------------------------------------
    # OAuth 2.1 Token & RFC 7009 Revocation Endpoints
    # ------------------------------------------------------------------
    @router.post("/oauth/token")
    async def oauth_token_endpoint(request: Request) -> JSONResponse:
        try:
            params = await _parse_oauth_body(request)
        except ServiceError as exc:
            return _oauth_error_response(exc.code, exc.message, status_code=exc.http_status)

        grant_type = (params.get("grant_type") or "").strip()
        basic_cid, basic_secret = _extract_basic_client_credentials(request.headers.get("authorization"))
        client_id = (params.get("client_id") or basic_cid or "").strip()
        client_secret = params.get("client_secret") or basic_secret

        try:
            if grant_type == "authorization_code":
                token_resp = await rt.core.mcp_oauth.exchange_authorization_code_async(
                    code=params.get("code") or "",
                    client_id=client_id,
                    redirect_uri=params.get("redirect_uri") or "",
                    code_verifier=params.get("code_verifier") or "",
                    client_secret=client_secret,
                    resource=params.get("resource") or "",
                    user_agent=(request.headers.get("user-agent") or "")[:240],
                    client_ip=request_client_ip(request),
                )
            elif grant_type == "refresh_token":
                token_resp = await rt.core.mcp_oauth.refresh_access_token_async(
                    refresh_token=params.get("refresh_token") or "",
                    client_id=client_id,
                    client_secret=client_secret,
                )
            else:
                return _oauth_error_response(
                    "unsupported_grant_type",
                    "仅支持 authorization_code 与 refresh_token",
                    status_code=400,
                )
        except ServiceError as exc:
            await log_operation(
                request,
                module="ai",
                action=f"mcp_oauth.{grant_type or 'token'}",
                path="/oauth/token",
                status="failure",
                status_code=exc.http_status,
                actor="anonymous",
                anonymous=True,
                detail={"clientId": client_id, "error": {"code": exc.code}},
            )
            return _oauth_error_response(exc.code, exc.message, status_code=exc.http_status)

        await log_operation(
            request,
            module="ai",
            action=f"mcp_oauth.{grant_type}",
            path="/oauth/token",
            status="success",
            status_code=200,
            actor="anonymous",
            anonymous=True,
            detail={"clientId": client_id, "scope": token_resp.get("scope", "")},
        )
        return JSONResponse(status_code=200, headers=_NO_STORE_HEADERS, content=token_resp)

    @router.post("/oauth/revoke")
    async def oauth_revoke_endpoint(request: Request) -> JSONResponse:
        try:
            params = await _parse_oauth_body(request)
        except ServiceError as exc:
            return _oauth_error_response(exc.code, exc.message, status_code=exc.http_status)
        token = (params.get("token") or "").strip()
        if token:
            await rt.core.mcp_oauth.revoke_by_token_async(token)
        # RFC 7009 §2.2: always return 200 regardless of whether the token existed.
        return JSONResponse(status_code=200, headers=_NO_STORE_HEADERS, content={"ok": True})

    # ------------------------------------------------------------------
    # Authenticated Consent & Authorization List APIs
    # ------------------------------------------------------------------
    @router.get("/api/v1/ai/mcp/platform/oauth/request")
    async def get_oauth_consent_request(
        response_type: str = Query(default="code"),
        client_id: str = Query(default=""),
        redirect_uri: str = Query(default=""),
        code_challenge: str = Query(default=""),
        code_challenge_method: str = Query(default=""),
        scope: str = Query(default=""),
        state: str = Query(default=""),
        resource: str = Query(default=""),
    ) -> dict[str, Any]:
        require_permission("project.view")
        validated = await rt.core.mcp_oauth.validate_authorize_request_async(
            response_type=response_type,
            client_id=client_id,
            redirect_uri=redirect_uri,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            scope=scope,
            state=state,
            resource=resource,
        )
        tools = _available_exposed_tools(rt)
        write_count = sum(1 for t in tools if str(t.get("mode") or "") == "写")
        read_count = len(tools) - write_count
        return {
            "clientId": validated["clientId"],
            "clientName": validated["clientName"],
            "clientUri": validated["clientUri"],
            "redirectUri": validated["redirectUri"],
            "requestedScope": validated["scope"],
            "state": validated["state"],
            "resource": validated["resource"],
            "allowedTtlDays": sorted(ALLOWED_TTL_DAYS),
            "defaultTtlDays": DEFAULT_TTL_DAYS,
            "exposedToolsCount": len(tools),
            "readOnlyToolsCount": read_count,
            "writeToolsCount": write_count,
            "availableTools": [
                {
                    "name": str(t.get("name") or ""),
                    "mcpName": str(t.get("mcpName") or t.get("name") or ""),
                    "mode": str(t.get("mode") or "读"),
                    "description": str(t.get("description") or ""),
                    "domain": str(t.get("domain") or ""),
                    "exposed": True,
                }
                for t in tools
            ],
            "user": {
                "id": rt.core.identity.current_user_id,
                "name": rt.core.identity.current_display_name,
                "email": rt.core.identity.current_email,
            },
        }

    @router.post("/api/v1/ai/mcp/platform/oauth/decision")
    async def submit_oauth_decision(body: OAuthDecisionBody) -> dict[str, Any]:
        require_permission("project.view")
        validated = await rt.core.mcp_oauth.validate_authorize_request_async(
            response_type=body.responseType,
            client_id=body.clientId,
            redirect_uri=body.redirectUri,
            code_challenge=body.codeChallenge,
            code_challenge_method=body.codeChallengeMethod,
            scope=body.scope,
            state=body.state,
            resource=body.resource,
        )
        if body.decision == "deny":
            redirect_to = append_query_params(
                validated["redirectUri"],
                {"error": "access_denied", "state": validated["state"]},
            )
            return {
                "ok": True,
                "approved": False,
                "redirectTo": redirect_to,
            }

        approved_scope = body.scope or validated["scope"]
        allowed_tools: list[str] | None = None
        if body.allowedTools is not None:
            exposed_tools = _available_exposed_tools(rt)
            by_name = {
                str(t.get("name") or ""): t
                for t in exposed_tools
                if str(t.get("name") or "")
            }
            for t in exposed_tools:
                mcp_name = str(t.get("mcpName") or "")
                if mcp_name:
                    by_name[mcp_name] = t
            selected: list[str] = []
            for raw_name in body.allowedTools:
                name = str(raw_name or "").strip()
                if name and name not in selected:
                    selected.append(name)
            invalid = [name for name in selected if name not in by_name]
            if invalid:
                raise ServiceError(
                    "invalid_tool_scope",
                    f"选择的工具不在当前可暴露范围内：{', '.join(invalid)}",
                    http_status=400,
                )
            if not selected:
                raise ServiceError("invalid_tool_scope", "至少选择一个允许的工具模块", http_status=400)
            canonical_tools = list(dict.fromkeys(str(by_name[name].get("name") or name) for name in selected))
            if approved_scope == "mcp:read":
                write_names = [
                    str(by_name[name].get("name") or name)
                    for name in selected
                    if str(by_name[name].get("mode") or "") == "写"
                ]
                if write_names:
                    raise ServiceError(
                        "invalid_tool_scope",
                        "只读授权不能包含写入工具",
                        http_status=400,
                    )
            allowed_tools = canonical_tools
        issued = await rt.core.mcp_oauth.issue_authorization_code_async(
            request_meta=validated,
            tenant_id=rt.core.identity.current_tenant_id,
            user_id=rt.core.identity.current_user_id,
            user_name=rt.core.identity.current_display_name,
            user_email=rt.core.identity.current_email,
            approved_scope=approved_scope,
            allowed_tools=allowed_tools,
            ttl_days=body.ttlDays,
        )
        return {
            "ok": True,
            "approved": True,
            **issued,
        }

    def _may(point: str) -> bool:
        """按钮级 MCP 判权（docs/PERMISSION-ACTIONS.md §4）：查看全部用户的授权记录要专用点
        ai.mcp.grant.view（与 MCP 管理视图 ai.mcp.view 解耦）；撤销他人授权要 ai.mcp.delete。"""
        return bool(rt.allowed(point))

    @router.get("/api/v1/ai/mcp/platform/grants")
    async def list_platform_mcp_grants(
        scope: str = Query(default="mine", pattern="^(mine|all)$"),
    ) -> dict[str, Any]:
        require_permission("project.view")
        can_manage_all = _may("ai.mcp.grant.view")
        include_all = scope == "all" and can_manage_all
        items = await rt.core.mcp_oauth.list_grants_async(
            tenant_id=rt.core.identity.current_tenant_id,
            user_id=rt.core.identity.current_user_id,
            include_all=include_all,
        )
        active_count = sum(1 for item in items if item.get("status") == "active")
        return {
            "items": items,
            "canManageAll": can_manage_all,
            "activeCount": active_count,
            "scope": "all" if include_all else "mine",
        }

    @router.patch("/api/v1/ai/mcp/platform/grants/{grant_id}")
    async def update_platform_mcp_grant(grant_id: str, body: PlatformGrantUpdateBody) -> dict[str, Any]:
        require_permission("project.view")
        exposed_tools = _available_exposed_tools(rt)
        by_name = {str(t.get("name") or ""): t for t in exposed_tools if str(t.get("name") or "")}
        for t in exposed_tools:
            mcp_name = str(t.get("mcpName") or "")
            if mcp_name:
                by_name[mcp_name] = t
        selected: list[str] = []
        for raw_name in body.allowedTools:
            name = str(raw_name or "").strip()
            if name and name not in selected:
                selected.append(name)
        invalid = [name for name in selected if name not in by_name]
        if invalid:
            raise ServiceError(
                "invalid_tool_scope",
                f"选择的工具不在当前可暴露范围内：{', '.join(invalid)}",
                http_status=400,
            )
        if not selected:
            raise ServiceError("invalid_tool_scope", "至少选择一个允许的工具模块", http_status=400)
        canonical_tools = list(
            dict.fromkeys(str(by_name[name].get("name") or name) for name in selected)
        )
        if body.scope == "mcp:read":
            write_names = [
                str(by_name[name].get("name") or name)
                for name in selected
                if str(by_name[name].get("mode") or "") == "写"
            ]
            if write_names:
                raise ServiceError(
                    "invalid_tool_scope",
                    "只读授权不能包含写入工具",
                    http_status=400,
                )
        item = await rt.core.mcp_oauth.update_grant_permissions_async(
            grant_id=grant_id,
            tenant_id=rt.core.identity.current_tenant_id,
            actor_user_id=rt.core.identity.current_user_id,
            can_manage_all=_may("ai.mcp.delete"),
            scope=body.scope,
            allowed_tools=canonical_tools,
        )
        return {"ok": True, "item": item}

    @router.delete("/api/v1/ai/mcp/platform/grants/{grant_id}")
    async def revoke_platform_mcp_grant(grant_id: str) -> dict[str, Any]:
        require_permission("project.view")
        item = await rt.core.mcp_oauth.revoke_grant_async(
            grant_id=grant_id,
            tenant_id=rt.core.identity.current_tenant_id,
            actor_user_id=rt.core.identity.current_user_id,
            can_manage_all=_may("ai.mcp.delete"),
        )
        return {"ok": True, "item": item}

    @router.delete("/api/v1/ai/mcp/platform/grants/{grant_id}/permanent")
    async def delete_platform_mcp_grant(grant_id: str) -> dict[str, Any]:
        require_permission("project.view")
        result = await rt.core.mcp_oauth.delete_grant_async(
            grant_id=grant_id,
            tenant_id=rt.core.identity.current_tenant_id,
            actor_user_id=rt.core.identity.current_user_id,
            can_manage_all=_may("ai.mcp.delete"),
        )
        return {"ok": True, **result}

    return router
