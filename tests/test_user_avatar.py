"""Regression tests for user avatar upload, deterministic random seed, RBAC, and tenant isolation."""

from __future__ import annotations

import base64
import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from wharttest_contracts import ProjectMember, RoleCreateRequest, UserInviteRequest
from wharttest_server import PlatformRuntime, create_app
from wharttest_services.identity.avatar_store import (
    MAX_USER_AVATAR_BYTES,
    read_user_avatar,
    write_user_avatar,
)

# Minimal valid raster image binaries
_PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2ZkAAAAASUVORK5CYII="
)
_JPEG_MIN = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
_GIF_MIN = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
_WEBP_MIN = b"RIFF\x1a\x00\x00\x00WEBPVP8 \x0e\x00\x00\x00\x30\x01\x00\x9d\x01\x2a\x01\x00\x01\x00\x00\x00\x00\x00"


def _make_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, require_auth: bool = True) -> tuple[PlatformRuntime, TestClient]:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    rt = PlatformRuntime()
    app = create_app(rt, require_auth=require_auth)
    return rt, TestClient(app)


def _login(client: TestClient, email: str, password: str) -> dict[str, Any]:
    resp = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_user_avatar_upload_read_replace_delete_and_seed_shuffle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt, client = _make_app(tmp_path, monkeypatch, require_auth=True)
    login_data = _login(client, "admin@admin.com", "123456")
    assert login_data["session"].get("avatarUrl") is None
    assert login_data["session"]["avatarSeed"] == "u-admin"

    # 1. Default user without upload returns 404 on GET /avatar
    miss = client.get("/api/v1/users/u-admin/avatar")
    assert miss.status_code == 404

    # 2. Shuffle avatarSeed via PUT /api/v1/users/{id}
    upd = client.put("/api/v1/users/u-admin", json={"avatarSeed": "notion-custom-seed"})
    assert upd.status_code == 200
    assert upd.json()["avatarSeed"] == "notion-custom-seed"
    assert upd.json()["avatarUrl"] is None

    me_after_seed = client.get("/api/v1/auth/me")
    assert me_after_seed.status_code == 200
    assert me_after_seed.json()["avatarSeed"] == "notion-custom-seed"
    assert me_after_seed.json()["avatarUrl"] is None

    # 3. Upload valid PNG avatar
    up_png = client.post(
        "/api/v1/users/u-admin/avatar",
        files={"file": ("avatar.png", _PNG_1X1, "image/png")},
    )
    assert up_png.status_code == 200, up_png.text
    avatar_url = up_png.json()["avatarUrl"]
    assert isinstance(avatar_url, str) and avatar_url.startswith("/api/v1/users/u-admin/avatar?v=")

    storage_dir = tmp_path / "storage" / "user-avatars" / "t-1"
    assert (storage_dir / "u-admin.png").is_file()

    # 4. Read uploaded avatar + verify security headers
    fetched = client.get(avatar_url)
    assert fetched.status_code == 200
    assert fetched.content == _PNG_1X1
    assert fetched.headers["content-type"] == "image/png"
    assert fetched.headers["x-content-type-options"] == "nosniff"
    assert fetched.headers["content-security-policy"] == "default-src 'none'"
    assert fetched.headers["cross-origin-resource-policy"] == "same-origin"

    # /auth/me reflects latest avatarUrl immediately
    me_after_upload = client.get("/api/v1/auth/me")
    assert me_after_upload.status_code == 200
    assert me_after_upload.json()["avatarUrl"] == avatar_url

    # 5. Replace PNG with JPEG -> stale .png file is removed and revision changes
    up_jpg = client.post(
        "/api/v1/users/u-admin/avatar",
        files={"file": ("avatar.jpg", _JPEG_MIN, "image/jpeg")},
    )
    assert up_jpg.status_code == 200, up_jpg.text
    next_url = up_jpg.json()["avatarUrl"]
    assert next_url != avatar_url
    assert not (storage_dir / "u-admin.png").exists()
    assert (storage_dir / "u-admin.jpg").is_file()

    fetched_jpg = client.get(next_url)
    assert fetched_jpg.status_code == 200
    assert fetched_jpg.content == _JPEG_MIN
    assert fetched_jpg.headers["content-type"] == "image/jpeg"

    # Also verify GIF and WebP are accepted
    for fname, blob, mime in [
        ("a.gif", _GIF_MIN, "image/gif"),
        ("a.webp", _WEBP_MIN, "image/webp"),
    ]:
        r = client.post("/api/v1/users/u-admin/avatar", files={"file": (fname, blob, mime)})
        assert r.status_code == 200, r.text
        got = client.get(r.json()["avatarUrl"])
        assert got.status_code == 200
        assert got.headers["content-type"] == mime

    # 6. Delete custom avatar -> reverts to random avatar (avatarUrl=None) & deletes disk file
    removed = client.delete("/api/v1/users/u-admin/avatar")
    assert removed.status_code == 200
    assert removed.json()["avatarUrl"] is None
    assert removed.json()["avatarSeed"] == "notion-custom-seed"
    assert not any(storage_dir.glob("u-admin.*"))
    assert client.get("/api/v1/users/u-admin/avatar").status_code == 404

    # 7. Deleting an invited user also removes their avatar file on disk
    rt.core.identity.create_role(
        RoleCreateRequest(name="普通成员", code="member", permissions=["project.view"])
    )
    invited = rt.core.identity.invite_user(
        UserInviteRequest(
            email="member@example.com",
            display_name="测试成员",
            role="member",
            initial_password="Password@123",
        )
    )
    assert invited.avatar_seed
    assert invited.avatar_url is None

    up_member = client.post(
        f"/api/v1/users/{invited.id}/avatar",
        files={"file": ("m.png", _PNG_1X1, "image/png")},
    )
    assert up_member.status_code == 200
    assert (storage_dir / f"{invited.id}.png").is_file()

    deleted = client.delete(f"/api/v1/users/{invited.id}")
    assert deleted.status_code == 200
    assert not (storage_dir / f"{invited.id}.png").exists()


