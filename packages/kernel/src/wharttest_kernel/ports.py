from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from wharttest_contracts import PluginManifest


@runtime_checkable
class EntitlementPort(Protocol):
    """Kernel port for checking whether a plugin is allowed to activate."""

    def check(self, manifest: PluginManifest) -> tuple[bool, str]: ...


class OpenPlatformEntitlement:
    """Default 2026-11-17 policy: Platform is open-source and has no platform license.
    Plugins self-check their own .lic in setup() or service calls via LicenseContext.
    """

    def check(self, manifest: PluginManifest) -> tuple[bool, str]:
        if manifest.license and manifest.license.sku:
            return True, manifest.license.sku
        return True, "community"


@runtime_checkable
class AuthorizerPort(Protocol):
    """Kernel port for checking if the current principal has a permission point."""

    def allowed(self, permission: str | None) -> bool: ...


@runtime_checkable
class LoggerPort(Protocol):
    """Structured logger port enforcing plugin_id / tenant_id / trace_id / event."""

    def log(self, level: str, event: str, **fields: Any) -> None: ...


@runtime_checkable
class DataStorePort(Protocol):
    """Host-proxied key-value store for T1/T2 plugins (data:store capability).
    Scoped strictly by (tenant_id, plugin_id, namespace).
    """

    def put(self, tenant_id: str, plugin_id: str, namespace: str, key: str, value: dict[str, Any]) -> None: ...
    def get(self, tenant_id: str, plugin_id: str, namespace: str, key: str) -> dict[str, Any] | None: ...
    def list_keys(self, tenant_id: str, plugin_id: str, namespace: str) -> list[str]: ...
    def delete(self, tenant_id: str, plugin_id: str, namespace: str, key: str) -> bool: ...
    def purge_plugin(self, plugin_id: str, tenant_id: str | None = None) -> int: ...
