"""项目新建/编辑侧边栏（基本信息/成员）与精细化治理策略（MCP/Skill/插件/大模型）回归测试。"""

from __future__ import annotations

import asyncio
import io
import json
import pickle
import zipfile
from pathlib import Path

import httpx2
import pytest
from fastapi.testclient import TestClient
from wharttest_ai import build_agent_toolkit
from wharttest_contracts import Project, ProjectMember, RoleRecord
from wharttest_server.app import create_app
from wharttest_server.asgi_client import AsgiTestClient
from wharttest_server.runtime import PlatformRuntime
from wharttest_services.identity import CoreIdentityService


def _make_zip(files: dict[str, bytes | str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path, content in files.items():
            raw = content.encode("utf-8") if isinstance(content, str) else content
            zf.writestr(path, raw)
    return buf.getvalue()


REPO_ROOT = Path(__file__).resolve().parents[1]
T1_WORKER_SRC = (REPO_ROOT / "tests" / "fixtures" / "t1_jsonrpc_worker.py").read_bytes()


def _install_sample_plugin(client: TestClient, plugin_id: str = "com.acme.policy-probe") -> None:
    manifest = f"""manifestVersion: 1
id: {plugin_id}
name: Policy Probe Plugin
version: 1.0.0
apiVersion: "1.x"
kind: module
tier: T1
distribution: source
description: Sample T1 module plugin for project policy tests
source:
  repo: https://github.com/acme/policy-probe
  ref: v1.0.0
  lockfile: uv.lock
  build: dockerfile
  license: MIT
  checksum: sha256:abcdef123456
entry:
  transport: stdio
  command:
    - python
    - -u
    - worker.py
permissions:
  - project.view
data:
  class: none
client:
  runtime: iframe
  entry: index.html
  sdk: "^1.0"
  slots:
    - slot: nav.item
      id: policy-probe.nav
      label: Policy Probe
      order: 65
      path: /policy-probe
      permission: project.view
      contract: nav.item@1
    - slot: page.route
      id: policy-probe.page
      label: Policy Probe
      order: 65
      path: /policy-probe
      permission: project.view
      contract: page.route@1
"""
    pkg = _make_zip(
        {
            "wharttest.plugin.yaml": manifest,
            "worker.py": T1_WORKER_SRC,
            "index.html": "<!doctype html><html><body>probe</body></html>",
        }
    )
    resp = client.post(
        "/api/v1/plugins/install-offline",
        files={"file": ("policy-probe-1.0.0.zip", pkg, "application/zip")},
    )
    assert resp.status_code == 200, resp.text
    if not resp.json().get("enabled"):
        en = client.post(f"/api/v1/plugins/{plugin_id}/enable")
        assert en.status_code == 200, en.text


def _seed_ai_resources(rt: PlatformRuntime, tmp_path: Path) -> None:
    gw = rt.core.ai_gateway
    gw.save_model(
        {
            "id": "m-allowed",
            "name": "DeepSeek Allowed",
            "provider": "DeepSeek",
            "modelId": "deepseek-chat",
            "baseUrl": "https://api.deepseek.com/v1",
            "apiKey": "sk-secret-allowed-1234",
            "enabled": True,
            "isDefault": False,
        }
    )
    gw.save_model(
        {
            "id": "m-blocked",
            "name": "GPT Blocked",
            "provider": "OpenAI",
            "modelId": "gpt-4o",
            "baseUrl": "https://api.openai.com/v1",
            "apiKey": "sk-secret-blocked-5678",
            "enabled": True,
            "isDefault": True,
        }
    )
    gw.add_external_mcp(
        {
            "id": "srv-a",
            "name": "Server A",
            "transport": "HTTP",
            "command": "https://mcp-a.example.com/mcp",
            "authToken": "tok-secret-mcp-a",
        }, user_id="u-admin", can_manage=True,
    )
    gw._external_mcp["srv-a"]["status"] = "已连接"
    gw._external_mcp["srv-a"]["tools"] = [
        {"name": "tool_read", "description": "Read items"},
        {"name": "tool_write", "description": "Write items"},
    ]
    gw._external_mcp["srv-a"]["toolsCount"] = 2

    gw.add_external_mcp(
        {
            "id": "srv-b",
            "name": "Server B",
            "transport": "HTTP",
            "command": "https://mcp-b.example.com/mcp",
            "authToken": "tok-secret-mcp-b",
        }, user_id="u-admin", can_manage=True,
    )
    gw._external_mcp["srv-b"]["status"] = "已连接"
    gw._external_mcp["srv-b"]["tools"] = [{"name": "other_tool", "description": "Other"}]
    gw._external_mcp["srv-b"]["toolsCount"] = 1

    skill_a_dir = tmp_path / "skills" / "skill-a"
    skill_a_dir.mkdir(parents=True)
    skill_a_md = skill_a_dir / "SKILL.md"
    skill_a_md.write_text("---\nname: skill-a\ndescription: Skill A\n---\nBody A\n", encoding="utf-8")
    gw._skills["skill-a"] = {
        "id": "skill-a",
        "name": "Skill A",
        "category": "general",
        "categoryLabel": "通用",
        "version": "1.0.0",
        "enabled": True,
        "description": "Skill A",
        "tags": ["qa"],
        "calls": 0,
        "source": "local",
        "path": str(skill_a_md),
    }

    skill_b_dir = tmp_path / "skills" / "skill-b"
    skill_b_dir.mkdir(parents=True)
    skill_b_md = skill_b_dir / "SKILL.md"
    skill_b_md.write_text("---\nname: skill-b\ndescription: Skill B\n---\nBody B\n", encoding="utf-8")
    gw._skills["skill-b"] = {
        "id": "skill-b",
        "name": "Skill B",
        "category": "general",
        "categoryLabel": "通用",
        "version": "1.0.0",
        "enabled": True,
        "description": "Skill B",
        "tags": ["qa"],
        "calls": 0,
        "source": "local",
        "path": str(skill_b_md),
    }


def test_project_policy_options_returns_resources_without_secrets_or_core_plugins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    rt = PlatformRuntime()
    app = create_app(rt)
    _seed_ai_resources(rt, tmp_path)

    with TestClient(app) as client:
        _install_sample_plugin(client)
        r = client.get("/api/v1/projects/options")
        assert r.status_code == 200, r.text
        data = r.json()

        assert any(u["displayName"] == "管理员" for u in data["users"])
        assert {m["id"] for m in data["models"]} == {"m-allowed", "m-blocked"}
        assert {"srv-a", "srv-b"}.issubset({s["id"] for s in data["mcpServers"]})
        srv_a = next(s for s in data["mcpServers"] if s["id"] == "srv-a")
        assert [t["name"] for t in srv_a["tools"]] == ["tool_read", "tool_write"]
        assert {"skill-a", "skill-b"}.issubset({sk["id"] for sk in data["skills"]})
        plugin_ids = {p["id"] for p in data["plugins"]}
        assert "com.acme.policy-probe" in plugin_ids
        assert not any(pid.startswith("wharttest.core.") for pid in plugin_ids)
        assert any(t["name"] == "wharttest__quickchat_get_config" for t in data["platformTools"])

        raw_dump = json.dumps(data, ensure_ascii=False)
        for secret in (
            "sk-secret-allowed-1234",
            "sk-secret-blocked-5678",
            "tok-secret-mcp-a",
            "passwordHash",
            "mfaSecret",
        ):
            assert secret not in raw_dump


def test_create_update_project_members_and_policy_with_rbac_and_legacy_compat(tmp_path: Path) -> None:
    rt = PlatformRuntime()
    app = create_app(rt)

    rt.core.identity._roles["writer_only"] = RoleRecord(
        id="writer_only",
        code="writer_only",
        name="Writer Only",
        role_type="自定义",
        permissions=["project.view", "project.write"],
    )
    rt.core.identity._roles["member_only"] = RoleRecord(
        id="member_only",
        code="member_only",
        name="Member Only",
        role_type="自定义",
        permissions=["project.view", "project.member.manage"],
    )

    with AsgiTestClient(app) as client:
        # Backward compat: omitting members preserves empty _project_members until added explicitly
        legacy_create = client.post(
            "/api/v1/projects",
            json={"name": "Legacy Project", "key": "legacy-proj"},
        )
        assert legacy_create.status_code == 200
        assert legacy_create.json()["membersCount"] == 0
        assert legacy_create.json()["policy"]["mcp"]["mode"] == "all"

        # WHTEST-726：项目成员必须是平台在用用户，先建出「张三」再建项目。
        invite_member = client.post(
            "/api/v1/users/invite",
            json={
                "email": "invite-policy-admin@example.com",
                "displayName": "张三",
                "role": "admin",
                "initialPassword": "RbacGuard#2026",
            },
        )
        assert invite_member.status_code == 200, invite_member.text

        # Atomic create with members + custom policy
        policy_payload = {
            "mcp": {
                "mode": "custom",
                "serverRules": {
                    "srv-a": {"enabled": True, "toolMode": "allowlist", "allowedTools": ["tool_read"]}
                },
                "platformToolMode": "none",
                "allowedPlatformTools": [],
            },
            "skills": {"mode": "custom", "allowedSkillIds": ["skill-a"]},
            "plugins": {
                "mode": "custom",
                "pluginRules": {"com.acme.policy-probe": {"enabled": True, "access": "readonly"}},
            },
            "models": {
                "mode": "custom",
                "allowedModelIds": ["m-allowed"],
                "defaultModelId": "m-allowed",
            },
        }
        r_create = client.post(
            "/api/v1/projects",
            json={
                "name": "Governed Project",
                "key": "governed-proj",
                "description": "Scoped workspace",
                "members": [
                    {"name": "管理员", "systemRole": "管理员", "owner": False},
                    {"name": "张三", "systemRole": "成员", "owner": True},
                ],
                "policy": policy_payload,
            },
        )
        assert r_create.status_code == 200, r_create.text
        created = r_create.json()
        assert created["owner"] == "张三"
        assert created["membersCount"] == 2
        assert created["policy"]["models"]["defaultModelId"] == "m-allowed"
        # WHTEST-1470：读写档位下线——请求里的 readonly 在模型入口收敛为 full（存量口径兼容）。
        assert created["policy"]["plugins"]["pluginRules"]["com.acme.policy-probe"]["access"] == "full"

        members = client.get("/api/v1/projects/governed-proj/members").json()["items"]
        assert next(m for m in members if m["name"] == "管理员")["userId"] == "u-admin"

        # RBAC check: writer_only cannot send members on PUT/POST, succeeds without members
        rt.core.identity.set_role("writer_only")
        rt.core.identity.current_display_name = "Writer User"
        r_write_create_denied = client.post(
            "/api/v1/projects",
            json={
                "name": "Writer Denied",
                "key": "writer-denied",
                "members": [{"name": "Writer User", "systemRole": "管理员", "owner": True}],
            },
        )
        assert r_write_create_denied.status_code == 403
        r_write_create_ok = client.post(
            "/api/v1/projects",
            json={"name": "Writer Own", "key": "writer-own"},
        )
        assert r_write_create_ok.status_code == 200

        # member_only can replace members on visible project via PUT /members, cannot PUT project itself
        rt.core.identity.set_role("admin")
        # WHTEST-726：成员必须对得上真实用户，先邀请「Member Mgr」再入组。
        invite_mgr = client.post(
            "/api/v1/users/invite",
            json={
                "email": "member-mgr@example.com",
                "displayName": "Member Mgr",
                "role": "admin",
                "initialPassword": "RbacGuard#2026",
            },
        )
        assert invite_mgr.status_code == 200, invite_mgr.text
        mgr_user_id = str(invite_mgr.json()["id"])
        client.post(
            "/api/v1/projects/governed-proj/members",
            json={"name": "Member Mgr", "systemRole": "管理员"},
        )
        rt.core.identity.set_role("member_only")
        rt.core.identity.current_display_name = "Member Mgr"
        # WHTEST-726 后成员行带真实 user_id，可见性按 user_id 匹配：把会话指到刚邀请的用户。
        rt.core.identity.current_user_id = mgr_user_id

        assert (
            client.put("/api/v1/projects/governed-proj", json={"name": "Hijack"}).status_code == 403
        )
        r_rep = client.put(
            "/api/v1/projects/governed-proj/members",
            json={
                "items": [
                    {"name": "Member Mgr", "systemRole": "管理员", "owner": True},
                    {"name": "管理员", "systemRole": "成员", "owner": False},
                ]
            },
        )
        assert r_rep.status_code == 200, r_rep.text
        assert r_rep.json()["total"] == 2
        assert next(m["name"] for m in r_rep.json()["items"] if m["owner"]) == "Member Mgr"


def test_project_model_scope_filtering_and_chat_enforcement(tmp_path: Path) -> None:
    rt = PlatformRuntime()
    app = create_app(rt)
    _seed_ai_resources(rt, tmp_path)

    with AsgiTestClient(app) as client:
        client.post(
            "/api/v1/projects",
            json={
                "name": "Model Scoped",
                "key": "model-scoped",
                "policy": {
                    "models": {
                        "mode": "custom",
                        "allowedModelIds": ["m-allowed"],
                        "defaultModelId": "m-allowed",
                    }
                },
            },
        )
        client.post("/api/v1/projects/model-scoped/select")

        # Global endpoint stays unfiltered for settings & existing callers
        r_global = client.get("/api/v1/ai/models")
        assert r_global.status_code == 200
        assert {m["id"] for m in r_global.json()["items"]} == {"m-allowed", "m-blocked"}

        # Project-scoped endpoint filters & marks project default
        r_scoped = client.get("/api/v1/ai/models", params={"project_scope": "true"})
        assert r_scoped.status_code == 200
        scoped_data = r_scoped.json()
        assert [m["id"] for m in scoped_data["items"]] == ["m-allowed"]
        assert scoped_data["defaultChatModel"] == "DeepSeek Allowed"
        assert scoped_data["items"][0]["isDefault"] is True

        # Chat session & QuickChat block disallowed model with 403
        sess = client.post("/api/v1/chat/sessions", json={"title": "Model Scope Test"}).json()
        r_send_blocked = client.post(
            f"/api/v1/chat/sessions/{sess['id']}/messages",
            json={"content": "hello", "model": "m-blocked"},
        )
        assert r_send_blocked.status_code == 403
        assert r_send_blocked.json()["code"] == "model_not_allowed_in_project"
        # Ensure rejected request did not append an orphan user message
        assert client.get(f"/api/v1/chat/sessions/{sess['id']}").json()["messageCount"] == 0

        r_quick_blocked = client.post(
            "/api/v1/chat/quick",
            json={"question": "hi", "model": "m-blocked"},
        )
        assert r_quick_blocked.status_code == 403
        assert r_quick_blocked.json()["code"] == "model_not_allowed_in_project"


def test_mcp_skill_and_platform_tool_filtering_in_ai_toolkit(tmp_path: Path) -> None:
    rt = PlatformRuntime()
    _seed_ai_resources(rt, tmp_path)
    gw = rt.core.ai_gateway

    def _mcp_transport(headers: dict[str, str] | None = None, timeout: float | None = None) -> httpx2.AsyncClient:
        def _handler(request: httpx2.Request) -> httpx2.Response:
            if request.method == "GET":
                return httpx2.Response(405)
            body = json.loads(request.content.decode("utf-8"))
            method = body.get("method")
            req_id = body.get("id")
            if method == "initialize":
                return httpx2.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {"tools": {}},
                            "serverInfo": {"name": "srv-a", "version": "1.0.0"},
                        },
                    },
                )
            if method == "notifications/initialized":
                return httpx2.Response(202)
            if method == "tools/list":
                return httpx2.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "tools": [
                                {"name": "tool_read", "description": "Read", "inputSchema": {"type": "object"}},
                                {"name": "tool_write", "description": "Write", "inputSchema": {"type": "object"}},
                            ]
                        },
                    },
                )
            return httpx2.Response(404)

        return httpx2.AsyncClient(transport=httpx2.MockTransport(_handler))

    policy_dict = {
        "mcp": {
            "mode": "custom",
            "serverRules": {
                "srv-a": {"enabled": True, "toolMode": "allowlist", "allowedTools": ["tool_read"]},
                "srv-b": {"enabled": False, "toolMode": "all", "allowedTools": []},
            },
            "platformToolMode": "none",
            "allowedPlatformTools": [],
        },
        "skills": {"mode": "custom", "allowedSkillIds": ["skill-a"]},
    }

    async def _verify() -> None:
        built = build_agent_toolkit(
            ai_gateway=gw,
            project_policy=policy_dict,
            mcp_http_client_factory=_mcp_transport,
        )
        assert "wharttest__quickchat_get_config" not in built.tool_meta
        assert "wharttest__quickchat_set_avatar" not in built.tool_meta
        mcps = built.toolkit.tool_groups[0].mcps
        assert len(mcps) == 1
        assert mcps[0].server_id == "srv-a"
        mcp_tools = await mcps[0].list_tools()
        assert [t.name for t in mcp_tools] == ["mcp__srv-a__tool_read"]
        assert built.skill_loader is not None
        loaded_skills = await built.skill_loader.list_skills()
        assert [s.name for s in loaded_skills] == ["skill-a"]

        # Empty allowlist disables server mounting completely
        empty_mcp_policy = {
            "mcp": {
                "mode": "custom",
                "serverRules": {
                    "srv-a": {"enabled": True, "toolMode": "allowlist", "allowedTools": []},
                },
                "platformToolMode": "allowlist",
                "allowedPlatformTools": ["wharttest__quickchat_get_config"],
            },
            "skills": {"mode": "custom", "allowedSkillIds": []},
        }
        built_empty = build_agent_toolkit(
            ai_gateway=gw,
            project_policy=empty_mcp_policy,
            mcp_http_client_factory=_mcp_transport,
        )
        assert len(built_empty.toolkit.tool_groups[0].mcps) == 0
        assert "wharttest__quickchat_get_config" in built_empty.tool_meta
        assert "wharttest__quickchat_set_avatar" not in built_empty.tool_meta
        assert built_empty.skill_loader is None
        assert built_empty.toolkit.tool_groups[0].skills_or_loaders == []

    asyncio.run(_verify())

    # 流程 SOP 已改为「参考 / 地图」模式：SOP 只作为提示注入同一个单智能体，不再有独立的步骤工具箱，
    # 项目 MCP / Skills 白名单由上面 build_agent_toolkit 的断言覆盖（对话回合走的是同一个工具箱）。


