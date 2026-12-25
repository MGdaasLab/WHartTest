from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from wharttest_contracts import (
    ComposedRow,
    CompositionProject,
    CompositionResponse,
    CompositionTenant,
    CompositionUser,
    MenuItem,
    Patch,
    PluginManifest,
    Profile,
    RouteItem,
    SlotItem,
)

from .compose import compose_profile
from .context import Contribution, PluginContext
from .errors import ActivationError
from .ports import EntitlementPort, OpenPlatformEntitlement

PluginSetup = Callable[[PluginContext, Any], Awaitable[None] | None]
ContributionSink = Callable[[Contribution], None]
SetupScopeHook = Callable[[PluginContext], None]

logger = logging.getLogger(__name__)


class FiberState(StrEnum):
    """7-state plugin lifecycle machine (CONTRACTS-v1 C2.2)."""

    DISABLED = "disabled"
    PENDING = "pending"
    ACTIVE = "active"
    DENIED = "denied"
    MISSING = "missing"
    FAILED = "failed"
    DISPOSED = "disposed"


@dataclass
class Plugin:
    manifest: PluginManifest
    setup: PluginSetup
    _deferred_entry: bool = False


@dataclass
class Entry:
    id: str
    manifest: PluginManifest | None
    state: str
    config: dict[str, Any]
    reason: str = ""
    contribution_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        manifest = self.manifest
        return {
            "id": self.id,
            "name": manifest.name if manifest else self.id,
            "version": manifest.version if manifest else "-",
            "tier": manifest.tier if manifest else "-",
            "kind": manifest.kind if manifest else "-",
            "distribution": manifest.distribution if manifest else "binary",
            "state": self.state,
            "reason": self.reason,
            "config": self.config,
            "provides": manifest.provides if manifest else [],
            "inject": manifest.inject if manifest else [],
            "optionalInject": manifest.optional_inject if manifest else [],
            "permissions": manifest.permissions if manifest else [],
            "capabilities": manifest.capabilities if manifest else [],
            "licenseSku": manifest.effective_sku if manifest else None,
            "dataClass": manifest.effective_data_class if manifest else "none",
            "contributions": self.contribution_count,
        }


