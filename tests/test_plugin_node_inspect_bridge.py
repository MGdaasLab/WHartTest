"""node:exec 结构化命令桥（t-1010 交互式抓取上节点）的宿主侧单测。

覆盖三条固定动词的成功路径（open / extract / close 的 argv 组装、状态文件路径、exec.run
参数与超时预算）与全部 fail-closed 口径：能力位缺失、node.exec RBAC 缺失、节点不可见、
离线节点、非法 op、open 缺 URL、extract/close 会话归属不匹配、extract stdout 不可解析。
NodeGateway 全部用桩：不发起任何真实 WS RPC。
"""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace
from typing import Any

import pytest
from wharttest_contracts import ServiceError
from wharttest_server.runtime.plugin_host_nodes import (
    inspect_session_id,
    plugin_wants_node_exec,
    resolve_node_inspect_command,
)

TENANT = "t-1"
PROJECT = "p-ui"
USER = "u-1"
NODE = {
    "tenantId": TENANT,
    "nodeId": "node-1",
    "name": "CI 测试机",
    "status": "online",
    "osName": "posix",
    "arch": "amd64",
    "scope": "public",
    "ownerUserId": "",
}


def _manifest(*, capability: bool = True, scope: str = "project") -> SimpleNamespace:
    return SimpleNamespace(
        capabilities=["node:exec"] if capability else ["node:read"],
        client=SimpleNamespace(scope=scope),
    )


class _FakeGateway:
    """find/call 桩：call_node 按方法名回放预置响应并记录调用参数。"""

    def __init__(
        self,
        nodes: list[dict[str, Any]],
        *,
        cwd: str = "/home/u/work",
        exec_result: dict[str, Any] | None = None,
        call_error: ServiceError | None = None,
    ) -> None:
        self.nodes = nodes
        self.cwd = cwd
        self.exec_result = exec_result or {"exitCode": 0, "timedOut": False, "stdoutB64": "", "stderrB64": ""}
        self.call_error = call_error
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def find_node_async(self, node_id: str, *, tenant_id: str | None = None) -> dict[str, Any] | None:
        return next(
            (dict(n) for n in self.nodes if n["nodeId"] == node_id and n["tenantId"] == tenant_id),
            None,
        )

    async def call_node(
        self,
        node_id: str,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        tenant_id: str | None = None,
        timeout: float = 120.0,
    ) -> dict[str, Any]:
        assert params is not None
        self.calls.append((node_id, method, params))
        if self.call_error is not None:
            raise self.call_error
        if method == "fs.getcwd":
            return {"cwd": self.cwd}
        return dict(self.exec_result)


class _FakeRuntime:
    def __init__(
        self,
        permissions: set[str],
        gateway: _FakeGateway,
        *,
        manifest: SimpleNamespace | None = None,
    ) -> None:
        self.permissions = permissions
        self.node_gateway = gateway
        self.manifest = manifest or _manifest()

    def allowed(self, permission: str | None) -> bool:
        return permission in self.permissions


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


async def _resolve(rt: Any, payload: dict[str, Any]) -> dict[str, Any] | None:
    return await resolve_node_inspect_command(
        rt,
        manifest=rt.manifest,
        payload=payload,
        tenant_id=TENANT,
        user_id=USER,
        project_id=PROJECT,
    )


# ---------- 能力位与会话 id ----------


def test_capability_gate_and_deterministic_session_id() -> None:
    assert plugin_wants_node_exec(_manifest()) is True
    assert plugin_wants_node_exec(_manifest(capability=False)) is False
    assert plugin_wants_node_exec(_manifest(scope="platform")) is False
    assert plugin_wants_node_exec(None) is False
    a = inspect_session_id(TENANT, PROJECT, "node-1")
    b = inspect_session_id(TENANT, PROJECT, "node-2")
    c = inspect_session_id(TENANT, "p-other", "node-1")
    assert a != b and a != c and a.startswith("uii-")
    assert inspect_session_id(TENANT, PROJECT, "node-1") == a  # 确定性：同键重开同一路径


# ---------- open / extract / close 成功路径 ----------


