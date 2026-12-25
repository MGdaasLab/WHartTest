"""Control-plane WebSocket Node Gateway & registry for heterogeneous host execution.

Manages one-time registration tokens, persisted node credentials & capability snapshots
(via `NodeRegistryStore` on `core_execution_nodes`), live WebSocket tunnels
(`wharttest-node` -> Control Plane), and JSON-RPC 2.0 request/response correlation.
Kept on `PlatformRuntime` (never inside `CoreServicesContainer`) so live WebSocket
connections, locks, and asyncio futures never enter L1 pickle snapshots.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import secrets
import time
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from wharttest_contracts import ServiceError

from .item_scope import (
    VALID_ITEM_SCOPES,
    ensure_item_writable,
    is_item_visible_to,
    item_scope_fields,
    normalize_scope,
    resolve_scope_change,
)
from .node_store import NodeRegistryStore

logger = logging.getLogger("wharttest.nodes")

_HEARTBEAT_PERSIST_INTERVAL_SECONDS = 30.0

# Private-use WS close code telling a superseded tunnel that a newer connection for the
# same credential took over. Distinct from 1000 so the old instance stops reconnecting
# instead of kicking the new one back (WHTEST-761 infinite reconnect ping-pong).
_WS_CLOSE_REPLACED = 4409

# 节点不存在与「不可见」回同一个 404（不泄露存在性），路由与网关共用这一处文案。
NODE_NOT_FOUND_CODE = "node_not_found"


def node_not_found_message(node_id: str) -> str:
    return f"节点 {node_id!r} 不存在。"


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _hash_secret(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# 档案缓存只保留公开字段：存储归一行里的 credentialHash 等敏感列绝不进内存缓存。
_PROFILE_PUBLIC_KEYS: tuple[str, ...] = (
    "nodeId",
    "tenantId",
    "projectId",
    "name",
    "osName",
    "goos",
    "distro",
    "arch",
    "shells",
    "workdir",
    "allowedRoots",
    "readOnly",
    "capabilities",
    "envReport",
    "status",
    "createdAt",
    "connectedAt",
    "lastSeenAt",
    "scope",
    "ownerUserId",
)


def _normalize_os_name(raw: Any) -> str:
    val = str(raw or "posix").strip().lower()
    return "nt" if val in ("nt", "windows", "win32") else "posix"


@dataclass
class _RegistrationTokenRecord:
    token_hash: str
    tenant_id: str
    project_id: str
    label: str
    expires_at: float
    used: bool = False
    # 注册节点的可见范围与归属：private 节点仅 owner 本人可见（管理员也不放大可见面）。
    scope: str = "public"
    owner_user_id: str = ""


@dataclass
class _NodeCredentialRecord:
    node_id: str
    tenant_id: str
    project_id: str
    label: str
    credential_hash: str
    created_at: str


@dataclass
class LiveNodeSession:
    """Active WebSocket tunnel to a user-designated execution host."""

    node_id: str
    tenant_id: str
    project_id: str
    name: str
    os_name: str
    distro: str
    arch: str
    shells: list[str]
    workdir: str
    allowed_roots: list[str]
    read_only: bool
    capabilities: list[str]
    websocket: Any
    connected_at: str
    last_seen_at: str
    created_at: str = ""
    status: str = "online"
    scope: str = "public"
    owner_user_id: str = ""
    goos: str = ""
    env_report: dict[str, Any] | None = None
    _pending: dict[str, asyncio.Future[dict[str, Any]]] = field(default_factory=dict)
    _send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _exec_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _last_persisted_seen: float = field(default_factory=time.monotonic)
    _touch_task: asyncio.Task[None] | None = field(default=None, repr=False)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "nodeId": self.node_id,
            "tenantId": self.tenant_id,
            "projectId": self.project_id,
            "name": self.name,
            "osName": self.os_name,
            "goos": self.goos,
            "distro": self.distro,
            "arch": self.arch,
            "shells": list(self.shells),
            "workdir": self.workdir,
            "allowedRoots": list(self.allowed_roots),
            "readOnly": self.read_only,
            "capabilities": list(self.capabilities),
            "envReport": self.env_report,
            "status": self.status,
            "createdAt": self.created_at or self.connected_at,
            "connectedAt": self.connected_at,
            "lastSeenAt": self.last_seen_at,
            **item_scope_fields({"scope": self.scope, "ownerUserId": self.owner_user_id}),
        }


# 节点环境快照的封闭词表：组件名与状态必须是这两个集合的成员，未知成分整条丢弃。
_ENV_COMPONENT_NAMES: frozenset[str] = frozenset({"nodejs", "playwright", "browser"})
_ENV_COMPONENT_STATUSES: frozenset[str] = frozenset({"ok", "missing"})
_ENV_REPORT_MAX_COMPONENTS = 16


def _clip_env_text(value: Any, limit: int) -> str:
    return str(value or "").strip()[:limit]


def normalize_env_report(raw: Any) -> dict[str, Any] | None:
    """节点环境快照的白名单归一：组件名 / 状态收进封闭集合，其余字段裁长，畸形整体拒绝。

    快照是节点自报的展示数据，不是执行输入；这里宁可丢字段也不放过超长或未知成分，
    避免畸形报告污染节点列表接口与前端渲染。
    """
    if not isinstance(raw, dict):
        return None
    components_raw = raw.get("components")
    if not isinstance(components_raw, list):
        return None
    components: list[dict[str, Any]] = []
    for item in components_raw[:_ENV_REPORT_MAX_COMPONENTS]:
        if not isinstance(item, dict):
            continue
        name = _clip_env_text(item.get("name"), 32)
        status = _clip_env_text(item.get("status"), 16)
        if name not in _ENV_COMPONENT_NAMES or status not in _ENV_COMPONENT_STATUSES:
            continue
        components.append(
            {
                "name": name,
                "status": status,
                "version": _clip_env_text(item.get("version"), 64),
                "path": _clip_env_text(item.get("path"), 512),
                "kind": _clip_env_text(item.get("kind"), 32),
            }
        )
    return {
        "components": components,
        "probedAt": _clip_env_text(raw.get("probedAt"), 40),
    }


def _parse_env_probed_at(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _env_report_is_stale(report: dict[str, Any], current: Any) -> bool:
    """旧报告防倒灌：当前快照的 probedAt 更新时忽略较旧上报；同时间/无法解析照常更新。"""
    if not isinstance(current, dict):
        return False
    incoming_at = _parse_env_probed_at(report.get("probedAt"))
    current_at = _parse_env_probed_at(current.get("probedAt"))
    if incoming_at is None or current_at is None:
        return False
    return incoming_at < current_at


class NodeGatewayService:
    """Manages node registration, WebSocket tunnels, and JSON-RPC 2.0 invocation."""

    def __init__(self) -> None:
        self._reg_tokens: dict[str, _RegistrationTokenRecord] = {}
        self._live_nodes: dict[str, LiveNodeSession] = {}
        # 最近一次已知的节点公开档案（含离线行）。存储仍是唯一事实源；这份内存缓存只供
        # resolve_node 的离线回退使用——它在事件循环上同步执行，禁止同步 PG IO。
        # 列表 / 单读 / attach / 注册 / 范围切换都会顺带刷新，吊销立即移除。
        self._node_profiles: dict[str, dict[str, Any]] = {}
        # 每（租户 × 用户）最近一次自动选择的节点：只要它仍在线且可见就保持不变，
        # 保证多轮任务落在同一台宿主机上（WHTEST-1049），不受心跳先后扰动。
        self._auto_picks: dict[tuple[str, str], str] = {}
        self._store: NodeRegistryStore = NodeRegistryStore()
        self._lifecycle_lock: asyncio.Lock = asyncio.Lock()
        self._rpc_auditor: Callable[..., Awaitable[None] | None] | None = None

    def bind_rpc_auditor(self, callback: Callable[..., Awaitable[None] | None] | None) -> None:
        """Bind async/sync audit hook invoked after node JSON-RPC calls."""
        self._rpc_auditor = callback

    def bind_persistence(self, manager: Any) -> None:
        """Bind direct PostgreSQL persistence (or explicit memory-only fallback)."""
        self._store.bind_persistence(manager)

    def _remember_node_profile(self, entry: dict[str, Any]) -> None:
        node_id = str(entry.get("nodeId") or "").strip()
        if not node_id:
            return
        self._node_profiles[node_id] = {
            key: entry[key] for key in _PROFILE_PUBLIC_KEYS if key in entry
        }

    def status(self) -> dict[str, Any]:
        st = self._store.status()
        st["online"] = len(self._live_nodes)
        return st

    def mint_registration_token(
        self,
        *,
        tenant_id: str = "t-1",
        project_id: str = "",
        label: str = "",
        ttl_seconds: int = 900,
        scope: str = "public",
        owner_user_id: str = "",
    ) -> dict[str, Any]:
        """Issue a one-time registration token (returned once to caller).

        scope / owner 随令牌落到注册出的节点行；可见性与权限判定在路由层（resolve_item_scope）。
        """
        raw_token = f"wht_reg_{secrets.token_urlsafe(24)}"
        token_hash = _hash_secret(raw_token)
        bounded_ttl = max(30, min(int(ttl_seconds), 3600))
        expires_epoch = time.time() + bounded_ttl
        eff_scope = normalize_scope(scope)
        self._reg_tokens[token_hash] = _RegistrationTokenRecord(
            token_hash=token_hash,
            tenant_id=tenant_id or "t-1",
            project_id=project_id or "",
            label=label.strip(),
            expires_at=expires_epoch,
            scope=eff_scope,
            owner_user_id=(str(owner_user_id or "").strip() if eff_scope == "private" else ""),
        )
        # Bound registration cache growth.
        if len(self._reg_tokens) > 200:
            now = time.time()
            for key in [k for k, v in self._reg_tokens.items() if v.used or v.expires_at < now]:
                self._reg_tokens.pop(key, None)
        return {
            "registrationToken": raw_token,
            "tenantId": tenant_id or "t-1",
            "projectId": project_id or "",
            "label": label.strip(),
            "expiresAt": datetime.fromtimestamp(expires_epoch, tz=UTC).isoformat(),
            "ttlSeconds": bounded_ttl,
            **item_scope_fields(
                {"scope": eff_scope, "ownerUserId": self._reg_tokens[token_hash].owner_user_id}
            ),
        }

    def _prepare_registration(
        self,
        *,
        registration_token: str,
        name: str = "",
        os_name: str = "posix",
        distro: str = "",
        arch: str = "",
    ) -> tuple[_RegistrationTokenRecord, dict[str, Any], dict[str, Any]]:
        tok_hash = _hash_secret(registration_token.strip())
        rec = self._reg_tokens.get(tok_hash)
        if rec is None or rec.used or time.time() > rec.expires_at:
            raise ServiceError(
                "invalid_node_registration_token",
                "节点注册令牌无效或已过期，请重新生成。",
                http_status=401,
            )
        # Mark used immediately before async persistence to prevent concurrent reuse.
        rec.used = True
        node_id = f"node-{uuid4().hex[:10]}"
        node_token = f"wht_node_{secrets.token_urlsafe(28)}"
        eff_os = _normalize_os_name(os_name)
        eff_name = name.strip() or rec.label or node_id
        now = _now_iso()
        row = {
            "id": node_id,
            "tenant_id": rec.tenant_id,
            "project_id": rec.project_id,
            "name": eff_name,
            "credential_hash": _hash_secret(node_token),
            "os_name": eff_os,
            "distro": distro.strip(),
            "arch": arch.strip(),
            "shells": ["powershell", "cmd"] if eff_os == "nt" else ["bash", "sh"],
            "workdir": "",
            "allowed_roots": [],
            "read_only": False,
            "capabilities": ["shell", "fs"],
            "scope": rec.scope,
            "owner_user_id": rec.owner_user_id,
            "created_at": now,
            "last_seen_at": now,
        }
        response = {
            "nodeId": node_id,
            "nodeToken": node_token,
            "tenantId": rec.tenant_id,
            "projectId": rec.project_id,
            "name": eff_name,
            "osName": eff_os,
            "distro": distro.strip(),
            "arch": arch.strip(),
            "heartbeatSeconds": 5,
            **item_scope_fields(row),
        }
        return rec, row, response

    async def register_node_async(
        self,
        *,
        registration_token: str,
        name: str = "",
        os_name: str = "posix",
        distro: str = "",
        arch: str = "",
    ) -> dict[str, Any]:
        """Async variant offloading PostgreSQL persistence off the event loop."""
        rec, row, response = self._prepare_registration(
            registration_token=registration_token,
            name=name,
            os_name=os_name,
            distro=distro,
            arch=arch,
        )
        try:
            if self._store.needs_io:
                stored = await asyncio.to_thread(self._store.insert_node, row)
            else:
                stored = self._store.insert_node(row)
        except Exception:
            rec.used = False
            raise
        self._remember_node_profile({**stored, "status": "offline", "connectedAt": ""})
        return response

    @staticmethod
    def _row_to_credential(row: dict[str, Any] | None) -> _NodeCredentialRecord:
        if row is None:
            raise ServiceError("node_unauthorized", "节点访问凭证无效或已被吊销。", http_status=401)
        return _NodeCredentialRecord(
            node_id=str(row["nodeId"]),
            tenant_id=str(row["tenantId"]),
            project_id=str(row.get("projectId") or ""),
            label=str(row.get("name") or row["nodeId"]),
            credential_hash=str(row["credentialHash"]),
            created_at=str(row.get("createdAt") or ""),
        )

    async def verify_node_token_async(self, raw_token: str) -> _NodeCredentialRecord:
        tok = (raw_token or "").strip()
        if not tok:
            raise ServiceError("node_unauthorized", "缺少节点访问凭证。", http_status=401)
        tok_hash = _hash_secret(tok)
        row = (
            await asyncio.to_thread(self._store.find_by_credential_hash, tok_hash)
            if self._store.needs_io
            else self._store.find_by_credential_hash(tok_hash)
        )
        return self._row_to_credential(row)

    async def attach_node(
        self,
        *,
        credential: _NodeCredentialRecord,
        websocket: Any,
        hello: dict[str, Any],
    ) -> LiveNodeSession:
        """Bind a live WebSocket tunnel after `node.hello` handshake and persist capabilities.

        A newer connection for the same credential supersedes any live session; the old
        tunnel is closed with `_WS_CLOSE_REPLACED` so it stops reconnecting (WHTEST-761).
        """
        os_name = _normalize_os_name(hello.get("osName") or hello.get("os_name") or "posix")
        # runtime.GOOS（windows/linux/darwin）：环境初始化包按它精确匹配平台；
        # 旧节点不带时回落按 osName 推导（nt→windows、posix→linux）。
        goos = str(hello.get("goos") or "").strip().lower()
        if goos not in ("windows", "linux", "darwin"):
            goos = "windows" if os_name == "nt" else "linux"
        shells_raw = hello.get("shells")
        shells = (
            [str(s).strip() for s in shells_raw if str(s).strip()]
            if isinstance(shells_raw, list) and shells_raw
            else (["powershell", "cmd"] if os_name == "nt" else ["bash", "sh"])
        )
        roots_raw = hello.get("allowedRoots") or hello.get("allowed_roots") or []
        allowed_roots = (
            [str(r).strip() for r in roots_raw if str(r).strip()]
            if isinstance(roots_raw, list)
            else []
        )
        workdir = str(hello.get("workdir") or (allowed_roots[0] if allowed_roots else "")).strip()
        caps_raw = hello.get("capabilities") or ["shell", "fs"]
        capabilities = (
            [str(c).strip() for c in caps_raw if str(c).strip()]
            if isinstance(caps_raw, list)
            else ["shell", "fs"]
        )
        eff_name = str(hello.get("name") or credential.label or credential.node_id).strip()
        distro = str(hello.get("distro") or "").strip()
        arch = str(hello.get("arch") or "").strip()
        read_only = bool(hello.get("readOnly", False))
        now = _now_iso()

        async with self._lifecycle_lock:
            updated = (
                await asyncio.to_thread(
                    self._store.update_node_hello,
                    credential.node_id,
                    name=eff_name,
                    os_name=os_name,
                    goos=goos,
                    distro=distro,
                    arch=arch,
                    shells=shells,
                    workdir=workdir,
                    allowed_roots=allowed_roots,
                    read_only=read_only,
                    capabilities=capabilities,
                    last_seen_at=now,
                )
                if self._store.needs_io
                else self._store.update_node_hello(
                    credential.node_id,
                    name=eff_name,
                    os_name=os_name,
                    goos=goos,
                    distro=distro,
                    arch=arch,
                    shells=shells,
                    workdir=workdir,
                    allowed_roots=allowed_roots,
                    read_only=read_only,
                    capabilities=capabilities,
                    last_seen_at=now,
                )
            )
            if updated is None:
                raise ServiceError(
                    "node_unauthorized", "节点访问凭证无效或已被吊销。", http_status=401
                )

            existing = self._live_nodes.pop(credential.node_id, None)
            session = LiveNodeSession(
                node_id=credential.node_id,
                tenant_id=credential.tenant_id,
                project_id=credential.project_id,
                name=eff_name,
                os_name=os_name,
                goos=goos,
                distro=distro,
                arch=arch,
                shells=shells,
                workdir=workdir,
                allowed_roots=allowed_roots,
                read_only=read_only,
                capabilities=capabilities,
                env_report=updated.get("envReport"),
                websocket=websocket,
                connected_at=now,
                last_seen_at=now,
                created_at=credential.created_at or now,
                # 可见范围以本次落库的行为事实源：令牌校验与 attach 之间若有人切换了范围，
                # 校验时读到的旧值不能带进在线会话副本。
                scope=updated["scope"],
                owner_user_id=str(updated.get("ownerUserId") or ""),
            )
            self._live_nodes[credential.node_id] = session
            self._remember_node_profile(session.to_public_dict())

        if existing is not None:
            await self._fail_pending_and_close(
                existing,
                reason="Replaced by new node connection",
                close_code=_WS_CLOSE_REPLACED,
            )
        return session

    async def detach_node(self, node_id: str, *, websocket: Any | None = None) -> None:
        session = self._live_nodes.get(node_id)
        if session is None:
            return
        if websocket is not None and session.websocket is not websocket:
            return
        self._live_nodes.pop(node_id, None)
        profile = self._node_profiles.get(node_id)
        if profile is not None:
            profile["status"] = "offline"
        await self._fail_pending_and_close(session, reason="Node disconnected", close_ws=False)

    async def _fail_pending_and_close(
        self,
        session: LiveNodeSession,
        *,
        reason: str,
        close_ws: bool = True,
        close_code: int = 1000,
    ) -> None:
        session.status = "offline"
        for req_id, fut in list(session._pending.items()):
            session._pending.pop(req_id, None)
            if not fut.done():
                fut.set_exception(ServiceError("node_disconnected", reason, http_status=503))
        if close_ws and session.websocket is not None:
            try:
                await session.websocket.close(code=close_code)
            except Exception:  # noqa: BLE001
                pass

    def _merge_node_list(
        self,
        stored_rows: list[dict[str, Any]],
        *,
        online_only: bool = False,
    ) -> list[dict[str, Any]]:
        nodes: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for row in stored_rows:
            node_id = str(row["nodeId"])
            seen_ids.add(node_id)
            live = self._live_nodes.get(node_id)
            if live is not None:
                entry = live.to_public_dict()
            else:
                entry = {
                    "nodeId": node_id,
                    "tenantId": row["tenantId"],
                    "projectId": row["projectId"],
                    "name": row["name"],
                    "osName": row["osName"],
                    "distro": row["distro"],
                    "arch": row["arch"],
                    "shells": list(row["shells"]),
                    "workdir": row["workdir"],
                    "allowedRoots": list(row["allowedRoots"]),
                    "readOnly": bool(row["readOnly"]),
                    "capabilities": list(row["capabilities"]),
                    # 离线行同样带 goos 与最后一份环境快照：漏掉会让前端 node.goos.trim()
                    # 直接崩、掉线丢就绪状态（与「离线展示最后快照」口径相悖）。
                    "goos": str(row.get("goos") or ""),
                    "envReport": row.get("envReport"),
                    "status": "offline",
                    "createdAt": row["createdAt"],
                    "connectedAt": "",
                    "lastSeenAt": row["lastSeenAt"],
                    **item_scope_fields(row),
                }
            self._remember_node_profile(entry)
            if online_only and entry["status"] != "online":
                continue
            nodes.append(entry)

        # Include any in-flight live node not yet in stored_rows (defensive guard).
        for node_id, live in self._live_nodes.items():
            if node_id not in seen_ids:
                nodes.append(live.to_public_dict())

        nodes.sort(
            key=lambda item: (
                item["status"] == "online",
                item.get("lastSeenAt") or item.get("createdAt") or "",
            ),
            reverse=True,
        )
        return nodes

    def list_nodes(
        self,
        *,
        tenant_id: str | None = None,
        online_only: bool = False,
    ) -> list[dict[str, Any]]:
        stored = self._store.list_nodes(tenant_id=tenant_id)
        return self._merge_node_list(stored, online_only=online_only)

    async def list_nodes_async(
        self,
        *,
        tenant_id: str | None = None,
        online_only: bool = False,
    ) -> list[dict[str, Any]]:
        stored = (
            await asyncio.to_thread(self._store.list_nodes, tenant_id=tenant_id)
            if self._store.needs_io
            else self._store.list_nodes(tenant_id=tenant_id)
        )
        return self._merge_node_list(stored, online_only=online_only)

    def get_node(self, node_id: str, *, tenant_id: str | None = None) -> LiveNodeSession | None:
        sess = self._live_nodes.get(node_id)
        if sess is None:
            return None
        if tenant_id and sess.tenant_id != tenant_id:
            return None
        return sess

    def list_online_scope_fields(self, *, tenant_id: str | None = None) -> list[dict[str, Any]]:
        """Memory-only snapshot of live sessions (nodeId + scope fields); never touches the store."""
        return [
            {
                "nodeId": node_id,
                **item_scope_fields({"scope": s.scope, "ownerUserId": s.owner_user_id}),
            }
            for node_id, s in self._live_nodes.items()
            if not tenant_id or s.tenant_id == tenant_id
        ]

    async def find_node_async(
        self,
        node_id: str,
        *,
        tenant_id: str | None = None,
    ) -> dict[str, Any] | None:
        """按 id 读单条节点记录（在线会话优先，否则读存储行）；带 scope / ownerUserId，供可见性校验。"""
        clean_id = str(node_id or "").strip()
        if not clean_id:
            return None
        live = self.get_node(clean_id, tenant_id=tenant_id)
        if live is not None:
            entry = live.to_public_dict()
            self._remember_node_profile(entry)
            return entry
        row = (
            await asyncio.to_thread(self._store.get_node, clean_id, tenant_id=tenant_id)
            if self._store.needs_io
            else self._store.get_node(clean_id, tenant_id=tenant_id)
        )
        if row is not None:
            self._remember_node_profile({**row, "status": "offline", "connectedAt": ""})
        return row

    def resolve_node(
        self,
        *,
        node_id: str | None = None,
        tenant_id: str | None = None,
        allowed_node_ids: Collection[str] | None = None,
        user_id: str | None = None,
    ) -> LiveNodeSession:
        """解析对话执行目标：在线回在线会话；已知且可见的离线节点回离线会话（WHTEST-1054）。

        离线不再是发送 / 装配的拒绝理由——正常对话照常，节点 RPC 由 call_node 统一按
        node_offline(503) 收口。未知 / 不可见 / 租户不符一律 404 node_not_found（不泄露存在性）。
        离线回退只读内存档案缓存（事件循环上禁止同步 PG IO）；缓存在列表 / 单读 / attach /
        注册时刷新，对话页与快捷对话的节点选择器挂载即拉列表，发送前缓存必然已预热。
        """
        clean_id = str(node_id or "").strip()
        if not clean_id:
            raise ServiceError(
                "invalid_execution_target",
                "必须显式指定目标执行节点 nodeId。",
                http_status=400,
            )
        if allowed_node_ids is not None and clean_id not in allowed_node_ids:
            raise ServiceError(
                "node_not_allowed_in_project",
                f"当前项目未授权使用执行节点 {clean_id!r}，请在项目编辑中绑定该节点。",
                http_status=403,
            )
        sess = self.get_node(clean_id, tenant_id=tenant_id)
        if sess is not None:
            if not is_item_visible_to(
                {"scope": sess.scope, "ownerUserId": sess.owner_user_id},
                user_id=user_id,
            ):
                raise ServiceError(
                    NODE_NOT_FOUND_CODE,
                    node_not_found_message(clean_id),
                    http_status=404,
                )
            return sess
        profile = self._node_profiles.get(clean_id)
        if (
            profile is None
            or (tenant_id and str(profile.get("tenantId") or "") != tenant_id)
            or not is_item_visible_to(profile, user_id=user_id)
        ):
            raise ServiceError(
                NODE_NOT_FOUND_CODE,
                node_not_found_message(clean_id),
                http_status=404,
            )
        return LiveNodeSession(
            node_id=clean_id,
            tenant_id=str(profile.get("tenantId") or "t-1"),
            project_id=str(profile.get("projectId") or ""),
            name=str(profile.get("name") or clean_id),
            os_name=_normalize_os_name(profile.get("osName")),
            distro=str(profile.get("distro") or ""),
            arch=str(profile.get("arch") or ""),
            shells=[str(s) for s in (profile.get("shells") or [])],
            workdir=str(profile.get("workdir") or ""),
            allowed_roots=[str(r) for r in (profile.get("allowedRoots") or [])],
            read_only=bool(profile.get("readOnly")),
            capabilities=[str(c) for c in (profile.get("capabilities") or [])],
            websocket=None,
            connected_at=str(profile.get("connectedAt") or ""),
            last_seen_at=str(profile.get("lastSeenAt") or ""),
            created_at=str(profile.get("createdAt") or ""),
            status="offline",
            scope=normalize_scope(profile.get("scope")),
            owner_user_id=str(profile.get("ownerUserId") or ""),
        )

    def list_available_nodes(
        self,
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
    ) -> list[LiveNodeSession]:
        """列出当前用户可见的全部在线节点（智能选择用，稳定排序）。

        只读内存在线会话（无 IO，可在事件循环上同步调用）；可见性 fail-closed
        （public ∪ 本人 private，不传 user_id 只放行 public）。按连接时间最早、nodeId 决胜。
        """
        candidates = [
            sess
            for sess in self._live_nodes.values()
            if (not tenant_id or sess.tenant_id == tenant_id)
            and is_item_visible_to(
                {"scope": sess.scope, "ownerUserId": sess.owner_user_id},
                user_id=user_id,
            )
        ]
        candidates.sort(key=lambda s: (s.connected_at or "", s.node_id))
        return candidates

    def pick_available_node(
        self,
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
    ) -> LiveNodeSession | None:
        """未指定节点时自动挑选当前用户可见的在线节点（WHTEST-1049）。

        只读内存在线会话（无 IO，可在事件循环上同步调用）；可见性 fail-closed
        （public ∪ 本人 private，不传 user_id 只放行 public）。选择对该用户保持粘性：
        上次选中的节点仍在线且可见就不换机（多轮任务同一宿主机）；否则按连接时间
        最早的稳定排序挑选。无可用节点回 None，由调用方降级为不装配节点工具。
        """
        candidates = self.list_available_nodes(tenant_id=tenant_id, user_id=user_id)
        if not candidates:
            return None
        key = (str(tenant_id or "t-1"), str(user_id or ""))
        remembered = self._auto_picks.get(key)
        if remembered is not None:
            for sess in candidates:
                if sess.node_id == remembered:
                    return sess
        # 稳定排序：连接时间最早（最稳定）的在线节点优先，nodeId 决胜；不用 last_seen
        # （心跳每 5 秒刷新，会让选择在各节点间抖动，破坏多轮任务的宿主机一致性）。
        picked = candidates[0]
        if len(self._auto_picks) > 1000:
            self._auto_picks.clear()
        self._auto_picks[key] = picked.node_id
        return picked

    def ensure_node_callable(
        self,
        node_id: str,
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
    ) -> None:
        """使用点二次校验（节点域等价于 MCP 的 ensure_external_mcp_callable）。

        对话装配后节点可能被转成他人私有，真正下发 RPC 前再问一次网关（fail-closed）：
        不传 user_id 只放行 public；对当前用户不可见的 private 一律 404 node_not_found
        （与 resolve_node 同一文案，不泄露存在性）。离线 / 不存在的节点不在此报错，
        留给 call_node 的 node_offline（503）语义，避免改变底层隧道的错误契约。
        """
        sess = self.get_node(node_id, tenant_id=tenant_id)
        if sess is None:
            return
        if not is_item_visible_to(
            {"scope": sess.scope, "ownerUserId": sess.owner_user_id},
            user_id=user_id,
        ):
            raise ServiceError(
                NODE_NOT_FOUND_CODE,
                node_not_found_message(node_id),
                http_status=404,
            )

    async def revoke_node_async(
        self, node_id: str, *, tenant_id: str | None = None
    ) -> dict[str, Any]:
        async with self._lifecycle_lock:
            deleted = (
                await asyncio.to_thread(self._store.delete_node, node_id, tenant_id=tenant_id)
                if self._store.needs_io
                else self._store.delete_node(node_id, tenant_id=tenant_id)
            )
            if not deleted:
                raise ServiceError(
                    NODE_NOT_FOUND_CODE, node_not_found_message(node_id), http_status=404
                )
            live = self._live_nodes.pop(node_id, None)
            self._node_profiles.pop(node_id, None)
        if live is not None:
            await self._fail_pending_and_close(live, reason="Node revoked by administrator")
        return {"ok": True, "nodeId": node_id}

    async def set_node_scope_async(
        self,
        node_id: str,
        scope: str,
        *,
        user_id: str = "",
        can_manage: bool = False,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        """行内切换节点可见范围（与吊销同口径）：先过可见性再按归属判权，scope 能否变更由 resolve_scope_change 裁定。

        目标值必须显式且合法（置为 public 是放权操作，不接受空值兜底）。落库与在线会话副本在同一把
        生命周期锁内一起改：列表、聊天作用域等只读内存态的地方立刻反映新范围，不必等节点重连。
        """
        item = await self.find_node_async(node_id, tenant_id=tenant_id)
        ensure_item_writable(
            item,
            user_id=user_id,
            can_manage=can_manage,
            not_found_code=NODE_NOT_FOUND_CODE,
            not_found_message=node_not_found_message(node_id),
        )
        assert item is not None
        target = str(scope or "").strip().lower()
        if target not in VALID_ITEM_SCOPES:
            raise ServiceError(
                "invalid_item_scope", "可见范围仅支持 public / private", http_status=400
            )
        new_scope, owner_user_id = resolve_scope_change(
            item, {"scope": target}, user_id=user_id, can_manage=can_manage
        )
        clean_id = str(item["nodeId"])
        new_owner = owner_user_id or ""
        async with self._lifecycle_lock:
            row = (
                await asyncio.to_thread(
                    self._store.update_node_scope,
                    clean_id,
                    new_scope,
                    new_owner,
                    tenant_id=tenant_id,
                )
                if self._store.needs_io
                else self._store.update_node_scope(
                    clean_id, new_scope, new_owner, tenant_id=tenant_id
                )
            )
            if row is None:
                raise ServiceError(
                    NODE_NOT_FOUND_CODE, node_not_found_message(node_id), http_status=404
                )
            live = self._live_nodes.get(clean_id)
            if live is not None:
                live.scope = new_scope
                live.owner_user_id = new_owner
        if live is not None:
            entry = live.to_public_dict()
            self._remember_node_profile(entry)
            return entry
        entry = {**row, "status": "offline", "connectedAt": ""}
        self._remember_node_profile(entry)
        return entry

    async def probe_node_environment_async(
        self,
        node_id: str,
        *,
        user_id: str = "",
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        """触发节点重新探测环境，把归一后的快照落库并返回（平台节点页「重新检测」入口）。

        可见性与列表同口径（public ∪ 本人 private，不可见 404 不泄露存在性）；探测本身是
        节点自己的只读遥测——env.probe 在节点本地跑固定探测，不接受任何控制面 argv。
        """
        item = await self.find_node_async(node_id, tenant_id=tenant_id)
        if item is None or not is_item_visible_to(item, user_id=user_id):
            raise ServiceError(
                NODE_NOT_FOUND_CODE, node_not_found_message(node_id), http_status=404
            )
        result = await self.call_node(node_id, "env.probe", {}, tenant_id=tenant_id, timeout=30.0)
        report = normalize_env_report(result)
        if report is None:
            raise ServiceError("node_env_report_invalid", "节点环境报告格式无效。", http_status=502)
        row = await self._persist_env_report(node_id, report)
        if row is None:
            raise ServiceError(
                NODE_NOT_FOUND_CODE, node_not_found_message(node_id), http_status=404
            )
        live = self._live_nodes.get(node_id)
        if live is not None:
            live.env_report = report
            self._remember_node_profile(live.to_public_dict())
        return report

    async def _persist_env_report(
        self, node_id: str, report: dict[str, Any]
    ) -> dict[str, Any] | None:
        """快照落库（PG 不可用时上抛 node_store_unavailable，由调用方决定是否吞掉）。"""
        payload = json.dumps(report, ensure_ascii=False)
        now_iso = _now_iso()
        if self._store.needs_io:
            return await asyncio.to_thread(
                self._store.update_node_environment, node_id, payload, last_seen_at=now_iso
            )
        return self._store.update_node_environment(node_id, payload, last_seen_at=now_iso)

    async def _ingest_env_report(self, node_id: str, session: LiveNodeSession, raw: Any) -> None:
        """接收节点握手后的主动上报：归一 → 先进内存（会话 + 离线档案缓存）→ 落库。

        畸形报告静默丢弃（节点会在下次连接或 env.probe 时重报）；落库失败降级为
        「快照只在本轮内存里」并记日志——快照是展示数据，绝不能因为它断开节点隧道。
        """
        report = normalize_env_report(raw)
        if report is None:
            return
        current_report: Any = session.env_report
        if current_report is None:
            profile = self._node_profiles.get(node_id)
            if isinstance(profile, dict):
                current_report = profile.get("envReport")
        if _env_report_is_stale(report, current_report):
            return
        session.env_report = report
        self._remember_node_profile(session.to_public_dict())
        try:
            await self._persist_env_report(node_id, report)
        except Exception as exc:  # 展示数据落库失败不传播：handle_ws_message 的调用方按断连处理
            logger.warning("persist node environment report failed: node=%s err=%s", node_id, exc)

    async def handle_ws_message(self, node_id: str, raw_text: str) -> None:
        session = self._live_nodes.get(node_id)
        if session is None:
            return
        try:
            payload = json.loads(raw_text)
        except json.JSONDecodeError:
            return
        if not isinstance(payload, dict):
            return
        now_iso = _now_iso()
        session.last_seen_at = now_iso

        # JSON-RPC 2.0 response to a Server -> Node request.
        req_id = payload.get("id")
        if req_id is not None and ("result" in payload or "error" in payload):
            fut = session._pending.pop(str(req_id), None)
            if fut is not None and not fut.done():
                err = payload.get("error")
                if isinstance(err, dict):
                    fut.set_exception(
                        ServiceError(
                            str(err.get("code") or "node_rpc_error"),
                            str(err.get("message") or "节点执行失败"),
                            http_status=502,
                        )
                    )
                else:
                    result = payload.get("result")
                    fut.set_result(result if isinstance(result, dict) else {"value": result})
            return

        # Notification / heartbeat from Node -> Server.
        method = str(payload.get("method") or "").strip()
        if method == "node.environment":
            await self._ingest_env_report(node_id, session, payload.get("params"))
            return
        if method == "node.heartbeat":
            if req_id is not None:
                ack = json.dumps(
                    {"jsonrpc": "2.0", "id": req_id, "result": {"ok": True, "serverTime": now_iso}}
                )
                async with session._send_lock:
                    await session.websocket.send_text(ack)
            now_mono = time.monotonic()
            if now_mono - session._last_persisted_seen >= _HEARTBEAT_PERSIST_INTERVAL_SECONDS:
                if self._store.needs_io:
                    # 异步落库避免 node_store 全局锁 / PG 写抖动阻塞 WS 收包循环与心跳 ack。
                    if session._touch_task is None or session._touch_task.done():
                        session._last_persisted_seen = now_mono

                        async def _persist_seen() -> None:
                            try:
                                await asyncio.to_thread(
                                    self._store.touch_last_seen, node_id, now_iso
                                )
                            except Exception as exc:  # noqa: BLE001 - 心跳落库失败不拖垮在线隧道
                                logger.warning(
                                    "persist node heartbeat failed: node=%s err=%s", node_id, exc
                                )

                        session._touch_task = asyncio.create_task(_persist_seen())
                else:
                    session._last_persisted_seen = now_mono
                    self._store.touch_last_seen(node_id, now_iso)

    async def _emit_rpc_audit(
        self,
        *,
        node_id: str,
        tenant_id: str,
        method: str,
        params: dict[str, Any],
        ok: bool,
        status_code: int,
        error_code: str,
        duration_ms: int,
    ) -> None:
        if self._rpc_auditor is None:
            return
        detail: dict[str, Any] = {
            "nodeId": node_id,
            "method": method,
            "durationMs": duration_ms,
        }
        if error_code:
            detail["errorCode"] = error_code
        raw_path = params.get("path")
        if isinstance(raw_path, str) and raw_path.strip():
            detail["path"] = raw_path.strip()[:200]
        raw_cwd = params.get("cwd")
        if isinstance(raw_cwd, str) and raw_cwd.strip():
            detail["cwd"] = raw_cwd.strip()[:200]
        if method == "exec.run" and isinstance(params.get("command"), list):
            parts = [str(x) for x in params["command"][:3] if str(x).strip()]
            if parts:
                detail["commandSummary"] = " ".join(parts)[:120]
        if method == "http.request":
            # 严禁记录 headers / body / bodyBase64 / 查询串 / URL 凭据：只留方法与 scheme://host[:port]/path。
            http_method = str(params.get("method") or "GET").strip().upper()[:16]
            detail["httpMethod"] = http_method or "GET"
            raw_url = str(params.get("url") or "").strip()
            if raw_url:
                try:
                    parsed = urlsplit(raw_url)
                    host_port = parsed.hostname or ""
                    if parsed.port:
                        host_port = f"{host_port}:{parsed.port}"
                    sanitized = f"{parsed.scheme}://{host_port}{parsed.path}"
                    detail["targetUrl"] = sanitized[:200]
                except Exception:  # noqa: BLE001
                    pass
        try:
            res = self._rpc_auditor(
                node_id=node_id,
                tenant_id=tenant_id,
                method=method,
                ok=ok,
                status_code=status_code,
                detail=detail,
            )
            if inspect.isawaitable(res):
                await res
        except Exception:  # noqa: BLE001 - audit failure must never drop completed RPC results
            pass

    async def call_node(
        self,
        node_id: str,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        tenant_id: str | None = None,
        timeout: float = 120.0,
    ) -> dict[str, Any]:
        started = time.monotonic()
        req_params = params or {}
        session = self.get_node(node_id, tenant_id=tenant_id)
        if session is None:
            await self._emit_rpc_audit(
                node_id=node_id,
                tenant_id=tenant_id or "t-1",
                method=method,
                params=req_params,
                ok=False,
                status_code=503,
                error_code="node_offline",
                duration_ms=int((time.monotonic() - started) * 1000),
            )
            raise ServiceError(
                "node_offline",
                f"目标宿主机节点 {node_id!r} 当前不在线。",
                http_status=503,
            )
        req_id = f"rpc-{uuid4().hex[:12]}"
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        session._pending[req_id] = fut
        envelope = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": method,
                "params": req_params,
            },
            ensure_ascii=False,
        )
        ok = False
        status_code = 500
        error_code = ""
        try:
            async with session._send_lock:
                await session.websocket.send_text(envelope)
            res = await asyncio.wait_for(fut, timeout=timeout)
            ok = True
            status_code = 200
            return res
        except TimeoutError as exc:
            session._pending.pop(req_id, None)
            status_code = 504
            error_code = "node_rpc_timeout"
            raise ServiceError(
                "node_rpc_timeout",
                f"宿主机节点调用 {method!r} 超时（>{timeout:.0f}s）。",
                http_status=504,
            ) from exc
        except ServiceError as exc:
            session._pending.pop(req_id, None)
            status_code = exc.http_status
            error_code = exc.code
            raise
        except Exception as exc:
            session._pending.pop(req_id, None)
            status_code = 502
            error_code = type(exc).__name__
            raise
        finally:
            await self._emit_rpc_audit(
                node_id=node_id,
                tenant_id=tenant_id or session.tenant_id,
                method=method,
                params=req_params,
                ok=ok,
                status_code=status_code,
                error_code=error_code,
                duration_ms=int((time.monotonic() - started) * 1000),
            )

    async def close_all(self) -> None:
        for node_id in list(self._live_nodes):
            live = self._live_nodes.pop(node_id, None)
            if live is not None:
                await self._fail_pending_and_close(live, reason="Control plane shutting down")
        self._reg_tokens.clear()
        self._node_profiles.clear()
        self._auto_picks.clear()
        self._store.close()
