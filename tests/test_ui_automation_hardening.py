"""Regression tests for the UI automation hardening slice (WHTEST-1063 / 965 / 964 / 963 / 962).

Each test reproduces the original defect on the product path it lived on:
- 1063: DNS negative caching, short subrequest timeout, one shared cache per execution;
- 965: worker-level browser slot cap across projects, cancel-aware queueing, busy inspect,
  and the headed-without-display error;
- 964: Chinese sensitive-name heuristics and the export-side secret re-check;
- 963: Chromium sandbox auto-detection, operator override and one-shot fallback;
- 962: inspect artifact count/TTL retention, write rollback and orphan sweep.

No real browser is required: engine paths run against fake Playwright objects and store
paths against tmp_path SQLite, so nothing touches data/ or a dev database.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "bundled-plugins" / "ui-automation"
BACKEND_DIR = PLUGIN_DIR / "backend"  # 后端 worker 与同级模块在 backend/


def _load_modules() -> dict[str, Any]:
    """Load ui-automation modules under isolated sys.modules aliases (same pattern as the main test file)."""
    cache_key = "_wharttest_ui_automation_loaded"
    cached = sys.modules.get(cache_key)
    if cached is not None:
        return cached  # type: ignore[return-value]
    prev_path = list(sys.path)
    saved: dict[str, Any] = {}
    names = (
        "redact",
        "outbound",
        "outbound_proxy",
        "store",
        "browser_engine",
        "ai_prompts",
        "script_export",
        "host_context",
        "worker",
    )
    for name in names:
        if name in sys.modules:
            saved[name] = sys.modules.pop(name)
    sys.path.insert(0, str(BACKEND_DIR))
    loaded: dict[str, Any] = {}
    try:
        for name in names:
            spec = importlib.util.spec_from_file_location(name, BACKEND_DIR / f"{name}.py")
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            sys.modules[name] = mod
            spec.loader.exec_module(mod)
            loaded[name] = mod
    finally:
        sys.path[:] = prev_path
        for name in names:
            sys.modules.pop(name, None)
        sys.modules.update(saved)
    sys.modules[cache_key] = loaded  # type: ignore[assignment]
    return loaded


def _wait_for(predicate: Any, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return bool(predicate())


_READY_ENGINE = {
    "ready": True,
    "playwrightInstalled": True,
    "browserReady": True,
    "browserSource": "system",
    "browserPath": "/fake/chrome",
    "hint": "",
}


class _FakePlaywright:
    def __init__(self, browser: Any) -> None:
        self._browser = browser

    def __enter__(self) -> Any:
        return SimpleNamespace(chromium=SimpleNamespace(launch=lambda **_kw: self._browser))

    def __exit__(self, *_exc: Any) -> None:
        return None


def _install_fake_playwright(monkeypatch: pytest.MonkeyPatch, browser: Any) -> None:
    fake_sync_api = SimpleNamespace(sync_playwright=lambda: _FakePlaywright(browser))
    monkeypatch.setitem(sys.modules, "playwright", SimpleNamespace(sync_api=fake_sync_api))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_sync_api)


# ---------- WHTEST-1063: DNS negative cache, short timeout, execution-level sharing ----------


def test_subrequest_dns_failure_cached_with_short_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed lookup is refused once and cached: sibling resources never re-wait the timeout."""
    outbound = _load_modules()["outbound"]
    calls: list[tuple[str, int, float]] = []

    def failing_resolve(host: str, port: int, *, timeout: float = 5.0) -> list[str]:
        calls.append((host, port, timeout))
        raise outbound.OutboundError("dns_error", f"域名 {host} 解析超时。")

    monkeypatch.setattr(outbound, "resolve_host", failing_resolve)
    guard = outbound.SubrequestGuard(["10.0.0.0/8"])
    for path in ("/a.js", "/b.js", "/c.css"):
        assert guard.allows(f"http://cdn-slow.test{path}") is False
    assert len(calls) == 1
    # The subrequest path uses the short budget, not the 5s navigation-target timeout.
    assert calls[0][2] <= outbound.SUBREQUEST_RESOLVE_TIMEOUT_SECONDS <= 1.0
    # The enforcing proxy shares the same guard cache: no second lookup for the same host:port
    # (an absolute-form HTTP request arrives with the URL's port, here 80).
    addresses, reason = outbound.proxy_connect_addresses(
        "cdn-slow.test", 80, outbound.parse_allowlist(["10.0.0.0/8"]), guard.resolve_cached
    )
    assert addresses == () and reason == "dns_error"
    assert len(calls) == 1
    # A different host pays its own single lookup.
    assert guard.allows("http://other-slow.test/x.js") is False
    assert len(calls) == 2


