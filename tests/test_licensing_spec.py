from __future__ import annotations

import pytest
from wharttest_licensing import (
    DEFAULT_AUTHORITY,
    LicClaims,
    LicenseContext,
    LicenseError,
    PluginLicenseClaim,
    PluginSelfLicenseManager,
    RevocationItem,
    RevocationList,
    build_lic_file,
    dumps_cbor,
    license_root_ca_configured,
    loads_cbor,
    sign_revocation_list,
    verify_lic_file,
)


def test_deterministic_cbor_and_cms_lic_sign_verify():
    # RFC 8949 canonical key ordering regardless of insertion order
    b1 = dumps_cbor({"z": 1, "a": [True, False, None], "m": "wharttest"})
    b2 = dumps_cbor({"a": [True, False, None], "m": "wharttest", "z": 1})
    assert b1 == b2
    assert loads_cbor(b1) == {"a": [True, False, None], "m": "wharttest", "z": 1}

    claims = LicClaims(
        v=1,
        id="LIC-TEST-001",
        cust="cust-acme",
        fingerprint="sha256:inst-001",
        issued_at=1700000000,
        not_after=1800000000,
        plugins=[
            PluginLicenseClaim(
                id="wharttest.module.security",
                sku="wharttest.module.security",
                seats=2,
                seat_mode="named",
                expires_at=1750000000,
                grace_days=14,
                features=["security.agent"],
            )
        ],
    )
    lic_bytes = build_lic_file(claims)

    # Verify offline with Root CA and matching fingerprint
    verified = verify_lic_file(
        lic_bytes,
        root_ca_pem=DEFAULT_AUTHORITY.root_ca_pem,
        expected_fingerprint="sha256:inst-001",
    )
    assert verified.id == "LIC-TEST-001"
    assert verified.plugins[0].sku == "wharttest.module.security"

    # Fingerprint mismatch rejected
    with pytest.raises(LicenseError) as fp_err:
        verify_lic_file(lic_bytes, expected_fingerprint="sha256:other-instance")
    assert fp_err.value.code == "license_fingerprint_mismatch"

    # Tampered .lic bytes rejected
    tampered = bytearray(lic_bytes)
    tampered[-10] ^= 0xFF
    with pytest.raises(LicenseError) as sig_err:
        verify_lic_file(bytes(tampered))
    assert sig_err.value.code == "license_invalid"