def test_user_avatar_validation_rejects_svg_spoofed_magic_oversized_and_bad_seed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rt, client = _make_app(tmp_path, monkeypatch, require_auth=True)
    _login(client, "admin@admin.com", "123456")

    # SVG upload must be rejected
    svg_resp = client.post(
        "/api/v1/users/u-admin/avatar",
        files={"file": ("xss.svg", b"<svg onload=alert(1)></svg>", "image/svg+xml")},
    )
    assert svg_resp.status_code == 400
    assert svg_resp.json()["code"] == "invalid_avatar_type"

    # Spoofed MIME (PNG bytes declared as JPEG) must be rejected
    spoof_resp = client.post(
        "/api/v1/users/u-admin/avatar",
        files={"file": ("fake.jpg", _PNG_1X1, "image/jpeg")},
    )
    assert spoof_resp.status_code == 400
    assert spoof_resp.json()["code"] == "invalid_avatar_type"

    # Arbitrary text declared as PNG must be rejected
    garbage_resp = client.post(
        "/api/v1/users/u-admin/avatar",
        files={"file": ("fake.png", b"not-a-png", "image/png")},
    )
    assert garbage_resp.status_code == 400
    assert garbage_resp.json()["code"] == "invalid_avatar_type"

    # Oversized upload (> 2 MiB) must be rejected
    oversized = _PNG_1X1 + (b"\x00" * MAX_USER_AVATAR_BYTES)
    big_resp = client.post(
        "/api/v1/users/u-admin/avatar",
        files={"file": ("big.png", oversized, "image/png")},
    )
    assert big_resp.status_code == 400
    assert big_resp.json()["code"] == "avatar_too_large"

    # Invalid avatarSeed (control chars or > 64 chars) rejected
    bad_seed = client.put("/api/v1/users/u-admin", json={"avatarSeed": "bad\x00seed"})
    assert bad_seed.status_code == 400
    assert bad_seed.json()["code"] == "invalid_avatar_seed"

    long_seed = client.put("/api/v1/users/u-admin", json={"avatarSeed": "x" * 65})
    assert long_seed.status_code == 400
    assert long_seed.json()["code"] == "invalid_avatar_seed"


