"""Regression tests for platform/project plugin scope, flexible nav placement, and opt-in project gating."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from wharttest_ai import build_agent_toolkit
from wharttest_contracts import RoleRecord
from wharttest_server.app import create_app
from wharttest_server.plugin_studio import build_plugin_contract_guide
from wharttest_server.runtime import PlatformRuntime

REPO_ROOT = Path(__file__).resolve().parents[1]
T1_WORKER_SRC = (REPO_ROOT / "tests" / "fixtures" / "t1_jsonrpc_worker.py").read_bytes()


def _make_zip(files: dict[str, bytes | str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path, content in files.items():
            raw = content.encode("utf-8") if isinstance(content, str) else content
            zf.writestr(path, raw)
    return buf.getvalue()


def _install_zip_plugin(
    client: TestClient,
    *,
    plugin_id: str,
    manifest_yaml: str,
    with_worker: bool = True,
) -> None:
    files: dict[str, bytes | str] = {
        "wharttest.plugin.yaml": manifest_yaml,
        "index.html": f"<!doctype html><html><body>{plugin_id}</body></html>",
    }
    if with_worker:
        files["worker.py"] = T1_WORKER_SRC
    pkg = _make_zip(files)
    resp = client.post(
        "/api/v1/plugins/install-offline",
        files={"file": (f"{plugin_id}-1.0.0.zip", pkg, "application/zip")},
    )
    assert resp.status_code == 200, resp.text
    if not resp.json().get("enabled"):
        en = client.post(f"/api/v1/plugins/{plugin_id}/enable")
        assert en.status_code == 200, en.text


def _platform_plugin_manifest(plugin_id: str = "com.acme.sys-audit") -> str:
    return f"""manifestVersion: 1
id: {plugin_id}
name: System Audit Tool
version: 1.0.0
apiVersion: "1.x"
kind: module
tier: T2
distribution: source
description: Platform plugin mounted inside System Management submenu
source:
  repo: https://github.com/acme/sys-audit
  ref: v1.0.0
  lockfile: uv.lock
  build: dockerfile
  license: MIT
  checksum: sha256:abcdef123456
permissions:
  - project.view
data:
  class: none
client:
  runtime: iframe
  entry: index.html
  sdk: "^2.0"
  scope: platform
  placement:
    mode: group
    groupKey: system
  apiAllowlist:
    - host.context
  slots:
    - slot: nav.item
      id: {plugin_id}.nav
      label: 审计扩展
      order: 45
      path: /sys-audit
      permission: project.view
      contract: nav.item@1
    - slot: page.route
      id: {plugin_id}.page
      label: 审计扩展
      order: 45
      path: /sys-audit
      permission: project.view
      contract: page.route@1
    - slot: settings.section
      id: {plugin_id}.section
      label: 审计参数
      order: 50
      permission: project.view
      contract: settings.section@1
      data:
        scope: storage
"""


def _project_plugin_manifest(plugin_id: str = "com.acme.case-hub") -> str:
    return f"""manifestVersion: 1
id: {plugin_id}
name: Case Hub
version: 1.0.0
apiVersion: "1.x"
kind: module
tier: T1
distribution: source
description: Project-scoped testcase management plugin
source:
  repo: https://github.com/acme/case-hub
  ref: v1.0.0
  lockfile: uv.lock
  build: dockerfile
  license: MIT
  checksum: sha256:abcdef123456
entry:
  transport: jsonrpc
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
  sdk: "^2.0"
  scope: project
  placement:
    mode: standalone
  apiAllowlist:
    - host.context
  slots:
    - slot: project.nav.item
      id: {plugin_id}.nav
      label: 用例管理
      order: 30
      path: /case-hub
      permission: project.view
      contract: project.nav.item@1
    - slot: project.page.route
      id: {plugin_id}.page
      label: 用例管理
      order: 30
      path: /case-hub
      permission: project.view
      contract: project.page.route@1
    - slot: project.config.section
      id: {plugin_id}.secrets-ext
      label: 用例密钥扩展
      order: 40
      permission: project.view
      contract: project.config.section@1
      data:
        scope: secrets
aiTools:
  - name: list_cases
    description: Read cases
    action: cases.list
    mode: read
  - name: create_case
    description: Create case
    action: cases.create
    mode: write