def test_plugin_self_check_seats_grace_perpetual_and_revocation():
    now = 1700000000
    expires = now + 10 * 86400  # 10 days validity
    claims = LicClaims(
        v=1,
        id="LIC-SEAT-001",
        cust="cust-001",
        fingerprint="sha256:inst-1",
        issued_at=now,
        not_after=expires + 30 * 86400,
        plugins=[
            PluginLicenseClaim(
                id="wharttest.module.security",
                sku="wharttest.module.security",
                seats=2,
                seat_mode="named",
                expires_at=expires,
                grace_days=14,
                features=["security.agent"],
            )
        ],
    )
    lic_blob = build_lic_file(claims)
    mgr = PluginSelfLicenseManager(plugin_id="wharttest.module.security")
    mgr.import_lic(lic_blob, expected_fingerprint="sha256:inst-1")

    # 1. Unassigned user rejected with seat_not_assigned
    ctx_unassigned = LicenseContext(
        tenant_id="t-1",
        user_id="u-alice",
        deployment_fingerprint="sha256:inst-1",
        now_ts=now + 100,
    )
    with pytest.raises(LicenseError) as err_unassigned:
        mgr.check_access(ctx_unassigned)
    assert err_unassigned.value.code == "seat_not_assigned"

    # 2. Assign 2 seats; 3rd user exceeds limit (seat_limit_reached)
    mgr.assign_seat("t-1", "u-alice", now_ts=now)
    mgr.assign_seat("t-1", "u-bob", now_ts=now)
    with pytest.raises(LicenseError) as err_limit:
        mgr.assign_seat("t-1", "u-charlie", now_ts=now)
    assert err_limit.value.code == "seat_limit_reached"

    # Assigned user succeeds
    st_active = mgr.check_access(ctx_unassigned, write_operation=True, required_feature="security.agent")
    assert st_active.state == "active"
    assert st_active.read_only is False

    # 3. Reclaim inactive seats after 60 days
    reclaimed = mgr.reclaim_inactive_seats(inactive_days=60, now_ts=now + 61 * 86400)
    assert "u-bob" in reclaimed
    # Re-assign u-alice for grace period test
    mgr.assign_seat("t-1", "u-alice", now_ts=expires + 86400)

    # 4. In grace period (expires + 2 days): read allowed, write blocked
    ctx_grace = LicenseContext(
        tenant_id="t-1",
        user_id="u-alice",
        deployment_fingerprint="sha256:inst-1",
        now_ts=expires + 2 * 86400,
    )
    st_grace = mgr.check_access(ctx_grace, write_operation=False)
    assert st_grace.state == "grace"
    assert st_grace.read_only is True
    assert st_grace.grace_remaining_days == 12
    with pytest.raises(LicenseError) as err_grace_write:
        mgr.check_access(ctx_grace, write_operation=True)
    assert err_grace_write.value.code == "license_grace_readonly"

    # 5. After grace period (expires + 20 days): expired
    ctx_expired = LicenseContext(
        tenant_id="t-1",
        user_id="u-alice",
        deployment_fingerprint="sha256:inst-1",
        now_ts=expires + 20 * 86400,
    )
    with pytest.raises(LicenseError) as err_expired:
        mgr.check_access(ctx_expired)
    assert err_expired.value.code == "entitlement_expired"

    # 6. Perpetual license: maintenanceUntil expired locks upgrade only, stays active & writable!
    perp_claims = LicClaims(
        v=1,
        id="LIC-PERP-001",
        cust="cust-001",
        fingerprint="sha256:inst-1",
        issued_at=now,
        plugins=[
            PluginLicenseClaim(
                id="wharttest.module.security",
                sku="wharttest.module.security",
                seats=10,
                seat_mode="named",
                expires_at=None,
                maintenance_until=now + 30 * 86400,
                features=["security.agent"],
            )
        ],
    )
    mgr.import_lic(build_lic_file(perp_claims), expected_fingerprint="sha256:inst-1")
    st_perp = mgr.evaluate_status(now_ts=now + 100 * 86400)
    assert st_perp.state == "active"
    assert st_perp.read_only is False
    assert st_perp.upgrade_allowed is False

    # 7. Offline signed revocation list & anti-rollback epoch
    rev_10 = RevocationList(
        epoch=10,
        issued_at=now,
        entries=[
            RevocationItem(
                scope="license",
                target="LIC-PERP-001",
                action="force-disable",
                reason="contract terminated",
                revoked_at=now,
            )
        ],
    )
    mgr.import_revocation_list(sign_revocation_list(rev_10))
    st_rev = mgr.evaluate_status(now_ts=now)
    assert st_rev.state == "revoked"

    # Older revocation epoch must be rejected
    rev_9 = RevocationList(epoch=9, issued_at=now, entries=[])
    with pytest.raises(LicenseError) as err_rollback:
        mgr.import_revocation_list(sign_revocation_list(rev_9))
    assert err_rollback.value.code == "revocation_rollback_rejected"


def test_license_root_ca_configured_tracks_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """WHTEST-996：启动告警用的 Root CA 探测与 verify_lic_file 的取根逻辑保持同一口径。"""
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("WHARTTEST_ALLOW_DEV_LICENSE_CA", raising=False)
    monkeypatch.delenv("WHARTTEST_LICENSE_ROOT_CA_PEM", raising=False)
    assert license_root_ca_configured() is False

    monkeypatch.setenv(
        "WHARTTEST_LICENSE_ROOT_CA_PEM", DEFAULT_AUTHORITY.root_ca_pem.decode("utf-8")
    )
    assert license_root_ca_configured() is True

    monkeypatch.delenv("WHARTTEST_LICENSE_ROOT_CA_PEM")
    monkeypatch.setenv("WHARTTEST_ALLOW_DEV_LICENSE_CA", "1")
    assert license_root_ca_configured() is True

    monkeypatch.delenv("WHARTTEST_ALLOW_DEV_LICENSE_CA")
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "dummy")
    assert license_root_ca_configured() is True
