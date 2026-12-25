"""Cross-project unified chat tool scope & strict per-project isolation regression tests.

Covers:
1. Per-project strict fail-closed isolation for plugin AI tools (`full` vs `readonly` vs `disabled`
   vs inaccessible Project E), verified via trusted `_PLUGIN_TOOL_HOST_CTX["projectId"]`.
2. Omitted `projectId` semantics:
   - Inside unauthorized current project C -> fail-closed denial mentioning C + authorized projects
     (NEVER runs on C and NEVER silently redirects to A).
   - Inside authorized current project A -> safely defaults to A.
   - From neutral Platform page (`currentProjectId=""`) with multiple projects -> `project_id_required`.
   - User with only Project C (no tool permissions) -> plugin tools are not mounted at all.
3. On-demand discovery tool (`wharttest__list_accessible_projects`) returning only visible projects
   with accurate per-project `pluginTools`, `mcpServers`, `skills`, `executionNodes` and filter args.
4. Cross-project union for external MCP servers, Skills, and execution nodes (`GET /api/v1/nodes?chat_scope=true`)
   while keeping single-project `project_scope=true` unchanged and blocking unauthorized users/nodes.
5. Full HTTP E2E chat turn (mock LLM via `httpx.MockTransport`, zero network):
   - Unified active system prompt + memories across platform & project surfaces + O(1) scope hint.
   - Tool execution via discovery + scoped plugin call.
   - Live revocation before approval `allow` AND before `reissue` fails closed with HTTP 403;
     restoring authorization allows `reissue` + `allow` replay to execute cleanly on target project.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from agentscope.message import ToolCallBlock
from fastapi.testclient import TestClient
from pydantic import BaseModel
from wharttest_ai import (
    ACCESSIBLE_PROJECTS_TOOL_NAME,
    AgentScopeSession,
    ToolDefinition,
    build_agent_toolkit,
    normalize_chat_tool_scopes,
    register_platform_tool,
    unregister_platform_tools_for_owner,
)
from wharttest_ai.mcp_bridge import build_external_mcp_clients
from wharttest_ai.plugin_ai_tools import _PLUGIN_TOOL_HOST_CTX, make_plugin_ai_tool_name
from wharttest_ai.project_tool_scope import (
    ChatToolScopes,
    ProjectScopeEntry,
    format_chat_scope_system_hint,
)
from wharttest_ai.runtime import PendingApproval
from wharttest_ai.schema_sanitize import sanitize_tool_name
from wharttest_ai.skill_bridge import WHartTestSkillLoader
from wharttest_ai.tools import McpToolBus
from wharttest_contracts import CreateSessionInput
from wharttest_server.app import create_app
from wharttest_server.chat_scope import build_chat_project_tool_scopes
from wharttest_services.identity.common import (
    RequestIdentityContext,
    bind_request_context,
    reset_request_context,
)


@contextmanager
def _as_user(rt: Any, user_id: str, tenant_id: str = "t-1") -> Iterator[None]:
    user = rt.core.identity._users[user_id]
    tok = bind_request_context(
        RequestIdentityContext(
            user_id=str(user.get("id") or user_id),
            tenant_id=tenant_id,
            role=str(user.get("role") or ""),
            display_name=str(user.get("displayName") or user.get("name") or user_id),
            email=str(user.get("email") or ""),
        )
    )
    try:
        yield
    finally:
        reset_request_context(tok)

PLUGIN_ID = "com.acme.cross-scope-probe"
READ_TOOL_NAME = "wharttest__plugin_com_acme_cross_scope_probe__list_items"
WRITE_TOOL_NAME = "wharttest__plugin_com_acme_cross_scope_probe__create_item"


class _ReadInput(BaseModel):
    query: str = ""


class _WriteInput(BaseModel):
    title: str = "item"


def _login(client: TestClient, email: str, password: str) -> None:
    resp = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


def _extract_tool_json(result: Any) -> dict[str, Any]:
    """Decode JSON payload from an AgentScope ToolResponse / ToolChunk."""
    texts: list[str] = []
    for blk in getattr(result, "content", None) or ():
        txt = getattr(blk, "text", None)
        if txt:
            texts.append(str(txt))
    raw = "".join(texts).strip()
    return json.loads(raw)


async def _call_tool_json(tool: Any, **kwargs: Any) -> dict[str, Any]:
    """Invoke a PolicyAwareFunctionTool with keyword arguments and decode its JSON output."""
    result = tool.call(**kwargs)
    if hasattr(result, "__await__"):
        result = await result
    return _extract_tool_json(result)


def _register_probe_plugin_tools(
    bus: McpToolBus,
    invocations: list[dict[str, Any]],
    *,
    write_approval: str = "never",
) -> None:
    def _read_handler(payload: _ReadInput) -> dict[str, Any]:
        host = dict(_PLUGIN_TOOL_HOST_CTX.get() or {})
        rec = {"action": "read", "query": payload.query, "host": host}
        invocations.append(rec)
        return {"ok": True, "projectId": host.get("projectId"), "query": payload.query}

    def _write_handler(payload: _WriteInput) -> dict[str, Any]:
        host = dict(_PLUGIN_TOOL_HOST_CTX.get() or {})
        rec = {"action": "write", "title": payload.title, "host": host}
        invocations.append(rec)
        return {"ok": True, "projectId": host.get("projectId"), "created": payload.title}

    read_td = ToolDefinition(
        name=READ_TOOL_NAME,
        domain="plugin_com_acme_cross_scope_probe",
        action="list_items",
        description="List items in a project",
        input_model=_ReadInput,
        handler=_read_handler,
        approval="never",
        mode="读",
    )
    write_td = ToolDefinition(
        name=WRITE_TOOL_NAME,
        domain="plugin_com_acme_cross_scope_probe",
        action="create_item",
        description="Create an item in a project",
        input_model=_WriteInput,
        handler=_write_handler,
        approval=write_approval,  # type: ignore[arg-type]
        mode="写",
    )
    register_platform_tool(read_td, owner=PLUGIN_ID)
    register_platform_tool(write_td, owner=PLUGIN_ID)
    bus.register(read_td)
    bus.register(write_td)


def _cleanup_probe_plugin_tools(bus: McpToolBus) -> None:
    unregister_platform_tools_for_owner(PLUGIN_ID)
    bus.unregister(READ_TOOL_NAME)
    bus.unregister(WRITE_TOOL_NAME)


def _seed_mcp_and_skills(rt: Any, tmp_path: Path) -> None:
    gw = rt.core.ai_gateway
    for srv_id, srv_name in (
        ("mcp-a", "MCP Server A"),
        ("mcp-b", "MCP Server B"),
        ("mcp-e", "MCP Server E"),
    ):
        gw.add_external_mcp(
            {
                "id": srv_id,
                "name": srv_name,
                "transport": "HTTP",
                "command": f"https://{srv_id}.example.test/mcp",
            }, user_id="u-admin", can_manage=True,
        )
        gw._external_mcp[srv_id]["status"] = "已连接"
        gw._external_mcp[srv_id]["tools"] = [{"name": "ping", "description": "Ping"}]
        gw._external_mcp[srv_id]["toolsCount"] = 1

    for skill_id, skill_title in (
        ("skill-a", "Skill A"),
        ("skill-b", "Skill B"),
        ("skill-e", "Skill E"),
    ):
        sdir = tmp_path / "skills" / skill_id
        sdir.mkdir(parents=True, exist_ok=True)
        smd = sdir / "SKILL.md"
        smd.write_text(f"---\nname: {skill_id}\ndescription: {skill_title}\n---\nBody\n", encoding="utf-8")
        gw._skills[skill_id] = {
            "id": skill_id,
            "name": skill_id,
            "category": "general",
            "categoryLabel": "通用",
            "version": "1.0.0",
            "enabled": True,
            "description": skill_title,
            "tags": ["qa"],
            "calls": 0,
            "source": "local",
            "path": str(smd),
        }


class _DummyNodeWebSocket:
    async def send_text(self, _data: str) -> None:
        return None

    async def close(self, code: int = 1000, reason: str = "") -> None:
        _ = (code, reason)
        return None


async def _register_online_nodes(
    admin: TestClient,
    rt: Any,
    labels: tuple[str, ...],
) -> dict[str, str]:
    """Mint, register, and attach real online nodes via public node endpoints."""
    out: dict[str, str] = {}
    for label in labels:
        tok = admin.post("/api/v1/nodes/tokens", json={"label": label})
        assert tok.status_code == 200, tok.text
        reg = admin.post(
            "/api/v1/nodes/register",
            json={
                "registrationToken": tok.json()["registrationToken"],
                "name": f"Node {label}",
                "osName": "posix",
            },
        )
        assert reg.status_code == 200, reg.text
        body = reg.json()
        nid = body["nodeId"]
        cred = await rt.node_gateway.verify_node_token_async(body["nodeToken"])
        assert cred is not None
        await rt.node_gateway.attach_node(
            credential=cred,
            websocket=_DummyNodeWebSocket(),
            hello={"name": f"Node {label}", "osName": "posix", "workdir": f"/srv/{label}", "allowedRoots": [f"/srv/{label}"]},
        )
        out[label] = nid
    return out


def _create_member_users_and_projects(
    admin: TestClient,
    *,
    node_ids: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Create member role, `alice` (A, B, C), `bob` (only C), and projects A, B, C, E."""
    role_resp = admin.post(
        "/api/v1/roles",
        json={
            "name": "跨项目测试成员",
            "code": "cross_scope_member",
            "dataScope": "本项目",
            "permissions": ["project.view", "node.exec", "approval.decide"],
            "assignable": True,
        },
    )
    assert role_resp.status_code == 200, role_resp.text
    role_id = role_resp.json()["id"]

    alice_resp = admin.post(
        "/api/v1/users/invite",
        json={
            "email": "alice.scope@example.com",
            "displayName": "Alice Scope",
            "role": role_id,
            "initialPassword": "UserPass@12345",
        },
    )
    assert alice_resp.status_code == 200, alice_resp.text
    alice_id = alice_resp.json()["id"]

    bob_resp = admin.post(
        "/api/v1/users/invite",
        json={
            "email": "bob.scope@example.com",
            "displayName": "Bob Scope",
            "role": role_id,
            "initialPassword": "UserPass@12345",
        },
    )
    assert bob_resp.status_code == 200, bob_resp.text
    bob_id = bob_resp.json()["id"]

    nodes = node_ids or {}
    node_a = nodes.get("a")
    node_b = nodes.get("b")
    node_e = nodes.get("e")

    def _mk_proj(
        name: str,
        key: str,
        members: list[tuple[str, str]],
        policy: dict[str, Any],
    ) -> str:
        resp = admin.post(
            "/api/v1/projects",
            json={
                "name": name,
                "key": key,
                "description": f"desc-{key}",
                "members": [{"userId": uid, "name": uname, "role": "member"} for uid, uname in members],
                "policy": policy,
            },
        )
        assert resp.status_code == 200, resp.text
        return resp.json()["id"]

    alice_m = (alice_id, "Alice Scope")
    bob_m = (bob_id, "Bob Scope")

    proj_a = _mk_proj(
        "项目 A",
        "proj-scope-a",
        [alice_m],
        {
            "plugins": {"mode": "custom", "pluginRules": {PLUGIN_ID: {"enabled": True, "access": "full"}}},
            "mcp": {
                "mode": "custom",
                "platformToolMode": "all",
                "serverRules": {"mcp-a": {"enabled": True, "toolMode": "all"}},
            },
            "skills": {"mode": "custom", "allowedSkillIds": ["skill-a"]},
            "nodes": {"allowedNodeIds": [node_a] if node_a else []},
        },
    )
    proj_b = _mk_proj(
        "项目 B",
        "proj-scope-b",
        [alice_m],
        {
            "plugins": {"mode": "custom", "pluginRules": {PLUGIN_ID: {"enabled": True, "access": "readonly"}}},
            "mcp": {
                "mode": "custom",
                "platformToolMode": "all",
                "serverRules": {"mcp-b": {"enabled": True, "toolMode": "all"}},
            },
            "skills": {"mode": "custom", "allowedSkillIds": ["skill-b"]},
            "nodes": {"allowedNodeIds": [node_b] if node_b else []},
        },
    )
    proj_c = _mk_proj(
        "项目 C",
        "proj-scope-c",
        [alice_m, bob_m],
        {
            "plugins": {"mode": "custom", "pluginRules": {PLUGIN_ID: {"enabled": False, "access": "readonly"}}},
            "mcp": {"mode": "custom", "platformToolMode": "all", "serverRules": {}},
            "skills": {"mode": "custom", "allowedSkillIds": []},
            "nodes": {"allowedNodeIds": []},
        },
    )
    proj_e = _mk_proj(
        "绝密项目 E",
        "proj-scope-e",
        [],  # Neither alice nor bob is a member
        {
            "plugins": {"mode": "custom", "pluginRules": {PLUGIN_ID: {"enabled": True, "access": "full"}}},
            "mcp": {
                "mode": "custom",
                "platformToolMode": "all",
                "serverRules": {"mcp-e": {"enabled": True, "toolMode": "all"}},
            },
            "skills": {"mode": "custom", "allowedSkillIds": ["skill-e"]},
            "nodes": {"allowedNodeIds": [node_e] if node_e else []},
        },
    )

    return {
        "alice_id": alice_id,
        "bob_id": bob_id,
        "proj_a": proj_a,
        "proj_b": proj_b,
        "proj_c": proj_c,
        "proj_e": proj_e,
        "node_a": node_a,
        "node_b": node_b,
        "node_e": node_e,
    }


