"""Regression tests for plugin dependency provisioner & runtime env fixes.

WHTEST-658/661/662/663/664/693/703/904.
"""

from __future__ import annotations

import asyncio
import io
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from wharttest_contracts import EntrySpec, PluginManifest, RequiresSpec, ServiceError, SourceSpec
from wharttest_server.app import create_app
from wharttest_server.runtime import PlatformRuntime
from wharttest_server.runtime.dep_provisioner import (
    AUTO_INSTALL_ENV,
    PluginDependencyProvisioner,
    is_auto_install_enabled,
)
from wharttest_services.plugin_runtime_env import PluginRuntimeEnvService, validate_package_spec

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_manifest(
    plugin_id: str,
    *,
    packages: list[str] | None = None,
    setup_action: str | None = None,
) -> PluginManifest:
    return PluginManifest(
        id=plugin_id,
        name=f"Fixture {plugin_id}",
        kind="integration",
        tier="T1",
        distribution="source",
        source=SourceSpec(repo="https://example.com/r", ref="v1", checksum="sha256:00"),
        requires=RequiresSpec(packages=list(packages or [])),
        permissions=["project.view"],
        entry=EntrySpec(
            transport="jsonrpc",
            command=["python", "-u", "worker.py"],
            setup_action=setup_action,
        ),
    )


class _FakeRuntime:
    """Minimal async runtime double implementing `_ProvisioningRuntime` for concurrency tests."""

    def __init__(
        self,
        plugin_id: str,
        manifest: PluginManifest,
        *,
        memory_only: bool = False,
        find_missing_fn: Any = None,
        find_conflicts_fn: Any = None,
        install_fn: Any = None,
        reload_fn: Any = None,
        setup_invoke_fn: Any = None,
    ) -> None:
        self.registry: dict[str, Any] = {plugin_id: SimpleNamespace(manifest=manifest)}
        self.persistence = SimpleNamespace(memory_only=memory_only)
        self.lock = asyncio.Lock()
        self._guard_locks: dict[str, asyncio.Lock] = {}
        self.runtime_overrides: dict[str, bool] = {plugin_id: False}
        self.core = SimpleNamespace(identity=SimpleNamespace(current_tenant_id="t-1"))
        self._reload_fn = reload_fn
        self.reload_count = 0
        self.setup_calls: list[str] = []

        async def _default_find_missing(pkgs: list[str]) -> list[str]:
            return list(pkgs)

        async def _default_find_conflicts(_pkgs: list[str]) -> list[dict[str, str]]:
            return []

        async def _default_install(*, packages: list[str], actor: str) -> dict[str, Any]:
            return {"job": {"id": f"job-{actor}", "status": "succeeded"}, "packages": packages}

        self.plugin_runtime_env = SimpleNamespace(
            find_missing_packages_async=find_missing_fn or _default_find_missing,
            find_package_conflicts_async=find_conflicts_fn or _default_find_conflicts,
            install_packages_async=install_fn or _default_install,
        )

        class _FakeClient:
            def __init__(self, outer: _FakeRuntime) -> None:
                self._outer = outer

            async def invoke(
                self,
                action: str,
                _payload: dict[str, Any],
                *,
                tenant: str = "t-1",
                timeout: float = 15.0,
            ) -> dict[str, Any]:
                _ = (tenant, timeout)
                self._outer.setup_calls.append(action)
                if setup_invoke_fn is not None:
                    return await setup_invoke_fn(action)
                return {"ok": True}

        self.host = SimpleNamespace(
            contributions=[
                SimpleNamespace(
                    plugin_id=plugin_id,
                    point="t1.client",
                    value=_FakeClient(self),
                )
            ]
        )

    @asynccontextmanager
    async def plugin_admin_guard(self, plugin_id: str) -> Any:
        lock = self._guard_locks.setdefault(plugin_id, asyncio.Lock())
        async with lock:
            yield

    async def reload(self) -> None:
        self.reload_count += 1
        if self._reload_fn is not None:
            await self._reload_fn()


# ---------------------------------------------------------------------------
# WHTEST-658: Version-aware missing dependency detection
# ---------------------------------------------------------------------------


