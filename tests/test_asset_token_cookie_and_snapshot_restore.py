"""切片 B 回归：插件资产令牌 401 不得误清会话 Cookie + 快照恢复的逐条兜底。

缺陷 1：插件资产令牌（30–60 分钟有效）过期 / 被篡改时，鉴权中间件的统一 401 分支
会顺手写下 ``Set-Cookie: wharttest_session=; Max-Age=0``，把用户正常登录的会话一起
销毁 —— 长时间挂机的插件 iframe 或旧链接会把用户登出。资产令牌与 Cookie 会话是两条
独立的凭证链路，令牌校验失败只应让这一次资源请求 401。

缺陷 2：快照恢复（tenant/project 界面补丁、已保存的 .lic、插件迁移历史）没有异常兜底，
一条脏记录就会让服务启动即挂。这里直接单测拆分后的恢复函数，并用假连接跑一遍
``load_into_runtime``，确认脏快照不再中断启动。
"""

from __future__ import annotations

import logging
import pickle
from types import SimpleNamespace
from typing import Any

import pytest
from wharttest_licensing import LicClaims, LicenseError, PluginLicenseClaim, build_lic_file
from wharttest_server.app import create_app
from wharttest_server.asgi_client import AsgiTestClient
from wharttest_server.runtime import PlatformRuntime
from wharttest_services.persistence import (
    DatabasePersistenceManager,
    _guarded_restore,
    _restore_license_blobs,
    _restore_migration_ledger,
    _restore_project_patches,
    _restore_tenant_patches,
    _verify_default_license_blob,
)

ADMIN_EMAIL = "admin@admin.com"
ADMIN_PASSWORD = "123456"
ASSET_URL = "/api/v1/plugin-assets/s/bogus-token/com.demo.x/1.0.0/index.html"


def _session_cookie(login_body: dict[str, Any]) -> str:
    session_id = login_body["session"]["sessionId"]
    assert session_id
    return f"wharttest_session={session_id}"


def test_expired_asset_token_keeps_session_cookie() -> None:
    """资产令牌无效 → 401 invalid_asset_token，且不下发清空会话的 Set-Cookie。"""
    rt = PlatformRuntime()
    with AsgiTestClient(create_app(rt)) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD, "rememberMe": True},
        )
        assert login.status_code == 200
        cookie = _session_cookie(login.json())
        assert cookie in login.headers.get("set-cookie", "")

        # 会话 Cookie 本身有效：/api/v1/auth/me 能拿到当前登录用户
        me = client.get("/api/v1/auth/me", headers={"cookie": cookie})
        assert me.status_code == 200
        assert me.json()["userId"] == "u-admin"

        # 资产令牌无效（过期 / 篡改 / 路径段缺失）：只让这次资源请求失败
        asset = client.get(ASSET_URL, headers={"cookie": cookie})
        assert asset.status_code == 401
        assert asset.json()["code"] == "invalid_asset_token"
        set_cookie = asset.headers.get("set-cookie", "")
        assert "Max-Age=0" not in set_cookie
        assert "wharttest_session=;" not in set_cookie
        assert not (set_cookie.startswith("wharttest_session=;") or set_cookie.startswith("wharttest_session= "))

        # 用户的会话仍然可用：资产令牌 401 没有把登录态一起销毁
        still_me = client.get("/api/v1/auth/me", headers={"cookie": cookie})
        assert still_me.status_code == 200
        assert still_me.json()["userId"] == "u-admin"


def test_invalid_session_cookie_still_cleared() -> None:
    """原行为不变：Cookie 会话本身失效时仍然 401 + 清空会话 Cookie。"""
    rt = PlatformRuntime()
    with AsgiTestClient(create_app(rt)) as client:
        resp = client.get(
            "/api/v1/plugins",
            headers={"cookie": "wharttest_session=does-not-exist"},
        )
        assert resp.status_code == 401
        assert resp.json()["code"] == "session_invalid"
        set_cookie = resp.headers.get("set-cookie", "")
        assert set_cookie.startswith("wharttest_session=;")
        assert "Max-Age=0" in set_cookie


def test_restore_tenant_patches_skips_dirty_entries() -> None:
    """脏的租户界面补丁只跳过，合法条目照常还原。"""
    restored = _restore_tenant_patches(
        {
            "t-1": {"config": {"nav": "compact"}, "disabled": False},
            "t-2": {"insert": 123},  # 形状非法：insert 必须是列表
            "t-3": "not-a-patch",
            "t-4": None,
        }
    )
    assert set(restored) == {"t-1"}
    assert restored["t-1"].config == {"nav": "compact"}
    assert _restore_tenant_patches({"t-1": {"config": 5}}) == {}
    assert _restore_tenant_patches("not-a-dict") == {}


