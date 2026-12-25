"""Worker-side tests for bundled plugin notifications (docs/NOTIFICATIONS.md §11).

Covers the bounded in-memory queue, the manifest event declarations, the two reporting points
(api-testing ``run.finished``, test-cases ``cases.generated``) and a subprocess smoke test of the
optional ``notifications/drain`` method. The host-side gate lives in apps/server and is not here.
"""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
import yaml
from wharttest_contracts import PluginManifest, PluginNotificationEvent

pytestmark = pytest.mark.heavy

REPO_ROOT = Path(__file__).resolve().parents[1]
API_DIR = REPO_ROOT / "bundled-plugins" / "api-testing"
API_BACKEND_DIR = API_DIR / "backend"
TC_DIR = REPO_ROOT / "bundled-plugins" / "test-cases"
TC_BACKEND_DIR = TC_DIR / "backend"
# The plugin's modules in dependency order (same shape as the sibling test files).
# ``dataset`` since the CSV data-driven runs (store imports it); a missing name fails the whole api fixture at import.
_API_MODULE_NAMES = (
    "redact", "outbound", "scripts", "dbquery", "executor", "dataset", "store", "importers", "exports",
    "ai_prompts", "worker",
)
_TC_MODULE_NAMES = ("store", "xlsx", "imports", "ai_prompts", "exports", "worker")
_SEAL_KEY_ENV = "WHARTTEST_PLUGIN_SEAL_KEY"
_RUN_FINAL = ("done", "cancelled", "failed")
_API_HOST = {"tenantId": "t-1", "projectId": "p-1", "userId": "u-9", "userDisplayName": "操作人"}
_TC_HOST = {"tenantId": "t-1", "projectId": "p-1", "userId": "u-7", "userDisplayName": "Tester"}

_MODULES: dict[str, dict[str, ModuleType]] = {}


def _load_plugin(
    plugin_dir: Path,
    names: tuple[str, ...],
    cache_key: str,
    *,
    module_dir: Path | None = None,
) -> dict[str, ModuleType]:
    """Load one plugin's modules under private names (the sibling plugins reuse ``store`` etc.).

    The generic top-level names are borrowed from ``sys.modules`` only while the module bodies
    execute and restored right after: nothing leaks into another test module.
    """
    cached = _MODULES.get(cache_key)
    if cached is not None:
        return cached
    source_dir = module_dir or plugin_dir
    saved = {name: sys.modules.get(name) for name in names}
    private_names: list[str] = []
    old_flag = sys.dont_write_bytecode
    sys.dont_write_bytecode = True  # never leave __pycache__ inside the plugin source dir
    try:
        modules: dict[str, ModuleType] = {}
        for name in names:
            private = f"_wharttest_notif_test_{cache_key}_{name}"
            spec = importlib.util.spec_from_file_location(private, source_dir / f"{name}.py")
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            sys.modules[private] = module
            sys.modules[name] = module
            private_names.append(private)
            modules[name] = module
        # The api-testing sealing moved into the backend SDK: keep the ``seal`` name on the
        # namespace so the behavior assertions still run (against the SDK's seal module).
        if cache_key == "api":
            modules["seal"] = importlib.import_module("wharttest_plugin_sdk.seal")
        for name in names:
            modules[name].__spec__.loader.exec_module(modules[name])
    finally:
        sys.dont_write_bytecode = old_flag
        for private in private_names:
            sys.modules.pop(private, None)
        for name, original in saved.items():
            if original is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = original
    _MODULES[cache_key] = modules
    return modules


@pytest.fixture(scope="module")
def api() -> SimpleNamespace:
    return SimpleNamespace(
        **_load_plugin(API_DIR, _API_MODULE_NAMES, "api", module_dir=API_BACKEND_DIR)
    )


@pytest.fixture(scope="module")
def tc() -> SimpleNamespace:
    return SimpleNamespace(
        **_load_plugin(TC_DIR, _TC_MODULE_NAMES, "tc", module_dir=TC_BACKEND_DIR)
    )


