"""插件市场生命周期回归（空目录基座，t-331）。

基座不再内置 12 模块 / 10 集成插件，市场从空目录开始。本回归用一个真实的自定义插件
（`com.customer.scanner`）验证插件市场基础设施在空目录下完整可用：安装、目录回写、
启用/停用、升级与版本快照、回滚、卸载收敛、诊断、席位/用量、内置插件保护、离线安装默认值。
"""

from __future__ import annotations

from typing import Any

from wharttest_server.app import create_app
from wharttest_server.asgi_client import AsgiTestClient
from wharttest_server.runtime import PlatformRuntime

CUSTOM_PLUGIN_ID = "com.customer.scanner"


def _market_item(client: AsgiTestClient, plugin_id: str) -> dict[str, Any] | None:
    response = client.get("/api/v1/market/plugins")
    assert response.status_code == 200
    return next((item for item in response.json()["items"] if item["pluginId"] == plugin_id), None)


def _inventory(client: AsgiTestClient) -> dict[str, dict[str, Any]]:
    response = client.get("/api/v1/plugins")
    assert response.status_code == 200
    return {entry["id"]: entry for entry in response.json()["items"]}


def _menu_ids(client: AsgiTestClient) -> list[str]:
    response = client.get("/api/ui/composition")
    assert response.status_code == 200
    return [item["id"] for item in response.json()["menu"]]


def _install(client: AsgiTestClient, plugin_id: str = CUSTOM_PLUGIN_ID, version: str = "1.0.0"):
    return client.post(
        "/api/v1/plugins/install",
        json={"pluginId": plugin_id, "version": version, "tier": "T1", "distribution": "binary", "signed": True},
    )


def test_install_enable_upgrade_rollback_and_uninstall_custom_plugin() -> None:
    rt = PlatformRuntime()
    with AsgiTestClient(create_app(rt)) as client:
        # 0. 空目录：市场里还没有这个插件
        assert _market_item(client, CUSTOM_PLUGIN_ID) is None

        # 1. 安装后立即进入运行时清单与市场目录（空目录不是「市场不可用」）
        installed = _install(client)
        assert installed.status_code == 200
        assert installed.json()["state"] == "succeeded"
        # 旧 JSON 元数据安装没有包可验签：客户端声明的 signed 一律忽略，装进来默认停用
        assert _inventory(client)[CUSTOM_PLUGIN_ID]["state"] == "disabled"
        card = _market_item(client, CUSTOM_PLUGIN_ID)
        assert card is not None
        assert card["installed"] is True
        assert card["enabled"] is False
        assert client.post(f"/api/v1/plugins/{CUSTOM_PLUGIN_ID}/enable").status_code == 200
        assert _inventory(client)[CUSTOM_PLUGIN_ID]["state"] == "active"
        card = _market_item(client, CUSTOM_PLUGIN_ID)
        assert card is not None
        assert card["enabled"] is True
        assert card["version"] == "1.0.0"
        assert card["statusLabel"] == "已安装"

        # 2. 升级写回版本与快照
        upgraded = client.post(f"/api/v1/plugins/{CUSTOM_PLUGIN_ID}/upgrade", json={"version": "2.0.0"})
        assert upgraded.status_code == 200
        card = _market_item(client, CUSTOM_PLUGIN_ID)
        assert card is not None
        assert card["version"] == "2.0.0"
        assert card["latest"] == "2.0.0"
        assert card["hasUpdate"] is False
        assert card["snapshots"][-1] == "2.0.0"

        # 3. 回滚到上一快照
        rolled = client.post(f"/api/v1/plugins/{CUSTOM_PLUGIN_ID}/rollback")
        assert rolled.status_code == 200
        assert rolled.json()["rolledBackTo"] == "1.0.0"
        assert _market_item(client, CUSTOM_PLUGIN_ID)["version"] == "1.0.0"

        # 4. check-updates（模拟已发布新版本）→ upgrade-all
        checked = client.post("/api/v1/plugins/check-updates", json={"simulateUpdates": True})
        assert checked.status_code == 200
        assert checked.json()["updatableCount"] >= 1
        upgraded_all = client.post("/api/v1/plugins/upgrade-all")
        assert upgraded_all.status_code == 200
        assert upgraded_all.json()["count"] >= 1
        assert upgraded_all.json()["upgraded"][0]["pluginId"] == CUSTOM_PLUGIN_ID

        # 5. 停用 / 启用：宿主状态与目录同时收敛
        assert client.post(f"/api/v1/plugins/{CUSTOM_PLUGIN_ID}/disable").status_code == 200
        assert _inventory(client)[CUSTOM_PLUGIN_ID]["state"] == "disabled"
        assert _market_item(client, CUSTOM_PLUGIN_ID)["enabled"] is False
        assert client.post(f"/api/v1/plugins/{CUSTOM_PLUGIN_ID}/enable").status_code == 200
        assert _inventory(client)[CUSTOM_PLUGIN_ID]["state"] == "active"
        assert _market_item(client, CUSTOM_PLUGIN_ID)["enabled"] is True

        # 6. 项目级配置 patch
        configured = client.post(
            f"/api/v1/plugins/{CUSTOM_PLUGIN_ID}/config",
            json={"projectId": "ecommerce", "config": {"threads": 4}},
        )
        assert configured.status_code == 200
        assert configured.json()["config"] == {"threads": 4}

        # 7. 诊断 / 授权 / 席位 / 用量（免费插件也必须有可读返回）
        diag = client.get(f"/api/v1/plugins/{CUSTOM_PLUGIN_ID}/diagnostics")
        assert diag.status_code == 200
        assert diag.json()["pluginId"] == CUSTOM_PLUGIN_ID
        assert diag.json()["tier"] == "T1"
        entitlement = client.get(f"/api/v1/plugins/{CUSTOM_PLUGIN_ID}/entitlement")
        assert entitlement.status_code == 200
        assert entitlement.json()["free"] is True
        seats = client.get(f"/api/v1/plugins/{CUSTOM_PLUGIN_ID}/seats")
        assert seats.status_code == 200
        assert seats.json()["seats"] == []
        assert seats.json()["used"] == 0
        usage = client.get(f"/api/v1/plugins/{CUSTOM_PLUGIN_ID}/usage")
        assert usage.status_code == 200
        assert usage.json()["events"] == []

        # 8. 卸载：目录回写为未安装，composition 仍只发布 core 页面
        removed = client.post(f"/api/v1/plugins/{CUSTOM_PLUGIN_ID}/uninstall", json={"retention": "keep"})
        assert removed.status_code == 200
        assert removed.json()["uninstalled"] is True
        card = _market_item(client, CUSTOM_PLUGIN_ID)
        assert card is not None
        assert card["installed"] is False
        assert card["enabled"] is False
        assert card["statusLabel"] == "未安装"
        assert _menu_ids(client) == ["projects.page"]

        # 9. 内置 core 插件仍然禁止卸载
        core = client.post("/api/v1/plugins/wharttest.core.identity/uninstall", json={"retention": "keep"})
        assert core.status_code == 400
        assert core.json()["code"] == "core_uninstall_forbidden"


