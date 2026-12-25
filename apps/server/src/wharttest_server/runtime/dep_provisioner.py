"""Background declarative dependency and setup provisioner for enabled plugins."""

from __future__ import annotations

import asyncio
import copy
import os
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol

from wharttest_contracts import PluginManifest, ServiceError

from .common import logger

if TYPE_CHECKING:
    from contextlib import AbstractAsyncContextManager

    from wharttest_kernel import Host, Plugin
    from wharttest_services import (
        CoreServicesContainer,
        DatabasePersistenceManager,
        PluginRuntimeEnvService,
    )

    class _ProvisioningRuntime(Protocol):
        registry: dict[str, Plugin]
        plugin_runtime_env: PluginRuntimeEnvService
        persistence: DatabasePersistenceManager
        lock: asyncio.Lock
        runtime_overrides: dict[str, bool]
        host: Host | None
        core: CoreServicesContainer

        def plugin_admin_guard(self, plugin_id: str) -> AbstractAsyncContextManager[None]: ...
        async def reload(self) -> None: ...


AUTO_INSTALL_ENV = "WHARTTEST_AUTO_INSTALL_PLUGIN_DEPS"
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})
# 显式重试受理后的第一个阶段：依赖探测挪到后台任务里做，请求不等探测结果（WHTEST-904）。
PROBING_MESSAGE = "正在检查运行依赖，缺失的包将自动安装…"


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _completion_key(manifest: PluginManifest | None, packages: list[str], setup_action: str | None) -> str:
    """Signature of a fully provisioned manifest (WHTEST-693).

    版本 / 依赖声明 / setupAction 任一变化（升级、回滚、改清单）都会使签名失配，
    从而重新执行后台准备；只有完全相同的清单才允许跳过重复准备。
    """
    version = getattr(manifest, "version", "") or ""
    return f"{version}|{setup_action or ''}|{','.join(packages)}"


def _auto_install_env_raw() -> str:
    return os.environ.get(AUTO_INSTALL_ENV, "").strip().lower()


def is_auto_install_enabled(*, memory_only: bool = False) -> bool:
    """Whether declared `requires.packages` auto-provision on enable.

    Fail-closed by default in all modes (including PostgreSQL production):
    background PyPI installs into the shared plugin venv require explicit
    operator opt-in (`WHARTTEST_AUTO_INSTALL_PLUGIN_DEPS=1`) or explicit
    per-plugin confirmation via `POST /api/v1/plugins/{id}/setup-retry`.
    """
    _ = memory_only  # Kept for signature compatibility; default is fail-closed in every mode.
    raw = _auto_install_env_raw()
    if raw in _TRUTHY:
        return True
    if raw in _FALSY:
        return False
    return False


def _format_conflict_warning(conflicts: list[dict[str, str]]) -> str:
    if not conflicts:
        return ""
    details = ", ".join(
        f"{item['package']}({item['installedVersion'] or '?'} -> {item['spec']})"
        for item in conflicts
    )
    return f"注意：共享 plugin-venv 中以下已安装包将被覆盖/变更版本：{details}"


def _build_skipped_message(
    *,
    missing: list[str],
    memory_only: bool,
    conflicts: list[dict[str, str]],
) -> str:
    raw = _auto_install_env_raw()
    explicitly_disabled = raw in _FALSY
    warn = _format_conflict_warning(conflicts)
    suffix = f"；{warn}" if warn else ""
    if missing:
        pkg_list = ", ".join(missing)
        if explicitly_disabled:
            return f"自动准备已被 {AUTO_INSTALL_ENV} 关闭，需手动确认安装运行依赖：{pkg_list}{suffix}"
        if memory_only:
            return f"当前处于仅内存演示模式，需手动确认安装运行依赖：{pkg_list}{suffix}"
        return f"默认不自动安装 PyPI 依赖，请确认后手动安装运行依赖：{pkg_list}{suffix}"
    if explicitly_disabled:
        return f"自动准备已被 {AUTO_INSTALL_ENV} 关闭，跳过自动后台初始化"
    if memory_only:
        return "当前处于仅内存演示模式，跳过自动后台初始化"
    return f"默认未开启自动后台准备，跳过自动后台初始化（可手动触发重试或设置 {AUTO_INSTALL_ENV}=1）"


