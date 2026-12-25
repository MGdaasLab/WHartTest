"""Remote external MCP server registry, PKCE/DCR OAuth flows, and AgentScope MCP configs."""

from __future__ import annotations

import hashlib
import re
import secrets
import threading
import time
import weakref
from collections.abc import Callable
from concurrent.futures import Future
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from wharttest_contracts import ServiceError

from ..item_scope import (
    SCOPE_FILTER_ALL,
    ensure_item_visible,
    ensure_item_writable,
    filter_visible_items,
    is_item_visible_to,
    item_scope_fields,
    normalize_scope_filter,
    resolve_item_scope,
    resolve_scope_change,
)
from ..mcp_client import (
    RemoteMcpClient,
    mask_secret_value,
    normalize_remote_transport,
    validate_remote_mcp_url,
    validate_remote_mcp_url_async,
)
from ..mcp_oauth import (
    MANUAL_REDIRECT_URI,
    STATE_TTL_SECONDS,
    build_authorize_url,
    callback_redirect_uri,
    discover_from_authorization_server,
    discover_oauth_metadata,
    exchange_authorization_code,
    extract_authorization_code,
    generate_pkce_pair,
    generate_state,
    iso_after,
    probe_www_authenticate,
    refresh_access_token,
    register_dynamic_client,
)
from .common import _now_local_iso

_LEGACY_DEMO_MCP_COMMANDS: dict[str, str] = {
    "filesystem": "npx @modelcontextprotocol/server-filesystem ~/workspace",
    "playwright": "npx @playwright/mcp --headless --browser chromium",
    "gitlab": "https://mcp.example.com/gitlab/sse",
    "fetch": "https://mcp.example.com/fetch/sse",
}
_SAFE_TOOL_ALIAS_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_SAFE_SERVER_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_MCP_NOT_FOUND_CODE = "mcp_not_found"
_MCP_LATENCY_WINDOW = 200


class _McpProbeFlights:
    """按 server_id 登记在途握手（单飞，WHTEST-1152）。

    refresh / test 在工作线程里并发到达时，同一 server 同一时刻只握手一次：后到者等在途
    结果，不重复建连，也就没有两个线程交错回写同一条记录的窗口。
    """

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._flights: dict[str, Future[dict[str, Any]]] = {}

    def start(self, server_id: str) -> tuple[Future[dict[str, Any]], bool]:
        """登记握手，返回 (在途 Future, 本线程是否为执行者)。"""
        with self._guard:
            flight = self._flights.get(server_id)
            if flight is None:
                flight = Future()
                self._flights[server_id] = flight
                return flight, True
            return flight, False

    def finish(self, server_id: str, flight: Future[dict[str, Any]]) -> None:
        """交还执行权。必须先于 set_result / set_exception：等待者醒来时登记已清，
        它随后再 start 才能成为新的执行者，而不是读到一个已完成的在途项。"""
        with self._guard:
            if self._flights.get(server_id) is flight:
                del self._flights[server_id]


class _McpSyncState:
    """单个网关实例的同步状态：握手在途登记表 + 延迟样本锁。"""

    __slots__ = ("flights", "latency_lock")

    def __init__(self) -> None:
        self.flights = _McpProbeFlights()
        self.latency_lock = threading.Lock()


# 锁与在途登记表不能放进网关实例的 __dict__：persistence 把服务的 vars() 整体 pickle 进 L1
# 快照，threading.Lock 不可 pickle。因此按网关实例弱引用挂在模块级，实例回收后自动清除；
# 懒建本身也要互斥——refresh / test 改经 asyncio.to_thread 并发执行后（WHTEST-1000），两个
# 工作线程同时首次触达若各建一份锁，等于没锁（WHTEST-1152）。
_MCP_STATE_GUARD = threading.Lock()
_MCP_SYNC_STATES: weakref.WeakKeyDictionary[Any, _McpSyncState] = weakref.WeakKeyDictionary()


def _mcp_sync_state(gateway: Any) -> _McpSyncState:
    with _MCP_STATE_GUARD:
        state = _MCP_SYNC_STATES.get(gateway)
        if state is None:
            state = _McpSyncState()
            _MCP_SYNC_STATES[gateway] = state
        return state


def _mcp_not_found_message(server_id: str) -> str:
    return f"External MCP {server_id!r} not found"


def default_oauth_state() -> dict[str, Any]:
    """外部 MCP 的 OAuth 授权记录：只有 str/None，可直接 pickle 落库（契约 §2）。"""
    return {
        "mode": None,
        "authorizationServer": None,
        "resource": None,
        "clientId": None,
        "clientSecret": None,
        "redirectUri": None,
        "state": None,
        "stateExpiresAt": None,
        "codeVerifier": None,
        "accessToken": None,
        "refreshToken": None,
        "expiresAt": None,
        "updatedAt": None,
        "lastError": None,
        # 发起授权的用户：回调是匿名 GET，留痕时靠它把"谁发起的授权"补回去。
        "initiatedBy": None,
    }


def _oauth_record(rec: dict[str, Any]) -> dict[str, Any]:
    raw = rec.get("oauth")
    return raw if isinstance(raw, dict) else {}


def _iso_is_past(value: Any) -> bool:
    text = str(value or "").strip()
    if not text:
        return False
    try:
        expires = datetime.fromisoformat(text)
    except ValueError:
        return False
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    return expires <= datetime.now(UTC)


def _serialize_oauth(rec: dict[str, Any]) -> dict[str, Any]:
    """脱敏后的 OAuth 状态（契约 §3）：令牌、secret、verifier、state 一律不出现在响应里。"""
    raw = _oauth_record(rec)
    access_token = str(raw.get("accessToken") or "").strip()
    has_refresh = bool(str(raw.get("refreshToken") or "").strip())
    mode = raw.get("mode")
    return {
        "authorized": bool(access_token) and not (_iso_is_past(raw.get("expiresAt")) and not has_refresh),
        "mode": mode if mode in ("callback", "manual") else None,
        "expiresAt": raw.get("expiresAt") if isinstance(raw.get("expiresAt"), str) else None,
        "hasRefreshToken": has_refresh,
        "authorizationServer": (
            raw.get("authorizationServer")
            if isinstance(raw.get("authorizationServer"), str)
            else None
        ),
        "lastError": raw.get("lastError") if isinstance(raw.get("lastError"), str) else None,
    }


def _mark_external_mcp_load_failure(rec: dict[str, Any], message: str) -> None:
    """对话链路加载失败落到记录上：MCP 页面的状态徽标转为「连接失败」，原因作为悬停提示。

    一次性 update：对话链路（事件循环线程）与工作线程里的握手回写可能同时改这条记录，
    读者不会读到「状态已变、原因还是旧的」的半截组合。
    """
    rec.update({"status": "连接失败", "lastError": message})