def test_whtest_658_find_missing_packages_evaluates_version_specifiers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import wharttest_services.plugin_runtime_env as runtime_env_mod

    svc = PluginRuntimeEnvService(storage_root=tmp_path / "storage")

    # A controlled base-interpreter site-packages: pydantic 2.5.0 is "provided" through
    # --system-site-packages, so unsatisfied version constraints must be reported
    # (WHTEST-898: the check samples the plugin env view, not the host process env).
    system_sp = tmp_path / "system-site-packages"
    pydantic_info = system_sp / "pydantic-2.5.0.dist-info"
    pydantic_info.mkdir(parents=True)
    (pydantic_info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: pydantic\nVersion: 2.5.0\nSummary: data validation\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(runtime_env_mod, "_system_site_packages_dirs", lambda: [str(system_sp)])

    assert svc.find_missing_packages_sync(["pydantic"]) == []
    assert svc.find_missing_packages_sync(["pydantic>=1.0"]) == []
    assert svc.find_missing_packages_sync(["pydantic>=9999"]) == ["pydantic>=9999"]
    assert svc.find_missing_packages_sync(["pydantic==0.0.1"]) == ["pydantic==0.0.1"]
    assert svc.find_missing_packages_sync(["pydantic>=1.0", "pydantic>=9999"]) == ["pydantic>=9999"]
    assert svc.find_missing_packages_sync(["pydantic>=9999", "Pydantic>=9999"]) == ["pydantic>=9999"]

    conflicts = svc.find_package_conflicts_sync(["pydantic>=9999", "definitely-nonexistent-pkg>=1.0"])
    assert len(conflicts) == 1
    assert conflicts[0]["package"] == "pydantic"
    assert conflicts[0]["spec"] == "pydantic>=9999"
    assert conflicts[0]["installedVersion"]

    # Invalid PEP 440 specifier rejected upfront.
    with pytest.raises(ServiceError) as exc_info:
        validate_package_spec("numpy~=1")
    assert exc_info.value.code == "runtime_env_invalid_spec"

    # Verify custom plugin-venv shadows base packages in version evaluation.
    monkeypatch.setattr(
        svc,
        "_inspect_packages_sync",
        lambda: (
            [{"name": "foo", "normalizedName": "foo", "version": "2.1.0", "source": "custom"}],
            [
                {"name": "foo", "normalizedName": "foo", "version": "1.0.0", "source": "base"},
                {"name": "bar", "normalizedName": "bar", "version": "", "source": "base"},
                {"name": "baz", "normalizedName": "baz", "version": "not-a-pep440", "source": "base"},
            ],
        ),
    )
    assert svc.find_missing_packages_sync(["foo>=2.0,<3.0"]) == []
    assert svc.find_missing_packages_sync(["foo<2.0"]) == ["foo<2.0"]
    # Empty or unparseable installed versions fail closed when a specifier is declared.
    assert svc.find_missing_packages_sync(["bar>=1.0"]) == ["bar>=1.0"]
    assert svc.find_missing_packages_sync(["baz>=1.0"]) == ["baz>=1.0"]
    assert svc.find_missing_packages_sync(["bar"]) == []

    # Reverse shadowing: custom older version shadows newer base version.
    monkeypatch.setattr(
        svc,
        "_inspect_packages_sync",
        lambda: (
            [{"name": "foo", "normalizedName": "foo", "version": "1.0.0", "source": "custom"}],
            [{"name": "foo", "normalizedName": "foo", "version": "2.1.0", "source": "base"}],
        ),
    )
    assert svc.find_missing_packages_sync(["foo>=2.0"]) == ["foo>=2.0"]
    custom_conflicts = svc.find_package_conflicts_sync(["foo>=2.0"])
    assert custom_conflicts == [
        {"spec": "foo>=2.0", "package": "foo", "installedVersion": "1.0.0", "source": "custom"}
    ]


# ---------------------------------------------------------------------------
# WHTEST-661: No check-then-create race or orphan tasks on concurrent schedule
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_whtest_661_concurrent_schedule_creates_single_task_under_cancel_control() -> None:
    pid = "com.acme.concurrent-deps"
    manifest = _make_manifest(pid, packages=["some-missing-pkg>=1.0"])
    probe_started = asyncio.Event()
    release_probe = asyncio.Event()
    install_started = asyncio.Event()
    release_install = asyncio.Event()
    probe_calls = 0
    install_calls = 0

    async def slow_find_missing(pkgs: list[str]) -> list[str]:
        nonlocal probe_calls
        probe_calls += 1
        probe_started.set()
        await release_probe.wait()
        return list(pkgs)

    async def slow_install(*, packages: list[str], actor: str) -> dict[str, Any]:
        nonlocal install_calls
        _ = (packages, actor)
        install_calls += 1
        install_started.set()
        await release_install.wait()
        return {"job": {"id": "job-1", "status": "succeeded"}}

    rt = _FakeRuntime(
        pid,
        manifest,
        memory_only=True,
        find_missing_fn=slow_find_missing,
        install_fn=slow_install,
    )
    provisioner = PluginDependencyProvisioner()

    # Fire 5 concurrent schedule() calls. WHTEST-904：显式重试受理即返回，探测挪到了后台任务里，
    # 所以这些调用全部先落定，探测随后才在任务里开始（且只开始一次）。
    callers = [
        asyncio.create_task(provisioner.schedule(rt, pid, actor=f"u-{i}", force=True))  # type: ignore[arg-type]
        for i in range(5)
    ]
    results = await asyncio.gather(*callers)

    assert all(r["state"] == "installing" for r in results)
    assert probe_calls <= 1, "Per-plugin lock must prevent redundant probes while a task is registered"
    await asyncio.wait_for(probe_started.wait(), timeout=2.0)
    assert probe_calls == 1, "Per-plugin lock must prevent redundant probes while a task is registered"
    release_probe.set()
    await asyncio.wait_for(install_started.wait(), timeout=2.0)
    assert install_calls == 1
    assert pid in provisioner._tasks

    # Cancelling must cleanly stop the single tracked task with zero orphans.
    await provisioner.cancel(pid)
    assert pid not in provisioner._tasks
    assert pid not in provisioner._states
    assert install_calls == 1


@pytest.mark.asyncio
async def test_whtest_661_concurrent_enable_and_setup_retry_routes_serialized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_AUTO_INSTALL_PLUGIN_DEPS", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))

    pid = "com.acme.route-race-test"
    manifest_yaml = f"""manifestVersion: 1
id: {pid}
name: Route Race Fixture
version: 1.0.0
apiVersion: "1.x"
kind: integration
tier: T2
distribution: source
source:
  repo: https://github.com/example/racer
  ref: v1.0.0
  lockfile: uv.lock
  build: source
  license: Apache-2.0
  checksum: sha256:0000
requires:
  packages:
    - race-missing-pkg>=1.0
permissions:
  - project.view
data:
  class: none
client:
  runtime: iframe
  entry: ui/index.html
  sdk: "^2.0"
"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("racer/wharttest.plugin.yaml", manifest_yaml.encode("utf-8"))
        zf.writestr("racer/ui/index.html", "<!doctype html><html><body>OK</body></html>")

    rt = PlatformRuntime()
    await rt.start()
    try:
        install_calls = 0
        install_started = asyncio.Event()
        release_install = asyncio.Event()

        async def slow_find_missing(pkgs: list[Any]) -> list[str]:
            await asyncio.sleep(0.05)
            return [str(p) for p in pkgs]

        async def slow_install(*, packages: list[Any], actor: str) -> dict[str, Any]:
            nonlocal install_calls
            _ = (packages, actor)
            install_calls += 1
            install_started.set()
            await release_install.wait()
            return {"job": {"id": "rtenv-race", "status": "succeeded"}, "overview": {}}

        monkeypatch.setattr(rt.plugin_runtime_env, "find_missing_packages_async", slow_find_missing)
        monkeypatch.setattr(rt.plugin_runtime_env, "find_package_conflicts_async", _async_empty_list)
        monkeypatch.setattr(rt.plugin_runtime_env, "install_packages_async", slow_install)

        app = create_app(rt)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            up = await client.post(
                "/api/v1/plugins/install-offline",
                files={"file": ("racer-1.0.0.zip", buf.getvalue(), "application/zip")},
            )
            assert up.status_code == 200, up.text

            # First enable so plugin is active, then race two setup-retry + enable calls concurrently.
            en = await client.post(f"/api/v1/plugins/{pid}/enable")
            assert en.status_code == 200, en.text
            await asyncio.wait_for(install_started.wait(), timeout=2.0)

            r1, r2, r3 = await asyncio.gather(
                client.post(f"/api/v1/plugins/{pid}/setup-retry"),
                client.post(f"/api/v1/plugins/{pid}/setup-retry"),
                client.post(f"/api/v1/plugins/{pid}/enable"),
            )
            assert r1.status_code == 200
            assert r2.status_code == 200
            assert r3.status_code == 200
            assert install_calls == 1

            release_install.set()
            await rt.dep_provisioner.cancel(pid)
            assert pid not in rt.dep_provisioner._tasks
    finally:
        await rt.stop()


async def _async_empty_list(_pkgs: list[Any]) -> list[dict[str, str]]:
    return []


# ---------------------------------------------------------------------------
# WHTEST-662: Shield atomic reload from cancel() & self-heal early-exit paths
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_whtest_662_cancel_does_not_interrupt_in_progress_reload() -> None:
    pid = "com.acme.reload-shield"
    manifest = _make_manifest(pid, packages=["missing-shield-pkg"], setup_action="setup")
    reload_entered = asyncio.Event()
    allow_reload_finish = asyncio.Event()
    reload_cancelled_mid_flight = False
    reload_completed = False

    async def slow_reload() -> None:
        nonlocal reload_cancelled_mid_flight, reload_completed
        reload_entered.set()
        try:
            await allow_reload_finish.wait()
            reload_completed = True
        except asyncio.CancelledError:
            reload_cancelled_mid_flight = True
            raise

    rt = _FakeRuntime(pid, manifest, memory_only=True, reload_fn=slow_reload)
    provisioner = PluginDependencyProvisioner()

    await provisioner.schedule(rt, pid, actor="u-admin", force=True)  # type: ignore[arg-type]
    await asyncio.wait_for(reload_entered.wait(), timeout=2.0)

    # Cancel while rt.reload() is mid-flight inside rt.lock.
    cancel_task = asyncio.create_task(provisioner.cancel(pid))
    await asyncio.sleep(0.05)

    assert reload_cancelled_mid_flight is False, "cancel() must NOT abort an in-progress global reload"
    assert rt.lock.locked(), "rt.lock must remain held until the shielded reload finishes"
    assert not cancel_task.done(), "cancel() must wait for the shielded reload to complete"

    # Let reload complete; cancellation must propagate cleanly afterward and skip setup_action.
    allow_reload_finish.set()
    await asyncio.wait_for(cancel_task, timeout=2.0)

    assert reload_completed is True
    assert not rt.lock.locked()
    assert rt.setup_calls == [], "setupAction must not run after provisioning was cancelled"
    assert pid not in provisioner._tasks
    assert pid not in provisioner._states


def test_whtest_662_core_uninstall_and_disable_early_exit_self_heal_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))

    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        assert rt.host is not None
        core_pid = next(iter(rt.builtin_plugin_ids))

        # Simulate a half-loaded host left behind by an interrupted reload.
        rt._reload_incomplete = True
        rt.host = None

        resp = client.post(f"/api/v1/plugins/{core_pid}/uninstall")
        assert resp.status_code == 400
        assert resp.json()["code"] == "core_uninstall_forbidden"
        assert rt._reload_incomplete is False
        assert rt.host is not None
        assert any(e.id == core_pid and e.state == "active" for e in rt.host.entries)

        # Same self-healing guarantee on disable early-exit for a core plugin.
        rt._reload_incomplete = True
        rt.host = None

        resp2 = client.post(f"/api/v1/plugins/{core_pid}/disable")
        assert resp2.status_code == 400
        assert resp2.json()["code"] == "core_disable_forbidden"
        assert rt._reload_incomplete is False
        assert rt.host is not None
        assert any(e.id == core_pid and e.state == "active" for e in rt.host.entries)


# ---------------------------------------------------------------------------
# WHTEST-663: Fail-closed default auto-install & offline autoEnable=false
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_whtest_663_pg_mode_does_not_auto_install_without_explicit_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(AUTO_INSTALL_ENV, raising=False)
    assert is_auto_install_enabled(memory_only=False) is False
    assert is_auto_install_enabled(memory_only=True) is False

    monkeypatch.setenv(AUTO_INSTALL_ENV, "1")
    assert is_auto_install_enabled(memory_only=False) is True
    assert is_auto_install_enabled(memory_only=True) is True

    monkeypatch.setenv(AUTO_INSTALL_ENV, "0")
    assert is_auto_install_enabled(memory_only=False) is False

    # Unset env in PG mode (`memory_only=False`): schedule() must NOT auto-install into shared venv.
    monkeypatch.delenv(AUTO_INSTALL_ENV, raising=False)
    pid = "com.acme.pg-fail-closed"
    manifest = _make_manifest(pid, packages=["pydantic>=9999", "untrusted-pkg>=1.0"])
    install_called = False

    async def fake_conflicts(_pkgs: list[str]) -> list[dict[str, str]]:
        return [
            {
                "spec": "pydantic>=9999",
                "package": "pydantic",
                "installedVersion": "2.14.3",
                "source": "base",
            }
        ]

    install_entered = asyncio.Event()
    release_install = asyncio.Event()

    async def fake_install(*, packages: list[str], actor: str) -> dict[str, Any]:
        nonlocal install_called
        _ = (packages, actor)
        install_called = True
        install_entered.set()
        await release_install.wait()
        return {"job": {"id": "job-explicit", "status": "succeeded"}}

    rt = _FakeRuntime(
        pid,
        manifest,
        memory_only=False,
        find_conflicts_fn=fake_conflicts,
        install_fn=fake_install,
    )
    provisioner = PluginDependencyProvisioner()

    status = await provisioner.schedule(rt, pid, actor="u-admin")  # type: ignore[arg-type]
    assert status["state"] == "skipped"
    assert status["missing"] == ["pydantic>=9999", "untrusted-pkg>=1.0"]
    assert status["conflicts"]
    assert status["warnings"]
    assert "共享 plugin-venv" in status["warnings"][0]
    assert "仅内存演示模式" not in status["message"]
    assert install_called is False
    assert pid not in provisioner._tasks

    # Explicit confirmation (`force=True`, used by `POST /setup-retry`) is accepted first and only
    # then probes (WHTEST-904): the conflict warning is published as soon as the probe finishes,
    # before anything is written into the shared venv.
    forced = await provisioner.schedule(rt, pid, actor="u-admin", force=True)  # type: ignore[arg-type]
    assert forced["state"] == "installing"
    assert forced["phase"] == "probing"
    task = provisioner._tasks.get(pid)
    assert task is not None
    await asyncio.wait_for(install_entered.wait(), timeout=2.0)
    assert install_called is True
    in_flight = provisioner.get_status(pid, manifest)
    assert in_flight["state"] == "installing"
    assert in_flight["phase"] == "installing"
    assert in_flight["missing"] == ["pydantic>=9999", "untrusted-pkg>=1.0"]
    assert in_flight["warnings"]
    assert "共享 plugin-venv" in in_flight["warnings"][0]
    release_install.set()
    await task
    assert provisioner.get_status(pid, manifest)["state"] == "ready"


def test_whtest_663_offline_install_dialog_defaults_auto_enable_to_false() -> None:
    dialogs_src = (
        REPO_ROOT / "apps" / "web" / "src" / "pages" / "plugin-market" / "PluginMarket.dialogs.tsx"
    ).read_text(encoding="utf-8")
    assert "const [autoEnable, setAutoEnable] = useState(false);" in dialogs_src
    assert "const [autoEnable, setAutoEnable] = useState(true);" not in dialogs_src


# ---------------------------------------------------------------------------
# WHTEST-664: Accurate skipped message in PG mode vs memory-only mode
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_whtest_664_pg_mode_skipped_message_distinguishes_env_vs_memory_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pid = "com.acme.setup-only"
    manifest = _make_manifest(pid, packages=[], setup_action="setup")

    # Case 1: PG mode + WHARTTEST_AUTO_INSTALL_PLUGIN_DEPS=0 -> must NOT claim memory-only mode.
    monkeypatch.setenv(AUTO_INSTALL_ENV, "0")
    rt_pg = _FakeRuntime(pid, manifest, memory_only=False)
    provisioner = PluginDependencyProvisioner()
    st_pg_disabled = await provisioner.schedule(rt_pg, pid, actor="u-admin")  # type: ignore[arg-type]
    assert st_pg_disabled["state"] == "skipped"
    assert "仅内存演示模式" not in st_pg_disabled["message"]
    assert AUTO_INSTALL_ENV in st_pg_disabled["message"]

    # Case 2: PG mode + env unset -> default fail-closed message, NOT memory-only mode.
    monkeypatch.delenv(AUTO_INSTALL_ENV, raising=False)
    st_pg_default = await provisioner.schedule(rt_pg, pid, actor="u-admin")  # type: ignore[arg-type]
    assert st_pg_default["state"] == "skipped"
    assert "仅内存演示模式" not in st_pg_default["message"]

    # Case 3: Memory-only mode + env unset -> accurate memory-only message.
    rt_mem = _FakeRuntime(pid, manifest, memory_only=True)
    st_mem_default = await provisioner.schedule(rt_mem, pid, actor="u-admin")  # type: ignore[arg-type]
    assert st_mem_default["state"] == "skipped"
    assert "仅内存演示模式" in st_mem_default["message"]

    # Case 4: Memory-only mode + env=0 -> explicitly notes env disabled it.
    monkeypatch.setenv(AUTO_INSTALL_ENV, "false")
    st_mem_disabled = await provisioner.schedule(rt_mem, pid, actor="u-admin")  # type: ignore[arg-type]
    assert st_mem_disabled["state"] == "skipped"
    assert AUTO_INSTALL_ENV in st_mem_disabled["message"]


# ---------------------------------------------------------------------------
# WHTEST-693: Re-enable after completed provisioning must not re-run setup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_whtest_693_reenable_after_ready_returns_ready_without_rerunning_setup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(AUTO_INSTALL_ENV, "1")
    pid = "com.acme.reenable-setup"
    manifest = _make_manifest(pid, packages=["reenable-pkg>=1.0"], setup_action="setup")
    installed = {"done": False}

    async def find_missing(pkgs: list[str]) -> list[str]:
        return [] if installed["done"] else list(pkgs)

    async def install(*, packages: list[str], actor: str) -> dict[str, Any]:
        _ = (packages, actor)
        installed["done"] = True
        return {"job": {"id": "job-693", "status": "succeeded"}}

    rt = _FakeRuntime(pid, manifest, memory_only=False, find_missing_fn=find_missing, install_fn=install)
    provisioner = PluginDependencyProvisioner()

    first = await provisioner.schedule(rt, pid, actor="u-admin")  # type: ignore[arg-type]
    assert first["state"] == "installing"
    await provisioner._tasks[pid]
    assert provisioner.get_status(pid, manifest)["state"] == "ready"
    assert rt.setup_calls == ["setup"]
    assert rt.reload_count == 1

    # 停用走 cancel()（与 disable 路由一致）：不得遗忘已成功的准备记录。
    await provisioner.cancel(pid)
    assert pid not in provisioner._states

    # 再次启用：依赖已齐 + 同一清单已完成 -> 直接 ready，不建任务、不重跑 setupAction。
    again = await provisioner.schedule(rt, pid, actor="u-admin")  # type: ignore[arg-type]
    assert again["state"] == "ready", again
    assert pid not in provisioner._tasks
    assert rt.setup_calls == ["setup"]
    assert rt.reload_count == 1

    # 不经停用直接重复启用同样保持 ready。
    again2 = await provisioner.schedule(rt, pid, actor="u-admin")  # type: ignore[arg-type]
    assert again2["state"] == "ready"
    assert rt.setup_calls == ["setup"]

    # 显式 setup-retry（force=True）仍会重新执行准备：受理先回 installing/probing（依赖齐不齐
    # 要探测后才知道，WHTEST-904），探测发现依赖已齐后直接进初始化。
    forced = await provisioner.schedule(rt, pid, actor="u-admin", force=True)  # type: ignore[arg-type]
    assert forced["state"] == "installing"
    assert forced["phase"] == "probing"
    await provisioner._tasks[pid]
    assert rt.setup_calls == ["setup", "setup"]


@pytest.mark.asyncio
async def test_whtest_693_completion_invalidated_by_upgrade_missing_deps_and_uninstall(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(AUTO_INSTALL_ENV, "1")
    pid = "com.acme.invalidate-setup"
    manifest = _make_manifest(pid, packages=["invalidate-pkg>=1.0"], setup_action="setup")
    probe = {"missing": True}

    async def find_missing(pkgs: list[str]) -> list[str]:
        return list(pkgs) if probe["missing"] else []

    async def install(*, packages: list[str], actor: str) -> dict[str, Any]:
        _ = (packages, actor)
        probe["missing"] = False
        return {"job": {"id": "job-693b", "status": "succeeded"}}

    rt = _FakeRuntime(pid, manifest, memory_only=False, find_missing_fn=find_missing, install_fn=install)
    provisioner = PluginDependencyProvisioner()

    first = await provisioner.schedule(rt, pid, actor="u-admin")  # type: ignore[arg-type]
    assert first["state"] == "installing"
    await provisioner._tasks[pid]
    assert rt.setup_calls == ["setup"]

    # 升级（版本变化）使完成签名失配：即使依赖已齐也必须重跑 setupAction。
    upgraded = manifest.model_copy(update={"version": "2.0.0"})
    rt.registry[pid] = SimpleNamespace(manifest=upgraded)
    st = await provisioner.schedule(rt, pid, actor="u-admin")  # type: ignore[arg-type]
    assert st["state"] == "initializing", st
    await provisioner._tasks[pid]
    assert rt.setup_calls == ["setup", "setup"]

    # 共享 venv 中依赖被移除：即使完成记录仍在，也必须重新安装。
    probe["missing"] = True
    st = await provisioner.schedule(rt, pid, actor="u-admin")  # type: ignore[arg-type]
    assert st["state"] == "installing", st
    await provisioner._tasks[pid]
    assert rt.setup_calls == ["setup", "setup", "setup"]

    # 卸载遗忘完成记录：重装后再启用必须重新准备（purge 可能已删除模型）。
    await provisioner.cancel(pid)
    provisioner.forget_completion(pid)
    st = await provisioner.schedule(rt, pid, actor="u-admin")  # type: ignore[arg-type]
    assert st["state"] == "initializing", st
    await provisioner._tasks[pid]
    assert rt.setup_calls == ["setup"] * 4


# ---------------------------------------------------------------------------
# WHTEST-703: Partial-failure batch uninstall must forget completed plugins
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_whtest_703_partial_batch_uninstall_forgets_completion_of_uninstalled_plugins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """批量卸载中途失败时，已卸载（含 purge）插件的完成记录必须立即清除。

    复现：A(带 setupAction)、B(provides svc.b)、C(inject svc.b) 均启用 →
    批量卸载 [A,B] retention=purge → B 因 plugin_has_dependents 抛 409，A 已 purge；
    若 _completed[A] 残留，同版本重装再启用会直接 ready、跳过 setupAction。
    """
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_AUTO_INSTALL_PLUGIN_DEPS", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    (tmp_path / "home").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))

    pid_a = "com.acme.batch703.setup"
    pid_b = "com.acme.batch703.provider"
    pid_c = "com.acme.batch703.consumer"
    marker = tmp_path / "home" / "setup_ran_703.txt"

    # A 的 worker：setup invoke 时写 marker，模拟 setupAction 落盘模型 / 资源。
    worker_py = """from __future__ import annotations
import json, os, sys
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    m = req.get("method")
    p = req.get("params") or {}
    if m == "hello":
        print(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"status": "accept", "pluginVersion": "1.0.0", "methods": ["hello", "health", "invoke", "shutdown"], "pid": os.getpid()}}), flush=True)
    elif m == "health":
        print(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"ok": True}}), flush=True)
    elif m == "invoke":
        if p.get("action") == "setup":
            with open(os.path.join(os.environ["HOME"], "setup_ran_703.txt"), "w", encoding="utf-8") as fh:
                fh.write("done")
        print(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"ok": True}}), flush=True)
    elif m == "shutdown":
        print(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"ok": True}}), flush=True)
        break
