"""基座插件市场归零回归（t-331）。

用户口径：生产基座要干净——不要「后端实现了、前端没界面」的占位插件。
因此 12 个官方模块插件 + 10 个集成插件（含 Jira 同步、SSO）已从后端删除，
插件市场基础设施（清单/安装/启用/停用/升级/回滚/卸载/离线安装/诊断/席位/用量）保留，
空目录即正常工作。

本回归固定五件事：
1. `GET /api/v1/market/plugins` 与 `GET /api/v1/plugins` 在空目录下的返回（空数组 / 仅 8 个 core）；
2. 未知插件的 enable / disable / upgrade / rollback / uninstall / detail / 席位等一律 404 且带可读 message；
3. 离线安装非法包（空文件名 / 路径穿越 / 非插件包格式 / 非法版本 / 非法插件 ID）返回 400；
4. composition 只发布 core 的 `/projects`，不再出现任何模块页面路径；
5. 四个方案包同构，都不再登记 module / integration 插件。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from wharttest_server.app import create_app
from wharttest_server.asgi_client import AsgiTestClient
from wharttest_server.runtime import PlatformRuntime

REPO_ROOT = Path(__file__).resolve().parents[1]
PACK_FILES = tuple(sorted((REPO_ROOT / "packs").glob("*/wharttest.pack.yml")))

# 3 个 L1 核心服务（基座唯一发布的一组插件）
CORE_PLUGIN_IDS: tuple[str, ...] = (
    "wharttest.core.identity",
    "wharttest.core.approvals",
    "wharttest.core.audit",
)

# 已删除的前端业务页面路径：composition 一律不得再下发
DELETED_PAGE_PATHS: tuple[str, ...] = (
    "/requirements",
    "/quality-metrics",
    "/test-plans",
    "/asset-versions",
    "/functional-testing",
    "/api-testing",
    "/ui-automation",
    "/security-testing",
    "/defects",
    "/task-center",
    "/knowledge",
    "/data-factory",
    "/integrations/jira",
)

# 已从后端删除的官方插件 ID：不得再出现在市场、清单、方案包或 composition 中
REMOVED_PLUGIN_IDS: tuple[str, ...] = (
    "wharttest.module.requirements",
    "wharttest.module.quality-metrics",
    "wharttest.module.test-plans",
    "wharttest.module.asset-versions",
    "wharttest.module.functional",
    "wharttest.module.api-testing",
    "wharttest.module.ui-automation",
    "wharttest.module.security",
    "wharttest.module.defects",
    "wharttest.module.task-center",
    "wharttest.module.knowledge",
    "wharttest.module.data-factory",
    "wharttest.integration.ci-gitlab",
    "wharttest.integration.ci-github",
    "wharttest.integration.ci-jenkins",
    "wharttest.integration.ci-argocd",
    "wharttest.integration.im-email",
    "wharttest.integration.im-wecom",
    "wharttest.integration.im-feishu",
    "wharttest.integration.im-dingtalk",
    "wharttest.integration.im-webhook",
    "wharttest.integration.sso",
    "wharttest.integration.defect-jira",
)


@pytest.fixture(autouse=True)
def _isolate_persistence(monkeypatch: pytest.MonkeyPatch) -> None:
    """回归只校验宿主推导，不读取本地生产库里的历史覆盖/市场状态。"""
    monkeypatch.delenv("DATABASE_URL", raising=False)


def _client() -> AsgiTestClient:
    return AsgiTestClient(create_app(PlatformRuntime()))


def _composition(client: AsgiTestClient) -> dict[str, Any]:
    response = client.get("/api/ui/composition")
    assert response.status_code == 200
    return response.json()


def _market(client: AsgiTestClient) -> dict[str, Any]:
    response = client.get("/api/v1/market/plugins")
    assert response.status_code == 200
    return response.json()


def _inventory(client: AsgiTestClient) -> dict[str, dict[str, Any]]:
    response = client.get("/api/v1/plugins")
    assert response.status_code == 200
    return {entry["id"]: entry for entry in response.json()["items"]}


def test_market_and_inventory_are_empty_on_the_clean_base() -> None:
    with _client() as client:
        market = _market(client)
        assert market["items"] == []
        assert market["total"] == 0
        assert market["counts"] == {"market": 0, "installed": 0, "updatable": 0, "pending": 0}
        assert market["frontendState"]["items"] == {}

        # 带过滤参数也必须是空数组，而不是报错
        for params in ({"view": "installed"}, {"kind": "integration"}, {"keyword": "jira"}):
            response = client.get("/api/v1/market/plugins", params=params)
            assert response.status_code == 200
            assert response.json()["items"] == []

        # 清单接口：只保留 8 个 L1 core，且全部 active
        for path in ("/api/v1/plugins", "/api/v1/plugins/inventory"):
            response = client.get(path)
            assert response.status_code == 200
            items = {entry["id"]: entry for entry in response.json()["items"]}
            assert set(items) == set(CORE_PLUGIN_IDS)
            assert all(entry["state"] == "active" for entry in items.values())
            assert all(entry["kind"] == "core" for entry in items.values())

        # 已删除的插件既不在市场，也不在清单
        for plugin_id in REMOVED_PLUGIN_IDS:
            assert plugin_id not in _inventory(client)
            detail = client.get(f"/api/v1/market/plugins/{plugin_id}")
            assert detail.status_code == 404
            assert detail.json()["code"] == "plugin_not_found"


def test_unknown_plugin_operations_return_404_with_readable_message() -> None:
    with _client() as client:
        operations = (
            ("post", "/api/v1/plugins/not-exist/enable", None),
            ("post", "/api/v1/plugins/not-exist/disable", None),
            ("post", "/api/v1/plugins/not-exist/upgrade", {"version": "2.0.0"}),
            ("post", "/api/v1/plugins/not-exist/rollback", None),
            ("post", "/api/v1/plugins/not-exist/uninstall", {"retention": "keep"}),
            ("delete", "/api/v1/plugins/not-exist", None),
            ("post", "/api/v1/plugins/not-exist/config", {"projectId": "ecommerce", "config": {}}),
            ("get", "/api/v1/plugins/not-exist/diagnostics", None),
            ("get", "/api/v1/plugins/not-exist/entitlement", None),
            ("get", "/api/v1/plugins/not-exist/seats", None),
            ("get", "/api/v1/plugins/not-exist/usage", None),
            ("get", "/api/v1/market/plugins/not-exist", None),
        )
        for method, path, body in operations:
            response = getattr(client, method)(path) if body is None else getattr(client, method)(path, json=body)
            assert response.status_code == 404, f"{method.upper()} {path} -> {response.status_code}"
            payload = response.json()
            assert payload["code"] == "plugin_not_found", f"{method.upper()} {path} -> {payload}"
            assert "not-exist" in payload["message"], f"{path} 的 message 不可读：{payload['message']}"

        # 批量操作遇到未知插件同样 404（不能静默跳过）
        batch = client.post("/api/v1/plugins/batch", json={"action": "enable", "pluginIds": ["not-exist"]})
        assert batch.status_code == 404
        assert batch.json()["code"] == "plugin_not_found"

        # 安装统一走 POST /api/v1/plugins/install；{id}/install 这种子路由不存在，
        # 不能像旧前端那样靠它「静默安装」，只能拿到路由层拒绝。
        assert client.post("/api/v1/plugins/not-exist/install").status_code in (404, 405)

        # 已删除的官方插件 ID 不再被基座保留：可以像普通第三方插件一样走安装接口
        reclaimed = client.post(
            "/api/v1/plugins/install",
            json={
                "pluginId": "wharttest.module.requirements",
                "version": "1.0.0",
                "tier": "T1",
                "distribution": "binary",
                "signed": True,
            },
        )
        assert reclaimed.status_code == 200
        # 旧 JSON 安装没有包可验签 → 默认停用（客户端 signed 声明不再生效）
        assert _inventory(client)["wharttest.module.requirements"]["state"] == "disabled"


def test_install_offline_rejects_invalid_packages_with_400() -> None:
    with _client() as client:
        invalid_packages = (
            {"filename": ""},
            {"filename": "   "},
            {"filename": "../evil-1.0.0.whl"},
            {"filename": "scanner.exe"},
            {"filename": "scanner-1.0.0.whl", "version": "not-a-version"},
            {"filename": "scanner-1.0.0.whl", "pluginId": "nope"},
            {"filename": "scanner-1.0.0.whl", "pluginId": "com.customer.Bad_ID"},
        )
        for body in invalid_packages:
            response = client.post("/api/v1/plugins/install-offline", json=body)
            assert response.status_code == 400, f"{body} -> {response.status_code} {response.text}"
            assert response.json()["code"].startswith("offline_package"), response.json()

        # 合法离线包仍可安装（基础设施在空目录下可用），且默认停用 + 标记未签名
        ok = client.post(
            "/api/v1/plugins/install-offline",
            json={"filename": "custom-scanner-1.2.0.whl", "signed": False, "version": "1.2.0"},
        )
        assert ok.status_code == 200
        assert ok.json()["enabled"] is False
        assert ok.json()["unsigned"] is True
        installed_id = ok.json()["pluginId"]
        assert installed_id == "com.customer.custom-scanner"
        assert _inventory(client)[installed_id]["state"] == "disabled"


def test_composition_only_publishes_core_projects_page() -> None:
    with _client() as client:
        comp = _composition(client)
        routes = [route["path"] for route in comp["routes"]]
        assert routes == ["/projects"]
        menu_ids = {item["id"] for item in comp["menu"]}
        assert menu_ids == {"projects.page"}
        for path in DELETED_PAGE_PATHS:
            assert path not in routes
            assert path not in {item.get("path") for item in comp["menu"] if item.get("path")}
        # 空市场上没有任何 nav/slot 贡献，core 之外的插槽不会出现
        assert comp["slots"].get("im.channel", []) == []
        assert comp["slots"].get("ci.provider", []) == []


def test_all_packs_are_core_only() -> None:
    with _client() as client:
        for name in ("pack-base", "pack-default", "pack-security", "pack-enterprise"):
            response = client.post("/api/profile", json={"name": name})
            assert response.status_code == 200, name
            comp = _composition(client)
            assert [route["path"] for route in comp["routes"]] == ["/projects"], name
            assert {item["id"] for item in comp["menu"]} == {"projects.page"}, name
            assert set(_inventory(client)) == set(CORE_PLUGIN_IDS), name

        # 方案包文件里不再残留 module / integration 条目
        for pack_file in PACK_FILES:
            text = pack_file.read_text(encoding="utf-8")
            for plugin_id in REMOVED_PLUGIN_IDS:
                assert plugin_id not in text, f"{pack_file.name} 仍登记了已删插件 {plugin_id}"
            assert text.count("disabled: true") == 0
            assert text.count("wharttest.core.") == len(CORE_PLUGIN_IDS)
