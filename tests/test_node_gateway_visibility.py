"""WHTEST-960 回归：节点网关使用点可见性复核（fail-closed）。

resolve_node 的 user_id 可见性判定已在主干修复；本文件覆盖仍缺失的「使用点二次校验」：
对话装配后节点被转成他人私有 / 吊销，本轮节点工具与底层 RPC 必须立刻拒绝（404 node_not_found，
不泄露存在性），而不是继续执行到本轮结束。口径与 MCP 域 ensure_external_mcp_callable 一致：
可见面 = public ∪ 本人 private，不传用户只放行 public，管理权限不放大可见面。
"""

from __future__ import annotations

import base64
import json
from typing import Any

import pytest
from wharttest_ai import node_backend
from wharttest_ai.node_backend import NodeTunnelBackend, build_node_execution_tools
from wharttest_contracts import ServiceError
from wharttest_services.node_gateway import (
    NODE_NOT_FOUND_CODE,
    NodeGatewayService,
    node_not_found_message,
)


class _AutoRpcWebSocket:
    """模拟在线节点：收到 JSON-RPC 请求立即回一个成功结果，并记录所有下发的 envelope。"""

    def __init__(self, gateway: NodeGatewayService, node_id: str) -> None:
        self._gateway = gateway
        self._node_id = node_id
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    async def send_text(self, data: str) -> None:
        env = json.loads(data)
        self.sent.append(env)
        method = env.get("method")
        if method == "exec.run":
            result = {"exitCode": 0, "stdoutB64": base64.b64encode(b"OK").decode(), "stderrB64": ""}
        elif method == "fs.read":
            result = {"contentB64": base64.b64encode(b"file-content").decode()}
        elif method == "fs.getcwd":
            result = {"cwd": "/workspace"}
        elif method == "fs.stat":
            result = {"exists": True, "name": "f", "isDir": False, "sizeBytes": 12}
        elif method == "fs.list":
            result = {"entries": []}
        else:
            result = {"ok": True}
        await self._gateway.handle_ws_message(
            self._node_id, json.dumps({"jsonrpc": "2.0", "id": env["id"], "result": result})
        )

    async def close(self, code: int = 1000, reason: str = "") -> None:
        _ = (code, reason)
        self.closed = True


async def _register_and_attach(
    gw: NodeGatewayService,
    *,
    label: str,
    scope: str = "public",
    owner_user_id: str = "",
    tenant_id: str = "t-1",
) -> tuple[str, _AutoRpcWebSocket]:
    minted = gw.mint_registration_token(
        tenant_id=tenant_id, label=label, scope=scope, owner_user_id=owner_user_id
    )
    reg = await gw.register_node_async(
        registration_token=minted["registrationToken"], name=label, os_name="posix"
    )
    cred = await gw.verify_node_token_async(reg["nodeToken"])
    ws = _AutoRpcWebSocket(gw, reg["nodeId"])
    await gw.attach_node(
        credential=cred,
        websocket=ws,
        hello={"name": label, "osName": "posix", "workdir": "/workspace", "allowedRoots": ["/workspace"]},
    )
    return reg["nodeId"], ws


def _backend(gw: NodeGatewayService, node_id: str, *, user_id: str | None) -> NodeTunnelBackend:
    return NodeTunnelBackend(
        node_gateway=gw,
        node_id=node_id,
        tenant_id="t-1",
        os_name="posix",
        workdir="/workspace",
        shells=["bash"],
        user_id=user_id,
    )