def test_restore_project_patches_skips_dirty_entries() -> None:
    """项目界面补丁：非法形状 / 非法值逐条跳过，合法条目照常还原。"""
    restored = _restore_project_patches(
        [
            ["proj-1", "com.demo.x", {"config": {"layout": "wide"}}],
            ["proj-2"],  # 形状非法
            "junk",
            ["proj-3", "com.demo.y", {"disabled": "maybe"}],  # 值非法（不是布尔）
            [None, None, {"insert": [{"id": "row-1"}]}],
        ]
    )
    assert set(restored) == {("proj-1", "com.demo.x"), ("None", "None")}
    assert restored[("proj-1", "com.demo.x")].config == {"layout": "wide"}
    assert _restore_project_patches({"proj-1": "broken"}) == {}


def _valid_lic(plugin_id: str, fingerprint: str) -> bytes:
    claims = LicClaims(
        v=1,
        id="LIC-RESTORE-001",
        cust="cust-acme",
        fingerprint=fingerprint,
        issued_at=1700000000,
        not_after=4102444800,
        plugins=[
            PluginLicenseClaim(
                id=plugin_id,
                sku=plugin_id,
                seats=2,
                seat_mode="named",
                expires_at=None,
                features=["demo.feature"],
            )
        ],
    )
    return build_lic_file(claims)


class _RuntimeStub:
    """只带恢复逻辑需要的最小属性集。"""

    def __init__(self, fingerprint: str = "sha256:restore-001") -> None:
        self.profile_name = "pack-base"
        self.runtime_overrides: dict[str, Any] = {}
        self.market_state: dict[str, Any] = {}
        self.market_snapshots: dict[str, Any] = {}
        self.market_last_sync = None
        self.ui_storage: dict[str, Any] = {}
        self.installed_packages: dict[str, Any] = {}
        self.tenant_patches: dict[str, Any] = {}
        self.project_patches: dict[tuple[str, str], Any] = {}
        self.default_lic_blob: bytes | None = None
        self.imported_lic_blobs: list[bytes] = []
        self.imported_licenses: dict[str, Any] = {}
        self.plugin_license_managers: dict[str, Any] = {}
        self.deployment_fingerprint = fingerprint
        self.migrations = _MigrationsStub()


class _MigrationsStub:
    def __init__(self) -> None:
        self.ledger: list[Any] = []


def test_restore_license_blobs_skips_broken_entries() -> None:
    """坏 .lic（非字节串 / 结构损坏 / 指纹不符）只跳过，可用授权照常装载。"""
    runtime = _RuntimeStub()
    good = _valid_lic("com.demo.x", runtime.deployment_fingerprint)
    foreign = _valid_lic("com.demo.y", "sha256:another-instance")
    broken = bytearray(good)
    broken[-8] ^= 0xFF
    raw = [good, b"not-a-lic", broken, 12345, foreign]

    restored = _restore_license_blobs(raw, runtime)

    assert restored == [good]
    assert "LIC-RESTORE-001" in runtime.imported_licenses
    assert list(runtime.plugin_license_managers) == ["com.demo.x"]
    assert _restore_license_blobs("not-a-list", runtime) == []
    # 运行时缺少授权容器时也只是跳过，不抛异常
    assert _restore_license_blobs([good], object()) == []


def test_restore_migration_ledger_skips_bad_rows() -> None:
    """迁移历史：缺列 / 非字典的坏行只跳过，合法行照常还原且不重复。"""
    runtime = _RuntimeStub()
    rows = [
        {
            "plugin_id": "com.demo.x",
            "revision": "0001_init",
            "checksum": "abc",
            "applied_at": "2026-01-01T00:00:00+00:00",
            "applied_by": "system",
            "status": "applied",
        },
        {"plugin_id": "com.demo.y"},  # 缺 revision
        "not-a-row",
        None,
    ]
    restored = _restore_migration_ledger(rows, runtime)
    assert len(restored) == 1
    assert restored[0].plugin_id == "com.demo.x"
    assert restored[0].schema_name == "plugin_x"
    # 已在 ledger 中的记录不重复返回
    runtime.migrations.ledger.extend(restored)
    assert _restore_migration_ledger(rows, runtime) == []
    # 没有 migrations 的运行时直接跳过
    assert _restore_migration_ledger(rows, object()) == []


def test_guarded_restore_swallows_helper_failures() -> None:
    """恢复函数自身出问题也只告警，不中断启动。"""

    def _boom() -> Any:
        raise RuntimeError("boom")

    assert _guarded_restore("demo", _boom) is None


class _FakePersistenceConnection:
    def __init__(self, rows: list[dict[str, Any]], ledger_rows: list[dict[str, Any]]) -> None:
        self._rows = rows
        self._ledger_rows = ledger_rows

    def __enter__(self) -> _FakePersistenceConnection:
        return self

    def __exit__(self, *args: Any) -> bool:
        return False

    def execute(self, sql: str, params: Any = ()) -> list[dict[str, Any]]:
        if "plugin_migration_ledger" in sql:
            return self._ledger_rows
        return self._rows


