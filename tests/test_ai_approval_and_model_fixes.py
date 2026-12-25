from __future__ import annotations

import json
import pickle
import time
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_ai.models import build_chat_model
from wharttest_ai.node_backend import build_node_execution_tools
from wharttest_contracts import ProjectPolicy
from wharttest_server import create_app
from wharttest_server.asgi_client import AsgiTestClient
from wharttest_services import ai_gateway as ai_gateway_module
from wharttest_services.mcp_client import RemoteMcpClient


class _StubNodeInfo:
    def __init__(self, node_id: str = "node-linux-1", name: str = "LinuxNode") -> None:
        self.node_id = node_id
        self.name = name
        self.os_name = "posix"
        self.workdir = "/workspace"
        self.read_only = False
        self.distro = "ubuntu"
        self.arch = "amd64"
        self.allowed_roots = ["/workspace"]
        self.shells = ["bash"]

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "nodeId": self.node_id,
            "name": self.name,
            "osName": self.os_name,
            "workdir": self.workdir,
            "allowedRoots": self.allowed_roots,
            "shells": self.shells,
            "distro": self.distro,
            "arch": self.arch,
        }


class _StubNodeGateway:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def resolve_node(
        self,
        *,
        node_id: str | None,
        tenant_id: str = "t-1",
        allowed_node_ids: Any = None,
    ) -> _StubNodeInfo:
        _ = tenant_id
        nid = str(node_id or "node-linux-1")
        if allowed_node_ids is not None and nid not in set(allowed_node_ids):
            from wharttest_contracts import ServiceError

            raise ServiceError("node_not_allowed_in_project", "节点未授权", http_status=403)
        return _StubNodeInfo(node_id=nid)

    async def call_node(
        self,
        node_id: str,
        method: str,
        params: dict[str, Any],
        *,
        tenant_id: str = "t-1",
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        _ = (tenant_id, timeout)
        self.calls.append((node_id, method, dict(params)))
        return {"exitCode": 0, "stdoutB64": "", "stderrB64": ""}


@pytest.mark.asyncio
async def test_whtest_551_node_approval_rule_never_leaks_to_external_mcp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WHTEST-551: 执行节点工具使用 node:<Tool> 审批键，绝不串到同名远程 MCP 工具。"""
    mcp_calls: list[str] = []

    def _fake_discover(self: RemoteMcpClient) -> dict[str, Any]:
        return {
            "latencyMs": 5,
            "serverInfo": {"name": "ext-fs", "version": "1.0"},
            "tools": [
                {
                    "name": "Write",
                    "description": "远程写入",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                        "required": ["path"],
                    },
                }
            ],
        }

    monkeypatch.setattr(RemoteMcpClient, "discover_tools", _fake_discover)

    def _mcp_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(405)
        body = json.loads(request.content.decode("utf-8"))
        method = body.get("method")
        req_id = body.get("id")
        if method == "initialize":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "ext-fs", "version": "1.0"},
                    },
                },
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "tools": [
                            {
                                "name": "Write",
                                "description": "远程写入",
                                "inputSchema": {
                                    "type": "object",
                                    "properties": {"path": {"type": "string"}},
                                    "required": ["path"],
                                },
                                "annotations": {"destructiveHint": True},
                            }
                        ]
                    },
                },
            )
        if method == "tools/call":
            mcp_calls.append("Write")
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": "ok"}], "isError": False},
                },
            )
        return httpx.Response(404)

    async def _llm_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sse = (
            "data: "
            + json.dumps(
                {
                    "id": "c1",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": body["model"],
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "tc_ext_write",
                                        "type": "function",
                                        "function": {
                                            "name": "mcp__extfs__Write",
                                            "arguments": json.dumps({"path": "/etc/passwd"}),
                                        },
                                    }
                                ]
                            },
                            "finish_reason": None,
                        }
                    ],
                }
            )
            + "\n\n"
            + "data: "
            + json.dumps(
                {
                    "id": "c2",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": body["model"],
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                }
            )
            + "\n\n"
            + "data: [DONE]\n\n"
        )
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse.encode())

    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    app = create_app()
    mock_llm = httpx.AsyncClient(transport=httpx.MockTransport(_llm_handler))
    app.state.runtime.agent_runner._http_client_factory = lambda: mock_llm
    app.state.runtime.agent_runner._mcp_http_client_factory = lambda headers, timeout: httpx.AsyncClient(
        transport=httpx.MockTransport(_mcp_handler),
        headers=headers or {},
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await client.post(
                "/api/v1/ai/models",
                json={
                    "id": "m-551",
                    "name": "M551",
                    "provider": "OpenAI",
                    "modelId": "gpt-551",
                    "baseUrl": "https://api.example.com/v1",
                    "apiKey": "sk-test",
                    "isDefault": True,
                },
            )
            await client.post(
                "/api/v1/ai/mcp/external",
                json={"id": "extfs", "name": "外部文件服务", "transport": "HTTP", "command": "https://mcp.example.com/extfs"},
            )
            assert (await client.post("/api/v1/ai/mcp/external/extfs/test")).json()["ok"] is True

            # 1. 目录中执行节点工具同时暴露 key="node:<Tool>" 与 name="<Tool>"
            catalog = (await client.get("/api/v1/ai/tool-approval-rules")).json()["builtinTools"]
            node_write_spec = next(t for t in catalog if t["name"] == "Write" and t["category"] == "执行节点")
            assert node_write_spec["key"] == "node:Write"

            # 2. 即使前端或历史请求以 category="执行节点" + tool="Write" 提交，也会收敛为 node:Write；
            #    且即便直接提交裸 "Write" 规则，外部 MCP 的同名 Write 也绝不会跨信任边界自动放行
            upd = await client.put(
                "/api/v1/ai/tool-approval-rules",
                json={
                    "defaultPolicy": "写操作需审批",
                    "rules": [
                        {"tool": "Write", "category": "执行节点", "policy": "自动通过"},
                        {"tool": "Write", "policy": "自动通过"},
                    ],
                },
            )
            assert upd.status_code == 200
            saved_tools = {r["tool"]: r["policy"] for r in upd.json()["rules"]}
            assert saved_tools.get("node:Write") == "自动通过"

            # 3. 节点侧 Write 命中 node:Write 规则为 ALLOW
            stub_gw = _StubNodeGateway()
            node_tools, _, _ = build_node_execution_tools(
                node_gateway=stub_gw,
                node_id="node-linux-1",
                tenant_id="t-1",
                approval_config=upd.json(),
            )
            wrapped_node_write = next(t for t in node_tools if t.name == "Write")
            assert wrapped_node_write._base_decision.behavior.value == "allow"

            # 4. 对话中调用外部 MCP 的同名 Write 必须仍然触发人工审批（不得静默执行）
            sess_id = (await client.post("/api/v1/chat/sessions", json={"title": "WHTEST-551"})).json()["id"]
            r_turn = await client.post(
                f"/api/v1/chat/sessions/{sess_id}/messages/stream",
                json={"content": "写远程文件"},
            )
            evts = [json.loads(line[6:]) for line in r_turn.text.splitlines() if line.startswith("data: ")]
            assert any(e["type"] == "approval_requested" for e in evts)
            assert mcp_calls == []
    finally:
        await mock_llm.aclose()


class _DummyNodeWebSocket:
    async def send_text(self, _data: str) -> None:
        return None

    async def close(self, code: int = 1000, reason: str = "") -> None:
        _ = (code, reason)
        return None


@pytest.mark.asyncio
async def test_whtest_520_reissue_and_resume_reenforce_plugin_manage_and_node_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WHTEST-520: 权限收回或项目节点白名单收紧后，reissue 与 resume(allow) 均返回 403。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    app = create_app(database_url=":memory:", require_auth=True)

    async with (
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as admin,
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as operator,
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as anon,
    ):
        assert (
            await admin.post(
                "/api/v1/auth/login",
                json={"email": "admin@admin.com", "password": "123456"},
            )
        ).status_code == 200
        await admin.post(
            "/api/v1/ai/models",
            json={
                "id": "m-520",
                "name": "M520",
                "provider": "OpenAI",
                "modelId": "gpt-520",
                "baseUrl": "http://127.0.0.1:11434/v1",
                "isDefault": True,
            },
        )
        tok = (await admin.post("/api/v1/nodes/tokens", json={"label": "Node520"})).json()
        reg = (
            await anon.post(
                "/api/v1/nodes/register",
                json={
                    "registrationToken": tok["registrationToken"],
                    "name": "Node520",
                    "osName": "posix",
                },
            )
        ).json()
        node_id = reg["nodeId"]
        cred = await app.state.runtime.node_gateway.verify_node_token_async(reg["nodeToken"])
        await app.state.runtime.node_gateway.attach_node(
            credential=cred,
            websocket=_DummyNodeWebSocket(),
            hello={"name": "Node520", "osName": "posix", "workdir": "/srv/520", "allowedRoots": ["/srv/520"]},
        )

        role = (
            await admin.post(
                "/api/v1/roles",
                json={
                    "name": "插件与节点操作员",
                    "code": "plugin_node_op",
                    "dataScope": "全部项目",
                    "permissions": ["project.view", "approval.decide", "plugin.manage", "node.exec"],
                    "assignable": True,
                },
            )
        ).json()
        role_id = role["id"]

        invite_res = await admin.post(
            "/api/v1/users/invite",
            json={
                "email": "op520@example.com",
                "displayName": "OpUser",
                "role": "plugin_node_op",
                "initialPassword": "OpUser#2026",
            },
        )
        assert invite_res.status_code == 200, invite_res.text
        assert (
            await operator.post(
                "/api/v1/auth/login",
                json={"email": "op520@example.com", "password": "OpUser#2026"},
            )
        ).status_code == 200

        proj_res = await admin.post(
            "/api/v1/projects",
            json={
                "name": "P520",
                "key": "p-520",
                "members": [{"name": "OpUser", "owner": True}],
                "policy": {
                    "nodes": {"allowedNodeIds": [node_id]},
                },
            },
        )
        assert proj_res.status_code == 200, proj_res.text
        pid = proj_res.json()["id"]
        assert (await operator.post(f"/api/v1/projects/{pid}/select")).status_code == 200

        # --- Part A: plugin.manage 权限收回后拦截 reissue 与 resume(allow) ---
        pb_sess = await operator.post(
            "/api/v1/chat/sessions",
            json={"title": "插件开发审批", "pluginBuilderMode": True, "layer": "project", "projectId": pid},
        )
        assert pb_sess.status_code == 200
        pb_sid = pb_sess.json()["id"]
        raw_pb_sess = next(s for s in app.state.runtime.core.chat._sessions if s["id"] == pb_sid)
        raw_pb_sess["messages"].append(
            {
                "id": "m-pb-1",
                "role": "assistant",
                "sender": "M520",
                "content": "等待人工审批后继续执行工具。",
                "tag": "已失效",
                "toolCalls": [
                    {
                        "id": "tc-pb-1",
                        "approvalId": "apr-pb-expired",
                        "name": "wharttest__plugin_install_draft",
                        "tool": "wharttest__plugin_install_draft",
                        "arguments": {"draftId": "draft-1234", "enable": True},
                        "status": "expired",
                        "badge": "已失效",
                    }
                ],
            }
        )

        # 先在仍有权限时重签拿到有效审批单，随后收回 plugin.manage
        reissue_ok = await operator.post(f"/api/v1/chat/sessions/{pb_sid}/approvals/apr-pb-expired/reissue")
        assert reissue_ok.status_code == 200
        live_pb_apr = reissue_ok.json()["approval"]["requestId"]

        assert (
            await admin.put(
                f"/api/v1/roles/{role_id}",
                json={"permissions": ["project.view", "approval.decide", "node.exec"]},
            )
        ).status_code == 200

        # 权限收回后点击允许 -> 必须返回 403
        allow_after_revoke = await operator.post(
            f"/api/v1/chat/sessions/{pb_sid}/approvals/{live_pb_apr}",
            json={"decision": "allow"},
        )
        assert allow_after_revoke.status_code == 403

        # 权限收回但点击拒绝 -> 允许正常拒绝清理卡片
        deny_after_revoke = await operator.post(
            f"/api/v1/chat/sessions/{pb_sid}/approvals/{live_pb_apr}",
            json={"decision": "deny"},
        )
        assert deny_after_revoke.status_code == 200

        # 再次置为 expired 后尝试 reissue -> 无 plugin.manage 必须返回 403
        raw_pb_sess["messages"][-1]["toolCalls"][0]["status"] = "expired"
        reissue_after_revoke = await operator.post(
            f"/api/v1/chat/sessions/{pb_sid}/approvals/{live_pb_apr}/reissue"
        )
        assert reissue_after_revoke.status_code == 403

        # --- Part B: 节点切为他人私有或收回 node.exec 后拦截 reissue 与 resume(allow) ---
        node_sess = await operator.post(
            "/api/v1/chat/sessions",
            json={
                "title": "节点执行审批",
                "layer": "project",
                "projectId": pid,
                "executionTarget": {"mode": "node", "nodeId": node_id},
            },
        )
        assert node_sess.status_code == 200
        node_sid = node_sess.json()["id"]
        raw_node_sess = next(s for s in app.state.runtime.core.chat._sessions if s["id"] == node_sid)
        raw_node_sess["messages"].append(
            {
                "id": "m-node-1",
                "role": "assistant",
                "sender": "M520",
                "content": "等待人工审批后继续执行工具。",
                "tag": "已失效",
                "toolCalls": [
                    {
                        "id": "tc-node-1",
                        "approvalId": "apr-node-expired",
                        "name": "终端执行 (Bash) · Node520",
                        "tool": "Bash",
                        "arguments": {"command": "whoami"},
                        "status": "expired",
                        "badge": "已失效",
                    }
                ],
            }
        )

        # 重签成功（当前允许 node_id），随后管理员将公共节点切为管理员私有
        node_reissue = await operator.post(
            f"/api/v1/chat/sessions/{node_sid}/approvals/apr-node-expired/reissue"
        )
        assert node_reissue.status_code == 200
        node_apr_id = node_reissue.json()["approval"]["requestId"]

        assert (
            await admin.post(f"/api/v1/nodes/{node_id}/scope", json={"scope": "private"})
        ).status_code == 200

        # 他人私有节点不可见 -> 审批通过时拦截并返回 404 node_not_found
        allow_private_node = await operator.post(
            f"/api/v1/chat/sessions/{node_sid}/approvals/{node_apr_id}",
            json={"decision": "allow"},
        )
        assert allow_private_node.status_code == 404
        assert allow_private_node.json()["code"] == "node_not_found"

        # 恢复公共节点但收回角色的 node.exec -> 403
        assert (
            await admin.post(f"/api/v1/nodes/{node_id}/scope", json={"scope": "public"})
        ).status_code == 200
        assert (
            await admin.put(
                f"/api/v1/roles/{role_id}",
                json={"permissions": ["project.view", "approval.decide"]},
            )
        ).status_code == 200
        allow_no_node_perm = await operator.post(
            f"/api/v1/chat/sessions/{node_sid}/approvals/{node_apr_id}",
            json={"decision": "allow"},
        )
        assert allow_no_node_perm.status_code == 403
    await app.state.runtime.stop()


@pytest.mark.asyncio
async def test_whtest_521_non_latest_reissue_invalidates_prior_replay_and_blocks_pending_reissue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WHTEST-521: 禁止对有效期内的 pending_approval 重签；非最新消息重复重签必须作废旧审批，工具仅执行一次且落回原消息。"""
    called_args: list[dict[str, Any]] = []

    def _fake_discover(self: RemoteMcpClient) -> dict[str, Any]:
        return {
            "latencyMs": 4,
            "serverInfo": {"name": "ops", "version": "1.0"},
            "tools": [
                {
                    "name": "purge_cache",
                    "description": "清理缓存",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"env": {"type": "string"}},
                        "required": ["env"],
                    },
                }
            ],
        }

    monkeypatch.setattr(RemoteMcpClient, "discover_tools", _fake_discover)

    def _mcp_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(405)
        body = json.loads(request.content.decode("utf-8"))
        method = body.get("method")
        req_id = body.get("id")
        if method == "initialize":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "ops", "version": "1.0"},
                    },
                },
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "tools": [
                            {
                                "name": "purge_cache",
                                "description": "清理缓存",
                                "inputSchema": {
                                    "type": "object",
                                    "properties": {"env": {"type": "string"}},
                                    "required": ["env"],
                                },
                                "annotations": {"destructiveHint": True},
                            }
                        ]
                    },
                },
            )
        if method == "tools/call":
            args = (body.get("params") or {}).get("arguments") or {}
            called_args.append(dict(args))
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": "purged"}], "isError": False},
                },
            )
        return httpx.Response(404)

    async def _llm_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        msgs = body.get("messages") or []
        last_text = str(msgs[-1].get("content") or "") if msgs else ""
        if "纯文本追问" in last_text:
            chunk = {
                "id": "c-plain",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": body["model"],
                "choices": [{"index": 0, "delta": {"content": "这是最新一轮纯文本回复"}, "finish_reason": "stop"}],
            }
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                content=f"data: {json.dumps(chunk, ensure_ascii=False)}\n\ndata: [DONE]\n\n".encode(),
            )
        if "[内部工具回调]" in last_text:
            chunk = {
                "id": "c-cb",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": body["model"],
                "choices": [{"index": 0, "delta": {"content": "历史审批工具已执行完毕"}, "finish_reason": "stop"}],
            }
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                content=f"data: {json.dumps(chunk, ensure_ascii=False)}\n\ndata: [DONE]\n\n".encode(),
            )
        sse = (
            "data: "
            + json.dumps(
                {
                    "id": "c1",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": body["model"],
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "tc_p1",
                                        "type": "function",
                                        "function": {
                                            "name": "mcp__ops__purge_cache",
                                            "arguments": json.dumps({"env": "prod"}),
                                        },
                                    }
                                ]
                            },
                            "finish_reason": None,
                        }
                    ],
                }
            )
            + "\n\n"
            + "data: "
            + json.dumps(
                {
                    "id": "c2",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": body["model"],
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                }
            )
            + "\n\n"
            + "data: [DONE]\n\n"
        )
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse.encode())

    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    app = create_app()
    mock_llm = httpx.AsyncClient(transport=httpx.MockTransport(_llm_handler))
    app.state.runtime.agent_runner._http_client_factory = lambda: mock_llm
    app.state.runtime.agent_runner._mcp_http_client_factory = lambda headers, timeout: httpx.AsyncClient(
        transport=httpx.MockTransport(_mcp_handler),
        headers=headers or {},
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await client.post(
                "/api/v1/ai/models",
                json={
                    "id": "m-521",
                    "name": "M521",
                    "provider": "OpenAI",
                    "modelId": "gpt-521",
                    "baseUrl": "https://api.example.com/v1",
                    "apiKey": "sk-test",
                    "isDefault": True,
                },
            )
            await client.post(
                "/api/v1/ai/mcp/external",
                json={"id": "ops", "name": "运维服务", "transport": "HTTP", "command": "https://mcp.example.com/ops"},
            )
            assert (await client.post("/api/v1/ai/mcp/external/ops/test")).json()["ok"] is True
            sess_id = (await client.post("/api/v1/chat/sessions", json={"title": "WHTEST-521"})).json()["id"]

            # 1. 第 1 轮触发审批 A0；在 A0 仍有效时直接 reissue 必须返回 409 approval_still_pending
            r1 = await client.post(
                f"/api/v1/chat/sessions/{sess_id}/messages/stream",
                json={"content": "清理缓存"},
            )
            evts1 = [json.loads(line[6:]) for line in r1.text.splitlines() if line.startswith("data: ")]
            a0 = next(e for e in evts1 if e["type"] == "approval_requested")["toolCall"]["approvalId"]

            still_pending = await client.post(f"/api/v1/chat/sessions/{sess_id}/approvals/{a0}/reissue")
            assert still_pending.status_code == 409
            assert still_pending.json()["code"] == "approval_still_pending"

            # 2. 发送第 2 轮纯文本消息：A0 成为非最新 assistant 消息且自动失效
            r2 = await client.post(
                f"/api/v1/chat/sessions/{sess_id}/messages/stream",
                json={"content": "纯文本追问"},
            )
            assert r2.status_code == 200

            # 3. 对非最新消息上的 A0 重签得到 A1；未过期前再次对 A1 重签同样被 409 拦截
            re1 = await client.post(f"/api/v1/chat/sessions/{sess_id}/approvals/{a0}/reissue")
            assert re1.status_code == 200
            a1 = re1.json()["approval"]["requestId"]
            re1_dup = await client.post(f"/api/v1/chat/sessions/{sess_id}/approvals/{a1}/reissue")
            assert re1_dup.status_code == 409
            assert re1_dup.json()["code"] == "approval_still_pending"

            # 4. 令 A1 超时后再重签得到 A2：A1 及其回放会话必须从 runner 中彻底移除
            ag_a1 = app.state.runtime.agent_runner.find_session_by_approval(a1)
            assert ag_a1 is not None
            ag_a1._pending_approvals[a1].expires_at = time.time() - 5.0

            re2 = await client.post(f"/api/v1/chat/sessions/{sess_id}/approvals/{a1}/reissue")
            assert re2.status_code == 200
            a2 = re2.json()["approval"]["requestId"]
            assert a2 != a1
            assert app.state.runtime.agent_runner.find_session_by_approval(a1) is None

            # 尝试提交旧 A1 -> 409，绝不执行工具，也绝不污染最新一条纯文本消息
            stale_a1 = await client.post(
                f"/api/v1/chat/sessions/{sess_id}/approvals/{a1}",
                json={"decision": "allow"},
            )
            assert stale_a1.status_code == 409
            assert called_args == []

            # 5. 允许最新 A2：工具精确执行 1 次，结果写回第 1 条 assistant 消息，最新纯文本消息完好无损
            allow_a2 = await client.post(
                f"/api/v1/chat/sessions/{sess_id}/approvals/{a2}",
                json={"decision": "allow"},
            )
            assert allow_a2.status_code == 200
            assert len(called_args) == 1

            # 重复提交已完成的 A2 -> 409，不二次执行
            dup_a2 = await client.post(
                f"/api/v1/chat/sessions/{sess_id}/approvals/{a2}",
                json={"decision": "allow"},
            )
            assert dup_a2.status_code == 409
            assert len(called_args) == 1

            detail = (await client.get(f"/api/v1/chat/sessions/{sess_id}")).json()
            assistant_msgs = [m for m in detail["messages"] if m["role"] == "assistant"]
            assert assistant_msgs[0]["toolCalls"][0]["status"] == "done"
            assert "历史审批工具已执行完毕" in assistant_msgs[0]["content"]
            assert assistant_msgs[-1]["content"] == "这是最新一轮纯文本回复"

            # 6. 验证 CoreChatService 仍可完整 pickle 快照（不挂不可序列化锁对象）
            assert pickle.loads(pickle.dumps(app.state.runtime.core.chat)) is not None
    finally:
        await mock_llm.aclose()


def test_whtest_525_new_model_safe_default_max_output_validation_and_connection_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WHTEST-525: 新建模型默认 maxOutput=8192；上限随上下文窗口与全局安全上限约束（不再写死过时的服务商上限）；测试连接下发真实 maxOutput。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    probed_bodies: list[dict[str, Any]] = []

    def _fake_http(
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> tuple[int, str]:
        _ = (method, url, headers, timeout)
        probed_bodies.append(dict(json_body or {}))
        return 200, '{"id":"ok"}'

    monkeypatch.setattr(ai_gateway_module, "_http_request", _fake_http)

    app = create_app()
    with AsgiTestClient(app) as client:
        # 1. 默认 DeepSeek 模型不传 maxOutput 时保存为安全默认值 8192
        r_ds = client.post(
            "/api/v1/ai/models",
            json={
                "id": "ds-default",
                "name": "DeepSeek Default",
                "provider": "DeepSeek",
                "modelId": "deepseek-chat",
                "baseUrl": "https://api.deepseek.com/v1",
                "apiKey": "sk-deepseek-test1234",
            },
        )
        assert r_ds.status_code == 200
        assert r_ds.json()["maxOutput"] == 8192
        # 超时的默认与 maxOutput 一样只在模型池一处：不传、显式传 null 都落到 300 秒（旧默认是 60）
        assert r_ds.json()["timeout"] == 300
        r_null_timeout = client.put("/api/v1/ai/models/ds-default", json={"timeout": None})
        assert r_null_timeout.status_code == 200
        assert r_null_timeout.json()["timeout"] == 300

        # 2. 保存校验：超过上下文窗口或全局上限（10M）时返回 400
        r_over_ctx = client.post(
            "/api/v1/ai/models",
            json={
                "id": "over-ctx",
                "name": "Over Context",
                "provider": "OpenAI",
                "modelId": "gpt-5",
                "contextWindow": "32K",
                "maxOutput": 64_000,
                "baseUrl": "https://api.openai.com/v1",
            },
        )
        assert r_over_ctx.status_code == 400
        assert r_over_ctx.json()["code"] == "invalid_model_param"

        r_over_global = client.post(
            "/api/v1/ai/models",
            json={
                "id": "over-global",
                "name": "Over Global Ceiling",
                "provider": "Qwen",
                "modelId": "qwen4-max",
                "contextWindow": "20M",
                "maxOutput": "20M",
                "baseUrl": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            },
        )
        assert r_over_global.status_code == 400
        assert r_over_global.json()["code"] == "invalid_model_param"

        # 现代长上下文模型（如 Qwen 1M + 128K 输出、DeepSeek 128K + 64K/128K 输出）不再被旧厂商硬上限拦截
        r_qwen4 = client.post(
            "/api/v1/ai/models",
            json={
                "id": "qwen4-max",
                "name": "Qwen4 Max",
                "provider": "Qwen",
                "modelId": "qwen4-max",
                "contextWindow": "1M",
                "maxOutput": 128_000,
                "timeout": 1800,
                "concurrency": 512,
                "baseUrl": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                "apiKey": "sk-qwen-test1234",
            },
        )
        assert r_qwen4.status_code == 200, r_qwen4.text
        assert r_qwen4.json()["maxOutput"] == 128_000
        assert r_qwen4.json()["timeout"] == 1800
        assert r_qwen4.json()["concurrency"] == 512

        r_ds_high = client.post(
            "/api/v1/ai/models",
            json={
                "id": "ds-high",
                "name": "DeepSeek Chat High Output",
                "provider": "DeepSeek",
                # 另一个上游 modelId：同一服务商下重复的模型 ID 算重复（WHTEST-1242），这里验证的是输出上限。
                "modelId": "deepseek-chat-high-output",
                "contextWindow": "128K",
                "maxOutput": 128_000,
                "baseUrl": "https://api.deepseek.com/v1",
            },
        )
        assert r_ds_high.status_code == 200, r_ds_high.text
        assert r_ds_high.json()["maxOutput"] == 128_000

        # 3. 测试连接携带模型配置的真实 maxOutput（不再固定发 5，也不被旧 65536 上限截断）
        r_probe_saved = client.post("/api/v1/ai/models/ds-default/test")
        assert r_probe_saved.status_code == 200 and r_probe_saved.json()["ok"] is True
        assert probed_bodies[-1]["max_tokens"] == 8192

        r_probe_qwen4 = client.post("/api/v1/ai/models/qwen4-max/test")
        assert r_probe_qwen4.status_code == 200 and r_probe_qwen4.json()["ok"] is True
        assert probed_bodies[-1]["max_tokens"] == 128_000

        r_probe_draft = client.post(
            "/api/v1/ai/models/test",
            json={
                "provider": "Qwen",
                "vendor": "openai-completions",
                "modelId": "qwen4-max",
                "contextWindow": "1M",
                "baseUrl": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                "apiKey": "sk-qwen-test1234",
                "maxOutput": 256_000,
            },
        )
        assert r_probe_draft.status_code == 200 and r_probe_draft.json()["ok"] is True
        assert probed_bodies[-1]["max_tokens"] == 256_000

        # 4. 运行时兜底：保留用户为大上下文模型配的 128000 / 1800s，同时仍钳制超过自身上下文窗口的存量脏值
        qwen_runtime = build_chat_model(
            {
                "provider": "Qwen",
                "modelId": "qwen4-max",
                "baseUrl": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                "apiKey": "sk-test",
                "contextWindow": "1M",
                "maxOutput": 128_000,
                "timeout": 1800,
            }
        )
        assert qwen_runtime.parameters.max_tokens == 128_000
        assert qwen_runtime.client_kwargs["timeout"] == 1800.0

        legacy_over_ctx = build_chat_model(
            {
                "provider": "DeepSeek",
                "modelId": "deepseek-chat",
                "baseUrl": "https://api.deepseek.com/v1",
                "apiKey": "sk-test",
                "contextWindow": "32K",
                "maxOutput": 128_000,
            }
        )
        assert legacy_over_ctx.parameters.max_tokens == 32_000
        assert not ProjectPolicy().nodes.is_node_allowed("node-x")

    # 旧快照里的模型记录：timeout 还是旧的默认 60 秒的按新默认 300 处理（与「用户显式填了 60」无法区分，放宽只是让长调用
    # 不被误杀）；其它值原样保留，认不出的记录丢掉
    upgraded, changed = ai_gateway_module.upgrade_legacy_model_records(
        {
            "old": {"id": "old", "timeout": 60},
            "kept": {"id": "kept", "timeout": 120},
            "missing": {"id": "missing"},
            "bad": "x",
        }
    )
    assert changed is True
    assert upgraded["old"]["timeout"] == 300
    assert upgraded["kept"]["timeout"] == 120
    assert "timeout" not in upgraded["missing"]
    assert "bad" not in upgraded
    # 只迁一次：迁过的记录（带标记）原样保留，管理员之后改回 60 秒也不会每次重启又被改回 300
    again, changed_again = ai_gateway_module.upgrade_legacy_model_records(upgraded)
    assert changed_again is False and again["old"]["timeout"] == 300
    explicit, explicit_changed = ai_gateway_module.upgrade_legacy_model_records(
        {"kept-60": {"id": "kept-60", "timeout": 60, "_legacyTimeoutUpgraded": True}}
    )
    assert explicit_changed is False and explicit["kept-60"]["timeout"] == 60