"""


def test_platform_plugin_placement_override_and_data_passthrough(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    rt = PlatformRuntime()
    app = create_app(rt)

    with TestClient(app) as client:
        pid = "com.acme.sys-audit"
        _install_zip_plugin(
            client,
            plugin_id=pid,
            manifest_yaml=_platform_plugin_manifest(pid),
            with_worker=False,
        )

        # Immediately appears in platform composition under 'system' submenu, even with zero projects.
        comp = client.get("/api/ui/composition").json()
        etag_initial = comp["etag"]
        nav_items = comp["slots"].get("nav.item", [])
        nav = next(item for item in nav_items if item["id"] == f"{pid}.nav")
        assert nav["data"]["placement"]["scope"] == "platform"
        assert nav["data"]["placement"]["mode"] == "group"
        assert nav["data"]["placement"]["groupKey"] == "system"
        # settings.section data.scope is preserved cleanly without collision with placement scope
        sections = comp["slots"].get("settings.section", [])
        sec = next(item for item in sections if item["id"] == f"{pid}.section")
        assert sec["data"]["scope"] == "storage"

        # Market & placement endpoints reflect effective placement
        place_res = client.get(f"/api/v1/plugins/{pid}/placement")
        assert place_res.status_code == 200
        place_body = place_res.json()
        assert place_body["defaultPlacement"]["scope"] == "platform"
        assert place_body["defaultPlacement"]["groupKey"] == "system"
        assert place_body["override"] is None
        assert any(g["key"] == "system" for g in place_body["availableGroups"]["platform"])
        assert any(g["key"] == "project-config" for g in place_body["availableGroups"]["project"])

        # Admin moves plugin to standalone top-level menu with custom label
        upd = client.put(
            f"/api/v1/plugins/{pid}/placement",
            json={"scope": "platform", "mode": "standalone", "label": "独立审计"},
        )
        assert upd.status_code == 200, upd.text
        assert upd.json()["effective"]["mode"] == "standalone"
        assert upd.json()["effective"]["groupKey"] == ""
        assert upd.json()["effective"]["label"] == "独立审计"

        comp_standalone = client.get("/api/ui/composition").json()
        assert comp_standalone["etag"] != etag_initial
        nav_standalone = next(
            item for item in comp_standalone["slots"]["nav.item"] if item["id"] == f"{pid}.nav"
        )
        assert nav_standalone["label"] == "独立审计"
        assert nav_standalone["data"]["placement"]["mode"] == "standalone"

        # Reset returns to manifest default ('system' group)
        rst = client.delete(f"/api/v1/plugins/{pid}/placement")
        assert rst.status_code == 200
        assert rst.json()["override"] is None
        assert rst.json()["effective"]["groupKey"] == "system"

        comp_reset = client.get("/api/ui/composition").json()
        nav_reset = next(
            item for item in comp_reset["slots"]["nav.item"] if item["id"] == f"{pid}.nav"
        )
        assert nav_reset["data"]["placement"]["mode"] == "group"
        assert nav_reset["data"]["placement"]["groupKey"] == "system"


def test_project_plugin_strict_opt_in_per_project_composition_and_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    rt = PlatformRuntime()
    app = create_app(rt)

    with TestClient(app) as client:
        pid = "com.acme.case-hub"
        _install_zip_plugin(
            client,
            plugin_id=pid,
            manifest_yaml=_project_plugin_manifest(pid),
            with_worker=True,
        )

        # Project plugin shows up in /api/v1/projects/options with scope='project'
        opts = client.get("/api/v1/projects/options").json()
        opt_plugin = next(p for p in opts["plugins"] if p["id"] == pid)
        assert opt_plugin["scope"] == "project"

        # Create Project A (opt-in checked) and Project B (default: no project plugins selected)
        r_a = client.post(
            "/api/v1/projects",
            json={
                "name": "Alpha",
                "key": "proj-alpha",
                "policy": {
                    "plugins": {
                        "mode": "all",
                        "pluginRules": {pid: {"enabled": True, "access": "full"}},
                    }
                },
            },
        )
        assert r_a.status_code == 200, r_a.text
        r_b = client.post("/api/v1/projects", json={"name": "Beta", "key": "proj-beta"})
        assert r_b.status_code == 200, r_b.text

        # Query composition scoped to Project B: project plugin MUST NOT appear
        comp_b = client.get("/api/ui/composition?projectId=proj-beta").json()
        assert comp_b["project"]["id"] == "proj-beta"
        assert not comp_b["slots"].get("project.nav.item")
        assert not comp_b["slots"].get("project.page.route")
        assert not any(r["page"] == f"{pid}.page" for r in comp_b["routes"])
        # Direct access under Project B is denied 403
        client.post("/api/v1/projects/proj-beta/select")
        assert client.get(f"/api/v1/x/{pid}/sync").status_code == 403
        assert client.get(f"/api/v1/plugin-assets/{pid}/1.0.0/index.html").status_code == 403

        # AI toolkit for Project B excludes project-scoped plugin tools when unchecked
        pol_b = rt.core.identity.get_project_policy("proj-beta").model_dump(by_alias=True)
        pol_b["plugins"]["requireOptInPlugins"] = [pid]
        tk_b = build_agent_toolkit(
            tool_bus=rt.agent_runner.tool_bus,
            ai_gateway=rt.core.ai_gateway,
            project_policy=pol_b,
        )
        assert not any(name.endswith("list_cases") or name.endswith("create_case") for name in tk_b.tool_meta)

        # Query composition scoped to Project A: appears ONLY in project.* slots, never in platform routes
        comp_a = client.get("/api/ui/composition?projectId=proj-alpha").json()
        assert comp_a["project"]["id"] == "proj-alpha"
        assert not any(r["page"] == f"{pid}.page" for r in comp_a["routes"])
        p_nav = next(
            s for s in comp_a["slots"]["project.nav.item"] if s["id"] == f"{pid}.nav"
        )
        assert p_nav["data"]["slug"] == "case-hub"
        assert p_nav["data"]["placement"]["scope"] == "project"
        assert p_nav["data"]["placement"]["mode"] == "standalone"
        p_route = next(
            s for s in comp_a["slots"]["project.page.route"] if s["id"] == f"{pid}.page"
        )
        signed_url = p_route["data"]["iframeUrl"]
        assert signed_url.startswith("/api/v1/plugin-assets/s/")
        assert client.get(signed_url).status_code == 200
        # project.config.section keeps data.scope='secrets'
        p_sec = next(
            s for s in comp_a["slots"]["project.config.section"] if s["id"] == f"{pid}.secrets-ext"
        )
        assert p_sec["data"]["scope"] == "secrets"
        # project.overview.card 已下线（前端插件契约 §4.2 / §9）：插件声明的该槽位贡献不再下发
        assert "project.overview.card" not in comp_a["slots"]

        # AI toolkit for Project A includes both read and write tools
        pol_a = rt.core.identity.get_project_policy("proj-alpha").model_dump(by_alias=True)
        pol_a["plugins"]["requireOptInPlugins"] = [pid]
        tk_a = build_agent_toolkit(
            tool_bus=rt.agent_runner.tool_bus,
            ai_gateway=rt.core.ai_gateway,
            project_policy=pol_a,
        )
        assert any(name.endswith("list_cases") for name in tk_a.tool_meta)
        assert any(name.endswith("create_case") for name in tk_a.tool_meta)

        # Readonly in Project A allows GET & read AI tool, denies write AI tool & POST
        client.put(
            "/api/v1/projects/proj-alpha/policy",
            json={
                "plugins": {
                    "mode": "all",
                    "pluginRules": {pid: {"enabled": True, "access": "readonly"}},
                }
            },
        )
        client.post("/api/v1/projects/proj-alpha/select")
        assert client.get(f"/api/v1/x/{pid}/sync").status_code == 200
        # WHTEST-1470：读写档位下线——legacy readonly 收敛为 full，写放行（deny 才拦）。
        r_rw_post = client.post(f"/api/v1/x/{pid}/sync", json={})
        assert r_rw_post.status_code == 200
        pol_a_ro = rt.core.identity.get_project_policy("proj-alpha").model_dump(by_alias=True)
        pol_a_ro["plugins"]["requireOptInPlugins"] = [pid]
        tk_a_ro = build_agent_toolkit(
            tool_bus=rt.agent_runner.tool_bus,
            ai_gateway=rt.core.ai_gateway,
            project_policy=pol_a_ro,
        )
        assert any(name.endswith("list_cases") for name in tk_a_ro.tool_meta)
        # WHTEST-1470：读写档位下线——legacy readonly 收敛为 full，写工具不再被剔除。
        assert any(name.endswith("create_case") for name in tk_a_ro.tool_meta)

        # Nonexistent or archived projectId fails closed without leaking project plugins
        comp_missing = client.get("/api/ui/composition?projectId=does-not-exist").json()
        assert comp_missing["project"]["id"] == ""
        assert not comp_missing["slots"].get("project.nav.item")
        assert not comp_missing["slots"].get("project.page.route")

        # Unchecking plugin in Project A drops it from composition & invalidates signed URL
        client.put(
            "/api/v1/projects/proj-alpha/policy",
            json={"plugins": {"mode": "all", "pluginRules": {pid: {"enabled": False, "access": "full"}}}},
        )
        comp_a_off = client.get("/api/ui/composition?projectId=proj-alpha").json()
        assert comp_a_off["etag"] != comp_a["etag"]
        assert not comp_a_off["slots"].get("project.nav.item")
        assert client.get(signed_url).status_code == 403


def test_admin_cross_layer_migration_validation_rbac_and_purge_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    rt = PlatformRuntime()
    app = create_app(rt)

    with TestClient(app) as client:
        pid = "com.acme.sys-audit"
        _install_zip_plugin(
            client,
            plugin_id=pid,
            manifest_yaml=_platform_plugin_manifest(pid),
            with_worker=False,
        )
        client.post("/api/v1/projects", json={"name": "Workspace", "key": "ws-1"})

        # Validation rejects mismatched groupKey / invalid scope / invalid mode
        bad_group = client.put(
            f"/api/v1/plugins/{pid}/placement",
            json={"scope": "project", "mode": "group", "groupKey": "system"},
        )
        assert bad_group.status_code == 400
        assert bad_group.json()["code"] == "invalid_plugin_placement"

        bad_scope = client.put(
            f"/api/v1/plugins/{pid}/placement",
            json={"scope": "global", "mode": "standalone"},
        )
        assert bad_scope.status_code == 400

        # Core plugin cannot have placement mutated
        core_res = client.put(
            "/api/v1/plugins/wharttest.core.identity/placement",
            json={"scope": "project", "mode": "standalone"},
        )
        assert core_res.status_code == 400
        assert core_res.json()["code"] == "core_plugin_placement_immutable"

        # Migrate platform plugin to project layer -> disappears from platform, requires opt-in
        migrated = client.put(
            f"/api/v1/plugins/{pid}/placement",
            json={"scope": "project", "mode": "group", "groupKey": "project-config"},
        )
        assert migrated.status_code == 200
        comp_before = client.get("/api/ui/composition?projectId=ws-1").json()
        assert not any(r["page"] == f"{pid}.page" for r in comp_before["routes"])
        assert not comp_before["slots"].get("project.nav.item")

        # Enable on ws-1 -> now appears in project.nav.item under 'project-config'
        client.put(
            "/api/v1/projects/ws-1/policy",
            json={"plugins": {"mode": "all", "pluginRules": {pid: {"enabled": True, "access": "full"}}}},
        )
        comp_after = client.get("/api/ui/composition?projectId=ws-1").json()
        p_nav = next(
            s for s in comp_after["slots"]["project.nav.item"] if s["id"] == f"{pid}.nav"
        )
        assert p_nav["data"]["placement"]["scope"] == "project"
        assert p_nav["data"]["placement"]["mode"] == "group"
        assert p_nav["data"]["placement"]["groupKey"] == "project-config"
        assert p_nav["data"]["slug"] == "sys-audit"

        # RBAC: user without plugin.manage is rejected 403 on PUT/DELETE placement
        viewer_role = RoleRecord(
            id="r-place-viewer",
            code="place_viewer",
            name="Viewer",
            role_type="自定义",
            permissions=["project.view"],
        )
        rt.core.identity._roles[viewer_role.id] = viewer_role
        invited = client.post(
            "/api/v1/users/invite",
            json={
                "displayName": "Read Only User",
                "email": "viewer-place@example.com",
                "role": viewer_role.name,
                "initialPassword": "ViewerPassword@2026",
            },
        )
        assert invited.status_code == 200, invited.text

        app_auth = create_app(rt, require_auth=True)
        with TestClient(app_auth) as auth_client:
            login_res = auth_client.post(
                "/api/v1/auth/login",
                json={"email": "viewer-place@example.com", "password": "ViewerPassword@2026"},
            )
            assert login_res.status_code == 200, login_res.text
            r_forbid_put = auth_client.put(
                f"/api/v1/plugins/{pid}/placement",
                json={"scope": "platform", "mode": "standalone"},
            )
            assert r_forbid_put.status_code == 403
            r_forbid_del = auth_client.delete(
                f"/api/v1/plugins/{pid}/placement",
            )
            assert r_forbid_del.status_code == 403

        # Purge uninstall removes placement override cleanly
        r_un = client.post(f"/api/v1/plugins/{pid}/uninstall", json={"retention": "purge"})
        assert r_un.status_code == 200
        assert rt.plugin_nav_store.get("t-1", pid) is None


def test_plugin_contract_guide_reflects_real_platform_and_project_slots() -> None:
    guide = build_plugin_contract_guide()
    slot_names = {entry["slot"] for entry in guide["hostSlots"]}
    # Real platform + project slots are documented
    for expected in (
        "nav.item",
        "page.route",
        "dashboard.card",
        "page.tab",
        "settings.section",
        "project.nav.item",
        "project.page.route",
        "project.page.tab",
        "project.config.section",
    ):
        assert expected in slot_names
    # 概览卡槽位已下线（前端插件契约 §4.2）：插件改经清单 overview.metrics 参与项目概览
    assert "project.overview.card" not in slot_names
    # Removed unmounted fake slots are no longer advertised
    for removed in ("page.toolbar", "page.drawer", "table.rowAction"):
        assert removed not in slot_names
    assert "availableNavGroups" in guide
    assert "projectManifestExampleYaml" in guide
    assert "scope: project" in guide["projectManifestExampleYaml"]
