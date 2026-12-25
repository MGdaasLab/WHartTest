from __future__ import annotations

import asyncio
import json
import os
import pickle
import socket
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from httpx import ASGITransport, AsyncClient
from wharttest_server import create_app

REPO_ROOT = Path(__file__).resolve().parents[1]
DEMO_DIR = REPO_ROOT / "examples" / "windows-node-demo"
if str(DEMO_DIR) not in sys.path:
    sys.path.insert(0, str(DEMO_DIR))

from node_agent import LocalNodeExecutor, NodePolicyError, register_node_token, run_node_loop  # noqa: E402


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _sse_line(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def test_local_node_executor_path_jail_env_and_denylist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside.txt"
    workspace.mkdir()
    outside.write_text("secret", encoding="utf-8")

    monkeypatch.setenv("OPENAI_API_KEY", "sk-top-secret")
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@localhost/db")

    executor = LocalNodeExecutor(allowed_roots=[workspace], workdir=workspace)
    env = executor.filtered_env()
    assert "OPENAI_API_KEY" not in env
    assert "DATABASE_URL" not in env

    with pytest.raises(NodePolicyError):
        executor.resolve_path(str(outside))

    with pytest.raises(NodePolicyError):
        executor.resolve_path("..\\outside.txt")

    with pytest.raises(NodePolicyError):
        executor.resolve_path("../outside.txt")

    with pytest.raises(NodePolicyError):
        executor.check_command(["powershell", "-c", "Remove-Item -Recurse -Force C:\\"])


@pytest.mark.asyncio
async def test_node_gateway_auth_and_pickle_isolation(tmp_path: Path) -> None:
    app = create_app(database_url=":memory:", require_auth=True)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        unauth = await client.get("/api/v1/nodes")
        assert unauth.status_code == 401

        login = await client.post("/api/v1/auth/login", json={"email": "admin@admin.com", "password": "123456"})
        assert login.status_code == 200

        minted = await client.post("/api/v1/nodes/tokens", json={"label": "win-test"})
        assert minted.status_code == 200
        reg_tok = minted.json()["registrationToken"]

        # Register endpoint accepts registration token without cookie auth.
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as anon:
            bad = await anon.post("/api/v1/nodes/register", json={"registrationToken": "bad-token"})
            assert bad.status_code == 401

            ok = await anon.post(
                "/api/v1/nodes/register",
                json={"registrationToken": reg_tok, "name": "win-host", "osName": os.name},
            )
            assert ok.status_code == 200
            assert ok.json()["nodeToken"].startswith("wht_node_")

            # One-time token cannot be reused.
            reused = await anon.post("/api/v1/nodes/register", json={"registrationToken": reg_tok})
            assert reused.status_code == 401

        # L1 persisted services remain cleanly picklable (NodeGateway lives on PlatformRuntime).
        assert not hasattr(app.state.runtime.core, "node_gateway")
        for svc_name in ("audit", "approvals", "identity", "ai_gateway", "chat"):
            dumped = pickle.dumps(getattr(app.state.runtime.core, svc_name))
            assert len(dumped) > 0


@pytest.mark.asyncio
async def test_agent_loop_windows_node_e2e_with_approval(tmp_path: Path) -> None:
    workspace = tmp_path / "win-ws"
    workspace.mkdir()
    target_file = workspace / "hello_win.txt"

    mock_app = FastAPI()
    turn_step = {"n": 0}

    @mock_app.post("/v1/chat/completions")
    async def mock_chat(request: Request) -> StreamingResponse:
        _ = await request.json()
        turn_step["n"] += 1
        step = turn_step["n"]

        async def _stream():
            if step == 1:
                cmd = (
                    "Write-Output ('WIN_OS=' + [System.Environment]::OSVersion.Platform)"
                    if os.name == "nt"
                    else "echo WIN_OS=Unix"
                )
                tool_name = "PowerShell" if os.name == "nt" else "Bash"
                args = json.dumps({"command": cmd, "description": "Check local OS"}, ensure_ascii=False)
                yield _sse_line(
                    {
                        "id": "m1",
                        "object": "chat.completion.chunk",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "role": "assistant",
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "tc_1",
                                            "type": "function",
                                            "function": {"name": tool_name, "arguments": args},
                                        }
                                    ],
                                },
                                "finish_reason": None,
                            }
                        ],
                    }
                )
                yield _sse_line(
                    {
                        "id": "m1",
                        "object": "chat.completion.chunk",
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                    }
                )
            elif step == 2:
                args = json.dumps(
                    {"file_path": str(target_file), "content": "line1: hello\nline2: world\n"},
                    ensure_ascii=False,
                )
                yield _sse_line(
                    {
                        "id": "m2",
                        "object": "chat.completion.chunk",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "role": "assistant",
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "tc_2",
                                            "type": "function",
                                            "function": {"name": "Write", "arguments": args},
                                        }
                                    ],
                                },
                                "finish_reason": None,
                            }
                        ],
                    }
                )
                yield _sse_line(
                    {
                        "id": "m2",
                        "object": "chat.completion.chunk",
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                    }
                )
            elif step == 3:
                args = json.dumps({"path": str(workspace), "recursive": False}, ensure_ascii=False)
                yield _sse_line(
                    {
                        "id": "m3",
                        "object": "chat.completion.chunk",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "role": "assistant",
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "tc_3",
                                            "type": "function",
                                            "function": {"name": "NodeListDir", "arguments": args},
                                        }
                                    ],
                                },
                                "finish_reason": None,
                            }
                        ],
                    }
                )
                yield _sse_line(
                    {
                        "id": "m3",
                        "object": "chat.completion.chunk",
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                    }
                )
            elif step == 4:
                args = json.dumps({"file_path": str(target_file)}, ensure_ascii=False)
                yield _sse_line(
                    {
                        "id": "m4",
                        "object": "chat.completion.chunk",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "role": "assistant",
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "tc_4",
                                            "type": "function",
                                            "function": {"name": "Read", "arguments": args},
                                        }
                                    ],
                                },
                                "finish_reason": None,
                            }
                        ],
                    }
                )
                yield _sse_line(
                    {
                        "id": "m4",
                        "object": "chat.completion.chunk",
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                    }
                )
            else:
                yield _sse_line(
                    {
                        "id": "m5",
                        "object": "chat.completion.chunk",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"role": "assistant", "content": "E2E_NODE_OK"},
                                "finish_reason": "stop",
                            }
                        ],
                    }
                )
            yield "data: [DONE]\n\n"

        return StreamingResponse(_stream(), media_type="text/event-stream")

    ctrl_port = _free_port()
    mock_port = _free_port()
    ctrl_url = f"http://127.0.0.1:{ctrl_port}"
    control_app = create_app(database_url=":memory:", require_auth=False)

    ctrl_server = uvicorn.Server(uvicorn.Config(control_app, host="127.0.0.1", port=ctrl_port, log_level="warning"))
    mock_server = uvicorn.Server(uvicorn.Config(mock_app, host="127.0.0.1", port=mock_port, log_level="warning"))
    ctrl_task = asyncio.create_task(ctrl_server.serve())
    mock_task = asyncio.create_task(mock_server.serve())
    stop_node = asyncio.Event()
    node_task: asyncio.Task[Any] | None = None

    async def _collect_sse(client: httpx.AsyncClient, path: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
        collected: list[dict[str, Any]] = []
        async with client.stream("POST", path, json=payload, timeout=30.0) as resp:
            assert resp.status_code == 200
            async for line in resp.aiter_lines():
                if not line.startswith("data: "):
                    continue
                raw = line[6:].strip()
                if not raw or raw == "[DONE]":
                    continue
                collected.append(json.loads(raw))
        return collected

    try:
        async with httpx.AsyncClient(base_url=ctrl_url, timeout=20.0) as client:
            for _ in range(50):
                try:
                    if (await client.get("/api/health")).status_code == 200:
                        break
                except Exception:
                    await asyncio.sleep(0.05)

            model_resp = await client.post(
                "/api/v1/ai/models",
                json={
                    "id": "m-win",
                    "name": "Mock Win LLM",
                    "provider": "OpenAI",
                    "modelId": "gpt-win-test",
                    "baseUrl": f"http://127.0.0.1:{mock_port}/v1",
                    "apiKey": "sk-mock",
                    "enabled": True,
                    "isDefault": True,
                },
            )
            assert model_resp.status_code == 200

            tok = (await client.post("/api/v1/nodes/tokens", json={"label": "local-win"})).json()
            reg = await register_node_token(ctrl_url, tok["registrationToken"], name="win-unit-node")
            executor = LocalNodeExecutor(allowed_roots=[workspace], workdir=workspace)
            connected = asyncio.Event()
            node_task = asyncio.create_task(
                run_node_loop(
                    server_url=ctrl_url,
                    node_token=reg["nodeToken"],
                    executor=executor,
                    name=reg["name"],
                    stop_event=stop_node,
                    on_connected=connected,
                )
            )
            await asyncio.wait_for(connected.wait(), timeout=10.0)

            nodes = (await client.get("/api/v1/nodes")).json()["items"]
            assert len(nodes) == 1
            node_id = nodes[0]["nodeId"]
            assert nodes[0]["osName"] == os.name

            projects_payload = (await client.get("/api/v1/projects")).json()
            current_pid = projects_payload["currentProjectId"]
            bind_resp = await client.put(
                f"/api/v1/projects/{current_pid}/policy",
                json={"nodes": {"allowedNodeIds": [node_id]}},
            )
            assert bind_resp.status_code == 200, bind_resp.text

            sess = (
                await client.post(
                    "/api/v1/chat/sessions",
                    json={"title": "Win Test", "executionTarget": {"mode": "node", "nodeId": node_id}},
                )
            ).json()

            events_turn1 = await _collect_sse(
                client,
                f"/api/v1/chat/sessions/{sess['id']}/messages/stream",
                {"content": "run check", "model": "m-win"},
            )
            approvals = [e["approval"] for e in events_turn1 if e.get("type") == "approval_requested"]
            assert len(approvals) == 1
            req_id = approvals[0]["requestId"]

            events_turn2 = await _collect_sse(
                client,
                f"/api/v1/chat/sessions/{sess['id']}/approvals/{req_id}/stream",
                {"decision": "allow", "reason": "approved in test"},
            )
            while True:
                more = [e["approval"] for e in events_turn2 if e.get("type") == "approval_requested"]
                if not more:
                    break
                events_turn2 = await _collect_sse(
                    client,
                    f"/api/v1/chat/sessions/{sess['id']}/approvals/{more[-1]['requestId']}/stream",
                    {"decision": "allow", "reason": "approved in test"},
                )

            assert target_file.is_file()
            assert "hello" in target_file.read_text(encoding="utf-8")
            deltas = "".join(e.get("content", "") for e in events_turn2 if e.get("type") == "delta")
            assert "E2E_NODE_OK" in deltas

            oplogs = (await client.get("/api/v1/security/oplogs?module=nodes")).json()["items"]
            actions = {row["action"] for row in oplogs}
            assert any(a == "node.exec.run" for a in actions), actions
            assert any("/api/v1/nodes" in row["path"] for row in oplogs), oplogs
    finally:
        stop_node.set()
        if node_task is not None:
            node_task.cancel()
            await asyncio.gather(node_task, return_exceptions=True)
        ctrl_server.should_exit = True
        mock_server.should_exit = True
        await asyncio.gather(ctrl_task, mock_task, return_exceptions=True)


async def _login_user(client: AsyncClient, email: str, password: str = "123456") -> None:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


async def _create_role_and_user(
    admin: AsyncClient,
    *,
    role_code: str,
    permissions: list[str],
    email: str,
    password: str = "NodeRole#2026",
) -> None:
    role_resp = await admin.post(
        "/api/v1/roles",
        json={"name": role_code, "code": role_code, "permissions": permissions, "assignable": True},
    )
    assert role_resp.status_code == 200, role_resp.text
    user_resp = await admin.post(
        "/api/v1/users/invite",
        json={
            "email": email,
            "displayName": role_code,
            "role": role_code,
            "initialPassword": password,
        },
    )
    assert user_resp.status_code == 200, user_resp.text


class _DummyNodeWebSocket:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.closed = False

    async def send_text(self, data: str) -> None:
        self.sent.append(data)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        _ = (code, reason)
        self.closed = True


@pytest.mark.asyncio
async def test_node_rbac_and_ui_capabilities() -> None:
    from wharttest_ai.toolkit_bridge import build_agent_toolkit
    from wharttest_contracts import ServiceError

    app = create_app(database_url=":memory:", require_auth=True)
    await app.state.runtime.start()
    try:
        async with (
            AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as admin,
            AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as plain,
            AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as exec_a,
            AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as exec_b,
            AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as manager,
            AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as anon,
        ):
            await _login_user(admin, "admin@admin.com")
            await _create_role_and_user(admin, role_code="node_plain", permissions=["project.view"], email="node-plain@example.com")
            await _create_role_and_user(admin, role_code="node_exec_only", permissions=["project.view", "node.exec"], email="node-exec-a@example.com")
            await _create_role_and_user(admin, role_code="node_exec_only_b", permissions=["project.view", "node.exec"], email="node-exec-b@example.com")
            await _create_role_and_user(admin, role_code="node_mgr_only", permissions=["project.view", "node.manage"], email="node-mgr@example.com")

            # Seed two online nodes (node_a, node_b).
            tok_a = (await admin.post("/api/v1/nodes/tokens", json={"label": "Host-A"})).json()
            reg_a = (
                await anon.post(
                    "/api/v1/nodes/register",
                    json={"registrationToken": tok_a["registrationToken"], "name": "Host-A", "osName": "posix"},
                )
            ).json()
            node_a = reg_a["nodeId"]
            cred_a = await app.state.runtime.node_gateway.verify_node_token_async(reg_a["nodeToken"])
            await app.state.runtime.node_gateway.attach_node(
                credential=cred_a,
                websocket=_DummyNodeWebSocket(),
                hello={"name": "Host-A", "osName": "posix", "workdir": "/srv/a", "allowedRoots": ["/srv/a"]},
            )

            tok_b = (await admin.post("/api/v1/nodes/tokens", json={"label": "Host-B"})).json()
            reg_b = (
                await anon.post(
                    "/api/v1/nodes/register",
                    json={"registrationToken": tok_b["registrationToken"], "name": "Host-B", "osName": "nt"},
                )
            ).json()
            node_b = reg_b["nodeId"]
            cred_b = await app.state.runtime.node_gateway.verify_node_token_async(reg_b["nodeToken"])
            await app.state.runtime.node_gateway.attach_node(
                credential=cred_b,
                websocket=_DummyNodeWebSocket(),
                hello={"name": "Host-B", "osName": "nt", "workdir": "D:\\b", "allowedRoots": ["D:\\b"]},
            )

            # Verify GET /api/v1/projects/options returns empty nodes list (nodes no longer bound to projects).
            opts = (await admin.get("/api/v1/projects/options")).json()
            assert opts["nodes"] == []

            assert (
                await admin.post(
                    "/api/v1/projects",
                    json={
                        "name": "Proj A",
                        "key": "proj-node-a",
                        "members": [{"name": "node_exec_only", "owner": True}],
                    },
                )
            ).status_code == 200

            await _login_user(plain, "node-plain@example.com", "NodeRole#2026")
            await _login_user(exec_a, "node-exec-a@example.com", "NodeRole#2026")
            await _login_user(exec_b, "node-exec-b@example.com", "NodeRole#2026")
            await _login_user(manager, "node-mgr@example.com", "NodeRole#2026")

            # 1. Plain viewer has no node capabilities and gets 403 on node APIs and node chat targeting.
            plain_comp = await plain.get("/api/ui/composition")
            assert plain_comp.status_code == 200, plain_comp.text
            plain_caps = plain_comp.json()["uiCapabilities"]
            assert "node.manage" not in plain_caps
            assert "node.exec" not in plain_caps
            assert (await plain.get("/api/v1/nodes")).status_code == 403
            assert (await plain.post("/api/v1/nodes/tokens", json={"label": "denied"})).status_code == 403
            assert (await plain.delete(f"/api/v1/nodes/{node_a}")).status_code == 403
            assert (
                await plain.post(
                    "/api/v1/chat/sessions",
                    json={"title": "Denied Node Chat", "executionTarget": {"mode": "node", "nodeId": node_a}},
                )
            ).status_code == 403

            # 2. Missing explicit nodeId or auto-pick in resolve_node fails closed (400).
            assert (await exec_a.post("/api/v1/projects/proj-node-a/select")).status_code == 200
            missing_id_resp = await exec_a.post(
                "/api/v1/chat/sessions",
                json={"title": "Missing NodeId", "executionTarget": {"mode": "node"}},
            )
            assert missing_id_resp.status_code == 400
            assert missing_id_resp.json()["code"] == "invalid_execution_target"
            with pytest.raises(ServiceError) as auto_pick_err:
                app.state.runtime.node_gateway.resolve_node(node_id=None, tenant_id="t-1")
            assert auto_pick_err.value.code == "invalid_execution_target"

            # 3. Public nodes need no project binding; node.exec can use public nodes and own private nodes, but not others' private nodes.
            exec_comp = await exec_a.get("/api/ui/composition")
            assert exec_comp.status_code == 200, exec_comp.text
            exec_caps = exec_comp.json()["uiCapabilities"]
            assert "node.exec" in exec_caps and "node.manage" not in exec_caps

            exec_nodes = (await exec_a.get("/api/v1/nodes")).json()["items"]
            assert {n["nodeId"] for n in exec_nodes} == {node_a, node_b}
            # node.exec 可为自己签发私有令牌（未传 scope 默认 private）；公共节点仍需 node.manage。
            own_private = await exec_a.post("/api/v1/nodes/tokens", json={"label": "own-private"})
            assert own_private.status_code == 200 and own_private.json()["scope"] == "private"
            assert (await exec_a.post("/api/v1/nodes/tokens", json={"label": "denied", "scope": "public"})).status_code == 403
            assert (await exec_a.delete(f"/api/v1/nodes/{node_a}")).status_code == 403

            # Register & attach private node for exec_b -> exec_a and admin receive 404 node_not_found.
            b_priv_tok = await exec_b.post("/api/v1/nodes/tokens", json={"label": "b-private", "scope": "private"})
            assert b_priv_tok.status_code == 200
            b_priv_reg = await anon.post(
                "/api/v1/nodes/register",
                json={"registrationToken": b_priv_tok.json()["registrationToken"], "name": "b-private-host", "osName": "posix"},
            )
            assert b_priv_reg.status_code == 200
            b_priv_id = b_priv_reg.json()["nodeId"]
            b_priv_cred = await app.state.runtime.node_gateway.verify_node_token_async(b_priv_reg.json()["nodeToken"])
            await app.state.runtime.node_gateway.attach_node(
                credential=b_priv_cred,
                websocket=_DummyNodeWebSocket(),
                hello={"name": "b-private-host", "osName": "posix", "workdir": "/tmp/b"},
            )

            ok_sess = await exec_a.post(
                "/api/v1/chat/sessions",
                json={"title": "Public Node Chat Without Binding", "executionTarget": {"mode": "node", "nodeId": node_a}},
            )
            assert ok_sess.status_code == 200, ok_sess.text
            sess_a_id = ok_sess.json()["id"]

            priv_denied = await exec_a.post(
                "/api/v1/chat/sessions",
                json={"title": "Other Private Denied", "executionTarget": {"mode": "node", "nodeId": b_priv_id}},
            )
            assert priv_denied.status_code == 404
            assert priv_denied.json()["code"] == "node_not_found"

            priv_msg_denied = await exec_a.post(
                f"/api/v1/chat/sessions/{sess_a_id}/messages",
                json={"content": "hi", "executionTarget": {"mode": "node", "nodeId": b_priv_id}},
            )
            assert priv_msg_denied.status_code == 404
            assert priv_msg_denied.json()["code"] == "node_not_found"

            # Direct toolkit bridge enforces item_scope fail-closed without project node binding.
            exec_a_uid = str((await exec_a.get("/api/v1/auth/me")).json()["userId"])
            with pytest.raises(ServiceError) as tk_denied:
                build_agent_toolkit(
                    ai_gateway=app.state.runtime.core.ai_gateway,
                    current_user_resolver=lambda uid=exec_a_uid: uid,
                    node_gateway=app.state.runtime.node_gateway,
                    execution_target={"mode": "node", "nodeId": b_priv_id},
                    tenant_id="t-1",
                )
            assert tk_denied.value.code == "node_not_found"

            built_public = build_agent_toolkit(
                ai_gateway=app.state.runtime.core.ai_gateway,
                current_user_resolver=lambda uid=exec_a_uid: uid,
                node_gateway=app.state.runtime.node_gateway,
                execution_target={"mode": "node", "nodeId": node_a},
                tenant_id="t-1",
            )
            assert built_public.node_info is not None and built_public.node_info["nodeId"] == node_a

            # 4. node.manage revoking node_b immediately blocks existing/next chat target with 404 node_not_found
            # (WHTEST-1054: offline no longer rejects sends; revoked/unknown ids fail closed without leaking existence).
            mgr_comp = await manager.get("/api/ui/composition")
            assert mgr_comp.status_code == 200, mgr_comp.text
            mgr_caps = mgr_comp.json()["uiCapabilities"]
            assert "node.manage" in mgr_caps and "node.exec" in mgr_caps

            assert (await manager.delete(f"/api/v1/nodes/{node_b}")).status_code == 200
            revoked_chat = await exec_a.post(
                "/api/v1/chat/sessions",
                json={"title": "after revoke", "executionTarget": {"mode": "node", "nodeId": node_b}},
            )
            assert revoked_chat.status_code == 404
            assert revoked_chat.json()["code"] == "node_not_found"

            tok = await manager.post("/api/v1/nodes/tokens", json={"label": "managed-node"})
            assert tok.status_code == 200
            reg = await anon.post(
                "/api/v1/nodes/register",
                json={"registrationToken": tok.json()["registrationToken"], "name": "managed-host"},
            )
            assert reg.status_code == 200
            managed_id = reg.json()["nodeId"]
            assert (await manager.delete(f"/api/v1/nodes/{managed_id}")).status_code == 200

            # 5. Audit logs record GET /api/v1/nodes and node RPC failure/call events.
            with pytest.raises(ServiceError):
                await app.state.runtime.node_gateway.call_node(node_b, "fs.getcwd", tenant_id="t-1")
            node_logs = (await admin.get("/api/v1/security/oplogs?module=nodes")).json()["items"]
            assert any(item["path"] == "/api/v1/nodes" for item in node_logs)
            assert any(item["action"] == "node.fs.getcwd" for item in node_logs)
    finally:
        await app.state.runtime.stop()


@pytest.mark.asyncio
async def test_node_offline_filter_and_pg_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app(database_url=":memory:", require_auth=False)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        tok = (await client.post("/api/v1/nodes/tokens", json={"label": "offline-check"})).json()
        reg = (
            await client.post(
                "/api/v1/nodes/register",
                json={"registrationToken": tok["registrationToken"], "name": "linux-box", "osName": "posix"},
            )
        ).json()
        node_id = reg["nodeId"]

        all_nodes = (await client.get("/api/v1/nodes")).json()
        assert all_nodes["total"] == 1
        assert all_nodes["onlineCount"] == 0
        assert all_nodes["backend"] == "memory"
        assert all_nodes["items"][0]["nodeId"] == node_id
        assert all_nodes["items"][0]["status"] == "offline"

        only_online = (await client.get("/api/v1/nodes?online_only=true")).json()
        assert only_online["total"] == 0

        assert (await client.delete(f"/api/v1/nodes/{node_id}")).status_code == 200
        second_del = await client.delete(f"/api/v1/nodes/{node_id}")
        assert second_del.status_code == 404
        assert second_del.json()["code"] == "node_not_found"

    # Fail-closed when PostgreSQL is configured but unreachable.
    import wharttest_services.node_store as node_store_module
    import wharttest_services.persistence as persistence_module

    class _RefusingConn:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            raise ConnectionRefusedError("connection refused")

    monkeypatch.setattr(persistence_module, "PostgresWireConnection", _RefusingConn)
    monkeypatch.setattr(node_store_module, "PostgresWireConnection", _RefusingConn)
    pg_down_app = create_app(database_url="postgresql://wharttest:wharttest@127.0.0.1:1/wharttest", require_auth=False)
    async with AsyncClient(transport=ASGITransport(app=pg_down_app), base_url="http://test") as client:
        health = (await client.get("/api/health")).json()
        assert health["nodes"]["backend"] == "postgresql"
        list_resp = await client.get("/api/v1/nodes")
        assert list_resp.status_code == 503
        assert list_resp.json()["code"] == "node_store_unavailable"

        tok2 = (await client.post("/api/v1/nodes/tokens", json={"label": "pg-down"})).json()
        reg_fail = await client.post(
            "/api/v1/nodes/register",
            json={"registrationToken": tok2["registrationToken"], "name": "will-not-drop"},
        )
        assert reg_fail.status_code == 503
        assert reg_fail.json()["code"] == "node_store_unavailable"


@pytest.mark.asyncio
async def test_node_persists_across_restart_in_postgres(postgres_test_dsn: str) -> None:
    from wharttest_server.runtime import PlatformRuntime

    first = PlatformRuntime(database_url=postgres_test_dsn)
    app1 = create_app(first, require_auth=False)
    async with AsyncClient(transport=ASGITransport(app=app1), base_url="http://test") as client:
        health = (await client.get("/api/health")).json()
        assert health["nodes"]["backend"] == "postgresql"
        tok = (await client.post("/api/v1/nodes/tokens", json={"label": "pg-win"})).json()
        reg = (
            await client.post(
                "/api/v1/nodes/register",
                json={
                    "registrationToken": tok["registrationToken"],
                    "name": "win-persisted",
                    "osName": "nt",
                    "distro": "Windows 11",
                    "arch": "amd64",
                },
            )
        ).json()
        node_id = reg["nodeId"]
        node_token = reg["nodeToken"]
    await first.stop()

    second = PlatformRuntime(database_url=postgres_test_dsn)
    app2 = create_app(second, require_auth=False)
    async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as client:
        listed = (await client.get("/api/v1/nodes")).json()
        assert listed["backend"] == "postgresql"
        assert listed["total"] == 1
        assert listed["items"][0]["nodeId"] == node_id
        assert listed["items"][0]["name"] == "win-persisted"
        assert listed["items"][0]["status"] == "offline"
        cred = await second.node_gateway.verify_node_token_async(node_token)
        assert cred.node_id == node_id
        assert (await client.delete(f"/api/v1/nodes/{node_id}")).status_code == 200
        assert (await client.get("/api/v1/nodes")).json()["total"] == 0
    await second.stop()


@pytest.mark.asyncio
async def test_windows_powershell_falls_back_from_broken_or_missing_pwsh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import base64
    from dataclasses import dataclass

    from agentscope.tool import PowerShell
    from wharttest_ai import node_backend
    from wharttest_ai.node_backend import NodeTunnelBackend, build_node_execution_tools
    from wharttest_contracts import ServiceError

    # WHTEST-1172：node_offline 在后端层会按默认次数重试；本用例验证的是错误契约
    # （offline/timeout/rpc_error 照常抛出、不被吞成 127），把退避清零保持单测瞬时完成。
    monkeypatch.setattr(node_backend, "NODE_RPC_RETRY_DELAYS", ())

    @dataclass
    class _StubLiveNode:
        node_id: str
        name: str
        os_name: str
        workdir: str
        shells: list[str]
        read_only: bool = False
        distro: str = "Windows"
        arch: str = "amd64"

        def to_public_dict(self) -> dict[str, Any]:
            return {
                "nodeId": self.node_id,
                "name": self.name,
                "osName": self.os_name,
                "workdir": self.workdir,
                "shells": list(self.shells),
                "readOnly": self.read_only,
                "distro": self.distro,
                "arch": self.arch,
            }

    class _StubGateway:
        def __init__(self, shells: list[str], *, fail_pwsh: bool = True) -> None:
            self._node = _StubLiveNode(
                node_id="node-win-fallback",
                name="win-host",
                os_name="nt",
                workdir=r"\\wsl.localhost\Ubuntu\home\user\project",
                shells=shells,
            )
            self.fail_pwsh = fail_pwsh
            self.commands: list[list[str]] = []
            self.forced_error: ServiceError | None = None

        def resolve_node(self, **_kwargs: Any) -> _StubLiveNode:
            return self._node

        async def call_node(
            self,
            node_id: str,
            method: str,
            params: dict[str, Any] | None = None,
            **_kwargs: Any,
        ) -> dict[str, Any]:
            assert node_id == self._node.node_id
            assert method == "exec.run"
            if self.forced_error is not None:
                raise self.forced_error
            cmd = list((params or {}).get("command") or [])
            self.commands.append(cmd)
            exe = cmd[0].lower()
            if exe == "pwsh" and self.fail_pwsh:
                raise ServiceError(
                    "node_exec_error",
                    'start command "pwsh": fork/exec C:\\Users\\duan\\AppData\\Local\\Microsoft\\WindowsApps\\pwsh.exe: The directory name is invalid.',
                    http_status=502,
                )
            stdout_text = "WIN_PS_51_OK" if "-EncodedCommand" in cmd else ""
            return {
                "exitCode": 0,
                "stdoutB64": base64.b64encode(stdout_text.encode("utf-8")).decode("ascii"),
                "stderrB64": "",
            }

    # 1. Windows Store pwsh fails on UNC workdir -> PowerShell tool automatically falls back to powershell.exe.
    gw_broken_pwsh = _StubGateway(["pwsh", "powershell", "cmd"], fail_pwsh=True)
    tools_1, _, _ = build_node_execution_tools(
        node_gateway=gw_broken_pwsh,
        node_id="node-win-fallback",
        tenant_id="t-1",
        approval_config={},
        user_id="u-1",
    )
    ps_wrapper_1 = next(t for t in tools_1 if t.name == "PowerShell")
    chunks_1 = [c async for c in ps_wrapper_1._inner.call(command="Write-Output WIN_PS_51_OK")]
    assert chunks_1[-1].content[0].text == "WIN_PS_51_OK"
    assert [c[0] for c in gw_broken_pwsh.commands] == ["pwsh", "powershell.exe", "powershell.exe"]

    # 2. Host has ONLY built-in PowerShell 5.1 (no pwsh) -> skips pwsh RPC completely and runs powershell.exe directly.
    gw_no_pwsh = _StubGateway(["powershell", "cmd"], fail_pwsh=False)
    tools_2, _, _ = build_node_execution_tools(
        node_gateway=gw_no_pwsh,
        node_id="node-win-fallback",
        tenant_id="t-1",
        approval_config={},
        user_id="u-1",
    )
    ps_wrapper_2 = next(t for t in tools_2 if t.name == "PowerShell")
    assert isinstance(ps_wrapper_2._inner, PowerShell)
    chunks_2 = [c async for c in ps_wrapper_2._inner.call(command="Write-Output WIN_PS_51_OK")]
    assert chunks_2[-1].content[0].text == "WIN_PS_51_OK"
    assert [c[0] for c in gw_no_pwsh.commands] == ["powershell.exe", "powershell.exe"]
    assert all(c[0].lower() != "pwsh" for c in gw_no_pwsh.commands)

    # 3. Policy denial, offline, and RPC timeout errors MUST still raise ServiceError (never swallowed as 127).
    backend = NodeTunnelBackend(
        node_gateway=gw_broken_pwsh,
        node_id="node-win-fallback",
        tenant_id="t-1",
        os_name="nt",
        workdir=r"\\wsl.localhost\Ubuntu\home\user\project",
        shells=["pwsh", "powershell"],
    )
    for err_code, status in (
        ("node_policy_denied", 403),
        ("node_offline", 503),
        ("node_rpc_timeout", 504),
        ("node_rpc_error", 502),
    ):
        gw_broken_pwsh.forced_error = ServiceError(err_code, f"err:{err_code}", http_status=status)
        with pytest.raises(ServiceError) as exc_info:
            await backend.exec_shell(["powershell.exe", "-Command", "exit 0"])
        assert exc_info.value.code == err_code


@pytest.mark.asyncio
async def test_node_rpc_error_not_swallowed_as_127_and_no_silent_fallback() -> None:
    """WHTEST-1017：node_rpc_error 必须抛出 ServiceError（而非吞成 exit 127），
    PowerShell 工具如实呈现节点 RPC 故障，不做静默 powershell.exe 回退重试。"""
    from dataclasses import dataclass, field

    from agentscope.message import ToolResultState
    from wharttest_ai.node_backend import NodeTunnelBackend, build_node_execution_tools
    from wharttest_contracts import ServiceError

    @dataclass
    class _Node:
        node_id: str = "node-rpc-err"
        name: str = "win-rpc"
        os_name: str = "nt"
        workdir: str = r"C:\work"
        shells: list[str] = field(default_factory=lambda: ["pwsh", "powershell"])
        read_only: bool = False
        distro: str = "Windows"
        arch: str = "amd64"

        def to_public_dict(self) -> dict[str, Any]:
            return {
                "nodeId": self.node_id,
                "name": self.name,
                "osName": self.os_name,
                "workdir": self.workdir,
                "shells": list(self.shells),
                "readOnly": self.read_only,
                "distro": self.distro,
                "arch": self.arch,
            }

    class _Gw:
        def __init__(self) -> None:
            self.commands: list[list[str]] = []
            self._node = _Node()

        def resolve_node(self, **_kwargs: Any) -> _Node:
            return self._node

        async def call_node(
            self, node_id: str, method: str, params: dict[str, Any] | None = None, **_kwargs: Any
        ) -> dict[str, Any]:
            assert method == "exec.run"
            self.commands.append(list((params or {}).get("command") or []))
            raise ServiceError("node_rpc_error", "节点 RPC 故障：响应异常", http_status=502)

    # 1. 后端 exec_shell 对 node_rpc_error 直接抛出，不映射成 127。
    gw = _Gw()
    backend = NodeTunnelBackend(
        node_gateway=gw,
        node_id="node-rpc-err",
        tenant_id="t-1",
        os_name="nt",
        workdir=r"C:\work",
        shells=["pwsh", "powershell"],
    )
    with pytest.raises(ServiceError) as exc_info:
        await backend.exec_shell(["pwsh", "-Command", "exit 0"])
    assert exc_info.value.code == "node_rpc_error"

    # 2. PowerShell 工具如实呈现 RPC 故障：只尝试首个候选（pwsh），不静默回退 powershell.exe 重试。
    gw2 = _Gw()
    tools, _, _ = build_node_execution_tools(
        node_gateway=gw2,
        node_id="node-rpc-err",
        tenant_id="t-1",
        approval_config={},
        user_id="u-1",
    )
    ps_wrapper = next(t for t in tools if t.name == "PowerShell")
    chunks = [c async for c in ps_wrapper._inner.call(command="Write-Output hi")]
    last = chunks[-1]
    assert last.state == ToolResultState.ERROR
    assert "节点 RPC 故障" in last.content[0].text
    assert [c[0] for c in gw2.commands] == ["pwsh"]