"""
    manifest_a = f"""manifestVersion: 1
id: {pid_a}
name: Batch703 Setup T1
version: 1.0.0
apiVersion: "1.x"
kind: integration
tier: T1
distribution: source
source:
  repo: https://github.com/example/batch703
  ref: v1.0.0
  lockfile: uv.lock
  build: source
  license: Apache-2.0
  checksum: sha256:0000
entry:
  transport: jsonrpc
  command: ["python", "-u", "worker.py"]
  setupAction: setup
permissions:
  - project.view
data:
  class: none
"""

    def _t2_ui_manifest(pid: str, *, provides: str = "", inject: str = "") -> str:
        svc_block = ""
        if provides:
            svc_block += f"provides:\n  - {provides}\n"
        if inject:
            svc_block += f"inject:\n  - {inject}\n"
        return f"""manifestVersion: 1
id: {pid}
name: Batch703 {pid.split(".")[-1]}
version: 1.0.0
apiVersion: "1.x"
kind: ui
tier: T2
distribution: binary
{svc_block}data:
  class: none
client:
  runtime: iframe
  entry: index.html
  sdk: "^2.0"
"""

    def _zip(files: dict[str, str]) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for name, content in files.items():
                zf.writestr(name, content.encode("utf-8"))
        return buf.getvalue()

    zip_a = _zip({"batch703a/wharttest.plugin.yaml": manifest_a, "batch703a/worker.py": worker_py})
    zip_b = _zip(
        {
            "wharttest.plugin.yaml": _t2_ui_manifest(pid_b, provides="svc.b"),
            "index.html": "<div>provider</div>",
        }
    )
    zip_c = _zip(
        {
            "wharttest.plugin.yaml": _t2_ui_manifest(pid_c, inject="svc.b"),
            "index.html": "<div>consumer</div>",
        }
    )

    async def _wait_setup_ready(client: httpx.AsyncClient, pid: str) -> dict[str, Any]:
        final: dict[str, Any] = {}
        for _ in range(200):
            st = await client.get(f"/api/v1/plugins/{pid}/setup-status")
            assert st.status_code == 200, st.text
            final = st.json()
            if final["state"] in ("ready", "failed"):
                break
            await asyncio.sleep(0.05)
        return final

    rt = PlatformRuntime()
    await rt.start()
    try:
        app = create_app(rt)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            for filename, archive in (
                ("batch703a-1.0.0.zip", zip_a),
                ("batch703b-1.0.0.zip", zip_b),
                ("batch703c-1.0.0.zip", zip_c),
            ):
                up = await client.post(
                    "/api/v1/plugins/install-offline",
                    files={"file": (filename, archive, "application/zip")},
                )
                assert up.status_code == 200, up.text

            # 先启用 provider 再启用 consumer，保证 svc.b 已注册；三者均 active。
            for pid in (pid_b, pid_c, pid_a):
                en = await client.post(f"/api/v1/plugins/{pid}/enable")
                assert en.status_code == 200, en.text

            # A 的后台准备完成：setupAction 已执行、完成记录已登记。
            first = await _wait_setup_ready(client, pid_a)
            assert first["state"] == "ready", first
            assert marker.exists()
            assert pid_a in rt.dep_provisioner._completed

            # 批量卸载 [A,B] purge：A 先成功卸载，B 被 active 的 C 阻塞抛 409。
            batch = await client.post(
                "/api/v1/plugins/batch",
                json={"action": "uninstall", "pluginIds": [pid_a, pid_b], "retention": "purge"},
            )
            assert batch.status_code == 409, batch.text
            assert batch.json()["code"] == "plugin_has_dependents"

            # A 确实已被 purge，且完成记录必须随之清除——尽管整批没有成功返回。
            assert pid_a not in rt.installed_packages
            assert pid_a not in rt.registry
            assert pid_a not in rt.dep_provisioner._completed, (
                "批量中途失败时已 purge 插件的完成记录必须清除（WHTEST-703）"
            )
            # B 未被卸载：仍安装且 active，C 的依赖不被破坏。
            assert rt.market_state[pid_b]["installed"] is True
            assert rt.market_state[pid_b]["enabled"] is True

            # 模拟 purge 已删除模型：删 marker 后同版本重装 A 并启用。
            marker.unlink()
            up = await client.post(
                "/api/v1/plugins/install-offline",
                files={"file": ("batch703a-1.0.0.zip", zip_a, "application/zip")},
            )
            assert up.status_code == 200, up.text
            en = await client.post(f"/api/v1/plugins/{pid_a}/enable")
            assert en.status_code == 200, en.text
            assert en.json()["setup"]["state"] != "ready", (
                "完成记录残留会让同版本重装启用跳过 setupAction（WHTEST-703）"
            )

            again = await _wait_setup_ready(client, pid_a)
            assert again["state"] == "ready", again
            assert marker.exists(), "重装启用必须重新执行 setupAction 重建模型 / 资源"
            assert pid_a in rt.dep_provisioner._completed
    finally:
        await rt.stop()

# ---------------------------------------------------------------------------
# WHTEST-904: setup-retry is accepted without waiting for the dependency probe
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_whtest_904_setup_retry_is_accepted_before_the_probe_finishes() -> None:
    """慢机器上依赖探测要数秒：setup-retry 不得在请求路径上等它。

    修复前 schedule(force=True) 先探测再登记任务，POST /setup-retry 一直挂到探测结束，
    插件页面自己的 RPC 先超时（「RPC timeout: host.plugin.retrySetup」），既拿不到
    「已受理」也看不到进行中状态。修复后只登记任务并立刻回 installing/probing。
    """
    pid = "com.acme.slow-probe"
    manifest = _make_manifest(pid, packages=["slow-probe-pkg>=1.0"])
    probe_started = asyncio.Event()
    release_probe = asyncio.Event()
    install_started = asyncio.Event()
    release_install = asyncio.Event()
    probe_calls = 0
    install_calls = 0

    async def slow_find_missing(pkgs: list[str]) -> list[str]:
        nonlocal probe_calls
        probe_calls += 1
        probe_started.set()
        await release_probe.wait()
        return list(pkgs)

    async def slow_install(*, packages: list[str], actor: str) -> dict[str, Any]:
        nonlocal install_calls
        _ = (packages, actor)
        install_calls += 1
        install_started.set()
        await release_install.wait()
        return {"job": {"id": "job-904", "status": "succeeded"}}

    rt = _FakeRuntime(
        pid,
        manifest,
        memory_only=False,
        find_missing_fn=slow_find_missing,
        install_fn=slow_install,
    )
    provisioner = PluginDependencyProvisioner()

    accepted = await asyncio.wait_for(
        provisioner.schedule(rt, pid, actor="u-admin", force=True),  # type: ignore[arg-type]
        timeout=1.0,
    )
    assert accepted["state"] == "installing"
    assert accepted["phase"] == "probing"
    assert accepted["message"]
    assert accepted["errorCode"] == ""
    assert not install_started.is_set()

    await asyncio.wait_for(probe_started.wait(), timeout=2.0)
    # 探测还挂着时：再点一次重试、轮询一次状态，都不得再排一次探测，也不得重复建任务。
    again = await asyncio.wait_for(
        provisioner.schedule(rt, pid, actor="u-admin", force=True),  # type: ignore[arg-type]
        timeout=1.0,
    )
    assert again["state"] == "installing"
    polled = await asyncio.wait_for(provisioner.get_status_with_probe(rt, pid), timeout=1.0)  # type: ignore[arg-type]
    assert polled["state"] == "installing"
    assert polled["phase"] == "probing"
    assert probe_calls == 1
    assert len(provisioner._tasks) == 1

    release_probe.set()
    await asyncio.wait_for(install_started.wait(), timeout=2.0)
    installing = provisioner.get_status(pid, manifest)
    assert installing["state"] == "installing"
    assert installing["phase"] == "installing"
    assert installing["missing"] == ["slow-probe-pkg>=1.0"]
    assert install_calls == 1

    release_install.set()
    await asyncio.wait_for(asyncio.gather(*provisioner._tasks.values()), timeout=2.0)
    done = provisioner.get_status(pid, manifest)
    assert done["state"] == "ready"
    assert done["phase"] == "ready"
    assert done["errorCode"] == ""


@pytest.mark.asyncio
async def test_whtest_904_setup_only_retry_is_accepted_as_initializing() -> None:
    """没有依赖声明、只有 setupAction 的插件：重试受理即 initializing，不先闪「安装中」。"""
    pid = "com.acme.setup-only-retry"
    manifest = _make_manifest(pid, packages=[], setup_action="setup")
    probe_calls = 0

    async def counting_find_missing(pkgs: list[str]) -> list[str]:
        nonlocal probe_calls
        probe_calls += 1
        return list(pkgs)

    rt = _FakeRuntime(pid, manifest, find_missing_fn=counting_find_missing)
    provisioner = PluginDependencyProvisioner()

    accepted = await provisioner.schedule(rt, pid, actor="u-admin", force=True)  # type: ignore[arg-type]
    assert accepted["state"] == "initializing"
    assert accepted["phase"] == "initializing"
    await asyncio.wait_for(asyncio.gather(*provisioner._tasks.values()), timeout=2.0)
    assert probe_calls == 0
    assert rt.setup_calls == ["setup"]
    done = provisioner.get_status(pid, manifest)
    assert done["state"] == "ready"
    assert done["phase"] == "ready"


@pytest.mark.asyncio
async def test_whtest_904_setup_retry_route_answers_while_the_probe_is_still_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """路由层复现：探测挂住时 POST /setup-retry 仍须立刻受理，setup-status 照常给出进行中状态。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_AUTO_INSTALL_PLUGIN_DEPS", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))

    pid = "com.acme.route-slow-probe"
    manifest_yaml = f"""manifestVersion: 1
id: {pid}
name: Route Slow Probe Fixture
version: 1.0.0
apiVersion: "1.x"
kind: integration
tier: T2
distribution: source
source:
  repo: https://github.com/example/slowprobe
  ref: v1.0.0
  lockfile: uv.lock
  build: source
  license: Apache-2.0
  checksum: sha256:0000
requires:
  packages:
    - route-slow-pkg>=1.0
permissions:
  - project.view
data:
  class: none
client:
  runtime: iframe
  entry: ui/index.html
  sdk: "^2.0"
"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("slowprobe/wharttest.plugin.yaml", manifest_yaml.encode("utf-8"))
        zf.writestr("slowprobe/ui/index.html", "<!doctype html><html><body>OK</body></html>")

    rt = PlatformRuntime()
    await rt.start()
    try:
        gate: dict[str, Any] = {"block": False, "started": asyncio.Event(), "release": asyncio.Event()}
        installed: dict[str, bool] = {"done": False}
        install_calls = 0
        probe_calls = 0

        async def gated_find_missing(pkgs: list[Any]) -> list[str]:
            nonlocal probe_calls
            probe_calls += 1
            gate["started"].set()
            if gate["block"]:
                await gate["release"].wait()
            return [] if installed["done"] else [str(p) for p in pkgs]

        async def gated_install(*, packages: list[Any], actor: str) -> dict[str, Any]:
            nonlocal install_calls
            _ = (packages, actor)
            install_calls += 1
            installed["done"] = True
            return {"job": {"id": "rtenv-904", "status": "succeeded"}, "overview": {}}

        monkeypatch.setattr(rt.plugin_runtime_env, "find_missing_packages_async", gated_find_missing)
        monkeypatch.setattr(rt.plugin_runtime_env, "find_package_conflicts_async", _async_empty_list)
        monkeypatch.setattr(rt.plugin_runtime_env, "install_packages_async", gated_install)

        app = create_app(rt)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            up = await client.post(
                "/api/v1/plugins/install-offline",
                files={"file": ("slowprobe-1.0.0.zip", buf.getvalue(), "application/zip")},
            )
            assert up.status_code == 200, up.text

            # 启用时自动准备先跑完（依赖齐、无 setupAction），之后才模拟「下一次探测挂住」。
            en = await asyncio.wait_for(client.post(f"/api/v1/plugins/{pid}/enable"), timeout=5.0)
            assert en.status_code == 200, en.text
            for _ in range(200):
                if pid not in rt.dep_provisioner._tasks:
                    break
                await asyncio.sleep(0.02)
            assert pid not in rt.dep_provisioner._tasks

            gate.update({"block": True, "started": asyncio.Event(), "release": asyncio.Event()})
            before = probe_calls
            # 修复前：这一步会一直等到探测被放行（页面上就是「RPC timeout」）。
            retry = await asyncio.wait_for(client.post(f"/api/v1/plugins/{pid}/setup-retry"), timeout=3.0)
            assert retry.status_code == 200, retry.text
            setup = retry.json()["setup"]
            assert setup["state"] == "installing"
            assert setup["phase"] == "probing"
            await asyncio.wait_for(gate["started"].wait(), timeout=2.0)
            assert probe_calls == before + 1

            status = await asyncio.wait_for(client.get(f"/api/v1/plugins/{pid}/setup-status"), timeout=3.0)
            assert status.status_code == 200, status.text
            assert status.json()["state"] == "installing"
            assert status.json()["phase"] == "probing"
            assert probe_calls == before + 1, "进行中的状态轮询不得再排队一次探测"

            gate["release"].set()
            for _ in range(200):
                if pid not in rt.dep_provisioner._tasks:
                    break
                await asyncio.sleep(0.02)
            assert pid not in rt.dep_provisioner._tasks
            final = await client.get(f"/api/v1/plugins/{pid}/setup-status")
            assert final.status_code == 200, final.text
            assert final.json()["state"] == "ready", final.text
            assert install_calls == 1, "依赖已齐的重试不得重复安装"
    finally:
        await rt.stop()


@pytest.mark.asyncio
async def test_whtest_904_install_timeout_failure_keeps_stable_error_code_and_job_id() -> None:
    pid = "com.acme.big-deps"
    manifest = _make_manifest(pid, packages=["sherpa-like-big-pkg>=1.0"])

    async def timeout_install(*, packages: list[str], actor: str) -> dict[str, Any]:
        _ = (packages, actor)
        raise ServiceError(
            "runtime_env_timeout",
            "环境操作超时（>600 秒），已中止执行。",
            data={"jobId": "rtenv-940da3f7ed"},
            http_status=504,
        )

    rt = _FakeRuntime(pid, manifest, install_fn=timeout_install)
    provisioner = PluginDependencyProvisioner()

    accepted = await provisioner.schedule(rt, pid, actor="zhaow", force=True)  # type: ignore[arg-type]
    assert accepted["errorCode"] == ""
    await provisioner._tasks[pid]

    failed = await provisioner.get_status_with_probe(rt, pid)  # type: ignore[arg-type]
    assert failed["state"] == "failed"
    assert failed["phase"] == "failed"
    # 稳定错误码 + 任务号随状态一起下发：页面不必解析中文句子就能区分「超时」并指向任务日志。
    assert failed["errorCode"] == "runtime_env_timeout"
    assert failed["jobId"] == "rtenv-940da3f7ed"
    assert "超时" in failed["error"]
    # 失败详情留在状态里：之后的每次轮询拿到的都与任务结束时一致。
    assert await provisioner.get_status_with_probe(rt, pid) == failed  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_whtest_904_retry_probe_failure_or_disable_during_probe_never_installs() -> None:
    install_calls = 0

    async def fake_install(*, packages: list[str], actor: str) -> dict[str, Any]:
        nonlocal install_calls
        _ = (packages, actor)
        install_calls += 1
        return {"job": {"id": "job-x", "status": "succeeded"}}

    # 1) 探测本身失败：failed + 稳定错误码，不安装。
    pid = "com.acme.probe-error"
    manifest = _make_manifest(pid, packages=["bad-spec"])

    async def failing_find_missing(pkgs: list[str]) -> list[str]:
        raise ServiceError("runtime_env_invalid_spec", "依赖包声明不合法", http_status=400)

    rt = _FakeRuntime(pid, manifest, find_missing_fn=failing_find_missing, install_fn=fake_install)
    provisioner = PluginDependencyProvisioner()
    accepted = await provisioner.schedule(rt, pid, actor="u-admin", force=True)  # type: ignore[arg-type]
    assert accepted["state"] == "installing"
    await provisioner._tasks[pid]
    failed = provisioner.get_status(pid, manifest)
    assert failed["state"] == "failed"
    assert failed["phase"] == "failed"
    assert failed["errorCode"] == "runtime_env_invalid_spec"
    assert failed["error"] == "依赖包声明不合法"
    assert install_calls == 0

    # 2) 探测期间插件被停用：回到 idle，不往共享 venv 里装东西。
    pid2 = "com.acme.probe-disabled"
    manifest2 = _make_manifest(pid2, packages=["some-pkg>=1.0"])
    gate: dict[str, Any] = {"started": asyncio.Event(), "release": asyncio.Event()}

    async def gated_find_missing(pkgs: list[str]) -> list[str]:
        gate["started"].set()
        await gate["release"].wait()
        return list(pkgs)

    rt2 = _FakeRuntime(pid2, manifest2, find_missing_fn=gated_find_missing, install_fn=fake_install)
    provisioner2 = PluginDependencyProvisioner()
    accepted2 = await provisioner2.schedule(rt2, pid2, actor="u-admin", force=True)  # type: ignore[arg-type]
    assert accepted2["state"] == "installing"
    await asyncio.wait_for(gate["started"].wait(), timeout=2.0)
    rt2.runtime_overrides[pid2] = True
    gate["release"].set()
    await asyncio.wait_for(asyncio.gather(*provisioner2._tasks.values()), timeout=2.0)
    idle = provisioner2.get_status(pid2, manifest2)
    assert idle["state"] == "idle"
    assert idle["phase"] == "idle"
    assert idle["message"] == "插件已停用"
    assert install_calls == 0


@pytest.mark.asyncio
async def test_whtest_904_concurrent_status_probes_share_one_scan() -> None:
    pid = "com.acme.poll-burst"
    manifest = _make_manifest(pid, packages=["polled-pkg>=1.0"])
    gate: dict[str, Any] = {"block": True, "started": asyncio.Event(), "release": asyncio.Event()}
    probe_calls = 0

    async def slow_find_missing(pkgs: list[str]) -> list[str]:
        nonlocal probe_calls
        probe_calls += 1
        gate["started"].set()
        if gate["block"]:
            await gate["release"].wait()
        return list(pkgs)

    rt = _FakeRuntime(pid, manifest, find_missing_fn=slow_find_missing)
    provisioner = PluginDependencyProvisioner()

    # 轮询叠在一起（上一次还没回来下一次又到）：同一插件只扫一次，结果一致。
    pollers = [
        asyncio.create_task(provisioner.get_status_with_probe(rt, pid))  # type: ignore[arg-type]
        for _ in range(5)
    ]
    await asyncio.wait_for(gate["started"].wait(), timeout=2.0)
    gate["release"].set()
    results = await asyncio.wait_for(asyncio.gather(*pollers), timeout=2.0)
    await asyncio.sleep(0)
    assert probe_calls == 1
    assert all(r["state"] == "idle" and r["missing"] == ["polled-pkg>=1.0"] for r in results)
    assert not provisioner._probe_flights

    # 只合并不缓存：错开的轮询各扫各的（安装完成后必须读到新落盘的包）。
    gate["block"] = False
    again = await provisioner.get_status_with_probe(rt, pid)  # type: ignore[arg-type]
    assert again["missing"] == ["polled-pkg>=1.0"]
    assert probe_calls == 2

    # 一个等待方被取消（停用插件）不取消大家共用的那次扫描，其余等待方照常拿到结果。
    gate.update({"block": True, "started": asyncio.Event(), "release": asyncio.Event()})
    first = asyncio.create_task(provisioner.get_status_with_probe(rt, pid))  # type: ignore[arg-type]
    second = asyncio.create_task(provisioner.get_status_with_probe(rt, pid))  # type: ignore[arg-type]
    await asyncio.wait_for(gate["started"].wait(), timeout=2.0)
    await asyncio.sleep(0)
    first.cancel()
    gate["release"].set()
    second_result = await asyncio.wait_for(second, timeout=2.0)
    assert second_result["missing"] == ["polled-pkg>=1.0"]
    assert probe_calls == 3
