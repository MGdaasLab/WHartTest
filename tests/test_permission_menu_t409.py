from __future__ import annotations

from wharttest_contracts import (
    PermissionRegistryEntry,
    RoleCreateRequest,
    RoleRecord,
    load_permission_registry,
)
from wharttest_server import AsgiTestClient, create_app
from wharttest_services.identity import (
    PERMISSION_MENU_ORDER,
    RETAINED_LEGACY_PERMISSIONS,
    CoreIdentityService,
    permission_menu,
)

EXPECTED_MENU: dict[str, str | None] = {
    "project.view": "project-management",
    "project.create": "project-management",
    "project.edit": "project-management",
    "project.archive": "project-management",
    "project.delete": "project-management",
    "project.repo.manage": "project-management",
    "project.secret.manage": "project-management",
    "project.version.manage": "project-management",
    "project.environment.manage": "project-management",
    "project.overview.manage": "project-management",
    "project.write": "project-management",
    "plugin.data.write": "project-management",
    "project.member.view": "project-management",
    "project.member.manage": "project-management",
    "project.policy.view": "project-management",
    "project.policy.manage": "project-management",
    "project.repo.view": "project-management",
    "project.secret.view": "project-management",
    "project.version.view": "project-management",
    "project.environment.view": "project-management",
    "approval.view": "ai",
    "approval.decide": "ai",
    "ai.model.view": "ai",
    "ai.model.create": "ai",
    "ai.model.edit": "ai",
    "ai.model.delete": "ai",
    "ai.model.test": "ai",
    "ai.model.manage": "ai",
    "ai.mcp.view": "ai",
    "ai.mcp.create": "ai",
    "ai.mcp.edit": "ai",
    "ai.mcp.delete": "ai",
    "ai.mcp.test": "ai",
    "ai.mcp.grant.view": "ai",
    "ai.mcp.manage": "ai",
    "ai.skill.view": "ai",
    "ai.skill.create": "ai",
    "ai.skill.edit": "ai",
    "ai.skill.delete": "ai",
    "ai.skill.test": "ai",
    "ai.skill.manage": "ai",
    # ai.approval.view / edit / manage 已于 2026-12-23 退役（审批偏好登录即可，deprecated + menu null）：
    # 权限矩阵默认剔除 deprecated 点，这里不再登记。
    "sop.view": "ai",
    "sop.create": "ai",
    "sop.edit": "ai",
    "sop.delete": "ai",
    "chat.prompt.view": "ai",
    "chat.prompt.create": "ai",
    "chat.prompt.edit": "ai",
    "chat.prompt.delete": "ai",
    "node.view": "nodes",
    "node.create": "nodes",
    "node.edit": "nodes",
    "node.delete": "nodes",
    "node.exec": "nodes",
    "node.package.manage": "nodes",
    "node.manage": "nodes",
    "plugin.view": "plugin-market",
    "plugin.install": "plugin-market",
    "plugin.edit": "plugin-market",
    "plugin.delete": "plugin-market",
    "plugin.manage": "plugin-market",
    "license.view": "plugin-market",
    "license.edit": "plugin-market",
    "license.manage": "plugin-market",
    "user.view": "user-management",
    "user.create": "user-management",
    "user.edit": "user-management",
    "user.export": "user-management",
    "user.delete": "user-management",
    "user.manage": "user-management",
    "org.view": "user-management",
    "org.create": "user-management",
    "org.edit": "user-management",
    "org.export": "user-management",
    "org.delete": "user-management",
    "org.manage": "user-management",
    "role.view": "user-management",
    "role.create": "user-management",
    "role.edit": "user-management",
    "role.delete": "user-management",
    "role.manage": "user-management",
    # apikey.manage / view / create / delete 已于 2026-12-23 退役（API Key 是个人凭据，登录即可）：
    # 同 ai.approval.*，不再登记进矩阵期望表。
    "notification.view": "notifications",
    "notification.edit": "notifications",
    "notification.manage": "notifications",
    "audit.view": "system-management",
    "oplog.read": "system-management",
    "llmlog.read": "system-management",
    "sso.view": "system-management",
    "sso.edit": "system-management",
    "sso.manage": "system-management",
    "system.config.view": "system-management",
    "system.config.edit": "system-management",
    "system.config.manage": "system-management",
    "case.write": None,
}


