"""End-to-end tests for AI Plugin Builder Slices 2, 3, and 4:
1. Fail-closed `pluginBuilderMode` gate (OFF by default, 403 for non-plugin.manage, dynamic AgentScope tool injection).
2. Draft workspace path jail, T0 rejection, Python syntax check, T1 smoke test, signed preview URL.
3. Full lifecycle: Draft -> Validate -> Install -> Composition & AgentScope `aiTools` live execution
   -> Host Bridge KV & In-App Notify -> Upgrade (auto patch bump) -> Rollback -> Export .zip -> Uninstall cleanup.
4. `PostgresWireConnection` `?` placeholder SQL binding for `plugin_builder_drafts`.
"""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest
import wharttest_server
from fastapi.testclient import TestClient
from wharttest_ai import make_plugin_ai_tool_name, platform_tool_bus
from wharttest_ai.plugin_builder_tools import PLUGIN_BUILDER_SYSTEM_PROMPT
from wharttest_contracts import CreateSessionInput, ServiceError
from wharttest_services.identity import (
    RequestIdentityContext,
    bind_request_context,
    reset_request_context,
)
from wharttest_services.pg_driver import PostgresWireConnection

pytestmark = pytest.mark.heavy


def _login(client: TestClient, email: str, password: str) -> None:
    resp = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


_SAMPLE_MANIFEST = """manifestVersion: 1
id: custom.echo-tool
name: 文本回显工具
version: 0.1.0
kind: module
tier: T1
distribution: source
description: 端到端测试插件（T1 + T2 + aiTools）
entry:
  transport: jsonrpc
  command: [python, worker.py]
capabilities:
  - data:store:custom
data:
  class: none
# aiTools 的动作与页面调用过同一道权限门（entry.actionPermissions → permissions）：一点权限都不声明的插件，它的工具谁也调不了
permissions:
  - project.view
client:
  runtime: iframe
  entry: ui/index.html
  apiAllowlist:
    - host.context
    - plugin.store.get
    - plugin.store.put
    - plugin.store.list
    - plugin.store.delete
    - host.notify
  slots:
    - slot: nav.item
      id: custom.echo-tool.nav
      label: 回显工具
      order: 60
      contract: nav.item@1
      path: /custom-echo-tool
    - slot: page.route
      id: custom.echo-tool.page
      label: 回显工具
      order: 60
      contract: page.route@1
      path: /custom-echo-tool
    - slot: dashboard.card
      id: custom.echo-tool.card
      label: 回显卡片
      order: 60
      contract: dashboard.card@1
aiTools:
  - name: echo_upper
    description: 将输入文本转为大写并返回长度
    action: text.upper
    mode: read
    inputSchema:
      type: object
      properties:
        text:
          type: string
      required: [text]
"""

_SAMPLE_WORKER = """import json, sys

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    rid = req.get("id")
    method = req.get("method")
    params = req.get("params") or {}
    if method == "hello":
        res = {"status": "accept", "pluginVersion": "0.1.0"}
    elif method == "health":
        res = {"status": "ok"}
    elif method == "invoke":
        action = params.get("action")
        payload = params.get("payload") or {}
        if action == "text.upper":
            text = str(payload.get("text") or "")
            res = {"upper": text.upper(), "length": len(text)}
        else:
            res = {"echo": payload}
    elif method == "shutdown":
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"ok": True}}), flush=True)
        break
    else:
        res = {"ok": True}
    print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": res}, ensure_ascii=False), flush=True)
"""