@pytest.mark.asyncio
async def test_cross_project_plugin_tool_strict_per_project_isolation_and_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Strict per-project fail-closed isolation for plugin AI tools + on-demand discovery tool."""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime
    monkeypatch.setattr(rt, "project_scoped_plugin_ids", lambda _tid="t-1": {PLUGIN_ID})

    invocations: list[dict[str, Any]] = []
    _seed_mcp_and_skills(rt, tmp_path)

    def _no_net_mcp_factory(_headers: Any, _timeout: Any) -> httpx.AsyncClient:
        def _handler(req: httpx.Request) -> httpx.Response:
            if req.method == "GET":
                return httpx.Response(405)
            body = json.loads(req.content.decode("utf-8"))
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
                            "serverInfo": {"name": "mock-mcp", "version": "1.0"},
                        },
                    },
                )
            if method == "notifications/initialized":
                return httpx.Response(202)
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": req_id, "result": {"tools": []}},
            )

        return httpx.AsyncClient(transport=httpx.MockTransport(_handler))

    try:
        with TestClient(app) as admin:
            _login(admin, "admin@admin.com", "123456")
            node_ids = await _register_online_nodes(admin, rt, ("a", "b", "e"))
            ids = _create_member_users_and_projects(admin, node_ids=node_ids)

            # Build server-trusted scopes as Alice from inside unauthorized Project C
            with _as_user(rt, ids["alice_id"]):
                raw_scopes_in_c = build_chat_project_tool_scopes(
                    rt, payload={"currentProjectId": ids["proj_c"]}
                )
                raw_scopes_in_a = build_chat_project_tool_scopes(
                    rt, payload={"currentProjectId": ids["proj_a"]}
                )
                raw_scopes_platform = build_chat_project_tool_scopes(
                    rt, payload={"currentProjectId": ""}
                )

            # Build server-trusted scopes as Bob (ONLY member of unauthorized Project C)
            with _as_user(rt, ids["bob_id"]):
                raw_scopes_bob = build_chat_project_tool_scopes(
                    rt, payload={"currentProjectId": ids["proj_c"]}
                )

        _register_probe_plugin_tools(rt.agent_runner.tool_bus, invocations)

        # 1. Verify O(1) system prompt hint never dumps full project matrix
        scopes_in_c = normalize_chat_tool_scopes(raw_scopes_in_c)
        assert scopes_in_c is not None
        hint_c = format_chat_scope_system_hint(scopes_in_c)
        assert ACCESSIBLE_PROJECTS_TOOL_NAME in hint_c
        assert ids["proj_c"] in hint_c
        assert ids["proj_e"] not in hint_c
        assert "绝密项目 E" not in hint_c
        assert READ_TOOL_NAME not in hint_c

        # 2. Build Alice's toolkit while browsing unauthorized Project C
        built_c = build_agent_toolkit(
            tool_bus=rt.agent_runner.tool_bus,
            ai_gateway=rt.core.ai_gateway,
            project_tool_scopes=scopes_in_c,
            mcp_http_client_factory=_no_net_mcp_factory,
            tenant_id="t-1",
        )
        tools_c = await built_c.toolkit._get_available_tools(set())
        assert ACCESSIBLE_PROJECTS_TOOL_NAME in tools_c
        assert READ_TOOL_NAME in tools_c
        assert WRITE_TOOL_NAME in tools_c

        # 2a. Verify injected JSON schema for read vs write tools
        read_schema = tools_c[READ_TOOL_NAME].tool.input_schema
        write_schema = tools_c[WRITE_TOOL_NAME].tool.input_schema
        assert read_schema["properties"]["projectId"]["enum"] == [ids["proj_a"], ids["proj_b"]]
        assert "projectId" in (read_schema.get("required") or [])
        assert write_schema["properties"]["projectId"]["enum"] == [ids["proj_a"]]
        assert "projectId" in (write_schema.get("required") or [])

        # 2b. Discovery tool returns ONLY A, B, C (never E) with accurate per-project permissions
        disc_tool = tools_c[ACCESSIBLE_PROJECTS_TOOL_NAME].tool
        disc_all = await _call_tool_json(disc_tool)
        assert disc_all["ok"] is True
        assert disc_all["currentProjectId"] == ids["proj_c"]
        disc_by_id = {p["projectId"]: p for p in disc_all["projects"]}
        assert set(disc_by_id.keys()) == {ids["proj_a"], ids["proj_b"], ids["proj_c"]}
        assert ids["proj_e"] not in disc_by_id

        assert disc_by_id[ids["proj_a"]]["pluginTools"][PLUGIN_ID]["access"] == "full"
        assert {t["name"] for t in disc_by_id[ids["proj_a"]]["pluginTools"][PLUGIN_ID]["tools"]} == {
            READ_TOOL_NAME,
            WRITE_TOOL_NAME,
        }
        assert disc_by_id[ids["proj_b"]]["pluginTools"][PLUGIN_ID]["access"] == "readonly"
        assert {t["name"] for t in disc_by_id[ids["proj_b"]]["pluginTools"][PLUGIN_ID]["tools"]} == {
            READ_TOOL_NAME
        }
        assert disc_by_id[ids["proj_c"]]["pluginTools"] == {}
        assert [m["serverId"] for m in disc_by_id[ids["proj_a"]]["mcpServers"]] == ["mcp-a"]
        assert [m["serverId"] for m in disc_by_id[ids["proj_b"]]["mcpServers"]] == ["mcp-b"]
        assert disc_by_id[ids["proj_c"]]["mcpServers"] == []
        assert [s["id"] for s in disc_by_id[ids["proj_a"]]["skills"]] == ["skill-a"]
        assert [s["id"] for s in disc_by_id[ids["proj_b"]]["skills"]] == ["skill-b"]
        assert disc_by_id[ids["proj_c"]]["skills"] == []
        assert "executionNodes" not in disc_by_id[ids["proj_a"]]
        assert "executionNodes" not in disc_by_id[ids["proj_b"]]
        assert "executionNodes" not in disc_by_id[ids["proj_c"]]

        # Discovery tool supports toolName & keyword filtering
        disc_write = await _call_tool_json(disc_tool, toolName="create_item")
        assert [p["projectId"] for p in disc_write["projects"]] == [ids["proj_a"]]
        disc_kw = await _call_tool_json(disc_tool, keyword="项目 B")
        assert [p["projectId"] for p in disc_kw["projects"]] == [ids["proj_b"]]

        # 2c. Strict per-project execution checks from inside Project C
        read_tool_c = tools_c[READ_TOOL_NAME].tool
        write_tool_c = tools_c[WRITE_TOOL_NAME].tool

        # Read on A -> ALLOWED, verified _host.projectId == proj_a
        res_ra = await _call_tool_json(read_tool_c, projectId=ids["proj_a"], query="qa")
        assert res_ra["ok"] is True
        assert res_ra["projectId"] == ids["proj_a"]
        assert invocations[-1]["host"]["projectId"] == ids["proj_a"]

        # Read on B (readonly) -> ALLOWED, verified _host.projectId == proj_b
        res_rb = await _call_tool_json(read_tool_c, projectId=ids["proj_b"], query="qb")
        assert res_rb["ok"] is True
        assert res_rb["projectId"] == ids["proj_b"]
        assert invocations[-1]["host"]["projectId"] == ids["proj_b"]

        # Write on A (full) -> ALLOWED, verified _host.projectId == proj_a
        res_wa = await _call_tool_json(write_tool_c, projectId=ids["proj_a"], title="wa")
        assert res_wa["ok"] is True
        assert res_wa["projectId"] == ids["proj_a"]
        assert invocations[-1]["host"]["projectId"] == ids["proj_a"]

        count_before_denials = len(invocations)

        # Write on B (readonly) -> DENIED fail-closed
        res_wb = await _call_tool_json(write_tool_c, projectId=ids["proj_b"], title="wb")
        assert res_wb["ok"] is False
        assert res_wb["code"] == "tool_not_allowed_in_project"
        assert res_wb["projectId"] == ids["proj_b"]

        # Read & Write on C (disabled) -> DENIED fail-closed
        res_rc = await _call_tool_json(read_tool_c, projectId=ids["proj_c"], query="qc")
        assert res_rc["ok"] is False
        assert res_rc["code"] == "tool_not_allowed_in_project"
        res_wc = await _call_tool_json(write_tool_c, projectId=ids["proj_c"], title="wc")
        assert res_wc["ok"] is False
        assert res_wc["code"] == "tool_not_allowed_in_project"

        # Read & Write on invisible Project E -> DENIED without leaking existence/name
        res_re = await _call_tool_json(read_tool_c, projectId=ids["proj_e"], query="qe")
        assert res_re["ok"] is False
        assert res_re["code"] == "project_not_accessible"
        assert "绝密项目 E" not in json.dumps(res_re, ensure_ascii=False)

        # A2 CRITICAL: Omitted `projectId` inside unauthorized Project C -> DENIED (no silent jump to A!)
        res_omit_in_c = await _call_tool_json(read_tool_c, query="no-pid")
        assert res_omit_in_c["ok"] is False
        assert res_omit_in_c["code"] == "tool_not_allowed_in_project"
        assert res_omit_in_c["projectId"] == ids["proj_c"]
        assert {p["projectId"] for p in res_omit_in_c["authorizedProjects"]} == {
            ids["proj_a"],
            ids["proj_b"],
        }

        # Zero unauthorized handler executions occurred during any denial above
        assert len(invocations) == count_before_denials

        # 3. Inside authorized Project A: omitted `projectId` defaults safely to Project A
        scopes_in_a = normalize_chat_tool_scopes(raw_scopes_in_a)
        assert scopes_in_a is not None
        built_a = build_agent_toolkit(
            tool_bus=rt.agent_runner.tool_bus,
            ai_gateway=rt.core.ai_gateway,
            project_tool_scopes=scopes_in_a,
            mcp_http_client_factory=_no_net_mcp_factory,
            tenant_id="t-1",
        )
        tools_a = await built_a.toolkit._get_available_tools(set())
        res_default_a = await _call_tool_json(tools_a[READ_TOOL_NAME].tool, query="auto-a")
        assert res_default_a["ok"] is True
        assert res_default_a["projectId"] == ids["proj_a"]

        # 4. From neutral Platform page (`currentProjectId=""`): omitted `projectId` asks to specify
        scopes_plat = normalize_chat_tool_scopes(raw_scopes_platform)
        assert scopes_plat is not None
        assert scopes_plat.current_project_id == ""
        built_plat = build_agent_toolkit(
            tool_bus=rt.agent_runner.tool_bus,
            ai_gateway=rt.core.ai_gateway,
            project_tool_scopes=scopes_plat,
            mcp_http_client_factory=_no_net_mcp_factory,
            tenant_id="t-1",
        )
        tools_plat = await built_plat.toolkit._get_available_tools(set())
        res_omit_plat = await _call_tool_json(tools_plat[READ_TOOL_NAME].tool, query="plat")
        assert res_omit_plat["ok"] is False
        assert res_omit_plat["code"] == "project_id_required"
        assert {p["projectId"] for p in res_omit_plat["authorizedProjects"]} == {
            ids["proj_a"],
            ids["proj_b"],
        }

        # Explicit `projectId=proj_a` from Platform page SUCCEEDS
        res_plat_a = await _call_tool_json(
            tools_plat[READ_TOOL_NAME].tool, projectId=ids["proj_a"], query="plat-a"
        )
        assert res_plat_a["ok"] is True
        assert res_plat_a["projectId"] == ids["proj_a"]

        # 5. Bob (ONLY member of unauthorized Project C): plugin tools are NOT mounted at all
        scopes_bob = normalize_chat_tool_scopes(raw_scopes_bob)
        assert scopes_bob is not None
        built_bob = build_agent_toolkit(
            tool_bus=rt.agent_runner.tool_bus,
            ai_gateway=rt.core.ai_gateway,
            project_tool_scopes=scopes_bob,
            mcp_http_client_factory=_no_net_mcp_factory,
            tenant_id="t-1",
        )
        tools_bob = await built_bob.toolkit._get_available_tools(set())
        assert READ_TOOL_NAME not in tools_bob
        assert WRITE_TOOL_NAME not in tools_bob
        assert ACCESSIBLE_PROJECTS_TOOL_NAME in tools_bob
        bob_disc = await _call_tool_json(tools_bob[ACCESSIBLE_PROJECTS_TOOL_NAME].tool)
        assert [p["projectId"] for p in bob_disc["projects"]] == [ids["proj_c"]]
        assert bob_disc["projects"][0]["pluginTools"] == {}
    finally:
        _cleanup_probe_plugin_tools(rt.agent_runner.tool_bus)


def test_cross_project_mcp_skills_and_nodes_union_with_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """External MCP, Skills, and Execution Nodes aggregate across visible active projects only."""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime
    _seed_mcp_and_skills(rt, tmp_path)

    with TestClient(app) as admin, TestClient(app) as alice, TestClient(app) as bob:
        _login(admin, "admin@admin.com", "123456")
        node_ids = asyncio.run(_register_online_nodes(admin, rt, ("a", "b", "e")))
        ids = _create_member_users_and_projects(admin, node_ids=node_ids)
        node_a, node_b, node_e = ids["node_a"], ids["node_b"], ids["node_e"]

        _login(alice, "alice.scope@example.com", "UserPass@12345")
        _login(bob, "bob.scope@example.com", "UserPass@12345")

        # Put Alice's current project on unauthorized Project C
        sw_alice = alice.post(f"/api/v1/projects/{ids['proj_c']}/select")
        assert sw_alice.status_code == 200, sw_alice.text
        sw_bob = bob.post(f"/api/v1/projects/{ids['proj_c']}/select")
        assert sw_bob.status_code == 200, sw_bob.text

        # 将 node_e 设为管理员私有节点以验证节点可见性严格按 public / 本人 private 隔离（不再绑定项目）
        scope_e = admin.post(f"/api/v1/nodes/{node_e}/scope", json={"scope": "private"})
        assert scope_e.status_code == 200, scope_e.text

        # 1. Node listing: 节点不再绑定项目，node.exec 用户（Alice / Bob）均可看到全部在线公共节点（node_a, node_b），
        #    管理员私有节点 node_e 不可见；project_scope / chat_scope 参数保留兼容但不按项目收窄。
        alice_chat_nodes = alice.get("/api/v1/nodes", params={"online_only": "true", "chat_scope": "true"})
        assert alice_chat_nodes.status_code == 200
        alice_node_map = {n["nodeId"]: n for n in alice_chat_nodes.json()["items"]}
        assert set(alice_node_map.keys()) == {node_a, node_b}
        assert "boundProjects" not in alice_node_map[node_a]

        alice_proj_nodes = alice.get("/api/v1/nodes", params={"online_only": "true", "project_scope": "true"})
        assert alice_proj_nodes.status_code == 200
        assert {n["nodeId"] for n in alice_proj_nodes.json()["items"]} == {node_a, node_b}

        bob_chat_nodes = bob.get("/api/v1/nodes", params={"online_only": "true", "chat_scope": "true"})
        assert bob_chat_nodes.status_code == 200
        assert {n["nodeId"] for n in bob_chat_nodes.json()["items"]} == {node_a, node_b}

        # 2. Chat session executionTarget validation: 公共节点免绑项目，Alice / Bob 均可使用；他人私有 node_e -> 404 node_not_found
        ok_a = alice.post(
            "/api/v1/chat/sessions",
            json={"title": "use node-a from C", "executionTarget": {"mode": "node", "nodeId": node_a}},
        )
        assert ok_a.status_code == 200, ok_a.text
        ok_b = alice.post(
            "/api/v1/chat/sessions",
            json={"title": "use node-b from C", "executionTarget": {"mode": "node", "nodeId": node_b}},
        )
        assert ok_b.status_code == 200, ok_b.text
        deny_e = alice.post(
            "/api/v1/chat/sessions",
            json={"title": "use invisible private node-e", "executionTarget": {"mode": "node", "nodeId": node_e}},
        )
        assert deny_e.status_code == 404
        assert deny_e.json()["code"] == "node_not_found"

        bob_ok_a = bob.post(
            "/api/v1/chat/sessions",
            json={"title": "bob uses public node-a", "executionTarget": {"mode": "node", "nodeId": node_a}},
        )
        assert bob_ok_a.status_code == 200, bob_ok_a.text

        # 3. External MCP clients & Skills loader union across A + B (excluding E) for Alice, empty for Bob
        with _as_user(rt, ids["alice_id"]):
            alice_scopes = normalize_chat_tool_scopes(
                build_chat_project_tool_scopes(rt, payload={"currentProjectId": ids["proj_c"]})
            )
        with _as_user(rt, ids["bob_id"]):
            bob_scopes = normalize_chat_tool_scopes(
                build_chat_project_tool_scopes(rt, payload={"currentProjectId": ids["proj_c"]})
            )

        assert alice_scopes is not None and bob_scopes is not None
        alice_mcp_clients = build_external_mcp_clients(
            ai_gateway=rt.core.ai_gateway,
            approval_config={},
            tool_meta={},
            project_tool_scopes=alice_scopes,
        )
        assert {c.server_id for c in alice_mcp_clients} == {"mcp-a", "mcp-b"}
        bob_mcp_clients = build_external_mcp_clients(
            ai_gateway=rt.core.ai_gateway,
            approval_config={},
            tool_meta={},
            project_tool_scopes=bob_scopes,
        )
        assert bob_mcp_clients == []

        alice_loader = WHartTestSkillLoader(
            ai_gateway=rt.core.ai_gateway, project_tool_scopes=alice_scopes
        )
        assert {s["id"] for s in alice_loader._runtime_entries()} == {"skill-a", "skill-b"}
        bob_loader = WHartTestSkillLoader(
            ai_gateway=rt.core.ai_gateway, project_tool_scopes=bob_scopes
        )
        assert bob_loader._runtime_entries() == []


def test_end_to_end_chat_http_cross_project_execution_and_live_revocation_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HTTP E2E: unified prompt+memory, discovery+scoped execution, and live revocation on allow & reissue."""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime
    monkeypatch.setattr(rt, "project_scoped_plugin_ids", lambda _tid="t-1": {PLUGIN_ID})

    invocations: list[dict[str, Any]] = []

    # Configure unified active system prompt + memory
    rt.core.chat._prompts = [
        {
            "id": "p-unified",
            "name": "统一工程助手",
            "type": "general",
            "desc": "全站统一提示词",
            "content": "你是统一质量工程助手，服务当前项目「{{projectName}}」。",
            "isDefault": True,
            "enabled": True,
            "updated": "刚刚",
            "tokens": 0.5,
        }
    ]
    rt.core.chat._active_prompt_id = "p-unified"
    rt.core.chat._memories = [
        {"id": "m-u1", "type": "fact", "text": "核心账务模块要求强一致性校验", "source": "项目记忆"}
    ]

    captured_requests: list[dict[str, Any]] = []
    mode_state = {"phase": "discover_and_read", "step": 0}
    target_project_holder = {"proj_a": ""}

    def _chat_completion(message: dict[str, Any], *, finish_reason: str = "stop") -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": f"cmpl-{len(captured_requests)}",
                "object": "chat.completion",
                "created": 1,
                "model": "gpt-scope-test",
                "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
            },
        )

    def _llm_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_requests.append(body)
        mode_state["step"] += 1
        step = mode_state["step"]
        phase = mode_state["phase"]

        if phase == "discover_and_read":
            if step == 1:
                return _chat_completion(
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_disc_1",
                                "type": "function",
                                "function": {
                                    "name": ACCESSIBLE_PROJECTS_TOOL_NAME,
                                    "arguments": "{}",
                                },
                            }
                        ],
                    },
                    finish_reason="tool_calls",
                )
            if step == 2:
                return _chat_completion(
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_read_1",
                                "type": "function",
                                "function": {
                                    "name": READ_TOOL_NAME,
                                    "arguments": json.dumps(
                                        {"projectId": target_project_holder["proj_a"], "query": "e2e"}
                                    ),
                                },
                            }
                        ],
                    },
                    finish_reason="tool_calls",
                )
            return _chat_completion({"role": "assistant", "content": "已完成跨项目查询。"})

        if phase == "write_with_approval":
            if step == 1:
                return _chat_completion(
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_write_1",
                                "type": "function",
                                "function": {
                                    "name": WRITE_TOOL_NAME,
                                    "arguments": json.dumps(
                                        {"projectId": target_project_holder["proj_a"], "title": "new-item"}
                                    ),
                                },
                            }
                        ],
                    },
                    finish_reason="tool_calls",
                )
            return _chat_completion({"role": "assistant", "content": "已在项目 A 创建条目。"})

        return _chat_completion({"role": "assistant", "content": "已汇总执行结果。"})

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_llm_handler))
    rt.agent_runner._http_client_factory = lambda: mock_client

    try:
        with TestClient(app) as admin, TestClient(app) as alice:
            _register_probe_plugin_tools(
                rt.agent_runner.tool_bus, invocations, write_approval="always"
            )
            _login(admin, "admin@admin.com", "123456")
            admin.post(
                "/api/v1/ai/models",
                json={
                    "id": "m-scope",
                    "name": "ScopeModel",
                    "provider": "OpenAI",
                    "vendor": "openai-completions",
                    "modelId": "gpt-scope-test",
                    "modelType": "chat",
                    "baseUrl": "https://api.scope.test/v1",
                    "apiKey": "sk-scope-test",
                    "enabled": True,
                    "isDefault": True,
                    "stream": False,
                },
            )
            ids = _create_member_users_and_projects(admin)
            target_project_holder["proj_a"] = ids["proj_a"]

            _login(alice, "alice.scope@example.com", "UserPass@12345")
            assert alice.post(f"/api/v1/projects/{ids['proj_c']}/select").status_code == 200

            # 1. From neutral Platform page (`currentProjectId=""`): unified prompt + memory + discovery + read on A
            sess = alice.post("/api/v1/chat/sessions", json={"title": "跨项目测试"}).json()
            sid = sess["id"]
            resp1 = alice.post(
                f"/api/v1/chat/sessions/{sid}/messages",
                json={"content": "查询项目 A 的条目", "model": "m-scope", "currentProjectId": ""},
            )
            assert resp1.status_code == 200, resp1.text
            msg1 = resp1.json()["assistantMessage"]
            assert msg1["realLlm"] is True
            assert "已完成跨项目查询" in msg1["content"]
            assert any(
                inv["action"] == "read" and inv["host"]["projectId"] == ids["proj_a"]
                for inv in invocations
            )

            # Inspect system prompt sent to LLM: unified prompt + memory + O(1) hint, no raw {{projectName}}, no Project E
            sys_messages = [
                m["content"]
                for m in captured_requests[0]["messages"]
                if m.get("role") == "system"
            ]
            combined_sys = "\n".join(str(x) for x in sys_messages)
            assert "统一质量工程助手" in combined_sys
            assert "核心账务模块要求强一致性校验" in combined_sys
            assert "{{projectName}}" not in combined_sys
            assert ACCESSIBLE_PROJECTS_TOOL_NAME in combined_sys
            assert "绝密项目 E" not in combined_sys

            # 2. From inside unauthorized Project C: trigger approval-gated write on authorized Project A
            mode_state["phase"] = "write_with_approval"
            mode_state["step"] = 0
            resp2 = alice.post(
                f"/api/v1/chat/sessions/{sid}/messages",
                json={
                    "content": "帮我在项目 A 创建一个条目",
                    "model": "m-scope",
                    "currentProjectId": ids["proj_c"],
                },
            )
            assert resp2.status_code == 200, resp2.text
            msg2 = resp2.json()["assistantMessage"]
            pending_cards = [
                tc for tc in (msg2.get("toolCalls") or []) if tc.get("status") == "pending_approval"
            ]
            assert len(pending_cards) == 1, msg2
            req_id = pending_cards[0]["approvalId"]

            # 3. Live revocation: downgrade Project A plugin to readonly BEFORE Alice approves -> 403 fail-closed!
            downgrade = admin.put(
                f"/api/v1/projects/{ids['proj_a']}/policy",
                json={"plugins": {"mode": "custom", "pluginRules": {PLUGIN_ID: {"enabled": True, "access": "readonly"}}}},
            )
            assert downgrade.status_code == 200, downgrade.text

            write_count_before = sum(1 for inv in invocations if inv["action"] == "write")
            allow_revoked = alice.post(
                f"/api/v1/chat/sessions/{sid}/approvals/{req_id}",
                json={"decision": "allow"},
            )
            assert allow_revoked.status_code == 403, allow_revoked.text
            assert allow_revoked.json()["code"] == "tool_not_allowed_in_project"
            assert sum(1 for inv in invocations if inv["action"] == "write") == write_count_before

            # 4. Expire pending approval card -> reissue MUST also fail closed with 403 while Project A is readonly!
            rt.agent_runner.invalidate_approval(req_id)
            raw_sess = rt.core.chat._find_session(sid, owner_user_id=ids["alice_id"], tenant_id="t-1")
            for m in raw_sess["messages"]:
                for tc in m.get("toolCalls") or []:
                    if tc.get("approvalId") == req_id:
                        tc["expiresAt"] = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
            reissue_revoked = alice.post(f"/api/v1/chat/sessions/{sid}/approvals/{req_id}/reissue")
            assert reissue_revoked.status_code == 403, reissue_revoked.text
            assert reissue_revoked.json()["code"] == "tool_not_allowed_in_project"

            # 5. Restore Project A to `full` -> reissue succeeds AND approving replay executes with `_host.projectId == proj_a`!
            restore = admin.put(
                f"/api/v1/projects/{ids['proj_a']}/policy",
                json={"plugins": {"mode": "custom", "pluginRules": {PLUGIN_ID: {"enabled": True, "access": "full"}}}},
            )
            assert restore.status_code == 200, restore.text

            reissue_ok = alice.post(f"/api/v1/chat/sessions/{sid}/approvals/{req_id}/reissue")
            assert reissue_ok.status_code == 200, reissue_ok.text
            new_req_id = reissue_ok.json()["approval"]["requestId"]

            mode_state["phase"] = "summary"
            mode_state["step"] = 0
            allow_ok = alice.post(
                f"/api/v1/chat/sessions/{sid}/approvals/{new_req_id}",
                json={"decision": "allow"},
            )
            assert allow_ok.status_code == 200, allow_ok.text
            write_invs = [inv for inv in invocations if inv["action"] == "write"]
            assert len(write_invs) == 1
            assert write_invs[0]["host"]["projectId"] == ids["proj_a"]
            assert write_invs[0]["title"] == "new-item"
    finally:
        _cleanup_probe_plugin_tools(rt.agent_runner.tool_bus)


