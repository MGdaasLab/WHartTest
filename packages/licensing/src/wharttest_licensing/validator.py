from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Literal

from .cbor_codec import dumps_cbor, loads_cbor
from .cms_container import (
    DEFAULT_AUTHORITY,
    LicenseAuthorityKeys,
    ecdsa_p256_sign,
    ecdsa_p256_verify,
    verify_lic_file,
)
from .models import (
    LicClaims,
    LicenseContext,
    LicenseError,
    PluginLicenseClaim,
    RevocationItem,
    RevocationList,
    SeatAssignment,
)

LicenseState = Literal["active", "grace", "expired", "revoked"]


@dataclass
class PluginLicenseStatus:
    plugin_id: str
    sku: str
    state: LicenseState
    read_only: bool
    upgrade_allowed: bool
    seats_total: int
    seats_used: int
    seat_mode: Literal["named", "concurrent"]
    features: list[str]
    grace_remaining_days: int = 0
    reason: str = "ok"

    def to_dict(self) -> dict[str, Any]:
        return {
            "pluginId": self.plugin_id,
            "sku": self.sku,
            "state": self.state,
            "readOnly": self.read_only,
            "upgradeAllowed": self.upgrade_allowed,
            "seatsTotal": self.seats_total,
            "seatsUsed": self.seats_used,
            "seatMode": self.seat_mode,
            "features": self.features,
            "graceRemainingDays": self.grace_remaining_days,
            "reason": self.reason,
        }


