"""Control-plane runtime (`wharttest_server.runtime`).

Submodule layout:
- ``common``: solution pack registry, manifest tag/route helpers, and plugin HTTP route invoker.
- ``lifecycle_loader``: ``RuntimeLifecycleLoaderMixin`` — bootstrap, persistence, reload/stop, and local package disk verification/loading.
- ``overview_policy``: ``RuntimeOverviewPolicyMixin`` — project scope/placement, project policy options, and dashboard overview.
- ``composition_tokens``: ``RuntimeCompositionTokensMixin`` — UI composition, signed asset/T2 bridge tokens, and host snapshot.
- ``market``: ``RuntimeMarketMixin`` — plugin market catalog/detail, batch operations, update checks, and version rollback.
- ``install_dispatch``: ``RuntimeInstallDispatchMixin`` — offline/catalog install, atomic rollback, uninstall, Doctor, and HTTP/T1 dispatch.
- ``plugin_host_nodes``: execution-node context handed to ``node:read`` T1 plugins in ``_host`` (visibility + `node.exec`, public profile only).
"""

from __future__ import annotations

# 保留包级 time 模块属性，兼容针对组合缓存时间桶的 monkeypatch 测试。
import time as time

from wharttest_ai import (
    DefaultAgentScopeRunner,
    agentscope_version,
    platform_tool_bus,
    register_active_plugin_ai_tools,
)
from wharttest_ai.tools import (
    bind_platform_tool_contributions,
    platform_tool_owner_scope,
    rebind_direct_tool_owner,
    reconcile_platform_tools,
    restore_direct_tools_for_owner,
    snapshot_direct_tools_for_owner,
    unregister_platform_tools_for_owner,
)
from wharttest_contracts import (
    CompositionProject,
    CompositionResponse,
    CompositionTenant,
    CompositionUser,
    JobStatusResponse,
    Patch,
    PatchRow,
    PluginDiagnosticsResponse,
    PluginInstallRequest,
    PluginManifest,
    PluginUninstallRequest,
    Profile,
    ProjectPolicy,
    ServiceError,
)
from wharttest_kernel import (
    CapabilityDeniedError,
    Host,
    KernelError,
    MigrationRunner,
    OpenPlatformEntitlement,
    Plugin,
    PluginLoader,
    T1Supervisor,
    explain_composition,
    load_profile,
)
from wharttest_licensing import (
    LicClaims,
    LicenseContext,
    PluginSelfLicenseManager,
)
from wharttest_plugins import (
    MARKET_CATALOG_METADATA,
    MARKET_ID_TO_PLUGIN_ID,
    PLUGIN_ID_TO_MARKET_ID,
    build_official_plugins,
    is_newer_version,
)
from wharttest_services import (
    CoreServicesContainer,
    DatabasePersistenceManager,
    NodeGatewayService,
    PgPluginNavPlacementStore,
    PluginRuntimeEnvService,
    apply_nav_placements_to_composition,
    build_core_plugins,
    derive_manifest_nav_placement,
)
from wharttest_services.identity import (
    RequestIdentityContext,
    bind_request_context,
    reset_request_context,
)

from ..plugin_packages import (
    ACTIVE_VERSION_HMAC_FIELD,
    PLUGIN_ASSET_TOKEN_BUCKET_SECONDS,
    PLUGIN_ID_RE,
    InstallFileLock,
    _precheck_raw_manifest,
    cleanup_orphan_rollback_dirs,
    commit_replaced_version,
    compute_directory_tree_sha256,
    default_plugins_dir,
    derive_install_record_key,
    extract_and_validate_plugin_package,
    inspect_plugin_package_id,
    list_local_package_metas,
    load_local_package_meta,
    load_trusted_plugin_pubkeys,
    peek_plugin_package_id,
    plugin_root_dir,
    plugin_version_dir,
    remove_local_package_files,
    restore_replaced_version,
    scan_directory_links,
    select_install_record,
    sign_plugin_asset_token,
    sign_t2_bridge_token,
    switch_local_package_version,
    update_local_package_meta,
    verify_active_version_anchor,
    verify_install_record,
    verify_plugin_asset_token_claims,
    verify_plugin_package_signature,
    verify_t2_bridge_token,
    write_local_package_meta,
)
from .common import (
    MONOREPO_ROOT,
    PACK_FILES,
    PACK_LABELS,
    PACKS_DIR,
    PLUGIN_ROUTE_FALLBACK_PERMISSION_ENV,
    _collect_manifest_tags,
    _extract_manifest_entry_route,
    _invoke_http_route_handler,
    _plugin_route_fallback_permission,
    logger,
)
from .composition_tokens import RuntimeCompositionTokensMixin
from .install_dispatch import RuntimeInstallDispatchMixin
from .lifecycle_loader import RuntimeLifecycleLoaderMixin
from .market import RuntimeMarketMixin
from .overview_policy import RuntimeOverviewPolicyMixin