class Host:
    """Async-first microkernel plugin host (CONTRACTS-v1 C2 & KERNEL-DESIGN)."""

    def __init__(
        self,
        registry: dict[str, Plugin],
        entitlements: EntitlementPort | None = None,
        event_sink: Callable[[dict[str, Any]], None] | None = None,
        *,
        activation_timeout: float = 30.0,
        strict_pending_timeout: bool = True,
        license_context_factory: Callable[[str], Any] | None = None,
    ):
        self.registry = registry
        self.entitlements: EntitlementPort = entitlements or OpenPlatformEntitlement()
        self.event_sink = event_sink
        self.activation_timeout = activation_timeout
        self.strict_pending_timeout = strict_pending_timeout
        self.license_context_factory = license_context_factory

        self.rows: list[ComposedRow] = []
        self.entries: list[Entry] = []
        self.services: dict[str, Any] = {}
        self.service_owners: dict[str, str] = {}
        self.contributions: list[Contribution] = []
        self.contexts: list[PluginContext] = []
        self.events: list[dict[str, Any]] = []
        self._listeners: dict[str, list[tuple[str, Callable[..., Any]]]] = {}
        self._contribution_sinks: dict[str, list[tuple[ContributionSink, ContributionSink]]] = {}
        self._setup_scope_hooks: list[tuple[SetupScopeHook, SetupScopeHook]] = []
        self._state_version: int = 0
        self._stopped: bool = False
        self._entry_plugins: dict[str, Plugin] = {}

    def emit(self, event: str, **fields: Any) -> None:
        item = {"at": datetime.now().strftime("%H:%M:%S"), "event": event, **fields}
        self.events.append(item)
        self.events = self.events[-200:]
        if self.event_sink:
            self.event_sink(item)
        for _, handler in list(self._listeners.get(event, [])):
            try:
                res = handler(item)
                if inspect.isawaitable(res):
                    asyncio.create_task(res)
            except Exception:  # noqa: BLE001
                pass

    def on_event(self, event: str, handler: Callable[..., Any], *, plugin_id: str = "host") -> Callable[[], None]:
        bucket = self._listeners.setdefault(event, [])
        pair = (plugin_id, handler)
        bucket.append(pair)

        def unsubscribe() -> None:
            if pair in bucket:
                bucket.remove(pair)

        return unsubscribe

    def bind_contribution_sink(
        self,
        point: str,
        on_add: ContributionSink,
        on_remove: ContributionSink,
    ) -> Callable[[], None]:
        """订阅某个贡献点的新增 / 移除广播（KERNEL-DESIGN §6）。

        内核只做广播，不认识任何具体 point：调用方（如 AI 层的平台 MCP 工具总线）
        自己决定如何处理对应贡献。绑定时会**回放**已存在的该 point 贡献，之后每次
        contribute / dispose 都会回调；返回的函数可解除绑定。重复绑定同一对回调是幂等的。
        """
        bucket = self._contribution_sinks.setdefault(point, [])
        pair = (on_add, on_remove)
        already_bound = pair in bucket
        if not already_bound:
            bucket.append(pair)

        def unbind() -> None:
            if pair in bucket:
                bucket.remove(pair)

        if not already_bound:
            for item in [c for c in self.contributions if c.point == point]:
                _invoke_sink(on_add, item)
        return unbind

    def bind_setup_scope(
        self,
        on_enter: SetupScopeHook,
        on_exit: SetupScopeHook,
    ) -> Callable[[], None]:
        """订阅插件 setup(ctx, config) 的进入 / 退出范围（不写入事件日志）。

        用于在内核不知晓上层服务（如 AI 工具注册表）的情况下，让上层订阅方
        能感知当前正在执行 setup 的 PluginContext。
        """
        pair = (on_enter, on_exit)
        if pair not in self._setup_scope_hooks:
            self._setup_scope_hooks.append(pair)

        def unbind() -> None:
            if pair in self._setup_scope_hooks:
                self._setup_scope_hooks.remove(pair)

        return unbind

    def _notify_setup_enter(self, ctx: PluginContext) -> None:
        for on_enter, _ in list(self._setup_scope_hooks):
            _invoke_setup_hook(on_enter, ctx)

    def _notify_setup_exit(self, ctx: PluginContext) -> None:
        for _, on_exit in reversed(list(self._setup_scope_hooks)):
            _invoke_setup_hook(on_exit, ctx)

    def _notify_contribution_added(self, item: Contribution) -> None:
        for on_add, _ in list(self._contribution_sinks.get(item.point, [])):
            _invoke_sink(on_add, item)

    def _notify_contribution_removed(self, item: Contribution) -> None:
        for _, on_remove in list(self._contribution_sinks.get(item.point, [])):
            _invoke_sink(on_remove, item)

    async def waterfall(self, point: str, payload: Any) -> Any:
        """Execute contributions for an extension point in order; bail on non-None return."""
        candidates = sorted(
            (c for c in self.contributions if c.point == point and callable(c.value)),
            key=lambda c: (c.order, c.plugin_id, c.id),
        )
        current = payload
        for item in candidates:
            res = item.value(current)
            if inspect.isawaitable(res):
                res = await res
            if res is not None:
                return res
        return current

    async def load(
        self,
        profile: Profile,
        overrides: tuple[Patch, ...] = (),
        *,
        package_patches: tuple[Patch, ...] = (),
        tenant_patches: tuple[Patch, ...] = (),
        project_patches: tuple[Patch, ...] = (),
    ) -> None:
        self.rows = compose_profile(
            profile,
            overrides,
            package_patches=package_patches,
            tenant_patches=tenant_patches,
            project_patches=project_patches,
        )
        self._stopped = False
        self.entries = []
        for row in self.rows:
            plugin = self.registry.get(row.id)
            self.entries.append(
                Entry(
                    id=row.id,
                    manifest=plugin.manifest if plugin else None,
                    state=FiberState.DISABLED.value if row.disabled else FiberState.PENDING.value,
                    config=dict(row.config),
                    reason="" if plugin else f"未注册插件 {row.id}",
                )
            )
        self._entry_plugins.clear()
        self._state_version += 1
        self.emit("host.load", profile=profile.name, rows=len(self.rows))
        await self._activate_pending_entries()

    async def reconcile(
        self,
        profile: Profile,
        overrides: tuple[Patch, ...] = (),
        *,
        package_patches: tuple[Patch, ...] = (),
        tenant_patches: tuple[Patch, ...] = (),
        project_patches: tuple[Patch, ...] = (),
    ) -> None:
        """Apply composition changes without restarting unaffected active plugins.

        `load()` 用于全新 Host；增量启停 / 安装 / 升级走这里：只 dispose 被移除、停用或
        配置 / 实现变化的插件，其余活跃插件的 context 与 T1 worker 原样保留，再按 C2.2
        串行激活新增 / 变化的条目。被停用插件提供的服务若仍被活跃插件依赖，依赖方一并
        重新激活，避免持有已失效的服务实例。
        """
        self._stopped = False
        rows = compose_profile(
            profile,
            overrides,
            package_patches=package_patches,
            tenant_patches=tenant_patches,
            project_patches=project_patches,
        )
        row_by_id = {row.id: row for row in rows}
        old_entries = {entry.id: entry for entry in self.entries}
        old_context_ids = {ctx.plugin_id for ctx in self.contexts}

        deactivate: set[str] = set()
        for entry in self.entries:
            row = row_by_id.get(entry.id)
            if row is None:
                deactivate.add(entry.id)
                continue
            if row.disabled:
                if entry.state == FiberState.ACTIVE.value:
                    deactivate.add(entry.id)
                continue
            if entry.state != FiberState.ACTIVE.value or entry.id not in old_context_ids:
                continue
            plugin = self.registry.get(entry.id)
            if entry.id in self._entry_plugins:
                same_plugin = self._entry_plugins[entry.id] is plugin
            else:
                same_plugin = entry.manifest == (plugin.manifest if plugin else None)
            if not same_plugin or entry.config != dict(row.config):
                deactivate.add(entry.id)

        # 服务依赖级联：被停用 / 替换的插件提供的服务，若仍在活跃插件的 inject /
        # optionalInject 中，则依赖方也必须重建，不能留着指向旧实例的引用。
        while True:
            removed_services = {
                name for name, owner in self.service_owners.items() if owner in deactivate
            }
            if not removed_services:
                break
            added = False
            for entry in self.entries:
                if entry.id in deactivate or entry.state != FiberState.ACTIVE.value:
                    continue
                plugin = self.registry.get(entry.id)
                if plugin is None:
                    continue
                deps = set(plugin.manifest.inject) | set(plugin.manifest.optional_inject)
                if deps & removed_services:
                    deactivate.add(entry.id)
                    added = True
            if not added:
                break

        if deactivate:
            for ctx in reversed(self.contexts):
                if ctx.plugin_id in deactivate:
                    try:
                        await ctx.dispose()
                    except Exception:  # noqa: BLE001 - 与 stop() 一样不阻断其他插件回收
                        pass
            self.contexts = [ctx for ctx in self.contexts if ctx.plugin_id not in deactivate]
        for pid in deactivate:
            self._entry_plugins.pop(pid, None)

        new_entries: list[Entry] = []
        for row in rows:
            plugin = self.registry.get(row.id)
            old = old_entries.get(row.id)
            if (
                old is not None
                and old.id not in deactivate
                and old.state == FiberState.ACTIVE.value
                and old.id in old_context_ids
                and not row.disabled
            ):
                old.config = dict(row.config)
                old.manifest = plugin.manifest if plugin else old.manifest
                if plugin is not None:
                    self._entry_plugins[old.id] = plugin
                new_entries.append(old)
                continue
            self._entry_plugins.pop(row.id, None)
            new_entries.append(
                Entry(
                    id=row.id,
                    manifest=plugin.manifest if plugin else None,
                    state=FiberState.DISABLED.value if row.disabled else FiberState.PENDING.value,
                    config=dict(row.config),
                    reason="" if plugin else f"未注册插件 {row.id}",
                )
            )
        self.rows = rows
        self.entries = new_entries
        kept_ids = {entry.id for entry in new_entries if entry.state == FiberState.ACTIVE.value}
        self._entry_plugins = {
            pid: plugin for pid, plugin in self._entry_plugins.items() if pid in kept_ids
        }
        self._state_version += 1
        self.emit("host.load", profile=profile.name, rows=len(self.rows))
        await self._activate_pending_entries()

    async def _activate_pending_entries(self) -> None:
        # Serial activation loop (C2.2: v1 does not use asyncio.gather)
        for _ in range(len(self.entries) + 1):
            progressed = False
            for entry in self.entries:
                if entry.state != FiberState.PENDING.value:
                    continue
                plugin = self.registry.get(entry.id)
                if not plugin:
                    entry.state = FiberState.MISSING.value
                    self._entry_plugins.pop(entry.id, None)
                    self.emit("plugin.missing", plugin=entry.id, reason=entry.reason)
                    continue

                allowed, reason = self.entitlements.check(plugin.manifest)
                if not allowed:
                    entry.state = FiberState.DENIED.value
                    entry.reason = reason
                    self._entry_plugins.pop(entry.id, None)
                    self.emit("plugin.denied", plugin=entry.id, reason=reason)
                    if plugin.manifest.required:
                        raise ActivationError(entry.id, "required_plugin_denied", reason)
                    continue

                missing = [name for name in plugin.manifest.inject if name not in self.services]
                if missing:
                    entry.reason = "等待服务 " + ", ".join(missing)
                    self.emit("plugin.pending", plugin=entry.id, missing=missing)
                    continue

                lic_ctx = self.license_context_factory(entry.id) if self.license_context_factory else None
                ctx = PluginContext(self, entry.id, license_context=lic_ctx)
                self._notify_setup_enter(ctx)
                try:
                    result = plugin.setup(ctx, dict(entry.config))
                    if inspect.isawaitable(result):
                        await asyncio.wait_for(result, timeout=self.activation_timeout)
                except TimeoutError as exc:
                    try:
                        await ctx.dispose()
                    except Exception:  # noqa: BLE001
                        pass
                    entry.state = FiberState.FAILED.value
                    entry.reason = f"activation_timeout ({self.activation_timeout}s)"
                    self._entry_plugins.pop(entry.id, None)
                    self.emit("plugin.failed", plugin=entry.id, reason=entry.reason)
                    if plugin.manifest.required:
                        raise ActivationError(entry.id, "required_plugin_timeout", entry.reason) from exc
                    continue
                except Exception as exc:  # noqa: BLE001 - isolate plugin setup errors
                    try:
                        await ctx.dispose()
                    except Exception:  # noqa: BLE001
                        pass
                    entry.state = FiberState.FAILED.value
                    entry.reason = str(exc)
                    self._entry_plugins.pop(entry.id, None)
                    self.emit("plugin.failed", plugin=entry.id, reason=str(exc))
                    if plugin.manifest.required and not getattr(plugin, "_deferred_entry", False):
                        raise ActivationError(entry.id, "required_plugin_failed", str(exc)) from exc
                    continue
                except BaseException:
                    try:
                        await ctx.dispose()
                    except Exception:  # noqa: BLE001
                        pass
                    raise
                finally:
                    self._notify_setup_exit(ctx)

                self.contexts.append(ctx)
                entry.state = FiberState.ACTIVE.value
                entry.reason = reason
                self._entry_plugins[entry.id] = plugin
                progressed = True
                self.emit("plugin.active", plugin=entry.id, tier=plugin.manifest.tier)

            if not progressed:
                break

        # Finalize any entries still waiting on missing dependencies after startup loop (C2.2)
        for entry in self.entries:
            if entry.state == FiberState.PENDING.value:
                plugin = self.registry.get(entry.id)
                missing = [name for name in (plugin.manifest.inject if plugin else []) if name not in self.services]
                wait_msg = entry.reason or ("等待服务 " + ", ".join(missing) if missing else "等待依赖服务")
                if plugin and plugin.manifest.required:
                    entry.state = FiberState.FAILED.value
                    entry.reason = f"dependency_timeout: {wait_msg}"
                    self.emit("plugin.failed", plugin=entry.id, reason=entry.reason)
                    raise ActivationError(entry.id, "dependency_timeout", entry.reason)
                if self.strict_pending_timeout:
                    entry.state = FiberState.FAILED.value
                    entry.reason = f"dependency_timeout: {wait_msg}"
                    self.emit("plugin.failed", plugin=entry.id, reason=entry.reason)
                else:
                    entry.reason = wait_msg

    async def stop(self) -> None:
        self._stopped = True
        for ctx in reversed(self.contexts):
            try:
                await ctx.dispose()
            except Exception:  # noqa: BLE001 - already emitted in ctx.dispose()
                pass
        for entry in self.entries:
            if entry.state == FiberState.ACTIVE.value:
                entry.state = FiberState.DISPOSED.value
        self.contexts.clear()
        self.services.clear()
        self.service_owners.clear()
        # 先广播移除，保证订阅方（平台 MCP 工具总线等）不会残留已失效的贡献。
        for item in list(self.contributions):
            self._notify_contribution_removed(item)
        self.contributions.clear()
        self._state_version += 1
        self.emit("host.stop")

    def pages(self, allow: Callable[[str | None], bool] | None = None) -> list[dict[str, Any]]:
        """Filter page.route contributions BEFORE calling page renderers (KERNEL-DESIGN §10)."""
        pages: list[dict[str, Any]] = []
        for contribution in self.contributions:
            if contribution.point != "page.route":
                continue
            if allow and not allow(contribution.permission):
                continue
            page: dict[str, Any] = {
                "id": contribution.id,
                "label": contribution.label,
                "order": contribution.order,
                "permission": contribution.permission,
                "plugin": contribution.plugin_id,
                "path": contribution.data.get("path", f"/{contribution.id.removesuffix('-page').removesuffix('.page')}"),
                "contract": contribution.effective_contract,
            }
            render = contribution.data.get("_render")
            try:
                if callable(render):
                    page.update(render(self) or {})
            except Exception as exc:  # noqa: BLE001 - keep shell alive on plugin render failure
                page.update(
                    {
                        "title": contribution.label,
                        "blocks": [{"type": "text", "text": f"页面渲染失败：{exc}"}],
                    }
                )
            pages.append(page)
        return sorted(pages, key=lambda p: (p.get("order", 100), p.get("plugin", ""), p["id"]))

    def snapshot(self, allow: Callable[[str | None], bool] | None = None) -> dict[str, Any]:
        pages = self.pages(allow)
        visible = [
            contribution
            for contribution in self.contributions
            if not allow or allow(contribution.permission)
        ]
        counts: dict[str, int] = {}
        for contribution in visible:
            counts[contribution.plugin_id] = counts.get(contribution.plugin_id, 0) + 1
        for entry in self.entries:
            entry.contribution_count = counts.get(entry.id, 0)
        return {
            "entries": [entry.to_dict() for entry in self.entries],
            "services": [
                {"name": name, "plugin": self.service_owners.get(name, "?")}
                for name in sorted(self.services)
            ],
            "contributions": [
                {
                    "plugin": item.plugin_id,
                    "point": item.point,
                    "id": item.id,
                    "label": item.label,
                    "order": item.order,
                    "permission": item.permission,
                    "contract": item.effective_contract,
                    "data": {k: v for k, v in item.data.items() if not k.startswith("_") and not callable(v)},
                }
                for item in sorted(visible, key=lambda c: (c.point, c.order, c.plugin_id, c.id))
            ],
            "pages": pages,
            "menu": [
                {
                    "id": page["id"],
                    "label": page["label"],
                    "order": page["order"],
                    "path": page.get("path", f"/{page['id']}"),
                    "permission": page.get("permission"),
                }
                for page in pages
            ],
            "events": self.events[-60:],
        }

    def composition(
        self,
        *,
        user: CompositionUser,
        tenant: CompositionTenant,
        project: CompositionProject,
        allow: Callable[[str | None], bool] | None = None,
        plugin_allowed: Callable[[str], bool] | None = None,
        ui_capabilities: list[str] | None = None,
        extra_fingerprint: str = "",
    ) -> CompositionResponse:
        """Build authoritative Composition v1 response (CONTRACTS-v1 C1).
        Strips all permission/role/license metadata before returning to frontend.
        """
        visible = [
            c
            for c in sorted(self.contributions, key=lambda item: (item.order, item.plugin_id, item.id))
            if (not allow or allow(c.permission))
            and (not plugin_allowed or plugin_allowed(c.plugin_id))
        ]

        menu_items: list[MenuItem] = []
        route_items: list[RouteItem] = []
        slots: dict[str, list[SlotItem]] = {}

        for item in visible:
            clean_data = {
                k: v
                for k, v in item.data.items()
                if not k.startswith("_") and k not in ("permission", "when") and not callable(v)
            }
            path = clean_data.get("path")
            if item.point == "page.route":
                route_path = str(path or f"/{item.id.removesuffix('-page').removesuffix('.page')}")
                route_items.append(
                    RouteItem(
                        path=route_path,
                        page=item.id,
                        contract=item.effective_contract,
                    )
                )
                menu_items.append(
                    MenuItem(
                        id=item.id,
                        label=item.label or item.id,
                        path=route_path,
                        order=item.order,
                    )
                )

            slot_bucket = slots.setdefault(item.point, [])
            slot_bucket.append(
                SlotItem(
                    id=item.id,
                    label=item.label,
                    order=item.order,
                    contract=item.effective_contract,
                    path=str(path) if path else None,
                    data=clean_data if clean_data else None,
                )
            )

        sorted_caps = sorted(ui_capabilities or [])
        now = datetime.now(UTC)
        expires = now + timedelta(minutes=5)
        fingerprint_payload = (
            f"{self._state_version}:{user.id}:{tenant.id}:{project.id}:"
            f"{','.join(m.id for m in menu_items)}:{','.join(sorted(slots.keys()))}:"
            f"{','.join(sorted_caps)}:{extra_fingerprint}"
        )
        digest = hashlib.sha256(fingerprint_payload.encode("utf-8")).hexdigest()[:10]
        etag = f"c-{self._state_version}-{digest}"

        return CompositionResponse(
            schema_version=1,
            etag=etag,
            generated_at=now.isoformat(),
            expires_at=expires.isoformat(),
            user=user,
            tenant=tenant,
            project=project,
            menu=sorted(menu_items, key=lambda m: (m.order, m.id)),
            routes=route_items,
            slots=slots,
            ui_capabilities=sorted_caps,
        )


def _invoke_sink(handler: ContributionSink, item: Contribution) -> None:
    try:
        handler(item)
    except Exception as exc:  # noqa: BLE001 - 订阅方异常不得打断插件激活 / 卸载
        logger.warning(
            "贡献点监听回调失败（已忽略）：point=%s id=%s error=%s",
            item.point,
            item.id,
            exc,
        )


def _invoke_setup_hook(handler: SetupScopeHook, ctx: PluginContext) -> None:
    try:
        handler(ctx)
    except Exception as exc:  # noqa: BLE001 - setup hook 异常不得打断插件激活
        logger.warning(
            "插件 setup scope 回调失败（已忽略）：plugin=%s error=%s",
            ctx.plugin_id,
            exc,
        )


Kernel = Host
