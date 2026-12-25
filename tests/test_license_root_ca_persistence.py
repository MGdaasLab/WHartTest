from __future__ import annotations

import pickle
from types import SimpleNamespace
from typing import Any

import pytest
from wharttest_licensing import (
    DEFAULT_AUTHORITY,
    LicClaims,
    LicenseContext,
    PluginLicenseClaim,
    build_lic_file,
    generate_license_ca_chain,
    resolve_license_root_ca_pem,
)
from wharttest_services.persistence import (
    DatabasePersistenceManager,
    _restore_license_blobs,
    _verify_default_license_blob,
)

# WHTEST-996 回归：生产未配 WHARTTEST_LICENSE_ROOT_CA_PEM 时，重启后商业插件授权全部失效。
# 修复把导入当时的根 CA 公钥锚点持久化，重启按同一锚点验签（fail-closed 不降级）。
# WHTEST-1147：锚点存独立规范化表 core_license_anchors（不进 core_domain_snapshots 的
# L1 pickle，AGENTS §3.6 冻结红线）；旧快照残留的 license_root_ca_pem 键只读一次并迁移。

_FP = "sha256:whtest996-instance"
_ENV = "WHARTTEST_LICENSE_ROOT_CA_PEM"


def _claims(plugin_id: str = "com.demo.sec", lic_id: str = "LIC-996-001") -> LicClaims:
    return LicClaims(
        v=1,
        id=lic_id,
        cust="cust-996",
        fingerprint=_FP,
        issued_at=1700000000,
        not_after=1900000000,
        plugins=[
            PluginLicenseClaim(
                id=plugin_id,
                sku=plugin_id,
                seats=2,
                seat_mode="named",
                expires_at=1900000000,
                grace_days=7,
                features=["sec.agent"],
            )
        ],
    )


class _RuntimeStub:
    """只带恢复 / 采集逻辑需要的最小属性集（不连真实 PG，不污染 data/）。"""

    def __init__(self, fingerprint: str = _FP) -> None:
        self.profile_name = "pack-base"
        self.runtime_overrides: dict[str, Any] = {}
        self.market_state: dict[str, Any] = {}
        self.market_snapshots: dict[str, Any] = {}
        self.market_last_sync = None
        self.ui_storage: dict[str, Any] = {}
        self.installed_packages: dict[str, Any] = {}
        self.tenant_patches: dict[str, Any] = {}
        self.project_patches: dict[Any, Any] = {}
        self.default_lic_blob: bytes | None = None
        self.imported_lic_blobs: list[bytes] = []
        self.imported_licenses: dict[str, Any] = {}
        self.plugin_license_managers: dict[str, Any] = {}
        self.deployment_fingerprint = fingerprint
        self.migrations = SimpleNamespace(ledger=[])
        self.core = SimpleNamespace(identity=SimpleNamespace(current_tenant_id="t-1"))


class _FakeConn:
    def __init__(
        self,
        rows: list[dict[str, Any]],
        ledger_rows: list[dict[str, Any]] | None = None,
        anchor_rows: list[dict[str, Any]] | None = None,
    ) -> None:
        self._rows = rows
        self._ledger_rows = ledger_rows or []
        self._anchor_rows = anchor_rows or []
        # 记录全部执行过的 SQL 与参数，供断言「锚点只写独立表、不写快照 pickle」。
        self.calls: list[tuple[str, Any]] = []

    def __enter__(self) -> _FakeConn:
        return self

    def __exit__(self, *args: Any) -> bool:
        return False

    def execute(self, sql: str, params: Any = ()) -> list[dict[str, Any]]:
        self.calls.append((sql, params))
        if "plugin_migration_ledger" in sql:
            return self._ledger_rows
        if "core_license_anchors" in sql:
            return self._anchor_rows
        return self._rows


def _manager(
    rows: list[dict[str, Any]],
    anchor_rows: list[dict[str, Any]] | None = None,
) -> DatabasePersistenceManager:
    m = object.__new__(DatabasePersistenceManager)
    m.enabled = True
    m.memory_only = False
    m.backend = "postgresql"
    m.dsn = None
    m.error = None
    # 同一个连接替身服务全部连接请求：迁移写入 / 落盘写入与启动读取共享 calls 记录。
    conn = _FakeConn(rows, anchor_rows=anchor_rows)
    m._connect_pg = lambda: conn  # type: ignore[method-assign]
    m._fake_conn = conn  # type: ignore[attr-defined]
    return m