class PlatformRuntime(
    RuntimeLifecycleLoaderMixin,
    RuntimeOverviewPolicyMixin,
    RuntimeCompositionTokensMixin,
    RuntimeMarketMixin,
    RuntimeInstallDispatchMixin,
):
    """Control-plane runtime assembling L0 Kernel, L1 Core Services, L2 Plugins, and L3 Solution Packs."""


# 保留单文件 runtime.py 拆分前的顶层符号重导出，兼容带外插件、运维脚本与测试打桩。
__all__ = [
    "ACTIVE_VERSION_HMAC_FIELD",
    "CapabilityDeniedError",
    "CompositionProject",
    "CompositionResponse",
    "CompositionTenant",
    "CompositionUser",
    "CoreServicesContainer",
    "DatabasePersistenceManager",
    "DefaultAgentScopeRunner",
    "Host",
    "InstallFileLock",
    "JobStatusResponse",
    "KernelError",
    "LicClaims",
    "LicenseContext",
    "MARKET_CATALOG_METADATA",
    "MARKET_ID_TO_PLUGIN_ID",
    "MONOREPO_ROOT",
    "MigrationRunner",
    "NodeGatewayService",
    "OpenPlatformEntitlement",
    "PACKS_DIR",
    "PACK_FILES",
    "PACK_LABELS",
    "PLUGIN_ASSET_TOKEN_BUCKET_SECONDS",
    "PLUGIN_ID_RE",
    "PLUGIN_ID_TO_MARKET_ID",
    "PLUGIN_ROUTE_FALLBACK_PERMISSION_ENV",
    "Patch",
    "PatchRow",
    "PgPluginNavPlacementStore",
    "PlatformRuntime",
    "Plugin",
    "PluginDiagnosticsResponse",
    "PluginInstallRequest",
    "PluginLoader",
    "PluginManifest",
    "PluginRuntimeEnvService",
    "PluginSelfLicenseManager",
    "PluginUninstallRequest",
    "Profile",
    "ProjectPolicy",
    "RequestIdentityContext",
    "RuntimeCompositionTokensMixin",
    "RuntimeInstallDispatchMixin",
    "RuntimeLifecycleLoaderMixin",
    "RuntimeMarketMixin",
    "RuntimeOverviewPolicyMixin",
    "ServiceError",
    "T1Supervisor",
    "_collect_manifest_tags",
    "_extract_manifest_entry_route",
    "_invoke_http_route_handler",
    "_plugin_route_fallback_permission",
    "_precheck_raw_manifest",
    "agentscope_version",
    "apply_nav_placements_to_composition",
    "bind_platform_tool_contributions",
    "bind_request_context",
    "build_core_plugins",
    "build_official_plugins",
    "cleanup_orphan_rollback_dirs",
    "commit_replaced_version",
    "compute_directory_tree_sha256",
    "default_plugins_dir",
    "derive_install_record_key",
    "derive_manifest_nav_placement",
    "explain_composition",
    "extract_and_validate_plugin_package",
    "inspect_plugin_package_id",
    "is_newer_version",
    "list_local_package_metas",
    "load_local_package_meta",
    "load_profile",
    "load_trusted_plugin_pubkeys",
    "logger",
    "peek_plugin_package_id",
    "platform_tool_bus",
    "platform_tool_owner_scope",
    "plugin_root_dir",
    "plugin_version_dir",
    "rebind_direct_tool_owner",
    "reconcile_platform_tools",
    "register_active_plugin_ai_tools",
    "remove_local_package_files",
    "reset_request_context",
    "restore_direct_tools_for_owner",
    "restore_replaced_version",
    "scan_directory_links",
    "select_install_record",
    "sign_plugin_asset_token",
    "sign_t2_bridge_token",
    "snapshot_direct_tools_for_owner",
    "switch_local_package_version",
    "unregister_platform_tools_for_owner",
    "update_local_package_meta",
    "verify_active_version_anchor",
    "verify_install_record",
    "verify_plugin_asset_token_claims",
    "verify_plugin_package_signature",
    "verify_t2_bridge_token",
    "write_local_package_meta",
]