def test_project_plugin_policy_composition_etag_and_runtime_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    rt = PlatformRuntime()
    app = create_app(rt)

    with TestClient(app) as client:
        _install_sample_plugin(client)
        client.post("/api/v1/projects", json={"name": "Plugin Scope", "key": "plugin-scope"})
        client.post("/api/v1/projects/plugin-scope/select")

        # 1. Default (all): plugin visible & GET/POST allowed
        comp_all = client.get("/api/ui/composition").json()
        etag_all = comp_all["etag"]
        assert any(r["path"] == "/policy-probe" for r in comp_all["routes"])
        signed_iframe_all = next(
            s["data"]["iframeUrl"]
            for s in comp_all["slots"]["page.route"]
            if s["id"] == "policy-probe.page"
        )
        assert signed_iframe_all.startswith("/api/v1/plugin-assets/s/")
        assert client.get(signed_iframe_all).status_code == 200
        assert client.get("/api/v1/x/com.acme.policy-probe/sync").status_code == 200
        assert client.post("/api/v1/x/com.acme.policy-probe/sync", json={"project": "plugin-scope"}).status_code == 200

        # 2. Legacy readonly rule (WHTEST-1470：档位下线，入口收敛为 full)：读写都放行，
        #    GET / POST 均成功；deny（未勾选）仍是唯一的禁用通道（见第 3 步）。
        r_ro = client.put(
            "/api/v1/projects/plugin-scope",
            json={
                "policy": {
                    "plugins": {
                        "mode": "custom",
                        "pluginRules": {
                            "com.acme.policy-probe": {"enabled": True, "access": "readonly"}
                        },
                    }
                }
            },
        )
        assert r_ro.status_code == 200
        assert r_ro.json()["policy"]["plugins"]["pluginRules"]["com.acme.policy-probe"]["access"] == "full"
        comp_ro = client.get("/api/ui/composition").json()
        assert comp_ro["etag"] != etag_all
        assert any(r["path"] == "/policy-probe" for r in comp_ro["routes"])
        signed_iframe_ro = next(
            s["data"]["iframeUrl"]
            for s in comp_ro["slots"]["page.route"]
            if s["id"] == "policy-probe.page"
        )
        assert client.get("/api/v1/x/com.acme.policy-probe/sync").status_code == 200
        assert client.get(signed_iframe_ro).status_code == 200
        r_post_ro = client.post("/api/v1/x/com.acme.policy-probe/sync", json={"project": "plugin-scope"})
        assert r_post_ro.status_code == 200

        # 3. Deny (custom allowlist empty / disabled): removed from composition, ETag changes, 403 on access
        r_deny = client.put(
            "/api/v1/projects/plugin-scope",
            json={"policy": {"plugins": {"mode": "custom", "pluginRules": {}}}},
        )
        assert r_deny.status_code == 200
        comp_deny = client.get("/api/ui/composition").json()
        assert comp_deny["etag"] != comp_ro["etag"]
        assert not any(r["path"] == "/policy-probe" for r in comp_deny["routes"])
        r_get_deny = client.get("/api/v1/x/com.acme.policy-probe/sync")
        assert r_get_deny.status_code == 403
        assert r_get_deny.json()["code"] == "plugin_denied_by_project"
        r_asset_deny = client.get("/api/v1/plugin-assets/com.acme.policy-probe/1.0.0/index.html")
        assert r_asset_deny.status_code == 403
        assert r_asset_deny.json()["code"] == "plugin_denied_by_project"
        # Previously issued signed URL for this project is also denied 403 when policy flips to deny
        r_signed_deny = client.get(signed_iframe_ro)
        assert r_signed_deny.status_code == 403
        assert r_signed_deny.json()["code"] == "plugin_denied_by_project"
        # Core platform endpoints remain unaffected
        assert client.get("/api/v1/projects").status_code == 200


