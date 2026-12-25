"""Regression tests for dashboard scoping, per-user active project isolation, AI policy, and governance fixes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from agentscope.mcp import HttpMCPConfig
from agentscope.message import ToolCallBlock
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel
from wharttest_ai import (
    PLATFORM_TOOL_REGISTRY,
    build_sop_lookup_tool,
    build_sop_reference_prompt,
    define_tool,
    get_platform_tool_owner,
    register_platform_tool,
)
from wharttest_ai.mcp_bridge import WHartTestMCPClient, resolve_mcp_server_policy
from wharttest_ai.sop import SopLookupInput
from wharttest_ai.toolkit_bridge import build_agent_toolkit
from wharttest_ai.tools import platform_tool_bus
from wharttest_contracts import (
    CreateSessionInput,
    ProjectMemberAddRequest,
    ProjectPolicy,
    ProjectUpdateRequest,
    ServiceError,
)
from wharttest_server.app import create_app
from wharttest_services.ai_gateway import CoreAiGatewayService
from wharttest_services.identity import (
    DEFAULT_ADMIN_USER_ID,
    RequestIdentityContext,
    bind_request_context,
    reset_request_context,
)
from wharttest_services.notifications.catalog import EVENTS, ROUTE_BINDINGS

from tests.test_local_plugin_install import _make_zip

PWD = "AuditPass#2026"


class _EchoArgs(BaseModel):
    value: str = "ok"


def _client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _find_session(chat_svc: Any, session_id: str) -> dict[str, Any]:
    return next(s for s in chat_svc._sessions if s.get("id") == session_id)


async def _login(client: AsyncClient, email: str, password: str = PWD) -> dict[str, Any]:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _root_org_name(client: AsyncClient) -> str:
    orgs = (await client.get("/api/v1/organizations")).json()["items"]
    return str(next(o for o in orgs if o.get("isRoot"))["name"])


async def _setup_role_and_user(
    admin: AsyncClient,
    *,
    role_code: str,
    permissions: list[str],
    email: str,
    display_name: str,
    org_name: str,
) -> dict[str, Any]:
    role_resp = await admin.post(
        "/api/v1/roles",
        json={
            "name": role_code,
            "code": role_code,
            "dataScope": "本项目",
            "permissions": permissions,
            "assignable": True,
        },
    )
    assert role_resp.status_code == 200, role_resp.text
    role_id = str(role_resp.json()["id"])

    invite_resp = await admin.post(
        "/api/v1/users/invite",
        json={
            "email": email,
            "displayName": display_name,
            "role": role_id,
            "orgName": org_name,
            "initialPassword": PWD,
        },
    )
    assert invite_resp.status_code == 200, invite_resp.text
    return invite_resp.json()


def _install_mock_llm_response(app: Any, reply: str = "done") -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append({"url": str(request.url), "headers": dict(request.headers)})
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-audit",
                "object": "chat.completion",
                "created": 1,
                "model": "gpt-audit",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": reply},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
            },
        )

    app.state.runtime.agent_runner._http_client_factory = lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(_handler)
    )
    return seen


def _make_t2_service_and_route_zip(plugin_id: str) -> bytes:
    short = plugin_id.split(".")[-1]
    manifest = f"""manifestVersion: 1
id: {plugin_id}
name: Policy Probe T2
version: 1.0.0
apiVersion: "1.x"
kind: ui
tier: T2
distribution: binary
permissions:
  - project.view
data:
  class: none
client:
  runtime: iframe
  entry: index.html
  sdk: "^2.0"
  slots:
    - slot: page.route
      id: {short}.page
      label: Probe Page
      path: /{short}-page
      contract: page.route@1
provides:
  - probe.service
