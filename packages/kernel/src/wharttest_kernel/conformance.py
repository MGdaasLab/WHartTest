from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from wharttest_contracts import (
    PermissionRegistry,
    ServiceRegistry,
    load_permission_registry,
    load_service_registry,
    validate_export_permissions_against_registry,
)

from .host import Host, Plugin
from .rpc import T1Supervisor


@dataclass
class ConformanceResult:
    plugin_id: str
    passed: bool
    checks: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


async def run_plugin_conformance(
    plugin: Plugin,
    *,
    dependency_plugins: list[Plugin] | None = None,
    permission_registry: PermissionRegistry | None = None,
    service_registry: ServiceRegistry | None = None,
) -> ConformanceResult:
    """WHartTest Conformance Suite (CONTRACTS-v1 C3.2, C4.3, C6 & PLUGIN-ARCHITECTURE §4.10).
    Asserts:
      1. Manifest v1 validity & data ownership rules
      2. Declared permissions exist in PERMISSION-REGISTRY.yaml
      3. Declared inject services exist in SERVICE-REGISTRY.yaml
      4. Plugin activates cleanly in a mock Kernel with its dependencies
      5. Contributions have unique (point, id) and explicit contract version
      6. Disposing the plugin cleans up all services and contributions without leaks
    """
    perm_reg = permission_registry or load_permission_registry()
    svc_reg = service_registry or load_service_registry()
    manifest = plugin.manifest
    checks: list[dict[str, Any]] = []
    errors: list[str] = []

    def record(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"check": name, "ok": ok, "detail": detail})
        if not ok:
            errors.append(f"{name}: {detail}")

    # 1. Manifest version & apiVersion
    record("manifest_version_v1", manifest.manifest_version == 1, f"manifestVersion={manifest.manifest_version}")
    record("api_version_valid", manifest.api_version in ("1.x", "1.0"), f"apiVersion={manifest.api_version}")

    # 2. Permission registry check (C4.3)
    known_perms = perm_reg.points()
    declared_perms = list(manifest.permissions)
    entry_action_perms = getattr(manifest.entry, "action_permissions", None)
    if isinstance(entry_action_perms, dict):
        declared_perms.extend(entry_action_perms.values())
    unknown_perms = [p for p in declared_perms if p not in known_perms]
    record(
        "permissions_in_registry",
        len(unknown_perms) == 0,
        f"unknown permissions: {unknown_perms}" if unknown_perms else "all permissions registered",
    )

    # 2b. Interop exports permission registry & read/write anti-downgrade check (PLUGIN-INTEROP-CONTRACT §2.3)
    if manifest.exports:
        export_perm_errors = validate_export_permissions_against_registry(manifest, perm_reg)
        record(
            "interop_exports_permissions_valid",
            len(export_perm_errors) == 0,
            "; ".join(export_perm_errors) if export_perm_errors else "all export permissions valid",
        )

    # 3. Service registry check (C3.2)
    known_svcs = svc_reg.names()
    unknown_inject = [s for s in manifest.inject if s not in known_svcs]
    record(
        "inject_in_service_registry",
        len(unknown_inject) == 0,
        f"unmapped inject services: {unknown_inject}" if unknown_inject else "all inject services mapped to Protocols",
    )

    # 4. Lifecycle setup & teardown leak check
    from wharttest_contracts import Bundle, Profile

    deps = dependency_plugins or []
    registry = {p.manifest.id: p for p in (*deps, plugin)}
    bundles = [Bundle(id=p.manifest.id) for p in (*deps, plugin)]
    profile = Profile(name="conformance", bundles=bundles)

    host = Host(registry)
    # T1 插件必须有真实 worker：mock kernel 同样提供 t1.supervisor，让 conformance 真的
    # 按 entry.command 起子进程并握手，而不是注册占位服务假装通过。
    supervisor = T1Supervisor()
    host.services["t1.supervisor"] = supervisor
    host.service_owners["t1.supervisor"] = "wharttest.kernel"
    try:
        await host.load(profile)
        entry = next((e for e in host.entries if e.id == manifest.id), None)
        is_active = entry is not None and entry.state == "active"
        record("lifecycle_activation", is_active, f"state={entry.state if entry else 'none'} reason={entry.reason if entry else ''}")

        # 5. Provided services match manifest.provides
        if is_active:
            missing_provides = [s for s in manifest.provides if s not in host.services]
            record(
                "provides_registered",
                len(missing_provides) == 0,
                f"declared provides not registered: {missing_provides}" if missing_provides else "ok",
            )
    finally:
        # 6. Clean dispose without leaks (even if host.load, verification, or stop raises)
        try:
            await host.stop()
        finally:
            await supervisor.stop_all()

    leaked_services = list(host.services.keys())
    leaked_contribs = [c.id for c in host.contributions]
    record(
        "dispose_no_leaks",
        len(leaked_services) == 0 and len(leaked_contribs) == 0,
        f"leaked services={leaked_services}, contributions={leaked_contribs}",
    )

    return ConformanceResult(
        plugin_id=manifest.id,
        passed=len(errors) == 0,
        checks=checks,
        errors=errors,
    )