@pytest.mark.asyncio
async def test_ensure_node_callable_visibility_matrix() -> None:
    """使用点复核的可见面 = public ∪ 本人 private；不传用户只放行 public；他人私有（含管理员）404。"""
    gw = NodeGatewayService()
    pub_id, _ = await _register_and_attach(gw, label="pub")
    priv_id, _ = await _register_and_attach(gw, label="priv", scope="private", owner_user_id="u-a")
    offline = gw.mint_registration_token(label="offline")
    offline_reg = await gw.register_node_async(registration_token=offline["registrationToken"], name="offline")
    offline_id = offline_reg["nodeId"]

    # public：任何用户（含匿名 / 空）都放行。
    for uid in ("u-a", "u-b", None, ""):
        gw.ensure_node_callable(pub_id, tenant_id="t-1", user_id=uid)

    # 本人 private：owner 放行。
    gw.ensure_node_callable(priv_id, tenant_id="t-1", user_id="u-a")

    # 他人 / 管理员 / 匿名 / 空：一律 404 node_not_found，与 resolve_node 同文案（不泄露存在性）。
    for uid in ("u-b", "u-admin", None, ""):
        with pytest.raises(ServiceError) as exc:
            gw.ensure_node_callable(priv_id, tenant_id="t-1", user_id=uid)
        assert exc.value.http_status == 404 and exc.value.code == NODE_NOT_FOUND_CODE
        assert exc.value.message == node_not_found_message(priv_id)
        with pytest.raises(ServiceError) as resolve_exc:
            gw.resolve_node(node_id=priv_id, tenant_id="t-1", user_id=uid)
        assert resolve_exc.value.message == exc.value.message

    # 离线 / 不存在 / 租户不符：不在此报错（留给 call_node 的 node_offline 语义）。
    gw.ensure_node_callable(offline_id, tenant_id="t-1", user_id="u-a")
    gw.ensure_node_callable("node-missing", tenant_id="t-1", user_id="u-a")
    gw.ensure_node_callable(priv_id, tenant_id="t-2", user_id="u-a")


@pytest.mark.asyncio
async def test_backend_rpc_rechecks_visibility_mid_turn() -> None:
    """复现原缺陷：装配后节点被转成他人私有，本轮后续 RPC 必须立刻 404，而不是继续执行。"""
    gw = NodeGatewayService()
    node_id, ws = await _register_and_attach(gw, label="shared")
    backend = _backend(gw, node_id, user_id="u-a")

    # 转私有前：读取成功，RPC 真正下发。
    assert await backend.read_file("/workspace/f.txt") == b"file-content"
    sent_before = len(ws.sent)
    assert sent_before >= 1

    # 运行期间管理员把在线节点转成自己的私有（owner=u-admin，对 u-a 不可见）。
    await gw.set_node_scope_async(node_id, "private", user_id="u-admin", can_manage=True, tenant_id="t-1")
    assert gw._live_nodes[node_id].scope == "private"

    # 修复前这里会继续成功（fail-open）；修复后必须 404 且不再下发任何 RPC。
    with pytest.raises(ServiceError) as exc:
        await backend.read_file("/workspace/f.txt")
    assert exc.value.http_status == 404 and exc.value.code == NODE_NOT_FOUND_CODE
    assert len(ws.sent) == sent_before

    # exec_shell 的 404 不得被吞成 exit_code=127（与 offline/timeout 同口径，必须 raise）。
    with pytest.raises(ServiceError) as exec_exc:
        await backend.exec_shell(["bash", "-lc", "echo hi"])
    assert exec_exc.value.code == NODE_NOT_FOUND_CODE
    assert len(ws.sent) == sent_before


@pytest.mark.asyncio
async def test_node_tool_call_rechecks_visibility_mid_turn() -> None:
    """工具层（build_node_execution_tools 装配的 wrapped tool）同样逐次复核，转他人私有后拒绝。"""
    gw = NodeGatewayService()
    node_id, ws = await _register_and_attach(gw, label="shared")
    tools, _, _ = build_node_execution_tools(
        node_gateway=gw,
        node_id=node_id,
        tenant_id="t-1",
        approval_config={},
        user_id="u-a",
    )
    list_dir = next(t for t in tools if t.name == "NodeListDir")

    chunks = [c async for c in list_dir.call(path="/workspace")]
    assert chunks[-1].state.value == "success"
    sent_before = len(ws.sent)

    await gw.set_node_scope_async(node_id, "private", user_id="u-admin", can_manage=True, tenant_id="t-1")
    with pytest.raises(ServiceError) as exc:
        _ = [c async for c in list_dir.call(path="/workspace")]
    assert exc.value.http_status == 404 and exc.value.code == NODE_NOT_FOUND_CODE
    assert len(ws.sent) == sent_before


@pytest.mark.asyncio
async def test_owner_private_and_public_nodes_still_work() -> None:
    """正例：本人 private 与 public 节点复核后照常可用；private→public 后他人也可用。"""
    gw = NodeGatewayService()
    priv_id, _ = await _register_and_attach(gw, label="mine", scope="private", owner_user_id="u-a")
    owner_backend = _backend(gw, priv_id, user_id="u-a")
    assert await owner_backend.read_file("/workspace/f.txt") == b"file-content"

    # 转公共后，其他用户也可用。
    await gw.set_node_scope_async(priv_id, "public", user_id="u-a", can_manage=True, tenant_id="t-1")
    other_backend = _backend(gw, priv_id, user_id="u-b")
    assert await other_backend.read_file("/workspace/f.txt") == b"file-content"