def _anchor_upserts(m: DatabasePersistenceManager) -> list[tuple[str, Any]]:
    """core_license_anchors 上的 INSERT/UPSERT 调用（参数：id, root_ca_pem, updated_at）。"""
    return [
        (sql, params)
        for sql, params in m._fake_conn.calls  # type: ignore[attr-defined]
        if "INSERT INTO core_license_anchors" in sql
    ]


def _production(monkeypatch: pytest.MonkeyPatch) -> None:
    """模拟生产：无 pytest 标记、无开发 CA 放行、无根 CA 环境变量。"""
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("WHARTTEST_ALLOW_DEV_LICENSE_CA", raising=False)
    monkeypatch.delenv(_ENV, raising=False)


def _capture(runtime: _RuntimeStub) -> dict[str, Any]:
    m = object.__new__(DatabasePersistenceManager)
    return m.capture_runtime_snapshot(runtime, only="__runtime__")


def _capture_state(runtime: _RuntimeStub) -> dict[str, Any]:
    captured = _capture(runtime)
    entry = captured["runtime_entry"]
    assert entry is not None
    return pickle.loads(entry[0])


# ----------------------------------------------------------------------
# SDK: 根 CA 解析单一事实源
# ----------------------------------------------------------------------
def test_resolve_license_root_ca_pem_priority(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_ENV, raising=False)
    assert resolve_license_root_ca_pem() is None
    explicit = b"-----BEGIN WHARTTEST LICENSE ROOT CA-----\nZm9v\n-----END WHARTTEST LICENSE ROOT CA-----\n"
    assert resolve_license_root_ca_pem(explicit) == explicit
    monkeypatch.setenv(_ENV, "  env-pem-body  ")
    assert resolve_license_root_ca_pem() == b"env-pem-body"
    # 显式参数优先于环境变量
    assert resolve_license_root_ca_pem(explicit) == explicit


# ----------------------------------------------------------------------
# 落盘：根 CA 锚点直写独立表，绝不进快照 pickle（WHTEST-1147 红线）
# ----------------------------------------------------------------------
def test_root_ca_pin_written_to_normalized_table_not_snapshot_pickle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pem = DEFAULT_AUTHORITY.root_ca_pem.strip()
    monkeypatch.setenv(_ENV, pem.decode("utf-8"))
    rt = _RuntimeStub()
    rt.imported_lic_blobs = [build_lic_file(_claims())]
    captured = _capture(rt)
    # 红线：rt_state pickle 里不得再出现锚点键（AGENTS §3.6 冻结 core_domain_snapshots）
    assert "license_root_ca_pem" not in _capture_state(rt)
    # 锚点随采集结果单独传递，落盘时直写独立表
    assert captured["license_root_ca_pin"] == pem
    m = _manager([])
    m.write_captured_snapshot(captured)
    upserts = _anchor_upserts(m)
    assert len(upserts) == 1
    assert upserts[0][1][0] == "default"
    assert upserts[0][1][1] == pem


def test_pin_carried_forward_when_env_removed_after_restore(monkeypatch: pytest.MonkeyPatch) -> None:
    pem = DEFAULT_AUTHORITY.root_ca_pem.strip()
    lic = build_lic_file(_claims())
    # 导入当时配了根 CA → 锚点进独立表；快照 pickle 不带锚点键
    monkeypatch.setenv(_ENV, pem.decode("utf-8"))
    rt_import = _RuntimeStub()
    rt_import.imported_lic_blobs = [lic]
    state_blob = _capture(rt_import)["runtime_entry"][0]
    assert "license_root_ca_pem" not in pickle.loads(state_blob)
    # 重启：环境变量被撤掉，靠独立表里的持久化锚点恢复
    _production(monkeypatch)
    rt_restart = _RuntimeStub()
    rows = [{"namespace": "__runtime__", "state_blob": state_blob}]
    m = _manager(rows, anchor_rows=[{"root_ca_pem": pem}])
    assert m.load_into_runtime(rt_restart) is True
    assert rt_restart.imported_lic_blobs == [lic]
    assert rt_restart.license_root_ca_pem == pem
    # 再次落盘：即使仍无环境变量，锚点不丢（多次重启可持续），且仍只进采集字段不进 pickle
    captured2 = _capture(rt_restart)
    assert "license_root_ca_pem" not in pickle.loads(captured2["runtime_entry"][0])
    assert captured2["license_root_ca_pin"] == pem