def test_load_into_runtime_survives_dirty_snapshot() -> None:
    """端到端：脏快照只丢坏条目，load_into_runtime 不抛出、服务照常启动。"""
    runtime = _RuntimeStub()
    good_lic = _valid_lic("com.demo.x", runtime.deployment_fingerprint)
    state = {
        "tenant_patches": {"t-1": {"config": {"k": "v"}}, "t-2": {"insert": 123}},
        "project_patches": [["proj-1", "com.demo.x", {"config": {"a": 1}}], ["proj-2"], "junk"],
        "imported_lic_blobs": [good_lic, b"garbage-lic"],
    }
    rows = [{"namespace": "__runtime__", "state_blob": pickle.dumps(state)}]
    ledger_rows = [
        {
            "plugin_id": "com.demo.x",
            "revision": "0001_init",
            "checksum": "abc",
            "applied_at": "2026-01-01T00:00:00+00:00",
            "applied_by": "system",
            "status": "applied",
        },
        {"plugin_id": "com.demo.y"},
    ]

    manager = object.__new__(DatabasePersistenceManager)
    manager.enabled = True
    manager.memory_only = False
    manager.backend = "postgresql"
    manager.dsn = None
    manager.error = None
    manager._connect_pg = lambda: _FakePersistenceConnection(rows, ledger_rows)  # type: ignore[method-assign]

    assert manager.load_into_runtime(runtime) is True
    assert set(runtime.tenant_patches) == {"t-1"}
    assert set(runtime.project_patches) == {("proj-1", "com.demo.x")}
    assert runtime.imported_lic_blobs == [good_lic]
    assert [rec.plugin_id for rec in runtime.migrations.ledger] == ["com.demo.x"]


def test_load_into_runtime_ignores_legacy_snapshots_for_normalized_pg_services() -> None:
    """已迁至规范化 PG 表的服务（notifications / oplogs）不在 SERVICE_NAMES 内，
    旧库残留的 pickle 快照绝不能覆盖它们从规范化表加载出来的内存结构。
    """
    runtime = _RuntimeStub()
    notif_stub = SimpleNamespace(_channels={"inapp": {"id": "inapp", "builtin": True}}, _rules={})
    oplog_stub = SimpleNamespace(_buffer=[{"id": "live"}])
    runtime.core = SimpleNamespace(notifications=notif_stub, oplogs=oplog_stub)

    legacy_rows = [
        {
            "namespace": "notifications",
            "state_blob": pickle.dumps({"_channels": [{"id": "legacy"}], "_rules": []}),
        },
        {
            "namespace": "oplogs",
            "state_blob": pickle.dumps({"_buffer": "corrupted"}),
        },
        {
            "namespace": "functional_testing",
            "state_blob": b"not-even-valid-pickle",
        },
    ]

    manager = object.__new__(DatabasePersistenceManager)
    manager.enabled = True
    manager.memory_only = False
    manager.backend = "postgresql"
    manager.dsn = None
    manager.error = None
    manager._connect_pg = lambda: _FakePersistenceConnection(legacy_rows, [])  # type: ignore[method-assign]

    assert manager.load_into_runtime(runtime) is False
    assert isinstance(runtime.core.notifications._channels, dict)
    assert "inapp" in runtime.core.notifications._channels
    assert runtime.core.oplogs._buffer == [{"id": "live"}]


def test_license_restore_warns_explicitly_when_root_ca_unconfigured(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """WHTEST-996：根证书未配置时，启动恢复快照里的 .lic 必须给一条显式 ERROR 告警
    （商业插件将不可用 + 补救办法），不能只剩逐条、易被忽略的 warning。"""
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("WHARTTEST_ALLOW_DEV_LICENSE_CA", raising=False)
    monkeypatch.delenv("WHARTTEST_LICENSE_ROOT_CA_PEM", raising=False)
    runtime = _RuntimeStub()
    good = _valid_lic("com.demo.x", runtime.deployment_fingerprint)

    with caplog.at_level(logging.ERROR, logger="wharttest.persistence"):
        restored = _restore_license_blobs([good], runtime)
        with pytest.raises(LicenseError) as err:
            _verify_default_license_blob(good, runtime)

    # 未配置根证书：授权一条都装不进来，default_lic_blob 验签抛 license_root_ca_unconfigured
    assert restored == []
    assert runtime.imported_licenses == {}
    assert err.value.code == "license_root_ca_unconfigured"
    messages = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    # 两条恢复路径各给一条显式告警，说清后果与补救办法
    assert sum("商业插件将不可用" in m and "WHARTTEST_LICENSE_ROOT_CA_PEM" in m for m in messages) == 2
