"""WHTEST-1054 / WHTEST-1049 回归：离线节点不阻断对话 + 未指定节点自动选择可用在线节点。

1054：选择离线节点发送消息不再 404——resolve_node 对「已知且可见」的离线节点回离线会话，
装配降级为无执行工具 + 离线系统上下文；节点 RPC 仍由 call_node 按 node_offline(503) 收口。
未知 / 不可见 / 租户不符 / 已吊销一律 404 node_not_found（不泄露存在性，安全不降级）。

1049：对话未指定节点时，build_node_execution_tools 在服务端核实过 node.exec / node.manage
（auto_select_allowed，经 ChatToolScopes.node_exec_allowed 传递）的前提下自动挑选当前用户
可见的在线节点（选择对用户保持粘性，多轮任务同一宿主机）；无权限 / 无可用节点 → 空装配，
对话照常（fail-closed）。自动选择节点的审批续跑以审批留痕 serverId 钉住同一宿主机。
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from wharttest_ai.node_backend import build_node_execution_tools, format_node_system_context
from wharttest_ai.project_tool_scope import normalize_chat_tool_scopes
from wharttest_ai.toolkit_bridge import build_agent_toolkit
from wharttest_contracts import ServiceError
from wharttest_services.node_gateway import (
    NODE_NOT_FOUND_CODE,
    NodeGatewayService,
    node_not_found_message,
)


class _DummyWs:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.closed = False

    async def send_text(self, data: str) -> None:
        self.sent.append(data)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        _ = (code, reason)
        self.closed = True


async def _register(
    gw: NodeGatewayService,
    *,
    label: str,
    scope: str = "public",
    owner: str = "",
    tenant_id: str = "t-1",
) -> str:
    minted = gw.mint_registration_token(
        tenant_id=tenant_id, label=label, scope=scope, owner_user_id=owner
    )
    reg = await gw.register_node_async(
        registration_token=minted["registrationToken"], name=label, os_name="posix"
    )
    return str(reg["nodeId"])


async def _attach(gw: NodeGatewayService, node_id: str, *, workdir: str = "/workspace") -> None:
    row = gw._store.get_node(node_id)  # noqa: SLF001 - test helper
    assert row is not None
    from wharttest_services.node_gateway import _NodeCredentialRecord  # noqa: PLC0415

    cred = _NodeCredentialRecord(
        node_id=node_id,
        tenant_id=str(row["tenantId"]),
        project_id=str(row.get("projectId") or ""),
        label=str(row["name"]),
        credential_hash=str(row["credentialHash"]),
        created_at=str(row.get("createdAt") or ""),
    )
    await gw.attach_node(
        credential=cred,
        websocket=_DummyWs(),
        hello={"name": row["name"], "osName": "posix", "workdir": workdir, "allowedRoots": [workdir]},
    )


def _assert_not_found(exc: ServiceError, node_id: str) -> None:
    assert exc.http_status == 404
    assert exc.code == NODE_NOT_FOUND_CODE
    assert exc.message == node_not_found_message(node_id)


# ---------------------------------------------------------------------------
# WHTEST-1054：离线节点解析
# ---------------------------------------------------------------------------


async def test_resolve_offline_registered_node_returns_offline_session() -> None:
    """注册后从未上线的节点：已知且可见 → 离线会话（修复前 404 node_offline 拒绝发送）。"""
    gw = NodeGatewayService()
    node_id = await _register(gw, label="never-online")
    sess = gw.resolve_node(node_id=node_id, tenant_id="t-1", user_id="u-a")
    assert sess.status == "offline"
    assert sess.websocket is None
    assert sess.node_id == node_id
    # RPC 契约不变：离线节点调用仍 503 node_offline。
    with pytest.raises(ServiceError) as exc:
        await gw.call_node(node_id, "fs.getcwd", tenant_id="t-1")
    assert exc.value.code == "node_offline" and exc.value.http_status == 503


async def test_resolve_offline_after_detach_keeps_hello_metadata() -> None:
    gw = NodeGatewayService()
    node_id = await _register(gw, label="was-online")
    await _attach(gw, node_id, workdir="/srv/app")
    await gw.detach_node(node_id)
    sess = gw.resolve_node(node_id=node_id, tenant_id="t-1", user_id="u-a")
    assert sess.status == "offline"
    assert sess.workdir == "/srv/app"
    assert sess.allowed_roots == ["/srv/app"]


async def test_resolve_offline_visibility_fail_closed() -> None:
    """他人私有 / 匿名 / 租户不符 / 未知 id：一律 404 node_not_found，不泄露存在性。"""
    gw = NodeGatewayService()
    priv = await _register(gw, label="priv", scope="private", owner="u-a")
    pub = await _register(gw, label="pub")
    # 本人私有离线可解析。
    assert gw.resolve_node(node_id=priv, tenant_id="t-1", user_id="u-a").status == "offline"
    for uid in ("u-b", "u-admin", None, ""):
        with pytest.raises(ServiceError) as exc:
            gw.resolve_node(node_id=priv, tenant_id="t-1", user_id=uid)
        _assert_not_found(exc.value, priv)
    # 公共离线：任何用户（含匿名）可解析。
    for uid in ("u-b", None, ""):
        assert gw.resolve_node(node_id=pub, tenant_id="t-1", user_id=uid).status == "offline"
    # 租户不符 / 未知 id。
    with pytest.raises(ServiceError) as exc:
        gw.resolve_node(node_id=pub, tenant_id="t-2", user_id="u-a")
    _assert_not_found(exc.value, pub)
    with pytest.raises(ServiceError) as exc:
        gw.resolve_node(node_id="node-ghost", tenant_id="t-1", user_id="u-a")
    _assert_not_found(exc.value, "node-ghost")


async def test_revoked_node_profile_removed_immediately() -> None:
    gw = NodeGatewayService()
    node_id = await _register(gw, label="revoked")
    await _attach(gw, node_id)
    await gw.revoke_node_async(node_id, tenant_id="t-1")
    with pytest.raises(ServiceError) as exc:
        gw.resolve_node(node_id=node_id, tenant_id="t-1", user_id="u-a")
    _assert_not_found(exc.value, node_id)


async def test_scope_change_refreshes_offline_profile() -> None:
    """离线节点转公共后他人立即可解析；转他人私有后原用户立即 404（缓存与存储同步）。"""
    gw = NodeGatewayService()
    node_id = await _register(gw, label="switch", scope="private", owner="u-a")
    with pytest.raises(ServiceError):
        gw.resolve_node(node_id=node_id, tenant_id="t-1", user_id="u-b")
    await gw.set_node_scope_async(node_id, "public", user_id="u-a", can_manage=True, tenant_id="t-1")
    assert gw.resolve_node(node_id=node_id, tenant_id="t-1", user_id="u-b").status == "offline"
    await gw.set_node_scope_async(node_id, "private", user_id="u-admin", can_manage=True, tenant_id="t-1")
    with pytest.raises(ServiceError) as exc:
        gw.resolve_node(node_id=node_id, tenant_id="t-1", user_id="u-a")
    _assert_not_found(exc.value, node_id)


async def test_list_nodes_warms_offline_profiles() -> None:
    """列表（含 online_only 过滤）顺带预热离线档案：对话选择器拉列表后发送必然可解析。"""
    gw = NodeGatewayService()
    node_id = await _register(gw, label="listed")
    gw._node_profiles.clear()  # noqa: SLF001 - 模拟冷缓存
    await gw.list_nodes_async(tenant_id="t-1", online_only=True)
    assert gw.resolve_node(node_id=node_id, tenant_id="t-1", user_id="u-a").status == "offline"


async def test_offline_assembly_yields_context_without_tools() -> None:
    """离线节点装配：无执行工具（避免必然失败的命令走审批），系统上下文明确告知离线。"""
    gw = NodeGatewayService()
    node_id = await _register(gw, label="offline-target")
    tools, meta, info = build_node_execution_tools(
        node_gateway=gw,
        node_id=node_id,
        tenant_id="t-1",
        approval_config={},
        user_id="u-a",
    )
    assert tools == [] and meta == {}
    assert info["nodeId"] == node_id and info["status"] == "offline"
    ctx = format_node_system_context(info)
    assert "离线" in ctx and node_id in ctx
    assert "Bash" not in ctx


# ---------------------------------------------------------------------------
# WHTEST-1049：未指定节点自动选择
# ---------------------------------------------------------------------------


async def test_pick_available_node_visibility_and_stability() -> None:
    gw = NodeGatewayService()
    pub = await _register(gw, label="pub")
    priv = await _register(gw, label="priv", scope="private", owner="u-a")
    await _attach(gw, pub)
    await _attach(gw, priv)
    # 稳定排序：连接时间最早优先。把 pub 的连接时间拨新 → 选 priv（u-a 可见）。
    gw._live_nodes[pub].connected_at = "2030-01-01T00:00:00+00:00"  # noqa: SLF001
    picked = gw.pick_available_node(tenant_id="t-1", user_id="u-a")
    assert picked is not None and picked.node_id == priv
    # 粘性：即使 pub 变成连接最早，只要 priv 仍在线可见就不换机（多轮任务同一宿主机）。
    gw._live_nodes[pub].connected_at = "2020-01-01T00:00:00+00:00"  # noqa: SLF001
    picked = gw.pick_available_node(tenant_id="t-1", user_id="u-a")
    assert picked is not None and picked.node_id == priv
    # 心跳刷新 last_seen 不扰动选择。
    await gw.handle_ws_message(pub, json.dumps({"method": "node.heartbeat"}))
    picked = gw.pick_available_node(tenant_id="t-1", user_id="u-a")
    assert picked is not None and picked.node_id == priv
    # 他人 / 匿名只放行 public（fail-closed）。
    for uid in ("u-b", None, ""):
        picked = gw.pick_available_node(tenant_id="t-1", user_id=uid)
        assert picked is not None and picked.node_id == pub
    # 记住的节点掉线 → 换到仍在线的可见节点。
    await gw.detach_node(priv)
    picked = gw.pick_available_node(tenant_id="t-1", user_id="u-a")
    assert picked is not None and picked.node_id == pub
    # 租户不符 / 全部离线 → None。
    assert gw.pick_available_node(tenant_id="t-2", user_id="u-a") is None
    await gw.detach_node(pub)
    assert gw.pick_available_node(tenant_id="t-1", user_id="u-a") is None


async def test_autoselect_builds_tools_and_marks_context() -> None:
    gw = NodeGatewayService()
    node_id = await _register(gw, label="auto-host")
    await _attach(gw, node_id, workdir="/srv/auto")
    tools, meta, info = build_node_execution_tools(
        node_gateway=gw,
        node_id=None,
        tenant_id="t-1",
        approval_config={},
        user_id="u-a",
        auto_select_allowed=True,
    )
    assert info["nodeId"] == node_id and info.get("autoSelected") is True
    assert {"Read", "NodeListDir", "Write", "Edit", "Bash"} <= set(meta)
    assert len(tools) == len(meta)
    ctx = format_node_system_context(info)
    assert "自动选择" in ctx
    # 只读装配（read_only_only）仍只给读工具。
    _, ro_meta, _ = build_node_execution_tools(
        node_gateway=gw,
        node_id=None,
        tenant_id="t-1",
        approval_config={},
        user_id="u-a",
        auto_select_allowed=True,
        read_only_only=True,
    )
    assert set(ro_meta) == {"Read", "NodeListDir"}


async def test_autoselect_fail_closed_without_permission_or_nodes() -> None:
    gw = NodeGatewayService()
    node_id = await _register(gw, label="auto-host")
    await _attach(gw, node_id)
    # 服务端未核实 node.exec / node.manage → 不自动装配。
    tools, meta, info = build_node_execution_tools(
        node_gateway=gw,
        node_id=None,
        tenant_id="t-1",
        approval_config={},
        user_id="u-a",
        auto_select_allowed=False,
    )
    assert tools == [] and meta == {} and info == {}
    # 有权限但无可用在线节点 → 空装配，对话照常。
    await gw.detach_node(node_id)
    tools, meta, info = build_node_execution_tools(
        node_gateway=gw,
        node_id=None,
        tenant_id="t-1",
        approval_config={},
        user_id="u-a",
        auto_select_allowed=True,
    )
    assert tools == [] and meta == {} and info == {}
    # 他人私有节点不会被自动选中。
    priv = await _register(gw, label="other-priv", scope="private", owner="u-b")
    await _attach(gw, priv)
    _, meta, info = build_node_execution_tools(
        node_gateway=gw,
        node_id=None,
        tenant_id="t-1",
        approval_config={},
        user_id="u-a",
        auto_select_allowed=True,
    )
    assert meta == {} and info == {}


async def test_autoselect_compat_with_stub_gateway_without_picker() -> None:
    class _Stub:
        def resolve_node(self, **_kwargs: Any) -> Any:
            raise AssertionError("auto-select must not call resolve_node with empty id")

    tools, meta, info = build_node_execution_tools(
        node_gateway=_Stub(),
        node_id=None,
        tenant_id="t-1",
        approval_config={},
        auto_select_allowed=True,
    )
    assert tools == [] and meta == {} and info == {}


async def _attach_with_os(
    gw: NodeGatewayService,
    node_id: str,
    *,
    os_name: str,
    workdir: str,
    shells: list[str] | None = None,
) -> _DummyWs:
    row = gw._store.get_node(node_id)  # noqa: SLF001 - test helper
    assert row is not None
    from wharttest_services.node_gateway import _NodeCredentialRecord  # noqa: PLC0415

    ws = _DummyWs()
    cred = _NodeCredentialRecord(
        node_id=node_id,
        tenant_id=str(row["tenantId"]),
        project_id=str(row.get("projectId") or ""),
        label=str(row["name"]),
        credential_hash=str(row["credentialHash"]),
        created_at=str(row.get("createdAt") or ""),
    )
    await gw.attach_node(
        credential=cred,
        websocket=ws,
        hello={
            "name": row["name"],
            "osName": os_name,
            "workdir": workdir,
            "allowedRoots": [workdir],
            "shells": shells or ([] if os_name == "posix" else ["powershell"]),
        },
    )
    return ws


async def test_smart_select_lists_visible_nodes_and_dispatches_per_node() -> None:
    """智能选择多节点：仅列出有权限的在线节点，支持按 nodeId 路由，越权节点 404 拒绝。"""
    gw = NodeGatewayService()
    linux_id = await _register(gw, label="linux-ci")
    win_id = await _register(gw, label="win-local", scope="private", owner="u-a")
    secret_id = await _register(gw, label="other-priv", scope="private", owner="u-b")
    linux_ws = await _attach_with_os(gw, linux_id, os_name="posix", workdir="/workspace")
    win_ws = await _attach_with_os(gw, win_id, os_name="nt", workdir=r"C:\work")
    await _attach_with_os(gw, secret_id, os_name="posix", workdir="/secret")

    tools, meta, info = build_node_execution_tools(
        node_gateway=gw,
        node_id=None,
        tenant_id="t-1",
        approval_config={},
        user_id="u-a",
        auto_select_allowed=True,
    )
    avail_ids = {n["nodeId"] for n in info.get("availableNodes", [])}
    assert avail_ids == {linux_id, win_id}
    assert secret_id not in avail_ids
    assert {"Read", "NodeListDir", "Write", "Edit", "Bash", "PowerShell"} <= set(meta)

    ctx = format_node_system_context(info)
    assert "智能选择" in ctx and linux_id in ctx and win_id in ctx
    assert secret_id not in ctx

    list_tool = next(t for t in tools if t.name == "NodeListDir")
    node_id_prop = list_tool.input_schema["properties"]["nodeId"]
    assert set(node_id_prop["enum"]) == {linux_id, win_id}

    # 显式传入 win_id → 请求必须落到 win_ws，而非 linux_ws。
    async def _fake_call(node_id: str, method: str, params: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
        target_ws = win_ws if node_id == win_id else linux_ws
        target_ws.sent.append(json.dumps({"method": method, "params": params or {}}))
        return {"entries": []}

    gw.call_node = _fake_call  # type: ignore[method-assign]
    async for _ in list_tool.call(path=r"C:\work", nodeId=win_id):
        pass
    assert len(win_ws.sent) == 1 and len(linux_ws.sent) == 0

    # 传入他人私有节点 → fail-closed 404，不得回落到默认节点。
    with pytest.raises(ServiceError) as exc:
        async for _ in list_tool.call(path="/secret", nodeId=secret_id):
            pass
    assert exc.value.http_status == 404
    assert len(win_ws.sent) == 1 and len(linux_ws.sent) == 0


async def test_explicit_node_selection_locks_single_node() -> None:
    """用户显式指定节点时：不暴露其他节点，不挂 nodeId 参数，拒绝切换到其他节点。"""
    gw = NodeGatewayService()
    linux_id = await _register(gw, label="linux-ci")
    win_id = await _register(gw, label="win-local")
    await _attach_with_os(gw, linux_id, os_name="posix", workdir="/workspace")
    await _attach_with_os(gw, win_id, os_name="nt", workdir=r"C:\work")

    tools, meta, info = build_node_execution_tools(
        node_gateway=gw,
        node_id=linux_id,
        tenant_id="t-1",
        approval_config={},
        user_id="u-a",
        auto_select_allowed=True,
    )
    assert info["nodeId"] == linux_id
    assert "availableNodes" not in info
    assert "PowerShell" not in meta and "Bash" in meta

    list_tool = next(t for t in tools if t.name == "NodeListDir")
    assert "nodeId" not in (list_tool.input_schema.get("properties") or {})

    # 即使强行传入其他 nodeId，也必须 400 拒绝。
    with pytest.raises(ServiceError) as exc:
        async for _ in list_tool.call(path="/workspace", nodeId=win_id):
            pass
    assert exc.value.code == "invalid_execution_target" and exc.value.http_status == 400

    # 传入与锁定节点一致的 nodeId（审批续跑兼容场景）则正常放行。
    called: list[str] = []

    async def _fake_call(node_id: str, _method: str, _params: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
        called.append(node_id)
        return {"entries": []}

    gw.call_node = _fake_call  # type: ignore[method-assign]
    async for _ in list_tool.call(path="/workspace", nodeId=linux_id):
        pass
    assert called == [linux_id]


async def test_pending_approval_reports_requested_node_id() -> None:
    """智能选择模式下，审批留痕的 serverId 必须是工具调用参数指定的 nodeId。"""
    from types import SimpleNamespace  # noqa: PLC0415

    from wharttest_ai.runtime import AgentScopeSession  # noqa: PLC0415
    from wharttest_ai.toolkit_bridge import ToolMeta  # noqa: PLC0415

    session = object.__new__(AgentScopeSession)
    session._tool_meta = {  # noqa: SLF001
        "Bash": ToolMeta(
            name="Bash",
            display_name="终端执行 (Bash) · 智能选择",
            source="platform",
            mode="写",
            server_id="node-default",
            raw_tool_name="Bash",
            rule_keys=("node:Bash", "node:node-default:Bash"),
        )
    }
    session._pending_approvals = {  # noqa: SLF001
        "req-1": SimpleNamespace(
            tool_call=SimpleNamespace(name="Bash"),
            arguments={"command": "ls", "nodeId": "node-chosen"},
        )
    }
    session.tool_bus = None  # noqa: SLF001
    session._canonical_tool_name = lambda name: name  # noqa: SLF001
    info = session.get_pending_approval_tool_info("req-1")
    assert info is not None
    assert info["serverId"] == "node-chosen"


# ---------------------------------------------------------------------------
# 装配链：ChatToolScopes.node_exec_allowed → build_agent_toolkit
# ---------------------------------------------------------------------------


async def test_toolkit_autoselect_without_execution_target() -> None:
    gw = NodeGatewayService()
    node_id = await _register(gw, label="auto-host")
    await _attach(gw, node_id)
    scopes = normalize_chat_tool_scopes({"projects": [], "userId": "u-a", "nodeExecAllowed": True})
    assert scopes is not None and scopes.node_exec_allowed is True
    built = build_agent_toolkit(
        node_gateway=gw,
        execution_target=None,
        project_tool_scopes=scopes,
        current_user_resolver=lambda: "u-a",
        tenant_id="t-1",
        disable_skills=True,
    )
    assert built.node_info is not None and built.node_info["nodeId"] == node_id
    assert built.node_info.get("autoSelected") is True
    assert "Bash" in built.tool_meta
    # mode=none 与未传 target 同口径。
    built_none = build_agent_toolkit(
        node_gateway=gw,
        execution_target={"mode": "none"},
        project_tool_scopes=scopes,
        current_user_resolver=lambda: "u-a",
        tenant_id="t-1",
        disable_skills=True,
    )
    assert built_none.node_info is not None and built_none.node_info["nodeId"] == node_id


async def test_toolkit_autoselect_gated_by_server_flag() -> None:
    gw = NodeGatewayService()
    node_id = await _register(gw, label="auto-host")
    await _attach(gw, node_id)
    for raw in ({"projects": [], "userId": "u-a"}, {"projects": [], "userId": "u-a", "nodeExecAllowed": False}):
        scopes = normalize_chat_tool_scopes(raw)
        assert scopes is not None and scopes.node_exec_allowed is False
        built = build_agent_toolkit(
            node_gateway=gw,
            execution_target=None,
            project_tool_scopes=scopes,
            current_user_resolver=lambda: "u-a",
            tenant_id="t-1",
            disable_skills=True,
        )
        assert not built.node_info
        assert "Bash" not in built.tool_meta
    # 无 scopes（旧装配路径）同样 fail-closed。
    built = build_agent_toolkit(
        node_gateway=gw,
        execution_target=None,
        current_user_resolver=lambda: "u-a",
        tenant_id="t-1",
        disable_skills=True,
    )
    assert not built.node_info and "Bash" not in built.tool_meta


async def test_toolkit_offline_explicit_target_degrades_to_context() -> None:
    gw = NodeGatewayService()
    node_id = await _register(gw, label="offline-target")
    built = build_agent_toolkit(
        node_gateway=gw,
        execution_target={"mode": "node", "nodeId": node_id},
        current_user_resolver=lambda: "u-a",
        tenant_id="t-1",
        disable_skills=True,
    )
    assert built.node_info is not None and built.node_info["status"] == "offline"
    assert "Bash" not in built.tool_meta and "Read" not in built.tool_meta


async def test_toolkit_explicit_empty_node_id_still_rejected() -> None:
    """mode='node' 缺 nodeId 的非法契约仍在装配层 400（自动选择只属于「未指定」路径）。"""
    gw = NodeGatewayService()
    with pytest.raises(ServiceError) as exc:
        build_agent_toolkit(
            node_gateway=gw,
            execution_target={"mode": "node"},
            tenant_id="t-1",
            disable_skills=True,
        )
    assert exc.value.code == "invalid_execution_target" and exc.value.http_status == 400


# ---------------------------------------------------------------------------
# 路由层：nodeExecAllowed 由服务端按本轮请求核实
# ---------------------------------------------------------------------------


async def test_chat_scopes_carry_server_verified_node_exec_flag() -> None:
    from test_node_scope import (  # noqa: PLC0415
        ADMIN_EMAIL,
        ADMIN_PWD,
        USER_PWD,
        _as_user,
        _client,
        _create_role_and_user,
        _login,
    )
    from wharttest_server import create_app  # noqa: PLC0415
    from wharttest_server.chat_scope import build_chat_project_tool_scopes  # noqa: PLC0415

    app = create_app(database_url=":memory:", require_auth=True)
    await app.state.runtime.start()
    try:
        async with _client(app) as admin, _client(app) as exec_a:
            await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
            await _create_role_and_user(
                admin,
                role_code="auto_exec",
                permissions=["project.view", "node.exec"],
                email="auto-exec@example.com",
            )
            await _create_role_and_user(
                admin,
                role_code="auto_view",
                permissions=["project.view"],
                email="auto-view@example.com",
            )
            await _login(exec_a, "auto-exec@example.com", USER_PWD)
            rt = app.state.runtime
            with _as_user(rt, "auto-exec@example.com"):
                scopes = build_chat_project_tool_scopes(rt)
                assert scopes["nodeExecAllowed"] is True
            with _as_user(rt, "auto-view@example.com"):
                scopes = build_chat_project_tool_scopes(rt)
                assert scopes["nodeExecAllowed"] is False
            with _as_user(rt, ADMIN_EMAIL):
                scopes = build_chat_project_tool_scopes(rt)
                assert scopes["nodeExecAllowed"] is True
    finally:
        await app.state.runtime.stop()


# ---------------------------------------------------------------------------
# 路由层：自动选择节点的审批续跑必须钉住同一宿主机（审批完整性）
# ---------------------------------------------------------------------------


async def test_auto_node_approval_pins_host_and_fails_closed_offline() -> None:
    """未指定节点 → 自动选择在线节点 → Bash 待审批；放行后命令必须落在被批准的那台节点。

    节点在审批等待期间掉线 → 续跑 fail-closed 503 node_offline，绝不换机执行。
    """
    import httpx  # noqa: PLC0415
    from httpx import ASGITransport, AsyncClient  # noqa: PLC0415
    from test_node_gateway_visibility import _register_and_attach  # noqa: PLC0415
    from wharttest_server import create_app  # noqa: PLC0415

    async def _llm_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        msgs = body.get("messages") or []
        last_role = msgs[-1].get("role") if msgs else ""
        if last_role != "tool":
            chunks = [
                {"delta": {"tool_calls": [{"index": 0, "id": "tc_bash", "type": "function",
                    "function": {"name": "Bash", "arguments": json.dumps({"command": "echo hi", "description": "echo"})}}]},
                 "finish_reason": None},
                {"delta": {}, "finish_reason": "tool_calls"},
            ]
        else:
            chunks = [{"delta": {"content": "已执行完成"}, "finish_reason": "stop"}]
        sse = "".join(
            "data: " + json.dumps({"id": f"c{i}", "object": "chat.completion.chunk", "created": 1,
                                    "model": body["model"], "choices": [{"index": 0, **c}]}) + "\n\n"
            for i, c in enumerate(chunks)
        ) + "data: [DONE]\n\n"
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse.encode())

    app = create_app(database_url=":memory:")
    await app.state.runtime.start()
    mock_llm = httpx.AsyncClient(transport=httpx.MockTransport(_llm_handler))
    app.state.runtime.agent_runner._http_client_factory = lambda: mock_llm  # noqa: SLF001
    try:
        gw = app.state.runtime.node_gateway
        node_id, ws = await _register_and_attach(gw, label="auto-approval-host")
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.post(
                "/api/v1/ai/models",
                json={"id": "m-auto", "name": "AutoModel", "provider": "OpenAI", "modelId": "gpt-auto",
                      "baseUrl": "https://api.example.com/v1", "apiKey": "sk-test", "isDefault": True},
            )).status_code == 200
            # 会话不带 executionTarget → 自动选择。
            sess1 = (await client.post("/api/v1/chat/sessions", json={"title": "auto node approval"})).json()["id"]
            r1 = await client.post(f"/api/v1/chat/sessions/{sess1}/messages/stream", json={"content": "执行 echo"})
            evts1 = [json.loads(line[6:]) for line in r1.text.splitlines() if line.startswith("data: ")]
            apr1 = next(e for e in evts1 if e.get("type") == "approval_requested")
            assert apr1["toolCall"]["tool"] == "Bash"
            req1 = apr1["toolCall"]["approvalId"]
            # 放行：命令必须真正下发到被批准的节点。
            ok = await client.post(f"/api/v1/chat/sessions/{sess1}/approvals/{req1}", json={"decision": "allow"})
            assert ok.status_code == 200, ok.text
            exec_calls = [e for e in ws.sent if e.get("method") == "exec.run"]
            assert len(exec_calls) == 1
            ag1 = app.state.runtime.agent_runner.find_session_by_approval(req1)
            assert ag1 is not None
            assert ag1.input.metadata.get("executionTarget") == {"mode": "node", "nodeId": node_id}

            # 第二个会话再停一个审批，随后节点掉线 → 续跑必须 503，不得换机 / 不得下发。
            sess2 = (await client.post("/api/v1/chat/sessions", json={"title": "offline before decide"})).json()["id"]
            r2 = await client.post(f"/api/v1/chat/sessions/{sess2}/messages/stream", json={"content": "再执行 echo"})
            evts2 = [json.loads(line[6:]) for line in r2.text.splitlines() if line.startswith("data: ")]
            req2 = next(e for e in evts2 if e.get("type") == "approval_requested")["toolCall"]["approvalId"]
            await gw.detach_node(node_id)
            denied = await client.post(f"/api/v1/chat/sessions/{sess2}/approvals/{req2}", json={"decision": "allow"})
            assert denied.status_code == 503, denied.text
            assert denied.json()["code"] == "node_offline"
            assert len([e for e in ws.sent if e.get("method") == "exec.run"]) == 1
    finally:
        await app.state.runtime.stop()