# ----------------------------------------------------------------------
# 核心回归：生产无环境变量重启，已授权插件按持久化锚点恢复
# ----------------------------------------------------------------------
def test_restart_without_env_restores_via_pinned_root_ca(monkeypatch: pytest.MonkeyPatch) -> None:
    pem = DEFAULT_AUTHORITY.root_ca_pem.strip()
    lic = build_lic_file(_claims())
    monkeypatch.setenv(_ENV, pem.decode("utf-8"))
    rt_import = _RuntimeStub()
    rt_import.imported_lic_blobs = [lic]
    rt_import.default_lic_blob = lic
    state_blob = _capture(rt_import)["runtime_entry"][0]

    _production(monkeypatch)
    rt = _RuntimeStub()
    rows = [{"namespace": "__runtime__", "state_blob": state_blob}]
    assert _manager(rows, anchor_rows=[{"root_ca_pem": pem}]).load_into_runtime(rt) is True
    # 授权没有像缺陷里那样被 license_root_ca_unconfigured 吞掉
    assert rt.imported_lic_blobs == [lic]
    assert rt.default_lic_blob == lic
    assert "LIC-996-001" in rt.imported_licenses
    mgr = rt.plugin_license_managers["com.demo.sec"]
    assert mgr.root_ca_pem == pem
    assert mgr.evaluate_status(now_ts=1700000001).state == "active"


def test_runtime_manager_self_check_after_restart_without_env(monkeypatch: pytest.MonkeyPatch) -> None:
    pem = DEFAULT_AUTHORITY.root_ca_pem.strip()
    lic = build_lic_file(_claims())
    monkeypatch.setenv(_ENV, pem.decode("utf-8"))
    rt_import = _RuntimeStub()
    rt_import.imported_lic_blobs = [lic]
    state_blob = _capture(rt_import)["runtime_entry"][0]

    _production(monkeypatch)
    rt = _RuntimeStub()
    rows = [{"namespace": "__runtime__", "state_blob": state_blob}]
    _manager(rows, anchor_rows=[{"root_ca_pem": pem}]).load_into_runtime(rt)
    mgr = rt.plugin_license_managers["com.demo.sec"]
    # 运行期自校验：无环境变量时重新导入仍靠 mgr.root_ca_pem 验签，不再抛 root_ca_unconfigured
    mgr.import_lic(lic, expected_fingerprint=_FP)
    mgr.assign_seat("t-1", "u-admin", now_ts=1700000001)
    ctx = LicenseContext(
        tenant_id="t-1",
        user_id="u-admin",
        deployment_fingerprint=_FP,
        license_blob=lic,
        now_ts=1700000001,
    )
    status = mgr.check_access(ctx)
    assert status.state == "active"