async def _probe_package_conflicts(
    rt: _ProvisioningRuntime,
    packages: list[str],
) -> list[dict[str, str]]:
    if not packages:
        return []
    finder = getattr(rt.plugin_runtime_env, "find_package_conflicts_async", None)
    if finder is None:
        return []
    return list(await finder(packages))


async def _run_reload_uninterruptible(rt: _ProvisioningRuntime) -> bool:
    """Run `rt.reload()` atomically while holding the caller's locks.

    Returns True if a cancellation arrived while reload was in flight; the caller
    must propagate `asyncio.CancelledError` only AFTER reload finishes and locks
    can be released cleanly.
    """
    reload_task = asyncio.ensure_future(rt.reload())
    cancelled = False
    while not reload_task.done():
        try:
            await asyncio.shield(reload_task)
        except asyncio.CancelledError:
            cancelled = True
    reload_task.result()
    return cancelled


class PluginDependencyProvisioner:
    """Tracks and runs background `uv`/`pip` installs + T1 `setupAction` hooks per plugin."""

    def __init__(self) -> None:
        self._states: dict[str, dict[str, Any]] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        # WHTEST-693: 成功完成准备的清单签名。与 _states 不同，停用（cancel）不清除它——
        # 依赖与模型已落盘，再次启用不应重复后台准备；仅卸载 / 覆盖安装（forget_completion）清除。
        self._completed: dict[str, str] = {}
        # Per-plugin leaf lock serializing schedule/cancel mutations.
        # Lock discipline: NEVER acquire `plugin_admin_guard` or `rt.lock`, and NEVER
        # await a provisioning task while holding `_lock_for(plugin_id)`.
        self._locks: dict[str, asyncio.Lock] = {}
        self._cancel_events: dict[str, asyncio.Event] = {}
        # 在途的依赖探测（WHTEST-904）：同一插件、同一依赖声明的并发探测共用一次扫描。
        self._probe_flights: dict[
            tuple[str, tuple[str, ...]], asyncio.Task[tuple[list[str], list[dict[str, str]]]]
        ] = {}

    def _lock_for(self, plugin_id: str) -> asyncio.Lock:
        lock = self._locks.get(plugin_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[plugin_id] = lock
        return lock

    def _base_state(
        self,
        plugin_id: str,
        manifest: PluginManifest | None = None,
    ) -> dict[str, Any]:
        packages = list(getattr(getattr(manifest, "requires", None), "packages", None) or [])
        setup_action = getattr(getattr(manifest, "entry", None), "setup_action", None)
        return {
            "pluginId": plugin_id,
            "state": "idle",
            # phase 细分同一 state 下的阶段（probing / installing / reloading / initializing …）：
            # 页面按 state + phase 给本地化文案，不必解析 message 里的中文句子。
            "phase": "idle",
            "packages": packages,
            "missing": [],
            "conflicts": [],
            "warnings": [],
            "setupAction": setup_action,
            "message": "",
            "error": "",
            # 失败原因的稳定错误码（ServiceError.code，如 runtime_env_timeout）：页面据此区分
            # 超时 / 安装失败 / 环境初始化失败并给出下一步；非服务错误为空串。
            "errorCode": "",
            "jobId": "",
            "updatedAt": _now_iso(),
        }

    def get_status(
        self,
        plugin_id: str,
        manifest: PluginManifest | None = None,
    ) -> dict[str, Any]:
        state = self._states.get(plugin_id)
        if state is None:
            return self._base_state(plugin_id, manifest)
        snap = copy.deepcopy(state)
        if manifest is not None:
            snap["packages"] = list(getattr(getattr(manifest, "requires", None), "packages", None) or [])
            snap["setupAction"] = getattr(getattr(manifest, "entry", None), "setup_action", None)
        return snap

    async def get_status_with_probe(
        self,
        rt: _ProvisioningRuntime,
        plugin_id: str,
    ) -> dict[str, Any]:
        plugin = rt.registry.get(plugin_id)
        manifest = plugin.manifest if plugin is not None else None
        snap = self.get_status(plugin_id, manifest)
        packages = snap.get("packages") or []
        if snap["state"] in ("idle", "ready", "skipped") and packages:
            missing, conflicts = await self._probe_missing(rt, plugin_id, packages)
            warn = _format_conflict_warning(conflicts)
            snap["missing"] = missing
            snap["conflicts"] = conflicts
            snap["warnings"] = [warn] if warn else []
            if missing and snap["state"] == "ready":
                snap["state"] = "skipped"
                snap["phase"] = "skipped"
                suffix = f"；{warn}" if warn else ""
                snap["message"] = f"缺少运行依赖：{', '.join(missing)}{suffix}"
            elif not missing and snap["state"] == "idle" and not snap.get("setupAction"):
                snap["state"] = "ready"
                snap["phase"] = "ready"
        return snap

    async def _probe_missing(
        self,
        rt: _ProvisioningRuntime,
        plugin_id: str,
        packages: list[str],
    ) -> tuple[list[str], list[dict[str, str]]]:
        """Return (missing, conflicts) for packages, sharing one scan across concurrent callers.

        一次探测是整轮 site-packages 扫描（含一次基础解释器子进程），慢机器上要数秒；
        setup-status 轮询与并发的 schedule 叠在一起会把开销成倍放大、排满默认线程池，
        让后面排队的请求（含 setup-retry）一起变慢（WHTEST-904）。同一插件、同一依赖
        声明的在途探测共用一个任务；只合并、不缓存——安装完成后紧接着的那次探测必须
        读到新落盘的包。
        """
        key = (plugin_id, tuple(packages))
        flight = self._probe_flights.get(key)
        if flight is None:
            flight = asyncio.create_task(self._scan_packages(rt, packages))
            self._probe_flights[key] = flight
            flight.add_done_callback(lambda done, bound=key: self._release_probe(bound, done))
        # 等待方被取消（停用插件、停机）不能连带取消别的调用方正在共用的那一次探测。
        return await asyncio.shield(flight)

    async def _scan_packages(
        self,
        rt: _ProvisioningRuntime,
        packages: list[str],
    ) -> tuple[list[str], list[dict[str, str]]]:
        missing = await rt.plugin_runtime_env.find_missing_packages_async(packages)
        conflicts = await _probe_package_conflicts(rt, missing) if missing else []
        return missing, conflicts

    def _release_probe(
        self,
        key: tuple[str, tuple[str, ...]],
        task: asyncio.Task[tuple[list[str], list[dict[str, str]]]],
    ) -> None:
        if self._probe_flights.get(key) is task:
            self._probe_flights.pop(key, None)
        if not task.cancelled():
            # 等待方都已取消时在这里取回异常，不留「exception was never retrieved」告警。
            task.exception()

    async def schedule(
        self,
        rt: _ProvisioningRuntime,
        plugin_id: str,
        *,
        actor: str,
        force: bool = False,
    ) -> dict[str, Any]:
        async with self._lock_for(plugin_id):
            plugin = rt.registry.get(plugin_id)
            manifest = plugin.manifest if plugin is not None else None
            packages = list(getattr(getattr(manifest, "requires", None), "packages", None) or [])
            setup_action = getattr(getattr(manifest, "entry", None), "setup_action", None)

            if not packages and not setup_action:
                state = self._base_state(plugin_id, manifest)
                state.update({"state": "ready", "phase": "ready"})
                self._states[plugin_id] = state
                return copy.deepcopy(state)

            existing = self._tasks.get(plugin_id)
            if existing is not None and not existing.done():
                return self.get_status(plugin_id, manifest)

            completion_key = _completion_key(manifest, packages, setup_action)

            if force:
                # WHTEST-904：显式重试「受理即返回」。依赖探测是整轮 site-packages 扫描，慢机器上
                # 一次要数秒；放在请求路径上会让 POST /setup-retry 挂到插件页面自己的 RPC 超时
                # （页面只看到「RPC timeout」，既不知道任务有没有被受理，也拿不到进行中状态）。
                # 这里只登记任务并回 installing/probing，探测、安装与初始化都在任务里做，页面按
                # setup-status 轮询进度。force 不受完成签名与自动安装开关限制：用户已显式确认。
                state = self._base_state(plugin_id, manifest)
                # 没有依赖声明就没有探测这一步：直接按初始化受理，页面不必先闪一下「安装中」。
                probing = bool(packages)
                state.update(
                    {
                        "state": "installing" if probing else "initializing",
                        "phase": "probing" if probing else "initializing",
                        "message": PROBING_MESSAGE if probing else "正在初始化插件模型与资源…",
                        "updatedAt": _now_iso(),
                    }
                )
                self._states[plugin_id] = state
                self._spawn(
                    rt,
                    plugin_id=plugin_id,
                    packages=packages,
                    missing=None if probing else [],
                    setup_action=setup_action,
                    actor=actor,
                    completion_key=completion_key,
                )
                return copy.deepcopy(state)

            missing: list[str] = []
            conflicts: list[dict[str, str]] = []
            if packages:
                try:
                    missing, conflicts = await self._probe_missing(rt, plugin_id, packages)
                except ServiceError as exc:
                    state = self._base_state(plugin_id, manifest)
                    state.update(
                        {
                            "state": "failed",
                            "error": exc.message,
                            "errorCode": exc.code,
                            "updatedAt": _now_iso(),
                        }
                    )
                    self._states[plugin_id] = state
                    return copy.deepcopy(state)

            # Re-check plugin active status & task slot after awaiting probe.
            if plugin_id not in rt.registry or rt.runtime_overrides.get(plugin_id, False):
                state = self._base_state(plugin_id, manifest)
                state.update({"state": "idle", "message": "插件已停用", "updatedAt": _now_iso()})
                self._states[plugin_id] = state
                return copy.deepcopy(state)

            existing = self._tasks.get(plugin_id)
            if existing is not None and not existing.done():
                return self.get_status(plugin_id, manifest)

            # WHTEST-693: 依赖已齐且同一清单的 setupAction 已成功完成过时，再次启用直接
            # 返回 ready，不重复后台准备（否则市场页每次启用都提示「正在后台安装依赖与模型」）。
            # 显式重试在前面已另行受理、走不到这里；清单变化由签名失配自动失效。
            if not missing and self._completed.get(plugin_id) == completion_key:
                state = self._base_state(plugin_id, manifest)
                state.update(
                    {
                        "state": "ready",
                        "phase": "ready",
                        "message": "插件依赖与资源已就绪",
                        "updatedAt": _now_iso(),
                    }
                )
                self._states[plugin_id] = state
                return copy.deepcopy(state)

            warn = _format_conflict_warning(conflicts)
            warnings = [warn] if warn else []
            auto_deps = force or is_auto_install_enabled(memory_only=rt.persistence.memory_only)
            if not auto_deps and (missing or setup_action):
                state = self._base_state(plugin_id, manifest)
                msg = _build_skipped_message(
                    missing=missing,
                    memory_only=bool(rt.persistence.memory_only),
                    conflicts=conflicts,
                )
                state.update(
                    {
                        "state": "skipped",
                        "phase": "skipped",
                        "missing": missing,
                        "conflicts": conflicts,
                        "warnings": warnings,
                        "message": msg,
                        "updatedAt": _now_iso(),
                    }
                )
                self._states[plugin_id] = state
                return copy.deepcopy(state)

            if not missing and not setup_action:
                state = self._base_state(plugin_id, manifest)
                state.update({"state": "ready", "phase": "ready", "updatedAt": _now_iso()})
                self._states[plugin_id] = state
                return copy.deepcopy(state)

            if conflicts:
                logger.warning("插件 %s 依赖准备将变更共享 plugin-venv 已安装包版本：%s", plugin_id, warn)

            initial_state = "installing" if missing else "initializing"
            initial_msg = (
                f"正在后台自动安装依赖：{', '.join(missing)}"
                if missing
                else "正在后台初始化插件资源与模型…"
            )
            state = self._base_state(plugin_id, manifest)
            state.update(
                {
                    "state": initial_state,
                    "phase": initial_state,
                    "missing": list(missing),
                    "conflicts": conflicts,
                    "warnings": warnings,
                    "message": initial_msg,
                    "error": "",
                    "updatedAt": _now_iso(),
                }
            )
            self._states[plugin_id] = state

            self._spawn(
                rt,
                plugin_id=plugin_id,
                packages=packages,
                missing=missing,
                setup_action=setup_action,
                actor=actor,
                completion_key=completion_key,
            )
            return copy.deepcopy(state)

    def _spawn(
        self,
        rt: _ProvisioningRuntime,
        *,
        plugin_id: str,
        packages: list[str],
        missing: list[str] | None,
        setup_action: str | None,
        actor: str,
        completion_key: str,
    ) -> None:
        """Register the background provisioning task for plugin_id (caller holds its leaf lock).

        missing 为 None 表示依赖尚未探测：由任务自己先探测再安装（显式重试的受理路径）。
        """
        cancel_event = asyncio.Event()
        self._cancel_events[plugin_id] = cancel_event
        tenant_id = rt.core.identity.current_tenant_id or "t-1"
        task = asyncio.create_task(
            self._run_provision(
                rt,
                plugin_id=plugin_id,
                packages=packages,
                missing=missing,
                setup_action=setup_action,
                actor=actor,
                tenant_id=tenant_id,
                cancel_event=cancel_event,
                completion_key=completion_key,
            ),
            name=f"plugin-setup-{plugin_id}",
        )
        self._tasks[plugin_id] = task

    async def _run_provision(
        self,
        rt: _ProvisioningRuntime,
        *,
        plugin_id: str,
        packages: list[str],
        missing: list[str] | None,
        setup_action: str | None,
        actor: str,
        tenant_id: str,
        cancel_event: asyncio.Event,
        completion_key: str,
    ) -> None:
        try:
            if missing is None:
                # 显式重试：探测在任务里做，请求早已按「已受理」返回（WHTEST-904）。
                if cancel_event.is_set():
                    raise asyncio.CancelledError
                missing, conflicts = await self._probe_missing(rt, plugin_id, packages)
                if cancel_event.is_set():
                    raise asyncio.CancelledError
                # 探测期间插件被停用：与启用路径一样回到 idle，不再往共享 venv 里装东西。
                if plugin_id not in rt.registry or rt.runtime_overrides.get(plugin_id, False):
                    self._update(plugin_id, state="idle", message="插件已停用")
                    return
                warn = _format_conflict_warning(conflicts)
                if conflicts:
                    logger.warning("插件 %s 依赖准备将变更共享 plugin-venv 已安装包版本：%s", plugin_id, warn)
                self._update(
                    plugin_id,
                    missing=list(missing),
                    conflicts=conflicts,
                    warnings=[warn] if warn else [],
                    phase="installing",
                    message=(
                        f"正在后台自动安装依赖：{', '.join(missing)}"
                        if missing
                        else "运行依赖已齐，正在准备插件资源与模型…"
                    ),
                )
            if missing:
                if cancel_event.is_set():
                    raise asyncio.CancelledError
                install_result = await self._install_with_retry(rt, missing=missing, actor=actor)
                if cancel_event.is_set():
                    raise asyncio.CancelledError
                job_id = str((install_result.get("job") or {}).get("id") or "")
                self._update(
                    plugin_id,
                    jobId=job_id,
                    phase="reloading",
                    message="依赖安装完成，正在重启插件工作进程…",
                )
                async with rt.plugin_admin_guard(plugin_id), rt.lock:
                    if (
                        cancel_event.is_set()
                        or plugin_id not in rt.registry
                        or rt.runtime_overrides.get(plugin_id, False)
                    ):
                        self._update(plugin_id, state="idle", message="插件已停用")
                        return
                    reload_cancelled = await _run_reload_uninterruptible(rt)
                if reload_cancelled or cancel_event.is_set():
                    raise asyncio.CancelledError

            if setup_action:
                if cancel_event.is_set():
                    raise asyncio.CancelledError
                self._update(
                    plugin_id,
                    state="initializing",
                    missing=[],
                    message="正在初始化插件模型与资源…",
                )
                t1_client = next(
                    (
                        c.value
                        for c in (rt.host.contributions if rt.host else ())
                        if c.plugin_id == plugin_id and c.point == "t1.client" and c.value is not None
                    ),
                    None,
                )
                if t1_client is not None:
                    await t1_client.invoke(setup_action, {}, tenant=tenant_id, timeout=15.0)

            # 记录本次成功完成的清单签名：此后同一清单再次启用直接 ready（WHTEST-693）。
            self._completed[plugin_id] = completion_key
            self._update(
                plugin_id,
                state="ready",
                packages=packages,
                missing=[],
                conflicts=[],
                message="插件依赖与资源已就绪",
                error="",
                errorCode="",
            )
        except asyncio.CancelledError:
            self._update(plugin_id, state="idle", message="")
            raise
        except ServiceError as exc:
            logger.warning("插件 %s 自动准备依赖/初始化失败（%s）：%s", plugin_id, exc.code, exc.message)
            job_id = str((exc.data or {}).get("jobId") or "")
            self._update(
                plugin_id,
                state="failed",
                error=exc.message,
                errorCode=exc.code,
                message="",
                **({"jobId": job_id} if job_id else {}),
            )
        except Exception as exc:  # noqa: BLE001 - isolate background provisioning errors from host loop
            logger.warning("插件 %s 自动准备依赖/初始化异常：%s", plugin_id, exc)
            self._update(
                plugin_id,
                state="failed",
                error=str(exc) or type(exc).__name__,
                errorCode="",
                message="",
            )
        finally:
            current = self._tasks.get(plugin_id)
            if current is asyncio.current_task():
                self._tasks.pop(plugin_id, None)
            if self._cancel_events.get(plugin_id) is cancel_event:
                self._cancel_events.pop(plugin_id, None)

    async def _install_with_retry(
        self,
        rt: _ProvisioningRuntime,
        *,
        missing: list[str],
        actor: str,
    ) -> dict[str, Any]:
        last_exc: ServiceError | None = None
        for attempt in range(4):
            try:
                return await rt.plugin_runtime_env.install_packages_async(
                    packages=missing,
                    actor=actor,
                )
            except ServiceError as exc:
                last_exc = exc
                if exc.code != "runtime_env_busy" or attempt >= 3:
                    raise
                await asyncio.sleep(1.5)
        assert last_exc is not None
        raise last_exc

    def _update(self, plugin_id: str, **fields: Any) -> None:
        state = self._states.setdefault(plugin_id, self._base_state(plugin_id))
        # 改了 state 却没给 phase 时 phase 跟随 state：两者不会各说各话。
        if "state" in fields and "phase" not in fields:
            fields["phase"] = fields["state"]
        state.update(fields)
        state["updatedAt"] = _now_iso()

    def forget_completion(self, plugin_id: str) -> None:
        """清除成功完成记录（卸载 / 覆盖安装成功时调用，WHTEST-693 / WHTEST-702）。

        卸载（尤其 purge）可能删除已落盘的依赖 / 模型，重装后必须重新执行后台准备；
        覆盖安装（含同版本重传）替换了包内容而完成签名不含内容哈希，同样必须失效，
        否则再次启用会跳过新包的 setupAction；停用（cancel）则保留记录，因为磁盘上
        的依赖与模型仍然有效。
        """
        self._completed.pop(plugin_id, None)

    async def cancel(self, plugin_id: str) -> None:
        async with self._lock_for(plugin_id):
            cancel_event = self._cancel_events.pop(plugin_id, None)
            if cancel_event is not None:
                cancel_event.set()
            task = self._tasks.pop(plugin_id, None)
            self._states.pop(plugin_id, None)
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        async with self._lock_for(plugin_id):
            if plugin_id not in self._tasks:
                self._states.pop(plugin_id, None)

    async def cancel_all(self) -> None:
        for cancel_event in list(self._cancel_events.values()):
            cancel_event.set()
        self._cancel_events.clear()
        tasks = [task for task in self._tasks.values() if not task.done()]
        self._tasks.clear()
        self._states.clear()
        self._completed.clear()
        # 在途的依赖探测一并收掉：它们是在请求路径上起的任务，停机时不该留到事件循环关闭。
        flights = list(self._probe_flights.values())
        self._probe_flights.clear()
        for task in (*tasks, *flights):
            task.cancel()
        if tasks or flights:
            await asyncio.gather(*tasks, *flights, return_exceptions=True)
        for pid in list(self._states):
            if pid not in self._tasks:
                self._states.pop(pid, None)