def test_legacy_snapshot_compatibility_for_project_policy() -> None:
    svc = CoreIdentityService()
    legacy_proj = Project(id="old-proj", tenant_id="t-1", name="Old Project")
    object.__delattr__(legacy_proj, "policy")
    legacy_member = ProjectMember(name="管理员", system_role="管理员", owner=True)
    object.__delattr__(legacy_member, "user_id")

    svc._projects["old-proj"] = legacy_proj
    svc._project_members["old-proj"] = [legacy_member]
    delattr(svc, "_project_policies")

    # Roundtrip pickle simulation
    restored: CoreIdentityService = pickle.loads(pickle.dumps(svc))
    proj = restored.get_project("old-proj")
    assert proj.policy.mcp.mode == "all"
    assert restored.get_project_policy("old-proj").models.mode == "all"
    members = restored.get_project_members("old-proj")["items"]
    assert members[0]["userId"] == ""
    assert restored.delete_project("old-proj")["deleted"] == "old-proj"


def test_project_policy_write_requires_policy_manage_permission() -> None:
    rt = PlatformRuntime()
    app = create_app(rt)
    identity = rt.core.identity

    identity._roles["writer_only"] = RoleRecord(
        id="writer_only",
        code="writer_only",
        name="Writer Only",
        role_type="自定义",
        permissions=["project.view", "project.write"],
    )
    identity._roles["policy_only"] = RoleRecord(
        id="policy_only",
        code="policy_only",
        name="Policy Only",
        role_type="自定义",
        permissions=["project.view", "project.policy.manage"],
    )
    identity._roles["writer_with_policy"] = RoleRecord(
        id="writer_with_policy",
        code="writer_with_policy",
        name="Writer With Policy",
        role_type="自定义",
        permissions=["project.view", "project.write", "project.policy.manage"],
    )

    strict_policy = {
        "models": {
            "mode": "custom",
            "allowedModelIds": ["m-allowed"],
            "defaultModelId": "m-allowed",
        }
    }

    with AsgiTestClient(app) as client:
        # WHTEST-726：项目成员必须是平台在用用户，先把三个成员对应的平台用户邀请出来。
        invited_ids: dict[str, str] = {}
        for display_name, email in (
            ("Writer User", "writer-user@example.com"),
            ("Policy User", "policy-user@example.com"),
            ("Full User", "full-user@example.com"),
        ):
            invited = client.post(
                "/api/v1/users/invite",
                json={
                    "email": email,
                    "displayName": display_name,
                    "role": "admin",
                    "initialPassword": "RbacGuard#2026",
                },
            )
            assert invited.status_code == 200, invited.text
            invited_ids[display_name] = str(invited.json()["id"])

        # 1. Admin creates a governed project with strict model policy and assigns members
        r_gov = client.post(
            "/api/v1/projects",
            json={
                "name": "Policy Guarded",
                "key": "policy-guarded",
                "members": [
                    {"name": "管理员", "systemRole": "管理员", "owner": True},
                    {"name": "Writer User", "systemRole": "成员", "owner": False},
                    {"name": "Policy User", "systemRole": "成员", "owner": False},
                    {"name": "Full User", "systemRole": "管理员", "owner": False},
                ],
                "policy": strict_policy,
            },
        )
        assert r_gov.status_code == 200, r_gov.text

        # 2. writer_only cannot write policy on POST, PUT, or PUT /policy; existing policy stays untouched
        identity.set_role("writer_only")
        identity.current_display_name = "Writer User"
        # WHTEST-726 后成员行带真实 user_id，可见性按 user_id 匹配：会话指到刚邀请的用户。
        identity.current_user_id = invited_ids["Writer User"]
        assert "project.policy.manage" not in set(identity.ui_capabilities())

        r_post_denied = client.post(
            "/api/v1/projects",
            json={"name": "Bypass Create", "key": "bypass-create", "policy": {"models": {"mode": "all"}}},
        )
        assert r_post_denied.status_code == 403
        assert r_post_denied.json()["code"] == "permission_denied"

        r_put_denied = client.put(
            "/api/v1/projects/policy-guarded",
            json={"policy": {"models": {"mode": "all"}}},
        )
        assert r_put_denied.status_code == 403
        assert r_put_denied.json()["code"] == "permission_denied"

        r_policy_ep_denied = client.put(
            "/api/v1/projects/policy-guarded/policy",
            json={"models": {"mode": "all"}},
        )
        assert r_policy_ep_denied.status_code == 403
        assert r_policy_ep_denied.json()["code"] == "permission_denied"

        # Editing non-policy fields still works for writer_only and preserves strict_policy
        r_put_name_ok = client.put(
            "/api/v1/projects/policy-guarded",
            json={"name": "Policy Guarded Renamed"},
        )
        assert r_put_name_ok.status_code == 200, r_put_name_ok.text
        assert r_put_name_ok.json()["name"] == "Policy Guarded Renamed"
        assert r_put_name_ok.json()["policy"]["models"]["mode"] == "custom"
        assert r_put_name_ok.json()["policy"]["models"]["allowedModelIds"] == ["m-allowed"]

        # 3. policy_only can update via PUT /policy, but cannot create/edit project via POST/PUT
        identity.set_role("policy_only")
        identity.current_display_name = "Policy User"
        identity.current_user_id = invited_ids["Policy User"]
        assert "project.policy.manage" in set(identity.ui_capabilities())

        assert (
            client.post("/api/v1/projects", json={"name": "No Write", "key": "no-write"}).status_code == 403
        )
        assert (
            client.put("/api/v1/projects/policy-guarded", json={"name": "Hijack"}).status_code == 403
        )
        r_policy_ok = client.put(
            "/api/v1/projects/policy-guarded/policy",
            json={"skills": {"mode": "custom", "allowedSkillIds": ["skill-a"]}},
        )
        assert r_policy_ok.status_code == 200, r_policy_ok.text
        assert r_policy_ok.json()["policy"]["skills"]["mode"] == "custom"
        assert r_policy_ok.json()["policy"]["skills"]["allowedSkillIds"] == ["skill-a"]

        # 4. writer_with_policy can atomically create & update with policy
        identity.set_role("writer_with_policy")
        identity.current_display_name = "Full User"
        identity.current_user_id = invited_ids["Full User"]
        r_combo_create = client.post(
            "/api/v1/projects",
            json={
                "name": "Combo Project",
                "key": "combo-proj",
                "policy": strict_policy,
            },
        )
        assert r_combo_create.status_code == 200, r_combo_create.text
        assert r_combo_create.json()["policy"]["models"]["mode"] == "custom"

        r_combo_update = client.put(
            "/api/v1/projects/policy-guarded",
            json={"policy": {"models": {"mode": "all"}}},
        )
        assert r_combo_update.status_code == 200, r_combo_update.text
        assert r_combo_update.json()["policy"]["models"]["mode"] == "all"

        identity.set_role("admin")
        assert "project.policy.manage" in set(identity.ui_capabilities())
