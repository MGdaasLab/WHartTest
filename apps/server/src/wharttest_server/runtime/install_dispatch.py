"""Offline/catalog plugin installation, atomic rollback, uninstall, diagnostics, and HTTP/T1 dispatch."""

from __future__ import annotations

import asyncio
import copy
import inspect
import os
import re
import shutil
import sys
import time
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from wharttest_ai import current_plugin_tool_host_context
from wharttest_ai.tools import (
    platform_tool_owner_scope,
    restore_direct_tools_for_owner,
    snapshot_direct_tools_for_owner,
    unregister_platform_tools_for_owner,
)
from wharttest_contracts import (
    JobStatusResponse,
    Patch,
    PatchRow,
    PluginDiagnosticsResponse,
    PluginInstallRequest,
    PluginManifest,
    PluginUninstallRequest,
    Profile,
    ServiceError,
)
from wharttest_kernel import (
    CapabilityDeniedError,
    Host,
    KernelError,
    MigrationRunner,
    Plugin,
    PluginLoader,
)
from wharttest_licensing import PluginSelfLicenseManager
from wharttest_plugins import is_newer_version
from wharttest_services import (
    CoreServicesContainer,
    PgPluginNavPlacementStore,
    current_request_context,
)
from wharttest_services.identity import (
    RequestIdentityContext,
    bind_request_context,
    reset_request_context,
)

from ..plugin_packages import (
    PLUGIN_ID_RE,
    commit_replaced_version,
    extract_and_validate_plugin_package,
    inspect_plugin_package_id,
    load_local_package_meta,
    peek_plugin_package_id,
    plugin_root_dir,
    plugin_version_dir,
    remove_local_package_files,
    restore_replaced_version,
    update_local_package_meta,
    write_local_package_meta,
)
from .common import (
    PLUGIN_ROUTE_FALLBACK_PERMISSION_ENV,
    _invoke_http_route_handler,
    _plugin_route_fallback_permission,
    logger,
)
from .api_node_run import maybe_start_api_node_run
from .plugin_host_nodes import (
    plugin_wants_execution_nodes,
    plugin_wants_node_exec,
    resolve_execution_node_context,
    resolve_node_inspect_command,
)

if TYPE_CHECKING:
    from ..plugin_bridge_routes import BridgeAiLimits

# 显式保存来源模块默认函数引用：正常调用与包级 __all__ 解耦，同时兼容测试在
# `wharttest_server.runtime` 命名空间上的 monkeypatch 打桩。
_PACKAGE_HOOK_DEFAULTS: dict[str, Any] = {
    "peek_plugin_package_id": peek_plugin_package_id,
    "inspect_plugin_package_id": inspect_plugin_package_id,
    "extract_and_validate_plugin_package": extract_and_validate_plugin_package,
}

# T1 `_host.aiLimits` 派生结果的短 TTL 缓存。aiLimits 只是插件拼提示词的预算提示，真正的
# 边界是 `host.ai.complete` 每次现算并拒超限，所以模型配置变更后最多 TTL 内生效即可；
# 缓存里只有 6 个整数，不含解密后的凭据（WHTEST-846）。
_T1_AI_LIMITS_TTL_SECONDS = 15.0


def _resolve_package_hook(name: str, fallback: Any) -> Any:
    """Return a monkeypatched callable from `wharttest_server.runtime` if overridden, else `fallback`."""
    runtime_pkg = sys.modules.get(__package__ or "")
    candidate = getattr(runtime_pkg, name, None) if runtime_pkg is not None else None
    if callable(candidate) and candidate is not _PACKAGE_HOOK_DEFAULTS.get(name):
        return candidate
    return fallback


#: 出网目标白名单（WHTEST-826）：插件在清单里声明这个能力位，宿主才会在注入 `_host` 时
#: 附上服务端解析出的项目出网白名单。能力位名遵守 C6.3 的 `<domain>:<action>` 形状。
OUTBOUND_TARGETS_CAPABILITY = "outbound:http"
#: 项目环境（docs/PROJECT-CONFIG.md）：声明这个能力的项目级 T1 插件，宿主会在调用参数带
#: environmentId 时把服务端解析好的环境（全局合并 + 数据库密钥解出）注入 _host.environment。
ENVIRONMENT_CAPABILITY = "environment:read"


def _plugin_wants_environment(manifest: Any) -> bool:
    """True when the host may hand a resolved project environment to this plugin's worker.

    双条件都取自插件清单这份可信声明：声明了 ``environment:read`` 能力位、且客户端作用域是
    project（项目级插件）。平台级插件与未声明能力的插件一律拿不到环境数据。
    """
    if manifest is None:
        return False
    if ENVIRONMENT_CAPABILITY not in (getattr(manifest, "capabilities", None) or []):
        return False
    client = getattr(manifest, "client", None)
    return getattr(client, "scope", None) == "project"


def _plugin_wants_outbound_targets(manifest: Any) -> bool:
    """True when the host may hand the project outbound whitelist to this plugin's worker.

    双条件都取自插件清单这份可信声明：声明了 ``outbound:http`` 能力位、且客户端作用域是
    project（项目级插件）。平台级插件与未声明能力的插件一律拿不到这份策略数据。
    """
    if manifest is None:
        return False
    if OUTBOUND_TARGETS_CAPABILITY not in (getattr(manifest, "capabilities", None) or []):
        return False
    client = getattr(manifest, "client", None)
    return getattr(client, "scope", None) == "project"


