from __future__ import annotations

from pathlib import Path

from wharttest_kernel import PluginLoader, run_plugin_conformance
from wharttest_server import AsgiTestClient, create_app
from wharttest_services import CoreServicesContainer, build_core_plugins


def test_control_plane_composition_rbac_and_core_guards():
    app = create_app()
    with AsgiTestClient(app) as client:
        # 1. C1 Composition v1 endpoint + ETag conditional 304
        res = client.get("/api/ui/composition")
        assert res.status_code == 200
        comp = res.json()
        assert comp["schemaVersion"] == 1
        assert "permissions" not in comp
        assert "features" not in comp
        etag = res.headers["ETag"]

        res_304 = client.get("/api/ui/composition", headers={"If-None-Match": etag})
        assert res_304.status_code == 304

        # 2. 基座没有模块/集成插件：切到 pack-security 后 composition 仍然只有 core 页面
        res_prof = client.post("/api/profile", json={"name": "pack-security"})
        assert res_prof.status_code == 200
        menu_ids = [m["id"] for m in res_prof.json()["menu"]]
        assert menu_ids == ["projects.page"]

        # 已被删除的业务域服务不再可调用：返回可读的 plugin_not_active
        missing_scan = client.post("/api/services/security/scan", json={"payload": {"target": "app.local"}})
        assert missing_scan.status_code == 404
        assert missing_scan.json()["code"] == "plugin_not_active"

        # core 服务动作仍然可用
        projects_list = client.post("/api/services/projects/list", json={"payload": {}})
        assert projects_list.status_code == 200
        assert isinstance(projects_list.json()["result"], list)

        # 3. Switch role to viewer: 写操作被 RBAC 拒绝，core 页面仍可见
        role_res = client.post("/api/role", json={"role": "viewer"})
        assert role_res.status_code == 200
        viewer_menu = [m["id"] for m in role_res.json()["menu"]]
        assert "projects.page" in viewer_menu

        forbidden_toggle = client.post(
            "/api/plugins/wharttest.core.identity/toggle",
            json={"enabled": False},
        )
        assert forbidden_toggle.status_code == 403
        assert forbidden_toggle.json()["code"] == "permission_denied"

        # Switch back to admin
        client.post("/api/role", json={"role": "admin"})

        # 4. Core primary plugin owns master data: uninstall is refused
        core_del = client.post(
            "/api/v1/plugins/wharttest.core.identity/uninstall",
            json={"retention": "keep"},
        )
        assert core_del.status_code == 400
        assert core_del.json()["code"] == "core_uninstall_forbidden"

        # 5. Core plugin cannot be disabled either
        core_disable = client.post("/api/v1/plugins/wharttest.core.identity/disable")
        assert core_disable.status_code == 400
        assert core_disable.json()["code"] == "core_disable_forbidden"

        # 6. Source plugin in T0 is rejected at install API
        bad_install = client.post(
            "/api/v1/plugins/install",
            json={
                "pluginId": "io.github.bad.t0-source",
                "version": "0.1.0",
                "distribution": "source",
                "tier": "T0",
            },
        )
        assert bad_install.status_code == 400
        assert bad_install.json()["code"] == "source_in_t0_forbidden"


async def test_conformance_suite_passes_for_example_plugins():
    core = CoreServicesContainer.create()
    core_plugins = list(build_core_plugins(core).values())
    assert [p.manifest.id for p in core_plugins] == [
        "wharttest.core.identity",
        "wharttest.core.approvals",
        "wharttest.core.audit",
    ]

    # 官方插件已从基座删除，插件一致性套件用 examples/ 下的三种分发模板继续验证
    examples_dir = Path(__file__).resolve().parents[1] / "examples"
    loader = PluginLoader()
    for sub in ("t0-module-plugin", "t1-source-plugin", "t2-iframe-plugin"):
        ex_plugin = loader.load_from_directory(examples_dir / sub)
        ex_res = await run_plugin_conformance(ex_plugin, dependency_plugins=core_plugins)
        assert ex_res.passed is True, f"Example {sub} failed conformance: {ex_res.errors}"