def test_subrequest_dns_negative_cache_expires_after_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    outbound = _load_modules()["outbound"]
    now = [1000.0]
    calls: list[str] = []

    def failing_resolve(host: str, port: int, *, timeout: float = 5.0) -> list[str]:
        calls.append(host)
        raise outbound.OutboundError("dns_error", f"域名 {host} 解析失败。")

    monkeypatch.setattr(outbound, "resolve_host", failing_resolve)
    guard = outbound.SubrequestGuard(["10.0.0.0/8"], negative_ttl=30.0, clock=lambda: now[0])
    assert guard.allows("http://cdn.test/a.js") is False
    now[0] += 29.0
    assert guard.allows("http://cdn.test/b.js") is False
    assert len(calls) == 1  # still inside the negative TTL
    now[0] += 2.0
    assert guard.allows("http://cdn.test/c.js") is False
    assert len(calls) == 2  # TTL expired: one fresh attempt, still fail-closed


def test_subrequest_dns_success_cached_and_allowlist_still_enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    outbound = _load_modules()["outbound"]
    answers = {"intranet.test": ["10.1.2.3"], "public.test": ["8.8.8.8"]}
    calls: list[str] = []

    def resolve(host: str, port: int, *, timeout: float = 5.0) -> list[str]:
        calls.append(host)
        if host not in answers:
            raise outbound.OutboundError("dns_error", f"域名 {host} 解析失败。")
        return list(answers[host])

    monkeypatch.setattr(outbound, "resolve_host", resolve)
    guard = outbound.SubrequestGuard(["10.0.0.0/8"])
    assert guard.allows("http://intranet.test/a.js") is True
    assert guard.allows("http://intranet.test/b.js") is True
    assert calls == ["intranet.test"]
    # A cached success never widens the whitelist: resolved-but-off-list stays refused.
    assert guard.allows("http://public.test/a.js") is False
    assert guard.allows("http://public.test/b.js") is False
    assert calls == ["intranet.test", "public.test"]