def _serialize_external_mcp(rec: dict[str, Any]) -> dict[str, Any]:
    """序列化外部 MCP 记录：隐藏原始认证凭据，统一推导工具列表与摘要状态。

    ``scope`` / ``ownerUserId`` 由 item_scope 统一推导后输出（历史记录缺字段按 public）。
    """
    item = dict(rec)
    item.update(item_scope_fields(rec))
    raw_token = str(item.pop("authToken", "") or "").strip()
    raw_headers = item.pop("headers", None)
    item.pop("oauth", None)
    tools_raw = item.get("tools")
    tools = [dict(t) for t in tools_raw if isinstance(t, dict)] if isinstance(tools_raw, list) else []
    item["tools"] = tools
    if isinstance(tools_raw, list):
        item["toolsCount"] = len(tools)
    else:
        item["toolsCount"] = int(rec.get("toolsCount", 0) or 0)
    item["hasAuthToken"] = bool(raw_token)
    item["authTokenMasked"] = mask_secret_value(raw_token)
    item["headerNames"] = (
        sorted(str(k) for k in raw_headers.keys()) if isinstance(raw_headers, dict) else []
    )
    item.setdefault("lastLatencyMs", None)
    item.setdefault("lastError", None)
    item.setdefault("lastCheckedAt", None)
    item.setdefault("serverInfo", None)
    item["oauth"] = _serialize_oauth(rec)
    return item