def test_install_cannot_overwrite_builtin_manifest() -> None:
    rt = PlatformRuntime()
    with AsgiTestClient(create_app(rt)) as client:
        response = client.post(
            "/api/v1/plugins/install",
            json={
                "pluginId": "wharttest.core.identity",
                "version": "9.9.9",
                "tier": "T1",
                "distribution": "binary",
                "signed": True,
            },
        )
        assert response.status_code == 409
        assert response.json()["code"] == "builtin_plugin_protected"

        manifest = rt.registry["wharttest.core.identity"].manifest
        assert manifest.version == "3.0.0"
        assert manifest.name == "身份与项目治理核心服务"

        # 触发一次 reload：core 扩展点必须仍然存在
        assert client.post("/api/profile", json={"name": "pack-default"}).status_code == 200
        assert _menu_ids(client) == ["projects.page"]

        # 非内置插件仍可通过安装接口进入运行时（空目录下市场依然可用）
        custom = _install(client, plugin_id="com.customer.auditor")
        assert custom.status_code == 200
        # 未验签的旧 JSON 安装默认停用；显式启用后才进入 active
        assert _inventory(client)["com.customer.auditor"]["state"] == "disabled"
        assert client.post("/api/v1/plugins/com.customer.auditor/enable").status_code == 200
        assert _inventory(client)["com.customer.auditor"]["state"] == "active"


def test_offline_install_defaults_to_disabled_and_marked_unsigned() -> None:
    with AsgiTestClient(create_app(PlatformRuntime())) as client:
        response = client.post(
            "/api/v1/plugins/install-offline",
            json={"filename": "customer-probe-1.2.0.whl", "signed": False, "version": "1.2.0"},
        )
        assert response.status_code == 200
        payload = response.json()
        assert payload["enabled"] is False
        assert payload["unsigned"] is True

        card = _market_item(client, payload["pluginId"])
        assert card is not None
        assert card["installed"] is True
        assert card["enabled"] is False
        assert card["unsigned"] is True
        assert card["statusLabel"] == "已停用"


def test_enable_custom_plugin_keeps_unaffected_runtime_contexts() -> None:
    """安装 / 启用一个插件走增量重载：未受影响的已激活插件 context 不重建（T1 worker 不重启）。"""
    rt = PlatformRuntime()
    with AsgiTestClient(create_app(rt)) as client:
        assert rt.host is not None
        host = rt.host
        before = {ctx.plugin_id: ctx for ctx in host.contexts}
        assert "wharttest.core.identity" in before

        installed = _install(client)
        assert installed.status_code == 200
        assert rt.host is host
        after_install = {ctx.plugin_id: ctx for ctx in host.contexts}
        assert all(after_install.get(pid) is ctx for pid, ctx in before.items())

        enabled = client.post(f"/api/v1/plugins/{CUSTOM_PLUGIN_ID}/enable")
        assert enabled.status_code == 200
        assert rt.host is host
        after_enable = {ctx.plugin_id: ctx for ctx in host.contexts}
        assert all(after_enable.get(pid) is ctx for pid, ctx in before.items())
        assert CUSTOM_PLUGIN_ID in after_enable
        assert _inventory(client)[CUSTOM_PLUGIN_ID]["state"] == "active"
