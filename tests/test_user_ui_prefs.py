"""用户级 UI 偏好（core_user_ui_prefs / /api/v1/me/ui-prefs）：按账号持久化侧栏菜单顺序等服务端行为。

覆盖：服务层读写与 (tenant, user) 隔离、键与值校验、绑定持久化的三种模式（内存 / 未就绪 503 / PG 不可达）、
路由的登录即可读写本人偏好、账号间互不可见。
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from wharttest_contracts import ServiceError
from wharttest_server.app import create_app
from wharttest_services.user_prefs import (
    MAX_PREF_VALUE_BYTES,
    CoreUserUiPrefsService,
    InMemoryUserUiPrefsStore,
    PgUserUiPrefsStore,
    UserPrefsStoreUnavailable,
)

ADMIN_EMAIL = "admin@admin.com"
ADMIN_PWD = "123456"
INVITE_PWD = "PrefUser@2026"

NAV_ORDER_VALUE: dict[str, Any] = {
    "platform": ["chat", "plugins", "settings"],
    "platformItems": {"chat": ["langgraph-chat"]},
}


def test_service_roundtrip_and_tenant_user_isolation() -> None:
    svc = CoreUserUiPrefsService()

    asyncio.run(svc.put_pref_async("t-1", "u-admin", "nav-order", NAV_ORDER_VALUE))

    got = asyncio.run(svc.get_pref_async("t-1", "u-admin", "nav-order"))
    assert got is not None
    assert json.loads(got) == NAV_ORDER_VALUE

    # 其他用户 / 其他租户读不到：严格按 (tenant_id, user_id) 隔离
    assert asyncio.run(svc.get_pref_async("t-1", "u-other", "nav-order")) is None
    assert asyncio.run(svc.get_pref_async("t-2", "u-admin", "nav-order")) is None

    # 覆盖写：同一键更新为最新值
    asyncio.run(svc.put_pref_async("t-1", "u-admin", "nav-order", {"platform": ["settings"]}))
    assert json.loads(asyncio.run(svc.get_pref_async("t-1", "u-admin", "nav-order") or "")) == {
        "platform": ["settings"]
    }

    # reset 清空当前存储
    svc.reset()
    assert asyncio.run(svc.get_pref_async("t-1", "u-admin", "nav-order")) is None


def test_service_validates_key_and_value() -> None:
    svc = CoreUserUiPrefsService()

    for bad_key in ("", "Nav", "1abc", "a/b", "a b", "k" * 65, "键"):
        with pytest.raises(ServiceError) as exc:
            asyncio.run(svc.put_pref_async("t-1", "u-admin", bad_key, {"a": 1}))
        assert exc.value.code == "invalid_pref_key"
        assert exc.value.http_status == 400

    # 合法键形如 nav-order / nav.width_2
    asyncio.run(svc.put_pref_async("t-1", "u-admin", "nav-order", NAV_ORDER_VALUE))
    asyncio.run(svc.put_pref_async("t-1", "u-admin", "nav.width_2", "x"))

    with pytest.raises(ServiceError) as exc_big:
        asyncio.run(
            svc.put_pref_async("t-1", "u-admin", "nav-order", "x" * (MAX_PREF_VALUE_BYTES + 1))
        )
    assert exc_big.value.code == "pref_value_too_large"
    assert exc_big.value.http_status == 400

    # 中文字符按 UTF-8 字节数计（3 字节 / 字符）
    with pytest.raises(ServiceError) as exc_utf8:
        asyncio.run(svc.put_pref_async("t-1", "u-admin", "nav-order", "字" * 6000))
    assert exc_utf8.value.code == "pref_value_too_large"

    with pytest.raises(ServiceError) as exc_json:
        asyncio.run(svc.put_pref_async("t-1", "u-admin", "nav-order", object()))
    assert exc_json.value.code == "invalid_pref_value"
    assert exc_json.value.http_status == 400

    # GET 同样校验键
    with pytest.raises(ServiceError) as exc_get:
        asyncio.run(svc.get_pref_async("t-1", "u-admin", "BAD"))
    assert exc_get.value.code == "invalid_pref_key"


def test_bind_persistence_modes_fail_closed() -> None:
    svc = CoreUserUiPrefsService()

    # 显式内存模式：绑定后用内存存储，读写照常
    svc.bind_persistence(SimpleNamespace(memory_only=True, dsn=None, error=None))
    asyncio.run(svc.put_pref_async("t-1", "u-admin", "nav-order", NAV_ORDER_VALUE))
    assert asyncio.run(svc.get_pref_async("t-1", "u-admin", "nav-order")) is not None

    # 配置了 PG 但启动期未就绪（无 dsn、有 error）：fail-closed 503，绝不静默回内存
    svc.bind_persistence(SimpleNamespace(memory_only=False, dsn=None, error="连接超时"))
    with pytest.raises(ServiceError) as exc_unready:
        asyncio.run(svc.get_pref_async("t-1", "u-admin", "nav-order"))
    assert exc_unready.value.code == "user_prefs_store_unavailable"
    assert exc_unready.value.http_status == 503
    assert "连接超时" in exc_unready.value.message

    # PG 存储连不上（坏 DSN）：抛 UserPrefsStoreUnavailable，被服务包成 503
    pg = PgUserUiPrefsStore("postgresql://bad:bad@127.0.0.1:1/nonexistent", connect_timeout=0.2)
    with pytest.raises(UserPrefsStoreUnavailable):
        pg.get_pref("t-1", "u-admin", "nav-order")
    svc.bind_persistence(
        SimpleNamespace(memory_only=False, dsn="postgresql://bad:bad@127.0.0.1:1/nonexistent", error=None)
    )
    with pytest.raises(ServiceError) as exc_pg:
        asyncio.run(svc.get_pref_async("t-1", "u-admin", "nav-order"))
    assert exc_pg.value.code == "user_prefs_store_unavailable"
    assert exc_pg.value.http_status == 503


def _new_client(app: Any) -> TestClient:
    return TestClient(app)


def _login(client: TestClient, email: str, password: str) -> dict[str, Any]:
    resp = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _invite_user(admin: TestClient, email: str) -> dict[str, Any]:
    resp = admin.post(
        "/api/v1/users/invite",
        json={
            "email": email,
            "displayName": email.split("@")[0],
            "role": "admin",
            "initialPassword": INVITE_PWD,
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_routes_read_write_own_pref_only() -> None:
    app = create_app(database_url=":memory:", require_auth=True)
    admin = _new_client(app)
    _login(admin, ADMIN_EMAIL, ADMIN_PWD)

    # 未登录（另一个客户端）直接读：401 / 403，绝不匿名放行
    anon = _new_client(app)
    anon_resp = anon.get("/api/v1/me/ui-prefs/nav-order")
    assert anon_resp.status_code in (401, 403)

    # 管理员写自己的 nav-order，读回一致（JSON 原样解析）
    resp = admin.put("/api/v1/me/ui-prefs/nav-order", json={"value": NAV_ORDER_VALUE})
    assert resp.status_code == 200, resp.text
    got = admin.get("/api/v1/me/ui-prefs/nav-order")
    assert got.status_code == 200
    assert got.json() == {"key": "nav-order", "value": NAV_ORDER_VALUE}

    # 没有写过的键回 null
    assert admin.get("/api/v1/me/ui-prefs/nav-widths").json() == {
        "key": "nav-widths",
        "value": None,
    }

    # 另一个账号读写互不可见：B 没有值 → null；B 写自己的 → A 的不受影响
    _invite_user(admin, "pref-user-b@example.com")
    user_b = _new_client(app)
    _login(user_b, "pref-user-b@example.com", INVITE_PWD)
    assert user_b.get("/api/v1/me/ui-prefs/nav-order").json()["value"] is None
    b_value = {"platform": ["settings", "chat"]}
    resp_b = user_b.put("/api/v1/me/ui-prefs/nav-order", json={"value": b_value})
    assert resp_b.status_code == 200, resp.text
    assert user_b.get("/api/v1/me/ui-prefs/nav-order").json()["value"] == b_value
    assert admin.get("/api/v1/me/ui-prefs/nav-order").json()["value"] == NAV_ORDER_VALUE

    # 校验错误走统一 ServiceError：非法键 400、缺 value 字段 400、超限 400
    assert admin.put("/api/v1/me/ui-prefs/BadKey", json={"value": {}}).status_code == 400
    assert admin.put("/api/v1/me/ui-prefs/nav-order", json={"noValue": 1}).status_code == 400
    big = admin.put(
        "/api/v1/me/ui-prefs/nav-order",
        json={"value": "x" * (MAX_PREF_VALUE_BYTES + 1)},
    )
    assert big.status_code == 400


def test_appearance_prefs_are_per_account_and_independent_of_system_config() -> None:
    """外观与语言（偏好键 appearance）按账号存：一个人切换主题 / 语言只写进自己的偏好，
    另一个账号读不到；管理员改全局系统配置（含通知文案的平台语言）也不会改任何人的个人外观。"""
    app = create_app(database_url=":memory:", require_auth=True)
    admin = _new_client(app)
    _login(admin, ADMIN_EMAIL, ADMIN_PWD)
    _invite_user(admin, "pref-appearance-b@example.com")
    user_b = _new_client(app)
    _login(user_b, "pref-appearance-b@example.com", INVITE_PWD)
    path = "/api/v1/me/ui-prefs/appearance"

    dark = {"theme": "dark", "language": "en", "density": "compact", "dateFormat": "YYYY-MM-DD HH:mm"}
    resp = admin.put(path, json={"value": dark})
    assert resp.status_code == 200, resp.text
    assert admin.get(path).json()["value"] == dark
    assert user_b.get(path).json()["value"] is None

    assert admin.put("/api/v1/system/config", json={"theme": "light", "language": "English"}).status_code == 200
    assert admin.get(path).json()["value"] == dark
    assert user_b.get(path).json()["value"] is None

    light = {"theme": "light", "language": "zh", "density": "comfortable", "dateFormat": "YYYY-MM-DD"}
    assert user_b.put(path, json={"value": light}).status_code == 200
    assert user_b.get(path).json()["value"] == light
    assert admin.get(path).json()["value"] == dark


def test_put_ui_pref_persists_audit_only_never_full_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    """WHTEST-1623：ui-prefs PUT 是高频界面写路径（拖拽每次落位一笔），写请求照常记审计事件
    （只靠快照落库），但成功后只落 audit 命名空间、不整份落 L1 快照；GET 不触发任何落盘。"""
    app = create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime
    admin = _new_client(app)
    _login(admin, ADMIN_EMAIL, ADMIN_PWD)

    persist_calls: list[str | None] = []

    async def _spy_persist(*, only: str | None = None) -> None:
        persist_calls.append(only)

    monkeypatch.setattr(rt, "persist_state_async", _spy_persist)

    resp = admin.put("/api/v1/me/ui-prefs/nav-order", json={"value": NAV_ORDER_VALUE})
    assert resp.status_code == 200, resp.text
    assert persist_calls == ["audit"], persist_calls

    persist_calls.clear()
    assert admin.get("/api/v1/me/ui-prefs/nav-order").status_code == 200
    assert persist_calls == []


def test_in_memory_store_semantics() -> None:
    store = InMemoryUserUiPrefsStore()
    assert store.get_pref("t-1", "u-admin", "nav-order") is None
    store.put_pref("t-1", "u-admin", "nav-order", "{}", "2026-12-16T00:00:00+00:00")
    assert store.get_pref("t-1", "u-admin", "nav-order") == "{}"
    assert store.get_pref("t-1", "u-other", "nav-order") is None
    store.reset()
    assert store.get_pref("t-1", "u-admin", "nav-order") is None
