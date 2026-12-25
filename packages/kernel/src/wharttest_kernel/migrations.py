from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from wharttest_contracts import PluginManifest

from .errors import KernelError


@dataclass
class MigrationRecord:
    plugin_id: str
    schema_name: str
    revision: str
    checksum: str
    sql: str
    applied_at: str
    applied_by: str = "system"
    status: str = "applied"
    duration_ms: int = 0


class MigrationRunner:
    """Per-plugin schema & forward-only migration ledger (PLUGIN-ARCHITECTURE §4.6).
    Enforces:
      - data.class == 'primary' only for kind == 'core'
      - data.class == 'auxiliary' only for T0 module/integration/ai (schema: plugin_<slug>)
      - T1/T2 cannot own database schemas
      - Checksum verification on upgrade (tampered revision raises KernelError)
      - Core primary schemas are never dropped/purged on plugin uninstall
    """

    def __init__(self) -> None:
        self.ledger: list[MigrationRecord] = []
        self.schemas: dict[str, dict[str, Any]] = {}

    @staticmethod
    def compute_checksum(sql: str) -> str:
        return "sha256:" + hashlib.sha256(sql.strip().encode("utf-8")).hexdigest()[:24]

    def apply_migration(
        self,
        manifest: PluginManifest,
        revision: str,
        sql: str,
        *,
        applied_by: str = "system",
        dry_run: bool = False,
    ) -> MigrationRecord:
        _apply_started = time.perf_counter()
        data_class = manifest.effective_data_class
        if data_class == "none":
            raise KernelError(
                "migration_not_allowed",
                f"Plugin {manifest.id!r} has data.class='none' and cannot own DB migrations",
                plugin_id=manifest.id,
            )
        if manifest.tier != "T0":
            raise KernelError(
                "migration_not_allowed",
                f"Tier {manifest.tier} plugin {manifest.id!r} cannot directly own DB schemas",
                plugin_id=manifest.id,
            )

        schema_name = (manifest.data.schema_name if manifest.data else None) or (
            f"core_{manifest.id.split('.')[-1].replace('-', '_')}"
            if data_class == "primary"
            else f"plugin_{manifest.id.split('.')[-1].replace('-', '_')}"
        )

        checksum = self.compute_checksum(sql)
        existing = next(
            (r for r in self.ledger if r.plugin_id == manifest.id and r.revision == revision),
            None,
        )
        if existing:
            if existing.checksum != checksum:
                raise KernelError(
                    "migration_checksum_mismatch",
                    f"Migration {revision} checksum mismatch for {manifest.id}: expected {existing.checksum}, got {checksum}",
                    plugin_id=manifest.id,
                )
            return existing

        record = MigrationRecord(
            plugin_id=manifest.id,
            schema_name=schema_name,
            revision=revision,
            checksum=checksum,
            sql=sql,
            applied_at=datetime.now(UTC).isoformat(),
            applied_by=applied_by,
            status="dry_run" if dry_run else "applied",
            duration_ms=max(0, int((time.perf_counter() - _apply_started) * 1000)),
        )
        if not dry_run:
            self.ledger.append(record)
            self.schemas.setdefault(
                schema_name,
                {
                    "plugin_id": manifest.id,
                    "data_class": data_class,
                    "rls_enabled": True,
                    "revisions": [],
                },
            )["revisions"].append(revision)
        return record

    def dispose_plugin_data(
        self,
        manifest: PluginManifest,
        policy: Literal["keep", "export", "purge"] | None = None,
    ) -> dict[str, Any]:
        """Dispose plugin data on uninstall (PLUGIN-ARCHITECTURE §4.6 / §9.5).
        Primary (core) data is NEVER touched or dropped.
        """
        if manifest.effective_data_class == "primary" or manifest.kind == "core":
            raise KernelError(
                "primary_uninstall_forbidden",
                f"Core plugin {manifest.id!r} owns primary master data and cannot be uninstalled",
                plugin_id=manifest.id,
            )

        effective_policy = policy or (manifest.data.retention if manifest.data else "keep")
        schema_name = (manifest.data.schema_name if manifest.data else None) or (
            f"plugin_{manifest.id.split('.')[-1].replace('-', '_')}"
        )

        if manifest.effective_data_class == "none":
            return {"pluginId": manifest.id, "dataClass": "none", "action": "noop"}

        if effective_policy == "keep":
            return {
                "pluginId": manifest.id,
                "schema": schema_name,
                "dataClass": "auxiliary",
                "action": "kept_schema_revoked_grants",
            }
        if effective_policy == "export":
            self.schemas.pop(schema_name, None)
            return {
                "pluginId": manifest.id,
                "schema": schema_name,
                "dataClass": "auxiliary",
                "action": "exported_and_dropped",
            }
        self.schemas.pop(schema_name, None)
        return {
            "pluginId": manifest.id,
            "schema": schema_name,
            "dataClass": "auxiliary",
            "action": "purged_after_backup",
        }
