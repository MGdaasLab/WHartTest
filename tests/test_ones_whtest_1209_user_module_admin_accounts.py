"""WHTEST-1209 / WHTEST-1232 / WHTEST-1243：用户管理权限的边界（统一口径）。

WHTEST-1209 的原始诉求是「有用户管理的所有权限却无法编辑用户」；WHTEST-1232 随后以「收紧」把高权限
（管理员 / '*'）目标的维护动作收成仅平台管理员，本文件原先锁定的是该收紧口径。

产品裁决（WHTEST-1243，用户原话）：「只要权限树里面勾选了这个权限，他就有这个权限，统一口径」——
权限判定只看操作者持有的操作级权限点，持有即可对任意目标账号执行，不再按目标账号是不是管理员 /
高权限角色追加「仅平台管理员」闸门。据此：

- 高权限（管理员 / '*'）目标的维护动作——编辑资料 / 停用启用 / 重置密码 / 改绑或邀请授予管理员角色 /
  头像 / 删除 / 换组织——持有对应的 user.* 点即放行；
- 与权限无关的安全不变量不变：不能停用 / 删除自己、最后一名可用的启用管理员保护、不能给自己改绑到
  超出自身权限范围的角色（防自我提权）；
- 普通成员的维护链路照常（WHTEST-1209 的回归锚点见 test_user_module_holder_still_edits_plain_members）。
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_server import create_app

PWD = "UserFull#2026"
ADMIN_PWD = "123456"
ADMIN_EMAIL = "admin@admin.com"

# 一张 1x1 PNG（合法头像字节，走真实 multipart 上传）。
PNG_1PX = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d4944415478da63fccf00ae05036048b9fd660000f94a37f40c9f6f000000000049454e44ae426082"
)

USER_MODULE_POINTS = [
    "user.view",
    "user.create",
    "user.edit",
    "user.export",
    "user.delete",
]


def _new_client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _login(client: AsyncClient, email: str, password: str) -> None:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


async def _invite(client: AsyncClient, email: str, role: str, password: str = PWD) -> dict[str, Any]:
    resp = await client.post(
        "/api/v1/users/invite",
        json={
            "email": email,
            "displayName": email.split("@")[0],
            "role": role,
            "initialPassword": password,
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _mkrole(admin: AsyncClient, code: str, perms: list[str]) -> str:
    resp = await admin.post(
        "/api/v1/roles",
        json={"name": code, "code": code, "permissions": perms, "assignable": True},
    )
    assert resp.status_code == 200, resp.text
    return str(resp.json()["id"])


async def _invite_user_manager(admin: AsyncClient, code: str) -> None:
    """管理员建「用户管理全权限」角色并邀请成员（调用方须持有 admin 会话）。"""
    ops_role = await _mkrole(admin, code, USER_MODULE_POINTS)
    await _invite(admin, f"{code}@example.com", ops_role)


@pytest.fixture
async def rig(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Any:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=True)
    await app.state.runtime.start()
    yield app
    await app.state.runtime.stop()


@pytest.mark.asyncio
async def test_user_module_holder_can_maintain_admin_accounts(rig: Any) -> None:
    """统一口径主链路（WHTEST-1243）：全权限成员对管理员账号的维护动作逐一放行。

    原用例名 test_user_module_holder_cannot_maintain_admin_accounts，锁定的是 WHTEST-1232 的收紧口径
    （改名 / 重置 / 授予管理员角色 / 停用 / 头像 / 删除一律 403）。按产品裁决改写为放行：这些动作
    各自只认 user.edit / user.create / user.delete，与目标账号是不是管理员无关。
    """
    app = rig
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        admin_id = (await admin.get("/api/v1/auth/me")).json()["userId"]
        root_name = next(
            o["name"]
            for o in (await admin.get("/api/v1/organizations")).json()["items"]
            if o.get("isRoot")
        )
        plain_role = await _mkrole(admin, "u1209_plain", ["project.view"])
        victim = await _invite(admin, "u1209-victim@example.com", plain_role)
        second_admin = await _invite(admin, "u1209-admin2@example.com", "admin")
        await _invite_user_manager(admin, "u1209_mgr")

    ops = _new_client(app)
    async with ops:
        await _login(ops, "u1209_mgr@example.com", PWD)
        ops_user_id = (await ops.get("/api/v1/auth/me")).json()["userId"]

        # 1) 编辑管理员账号资料 → 只认 user.edit。
        renamed = await ops.put(f"/api/v1/users/{admin_id}", json={"displayName": "Renamed Admin"})
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["displayName"] == "Renamed Admin"

        # 2) 重置管理员账号密码 → 放行：临时密码可登录、初始密码立即失效（提权通道只认 user.edit）。
        reset = await ops.post(f"/api/v1/users/{second_admin['id']}/reset-password", json={})
        assert reset.status_code == 200, reset.text
        temp_password = reset.json()["temporaryPassword"]
        assert temp_password
        async with _new_client(app) as second:
            stale = await second.post(
                "/api/v1/auth/login",
                json={"email": "u1209-admin2@example.com", "password": PWD},
            )
            assert stale.status_code == 401, stale.text
            await _login(second, "u1209-admin2@example.com", temp_password)

        # 3) 邀请新成员直接授予管理员角色 → 只认 user.create。
        invite_admin = await ops.post(
            "/api/v1/users/invite",
            json={
                "email": "u1209-admin3@example.com",
                "displayName": "Third Admin",
                "role": "admin",
                "initialPassword": PWD,
            },
        )
        assert invite_admin.status_code == 200, invite_admin.text
        assert invite_admin.json()["role"] == "admin"

        # 4) 给普通成员改绑管理员角色 → 只认 user.edit。
        elevate = await ops.put(f"/api/v1/users/{victim['id']}", json={"role": "admin"})
        assert elevate.status_code == 200, elevate.text
        assert elevate.json()["role"] == "admin"

        # 5) 停用管理员账号（启用同闸门，不再赘测）。
        disabled = await ops.put(f"/api/v1/users/{second_admin['id']}", json={"status": "disabled"})
        assert disabled.status_code == 200, disabled.text
        assert disabled.json()["status"] == "disabled"

        # 6) 管理员账号头像：上传与删除都只认 user.edit。
        uploaded = await ops.post(
            f"/api/v1/users/{admin_id}/avatar",
            files={"file": ("a.png", PNG_1PX, "image/png")},
        )
        assert uploaded.status_code == 200, uploaded.text
        removed = await ops.delete(f"/api/v1/users/{admin_id}/avatar")
        assert removed.status_code == 200, removed.text

        # 7) 删除管理员账号 → 只认 user.delete。
        deleted = await ops.delete(f"/api/v1/users/{second_admin['id']}")
        assert deleted.status_code == 200, deleted.text

        # 8) 给管理员账号换组织（目标是启用组织）。
        moved = await ops.put(f"/api/v1/users/{admin_id}", json={"orgName": root_name})
        assert moved.status_code == 200, moved.text
        assert moved.json()["orgName"] == root_name

        # 9) 边界：给自己改绑到管理员 → 仍拦（防自我提权，是与目标角色无关的安全不变量）。
        self_promote = await ops.put(f"/api/v1/users/{ops_user_id}", json={"role": "admin"})
        assert (self_promote.status_code, self_promote.json()["code"]) == (
            403,
            "insufficient_privilege",
        ), self_promote.text
        # 不能停用 / 删除自己（与目标角色无关的既有护栏）。
        self_disable = await ops.put(f"/api/v1/users/{ops_user_id}", json={"status": "disabled"})
        assert (self_disable.status_code, self_disable.json()["code"]) == (400, "cannot_disable_self")
        self_delete = await ops.delete(f"/api/v1/users/{ops_user_id}")
        assert (self_delete.status_code, self_delete.json()["code"]) == (400, "cannot_delete_self")

        # 10) 重置内置平台管理员 u-admin 本人的密码 → 放行：这正是 WHTEST-1232 当初收紧的场景，
        # 产品裁决撤回收紧后它只认 user.edit。重置吊销其全部会话，旧密码失效，临时密码可登录。
        async with _new_client(app) as admin_session:
            await _login(admin_session, ADMIN_EMAIL, ADMIN_PWD)
            reset_admin = await ops.post(f"/api/v1/users/{admin_id}/reset-password", json={})
            assert reset_admin.status_code == 200, reset_admin.text
            admin_temp = reset_admin.json()["temporaryPassword"]
            assert admin_temp
            evicted = await admin_session.get("/api/v1/auth/me")
            assert evicted.status_code == 401, evicted.text
        async with _new_client(app) as relogin:
            old_password = await relogin.post(
                "/api/v1/auth/login",
                json={"email": ADMIN_EMAIL, "password": ADMIN_PWD},
            )
            assert old_password.status_code == 401, old_password.text
            await _login(relogin, ADMIN_EMAIL, admin_temp)


@pytest.mark.asyncio
async def test_user_module_holder_still_edits_plain_members(rig: Any) -> None:
    """回归锚点（WHTEST-1209）：普通成员的维护链路照常，不受口径调整影响。

    目标角色的权限范围与操作者无关（WHTEST-1243 统一口径）：目标角色是操作者权限集的子集还是
    超集，持有 user.edit 都放行；权限范围超出操作者的目标见
    tests/test_rbac_privilege_guard.py 与 tests/test_ones_whtest_1243_user_permission_unified.py。
    """
    app = rig
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        subset_role = await _mkrole(admin, "u1209_regress_plain", ["user.view"])
        member = await _invite(admin, "u1209-plain@example.com", subset_role)
        await _invite_user_manager(admin, "u1209_regress_mgr")

    ops = _new_client(app)
    async with ops:
        await _login(ops, "u1209_regress_mgr@example.com", PWD)
        edited = await ops.put(f"/api/v1/users/{member['id']}", json={"displayName": "Edited"})
        assert edited.status_code == 200, edited.text
        reset = await ops.post(f"/api/v1/users/{member['id']}/reset-password", json={})
        assert reset.status_code == 200, reset.text