def test_user_avatar_rbac_privilege_and_cross_tenant_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt, client = _make_app(tmp_path, monkeypatch, require_auth=True)

    # Set up roles and users via identity service as admin
    rt.core.identity.create_role(
        RoleCreateRequest(name="只读成员", code="avatar_viewer", permissions=["project.view"])
    )
    rt.core.identity.create_role(
        RoleCreateRequest(
            name="成员管理员", code="avatar_user_mgr", permissions=["user.manage", "project.view"]
        )
    )
    viewer = rt.core.identity.invite_user(
        UserInviteRequest(
            email="viewer@example.com",
            display_name="只读成员",
            role="avatar_viewer",
            initial_password="Password@123",
        )
    )
    user_mgr = rt.core.identity.invite_user(
        UserInviteRequest(
            email="mgr@example.com",
            display_name="成员管理员",
            role="avatar_user_mgr",
            initial_password="Password@123",
        )
    )

    # Admin uploads an avatar for u-admin
    _login(client, "admin@admin.com", "123456")
    up_admin = client.post(
        "/api/v1/users/u-admin/avatar",
        files={"file": ("admin.png", _PNG_1X1, "image/png")},
    )
    assert up_admin.status_code == 200
    admin_avatar_url = up_admin.json()["avatarUrl"]

    # 1. Unauthenticated request cannot read avatar
    anon_client = TestClient(client.app)
    assert anon_client.get(admin_avatar_url).status_code == 401

    # 2. Same-tenant viewer CAN read teammates' avatars, CANNOT upload/delete
    viewer_client = TestClient(client.app)
    _login(viewer_client, "viewer@example.com", "Password@123")
    assert viewer_client.get(admin_avatar_url).status_code == 200
    assert (
        viewer_client.post(
            f"/api/v1/users/{viewer.id}/avatar",
            files={"file": ("v.png", _PNG_1X1, "image/png")},
        ).status_code
        == 403
    )
    assert viewer_client.delete(f"/api/v1/users/{viewer.id}/avatar").status_code == 403

    # 3. Non-platform-admin with user.manage CAN upload for viewer AND for the platform admin:
    #    头像上传 / 删除只认 user.edit，与目标账号的角色无关（WHTEST-1243 统一口径；原断言为 403，
    #    锁定的是 WHTEST-1232 的收紧口径）。
    mgr_client = TestClient(client.app)
    _login(mgr_client, "mgr@example.com", "Password@123")
    ok_viewer = mgr_client.post(
        f"/api/v1/users/{viewer.id}/avatar",
        files={"file": ("v.png", _PNG_1X1, "image/png")},
    )
    assert ok_viewer.status_code == 200
    admin_upload = mgr_client.post(
        "/api/v1/users/u-admin/avatar",
        files={"file": ("x.png", _PNG_1X1, "image/png")},
    )
    assert admin_upload.status_code == 200, admin_upload.text
    assert admin_upload.json()["avatarUrl"] != admin_avatar_url
    assert mgr_client.delete("/api/v1/users/u-admin/avatar").status_code == 200

    # 4. Cross-tenant user is completely isolated (404 on GET/POST/DELETE)
    rt.core.identity._users["u-other-tenant"] = {
        "id": "u-other-tenant",
        "tenantId": "t-other",
        "email": "other@other.com",
        "displayName": "Other",
        "role": "viewer",
        "orgId": "",
        "orgName": "",
        "status": "active",
        "presence": "离线",
        "lastActiveLabel": "刚刚",
        "passwordHash": rt.core.identity._users[viewer.id]["passwordHash"],
        "mfaEnabled": False,
        "mfaSecret": None,
        "recoveryCodes": [],
        "lastLoginAt": "",
        "avatarSeed": "other-seed",
        "avatarRev": "rev123",
    }
    assert client.get("/api/v1/users/u-other-tenant/avatar").status_code == 404
    assert (
        client.post(
            "/api/v1/users/u-other-tenant/avatar",
            files={"file": ("o.png", _PNG_1X1, "image/png")},
        ).status_code
        == 404
    )
    assert client.delete("/api/v1/users/u-other-tenant/avatar").status_code == 404
    assert user_mgr.id in rt.core.identity._users