def _inflight_scenario(outcome: str, outbound: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    entered = threading.Event()
    release = threading.Event()
    calls: list[str] = []

    def slow_resolve(host: str, port: int, *, timeout: float = 5.0) -> list[str]:
        calls.append(host)
        entered.set()
        if not release.wait(5.0):
            raise AssertionError("resolve never released")
        if outcome == "fail":
            raise outbound.OutboundError("dns_error", f"域名 {host} 解析超时。")
        return ["10.1.2.3"]

    monkeypatch.setattr(outbound, "resolve_host", slow_resolve)
    guard = outbound.SubrequestGuard(["10.0.0.0/8"])
    results: list[Any] = []
    errors: list[Any] = []

    def worker() -> None:
        try:
            results.append(guard.resolve_cached("shared.test", 80))
        except outbound.OutboundError as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    threads[0].start()
    assert entered.wait(5.0)  # leader is inside the lookup, inflight registered
    for t in threads[1:]:
        t.start()
    release.set()
    for t in threads:
        t.join(5.0)
    assert len(calls) == 1, outcome
    if outcome == "ok":
        assert errors == [] and results == [["10.1.2.3"]] * 4
    else:
        assert results == [] and len(errors) == 4


def test_concurrent_lookups_share_one_inflight_resolve(monkeypatch: pytest.MonkeyPatch) -> None:
    """Same-host requests arriving during a lookup share it — success or failure."""
    outbound = _load_modules()["outbound"]
    _inflight_scenario("ok", outbound, monkeypatch)
    _inflight_scenario("fail", outbound, monkeypatch)


def test_execution_shares_one_dns_guard_across_contexts_and_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """One run = one DNS cache: every case context's route guard and the proxy reuse it."""
    mods = _load_modules()
    engine, outbound = mods["browser_engine"], mods["outbound"]

    created: list[Any] = []
    real_guard = outbound.SubrequestGuard

    def recording_guard(allowlist: Any, **kw: Any) -> Any:
        guard = real_guard(allowlist, **kw)
        created.append(guard)
        return guard

    monkeypatch.setattr(engine, "SubrequestGuard", recording_guard)

    proxy_guards: list[Any] = []

    @contextmanager
    def fake_proxy(allowlist: Any, block_log: Any, guard: Any = None) -> Any:
        proxy_guards.append(guard)
        yield "http://127.0.0.1:9"

    monkeypatch.setattr(engine, "enforcing_proxy", fake_proxy)
    monkeypatch.setattr(engine, "probe_engine_status", lambda _data_dir=None: dict(_READY_ENGINE))

    contexts: list[Any] = []

    class FakePage:
        url = ""

        def set_default_timeout(self, _ms: int) -> None:
            pass

        def goto(self, url: str, **_kw: Any) -> None:
            self.url = url

    class FakeContext:
        def __init__(self) -> None:
            self.handlers: list[Any] = []
            contexts.append(self)

        def route(self, pattern: str, handler: Any) -> None:
            assert pattern == "**/*"
            self.handlers.append(handler)

        def new_page(self) -> Any:
            return FakePage()

        def close(self) -> None:
            pass

    class FakeBrowser:
        def new_context(self, **_kw: Any) -> Any:
            return FakeContext()

        def close(self) -> None:
            pass

    _install_fake_playwright(monkeypatch, FakeBrowser())

    cases = [
        {
            "id": f"c{i}",
            "code": f"C{i}",
            "name": f"case {i}",
            "steps": [{"id": f"s{i}", "no": 1, "name": "go", "action": "goto", "value": "http://127.0.0.1:8080/"}],
        }
        for i in (1, 2)
    ]
    _status, results, passed, failed, error, _skipped, _msg = engine.execute_cases_playwright(
        cases,
        environment={"baseUrl": "", "timeoutMs": 2000, "headless": True},
        element_map={},
        artifact_saver=lambda _raw: "",
        cancel_event=threading.Event(),
        allowed_targets=["127.0.0.0/8"],
    )
    assert (passed, failed, error) == (2, 0, 0), results
    assert len(created) == 1, "one DNS guard per execution, not per context"
    assert proxy_guards == created
    assert len(contexts) == 2

    resolve_calls: list[str] = []

    def counting_resolve(host: str, port: int, *, timeout: float = 5.0) -> list[str]:
        resolve_calls.append(host)
        return ["10.0.9.9"]  # resolved, but off-whitelist -> refused and cached

    monkeypatch.setattr(outbound, "resolve_host", counting_resolve)

    class FakeRoute:
        def __init__(self, url: str) -> None:
            self.request = SimpleNamespace(url=url)
            self.action = ""

        def continue_(self) -> None:
            self.action = "continue"

        def abort(self, code: str) -> None:
            self.action = f"abort:{code}"

    for ctx in contexts:
        route = FakeRoute("http://third-party.test/app.js")
        ctx.handlers[0](route)
        assert route.action == "abort:blockedbyclient"
    assert resolve_calls == ["third-party.test"], "second context must reuse the cached answer"

# ---------- WHTEST-965: worker-level browser concurrency cap ----------


# 在哪里跑（执行节点）与被测系统在哪（项目环境）是两件事，都由宿主解析后注入 _host：这里给最小的一份。
RUN_NODE = {"nodeId": "node-1", "name": "CI 测试机", "status": "online"}
RUN_ENV = {"id": "env-1", "name": "Staging", "baseUrl": "http://127.0.0.1:8080", "variables": []}


def _start_run(rt: Any, host: dict[str, Any], name: str) -> str:
    scoped = {
        **host,
        "executionNode": RUN_NODE,
        "environment": RUN_ENV,
        "outboundTargets": ["127.0.0.1"],
    }
    case = rt.handle_invoke(
        "cases/create",
        {"_host": host, "projectVersionId": "v-1", "name": name, "steps": [{"action": "goto", "value": "/"}]},
    )
    assert case["ok"] is True, case
    started = rt.handle_invoke(
        "runs/start",
        {
            "_host": scoped,
            "projectVersionId": "v-1",
            "caseIds": [case["item"]["id"]],
            "nodeId": RUN_NODE["nodeId"],
            "environmentId": RUN_ENV["id"],
        },
    )
    assert started["ok"] is True, started
    return str(started["item"]["id"])


def test_worker_runs_are_node_orchestrated_without_local_browsers(tmp_path: Path) -> None:
    """切片E：两个项目的 runs/start 都只落 queued + 节点计划——没有本地执行线程、不占浏览器槽位。"""
    mods = _load_modules()
    store_mod, worker_mod = mods["store"], mods["worker"]

    def fake_prober(url: str, **_kwargs: Any) -> dict[str, Any]:
        return {
            "url": url,
            "title": "",
            "elements": [{"name": "按钮", "tag": "button", "locator": {"strategy": "css", "value": "#go"}}],
            "screenshotId": "",
            "domSnapshot": "",
            "loginDetected": False,
            "loginAttempted": False,
        }

    rt = worker_mod.UiAutomationRuntime(
        store_mod.UiAutomationStore(tmp_path / "ua-cap"),
        page_prober=fake_prober,
        max_concurrent_runs=1,
    )
    host_a = {"tenantId": "t-1", "projectId": "p-a", "userId": "u-1", "outboundTargets": ["127.0.0.1"]}
    host_b = {"tenantId": "t-1", "projectId": "p-b", "userId": "u-1", "outboundTargets": ["127.0.0.1"]}
    run_a = _start_run(rt, host_a, "case-p-a")
    run_b = _start_run(rt, host_b, "case-p-b")
    # 两轮都进入各自的节点编排注册表（宿主经 node-run 触发后才真正执行），记录保持 queued。
    assert run_a in rt._node_runs and run_b in rt._node_runs
    assert rt.store.get_run("t-1", "p-a", run_a)["status"] == "queued"
    assert rt.store.get_run("t-1", "p-b", run_b)["status"] == "queued"
    # 浏览器槽位没有被执行占用：真实页面探查（ai/probe-page，唯一本地浏览器入口）照常可用。
    probed = rt.handle_invoke(
        "ai/probe-page",
        {"_host": {**host_a, "executionNode": RUN_NODE}, "goal": "打开 http://127.0.0.1:9/", "nodeId": RUN_NODE["nodeId"]},
    )
    assert probed["ok"] is True, probed
    # 清理：走完编排协议，不占「单活动执行」名额。
    for host, run_id in ((host_a, run_a), (host_b, run_b)):
        fin = rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": run_id})
        assert fin["ok"] is True


def test_node_run_cancel_and_probe_slot_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """取消走编排协议（置位 → node-next done:cancelled → 收尾落库）；槽位占满时探页报 busy。"""
    mods = _load_modules()
    store_mod, worker_mod = mods["store"], mods["worker"]
    probed: list[str] = []

    def fake_prober(url: str, **_kwargs: Any) -> dict[str, Any]:
        probed.append(url)
        return {
            "url": url,
            "title": "",
            "elements": [{"name": "按钮", "tag": "button", "locator": {"strategy": "css", "value": "#go"}}],
            "screenshotId": "",
            "domSnapshot": "",
            "loginDetected": False,
            "loginAttempted": False,
        }

    rt = worker_mod.UiAutomationRuntime(
        store_mod.UiAutomationStore(tmp_path / "ua-busy"),
        page_prober=fake_prober,
        max_concurrent_runs=1,
    )
    monkeypatch.setattr(worker_mod, "INSPECT_SLOT_WAIT_SECONDS", 0.05)
    host_a = {"tenantId": "t-1", "projectId": "p-a", "userId": "u-1"}
    run = _start_run(rt, host_a, "case-p-a")

    # 节点编排取消（WHEST-2136）：立即落库 cancelled——没有本地线程可打断，页面当即看到
    # 终态；下一次 node-next 返回 done:cancelled，收尾补 skipped 行后终态保持 cancelled。
    rt.handle_invoke("runs/node-next", {"_host": host_a, "runId": run})
    cancel = rt.handle_invoke("runs/cancel", {"_host": host_a, "runId": run})
    assert cancel["ok"] is True, cancel
    assert rt.store.get_run("t-1", "p-a", run)["status"] == "cancelled"
    nxt = rt.handle_invoke("runs/node-next", {"_host": host_a, "runId": run})
    assert nxt["done"] is True and nxt["status"] == "cancelled"
    rt.handle_invoke("runs/node-finalize", {"_host": host_a, "runId": run})
    assert rt.store.get_run("t-1", "p-a", run)["status"] == "cancelled"

    # 槽位上限只剩真实页面探查在用：占满时探页报 busy（绝不排队阻塞 RPC），释放后恢复。
    # 注意编排中的执行不占槽位。
    probe_host = {**host_a, "executionNode": RUN_NODE, "outboundTargets": ["127.0.0.1"]}
    probe_payload = {"_host": probe_host, "goal": "打开 http://127.0.0.1:9/", "nodeId": RUN_NODE["nodeId"]}
    assert rt._browser_slots.acquire(blocking=False)
    try:
        busy = rt.handle_invoke("ai/probe-page", probe_payload)
        assert busy["ok"] is False and busy["code"] == "browser_busy", busy
        assert probed == []
    finally:
        rt._browser_slots.release()
    ok = rt.handle_invoke("ai/probe-page", probe_payload)
    assert ok["ok"] is True, ok
    assert probed == ["http://127.0.0.1:9/"]


def test_browser_slot_limit_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    worker_mod = _load_modules()["worker"]
    monkeypatch.delenv("WHARTTEST_UI_MAX_CONCURRENT_RUNS", raising=False)
    assert worker_mod._browser_slot_limit() == worker_mod.MAX_CONCURRENT_BROWSER_SESSIONS
    for raw, expected in (("3", 3), ("99", 8), ("0", 1), ("-2", 1), ("abc", 4)):
        monkeypatch.setenv("WHARTTEST_UI_MAX_CONCURRENT_RUNS", raw)
        assert worker_mod._browser_slot_limit() == expected


def test_headed_launch_without_display_names_the_cause(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _load_modules()["browser_engine"]
    monkeypatch.setattr(engine, "platform", SimpleNamespace(system=lambda: "Linux"))
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    launched: list[dict[str, Any]] = []
    pw = SimpleNamespace(chromium=SimpleNamespace(launch=lambda **kw: launched.append(kw) or object()))
    with pytest.raises(engine.EngineError) as exc:
        engine._launch_chromium(pw, headless=False, slow_mo_ms=0, data_dir=None)
    assert exc.value.code == "browser_launch_failed"
    assert "无头" in exc.value.message and "DISPLAY" in exc.value.message
    assert launched == []
    # With a display present the headed launch proceeds normally.
    monkeypatch.setenv("DISPLAY", ":0")
    engine._launch_chromium(pw, headless=False, slow_mo_ms=0, data_dir=None)
    assert len(launched) == 1 and launched[0]["headless"] is False


# ---------- WHTEST-963: Chromium sandbox defense-in-depth ----------


def test_chromium_sandbox_detection_and_override(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _load_modules()["browser_engine"]
    monkeypatch.setattr(engine, "platform", SimpleNamespace(system=lambda: "Linux"))
    monkeypatch.delenv("WHARTTEST_UI_CHROMIUM_SANDBOX", raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    assert engine._chromium_sandbox_enabled() is False  # root container: documented trade-off
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(
        engine, "_read_sysctl", lambda path: "0" if "unprivileged_userns_clone" in path else None
    )
    assert engine._chromium_sandbox_enabled() is False  # Debian-style userns gate off
    monkeypatch.setattr(
        engine, "_read_sysctl", lambda path: "0" if path.endswith("max_user_namespaces") else None
    )
    assert engine._chromium_sandbox_enabled() is False  # no user namespaces available
    monkeypatch.setattr(engine, "_read_sysctl", lambda path: None)
    assert engine._chromium_sandbox_enabled() is True  # non-root + userns available
    monkeypatch.setenv("WHARTTEST_UI_CHROMIUM_SANDBOX", "0")
    assert engine._chromium_sandbox_enabled() is False
    monkeypatch.setenv("WHARTTEST_UI_CHROMIUM_SANDBOX", "1")
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    assert engine._chromium_sandbox_enabled() is True  # explicit operator override wins
    monkeypatch.delenv("WHARTTEST_UI_CHROMIUM_SANDBOX")
    monkeypatch.setattr(engine, "platform", SimpleNamespace(system=lambda: "Windows"))
    assert engine._chromium_sandbox_enabled() is True

    # The launch args follow the decision, keeping the proxy / QUIC hardening intact.
    launched: list[dict[str, Any]] = []
    pw = SimpleNamespace(chromium=SimpleNamespace(launch=lambda **kw: launched.append(kw) or object()))
    monkeypatch.setattr(engine, "platform", SimpleNamespace(system=lambda: "Linux"))
    monkeypatch.setenv("WHARTTEST_UI_CHROMIUM_SANDBOX", "1")
    engine._launch_chromium(pw, headless=True, slow_mo_ms=0, data_dir=None)
    assert launched[-1]["chromium_sandbox"] is True
    assert "--no-sandbox" not in launched[-1]["args"]
    assert "--disable-quic" in launched[-1]["args"]
    monkeypatch.setenv("WHARTTEST_UI_CHROMIUM_SANDBOX", "0")
    engine._launch_chromium(pw, headless=True, slow_mo_ms=0, data_dir=None)
    assert launched[-1]["chromium_sandbox"] is False
    assert "--no-sandbox" in launched[-1]["args"]
    assert "--disable-quic" in launched[-1]["args"]


def test_sandbox_launch_failure_falls_back_once(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    engine = _load_modules()["browser_engine"]
    monkeypatch.setenv("WHARTTEST_UI_CHROMIUM_SANDBOX", "1")
    calls: list[dict[str, Any]] = []

    def launch(**kw: Any) -> Any:
        calls.append(kw)
        if len(calls) == 1:
            raise RuntimeError(
                "Failed to move to new namespace: PID namespaces supported, but network "
                "namespaces not supported, and the kernel.unprivileged_userns_clone sysctl is 0"
            )
        return SimpleNamespace(ok=True)

    pw = SimpleNamespace(chromium=SimpleNamespace(launch=launch))
    browser = engine._launch_chromium(pw, headless=True, slow_mo_ms=0, data_dir=None)
    assert browser.ok is True
    assert len(calls) == 2
    assert calls[0]["chromium_sandbox"] is True
    assert calls[1]["chromium_sandbox"] is False and "--no-sandbox" in calls[1]["args"]
    err = capsys.readouterr().err
    assert "沙箱" in err and "--no-sandbox" in err


def test_non_sandbox_launch_failure_does_not_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _load_modules()["browser_engine"]
    monkeypatch.setenv("WHARTTEST_UI_CHROMIUM_SANDBOX", "1")
    calls: list[dict[str, Any]] = []

    def launch(**kw: Any) -> Any:
        calls.append(kw)
        raise RuntimeError("Executable doesn't exist at /fake/chrome")

    pw = SimpleNamespace(chromium=SimpleNamespace(launch=launch))
    with pytest.raises(engine.EngineError) as exc:
        engine._launch_chromium(pw, headless=True, slow_mo_ms=0, data_dir=None)
    assert exc.value.code == "browser_launch_failed"
    assert len(calls) == 1  # unrelated failures must not mask themselves behind a retry

# ---------- t-1207: 有头模式开窗即目标视口尺寸，消除「放大放小」闪烁 ----------


def test_launch_chromium_window_size_arg_conversion(monkeypatch: pytest.MonkeyPatch) -> None:
    """window_size 入参转成 --window-size=<w>,<h>：沙箱两个分支都保留；未传尺寸不带该参数。"""
    engine = _load_modules()["browser_engine"]
    launched: list[dict[str, Any]] = []
    pw = SimpleNamespace(chromium=SimpleNamespace(launch=lambda **kw: launched.append(kw) or object()))

    monkeypatch.setenv("WHARTTEST_UI_CHROMIUM_SANDBOX", "1")
    engine._launch_chromium(pw, headless=False, slow_mo_ms=0, data_dir=None, window_size=(1440, 900))
    args = launched[-1]["args"]
    assert "--window-size=1440,900" in args
    assert "--disable-quic" in args and "--no-sandbox" not in args  # 沙箱分支的既有参数不动

    monkeypatch.setenv("WHARTTEST_UI_CHROMIUM_SANDBOX", "0")
    engine._launch_chromium(pw, headless=True, slow_mo_ms=0, data_dir=None, window_size=(1280, 720))
    args = launched[-1]["args"]
    assert "--window-size=1280,720" in args
    assert "--no-sandbox" in args  # 回退分支同样带上窗口尺寸

    # 未传尺寸时维持旧行为：launch args 里绝不出现 --window-size。
    monkeypatch.delenv("WHARTTEST_UI_CHROMIUM_SANDBOX", raising=False)
    engine._launch_chromium(pw, headless=True, slow_mo_ms=0, data_dir=None)
    assert not any(arg.startswith("--window-size=") for arg in launched[-1]["args"])


def test_execute_cases_launches_window_at_context_viewport(monkeypatch: pytest.MonkeyPatch) -> None:
    """套件执行路径：launch args 带 --window-size 且与后续 new_context 的 viewport 一致。

    根因回归（t-1207）：过去浏览器以默认尺寸开窗、随后每条用例的 viewport 再把窗口压到
    目标尺寸，有头模式下窗口「默认 → 1440x900」反复跳变即用户看到的放大放小闪烁。
    """
    engine = _load_modules()["browser_engine"]
    monkeypatch.setattr(engine, "probe_engine_status", lambda _data_dir=None: dict(_READY_ENGINE))

    launch_args: list[list[str]] = []
    context_viewports: list[dict[str, int]] = []

    class FakePage:
        url = ""

        def set_default_timeout(self, _ms: int) -> None:
            pass

        def goto(self, url: str, **_kw: Any) -> None:
            self.url = url

    class FakeContext:
        def route(self, _pattern: str, _handler: Any) -> None:
            pass

        def new_page(self) -> Any:
            return FakePage()

        def close(self) -> None:
            pass

    class FakeBrowser:
        def new_context(self, **kw: Any) -> Any:
            context_viewports.append(dict(kw.get("viewport") or {}))
            return FakeContext()

        def close(self) -> None:
            pass

    class FakePWSession:
        def __enter__(self) -> Any:
            def launch(**kw: Any) -> Any:
                launch_args.append(list(kw.get("args") or []))
                return FakeBrowser()

            return SimpleNamespace(chromium=SimpleNamespace(launch=launch))

        def __exit__(self, *_exc: Any) -> None:
            return None

    fake_sync_api = SimpleNamespace(sync_playwright=lambda: FakePWSession())
    monkeypatch.setitem(sys.modules, "playwright", SimpleNamespace(sync_api=fake_sync_api))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_sync_api)

    cases = [
        {
            "id": "c1",
            "code": "C1",
            "name": "case 1",
            "steps": [{"id": "s1", "no": 1, "name": "go", "action": "goto", "value": "http://127.0.0.1:8080/"}],
        }
    ]

    def _run(environment: dict[str, Any]) -> None:
        _status, results, passed, failed, error, _skipped, _msg = engine.execute_cases_playwright(
            cases,
            environment=environment,
            element_map={},
            artifact_saver=lambda _raw: "",
            cancel_event=threading.Event(),
            allowed_targets=["127.0.0.0/8"],
        )
        assert (passed, failed, error) == (1, 0, 0), results

    # 环境未配视口：默认 1440x900，开窗即该尺寸。
    _run({"baseUrl": "", "timeoutMs": 2000, "headless": True})
    assert len(launch_args) == 1
    assert "--window-size=1440,900" in launch_args[0]
    assert context_viewports == [{"width": 1440, "height": 900}]

    # 环境显式视口：launch 尺寸跟随同一解析值，与 context viewport 严格一致（无可见跳变）。
    _run({"baseUrl": "", "timeoutMs": 2000, "headless": True, "viewportWidth": 1280, "viewportHeight": 800})
    assert "--window-size=1280,800" in launch_args[-1]
    assert context_viewports[-1] == {"width": 1280, "height": 800}

# ---------- WHTEST-964: Chinese sensitive names & export re-check ----------


def test_sensitive_detection_covers_chinese_names() -> None:
    mods = _load_modules()
    redact, engine = mods["redact"], mods["browser_engine"]
    for name in ("密码", "登录口令", "API密钥", "访问令牌", "私钥", "用户凭证", "ADMIN_PASSWORD", "api_key"):
        assert redact.is_sensitive_name(name) is True, name
    for name in ("用户名", "orderId", "BASE_URL", "页面标题"):
        assert redact.is_sensitive_name(name) is False, name
    # Chinese element labels mask filled values; harmless labels stay readable.
    assert redact.mask_step_value("hunter2", field_hint="登录页.密码输入框") == redact.MASK
    assert redact.mask_step_value("alice", field_hint="登录页.用户名输入框") == "alice"
    # Chinese query-param names are masked like their English counterparts.
    masked = redact.redact_url("http://x.test/cb?密码=abc123&next=1")
    assert "密码=******" in masked and "abc123" not in masked
    # Engine-level secret extraction honors the heuristic even without the secret flag.
    values, secrets = engine.env_variables_and_secrets(
        {"variables": [{"key": "密码", "value": "hunter2", "secret": False}]}
    )
    assert values["密码"] == "hunter2" and "hunter2" in secrets


def test_chinese_labeled_fill_value_masked_in_step_result() -> None:
    mods = _load_modules()
    engine, outbound = mods["browser_engine"], mods["outbound"]
    element_map = {
        "pg1:el1": {
            "locator": {"strategy": "css", "value": "#pwd"},
            "fallbacks": [],
            "pageName": "登录页",
            "name": "密码输入框",
        }
    }

    class FakeLocator:
        def __init__(self) -> None:
            self.first = self
            self.filled = ""

        def fill(self, value: str, timeout: int = 0) -> None:
            self.filled = value

    class FakePage:
        url = ""

        def locator(self, _expr: str) -> FakeLocator:
            return FakeLocator()

    step = {
        "id": "s1", "no": 1, "name": "输入密码", "action": "fill",
        "pageId": "pg1", "elementId": "el1", "value": "hunter2",
    }
    res = engine._run_single_step(
        FakePage(),
        step,
        base_url="",
        variables={},
        secrets=set(),
        element_map=element_map,
        default_timeout_ms=1000,
        artifact_saver=lambda _raw: "",
        allowlist=outbound.parse_allowlist(["127.0.0.0/8"]),
    )
    assert res["status"] == "passed", res
    assert res["value"] == "******"
    assert "hunter2" not in json.dumps(res, ensure_ascii=False)


def test_export_rechecks_mislabeled_and_duplicate_secret_values() -> None:
    """secret=False on a credential-named variable, or a plain copy of a secret, never exports raw."""
    export_mod = _load_modules()["script_export"]
    secret = "SuperSecret99!"
    env = {
        "variables": [
            {"key": "ADMIN_PASSWORD", "value": secret, "secret": False},  # mislabeled by the user
            {"key": "NOTE", "value": f"pw={secret}", "secret": False},  # plain duplicate
            {"key": "ADMIN_USER", "value": "alice", "secret": False},
        ]
    }
    _filename, code = export_mod.generate_playwright_script([], environment=env, element_map={})
    assert secret not in code
    secret_line = next(ln for ln in code.splitlines() if ln.startswith("SECRET_VAR_KEYS"))
    assert "'ADMIN_PASSWORD'" in secret_line and "'NOTE'" in secret_line
    default_line = next(ln for ln in code.splitlines() if ln.startswith("DEFAULT_VARS"))
    assert "ADMIN_PASSWORD" not in default_line and "NOTE" not in default_line
    assert "'alice'" in default_line  # genuinely plain values stay usable
    compile(code, "t.py", "exec")


# ---------- WHTEST-962: inspect artifact retention, rollback, orphan sweep ----------


def test_inspect_artifacts_bounded_by_count(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store_mod = _load_modules()["store"]
    monkeypatch.setattr(store_mod, "INSPECT_ARTIFACT_MAX_COUNT", 3)
    st = store_mod.UiAutomationStore(tmp_path / "ua-count")
    ids = [st.save_artifact("t-1", "p-1", f"shot-{i}".encode(), run_id="inspect") for i in range(5)]
    with st._conn() as conn:
        rows = conn.execute(
            "SELECT id FROM artifacts WHERE tenant_id = 't-1' AND project_id = 'p-1' AND run_id = 'inspect'"
        ).fetchall()
    assert {str(r["id"]) for r in rows} == set(ids[2:])  # newest three kept
    for old in ids[:2]:
        with pytest.raises(store_mod.StoreError):
            st.get_artifact("t-1", "p-1", old)
    for keep_id in ids[2:]:
        assert st.get_artifact("t-1", "p-1", keep_id)["bytes"]
    files = list((st.artifacts_dir / "t-1" / "p-1" / "inspect").glob("*.jpg"))
    assert len(files) == 3  # pruned rows took their files with them


def test_inspect_artifacts_expire_by_ttl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store_mod = _load_modules()["store"]
    st = store_mod.UiAutomationStore(tmp_path / "ua-ttl")
    real_now = store_mod._utc_now
    monkeypatch.setattr(store_mod, "_utc_now", lambda: "2020-01-01T00:00:00Z")
    old_id = st.save_artifact("t-1", "p-1", b"old", run_id="inspect")
    monkeypatch.setattr(store_mod, "_utc_now", real_now)
    new_id = st.save_artifact("t-1", "p-1", b"new", run_id="inspect")
    with pytest.raises(store_mod.StoreError):
        st.get_artifact("t-1", "p-1", old_id)
    assert st.get_artifact("t-1", "p-1", new_id)["bytes"] == b"new"


def test_inspect_prune_scoped_to_project_and_run_artifacts_survive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_mod = _load_modules()["store"]
    monkeypatch.setattr(store_mod, "INSPECT_ARTIFACT_MAX_COUNT", 1)
    st = store_mod.UiAutomationStore(tmp_path / "ua-scope")
    run_art = st.save_artifact("t-1", "p-1", b"run-shot", run_id="run-x")
    other_project = st.save_artifact("t-1", "p-2", b"other", run_id="inspect")
    other_tenant = st.save_artifact("t-2", "p-1", b"other-t", run_id="inspect")
    first = st.save_artifact("t-1", "p-1", b"a1", run_id="inspect")
    second = st.save_artifact("t-1", "p-1", b"a2", run_id="inspect")
    # Run artifacts and other projects'/tenants' inspect shots are untouched.
    assert st.get_artifact("t-1", "p-1", run_art)["bytes"] == b"run-shot"
    assert st.get_artifact("t-1", "p-2", other_project)["bytes"] == b"other"
    assert st.get_artifact("t-2", "p-1", other_tenant)["bytes"] == b"other-t"
    with pytest.raises(store_mod.StoreError):
        st.get_artifact("t-1", "p-1", first)
    assert st.get_artifact("t-1", "p-1", second)["bytes"] == b"a2"


def test_save_artifact_rolls_back_file_when_insert_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store_mod = _load_modules()["store"]
    st = store_mod.UiAutomationStore(tmp_path / "ua-rollback")

    def boom() -> str:
        raise RuntimeError("db down")

    monkeypatch.setattr(store_mod, "_utc_now", boom)
    with pytest.raises(RuntimeError):
        st.save_artifact("t-1", "p-1", b"shot", run_id="inspect")
    inspect_dir = st.artifacts_dir / "t-1" / "p-1" / "inspect"
    assert not inspect_dir.exists() or list(inspect_dir.iterdir()) == []
    with st._conn() as conn:
        row = conn.execute("SELECT COUNT(*) AS c FROM artifacts").fetchone()
        assert int(row["c"]) == 0


def test_orphan_inspect_files_swept_after_grace(tmp_path: Path) -> None:
    store_mod = _load_modules()["store"]
    st = store_mod.UiAutomationStore(tmp_path / "ua-orphan")
    directory = st.artifacts_dir / "t-1" / "p-1" / "inspect"
    directory.mkdir(parents=True)
    orphan = directory / "art-orphan.jpg"
    orphan.write_bytes(b"old orphan")
    old = time.time() - 2 * store_mod.INSPECT_ORPHAN_GRACE_SECONDS
    os.utime(orphan, (old, old))
    fresh_orphan = directory / "art-fresh.jpg"
    fresh_orphan.write_bytes(b"possibly in-flight save")
    live_id = st.save_artifact("t-1", "p-1", b"live", run_id="inspect")
    assert not orphan.exists()  # legacy orphan cleaned
    assert fresh_orphan.exists()  # inside the grace window: a concurrent save may still insert it
    assert st.get_artifact("t-1", "p-1", live_id)["bytes"] == b"live"