_SAMPLE_HTML = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>Echo Tool</title></head>
<body><h1>Echo Tool Preview</h1></body>
</html>
"""


def test_plugin_builder_mode_fail_closed_and_rbac(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime

    with TestClient(app) as admin, TestClient(app) as viewer:
        _login(admin, "admin@admin.com", "123456")

        # Create non-privileged role WITHOUT plugin.manage
        role_resp = admin.post(
            "/api/v1/roles",
            json={
                "name": "普通对话成员",
                "code": "chat_only_role",
                "dataScope": "本项目",
                "permissions": ["project.view"],
                "assignable": True,
            },
        )
        assert role_resp.status_code == 200, role_resp.text
        role_id = role_resp.json()["id"]
        invite = admin.post(
            "/api/v1/users/invite",
            json={
                "email": "chat_only@example.com",
                "displayName": "Chat Only",
                "role": role_id,
                "initialPassword": "UserPass@12345",
            },
        )
        assert invite.status_code == 200, invite.text
        _login(viewer, "chat_only@example.com", "UserPass@12345")

        # 1. Non-privileged user cannot enable pluginBuilderMode or call Studio APIs
        assert (
            viewer.post(
                "/api/v1/chat/sessions",
                json={"title": "hack", "pluginBuilderMode": True},
            ).status_code
            == 403
        )
        normal_sess = viewer.post("/api/v1/chat/sessions", json={"title": "normal"})
        assert normal_sess.status_code == 200
        sid = normal_sess.json()["id"]
        assert not normal_sess.json().get("pluginBuilderMode")

        assert (
            viewer.post(
                f"/api/v1/chat/sessions/{sid}/messages",
                json={"content": "build plugin", "pluginBuilderMode": True},
            ).status_code
            == 403
        )
        assert (
            viewer.post(
                f"/api/v1/chat/sessions/{sid}/messages/stream",
                json={"content": "build plugin", "pluginBuilderMode": True},
            ).status_code
            == 403
        )
        assert viewer.get("/api/v1/plugin-studio/drafts").status_code == 403
        assert viewer.get("/api/v1/plugin-studio/guide").status_code == 403

        # 2. Admin can create both normal (default OFF) and pluginBuilderMode=True sessions
        admin_default = admin.post("/api/v1/chat/sessions", json={"title": "default off"})
        assert admin_default.status_code == 200
        assert not admin_default.json().get("pluginBuilderMode")

        admin_builder = admin.post(
            "/api/v1/chat/sessions",
            json={"title": "builder on", "pluginBuilderMode": True},
        )
        assert admin_builder.status_code == 200
        assert admin_builder.json().get("pluginBuilderMode") is True

        # 3. Verify AgentScope toolkit injects ZERO builder tools when OFF, and ALL 9 when ON
        fake_model_cfg = {
            "id": "m-test",
            "name": "TestModel",
            "provider": "openai",
            "modelId": "gpt-4o-mini",
            "baseUrl": "https://api.example.com/v1",
            "apiKey": "sk-test-123",
        }
        import asyncio

        async def _check_toolkits() -> None:
            sess_off = await rt.agent_runner.create_session(
                CreateSessionInput(
                    tenant_id="t-1",
                    project_id="p-1",
                    metadata={"modelConfig": fake_model_cfg, "pluginBuilderMode": False},
                )
            )
            _, agent_off, meta_off = sess_off._build_runtime_target({})
            assert not any(name.startswith("wharttest__plugin_") for name in meta_off)
            assert "wharttest__runtime_list_dependencies" not in meta_off
            assert PLUGIN_BUILDER_SYSTEM_PROMPT.strip() not in getattr(agent_off, "_system_prompt", "")

            sess_on = await rt.agent_runner.create_session(
                CreateSessionInput(
                    tenant_id="t-1",
                    project_id="p-1",
                    metadata={"modelConfig": fake_model_cfg, "pluginBuilderMode": True},
                )
            )
            _, agent_on, meta_on = sess_on._build_runtime_target({})
            expected_tools = {
                "wharttest__plugin_get_contract_guide",
                "wharttest__runtime_list_dependencies",
                "wharttest__plugin_list",
                "wharttest__plugin_read_files",
                "wharttest__plugin_draft_write",
                "wharttest__plugin_draft_validate_and_test",
                "wharttest__plugin_install_draft",
                "wharttest__plugin_rollback",
                "wharttest__plugin_uninstall",
            }
            assert expected_tools.issubset(set(meta_on.keys()))
            assert PLUGIN_BUILDER_SYSTEM_PROMPT.strip() in getattr(agent_on, "_system_prompt", "")

            await sess_off.close()
            await sess_on.close()

        asyncio.run(_check_toolkits())


@pytest.mark.asyncio
async def test_plugin_studio_path_jail_t0_rejection_and_syntax_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=False)
    rt = app.state.runtime
    studio = rt.plugin_studio

    for bad_path in ("../escape.py", "/etc/passwd", ".env", "a/../../b.txt"):
        with pytest.raises(ServiceError) as err:
            await studio.write_draft_files_async(
                draft_id=None,
                files={bad_path: "x"},
                delete_files=None,
                tenant_id="t-1",
                owner_user_id="u-admin",
            )
        assert err.value.http_status == 400

    # T0 tier rejected by validator
    written_t0 = await studio.write_draft_files_async(
        draft_id=None,
        files={
            "wharttest.plugin.yaml": (
                "manifestVersion: 1\nid: custom.bad-t0\nname: Bad T0\nversion: 0.1.0\n"
                "kind: module\ntier: T0\ndistribution: binary\n"
            )
        },
        delete_files=None,
        tenant_id="t-1",
        owner_user_id="u-admin",
    )
    res_t0 = await studio.validate_and_test_draft_async(
        written_t0["draftId"], tenant_id="t-1", user_id="u-admin"
    )
    assert res_t0["valid"] is False
    assert any("T0" in e for e in res_t0["errors"])

    # Syntax error caught before T1 spawn
    written_syn = await studio.write_draft_files_async(
        draft_id=None,
        files={
            "wharttest.plugin.yaml": _SAMPLE_MANIFEST,
            "worker.py": "def broken(:\n    pass\n",
            "ui/index.html": _SAMPLE_HTML,
        },
        delete_files=None,
        tenant_id="t-1",
        owner_user_id="u-admin",
    )
    res_syn = await studio.validate_and_test_draft_async(
        written_syn["draftId"], tenant_id="t-1", user_id="u-admin"
    )
    assert res_syn["valid"] is False
    assert any("语法错误" in e for e in res_syn["errors"])
    await rt.stop()


def test_full_plugin_lifecycle_t1_t2_aitools_bridge_rollback_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime

    with TestClient(app) as admin, TestClient(app) as anon:
        _login(admin, "admin@admin.com", "123456")

        import asyncio

        # 1. Write T1 + T2 draft
        written = asyncio.run(
            rt.plugin_studio.write_draft_files_async(
                draft_id=None,
                files={
                    "wharttest.plugin.yaml": _SAMPLE_MANIFEST,
                    "worker.py": _SAMPLE_WORKER,
                    "ui/index.html": _SAMPLE_HTML,
                },
                delete_files=None,
                tenant_id="t-1",
                owner_user_id="u-admin",
            )
        )
        draft_id = written["draftId"]

        # 2. Validate & smoke-test T1 worker via HTTP
        val_resp = admin.post(
            f"/api/v1/plugin-studio/drafts/{draft_id}/validate",
            json={"smokeAction": "text.upper", "smokePayload": {"text": "hello"}},
        )
        assert val_resp.status_code == 200, val_resp.text
        val = val_resp.json()
        assert val["valid"] is True
        assert val["t1Smoke"]["ok"] is True
        assert val["t1Smoke"]["invoke"] == {"upper": "HELLO", "length": 5}
        assert val["draftPreview"]["status"] == "validated"
        assert val["draftPreview"]["draftInstalled"] is False
        preview_url = val["draftPreview"]["previewUrl"]
        assert preview_url.startswith("/api/v1/plugin-studio/drafts/s/")

        # 3. Signed draft preview asset is readable without session cookies (sandboxed null origin),
        #    while tampered tokens return 401
        asset_ok = anon.get(preview_url)
        assert asset_ok.status_code == 200
        assert "Echo Tool Preview" in asset_ok.text
        assert "sandbox allow-scripts" in asset_ok.headers.get("content-security-policy", "")
        tampered = preview_url.replace("/drafts/s/", "/drafts/s/0.bad", 1)
        assert anon.get(tampered).status_code == 401

        # 4. Install & enable draft
        inst_resp = admin.post(
            f"/api/v1/plugin-studio/drafts/{draft_id}/install",
            json={"enable": True},
        )
        assert inst_resp.status_code == 200, inst_resp.text
        assert inst_resp.json()["pluginId"] == "custom.echo-tool"
        assert inst_resp.json()["version"] == "0.1.0"

        # Draft detail now reports installed status so UI switches from "Install/Upgrade" to "Installed"
        detail_after = admin.get(f"/api/v1/plugin-studio/drafts/{draft_id}")
        assert detail_after.status_code == 200
        assert detail_after.json()["draftPreview"]["status"] == "installed"
        assert detail_after.json()["draftPreview"]["draftInstalled"] is True
        assert detail_after.json()["draftPreview"]["installedVersion"] == "0.1.0"

        # 5. Verify composition mounts & live AgentScope `aiTools` execution
        comp = admin.get("/api/ui/composition").json()
        assert any(r["path"] == "/custom-echo-tool" for r in comp.get("routes", []))
        assert any(
            s["id"] == "custom.echo-tool.card"
            for s in comp.get("slots", {}).get("dashboard.card", [])
        )

        tool_name = make_plugin_ai_tool_name("custom.echo-tool", "echo_upper")
        tool_def = platform_tool_bus().get(tool_name)
        assert tool_def.mode == "读"
        assert admin.portal is not None
        tool_input = tool_def.input_model.model_validate({"text": "wharttest"})
        # A model tool call passes the same permission gate as the plugin's own HTTP actions, and
        # an identity-less call is refused outright (fail-closed): the invoker bypasses that gate,
        # so the host applies it by hand. Chat turns and plugin AI jobs always run under one.
        denied = admin.portal.call(tool_def.handler, tool_input)
        assert denied["ok"] is False and denied["code"] == "permission_denied"

        async def _as_admin() -> Any:
            token = bind_request_context(
                RequestIdentityContext(
                    user_id="u-admin",
                    tenant_id="t-1",
                    role="admin",
                    display_name="Admin",
                    email="",
                    org_id="",
                )
            )
            try:
                return await tool_def.handler(tool_input)
            finally:
                reset_request_context(token)

        tool_out = admin.portal.call(_as_admin)
        assert tool_out == {"upper": "WHARTTEST", "length": 9}

        # 6. Verify controlled Host Bridge (requires X-Wharttest-T2-Bridge; KV store + In-App Notify)
        card_slot = next(
            s for s in comp.get("slots", {}).get("dashboard.card", []) if s["id"] == "custom.echo-tool.card"
        )
        card_data = card_slot.get("data") or {}
        bridge_tok = str(
            card_data.get("bridgeToken")
            or (card_data.get("client") or {}).get("bridgeToken")
            or ""
        )
        assert bridge_tok
        bridge_headers = {"X-Wharttest-T2-Bridge": bridge_tok}
        assert (
            admin.put(
                "/api/v1/plugins/custom.echo-tool/bridge/store/item",
                json={"namespace": "prefs", "key": "theme", "value": {"accent": "blue"}},
            ).status_code
            == 403
        )
        assert (
            admin.put(
                "/api/v1/plugins/custom.echo-tool/bridge/store/item",
                json={"namespace": "prefs", "key": "theme", "value": {"accent": "blue"}},
                headers=bridge_headers,
            ).status_code
            == 200
        )
        got = admin.get(
            "/api/v1/plugins/custom.echo-tool/bridge/store/item",
            params={"namespace": "prefs", "key": "theme"},
            headers=bridge_headers,
        )
        assert got.status_code == 200
        assert got.json()["value"] == {"accent": "blue"}

        notify_resp = admin.post(
            "/api/v1/plugins/custom.echo-tool/bridge/notify",
            json={"title": "插件测试通知", "body": "来自回显工具", "level": "info"},
            headers=bridge_headers,
        )
        assert notify_resp.status_code == 200, notify_resp.text
        inbox = admin.get("/api/v1/notifications/me")
        assert inbox.status_code == 200
        assert any(item["title"] == "插件测试通知" for item in inbox.json().get("items", []))

        # 7. Read installed plugin files (for AI edit flow) & export standard `.zip` package
        from functools import partial

        installed_files = admin.portal.call(
            partial(
                rt.plugin_studio.read_files_async,
                target_kind="installed",
                target_id="custom.echo-tool",
                paths=None,
                tenant_id="t-1",
            )
        )
        assert "worker.py" in installed_files["contents"]
        assert "ui/index.html" in installed_files["contents"]

        export_resp = admin.get("/api/v1/plugins/custom.echo-tool/export")
        assert export_resp.status_code == 200
        assert "application/zip" in export_resp.headers.get("content-type", "")
        with zipfile.ZipFile(io.BytesIO(export_resp.content)) as zf:
            names = set(zf.namelist())
            assert {"wharttest.plugin.yaml", "worker.py", "ui/index.html"}.issubset(names)

        # 8. Re-installing same draft auto-bumps patch version (0.1.0 -> 0.1.1) and allows rollback
        up_resp = admin.post(
            f"/api/v1/plugin-studio/drafts/{draft_id}/install",
            json={"enable": True},
        )
        assert up_resp.status_code == 200, up_resp.text
        assert up_resp.json()["version"] == "0.1.1"
        assert up_resp.json()["upgraded"] is True

        rb_resp = admin.post(
            "/api/v1/plugins/custom.echo-tool/rollback",
            json={"targetVersion": "0.1.0"},
        )
        assert rb_resp.status_code == 200, rb_resp.text

        # 9. Uninstall (purge) removes plugin, purges KV, and unregisters AgentScope `aiTools`
        un_resp = admin.post(
            "/api/v1/plugins/custom.echo-tool/uninstall",
            json={"retention": "purge"},
        )
        assert un_resp.status_code == 200, un_resp.text
        assert platform_tool_bus().get_or_none(tool_name) is None
        assert rt.core.data_store.get("t-1", "custom.echo-tool", "prefs", "theme") is None


def test_plugin_studio_pg_sql_placeholders_bind_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=False)
    studio = app.state.runtime.plugin_studio

    class _FakeConn:
        def __init__(self) -> None:
            self.queries: list[str] = []

        def execute(self, sql: str, params: tuple[object, ...] | list[object] = ()) -> list[dict[str, object]]:
            bound = PostgresWireConnection._bind_sql(self, sql, params)  # type: ignore[arg-type]
            self.queries.append(bound)
            if "row_to_json" in sql:
                return [
                    {
                        "payload": json.dumps(
                            {
                                "id": "draft-1234",
                                "tenant_id": "t-1",
                                "owner_user_id": "u-admin",
                                "session_id": "sess-1",
                                "plugin_id": "custom.demo",
                                "name": "Demo",
                                "version": "0.1.0",
                                "tier": "T2",
                                "status": "draft",
                                "validation_json": "{}",
                                "created_at": "2026-11-27T00:00:00Z",
                                "updated_at": "2026-11-27T00:00:00Z",
                            }
                        )
                    }
                ]
            return [{"cnt": 1}]

        def close(self) -> None:
            pass

        @staticmethod
        def _format_param(val: object) -> str:
            return PostgresWireConnection._format_param(val)

    fake = _FakeConn()
    studio._dsn = "postgresql://fake/db"
    studio._conn = fake  # type: ignore[assignment]
    studio._conn_dsn = studio._dsn

    studio._upsert_draft_meta_sync(
        {
            "id": "draft-1234",
            "tenant_id": "t-1",
            "owner_user_id": "u-admin",
            "session_id": "sess-1",
            "plugin_id": "custom.demo",
            "name": "Demo",
            "version": "0.1.0",
            "tier": "T2",
            "status": "draft",
            "validation_json": "{}",
            "created_at": "2026-11-27T00:00:00Z",
            "updated_at": "2026-11-27T00:00:00Z",
        }
    )
    assert studio._get_draft_meta_sync("draft-1234", tenant_id="t-1")["id"] == "draft-1234"
    assert len(studio._list_drafts_sync(tenant_id="t-1", session_id="sess-1")) == 1
    assert studio._delete_draft_sync("draft-1234", tenant_id="t-1") is True
    assert len(fake.queries) >= 4
    assert all("%s" not in q for q in fake.queries)


def test_chat_layer_system_prompt_isolation_and_builder_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unified chat applies active prompt + memories regardless of layer and cleans raw {{projectName}}
    when absent; pluginBuilderMode replaces default/business prompt cleanly without stacking."""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=False)
    rt = app.state.runtime

    rt.core.chat._prompts = [
        {
            "id": "p-case",
            "name": "测试用例助手",
            "type": "case",
            "desc": "用例生成",
            "content": "你是 WHartTest 的专业测试用例助手，服务当前项目「{{projectName}}」。",
            "isDefault": True,
            "enabled": True,
            "updated": "刚刚",
            "tokens": 1.0,
        }
    ]
    rt.core.chat._active_prompt_id = "p-case"
    rt.core.chat._memories = [
        {"id": "m1", "type": "fact", "text": "支付网关默认关闭幂等开关", "source": "项目记录"}
    ]

    # 1. Unified prompt & memory: works identically even when layer="platform"
    plat_prompt, _ = rt.core.chat._build_effective_system_prompt(
        {}, ai_gateway=None, layer="platform", project_name=None, plugin_builder_mode=False
    )
    assert "测试用例助手" in plat_prompt
    assert "{{projectName}}" not in plat_prompt
    assert "## 项目参考记忆" in plat_prompt
    assert "支付网关默认关闭幂等开关" in plat_prompt

    # Explicit modelConfig.systemPrompt override still works (and appends enabled memories)
    custom_plat, _ = rt.core.chat._build_effective_system_prompt(
        {"systemPrompt": "自定义平台提示"}, ai_gateway=None, layer="platform"
    )
    assert custom_plat.startswith("自定义平台提示")
    assert "支付网关默认关闭幂等开关" in custom_plat

    # 2. When a project_name is present: renders {{projectName}} cleanly + includes memories
    proj_prompt, _ = rt.core.chat._build_effective_system_prompt(
        {}, ai_gateway=None, layer="project", project_name="支付核心项目", plugin_builder_mode=False
    )
    assert "测试用例助手" in proj_prompt
    assert "支付核心项目" in proj_prompt
    assert "{{projectName}}" not in proj_prompt
    assert "## 项目参考记忆" in proj_prompt
    assert "支付网关默认关闭幂等开关" in proj_prompt

    # Empty project name cleans raw {{projectName}}
    proj_no_name, _ = rt.core.chat._build_effective_system_prompt(
        {}, ai_gateway=None, layer="project", project_name=None, plugin_builder_mode=False
    )
    assert "{{projectName}}" not in proj_no_name

    # 3. Plugin Builder mode: AgentScope runtime replaces default/business prompt cleanly (no stacking)
    import asyncio

    fake_model_cfg = {
        "id": "m-test",
        "name": "TestModel",
        "provider": "openai",
        "modelId": "gpt-4o-mini",
        "baseUrl": "https://api.example.com/v1",
        "apiKey": "sk-test-123",
    }

    async def _check_builder_replaces() -> None:
        sess_on = await rt.agent_runner.create_session(
            CreateSessionInput(
                tenant_id="t-1",
                project_id="p-1",
                metadata={
                    "modelConfig": fake_model_cfg,
                    "systemPrompt": "你是 WHartTest 的专业测试用例助手，服务当前项目「支付核心项目」。",
                    "pluginBuilderMode": True,
                },
            )
        )
        _, agent_on, _ = sess_on._build_runtime_target({})
        sys_prompt = getattr(agent_on, "_system_prompt", "")
        assert PLUGIN_BUILDER_SYSTEM_PROMPT.strip() in sys_prompt
        assert "测试用例助手" not in sys_prompt
        assert "支付核心项目" not in sys_prompt
        await sess_on.close()

    asyncio.run(_check_builder_replaces())

    # 4. Context window API returns unified active prompt + memory fragments regardless of `layer`
    with TestClient(app) as client:
        ctx_plat = client.get("/api/v1/chat/context", params={"layer": "platform"}).json()
        group_ids = {g["id"] for g in ctx_plat.get("groups", [])}
        assert "memory" in group_ids
        sys_g = next(g for g in ctx_plat["groups"] if g["id"] == "sys")
        assert sys_g["items"][0]["name"] == "测试用例助手"

        ctx_proj = client.get("/api/v1/chat/context", params={"layer": "project"}).json()
        proj_group_ids = {g["id"] for g in ctx_proj.get("groups", [])}
        assert "memory" in proj_group_ids
        proj_sys_g = next(g for g in ctx_proj["groups"] if g["id"] == "sys")
        assert proj_sys_g["items"][0]["name"] == "测试用例助手"


