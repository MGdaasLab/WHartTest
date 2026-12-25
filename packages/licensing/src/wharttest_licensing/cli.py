from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from .cms_container import verify_lic_file


def inspect_lic_file(path: Path, root_ca_path: Path | None = None) -> str:
    """CLI `wharttest license inspect <file.lic>` output in human-readable YAML."""
    lic_bytes = path.read_bytes()
    root_pem = root_ca_path.read_bytes() if root_ca_path else None
    claims = verify_lic_file(lic_bytes, root_ca_pem=root_pem)
    return yaml.safe_dump(claims.model_dump(by_alias=True, exclude_none=True), sort_keys=False, allow_unicode=True)


def summarize_lic_file(path: Path, root_ca_path: Path | None = None) -> dict[str, Any]:
    """CLI `wharttest license summary <file.lic>` structured summary."""
    lic_bytes = path.read_bytes()
    root_pem = root_ca_path.read_bytes() if root_ca_path else None
    claims = verify_lic_file(lic_bytes, root_ca_pem=root_pem)
    return {
        "licenseId": claims.id,
        "customer": claims.cust,
        "fingerprint": claims.fingerprint,
        "issuedAt": claims.issued_at,
        "notAfter": claims.not_after,
        "pluginCount": len(claims.plugins),
        "plugins": [
            {
                "id": p.id,
                "sku": p.sku,
                "seats": p.seats,
                "seatMode": p.seat_mode,
                "expiresAt": p.expires_at,
                "graceDays": p.grace_days,
                "maintenanceUntil": p.maintenance_until,
                "features": p.features,
            }
            for p in claims.plugins
        ],
    }