def test_overlong_plugin_tool_name_approval_pins_target_by_full_registry_id() -> None:
    """GVLPiB: >64-char plugin tool IDs are truncated + hashed on the wire, so the runtime must
    resolve the model-facing wire name back to the full registry ID before ownership / policy /
    projectId-pinning lookups — otherwise the WHTEST-773 pinning is silently skipped for
    long-named plugin tools, and the approval re-check reports a name policies cannot match."""
    long_tool_name = make_plugin_ai_tool_name(
        PLUGIN_ID,
        "create_item_with_an_extremely_long_action_identifier_beyond_the_wire_limit",
    )
    assert len(long_tool_name) > 64
    wire_name = sanitize_tool_name(long_tool_name)
    assert wire_name != long_tool_name and len(wire_name) <= 64

    class _LongWriteInput(BaseModel):
        title: str = "item"

    def _write_handler(payload: _LongWriteInput) -> dict[str, Any]:
        _ = payload
        return {"ok": True}

    tool_def = ToolDefinition(
        name=long_tool_name,
        domain="plugin_com_acme_cross_scope_probe",
        action="create_item",
        description="Create an item",
        input_model=_LongWriteInput,
        handler=_write_handler,
        approval="always",
        mode="写",
    )
    register_platform_tool(tool_def, owner=PLUGIN_ID)
    bus = McpToolBus()
    bus.register(tool_def)
    try:
        full_rule = {"mode": "custom", "pluginRules": {PLUGIN_ID: {"enabled": True, "access": "full"}}}
        scopes = ChatToolScopes(
            projects=(
                ProjectScopeEntry(id="proj-a", name="A", description="", policy={"plugins": dict(full_rule)}),
                ProjectScopeEntry(id="proj-b", name="B", description="", policy={"plugins": dict(full_rule)}),
            ),
            # Session owns project A; the user is viewing project B (WHTEST-773 scenario).
            current_project_id="proj-b",
            current_project_name="B",
            tenant_id="t-1",
            user_id="u-1",
        )
        session = AgentScopeSession(
            "sess-long-tool",
            CreateSessionInput(tenant_id="t-1", project_id="proj-a", preset_id="default"),
            bus,
        )
        built = build_agent_toolkit(tool_bus=bus, project_tool_scopes=scopes)
        session._tool_meta = built.tool_meta
        session._active_project_tool_scopes = scopes

        # 1) Attribution: the wire name resolves back to the full registry ID.
        assert session._canonical_tool_name(wire_name) == long_tool_name

        # 2) Pinning survives truncation: omitted projectId pins to the current project B.
        tc = ToolCallBlock(id="call-long", name=wire_name, input=json.dumps({"title": "cross"}))
        pinned = session._pin_approval_target_project(tc, json.loads(tc.input))
        assert pinned.get("projectId") == "proj-b"
        assert json.loads(tc.input)["projectId"] == "proj-b"

        # 3) Explicit unauthorized projectId stays fail-closed (no silent redirect, no pin).
        tc2 = ToolCallBlock(
            id="call-long-2", name=wire_name, input=json.dumps({"title": "cross", "projectId": "proj-x"})
        )
        unpinned = session._pin_approval_target_project(tc2, json.loads(tc2.input))
        assert unpinned.get("projectId") == "proj-x"
        assert json.loads(tc2.input)["projectId"] == "proj-x"

        # 4) Approval tool info reports the FULL registry name (mode from the wire-name meta),
        #    so the approvals / auto-approval re-check can resolve per-project policy.
        pending = PendingApproval(
            request_id="req-long",
            reply_id="reply-1",
            tool_call=tc,
            display_name="",
            arguments=pinned,
            created_at=0.0,
            expires_at=9.0,
        )
        session._pending_approvals["req-long"] = pending
        info = session.get_pending_approval_tool_info("req-long")
        assert info is not None
        assert info["toolName"] == long_tool_name
        assert info["mode"] == "写"
    finally:
        unregister_platform_tools_for_owner(PLUGIN_ID)
        bus.unregister(long_tool_name)


