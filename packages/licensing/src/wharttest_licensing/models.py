from __future__ import annotations

from typing import Any, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field


class LicenseError(Exception):
    """Standard plugin licensing error (LICENSE-FILE-SPEC.md §9.2)."""

    def __init__(self, code: str, message: str, http_status: int = 403):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.http_status = http_status


class PluginLicenseClaim(BaseModel):
    """Per-plugin authorization claim inside a .lic file (LICENSE-FILE-SPEC.md §4)."""

    model_config = ConfigDict(populate_by_name=True)

    id: str
    sku: str
    seats: int = 20
    seat_mode: Literal["named", "concurrent"] = Field(
        default="named",
        validation_alias=AliasChoices("seat_mode", "seatMode"),
        serialization_alias="seatMode",
    )
    expires_at: int | None = Field(
        default=None,
        validation_alias=AliasChoices("expires_at", "expiresAt"),
        serialization_alias="expiresAt",
    )
    grace_days: int = Field(
        default=14,
        validation_alias=AliasChoices("grace_days", "graceDays"),
        serialization_alias="graceDays",
    )
    maintenance_until: int | None = Field(
        default=None,
        validation_alias=AliasChoices("maintenance_until", "maintenanceUntil"),
        serialization_alias="maintenanceUntil",
    )
    features: list[str] = Field(default_factory=list)


class LicClaims(BaseModel):
    """Authoritative CBOR claims inside .lic CMS SignedData (LICENSE-FILE-SPEC.md §4)."""

    model_config = ConfigDict(populate_by_name=True)

    v: int = 1
    id: str
    cust: str
    fingerprint: str
    issued_at: int = Field(
        validation_alias=AliasChoices("issued_at", "issuedAt"),
        serialization_alias="issuedAt",
    )
    not_after: int | None = Field(
        default=None,
        validation_alias=AliasChoices("not_after", "notAfter"),
        serialization_alias="notAfter",
    )
    plugins: list[PluginLicenseClaim] = Field(default_factory=list)


class SeatAssignment(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    tenant_id: str = Field(validation_alias=AliasChoices("tenant_id", "tenantId"), serialization_alias="tenantId")
    plugin_id: str = Field(validation_alias=AliasChoices("plugin_id", "pluginId"), serialization_alias="pluginId")
    user_id: str = Field(validation_alias=AliasChoices("user_id", "userId"), serialization_alias="userId")
    assigned_at: int = Field(
        validation_alias=AliasChoices("assigned_at", "assignedAt"),
        serialization_alias="assignedAt",
    )
    last_active_at: int = Field(
        validation_alias=AliasChoices("last_active_at", "lastActiveAt"),
        serialization_alias="lastActiveAt",
    )
    status: Literal["assigned", "active", "revoked", "reclaimed"] = "assigned"


class LicenseContext(BaseModel):
    """Platform-provided context passed to plugins (LICENSE-FILE-SPEC.md §0).
    The platform does NOT judge licenses; it provides tenant/user/fingerprint/license_blob
    so commercial plugins can self-verify their own .lic, seats, and expiry.
    """

    model_config = ConfigDict(populate_by_name=True)

    tenant_id: str = "t-1"
    user_id: str = "u-admin"
    deployment_fingerprint: str = "sha256:wharttest-demo-instance-001"
    license_blob: bytes | None = None
    root_ca_pem: bytes | None = None
    now_ts: int | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class RevocationItem(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    scope: Literal["license", "plugin", "publisher", "version_range"]
    target: str
    action: Literal["block-install", "block-upgrade", "force-disable", "force-uninstall"]
    reason: str = ""
    revoked_at: int = Field(
        validation_alias=AliasChoices("revoked_at", "revokedAt"),
        serialization_alias="revokedAt",
    )


class RevocationList(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    epoch: int
    issued_at: int = Field(
        validation_alias=AliasChoices("issued_at", "issuedAt"),
        serialization_alias="issuedAt",
    )
    entries: list[RevocationItem] = Field(default_factory=list)
