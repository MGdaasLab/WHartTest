from __future__ import annotations

from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_contracts import RoleRecord
from wharttest_server import create_app
from wharttest_services.identity import CoreIdentityService

from tests.permission_counts import registry_permission_total

ADMIN_PWD = "123456"
PWD = "Delete#2026"


def _new_client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _login(client: AsyncClient, email: str, password: str) -> None:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


async def _provision(
    admin: AsyncClient,
    role_code: str,
    permissions: list[str],
    email: str,
    display_name: str | None = None,
) -> dict[str, Any]:
    created = await admin.post(
        "/api/v1/roles",
        json={"name": role_code, "code": role_code, "permissions": permissions, "assignable": True},
    )
    assert created.status_code == 200, created.text
    invited = await admin.post(
        "/api/v1/users/invite",
        json={
            "email": email,
            "displayName": display_name or email.split("@")[0],
            "role": role_code,
            "initialPassword": PWD,
        },
    )
    assert invited.status_code == 200, invited.text
    return invited.json()


@pytest.mark.asyncio
async def test_project_write_role_can_delete_project() -> None:
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as writer:
        await _login(admin, "admin@admin.com", ADMIN_PWD)
        await _provision(
            admin, "del_writer", ["project.view", "project.write"], "del-writer@example.com"
        )
        await _login(writer, "del-writer@example.com", PWD)

        created = await writer.post(
            "/api/v1/projects", json={"name": "Write Delete", "key": "write-del"}
        )
        assert created.status_code == 200, created.text

        deleted = await writer.delete("/api/v1/projects/write-del")
        assert deleted.status_code == 200, deleted.text
        assert deleted.json() == {"deleted": "write-del", "name": "Write Delete"}

        ids = {p["id"] for p in (await writer.get("/api/v1/projects")).json()["items"]}
        assert "write-del" not in ids
        assert (await writer.get("/api/v1/projects/write-del")).status_code == 404
        # WHTEST-728：成员接口按 member.manage 收口，写权限角色先撞 403（权限判定先于项目可见性）。
        members_denied = await writer.get("/api/v1/projects/write-del/members")
        assert members_denied.status_code == 403, members_denied.text
        assert members_denied.json()["code"] == "permission_denied"
        assert (await admin.get("/api/v1/projects/write-del/members")).status_code == 404
        identity = app.state.runtime.core.identity
        assert "write-del" not in identity._project_creators
        assert "write-del" not in identity._project_members
        # 再删一次同样是 404
        assert (await writer.delete("/api/v1/projects/write-del")).status_code == 404


@pytest.mark.asyncio
async def test_project_delete_only_role_can_delete_as_member() -> None:
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as deleter:
        await _login(admin, "admin@admin.com", ADMIN_PWD)
        await _provision(
            admin,
            "del_only",
            ["project.delete"],
            "del-only@example.com",
            display_name="Only Deleter",
        )
        created = await admin.post(
            "/api/v1/projects", json={"name": "Delete Only", "key": "delete-only"}
        )
        assert created.status_code == 200, created.text
        member = await admin.post(
            "/api/v1/projects/delete-only/members",
            json={"name": "Only Deleter", "systemRole": "测试工程师"},
        )
        assert member.status_code == 200, member.text

        await _login(deleter, "del-only@example.com", PWD)
        # 该角色没有 project.view，但作为项目成员可见，且 project.delete 足够删除。
        deleted = await deleter.delete("/api/v1/projects/delete-only")
        assert deleted.status_code == 200, deleted.text
        assert deleted.json()["deleted"] == "delete-only"


@pytest.mark.asyncio
async def test_readonly_role_is_denied_project_delete() -> None:
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as readonly:
        await _login(admin, "admin@admin.com", ADMIN_PWD)
        await _provision(
            admin, "del_readonly", ["project.view"], "del-readonly@example.com"
        )
        await _login(readonly, "del-readonly@example.com", PWD)

        denied = await readonly.delete("/api/v1/projects/ecommerce")
        assert denied.status_code == 403, denied.text
        assert denied.json()["code"] == "permission_denied"