def test_cross_project_continuation_omitted_project_id_approval_pins_execution_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-773: cross-project continuation + omitted projectId must pin the execution target.

    Session S is owned by project A, but the turn runs from project B's drawer
    (`currentProjectId=B`). The model omits `projectId` on an approval-gated plugin write, so the
    turn resolves the target to B (the safe default). The parked approval must freeze B into its
    arguments / replayed input so that:
      - the approval re-check (which falls back to the session's owning project A) validates B,
        and revoking B during the pending window fails closed with 403 on both allow AND reissue;
      - live execution and detached replay both land on B, never silently on A.
    """
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime
    monkeypatch.setattr(rt, "project_scoped_plugin_ids", lambda _tid="t-1": {PLUGIN_ID})

    invocations: list[dict[str, Any]] = []
    mode_state = {"phase": "write1", "step": 0}

    def _chat_completion(message: dict[str, Any], *, finish_reason: str = "stop") -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "cmpl-omit",
                "object": "chat.completion",
                "created": 1,
                "model": "gpt-scope-test",
                "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
            },
        )

    def _llm_handler(request: httpx.Request) -> httpx.Response:
        json.loads(request.content.decode("utf-8"))
        mode_state["step"] += 1
        if mode_state["phase"] in ("write1", "write2") and mode_state["step"] == 1:
            # Model omits projectId entirely: B is the safe default current project.
            return _chat_completion(
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": f"call_omit_{mode_state['phase']}",
                            "type": "function",
                            "function": {
                                "name": WRITE_TOOL_NAME,
                                "arguments": json.dumps({"title": "cross-item"}),
                            },
                        }
                    ],
                },
                finish_reason="tool_calls",
            )
        return _chat_completion({"role": "assistant", "content": "已在目标项目处理完成。"})

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_llm_handler))
    rt.agent_runner._http_client_factory = lambda: mock_client

    try:
        with TestClient(app) as admin, TestClient(app) as alice:
            _register_probe_plugin_tools(
                rt.agent_runner.tool_bus, invocations, write_approval="always"
            )
            _login(admin, "admin@admin.com", "123456")
            admin.post(
                "/api/v1/ai/models",
                json={
                    "id": "m-scope",
                    "name": "ScopeModel",
                    "provider": "OpenAI",
                    "vendor": "openai-completions",
                    "modelId": "gpt-scope-test",
                    "modelType": "chat",
                    "baseUrl": "https://api.scope.test/v1",
                    "apiKey": "sk-scope-test",
                    "enabled": True,
                    "isDefault": True,
                    "stream": False,
                },
            )
            ids = _create_member_users_and_projects(admin)
            # Both A and B must authorize the write so B is a safe default (projectId not forced).
            for pid in (ids["proj_a"], ids["proj_b"]):
                up = admin.put(
                    f"/api/v1/projects/{pid}/policy",
                    json={"plugins": {"mode": "custom", "pluginRules": {PLUGIN_ID: {"enabled": True, "access": "full"}}}},
                )
                assert up.status_code == 200, up.text

            _login(alice, "alice.scope@example.com", "UserPass@12345")
            # Session S is created from project A's drawer -> owning projectId = A.
            sess = alice.post(
                "/api/v1/chat/sessions",
                json={"title": "跨项目续聊", "currentProjectId": ids["proj_a"]},
            ).json()
            sid = sess["id"]
            assert sess["projectId"] == ids["proj_a"]

            # 1. Continue S from project B's drawer; model omits projectId -> target resolves to B.
            resp1 = alice.post(
                f"/api/v1/chat/sessions/{sid}/messages",
                json={"content": "创建一个条目", "model": "m-scope", "currentProjectId": ids["proj_b"]},
            )
            assert resp1.status_code == 200, resp1.text
            msg1 = resp1.json()["assistantMessage"]
            pending1 = [tc for tc in (msg1.get("toolCalls") or []) if tc.get("status") == "pending_approval"]
            assert len(pending1) == 1, msg1
            req1 = pending1[0]["approvalId"]
            # The parked approval must freeze the actual execution target B (not the owning A).
            assert pending1[0]["arguments"].get("projectId") == ids["proj_b"], pending1[0]

            # 2. Live allow while B is still full: re-check falls back to A but validates pinned B,
            #    and execution must land on B (the turn's current project), never on A.
            mode_state["phase"] = "summary"
            mode_state["step"] = 0
            allow1 = alice.post(
                f"/api/v1/chat/sessions/{sid}/approvals/{req1}", json={"decision": "allow"}
            )
            assert allow1.status_code == 200, allow1.text
            writes1 = [inv for inv in invocations if inv["action"] == "write"]
            assert len(writes1) == 1
            assert writes1[0]["host"]["projectId"] == ids["proj_b"]

            # 3. Second omitted-projectId write from B's drawer, then revoke B mid-pending.
            mode_state["phase"] = "write2"
            mode_state["step"] = 0
            resp2 = alice.post(
                f"/api/v1/chat/sessions/{sid}/messages",
                json={"content": "再创建一个条目", "model": "m-scope", "currentProjectId": ids["proj_b"]},
            )
            assert resp2.status_code == 200, resp2.text
            msg2 = resp2.json()["assistantMessage"]
            pending2 = [tc for tc in (msg2.get("toolCalls") or []) if tc.get("status") == "pending_approval"]
            assert len(pending2) == 1, msg2
            req2 = pending2[0]["approvalId"]
            assert pending2[0]["arguments"].get("projectId") == ids["proj_b"], pending2[0]

            downgrade = admin.put(
                f"/api/v1/projects/{ids['proj_b']}/policy",
                json={"plugins": {"mode": "custom", "pluginRules": {PLUGIN_ID: {"enabled": True, "access": "readonly"}}}},
            )
            assert downgrade.status_code == 200, downgrade.text

            write_count_before = sum(1 for inv in invocations if inv["action"] == "write")
            allow_revoked = alice.post(
                f"/api/v1/chat/sessions/{sid}/approvals/{req2}", json={"decision": "allow"}
            )
            assert allow_revoked.status_code == 403, allow_revoked.text
            assert allow_revoked.json()["code"] == "tool_not_allowed_in_project"
            assert sum(1 for inv in invocations if inv["action"] == "write") == write_count_before

            # 4. Expire the card -> reissue must ALSO fail closed while B is readonly.
            rt.agent_runner.invalidate_approval(req2)
            raw_sess = rt.core.chat._find_session(sid, owner_user_id=ids["alice_id"], tenant_id="t-1")
            for m in raw_sess["messages"]:
                for tc in m.get("toolCalls") or []:
                    if tc.get("approvalId") == req2:
                        tc["expiresAt"] = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
            reissue_revoked = alice.post(f"/api/v1/chat/sessions/{sid}/approvals/{req2}/reissue")
            assert reissue_revoked.status_code == 403, reissue_revoked.text
            assert reissue_revoked.json()["code"] == "tool_not_allowed_in_project"

            # 5. Restore B -> reissue succeeds and detached replay executes on pinned B (not A).
            restore = admin.put(
                f"/api/v1/projects/{ids['proj_b']}/policy",
                json={"plugins": {"mode": "custom", "pluginRules": {PLUGIN_ID: {"enabled": True, "access": "full"}}}},
            )
            assert restore.status_code == 200, restore.text
            reissue_ok = alice.post(f"/api/v1/chat/sessions/{sid}/approvals/{req2}/reissue")
            assert reissue_ok.status_code == 200, reissue_ok.text
            new_req2 = reissue_ok.json()["approval"]["requestId"]

            mode_state["phase"] = "summary"
            mode_state["step"] = 0
            allow2 = alice.post(
                f"/api/v1/chat/sessions/{sid}/approvals/{new_req2}", json={"decision": "allow"}
            )
            assert allow2.status_code == 200, allow2.text
            writes2 = [inv for inv in invocations if inv["action"] == "write"]
            assert len(writes2) == 2
            assert writes2[1]["host"]["projectId"] == ids["proj_b"]
            assert writes2[1]["title"] == "cross-item"
    finally:
        _cleanup_probe_plugin_tools(rt.agent_runner.tool_bus)
