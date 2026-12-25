"""按钮级（操作级）权限点与旧模块级点兼容换算的回归（CONTRACTS-v1 C4.3 / PERMISSION-ACTIONS.md）。

锁定四件事：
- 注册表是唯一事实源：操作级点 point = resource.action，LEGACY_EXPANSION 完全由 replacedBy 推导；
- 角色加载 / 校验把旧点换算为新点、保存回写新点（只增不减），换算幂等；
- 旧点别名只对「完整持有全部新点」的角色放行一版，只拿单个按钮的新角色不得借此越权；
- 权限矩阵同时给出平铺列表与三级树，uiCapabilities 过渡期双发。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from httpx import ASGITransport, AsyncClient
from wharttest_contracts import RoleRecord, ServiceError, load_permission_registry
from wharttest_server import AsgiTestClient, create_app
from wharttest_services.identity import PERMISSION_MENU_ORDER, CoreIdentityService
from wharttest_services.identity.common import (
    RequestIdentityContext,
    bind_request_context,
    reset_request_context,
)
from wharttest_services.identity.roles_permissions import LEGACY_EXPANSION

PWD = "ActionLevel#2026"
ADMIN_EMAIL = "admin@admin.com"
ADMIN_PWD = "123456"

# 冻结清单（docs/PERMISSION-ACTIONS.md）：全部操作级点。新增 / 删除权限点必须同步改这里。
FROZEN_ACTION_POINTS: frozenset[str] = frozenset(
    {
        # 项目
        "project.view",
        "project.create",
        "project.edit",
        "project.archive",
        "project.delete",
        "project.member.view",
        "project.member.manage",
        "project.policy.view",
        "project.policy.manage",
        "project.repo.view",
        "project.repo.manage",
        "project.secret.view",
        "project.secret.manage",
        "project.version.view",
        "project.version.manage",
        "project.environment.view",
        "project.environment.manage",
        # 概览卡片集合（项目级共享文档；项目负责人 / 成员系统角色「管理员」在项目内由身份服务自动授予）。
        "project.overview.manage",
        # WHTEST-1319：插件数据写（内置插件清单写动作统一声明此点）。
        "plugin.data.write",
        # 用户 / 组织 / 角色 / API Key
        "user.view",
        "user.create",
        "user.edit",
        "user.export",
        "user.delete",
        "org.view",
        "org.create",
        "org.edit",
        "org.export",
        "org.delete",
        "role.view",
        "role.create",
        "role.edit",
        "role.delete",
        # 审批与智能中心
        # （apikey.view / create / delete 与 ai.approval.view / edit 已于 2026-12-23 退役：
        #   对应能力是用户个人偏好，登录即可，注册表标 deprecated。）
        "approval.view",
        "approval.decide",
        "ai.model.view",
        "ai.model.create",
        "ai.model.edit",
        "ai.model.delete",
        "ai.model.test",
        "ai.mcp.view",
        "ai.mcp.create",
        "ai.mcp.edit",
        "ai.mcp.delete",
        "ai.mcp.test",
        "ai.mcp.grant.view",
        "ai.skill.view",
        "ai.skill.create",
        "ai.skill.edit",
        "ai.skill.delete",
        "ai.skill.test",
        "sop.view",
        "sop.create",
        "sop.edit",
        "sop.delete",
        "chat.prompt.view",
        "chat.prompt.create",
        "chat.prompt.edit",
        "chat.prompt.delete",
        # 执行节点
        "node.view",
        "node.create",
        "node.edit",
        "node.delete",
        "node.exec",
        "node.package.manage",
        # 插件与授权
        "plugin.view",
        "plugin.install",
        "plugin.edit",
        "plugin.delete",
        "license.view",
        "license.edit",
        # 通知
        "notification.view",
        "notification.edit",
        # 系统管理
        "audit.view",
        "oplog.read",
        "llmlog.read",
        "sso.view",
        "sso.edit",
        "system.config.view",
        "system.config.edit",
    }
)

FROZEN_LEGACY_ALIASES: frozenset[str] = frozenset(
    {
        "project.write",
        "user.manage",
        "org.manage",
        "role.manage",
        # apikey.manage 与 ai.approval.manage 已于 2026-12-23 随目标点一并退役（deprecated）。
        "ai.model.manage",
        "ai.mcp.manage",
        "ai.skill.manage",
        "plugin.manage",
        "license.manage",
        "notification.manage",
        "node.manage",
        "sso.manage",
        "system.config.manage",
    }
)

# 旧 project.write 原有的能力（只增不减）：不含成员 / 策略 / 密钥管理点。
PROJECT_WRITE_TARGETS: frozenset[str] = frozenset(
    {
        "project.create",
        "project.edit",
        "project.delete",
        "project.archive",
        "project.repo.view",
        "project.repo.manage",
        "project.secret.view",
        "project.version.manage",
        "project.environment.view",
        "project.environment.manage",
        "chat.prompt.view",
        "chat.prompt.create",
        "chat.prompt.edit",
        "chat.prompt.delete",
    }
)
USER_MANAGE_TARGETS: frozenset[str] = frozenset(
    {"user.view", "user.create", "user.edit", "user.delete", "user.export"}
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _registry_raw() -> dict[str, Any]:
    return yaml.safe_load(
        (REPO_ROOT / "docs" / "PERMISSION-REGISTRY.yaml").read_text(encoding="utf-8")
    )


def _role(code: str, permissions: list[str], **overrides: Any) -> RoleRecord:
    return RoleRecord(
        id=code,
        code=code,
        name=code,
        role_type="自定义",
        permissions=permissions,
        **overrides,
    )


def _new_client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _login(client: AsyncClient, email: str, password: str = ADMIN_PWD) -> None:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


async def _provision(admin: AsyncClient, code: str, permissions: list[str], email: str) -> None:
    created = await admin.post(
        "/api/v1/roles",
        json={"name": code, "code": code, "permissions": permissions, "assignable": True},
    )
    assert created.status_code == 200, created.text
    invited = await admin.post(
        "/api/v1/users/invite",
        json={
            "email": email,
            "displayName": email.split("@")[0],
            "role": code,
            "initialPassword": PWD,
        },
    )
    assert invited.status_code == 200, invited.text


def _bind_api_key(scopes: set[str]):
    return bind_request_context(
        RequestIdentityContext(
            user_id="u-admin",
            tenant_id="t-1",
            role="admin",
            display_name="admin",
            email="admin@example.com",
            api_key_scopes=frozenset(scopes),
        )
    )


# ---- 注册表是唯一事实源 ----


def test_registry_freezes_action_points_and_derives_legacy_expansion() -> None:
    raw = _registry_raw()
    live = [entry for entry in raw["permissions"] if not entry.get("deprecated")]
    by_point = {entry["point"]: entry for entry in live}
    for entry in live:
        assert entry["point"] == f"{entry['resource']}.{entry['action']}", entry["point"]
        assert {
            "point",
            "domain",
            "menu",
            "resource",
            "action",
            "description",
            "owner",
            "since",
        } <= set(entry)
        assert entry["description"].strip()
    aliases = {point for point, entry in by_point.items() if entry.get("replacedBy")}
    assert set(by_point) - aliases == FROZEN_ACTION_POINTS
    assert aliases == FROZEN_LEGACY_ALIASES

    # LEGACY_EXPANSION 完全由 replacedBy 推导（含传递超集：plugin.manage → ai.model.manage → sop.*）。
    direct = {point: by_point[point]["replacedBy"] for point in aliases}
    for alias, targets in direct.items():
        resolved: set[str] = set()
        pending = list(targets)
        while pending:
            target = pending.pop()
            if target not in resolved:
                resolved.add(target)
                pending.extend(direct.get(target, []))
        assert alias not in resolved
        assert LEGACY_EXPANSION[alias] == resolved & FROZEN_ACTION_POINTS
        assert LEGACY_EXPANSION[alias], alias

    assert LEGACY_EXPANSION["project.write"] == PROJECT_WRITE_TARGETS
    assert LEGACY_EXPANSION["user.manage"] == USER_MANAGE_TARGETS
    plugin_superset = LEGACY_EXPANSION["plugin.manage"]
    assert {
        "plugin.view",
        "plugin.install",
        "ai.model.create",
        "sop.view",
        "system.config.edit",
    } <= (plugin_superset)
    assert not {"license.edit", "project.create", "node.exec"} & plugin_superset
    assert "node.exec" in LEGACY_EXPANSION["node.manage"]
    # 注册表仍被 contracts 模型正常加载（新增字段只是被忽略，不破坏既有读取方）。
    registry = load_permission_registry()
    assert set(by_point) <= registry.points()
    assert "case.write" in registry.points()


def test_every_legacy_alias_is_reachable_through_registry_menu() -> None:
    registry = load_permission_registry()
    live = {entry.point: entry for entry in registry.permissions if not entry.deprecated}
    for alias in FROZEN_LEGACY_ALIASES:
        assert live[alias].menu is not None, alias
        assert live[alias].deprecated is False


# ---- 权限矩阵：平铺列表 + 三级树 ----


def test_permission_matrix_tree_is_menu_resource_actions_and_matches_flat_rows() -> None:
    svc = CoreIdentityService()
    svc._roles["legacy_writer"] = _role(
        "legacy_writer", ["project.view", "project.write"], module_tags=["项目管理"]
    )
    svc._roles["fine_creator"] = _role("fine_creator", ["project.view", "project.create"])
    matrix = svc.permission_matrix()
    rows = matrix["permissions"]
    by_point = {row["point"]: row for row in rows}

    # 平铺列表兼容：全部在册未废弃点 + 保留的 case.write；新字段逐行可读。
    assert matrix["totalPermissions"] == len(rows)
    assert len(rows) == len(FROZEN_ACTION_POINTS) + len(FROZEN_LEGACY_ALIASES) + 1
    assert set(by_point) == FROZEN_ACTION_POINTS | FROZEN_LEGACY_ALIASES | {"case.write"}
    for point in FROZEN_ACTION_POINTS:
        assert by_point[point]["legacyAlias"] is False and by_point[point]["replacedBy"] == []
    for alias in FROZEN_LEGACY_ALIASES:
        assert by_point[alias]["legacyAlias"] is True and by_point[alias]["replacedBy"]

    # 三级树只收操作级点：menu 顺序 = 侧栏顺序；资源按首次出现顺序；动作保持注册表顺序。
    tree = matrix["tree"]
    assert [node["menu"] for node in tree] == list(PERMISSION_MENU_ORDER)
    tree_points = [
        action["point"]
        for node in tree
        for resource in node["resources"]
        for action in resource["actions"]
    ]
    assert set(tree_points) == FROZEN_ACTION_POINTS
    assert "case.write" not in tree_points
    project_menu = next(node for node in tree if node["menu"] == "project-management")
    assert [resource["resource"] for resource in project_menu["resources"]] == [
        "project",
        "project.repo",
        "project.secret",
        "project.version",
        "project.environment",
        "project.overview",
        "plugin.data",
        "project.member",
        "project.policy",
    ]
    project_actions = project_menu["resources"][0]["actions"]
    assert [action["action"] for action in project_actions] == [
        "view",
        "create",
        "edit",
        "archive",
        "delete",
    ]
    assert all(action["point"] == f"project.{action['action']}" for action in project_actions)

    # grants 与平铺行同值：换算后的旧角色对别名行同样回显已授予；只拿单个按钮的角色不回显别名。
    for node in tree:
        for resource in node["resources"]:
            for action in resource["actions"]:
                assert action["grants"] == by_point[action["point"]]["grants"]
    for action in project_actions:
        # 换算后的旧角色在它所持资源的每个动作上都是已授予。
        assert action["grants"]["legacy_writer"] is True
    assert by_point["user.create"]["grants"]["legacy_writer"] is False
    assert by_point["project.write"]["grants"] == {
        "admin": True,
        "legacy_writer": True,
        "fine_creator": False,
    }
    assert by_point["project.create"]["grants"]["fine_creator"] is True
    assert by_point["project.delete"]["grants"]["fine_creator"] is False
    assert by_point["case.write"]["grants"]["admin"] is True
    assert by_point["case.write"]["grants"]["legacy_writer"] is False

    # include_deprecated 才带出已移除业务域占位。
    full = svc.permission_matrix(include_deprecated=True)
    assert "requirement.view" in {row["point"] for row in full["permissions"]}


def test_matrix_endpoint_serves_tree_alongside_flat_list() -> None:
    app = create_app()
    with AsgiTestClient(app) as client:
        for path in ("/api/v1/permissions", "/api/v1/permissions/matrix"):
            payload = client.get(path).json()
            assert [node["menu"] for node in payload["tree"]] == list(PERMISSION_MENU_ORDER)
            tree_points = {
                action["point"]
                for node in payload["tree"]
                for resource in node["resources"]
                for action in resource["actions"]
            }
            assert tree_points == FROZEN_ACTION_POINTS


# ---- 角色加载 / 校验：旧点换算为新点 ----


def test_role_load_expands_legacy_points_in_memory_and_is_idempotent() -> None:
    svc = CoreIdentityService()
    svc._roles["legacy_writer"] = _role(
        "legacy_writer", ["project.view", "project.write"], module_tags=["项目管理"]
    )
    svc._roles["legacy_admin"] = _role("legacy_admin", ["project.view", "user.manage"])
    svc._roles["removed_domain"] = _role("removed_domain", ["project.view", "requirement.view"])
    svc._roles["wildcard"] = _role("wildcard", ["*"])

    assert svc.sanitize_legacy_roles() is True
    # WHTEST-1319 升级兼容：升级前持 project.write 别名的存量角色补授 plugin.data.write，
    # 避免升级后内置插件写操作 403。
    expected_writer = PROJECT_WRITE_TARGETS | {
        "project.view",
        "project.version.view",
        "plugin.data.write",
    }
    writer = svc._roles["legacy_writer"]
    assert set(writer.permissions) == expected_writer
    assert writer.permissions == sorted(writer.permissions)
    # 换算只动权限点，不改展示标签。
    assert writer.module_tags == ["项目管理"]
    assert set(svc._roles["legacy_admin"].permissions) == {"project.view", *USER_MANAGE_TARGETS}
    assert svc._roles["removed_domain"].permissions == ["project.view"]
    assert svc._roles["wildcard"].permissions == ["*"]
    assert svc._roles["admin"].permissions == ["*"]

    # 幂等：第二次加载不再有变化（回写后的新点就是稳定态）。
    assert svc.sanitize_legacy_roles() is False
    assert set(svc._roles["legacy_writer"].permissions) == expected_writer


def test_sanitize_grants_plugin_data_write_to_fully_expanded_legacy_roles() -> None:
    """升级兼容（WHTEST-1319）：别名已被早前版本换算掉的存量库（dev/QA 环境现状）也要补授。

    角色 permission 里已无 project.write 别名、但完整持有其全部换算点——这是 1319 上线后
    首次加载已把别名消费掉的存量角色，按旧口径它们本来就能写插件数据。
    """
    svc = CoreIdentityService()
    expanded_legacy = sorted(PROJECT_WRITE_TARGETS | {"project.view", "project.version.view"})
    svc._roles["consumed_legacy"] = _role("consumed_legacy", expanded_legacy)
    # 只持部分项目点的新式角色：升级前就写不了插件数据，不补授。
    svc._roles["partial_project"] = _role("partial_project", ["project.view", "project.repo.view"])
    # 与插件写完全无关的角色。
    svc._roles["unrelated"] = _role("unrelated", ["user.view", "org.view"])

    assert svc.sanitize_legacy_roles() is True
    granted = svc._roles["consumed_legacy"]
    assert "plugin.data.write" in granted.permissions
    assert granted.permissions == sorted(granted.permissions)
    assert set(svc._roles["partial_project"].permissions) == {"project.view", "project.repo.view"}
    assert set(svc._roles["unrelated"].permissions) == {"org.view", "user.view"}

    # 补授落到生效权限集：内置插件写动作（plugin.data.write）的判定随之放行 / 维持拒绝。
    svc.set_role("consumed_legacy")
    assert svc.allowed("plugin.data.write") is True
    svc.set_role("partial_project")
    assert svc.allowed("plugin.data.write") is False
    svc.set_role("admin")

    # 幂等：补授后的稳定态不再变化。
    assert svc.sanitize_legacy_roles() is False
    assert "plugin.data.write" in svc._roles["consumed_legacy"].permissions


def test_manage_class_actions_imply_view_but_exec_and_decide_do_not() -> None:
    svc = CoreIdentityService()
    for code, permissions in (
        ("repo_mgr", ["project.repo.manage"]),
        ("node_runner", ["node.exec"]),
        ("approver", ["approval.decide"]),
    ):
        svc._roles[code] = _role(code, permissions)
        svc.set_role(code)
        match code:
            case "repo_mgr":
                # manage 一直是 view 的超集（WHTEST-728）：只持管理点的老角色不丢读入口。
                assert svc.allowed("project.repo.view") is True
                assert svc.allowed("project.view") is False
            case "node_runner":
                assert svc.allowed("node.exec") is True
                assert svc.allowed("node.view") is False
            case "approver":
                assert svc.allowed("approval.decide") is True
                assert svc.allowed("approval.view") is False
    svc.set_role("admin")


def test_role_validation_expands_aliases_and_still_rejects_unknown_points() -> None:
    svc = CoreIdentityService()
    from wharttest_contracts import RoleCreateRequest, RoleUpdateRequest

    created = svc.create_role(
        RoleCreateRequest(
            name="换算角色", code="expanded", permissions=["project.view", "project.write"]
        )
    )
    assert set(created.permissions) == PROJECT_WRITE_TARGETS | {
        "project.view",
        "project.version.view",
    }
    assert "project.write" not in created.permissions

    updated = svc.update_role(
        "expanded",
        RoleUpdateRequest(permissions=["project.view", "user.manage"]),
    )
    assert set(updated.permissions) == {"project.view", *USER_MANAGE_TARGETS}

    # 2026-12-23 退役的别名（apikey.manage / ai.approval.manage，随目标点一并 deprecated）
    # 提交即拒：deprecated 点不允许新授予。
    with pytest.raises(ServiceError) as retired_alias:
        svc.create_role(
            RoleCreateRequest(
                name="退役别名", code="retired_alias", permissions=["project.view", "apikey.manage"]
            )
        )
    assert retired_alias.value.code == "invalid_permission_point"

    with pytest.raises(ServiceError) as unknown:
        svc.create_role(
            RoleCreateRequest(
                name="坏点", code="bad_point", permissions=["project.view", "totally.fake.point"]
            )
        )
    assert unknown.value.code == "invalid_permission_point"
    with pytest.raises(ServiceError) as removed:
        svc.create_role(
            RoleCreateRequest(name="下线点", code="removed_point", permissions=["requirement.view"])
        )
    assert removed.value.code == "invalid_permission_point"


def test_saving_a_role_writes_back_action_points_over_http() -> None:
    app = create_app()
    with AsgiTestClient(app) as client:
        created = client.post(
            "/api/v1/roles",
            json={
                "name": "旧写角色",
                "code": "http_legacy_writer",
                "permissions": ["project.view", "project.write"],
            },
        )
        assert created.status_code == 200, created.text
        role_id = created.json()["id"]
        expected = PROJECT_WRITE_TARGETS | {"project.view", "project.version.view"}
        assert set(created.json()["permissions"]) == expected
        stored = next(
            role for role in client.get("/api/v1/roles").json()["items"] if role["id"] == role_id
        )
        assert set(stored["permissions"]) == expected

        # 只拿「新建」按钮的新角色：保存的就是单个操作级点，不会被补成整个模块。
        fine = client.post(
            "/api/v1/roles",
            json={
                "name": "仅新建",
                "code": "http_fine_creator",
                "permissions": ["project.view", "project.create"],
            },
        )
        assert fine.status_code == 200, fine.text
        assert set(fine.json()["permissions"]) == {"project.view", "project.create"}


# ---- 旧点别名放行：只认完整持有 ----


def test_legacy_alias_passes_only_when_every_action_point_is_held() -> None:
    svc = CoreIdentityService()
    svc._roles["full"] = _role("full", ["project.view", *PROJECT_WRITE_TARGETS])
    svc.set_role("full")
    assert svc.allowed("project.write") is True
    assert svc.allowed("project.create") is True
    assert svc.allowed("user.manage") is False
    assert svc.allowed("project.secret.manage") is False

    # 少一个按钮（删项目）就不再等价于旧的模块级写权限：未迁移的模块级校验 fail-closed。
    svc._roles["partial"] = _role(
        "partial", ["project.view", *(PROJECT_WRITE_TARGETS - {"project.delete"})]
    )
    svc.set_role("partial")
    assert svc.allowed("project.write") is False
    assert svc.allowed("project.delete") is False
    assert svc.allowed("project.edit") is True

    svc._roles["single"] = _role("single", ["project.view", "project.create"])
    svc.set_role("single")
    assert svc.allowed("project.write") is False
    assert svc.allowed("project.edit") is False

    # 尚未经过加载换算的角色数据（如 ROLES_CATALOG 这类内置角色）：判定时同样按换算结果放行。
    svc._roles["raw_alias"] = _role("raw_alias", ["project.view", "project.write"])
    svc.set_role("raw_alias")
    assert svc.allowed("project.write") is True
    assert svc.allowed("project.archive") is True
    svc.set_role("admin")


def test_operator_holding_all_action_points_may_grant_the_legacy_alias() -> None:
    svc = CoreIdentityService()
    svc._roles["full"] = _role("full", ["project.view", *PROJECT_WRITE_TARGETS])
    svc._roles["partial"] = _role(
        "partial", ["project.view", *(PROJECT_WRITE_TARGETS - {"project.delete"})]
    )
    svc.set_role("full")
    svc._require_grantable_permissions(["project.write"], message="不能授予")  # 不抛错
    svc.set_role("partial")
    with pytest.raises(ServiceError) as denied:
        svc._require_grantable_permissions(["project.write"], message="不能授予")
    assert denied.value.code == "insufficient_privilege"
    # 报缺时报请求里写的点名，判定按换算结果。
    assert denied.value.data["missingPermissions"] == ["project.write"]
    svc.set_role("admin")


def test_api_key_scopes_expand_legacy_names_without_widening() -> None:
    svc = CoreIdentityService()
    svc.set_role("admin")
    token = _bind_api_key({"project.write"})
    try:
        # 范围是收窄层：精确换算成旧范围名原有的能力，不补蕴含的 view（project.view 不在其中）。
        assert svc.permissions_set() == PROJECT_WRITE_TARGETS
        assert svc.allowed("project.write") is True
        assert svc.allowed("project.create") is True
        assert svc.allowed("project.view") is False
        assert svc.allowed("project.secret.manage") is False
    finally:
        reset_request_context(token)

    token = _bind_api_key({"project.view"})
    try:
        assert svc.permissions_set() == {"project.view"}
        assert svc.allowed("project.view") is True
        assert svc.allowed("project.create") is False
    finally:
        reset_request_context(token)
    svc.set_role("admin")


# ---- uiCapabilities：过渡期双发 ----


def test_capabilities_publish_action_points_and_fully_held_legacy_aliases() -> None:
    svc = CoreIdentityService()
    svc._roles["legacy"] = _role("legacy", ["project.view", "plugin.manage"])
    svc.set_role("legacy")
    caps = set(svc.ui_capabilities())
    assert {
        "plugin.manage",
        "project.view",
        "ai.model.create",
        "sop.view",
        "system.config.edit",
    } <= caps
    # plugin.manage 的传递超集：细分管理位照旧发布，老前端的写入口不丢。
    # （ai.approval.manage 已随审批偏好退役：deprecated 别名不再双发。）
    assert {"ai.model.manage", "ai.mcp.manage", "ai.skill.manage"} <= caps
    assert "ai.approval.manage" not in caps
    assert {"project.write", "user.manage", "license.edit"} & caps == set()

    svc._roles["fine"] = _role("fine", ["project.view", "project.create"])
    svc.set_role("fine")
    fine_caps = set(svc.ui_capabilities())
    assert {"project.view", "project.create", "ai.chat", "export"} <= fine_caps
    assert not {"project.write", "project.delete", "project.repo.manage"} & fine_caps

    svc._roles["runner"] = _role("runner", ["project.view", "node.exec"])
    svc.set_role("runner")
    runner_caps = set(svc.ui_capabilities())
    assert "node.exec" in runner_caps
    assert not {"node.view", "node.manage"} & runner_caps

    svc._roles["auditor"] = _role("auditor", ["audit.view"])
    svc.set_role("auditor")
    assert "dashboard.audit" in set(svc.ui_capabilities())

    svc.set_role("admin")
    admin_caps = set(svc.ui_capabilities())
    assert (
        FROZEN_ACTION_POINTS | FROZEN_LEGACY_ALIASES | {"export", "ai.chat", "dashboard.audit"}
        <= admin_caps
    )
    assert "case.write" not in admin_caps


@pytest.mark.asyncio
async def test_migrated_route_admits_single_button_role_and_keeps_legacy_role(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """正反例：路由与服务层都迁到操作级点后（波1 S1 + 波2），只拿 project.create 的新角色建得了项目、
    换算后的旧角色能力不变；没有该点的角色被拒，单按钮角色也不借别名拿到模块里的其它按钮（归档）。

    逐路由的正反例见 tests/test_permission_route_actions.py。"""
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=True)
    # composition 由内核 host 计算：异步用例没有 lifespan，先显式启动运行时。
    await app.state.runtime.start()
    async with (
        _new_client(app) as admin,
        _new_client(app) as legacy,
        _new_client(app) as fine,
        _new_client(app) as viewer,
    ):
        await _login(admin, ADMIN_EMAIL)
        await _provision(
            admin, "act_legacy", ["project.view", "project.write"], "act-legacy@example.com"
        )
        await _provision(
            admin, "act_fine", ["project.view", "project.create"], "act-fine@example.com"
        )
        await _provision(admin, "act_viewer", ["project.view"], "act-viewer@example.com")
        await _login(legacy, "act-legacy@example.com", PWD)
        await _login(fine, "act-fine@example.com", PWD)
        await _login(viewer, "act-viewer@example.com", PWD)

        # POST /api/v1/projects 已迁到 project.create：换算后的旧角色不丢能力……
        kept = await legacy.post(
            "/api/v1/projects", json={"name": "旧写角色的项目", "key": "act-legacy-proj"}
        )
        assert kept.status_code == 200, kept.text
        # ……只拿「新建」按钮的新角色过得了路由与服务层两道闸门（create_project 也校验 project.create）。
        created = await fine.post(
            "/api/v1/projects", json={"name": "仅新建的项目", "key": "act-fine-proj"}
        )
        assert created.status_code == 200, created.text
        # ……没有该点的只读角色在路由上被拒。
        denied = await viewer.post(
            "/api/v1/projects", json={"name": "只读角色的项目", "key": "act-viewer-proj"}
        )
        assert denied.status_code == 403, denied.text
        assert denied.json()["message"] == "permission denied: project.create", denied.text
        # 别名不放大：只拿 project.create 的角色不借 project.write 通过「归档」按钮（路由闸门）。
        archived = await fine.post("/api/v1/projects/act-fine-proj/archive")
        assert (archived.status_code, archived.json()["code"]) == (403, "permission_denied"), archived.text
        assert archived.json()["message"] == "permission denied: project.archive", archived.text

        # composition 的 uiCapabilities 同步双发：旧角色拿到别名位，新角色只拿操作级点。
        legacy_caps = set((await legacy.get("/api/ui/composition")).json()["uiCapabilities"])
        assert {"project.write", "project.create", "project.repo.manage"} <= legacy_caps
        fine_caps = set((await fine.get("/api/ui/composition")).json()["uiCapabilities"])
        assert "project.create" in fine_caps
        assert not {"project.write", "project.repo.manage"} & fine_caps
    await app.state.runtime.stop()