@dataclass
class PluginSelfLicenseManager:
    """Plugin-side self-check license & seat manager (LICENSE-FILE-SPEC.md §0, §5, §6, §11).
    Each commercial plugin uses this manager to verify its own .lic file, manage named/concurrent
    seats, and evaluate active/grace/expired/perpetual states without relying on a platform license.
    """

    plugin_id: str
    root_ca_pem: bytes | None = None
    _claims: LicClaims | None = None
    _plugin_claim: PluginLicenseClaim | None = None
    _named_seats: dict[str, SeatAssignment] = field(default_factory=dict)
    _concurrent_sessions: dict[str, set[str]] = field(default_factory=dict)
    _usage_events: list[dict[str, Any]] = field(default_factory=list)
    _revocation_epoch: int = 0
    _revocations: list[RevocationItem] = field(default_factory=list)

    def import_lic(
        self,
        lic_bytes: bytes,
        *,
        expected_fingerprint: str | None = None,
    ) -> PluginLicenseClaim:
        claims = verify_lic_file(
            lic_bytes,
            root_ca_pem=self.root_ca_pem,
            expected_fingerprint=expected_fingerprint,
        )
        plugin_claim = next((p for p in claims.plugins if p.id == self.plugin_id), None)
        if plugin_claim is None:
            raise LicenseError(
                "entitlement_missing",
                f".lic {claims.id!r} does not contain grant for plugin {self.plugin_id!r}",
            )
        self._claims = claims
        self._plugin_claim = plugin_claim
        return plugin_claim

    def import_revocation_list(
        self,
        signed_cbor: bytes,
        authority: LicenseAuthorityKeys = DEFAULT_AUTHORITY,
    ) -> RevocationList:
        """Import and verify offline signed revocation list (.cbor.sig) with anti-rollback epoch."""
        try:
            envelope = loads_cbor(signed_cbor)
            payload_bytes: bytes = envelope["payload"]
            sig: bytes = envelope["sig"]
        except Exception as exc:
            raise LicenseError("license_invalid", f"Malformed revocation list: {exc}") from exc

        if not ecdsa_p256_verify(authority.signer_public, payload_bytes, sig):
            raise LicenseError("license_invalid", "Revocation list signature verification failed")

        rev_list = RevocationList.model_validate(loads_cbor(payload_bytes))
        if rev_list.epoch < self._revocation_epoch:
            raise LicenseError(
                "revocation_rollback_rejected",
                f"Revocation epoch {rev_list.epoch} is older than current epoch {self._revocation_epoch}",
            )
        self._revocation_epoch = rev_list.epoch
        self._revocations = list(rev_list.entries)
        return rev_list

    def is_revoked(self) -> tuple[bool, str]:
        for item in self._revocations:
            if item.scope == "plugin" and item.target == self.plugin_id:
                return True, f"{item.action}: {item.reason or 'plugin revoked'}"
            if item.scope == "license" and self._claims and item.target == self._claims.id:
                return True, f"{item.action}: {item.reason or 'license revoked'}"
        return False, ""

    def evaluate_status(self, now_ts: int | None = None) -> PluginLicenseStatus:
        if self._plugin_claim is None or self._claims is None:
            raise LicenseError("entitlement_missing", f"No .lic imported for {self.plugin_id!r}")

        current = now_ts if now_ts is not None else int(time.time())
        claim = self._plugin_claim
        seats_used = self.seats_used_count()

        revoked, rev_reason = self.is_revoked()
        if revoked:
            return PluginLicenseStatus(
                plugin_id=self.plugin_id,
                sku=claim.sku,
                state="revoked",
                read_only=True,
                upgrade_allowed=False,
                seats_total=claim.seats,
                seats_used=seats_used,
                seat_mode=claim.seat_mode,
                features=claim.features,
                reason=rev_reason,
            )

        # Perpetual license (expiresAt is None): maintenanceUntil only locks upgrades, never read-only!
        if claim.expires_at is None:
            upgrade_ok = True
            reason = "perpetual"
            if claim.maintenance_until is not None and current > claim.maintenance_until:
                upgrade_ok = False
                reason = "maintenance_expired_upgrade_locked"
            return PluginLicenseStatus(
                plugin_id=self.plugin_id,
                sku=claim.sku,
                state="active",
                read_only=False,
                upgrade_allowed=upgrade_ok,
                seats_total=claim.seats,
                seats_used=seats_used,
                seat_mode=claim.seat_mode,
                features=claim.features,
                reason=reason,
            )

        # Subscription license: active -> grace -> expired
        if current <= claim.expires_at:
            return PluginLicenseStatus(
                plugin_id=self.plugin_id,
                sku=claim.sku,
                state="active",
                read_only=False,
                upgrade_allowed=True,
                seats_total=claim.seats,
                seats_used=seats_used,
                seat_mode=claim.seat_mode,
                features=claim.features,
                reason="active",
            )

        grace_end = claim.expires_at + claim.grace_days * 86400
        if current <= grace_end:
            remaining_days = max(1, (grace_end - current + 86399) // 86400)
            return PluginLicenseStatus(
                plugin_id=self.plugin_id,
                sku=claim.sku,
                state="grace",
                read_only=True,
                upgrade_allowed=True,
                seats_total=claim.seats,
                seats_used=seats_used,
                seat_mode=claim.seat_mode,
                features=claim.features,
                grace_remaining_days=remaining_days,
                reason=f"grace_period ({remaining_days}d remaining)",
            )

        return PluginLicenseStatus(
            plugin_id=self.plugin_id,
            sku=claim.sku,
            state="expired",
            read_only=True,
            upgrade_allowed=False,
            seats_total=claim.seats,
            seats_used=seats_used,
            seat_mode=claim.seat_mode,
            features=claim.features,
            reason="entitlement_expired",
        )

    def seats_used_count(self) -> int:
        if self._plugin_claim and self._plugin_claim.seat_mode == "concurrent":
            return sum(len(sessions) for sessions in self._concurrent_sessions.values())
        return sum(1 for s in self._named_seats.values() if s.status in ("assigned", "active"))

    def assign_seat(self, tenant_id: str, user_id: str, *, now_ts: int | None = None) -> SeatAssignment:
        if self._plugin_claim is None:
            raise LicenseError("entitlement_missing", f"No .lic imported for {self.plugin_id!r}")
        current = now_ts if now_ts is not None else int(time.time())
        key = f"{tenant_id}:{user_id}"
        existing = self._named_seats.get(key)
        if existing and existing.status in ("assigned", "active"):
            existing.last_active_at = current
            return existing

        if self.seats_used_count() >= self._plugin_claim.seats:
            raise LicenseError(
                "seat_limit_reached",
                f"Seat limit ({self._plugin_claim.seats}) reached for {self.plugin_id}",
            )

        assignment = SeatAssignment(
            tenant_id=tenant_id,
            plugin_id=self.plugin_id,
            user_id=user_id,
            assigned_at=current,
            last_active_at=current,
            status="assigned",
        )
        self._named_seats[key] = assignment
        self._usage_events.append(
            {"tenantId": tenant_id, "pluginId": self.plugin_id, "userId": user_id, "event": "seat.assigned", "at": current}
        )
        return assignment

    def release_seat(self, tenant_id: str, user_id: str, *, now_ts: int | None = None) -> bool:
        current = now_ts if now_ts is not None else int(time.time())
        key = f"{tenant_id}:{user_id}"
        seat = self._named_seats.get(key)
        if not seat or seat.status not in ("assigned", "active"):
            return False
        seat.status = "revoked"
        self._usage_events.append(
            {"tenantId": tenant_id, "pluginId": self.plugin_id, "userId": user_id, "event": "seat.revoked", "at": current}
        )
        return True

    def reclaim_inactive_seats(self, inactive_days: int = 60, *, now_ts: int | None = None) -> list[str]:
        current = now_ts if now_ts is not None else int(time.time())
        threshold = current - inactive_days * 86400
        reclaimed: list[str] = []
        for seat in self._named_seats.values():
            if seat.status in ("assigned", "active") and seat.last_active_at < threshold:
                seat.status = "reclaimed"
                reclaimed.append(seat.user_id)
                self._usage_events.append(
                    {
                        "tenantId": seat.tenant_id,
                        "pluginId": self.plugin_id,
                        "userId": seat.user_id,
                        "event": "seat.reclaimed",
                        "at": current,
                    }
                )
        return reclaimed

    def acquire_concurrent_session(self, tenant_id: str, user_id: str, session_id: str) -> None:
        if self._plugin_claim is None:
            raise LicenseError("entitlement_missing", f"No .lic imported for {self.plugin_id!r}")
        user_key = f"{tenant_id}:{user_id}"
        existing_sessions = self._concurrent_sessions.get(user_key, set())
        if session_id in existing_sessions:
            return
        if self.seats_used_count() >= self._plugin_claim.seats:
            raise LicenseError(
                "seat_limit_reached",
                f"Concurrent seat limit ({self._plugin_claim.seats}) reached for {self.plugin_id}",
            )
        self._concurrent_sessions.setdefault(user_key, set()).add(session_id)

    def release_concurrent_session(self, tenant_id: str, user_id: str, session_id: str) -> None:
        user_key = f"{tenant_id}:{user_id}"
        sessions = self._concurrent_sessions.get(user_key)
        if sessions:
            sessions.discard(session_id)
            if not sessions:
                self._concurrent_sessions.pop(user_key, None)

    def check_access(
        self,
        ctx: LicenseContext,
        *,
        write_operation: bool = False,
        required_feature: str | None = None,
    ) -> PluginLicenseStatus:
        """Self-verify plugin license, expiry, feature, and seat assignment for a request."""
        if ctx.license_blob and self._plugin_claim is None:
            self.import_lic(ctx.license_blob, expected_fingerprint=ctx.deployment_fingerprint)

        status = self.evaluate_status(now_ts=ctx.now_ts)
        if status.state == "revoked":
            raise LicenseError("license_revoked", status.reason)
        if status.state == "expired":
            raise LicenseError("entitlement_expired", f"Plugin {self.plugin_id} license has expired")
        if write_operation and status.read_only:
            raise LicenseError(
                "license_grace_readonly",
                f"Plugin {self.plugin_id} is in grace period (read-only); new jobs/writes are disabled",
            )
        if required_feature and required_feature not in status.features:
            raise LicenseError(
                "feature_not_licensed",
                f"Feature {required_feature!r} is not included in license for {self.plugin_id}",
            )

        if self._plugin_claim and self._plugin_claim.seat_mode == "named":
            key = f"{ctx.tenant_id}:{ctx.user_id}"
            seat = self._named_seats.get(key)
            if not seat or seat.status not in ("assigned", "active"):
                raise LicenseError(
                    "seat_not_assigned",
                    f"User {ctx.user_id!r} does not have an assigned seat for {self.plugin_id}",
                )
            seat.status = "active"
            seat.last_active_at = ctx.now_ts if ctx.now_ts is not None else int(time.time())

        return status

    def list_seats(self) -> list[dict[str, Any]]:
        return [s.model_dump(by_alias=True) for s in self._named_seats.values()]

    def list_usage(self) -> list[dict[str, Any]]:
        return list(self._usage_events)


def sign_revocation_list(
    rev_list: RevocationList,
    authority: LicenseAuthorityKeys = DEFAULT_AUTHORITY,
) -> bytes:
    """Create a signed offline revocation list (.cbor.sig)."""
    payload_bytes = dumps_cbor(rev_list.model_dump(by_alias=True))
    sig = ecdsa_p256_sign(authority.signer_private, payload_bytes)
    return dumps_cbor({"payload": payload_bytes, "sig": sig})
