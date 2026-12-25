"""平台 API Key 管理（片 K-be）：创建校验、范围目录、令牌不能管令牌、列表隔离、创建者失效、节流、快照剔除。"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import pickle
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_contracts import (
    API_KEY_GRANTABLE_SCOPES,
    ApiKeyCreateRequest,
    ApiKeyRecord,
    ServiceError,
    load_permission_registry,
)
from wharttest_server import PlatformRuntime, create_app
from wharttest_server.asgi_client import AsgiTestClient
from wharttest_services import apikey_store
from wharttest_services.apikey_store import ApiKeyStore
from wharttest_services.identity import CoreIdentityService
from wharttest_services.persistence import (
    _SNAPSHOT_EXCLUDED_ATTRS,
    CORE_SCHEMA_DDL,
    DatabasePersistenceManager,
)

ADMIN_PASSWORD = "123456"


def _new_client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _login(client: AsyncClient, email: str, password: str) -> None:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


async def _invite(
    admin: AsyncClient, *, email: str, display_name: str, role: str, password: str
) -> str:
    root = next(
        o for o in (await admin.get("/api/v1/organizations")).json()["items"] if o.get("isRoot")
    )
    created = await admin.post(
        "/api/v1/users/invite",
        json={
            "email": email,
            "displayName": display_name,
            "role": role,
            "orgName": root["name"],
            "initialPassword": password,
        },
    )
    assert created.status_code == 200, created.text
    return str(created.json().get("id") or created.json().get("userId"))


async def _create_role(admin: AsyncClient, code: str, permissions: list[str]) -> None:
    created = await admin.post(
        "/api/v1/roles", json={"name": code, "code": code, "permissions": permissions}
    )
    assert created.status_code == 200, created.text


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# ----------------------------------------------------------------------
# 创建校验
# ----------------------------------------------------------------------


def test_create_api_key_validates_name_scopes_and_expiry() -> None:
    app = create_app()
    with AsgiTestClient(app) as client:
        # 默认：范围只有 project.view（不再带已废弃的 execution.run），有效期 90 天，名称去首尾空白
        default = client.post("/api/v1/api-keys", json={"name": "  nightly runner  "}).json()
        record = default["record"]
        assert record["name"] == "nightly runner"
        assert record["scopes"] == ["project.view"]
        created_at = datetime.fromisoformat(record["createdAt"])
        expires_at = datetime.fromisoformat(record["expiresAt"])
        assert timedelta(days=89) < expires_at - created_at <= timedelta(days=90)
        assert default["rawToken"].startswith("wtk_live_")
        assert record["prefix"] == default["rawToken"][:14] + "..."
        assert "keyHash" not in record

        for days in (1, 365):
            ok = client.post("/api/v1/api-keys", json={"name": f"d{days}", "expiresDays": days})
            assert ok.status_code == 200, ok.text

        for bad_name in ("", "   ", "x" * 65):
            resp = client.post("/api/v1/api-keys", json={"name": bad_name})
            assert (resp.status_code, resp.json()["code"]) == (400, "invalid_api_key_name")

        for days in (0, -1, 366):
            resp = client.post("/api/v1/api-keys", json={"name": "expiry", "expiresDays": days})
            assert (resp.status_code, resp.json()["code"]) == (400, "invalid_api_key_expiry")

        for scopes in (
            [],
            ["project.view", "project.view"],
            ["execution.run"],  # 已废弃的点
            ["*"],  # 不允许新创建
            ["user.manage"],  # 管理类权限不开放给令牌
            ["project.view", "not.a.point"],
        ):
            resp = client.post("/api/v1/api-keys", json={"name": "scopes", "scopes": scopes})
            assert (resp.status_code, resp.json()["code"]) == (400, "invalid_api_key_scopes"), (
                scopes
            )

        # 校验失败不产生任何密钥（夹具里的 ak-001 仍在）
        listed = client.get("/api/v1/api-keys").json()
        assert listed["total"] == 4
        assert {item["name"] for item in listed["items"]} == {
            "nightly runner",
            "d1",
            "d365",
            "GitLab CI 门禁流水线专用密钥",
        }


def test_api_key_limit_counts_only_active_unexpired_keys_per_user() -> None:
    identity = PlatformRuntime().core.identity
    identity._api_keys.clear()  # 夹具里的 ak-001 不参与计数
    identity._api_key_seq = 0
    for index in range(20):
        identity.create_api_key(ApiKeyCreateRequest(name=f"k{index}"))
    with pytest.raises(ServiceError) as limited:
        identity.create_api_key(ApiKeyCreateRequest(name="overflow"))
    assert (limited.value.code, limited.value.http_status) == ("api_key_limit_reached", 400)

    # 撤销一把就能再建
    identity.revoke_api_key("ak-002")
    extra = identity.create_api_key(ApiKeyCreateRequest(name="extra"))
    assert extra.record.status == "active"

    # 过期但状态尚未被改写的密钥不算「有效」
    stale = next(k for k in identity._api_keys.values() if k.name == "k3")
    stale.expires_at = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    identity.revoke_api_key(extra.record.id)
    again = identity.create_api_key(ApiKeyCreateRequest(name="after-expiry"))
    assert again.record.status == "active"


# ----------------------------------------------------------------------
# 权限点 / 范围目录 / 路由门槛
# ----------------------------------------------------------------------


def test_grantable_scopes_are_live_registry_points_and_served_by_the_catalog() -> None:
    by_point = {entry.point: entry for entry in load_permission_registry().permissions}
    assert len(set(API_KEY_GRANTABLE_SCOPES)) == len(API_KEY_GRANTABLE_SCOPES)
    assert "*" not in API_KEY_GRANTABLE_SCOPES
    assert "apikey.manage" not in API_KEY_GRANTABLE_SCOPES
    for point in API_KEY_GRANTABLE_SCOPES:
        assert point in by_point, point
        assert by_point[point].deprecated is False, point
    # 用户 / 组织 / 角色 / 插件 / 许可 / 通知 / 系统配置这类管理权限不开放给令牌
    for forbidden in (
        "user.manage",
        "org.manage",
        "role.manage",
        "plugin.manage",
        "notification.manage",
    ):
        assert forbidden not in API_KEY_GRANTABLE_SCOPES

    # API Key 各点已于 2026-12-23 退役（个人凭据登录即可）：注册表保留条目做数据兼容，但标
    # deprecated、移出角色权限树（menu: null），不再作为任何路由的门槛。
    for point in ("apikey.manage", "apikey.view", "apikey.create", "apikey.delete"):
        assert by_point[point].deprecated is True, point
        assert by_point[point].menu is None, point
    assert by_point["apikey.manage"].domain == "identity"

    app = create_app()
    with AsgiTestClient(app) as client:
        payload = client.get("/api/v1/api-keys/scopes").json()
        assert [row["point"] for row in payload["scopes"]] == list(API_KEY_GRANTABLE_SCOPES)
        for row in payload["scopes"]:
            assert set(row) == {"point", "domain", "menu"}
            assert (row["domain"], row["menu"]) == (
                by_point[row["point"]].domain,
                by_point[row["point"]].menu,
            )


def test_retired_apikey_points_never_publish_as_ui_capabilities() -> None:
    """apikey.* 与 apikey.manage 已退役（登录即可）：ui_capabilities 不再发布它们——
    '*' 分支不给，模拟存量角色（直接注入旧数据）持有也不给。"""
    svc = CoreIdentityService()
    admin_caps = set(svc.ui_capabilities())  # 默认管理员（'*' 分支）
    for point in ("apikey.manage", "apikey.view", "apikey.create", "apikey.delete"):
        assert point not in admin_caps, point

    # 存量角色数据里还留着旧点（保存 / 加载时才会被剥离）：内存态不再发布为能力位。
    svc._roles["legacy_holder"] = svc._roles["admin"].model_copy(
        update={
            "id": "legacy_holder",
            "code": "legacy_holder",
            "permissions": ["apikey.manage", "apikey.view", "project.view"],
        }
    )
    svc.current_role = "legacy_holder"
    caps = set(svc.ui_capabilities())
    for point in ("apikey.manage", "apikey.view", "apikey.create", "apikey.delete"):
        assert point not in caps, point
    assert "project.view" in caps  # 角色本身的正常能力位不受影响


async def test_management_routes_are_login_only() -> None:
    """API Key 是个人凭据：管理路由登录即可（apikey.* 已退役），普通项目角色也能全流程自管。"""
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as writer:
        await _login(admin, "admin@admin.com", ADMIN_PASSWORD)
        await _create_role(admin, "project_writer", ["project.view", "project.write"])
        await _invite(
            admin,
            email="writer@example.com",
            display_name="Writer",
            role="project_writer",
            password="WriterPass#2026",
        )
        await _login(writer, "writer@example.com", "WriterPass#2026")
        # 旧口径（要 apikey.*）不再存在：列表 / 目录 / 创建 / 撤销自己的密钥全链路可用
        listed = await writer.get("/api/v1/api-keys")
        assert listed.status_code == 200, listed.text
        catalog = await writer.get("/api/v1/api-keys/scopes")
        assert catalog.status_code == 200, catalog.text
        created = await writer.post("/api/v1/api-keys", json={"name": "writer-ci"})
        assert created.status_code == 200, created.text
        key_id = created.json()["record"]["id"]
        revoked = await writer.delete(f"/api/v1/api-keys/{key_id}")
        assert revoked.status_code == 200, revoked.text


async def test_non_admin_cannot_grant_scopes_they_lack() -> None:
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as bob:
        await _login(admin, "admin@admin.com", ADMIN_PASSWORD)
        await _create_role(admin, "plain_member", ["project.view"])
        await _invite(
            admin,
            email="bob@example.com",
            display_name="Bob",
            role="plain_member",
            password="BobPass#2026",
        )
        await _login(bob, "bob@example.com", "BobPass#2026")
        own = await bob.post(
            "/api/v1/api-keys", json={"name": "bob-ro", "scopes": ["project.view"]}
        )
        assert own.status_code == 200, own.text
        assert own.json()["record"]["scopes"] == ["project.view"]

        beyond = await bob.post(
            "/api/v1/api-keys", json={"name": "bob-rw", "scopes": ["project.view", "project.write"]}
        )
        assert (beyond.status_code, beyond.json()["code"]) == (403, "insufficient_privilege")

        # 目录接口登录即可，但实际授予仍受自身权限约束
        catalog = await bob.get("/api/v1/api-keys/scopes")
        assert catalog.status_code == 200


# ----------------------------------------------------------------------
# 令牌不能管令牌
# ----------------------------------------------------------------------


def test_api_key_cannot_manage_api_keys_even_with_legacy_wildcard() -> None:
    app = create_app()
    rt: PlatformRuntime = app.state.runtime
    with AsgiTestClient(app) as client:
        token = client.post("/api/v1/api-keys", json={"name": "ci"}).json()["rawToken"]
        # 旧数据：范围含 '*' 的令牌在请求校验里保留原语义（继承创建者全部权限）……
        legacy_raw = "wtk_live_legacy_wildcard_token"
        rt.core.identity._api_keys["ak-900"] = ApiKeyRecord(
            id="ak-900",
            tenant_id="t-1",
            name="legacy *",
            prefix="wtk_live_leg...",
            key_hash=hashlib.sha256(legacy_raw.encode("utf-8")).hexdigest(),
            scopes=["*"],
            created_by="u-admin",
            created_at="2026-10-01T00:00:00+00:00",
            expires_at="2099-10-01T00:00:00+00:00",
        )
        for raw in (token, legacy_raw):
            headers = _bearer(raw)
            assert client.get("/api/v1/projects", headers=headers).status_code == 200
            for method, path in (
                ("GET", "/api/v1/api-keys"),
                ("GET", "/api/v1/api-keys/scopes"),
                ("POST", "/api/v1/api-keys"),
                ("DELETE", "/api/v1/api-keys/ak-001"),
            ):
                resp = client.request(method, path, headers=headers, json={"name": "x"})
                assert (resp.status_code, resp.json()["code"]) == (
                    403,
                    "api_key_management_forbidden",
                ), (method, path)


# ----------------------------------------------------------------------
# 列表隔离 / 撤销
# ----------------------------------------------------------------------


async def test_list_and_revoke_are_isolated_per_creator() -> None:
    app = create_app(require_auth=True)
    async with (
        _new_client(app) as admin,
        _new_client(app) as alice,
        _new_client(app) as bob,
    ):
        await _login(admin, "admin@admin.com", ADMIN_PASSWORD)
        await _create_role(admin, "key_manager", ["project.view", "project.write"])
        for email, name in (("alice@example.com", "Alice"), ("bob@example.com", "Bob")):
            await _invite(
                admin,
                email=email,
                display_name=name,
                role="key_manager",
                password="MemberPass#2026",
            )
        await _login(alice, "alice@example.com", "MemberPass#2026")
        await _login(bob, "bob@example.com", "MemberPass#2026")

        async def _create(client: AsyncClient, name: str) -> str:
            resp = await client.post("/api/v1/api-keys", json={"name": name})
            assert resp.status_code == 200, resp.text
            return str(resp.json()["record"]["id"])

        alice_a, alice_b = await _create(alice, "alice-a"), await _create(alice, "alice-b")
        bob_key, admin_key = await _create(bob, "bob-key"), await _create(admin, "admin-key")
        admin_ids = {item["id"] for item in (await admin.get("/api/v1/api-keys")).json()["items"]}
        alice_ids = {item["id"] for item in (await alice.get("/api/v1/api-keys")).json()["items"]}
        bob_ids = {item["id"] for item in (await bob.get("/api/v1/api-keys")).json()["items"]}
        # API Key 是个人凭据：管理员也只看自己创建的（自己的 + 夹具里 ak-001 这把自己名下的）
        assert admin_ids == {admin_key, "ak-001"}
        assert alice_ids == {alice_a, alice_b}
        assert bob_ids == {bob_key}

        # 撤销别人的按 404（不泄露存在性），行不受影响；不存在的 id 同样 404
        for foreign in (bob_key, admin_key, "ak-001", "ak-999"):
            resp = await alice.delete(f"/api/v1/api-keys/{foreign}")
            assert (resp.status_code, resp.json()["code"]) == (404, "api_key_not_found"), foreign
        assert (await alice.delete(f"/api/v1/api-keys/{alice_a}")).json()["status"] == "revoked"
        # 撤销即删行：重复撤销没有可命中的行，同样 404
        again = await alice.delete(f"/api/v1/api-keys/{alice_a}")
        assert (again.status_code, again.json()["code"]) == (404, "api_key_not_found")
        # 管理员撤销别人的同样 404：个人凭据只有创建人能撤，越权尝试由写路由 deny 审计留痕
        for actor, foreign in ((admin, bob_key), (admin, alice_b)):
            resp = await actor.delete(f"/api/v1/api-keys/{foreign}")
            assert (resp.status_code, resp.json()["code"]) == (404, "api_key_not_found")
        # 被 404 挡下的密钥毫发无损：alice 只剩 alice-b，bob 的一把还在
        assert {item["id"] for item in (await alice.get("/api/v1/api-keys")).json()["items"]} == {alice_b}
        assert {item["id"] for item in (await bob.get("/api/v1/api-keys")).json()["items"]} == {bob_key}


async def test_cross_user_isolation_list_revoke_verify_and_tenant_boundary() -> None:
    """越权回归（双用户隔离）：A 建密钥后，B 看不见 / 撤不掉，A 的令牌不受 B 的越权尝试影响。

    越权 DELETE 落 deny 审计（与既有写路由失败审计同口径，actor 是发起者本人）；
    verify 与 scopes 端点只反映提交的令牌与全局范围目录，没有跨用户泄露面；跨租户密钥同样不可见、撤不了。
    """
    app = create_app(require_auth=True)
    rt: PlatformRuntime = app.state.runtime
    async with _new_client(app) as admin, _new_client(app) as user_a, _new_client(app) as user_b:
        await _login(admin, "admin@admin.com", ADMIN_PASSWORD)
        await _create_role(admin, "key_owner", ["project.view"])
        for email, name in (("owner-a@example.com", "OwnerA"), ("owner-b@example.com", "OwnerB")):
            await _invite(
                admin,
                email=email,
                display_name=name,
                role="key_owner",
                password="MemberPass#2026",
            )
        await _login(user_a, "owner-a@example.com", "MemberPass#2026")
        await _login(user_b, "owner-b@example.com", "MemberPass#2026")
        users = (await admin.get("/api/v1/users")).json()["items"]
        b_id = str(next(u for u in users if u["email"] == "owner-b@example.com")["id"])

        created = await user_a.post("/api/v1/api-keys", json={"name": "a-key"})
        assert created.status_code == 200, created.text
        key_id, raw_a = created.json()["record"]["id"], created.json()["rawToken"]
        own_b = await user_b.post("/api/v1/api-keys", json={"name": "b-key"})
        assert own_b.status_code == 200, own_b.text
        raw_b, own_b_id = own_b.json()["rawToken"], own_b.json()["record"]["id"]

        # 1) 列表隔离：B 只看到自己的，A 的密钥不在其中；管理员只看自己的（ak-001 + 自己刚建的）
        b_ids = {item["id"] for item in (await user_b.get("/api/v1/api-keys")).json()["items"]}
        assert b_ids == {own_b_id} and key_id not in b_ids
        admin_ids = {item["id"] for item in (await admin.get("/api/v1/api-keys")).json()["items"]}
        assert key_id not in admin_ids and own_b_id not in admin_ids

        # 2) 撤销归属：B 撤 A 的 → 404（不泄露存在性），A 的密钥仍在、令牌照常可用
        denied = await user_b.delete(f"/api/v1/api-keys/{key_id}")
        assert (denied.status_code, denied.json()["code"]) == (404, "api_key_not_found")
        assert {item["id"] for item in (await user_a.get("/api/v1/api-keys")).json()["items"]} == {key_id}
        assert (await user_b.get("/api/v1/projects", headers=_bearer(raw_a))).status_code == 200

        # 3) 越权尝试留痕：deny 审计里 actor 是发起者 B 本人，动作是这次 DELETE
        denies = rt.core.audit.query_events(decision="deny", page_size=100)["items"]
        hit = next(
            e
            for e in denies
            if e["actor"] == b_id and e["action"] == f"DELETE /api/v1/api-keys/{key_id}"
        )
        assert hit["decision"] == "deny" and hit["resource"] == f"/api/v1/api-keys/{key_id}"

        # 4) verify 只认提交的令牌：B 自己的有效密钥通过（响应只含这把的归属），缺令牌 401
        verified = await user_b.post("/api/v1/api-keys/verify", headers=_bearer(raw_b))
        assert verified.status_code == 200, verified.text
        assert verified.json()["apiKey"]["id"] == own_b_id
        assert verified.json()["apiKey"]["createdBy"] == b_id
        missing = await user_b.post("/api/v1/api-keys/verify")
        assert (missing.status_code, missing.json()["code"]) == (401, "invalid_api_key")
        # scopes 目录只回全局可授予点，不含任何密钥记录
        catalog = await user_b.get("/api/v1/api-keys/scopes")
        assert catalog.status_code == 200 and "items" not in catalog.json()

        # 5) 跨租户边界：别的租户里的密钥不可见、撤不了（不存在性都不泄露）
        identity = rt.core.identity
        identity._api_keys["ak-960"] = ApiKeyRecord(
            id="ak-960",
            tenant_id="t-9",
            name="foreign tenant",
            prefix="wtk_live_for...",
            key_hash=hashlib.sha256(b"wtk_live_foreign_tenant_token").hexdigest(),
            scopes=["project.view"],
            created_by="u-foreign",
            created_at="2026-10-01T00:00:00+00:00",
            expires_at="2099-10-01T00:00:00+00:00",
        )
        for client in (user_b, admin):
            listed = {item["id"] for item in (await client.get("/api/v1/api-keys")).json()["items"]}
            assert "ak-960" not in listed
            resp = await client.delete("/api/v1/api-keys/ak-960")
            assert (resp.status_code, resp.json()["code"]) == (404, "api_key_not_found")
        assert identity._api_keys["ak-960"].status == "active"  # 行没被动过


# ----------------------------------------------------------------------
# 撤销即删行（同 GitLab 令牌）：不留已撤销的行，令牌从此按「不存在」失败
# ----------------------------------------------------------------------


async def test_revoke_removes_the_key_and_the_token_stops_working() -> None:
    app = create_app(require_auth=True)
    async with _new_client(app) as alice, _new_client(app) as bearer:
        await _login(alice, "admin@admin.com", ADMIN_PASSWORD)
        created = (await alice.post("/api/v1/api-keys", json={"name": "to-revoke"})).json()
        key_id, raw = created["record"]["id"], created["rawToken"]
        assert (await bearer.get("/api/v1/projects", headers=_bearer(raw))).status_code == 200

        revoked = await alice.delete(f"/api/v1/api-keys/{key_id}")
        assert revoked.status_code == 200, revoked.text
        assert (revoked.json()["id"], revoked.json()["status"]) == (key_id, "revoked")

        # 行从列表里消失，令牌按「不存在」失败；再撤销一次同样 404
        assert key_id not in {item["id"] for item in (await alice.get("/api/v1/api-keys")).json()["items"]}
        gone = await bearer.get("/api/v1/projects", headers=_bearer(raw))
        assert (gone.status_code, gone.json()["code"]) == (401, "invalid_api_key")
        again = await alice.delete(f"/api/v1/api-keys/{key_id}")
        assert (again.status_code, again.json()["code"]) == (404, "api_key_not_found")


def test_revoking_an_expired_key_removes_it() -> None:
    identity = PlatformRuntime().core.identity
    created = identity.create_api_key(ApiKeyCreateRequest(name="stale"))
    key_id = created.record.id
    # 已过期但状态尚未改写：认证路径把它记成 expired
    identity._api_keys[key_id].expires_at = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    with pytest.raises(ServiceError) as expired:
        identity.verify_api_key(created.raw_token)
    assert expired.value.code == "api_key_expired"
    assert identity._api_keys[key_id].status == "expired"
    # 过期行照样能撤销，撤销即删行
    assert identity.revoke_api_key(key_id).status == "revoked"
    assert key_id not in identity._api_keys
    with pytest.raises(ServiceError) as missing:
        identity.revoke_api_key(key_id)
    assert (missing.value.code, missing.value.http_status) == ("api_key_not_found", 404)


def test_legacy_revoked_rows_are_never_listed() -> None:
    """旧版本留下的 revoked 墓碑行：认不了证，也不进列表；按 id 撤销它就是把这条墓碑清掉。"""
    app = create_app()
    rt: PlatformRuntime = app.state.runtime
    legacy_raw = "wtk_live_legacy_revoked_token"
    rt.core.identity._api_keys["ak-950"] = ApiKeyRecord(
        id="ak-950",
        tenant_id="t-1",
        name="legacy revoked",
        prefix="wtk_live_leg...",
        key_hash=hashlib.sha256(legacy_raw.encode("utf-8")).hexdigest(),
        scopes=["project.view"],
        created_by="u-admin",
        created_at="2026-10-01T00:00:00+00:00",
        expires_at="2099-10-01T00:00:00+00:00",
        status="revoked",
    )
    with AsgiTestClient(app) as client:
        # 列表接口不下发它，total 也不计它
        listed = client.get("/api/v1/api-keys").json()
        assert [item["id"] for item in listed["items"]] == ["ak-001"]
        assert listed["total"] == 1
        # 令牌照旧认不了
        verify = client.post("/api/v1/api-keys/verify", headers=_bearer(legacy_raw))
        assert (verify.status_code, verify.json()["code"]) == (401, "api_key_revoked")
        # 撤销它 = 清掉这条墓碑
        assert client.delete("/api/v1/api-keys/ak-950").json()["status"] == "revoked"
        assert "ak-950" not in rt.core.identity._api_keys
        assert (client.delete("/api/v1/api-keys/ak-950").status_code) == 404


# ----------------------------------------------------------------------
# 创建者失效
# ----------------------------------------------------------------------


async def test_api_key_is_invalid_once_creator_is_disabled_or_deleted() -> None:
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as carol, _new_client(app) as bearer:
        await _login(admin, "admin@admin.com", ADMIN_PASSWORD)
        await _create_role(admin, "key_manager", ["project.view"])
        carol_id = await _invite(
            admin,
            email="carol@example.com",
            display_name="Carol",
            role="key_manager",
            password="CarolPass#2026",
        )
        await _login(carol, "carol@example.com", "CarolPass#2026")
        own = await carol.post("/api/v1/api-keys", json={"name": "carol-ci"})
        assert own.status_code == 200, own.text
        assert own.json()["record"]["createdBy"] == carol_id
        own_headers = _bearer(own.json()["rawToken"])
        admin_token = (await admin.post("/api/v1/api-keys", json={"name": "admin-ci"})).json()[
            "rawToken"
        ]
        assert (await bearer.get("/api/v1/projects", headers=own_headers)).status_code == 200

        # 停用创建者 → 401 user_disabled（不再回落成管理员）
        assert (
            await admin.put(f"/api/v1/users/{carol_id}", json={"status": "disabled"})
        ).status_code == 200
        denied = await bearer.get("/api/v1/projects", headers=own_headers)
        assert (denied.status_code, denied.json()["code"]) == (401, "user_disabled")
        # WHTEST-1090：公开校验端点与真实请求认证同一结论——创建者停用后校验也判失效，不再误报 200。
        verify_disabled = await bearer.post("/api/v1/api-keys/verify", headers=own_headers)
        assert (verify_disabled.status_code, verify_disabled.json()["code"]) == (
            401,
            "user_disabled",
        )
        # 别人的令牌不受影响
        assert (
            await bearer.get("/api/v1/projects", headers=_bearer(admin_token))
        ).status_code == 200

        # 重新启用 → 恢复（校验端点同样恢复 200）
        assert (
            await admin.put(f"/api/v1/users/{carol_id}", json={"status": "active"})
        ).status_code == 200
        assert (await bearer.get("/api/v1/projects", headers=own_headers)).status_code == 200
        assert (
            await bearer.post("/api/v1/api-keys/verify", headers=own_headers)
        ).status_code == 200

        # 删除创建者 → 401 invalid_api_key；其签发的密钥行一并清理（WHTEST-1090 附带孤儿行）
        deleted = await admin.delete(f"/api/v1/users/{carol_id}")
        assert deleted.status_code == 200, deleted.text
        gone = await bearer.get("/api/v1/projects", headers=own_headers)
        assert (gone.status_code, gone.json()["code"]) == (401, "invalid_api_key")
        verify_gone = await bearer.post("/api/v1/api-keys/verify", headers=own_headers)
        assert (verify_gone.status_code, verify_gone.json()["code"]) == (401, "invalid_api_key")
        assert carol_id not in {
            k.created_by for k in app.state.runtime.core.identity._api_keys.values()
        }
        assert (
            await bearer.get("/api/v1/projects", headers=_bearer(admin_token))
        ).status_code == 200


# ----------------------------------------------------------------------
# 节流 / 操作日志 / 快照
# ----------------------------------------------------------------------


def test_last_used_at_write_is_throttled(monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app()
    identity = app.state.runtime.core.identity
    calls: list[str] = []
    original = identity._api_key_store.touch_last_used

    def _counting_touch(key_id: str, stamp: str) -> None:
        calls.append(stamp)
        original(key_id, stamp)

    monkeypatch.setattr(identity._api_key_store, "touch_last_used", _counting_touch)
    with AsgiTestClient(app) as client:
        token = client.post("/api/v1/api-keys", json={"name": "ci"}).json()["rawToken"]
        headers = _bearer(token)
        stamps = [
            client.post("/api/v1/api-keys/verify", headers=headers).json()["apiKey"]["lastUsedAt"]
            for _ in range(3)
        ]
        assert len(set(stamps)) == 1 and stamps[0] is not None
        assert calls == stamps[:1]
        listed = client.get("/api/v1/api-keys").json()["items"]
        assert next(item for item in listed if item["name"] == "ci")["lastUsedAt"] == stamps[0]

        # 窗口归零后下一次使用才会再写一次
        identity.API_KEY_LAST_USED_WRITE_INTERVAL = timedelta(0)
        again = client.post("/api/v1/api-keys/verify", headers=headers).json()["apiKey"][
            "lastUsedAt"
        ]
        assert len(calls) == 2 and again == calls[1]


def test_raw_token_never_reaches_the_operation_log() -> None:
    app = create_app()
    with AsgiTestClient(app) as client:
        created = client.post(
            "/api/v1/api-keys", json={"name": "logged", "scopes": ["project.view"]}
        )
        assert created.status_code == 200
        token = created.json()["rawToken"]
        assert client.post("/api/v1/api-keys/verify", headers=_bearer(token)).status_code == 200
        assert (
            client.delete(f"/api/v1/api-keys/{created.json()['record']['id']}").status_code == 200
        )
        rows = client.get("/api/v1/security/oplogs", params={"page_size": 100}).json()["items"]
        details = [str(row.get("detail") or "") for row in rows]
        assert all(token not in d for d in details)
        # 创建请求体（名称 / 范围 / 有效期）照常入审计，响应里的明文从不入库
        create_row = next(row for row in rows if row["action"] == "POST /api/v1/api-keys")
        body = json.loads(create_row["detail"])["request"]
        assert body == {"name": "logged", "scopes": ["project.view"]}


def test_api_keys_never_enter_the_pickle_snapshot() -> None:
    rt = PlatformRuntime()
    identity = rt.core.identity
    created = identity.create_api_key(ApiKeyCreateRequest(name="pickled"))
    assert identity.api_keys_need_io is False

    # 句柄在 __slots__ 里、不在 vars() 中；identity 作为 L1 快照服务还须能被直接 pickle：
    # 句柄还原为未绑定的新实例，锁、活连接与含库密码的 DSN 都不随对象走（AGENTS.md §3.6）。
    restored_store = pickle.loads(pickle.dumps(identity._api_key_store))
    assert restored_store.memory_only is True and restored_store.needs_io is False
    assert "_api_key_store" not in vars(identity)
    assert len(pickle.dumps(dict(vars(identity)))) > 0
    restored_identity = pickle.loads(pickle.dumps(identity))
    assert restored_identity._api_key_store is not identity._api_key_store
    assert restored_identity._api_key_store.memory_only is True

    captured: list[tuple[str, Any]] = []
    fake_conn = SimpleNamespace(execute=lambda sql, params=(): captured.append((sql, params)) or [])
    DatabasePersistenceManager(database_url=":memory:")._save_all(
        fake_conn, rt, "t-1", "2026-11-29T00:00:00+00:00"
    )
    namespace_params = [params for sql, params in captured if "core_domain_snapshots" in sql]
    blobs = {params[0]: pickle.loads(params[2]) for params in namespace_params}
    assert set(blobs) >= {"identity", "__runtime__"}
    for excluded in ("_api_keys", "_api_key_seq", "_api_keys_loaded"):
        assert excluded not in blobs["identity"]
        assert excluded in _SNAPSHOT_EXCLUDED_ATTRS
    assert created.record.id in identity._api_keys  # 运行期索引仍在


def test_store_fails_closed_with_503_when_postgres_is_unreachable() -> None:
    store = ApiKeyStore()
    assert store.memory_only is True and store.needs_io is False
    assert (
        store.insert(
            ApiKeyRecord(
                id="ak-1",
                tenant_id="t-1",
                name="x",
                prefix="p",
                key_hash="h",
                created_by="u",
                created_at="",
                expires_at="",
            )
        )
        is True  # 内存模式：no-op，字典就是存储
    )
    assert store.list_ids() == [] and store.find_by_hash("h") is None
    assert store.get("ak-1") is None and store.list_for("t-1") == []

    store.bind_persistence(
        SimpleNamespace(dsn="postgresql://127.0.0.1:1/unreachable", memory_only=False)
    )
    assert store.needs_io is True and store.memory_only is False
    with pytest.raises(ServiceError) as unavailable:
        store.list_ids()
    assert (unavailable.value.code, unavailable.value.http_status) == (
        "api_key_store_unavailable",
        503,
    )
    # 退避窗口内直接 503，不再重试连接
    with pytest.raises(ServiceError) as backed_off:
        store.insert(
            ApiKeyRecord(
                id="ak-2",
                tenant_id="t-1",
                name="x",
                prefix="p",
                key_hash="h2",
                created_by="u",
                created_at="",
                expires_at="",
            )
        )
    assert backed_off.value.code == "api_key_store_unavailable"
    # 删除同样 fail-closed：退避窗口内直接 503，不再重试连接
    with pytest.raises(ServiceError) as delete_backed_off:
        store.delete("ak-1")
    assert delete_backed_off.value.code == "api_key_store_unavailable"
    store.close()


def test_control_characters_in_name_or_id_are_rejected_in_memory_mode_too() -> None:
    """与 PG 模式同口径：名称含控制字符 → 400，id 含控制字符 → 404；存储的内存模式保持 no-op。"""
    identity = PlatformRuntime().core.identity
    for bad in ("bad\x00name", "a\nb", "tab\there"):
        with pytest.raises(ServiceError) as rejected:
            identity.create_api_key(ApiKeyCreateRequest(name=bad))
        assert (rejected.value.code, rejected.value.http_status) == ("invalid_api_key_name", 400)
    with pytest.raises(ServiceError) as missing:
        identity.revoke_api_key("ak-001\x00")
    assert (missing.value.code, missing.value.http_status) == ("api_key_not_found", 404)
    assert identity._api_keys["ak-001"].status == "active"  # 没被碰到
    store = identity._api_key_store
    assert store.import_legacy([]) == []
    assert store.align_id_sequence(99) is None  # 内存模式下序号就是进程内自增，不碰连接
    assert store.update_status("ak-001", "expired", only_if="active") is True
    assert identity._api_keys["ak-001"].status == "active"  # 内存模式下字典才是存储，store 不改它


def test_migration_0012_is_an_alignment_node_on_the_chain() -> None:
    """密钥 id 序号 SEQUENCE 的对齐节点：接在 0011_project_change_docs 之后，同样复用同一份 DDL。"""
    root = next(
        parent
        for parent in Path(apikey_store.__file__).resolve().parents
        if (parent / "migrations").is_dir()
    )

    def load(name: str) -> Any:
        path = root / "migrations" / "versions" / f"{name}.py"
        assert path.is_file(), path
        spec = importlib.util.spec_from_file_location(f"migration_{name}", path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    migration = load("0012_api_key_id_sequence")
    previous = load("0011_project_change_docs")
    assert migration.revision == "0012_api_key_id_sequence"
    assert migration.down_revision == previous.revision == "0011_project_change_docs"
    assert migration.upgrade_sql() is CORE_SCHEMA_DDL
    assert "CREATE SEQUENCE IF NOT EXISTS core_api_keys_id_seq" in CORE_SCHEMA_DDL


def _pg_error(fields: str) -> RuntimeError:
    """pg_driver 查询错误的形状：固定前缀 + ErrorResponse 字段按 " | " 拼接（severity | severity | SQLSTATE | …）。"""
    return RuntimeError(f"PostgreSQL query error: {fields}")


def _encode_error() -> UnicodeEncodeError:
    return UnicodeEncodeError("utf-8", "\ud800", 0, 1, "surrogates not allowed")


@pytest.mark.parametrize(
    ("make", "skipped"),
    [
        # PG 对这一行的数据级拒绝（SQLSTATE 22 / 23 类）：只跳过这一行
        pytest.param(
            partial(
                _pg_error,
                "ERROR | ERROR | 23502 | null value in column \"expires_at\" violates not-null constraint "
                "| Detail: Failing row contains (ak-900, t-1). | heaptuple.c",
            ),
            True,
            id="23-null-value",
        ),
        # Detail 回显了行数据、里面带着别的 SQLSTATE 的样子：按位置取第 3 个字段，不被带偏
        pytest.param(
            partial(
                _pg_error,
                'ERROR | ERROR | 22021 | invalid byte sequence for encoding "UTF8" | Detail: bad| 57014 |name '
                "| mbverifylen.c",
            ),
            True,
            id="22-detail-echoes-another-sqlstate",
        ),
        # 进 SQL 前就被拒的客户端数据错误：同样是这一行自己的问题
        pytest.param(_encode_error, True, id="client-side-encode-error"),
        # 瞬态 / 实例级 / 配置级：都不是这一行的问题，必须原样抛出、下次重试
        pytest.param(
            partial(
                _pg_error,
                "ERROR | ERROR | 57014 | canceling statement due to statement timeout | postgres.c | 3394 "
                "| ProcessInterrupts",
            ),
            False,
            id="57014-statement-timeout",
        ),
        pytest.param(
            partial(
                _pg_error,
                "ERROR | ERROR | 40P01 | deadlock detected | Process 123 waits for ShareLock on transaction "
                "456; blocked by process 789. | See server log for query details. | deadlock.c",
            ),
            False,
            id="40P01-deadlock",
        ),
        pytest.param(
            partial(
                _pg_error,
                "ERROR | ERROR | 40001 | could not serialize access due to concurrent update | heapam.c",
            ),
            False,
            id="40001-serialization-failure",
        ),
        pytest.param(
            partial(
                _pg_error,
                "FATAL | FATAL | 57P05 | terminating connection due to idle-session timeout | postgres.c",
            ),
            False,
            id="57P05-session-recycled",
        ),
        pytest.param(
            partial(
                _pg_error,
                'ERROR | ERROR | 42P01 | relation "core_api_keys" does not exist | parse_relation.c',
            ),
            False,
            id="42P01-table-missing",
        ),
        pytest.param(
            partial(
                _pg_error,
                "ERROR | ERROR | 42501 | permission denied for table core_api_keys | acl.h",
            ),
            False,
            id="42501-permission-denied",
        ),
        pytest.param(
            partial(_pg_error, "ERROR | ERROR | XX000 | unexpected internal error | elog.c"),
            False,
            id="XX000-internal-error",
        ),
        pytest.param(partial(ConnectionError, "simulated outage"), False, id="connection-error"),
        pytest.param(partial(TimeoutError, "timed out"), False, id="timeout-error"),
        pytest.param(partial(TypeError, "'NoneType' object is not subscriptable"), False, id="driver-bug"),
    ],
)
def test_legacy_import_skips_only_this_rows_own_data_errors(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    make: Callable[[], BaseException],
    skipped: bool,
) -> None:
    """旧快照导入的跳过判定是白名单：只有 PG 按数据级拒绝（22 / 23 类）与进 SQL 前的 ValueError 算这一行的
    数据问题。其余任何失败——57014 / 40P01 / 40001 这类瞬态查询错误、57P05 会话被回收、表缺失、权限不足、
    连接类故障、驱动异常——都要原样抛出（503、不标记已加载）；当成坏行跳过会让有效密钥静默丢失且不再重试。"""
    raised = make()
    store = ApiKeyStore()
    store.bind_persistence(
        SimpleNamespace(dsn="postgresql://127.0.0.1:1/unreachable", memory_only=False)
    )

    def run_failing(op: Any, *, retry: bool = True) -> Any:
        raise raised

    monkeypatch.setattr(store, "_run_locked", run_failing)
    record = ApiKeyRecord(
        id="ak-900",
        tenant_id="t-1",
        name="legacy",
        prefix="p",
        key_hash="h",
        created_by="u",
        created_at="",
        expires_at="",
    )
    with caplog.at_level(logging.WARNING, logger="wharttest.identity.apikeys"):
        if skipped:
            assert store.import_legacy([record]) == ["ak-900"]
            assert any("ak-900" in r.getMessage() for r in caplog.records)  # 作为坏行告警
        else:
            with pytest.raises(ServiceError) as unavailable:
                store.import_legacy([record])
            assert (unavailable.value.code, unavailable.value.http_status) == (
                "api_key_store_unavailable",
                503,
            )
            assert unavailable.value.__cause__ is raised
            assert not any("ak-900" in r.getMessage() for r in caplog.records)  # 没被当成坏行告警
    store.close()


def test_legacy_import_skips_row_rejected_before_the_wire() -> None:
    """进 SQL 之前就被拒的值（NUL）：是这一行自己的数据问题，照旧只跳过这一行，不碰连接。"""
    store = ApiKeyStore()
    store.bind_persistence(
        SimpleNamespace(dsn="postgresql://127.0.0.1:1/unreachable", memory_only=False)
    )

    def run_never_reached(op: Any, *, retry: bool = True) -> Any:
        raise AssertionError("NUL 不该进到 SQL 这一步")

    store._run_locked = run_never_reached  # type: ignore[method-assign]
    bad = ApiKeyRecord(
        id="ak-901",
        tenant_id="t-1",
        name="bad\x00name",
        prefix="p",
        key_hash="h2",
        created_by="u",
        created_at="",
        expires_at="",
    )
    assert store.import_legacy([bad]) == ["ak-901"]
    store.close()