@pytest.fixture(scope="module", autouse=True)
def _worker_seal_key() -> Iterator[None]:
    """Give the in-process plugin modules a seal key (the host injects one for the real worker)."""
    old = os.environ.get(_SEAL_KEY_ENV)
    os.environ[_SEAL_KEY_ENV] = base64.b64encode(os.urandom(32)).decode("ascii")
    try:
        yield
    finally:
        if old is None:
            os.environ.pop(_SEAL_KEY_ENV, None)
        else:
            os.environ[_SEAL_KEY_ENV] = old


@pytest.fixture
def api_rt(api: SimpleNamespace, tmp_path: Path) -> Iterator[Any]:
    rt = api.worker.ApiTestingRuntime(api.store.ApiTestingStore(tmp_path / "data"))
    yield rt
    for active in list(rt._active.values()):
        active.thread.join(20)


# ---------- the bounded queue ----------


def _queue_factory(worker_module: Any) -> Any:
    """The queue class of one worker (test-cases uses the backend SDK's validated queue)."""
    return getattr(worker_module, "NotificationQueue", None) or worker_module._NotificationQueue


def _queue_event(instance_key: str, **overrides: Any) -> dict[str, Any]:
    """A complete wire event valid for both the SDK queue and the legacy raw queue."""
    event: dict[str, Any] = {
        "event": "run.finished",
        "instanceKey": instance_key,
        "projectId": "p-1",
        "actorId": "u-9",
        "targetId": "",
        "targetName": f"任务 {instance_key}",
        "linkQuery": "",
        "facts": {"status": "done"},
    }
    event.update(overrides)
    return event


@pytest.mark.parametrize("ns", ["api", "tc"])
def test_queue_put_drain_and_dropped_reset(ns: str, request: pytest.FixtureRequest) -> None:
    queue = _queue_factory(request.getfixturevalue(ns).worker)()
    first, second = _queue_event("run:1"), _queue_event("run:2")
    queue.put(first)
    queue.put(second)
    taken, dropped = queue.drain(limit=1)
    assert (taken, dropped) == ([first], 0)
    assert queue.drain() == ([second], 0)
    assert queue.drain() == ([], 0)  # drained empty stays empty, dropped stays reset


@pytest.mark.parametrize("ns", ["api", "tc"])
def test_queue_full_drops_oldest_and_counts(ns: str, request: pytest.FixtureRequest) -> None:
    queue = _queue_factory(request.getfixturevalue(ns).worker)(capacity=3)
    for n in range(5):
        queue.put(_queue_event(f"run:{n}"))
    taken, dropped = queue.drain()
    assert dropped == 2  # 5 puts into 3 slots: the two oldest were squeezed out
    assert [item["instanceKey"] for item in taken] == [f"run:{n}" for n in (2, 3, 4)]
    assert queue.drain() == ([], 0)  # the drop counter is consumed by the drain that saw it