def test_registry_defines_menu_for_every_permission_point() -> None:
    assert PERMISSION_MENU_ORDER == (
        "project-management",
        "ai",
        "nodes",
        "plugin-market",
        "user-management",
        "notifications",
        "system-management",
    )
    registry = load_permission_registry()
    by_point = {entry.point: entry for entry in registry.permissions}
    for entry in registry.permissions:
        assert entry.menu is None or entry.menu in PERMISSION_MENU_ORDER
        if entry.deprecated and entry.point not in RETAINED_LEGACY_PERMISSIONS:
            assert entry.menu is None
    for point, menu in EXPECTED_MENU.items():
        assert by_point[point].menu == menu, point
    # 已下线业务域但保留授权的 case.write 保持 domain 不变
    assert by_point["case.write"].deprecated is True
    assert by_point["case.write"].domain == "case"
    assert by_point["case.write"].menu is None


def test_permission_matrix_exposes_menu_grouped_by_sidebar_order() -> None:
    app = create_app()
    registry_points = [entry.point for entry in load_permission_registry().permissions]
    with AsgiTestClient(app) as client:
        for path in ("/api/v1/permissions", "/api/v1/permissions/matrix"):
            payload = client.get(path).json()
            rows = payload["permissions"]
            # EXPECTED_MENU 必须覆盖每一个在册权限点：总数由它和返回行数共同决定，不写魔法数字。
            assert payload["totalPermissions"] == len(EXPECTED_MENU) == len(rows)
            assert {row["point"] for row in rows} == set(EXPECTED_MENU)
            for row in rows:
                assert set(row) >= {
                    "point",
                    "domain",
                    "menu",
                    "description",
                    "descriptionEn",
                    "owner",
                    "grants",
                    "resource",
                    "action",
                    "deprecated",
                    "legacyAlias",
                    "replacedBy",
                }
                # 操作级点：point 与 resource.action 一致；旧模块级别名带 replacedBy。
                assert row["point"] == f'{row["resource"]}.{row["action"]}'
                assert row["legacyAlias"] is bool(row["replacedBy"])
                assert row["menu"] == EXPECTED_MENU[row["point"]]
                assert row["menu"] is None or row["menu"] in PERMISSION_MENU_ORDER
            # 按菜单顺序聚组，null 排最后；组内保持注册表顺序
            ranks = [
                PERMISSION_MENU_ORDER.index(row["menu"])
                if row["menu"] is not None
                else len(PERMISSION_MENU_ORDER)
                for row in rows
            ]
            assert ranks == sorted(ranks)
            assert rows[-1]["point"] == "case.write"
            for menu in (*PERMISSION_MENU_ORDER, None):
                expected = [
                    point
                    for point in registry_points
                    if point in EXPECTED_MENU and EXPECTED_MENU[point] == menu
                ]
                actual = [row["point"] for row in rows if row["menu"] == menu]
                assert actual == expected, menu
            # domain 字段保留不变
            by_point = {row["point"]: row for row in rows}
            assert by_point["project.view"]["domain"] == "project"
            assert by_point["case.write"]["domain"] == "case"


def test_registry_menu_missing_or_unknown_falls_back_to_null() -> None:
    without_menu = PermissionRegistryEntry(point="x.view", domain="x", description="", owner="x")
    assert without_menu.menu is None
    assert permission_menu(without_menu) is None

    unknown_menu = PermissionRegistryEntry(
        point="x.view", domain="x", menu="not-a-menu", description="", owner="x"
    )
    assert permission_menu(unknown_menu) is None

    valid_menu = PermissionRegistryEntry(
        point="x.view", domain="x", menu="ai", description="", owner="x"
    )
    assert permission_menu(valid_menu) == "ai"

    # 注册表条目完全没有 menu 属性时也不抛错
    assert permission_menu(object()) is None


def test_case_write_is_retained_and_not_purged_from_roles() -> None:
    svc = CoreIdentityService()
    svc._roles["legacy_adopt"] = RoleRecord(
        id="legacy_adopt",
        code="legacy_adopt",
        name="对话采纳",
        role_type="自定义",
        permissions=["project.view", "case.write"],
        module_tags=["对话采纳"],
    )
    role = svc._roles["legacy_adopt"]
    assert set(role.permissions) == {"project.view", "case.write"}
    assert role.module_tags == ["对话采纳"]

    row = next(item for item in svc.permission_matrix()["permissions"] if item["point"] == "case.write")
    assert row["menu"] is None
    assert row["grants"]["legacy_adopt"] is True

    # 保留点仍可授予（历史兼容），但菜单树中不展示
    created = svc.create_role(
        RoleCreateRequest(
            name="新采纳角色",
            code="new_adopt",
            permissions=["project.view", "case.write"],
        )
    )
    assert set(created.permissions) == {"project.view", "case.write"}
