"""WHTEST-728：角色权限颗粒度细化——只读权限点（*.view）的正反例回归。

场景：普通用户仅查看详情，无成员与配置权限。
- 只读点放行对应模块的读接口；写接口（含导出 / 测试发送 / 重发）仍只认管理点；
- 管理点是只读点的超集：既有管理角色的读接口不丢（兼容）；
- 未授予任何相关点的角色读接口依旧 403（不扩大可见面）；
- 权限矩阵与 uiCapabilities 同步发布新点，前端可按能力位显隐写入口。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_contracts import RoleRecord
from wharttest_server import create_app
from wharttest_services.identity import CoreIdentityService

from tests.permission_counts import registry_permission_total

PWD = "ViewOnly#2026"
ADMIN_EMAIL = "admin@admin.com"
ADMIN_PWD = "123456"

IDENTITY_VIEW_POINTS = ["user.view", "org.view", "role.view"]
SERVICE_VIEW_POINTS = ["node.view", "notification.view", "sso.view", "system.config.view"]
ALL_VIEW_POINTS = [*IDENTITY_VIEW_POINTS, *SERVICE_VIEW_POINTS]

IDENTITY_READ_PATHS = (
    "/api/v1/users",
    "/api/v1/organizations",
    "/api/v1/roles",
    "/api/v1/permissions",
    "/api/v1/permissions/matrix",
    "/api/v1/role-bindings",
)
NOTIFICATION_READ_PATHS = (
    "/api/v1/notifications/meta",
    "/api/v1/notifications/recipients",
    "/api/v1/notifications/channels",
    "/api/v1/notifications/rules",
    "/api/v1/notifications/deliveries",
)


def _new_client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _login(client: AsyncClient, email: str, password: str = ADMIN_PWD) -> None:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


async def _provision(
    admin: AsyncClient,
    role_code: str,
    permissions: list[str],
    email: str,
) -> None:
    created = await admin.post(
        "/api/v1/roles",
        json={"name": role_code, "code": role_code, "permissions": permissions, "assignable": True},
    )
    assert created.status_code == 200, created.text
    invited = await admin.post(
        "/api/v1/users/invite",
        json={
            "email": email,
            "displayName": email.split("@")[0],
            "role": role_code,
            "initialPassword": PWD,
        },
    )
    assert invited.status_code == 200, invited.text


async def _assert_denied(client: AsyncClient, calls: tuple[tuple[str, str, Any], ...]) -> None:
    for method, path, payload in calls:
        resp = await client.request(method, path, json=payload)
        assert resp.status_code == 403, f"{method} {path}: {resp.status_code} {resp.text}"
        assert resp.json()["code"] == "permission_denied", f"{method} {path}"


@pytest.mark.asyncio
async def test_identity_view_role_reads_directory_but_cannot_manage() -> None:
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as viewer:
        await _login(admin, ADMIN_EMAIL)
        await _provision(
            admin, "view_identity", ["project.view", *IDENTITY_VIEW_POINTS], "view-identity@example.com"
        )
        await _login(viewer, "view-identity@example.com", PWD)

        # 只读点放行治理三页的全部读接口（三页互相引用列表做筛选，口径与管理点一致）。
        for path in IDENTITY_READ_PATHS:
            resp = await viewer.get(path)
            assert resp.status_code == 200, f"{path}: {resp.status_code} {resp.text}"

        # 成员 / 组织 / 角色的写操作与导出仍只认管理点。
        await _assert_denied(
            viewer,
            (
                ("POST", "/api/v1/users/invite", {"email": "x@example.com", "displayName": "x", "role": "view_identity", "initialPassword": PWD}),
                ("PUT", "/api/v1/users/u-admin", {"displayName": "hacked"}),
                ("POST", "/api/v1/users/u-admin/reset-password", {}),
                ("DELETE", "/api/v1/users/u-admin", None),
                ("GET", "/api/v1/users/export", None),
                ("POST", "/api/v1/organizations", {"name": "view-org"}),
                ("PUT", "/api/v1/organizations/DEFAULT", {"name": "hacked"}),
                ("DELETE", "/api/v1/organizations/DEFAULT", None),
                ("GET", "/api/v1/organizations/export", None),
                ("POST", "/api/v1/roles", {"name": "view-role", "code": "view_role", "permissions": ["project.view"]}),
                ("PUT", "/api/v1/roles/view_identity", {"permissions": ["project.view", "user.manage"]}),
                ("DELETE", "/api/v1/roles/view_identity", None),
            ),
        )


@pytest.mark.asyncio
async def test_service_view_role_reads_but_cannot_manage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as viewer:
        await _login(admin, ADMIN_EMAIL)
        await _provision(
            admin, "view_services", ["project.view", *SERVICE_VIEW_POINTS], "view-services@example.com"
        )
        await _login(viewer, "view-services@example.com", PWD)

        # 节点 / 通知 / SSO / 环境依赖的读接口放行。
        assert (await viewer.get("/api/v1/nodes")).status_code == 200
        for path in NOTIFICATION_READ_PATHS:
            resp = await viewer.get(path)
            assert resp.status_code == 200, f"{path}: {resp.status_code} {resp.text}"
        assert (await viewer.get("/api/v1/sso/providers")).status_code == 200
        overview = await viewer.get("/api/v1/system/runtime-env")
        assert overview.status_code == 200, overview.text
        assert overview.json()["canManage"] is False
        assert (await viewer.get("/api/v1/system/runtime-env/jobs")).status_code == 200
        # 权限门已过、资源不存在：SSO 插件未启用 / 任务不存在都不是 403。
        sso_detail = await viewer.get("/api/v1/sso/providers/not-exist")
        assert sso_detail.status_code == 404, sso_detail.text
        assert sso_detail.json()["code"] == "plugin_not_active"
        job_detail = await viewer.get("/api/v1/system/runtime-env/jobs/not-exist")
        assert job_detail.status_code == 404, job_detail.text

        # 写操作（含测试发送 / 导出 / 重发）仍只认管理点。
        await _assert_denied(
            viewer,
            (
                ("POST", "/api/v1/nodes/tokens", {}),
                ("DELETE", "/api/v1/nodes/n-x", None),
                ("POST", "/api/v1/notifications/channels", {"kind": "email", "name": "x", "config": {}}),
                ("POST", "/api/v1/notifications/channels/test", {"channelId": "inapp"}),
                ("PUT", "/api/v1/notifications/channels/inapp", {"name": "x"}),
                ("POST", "/api/v1/notifications/channels/inapp/toggle", {"enabled": False}),
                ("DELETE", "/api/v1/notifications/channels/ch-x", None),
                ("POST", "/api/v1/notifications/rules", {"name": "x"}),
                ("PUT", "/api/v1/notifications/rules/rl-x", {"name": "x"}),
                ("POST", "/api/v1/notifications/rules/rl-x/toggle", {"enabled": False}),
                ("DELETE", "/api/v1/notifications/rules/rl-x", None),
                ("GET", "/api/v1/notifications/deliveries/export", None),
                ("POST", "/api/v1/notifications/deliveries/ntf-x/retry", None),
                ("POST", "/api/v1/sso/providers", {"name": "x", "issuerUrl": "https://sso.example.com"}),
                ("PUT", "/api/v1/sso/providers/p-x", {"name": "x"}),
                ("DELETE", "/api/v1/sso/providers/p-x", None),
                ("POST", "/api/v1/system/runtime-env/init", None),
                ("PUT", "/api/v1/system/runtime-env/config", {"indexUrl": "https://pypi.org/simple"}),
                ("POST", "/api/v1/system/runtime-env/packages", {"packages": ["openpyxl"]}),
                ("DELETE", "/api/v1/system/runtime-env/packages/openpyxl", None),
            ),
        )


@pytest.mark.asyncio
async def test_manage_points_remain_superset_for_reads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """兼容回归：只持管理点的老角色读接口不丢，写接口照常。"""
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=True)
    async with (
        _new_client(app) as admin,
        _new_client(app) as gov,
        _new_client(app) as notif,
        _new_client(app) as node,
        _new_client(app) as sys_role,
    ):
        await _login(admin, ADMIN_EMAIL)
        await _provision(
            admin,
            "view_gov_manage",
            ["project.view", "user.manage", "org.manage", "role.manage"],
            "view-gov-manage@example.com",
        )
        await _provision(
            admin, "view_notif_manage", ["project.view", "notification.manage"], "view-notif@example.com"
        )
        await _provision(admin, "view_node_manage", ["project.view", "node.manage"], "view-node@example.com")
        await _provision(
            admin, "view_sys_manage", ["project.view", "system.config.manage"], "view-sys@example.com"
        )
        await _login(gov, "view-gov-manage@example.com", PWD)
        await _login(notif, "view-notif@example.com", PWD)
        await _login(node, "view-node@example.com", PWD)
        await _login(sys_role, "view-sys@example.com", PWD)

        for path in IDENTITY_READ_PATHS:
            assert (await gov.get(path)).status_code == 200, path
        assert (
            await gov.post(
                "/api/v1/users/invite",
                json={
                    "email": "view-gov-invited@example.com",
                    "displayName": "invited",
                    "role": "view_gov_manage",
                    "initialPassword": PWD,
                },
            )
        ).status_code == 200

        for path in NOTIFICATION_READ_PATHS:
            assert (await notif.get(path)).status_code == 200, path
        assert (await notif.get("/api/v1/notifications/deliveries/export")).status_code == 200

        assert (await node.get("/api/v1/nodes")).status_code == 200
        assert (await node.post("/api/v1/nodes/tokens", json={})).status_code == 200

        assert (await sys_role.get("/api/v1/sso/providers")).status_code == 403  # sso.manage 未授予
        overview = await sys_role.get("/api/v1/system/runtime-env")
        assert overview.status_code == 200
        assert overview.json()["canManage"] is True


@pytest.mark.asyncio
async def test_plain_project_view_role_still_denied_reads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """未授予任何治理 / 服务点的角色：读接口依旧 403，可见面没有扩大。"""
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as plain:
        await _login(admin, ADMIN_EMAIL)
        await _provision(admin, "view_plain", ["project.view"], "view-plain@example.com")
        await _login(plain, "view-plain@example.com", PWD)

        denied_paths = (
            *IDENTITY_READ_PATHS,
            "/api/v1/nodes",
            *NOTIFICATION_READ_PATHS,
            "/api/v1/notifications/deliveries/export",
            "/api/v1/sso/providers",
            "/api/v1/system/runtime-env",
            "/api/v1/system/runtime-env/jobs",
        )
        for path in denied_paths:
            resp = await plain.get(path)
            assert resp.status_code == 403, f"{path}: {resp.status_code} {resp.text}"
            assert resp.json()["code"] == "permission_denied", path


@pytest.mark.asyncio
async def test_view_points_grantable_listed_in_matrix_and_published_as_capabilities() -> None:
    app = create_app(require_auth=True)
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL)
        payload = (await admin.get("/api/v1/permissions")).json()
        rows = payload["permissions"]
        assert payload["totalPermissions"] == len(rows) == registry_permission_total()
        by_point = {row["point"]: row for row in rows}
        expected_menu = {
            "user.view": "user-management",
            "org.view": "user-management",
            "role.view": "user-management",
            "node.view": "nodes",
            "notification.view": "notifications",
            "sso.view": "system-management",
            "system.config.view": "system-management",
        }
        for point, menu in expected_menu.items():
            # 默认矩阵只返回未废弃的点：新点在册即生效。
            assert by_point[point]["menu"] == menu, point

        # 组内顺序沿用注册表顺序：每个资源先操作级点（view 在前）、后过渡别名。
        user_points = [row["point"] for row in rows if row["menu"] == "user-management"]
        assert user_points == [
            "user.view",
            "user.create",
            "user.edit",
            "user.export",
            "user.delete",
            "user.manage",
            "org.view",
            "org.create",
            "org.edit",
            "org.export",
            "org.delete",
            "org.manage",
            "role.view",
            "role.create",
            "role.edit",
            "role.delete",
            "role.manage",
            # apikey.view / create / delete（与别名 manage）已于 2026-12-23 退役，矩阵不再下发。
        ]
        node_points = [row["point"] for row in rows if row["menu"] == "nodes"]
        assert node_points == [
            "node.view",
            "node.create",
            "node.edit",
            "node.delete",
            "node.exec",
            "node.package.manage",
            "node.manage",
        ]
        notif_points = [row["point"] for row in rows if row["menu"] == "notifications"]
        assert notif_points == ["notification.view", "notification.edit", "notification.manage"]

        # 只读点可授予、矩阵按角色回显。
        created = await admin.post(
            "/api/v1/roles",
            json={"name": "View All", "code": "view_all", "permissions": ["project.view", *ALL_VIEW_POINTS]},
        )
        assert created.status_code == 200, created.text
        role_id = created.json()["id"]
        assert set(created.json()["permissions"]) == {"project.view", *ALL_VIEW_POINTS}
        matrix = (await admin.get("/api/v1/permissions/matrix")).json()
        grants = {row["point"]: row["grants"][role_id] for row in matrix["permissions"]}
        for point in ALL_VIEW_POINTS:
            assert grants[point] is True, point
        assert (await admin.delete(f"/api/v1/roles/{role_id}")).status_code == 200


def test_view_capabilities_published_for_frontend_gating() -> None:
    identity = CoreIdentityService()
    identity._roles["view_only"] = RoleRecord(
        id="view_only",
        code="view_only",
        name="View Only",
        role_type="自定义",
        permissions=["project.view", *ALL_VIEW_POINTS],
    )
    identity.set_role("view_only")
    caps = set(identity.ui_capabilities())
    assert set(ALL_VIEW_POINTS).issubset(caps)
    # 只读角色不发布任何管理位。
    assert not caps & {
        "user.manage",
        "org.manage",
        "role.manage",
        "node.manage",
        "notification.manage",
        "plugin.manage",
        "system.config.manage",
    }

    # 管理点是只读位的超集：老管理角色的只读展示入口不丢。
    identity._roles["manage_only"] = RoleRecord(
        id="manage_only",
        code="manage_only",
        name="Manage Only",
        role_type="自定义",
        permissions=[
            "project.view",
            "user.manage",
            "org.manage",
            "role.manage",
            "node.manage",
            "notification.manage",
            "sso.manage",
            "system.config.manage",
        ],
    )
    identity.set_role("manage_only")
    manage_caps = set(identity.ui_capabilities())
    assert set(ALL_VIEW_POINTS).issubset(manage_caps)

    identity.set_role("admin")
    assert set(ALL_VIEW_POINTS).issubset(set(identity.ui_capabilities()))


@pytest.mark.asyncio
async def test_composition_publishes_view_capabilities_to_view_role() -> None:
    app = create_app(require_auth=True)
    # composition 由内核 host 计算：异步用例没有 lifespan，先显式启动运行时。
    await app.state.runtime.start()
    async with _new_client(app) as admin, _new_client(app) as viewer:
        await _login(admin, ADMIN_EMAIL)
        await _provision(
            admin, "view_comp", ["project.view", *ALL_VIEW_POINTS], "view-comp@example.com"
        )
        await _login(viewer, "view-comp@example.com", PWD)
        caps = (await viewer.get("/api/ui/composition")).json()["uiCapabilities"]
        assert set(ALL_VIEW_POINTS).issubset(set(caps))
        assert "user.manage" not in caps
        assert "notification.manage" not in caps
    await app.state.runtime.stop()


# ---- WHTEST-730：治理只读点按模块收窄，管理点共享读口径保持不变 ----


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("view_point", "allowed", "denied"),
    [
        (
            "user.view",
            ("/api/v1/users",),
            (
                "/api/v1/organizations",
                "/api/v1/roles",
                "/api/v1/permissions",
                "/api/v1/permissions/matrix",
                "/api/v1/role-bindings",
            ),
        ),
        (
            "org.view",
            ("/api/v1/organizations",),
            (
                "/api/v1/users",
                "/api/v1/roles",
                "/api/v1/permissions",
                "/api/v1/permissions/matrix",
                "/api/v1/role-bindings",
            ),
        ),
        (
            # 缺陷复现口径：permissions=["project.view","role.view"] 不得再读成员 / 组织。
            "role.view",
            (
                "/api/v1/roles",
                "/api/v1/permissions",
                "/api/v1/permissions/matrix",
                "/api/v1/role-bindings",
            ),
            ("/api/v1/users", "/api/v1/organizations"),
        ),
    ],
)
async def test_single_view_point_reads_only_own_module(
    view_point: str,
    allowed: tuple[str, ...],
    denied: tuple[str, ...],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """WHTEST-730：单个治理只读点仅放行本模块读接口，跨模块读 403（与注册表模块内只读描述一致）。"""
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as viewer:
        await _login(admin, ADMIN_EMAIL)
        await _provision(admin, "view_single", ["project.view", view_point], "view-single@example.com")
        await _login(viewer, "view-single@example.com", PWD)

        for path in allowed:
            resp = await viewer.get(path)
            assert resp.status_code == 200, f"{path}: {resp.status_code} {resp.text}"
        for path in denied:
            resp = await viewer.get(path)
            assert resp.status_code == 403, f"{path}: {resp.status_code} {resp.text}"
            assert resp.json()["code"] == "permission_denied", path


@pytest.mark.asyncio
@pytest.mark.parametrize("manage_point", ["user.manage", "org.manage", "role.manage"])
async def test_single_manage_point_keeps_shared_governance_reads(
    manage_point: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """WHTEST-730 兼容回归：单个治理管理点仍共享读口径，既有管理角色治理读接口不丢。"""
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as gov:
        await _login(admin, ADMIN_EMAIL)
        await _provision(admin, "manage_single", ["project.view", manage_point], "manage-single@example.com")
        await _login(gov, "manage-single@example.com", PWD)

        for path in IDENTITY_READ_PATHS:
            resp = await gov.get(path)
            assert resp.status_code == 200, f"{path}: {resp.status_code} {resp.text}"


@pytest.mark.asyncio
async def test_notification_view_recipients_hide_contact_details(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """WHTEST-731：仅 notification.view 的角色成员候选只拿 id/name；邮箱与状态仅管理态保留。"""
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=True)
    async with (
        _new_client(app) as admin,
        _new_client(app) as viewer,
        _new_client(app) as manager,
    ):
        await _login(admin, ADMIN_EMAIL)
        # 缺陷单复现口径：仅 project.view + notification.view 的普通角色。
        await _provision(
            admin,
            "view_notif_only",
            ["project.view", "notification.view"],
            "view-notif-only@example.com",
        )
        await _provision(
            admin, "manage_notif", ["project.view", "notification.manage"], "manage-notif@example.com"
        )
        await _login(viewer, "view-notif-only@example.com", PWD)
        await _login(manager, "manage-notif@example.com", PWD)

        resp = await viewer.get("/api/v1/notifications/recipients", params={"kind": "users"})
        assert resp.status_code == 200, resp.text
        items = resp.json()["items"]
        assert items, "成员候选不应为空（管理员与两个测试账号都在通讯录里）"
        for item in items:
            assert set(item) == {"id", "name"}, item
            assert item["name"]
        # 邮箱不允许出现在响应任何位置（含名称回落）。
        assert "view-notif-only@example.com" not in resp.text
        assert "manage-notif@example.com" not in resp.text
        assert ADMIN_EMAIL not in resp.text

        # 关键词只按名称匹配：按邮箱片段搜索不命中任何成员（防止逐个探测邮箱）。
        by_email = await viewer.get(
            "/api/v1/notifications/recipients",
            params={"kind": "users", "keyword": "view-notif-only@"},
        )
        assert by_email.status_code == 200
        assert by_email.json()["items"] == []
        by_name = await viewer.get(
            "/api/v1/notifications/recipients",
            params={"kind": "users", "keyword": "view-notif-only"},
        )
        assert [item["name"] for item in by_name.json()["items"]] == ["view-notif-only"]

        # 角色 / 组织候选两类调用方一致（本就不含个人联系方式）。
        for kind in ("roles", "orgs"):
            view_resp = await viewer.get("/api/v1/notifications/recipients", params={"kind": kind})
            manage_resp = await manager.get("/api/v1/notifications/recipients", params={"kind": kind})
            assert view_resp.status_code == manage_resp.status_code == 200
            assert view_resp.json() == manage_resp.json()

        # 管理态兼容：邮箱与状态保留，按邮箱搜索仍可用（规则编辑器依赖）。
        manage_users = await manager.get("/api/v1/notifications/recipients", params={"kind": "users"})
        assert manage_users.status_code == 200
        manage_items = manage_users.json()["items"]
        assert all({"id", "name", "email", "status"} <= set(item) for item in manage_items)
        viewer_item = next(item for item in manage_items if item["name"] == "view-notif-only")
        assert viewer_item["email"] == "view-notif-only@example.com"
        assert viewer_item["status"] == "active"
        manage_by_email = await manager.get(
            "/api/v1/notifications/recipients",
            params={"kind": "users", "keyword": "view-notif-only@"},
        )
        assert [item["email"] for item in manage_by_email.json()["items"]] == [
            "view-notif-only@example.com"
        ]


# ---- WHTEST-735：role.view 读角色绑定不得取得成员邮箱与组织归属 ----


@pytest.mark.asyncio
@pytest.mark.parametrize("manage_point", ["user.manage", "org.manage", "role.manage"])
async def test_role_view_bindings_hide_contact_details(
    manage_point: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """WHTEST-735：仅 role.view 的角色绑定只拿姓名→角色映射；邮箱与组织归属仅管理态保留。"""
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=True)
    async with (
        _new_client(app) as admin,
        _new_client(app) as viewer,
        _new_client(app) as manager,
    ):
        await _login(admin, ADMIN_EMAIL)
        # 缺陷单复现口径：仅 project.view + role.view 的普通角色。
        await _provision(
            admin, "view_role_only", ["project.view", "role.view"], "view-role-only@example.com"
        )
        await _provision(
            admin, "manage_role", ["project.view", manage_point], "manage-role@example.com"
        )
        await _login(viewer, "view-role-only@example.com", PWD)
        await _login(manager, "manage-role@example.com", PWD)

        resp = await viewer.get("/api/v1/role-bindings")
        assert resp.status_code == 200, resp.text
        items = resp.json()["items"]
        assert items, "绑定列表不应为空（管理员与两个测试账号都有角色绑定）"
        for item in items:
            assert set(item) == {"userId", "displayName", "roleId", "roleName", "dataScope"}, item
            assert item["userId"] and item["displayName"] and item["roleId"]
        # 邮箱与组织归属不允许出现在响应任何位置（含管理员邮箱）。
        assert "view-role-only@example.com" not in resp.text
        assert "manage-role@example.com" not in resp.text
        assert ADMIN_EMAIL not in resp.text
        assert "orgId" not in resp.text
        assert "orgName" not in resp.text
        # 绑定映射本身仍可读：能查到自己绑定的角色。
        mine = next(item for item in items if item["displayName"] == "view-role-only")
        assert mine["roleId"] == "view_role_only"

        # 跨模块收窄不回退：成员 / 组织接口对仅 role.view 仍 403（WHTEST-730 口径）。
        for path in ("/api/v1/users", "/api/v1/organizations"):
            denied = await viewer.get(path)
            assert denied.status_code == 403, f"{path}: {denied.status_code} {denied.text}"
            assert denied.json()["code"] == "permission_denied", path

        # 管理态兼容：三个管理点共享读口径不变，邮箱与组织字段保留。
        manage_resp = await manager.get("/api/v1/role-bindings")
        assert manage_resp.status_code == 200, manage_resp.text
        manage_items = manage_resp.json()["items"]
        assert all(
            {"userId", "displayName", "email", "roleId", "roleName", "orgId", "orgName", "dataScope"}
            <= set(item)
            for item in manage_items
        )
        admin_item = next(item for item in manage_items if item["email"] == ADMIN_EMAIL)
        assert admin_item["roleId"] == "admin"


# ---- WHTEST-728 第二阶段：项目域按「页面按钮同一管理点」收口 ----


PROJECT_KEY = "grain-proj"


async def _project_fixture(admin: AsyncClient, emails: list[str]) -> dict[str, str]:
    """管理员建一个项目并把这些邮箱对应账号加为成员，返回 key → displayName 映射。"""
    created = await admin.post(
        "/api/v1/projects", json={"name": "颗粒度项目", "key": PROJECT_KEY}
    )
    assert created.status_code == 200, created.text
    names: dict[str, str] = {}
    for email in emails:
        assert (
            await admin.post(
                f"/api/v1/projects/{PROJECT_KEY}/members",
                json={"name": email.split("@")[0], "systemRole": "成员"},
            )
        ).status_code == 200
        names[email] = email.split("@")[0]
    return names


@pytest.mark.asyncio
async def test_project_details_only_user_has_no_members_or_config_reads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """仅 project.view 的普通用户：详情 / 概览 / 版本列表可读，成员与配置读全部 403，列表不携带成员表。"""
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as viewer:
        await _login(admin, ADMIN_EMAIL)
        await _provision(admin, "grain_viewer", ["project.view"], "grain-viewer@example.com")
        await _login(viewer, "grain-viewer@example.com", PWD)
        created = await admin.post(
            "/api/v1/projects", json={"name": "颗粒度项目", "key": PROJECT_KEY}
        )
        assert created.status_code == 200, created.text
        # 先以成员身份验证（可见性 404 不干扰口径判定）。
        joined = await admin.post(
            f"/api/v1/projects/{PROJECT_KEY}/members",
            json={"name": "grain-viewer", "systemRole": "成员"},
        )
        assert joined.status_code == 200, joined.text

        # 详情口径保持可读：项目详情、项目概览、版本列表（概览版本卡与顶栏切换器的数据源）。
        for path in (
            f"/api/v1/projects/{PROJECT_KEY}",
            f"/api/v1/projects/{PROJECT_KEY}/overview",
            f"/api/v1/projects/{PROJECT_KEY}/versions",
        ):
            resp = await viewer.get(path)
            assert resp.status_code == 200, f"{path}: {resp.status_code} {resp.text}"

        # 成员与配置读收口：403（权限判定先于项目可见性）。
        for path in (
            f"/api/v1/projects/{PROJECT_KEY}/members",
            f"/api/v1/projects/{PROJECT_KEY}/secrets",
            f"/api/v1/projects/{PROJECT_KEY}/repos",
        ):
            resp = await viewer.get(path)
            assert resp.status_code == 403, f"{path}: {resp.status_code} {resp.text}"
            assert resp.json()["code"] == "permission_denied", path

        # 项目列表不再携带成员表：membersByProject 为空对象。
        listed = (await viewer.get("/api/v1/projects")).json()
        assert listed["membersByProject"] == {}

        # 管理员视角不受影响：成员表随列表下发。
        admin_listed = (await admin.get("/api/v1/projects")).json()
        assert admin_listed["membersByProject"][PROJECT_KEY], "管理员仍应拿到成员表"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("role_code", "permissions", "reads_allowed", "reads_denied"),
    [
        # 成员管理点：成员读口径（页面按钮同一管理点），不含配置模块。
        (
            "grain_member_mgr",
            ["project.view", "project.member.manage"],
            ("members",),
            ("secrets", "repos"),
        ),
        # 仓库管理点：仓库页读 + 关联弹窗的凭据选择器（密钥列表元数据），不含成员读。
        ("grain_repo_mgr", ["project.view", "project.repo.manage"], ("repos", "secrets"), ("members",)),
        # 版本管理点：版本锚点表要列仓库，仓库读放行；凭据配置页仍只认 secret.manage。
        ("grain_ver_mgr", ["project.view", "project.version.manage"], ("repos",), ("secrets", "members")),
        # 密钥管理点（无超集）：凭据配置页读，不外溢。
        ("grain_keeper", ["project.view", "project.secret.manage"], ("secrets",), ("repos", "members")),
        # project.write 超集：仓库 / 版本管理点读随超集放行；密钥页与成员不放开。
        ("grain_writer", ["project.view", "project.write"], ("repos", "secrets"), ("members",)),
    ],
)
async def test_project_module_reads_follow_their_manage_points(
    role_code: str,
    permissions: list[str],
    reads_allowed: tuple[str, ...],
    reads_denied: tuple[str, ...],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """各配置模块的读接口按按钮同一管理点（及其已登记超集）放行，其余一律 403；成员读随 member.manage。"""
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as holder:
        await _login(admin, ADMIN_EMAIL)
        await _provision(admin, role_code, permissions, f"{role_code}@example.com")
        await _login(holder, f"{role_code}@example.com", PWD)
        created = await admin.post(
            "/api/v1/projects", json={"name": "颗粒度项目", "key": PROJECT_KEY}
        )
        assert created.status_code == 200, created.text
        joined = await admin.post(
            f"/api/v1/projects/{PROJECT_KEY}/members",
            json={"name": role_code, "systemRole": "成员"},
        )
        assert joined.status_code == 200, joined.text

        base = f"/api/v1/projects/{PROJECT_KEY}"
        for module in reads_allowed:
            resp = await holder.get(f"{base}/{module}")
            assert resp.status_code == 200, f"{module}: {resp.status_code} {resp.text}"
        for module in reads_denied:
            resp = await holder.get(f"{base}/{module}")
            assert resp.status_code == 403, f"{module}: {resp.status_code} {resp.text}"
            assert resp.json()["code"] == "permission_denied", module


@pytest.mark.asyncio
async def test_project_search_repos_follow_repo_read_scope(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """命令面板搜索同口径：仅 project.view 的成员拿版本条目、不拿仓库条目；仓库管理点持有者两样都拿。"""
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as viewer, _new_client(app) as repo_mgr:
        await _login(admin, ADMIN_EMAIL)
        await _provision(admin, "search_viewer", ["project.view"], "search-viewer@example.com")
        await _provision(
            admin, "search_repo_mgr", ["project.view", "project.repo.manage"], "search-repo@example.com"
        )
        await _login(viewer, "search-viewer@example.com", PWD)
        await _login(repo_mgr, "search-repo@example.com", PWD)
        await _project_fixture(admin, ["search-viewer@example.com", "search-repo@example.com"])

        params = {"q": "", "projectId": PROJECT_KEY}
        viewer_body = (await viewer.get("/api/v1/search", params=params)).json()
        assert viewer_body["versions"] == []
        assert viewer_body["repos"] == []

        # 建一个版本让版本条目可命中（详情口径仍在 project.view 内）。
        assert (
            await admin.post(
                f"/api/v1/projects/{PROJECT_KEY}/versions",
                json={"name": "v1.0.0", "note": "首版"},
            )
        ).status_code == 201
        viewer_body = (await viewer.get("/api/v1/search", params=params)).json()
        assert [v["name"] for v in viewer_body["versions"]] == ["v1.0.0"]
        assert viewer_body["repos"] == []

        repo_body = (await repo_mgr.get("/api/v1/search", params=params)).json()
        assert [v["name"] for v in repo_body["versions"]] == ["v1.0.0"]
        assert repo_body["repos"] == []  # 还没登记仓库：空列表是数据为空，不是权限裁剪
        assert (await repo_mgr.get(f"/api/v1/projects/{PROJECT_KEY}/repos")).status_code == 200