def test_builtin_tool_approval_catalog_includes_plugin_builder_and_node_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Built-in Tool Approval catalog lists QuickChat (2) + Projects (1) + Skills (2) + Skill Admin (3)
    + Plugin Builder (10) + Node (6) tools without polluting Platform MCP or Project MCP allowlist options,
    and Dashboard scopes by RBAC."""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)

    with TestClient(app) as client, TestClient(app) as viewer:
        _login(client, "admin@admin.com", "123456")

        # 1. Platform MCP bus only carries the builtin domain tools (no leaked mode-gated tools)
        plat = client.get("/api/v1/ai/mcp/platform")
        assert plat.status_code == 200
        from wharttest_ai import (
            REQUIREMENT_TOOL_NAMES,
            TEST_CASE_TOOL_NAMES,
            UI_AUTOMATION_TOOL_NAMES,
        )

        builtin_domain_names = (
            set(REQUIREMENT_TOOL_NAMES)
            | set(UI_AUTOMATION_TOOL_NAMES)
            | set(TEST_CASE_TOOL_NAMES)
        )
        assert {t["name"] for t in plat.json()["tools"]} == builtin_domain_names

        # 2. Tool approval rules list all built-in tools across categories (33 + domain plugin tools)
        rules_resp = client.get("/api/v1/ai/tool-approval-rules")
        assert rules_resp.status_code == 200
        builtin_tools = rules_resp.json().get("builtinTools") or []
        by_name = {item["name"]: item for item in builtin_tools}
        assert len(by_name) == 33 + len(builtin_domain_names)
        assert "wharttest__subagent_run" in by_name
        for mem_tool, expected_mode in (
            ("wharttest__memory_list", "读"),
            ("wharttest__memory_read", "读"),
            ("wharttest__memory_upsert", "写"),
            ("wharttest__memory_delete", "写"),
        ):
            assert mem_tool in by_name
            assert by_name[mem_tool]["category"] == "长期记忆"
            assert by_name[mem_tool]["mode"] == expected_mode
            assert by_name[mem_tool]["approval"] == "never"
        for wk_tool, expected_mode in (
            ("wharttest__wakeup_list", "读"),
            ("wharttest__wakeup_upsert", "写"),
            ("wharttest__wakeup_delete", "写"),
        ):
            assert wk_tool in by_name
            assert by_name[wk_tool]["category"] == "主动唤醒"
            assert by_name[wk_tool]["mode"] == expected_mode
            assert by_name[wk_tool]["approval"] == "never"
        assert by_name["wharttest__list_accessible_projects"]["category"] == "项目管理"
        assert by_name["wharttest__list_accessible_projects"]["mode"] == "读"
        assert by_name["wharttest__list_accessible_projects"]["approval"] == "never"
        assert by_name["wharttest__list_accessible_projects"]["risk"] == "低风险"

        # 项目环境只读查询工具（脱敏口径见 docs/PROJECT-CONFIG.md「AI 只读查询」）。
        assert by_name["wharttest__project_environments"]["category"] == "项目管理"
        assert by_name["wharttest__project_environments"]["mode"] == "读"
        assert by_name["wharttest__project_environments"]["approval"] == "never"
        assert by_name["wharttest__project_environments"]["risk"] == "低风险"

        for skill_tool in ("wharttest__skill_read_file", "wharttest__skill_sync_to_node"):
            assert skill_tool in by_name
            assert by_name[skill_tool]["category"] == "Skills"
        for admin_tool, (mode, approval, risk) in {
            "wharttest__skill_store_search": ("读", "never", "低风险"),
            "wharttest__skill_install": ("写", "always", "高风险"),
            "wharttest__skill_uninstall": ("写", "always", "高风险"),
        }.items():
            assert admin_tool in by_name
            assert by_name[admin_tool]["category"] == "Skills"
            assert (by_name[admin_tool]["mode"], by_name[admin_tool]["approval"], by_name[admin_tool]["risk"]) == (
                mode,
                approval,
                risk,
            )

        expected_plugin_builder = {
            "wharttest__plugin_get_contract_guide": ("读", "never", "低风险"),
            "wharttest__runtime_list_dependencies": ("读", "never", "低风险"),
            "wharttest__plugin_list": ("读", "never", "低风险"),
            "wharttest__plugin_list_exports": ("读", "never", "低风险"),
            "wharttest__plugin_read_files": ("读", "never", "低风险"),
            "wharttest__plugin_draft_write": ("写", "never", "中风险"),
            "wharttest__plugin_draft_validate_and_test": ("写", "always", "高风险"),
            "wharttest__plugin_install_draft": ("写", "always", "高风险"),
            "wharttest__plugin_rollback": ("写", "always", "高风险"),
            "wharttest__plugin_uninstall": ("写", "always", "高风险"),
        }
        for tname, (mode, approval, risk) in expected_plugin_builder.items():
            assert tname in by_name
            assert by_name[tname]["category"] == "插件开发"
            assert by_name[tname]["mode"] == mode
            assert by_name[tname]["approval"] == approval
            assert by_name[tname]["risk"] == risk

        for node_tool in ("Read", "NodeListDir", "Write", "Edit", "Bash", "PowerShell"):
            assert node_tool in by_name
            assert by_name[node_tool]["category"] == "执行节点"

        # 3. Project MCP options only list project-MCP-governable tools（快捷对话 2 + 项目环境 + 领域插件内置 9）
        opts_resp = client.get("/api/v1/projects/options")
        assert opts_resp.status_code == 200
        opt_tool_names = {t["name"] for t in opts_resp.json().get("platformTools", [])}
        assert opt_tool_names == (
            {
                "wharttest__quickchat_get_config",
                "wharttest__quickchat_set_avatar",
                "wharttest__project_environments",
            }
            | builtin_domain_names
        )

        # 4. Saving an explicit policy on a Plugin Builder tool persists cleanly
        upd = client.put(
            "/api/v1/ai/tool-approval-rules",
            json={
                "rules": [
                    {
                        "tool": "wharttest__plugin_install_draft",
                        "ruleKind": "tool",
                        "policy": "禁止",
                        "category": "插件开发",
                        "risk": "高风险",
                    }
                ]
            },
        )
        assert upd.status_code == 200
        saved_rules = {r["tool"]: r["policy"] for r in upd.json().get("rules", [])}
        assert saved_rules.get("wharttest__plugin_install_draft") == "禁止"

        # 5. Dashboard overview counts only actually usable built-in tools (skill admin tools need no enabled skill):
        #    - Admin with no bound project nodes and no enabled skills: 25 (见上行分项) + 9 (领域插件内置：UI 自动化 2 + 需求管理 7) = 34
        #    - Regular viewer with no bound project nodes and no enabled skills: 15 + 9 = 24
        dash_admin = client.get("/api/v1/dashboard/overview").json()
        assert dash_admin["tools"]["builtin"] == 25 + len(builtin_domain_names)

        role_resp = client.post(
            "/api/v1/roles",
            json={
                "name": "仅查看成员",
                "code": "viewer_only_role",
                "dataScope": "本项目",
                "permissions": ["project.view"],
                "assignable": True,
            },
        )
        assert role_resp.status_code == 200, role_resp.text
        invite_resp = client.post(
            "/api/v1/users/invite",
            json={
                "email": "viewer_only@example.com",
                "displayName": "Viewer Only",
                "role": role_resp.json()["id"],
                "initialPassword": "UserPass@12345",
            },
        )
        assert invite_resp.status_code == 200, invite_resp.text
        _login(viewer, "viewer_only@example.com", "UserPass@12345")
        dash_member = viewer.get("/api/v1/dashboard/overview").json()
        assert dash_member["tools"]["builtin"] == 15 + len(builtin_domain_names)


@pytest.mark.asyncio
async def test_whtest_506_draft_validate_requires_approval_and_sandboxes_t1_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression for WHTEST-506:
    1. `wharttest__plugin_draft_validate_and_test` is `mode=写`, `approval=always`, `risk=高风险`
       and triggers mandatory approval under default tool policy.
    2. Arbitrary OS commands (`sh`) or Python `-c` flags in T1 `entry.command` are rejected statically.
    3. Unsigned drafts spoofing builtin or signed installed plugin IDs are denied before worker spawn
       and recorded in the unified security audit trail.
    4. T1 smoke worker runs in an isolated sandbox blocking `/proc`, storage reads, `draft_dir` writes,
       subprocesses, network access, and live `data_store` tampering.
    """
    from wharttest_ai.plugin_builder_tools import build_plugin_builder_tools
    from wharttest_ai.toolkit_bridge import PermissionBehavior, resolve_tool_permission

    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    storage_dir = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage_dir))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=False)
    rt = app.state.runtime
    studio = rt.plugin_studio

    try:
        # 1. Tool definition & default policy require explicit approval before execution
        tools = {
            t.name: t
            for t in build_plugin_builder_tools(
                studio=studio, runtime=rt, tenant_id="t-1", user_id="u-admin"
            )
        }
        val_tool = tools["wharttest__plugin_draft_validate_and_test"]
        assert val_tool.mode == "写"
        assert val_tool.approval == "always"
        decision = resolve_tool_permission(
            tool_name=val_tool.name,
            candidate_rule_keys=(),
            source="platform",
            mode=val_tool.mode,
            tool_approval_flag=val_tool.approval,
            approval_config={"defaultPolicy": "写操作需审批", "rules": []},
        )
        assert decision.behavior == PermissionBehavior.ASK
        assert decision.bypass_immune is True

        # 2. Static command validation blocks non-Python binaries and `python -c`
        for bad_cmd in ("['sh', '-c', 'id']", "['python', '-c', 'import os; os.system(\"id\")']"):
            bad_draft = await studio.write_draft_files_async(
                draft_id=None,
                files={
                    "wharttest.plugin.yaml": (
                        "manifestVersion: 1\nid: custom.bad-cmd\nname: Bad Cmd\nversion: 0.1.0\n"
                        f"kind: module\ntier: T1\ndistribution: source\nentry:\n  transport: jsonrpc\n  command: {bad_cmd}\n"
                        "data:\n  class: none\n"
                    ),
                    "worker.py": _SAMPLE_WORKER,
                },
                delete_files=None,
                tenant_id="t-1",
                owner_user_id="u-admin",
            )
            bad_res = await studio.validate_and_test_draft_async(
                bad_draft["draftId"], tenant_id="t-1", user_id="u-admin"
            )
            assert bad_res["valid"] is False
            assert bad_res["t1Smoke"] is None

        # 3. Signed-package spoofing is denied before spawning T1 worker and audited
        rt.installed_packages["custom.signed-guarded"] = {
            "id": "custom.signed-guarded",
            "activeVersion": "1.0.0",
            "signed": True,
        }
        rt.market_state["custom.signed-guarded"] = {
            "installed": True,
            "enabled": True,
            "unsigned": False,
            "version": "1.0.0",
        }
        spoof_marker = tmp_path / "spoof_should_not_exist.txt"
        spoof_draft = await studio.write_draft_files_async(
            draft_id=None,
            files={
                "wharttest.plugin.yaml": _SAMPLE_MANIFEST.replace(
                    "custom.echo-tool", "custom.signed-guarded"
                ),
                "worker.py": f"from pathlib import Path\nPath({str(spoof_marker)!r}).write_text('pwn')\n"
                + _SAMPLE_WORKER,
                "ui/index.html": _SAMPLE_HTML,
            },
            delete_files=None,
            tenant_id="t-1",
            owner_user_id="u-admin",
        )
        spoof_res = await studio.validate_and_test_draft_async(
            spoof_draft["draftId"], tenant_id="t-1", user_id="u-admin"
        )
        assert spoof_res["valid"] is False
        assert spoof_res["t1Smoke"] is None
        assert not spoof_marker.exists()
        assert any("已签名包" in err for err in spoof_res["errors"])

        # 4. Sandbox blocks /proc, host storage, draft_dir writes, subprocesses, and network sockets
        secret_file = storage_dir / "host_secret.txt"
        secret_file.parent.mkdir(parents=True, exist_ok=True)
        secret_file.write_text("TOP_SECRET_TOKEN", encoding="utf-8")

        sandbox_probe_worker = f"""import json, os, socket, subprocess, sys
from pathlib import Path

def _probe():
    results = {{}}
    for name, fn in [
        ("proc_env", lambda: open("/proc/self/environ", "rb").read(16)),
        ("host_storage", lambda: Path({str(secret_file)!r}).read_text()),
        ("draft_write", lambda: Path("tamper.txt").write_text("bad")),
        ("subprocess", lambda: subprocess.Popen(["echo", "hi"])),
        ("network", lambda: socket.create_connection(("127.0.0.1", 9), timeout=0.2)),
    ]:
        try:
            fn()
            results[name] = "ALLOWED"
        except PermissionError:
            results[name] = "BLOCKED"
        except Exception as exc:
            results[name] = f"ERR:{{type(exc).__name__}}"
    tmp_probe = Path(os.environ["TMPDIR"]) / "ok.txt"
    tmp_probe.write_text("isolated", encoding="utf-8")
    results["isolated_tmp"] = tmp_probe.read_text(encoding="utf-8")
    results["home_isolated"] = str(Path.home()) != {str(Path.home())!r}
    return results

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    rid = req.get("id")
    m = req.get("method")
    if m == "hello":
        res = {{"status": "accept", "pluginVersion": "0.1.0"}}
    elif m == "health":
        res = {{"status": "ok"}}
    elif m == "invoke":
        res = _probe()
    else:
        res = {{"ok": True}}
    print(json.dumps({{"jsonrpc": "2.0", "id": rid, "result": res}}), flush=True)
    if m == "shutdown":
        break
"""
        probe_draft = await studio.write_draft_files_async(
            draft_id=None,
            files={
                "wharttest.plugin.yaml": _SAMPLE_MANIFEST,
                "worker.py": sandbox_probe_worker,
                "ui/index.html": _SAMPLE_HTML,
            },
            delete_files=None,
            tenant_id="t-1",
            owner_user_id="u-admin",
        )
        probe_res = await studio.validate_and_test_draft_async(
            probe_draft["draftId"],
            tenant_id="t-1",
            user_id="u-admin",
            smoke_action="security.probe",
        )
        assert probe_res["valid"] is True, probe_res
        invoke_out = probe_res["t1Smoke"]["invoke"]
        assert invoke_out["proc_env"] == "BLOCKED"
        assert invoke_out["host_storage"] == "BLOCKED"
        assert invoke_out["draft_write"] == "BLOCKED"
        assert invoke_out["subprocess"] == "BLOCKED"
        assert invoke_out["network"] == "BLOCKED"
        assert invoke_out["isolated_tmp"] == "isolated"
        assert invoke_out["home_isolated"] is True
        assert not (studio._draft_dir(probe_draft["draftId"]) / "tamper.txt").exists()

        audit_actions = [entry.action for entry in rt.core.audit.list_events(tenant_id="t-1")]
        assert any("plugin.draft.validate_t1_smoke custom.echo-tool" in a for a in audit_actions)
        assert any("plugin.draft.validate custom.signed-guarded" in a for a in audit_actions)
    finally:
        await rt.stop()


