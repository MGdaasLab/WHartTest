#!/usr/bin/env python3
"""WHTEST-1243 / WHTEST-1233 / WHTEST-1244：用户管理权限统一口径的回归。

产品裁决（WHTEST-1243，用户原话）：「只要权限树里面勾选了这个权限，他就有这个权限，统一口径」——
权限判定只看操作者持有的操作级权限点，持有即可对任意目标账号执行，不按目标账号是不是管理员 /
高权限角色追加隐藏闸门。WHTEST-1232 加回的「仅平台管理员」目标型闸门据此撤回。

覆盖面（正反例都测）：
- 持有点 → 放行 / 不持有 → 403 permission_denied / 未认证 → 401；目标为管理员（内置 admin、含 '*' 的
  自定义角色）与非管理员（普通角色、权限范围超出操作者的角色）各一遍；
- 服务层收口：绕过路由直接调服务，判定与路由一致（`identity.USER_ACTION_PERMISSIONS` 是唯一事实源）；
- 三条会带来提权效果的通道各对应哪个权限点；
- 与权限无关的安全不变量：不能停用 / 删除自己、最后一名可用的启用管理员保护、不能给自己改绑到
  超出自身权限的角色、含 '*' 的角色定义仍走 role.* 自身的闸门；
- WHTEST-1233：最后一名可用的启用管理员不能被移入已停用组织（含上级链已停用），组织也不能改挂到
  已停用组织之下；
- WHTEST-1244：docs/PERMISSION-ACTIONS.md 的动作对照表与实现、路由、注册表一致。
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_contracts import (
    RoleCreateRequest,
    ServiceError,
    UserInviteRequest,
    UserUpdateRequest,
    load_permission_registry,
)
from wharttest_server import create_app
from wharttest_services import compute_totp
from wharttest_services.identity import (
    USER_ACTION_PERMISSIONS,
    RequestIdentityContext,
    bind_request_context,
    reset_request_context,
)

PWD = "Unified#2026"
ADMIN_PWD = "123456"
ADMIN_EMAIL = "admin@admin.com"
USER_POINTS = ["user.view", "user.create", "user.edit", "user.export", "user.delete"]
DOC_PATH = Path(__file__).resolve().parents[1] / "docs" / "操作级权限清单.md"

# 一张 1x1 PNG（合法头像字节，走真实 multipart 上传）。
PNG_1PX = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d4944415478da63fccf00ae05036048b9fd660000f94a37f40c9f6f000000000049454e44ae426082"
)

Action = Callable[[AsyncClient, dict[str, Any]], Awaitable[httpx.Response]]

# HTTP 动作 → 服务层动作键（USER_ACTION_PERMISSIONS 的键）：服务层的每个键都至少有一个 HTTP 动作覆盖。
HTTP_ACTION_KEYS: dict[str, str] = {
    "rename": "update",
    "disable": "update",
    "enable": "update",
    "move_org": "update",
    "rebind_role": "update",
    "reset_password": "reset_password",
    "avatar_upload": "avatar",
    "avatar_delete": "avatar",
    "unlock": "unlock",
    "mfa_setup_other": "mfa",
    "mfa_disable_other": "mfa",
    "invite": "invite",
    "export": "export",
    "delete": "delete",
}

_TARGET_ROLES = ("admin", "star", "elevated", "plain")


def _new_client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _login(client: AsyncClient, email: str, password: str = PWD) -> None:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


async def _root_org_name(client: AsyncClient) -> str:
    return next(
        o["name"]
        for o in (await client.get("/api/v1/organizations")).json()["items"]
        if o.get("isRoot")
    )


async def _mkrole(admin: AsyncClient, code: str, perms: list[str]) -> str:
    resp = await admin.post(
        "/api/v1/roles",
        json={"name": code, "code": code, "permissions": perms, "assignable": True},
    )
    assert resp.status_code == 200, resp.text
    return str(resp.json()["id"])


async def _invite(admin: AsyncClient, email: str, role: str) -> dict[str, Any]:
    resp = await admin.post(
        "/api/v1/users/invite",
        json={
            "email": email,
            "displayName": email.split("@")[0],
            "role": role,
            "initialPassword": PWD,
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _target(admin: AsyncClient, kind: str, roles: dict[str, str]) -> dict[str, Any]:
    """四类目标账号：内置管理员 / 含 '*' 的自定义角色 / 权限范围超出操作者 / 普通成员。"""
    role_id = "admin" if kind == "admin" else roles[kind]
    return await _invite(admin, f"u1243-target-{kind}-{uuid4().hex[:6]}@example.com", role_id)


async def _mkorg(admin: AsyncClient, name: str, *, parent: str | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {"name": name}
    if parent:
        body["parentId"] = parent
    resp = await admin.post("/api/v1/organizations", json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _sole_admin(app: Any, admin: AsyncClient) -> str:
    """删掉 u-admin 以外的全部管理员，使它成为唯一可用的启用管理员；返回 u-admin 的 id。"""
    identity = app.state.runtime.core.identity
    admin_id = (await admin.get("/api/v1/auth/me")).json()["userId"]
    for uid in identity._usable_admin_ids():
        if uid != admin_id:
            assert (await admin.delete(f"/api/v1/users/{uid}")).status_code == 200
    assert identity._usable_admin_ids() == [admin_id]
    return admin_id


def _http_actions(
    *, org_name: str, plain_role: str, next_role: Callable[[dict[str, Any]], str]
) -> dict[str, Action]:
    """每个动作一个真实 HTTP 调用（目标账号由调用方传入）。"""

    async def rename(c: AsyncClient, t: dict[str, Any]) -> httpx.Response:
        return await c.put(f"/api/v1/users/{t['id']}", json={"displayName": "Renamed"})

    async def disable(c: AsyncClient, t: dict[str, Any]) -> httpx.Response:
        return await c.put(f"/api/v1/users/{t['id']}", json={"status": "disabled"})

    async def enable(c: AsyncClient, t: dict[str, Any]) -> httpx.Response:
        return await c.put(f"/api/v1/users/{t['id']}", json={"status": "active"})

    async def move_org(c: AsyncClient, t: dict[str, Any]) -> httpx.Response:
        return await c.put(f"/api/v1/users/{t['id']}", json={"orgName": org_name})

    async def rebind_role(c: AsyncClient, t: dict[str, Any]) -> httpx.Response:
        return await c.put(f"/api/v1/users/{t['id']}", json={"role": next_role(t)})

    async def reset_password(c: AsyncClient, t: dict[str, Any]) -> httpx.Response:
        return await c.post(f"/api/v1/users/{t['id']}/reset-password", json={})

    async def avatar_upload(c: AsyncClient, t: dict[str, Any]) -> httpx.Response:
        return await c.post(
            f"/api/v1/users/{t['id']}/avatar",
            files={"file": ("a.png", PNG_1PX, "image/png")},
        )

    async def avatar_delete(c: AsyncClient, t: dict[str, Any]) -> httpx.Response:
        return await c.delete(f"/api/v1/users/{t['id']}/avatar")

    async def unlock(c: AsyncClient, t: dict[str, Any]) -> httpx.Response:
        return await c.post("/api/v1/auth/unlock", json={"email": t["email"]})

    async def mfa_setup_other(c: AsyncClient, t: dict[str, Any]) -> httpx.Response:
        return await c.post("/api/v1/auth/mfa/setup", params={"user_id": t["id"]})

    async def mfa_disable_other(c: AsyncClient, t: dict[str, Any]) -> httpx.Response:
        # 给他人关闭不带动态码（凭 user.edit 即可）；带码会被服务层拒绝，见 test_mfa_disable_sso_lockout.py。
        return await c.post("/api/v1/auth/mfa/disable", json={"userId": t["id"]})

    async def invite(c: AsyncClient, t: dict[str, Any]) -> httpx.Response:
        return await c.post(
            "/api/v1/users/invite",
            json={
                "email": f"u1243-invited-{uuid4().hex[:8]}@example.com",
                "displayName": "Invited",
                "role": plain_role,
                "initialPassword": PWD,
            },
        )

    async def export(c: AsyncClient, t: dict[str, Any]) -> httpx.Response:
        return await c.get("/api/v1/users/export")

    async def delete(c: AsyncClient, t: dict[str, Any]) -> httpx.Response:
        return await c.delete(f"/api/v1/users/{t['id']}")

    return {
        "rename": rename,
        "disable": disable,
        "enable": enable,
        "move_org": move_org,
        "rebind_role": rebind_role,
        "reset_password": reset_password,
        "avatar_upload": avatar_upload,
        "avatar_delete": avatar_delete,
        "unlock": unlock,
        "mfa_setup_other": mfa_setup_other,
        "mfa_disable_other": mfa_disable_other,
        "invite": invite,
        "export": export,
        "delete": delete,
    }


def _assert_denied(resp: httpx.Response, label: str) -> None:
    assert (resp.status_code, resp.json()["code"]) == (403, "permission_denied"), (
        f"{label}: {resp.status_code} {resp.text}"
    )


@contextmanager
def _as(user: dict[str, Any], role_id: str) -> Iterator[None]:
    """把服务层调用绑定到某个成员的请求级身份上（等价于路由已完成认证）。"""
    token = bind_request_context(
        RequestIdentityContext(
            user_id=user["id"],
            tenant_id="t-1",
            role=role_id,
            display_name=user["displayName"],
            email=user["email"],
        )
    )
    try:
        yield
    finally:
        reset_request_context(token)


@pytest.fixture
async def rig(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=True)
    await app.state.runtime.start()
    yield app
    await app.state.runtime.stop()


# ---- 持有点 → 放行：目标为管理员与非管理员各一遍 ----


@pytest.mark.parametrize("target_kind", _TARGET_ROLES)
async def test_holder_can_maintain_any_target_account(rig: Any, target_kind: str) -> None:
    """持有点即可对任意目标账号执行对应动作（WHTEST-1243）。

    原主干口径（WHTEST-1232）对管理员 / 含 '*' 的目标一律 403；按产品裁决改为放行。
    """
    app = rig
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        root_name = await _root_org_name(admin)
        roles = {
            "full": await _mkrole(admin, "t1243_full", USER_POINTS),
            "plain": await _mkrole(admin, "t1243_plain", ["project.view"]),
            "elevated": await _mkrole(
                admin,
                "t1243_elevated",
                ["project.view", "audit.view", "approval.decide", "plugin.view"],
            ),
            "star": await _mkrole(admin, "t1243_star", ["*"]),
        }
        target = await _target(admin, target_kind, roles)
        holder = await _invite(admin, "t1243-holder@example.com", roles["full"])
    # 改绑后的角色仍与目标原类别同级，后面的删除 / 重置仍作用在同类目标上。
    next_role = {
        "admin": roles["star"],
        "star": "admin",
        "elevated": roles["plain"],
        "plain": roles["elevated"],
    }[target_kind]
    actions = _http_actions(
        org_name=root_name, plain_role=roles["plain"], next_role=lambda _t: next_role
    )

    async with _new_client(app) as client:
        await _login(client, holder["email"])
        for name in ("rename", "disable", "enable", "move_org", "avatar_upload", "avatar_delete"):
            resp = await actions[name](client, target)
            assert resp.status_code == 200, f"{name}: {resp.status_code} {resp.text}"
        unlocked = await actions["unlock"](client, target)
        assert (unlocked.status_code, unlocked.json()["unlocked"]) == (200, True), unlocked.text
        rebound = await actions["rebind_role"](client, target)
        assert (rebound.status_code, rebound.json()["role"]) == (200, next_role), rebound.text

        # 重置密码拿到临时密码，可真实登录目标账号（提权通道只认 user.edit 的直接结果）。
        reset = await actions["reset_password"](client, target)
        assert reset.status_code == 200, reset.text
        async with _new_client(app) as target_client:
            await _login(target_client, target["email"], reset.json()["temporaryPassword"])

        # 给他人重置 MFA 同样只认 user.edit：拿到新密钥与恢复码，目标账号此后登录必须二次验证。
        mfa = await actions["mfa_setup_other"](client, target)
        assert (mfa.status_code, mfa.json()["userId"]) == (200, target["id"]), mfa.text
        assert mfa.json()["secret"] and len(mfa.json()["recoveryCodes"]) == 6

        # 给他人关闭 MFA 同样只认 user.edit：密钥与剩余恢复码一并作废，目标账号此后登录不再二次验证。
        mfa_off = await actions["mfa_disable_other"](client, target)
        assert (mfa_off.status_code, mfa_off.json()["mfaEnabled"]) == (200, False), mfa_off.text
        identity = app.state.runtime.core.identity
        assert identity._users[target["id"]]["mfaEnabled"] is False
        assert identity._users[target["id"]]["mfaSecret"] is None
        assert identity._users[target["id"]]["recoveryCodes"] == []

        deleted = await actions["delete"](client, target)
        assert (deleted.status_code, deleted.json()["deletedUserId"]) == (200, target["id"]), (
            deleted.text
        )


async def test_invite_and_export_follow_their_own_points(rig: Any) -> None:
    """邀请（user.create）与导出（user.export）各只认自己的点；邀请时授予管理员角色不再加闸门。"""
    app = rig
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        creator_role = await _mkrole(admin, "t1243_creator", ["user.view", "user.create"])
        exporter_role = await _mkrole(admin, "t1243_exporter", ["user.view", "user.export"])
        creator = await _invite(admin, "t1243-creator@example.com", creator_role)
        exporter = await _invite(admin, "t1243-exporter@example.com", exporter_role)
    actions = _http_actions(org_name="默认组织", plain_role="admin", next_role=lambda _t: "admin")

    async with _new_client(app) as client:
        await _login(client, creator["email"])
        invited = await actions["invite"](client, {"id": "u-admin", "email": ADMIN_EMAIL})
        assert (invited.status_code, invited.json()["role"]) == (200, "admin"), invited.text
        _assert_denied(await actions["export"](client, {"id": "u-admin"}), "creator export")

    async with _new_client(app) as client:
        await _login(client, exporter["email"])
        exported = await actions["export"](client, {"id": "u-admin"})
        assert exported.status_code == 200, exported.text
        assert "t1243-creator@example.com" in exported.text
        _assert_denied(await actions["invite"](client, {"id": "u-admin"}), "exporter invite")


# ---- 不持有 → 403：与目标账号无关 ----


@pytest.mark.parametrize("missing_point", sorted(set(USER_ACTION_PERMISSIONS.values())))
async def test_missing_point_is_denied_regardless_of_target(rig: Any, missing_point: str) -> None:
    """持有用户管理其余全部点、只缺本动作那一个点 → 403；管理员目标与普通目标结论相同。"""
    app = rig
    lacking = [point for point in USER_POINTS if point != missing_point]
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        root_name = await _root_org_name(admin)
        roles = {
            "plain": await _mkrole(admin, "t1243_plain", ["project.view"]),
            "elevated": await _mkrole(admin, "t1243_elevated", ["project.view", "audit.view"]),
            "star": await _mkrole(admin, "t1243_star", ["*"]),
        }
        lacking_role = await _mkrole(admin, "t1243_lacking", lacking)
        targets = {kind: await _target(admin, kind, roles) for kind in _TARGET_ROLES}
        member = await _invite(admin, "t1243-member@example.com", lacking_role)
    actions = _http_actions(
        org_name=root_name, plain_role=roles["plain"], next_role=lambda _t: roles["plain"]
    )
    action_names = [
        name
        for name, key in HTTP_ACTION_KEYS.items()
        if USER_ACTION_PERMISSIONS[key] == missing_point
    ]
    assert action_names, missing_point

    async with _new_client(app) as client:
        await _login(client, member["email"])
        for name in action_names:
            for kind, target in targets.items():
                _assert_denied(await actions[name](client, target), f"{name} on {kind}")
        if missing_point == "user.edit":
            # 鉴权先于业务：缺点的成员连「账号不存在」都问不到（不是 404）。
            _assert_denied(
                await client.put("/api/v1/users/u-missing", json={"displayName": "x"}), "missing id"
            )


async def test_member_without_any_user_point_is_denied_everywhere(rig: Any) -> None:
    """一个用户管理的点都没有的成员：所有动作一律 403（含管理员目标）。"""
    app = rig
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        root_name = await _root_org_name(admin)
        outsider_role = await _mkrole(admin, "t1243_outsider", ["project.view"])
        outsider = await _invite(admin, "t1243-outsider@example.com", outsider_role)
    actions = _http_actions(org_name=root_name, plain_role="viewer", next_role=lambda _t: "viewer")
    target = {"id": "u-admin", "email": ADMIN_EMAIL}

    async with _new_client(app) as client:
        await _login(client, outsider["email"])
        for name, action in actions.items():
            _assert_denied(await action(client, target), name)


async def test_unauthenticated_requests_are_rejected_before_authorization(rig: Any) -> None:
    """未认证 → 401：认证先于授权与业务，每个写路由都一样。"""
    app = rig
    actions = _http_actions(org_name="默认组织", plain_role="viewer", next_role=lambda _t: "viewer")
    target = {"id": "u-admin", "email": ADMIN_EMAIL}
    async with _new_client(app) as anon:
        for name, action in actions.items():
            resp = await action(anon, target)
            assert (resp.status_code, resp.json()["code"]) == (401, "unauthenticated"), (
                f"{name}: {resp.status_code} {resp.text}"
            )


# ---- 服务层收口：绕过路由直接调服务，判定一致 ----


def test_service_layer_gates_every_action_without_the_routes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """USER_ACTION_PERMISSIONS + _require_user_action 是唯一判定：持有点放行，缺点 403，与目标无关。"""
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    identity = create_app().state.runtime.core.identity

    def role(code: str, perms: list[str]) -> str:
        return identity.create_role(RoleCreateRequest(name=code, code=code, permissions=perms)).id

    star = role("svc_star", ["*"])
    full = role("svc_full", USER_POINTS)
    lacking = {
        point: role(f"svc_lack_{index}", [p for p in USER_POINTS if p != point])
        for index, point in enumerate(sorted(set(USER_ACTION_PERMISSIONS.values())))
    }

    def member(code: str, role_id: str) -> dict[str, Any]:
        record = identity.invite_user(
            UserInviteRequest(
                email=f"{code}-{uuid4().hex[:8]}@example.com",
                display_name=code,
                role=role_id,
                initial_password=PWD,
            )
        )
        return identity._users[record.id]

    def service_call(key: str, target: dict[str, Any]) -> Any:
        choices: dict[str, Callable[[], Any]] = {
            "invite": lambda: identity.invite_user(
                UserInviteRequest(
                    email=f"svc-invited-{uuid4().hex[:8]}@example.com",
                    display_name="Invited",
                    role="admin",
                )
            ),
            "update": lambda: identity.update_user(
                target["id"], UserUpdateRequest(display_name="Renamed")
            ),
            "reset_password": lambda: identity.admin_reset_password(target["id"]),
            "unlock": lambda: identity.unlock_account(target["email"]),
            "mfa": lambda: identity.setup_mfa(target["id"]),
            "avatar": lambda: identity.upload_user_avatar(
                target["id"], PNG_1PX, content_type="image/png"
            ),
            "export": lambda: identity.export_users_csv(),
            "delete": lambda: identity.delete_user(target["id"]),
        }
        return choices[key]()

    holder = member("svc_holder", full)
    for key, point in USER_ACTION_PERMISSIONS.items():
        for role_id in ("admin", star):
            target = member(f"svc_target_{key}", role_id)
            original_name = target["displayName"]

            lacking_member = member(f"svc_lacking_{key}", lacking[point])
            with _as(lacking_member, lacking[point]):
                with pytest.raises(ServiceError) as denied:
                    service_call(key, target)
                assert (denied.value.code, denied.value.http_status) == ("permission_denied", 403)
            # 被拒的调用没有留下任何改动（MFA 未被开启）。
            assert identity._users[target["id"]]["mfaEnabled"] is False
            assert identity._users[target["id"]]["displayName"] == original_name
            assert target["id"] in identity._users

            with _as(holder, full):
                service_call(key, target)
            if key == "update":
                assert identity._users[target["id"]]["displayName"] == "Renamed"
            if key == "mfa":
                assert identity._users[target["id"]]["mfaEnabled"] is True
            if key == "delete":
                assert target["id"] not in identity._users


# ---- 三条提权通道各对应哪个权限点 ----


async def test_privilege_escalation_channels_follow_their_own_points(rig: Any) -> None:
    """邀请时授予角色 → user.create；给他人改绑角色、重置管理员密码 → user.edit（WHTEST-1243）。

    只持对应那一个点的成员即可做到；缺这个点则 403。原主干口径（WHTEST-1232）这三条通道对非平台
    管理员一律 403，按产品裁决改为只认各自的点。
    """
    app = rig
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        editor_role = await _mkrole(admin, "t1243_editor", ["user.view", "user.edit"])
        creator_role = await _mkrole(admin, "t1243_creator", ["user.view", "user.create"])
        plain_role = await _mkrole(admin, "t1243_plain", ["project.view"])
        star_role = await _mkrole(admin, "t1243_star", ["*"])
        editor = await _invite(admin, "t1243-editor@example.com", editor_role)
        creator = await _invite(admin, "t1243-creator@example.com", creator_role)
        member = await _invite(admin, "t1243-member@example.com", plain_role)
        admin_target = await _invite(admin, "t1243-admin@example.com", "admin")

    async with _new_client(app) as client:
        await _login(client, creator["email"])
        for granted in ("admin", star_role):
            granted_resp = await client.post(
                "/api/v1/users/invite",
                json={
                    "email": f"t1243-granted-{uuid4().hex[:6]}@example.com",
                    "displayName": "Granted",
                    "role": granted,
                    "initialPassword": PWD,
                },
            )
            assert (granted_resp.status_code, granted_resp.json()["role"]) == (200, granted), (
                granted_resp.text
            )
        _assert_denied(
            await client.put(f"/api/v1/users/{member['id']}", json={"role": "admin"}),
            "creator rebind",
        )
        _assert_denied(
            await client.post(f"/api/v1/users/{admin_target['id']}/reset-password", json={}),
            "creator reset",
        )

    async with _new_client(app) as client:
        await _login(client, editor["email"])
        for granted in ("admin", star_role):
            rebound = await client.put(f"/api/v1/users/{member['id']}", json={"role": granted})
            assert (rebound.status_code, rebound.json()["role"]) == (200, granted), rebound.text
        reset = await client.post(f"/api/v1/users/{admin_target['id']}/reset-password", json={})
        assert reset.status_code == 200, reset.text
        async with _new_client(app) as target_client:
            await _login(target_client, admin_target["email"], reset.json()["temporaryPassword"])
        _assert_denied(
            await client.post(
                "/api/v1/users/invite",
                json={
                    "email": "t1243-editor-invite@example.com",
                    "displayName": "Invited",
                    "role": "viewer",
                },
            ),
            "editor invite",
        )


# ---- 与权限无关的安全不变量 ----


async def test_security_invariants_hold_for_every_operator(rig: Any) -> None:
    """不能停用 / 删除自己、最后一名可用的启用管理员保护、防自我提权、含 '*' 的角色定义闸门。"""
    app = rig
    identity = app.state.runtime.core.identity
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        full = await _mkrole(admin, "inv_full", USER_POINTS)
        editor = await _mkrole(admin, "inv_editor", ["user.view", "user.edit"])
        role_creator = await _mkrole(
            admin, "inv_role_creator", ["role.view", "role.create", "role.edit"]
        )
        plain = await _mkrole(admin, "inv_plain", ["project.view"])
        ops = await _invite(admin, "inv-ops@example.com", full)
        bystander = await _invite(admin, "inv-bystander@example.com", plain)
        minting = await _invite(admin, "inv-minting@example.com", role_creator)
        admin_id = await _sole_admin(app, admin)

    async with _new_client(app) as client:
        await _login(client, ops["email"])
        disable_self = await client.put(f"/api/v1/users/{ops['id']}", json={"status": "disabled"})
        assert (disable_self.status_code, disable_self.json()["code"]) == (400, "cannot_disable_self")
        delete_self = await client.delete(f"/api/v1/users/{ops['id']}")
        assert (delete_self.status_code, delete_self.json()["code"]) == (400, "cannot_delete_self")
        assert (await client.get("/api/v1/auth/me")).json()["userId"] == ops["id"]

        # 最后一名可用的启用管理员：降级 / 停用 / 删除都被拒，且账号未被改动（操作者是非管理员）。
        for label, resp in (
            ("demote", await client.put(f"/api/v1/users/{admin_id}", json={"role": "viewer"})),
            ("disable", await client.put(f"/api/v1/users/{admin_id}", json={"status": "disabled"})),
            ("delete", await client.delete(f"/api/v1/users/{admin_id}")),
        ):
            assert (resp.status_code, resp.json()["code"]) == (400, "last_admin_protected"), (
                f"{label}: {resp.text}"
            )
        assert (identity._users[admin_id]["role"], identity._users[admin_id]["status"]) == (
            "admin",
            "active",
        )

        # 防自我提权：给自己改绑到超出自身权限的角色 → 拒绝；范围内的角色 → 放行。
        self_promote = await client.put(f"/api/v1/users/{ops['id']}", json={"role": "admin"})
        assert (self_promote.status_code, self_promote.json()["code"]) == (
            403,
            "insufficient_privilege",
        ), self_promote.text
        self_downgrade = await client.put(f"/api/v1/users/{ops['id']}", json={"role": editor})
        assert self_downgrade.status_code == 200, self_downgrade.text
        renamed = await client.put(
            f"/api/v1/users/{bystander['id']}", json={"displayName": "Still editor"}
        )
        assert renamed.status_code == 200, renamed.text
        _assert_denied(await client.delete(f"/api/v1/users/{bystander['id']}"), "lost user.delete")
        _assert_denied(await client.post("/api/v1/roles", json={"name": "No"}), "no role.create")

    async with _new_client(app) as client:
        await _login(client, minting["email"])
        # 含 '*' 的角色定义：创建 / 修改仍只认 role.create / role.edit 自身的闸门（不是目标型闸门）。
        wildcard = await client.post(
            "/api/v1/roles",
            json={"name": "Fake Admin", "code": "inv_fake_admin", "permissions": ["*"]},
        )
        assert (wildcard.status_code, wildcard.json()["code"]) == (403, "permission_denied"), (
            wildcard.text
        )
        edit_builtin = await client.put("/api/v1/roles/admin", json={"description": "tampered"})
        assert (edit_builtin.status_code, edit_builtin.json()["code"]) == (403, "permission_denied"), (
            edit_builtin.text
        )
        ordinary = await client.post(
            "/api/v1/roles",
            json={"name": "Ordinary", "code": "inv_ordinary", "permissions": ["role.view"]},
        )
        assert ordinary.status_code == 200, ordinary.text


# ---- WHTEST-1233：最后一名可用的启用管理员保护覆盖换组织 / 改挂上级 ----


async def test_last_usable_admin_cannot_be_moved_into_a_disabled_org(rig: Any) -> None:
    """WHTEST-1233：把最后一名可用的启用管理员移入已停用组织（含上级链已停用）→ 拒绝。

    原实现不校验目标组织及其上级链是否停用：移入后该管理员全部会话 401、重登 403 org_disabled，
    平台被锁死。保护只认事实不认操作者：持 user.edit 的成员与平台管理员本人受同一约束。
    """
    app = rig
    identity = app.state.runtime.core.identity
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        full = await _mkrole(admin, "org_full", USER_POINTS)
        ops = await _invite(admin, "org-ops@example.com", full)
        admin_id = await _sole_admin(app, admin)
        enabled = await _mkorg(admin, "可用组")
        disabled = await _mkorg(admin, "已停用组")
        disabled_parent = await _mkorg(admin, "已停用上级")
        child = await _mkorg(admin, "下级组", parent=disabled_parent["id"])
        for org in (disabled, disabled_parent):
            resp = await admin.put(f"/api/v1/organizations/{org['id']}", json={"status": "停用"})
            assert resp.status_code == 200, resp.text

    async with _new_client(app) as client:
        await _login(client, ops["email"])
        # 正例：移到启用组织照常。
        moved = await client.put(f"/api/v1/users/{admin_id}", json={"orgName": enabled["name"]})
        assert (moved.status_code, moved.json()["orgName"]) == (200, enabled["name"]), moved.text
        # 反例：目标组织已停用。
        blocked = await client.put(f"/api/v1/users/{admin_id}", json={"orgName": disabled["name"]})
        assert (blocked.status_code, blocked.json()["code"]) == (400, "last_admin_protected"), (
            blocked.text
        )
        # 反例：目标组织自身是启用状态，但上级链已停用（同样登录即 403 org_disabled）。
        blocked_chain = await client.put(f"/api/v1/users/{admin_id}", json={"orgName": child["name"]})
        assert (blocked_chain.status_code, blocked_chain.json()["code"]) == (
            400,
            "last_admin_protected",
        ), blocked_chain.text
        # 两次被拒都没有留下半截改动。
        assert identity._users[admin_id]["orgName"] == enabled["name"]

    # 同一条保护对平台管理员本人也在。
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        self_move = await admin.put(f"/api/v1/users/{admin_id}", json={"orgName": disabled["name"]})
        assert (self_move.status_code, self_move.json()["code"]) == (400, "last_admin_protected"), (
            self_move.text
        )
        assert (await admin.get("/api/v1/users")).status_code == 200
    async with _new_client(app) as relogin:
        await _login(relogin, ADMIN_EMAIL, ADMIN_PWD)
    assert identity._usable_admin_ids() == [admin_id]


async def test_move_protection_only_covers_the_last_usable_admin(rig: Any) -> None:
    """避免过度拦截：不是最后一名可用管理员的账号仍可移入已停用组织；「可用」按当下事实判定。"""
    app = rig
    identity = app.state.runtime.core.identity
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        admin_id = (await admin.get("/api/v1/auth/me")).json()["userId"]
        full = await _mkrole(admin, "mv_full", USER_POINTS)
        plain = await _mkrole(admin, "mv_plain", ["project.view"])
        ops = await _invite(admin, "mv-ops@example.com", full)
        member = await _invite(admin, "mv-member@example.com", plain)
        disabled = await _mkorg(admin, "停用组")
        resp = await admin.put(f"/api/v1/organizations/{disabled['id']}", json={"status": "停用"})
        assert resp.status_code == 200, resp.text
        other_admins = [uid for uid in identity._usable_admin_ids() if uid != admin_id]
        assert other_admins  # 演示种子里的第二名管理员

    async with _new_client(app) as client:
        await _login(client, ops["email"])
        # 非管理员成员移入已停用组织：不属于最后一名管理员保护。
        moved_member = await client.put(
            f"/api/v1/users/{member['id']}", json={"orgName": disabled["name"]}
        )
        assert moved_member.status_code == 200, moved_member.text
        # 另一名管理员（此刻不是最后一名）可以被移入，移入后登录即 403 org_disabled。
        moved = await client.put(
            f"/api/v1/users/{other_admins[0]}", json={"orgName": disabled["name"]}
        )
        assert moved.status_code == 200, moved.text
        async with _new_client(app) as locked:
            resp = await locked.post(
                "/api/v1/auth/login",
                json={"email": moved.json()["email"], "password": ADMIN_PWD},
            )
            assert (resp.status_code, resp.json()["code"]) == (403, "org_disabled"), resp.text
        # 它已不可用：u-admin 成为最后一名可用的启用管理员，不能再被移入。
        blocked = await client.put(f"/api/v1/users/{admin_id}", json={"orgName": disabled["name"]})
        assert (blocked.status_code, blocked.json()["code"]) == (400, "last_admin_protected"), (
            blocked.text
        )


async def test_admin_stuck_in_a_disabled_org_does_not_count_as_usable(rig: Any) -> None:
    """「可用的启用管理员」在三条路径上同一定义：困在已停用组织里的管理员不算仍可管理平台。"""
    app = rig
    identity = app.state.runtime.core.identity
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        admin_id = await _sole_admin(app, admin)
        full = await _mkrole(admin, "st_full", USER_POINTS)
        ops = await _invite(admin, "st-ops@example.com", full)
        second = await _invite(admin, "st-second@example.com", "admin")
        disabled = await _mkorg(admin, "停用组")
        resp = await admin.put(f"/api/v1/organizations/{disabled['id']}", json={"status": "停用"})
        assert resp.status_code == 200, resp.text
        assert identity._usable_admin_ids() == [admin_id, second["id"]]

    async with _new_client(app) as client:
        await _login(client, ops["email"])
        moved = await client.put(f"/api/v1/users/{second['id']}", json={"orgName": disabled["name"]})
        assert moved.status_code == 200, moved.text
        # second 仍是「启用 + 含 '*'」，但登录即 403：此刻只剩 u-admin 可用，降级 / 停用 / 删除都拒绝。
        for label, resp in (
            ("demote", await client.put(f"/api/v1/users/{admin_id}", json={"role": "viewer"})),
            ("disable", await client.put(f"/api/v1/users/{admin_id}", json={"status": "disabled"})),
            ("delete", await client.delete(f"/api/v1/users/{admin_id}")),
        ):
            assert (resp.status_code, resp.json()["code"]) == (400, "last_admin_protected"), (
                f"{label}: {resp.text}"
            )


async def test_reparenting_under_a_disabled_org_cannot_lock_the_last_admin(rig: Any) -> None:
    """改挂上级是同一不变量的另一条路径：把含最后一名管理员的组织挂到已停用组织之下 → 拒绝。"""
    app = rig
    identity = app.state.runtime.core.identity
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        admin_id = await _sole_admin(app, admin)
        home = await _mkorg(admin, "管理员所在组")
        empty = await _mkorg(admin, "空组")
        disabled_parent = await _mkorg(admin, "已停用上级")
        enabled_parent = await _mkorg(admin, "可用上级")
        moved_in = await admin.put(f"/api/v1/users/{admin_id}", json={"orgName": home["name"]})
        assert moved_in.status_code == 200, moved_in.text
        resp = await admin.put(
            f"/api/v1/organizations/{disabled_parent['id']}", json={"status": "停用"}
        )
        assert resp.status_code == 200, resp.text
        gov = await _mkrole(admin, "rp_gov", [*USER_POINTS, "org.view", "org.edit"])
        editor = await _invite(admin, "rp-editor@example.com", gov)

    async with _new_client(app) as client:
        await _login(client, editor["email"])
        blocked = await client.put(
            f"/api/v1/organizations/{home['id']}", json={"parentId": disabled_parent["id"]}
        )
        assert (blocked.status_code, blocked.json()["code"]) == (409, "last_admin_protected"), (
            blocked.text
        )
        assert identity._organizations[home["id"]].parent_id is None
        # 没有管理员的组织照常可以挂过去（不过度拦截）。
        empty_moved = await client.put(
            f"/api/v1/organizations/{empty['id']}", json={"parentId": disabled_parent["id"]}
        )
        assert (empty_moved.status_code, empty_moved.json()["parentId"]) == (
            200,
            disabled_parent["id"],
        ), empty_moved.text
        # 正例：挂到启用的组织之下。
        allowed = await client.put(
            f"/api/v1/organizations/{home['id']}", json={"parentId": enabled_parent["id"]}
        )
        assert (allowed.status_code, allowed.json()["parentId"]) == (
            200,
            enabled_parent["id"],
        ), allowed.text

    async with _new_client(app) as relogin:
        await _login(relogin, ADMIN_EMAIL, ADMIN_PWD)
    assert identity._usable_admin_ids() == [admin_id]


# ---- MFA 这一组接口：本人自助不设门槛，动他人的只认 user.edit ----


async def test_mfa_setup_for_self_is_self_service_and_for_others_requires_user_edit(
    rig: Any,
) -> None:
    """MFA 接口的鉴权（WHTEST-1243 补充裁决）。

    原实现里 POST /api/v1/auth/mfa/setup 只要求登录、不校验 user_id 归属：任何登录用户都能给他人
    （含 u-admin）开启 MFA 并拿到密钥与恢复码，目标账号此后登录必须二次验证（实测被锁在门外）。
    现在：本人操作自己不设门槛；给他人开启 / 重置只认 user.edit；未认证 401。
    关闭 MFA（POST /auth/mfa/disable）走同一个 mfa 动作键，鉴权随本文件的动作矩阵一起测
    （本人关闭另需一次二次验证，见 tests/test_mfa_disable_sso_lockout.py）；mfa/verify 与带 mfaCode
    的登录是凭据校验本身（先过密码），不属于成员维护动作。
    """
    app = rig
    identity = app.state.runtime.core.identity
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        plain = await _mkrole(admin, "mfa_plain", ["project.view"])
        editor_role = await _mkrole(admin, "mfa_editor", ["user.view", "user.edit"])
        member = await _invite(admin, "mfa-member@example.com", plain)
        outsider = await _invite(admin, "mfa-outsider@example.com", plain)
        editor = await _invite(admin, "mfa-editor@example.com", editor_role)
        admin_target = await _invite(admin, "mfa-admin@example.com", "admin")

    # 本人自助：不带 user_id 与显式带自己的 user_id 都是开自己的 MFA，不设任何门槛。
    async with _new_client(app) as client:
        await _login(client, member["email"])
        for params in (None, {"user_id": member["id"]}):
            setup = await client.post("/api/v1/auth/mfa/setup", params=params)
            assert (setup.status_code, setup.json()["userId"]) == (200, member["id"]), setup.text
            assert setup.json()["secret"] and len(setup.json()["recoveryCodes"]) == 6
        secret = setup.json()["secret"]
        assert identity._users[member["id"]]["mfaEnabled"] is True
    # 用户裁决：登录不再强制二次验证——自助开启 MFA 后不带动态码也直接登录成功。
    async with _new_client(app) as client:
        signed_in = await client.post(
            "/api/v1/auth/login", json={"email": member["email"], "password": PWD}
        )
        assert (signed_in.status_code, signed_in.json()["mfaRequired"]) == (200, False), signed_in.text
        me = await client.get("/api/v1/auth/me")
        assert me.json()["userId"] == member["id"]

    # 反例：不持有 user.edit 的成员对他人（普通成员 / u-admin / 不存在的账号）操作 → 403。
    async with _new_client(app) as client:
        await _login(client, outsider["email"])
        for user_id in (member["id"], "u-admin", admin_target["id"], "u-missing"):
            denied = await client.post("/api/v1/auth/mfa/setup", params={"user_id": user_id})
            _assert_denied(denied, f"outsider mfa setup {user_id}")
            assert "secret" not in denied.json() and "recoveryCodes" not in denied.json()
        assert identity._users["u-admin"]["mfaEnabled"] is False
        assert identity._users[admin_target["id"]]["mfaEnabled"] is False

    # 正例：持有 user.edit 可以给他人重置 MFA（旧密钥立即失效，新密钥可用），含管理员账号。
    async with _new_client(app) as client:
        await _login(client, editor["email"])
        reset = await client.post("/api/v1/auth/mfa/setup", params={"user_id": member["id"]})
        assert (reset.status_code, reset.json()["userId"]) == (200, member["id"]), reset.text
        new_secret = reset.json()["secret"]
        assert new_secret != secret
        # 重置后旧密钥立即失效、新密钥可用——改经 mfa/verify 验证（登录已不再校验动态码）。
        async with _new_client(app) as stale:
            old_code = await stale.post(
                "/api/v1/auth/mfa/verify",
                json={"userId": member["id"], "code": compute_totp(secret)},
            )
            assert (old_code.status_code, old_code.json()["code"]) == (401, "invalid_mfa_code")
        async with _new_client(app) as fresh:
            new_code = await fresh.post(
                "/api/v1/auth/mfa/verify",
                json={"userId": member["id"], "code": compute_totp(new_secret)},
            )
            assert new_code.status_code == 200, new_code.text
        for user_id in (admin_target["id"], "u-admin"):
            granted = await client.post("/api/v1/auth/mfa/setup", params={"user_id": user_id})
            assert (granted.status_code, granted.json()["userId"]) == (200, user_id), granted.text
        assert identity._users["u-admin"]["mfaEnabled"] is True

    # 反例：未认证 → 401（开自己的与动他人的都一样）。
    async with _new_client(app) as anon:
        for params in (None, {"user_id": "u-admin"}):
            resp = await anon.post("/api/v1/auth/mfa/setup", params=params)
            assert (resp.status_code, resp.json()["code"]) == (401, "unauthenticated"), resp.text


# ---- WHTEST-1244：文档与实现一致 ----

_BT = chr(96)
_DOC_ROW = re.compile(
    r"^[|] " + _BT + r"(?P<key>[a-z_]+)" + _BT + r" [|] (?P<what>.*?) [|] (?P<methods>[A-Z、]+) [|] "
    r"" + _BT + r"(?P<path>/[^" + _BT + r" ]+)" + _BT + r" [|] " + _BT + r"(?P<point>[a-z.]+)" + _BT + r" [|]$",
    re.MULTILINE,
)


def _doc_action_rows() -> dict[str, list[tuple[list[str], str, str]]]:
    """docs/PERMISSION-ACTIONS.md「成员账号写动作的统一口径」小节的动作对照表。

    一个动作键可以对应多条路由（如 mfa 的开启 / 重置与关闭）：同键的行按出现顺序聚成一个列表，
    不能只剩最后一行。
    """
    text = DOC_PATH.read_text(encoding="utf-8")
    start = text.index("成员账号写动作的统一口径")
    # 小节从统一口径说明开始，到「读接口」说明段为止。
    body = text[start:]
    end = body.find("\n读接口")
    section = body if end < 0 else body[:end]
    rows: dict[str, list[tuple[list[str], str, str]]] = {}
    for match in _DOC_ROW.finditer(section):
        row = match.groupdict()
        rows.setdefault(row["key"], []).append(
            (row["methods"].split("、"), row["path"], row["point"])
        )
    assert rows, "文档里找不到成员账号写动作对照表"
    return rows


def test_doc_action_table_matches_the_service_layer_table() -> None:
    """文档动作对照表 = 服务层唯一事实源 USER_ACTION_PERMISSIONS（增删动作必须两处同步）。"""
    rows = _doc_action_rows()
    # 同一个动作键的多行必须写同一个权限点；键集合等于服务层的键集合。
    assert {key: {point for _methods, _path, point in routes} for key, routes in rows.items()} == {
        key: {point} for key, point in USER_ACTION_PERMISSIONS.items()
    }
    # 每个 HTTP 动作都挂在表里的某个键上，表里的每个键也都有 HTTP 动作覆盖。
    assert set(HTTP_ACTION_KEYS.values()) == set(USER_ACTION_PERMISSIONS)


def _iter_routes(routes: Iterable[Any]) -> Iterator[Any]:
    """展开 app.routes：新版 FastAPI 把 include_router 挂进来的路由惰性记成一个条目，递归到真实路由。"""
    for route in routes:
        if isinstance(getattr(route, "path", None), str):
            yield route
            continue
        candidates = getattr(route, "effective_candidates", None)
        nested = [getattr(c, "route", c) for c in candidates()] if callable(candidates) else []
        yield from _iter_routes(nested or list(getattr(route, "routes", None) or []))


def test_doc_action_table_matches_routes_and_registry() -> None:
    """对照表里的方法 + 路径真实存在，权限点是注册表里 user 资源的未废弃操作级点。"""
    app = create_app()
    registered = {
        (method, getattr(route, "path", ""))
        for route in _iter_routes(app.routes)
        for method in getattr(route, "methods", None) or ()
    }
    live_user_points = {
        entry.point
        for entry in load_permission_registry().permissions
        if not entry.deprecated and not entry.replaced_by and entry.point.startswith("user.")
    }
    assert live_user_points == {
        "user.view",
        "user.create",
        "user.edit",
        "user.export",
        "user.delete",
    }
    rows = _doc_action_rows()
    documented: set[tuple[str, str]] = set()
    for key, routes in rows.items():
        for methods, path, point in routes:
            assert point in live_user_points, f"{key}: {point} 不是注册表里的操作级点"
            for method in methods:
                assert (method, f"/api/v1{path}") in registered, f"{key}: {method} {path} 路由不存在"
                documented.add((method, f"/api/v1{path}"))
    # 写点全部收在表里；user.view 是读点，沿用路由层的共享读口径。
    assert {point for routes in rows.values() for _methods, _path, point in routes} == (
        live_user_points - {"user.view"}
    )
    # 同键多行不能只剩最后一行：MFA 的开启 / 重置与关闭两条路由都要在表里。
    assert {"/auth/mfa/setup", "/auth/mfa/disable"} == {
        path for _methods, path, _point in rows["mfa"]
    }


def test_doc_and_registry_no_longer_describe_a_platform_admin_only_exception() -> None:
    """文档与权限树不再把「管理员等高权限账号」描述成仅平台管理员可维护（WHTEST-1244）。"""
    text = DOC_PATH.read_text(encoding="utf-8")
    for removed in (
        "高权限账号仅平台管理员",
        "高权限目标仅平台管理员",
        "仅平台管理员可变更管理员账号",
        "仅平台管理员可重置高权限账号",
        "仅平台管理员可修改高权限账号",
        "仅平台管理员可删除高权限账号",
        "仅平台管理员可分配高权限角色",
    ):
        assert removed not in text, removed
    by_point = {entry.point: entry for entry in load_permission_registry().permissions}
    assert "任意成员" in by_point["user.edit"].description
    assert "including admin" in by_point["user.edit"].description_en
    assert "任意角色" in by_point["user.create"].description