@pytest.mark.asyncio
async def test_backend_fail_closed_without_user_context() -> None:
    """装配路径匿名收敛为 ""：只放行 public，private 一律 404（fail-closed）。"""
    gw = NodeGatewayService()
    pub_id, _ = await _register_and_attach(gw, label="pub")
    priv_id, _ = await _register_and_attach(gw, label="priv", scope="private", owner_user_id="u-a")

    assert await _backend(gw, pub_id, user_id="").read_file("/workspace/f.txt") == b"file-content"
    with pytest.raises(ServiceError) as exc:
        await _backend(gw, priv_id, user_id="").read_file("/workspace/f.txt")
    assert exc.value.http_status == 404 and exc.value.code == NODE_NOT_FOUND_CODE


@pytest.mark.asyncio
async def test_backend_none_user_skips_recheck_for_compat() -> None:
    """兼容旧装配路径（如技能同步 backend 未带用户上下文）：user_id=None 不做使用点复核，不回归。"""
    gw = NodeGatewayService()
    priv_id, _ = await _register_and_attach(gw, label="priv", scope="private", owner_user_id="u-a")
    # 可见性仍由装配期 resolve_node 保证；这里仅验证 None 不触发复核（避免私有节点技能同步被误杀）。
    assert await _backend(gw, priv_id, user_id=None).read_file("/workspace/f.txt") == b"file-content"


def _record_rpc_attempts(
    monkeypatch: pytest.MonkeyPatch, gw: NodeGatewayService
) -> tuple[list[str], list[float]]:
    """记录网关真正收到的 RPC 与后端的退避等待；等待只记录、不真睡，用例保持瞬时完成。"""
    methods: list[str] = []
    delays: list[float] = []
    call_node = gw.call_node

    async def _counting_call_node(
        node_id: str, method: str, *args: Any, **kwargs: Any
    ) -> dict[str, Any]:
        methods.append(method)
        return await call_node(node_id, method, *args, **kwargs)

    async def _record_delay(delay: float) -> None:
        delays.append(delay)

    monkeypatch.setattr(gw, "call_node", _counting_call_node)
    monkeypatch.setattr(node_backend.asyncio, "sleep", _record_delay)
    return methods, delays


@pytest.mark.asyncio
async def test_revoked_node_blocks_mid_turn_with_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    """吊销（停用）后本轮后续 RPC 立刻 node_offline 503；ensure_node_callable 不改变该错误契约。

    WHTEST-1186：吊销删掉了节点记录与凭证，节点不可能重连——这次失败不走 node_offline 的退避
    重试，只下发一次、零等待（否则每次调用都要白等 1+2+4 秒）。
    """
    gw = NodeGatewayService()
    node_id, _ = await _register_and_attach(gw, label="shared")
    backend = _backend(gw, node_id, user_id="u-a")
    assert await backend.read_file("/workspace/f.txt") == b"file-content"

    await gw.revoke_node_async(node_id, tenant_id="t-1")
    gw.ensure_node_callable(node_id, tenant_id="t-1", user_id="u-a")  # 离线不在此报错
    methods, delays = _record_rpc_attempts(monkeypatch, gw)
    with pytest.raises(ServiceError) as exc:
        await backend.read_file("/workspace/f.txt")
    assert exc.value.code == "node_offline" and exc.value.http_status == 503
    assert methods == ["fs.read"]  # 只下发一次，没有重试
    assert delays == []  # 没有退避等待


@pytest.mark.asyncio
async def test_disconnected_node_keeps_the_backoff_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """对照：只是掉线（记录仍在、节点可能重连）的节点照常按生产退避表重试，耗尽后才报 node_offline。"""
    gw = NodeGatewayService()
    node_id, _ = await _register_and_attach(gw, label="flaky")
    backend = _backend(gw, node_id, user_id="u-a")

    await gw.detach_node(node_id)  # 掉线但未吊销：记录仍在
    gw.ensure_node_callable(node_id, tenant_id="t-1", user_id="u-a")
    methods, delays = _record_rpc_attempts(monkeypatch, gw)
    with pytest.raises(ServiceError) as exc:
        await backend.read_file("/workspace/f.txt")
    assert exc.value.code == "node_offline" and exc.value.http_status == 503
    assert methods == ["fs.read"] * (1 + node_backend.NODE_RPC_MAX_RETRIES)
    assert delays == list(node_backend.NODE_RPC_RETRY_DELAYS)