class RuntimeInstallDispatchMixin:
    """Offline archive install/rollback, catalog install/upgrade/uninstall, Doctor, and HTTP/T1 dispatch."""

    if TYPE_CHECKING:
        profile_name: str
        core: CoreServicesContainer
        plugins_dir: Path | None
        migrations: MigrationRunner
        loader: PluginLoader
        registry: dict[str, Plugin]
        builtin_plugin_ids: set[str]
        bundled_plugin_ids: set[str]
        plugin_license_managers: dict[str, PluginSelfLicenseManager]
        tenant_patches: dict[str, Patch]
        project_patches: dict[tuple[str, str], Patch]
        runtime_overrides: dict[str, bool]
        installed_packages: dict[str, dict[str, Any]]
        jobs: dict[str, JobStatusResponse]
        host: Host | None
        lock: asyncio.Lock
        _install_lock: asyncio.Lock
        market_snapshots: dict[str, list[str]]
        market_state: dict[str, dict[str, Any]]
        plugin_nav_store: PgPluginNavPlacementStore
        dep_provisioner: Any
        install_record_key: bytes
        _OFFLINE_PACKAGE_SUFFIXES: tuple[str, ...]
        _PLUGIN_ID_RE: re.Pattern[str]
        _VERSION_RE: re.Pattern[str]
        _t1_ai_limits_cache: dict[tuple[str, str], tuple[float, BridgeAiLimits]]
        _t1_ai_limits_inflight: dict[tuple[str, str], asyncio.Task[BridgeAiLimits | None]]

        def allowed(self, permission: str | None) -> bool: ...
        def _record_event(self, event: dict[str, Any]) -> None: ...
        def get_profile(self, name: str | None = None) -> Profile: ...
        def resolve_plugin_id(self, plugin_id: str) -> str: ...
        def _ensure_plugins_dir(self) -> Path: ...
        def _plugin_install_guard(self, plugin_id: str) -> Any: ...
        def _plugin_kind(self, plugin_id: str) -> str: ...
        def _plugin_or_disk_view(self, plugin_id: str) -> Any: ...
        def _set_plugin_enabled_patch(self, pid: str, enabled: bool) -> None: ...
        def _demote_local_t0_to_deferred(self, plugin_id: str) -> None: ...
        def _sync_market_state_from_host(self) -> None: ...
        def _build_missing_interop_exports(self, manifest: Any) -> list[dict[str, Any]]: ...
        async def _ensure_host_consistent_locked(self) -> None: ...
        async def reload(self) -> None: ...
        def is_core_plugin(self, plugin_id: str) -> bool: ...
        async def check_project_plugin_access_async(
            self,
            plugin_id: str,
            *,
            method: str = "GET",
            project_id: str | None = None,
        ) -> None: ...
        async def filter_projects_plugin_access(
            self,
            plugin_id: str,
            project_ids: Sequence[str],
            *,
            method: str = "GET",
        ) -> list[str]: ...

    def _validate_offline_package(
        self,
        filename: str,
        *,
        plugin_id: str | None,
        version: str,
    ) -> tuple[str, str]:
        """Validate an offline plugin package before it touches the runtime.

        A clean base accepts customer packages through this API, so the input has
        to be checked here: a malformed name (empty / path traversal / unsupported
        archive format), an illegal reverse-domain plugin id, or a non-version
        string must fail with 400 instead of registering a broken plugin.
        """
        name = str(filename or "").strip()
        if not name:
            raise ServiceError(
                "offline_package_name_required",
                "离线安装包缺少文件名（filename）",
                http_status=400,
            )
        if name != Path(name).name:
            raise ServiceError(
                "offline_package_name_invalid",
                f"离线安装包文件名 {name!r} 不合法：不允许包含路径",
                http_status=400,
            )
        if not name.lower().endswith(self._OFFLINE_PACKAGE_SUFFIXES):
            raise ServiceError(
                "offline_package_unsupported_format",
                f"离线安装包 {name!r} 格式不受支持，仅支持 .whl / .tar.gz / .tgz / .zip",
                http_status=400,
            )
        ver = str(version or "").strip()
        if not self._VERSION_RE.match(ver):
            raise ServiceError(
                "offline_package_version_invalid",
                f"离线安装包版本号 {ver!r} 不合法，需为 1.2.3 形式的版本",
                http_status=400,
            )
        candidate = (plugin_id or "").strip() or self._infer_offline_plugin_id(name)
        if not self._PLUGIN_ID_RE.match(candidate):
            raise ServiceError(
                "offline_package_plugin_id_invalid",
                f"插件 ID {candidate!r} 不合法，需为反向域名形式（例如 com.customer.scanner）",
                http_status=400,
            )
        return name, candidate

    @staticmethod
    def _infer_offline_plugin_id(filename: str) -> str:
        stem = filename.lower()
        for suffix in (".tar.gz", ".tgz", ".whl", ".zip"):
            if stem.endswith(suffix):
                stem = stem[: -len(suffix)]
                break
        # Drop the trailing version (custom-scanner-1.2.0 -> custom-scanner) and the
        # redundant `customer-` prefix so the id stays `com.customer.<name>`.
        stem = re.sub(r"[-_]v?\d+(\.\d+)*$", "", stem)
        stem = re.sub(r"^customer[-_]", "", stem)
        slug = re.sub(r"[^a-z0-9]+", "-", stem).strip("-")
        return f"com.customer.{slug or 'plugin'}"

    async def install_offline_package(
        self,
        filename: str,
        *,
        plugin_id: str | None = None,
        version: str = "1.0.0",
    ) -> dict[str, Any]:
        package_name, inferred_id = self._validate_offline_package(
            filename,
            plugin_id=plugin_id,
            version=version,
        )
        req = PluginInstallRequest(
            plugin_id=inferred_id,
            version=version,
            package_url=f"offline://{package_name}",
            tier="T1",
            distribution="binary",
            signed=False,
        )
        if inferred_id in self.bundled_plugin_ids:
            raise ServiceError(
                "bundled_plugin_protected",
                f"预置插件 {inferred_id!r} 随部署包维护，不支持通过离线上传覆盖安装",
                http_status=409,
            )
        existing = self.installed_packages.get(inferred_id)
        if existing:
            raise ServiceError(
                "plugin_already_installed",
                f"插件 {inferred_id!r} 已安装，请使用升级接口而不是旧的 JSON 元数据安装",
                http_status=409,
            )
        job = await self.install_plugin(req)
        self.market_state[inferred_id] = {
            "installed": True,
            "enabled": False,  # Offline package without verified cryptographic signature defaults to disabled
            "pending": False,
            "unsigned": True,
            "version": version,
            "latest": version,
            "uninstalled": False,
        }
        return {
            "ok": True,
            "deprecated": True,
            "deprecatedHint": (
                "JSON 元数据离线安装已废弃，请改用 multipart/form-data 上传到 POST /api/v1/plugins/install-offline"
            ),
            "job": job.model_dump(by_alias=True),
            "pluginId": inferred_id,
            "enabled": False,
            "unsigned": True,
        }

    async def install_offline_archive(
        self,
        filename: str,
        data: bytes,
        *,
        plugin_id: str | None = None,
        version: str | None = None,
        trusted_pubkeys: dict[str, bytes] | None = None,
    ) -> dict[str, Any]:
        """Extract, verify, persist on disk, and load a real local plugin package archive.

        整个安装事务按**插件 ID**串行：先在归档里窥探 manifest.id（不落盘），再取该 ID
        的进程内 asyncio 锁 + 跨进程 `InstallFileLock`，然后才解压 / 验签 /
        os.replace 换目录 / 写 meta.json / 改内存状态 / reload。否则两个并发上传同一插件
        会互相覆盖 meta.json、把失败回滚恢复成别人的备份，或删掉成功方的版本目录。
        ID 未知（损坏包）时退化为全局安装串行，仍不允许并发写插件目录。
        """
        peek_fn = _resolve_package_hook("peek_plugin_package_id", peek_plugin_package_id)
        peeked_id = await asyncio.to_thread(peek_fn, filename, data)
        lock_id = (
            plugin_id
            if (plugin_id and PLUGIN_ID_RE.match(plugin_id))
            else (peeked_id if PLUGIN_ID_RE.match(peeked_id or "") else "")
        )
        if not lock_id:
            # 窥探不到清单 ID 时先拿全局安装锁在一次性暂存目录解析完整清单，
            # 再改持该插件 ID 的独占安装锁落盘，确保每条落盘写入都持按插件锁。
            inspect_fn = _resolve_package_hook(
                "inspect_plugin_package_id", inspect_plugin_package_id
            )
            async with self._install_lock:
                lock_id = await asyncio.to_thread(
                    inspect_fn,
                    self._ensure_plugins_dir(),
                    filename,
                    data,
                    loader=self.loader,
                )
        if lock_id in self.bundled_plugin_ids:
            raise ServiceError(
                "bundled_plugin_protected",
                f"预置插件 {lock_id!r} 随部署包维护，不支持通过离线上传覆盖安装",
                http_status=409,
            )
        async with self._plugin_install_guard(lock_id):
            return await self._install_offline_archive_locked(
                filename,
                data,
                plugin_id=plugin_id or lock_id,
                version=version,
                trusted_pubkeys=trusted_pubkeys,
            )

    async def _install_offline_archive_locked(
        self,
        filename: str,
        data: bytes,
        *,
        plugin_id: str | None = None,
        version: str | None = None,
        trusted_pubkeys: dict[str, bytes] | None = None,
    ) -> dict[str, Any]:
        """install_offline_archive 的安装事务本体；调用方必须已持有该插件 ID 的安装锁。"""
        if plugin_id and plugin_id in self.bundled_plugin_ids:
            raise ServiceError(
                "bundled_plugin_protected",
                f"预置插件 {plugin_id!r} 随部署包维护，不支持通过离线上传覆盖安装",
                http_status=409,
            )
        extract_fn = _resolve_package_hook(
            "extract_and_validate_plugin_package",
            extract_and_validate_plugin_package,
        )
        plugins_root = self._ensure_plugins_dir()
        # 解压 + 验签 + 逐文件 sha256 是 CPU/磁盘重活：放到工作线程执行，避免堵住事件循环。
        # 它仍在外层 _install_lock 内（安装事务必须整段串行），但不再进 self.lock——
        # self.lock 只包住「内存状态变更 + reload」，且永远在 _install_lock 之后获取。
        try:
            extracted = await asyncio.to_thread(
                extract_fn,
                plugins_root,
                filename,
                data,
                loader=self.loader,
                builtin_plugin_ids=self.builtin_plugin_ids,
                expected_plugin_id=plugin_id,
                expected_version=version,
                trusted_pubkeys=trusted_pubkeys,
                install_record_key=self.install_record_key,
            )
        except ServiceError as exc:
            # 拒绝前先把「声明了签名但 keyId 不受信任」记成事件，否则这条线索会随异常丢失。
            rejected_key_id = str(getattr(exc, "unknown_key_id", "") or "")
            if rejected_key_id:
                self._record_event(
                    {
                        "event": "plugin.package.unknown_key_id",
                        "plugin": str(getattr(exc, "plugin_id", "") or plugin_id or ""),
                        "keyId": rejected_key_id,
                    }
                )
            raise
        manifest: PluginManifest = extracted["manifest"]
        pid = manifest.id
        unknown_key_id = str(extracted.get("unknownKeyId") or "")
        if unknown_key_id:
            # 签名声明了平台不认识的 keyId：按未签名处理（T0 已在 extract 阶段拒绝），
            # 这里留下可审计的事件，避免「声明了签名却没验过」被静默吞掉。
            self._record_event(
                {
                    "event": "plugin.package.unknown_key_id",
                    "plugin": pid,
                    "keyId": unknown_key_id,
                }
            )
        ver_dir: Path = extracted["versionDir"]
        meta: dict[str, Any] = extracted["meta"]
        verified_signed = bool(extracted.get("signed", False))
        rollback = extracted.get("rollback")
        loaded_new_manifest: PluginManifest | None = None

        # Once `extract_and_validate_plugin_package` swaps `versions/<ver>` onto disk, ANY failure
        # or `asyncio.CancelledError` (even while waiting for `self.lock`) must roll back disk state!
        locked_rollback_state: dict[str, Any] | None = None
        try:
            async with self.lock:
                if pid in self.bundled_plugin_ids:
                    raise ServiceError(
                        "bundled_plugin_protected",
                        f"预置插件 {pid!r} 随部署包维护，不支持通过离线上传覆盖安装",
                        http_status=409,
                    )
                existing = self.market_state.get(pid)
                was_installed = bool(
                    existing and existing.get("installed") and not existing.get("uninstalled")
                )
                was_enabled = bool(was_installed and existing and existing.get("enabled"))
                prev_pkg = self.installed_packages.get(pid)
                prev_signed = bool(
                    prev_pkg.get("signed", False)
                    if isinstance(prev_pkg, dict) and "signed" in prev_pkg
                    else (existing is not None and not bool(existing.get("unsigned", True)))
                )
                unsigned_upgrade = bool(was_installed and not verified_signed)
                if was_installed:
                    downgraded_from_signed = prev_signed and not verified_signed
                    if (
                        (not was_enabled)
                        or (str(manifest.tier or "") == "T0" and not verified_signed)
                        or downgraded_from_signed
                    ):
                        default_disabled = True
                    else:
                        default_disabled = False
                else:
                    default_disabled = (not verified_signed) or (manifest.distribution == "source")
                unsigned_activated = bool((not default_disabled) and (not verified_signed))

                prev_plugin = self.registry.get(pid)
                prev_meta = self.installed_packages.get(pid)
                prev_market_state = copy.deepcopy(self.market_state.get(pid))
                prev_snapshots = list(self.market_snapshots.get(pid, []))
                prev_tenant_patch = self.tenant_patches.get(pid)
                prev_override = self.runtime_overrides.get(pid)
                meta_path = plugin_root_dir(plugins_root, pid) / "meta.json"
                prev_meta_bytes = meta_path.read_bytes() if meta_path.is_file() else None
                had_previous = was_installed or prev_meta is not None
                prev_direct_tools = snapshot_direct_tools_for_owner(pid)
                locked_rollback_state = {
                    "had_previous": had_previous,
                    "prev_meta_bytes": prev_meta_bytes,
                    "prev_plugin": prev_plugin,
                    "prev_meta": prev_meta,
                    "prev_market_state": prev_market_state,
                    "prev_snapshots": prev_snapshots,
                    "prev_tenant_patch": prev_tenant_patch,
                    "prev_override": prev_override,
                    "prev_direct_tools": prev_direct_tools,
                }

                should_defer_t0 = str(manifest.tier or "") == "T0" and default_disabled
                try:
                    with platform_tool_owner_scope(pid):
                        plugin_obj = self.loader.load_from_directory(
                            ver_dir,
                            asset_base_url=f"/api/v1/plugin-assets/{pid}/{manifest.version}",
                            defer_entry=should_defer_t0,
                        )
                except ServiceError:
                    raise
                except Exception as exc:  # noqa: BLE001 - 包内入口坏掉是客户端错误
                    raise ServiceError(
                        "plugin_activation_failed",
                        f"插件 {pid!r}@{manifest.version} 加载失败：{exc}",
                        http_status=400,
                    ) from exc
                loaded_new_manifest = plugin_obj.manifest
                self.registry[pid] = plugin_obj
                self.installed_packages[pid] = {**meta, "enabled": not default_disabled}
                snapshots = list(dict.fromkeys([*prev_snapshots, *meta.get("versions", []), manifest.version]))
                self.market_snapshots[pid] = snapshots
                self.installed_packages[pid]["versions"] = snapshots
                self.market_state[pid] = {
                    "installed": True,
                    "enabled": not default_disabled,
                    "pending": False,
                    "unsigned": not verified_signed,
                    "version": manifest.version,
                    "latest": manifest.version,
                    "uninstalled": False,
                }
                self._set_plugin_enabled_patch(pid, not default_disabled)
                self.runtime_overrides[pid] = default_disabled
                try:
                    await self.reload()
                except ServiceError:
                    raise
                except Exception as exc:  # noqa: BLE001 - 激活阶段异常同样按 400 上报
                    raise ServiceError(
                        "plugin_activation_failed",
                        f"插件 {pid!r}@{manifest.version} 激活失败：{exc}",
                        http_status=400,
                    ) from exc

                entry = next((e for e in (self.host.entries if self.host else []) if e.id == pid), None)
                if not default_disabled and (entry is None or entry.state != "active"):
                    raise ServiceError(
                        "plugin_activation_failed",
                        (entry.reason if entry is not None and entry.reason else "插件启用后未激活"),
                        http_status=400,
                    )

                write_local_package_meta(
                    plugins_root,
                    pid,
                    meta,
                    enabled=not default_disabled,
                    versions=snapshots,
                    install_record_key=self.install_record_key,
                )

                outbox_reason = (
                    "upgraded_unsigned_kept_enabled"
                    if (was_installed and not default_disabled and not verified_signed)
                    else ("installed_disabled_unsigned" if default_disabled else "installed")
                )
                self.core.outbox.append(
                    "plugin.installed@1",
                    {
                        "pluginId": pid,
                        "version": manifest.version,
                        "reason": outbox_reason,
                    },
                    tenant_id=self.core.identity.current_tenant_id,
                    aggregate_id=pid,
                )
                await self.core.outbox.dispatch_pending()
        except BaseException:
            if locked_rollback_state is not None:
                # Re-acquire self.lock if cancelled before lock exited cleanly; we already exited the
                # `async with self.lock:` block above when unwinding here.
                async with self.lock:
                    await self._rollback_offline_install(
                        plugins_root=plugins_root,
                        pid=pid,
                        version=manifest.version,
                        rollback=rollback,
                        loaded_new_manifest=loaded_new_manifest,
                        **locked_rollback_state,
                    )
            else:
                meta_path = plugin_root_dir(plugins_root, pid) / "meta.json"
                await self._rollback_offline_install(
                    plugins_root=plugins_root,
                    pid=pid,
                    version=manifest.version,
                    rollback=rollback,
                    had_previous=pid in self.installed_packages or meta_path.is_file(),
                    prev_meta_bytes=meta_path.read_bytes() if meta_path.is_file() else None,
                    prev_plugin=self.registry.get(pid),
                    prev_meta=self.installed_packages.get(pid),
                    prev_market_state=copy.deepcopy(self.market_state.get(pid)),
                    prev_snapshots=list(self.market_snapshots.get(pid, [])),
                    prev_tenant_patch=self.tenant_patches.get(pid),
                    prev_override=self.runtime_overrides.get(pid),
                    loaded_new_manifest=loaded_new_manifest,
                    prev_direct_tools=None,
                    skip_reload=True,
                )
            raise

        # 成功路径才删除同版本重传留下的旧目录备份；删除磁盘动作放在锁外工作线程执行。
        await asyncio.to_thread(commit_replaced_version, rollback)

        # WHTEST-702: 覆盖安装（含同版本重传）已替换包内容，而完成签名只含
        # version|setupAction|packages、不含内容哈希：必须失效完成记录，否则停用再启用
        # 会命中缓存直接 ready，新包的 setupAction（依赖/模型准备）被静默跳过。
        self.dep_provisioner.forget_completion(pid)

        if was_enabled and default_disabled:
            self._record_event(
                {
                    "event": "plugin.unsigned_upgrade_disabled",
                    "plugin": pid,
                    "version": manifest.version,
                    "downgradedFromSigned": bool(prev_signed),
                }
            )
        elif was_enabled and not default_disabled and not verified_signed:
            self._record_event(
                {
                    "event": "plugin.unsigned_upgrade_kept_enabled",
                    "plugin": pid,
                    "version": manifest.version,
                }
            )
            self.core.audit.record(
                tenant_id=self.core.identity.current_tenant_id,
                actor=self.core.identity.current_user_id,
                action=f"plugin.install.unsigned_upgrade_kept_enabled {pid}",
                plugin_id=pid,
                decision="allow",
                reason="unsigned_upgrade_kept_enabled",
            )

        job = JobStatusResponse(
            job_id=f"job-{uuid4().hex[:10]}",
            plugin_id=pid,
            operation="upgrade" if was_installed else "install",
            state="succeeded",
            message=(
                "upgraded (disabled by default: unsigned package)"
                if was_installed and default_disabled
                else "upgraded"
                if was_installed
                else ("installed (disabled by default)" if default_disabled else "installed")
            ),
        )
        self.jobs[job.job_id] = job
        return {
            "ok": True,
            "job": job.model_dump(by_alias=True),
            "pluginId": pid,
            "name": manifest.name,
            "version": manifest.version,
            "tier": manifest.tier,
            "kind": manifest.kind,
            "enabled": not default_disabled,
            "unsigned": not verified_signed,
            "upgraded": was_installed,
            "unsignedActivated": unsigned_activated,
            "unsignedUpgrade": unsigned_upgrade,
            "snapshots": snapshots,
        }

    async def _rollback_offline_install(
        self,
        *,
        plugins_root: Path,
        pid: str,
        version: str,
        rollback: dict[str, Any] | None,
        had_previous: bool,
        prev_meta_bytes: bytes | None,
        prev_plugin: Any,
        prev_meta: dict[str, Any] | None,
        prev_market_state: dict[str, Any] | None,
        prev_snapshots: list[str],
        prev_tenant_patch: Any,
        prev_override: Any,
        loaded_new_manifest: PluginManifest | None = None,
        prev_direct_tools: list[tuple[str, Any]] | None = None,
        skip_reload: bool = False,
    ) -> None:
        """Restore disk + in-memory state after a failed install / upgrade.

        - 同版本重传：把备份目录换回原位（restore_replaced_version）。
        - 新版本升级：删掉刚落位的新版本目录，activeVersion 回到旧版本，磁盘 meta 还原为
          安装前的原始字节（本事务只在成功后才写 meta，这里只是兜底）。
        """
        new_ver_dir = plugin_version_dir(plugins_root, pid, version)
        if rollback is not None:
            await asyncio.to_thread(restore_replaced_version, plugins_root, pid, version, rollback)
        else:
            # 升级（新版本目录）与首次安装都删掉刚落位的版本目录。
            try:
                await asyncio.to_thread(shutil.rmtree, new_ver_dir, True)
            except Exception as exc:  # noqa: BLE001 - never mask the original error
                logger.warning("失败后清理新版本目录出错 %s@%s: %s", pid, version, exc)
        meta_path = plugin_root_dir(plugins_root, pid) / "meta.json"
        try:
            if prev_meta_bytes is not None:
                meta_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = meta_path.with_name(f".{meta_path.name}.{uuid4().hex[:8]}.tmp")
                try:
                    tmp.write_bytes(prev_meta_bytes)
                    os.replace(tmp, meta_path)
                except BaseException:
                    tmp.unlink(missing_ok=True)
                    raise
            else:
                # 首次安装失败：不保留 enabled=false 的 meta 锚点，彻底回滚成「从未装过」。
                meta_path.unlink(missing_ok=True)
        except Exception as exc:  # noqa: BLE001 - never mask the original error
            logger.warning("安装失败后还原 meta.json 出错 %s: %s", pid, exc)

        if rollback is None and not had_previous:
            # 首次安装失败后连插件根目录一起清掉（versions/ 可能刚被清空、只剩空目录）。
            root_dir = plugin_root_dir(plugins_root, pid)
            try:
                versions_dir = root_dir / "versions"
                has_versions = versions_dir.is_dir() and any(versions_dir.iterdir())
                if root_dir.is_dir() and not has_versions and not (root_dir / "meta.json").exists():
                    await asyncio.to_thread(shutil.rmtree, root_dir, True)
            except OSError as exc:  # noqa: BLE001 - 清理失败不影响回滚结果
                logger.warning("清理安装失败后的插件目录出错 %s: %s", pid, exc)
            self._record_event(
                {
                    "event": "plugin.install.failed_rolled_back",
                    "plugin": pid,
                    "version": version,
                    "reason": "install_failed_rolled_back",
                }
            )

        if loaded_new_manifest is not None and str(getattr(loaded_new_manifest, "tier", "") or "") == "T0":
            try:
                self.loader.evict_plugin_modules(new_ver_dir, loaded_new_manifest)
            except Exception as evict_exc:  # noqa: BLE001 - 回滚逐出失败的新 T0 模块异常只记告警，继续还原旧状态
                logger.warning("安装失败清理 T0 模块出错 %s@%s: %s", pid, version, evict_exc)

        if prev_direct_tools is not None:
            restore_direct_tools_for_owner(pid, prev_direct_tools)
        elif not had_previous:
            unregister_platform_tools_for_owner(pid)

        if prev_plugin is None:
            self.registry.pop(pid, None)
        else:
            restored_plugin = prev_plugin
            prev_ver = str(
                (prev_meta or {}).get("activeVersion")
                or getattr(prev_plugin.manifest, "version", "")
                or ""
            ).strip()
            if (
                str(getattr(prev_plugin.manifest, "tier", "") or "") == "T0"
                and not getattr(prev_plugin, "_deferred_entry", False)
                and prev_ver
                and self._VERSION_RE.match(prev_ver)
            ):
                prev_ver_dir = plugin_version_dir(plugins_root, pid, prev_ver)
                if prev_ver_dir.is_dir():
                    try:
                        with platform_tool_owner_scope(pid):
                            restored_plugin = self.loader.load_from_directory(
                                prev_ver_dir,
                                asset_base_url=f"/api/v1/plugin-assets/{pid}/{prev_ver}",
                                defer_entry=False,
                            )
                    except Exception as reload_prev_exc:  # noqa: BLE001 - 重载旧版 T0 模块失败时退回内存快照对象，不中断回滚
                        logger.warning(
                            "安装失败回滚后重载原 T0 插件 %s@%s 出错: %s",
                            pid,
                            prev_ver,
                            reload_prev_exc,
                        )
            self.registry[pid] = restored_plugin
        if prev_meta is None:
            self.installed_packages.pop(pid, None)
        else:
            self.installed_packages[pid] = prev_meta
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
            self.tenant_patches[pid] = prev_tenant_patch
        if prev_override is None:
            self.runtime_overrides.pop(pid, None)
        else:
            self.runtime_overrides[pid] = prev_override

        if not skip_reload:
            try:
                await self.reload()
            except Exception as exc:  # noqa: BLE001 - never mask the original activation error
                logger.warning("插件 %s 安装失败回滚后 reload 失败: %s", pid, exc)

        self.core.audit.record(
            tenant_id=self.core.identity.current_tenant_id,
            actor=self.core.identity.current_user_id,
            action=f"plugin.install.rollback {pid}",
            plugin_id=pid,
            decision="deny",
            reason=(
                "activation_failed_rolled_back" if had_previous else "install_failed_rolled_back"
            ),
        )

    async def install_plugin(self, req: PluginInstallRequest) -> JobStatusResponse:
        if not self._PLUGIN_ID_RE.match(req.plugin_id):
            raise ServiceError(
                "offline_package_plugin_id_invalid",
                f"插件 ID {req.plugin_id!r} 不合法，需为反向域名形式",
                http_status=400,
            )
        if req.plugin_id in self.builtin_plugin_ids:
            # Built-in plugins ship with the platform; installing an external
            # package under their id would replace the authoritative manifest
            # (and drop its extension points from composition).
            raise ServiceError(
                "builtin_plugin_protected",
                f"Plugin {req.plugin_id!r} is built-in and cannot be installed over; use enable/upgrade instead",
                http_status=409,
            )
        if req.plugin_id in self.bundled_plugin_ids:
            raise ServiceError(
                "bundled_plugin_protected",
                f"预置插件 {req.plugin_id!r} 随部署包维护，不支持通过安装接口覆盖",
                http_status=409,
            )
        # 旧 JSON 元数据安装路径没有任何包可供验签：绝不能用 stub Plugin 覆盖真实本地包，
        # 也不能把客户端声明的 signed 当真（signed 只来自离在线包的 Ed25519 验签结果）。
        existing_local_meta = (
            load_local_package_meta(self.plugins_dir, req.plugin_id) if self.plugins_dir else None
        )
        already_registered = req.plugin_id in self.registry and not bool(
            (self.market_state.get(req.plugin_id) or {}).get("uninstalled", False)
        )
        if req.plugin_id in self.installed_packages or existing_local_meta is not None or already_registered:
            raise ServiceError(
                "plugin_already_installed",
                f"插件 {req.plugin_id!r} 已安装，请使用升级接口而不是旧的 JSON 元数据安装",
                http_status=409,
            )
        if req.distribution == "source" and req.tier == "T0":
            raise ServiceError(
                "source_in_t0_forbidden",
                "Source plugins are forbidden in T0; source distribution requires tier T1 or T2",
                http_status=400,
            )
        if req.distribution == "binary" and req.has_python_source_in_wheel:
            raise ServiceError(
                "binary_contains_source",
                "Binary wheel scan detected .py/.pyc source files; rejected by build gate",
                http_status=400,
            )

        manifest = PluginManifest(
            id=req.plugin_id,
            name=req.plugin_id.split(".")[-1],
            version=req.version,
            kind="integration",
            tier=req.tier,
            distribution=req.distribution,
            **(
                {
                    "source": {
                        "repo": req.package_url or "https://github.com/example/plugin",
                        "ref": f"v{req.version}",
                        "lockfile": "uv.lock",
                        "build": "dockerfile",
                        "license": "WHartTest Open Source License",
                        "checksum": "sha256:1111111111111111",
                    }
                }
                if req.distribution == "source"
                else {}
            ),
        )

        async def _installed_setup(ctx: Any, config: dict[str, Any]) -> None:
            return None

        if manifest.id not in self.registry:
            self.registry[manifest.id] = Plugin(manifest=manifest, setup=_installed_setup)
        # 客户端声明一律忽略：这条路径没有包可验签，装进来就是未验签（CONTRACTS-v1 C4.2）。
        default_disabled = True
        declared_unsigned = True
        # Insert a composition row so the installed plugin really joins the host
        # inventory/composition; an id-only patch would only edit existing rows.
        self.tenant_patches[manifest.id] = Patch(
            insert=[PatchRow(id=manifest.id, disabled=default_disabled)],
            layer="tenant_policy",
        )
        catalog = self.market_state.get(manifest.id)
        if catalog is None:
            self.market_state[manifest.id] = {
                "installed": True,
                "enabled": not default_disabled,
                "pending": False,
                "unsigned": declared_unsigned,
                "version": manifest.version,
                "latest": manifest.version,
                "uninstalled": False,
            }
        else:
            catalog["installed"] = True
            catalog["enabled"] = not default_disabled
            catalog["unsigned"] = declared_unsigned
            catalog["version"] = manifest.version
            catalog["uninstalled"] = False
            if not catalog.get("latest") or is_newer_version(manifest.version, str(catalog["latest"])):
                catalog["latest"] = manifest.version
        self.core.outbox.append(
            "plugin.installed@1",
            {
                "pluginId": manifest.id,
                "version": manifest.version,
                "reason": "installed_disabled_unsigned" if default_disabled else "installed",
            },
            tenant_id=self.core.identity.current_tenant_id,
            aggregate_id=manifest.id,
        )
        await self.core.outbox.dispatch_pending()
        job = JobStatusResponse(
            job_id=f"job-{uuid4().hex[:10]}",
            plugin_id=manifest.id,
            operation="install",
            state="succeeded",
            message="installed (disabled by default)" if default_disabled else "installed",
        )
        self.jobs[job.job_id] = job
        await self.reload()
        return job

    async def upgrade_plugin(self, plugin_id: str, new_version: str = "2.0.0") -> JobStatusResponse:
        pid = self.resolve_plugin_id(plugin_id)
        if pid in self.bundled_plugin_ids:
            raise ServiceError(
                "bundled_plugin_protected",
                f"预置插件 {pid!r} 随部署版本维护，不支持在线升级覆盖",
                http_status=409,
            )
        if pid in self.installed_packages:
            # 本地包的版本只能通过重新上传离线包替换：市场升级接口改不了磁盘内容，
            # 假装改个版本号只会让 meta/registry 与真实文件对不上。
            raise ServiceError(
                "plugin_upgrade_requires_package",
                f"插件 {pid!r} 是本地安装包，请重新上传新版本离线包完成升级（市场升级接口只改元数据）",
                http_status=400,
            )
        plugin = self.registry.get(pid)
        if plugin is None:
            raise ServiceError(
                "plugin_not_loaded",
                f"插件 {pid!r} 未装载，无法升级",
                http_status=409,
            )
        mgr = self.plugin_license_managers.get(pid)
        if mgr:
            st = mgr.evaluate_status()
            if not st.upgrade_allowed:
                raise ServiceError(
                    "maintenance_expired_upgrade_locked",
                    f"Plugin {pid} perpetual license maintenance period has expired; current version remains usable but upgrade is locked",
                    http_status=403,
                )
        catalog = self.market_state.get(pid)
        if catalog is not None and (catalog.get("uninstalled", False) or not catalog.get("installed", False)):
            raise ServiceError(
                "plugin_not_installed",
                f"Plugin {pid!r} is not installed; install or enable it before upgrading",
                http_status=400,
            )
        prev_version = plugin.manifest.version
        plugin.manifest.version = new_version
        if catalog is not None:
            catalog["version"] = new_version
            catalog["uninstalled"] = False
            if not catalog.get("latest") or is_newer_version(new_version, str(catalog["latest"])):
                catalog["latest"] = new_version
            snapshots = self.market_snapshots.setdefault(pid, [])
            if not snapshots:
                snapshots.append(prev_version)
            if new_version not in snapshots:
                snapshots.append(new_version)
        job = JobStatusResponse(
            job_id=f"job-{uuid4().hex[:10]}",
            plugin_id=pid,
            operation="upgrade",
            state="succeeded",
            rollback_snapshot=f"snap-{pid}-{prev_version}",
            message=f"upgraded from {prev_version} to {new_version}",
        )
        self.jobs[job.job_id] = job
        return job

    async def uninstall_plugin(self, plugin_id: str, req: PluginUninstallRequest) -> dict[str, Any]:
        """Uninstall with the same per-plugin lock as install / rollback / enable.

        锁序固定为：按插件文件锁 → self.lock。这样「一边 purge 删目录、一边安装换目录」
        不会互相踩，也不需要调用方在 rt.lock 外面再包一层。
        """
        pid = self.resolve_plugin_id(plugin_id)
        if pid in self.bundled_plugin_ids:
            raise ServiceError(
                "bundled_uninstall_forbidden",
                f"Bundled plugin {pid!r} is pre-installed with this deployment and cannot be uninstalled",
                http_status=400,
            )
        if pid in self.builtin_plugin_ids or self._plugin_kind(pid) == "core":
            # Ensure any prior incomplete reload self-heals even on this early-exit path.
            async with self._plugin_install_guard(pid):
                async with self.lock:
                    await self._ensure_host_consistent_locked()
            raise ServiceError(
                "core_uninstall_forbidden",
                f"Core plugin {pid!r} owns primary master data and cannot be uninstalled",
                http_status=400,
            )
        await self.dep_provisioner.cancel(pid)
        async with self._plugin_install_guard(pid):
            async with self.lock:
                result = await self._uninstall_plugin_locked(plugin_id, req)
        await self.dep_provisioner.cancel(pid)
        # 卸载可能删掉已落盘的依赖 / 模型（purge），完成记录必须失效，重装后重新准备（WHTEST-693）。
        self.dep_provisioner.forget_completion(pid)
        return result

    async def _uninstall_plugin_locked(
        self, plugin_id: str, req: PluginUninstallRequest, *, skip_reload: bool = False
    ) -> dict[str, Any]:
        await self._ensure_host_consistent_locked()
        pid = self.resolve_plugin_id(plugin_id)
        if pid in self.bundled_plugin_ids:
            raise ServiceError(
                "bundled_uninstall_forbidden",
                f"Bundled plugin {pid!r} is pre-installed with this deployment and cannot be uninstalled",
                http_status=400,
            )
        if pid in self.builtin_plugin_ids or self._plugin_kind(pid) == "core":
            raise ServiceError(
                "core_uninstall_forbidden",
                f"Core plugin {pid!r} owns primary master data and cannot be uninstalled",
                http_status=400,
            )
        manifest_unreadable = False
        try:
            plugin = self._plugin_or_disk_view(pid)
        except ServiceError as exc:
            if exc.code != "plugin_not_loaded" or pid not in self.installed_packages:
                raise
            pkg = self.installed_packages.get(pid) or {}
            if str(pkg.get("kind") or "") == "core" or str(pkg.get("dataClass") or "") == "primary":
                raise ServiceError(
                    "core_uninstall_forbidden",
                    f"Core plugin {pid!r} owns primary master data and cannot be uninstalled",
                    http_status=400,
                ) from exc
            manifest_unreadable = True
            logger.warning(
                "卸载未装载本地插件 %s 时磁盘清单缺失或损坏，按辅助模块执行清理 (retention=%s)",
                pid,
                req.retention,
            )
            plugin = SimpleNamespace(
                id=pid,
                manifest=PluginManifest(
                    id=pid,
                    name=str(pkg.get("name") or pid),
                    version=str(pkg.get("activeVersion") or "0.0.0"),
                    kind="module",
                    tier="T2",
                    distribution="binary",
                    data={"class": "none"},
                ),
            )
        if plugin.manifest.kind == "core" or plugin.manifest.effective_data_class == "primary":
            raise ServiceError(
                "core_uninstall_forbidden",
                f"Core plugin {pid!r} owns primary master data and cannot be uninstalled",
                http_status=400,
            )
        # Check if any active plugin depends on services provided by this plugin
        if self.host:
            for entry in self.host.entries:
                if entry.id != pid and entry.state == "active" and entry.manifest:
                    overlap = set(entry.manifest.inject) & set(plugin.manifest.provides)
                    if overlap:
                        raise ServiceError(
                            "plugin_has_dependents",
                            f"Cannot uninstall {pid!r}: active plugin {entry.id!r} depends on {sorted(overlap)}",
                            http_status=409,
                        )
        if manifest_unreadable:
            disposition = f"manifest_unreadable:{req.retention}"
        else:
            try:
                disposition = self.migrations.dispose_plugin_data(plugin.manifest, policy=req.retention)
            except KernelError as exc:
                raise ServiceError(exc.code, exc.message, http_status=400) from exc

        if req.retention in ("export", "purge"):
            await self.core.data_store.purge_plugin_async(pid)

        was_local_package = pid in self.installed_packages
        existing_plugin = self.registry.get(pid)
        active_ver = str(
            (self.installed_packages.get(pid) or {}).get("activeVersion")
            or getattr(getattr(existing_plugin, "manifest", None), "version", "")
            or ""
        ).strip()

        if was_local_package and req.retention == "purge":
            await self.plugin_nav_store.delete_plugin_all_tenants_async(pid)
            self.installed_packages.pop(pid, None)
            self.registry.pop(pid, None)
            self.market_state.pop(pid, None)
            self.market_snapshots.pop(pid, None)
            self.tenant_patches.pop(pid, None)
            self.runtime_overrides.pop(pid, None)
            for proj_key in [k for k in self.project_patches if k[1] == pid]:
                self.project_patches.pop(proj_key, None)
            # Purge always reloads first so active plugin / T1 worker stops before its cwd is deleted.
            await self.reload()
            if (
                existing_plugin is not None
                and str(getattr(existing_plugin.manifest, "tier", "") or "") == "T0"
                and self.plugins_dir is not None
                and active_ver
                and self._VERSION_RE.match(active_ver)
            ):
                ver_dir = plugin_version_dir(self.plugins_dir, pid, active_ver)
                self.loader.evict_plugin_modules(ver_dir, existing_plugin.manifest)
            unregister_platform_tools_for_owner(pid)
            if self.plugins_dir is not None:
                await asyncio.to_thread(remove_local_package_files, self.plugins_dir, pid)
        else:
            if was_local_package and self.plugins_dir is not None:
                update_local_package_meta(self.plugins_dir, pid, enabled=False)
                self.installed_packages[pid]["enabled"] = False
            self.runtime_overrides[pid] = True
            # Record the uninstall at tenant level: runtime overrides are cleared on
            # profile switch, and a stale override would resurrect the plugin menu.
            self._set_plugin_enabled_patch(pid, False)
            catalog = self.market_state.get(pid)
            if catalog is not None:
                catalog["installed"] = False
                catalog["enabled"] = False
                catalog["uninstalled"] = True
            self._demote_local_t0_to_deferred(pid)
            if not skip_reload:
                await self.reload()
        return {
            "uninstalled": True,
            "pluginId": pid,
            "dataDisposition": disposition,
        }

    def diagnostics(self, plugin_id: str) -> PluginDiagnosticsResponse:
        self._sync_market_state_from_host()
        pid = self.resolve_plugin_id(plugin_id)
        plugin = self._plugin_or_disk_view(pid)
        profile = self.get_profile(self.profile_name)
        report = self.loader.doctor(self.registry, profile)
        entry = next((e for e in (self.host.entries if self.host else []) if e.id == pid), None)
        missing_svcs = [
            s for s in plugin.manifest.inject if not self.host or s not in self.host.services
        ]
        missing_exports = self._build_missing_interop_exports(plugin.manifest)
        plugin_findings = [f.message for f in report.findings if f.plugin_id == pid]
        return PluginDiagnosticsResponse(
            plugin_id=pid,
            state=entry.state if entry else "disabled",
            tier=plugin.manifest.tier,
            distribution=plugin.manifest.distribution,
            compatible=plugin.manifest.api_version in self.loader.supported_api_versions,
            missing_services=missing_svcs,
            missing_exports=missing_exports,
            service_providers=report.service_providers,
            reason=entry.reason if entry else "",
            logs=plugin_findings,
        )

    async def invoke_service_action(
        self,
        service_name: str,
        action: str,
        payload: dict[str, Any] | None = None,
        *,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        if not self.host:
            raise ServiceError("runtime_not_ready", "Runtime is not ready", http_status=409)
        instance = self.host.services.get(service_name)
        if instance is None:
            raise ServiceError("plugin_not_active", f"Service {service_name!r} is not active", http_status=404)

        # Service actions exposed by the base. A plugin that provides a service
        # must register its action here; unknown services/actions return readable
        # 404/400 errors instead of leaking a traceback.
        action_map: dict[str, dict[str, tuple[str, Any]]] = {
            "projects": {
                "list": ("project.view", lambda svc, p: svc.list()),
                "count": ("project.view", lambda svc, p: {"count": svc.count()}),
            },
        }

        svc_actions = action_map.get(service_name, {})
        if action not in svc_actions:
            raise ServiceError(
                "action_not_allowed",
                f"Action {action!r} is not allowed on {service_name!r}",
                http_status=400,
            )
        perm, fn = svc_actions[action]
        owner = self.host.service_owners.get(service_name)
        if not self.allowed(perm):
            self.core.audit.record(
                tenant_id=self.core.identity.current_tenant_id,
                actor=self.core.identity.current_user_id,
                action=f"{service_name}.{action}",
                plugin_id=owner,
                decision="deny",
                reason=f"permission_denied:{perm}",
            )
            raise ServiceError("permission_denied", f"Missing permission: {perm}", http_status=403)
        if owner and not self.is_core_plugin(owner):
            method_kind = "GET" if action in ("list", "count", "get") else "POST"
            await self.check_project_plugin_access_async(owner, method=method_kind, project_id=project_id)

        res = fn(instance, payload or {})
        if inspect.isawaitable(res):
            res = await res
        owner = self.host.service_owners.get(service_name)
        self.core.audit.record(
            tenant_id=self.core.identity.current_tenant_id,
            actor=self.core.identity.current_user_id,
            action=f"{service_name}.{action}",
            plugin_id=owner,
            decision="allow",
        )
        self._record_event(
            {
                "at": datetime.now().strftime("%H:%M:%S"),
                "event": "service.invoked",
                "service": service_name,
                "action": action,
                "plugin": owner,
            }
        )
        return {"ok": True, "service": service_name, "action": action, "result": res}

    def _authorize_plugin_route(
        self,
        plugin_id: str,
        entry: Any,
        contrib_permission: str | None,
        *,
        method: str,
        route_label: str,
    ) -> None:
        """Authorize a plugin HTTP route with a host-level default-deny fallback.

        Order: authenticated principal -> http.route permission -> manifest any-of
        permissions -> host fallback permission (env) -> deny as undeclared. A plugin
        that declares no permission is a plugin configuration defect, so platform
        admins are denied too until the plugin or the operator declares one.
        """
        if not self.core.identity.current_user_id:
            raise ServiceError(
                "unauthenticated",
                "未登录或会话已失效，请重新登录",
                http_status=401,
            )
        if contrib_permission:
            if self.allowed(contrib_permission):
                return
            raise ServiceError(
                "permission_denied",
                f"Missing permission: {contrib_permission}",
                http_status=403,
            )

        manifest = getattr(entry, "manifest", None)
        declared = [str(p) for p in (getattr(manifest, "permissions", None) or []) if str(p).strip()]
        if declared:
            if any(self.allowed(p) for p in declared):
                return
            raise ServiceError(
                "permission_denied",
                f"Missing permission: any of {', '.join(declared)}",
                http_status=403,
            )

        fallback_permission = _plugin_route_fallback_permission()
        if fallback_permission:
            if self.allowed(fallback_permission):
                return
            raise ServiceError(
                "permission_denied",
                (
                    f"Missing permission: {fallback_permission} "
                    f"(宿主兜底权限点，插件 {plugin_id!r} 未声明路由权限)"
                ),
                http_status=403,
            )

        self._record_event(
            {
                "at": datetime.now().strftime("%H:%M:%S"),
                "event": "plugin.http.denied",
                "plugin": plugin_id,
                "method": method.upper(),
                "path": route_label,
                "reason": "permission_undeclared",
            }
        )
        raise ServiceError(
            "plugin_route_permission_undeclared",
            (
                f"插件 {plugin_id!r} 的路由 /{route_label} 未声明权限："
                "插件需在 http.route 贡献点或 manifest permissions 声明权限，"
                f"或运维显式设置 {PLUGIN_ROUTE_FALLBACK_PERMISSION_ENV}"
            ),
            http_status=403,
        )

    @staticmethod
    def _t1_action_permission(entry: Any, t1_contrib: Any, action: str) -> str | None:
        """The permission one T1 worker action falls under, resolved the same way for every caller.

        The per-action table wins: a declared table makes an undeclared action need
        `plugin.manage` instead of falling back to broad manifest any-of permissions. A plugin
        that declares no table keeps the contribution's own permission (None = manifest any-of).
        """
        declared = getattr(getattr(entry, "manifest", None), "entry", None)
        action_perms = getattr(declared, "action_permissions", None) or {}
        if not (isinstance(action_perms, dict) and action_perms):
            return getattr(t1_contrib, "permission", None)
        normalized = {
            str(key).strip().strip("/").lower(): str(value).strip()
            for key, value in action_perms.items()
            if str(value).strip()
        }
        action_key = str(action or "").strip().strip("/").lower()
        if action_key in normalized:
            return normalized[action_key]
        if "*" in normalized:
            return normalized["*"]
        return "plugin.manage"

    def t1_action_declared(self, plugin_id: str, action: str) -> bool:
        """Whether the plugin's manifest lists ``action`` under ``entry.actionPermissions``.

        An optional worker capability is switched on by this declaration (the project list's batch
        counts): a plugin package older than the host does not have the action, and calling it would
        only fail closed to ``plugin.manage``. The lookup normalizes the way ``_t1_action_permission``
        does, so the two never disagree about what the manifest declares.
        """
        host = self.host
        entry = next((e for e in (host.entries if host else []) if e.id == plugin_id), None)
        action_perms = getattr(
            getattr(getattr(entry, "manifest", None), "entry", None), "action_permissions", None
        )
        if not (isinstance(action_perms, dict) and action_perms):
            return False
        action_key = str(action or "").strip().strip("/").lower()
        for key, value in action_perms.items():
            if not str(value).strip():
                continue
            normalized = str(key).strip().strip("/").lower()
            if normalized in (action_key, "*"):
                return True
        return False

    def plugin_tool_action_allowed(self, plugin_id: str, action: str) -> bool:
        """May the caller run this plugin action through an `aiTools` model call?

        The tool invoker talks to the T1 worker directly and never passes the HTTP gate, so the
        gate is applied here by hand: an `aiTools` entry grants nothing beyond what
        `entry.actionPermissions` already gives the caller for its action. No plugin, no live
        worker, no caller or no permission → False (fail-closed).

        Who the caller is: the bound request identity when there is one (a chat turn, a plugin
        AI job, a scheduled run). A tool invoked outside any request (a direct call, a test) is
        answered for the user in the pinned host scope instead — the same server-verified
        `userId` the worker is about to receive in `_host`. With neither, the identity service
        would fall back to its built-in default admin, which is no basis for a decision: refused.
        """
        host = self.host
        entry = next((e for e in (host.entries if host else []) if e.id == plugin_id), None)
        contrib = next(
            (
                c
                for c in (host.contributions if host else [])
                if c.plugin_id == plugin_id and c.point == "t1.client" and c.value is not None
            ),
            None,
        )
        if entry is None or contrib is None:
            return False
        permission = self._t1_action_permission(entry, contrib, action)
        if current_request_context() is not None:
            return self._action_granted(plugin_id, entry, permission, action)
        pinned = current_plugin_tool_host_context() or {}
        record = self.core.identity._users.get(str(pinned.get("userId") or ""))
        if not isinstance(record, dict):
            return False
        token = bind_request_context(
            RequestIdentityContext(
                user_id=str(record.get("id") or pinned.get("userId") or ""),
                tenant_id=str(pinned.get("tenantId") or record.get("tenantId") or "t-1"),
                role=str(record.get("role") or ""),
                display_name=str(pinned.get("userDisplayName") or record.get("displayName") or ""),
                email=str(record.get("email") or ""),
                org_id=str(record.get("orgId") or ""),
            )
        )
        try:
            return self._action_granted(plugin_id, entry, permission, action)
        finally:
            reset_request_context(token)

    async def plugin_tool_project_access_allowed(
        self, plugin_id: str, method: str, host_scope: dict[str, Any]
    ) -> None:
        """Apply the project-level plugin policy to direct model/MCP `aiTools` calls.

        The HTTP dispatch path checks this before a worker call; model tools bypass dispatch, so
        without this gate a plugin denied by the project could still read/write through MCP.
        """
        if host_scope.get("projectMissing"):
            raise ServiceError(
                "project_not_found",
                "项目不存在或当前账号无权访问，已拒绝执行。",
                http_status=404,
            )
        project_id = str(host_scope.get("projectId") or "").strip() or self.effective_project_id()
        await self.check_project_plugin_access_async(
            plugin_id, method=method, project_id=project_id
        )

    def _action_granted(self, plugin_id: str, entry: Any, permission: str | None, action: str) -> bool:
        try:
            self._authorize_plugin_route(
                plugin_id, entry, permission, method="POST", route_label=f"aiTools:{action}"
            )
        except ServiceError:
            return False
        return True

    async def _resolve_t1_ai_limits(self, tenant_id: str, project_id: str) -> BridgeAiLimits:
        """Return the ``_host.aiLimits`` budget for T1 dispatch, cached per (tenant, project).

        Every T1 call (read-only polls included) used to hit PG and AES-GCM-decrypt each project
        model credential just to derive these advisory budgets (WHTEST-846). The limits are only a
        prompt-building hint: ``host.ai.complete`` re-resolves the model per call and is the
        enforcing boundary, so bounded staleness is safe. Concurrent callers share one in-flight
        lookup; a failed lookup is never cached so recovery stays immediate.
        """
        from ..plugin_bridge_routes import resolve_bridge_ai_limits

        key = (tenant_id, project_id)
        cached = self._t1_ai_limits_cache.get(key)
        if cached is not None and time.monotonic() - cached[0] < _T1_AI_LIMITS_TTL_SECONDS:
            return cached[1]
        inflight = self._t1_ai_limits_inflight.get(key)
        if inflight is None:
            inflight = asyncio.create_task(self._compute_t1_ai_limits(*key))
            self._t1_ai_limits_inflight[key] = inflight
            inflight.add_done_callback(lambda _task: self._t1_ai_limits_inflight.pop(key, None))
        limits = await inflight
        return limits if limits is not None else resolve_bridge_ai_limits(None)

    async def _compute_t1_ai_limits(self, tenant_id: str, project_id: str) -> BridgeAiLimits | None:
        """Resolve the project's effective chat model and derive limits; ``None`` marks a failed lookup."""
        from ..plugin_bridge_routes import resolve_bridge_ai_limits

        try:
            policy = self.core.identity.get_project_policy(project_id)
            proj_models = None
            proj_cfg_svc = getattr(self.core, "project_config", None)
            if project_id and proj_cfg_svc is not None and hasattr(
                proj_cfg_svc, "list_project_models_runtime"
            ):
                proj_models = await proj_cfg_svc.list_project_models_runtime(tenant_id, project_id)
            model_cfg = self.core.ai_gateway.resolve_chat_model(
                None, project_policy=policy, project_models=proj_models
            )
        except Exception:  # noqa: BLE001 - 未配置模型或读失败时安全回落默认预算，不阻断插件调用
            return None
        limits = resolve_bridge_ai_limits(model_cfg)
        self._t1_ai_limits_cache[(tenant_id, project_id)] = (time.monotonic(), limits)
        return limits

    async def dispatch_plugin_http(
        self,
        plugin_id: str,
        method: str,
        subpath: str,
        *,
        query: dict[str, Any],
        body: Any,
        headers: dict[str, str],
        project_id: str | None = None,
        host_project_ids: Sequence[str] | None = None,
        host_extra: dict[str, Any] | None = None,
    ) -> Any:
        """Dispatch /api/v1/x/{plugin_id}/{subpath} to active T0 http.route or T1 RPC worker.

        ``host_project_ids`` is host-internal and never set by the HTTP gateway: a multi-project
        action receives the list as the server-authorized ``_host.projectIds``. Every project in it
        still passes the project-level plugin access check on its own (one nav read for the whole
        batch); the ones that do not are left out, so their callers keep their own stored values.
        With a list, ``project_id`` only names the context project of the call. Only a T1 worker
        action takes a list: a T0 ``http.route`` handler never receives it, so such a call is refused.
        ``host_extra`` is host-internal too: trusted keys merged into ``_host`` after the client-supplied
        one is stripped (the project-overview metric dispatch injects ``projectVersions`` this way).
        Like ``host_project_ids``, it only reaches T1 worker actions.
        """
        if not self.host:
            raise ServiceError("runtime_not_ready", "Runtime is not ready", http_status=409)

        pid = self.resolve_plugin_id(plugin_id)
        entry = next((e for e in self.host.entries if e.id == pid), None)
        if entry is None or entry.state != "active":
            raise ServiceError("plugin_not_active", f"插件 {pid!r} 未启用", http_status=404)
        scoped_project_ids: list[str] = []
        if host_project_ids is None:
            await self.check_project_plugin_access_async(pid, method=method, project_id=project_id)
        else:
            scoped_project_ids = await self.filter_projects_plugin_access(
                pid, host_project_ids, method=method
            )

        safe_headers = {
            k: v
            for k, v in headers.items()
            if k.lower()
            not in (
                "authorization",
                "cookie",
                "x-api-key",
                "proxy-authorization",
                "x-wharttest-t2-bridge",
            )
        }
        norm_subpath = subpath.strip("/")
        verb = method.upper()
        path_matched_method_mismatch = False

        # 1. T0 http.route contributions
        for contrib in self.host.contributions:
            if contrib.plugin_id != pid or contrib.point != "http.route":
                continue
            route_path = str(contrib.data.get("path") or "").strip("/")
            if route_path != norm_subpath:
                continue
            raw_methods = contrib.data.get("methods") or contrib.data.get("method")
            if raw_methods is not None:
                if isinstance(raw_methods, str):
                    allowed_verbs = {raw_methods.strip().upper()}
                else:
                    allowed_verbs = {str(m).strip().upper() for m in raw_methods}
                if "*" not in allowed_verbs and verb not in allowed_verbs:
                    path_matched_method_mismatch = True
                    continue

            self._authorize_plugin_route(
                pid,
                entry,
                contrib.permission,
                method=verb,
                route_label=norm_subpath,
            )

            if host_project_ids is not None or host_extra is not None:
                # 多项目清单只交给 T1 worker 动作：T0 路由处理器收不到它，带着清单调过来是调用方用错了，直接拒绝。
                raise ServiceError(
                    "invalid_plugin_action",
                    "多项目调用只支持 T1 worker 动作",
                    http_status=400,
                )

            handler = contrib.value
            if not callable(handler):
                return handler

            req_ctx = {
                "method": verb,
                "path": f"/{norm_subpath}" if norm_subpath else "/",
                "subpath": norm_subpath,
                "query": query,
                "body": body,
                "headers": safe_headers,
                "tenantId": self.core.identity.current_tenant_id,
                "userId": self.core.identity.current_user_id,
            }
            plugin_ctx = next((c for c in self.host.contexts if c.plugin_id == pid), None)
            with platform_tool_owner_scope(pid, ctx=plugin_ctx):
                result = await _invoke_http_route_handler(handler, req_ctx)
                if inspect.isawaitable(result):
                    result = await result
            self._record_event(
                {
                    "at": datetime.now().strftime("%H:%M:%S"),
                    "event": "plugin.http.invoked",
                    "plugin": pid,
                    "method": verb,
                    "path": norm_subpath,
                }
            )
            return result

        if path_matched_method_mismatch:
            raise ServiceError(
                "method_not_allowed",
                f"HTTP method {verb} is not allowed on /api/v1/x/{pid}/{norm_subpath}",
                http_status=405,
            )

        # 2. T1 subprocess RPC worker forwarding
        t1_contrib = next(
            (c for c in self.host.contributions if c.plugin_id == pid and c.point == "t1.client"),
            None,
        )
        if t1_contrib is not None and t1_contrib.value is not None:
            raw_segments = [seg for seg in norm_subpath.split("/") if seg]
            if any(seg in (".", "..") for seg in raw_segments):
                raise ServiceError(
                    "invalid_plugin_action",
                    "插件动作路径不允许包含相对路径段",
                    http_status=400,
                )
            action = "/".join(raw_segments) or "index"
            entry_spec = getattr(getattr(entry, "manifest", None), "entry", None)
            # Fail-closed permission for the worker action (see `_t1_action_permission`).
            effective_permission = self._t1_action_permission(entry, t1_contrib, action)
            self._authorize_plugin_route(
                pid,
                entry,
                effective_permission,
                method=verb,
                route_label=action,
            )
            client = t1_contrib.value
            raw_timeout = getattr(entry_spec, "timeout", None)
            rpc_timeout = (
                max(1.0, min(120.0, float(raw_timeout)))
                if isinstance(raw_timeout, (int, float))
                else 5.0
            )
            if isinstance(body, dict):
                payload = {**query, **body}
            elif body not in (None, ""):
                payload = {**query, "body": body}
            else:
                payload = dict(query)
            # 永远剥离客户端伪造的 _host，再注入服务端已鉴权的上下文（项目 ID 来自桥接令牌或当前有效项目）。
            payload.pop("_host", None)
            tenant_id = self.core.identity.current_tenant_id or "t-1"
            resolved_project_id = (project_id or "").strip() or self.effective_project_id()
            uid = self.core.identity.current_user_id or "u-admin"
            user_rec = self.core.identity._users.get(uid)
            display_name = (
                str(user_rec.get("displayName") or "").strip()
                if isinstance(user_rec, dict)
                else ""
            ) or uid
            ai_limits = await self._resolve_t1_ai_limits(tenant_id, resolved_project_id)
            host_ctx: dict[str, Any] = {
                "tenantId": tenant_id,
                "projectId": resolved_project_id,
                "userId": uid,
                "userDisplayName": display_name,
                "aiLimits": {
                    "contextWindowTokens": ai_limits.context_window_tokens,
                    "maxPromptChars": ai_limits.max_prompt_chars,
                    "maxSystemChars": ai_limits.max_system_chars,
                    "maxOutputTokens": ai_limits.max_output_tokens,
                    "concurrency": ai_limits.concurrency,
                },
            }
            if host_project_ids is not None:
                # 多项目动作的项目清单：只含上面逐个通过项目级插件授权的项目。
                host_ctx["projectIds"] = scoped_project_ids
            if host_extra:
                # 宿主内部调用方注入的可信键（概览指标转发注入 projectVersions）；
                # 客户端伪造的 _host 已在上面剥掉，这里的键与下面能力位注入的互不重叠。
                host_ctx.update(host_extra)
            # 出网白名单（WHTEST-826）只给声明了 outbound:http 能力的项目级插件注入：
            # 清单永远来自服务端项目策略这份可信源，客户端伪造的 _host 已在上面剥掉；
            # 清单为空或键缺失在 worker 守卫里都是全部拒绝（fail-closed）。
            if resolved_project_id and _plugin_wants_outbound_targets(entry.manifest):
                host_ctx["outboundTargets"] = list(
                    self.core.identity.get_project_policy(resolved_project_id).outbound.allowed_targets
                )
            # 环境只在调用方明确选了环境时解析（payload.environmentId）：自定义 URL 的调试不需要
            # 环境，也不该为每次 action 触发一次密钥解密。解析失败按环境 / 密钥错误码短路。
            if resolved_project_id and _plugin_wants_environment(entry.manifest):
                environment_id = payload.get("environmentId")
                if isinstance(environment_id, str) and environment_id.strip():
                    try:
                        host_ctx["environment"] = (
                            await self.core.project_config.resolve_environment_runtime(
                                tenant_id, resolved_project_id, environment_id.strip()
                            )
                        )
                    except ServiceError as exc:
                        # 老插件的环境数据（上移到项目配置之前建的）还在插件自己的库里：底座找不到
                        # 这个 id 时不注入，交给插件按旧数据兜底；其它错误（密钥不可用等）照常短路。
                        if exc.code != "environment_not_found":
                            raise
            # 执行节点同理（node:read）：只在调用方显式要列表 / 选了节点时解析，可见性与 node.exec
            # 每次调用重新校验；不可见一律 404，节点凭据永不进 _host。
            if resolved_project_id and plugin_wants_execution_nodes(entry.manifest):
                host_ctx.update(
                    await resolve_execution_node_context(
                        self,
                        manifest=entry.manifest,
                        payload=payload,
                        tenant_id=tenant_id,
                        user_id=uid,
                    )
                )
            # 节点抓取命令桥（node:exec）：payload 带结构化 nodeInspect 时，宿主按固定模板组装
            # whart-ui inspect argv 经节点 exec.run 下发，stdout JSON 注入 _host.nodeExec。
            # 禁止任意命令透传：op 白名单 + 固定 argv 模板 + 会话归属校验 + node.exec / 可见性
            # 每次调用重查；节点凭据同样只留在基座。
            if resolved_project_id and plugin_wants_node_exec(entry.manifest):
                node_exec_result = await resolve_node_inspect_command(
                    self,
                    manifest=entry.manifest,
                    payload=payload,
                    tenant_id=tenant_id,
                    user_id=uid,
                    project_id=resolved_project_id,
                )
                if node_exec_result is not None:
                    host_ctx["nodeExec"] = node_exec_result
            payload["_host"] = host_ctx
            try:
                result = await client.invoke(
                    action,
                    payload,
                    tenant=self.core.identity.current_tenant_id,
                    timeout=rpc_timeout,
                )
            except CapabilityDeniedError as exc:
                raise ServiceError("capability_denied", exc.message, http_status=403) from exc
            except KernelError as exc:
                raise ServiceError(exc.code, exc.message, http_status=502) from exc
            if resolved_project_id:
                from wharttest_services.identity import current_request_context

                maybe_start_api_node_run(
                    self,
                    plugin_id=pid,
                    manifest=entry.manifest,
                    result=result,
                    tenant_id=tenant_id,
                    project_id=resolved_project_id,
                    user_id=uid,
                    user_display_name=str(host_ctx.get("userDisplayName") or uid),
                    identity_ctx=current_request_context(),
                )
            self._record_event(
                {
                    "at": datetime.now().strftime("%H:%M:%S"),
                    "event": "plugin.t1.invoked",
                    "plugin": pid,
                    "action": action,
                }
            )
            return result

        raise ServiceError(
            "plugin_route_not_found",
            f"Plugin {pid!r} does not expose route /{norm_subpath}",
            http_status=404,
        )
