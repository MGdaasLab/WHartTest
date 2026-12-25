"""Host-side reverse RPC handler for T1 plugin outbound HTTP via an execution node (`host.node.httpRequest`).

Security boundaries (fail-closed):
- Caller identity (`tenantId` / `projectId` / `userId`) comes strictly from the authoritative
  `_host` scope bound by the control plane for the active T1 invoke; payload-supplied tenant,
  project, user, or allowlist fields are ignored.
- The calling plugin's manifest must be active, project-scoped, and declare both `node:exec`
  and `outbound:http`.
- Every call re-checks `node.exec` RBAC, project visibility, and node visibility (`public` ∪
  own `private`; invisible or unknown nodes return `404 node_not_found`, never leaking existence).
- `allowedTargets` is ALWAYS read from the project's authoritative outbound policy on the
  control plane; if empty or unreadable, the node rejects the request fail-closed.
- Request headers and body are forwarded in-memory to `node_gateway.call_node("http.request", ...)`
  and are never logged or persisted.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from wharttest_contracts import ServiceError
from wharttest_services.identity import bind_request_context, reset_request_context
from wharttest_services.item_scope import is_item_visible_to
from wharttest_services.node_gateway import NODE_NOT_FOUND_CODE, node_not_found_message

if TYPE_CHECKING:
    from .runtime import PlatformRuntime

_NODE_HTTP_RPC_METHODS = frozenset({"host.node.httpRequest"})
_REQUIRED_CAPABILITIES = ("node:exec", "outbound:http")
_DEFAULT_TIMEOUT_MS = 30_000
_MIN_TIMEOUT_MS = 1_000
_MAX_TIMEOUT_MS = 120_000
_RPC_SLACK_SECONDS = 10.0


def _plugin_manifest(rt: PlatformRuntime, plugin_id: str) -> Any | None:
    host = getattr(rt, "host", None)
    for entry in getattr(host, "entries", None) or ():
        if str(getattr(entry, "id", "")) == plugin_id and getattr(entry, "state", "") == "active":
            return getattr(entry, "manifest", None)
    return None


def _require_plugin_capabilities(rt: PlatformRuntime, plugin_id: str) -> None:
    manifest = _plugin_manifest(rt, plugin_id)
    if manifest is None:
        raise ServiceError("capability_denied", "插件未激活，无法调用节点 HTTP 通道。", http_status=403)
    if getattr(getattr(manifest, "client", None), "scope", None) != "project":
        raise ServiceError("capability_denied", "仅项目级插件可调用节点 HTTP 通道。", http_status=403)
    caps = set(getattr(manifest, "capabilities", None) or ())
    missing = [cap for cap in _REQUIRED_CAPABILITIES if cap not in caps]
    if missing:
        raise ServiceError(
            "capability_denied",
            f"插件缺少所需能力声明：{', '.join(missing)}",
            http_status=403,
        )


def _resolve_authoritative_scope(
    rt: PlatformRuntime, scope: dict[str, Any]
) -> tuple[str, str, str]:
    tenant_id = str(scope.get("tenantId") or "").strip()
    project_id = str(scope.get("projectId") or "").strip()
    user_id = str(scope.get("userId") or "").strip()
    if not project_id:
        raise ServiceError("project_required", "缺少项目上下文，无法通过执行节点发包。", http_status=400)
    if not tenant_id:
        raise ServiceError("invalid_input", "缺少租户上下文。", http_status=400)
    if not user_id:
        raise ServiceError("permission_denied", "缺少操作人身份。", http_status=403)
    rt.core.identity.get_project(project_id, tenant_id=tenant_id, apply_scope=False)
    if not rt.core.identity.project_visible_to_user(project_id, user_id):
        raise ServiceError("project_not_found", "项目不存在或无权访问。", http_status=404)
    return tenant_id, project_id, user_id


def _project_allowed_targets(rt: PlatformRuntime, project_id: str) -> list[str]:
    try:
        policy = rt.core.identity.get_project_policy(project_id)
        raw = getattr(getattr(policy, "outbound", None), "allowed_targets", None) or ()
        return [str(item).strip() for item in raw if str(item).strip()]
    except Exception:  # noqa: BLE001 - fail-closed: unreadable allowlist means empty allowlist
        return []


def _clamp_timeout_ms(raw: Any) -> int:
    try:
        val = int(raw) if raw is not None else _DEFAULT_TIMEOUT_MS
    except (TypeError, ValueError):
        val = _DEFAULT_TIMEOUT_MS
    return max(_MIN_TIMEOUT_MS, min(_MAX_TIMEOUT_MS, val))


async def handle_host_node_http_rpc(
    rt: PlatformRuntime,
    plugin_id: str,
    method: str,
    params: dict[str, Any],
    scope: dict[str, Any],
) -> dict[str, Any]:
    """Dispatch `host.node.httpRequest` from a T1 worker to the user's selected execution node."""
    if method not in _NODE_HTTP_RPC_METHODS:
        raise ServiceError("method_not_found", f"未知的宿主节点接口：{method}", http_status=404)

    _require_plugin_capabilities(rt, plugin_id)
    tenant_id, project_id, user_id = _resolve_authoritative_scope(rt, scope)

    # Re-bind authoritative caller context so `rt.allowed("node.exec")` checks the invoking user
    # consistently across both HTTP dispatch and detached background node-run orchestration.
    user_ctx = rt.core.identity.resolve_user_context(user_id, tenant_id=tenant_id)
    tok = bind_request_context(user_ctx)
    try:
        if not rt.allowed("node.exec"):
            raise ServiceError("permission_denied", "缺少 node.exec 权限，无法通过执行节点发包。", http_status=403)
    finally:
        reset_request_context(tok)

    node_id = str(params.get("nodeId") or "").strip()
    if not node_id:
        raise ServiceError("invalid_input", "缺少目标执行节点 nodeId。", http_status=400)
    node = await rt.node_gateway.find_node_async(node_id, tenant_id=tenant_id)
    if node is None or not is_item_visible_to(node, user_id=user_id):
        raise ServiceError(NODE_NOT_FOUND_CODE, node_not_found_message(node_id), http_status=404)

    url = str(params.get("url") or "").strip()
    if not url:
        raise ServiceError("invalid_url", "缺少请求 URL。", http_status=400)

    timeout_ms = _clamp_timeout_ms(params.get("timeoutMs"))
    allowed_targets = _project_allowed_targets(rt, project_id)

    raw_headers = params.get("headers")
    headers: dict[str, str] = {}
    if isinstance(raw_headers, dict):
        for k, v in raw_headers.items():
            name = str(k or "").strip()
            if name:
                headers[name] = str(v if v is not None else "")

    rpc_params: dict[str, Any] = {
        "method": str(params.get("method") or "GET").strip().upper() or "GET",
        "url": url,
        "headers": headers,
        "allowedTargets": allowed_targets,
        "timeoutMs": timeout_ms,
        "insecureSkipVerify": bool(params.get("insecureSkipVerify", False)),
        "followRedirects": bool(params.get("followRedirects", False)),
        "includeRawBody": bool(params.get("includeRawBody", False)),
    }
    if isinstance(params.get("bodyBase64"), str) and params["bodyBase64"]:
        rpc_params["bodyBase64"] = params["bodyBase64"]
    elif isinstance(params.get("body"), str) and params["body"]:
        rpc_params["body"] = params["body"]
    if params.get("maxResponseBytes") is not None:
        try:
            rpc_params["maxResponseBytes"] = int(params["maxResponseBytes"])
        except (TypeError, ValueError):
            pass

    return await rt.node_gateway.call_node(
        node_id,
        "http.request",
        rpc_params,
        tenant_id=tenant_id,
        timeout=(timeout_ms / 1000.0) + _RPC_SLACK_SECONDS,
    )