class AiGatewayExternalMcpMixin:
    """Remote HTTP/SSE MCP server management, OAuth 2.1 + PKCE flows, and tool dispatch."""

    if TYPE_CHECKING:
        _external_mcp: dict[str, dict[str, Any]]
        _mcp_latency_samples: list[int]
        _tool_call_counts: dict[str, int]
        _tool_last_called: dict[str, str]

    # ------------------------------------------------------------------
    # 4. External MCP
    # ------------------------------------------------------------------
    def _mcp_probe_flights(self) -> _McpProbeFlights:
        return _mcp_sync_state(self).flights

    def _record_mcp_latency(self, latency_ms: int) -> None:
        # 样本窗口的追加与裁剪在同一互斥区内：握手 / 工具调用在工作线程写，对话链路在
        # 事件循环线程写（WHTEST-1152）。
        with _mcp_sync_state(self).latency_lock:
            self._mcp_latency_samples.append(latency_ms)
            if len(self._mcp_latency_samples) > _MCP_LATENCY_WINDOW:
                del self._mcp_latency_samples[:-_MCP_LATENCY_WINDOW]

    def _mcp_latency_snapshot(self) -> list[int]:
        with _mcp_sync_state(self).latency_lock:
            return list(self._mcp_latency_samples)

    def _require_external_mcp(
        self,
        server_id: str,
        *,
        user_id: str,
        can_manage: bool = False,
        writable: bool = False,
    ) -> dict[str, Any]:
        """按当前用户取记录：不可见 / 不存在一律 404（不泄露存在性）；写路径再按归属判权。"""
        srv = self._external_mcp.get(server_id)
        not_found = {
            "not_found_code": _MCP_NOT_FOUND_CODE,
            "not_found_message": _mcp_not_found_message(server_id),
        }
        if writable:
            ensure_item_writable(srv, user_id=user_id, can_manage=can_manage, **not_found)
        else:
            ensure_item_visible(srv, user_id=user_id, **not_found)
        assert srv is not None
        return srv

    def ensure_external_mcp_visible(self, server_id: str, *, user_id: str = "") -> None:
        """路由层前置：他人私有 / 不存在 → 404，不向调用方泄露条目是否存在。"""
        self._require_external_mcp(server_id, user_id=user_id)

    def list_external_mcp(
        self,
        *,
        keyword: str | None = None,
        transport: str | None = None,
        status: str | None = None,
        user_id: str = "",
        scope_filter: str = SCOPE_FILTER_ALL,
    ) -> dict[str, Any]:
        """外部 MCP 列表：只含当前用户可见的条目，汇总也只按可见集合统计（他人私有不能从数字里被推断）。

        ``scope_filter`` 与关键字 / 传输 / 状态一样只过滤条目，不影响汇总。
        """
        all_items = [
            _serialize_external_mcp(s)
            for s in filter_visible_items(self._external_mcp.values(), user_id=user_id)
        ]
        connected = sum(1 for s in all_items if s["status"] == "已连接" and s["enabled"])
        total_tools = sum(
            s["toolsCount"] for s in all_items if s["enabled"] and s["status"] == "已连接"
        )
        today_calls = sum(int(s.get("todayCalls", 0) or 0) for s in all_items)
        # 平均值与样本数取自同一份快照：工作线程并发追加 / 裁剪时两者不会对不上。
        latency_samples = self._mcp_latency_snapshot()

        items = all_items
        want_scope = normalize_scope_filter(scope_filter)
        if want_scope != SCOPE_FILTER_ALL:
            items = [s for s in items if s["scope"] == want_scope]
        if keyword:
            kw = keyword.strip().lower()
            items = [s for s in items if kw in s["name"].lower() or kw in s["command"].lower()]
        if transport:
            want = transport.strip().lower()
            if want in ("streamable-http", "streamable_http"):
                want = "http"
            items = [s for s in items if str(s["transport"]).strip().lower() == want]
        if status:
            items = [s for s in items if s["status"] == status]

        return {
            "items": items,
            "total": len(items),
            "scopeFilter": want_scope,
            "summary": {
                "connectedCount": connected,
                "totalCount": len(all_items),
                "availableTools": total_tools,
                "todayCalls": today_calls,
                "avgLatencyMs": (
                    int(round(sum(latency_samples) / len(latency_samples)))
                    if latency_samples
                    else None
                ),
                "latencySampleCount": len(latency_samples),
            },
        }

    def add_external_mcp(
        self,
        payload: dict[str, Any],
        *,
        user_id: str = "",
        can_manage: bool = False,
    ) -> dict[str, Any]:
        # 鉴权先于业务校验：显式 public 需管理权限（403），私有条目 owner 记为本人。
        scope, owner_user_id = resolve_item_scope(payload, user_id=user_id, can_manage=can_manage)
        name = str(payload.get("name", "")).strip()
        if not name:
            raise ServiceError("invalid_mcp_name", "MCP 服务名称不能为空", http_status=400)
        norm_transport = normalize_remote_transport(str(payload.get("transport", "HTTP")))
        url = validate_remote_mcp_url(str(payload.get("url") or payload.get("command") or ""))

        raw_id = str(payload.get("id") or "").strip()
        if raw_id:
            if raw_id in {".", ".."} or not _SAFE_SERVER_ID_RE.match(raw_id):
                raise ServiceError("invalid_mcp_id", f"非法的 MCP 服务 ID: {raw_id!r}", http_status=400)
            sid = raw_id
            # 同 id 重复添加等同覆盖：不能借 POST 顶掉他人的私有 / 公共条目，先按归属判权再定 scope。
            existing = self._external_mcp.get(sid)
            if existing is not None:
                self._require_external_mcp(
                    sid, user_id=user_id, can_manage=can_manage, writable=True
                )
                scope, owner_user_id = resolve_scope_change(
                    existing, payload, user_id=user_id, can_manage=can_manage
                )
        else:
            slug = _SAFE_TOOL_ALIAS_RE.sub("-", name.lower()).strip("-")
            sid = slug or f"mcp-{uuid4().hex[:8]}"
            while sid in self._external_mcp:
                sid = f"{slug or 'mcp'}-{uuid4().hex[:4]}"

        raw_headers = payload.get("headers")
        headers = (
            {str(k).strip(): str(v) for k, v in raw_headers.items() if str(k).strip()}
            if isinstance(raw_headers, dict)
            else {}
        )
        rec: dict[str, Any] = {
            "id": sid,
            "name": name,
            "category": str(payload.get("category") or "自定义").strip() or "自定义",
            "command": url,
            "transport": norm_transport,
            "tools": [],
            "toolsCount": 0,
            "todayCalls": 0,
            "status": "未测试",
            "enabled": bool(payload.get("enabled", True)),
            "source": "remote",
            "authToken": str(payload.get("authToken") or "").strip(),
            "headers": headers,
            "lastLatencyMs": None,
            "lastError": None,
            "lastCheckedAt": None,
            "serverInfo": None,
            "oauth": default_oauth_state(),
            "scope": scope,
            "ownerUserId": owner_user_id,
        }
        self._external_mcp[sid] = rec
        return _serialize_external_mcp(rec)

    def update_external_mcp(
        self,
        server_id: str,
        payload: dict[str, Any],
        *,
        user_id: str = "",
        can_manage: bool = False,
    ) -> dict[str, Any]:
        srv = self._require_external_mcp(
            server_id, user_id=user_id, can_manage=can_manage, writable=True
        )
        scope, owner_user_id = resolve_scope_change(
            srv, payload, user_id=user_id, can_manage=can_manage
        )

        endpoint_changed = False
        url_changed = False
        if "name" in payload:
            new_name = str(payload.get("name") or "").strip()
            if not new_name:
                raise ServiceError("invalid_mcp_name", "MCP 服务名称不能为空", http_status=400)
            srv["name"] = new_name
        if "category" in payload and payload.get("category") is not None:
            srv["category"] = str(payload["category"]).strip() or "自定义"
        if "transport" in payload and payload.get("transport") is not None:
            new_transport = normalize_remote_transport(str(payload["transport"]))
            if new_transport != srv.get("transport"):
                srv["transport"] = new_transport
                endpoint_changed = True
        if "url" in payload or "command" in payload:
            new_url = validate_remote_mcp_url(str(payload.get("url") or payload.get("command") or ""))
            if new_url != srv.get("command"):
                srv["command"] = new_url
                endpoint_changed = True
                url_changed = True
        if "enabled" in payload and payload.get("enabled") is not None:
            srv["enabled"] = bool(payload["enabled"])
        if "authToken" in payload and payload["authToken"] is not None:
            new_token = str(payload["authToken"]).strip()
            if new_token != str(srv.get("authToken") or ""):
                srv["authToken"] = new_token
                endpoint_changed = True
                # WHTEST-1294：显式写入非空静态令牌 = 显式切换到静态凭据，OAuth 授权令牌一并作废。
                # 否则旧的已授权令牌仍按「OAuth 优先」盖过刚写入的令牌，写错令牌的「测试连接」
                # 永远通过，错误的凭据配置被静默掩盖（fail-open）。清空令牌（清除已存令牌）不动 OAuth。
                if new_token:
                    srv["oauth"] = default_oauth_state()
        if "headers" in payload and isinstance(payload["headers"], dict):
            new_headers = {
                str(k).strip(): str(v) for k, v in payload["headers"].items() if str(k).strip()
            }
            if new_headers != (srv.get("headers") or {}):
                srv["headers"] = new_headers
                endpoint_changed = True

        srv["source"] = "remote"
        srv["scope"] = scope
        srv["ownerUserId"] = owner_user_id
        if endpoint_changed:
            srv["status"] = "未测试"
            srv["tools"] = []
            srv["toolsCount"] = 0
            srv["lastError"] = None
            srv["lastLatencyMs"] = None
            srv["lastCheckedAt"] = None
            srv["serverInfo"] = None
        if url_changed:
            # 令牌 / state / PKCE verifier 都是按资源地址签发的，换地址后必须重新授权。
            srv["oauth"] = default_oauth_state()
        return _serialize_external_mcp(srv)

    async def add_external_mcp_async(
        self,
        payload: dict[str, Any],
        *,
        user_id: str = "",
        can_manage: bool = False,
    ) -> dict[str, Any]:
        """创建的异步入口（WHTEST-1000）：DNS 校验经 loop.getaddrinfo 不阻塞事件循环，
        随后复用同步领域方法——其内部校验命中短 TTL 缓存，无阻塞 IO。"""
        url = str(payload.get("url") or payload.get("command") or "")
        if url.strip():
            await validate_remote_mcp_url_async(url)
        return self.add_external_mcp(payload, user_id=user_id, can_manage=can_manage)

    async def update_external_mcp_async(
        self,
        server_id: str,
        payload: dict[str, Any],
        *,
        user_id: str = "",
        can_manage: bool = False,
    ) -> dict[str, Any]:
        """更新的异步入口：仅在改动 url/command 时预解析 DNS，其余字段无解析开销。"""
        if "url" in payload or "command" in payload:
            url = str(payload.get("url") or payload.get("command") or "")
            if url.strip():
                await validate_remote_mcp_url_async(url)
        return self.update_external_mcp(
            server_id, payload, user_id=user_id, can_manage=can_manage
        )

    def delete_external_mcp(
        self, server_id: str, *, user_id: str = "", can_manage: bool = False
    ) -> dict[str, Any]:
        self._require_external_mcp(server_id, user_id=user_id, can_manage=can_manage, writable=True)
        del self._external_mcp[server_id]
        prefix = f"{server_id}:"
        if isinstance(getattr(self, "_tool_call_counts", None), dict):
            for key in [k for k in self._tool_call_counts if k.startswith(prefix)]:
                self._tool_call_counts.pop(key, None)
        if isinstance(getattr(self, "_tool_last_called", None), dict):
            for key in [k for k in self._tool_last_called if k.startswith(prefix)]:
                self._tool_last_called.pop(key, None)
        return {"deleted": server_id, "removed": True}

    def toggle_external_mcp(
        self, server_id: str, enabled: bool, *, user_id: str = "", can_manage: bool = False
    ) -> dict[str, Any]:
        srv = self._require_external_mcp(
            server_id, user_id=user_id, can_manage=can_manage, writable=True
        )
        srv["enabled"] = bool(enabled)
        return _serialize_external_mcp(srv)

    def _mcp_average_latency(self) -> int | None:
        samples = self._mcp_latency_snapshot()
        if not samples:
            return None
        return int(round(sum(samples) / len(samples)))

    def _build_remote_mcp_client(
        self,
        srv: dict[str, Any],
        *,
        http_client_factory: Any = None,
    ) -> RemoteMcpClient:
        transport = normalize_remote_transport(str(srv.get("transport") or ""))
        headers = srv.get("headers") if isinstance(srv.get("headers"), dict) else None
        oauth = _oauth_record(srv)
        refresh_available = bool(str(oauth.get("refreshToken") or "").strip())

        def _refresh() -> dict[str, Any] | None:
            return self._refresh_oauth_token(srv, http_client_factory=http_client_factory)

        def _on_error(message: str) -> None:
            # 刷新失败必须落到记录上，不能静默沿用过期令牌。
            srv["lastError"] = message

        return RemoteMcpClient(
            url=str(srv.get("command") or ""),
            transport=transport,
            auth_token=str(srv.get("authToken") or ""),
            headers=headers,
            http_client_factory=http_client_factory,
            oauth_access_token=str(oauth.get("accessToken") or ""),
            oauth_expires_at=str(oauth.get("expiresAt") or "") or None,
            oauth_refresh=_refresh if refresh_available else None,
            on_oauth_error=_on_error,
        )

    def test_external_mcp(
        self, server_id: str, *, user_id: str = "", can_manage: bool = False
    ) -> dict[str, Any]:
        # 测试连接会真实外发握手并把 status/tools/lastLatencyMs 回写记录，属于写操作：
        # 本人私有可测，公共需管理权限（与 list_external_mcp_tools refresh 同口径，WHTEST-961）。
        srv = self._require_external_mcp(
            server_id, user_id=user_id, can_manage=can_manage, writable=True
        )
        return self._probe_external_mcp_serialized(srv)

    def _probe_external_mcp_serialized(
        self,
        srv: dict[str, Any],
        *,
        note_oauth_required: bool = True,
        on_lead: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """握手入口：同一 server 同一时刻最多一个在途握手（WHTEST-1152）。

        refresh / test 经 asyncio.to_thread 并发执行后，不再有两个线程交错回写同一条记录、
        也不重复建连：后到者直接采用在途握手的结果（同一 server 片刻前的真实测量）。

        note_oauth_required=False（授权后重测）不能采用别人的结果——它必须基于刚落库的令牌
        自己握手——所以只等同在途握手结束，再自己执行；on_lead 在取得执行权之后、握手之前
        调用，供调用方在这一刻给记录取样。
        """
        server_id = str(srv.get("id") or "")
        flights = self._mcp_probe_flights()
        while True:
            flight, leader = flights.start(server_id)
            if leader:
                break
            if note_oauth_required:
                return flight.result()
            try:
                flight.result()
            except Exception:  # noqa: BLE001 - 授权前发起的在途握手成败与否，都不影响授权后的重测
                pass
        try:
            # on_lead 与握手同属执行者的登记期（WHTEST-1205）：取样回调一旦抛出，也必须先交还
            # 执行权再上抛——否则该 server 的 Future 永久留在在途表，后续 refresh / test 全部卡死。
            if on_lead is not None:
                on_lead()
            result = self._probe_external_mcp_connection(
                srv, note_oauth_required=note_oauth_required
            )
        except BaseException as exc:
            flights.finish(server_id, flight)
            flight.set_exception(exc)
            raise
        flights.finish(server_id, flight)
        flight.set_result(result)
        return result

    def _probe_external_mcp_connection(
        self, srv: dict[str, Any], *, note_oauth_required: bool = True
    ) -> dict[str, Any]:
        """真实外发握手并把 status/tools/lastLatencyMs 回写记录；不做权限判定，供测试连接与授权后刷新复用。

        只经 _probe_external_mcp_serialized 调用（同一 server 的握手串行化）。回写一律用一次
        update：事件循环线程上的读者（列表、对话装配）不会读到「状态已是已连接、工具清单还是
        旧的」这种改了一半的记录。

        note_oauth_required=False 用于授权后刷新：即便握手被 401 拒绝也不清空刚存好的令牌
        （那会把它误判为「需要重新授权」），只回写连接状态。
        """
        server_id = str(srv.get("id") or "")
        client = self._build_remote_mcp_client(srv)
        t0 = time.perf_counter()
        try:
            discovered = client.discover_tools()
        except Exception as exc:  # noqa: BLE001 - 将握手异常转为可读连接状态
            latency_ms = max(1, int((time.perf_counter() - t0) * 1000))
            self._record_mcp_latency(latency_ms)
            err_msg = str(exc)
            oauth_hint = self._note_oauth_required(srv, exc) if note_oauth_required else None
            if oauth_hint:
                err_msg = oauth_hint
            existing_tools = list(srv.get("tools") or []) if isinstance(srv.get("tools"), list) else []
            srv.update(
                {
                    "status": "连接失败",
                    "lastError": err_msg,
                    "lastLatencyMs": latency_ms,
                    "lastCheckedAt": _now_local_iso(),
                }
            )
            return {
                "ok": False,
                "measured": True,
                "serverId": server_id,
                "transport": srv["transport"],
                "toolsCount": int(srv.get("toolsCount", len(existing_tools)) or 0),
                "tools": existing_tools,
                "latencyMs": latency_ms,
                "status": "连接失败",
                "message": err_msg,
                "oauth": _serialize_oauth(srv),
            }

        tools = list(discovered.get("tools") or [])
        latency_ms = int(discovered["latencyMs"])
        self._record_mcp_latency(latency_ms)
        srv.update(
            {
                "tools": tools,
                "toolsCount": len(tools),
                "status": "已连接",
                "serverInfo": discovered.get("serverInfo"),
                "lastLatencyMs": latency_ms,
                "lastError": None,
                "lastCheckedAt": _now_local_iso(),
            }
        )
        return {
            "ok": True,
            "measured": True,
            "serverId": server_id,
            "transport": srv["transport"],
            "toolsCount": len(tools),
            "tools": tools,
            "serverInfo": srv["serverInfo"],
            "latencyMs": latency_ms,
            "status": "已连接",
            "message": f"MCP 握手成功，发现 {len(tools)} 个工具",
            "oauth": _serialize_oauth(srv),
        }

    def _refresh_mcp_status_after_oauth(self, srv: dict[str, Any]) -> None:
        """WHTEST-1082：授权令牌落库后立即重测连接，让服务状态 / 工具清单即时更新。

        尽力而为且只向好更新：握手成功才把状态刷成「已连接」并回写工具；探测失败（离线 / 令牌
        暂未生效等）不改动既有状态与工具，也绝不清空刚存好的令牌，授权结果不受影响。
        """
        tracked = ("status", "tools", "toolsCount", "lastError", "lastLatencyMs", "lastCheckedAt", "serverInfo")
        before: dict[str, Any] = {}

        def _snapshot() -> None:
            # 取得该 server 的握手执行权之后才取样：授权前发起的在途握手此时已经收尾，
            # 恢复时不会把它的回写覆盖成一个更旧的视图（WHTEST-1152）。
            before.update({key: srv.get(key) for key in tracked})

        try:
            result = self._probe_external_mcp_serialized(
                srv, note_oauth_required=False, on_lead=_snapshot
            )
        except Exception:  # noqa: BLE001 - 授权后刷新失败不阻断授权结果
            result = None
        if not isinstance(result, dict) or not result.get("ok"):
            srv.update(before)

    # ------------------------------------------------------------------
    # 4.1 External MCP OAuth 授权（callback / manual 两条路径，契约见 docs/MCP-OAUTH.md）
    # ------------------------------------------------------------------
    def _ensure_oauth(self, srv: dict[str, Any]) -> dict[str, Any]:
        oauth = _oauth_record(srv)
        if not oauth:
            oauth = default_oauth_state()
            srv["oauth"] = oauth
            return oauth
        # 旧库快照可能缺键或带脏值：补齐为默认结构（只保留 str/None）。
        normalized = default_oauth_state()
        for key in normalized:
            value = oauth.get(key)
            if isinstance(value, str) or value is None:
                normalized[key] = value
        if normalized != oauth:
            srv["oauth"] = normalized
        return srv["oauth"] if isinstance(srv["oauth"], dict) else normalized

    @staticmethod
    def _oauth_state_expired(oauth: dict[str, Any]) -> bool:
        raw = str(oauth.get("stateExpiresAt") or "").strip()
        if not raw:
            return True
        try:
            expires = datetime.fromisoformat(raw)
        except ValueError:
            return True
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        return expires <= datetime.now(UTC)

    @staticmethod
    def _clear_oauth_pending(oauth: dict[str, Any]) -> None:
        oauth["state"] = None
        oauth["stateExpiresAt"] = None
        oauth["codeVerifier"] = None

    def _store_oauth_token(
        self,
        oauth: dict[str, Any],
        token: dict[str, Any],
        *,
        clear_pending: bool = True,
    ) -> None:
        access_token = str(token.get("accessToken") or "").strip()
        if not access_token:
            raise ServiceError(
                "invalid_access_token",
                "访问令牌不能为空。",
                http_status=400,
            )
        oauth["accessToken"] = access_token
        refresh_token = token.get("refreshToken")
        if isinstance(refresh_token, str) and refresh_token.strip():
            oauth["refreshToken"] = refresh_token.strip()
        expires_in = token.get("expiresIn")
        oauth["expiresAt"] = (
            iso_after(int(expires_in))
            if isinstance(expires_in, int) and not isinstance(expires_in, bool)
            else None
        )
        oauth["lastError"] = None
        oauth["updatedAt"] = _now_local_iso()
        if clear_pending:
            self._clear_oauth_pending(oauth)

    def _refresh_oauth_token(
        self,
        srv: dict[str, Any],
        *,
        http_client_factory: Any = None,
    ) -> dict[str, Any] | None:
        """刷新 access token（60 秒窗口内由 mcp_client 触发）；失败回写可读 lastError。"""
        oauth = self._ensure_oauth(srv)
        refresh_token = str(oauth.get("refreshToken") or "").strip()
        client_id = str(oauth.get("clientId") or "").strip()
        if not refresh_token or not client_id:
            message = "OAuth 访问令牌已过期，且缺少 refresh token 或 client_id，请重新授权。"
            srv["lastError"] = message
            raise ServiceError("mcp_oauth_token_expired", message, http_status=401)
        try:
            metadata = discover_from_authorization_server(
                str(oauth.get("authorizationServer") or ""),
                resource_url=str(oauth.get("resource") or ""),
                http_client_factory=http_client_factory,
            )
            token = refresh_access_token(
                metadata,
                refresh_token=refresh_token,
                client_id=client_id,
                client_secret=str(oauth.get("clientSecret") or "") or None,
                http_client_factory=http_client_factory,
            )
        except ServiceError as exc:
            message = f"OAuth 访问令牌刷新失败：{exc.message} 请重新授权。"
            oauth["lastError"] = "token_exchange_failed"
            srv["lastError"] = message
            raise ServiceError("mcp_oauth_refresh_failed", message, http_status=502) from exc
        self._store_oauth_token(oauth, token, clear_pending=False)
        srv["lastError"] = None
        return {**token, "expiresAt": oauth.get("expiresAt")}

    def _note_oauth_required(self, srv: dict[str, Any], exc: Exception) -> str | None:
        """测试连接遇到 401/403 时探测 OAuth 声明；命中则返回可读提示，否则保持原错误口径。"""
        if not isinstance(exc, ServiceError) or exc.code != "mcp_auth_failed":
            return None
        challenge = str((exc.data or {}).get("wwwAuthenticate") or "")
        try:
            metadata = discover_oauth_metadata(
                resource_url=str(srv.get("command") or ""),
                www_authenticate=challenge,
            )
        except ServiceError:
            return None
        if metadata is None:
            return None
        oauth = self._ensure_oauth(srv)
        # 被服务端拒绝的令牌不能再展示为「已授权」；refresh token 保留以便自动续期。
        oauth["accessToken"] = None
        oauth["authorizationServer"] = metadata.authorization_server
        oauth["resource"] = metadata.resource
        oauth["lastError"] = None
        oauth["updatedAt"] = _now_local_iso()
        return "目标 MCP 服务要求 OAuth 授权：请完成「授权」后再测试连接。"

    def _normalize_oauth_state(self, rec: dict[str, Any]) -> bool:
        """旧库快照兼容：缺 oauth 键或键不全时补默认值，返回是否有改动。"""
        raw = rec.get("oauth")
        if not isinstance(raw, dict):
            rec["oauth"] = default_oauth_state()
            return True
        merged = default_oauth_state()
        for key in merged:
            value = raw.get(key)
            if isinstance(value, str) or value is None:
                merged[key] = value
        if merged != raw:
            rec["oauth"] = merged
            return True
        return False

    def sanitize_legacy_mcp_state(self) -> bool:
        """丢弃老版本快照带入的演示外部 MCP 假数据及已下线的 stdio 记录。"""
        changed = False
        for sid in list(self._external_mcp):
            rec = self._external_mcp.get(sid)
            if not isinstance(rec, dict):
                del self._external_mcp[sid]
                changed = True
                continue
            if self._normalize_oauth_state(rec):
                changed = True
            if str(rec.get("source") or "") == "remote":
                continue
            is_stdio = str(rec.get("transport") or "").strip().lower() == "stdio"
            is_demo_seed = (
                sid in _LEGACY_DEMO_MCP_COMMANDS
                and str(rec.get("command") or "") == _LEGACY_DEMO_MCP_COMMANDS[sid]
            )
            if is_stdio or is_demo_seed:
                del self._external_mcp[sid]
                changed = True
        return changed

    def start_external_mcp_oauth(
        self,
        server_id: str,
        *,
        force_manual: bool = False,
        public_base_url: str | None = None,
        initiated_by: str = "",
        http_client_factory: Any = None,
        user_id: str = "",
        can_manage: bool = False,
    ) -> dict[str, Any]:
        """发起授权：发现 → DCR → PKCE/state → 授权地址（不可达/DCR 失败自动降级 manual）。"""
        srv = self._require_external_mcp(
            server_id, user_id=user_id, can_manage=can_manage, writable=True
        )
        oauth = self._ensure_oauth(srv)
        resource = str(srv.get("command") or "")
        www_authenticate = probe_www_authenticate(
            resource_url=resource,
            transport=str(srv.get("transport") or "HTTP"),
            http_client_factory=http_client_factory,
        )
        metadata = discover_oauth_metadata(
            resource_url=resource,
            www_authenticate=www_authenticate,
            http_client_factory=http_client_factory,
        )
        if metadata is None:
            raise ServiceError(
                "mcp_oauth_unsupported",
                "目标 MCP 服务未声明 OAuth 授权元数据；如果它使用静态令牌，请直接在「访问令牌」里填写。",
                http_status=400,
            )

        base_url = None if force_manual else public_base_url
        mode = "callback" if base_url else "manual"
        reason: str | None = None if base_url else "callback_unreachable"
        redirect_uri = callback_redirect_uri(base_url)

        client_id = str(oauth.get("clientId") or "").strip()
        client_secret = str(oauth.get("clientSecret") or "").strip() or None
        reusable = bool(
            client_id
            and str(oauth.get("authorizationServer") or "") == metadata.authorization_server
            and str(oauth.get("redirectUri") or "") == redirect_uri
        )
        if not reusable:
            registered = register_dynamic_client(
                metadata,
                redirect_uris=[redirect_uri],
                client_name=f"WHartTest · {srv.get('name') or server_id}",
                http_client_factory=http_client_factory,
            )
            if registered:
                client_id = str(registered.get("clientId") or "").strip()
                client_secret = registered.get("clientSecret")
            elif client_id:
                # 拿不到新的注册结果时仍复用旧 client_id，但回调地址未必被认可 → 降级 manual。
                mode = "manual"
                reason = reason or "dynamic_registration_failed"
                redirect_uri = str(oauth.get("redirectUri") or "").strip() or MANUAL_REDIRECT_URI
            else:
                raise ServiceError(
                    "mcp_oauth_unsupported",
                    "授权服务器未提供可用的动态客户端注册，也拿不到可复用的 client_id；请直接填写访问令牌。",
                    http_status=400,
                )

        verifier, challenge = generate_pkce_pair()
        state = generate_state()
        expires_at = iso_after(STATE_TTL_SECONDS)
        oauth.update(
            {
                "mode": mode,
                "authorizationServer": metadata.authorization_server,
                "resource": resource,
                "clientId": client_id,
                "clientSecret": client_secret,
                "redirectUri": redirect_uri,
                "state": state,
                "stateExpiresAt": expires_at,
                "codeVerifier": verifier,
                "lastError": reason,
                "initiatedBy": initiated_by.strip()[:64],
                "updatedAt": _now_local_iso(),
            }
        )
        authorize_url = build_authorize_url(
            metadata,
            client_id=client_id,
            redirect_uri=redirect_uri,
            state=state,
            code_challenge=challenge,
        )
        return {
            "mode": mode,
            "authorizeUrl": authorize_url,
            "redirectUri": redirect_uri if mode == "callback" else None,
            "state": state,
            "expiresAt": expires_at,
            "authorizationServer": metadata.authorization_server,
            "resource": resource,
            "reason": reason,
        }

    def _exchange_code_for_token(
        self,
        srv: dict[str, Any],
        oauth: dict[str, Any],
        code: str,
        *,
        redirect_uri: str | None = None,
        http_client_factory: Any = None,
    ) -> dict[str, Any]:
        authorization_server = str(oauth.get("authorizationServer") or "").strip()
        client_id = str(oauth.get("clientId") or "").strip()
        verifier = str(oauth.get("codeVerifier") or "").strip()
        if not authorization_server or not client_id or not verifier:
            raise ServiceError(
                "mcp_oauth_state_expired",
                "授权会话缺少客户端注册或 PKCE 信息，请重新发起授权。",
                http_status=409,
            )
        if self._oauth_state_expired(oauth):
            raise ServiceError(
                "mcp_oauth_state_expired",
                "授权会话已过期（超过 10 分钟），请重新发起授权。",
                http_status=409,
            )
        redirect = (
            str(redirect_uri or "").strip()
            or str(oauth.get("redirectUri") or "").strip()
            or MANUAL_REDIRECT_URI
        )
        try:
            metadata = discover_from_authorization_server(
                authorization_server,
                resource_url=str(oauth.get("resource") or ""),
                http_client_factory=http_client_factory,
            )
            return exchange_authorization_code(
                metadata,
                code=code,
                client_id=client_id,
                client_secret=str(oauth.get("clientSecret") or "") or None,
                redirect_uri=redirect,
                code_verifier=verifier,
                http_client_factory=http_client_factory,
            )
        except ServiceError as exc:
            if exc.code in ("mcp_oauth_invalid_code", "mcp_oauth_state_expired"):
                raise
            raise ServiceError("mcp_oauth_token_failed", exc.message, http_status=502) from exc

    def complete_oauth_callback(
        self,
        *,
        state: str,
        code: str | None = None,
        error: str | None = None,
        http_client_factory: Any = None,
    ) -> dict[str, Any]:
        """处理浏览器回调：校验一次性 state → 换 token → 清空 state/verifier。"""
        text = (state or "").strip()
        if not text:
            raise ServiceError(
                "mcp_oauth_invalid_state",
                "回调缺少 state 参数，无法完成授权。",
                http_status=400,
            )
        srv: dict[str, Any] | None = None
        for candidate in self._external_mcp.values():
            expected = str(_oauth_record(candidate).get("state") or "")
            if expected and secrets.compare_digest(expected, text):
                srv = candidate
                break
        if srv is None:
            raise ServiceError(
                "mcp_oauth_invalid_state",
                "授权状态无效或已失效（state 不匹配），请重新发起授权。",
                http_status=400,
            )
        oauth = self._ensure_oauth(srv)
        if self._oauth_state_expired(oauth):
            self._clear_oauth_pending(oauth)
            raise ServiceError(
                "mcp_oauth_state_expired",
                "授权会话已过期（超过 10 分钟），请重新发起授权。",
                http_status=409,
            )
        if error:
            self._clear_oauth_pending(oauth)
            oauth["lastError"] = "token_exchange_failed"
            srv["lastError"] = f"授权未完成（{error}），请重新发起授权。"
            raise ServiceError(
                "mcp_oauth_token_failed",
                srv["lastError"],
                http_status=400,
            )
        code_value = extract_authorization_code(code or "")
        if not code_value:
            raise ServiceError(
                "mcp_oauth_invalid_code",
                "回调地址里没有 code 参数，请重新发起授权。",
                http_status=400,
            )
        try:
            token = self._exchange_code_for_token(
                srv,
                oauth,
                code_value,
                http_client_factory=http_client_factory,
            )
        except ServiceError as exc:
            if exc.code == "mcp_oauth_token_failed":
                oauth["lastError"] = "token_exchange_failed"
            srv["lastError"] = exc.message
            raise
        self._store_oauth_token(oauth, token)
        srv["lastError"] = None
        self._refresh_mcp_status_after_oauth(srv)
        return {
            "serverId": srv["id"],
            "name": srv["name"],
            "initiatedBy": str(oauth.get("initiatedBy") or ""),
            "oauth": _serialize_oauth(srv),
        }

    def exchange_oauth_code(
        self,
        server_id: str,
        payload: dict[str, Any] | None = None,
        *,
        http_client_factory: Any = None,
        user_id: str = "",
        can_manage: bool = False,
    ) -> dict[str, Any]:
        """降级路径二：粘贴回调 URL（或 code）换 token。"""
        body = payload or {}
        srv = self._require_external_mcp(
            server_id, user_id=user_id, can_manage=can_manage, writable=True
        )
        oauth = self._ensure_oauth(srv)
        code = extract_authorization_code(
            str(body.get("code") or body.get("callbackUrl") or "")
        )
        if not code:
            raise ServiceError(
                "mcp_oauth_invalid_code",
                "请粘贴回调地址里的 code（或完整回调 URL）。",
                http_status=400,
            )
        try:
            token = self._exchange_code_for_token(
                srv,
                oauth,
                code,
                redirect_uri=body.get("redirectUri") if isinstance(body.get("redirectUri"), str) else None,
                http_client_factory=http_client_factory,
            )
        except ServiceError as exc:
            if exc.code == "mcp_oauth_token_failed":
                oauth["lastError"] = "token_exchange_failed"
            srv["lastError"] = exc.message
            raise
        self._store_oauth_token(oauth, token)
        srv["lastError"] = None
        self._refresh_mcp_status_after_oauth(srv)
        return {"ok": True, "oauth": _serialize_oauth(srv)}

    def save_oauth_token(
        self,
        server_id: str,
        payload: dict[str, Any] | None = None,
        *,
        user_id: str = "",
        can_manage: bool = False,
    ) -> dict[str, Any]:
        """降级路径一：直接粘贴访问令牌（只入存储，响应永不回显）。"""
        body = payload or {}
        srv = self._require_external_mcp(
            server_id, user_id=user_id, can_manage=can_manage, writable=True
        )
        access_token = str(body.get("accessToken") or "").strip()
        if not access_token:
            raise ServiceError("invalid_access_token", "访问令牌不能为空。", http_status=400)
        raw_expires = body.get("expiresIn")
        expires_in: int | None = None
        if isinstance(raw_expires, int) and not isinstance(raw_expires, bool):
            expires_in = max(0, raw_expires)
        elif isinstance(raw_expires, str) and raw_expires.strip().isdigit():
            expires_in = int(raw_expires.strip())
        refresh_token = body.get("refreshToken")
        oauth = self._ensure_oauth(srv)
        self._store_oauth_token(
            oauth,
            {
                "accessToken": access_token,
                "refreshToken": refresh_token if isinstance(refresh_token, str) else None,
                "expiresIn": expires_in,
            },
        )
        srv["lastError"] = None
        self._refresh_mcp_status_after_oauth(srv)
        return {"ok": True, "oauth": _serialize_oauth(srv)}

    def oauth_status(self, server_id: str, *, user_id: str = "") -> dict[str, Any]:
        srv = self._require_external_mcp(server_id, user_id=user_id)
        self._ensure_oauth(srv)
        return {"oauth": _serialize_oauth(srv)}

    def disconnect_external_mcp_oauth(
        self, server_id: str, *, user_id: str = "", can_manage: bool = False
    ) -> dict[str, Any]:
        """断开授权：清空令牌 / state / verifier，保留 authorizationServer 便于再次授权。"""
        srv = self._require_external_mcp(
            server_id, user_id=user_id, can_manage=can_manage, writable=True
        )
        oauth = self._ensure_oauth(srv)
        oauth["accessToken"] = None
        oauth["refreshToken"] = None
        oauth["expiresAt"] = None
        oauth["updatedAt"] = _now_local_iso()
        self._clear_oauth_pending(oauth)
        srv["lastError"] = None
        return {"ok": True, "oauth": _serialize_oauth(srv)}

    def list_external_mcp_tools(
        self,
        server_id: str,
        *,
        refresh: bool = False,
        user_id: str = "",
        can_manage: bool = False,
    ) -> dict[str, Any]:
        # refresh 会重测连接并回写工具清单，属于写操作：本人私有可刷，公共需管理权限。
        srv = self._require_external_mcp(
            server_id, user_id=user_id, can_manage=can_manage, writable=refresh
        )
        if refresh:
            self.test_external_mcp(server_id, user_id=user_id, can_manage=can_manage)
        tools = list(srv.get("tools") or []) if isinstance(srv.get("tools"), list) else []
        return {
            "serverId": server_id,
            "name": srv["name"],
            "status": srv["status"],
            "tools": tools,
            "total": len(tools),
        }

    def collect_active_mcp_tools(
        self, user_id: str = ""
    ) -> tuple[list[dict[str, Any]], dict[str, dict[str, str]]]:
        """收集当前用户可见、已启用且已连接的远程外部 MCP 工具，转成 OpenAI tools 规格与分派映射。

        不传 ``user_id`` 时只回公共条目（fail-closed）。
        """
        openai_tools: list[dict[str, Any]] = []
        dispatch_map: dict[str, dict[str, str]] = {}
        for sid, srv in self._external_mcp.items():
            if not isinstance(srv, dict) or not srv.get("enabled"):
                continue
            if not is_item_visible_to(srv, user_id=user_id):
                continue
            if srv.get("status") != "已连接":
                continue
            transport = str(srv.get("transport") or "").strip().upper()
            if transport not in ("HTTP", "SSE"):
                continue
            raw_tools = srv.get("tools")
            if not isinstance(raw_tools, list) or not raw_tools:
                continue
            srv_name = str(srv.get("name") or sid).strip()
            safe_sid = _SAFE_TOOL_ALIAS_RE.sub("_", sid).strip("_") or "mcp"
            for raw_tool in raw_tools:
                if not isinstance(raw_tool, dict):
                    continue
                raw_tool_name = str(raw_tool.get("name") or "").strip()
                if not raw_tool_name:
                    continue
                safe_tool = _SAFE_TOOL_ALIAS_RE.sub("_", raw_tool_name).strip("_") or "tool"
                alias = f"mcp__{safe_sid}__{safe_tool}"
                if len(alias) > 64 or alias in dispatch_map:
                    digest = hashlib.sha1(f"{sid}:{raw_tool_name}".encode()).hexdigest()[:6]
                    alias = f"{alias[:57]}_{digest}"
                raw_schema = raw_tool.get("inputSchema")
                parameters = (
                    dict(raw_schema)
                    if isinstance(raw_schema, dict)
                    else {"type": "object", "properties": {}}
                )
                parameters.setdefault("type", "object")
                parameters.setdefault("properties", {})
                tool_desc = str(raw_tool.get("description") or "").strip()
                full_desc = (
                    f"[MCP:{srv_name}] {tool_desc}".strip()
                    if tool_desc
                    else f"[MCP:{srv_name}] {raw_tool_name}"
                )
                openai_tools.append(
                    {
                        "type": "function",
                        "function": {
                            "name": alias,
                            "description": full_desc,
                            "parameters": parameters,
                        },
                    }
                )
                dispatch_map[alias] = {
                    "serverId": sid,
                    "serverName": srv_name,
                    "toolName": raw_tool_name,
                }
        return openai_tools, dispatch_map

    def list_active_external_mcp_configs(self, user_id: str = "") -> list[dict[str, Any]]:
        """返回当前用户可见、已启用且已连接的远程 HTTP/SSE MCP 服务连接配置，供 AgentScope 原生 MCPClient 使用。

        不传 ``user_id`` 时只回公共条目（fail-closed）。
        """
        configs: list[dict[str, Any]] = []
        for sid, srv in self._external_mcp.items():
            if not isinstance(srv, dict) or not srv.get("enabled"):
                continue
            if not is_item_visible_to(srv, user_id=user_id):
                continue
            if srv.get("status") != "已连接":
                continue
            transport = str(srv.get("transport") or "").strip().upper()
            if transport not in ("HTTP", "SSE"):
                continue
            raw_tools = srv.get("tools")
            if not isinstance(raw_tools, list) or not raw_tools:
                continue
            url = str(srv.get("command") or "").strip()
            if not url:
                continue
            try:
                # 与「测试连接」共用同一套凭证解析：OAuth 令牌优先、静态 authToken 兜底、临期自动续期。
                headers = self._build_remote_mcp_client(srv).base_headers()
            except ServiceError as exc:
                # 凭证已失效且无法续期：本轮对话不挂载该服务，原因写回记录供 MCP 页面展示。
                _mark_external_mcp_load_failure(srv, exc.message)
                continue
            configs.append(
                {
                    "id": sid,
                    "name": str(srv.get("name") or sid).strip(),
                    "transport": transport,
                    "url": url,
                    "headers": headers,
                    "timeout": float(srv.get("timeout") or 30.0),
                    **item_scope_fields(srv),
                }
            )
        return configs

    def record_external_mcp_call(self, server_id: str, *, latency_ms: int) -> None:
        """记录由 AgentScope MCPClient/MCPTool 发起的真实远程调用次数与延迟样本。"""
        srv = self._external_mcp.get(server_id)
        if not isinstance(srv, dict):
            return
        srv["todayCalls"] = int(srv.get("todayCalls", 0) or 0) + 1
        self._record_mcp_latency(max(1, int(latency_ms)))

    def note_external_mcp_load_failure(self, server_id: str, message: str) -> None:
        """对话链路加载 MCP 工具清单失败：状态转为「连接失败」并记录原因，在 MCP 页面可见。"""
        srv = self._external_mcp.get(server_id)
        if isinstance(srv, dict):
            _mark_external_mcp_load_failure(srv, message)

    def ensure_external_mcp_callable(self, server_id: str, *, user_id: str = "") -> None:
        """使用点二次校验：对话装配后记录可能被改成他人私有或被停用，真正外发前再判一次。"""
        srv = self._require_external_mcp(server_id, user_id=user_id)
        if not srv.get("enabled"):
            raise ServiceError("mcp_disabled", f"外部 MCP 服务 {srv['name']} 已停用", http_status=400)

    def invoke_external_mcp_tool(
        self,
        server_id: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        user_id: str = "",
    ) -> dict[str, Any]:
        """调用指定远程外部 MCP 服务的工具并累加当日调用计数与响应延迟（他人私有 → 404）。"""
        srv = self._require_external_mcp(server_id, user_id=user_id)
        if not srv.get("enabled"):
            raise ServiceError("mcp_disabled", f"外部 MCP 服务 {srv['name']} 已停用", http_status=400)
        client = self._build_remote_mcp_client(srv)
        srv["todayCalls"] = int(srv.get("todayCalls", 0) or 0) + 1
        t0 = time.perf_counter()
        try:
            result = client.call_tool(tool_name, arguments or {})
        except Exception as exc:  # noqa: BLE001 - 工具调用失败回传大模型，不中断对话循环
            latency_ms = max(1, int((time.perf_counter() - t0) * 1000))
            self._record_mcp_latency(latency_ms)
            return {
                "ok": False,
                "isError": True,
                "output": f"调用失败：{exc}",
                "latencyMs": latency_ms,
            }
        self._record_mcp_latency(int(result["latencyMs"]))
        return result
