"""Plugin marketplace catalog, detail views, batch operations, update checks, and version rollbacks."""

from __future__ import annotations

import asyncio
import copy
import os
import re
from contextlib import AsyncExitStack
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from wharttest_ai.tools import (
    platform_tool_owner_scope,
    restore_direct_tools_for_owner,
    snapshot_direct_tools_for_owner,
)
from wharttest_contracts import (
    JobStatusResponse,
    Patch,
    PluginConsumeSpec,
    PluginManifest,
    PluginUninstallRequest,
    ServiceError,
)
from wharttest_kernel import Host, Plugin, PluginLoader
from wharttest_plugins import (
    MARKET_CATALOG_METADATA,
    MARKET_ID_TO_PLUGIN_ID,
    PLUGIN_ID_TO_MARKET_ID,
)
from wharttest_services import (
    CoreServicesContainer,
    PgPluginNavPlacementStore,
)

from ..plugin_packages import (
    load_local_package_meta,
    load_trusted_plugin_pubkeys,
    plugin_root_dir,
    plugin_version_dir,
    switch_local_package_version,
    update_local_package_meta,
)
from .common import (
    _collect_manifest_tags,
    _extract_manifest_entry_route,
    logger,
)


class RuntimeMarketMixin:
    """Market catalog listing/detail, batch enable/disable/uninstall, update checks, and version rollback."""

    if TYPE_CHECKING:
        core: CoreServicesContainer
        plugins_dir: Path | None
        loader: PluginLoader
        registry: dict[str, Plugin]
        builtin_plugin_ids: set[str]
        bundled_plugin_ids: set[str]
        tenant_patches: dict[str, Patch]
        project_patches: dict[tuple[str, str], Patch]
        runtime_overrides: dict[str, bool]
        installed_packages: dict[str, dict[str, Any]]
        host: Host | None
        _reloading: bool
        lock: asyncio.Lock
        market_last_sync: str
        market_snapshots: dict[str, list[str]]
        market_state: dict[str, dict[str, Any]]
        plugin_nav_store: PgPluginNavPlacementStore
        dep_provisioner: Any
        install_record_key: bytes
        _VERSION_RE: re.Pattern[str]

        def _plugin_install_guard(self, plugin_id: str) -> Any: ...
        def _manifest_view(self, plugin_id: str) -> PluginManifest | None: ...
        def _plugin_kind(self, plugin_id: str) -> str: ...
        def _set_plugin_enabled_patch(self, pid: str, enabled: bool) -> None: ...
        def _is_local_package_enabled(self, pid: str, meta: dict[str, Any]) -> bool: ...
        def _verify_local_package_before_load(
            self,
            pid: str,
            version_dir: Path,
            meta: dict[str, Any],
            *,
            trusted_pubkeys: dict[str, bytes] | None,
        ) -> dict[str, Any]: ...
        async def ensure_local_package_loaded_async(self, plugin_id: str) -> None: ...
        def _demote_local_t0_to_deferred(self, plugin_id: str) -> None: ...
        async def _ensure_host_consistent_locked(self) -> None: ...
        async def reload(self) -> None: ...
        def default_plugin_placement(self, plugin_id: str) -> dict[str, Any]: ...
        @staticmethod
        def merge_plugin_placement(
            default_place: dict[str, Any],
            override: dict[str, Any] | None,
        ) -> dict[str, Any]: ...
        def resolve_plugin_placement(
            self,
            plugin_id: str,
            *,
            tenant_id: str | None = None,
            overrides: dict[str, dict[str, Any]] | None = None,
        ) -> dict[str, Any]: ...
        async def upgrade_plugin(self, plugin_id: str, new_version: str = "2.0.0") -> JobStatusResponse: ...
        async def _uninstall_plugin_locked(
            self, plugin_id: str, req: PluginUninstallRequest, *, skip_reload: bool = False
        ) -> dict[str, Any]: ...

    def resolve_plugin_id(self, plugin_id: str) -> str:
        if plugin_id in self.registry or plugin_id in self.installed_packages:
            # installed_packages 里的本地包可能是「未装载」（启动复验 / 装载失败，
            # 不在 registry 里），也必须可以被解析到，否则停用/卸载/市场卡片等管理操作
            # 会误报 404。
            return plugin_id
        # Support short market IDs registered in the catalog plus the always-on
        # core aliases. Unknown ids fall through and produce a readable 404.
        aliases = {
            **MARKET_ID_TO_PLUGIN_ID,
            "projects": "wharttest.core.identity",
        }
        resolved = aliases.get(plugin_id, plugin_id)
        if resolved not in self.registry:
            raise ServiceError("plugin_not_found", f"Unknown plugin: {plugin_id!r}", http_status=404)
        return resolved

    def _sync_market_state_from_host(self) -> None:
        """Project host fiber state onto the market catalog records.

        Host entries outlive uninstall (an uninstalled plugin stays in the
        composition rows as a disabled fiber so its data schema can be
        reclaimed), therefore entry presence alone must never resurrect the
        installed flag. The explicit uninstalled marker on the catalog record
        is the source of truth for that case.
        """
        if self._reloading or not self.host or getattr(self.host, "_stopped", False):
            return
        entry_map = {e.id: e for e in self.host.entries}
        for pid, st in self.market_state.items():
            if st.get("uninstalled", False):
                st["installed"] = False
                st["enabled"] = False
                continue
            entry = entry_map.get(pid)
            if entry:
                st["installed"] = True
                st["enabled"] = entry.state == "active"

    def list_market_plugins(
        self,
        *,
        view: str = "market",
        kind: str = "all",
        keyword: str | None = None,
        compat_only: bool = False,
        sort_by: str = "recommend",
        nav_overrides: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        self._sync_market_state_from_host()
        tenant_id = self.core.identity.current_tenant_id or "t-1"
        overrides = (
            nav_overrides
            if nav_overrides is not None
            else self.plugin_nav_store.list_for_tenant_or_fallback(tenant_id)
        )
        all_items: list[dict[str, Any]] = []
        frontend_items: dict[str, dict[str, Any]] = {}

        for meta in self._market_records():
            pid = meta["pluginId"]
            mid = meta["marketId"]
            st = self.market_state.get(pid, {})
            plugin_obj = self.registry.get(pid)
            cur_ver = st.get("version", plugin_obj.manifest.version if plugin_obj else meta["version"])
            latest_ver = st.get("latest", meta["latest"])
            installed = bool(st.get("installed", meta["defaultInstalled"]))
            enabled = bool(st.get("enabled", False))
            pending = bool(st.get("pending", False))
            has_update = installed and not pending and (latest_ver != cur_ver)

            raw_failed_status = meta.get("status")
            if raw_failed_status in ("load_failed", "verify_failed", "verify_error", "not_loaded") and not (
                installed and enabled
            ):
                status_code = str(raw_failed_status)
                status_label = str(
                    meta.get("statusLabel")
                    or (
                        "装载失败"
                        if status_code == "load_failed"
                        else "校验未通过"
                        if status_code == "verify_failed"
                        else "校验异常"
                        if status_code == "verify_error"
                        else "未装载"
                    )
                )
            else:
                status_code = (
                    "pending"
                    if pending
                    else (
                        "updatable"
                        if has_update
                        else ("installed" if (installed and enabled) else ("disabled" if installed else "not_installed"))
                    )
                )
                status_label = (
                    "待审批"
                    if pending
                    else ("可更新" if has_update else ("已安装" if (installed and enabled) else ("已停用" if installed else "未安装")))
                )
            placement = self.resolve_plugin_placement(pid, tenant_id=tenant_id, overrides=overrides)
            card = {
                **meta,
                "installed": installed,
                "enabled": enabled,
                "pending": pending,
                "unsigned": bool(st.get("unsigned", False)),
                "version": cur_ver,
                "latest": latest_ver,
                "hasUpdate": has_update,
                "status": status_code,
                "statusLabel": status_label,
                "compatible": True,
                "snapshots": list(self.market_snapshots.get(pid, [cur_ver])),
                "pluginScope": str(placement.get("scope") or "platform"),
                "navPlacement": placement,
                "exportsCount": len(plugin_obj.manifest.exports) if plugin_obj else 0,
                "interopConsumers": self._build_plugin_interop_consumers(pid),
            }
            all_items.append(card)
            frontend_items[mid] = {
                "installed": installed,
                "enabled": enabled,
                "pending": pending,
                "version": cur_ver,
            }

        counts = {
            "market": len(all_items),
            "installed": sum(1 for item in all_items if item["installed"]),
            "updatable": sum(1 for item in all_items if item["hasUpdate"]),
            "pending": sum(1 for item in all_items if item["pending"]),
        }

        filtered = all_items
        if view == "installed":
            filtered = [item for item in filtered if item["installed"]]
        elif view == "updatable":
            filtered = [item for item in filtered if item["hasUpdate"]]

        if kind and kind != "all":
            norm_kind = "functional" if kind in ("functional", "module") else kind
            filtered = [item for item in filtered if item["kind"] == norm_kind]

        if keyword:
            kw = keyword.strip().lower()
            filtered = [
                item
                for item in filtered
                if kw in item["name"].lower()
                or kw in str(item.get("nameEn") or "").lower()
                or kw in item["marketId"].lower()
                or kw in item["pluginId"].lower()
                or kw in item["desc"].lower()
                or kw in str(item.get("descEn") or "").lower()
            ]

        if compat_only:
            filtered = [item for item in filtered if item["compatible"]]

        if sort_by == "installs":
            filtered = sorted(filtered, key=lambda x: x["installs"], reverse=True)
        elif sort_by == "rating":
            filtered = sorted(filtered, key=lambda x: x["rating"], reverse=True)

        return {
            "items": filtered,
            "total": len(filtered),
            "counts": counts,
            "lastSync": self.market_last_sync,
            "frontendState": {
                "items": frontend_items,
                "lastSync": self.market_last_sync,
            },
        }

    def _market_records(self) -> list[dict[str, Any]]:
        """Catalog cards for the market list: bundled catalog + installed plugins.

        The base ships an empty catalog, but anything an operator installs through
        the market APIs must still be visible/manageable there — otherwise the
        market page would look empty while plugins are actually running.
        """
        records = [dict(meta) for meta in MARKET_CATALOG_METADATA]
        known = {meta["pluginId"] for meta in records}
        for pid, st in self.market_state.items():
            plugin_obj = self.registry.get(pid)
            if pid in known or pid in self.builtin_plugin_ids:
                continue
            pkg = self.installed_packages.get(pid)
            is_bundled = pid in self.bundled_plugin_ids
            if plugin_obj is None:
                # 未装载（启动复验 / 装载失败）：不进 registry，但必须保留市场卡片，
                # 否则已安装的插件会在市场页消失、管理员看不到「装载失败」原因。
                if not isinstance(pkg, dict):
                    continue
                name = str(pkg.get("name") or pid)
                tier = str(pkg.get("tier") or "T0")
                kind = str(pkg.get("kind") or "module")
                records.append(
                    {
                        "marketId": PLUGIN_ID_TO_MARKET_ID.get(pid, pid),
                        "pluginId": pid,
                        "name": name,
                        "nameEn": str(pkg.get("nameEn") or ""),
                        "scope": pid,
                        "kind": "integration" if kind == "integration" else "functional",
                        "official": False,
                        "trust": tier,
                        "rating": 0.0,
                        "installs": 0,
                        "version": st.get("version", str(pkg.get("activeVersion") or "")),
                        "latest": st.get("latest", str(pkg.get("activeVersion") or "")),
                        "defaultInstalled": is_bundled,
                        "defaultEnabledInBase": False,
                        "entry": None,
                        "entryLabel": "",
                        "desc": str(
                            pkg.get("description")
                            or (
                                f"随部署预置的 {tier} / {kind} 插件（未装载，请查看失败原因）"
                                if is_bundled
                                else f"本地未装载的 {tier} / {kind} 插件，请查看失败原因后重装或卸载"
                            )
                        ),
                        "descEn": str(pkg.get("descEn") or ""),
                        "status": str(pkg.get("status") or st.get("status") or "not_loaded"),
                        "statusLabel": str(
                            st.get("statusLabel")
                            or (
                                "装载失败"
                                if pkg.get("status") == "load_failed"
                                else "校验未通过"
                                if pkg.get("status") == "verify_failed"
                                else "未装载"
                            )
                        ),
                        "loadError": str(pkg.get("loadError") or st.get("loadError") or ""),
                        "notes": [],
                        "tags": [],
                        "dependents": [],
                        "localPackage": True,
                        "bundled": is_bundled,
                        "canUninstall": (kind != "core") and (not is_bundled),
                    }
                )
                continue
            manifest = plugin_obj.manifest
            entry_path, entry_label = _extract_manifest_entry_route(manifest)
            tags = _collect_manifest_tags(manifest)
            desc = manifest.description.strip() if manifest.description else ""
            fallback_desc = (
                f"随部署预置的 {manifest.tier} / {manifest.kind} 插件"
                if is_bundled
                else f"本地安装的 {manifest.tier} / {manifest.kind} 插件"
            )
            records.append(
                {
                    "marketId": PLUGIN_ID_TO_MARKET_ID.get(pid, pid),
                    "pluginId": pid,
                    "name": manifest.name,
                    "nameEn": manifest.name_en,
                    "scope": pid,
                    "kind": "integration" if manifest.kind == "integration" else "functional",
                    "official": False,
                    "trust": manifest.tier,
                    "rating": 0.0,
                    "installs": 0,
                    "version": st.get("version", manifest.version),
                    "latest": st.get("latest", manifest.version),
                    "defaultInstalled": is_bundled,
                    "defaultEnabledInBase": False,
                    "entry": entry_path,
                    "entryLabel": entry_label,
                    "desc": desc or fallback_desc,
                    "descEn": manifest.description_en,
                    "notes": [],
                    "tags": tags,
                    "dependents": [],
                    "localPackage": pid in self.installed_packages,
                    "bundled": is_bundled,
                    "canUninstall": (manifest.kind != "core") and (not is_bundled),
                }
            )
        return records

    def get_market_plugin_detail(
        self,
        plugin_id: str,
        *,
        nav_override: dict[str, Any] | None = None,
        nav_override_loaded: bool = False,
    ) -> dict[str, Any]:
        self._sync_market_state_from_host()
        pid = self.resolve_plugin_id(plugin_id)
        manifest = self._manifest_view(pid)
        mid = PLUGIN_ID_TO_MARKET_ID.get(pid, pid)
        meta = next((m for m in MARKET_CATALOG_METADATA if m["pluginId"] == pid), None)
        tenant_id = self.core.identity.current_tenant_id or "t-1"
        default_place = self.default_plugin_placement(pid)
        override = (
            nav_override
            if nav_override_loaded
            else self.plugin_nav_store.get_or_fallback(tenant_id, pid)
        )
        effective_place = self.merge_plugin_placement(default_place, override)
        if manifest is None:
            # 未装载（启动复验 / 装载失败）：从安装元数据构造详情，绝不触发加载执行。
            pkg = self.installed_packages.get(pid)
            if not isinstance(pkg, dict):
                raise ServiceError("plugin_not_found", f"Unknown plugin: {pid!r}", http_status=404)
            st = self.market_state.get(pid, {})
            version = str(st.get("version") or pkg.get("activeVersion") or "")
            fallback_ver = version or "1.0.0"
            return {
                "pluginId": pid,
                "marketId": mid,
                "name": str(pkg.get("name") or pid),
                "nameEn": str(pkg.get("nameEn") or ""),
                "descriptionEn": str(pkg.get("descEn") or ""),
                "version": version,
                "latest": str(st.get("latest") or version),
                "tier": str(pkg.get("tier") or "T0"),
                "kind": str(pkg.get("kind") or "module"),
                "distribution": str(pkg.get("distribution") or "binary"),
                "installed": bool(st.get("installed", True)),
                "enabled": bool(st.get("enabled", False)),
                "loaded": False,
                "bundled": pid in self.bundled_plugin_ids,
                "canUninstall": (str(pkg.get("kind") or "module") != "core")
                and (pid not in self.bundled_plugin_ids),
                "status": str(pkg.get("status") or st.get("status") or "not_loaded"),
                "overview": {
                    "contributions": [],
                    "entry": None,
                    "dataClass": "auxiliary",
                    "retention": "keep",
                    "notes": [
                        str(
                            pkg.get("loadError")
                            or "插件未装载（启动复验或装载失败），请检查包完整性后重新上传"
                        )
                    ],
                },
                "versions": {
                    "current": fallback_ver,
                    "snapshots": list(self.market_snapshots.get(pid, [fallback_ver])),
                    "compatibilityMatrix": {"kernel": "", "protocol": "", "python": ""},
                },
                "permissions": {
                    "capabilities": [],
                    "rbacPermissions": [],
                    "networkPolicy": "in-process trusted",
                    "quotas": {"cpu": "1.0 core", "memory": "512 MB", "timeoutSeconds": 30},
                },
                "dependencies": {
                    "inject": [],
                    "provides": [],
                    "referencedObjects": meta["dependents"] if meta else [],
                    "auditEvents": [
                        e.model_dump(by_alias=True)
                        for e in self.core.audit.list_events()
                        if e.plugin_id == pid or pid in e.resource
                    ][-10:],
                },
                "interop": {
                    "exports": [],
                    "consumes": [],
                    "consumers": self._build_plugin_interop_consumers(pid),
                },
            }
        entry_path, _ = _extract_manifest_entry_route(manifest)
        contributions = meta["tags"] if meta else _collect_manifest_tags(manifest)
        st = self.market_state.get(
            pid,
            {"installed": True, "enabled": True, "version": manifest.version, "latest": manifest.version},
        )
        return {
            "pluginId": pid,
            "marketId": mid,
            "name": manifest.name,
            "nameEn": manifest.name_en,
            "descriptionEn": manifest.description_en,
            "version": st.get("version", manifest.version),
            "latest": st.get("latest", manifest.version),
            "tier": manifest.tier,
            "kind": manifest.kind,
            "distribution": manifest.distribution,
            "installed": st.get("installed", True),
            "enabled": st.get("enabled", False),
            "bundled": pid in self.bundled_plugin_ids,
            "canUninstall": (manifest.kind != "core") and (pid not in self.bundled_plugin_ids),
            "pluginScope": str(effective_place.get("scope") or "platform"),
            "navPlacement": effective_place,
            "overview": {
                "contributions": contributions,
                "entry": meta.get("entry") if meta else entry_path,
                "dataClass": manifest.effective_data_class,
                "retention": manifest.data.retention if manifest.data else "keep",
                "notes": meta["notes"] if meta else [],
            },
            "versions": {
                "current": st.get("version", manifest.version),
                "snapshots": list(self.market_snapshots.get(pid, [manifest.version])),
                "compatibilityMatrix": {
                    "kernel": manifest.compatibility.kernel,
                    "protocol": manifest.compatibility.protocol,
                    "python": manifest.requires.python,
                },
            },
            "permissions": {
                "capabilities": manifest.capabilities,
                "rbacPermissions": manifest.permissions,
                "networkPolicy": "deny-by-default (allowlist only)" if manifest.tier == "T1" else "in-process trusted",
                "quotas": {"cpu": "1.0 core", "memory": "512 MB", "timeoutSeconds": 30},
            },
            "dependencies": {
                "inject": manifest.inject,
                "provides": manifest.provides,
                "referencedObjects": meta["dependents"] if meta else [],
                "auditEvents": [
                    e.model_dump(by_alias=True)
                    for e in self.core.audit.list_events()
                    if e.plugin_id == pid or pid in e.resource
                ][-10:],
            },
            "interop": self._build_plugin_interop_detail(pid, manifest),
        }

    def _is_plugin_enabled_for_interop(self, pid: str) -> bool:
        entry_map = {e.id: e for e in (self.host.entries if self.host else [])}
        entry = entry_map.get(pid)
        if entry is not None:
            return entry.state == "active"
        return bool(self.market_state.get(pid, {}).get("enabled", False))

    def _resolve_consume_target_status(
        self,
        spec: PluginConsumeSpec,
        *,
        optional: bool,
    ) -> dict[str, Any]:
        target_pid = spec.plugin_id
        target_plugin = self.registry.get(target_pid)
        target_st = self.market_state.get(target_pid, {})
        target_pkg = self.installed_packages.get(target_pid)
        target_installed = (
            (target_plugin is not None or target_pid in self.installed_packages)
            and not bool(target_st.get("uninstalled", False))
            and bool(target_st.get("installed", target_plugin is not None))
        )
        target_manifest = target_plugin.manifest if target_plugin is not None else None
        target_name = (
            target_manifest.name
            if target_manifest is not None
            else str((target_pkg or {}).get("name") or target_pid)
        )
        target_kind: str | None = None
        target_mode: str | None = None
        if not target_installed:
            status = "not_installed"
        elif target_manifest is None:
            status = "disabled"
        else:
            exp = next((e for e in target_manifest.exports if e.name == spec.export), None)
            if exp is None:
                status = "export_missing"
            elif exp.mode != spec.mode:
                status = "mode_mismatch"
                target_kind = exp.kind
                target_mode = exp.mode
            elif not self._is_plugin_enabled_for_interop(target_pid):
                status = "disabled"
                target_kind = exp.kind
                target_mode = exp.mode
            else:
                status = "available"
                target_kind = exp.kind
                target_mode = exp.mode
        return {
            "pluginId": target_pid,
            "pluginName": target_name,
            "export": spec.export,
            "mode": spec.mode,
            "optional": optional,
            "reason": spec.reason,
            "reasonEn": spec.reason_en,
            "targetKind": target_kind,
            "targetMode": target_mode,
            "status": status,
        }

    def _build_missing_interop_exports(self, manifest: PluginManifest) -> list[dict[str, Any]]:
        missing: list[dict[str, Any]] = []
        for spec in manifest.consumes:
            item = self._resolve_consume_target_status(spec, optional=False)
            if item["status"] != "available":
                missing.append(item)
        for spec in manifest.optional_consumes:
            item = self._resolve_consume_target_status(spec, optional=True)
            if item["status"] != "available":
                missing.append(item)
        return missing

    def _build_plugin_interop_consumers(self, target_pid: str) -> list[dict[str, Any]]:
        consumers: list[dict[str, Any]] = []
        for other_pid, other_plugin in sorted(self.registry.items()):
            if other_pid == target_pid or other_pid in self.builtin_plugin_ids:
                continue
            st = self.market_state.get(other_pid, {})
            if st.get("uninstalled", False):
                continue
            if other_pid in self.market_state and not st.get("installed", True):
                continue
            req_matches = [c for c in other_plugin.manifest.consumes if c.plugin_id == target_pid]
            opt_matches = [
                c for c in other_plugin.manifest.optional_consumes if c.plugin_id == target_pid
            ]
            if not req_matches and not opt_matches:
                continue
            exports_used = list(dict.fromkeys([c.export for c in req_matches + opt_matches]))
            consumers.append(
                {
                    "pluginId": other_pid,
                    "name": other_plugin.manifest.name,
                    "pluginName": other_plugin.manifest.name,
                    "enabled": self._is_plugin_enabled_for_interop(other_pid),
                    "optional": len(req_matches) == 0,
                    "exports": exports_used,
                }
            )
        return consumers

    def _build_plugin_interop_detail(self, pid: str, manifest: PluginManifest) -> dict[str, Any]:
        exports = [
            {
                "name": exp.name,
                "kind": exp.kind,
                "mode": exp.mode,
                "title": exp.title,
                "titleEn": exp.title_en,
                "description": exp.description,
                "descriptionEn": exp.description_en,
                "permission": exp.permission,
                "scope": exp.scope,
                "deprecated": exp.deprecated,
                "deprecatedReason": exp.deprecated_reason,
                "deprecatedReasonEn": exp.deprecated_reason_en,
                "inputSchema": copy.deepcopy(exp.input_schema),
                "outputSchema": copy.deepcopy(exp.output_schema),
            }
            for exp in manifest.exports
        ]
        consumes = [
            self._resolve_consume_target_status(spec, optional=False) for spec in manifest.consumes
        ] + [
            self._resolve_consume_target_status(spec, optional=True)
            for spec in manifest.optional_consumes
        ]
        return {
            "exports": exports,
            "consumes": consumes,
            "consumers": self._build_plugin_interop_consumers(pid),
        }

    async def batch_operate_plugins(
        self,
        action: str,
        plugin_ids: list[str],
        *,
        retention: str = "keep",
    ) -> dict[str, Any]:
        if action not in ("enable", "disable", "uninstall"):
            raise ServiceError("invalid_batch_action", f"Unsupported batch action: {action!r}", http_status=400)
        uninstall_req = (
            PluginUninstallRequest(retention=retention)  # type: ignore[arg-type]
            if action == "uninstall"
            else None
        )
        targets = [self.resolve_plugin_id(raw_id) for raw_id in plugin_ids]
        if action in ("disable", "uninstall"):
            for target in dict.fromkeys(targets):
                if self._plugin_kind(target) == "core":
                    continue
                if action == "uninstall" and target in self.bundled_plugin_ids:
                    continue
                await self.dep_provisioner.cancel(target)
        # 锁序：按插件文件锁（排序后依次取，避免死锁）→ self.lock。批量操作与安装 /
        # 回滚 / 单插件启停共享同一把锁，杜绝 meta.json 读-改-写互相覆盖。
        async with AsyncExitStack() as stack:
            for target in sorted(set(targets)):
                await stack.enter_async_context(self._plugin_install_guard(target))
            async with self.lock:
                await self._ensure_host_consistent_locked()
                # 持锁后再次解析与预检，防止等锁期间被并发 purge 卸载或部分执行后才报错。
                verified_targets = [self.resolve_plugin_id(raw_id) for raw_id in targets]
                result = await self._batch_operate_locked(
                    action, verified_targets, retention, uninstall_req=uninstall_req
                )
        if action in ("disable", "uninstall"):
            for target in result.get("processed", []):
                await self.dep_provisioner.cancel(str(target))
                if action == "uninstall":
                    # 卸载清除完成记录（重装需重新准备）；停用保留，再次启用不重复准备（WHTEST-693）。
                    self.dep_provisioner.forget_completion(str(target))
        return result

    async def _batch_operate_locked(
        self,
        action: str,
        targets: list[str],
        retention: str,
        *,
        uninstall_req: PluginUninstallRequest | None = None,
    ) -> dict[str, Any]:
        unique_targets = list(dict.fromkeys(targets))
        processed: list[str] = []
        failed: list[dict[str, str]] = []

        if action in ("disable", "uninstall"):
            for pid in unique_targets:
                if self._plugin_kind(pid) == "core":
                    raise ServiceError(
                        "core_operation_forbidden",
                        f"Core plugin {pid!r} cannot be {action}d",
                        http_status=400,
                    )
        if action == "uninstall":
            for pid in unique_targets:
                if pid in self.bundled_plugin_ids:
                    raise ServiceError(
                        "bundled_uninstall_forbidden",
                        f"Bundled plugin {pid!r} is pre-installed with this deployment and cannot be uninstalled",
                        http_status=400,
                    )

        if action == "enable":
            enable_candidates: list[str] = []
            prev_snapshots: dict[str, tuple[Any, Any, Any, Any]] = {}
            for pid in unique_targets:
                try:
                    await self.ensure_local_package_loaded_async(pid)
                except ServiceError as exc:
                    failed.append({"pluginId": pid, "code": exc.code, "reason": exc.message})
                    continue
                prev_snapshots[pid] = (
                    copy.deepcopy(self.market_state.get(pid)),
                    copy.deepcopy(self.tenant_patches.get(pid)),
                    self.runtime_overrides.get(pid),
                    copy.deepcopy(self.installed_packages.get(pid)),
                )
                st = self.market_state.setdefault(
                    pid,
                    {"installed": True, "enabled": False, "pending": False, "version": "1.0.0", "latest": "1.0.0"},
                )
                st["installed"] = True
                st["enabled"] = True
                st["uninstalled"] = False
                self.runtime_overrides[pid] = False
                self._set_plugin_enabled_patch(pid, True)
                if pid in self.installed_packages:
                    self.installed_packages[pid]["enabled"] = True
                enable_candidates.append(pid)

            await self.reload()
            entry_map = {e.id: e for e in (self.host.entries if self.host else [])}
            need_cleanup_reload = False
            for pid in enable_candidates:
                entry = entry_map.get(pid)
                if entry is not None and entry.state == "active":
                    if pid in self.installed_packages and self.plugins_dir is not None:
                        update_local_package_meta(self.plugins_dir, pid, enabled=True)
                    processed.append(pid)
                    continue
                prev_market, _prev_patch, _prev_ov, _prev_inst = prev_snapshots[pid]
                self.runtime_overrides[pid] = True
                if prev_market is not None:
                    restored_market = copy.deepcopy(prev_market)
                    restored_market["enabled"] = False
                    self.market_state[pid] = restored_market
                elif pid in self.market_state:
                    self.market_state[pid]["enabled"] = False
                if pid in self.installed_packages:
                    self.installed_packages[pid]["enabled"] = False
                    if self.plugins_dir is not None:
                        update_local_package_meta(self.plugins_dir, pid, enabled=False)
                if pid in self.tenant_patches or pid in self.installed_packages:
                    self._set_plugin_enabled_patch(pid, False)
                self._demote_local_t0_to_deferred(pid)
                reason = (
                    entry.reason
                    if entry is not None and entry.reason
                    else "插件启用后未激活，已回滚为停用状态"
                )
                failed.append(
                    {
                        "pluginId": pid,
                        "code": "plugin_activation_failed" if entry is not None else "plugin_not_loaded",
                        "reason": reason,
                    }
                )
                need_cleanup_reload = True
            if need_cleanup_reload:
                await self.reload()
            return {
                "ok": len(failed) == 0,
                "action": action,
                "processed": processed,
                "count": len(processed),
                "failed": failed,
            }

        resolved_req = uninstall_req or PluginUninstallRequest(retention=retention)  # type: ignore[arg-type]
        for pid in unique_targets:
            st = self.market_state.setdefault(
                pid,
                {"installed": True, "enabled": False, "pending": False, "version": "1.0.0", "latest": "1.0.0"},
            )
            if action == "disable":
                st["enabled"] = False
                self.runtime_overrides[pid] = True
                self._set_plugin_enabled_patch(pid, False)
                if pid in self.installed_packages:
                    self.installed_packages[pid]["enabled"] = False
                    if self.plugins_dir is not None:
                        update_local_package_meta(self.plugins_dir, pid, enabled=False)
                self._demote_local_t0_to_deferred(pid)
            elif action == "uninstall":
                await self._uninstall_plugin_locked(pid, resolved_req, skip_reload=True)
                # 逐项立即遗忘完成记录（WHTEST-703）：批量中途某项抛错（如 plugin_has_dependents）
                # 时整批不会成功返回，已卸载（含 purge）插件若保留记录，同版本重装启用会跳过
                # setupAction；因此不能只依赖批处理成功后的统一 forget。
                self.dep_provisioner.forget_completion(pid)
                if pid in self.market_state:
                    self.market_state[pid]["installed"] = False
                    self.market_state[pid]["enabled"] = False
            processed.append(pid)

        await self.reload()
        return {
            "ok": True,
            "action": action,
            "processed": processed,
            "count": len(processed),
            "failed": failed,
        }

    def check_market_updates(self, *, simulate_updates: bool = False) -> dict[str, Any]:
        self.market_last_sync = datetime.now().strftime("今天 %H:%M")
        if simulate_updates:
            # Simulate a published update for every installed catalog record so
            # the check-updates flow can be exercised without a real registry.
            for st in self.market_state.values():
                if not st.get("installed") or st.get("uninstalled", False):
                    continue
                cur = str(st.get("version", "1.0.0"))
                parts = cur.split(".")
                parts[-1] = str(int(parts[-1]) + 1) if parts[-1].isdigit() else "1"
                st["latest"] = ".".join(parts)
        catalog = self.list_market_plugins(view="updatable")
        return {
            "ok": True,
            "lastSync": self.market_last_sync,
            "updatableCount": catalog["counts"]["updatable"],
            "items": catalog["items"],
        }

    async def upgrade_all_market_plugins(self) -> dict[str, Any]:
        upgraded: list[dict[str, str]] = []
        skipped: list[dict[str, str]] = []
        for pid, st in self.market_state.items():
            if (
                st.get("installed")
                and not st.get("uninstalled", False)
                and st.get("latest")
                and st["latest"] != st["version"]
            ):
                if pid in self.installed_packages or pid not in self.registry:
                    # 本地安装包只能靠重新上传包升级；未装载的插件也无法升级。
                    # 两者都跳过并计入报告，绝不让单个插件中断整批升级。
                    skipped.append(
                        {
                            "pluginId": pid,
                            "version": str(st.get("version") or ""),
                            "reason": "requires_package" if pid in self.installed_packages else "not_loaded",
                        }
                    )
                    continue
                prev = st["version"]
                new_ver = st["latest"]
                await self.upgrade_plugin(pid, new_version=new_ver)
                upgraded.append({"pluginId": pid, "from": prev, "to": new_ver})
        return {"ok": True, "upgraded": upgraded, "skipped": skipped, "count": len(upgraded)}

    async def rollback_plugin_version(self, plugin_id: str, target_version: str | None = None) -> dict[str, Any]:
        initial_pid = self.resolve_plugin_id(plugin_id)
        if initial_pid in self.bundled_plugin_ids:
            raise ServiceError(
                "bundled_rollback_forbidden",
                f"预置插件 {initial_pid!r} 随部署版本维护，不支持在线回滚",
                http_status=400,
            )
        if initial_pid in self.installed_packages and self.plugins_dir is not None:
            async with self._plugin_install_guard(initial_pid):
                pid = self.resolve_plugin_id(plugin_id)
                if pid not in self.installed_packages or self.plugins_dir is None:
                    raise ServiceError("plugin_not_found", f"Unknown plugin: {plugin_id!r}", http_status=404)
                meta = load_local_package_meta(self.plugins_dir, pid) or {}
                manifest = self._manifest_view(pid)
                pkg = self.installed_packages.get(pid)
                current_ver = (
                    str(manifest.version)
                    if manifest is not None
                    else str((pkg or {}).get("activeVersion") or meta.get("activeVersion") or "")
                )
                snaps = list(self.market_snapshots.get(pid) or ([current_ver] if current_ver else []))
                if target_version:
                    prev_ver = str(target_version).strip()
                else:
                    candidates = [v for v in snaps if v != current_ver]
                    prev_ver = candidates[-1] if candidates else (snaps[0] if snaps else "")

                versions = [str(item) for item in meta.get("versions") or []]
                records = meta.get("installRecords")
                has_record = isinstance(records, dict) and isinstance(records.get(prev_ver), dict)
                ver_dir = plugin_version_dir(self.plugins_dir, pid, prev_ver) if prev_ver else None
                if prev_ver not in versions or not has_record or ver_dir is None or not ver_dir.is_dir():
                    raise ServiceError(
                        "plugin_rollback_version_untrusted",
                        (
                            f"插件 {pid!r} 的版本 {prev_ver!r} 没有可信安装记录（不在 meta.versions "
                            "或缺少 installRecords 锚点），拒绝回滚到该版本"
                        ),
                        http_status=400,
                    )
                try:
                    verified_record = await asyncio.to_thread(
                        self._verify_local_package_before_load,
                        pid,
                        ver_dir,
                        {**meta, "activeVersion": prev_ver},
                        trusted_pubkeys=load_trusted_plugin_pubkeys(),
                    )
                except ServiceError as exc:
                    raise ServiceError(
                        "plugin_rollback_version_untrusted",
                        (
                            f"插件 {pid!r} 的版本 {prev_ver!r} 未通过装载复验"
                            f"（{exc.code}）：{exc.message}"
                        ),
                        {"reason": exc.code, "detail": exc.message},
                        http_status=400,
                    ) from exc

                meta_path = plugin_root_dir(self.plugins_dir, pid) / "meta.json"
                async with self.lock:
                    prev_meta_bytes = meta_path.read_bytes() if meta_path.is_file() else None
                    prev_plugin_obj = self.registry.get(pid)
                    prev_installed = copy.deepcopy(self.installed_packages.get(pid))
                    prev_market_state = copy.deepcopy(self.market_state.get(pid))
                    prev_snapshots = list(self.market_snapshots.get(pid, [current_ver] if current_ver else []))
                    prev_tenant_patch = copy.deepcopy(self.tenant_patches.get(pid))
                    prev_override = self.runtime_overrides.get(pid)
                    prev_project_patches = {
                        k: copy.deepcopy(v) for k, v in self.project_patches.items() if k[1] == pid
                    }
                    prev_direct_tools = snapshot_direct_tools_for_owner(pid)
                    should_defer = str(verified_record.get("tier") or "") == "T0" and not self._is_local_package_enabled(
                        pid, meta
                    )
                    reloaded: Any = None
                    try:
                        try:
                            with platform_tool_owner_scope(pid):
                                reloaded = self.loader.load_from_directory(
                                    ver_dir,
                                    asset_base_url=f"/api/v1/plugin-assets/{pid}/{prev_ver}",
                                    defer_entry=should_defer,
                                )
                        except ServiceError:
                            raise
                        except Exception as exc:  # noqa: BLE001 - 快照包坏掉是客户端错误
                            raise ServiceError(
                                "plugin_activation_failed",
                                f"插件 {pid!r} 回滚到 {prev_ver} 后加载失败：{exc}",
                                http_status=400,
                            ) from exc

                        switch_local_package_version(
                            self.plugins_dir,
                            pid,
                            prev_ver,
                            install_record_key=self.install_record_key,
                        )
                        switched_meta = load_local_package_meta(self.plugins_dir, pid) or {}
                        self.registry[pid] = reloaded
                        merged_versions = list(
                            dict.fromkeys([*(switched_meta.get("versions") or []), *prev_snapshots])
                        )
                        enabled_flag = (
                            bool(prev_installed.get("enabled", switched_meta.get("enabled", False)))
                            if isinstance(prev_installed, dict)
                            else bool(switched_meta.get("enabled", False))
                        )
                        updated_pkg = {
                            **switched_meta,
                            "activeVersion": prev_ver,
                            "versions": merged_versions,
                            "enabled": enabled_flag,
                        }
                        updated_pkg.pop("status", None)
                        updated_pkg.pop("loadError", None)
                        self.installed_packages[pid] = updated_pkg
                        if pid in self.market_state:
                            self.market_state[pid]["version"] = prev_ver
                            for field in ("status", "statusLabel", "loadError"):
                                self.market_state[pid].pop(field, None)
                        self.market_snapshots[pid] = merged_versions
                        await self.reload()
                        expected_active = not self.runtime_overrides.get(pid, False) and bool(
                            (self.market_state.get(pid) or {}).get("enabled", False)
                        )
                        entry = next(
                            (e for e in (self.host.entries if self.host else []) if e.id == pid),
                            None,
                        )
                        if expected_active and (entry is None or entry.state != "active"):
                            reason = (
                                entry.reason
                                if entry is not None and entry.reason
                                else f"插件 {pid!r} 回滚到 {prev_ver} 后未激活"
                            )
                            raise ServiceError("plugin_activation_failed", reason, http_status=400)
                    except BaseException as exc:
                        # 切换 / reload 失败：磁盘 meta.json 与全部内存状态一起还原。
                        if prev_meta_bytes is not None:
                            try:
                                tmp = meta_path.with_name(f".{meta_path.name}.{uuid4().hex[:8]}.tmp")
                                try:
                                    tmp.write_bytes(prev_meta_bytes)
                                    os.replace(tmp, meta_path)
                                except BaseException:
                                    tmp.unlink(missing_ok=True)
                                    raise
                            except Exception as restore_exc:  # noqa: BLE001 - 还原失败只记日志
                                logger.warning("回滚插件 %s 的 meta.json 失败: %s", pid, restore_exc)
                        if reloaded is not None and str(verified_record.get("tier") or "") == "T0":
                            try:
                                self.loader.evict_plugin_modules(ver_dir, reloaded.manifest)
                            except Exception as evict_exc:  # noqa: BLE001 - 回滚失败时逐出目标 T0 模块异常只记告警，继续还原原版本
                                logger.warning("回滚失败清理 T0 模块出错 %s: %s", pid, evict_exc)
                        restore_direct_tools_for_owner(pid, prev_direct_tools)
                        if prev_plugin_obj is None:
                            self.registry.pop(pid, None)
                        else:
                            restored_plugin = prev_plugin_obj
                            if (
                                str(getattr(prev_plugin_obj.manifest, "tier", "") or "") == "T0"
                                and not getattr(prev_plugin_obj, "_deferred_entry", False)
                                and current_ver
                                and self._VERSION_RE.match(current_ver)
                            ):
                                cur_dir = plugin_version_dir(self.plugins_dir, pid, current_ver)
                                if cur_dir.is_dir():
                                    try:
                                        with platform_tool_owner_scope(pid):
                                            restored_plugin = self.loader.load_from_directory(
                                                cur_dir,
                                                asset_base_url=f"/api/v1/plugin-assets/{pid}/{current_ver}",
                                                defer_entry=False,
                                            )
                                    except Exception as reload_prev_exc:  # noqa: BLE001 - 回滚失败后重载原 T0 模块异常时退回原插件对象，不掩盖回滚错误
                                        logger.warning(
                                            "回滚失败后重载原 T0 插件 %s@%s 出错: %s",
                                            pid,
                                            current_ver,
                                            reload_prev_exc,
                                        )
                            self.registry[pid] = restored_plugin
                        if prev_installed is None:
                            self.installed_packages.pop(pid, None)
                        else:
                            self.installed_packages[pid] = copy.deepcopy(prev_installed)
                        if prev_market_state is None:
                            self.market_state.pop(pid, None)
                        else:
                            self.market_state[pid] = copy.deepcopy(prev_market_state)
                        if prev_snapshots:
                            self.market_snapshots[pid] = list(prev_snapshots)
                        else:
                            self.market_snapshots.pop(pid, None)
                        if prev_tenant_patch is None:
                            self.tenant_patches.pop(pid, None)
                        else:
                            self.tenant_patches[pid] = copy.deepcopy(prev_tenant_patch)
                        if prev_override is None:
                            self.runtime_overrides.pop(pid, None)
                        else:
                            self.runtime_overrides[pid] = prev_override
                        for k in [k for k in self.project_patches if k[1] == pid]:
                            self.project_patches.pop(k, None)
                        for k, v in prev_project_patches.items():
                            self.project_patches[k] = copy.deepcopy(v)
                        try:
                            await self.reload()
                        except Exception as reload_exc:  # noqa: BLE001 - 还原后 reload 失败只记日志
                            logger.warning("回滚失败后还原 reload 出错 %s: %s", pid, reload_exc)
                        if not isinstance(exc, Exception):
                            raise
                        if isinstance(exc, ServiceError):
                            raise
                        raise ServiceError(
                            "plugin_activation_failed",
                            f"插件 {pid!r} 回滚到 {prev_ver} 后激活失败，已还原为 v{current_ver}：{exc}",
                            http_status=400,
                        ) from exc
        else:
            async with self.lock:
                pid = self.resolve_plugin_id(plugin_id)
                manifest = self._manifest_view(pid)
                if manifest is None:
                    raise ServiceError(
                        "plugin_not_found",
                        f"Unknown plugin: {pid!r}",
                        http_status=404,
                    )
                current_ver = str(manifest.version)
                snaps = self.market_snapshots.setdefault(pid, [current_ver])
                if target_version:
                    prev_ver = str(target_version).strip()
                else:
                    candidates = [v for v in snaps if v != current_ver]
                    prev_ver = candidates[-1] if candidates else snaps[0]
                manifest.version = prev_ver
                if pid in self.market_state:
                    self.market_state[pid]["version"] = prev_ver
        return {
            "ok": True,
            "pluginId": pid,
            "rolledBackTo": prev_ver,
            "migrationNote": "code rolled back to snapshot; database migrations are forward-only",
        }