def test_user_avatar_concurrent_uploads_never_lose_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-686: concurrent PNG/JPEG writes for one user must not delete each other."""
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    service = object()
    rounds = 60
    start = threading.Barrier(2, timeout=30)
    done = threading.Barrier(2, timeout=30)
    errors: list[str] = []

    def writer(media_type: str, blob: bytes) -> None:
        try:
            for _ in range(rounds):
                start.wait()
                write_user_avatar(
                    service,
                    tenant_id="t-1",
                    user_id="u-race",
                    media_type=media_type,
                    raw_bytes=blob,
                )
                # Check at the round boundary (no write in flight): after both
                # writes succeed an avatar file must still exist on disk.
                done.wait()
                if read_user_avatar(service, tenant_id="t-1", user_id="u-race") is None:
                    errors.append(f"{media_type}: avatar file lost after write")
        except Exception as exc:  # reason: surface thread failures on the main thread
            errors.append(f"{media_type}: {exc!r}")

    threads = [
        threading.Thread(target=writer, args=("image/png", _PNG_1X1)),
        threading.Thread(target=writer, args=("image/jpeg", _JPEG_MIN)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not any(t.is_alive() for t in threads), "avatar writers did not finish"
    assert not errors, errors

    loaded = read_user_avatar(service, tenant_id="t-1", user_id="u-race")
    assert loaded is not None
    assert loaded[0] in ("image/png", "image/jpeg")
    assert loaded[1] in (_PNG_1X1, _JPEG_MIN)
    # Exactly one final avatar file remains and no temp files are left behind.
    t_dir = tmp_path / "storage" / "user-avatars" / "t-1"
    assert sorted(p.name for p in t_dir.iterdir()) in (["u-race.jpg"], ["u-race.png"])


def test_project_member_avatar_name_fallback_requires_unique_display_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-687：displayName 非唯一键，遗留成员行（user_id 为空或指向已删除用户）
    仅在租户内唯一同名用户时才允许按名字兜底挂头像；重名多重匹配必须回落随机头像。"""
    rt, client = _make_app(tmp_path, monkeypatch, require_auth=True)
    _login(client, "admin@admin.com", "123456")
    identity = rt.core.identity

    identity.create_role(
        RoleCreateRequest(name="普通成员", code="member", permissions=["project.view"])
    )
    twin_a = identity.invite_user(
        UserInviteRequest(
            email="twin-a@example.com",
            display_name="重名成员",
            role="member",
            initial_password="Password@123",
        )
    )
    twin_b = identity.invite_user(
        UserInviteRequest(
            email="twin-b@example.com",
            display_name="重名成员",
            role="member",
            initial_password="Password@123",
        )
    )
    solo = identity.invite_user(
        UserInviteRequest(
            email="solo@example.com",
            display_name="唯一成员",
            role="member",
            initial_password="Password@123",
        )
    )
    ghost = identity.invite_user(
        UserInviteRequest(
            email="ghost@example.com",
            display_name="重名成员",
            role="member",
            initial_password="Password@123",
        )
    )

    # twin_a 与 solo 上传自定义头像（管理员可代传）
    up_a = client.post(
        f"/api/v1/users/{twin_a.id}/avatar",
        files={"file": ("a.png", _PNG_1X1, "image/png")},
    )
    assert up_a.status_code == 200, up_a.text
    url_a = up_a.json()["avatarUrl"]
    up_solo = client.post(
        f"/api/v1/users/{solo.id}/avatar",
        files={"file": ("s.png", _PNG_1X1, "image/png")},
    )
    assert up_solo.status_code == 200, up_solo.text
    url_solo = up_solo.json()["avatarUrl"]

    # 跨租户同名用户不参与本租户兜底匹配
    identity._users["u-cross-tenant"] = {
        "id": "u-cross-tenant",
        "tenantId": "t-other",
        "email": "cross@other.com",
        "displayName": "跨租户同名",
        "role": "member",
        "orgId": "",
        "orgName": "",
        "status": "active",
        "presence": "离线",
        "lastActiveLabel": "刚刚",
        "passwordHash": identity._users[twin_b.id]["passwordHash"],
        "mfaEnabled": False,
        "mfaSecret": None,
        "recoveryCodes": [],
        "lastLoginAt": "",
        "avatarSeed": "cross-seed",
        "avatarRev": "rev-cross",
    }

    # 删除 ghost 后，成员行仍引用其 uid（遗留数据场景）
    assert client.delete(f"/api/v1/users/{ghost.id}").status_code == 200
    assert ghost.id not in identity._users

    created = client.post(
        "/api/v1/projects",
        json={
            "name": "头像兜底",
            "key": "avatar-fallback",
            "members": [{"name": "管理员", "systemRole": "管理员", "owner": True}],
        },
    )
    assert created.status_code == 200, created.text

    # 直接构造遗留成员行：写路径会做身份解析，无法产出空 uid / 已删除 uid 的数据
    identity._project_members["avatar-fallback"].extend(
        [
            ProjectMember(name="重名成员", user_id="", system_role="成员", owner=False),
            ProjectMember(name="重名成员", user_id=ghost.id, system_role="成员", owner=False),
            ProjectMember(name="唯一成员", user_id="", system_role="成员", owner=False),
            ProjectMember(name="查无此人", user_id="", system_role="成员", owner=False),
            ProjectMember(name="跨租户同名", user_id="", system_role="成员", owner=False),
            ProjectMember(name="重名成员", user_id=twin_a.id, system_role="成员", owner=False),
            ProjectMember(name="重名成员", user_id=twin_b.id, system_role="成员", owner=False),
        ]
    )

    resp = client.get("/api/v1/projects/avatar-fallback/members")
    assert resp.status_code == 200, resp.text
    items = resp.json()["items"]

    def _row(name: str, uid: str) -> dict[str, Any]:
        return next(m for m in items if m["name"] == name and m["userId"] == uid)

    # 重名多重匹配：空 uid 与已删除 uid 都不得挂 twin_a 的自定义头像
    for uid, seed in [("", "重名成员"), (ghost.id, ghost.id)]:
        row = _row("重名成员", uid)
        assert row["avatarUrl"] is None
        assert row["avatarSeed"] == seed
    # 租户内唯一同名：保留遗留兜底能力
    row = _row("唯一成员", "")
    assert row["avatarUrl"] == url_solo
    assert row["avatarSeed"] == solo.avatar_seed
    # 零匹配与跨租户同名：不挂头像
    for name in ("查无此人", "跨租户同名"):
        row = _row(name, "")
        assert row["avatarUrl"] is None
        assert row["avatarSeed"] == name
    # user_id 精确命中优先，不受同名歧义影响
    row = _row("重名成员", twin_a.id)
    assert row["avatarUrl"] == url_a
    assert row["avatarSeed"] == twin_a.avatar_seed
    row = _row("重名成员", twin_b.id)
    assert row["avatarUrl"] is None
    assert row["avatarSeed"] == twin_b.avatar_seed