# ----------------------------------------------------------------------
# 安全不降级：缺锚点 fail-closed；伪造 / 篡改 / 根轮换均拒绝
# ----------------------------------------------------------------------
def test_legacy_snapshot_without_pin_fails_closed_in_production(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    lic = build_lic_file(_claims())
    _production(monkeypatch)
    rt = _RuntimeStub()
    # 旧快照：有授权 blob 但没有持久化锚点，也无环境变量
    state = {"imported_lic_blobs": [lic], "default_lic_blob": lic}
    rows = [{"namespace": "__runtime__", "state_blob": pickle.dumps(state)}]
    with caplog.at_level("ERROR"):
        assert _manager(rows).load_into_runtime(rt) is True
    assert rt.imported_lic_blobs == []
    assert rt.default_lic_blob is None
    assert rt.plugin_license_managers == {}
    assert any("WHARTTEST_LICENSE_ROOT_CA_PEM" in r.message for r in caplog.records)


def test_forged_license_rejected_even_with_pin(monkeypatch: pytest.MonkeyPatch) -> None:
    pem = DEFAULT_AUTHORITY.root_ca_pem.strip()
    evil = generate_license_ca_chain("Evil Root CA")
    forged = build_lic_file(_claims(lic_id="LIC-FORGED"), authority=evil)
    _production(monkeypatch)
    rt = _RuntimeStub()
    state = {"imported_lic_blobs": [forged]}
    rows = [{"namespace": "__runtime__", "state_blob": pickle.dumps(state)}]
    _manager(rows, anchor_rows=[{"root_ca_pem": pem}]).load_into_runtime(rt)
    assert rt.imported_lic_blobs == []
    assert "LIC-FORGED" not in rt.imported_licenses


def test_tampered_blob_rejected_with_pin(monkeypatch: pytest.MonkeyPatch) -> None:
    pem = DEFAULT_AUTHORITY.root_ca_pem.strip()
    lic = build_lic_file(_claims())
    tampered = bytearray(lic)
    tampered[-8] ^= 0xFF
    _production(monkeypatch)
    rt = _RuntimeStub()
    state = {"imported_lic_blobs": [bytes(tampered)]}
    rows = [{"namespace": "__runtime__", "state_blob": pickle.dumps(state)}]
    _manager(rows, anchor_rows=[{"root_ca_pem": pem}]).load_into_runtime(rt)
    assert rt.imported_lic_blobs == []


def test_env_rotation_overrides_stale_pin(monkeypatch: pytest.MonkeyPatch) -> None:
    old_pem = DEFAULT_AUTHORITY.root_ca_pem.strip()
    rotated = generate_license_ca_chain("Rotated Root CA")
    new_pem = rotated.root_ca_pem
    old_lic = build_lic_file(_claims(lic_id="LIC-OLD-ROOT"))
    new_lic = build_lic_file(_claims(lic_id="LIC-NEW-ROOT"), authority=rotated)
    _production(monkeypatch)
    # 运营方把环境变量轮换到新根：旧根签发的授权必须被拒绝（环境变量优先于旧锚点）
    monkeypatch.setenv(_ENV, new_pem.decode("utf-8"))
    rt = _RuntimeStub()
    state = {"imported_lic_blobs": [old_lic, new_lic]}
    rows = [{"namespace": "__runtime__", "state_blob": pickle.dumps(state)}]
    _manager(rows, anchor_rows=[{"root_ca_pem": old_pem}]).load_into_runtime(rt)
    assert rt.imported_lic_blobs == [new_lic]
    assert "LIC-OLD-ROOT" not in rt.imported_licenses
    assert "LIC-NEW-ROOT" in rt.imported_licenses


def test_legacy_snapshot_pin_migrated_to_normalized_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WHTEST-1147：旧版本（锚点还在 pickle 里）写下的快照，恢复时只读一次 license_root_ca_pem
    并迁移进独立表 core_license_anchors；此后快照重建不再带该键，下次重启直接命中独立表。"""
    pem = DEFAULT_AUTHORITY.root_ca_pem.strip()
    lic = build_lic_file(_claims())
    _production(monkeypatch)
    legacy_state = {"imported_lic_blobs": [lic], "license_root_ca_pem": pem}
    rows = [{"namespace": "__runtime__", "state_blob": pickle.dumps(legacy_state)}]
    rt = _RuntimeStub()
    m = _manager(rows)  # 独立表为空
    assert m.load_into_runtime(rt) is True
    # 本轮仍按旧锚点验签通过（授权不因存储位置迁移而失效）
    assert rt.imported_lic_blobs == [lic]
    assert rt.license_root_ca_pem == pem
    # 旧锚点被一次性迁移进独立表
    upserts = _anchor_upserts(m)
    assert len(upserts) == 1
    assert upserts[0][1][0] == "default"
    assert upserts[0][1][1] == pem
    # 迁移后的运行时再落盘：快照重建不再带锚点键，锚点走采集字段
    state_after = _capture_state(rt)
    assert "license_root_ca_pem" not in state_after
    assert _capture(rt)["license_root_ca_pin"] == pem
    # 下次重启：独立表已有锚点，无环境变量也能恢复
    rt2 = _RuntimeStub()
    m2 = _manager(rows, anchor_rows=[{"root_ca_pem": pem}])
    assert m2.load_into_runtime(rt2) is True
    assert rt2.imported_lic_blobs == [lic]
    assert rt2.license_root_ca_pem == pem


# ----------------------------------------------------------------------
# 直接调用恢复助手：显式锚点参数生效，缺省仍 fail-closed（不回落开发 CA）
# ----------------------------------------------------------------------
def test_restore_helpers_accept_explicit_pin_in_production(monkeypatch: pytest.MonkeyPatch) -> None:
    pem = DEFAULT_AUTHORITY.root_ca_pem.strip()
    lic = build_lic_file(_claims())
    _production(monkeypatch)
    rt = _RuntimeStub()
    assert _restore_license_blobs([lic], rt, root_ca_pem=pem) == [lic]
    assert _verify_default_license_blob(lic, rt, root_ca_pem=pem) == lic
    # 无锚点、无环境变量、非开发模式：fail-closed
    rt2 = _RuntimeStub()
    assert _restore_license_blobs([lic], rt2) == []
    with pytest.raises(Exception) as exc:
        _verify_default_license_blob(lic, rt2)
    assert "license_root_ca_unconfigured" in str(exc.value)