"""
    return _make_zip(
        {
            "wharttest.plugin.yaml": manifest,
            "index.html": "<!doctype html><html><body>probe</body></html>",
        }
    )


@pytest.mark.asyncio
async def test_dashboard_overview_scopes_sessions_org_and_telemetry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=True)
    rt = app.state.runtime
    rt.core.chat._sessions.clear()

    async with _client(app) as admin, _client(app) as alpha_client:
        await _login(admin, "admin@admin.com", "123456")
        root_org = await _root_org_name(admin)
        alpha = await _setup_role_and_user(
            admin,
            role_code="viewer_dash",
            permissions=["project.view"],
            email="alpha-dash@example.com",
            display_name="Alpha Dash",
            org_name=root_org,
        )
        beta = await _setup_role_and_user(
            admin,
            role_code="viewer_dash_b",
            permissions=["project.view"],
            email="beta-dash@example.com",
            display_name="Beta Dash",
            org_name=root_org,
        )

        m1 = rt.core.ai_gateway.save_model(
            {
                "id": "m-alpha",
                "name": "Alpha Model",
                "provider": "OpenAI",
                "baseUrl": "https://api.example.com/v1",
                "apiKey": "sk-alpha",
                "modelId": "alpha-1",
                "enabled": True,
                "isDefault": True,
            }
        )
        m2 = rt.core.ai_gateway.save_model(
            {
                "id": "m-secret",
                "name": "Admin Secret Model",
                "provider": "OpenAI",
                "baseUrl": "https://api.example.com/v1",
                "apiKey": "sk-secret",
                "modelId": "secret-1",
                "enabled": True,
                "isDefault": False,
            }
        )
        rt.core.ai_gateway.record_module_call(
            "llm_chat",
            model_name=m2["name"],
            input_tokens=500,
            output_tokens=200,
            cache_read_tokens=50,
            total_tokens=700,
        )
        rt.core.ai_gateway.record_tool_rule_call(["wharttest__secret_tool"])

        p1_resp = await admin.post(
            "/api/v1/projects",
            json={
                "name": "Alpha Project",
                "key": "alpha-proj",
                "members": [{"name": alpha["displayName"], "userId": alpha["id"], "owner": True}],
                "policy": {
                    "models": {"mode": "custom", "allowedModelIds": [m1["id"]], "defaultModelId": m1["id"]},
                    "mcp": {"mode": "custom", "serverRules": {}},
                    "skills": {"mode": "custom", "allowedSkillIds": []},
                    "plugins": {"mode": "custom", "pluginRules": {}},
                },
            },
        )
        assert p1_resp.status_code == 200, p1_resp.text
        p2_resp = await admin.post(
            "/api/v1/projects",
            json={
                "name": "Beta Project",
                "key": "beta-proj",
                "members": [{"name": beta["displayName"], "userId": beta["id"], "owner": True}],
            },
        )
        assert p2_resp.status_code == 200, p2_resp.text

        # Seed sessions belonging to different users & projects, including empty title/updatedAt.
        s_alpha = rt.core.chat.create_session(
            {"title": ""},
            owner_user_id=alpha["id"],
            project_id="alpha-proj",
        )
        _find_session(rt.core.chat, s_alpha["id"])["title"] = ""
        _find_session(rt.core.chat, s_alpha["id"])["updatedAt"] = ""
        rt.core.chat.create_session(
            {"title": "Beta Confidential Chat"},
            owner_user_id=beta["id"],
            project_id="beta-proj",
        )
        rt.core.chat.create_session(
            {"title": "Admin Confidential Chat"},
            owner_user_id=DEFAULT_ADMIN_USER_ID,
            project_id="beta-proj",
        )

        await _login(alpha_client, "alpha-dash@example.com")
        assert (await alpha_client.post("/api/v1/projects/alpha-proj/select")).status_code == 200

        alpha_ov = await alpha_client.get("/api/v1/dashboard/overview")
        assert alpha_ov.status_code == 200, alpha_ov.text
        data = alpha_ov.json()

        assert data["organization"] is None
        assert data["nodes"] is None
        assert data["notifications"] is None
        assert data["oplogs"] is None
        assert data["sops"]["total"] >= 1
        assert [p["id"] for p in data["recentProjects"]] == ["alpha-proj"]
        assert data["projects"]["currentName"] == "Alpha Project"
        assert [s["id"] for s in data["recentSessions"]] == [s_alpha["id"]]
        assert data["recentSessions"][0]["title"] == ""
        assert data["recentSessions"][0]["updatedAt"] == ""
        assert data["ai"]["modelsTotal"] == 1
        assert data["ai"]["modelUsage"] == []
        assert data["tokens"]["total"] == 0
        assert data["toolCalls"]["total"] == 0
        assert data["tools"]["mcpAvgLatencyMs"] is None
        assert data["ai"]["sessions"] == 1

        # Admin still receives full organization & operational summaries (using real tenant counts).
        admin_ov = await admin.get("/api/v1/dashboard/overview")
        assert admin_ov.status_code == 200
        admin_body = admin_ov.json()
        admin_org = admin_body["organization"]
        assert admin_org is not None
        assert admin_org["usersTotal"] == len(
            [u for u in rt.core.identity._users.values() if u.get("tenantId") == rt.core.identity.current_tenant_id]
        )
        assert admin_body["nodes"] == {
            "total": 0,
            "online": 0,
            "offline": 0,
            "readOnly": 0,
            "public": 0,
            "private": 0,
            "projectAllowed": 0,
        }
        assert admin_body["notifications"] is not None
        assert admin_body["notifications"]["channelsTotal"] >= 1
        assert admin_body["oplogs"] is not None
        assert admin_body["oplogs"]["total24h"] >= 0
        assert admin_body["sops"]["total"] >= 1
        assert admin_body["sops"]["stepsTotal"] >= 1


@pytest.mark.asyncio
async def test_dashboard_overview_operational_metrics_rbac_and_project_node_allowlist(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """仪表盘扩展指标严格遵循 RBAC 与项目节点白名单：
    - 管理员可见全租户节点 / 通知 / 近 24h 操作日志（含失败计数）/ 流程 SOP；
    - 仅持有 node.exec 的成员只统计当前项目白名单内节点，且 notifications / oplogs 为 None；
    - 仅持有 oplog.read 的成员只见操作日志统计，不泄露节点与通知数据。
    """
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=True)
    rt = app.state.runtime

    async with _client(app) as admin, _client(app) as exec_client, _client(app) as log_client:
        await _login(admin, "admin@admin.com", "123456")
        root_org = await _root_org_name(admin)
        exec_user = await _setup_role_and_user(
            admin,
            role_code="node_exec_viewer",
            permissions=["project.view", "node.exec"],
            email="node-exec@example.com",
            display_name="Node Exec Viewer",
            org_name=root_org,
        )
        await _setup_role_and_user(
            admin,
            role_code="oplog_only_viewer",
            permissions=["project.view", "oplog.read"],
            email="oplog-only@example.com",
            display_name="Oplog Only Viewer",
            org_name=root_org,
        )

        # 注册两个执行节点（均离线），只把第一个放进项目白名单
        tok1 = (await admin.post("/api/v1/nodes/tokens", json={"name": "Node A"})).json()["registrationToken"]
        reg1 = (
            await admin.post(
                "/api/v1/nodes/register",
                json={"registrationToken": tok1, "name": "Node A", "os": "linux", "arch": "amd64"},
            )
        ).json()
        tok2 = (await admin.post("/api/v1/nodes/tokens", json={"name": "Node B"})).json()["registrationToken"]
        reg2 = (
            await admin.post(
                "/api/v1/nodes/register",
                json={"registrationToken": tok2, "name": "Node B", "os": "linux", "arch": "amd64"},
            )
        ).json()
        node_a_id = reg1["nodeId"]
        node_b_id = reg2["nodeId"]
        assert node_a_id and node_b_id

        # 写入成功与失败操作日志各一条（租户内）
        tenant_id = rt.core.identity.current_tenant_id
        rt.core.oplogs.record(
            tenant_id=tenant_id,
            actor="u-admin",
            actor_name="Admin",
            module="system",
            action="dashboard.test.ok",
            path="/api/v1/test/ok",
            status="success",
            status_code=200,
        )
        rt.core.oplogs.record(
            tenant_id=tenant_id,
            actor="u-admin",
            actor_name="Admin",
            module="system",
            action="dashboard.test.fail",
            path="/api/v1/test/fail",
            status="failure",
            status_code=500,
        )

        # 创建一个项目，仅允许 Node A，并把 exec_user 加为成员
        proj_resp = await admin.post(
            "/api/v1/projects",
            json={
                "name": "Scoped Node Project",
                "key": "scoped-node-proj",
                "members": [{"name": exec_user["displayName"], "role": "成员"}],
                "policy": {"nodes": {"allowedNodeIds": [node_a_id]}},
            },
        )
        assert proj_resp.status_code == 200, proj_resp.text
        proj_id = proj_resp.json()["id"]
        assert (await admin.post(f"/api/v1/projects/{proj_id}/select")).status_code == 200

        # 管理员看到全租户 2 个公共节点以及失败操作日志 >= 1
        admin_data = (await admin.get("/api/v1/dashboard/overview")).json()
        assert admin_data["nodes"] == {
            "total": 2,
            "online": 0,
            "offline": 2,
            "readOnly": 0,
            "public": 2,
            "private": 0,
            "projectAllowed": 2,
        }
        assert admin_data["oplogs"]["total24h"] >= 2
        assert admin_data["oplogs"]["failed24h"] >= 1
        assert admin_data["notifications"]["channelsTotal"] >= 1
        assert admin_data["sops"]["total"] >= 1

        # 仅持 node.exec 的成员同样看到可见的 2 个公共节点（无需项目绑定），且无通知/日志数据
        await _login(exec_client, "node-exec@example.com")
        assert (await exec_client.post(f"/api/v1/projects/{proj_id}/select")).status_code == 200
        exec_data = (await exec_client.get("/api/v1/dashboard/overview")).json()
        assert exec_data["nodes"] == {
            "total": 2,
            "online": 0,
            "offline": 2,
            "readOnly": 0,
            "public": 2,
            "private": 0,
            "projectAllowed": 2,
        }
        assert exec_data["notifications"] is None
        assert exec_data["oplogs"] is None

        # 仅持 oplog.read 的成员只见操作日志统计，不泄露节点与通知数据
        await _login(log_client, "oplog-only@example.com")
        log_data = (await log_client.get("/api/v1/dashboard/overview")).json()
        assert log_data["nodes"] is None
        assert log_data["notifications"] is None
        assert log_data["oplogs"]["total24h"] >= 2
        assert log_data["oplogs"]["failed24h"] >= 1


@pytest.mark.asyncio
async def test_per_user_current_project_isolation_and_delete_cleanup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=True)
    rt = app.state.runtime

    async with _client(app) as admin, _client(app) as alpha_client, _client(app) as beta_client:
        await _login(admin, "admin@admin.com", "123456")
        root_org = await _root_org_name(admin)
        alpha = await _setup_role_and_user(
            admin,
            role_code="iso_user",
            permissions=["project.view"],
            email="iso-alpha@example.com",
            display_name="Iso Alpha",
            org_name=root_org,
        )
        beta = await _setup_role_and_user(
            admin,
            role_code="iso_user_b",
            permissions=["project.view"],
            email="iso-beta@example.com",
            display_name="Iso Beta",
            org_name=root_org,
        )

        assert (
            await admin.post(
                "/api/v1/projects",
                json={
                    "name": "Proj A",
                    "key": "proj-a",
                    "members": [{"name": alpha["displayName"], "userId": alpha["id"], "owner": True}],
                },
            )
        ).status_code == 200
        assert (
            await admin.post(
                "/api/v1/projects",
                json={
                    "name": "Proj B",
                    "key": "proj-b",
                    "members": [{"name": beta["displayName"], "userId": beta["id"], "owner": True}],
                },
            )
        ).status_code == 200

        await _login(alpha_client, "iso-alpha@example.com")
        await _login(beta_client, "iso-beta@example.com")

        assert (await alpha_client.post("/api/v1/projects/proj-a/select")).status_code == 200
        assert (await beta_client.post("/api/v1/projects/proj-b/select")).status_code == 200

        a_list = (await alpha_client.get("/api/v1/projects")).json()
        b_list = (await beta_client.get("/api/v1/projects")).json()
        assert a_list["currentProjectId"] == "proj-a"
        assert b_list["currentProjectId"] == "proj-b"

        # Explain scopes project by active request identity too.
        tok_a = bind_request_context(
            RequestIdentityContext(
                user_id=alpha["id"],
                role="iso_user",
                display_name=alpha["displayName"],
                email=alpha["email"],
                tenant_id=rt.core.identity.current_tenant_id,
            )
        )
        try:
            assert rt.effective_project_id() == "proj-a"
            explain_a = rt.explain()
            assert isinstance(explain_a, dict)
        finally:
            reset_request_context(tok_a)

        # Deleting proj-b clears beta's active project without touching alpha's.
        assert (await admin.delete("/api/v1/projects/proj-b")).status_code == 200
        assert (await alpha_client.get("/api/v1/projects")).json()["currentProjectId"] == "proj-a"
        assert (await beta_client.get("/api/v1/projects")).json()["currentProjectId"] in ("", None)


@pytest.mark.asyncio
async def test_chat_session_project_binding_sse_priming_and_approval_resume(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=True)
    rt = app.state.runtime
    _install_mock_llm_response(app)

    async with _client(app) as admin, _client(app) as alpha_client:
        await _login(admin, "admin@admin.com", "123456")
        root_org = await _root_org_name(admin)
        alpha = await _setup_role_and_user(
            admin,
            role_code="chat_bound",
            permissions=["project.view", "approval.decide"],
            email="chat-bound@example.com",
            display_name="Chat Bound",
            org_name=root_org,
        )

        m1 = rt.core.ai_gateway.save_model(
            {
                "id": "m-one",
                "name": "Model One",
                "provider": "OpenAI",
                "baseUrl": "https://api.example.com/v1",
                "apiKey": "sk-one",
                "modelId": "gpt-one",
                "enabled": True,
                "isDefault": True,
            }
        )
        m2 = rt.core.ai_gateway.save_model(
            {
                "id": "m-two",
                "name": "Model Two",
                "provider": "OpenAI",
                "baseUrl": "https://api.example.com/v1",
                "apiKey": "sk-two",
                "modelId": "gpt-two",
                "enabled": True,
                "isDefault": False,
            }
        )

        assert (
            await admin.post(
                "/api/v1/projects",
                json={
                    "name": "Proj One",
                    "key": "proj-one",
                    "members": [{"name": alpha["displayName"], "userId": alpha["id"], "owner": True}],
                    "policy": {"models": {"mode": "custom", "allowedModelIds": [m1["id"]], "defaultModelId": m1["id"]}},
                },
            )
        ).status_code == 200
        assert (
            await admin.post(
                "/api/v1/projects",
                json={
                    "name": "Proj Two",
                    "key": "proj-two",
                    "members": [{"name": alpha["displayName"], "userId": alpha["id"], "owner": True}],
                    "policy": {"models": {"mode": "custom", "allowedModelIds": [m2["id"]], "defaultModelId": m2["id"]}},
                },
            )
        ).status_code == 200
        assert (
            await admin.post(
                "/api/v1/projects",
                json={"name": "Hidden Proj", "key": "proj-hidden"},
            )
        ).status_code == 200

        await _login(alpha_client, "chat-bound@example.com")
        assert (await alpha_client.post("/api/v1/projects/proj-one/select")).status_code == 200

        # Non-member explicit project_id on /api/v1/ai/models returns 404.
        idor_models = await alpha_client.get(
            "/api/v1/ai/models",
            params={"project_scope": "true", "project_id": "proj-hidden"},
        )
        assert idor_models.status_code == 404

        s1_resp = await alpha_client.post("/api/v1/chat/sessions", json={"title": "Bound to P1"})
        assert s1_resp.status_code == 200
        s1_id = s1_resp.json()["id"]
        assert _find_session(rt.core.chat, s1_id)["projectId"] == "proj-one"

        # Switch alpha to proj-two; s1 must still enforce proj-one's model whitelist!
        assert (await alpha_client.post("/api/v1/projects/proj-two/select")).status_code == 200

        denied_sync = await alpha_client.post(
            f"/api/v1/chat/sessions/{s1_id}/messages",
            json={"content": "hello", "model": m2["id"]},
        )
        assert denied_sync.status_code == 403
        assert denied_sync.json()["code"] == "model_not_allowed_in_project"

        # SSE route primes before StreamingResponse -> returns HTTP 403, not 200 SSE!
        denied_stream = await alpha_client.post(
            f"/api/v1/chat/sessions/{s1_id}/messages/stream",
            json={"content": "hello", "model": m2["id"], "sopMode": True},
        )
        assert denied_stream.status_code == 403
        assert denied_stream.json()["code"] == "model_not_allowed_in_project"
        assert _find_session(rt.core.chat, s1_id).get("sopMode") is not True

        # Empty auto-session rejected before creating orphan session.
        count_before = len(rt.core.chat._sessions)
        empty_auto = await alpha_client.post(
            "/api/v1/chat/sessions/auto/messages/stream",
            json={"content": "   ", "model": m2["id"]},
        )
        assert empty_auto.status_code == 400
        assert len(rt.core.chat._sessions) == count_before

        # Park an approval in an active runner session on s1 with model m1, then revoke m1 from proj-one!
        await alpha_client.post("/api/v1/projects/proj-one/select")
        _find_session(rt.core.chat, s1_id)["model"] = m1["name"]
        ag_sess = await rt.agent_runner.create_session(
            CreateSessionInput(
                tenant_id=rt.core.identity.current_tenant_id,
                project_id="proj-one",
                metadata={"modelConfig": {"id": m1["id"], "name": m1["name"]}},
            )
        )
        _find_session(rt.core.chat, s1_id)["nativeSessionId"] = ag_sess.native_session_id
        from wharttest_ai.runtime import PendingApproval

        req_id = "req-revoked-policy"
        ag_sess._pending_approvals[req_id] = PendingApproval(
            request_id=req_id,
            reply_id="reply-1",
            tool_call=ToolCallBlock(type="tool_call", id="tc-1", name="wharttest__demo_write", input="{}"),
            display_name="Demo Write",
            arguments={},
        )
        rt.agent_runner._approval_to_session[req_id] = ag_sess.native_session_id
        _find_session(rt.core.chat, s1_id)["messages"].append(
            {
                "id": "m-pending",
                "role": "assistant",
                "content": "",
                "toolCalls": [
                    {
                        "id": "tc-1",
                        "approvalId": req_id,
                        "name": "Demo Write",
                        "toolName": "wharttest__demo_write",
                        "status": "waiting_approval",
                    }
                ],
            }
        )

        # Tighten proj-one to disallow m1, then resume -> must reject 403 on both sync & stream!
        assert (
            await admin.put(
                "/api/v1/projects/proj-one/policy",
                json={"models": {"mode": "custom", "allowedModelIds": [m2["id"]], "defaultModelId": m2["id"]}},
            )
        ).status_code == 200

        res_stream = await alpha_client.post(
            f"/api/v1/chat/sessions/{s1_id}/approvals/{req_id}/stream",
            json={"decision": "allow"},
        )
        assert res_stream.status_code == 403
        assert res_stream.json()["code"] == "model_not_allowed_in_project"

        res_sync = await alpha_client.post(
            f"/api/v1/chat/sessions/{s1_id}/approvals/{req_id}",
            json={"decision": "allow"},
        )
        assert res_sync.status_code == 403
        assert res_sync.json()["code"] == "model_not_allowed_in_project"

        # Removing alpha from proj-one blocks stream/approval execution on s1 (404) even if alpha has proj-two!
        assert (
            await admin.put(
                "/api/v1/projects/proj-one/members",
                json={"items": [{"name": "duan", "userId": DEFAULT_ADMIN_USER_ID, "owner": True}]},
            )
        ).status_code == 200
        revoked_stream = await alpha_client.post(
            f"/api/v1/chat/sessions/{s1_id}/messages/stream",
            json={"content": "hello"},
        )
        assert revoked_stream.status_code == 404
        revoked_approval = await alpha_client.post(
            f"/api/v1/chat/sessions/{s1_id}/approvals/{req_id}",
            json={"decision": "allow"},
        )
        assert revoked_approval.status_code == 404


@pytest.mark.asyncio
async def test_ai_gateway_plugin_tools_mcp_client_and_endpoint_auth_guards(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    PLATFORM_TOOL_REGISTRY.clear()
    try:
        read_tool = define_tool(
            domain="audit",
            action="read_info",
            description="Read info",
            input_model=_EchoArgs,
            handler=lambda a: a.value,
            mode="读",
        )
        write_tool = define_tool(
            domain="audit",
            action="write_info",
            description="Write info",
            input_model=_EchoArgs,
            handler=lambda a: a.value,
            mode="写",
        )
        register_platform_tool(read_tool, owner="com.acme.toolplug")
        register_platform_tool(write_tool, owner="com.acme.toolplug")
        assert get_platform_tool_owner(read_tool.name) == "com.acme.toolplug"

        # Deny hides both plugin-owned tools; readonly keeps only read tool.
        deny_policy = {"plugins": {"mode": "custom", "pluginRules": {"com.acme.toolplug": {"enabled": False, "access": "full"}}}}
        ro_policy = {"plugins": {"mode": "custom", "pluginRules": {"com.acme.toolplug": {"enabled": True, "access": "readonly"}}}}

        bus = platform_tool_bus()
        tk_deny = build_agent_toolkit(tool_bus=bus, project_policy=deny_policy)
        deny_names = set(tk_deny.tool_meta.keys())
        assert read_tool.name not in deny_names
        assert write_tool.name not in deny_names

        tk_ro = build_agent_toolkit(tool_bus=bus, project_policy=ro_policy)
        ro_names = set(tk_ro.tool_meta.keys())
        assert read_tool.name in ro_names
        assert write_tool.name not in ro_names

        # 流程 SOP 改为「参考 / 地图」模式：SOP 只注入提示与只读 lookup 工具，不再有独立的步骤工具箱；
        # 单智能体工具箱的项目策略由上面的 build_agent_toolkit 断言覆盖。
        # WHTEST-2473：命中回调带 adopted 标志，仅读取不算参考。
        sop_hits: list[tuple[str, bool]] = []
        lookup_tool = build_sop_lookup_tool(
            lambda sid: (
                {"id": sid, "name": "只读策略验证", "description": "", "instructions": "", "steps": [
                    {"id": "s1", "subject": "执行", "description": "d", "toolAccess": "full"}
                ]}
                if sid == "sop-ro-policy"
                else None
            ),
            on_matched=lambda sop_id, adopted: sop_hits.append((sop_id, adopted)),
        )[0]
        lookup_text = await lookup_tool.handler(SopLookupInput(sopId="sop-ro-policy"))
        assert "## 参考流程：只读策略验证" in lookup_text
        assert "可使用完整工具" in lookup_text
        assert sop_hits == [("sop-ro-policy", False)]
        missing_text = await lookup_tool.handler(SopLookupInput(sopId="missing"))
        assert "未找到流程参考「missing」" in missing_text
        assert sop_hits == [("sop-ro-policy", False)]
        assert "建议使用只读工具" in build_sop_reference_prompt(
            "x", "", "", [{"subject": "s", "toolAccess": "readonly", "verifyCriteria": "c"}]
        )

        # WHartTestMCPClient.get_tool enforces enable_tools & toolMode=None allows all.
        assert resolve_mcp_server_policy("srv-1", {"mode": "custom", "serverRules": {"srv-1": {"enabled": True, "toolMode": None}}}) == (True, None)
        assert resolve_mcp_server_policy("srv-1", {"mode": "custom", "serverRules": {}}) == (False, None)
        mcp_client = WHartTestMCPClient(
            name="srv-1",
            is_stateful=False,
            transport_mode="HTTP",
            server_id="srv-1",
            display_server_name="srv-1",
            enable_tools=["allowed_tool"],
            mcp_config=HttpMCPConfig(url="https://mcp.example.com/mcp"),
        )
        with pytest.raises(PermissionError, match="not allowed"):
            await mcp_client.get_tool("disallowed_tool")

        # fetch_remote_models / test_model_connection must not leak stored apiKey when baseUrl changed.
        captured_headers: list[dict[str, str]] = []

        def _fake_http(request: httpx.Request) -> httpx.Response:
            captured_headers.append({"url": str(request.url), **dict(request.headers)})
            if str(request.url).endswith("/models"):
                return httpx.Response(200, json={"data": [{"id": "m-a"}]})
            return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

        orig_client = httpx.Client
        monkeypatch.setattr(
            httpx,
            "Client",
            lambda *a, **kw: orig_client(*a, **{**kw, "transport": httpx.MockTransport(_fake_http)}),
        )
        gw = CoreAiGatewayService()
        saved = gw.save_model(
            {
                "id": "m-cred",
                "name": "Cred Model",
                "provider": "OpenAI",
                "baseUrl": "https://trusted.example.com/v1",
                "apiKey": "sk-top-secret-value",
                "modelId": "gpt-trusted",
            }
        )
        # Matching URL may use stored apiKey; differing URL must NOT receive stored apiKey!
        gw.fetch_remote_models({"id": saved["id"], "baseUrl": "https://trusted.example.com/v1"})
        assert captured_headers[-1].get("authorization") == "Bearer sk-top-secret-value"

        # Differing baseUrl must NEVER receive the stored apiKey on fetch_remote_models or test_model_connection.
        gw.fetch_remote_models({"id": saved["id"], "baseUrl": "https://evil.example.com/v1"})
        assert "authorization" not in captured_headers[-1]
        assert "x-api-key" not in captured_headers[-1]
        try:
            gw.test_model_connection({"id": saved["id"], "baseUrl": "https://evil.example.com/v1", "modelId": "gpt-trusted"})
        except ServiceError:
            pass
        assert all(
            "sk-top-secret-value" not in str(h)
            for h in captured_headers
            if "evil.example.com" in h["url"]
        )

        # HTTP endpoint permission & MCP project-policy checks for non-manager user.
        app = create_app(require_auth=True)
        rt = app.state.runtime
        rt.core.ai_gateway.save_model(
            {
                "id": "m-http",
                "name": "Http Model",
                "provider": "OpenAI",
                "baseUrl": "https://api.example.com/v1",
                "apiKey": "sk-http",
                "modelId": "gpt-http",
            }
        )
        srv = rt.core.ai_gateway.add_external_mcp(
            {
                "name": "External MCP",
                "transport": "streamable_http",
                "url": "https://mcp.example.com/mcp",
                "enabled": True,
            }, user_id="u-admin", can_manage=True,
        )
        srv_id = str(srv["id"])
        rt.core.ai_gateway._external_mcp[srv_id]["tools"] = [
            {"name": "t_allow", "description": "Allow", "enabled": True},
            {"name": "t_deny", "description": "Deny", "enabled": True},
        ]
        srv_denied = rt.core.ai_gateway.add_external_mcp(
            {
                "name": "Denied MCP",
                "transport": "streamable_http",
                "url": "https://denied.mcp.example.com/mcp",
                "enabled": True,
                "tools": [{"name": "t_hidden", "description": "Hidden", "enabled": True}],
            }, user_id="u-admin", can_manage=True,
        )
        srv_denied_id = str(srv_denied["id"])

        async with _client(app) as admin, _client(app) as user_client:
            await _login(admin, "admin@admin.com", "123456")
            root_org = await _root_org_name(admin)
            user = await _setup_role_and_user(
                admin,
                role_code="plain_viewer",
                permissions=["project.view"],
                email="plain-viewer@example.com",
                display_name="Plain Viewer",
                org_name=root_org,
            )
            assert (
                await admin.post(
                    "/api/v1/projects",
                    json={
                        "name": "MCP Scoped",
                        "key": "mcp-scoped",
                        "members": [{"name": user["displayName"], "userId": user["id"], "owner": True}],
                        "policy": {
                            "mcp": {
                                "mode": "custom",
                                "serverRules": {
                                    srv_id: {
                                        "enabled": True,
                                        "toolMode": "allowlist",
                                        "allowedTools": ["t_allow"],
                                    }
                                },
                            }
                        },
                    },
                )
            ).status_code == 200

            await _login(user_client, "plain-viewer@example.com")
            await user_client.post("/api/v1/projects/mcp-scoped/select")

            for url, body in (
                ("/api/v1/ai/models/fetch-models", {"provider": "OpenAI", "baseUrl": "https://x.test/v1", "apiKey": "k"}),
                ("/api/v1/ai/models/test", {"provider": "OpenAI", "baseUrl": "https://x.test/v1", "apiKey": "k"}),
                ("/api/v1/ai/models/m-http/test", {}),
                (f"/api/v1/ai/mcp/external/{srv_denied_id}/test", {}),
            ):
                resp = await user_client.post(url, json=body)
                assert resp.status_code == 403, f"{url}: {resp.status_code} {resp.text}"

            # WHTEST-1076：外部 MCP 工具清单读收口 ai.mcp.manage，仅 project.view 一律 403
            # （项目策略 allowlist 的判定逻辑另由 resolve_mcp_server_policy 与运行期装配用例覆盖）。
            assert (await user_client.get(f"/api/v1/ai/mcp/external/{srv_denied_id}/tools")).status_code == 403
            assert (await user_client.get(f"/api/v1/ai/mcp/external/{srv_id}/tools")).status_code == 403

            refresh_resp = await user_client.get(
                f"/api/v1/ai/mcp/external/{srv_id}/tools",
                params={"refresh": "true"},
            )
            assert refresh_resp.status_code == 403
    finally:
        PLATFORM_TOOL_REGISTRY.clear()


@pytest.mark.asyncio
async def test_plugin_asset_and_bridge_token_project_policy_enforcement(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=True)
    rt = app.state.runtime
    plugin_id = "com.acme.probe"

    async with _client(app) as admin, _client(app) as alpha_client:
        await _login(admin, "admin@admin.com", "123456")
        root_org = await _root_org_name(admin)
        alpha = await _setup_role_and_user(
            admin,
            role_code="plugin_viewer",
            permissions=["project.view"],
            email="plugin-viewer@example.com",
            display_name="Plugin Viewer",
            org_name=root_org,
        )

        # Install & enable T2 plugin with service + POST route.
        up = await admin.post(
            "/api/v1/plugins/install-offline",
            files={"file": (f"{plugin_id}.zip", _make_t2_service_and_route_zip(plugin_id), "application/zip")},
        )
        assert up.status_code == 200, up.text
        en = await admin.post(f"/api/v1/plugins/{plugin_id}/enable")
        assert en.status_code == 200, en.text

        assert (
            await admin.post(
                "/api/v1/projects",
                json={
                    "name": "Readonly Plugin Proj",
                    "key": "ro-proj",
                    "members": [{"name": alpha["displayName"], "userId": alpha["id"], "owner": True}],
                    "policy": {"plugins": {"mode": "custom", "pluginRules": {plugin_id: {"enabled": True, "access": "readonly"}}}},
                },
            )
        ).status_code == 200
        assert (
            await admin.post(
                "/api/v1/projects",
                json={
                    "name": "Denied Plugin Proj",
                    "key": "deny-proj",
                    "members": [{"name": alpha["displayName"], "userId": alpha["id"], "owner": True}],
                    "policy": {"plugins": {"mode": "custom", "pluginRules": {plugin_id: {"enabled": False, "access": "full"}}}},
                },
            )
        ).status_code == 200

        await _login(alpha_client, "plugin-viewer@example.com")
        assert (await alpha_client.post("/api/v1/projects/ro-proj/select")).status_code == 200

        comp = await alpha_client.get("/api/ui/composition")
        assert comp.status_code == 200
        page_slots = comp.json()["slots"].get("page.route", [])
        probe_slot = next(s for s in page_slots if s.get("id") == "probe.page")
        client_cfg = probe_slot["data"]["client"]
        asset_src = str(client_cfg["entry"])
        bridge_token = str(client_cfg["bridgeToken"])

        # Asset GET works in readonly mode, whereas POST route & write service call are rejected 403.
        assert (await alpha_client.get(asset_src)).status_code == 200
        route_post = await alpha_client.post(f"/api/v1/x/{plugin_id}/action", json={})
        assert route_post.status_code == 403
        assert route_post.json()["code"] == "plugin_readonly_in_project"

        svc_write = await alpha_client.post(
            "/api/services/probe.service/update",
            json={},
            headers={"X-WHartTest-T2-Bridge": bridge_token},
        )
        assert svc_write.status_code == 403

        # Switching to deny-proj omits plugin slot & blocks plugin routes in deny-proj.
        assert (await alpha_client.post("/api/v1/projects/deny-proj/select")).status_code == 200
        deny_comp = await alpha_client.get("/api/ui/composition")
        assert deny_comp.status_code == 200
        assert not any(
            s.get("id") == "probe.page"
            for s in deny_comp.json()["slots"].get("page.route", [])
        )
        deny_route_resp = await alpha_client.post(f"/api/v1/x/{plugin_id}/action", json={})
        assert deny_route_resp.status_code == 403

        # Disabling plugin in ro-proj immediately invalidates existing ro-proj asset & bridge tokens!
        assert (
            await admin.put(
                "/api/v1/projects/ro-proj/policy",
                json={"plugins": {"mode": "custom", "pluginRules": {plugin_id: {"enabled": False, "access": "full"}}}},
            )
        ).status_code == 200
        assert (await alpha_client.get(asset_src)).status_code == 403
        with pytest.raises(ServiceError) as tok_denied:
            rt.verify_t2_bridge_token(bridge_token, plugin_id=plugin_id, method="GET")
        assert tok_denied.value.http_status == 403


@pytest.mark.asyncio
async def test_member_governance_atomic_validation_self_removal_and_rbac(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=True)
    rt = app.state.runtime

    async with _client(app) as admin, _client(app) as manager_client, _client(app) as viewer_client:
        await _login(admin, "admin@admin.com", "123456")
        root_org = await _root_org_name(admin)
        mgr = await _setup_role_and_user(
            admin,
            role_code="proj_mgr",
            permissions=["project.view", "project.write", "project.member.manage"],
            email="proj-mgr@example.com",
            display_name="Proj Manager",
            org_name=root_org,
        )
        peer = await _setup_role_and_user(
            admin,
            role_code="proj_peer",
            permissions=["project.view"],
            email="proj-peer@example.com",
            display_name="Proj Peer",
            org_name=root_org,
        )
        disabled_user = await _setup_role_and_user(
            admin,
            role_code="proj_disabled",
            permissions=["project.view"],
            email="proj-disabled@example.com",
            display_name="Proj Disabled",
            org_name=root_org,
        )
        assert (
            await admin.put(f"/api/v1/users/{disabled_user['id']}", json={"status": "disabled"})
        ).status_code == 200

        # Non-existent or disabled userId must fail 400 BEFORE clearing existing owner.
        assert (
            await admin.post(
                "/api/v1/projects",
                json={
                    "name": "Member Guard Proj",
                    "key": "mem-guard",
                    "members": [
                        {"name": mgr["displayName"], "userId": mgr["id"], "owner": True},
                        {"name": peer["displayName"], "userId": peer["id"], "owner": False},
                    ],
                },
            )
        ).status_code == 200

        bad_add = await admin.post(
            "/api/v1/projects/mem-guard/members",
            json={"name": "Bad User", "userId": "u-nonexistent", "owner": True},
        )
        assert bad_add.status_code == 400
        assert bad_add.json()["code"] == "member_user_not_found"

        disabled_add = await admin.post(
            "/api/v1/projects/mem-guard/members",
            json={"name": disabled_user["displayName"], "userId": disabled_user["id"], "owner": True},
        )
        assert disabled_add.status_code == 400
        assert disabled_add.json()["code"] == "member_user_disabled"

        # Original owner must remain intact after failed owner=True adds.
        current_members = (await admin.get("/api/v1/projects/mem-guard/members")).json()["items"]
        assert any(m["userId"] == mgr["id"] and m["owner"] for m in current_members)

        # Duplicate userId returns 409.
        dup_add = await admin.post(
            "/api/v1/projects/mem-guard/members",
            json={"name": "Other Alias", "userId": peer["id"], "owner": False},
        )
        assert dup_add.status_code == 409

        # Alias name matching peer cannot spoof project visibility when userId points to admin.
        assert (
            await admin.post(
                "/api/v1/projects",
                json={
                    "name": "Alias Spoof Guard",
                    "key": "alias-spoof-guard",
                    "members": [
                        {
                            "name": peer["displayName"],
                            "userId": DEFAULT_ADMIN_USER_ID,
                            "owner": True,
                        }
                    ],
                },
            )
        ).status_code == 200
        await _login(viewer_client, "proj-peer@example.com")
        assert (await viewer_client.get("/api/v1/projects/alias-spoof-guard")).status_code == 404

        # Corrupted ownerless 2-member project heals cleanly on remove without StopIteration 500.
        raw_members = rt.core.identity._project_members["mem-guard"]
        for m in raw_members:
            m.owner = False
        heal_del = await admin.delete(f"/api/v1/projects/mem-guard/members/{peer['displayName']}")
        assert heal_del.status_code == 200
        assert any(m["owner"] for m in heal_del.json()["items"])

        # Re-add peer, then let non-admin manager remove themselves via all 3 paths (atomic 200).
        await _login(manager_client, "proj-mgr@example.com")
        await _login(viewer_client, "proj-peer@example.com")

        # GET /api/v1/projects/options splits users vs policy catalogs.
        mgr_opts = (await manager_client.get("/api/v1/projects/options")).json()
        assert mgr_opts["users"] and mgr_opts["models"] == []
        assert (await viewer_client.get("/api/v1/projects/options")).status_code == 403

        # 1) PUT /members self-removal
        assert (
            await admin.post(
                "/api/v1/projects/mem-guard/members",
                json={"name": peer["displayName"], "userId": peer["id"], "owner": True},
            )
        ).status_code == 200
        self_put_mem = await manager_client.put(
            "/api/v1/projects/mem-guard/members",
            json={"items": [{"name": peer["displayName"], "userId": peer["id"], "owner": True}]},
        )
        assert self_put_mem.status_code == 200

        # 2) DELETE /members/{self} self-removal
        assert (
            await admin.post(
                "/api/v1/projects/mem-guard/members",
                json={"name": mgr["displayName"], "userId": mgr["id"], "owner": False},
            )
        ).status_code == 200
        self_del_mem = await manager_client.delete(
            f"/api/v1/projects/mem-guard/members/{mgr['displayName']}"
        )
        assert self_del_mem.status_code == 200

        # 3) PUT /projects/{id} with members excluding self
        assert (
            await admin.post(
                "/api/v1/projects/mem-guard/members",
                json={"name": mgr["displayName"], "userId": mgr["id"], "owner": False},
            )
        ).status_code == 200
        self_put_proj = await manager_client.put(
            "/api/v1/projects/mem-guard",
            json={"members": [{"name": peer["displayName"], "userId": peer["id"], "owner": True}]},
        )
        assert self_put_proj.status_code == 200

        # Direct service-layer RBAC check under request identity context rejects missing permissions.
        tok = bind_request_context(
            RequestIdentityContext(
                user_id=peer["id"],
                role=peer["role"],
                display_name=peer["displayName"],
                email=peer["email"],
                tenant_id=rt.core.identity.current_tenant_id,
            )
        )
        try:
            with pytest.raises(ServiceError) as err_mem:
                rt.core.identity.replace_project_members(
                    "mem-guard",
                    [ProjectMemberAddRequest(name=peer["displayName"], userId=peer["id"], owner=True)],
                )
            assert err_mem.value.http_status == 403

            with pytest.raises(ServiceError) as err_pol:
                rt.core.identity.update_project(
                    "mem-guard",
                    ProjectUpdateRequest(policy=ProjectPolicy()),
                )
            assert err_pol.value.http_status == 403
        finally:
            reset_request_context(tok)

    # Notification catalog contains policy & member update event bindings.
    event_keys = {e.key for e in EVENTS}
    assert "project.policy_updated" in event_keys
    assert "project.members_updated" in event_keys
    pairs = {(b.method, b.template, b.event) for b in ROUTE_BINDINGS}
    assert ("PUT", "/api/v1/projects/{project_id}/policy", "project.policy_updated") in pairs
    assert ("PUT", "/api/v1/projects/{project_id}/members", "project.members_updated") in pairs