async def test_open_composes_fixed_argv_and_state_path() -> None:
    gateway = _FakeGateway([NODE])
    rt = _FakeRuntime({"node.exec"}, gateway)
    payload = {"nodeId": "node-1", "nodeInspect": {"op": "open", "url": "https://demo.example.com/login"}}
    result = await _resolve(rt, payload)
    assert result is not None and result["ok"] is True and result["op"] == "open"
    session_id = inspect_session_id(TENANT, PROJECT, "node-1")
    assert result["sessionId"] == session_id
    assert result["statePath"] == f"/home/u/work/.wharttest/ui-inspect/{session_id}.json"
    exec_calls = [c for c in gateway.calls if c[1] == "exec.run"]
    assert len(exec_calls) == 1
    node_id, _method, params = exec_calls[0]
    assert node_id == "node-1"
    assert params["command"] == [
        "whart-ui",
        "inspect",
        "open",
        "--url",
        "https://demo.example.com/login",
        "--state",
        result["statePath"],
    ]
    assert params["cwd"] == "/home/u/work" and params["timeoutMs"] == 90_000


async def test_extract_parses_stdout_json_into_result() -> None:
    elements = [{"id": "e1", "role": "button", "label": "登录"}, {"id": "e2", "role": "input", "label": "用户名", "ph": "请输入"}]
    stdout = json.dumps({"version": 1, "url": "https://demo.example.com/app", "title": "控制台", "elements": elements, "capturedAt": "2026-12-15T00:00:00Z"})
    gateway = _FakeGateway(
        [NODE],
        exec_result={"exitCode": 0, "timedOut": False, "stdoutB64": _b64(stdout), "stderrB64": ""},
    )
    rt = _FakeRuntime({"node.exec"}, gateway)
    session_id = inspect_session_id(TENANT, PROJECT, "node-1")
    payload = {"nodeId": "node-1", "nodeInspect": {"op": "extract", "sessionId": session_id}}
    result = await _resolve(rt, payload)
    assert result is not None and result["ok"] is True and result["op"] == "extract"
    assert result["result"] is not None
    assert result["result"]["title"] == "控制台"
    assert len(result["result"]["elements"]) == 2
    _node_id, _method, params = gateway.calls[-1]
    assert params["command"] == [
        "whart-ui",
        "inspect",
        "extract",
        "--state",
        f"/home/u/work/.wharttest/ui-inspect/{session_id}.json",
    ]
    assert params["timeoutMs"] == 60_000


async def test_close_is_fixed_argv_with_short_budget() -> None:
    gateway = _FakeGateway([NODE])
    rt = _FakeRuntime({"node.exec"}, gateway)
    session_id = inspect_session_id(TENANT, PROJECT, "node-1")
    payload = {"nodeId": "node-1", "nodeInspect": {"op": "close", "sessionId": session_id}}
    result = await _resolve(rt, payload)
    assert result is not None and result["ok"] is True and result["op"] == "close"
    _node_id, _method, params = gateway.calls[-1]
    assert params["command"][0:3] == ["whart-ui", "inspect", "close"]
    assert params["timeoutMs"] == 30_000


# ---------- fail-closed：权限 / 可见性 / 形状 / 会话归属 / 解析 ----------


async def test_missing_capability_is_denied_even_with_permission() -> None:
    rt = _FakeRuntime({"node.exec"}, _FakeGateway([NODE]), manifest=_manifest(capability=False))
    payload = {"nodeId": "node-1", "nodeInspect": {"op": "open", "url": "https://x.example.com"}}
    with pytest.raises(ServiceError) as ei:
        await _resolve(rt, payload)
    assert ei.value.code == "capability_denied" and ei.value.http_status == 403


async def test_missing_node_exec_permission_is_denied() -> None:
    rt = _FakeRuntime(set(), _FakeGateway([NODE]))
    payload = {"nodeId": "node-1", "nodeInspect": {"op": "open", "url": "https://x.example.com"}}
    with pytest.raises(ServiceError) as ei:
        await _resolve(rt, payload)
    assert ei.value.code == "permission_denied" and ei.value.http_status == 403
    assert gateway_calls(rt) == []


def gateway_calls(rt: Any) -> list[Any]:
    return rt.node_gateway.calls