@pytest.mark.parametrize("ns", ["api", "tc"])
def test_queue_concurrent_puts_lose_nothing(ns: str, request: pytest.FixtureRequest) -> None:
    queue = _queue_factory(request.getfixturevalue(ns).worker)(capacity=200)
    total = 80

    def _produce(tag: str) -> None:
        for n in range(total):
            queue.put(_queue_event(f"run:{tag}-{n}"))

    threads = [threading.Thread(target=_produce, args=(tag,)) for tag in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    taken, dropped = queue.drain(limit=200)
    assert dropped == 0
    while True:
        more, _ = queue.drain(limit=200)
        if not more:
            break
        taken.extend(more)
    keys = [item["instanceKey"] for item in taken]
    assert len(keys) == 2 * total and len(set(keys)) == 2 * total  # nothing lost, nothing twice


# ---------- manifest declarations ----------


@pytest.mark.parametrize(
    ("plugin_dir", "event_key", "facts"),
    [
        (API_DIR, "run.finished", ["status", "total", "passed", "failed"]),
        (API_DIR, "ai.generated", ["scenarios", "tests", "rejected"]),
        (TC_DIR, "cases.generated", ["accepted", "rejected"]),
    ],
)
def test_manifest_declares_notification_events(
    plugin_dir: Path, event_key: str, facts: list[str]
) -> None:
    data = yaml.safe_load((plugin_dir / "wharttest.plugin.yaml").read_text(encoding="utf-8"))
    manifest = PluginManifest.model_validate(data)
    assert manifest.notifications is not None
    # A plugin may ship several events; every one must be declared completely.
    events = {event.key: event for event in manifest.notifications.events}
    assert event_key in events
    event = events[event_key]
    assert event.level == "info"
    assert [fact.key for fact in event.facts] == facts
    # The declared link must be the plugin's own page route (the host prefixes linkQuery onto it).
    page_path = next(
        slot.path for slot in (manifest.client.slots if manifest.client else []) if slot.slot == "project.page.route"
    )
    assert event.link == page_path


# ---------- api-testing: run.finished ----------


def _api_invoke(rt: Any, action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    return rt.handle_invoke(action, {**(payload or {}), "_host": _API_HOST})


def _api_ok(rt: Any, action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    res = _api_invoke(rt, action, payload)
    assert res.get("ok") is True, (action, res)
    return res


def _drain_until_event(rt: Any, timeout: float = 20.0) -> tuple[list[dict[str, Any]], int]:
    """The run thread enqueues the event right after the run lands in a final state; poll for it."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        events, dropped = rt._notifications.drain()
        if events:
            return events, dropped
        time.sleep(0.02)
    raise AssertionError("no notification event was enqueued in time")


def test_extract_scope_keeps_actor_id(api: SimpleNamespace) -> None:
    scope_for = api.worker.ApiTestingRuntime._scope_for

    def scope_of(payload: dict[str, Any]) -> Any:
        host = api.worker.HostContext.from_payload(payload, default_tenant="t-1")
        return scope_for(payload, host)

    scope = scope_of({"_host": _API_HOST})
    assert (scope.tenant, scope.project, scope.actor, scope.actor_id, scope.outbound_targets, scope.environment) == (
        "t-1", "p-1", "操作人", "u-9", (), None,
    )
    # 无 _host 的直连调用（aiTools / 单测）没有操作人 id，留空；显示名走 payload.actor。
    scope = scope_of({"projectId": "p-1", "actor": "agent"})
    assert (scope.tenant, scope.project, scope.actor, scope.actor_id, scope.outbound_targets, scope.environment) == (
        "t-1", "p-1", "agent", "", (), None,
    )


def test_run_finished_done_run_is_enqueued(api_rt: Any) -> None:
    store = api_rt.store
    run = store.create_run(
        "t-1", "p-1", "v1",
        name="回归冒烟", environment_id=None, item_ids=["c1"], scenario_ids=[], actor="张三",
    )
    store.mark_run_running("t-1", "p-1", run["id"])
    store.append_run_result("t-1", "p-1", run["id"], 1, {"status": "passed"})
    store.finish_run("t-1", "p-1", run["id"], status="done")
    api_rt._notify_run_finished("t-1", "p-1", run["id"], actor_id="u-9")
    events, dropped = api_rt._notifications.drain()
    assert dropped == 0
    assert events == [
        {
            "event": "run.finished",
            "instanceKey": f"run:{run['id']}",
            "projectId": "p-1",
            "actorId": "u-9",
            "targetId": run["id"],
            "targetName": "回归冒烟",
            # 深链参数是执行 id：页面据此直接打开这次执行（编号只用于展示）。
            "linkQuery": f"?runId={run['id']}",
            "facts": {"status": "done", "total": "1", "passed": "1", "failed": "0"},
        }
    ]
    PluginNotificationEvent.model_validate(events[0])


def test_run_finished_cancelled_run_is_not_enqueued(api_rt: Any) -> None:
    run = api_rt.store.create_run(
        "t-1", "p-1", "v1",
        name="被取消", environment_id=None, item_ids=["c1"], scenario_ids=[], actor="张三",
    )
    api_rt.store.finish_run("t-1", "p-1", run["id"], status="cancelled")
    api_rt._notify_run_finished("t-1", "p-1", run["id"], actor_id="u-9")
    assert api_rt._notifications.drain() == ([], 0)


def test_run_finished_missing_run_is_swallowed(api_rt: Any, capsys: pytest.CaptureFixture[str]) -> None:
    # 上报是旁路：run 已被删除等异常只写 stderr，绝不抛给执行线程。
    api_rt._notify_run_finished("t-1", "p-1", "run-gone", actor_id="u-9")
    assert api_rt._notifications.drain() == ([], 0)
    assert "run.finished" in capsys.readouterr().err


def test_run_thread_reports_with_host_actor_id(api_rt: Any) -> None:
    # 宿主未注入出网白名单时守卫按全部拒绝（fail-closed）：请求根本不发出，用例落 error 行，
    # 执行仍以 done 收尾 —— 正好用来确定性地走一遍真实线程上报路径。
    env = _api_ok(api_rt, "environments/create", {"name": "env", "baseUrl": "http://127.0.0.1:1/"})["item"]
    api = _api_ok(
        api_rt, "apis/create", {"projectVersionId": "v1", "name": "根路径", "method": "GET", "path": "/"}
    )["item"]
    case = _api_ok(
        api_rt,
        "tests/create",
        {"projectVersionId": "v1", "name": "冒烟用例", "apiId": api["id"], "request": {"method": "GET", "path": "/"}},
    )["item"]
    run = _api_ok(
        api_rt,
        "runs/start",
        {"projectVersionId": "v1", "itemIds": [case["id"]], "environmentId": env["id"]},
    )["item"]
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        state = _api_ok(api_rt, "runs/get", {"id": run["id"]})["item"]
        if state["status"] in _RUN_FINAL:
            break
        time.sleep(0.02)
    assert state["status"] == "done"
    events, dropped = _drain_until_event(api_rt)
    assert dropped == 0 and len(events) == 1
    event = events[0]
    assert event["event"] == "run.finished"
    assert event["actorId"] == "u-9"  # 发起人的 userId 经 _runs_start 的线程参数传进来
    assert event["instanceKey"] == f"run:{run['id']}" and event["targetId"] == run["id"]
    assert event["linkQuery"] == f"?runId={run['id']}"
    assert event["facts"]["status"] == "done" and event["facts"]["total"] == "1"


def test_reap_stale_run_reports_failed_event(api: SimpleNamespace, api_rt: Any) -> None:
    run = api_rt.store.create_run(
        "t-1", "p-1", "v1",
        name="死进程遗留", environment_id=None, item_ids=["c1"], scenario_ids=[], actor="张三",
    )
    scope = api.worker._Scope("t-1", "p-1", "张三", (), "u-9")
    api_rt._reap_stale_run(scope)
    events, dropped = api_rt._notifications.drain()
    assert dropped == 0 and len(events) == 1
    event = events[0]
    assert event["event"] == "run.finished" and event["targetId"] == run["id"]
    assert event["facts"]["status"] == "failed"
    assert event["actorId"] == ""  # 死进程留下的 run 没有发起人上下文


def test_reap_stale_run_without_active_run_is_a_noop(api: SimpleNamespace, api_rt: Any) -> None:
    scope = api.worker._Scope("t-1", "p-1", "张三", (), "u-9")
    api_rt._reap_stale_run(scope)
    assert api_rt._notifications.drain() == ([], 0)


# ---------- test-cases: cases.generated ----------


def test_extract_scope_keeps_actor_id_test_cases(tc: SimpleNamespace) -> None:
    extract = tc.worker.TestCasesRuntime._extract_scope
    assert extract({"_host": _TC_HOST}, "t-1") == ("t-1", "p-1", "Tester", "u-7")
    assert extract({"projectId": "p-1", "actor": "agent"}, "t-1") == ("t-1", "p-1", "agent", "")


def test_ai_job_settle_enqueues_cases_generated(tc: SimpleNamespace, tmp_path: Path) -> None:
    rt = tc.worker.TestCasesRuntime(tc.store.TestCasesStore(tmp_path / "data"))
    # 页面从需求管理插件选好的需求快照：worker 不再查任何需求表，直接吃这份清单。
    requirement = {"id": "req-mgmt-1", "code": "REQ-0001", "title": "手机号验证码登录"}
    job = rt.handle_invoke(
        "ai/job-create",
        {
            "projectVersionId": "ver-1",
            "requirements": [requirement],
            "driverId": "runner-1",
            "_host": _TC_HOST,
        },
    )["job"]
    tool_host = {
        **_TC_HOST,
        "aiJob": {"jobId": job["id"], "batchIndex": 0, "driverId": "runner-1"},
    }
    created = rt.handle_invoke(
        "cases/tool-create",
        {
            "projectVersionId": "ver-1",
            "title": "输入正确验证码登录成功",
            "requirementCode": requirement["code"],
            "steps": [{"action": "输入正确验证码", "expected": "进入首页"}],
            "_host": tool_host,
        },
    )
    assert created.get("ok") is True, created
    assert created["created"] is True and created["case"]["requirements"] == [requirement]
    # 同标题再建一次被写入工具去重，记在批次的 rejected 上，由批次收口汇总。
    duplicate = rt.handle_invoke(
        "cases/tool-create",
        {
            "projectVersionId": "ver-1",
            "title": "输入正确验证码登录成功",
            "requirementCode": requirement["code"],
            "steps": [{"action": "另一条路径", "expected": "另一结果"}],
            "_host": tool_host,
        },
    )
    assert duplicate.get("ok") is True and duplicate["duplicate"] is True

    closed = rt.handle_invoke(
        "ai/job-batch",
        {
            "projectVersionId": "ver-1",
            "jobId": job["id"],
            "batchIndex": 0,
            "status": "done",
            "driverId": "runner-1",
            "_host": _TC_HOST,
        },
    )
    assert closed.get("ok") is True, closed
    events, dropped = rt._notifications.drain()
    assert dropped == 0 and len(events) == 1
    event = events[0]
    assert event == {
        "event": "cases.generated",
        "instanceKey": event["instanceKey"],  # 每次生成一个新实例，随机键单独核对
        "projectId": "p-1",
        "actorId": "u-7",
        "targetId": "",
        "targetName": "1 条用例",
        "linkQuery": "",
        "facts": {"accepted": "1", "rejected": "1"},
    }
    assert event["instanceKey"].startswith("gen:") and len(event["instanceKey"]) == 16
    PluginNotificationEvent.model_validate(event)

    # 全部批次失败、一条都没写成的任务不发事件。
    failed_job = rt.handle_invoke(
        "ai/job-create",
        {
            "projectVersionId": "ver-1",
            "requirements": [requirement],
            "driverId": "runner-1",
            "_host": _TC_HOST,
        },
    )["job"]
    failed = rt.handle_invoke(
        "ai/job-batch",
        {
            "projectVersionId": "ver-1",
            "jobId": failed_job["id"],
            "batchIndex": 0,
            "status": "failed",
            "error": "模型错误",
            "driverId": "runner-1",
            "_host": _TC_HOST,
        },
    )
    assert failed.get("ok") is True, failed
    assert rt._notifications.drain() == ([], 0)


# ---------- subprocess smoke: the worker answers notifications/drain ----------


def _spawn_worker(
    plugin_dir: Path,
    tmp_path: Path,
    *,
    worker_script: str = "worker.py",
) -> tuple[subprocess.Popen[str], Any]:
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "TEMP", "TMP") if key in os.environ}
    env.update(
        {
            "WHARTTEST_PLUGIN_DATA_DIR": str(tmp_path / "data"),
            "PYTHONPATH": str(plugin_dir),
            "PYTHONDONTWRITEBYTECODE": "1",
            # The host injects the per-plugin seal key into every T1 worker; mirror that here.
            "WHARTTEST_PLUGIN_SEAL_KEY": base64.b64encode(os.urandom(32)).decode("ascii"),
        }
    )
    process = subprocess.Popen(
        [sys.executable, "-u", worker_script],
        cwd=str(plugin_dir),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    counter = iter(range(1, 100))

    def rpc(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        assert process.stdin is not None and process.stdout is not None
        line = json.dumps(
            {"jsonrpc": "2.0", "id": next(counter), "method": method, "params": params or {}},
            ensure_ascii=False,
        )
        process.stdin.write(line + "\n")
        process.stdin.flush()
        return json.loads(process.stdout.readline())

    return process, rpc


def _stop_worker(process: subprocess.Popen[str]) -> None:
    if process.poll() is None:
        assert process.stdin is not None
        process.stdin.close()
        process.wait(timeout=15)


@pytest.mark.parametrize(
    ("plugin_dir", "worker_script"),
    [(API_DIR, "backend/worker.py"), (TC_DIR, "backend/worker.py")],
    ids=["api-testing", "test-cases"],
)
def test_worker_declares_and_answers_drain(
    plugin_dir: Path, worker_script: str, tmp_path: Path
) -> None:
    process, rpc = _spawn_worker(plugin_dir, tmp_path, worker_script=worker_script)
    try:
        hello = rpc("hello", {"protocolVersion": "wharttest.rpc/1", "capabilityToken": "tok-1"})
        assert hello["result"]["status"] == "accept"
        assert "notifications/drain" in hello["result"]["methods"]
        # 宿主首次轮询：队列为空，应答正好是空事件与零丢弃。
        assert rpc("notifications/drain")["result"] == {"events": [], "dropped": 0}
        assert rpc("shutdown")["result"] == {"ok": True}
    finally:
        _stop_worker(process)
    assert process.wait(timeout=15) == 0


# ---------- WHTEST-930 / WHTEST-931: targetName 截断与 drain 字节预算 ----------


def _encoded(item: dict[str, Any]) -> int:
    """与 _NotificationQueue.drain / 应答帧同口径的单条序列化字节数。"""
    return len(json.dumps(item, ensure_ascii=False).encode("utf-8"))


def test_run_finished_target_name_truncated(api_rt: Any) -> None:
    # runs/start 对 name 没有长度上限；不截断时事件过不了契约模型（target_name > 500 硬拒），
    # 发起人会静默收不到通知（WHTEST-930）。worker 侧截到 120，与宿主接入闸的清洗对齐。
    run = api_rt.store.create_run(
        "t-1", "p-1", "v1",
        name="长" * 600, environment_id=None, item_ids=["c1"], scenario_ids=[], actor="张三",
    )
    api_rt.store.mark_run_running("t-1", "p-1", run["id"])
    api_rt.store.append_run_result("t-1", "p-1", run["id"], 1, {"status": "passed"})
    api_rt.store.finish_run("t-1", "p-1", run["id"], status="done")
    api_rt._notify_run_finished("t-1", "p-1", run["id"], actor_id="u-9")
    events, dropped = api_rt._notifications.drain()
    assert dropped == 0 and len(events) == 1
    event = events[0]
    assert event["targetName"] == "长" * 120
    # 未截断时这一步会因 target_name 超限抛错：截断后必须能通过契约校验。
    PluginNotificationEvent.model_validate(event)


@pytest.mark.parametrize("ns", ["api", "tc"])
def test_queue_drain_respects_byte_budget(ns: str, request: pytest.FixtureRequest) -> None:
    # drain 按序列化字节预算分批交出：超预算的留在队列里等下一次，一条也不丢（WHTEST-931）。
    queue = _queue_factory(request.getfixturevalue(ns).worker)()
    item = _queue_event(
        "run:r-1",
        targetName="名" * 120,
        facts={f"fact{n}": "v" * 120 for n in range(12)},
    )
    total = 12
    for _ in range(total):
        queue.put(dict(item))
    budget = 4096
    assert _encoded(item) > budget // 3  # 前提：单条体积不小，预算装不下全部
    batch, dropped = queue.drain(budget_bytes=budget)
    assert dropped == 0 and batch
    # 批内累计不超预算（首条单独超预算时才允许越线），且这次没有取完。
    assert sum(_encoded(entry) for entry in batch) <= budget + _encoded(item)
    assert len(batch) < total
    rest: list[dict[str, Any]] = []
    while True:
        more, _ = queue.drain(budget_bytes=budget)
        if not more:
            break
        rest.extend(more)
    assert len(batch) + len(rest) == total


@pytest.mark.parametrize("ns", ["api", "tc"])
def test_queue_drain_always_hands_out_one_oversized_item(
    ns: str, request: pytest.FixtureRequest
) -> None:
    # 预算小于单条体积时也要交出首条：否则一条超大事件会把队列永久卡死。
    queue = _queue_factory(request.getfixturevalue(ns).worker)()
    big = _queue_event(
        "run:big",
        targetName="名" * 120,
        facts={f"k{n}": "v" * 120 for n in range(12)},
    )
    small = _queue_event("run:small", targetName="小")
    queue.put(dict(big))
    queue.put(dict(small))
    batch, dropped = queue.drain(budget_bytes=64)
    assert dropped == 0 and len(batch) == 1 and batch[0] == big
    assert queue.drain() == ([small], 0)