@pytest.mark.asyncio
async def test_delete_missing_and_cross_tenant_project_returns_404() -> None:
    app = create_app(require_auth=True)
    async with _new_client(app) as admin:
        await _login(admin, "admin@admin.com", ADMIN_PWD)

        missing = await admin.delete("/api/v1/projects/not-exist")
        assert missing.status_code == 404
        assert missing.json()["code"] == "project_not_found"

        cross_tenant = await admin.delete("/api/v1/projects/other-tenant-proj")
        assert cross_tenant.status_code == 404
        assert cross_tenant.json()["code"] == "project_not_found"


@pytest.mark.asyncio
async def test_deleting_current_project_clears_current_id() -> None:
    app = create_app(require_auth=True)
    identity = app.state.runtime.core.identity
    async with _new_client(app) as admin:
        await _login(admin, "admin@admin.com", ADMIN_PWD)
        created = await admin.post(
            "/api/v1/projects", json={"name": "Current Delete", "key": "cur-del"}
        )
        assert created.status_code == 200, created.text
        selected = await admin.post("/api/v1/projects/cur-del/select")
        assert selected.status_code == 200, selected.text
        assert identity.current_project_id == "cur-del"

        deleted = await admin.delete("/api/v1/projects/cur-del")
        assert deleted.status_code == 200, deleted.text
        assert identity.current_project_id == ""


@pytest.mark.asyncio
async def test_project_delete_matrix_entry() -> None:
    app = create_app(require_auth=True)
    async with _new_client(app) as admin:
        await _login(admin, "admin@admin.com", ADMIN_PWD)
        payload = (await admin.get("/api/v1/permissions")).json()
        rows = payload["permissions"]
        assert payload["totalPermissions"] == len(rows) == registry_permission_total()
        entry = next(row for row in rows if row["point"] == "project.delete")
        assert entry["menu"] == "project-management"
        assert entry["domain"] == "project"
        project_points = [row["point"] for row in rows if row["menu"] == "project-management"]
        # 注册表顺序：原有的模块级点与新增的操作级点（按钮级权限，docs/PERMISSION-ACTIONS.md §2），
        # project.write 作为过渡别名留在平铺列表里。
        assert project_points == [
            "project.view",
            "project.create",
            "project.edit",
            "project.archive",
            "project.delete",
            "project.repo.manage",
            "project.secret.manage",
            "project.version.manage",
            "project.environment.manage",
            "project.write",
            "plugin.data.write",
            "project.member.view",
            "project.member.manage",
            "project.policy.view",
            "project.policy.manage",
            "project.repo.view",
            "project.secret.view",
            "project.version.view",
            "project.environment.view",
        ]

        created = await admin.post(
            "/api/v1/roles",
            json={
                "name": "Project Deleter",
                "code": "project_deleter",
                "permissions": ["project.view", "project.delete"],
            },
        )
        assert created.status_code == 200, created.text
        assert set(created.json()["permissions"]) == {"project.view", "project.delete"}

        matrix = (await admin.get("/api/v1/permissions/matrix")).json()
        row = next(item for item in matrix["permissions"] if item["point"] == "project.delete")
        assert row["grants"]["project_deleter"] is True


def test_project_delete_capability_published_for_frontend_gating() -> None:
    identity = CoreIdentityService()
    identity._roles["pd_only"] = RoleRecord(
        id="pd_only",
        code="pd_only",
        name="Project Delete Only",
        role_type="自定义",
        permissions=["project.delete"],
    )
    identity.set_role("pd_only")
    assert "project.delete" in set(identity.ui_capabilities())

    # project.write 作为兼容超集，同样发布 project.delete 能力位。
    identity._roles["pw_only"] = RoleRecord(
        id="pw_only",
        code="pw_only",
        name="Project Write Only",
        role_type="自定义",
        permissions=["project.write"],
    )
    identity.set_role("pw_only")
    caps = set(identity.ui_capabilities())
    assert {"project.write", "project.delete"}.issubset(caps)

    identity.set_role("admin")
    assert "project.delete" in set(identity.ui_capabilities())