async def test_invisible_node_is_404_without_existence_leak() -> None:
    theirs = {**NODE, "nodeId": "node-theirs", "scope": "private", "ownerUserId": "u-2"}
    rt = _FakeRuntime({"node.exec"}, _FakeGateway([theirs]))
    payload = {"nodeId": "node-theirs", "nodeInspect": {"op": "open", "url": "https://x.example.com"}}
    with pytest.raises(ServiceError) as ei:
        await _resolve(rt, payload)
    assert ei.value.code == "node_not_found" and ei.value.http_status == 404


async def test_offline_node_error_propagates_from_gateway() -> None:
    rt = _FakeRuntime(
        {"node.exec"},
        _FakeGateway([NODE], call_error=ServiceError("node_offline", "目标宿主机节点不在线。", http_status=503)),
    )
    payload = {"nodeId": "node-1", "nodeInspect": {"op": "open", "url": "https://x.example.com"}}
    with pytest.raises(ServiceError) as ei:
        await _resolve(rt, payload)
    assert ei.value.code == "node_offline"


async def test_invalid_op_and_missing_url_fail_closed() -> None:
    rt = _FakeRuntime({"node.exec"}, _FakeGateway([NODE]))
    with pytest.raises(ServiceError) as ei:
        await _resolve(rt, {"nodeId": "node-1", "nodeInspect": {"op": "shell", "command": ["rm", "-rf"]}})
    assert ei.value.code == "invalid_input"
    with pytest.raises(ServiceError) as ei2:
        await _resolve(rt, {"nodeId": "node-1", "nodeInspect": {"op": "open", "url": "file:///etc/passwd"}})
    assert ei2.value.code == "invalid_input"
    with pytest.raises(ServiceError) as ei3:
        await _resolve(rt, {"nodeInspect": {"op": "open", "url": "https://x.example.com"}})
    assert ei3.value.code == "invalid_input"
    assert gateway_calls(rt) == []  # 形状非法时一个 RPC 都不发


async def test_session_ownership_is_enforced_for_extract_and_close() -> None:
    rt = _FakeRuntime({"node.exec"}, _FakeGateway([NODE]))
    forged = "uii-deadbeefdead"
    for op in ("extract", "close"):
        with pytest.raises(ServiceError) as ei:
            await _resolve(rt, {"nodeId": "node-1", "nodeInspect": {"op": op, "sessionId": forged}})
        assert ei.value.code == "invalid_input"
    assert gateway_calls(rt) == []


async def test_unparsable_extract_stdout_is_reported_not_raised() -> None:
    gateway = _FakeGateway(
        [NODE],
        exec_result={"exitCode": 0, "timedOut": False, "stdoutB64": _b64("not-json"), "stderrB64": ""},
    )
    rt = _FakeRuntime({"node.exec"}, gateway)
    session_id = inspect_session_id(TENANT, PROJECT, "node-1")
    result = await _resolve(rt, {"nodeId": "node-1", "nodeInspect": {"op": "extract", "sessionId": session_id}})
    assert result is not None and result["ok"] is False
    assert "无法解析" in result["message"]


async def test_cli_failure_surfaces_stderr_excerpt() -> None:
    gateway = _FakeGateway(
        [NODE],
        exec_result={
            "exitCode": 2,
            "timedOut": False,
            "stdoutB64": "",
            "stderrB64": _b64("Error: 浏览器启动失败: 未找到可用的 Chrome/Chromium"),
        },
    )
    rt = _FakeRuntime({"node.exec"}, gateway)
    result = await _resolve(rt, {"nodeId": "node-1", "nodeInspect": {"op": "open", "url": "https://x.example.com"}})
    assert result is not None and result["ok"] is False and result["exitCode"] == 2
    assert "Chrome" in result["message"]


async def test_no_nodeinspect_key_returns_none_without_rpc() -> None:
    rt = _FakeRuntime({"node.exec"}, _FakeGateway([NODE]))
    assert await _resolve(rt, {"nodeId": "node-1"}) is None
    assert await _resolve(rt, {"nodeId": "node-1", "nodeInspect": "open"}) is None
    assert gateway_calls(rt) == []