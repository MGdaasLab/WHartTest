"""Server-driven plugin AI jobs: worker state transitions + control-plane runner.

The page is no longer the executor; these tests pin the two halves of the contract:
- the worker persists `applied` / `appliedCount` / `applyError` / `language` and lists unfinished
  jobs for startup recovery;
- `PluginAiJobRunner` drives prepare → model → parse, retries transient failures, applies results,
  settles, cancels, and recovers jobs left by a previous process.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sqlite3
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from wharttest_contracts import PluginAiJobsSpec, ServiceError

PLUGIN_ID = "com.wharttest.test-cases"
REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "bundled-plugins" / "test-cases"
BACKEND_DIR = PLUGIN_DIR / "backend"
HOST = {"tenantId": "t-1", "projectId": "p-1", "userId": "u-1", "userDisplayName": "Tester"}
V1 = {"projectVersionId": "ver-1"}


# ---------- plugin module loading (same isolation as test_test_cases_bundled_plugin) ----------


def _exec_module(key: str, filename: str) -> Any:
    spec = importlib.util.spec_from_file_location(key, BACKEND_DIR / filename)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[key] = mod
    spec.loader.exec_module(mod)
    return mod


@contextmanager
def _aliased(names: tuple[str, ...]):
    saved = {name: sys.modules.get(name) for name in names}
    try:
        for name in names:
            sys.modules[name] = sys.modules[f"_tc_jobs_{name}"]
        yield
    finally:
        for name, mod in saved.items():
            if mod is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod


def _load_worker_module() -> Any:
    cached = sys.modules.get("_tc_jobs_worker")
    if cached is not None:
        return cached
    store = sys.modules.get("_tc_jobs_store") or _exec_module("_tc_jobs_store", "store.py")
    ai_prompts = sys.modules.get("_tc_jobs_ai_prompts") or _exec_module(
        "_tc_jobs_ai_prompts", "ai_prompts.py"
    )
    xlsx = sys.modules.get("_tc_jobs_xlsx") or _exec_module("_tc_jobs_xlsx", "xlsx.py")
    with _aliased(("xlsx",)):
        exports = sys.modules.get("_tc_jobs_exports") or _exec_module(
            "_tc_jobs_exports", "exports.py"
        )
    with _aliased(("store", "xlsx")):
        imports = sys.modules.get("_tc_jobs_imports") or _exec_module(
            "_tc_jobs_imports", "imports.py"
        )
    assert store and ai_prompts and exports and imports and xlsx
    with _aliased(("store", "ai_prompts", "exports", "imports", "xlsx")):
        return _exec_module("_tc_jobs_worker", "worker.py")


@pytest.fixture()
def worker_runtime(tmp_path: Path) -> Any:
    worker = _load_worker_module()
    store = worker.TestCasesStore(tmp_path / "data")
    return worker, worker.TestCasesRuntime(store)


# ---------- worker: schema / list / apply bookkeeping ----------


def test_job_columns_are_added_to_existing_database(tmp_path: Path) -> None:
    worker = _load_worker_module()
    data_dir = tmp_path / "legacy"
    data_dir.mkdir()
    conn = sqlite3.connect(data_dir / "test_cases.sqlite3")
    conn.execute(
        """
        CREATE TABLE ai_generation_jobs (
            id TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL,
            project_id TEXT NOT NULL,
            project_version_id TEXT NOT NULL,
            owner_id TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'running',
            driver_id TEXT NOT NULL DEFAULT '',
            requirements_json TEXT NOT NULL DEFAULT '[]',
            batches_json TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.commit()
    conn.close()

    worker.TestCasesStore(data_dir)

    conn = sqlite3.connect(data_dir / "test_cases.sqlite3")
    columns = {row[1] for row in conn.execute("PRAGMA table_info(ai_generation_jobs)")}
    conn.close()
    assert {"applied", "applied_count", "apply_error", "language"} <= columns


def test_job_lifecycle_persists_language_and_apply_state(worker_runtime: Any) -> None:
    worker, runtime = worker_runtime
    created = runtime.handle_invoke(
        "ai/job-create",
        {
            "_host": HOST,
            **V1,
            "language": "en",
            "driverId": "runner-1",
            "requirements": [{"id": "req-1", "code": "R-1", "title": "Login"}],
        },
    )
    job = created["job"]
    assert job["language"] == "en"
    assert job["applied"] is False and job["appliedCount"] == 0 and job["applyError"] == ""

    marked = runtime.handle_invoke(
        "ai/job-mark-applied",
        {
            "_host": HOST,
            **V1,
            "jobId": job["id"],
            "driverId": "runner-1",
            "applied": False,
            "count": 2,
            "error": "storage unavailable",
        },
    )
    assert marked["ok"] is True
    assert marked["job"]["applied"] is False
    assert marked["job"]["appliedCount"] == 2
    assert marked["job"]["applyError"] == "storage unavailable"

    marked_ok = runtime.handle_invoke(
        "ai/job-mark-applied",
        {
            "_host": HOST,
            **V1,
            "jobId": job["id"],
            "driverId": "runner-1",
            "applied": True,
            "count": 2,
        },
    )
    assert marked_ok["job"]["applied"] is True
    assert marked_ok["job"]["applyError"] == ""


def test_server_driven_page_actions_do_not_require_a_driver_id(worker_runtime: Any) -> None:
    worker, runtime = worker_runtime
    payload = {
        "_host": HOST,
        **V1,
        "requirements": [{"id": "req-1", "code": "R-1", "title": "Login"}],
    }
    created = runtime.handle_invoke("ai/job-create", payload)
    assert created["ok"] is True, created
    job_id = created["job"]["id"]
    resumed = runtime.handle_invoke("ai/job-resume", {"_host": HOST, **V1, "jobId": job_id})
    assert resumed["ok"] is True, resumed
    # A running job with an empty driver (created by the page, runner not claimed yet) must not be
    # deletable by another empty-driver call.
    blocked = runtime.handle_invoke("ai/job-discard", {"_host": HOST, **V1, "jobId": job_id})
    assert blocked["ok"] is False and blocked["code"] == "job_superseded", blocked
    # An explicit claim takes the lease; a different non-empty driver can no longer write.
    claimed = runtime.handle_invoke(
        "ai/job-resume", {"_host": HOST, **V1, "jobId": job_id, "driverId": "runner-1"}
    )
    assert claimed["ok"] is True, claimed
    stale = runtime.handle_invoke(
        "ai/job-batch",
        {
            "_host": HOST,
            **V1,
            "jobId": job_id,
            "batchIndex": 0,
            "status": "failed",
            "error": "x",
            "driverId": "page-1",
        },
    )
    assert stale["ok"] is False and stale["code"] == "job_superseded", stale
    # Batch writes are the runner's alone: a driver is mandatory, and the claimed one must match.
    missing = runtime.handle_invoke(
        "ai/job-batch",
        {"_host": HOST, **V1, "jobId": job_id, "batchIndex": 0, "status": "done"},
    )
    assert missing["ok"] is False and missing["code"] == "invalid_input", missing
    closed = runtime.handle_invoke(
        "ai/job-batch",
        {
            "_host": HOST,
            **V1,
            "jobId": job_id,
            "batchIndex": 0,
            "status": "done",
            "driverId": "runner-1",
        },
    )
    assert closed["ok"] is True, closed
    cancelled = runtime.handle_invoke("ai/job-cancel", {"_host": HOST, **V1, "jobId": job_id})
    assert cancelled["ok"] is True, cancelled
    discarded = runtime.handle_invoke("ai/job-discard", {"_host": HOST, **V1, "jobId": job_id})
    assert discarded["ok"] is True, discarded


def test_job_state_is_complete_and_compact(worker_runtime: Any) -> None:
    worker, runtime = worker_runtime
    requirements = [
        {"id": f"req-{index}", "code": f"R-{index}", "title": f"Req {index}"}
        for index in range(2)  # one requirement per batch, so this yields two batches
    ]
    created = runtime.handle_invoke(
        "ai/job-create",
        {"_host": HOST, **V1, "driverId": "runner-1", "requirements": requirements},
    )
    job_id = created["job"]["id"]
    state = runtime.handle_invoke("ai/job-state", {"_host": HOST, **V1, "jobId": job_id})
    assert state["ok"] is True
    job = state["job"]
    assert [batch["index"] for batch in job["batches"]] == [0, 1]
    assert {batch["status"] for batch in job["batches"]} == {"pending"}
    assert "items" not in job and "requirements" not in job
    assert "items" not in job


def test_mark_applied_on_a_settled_job_ignores_the_driver_lease(worker_runtime: Any) -> None:
    worker, runtime = worker_runtime
    created = runtime.handle_invoke(
        "ai/job-create",
        {
            "_host": HOST,
            **V1,
            "driverId": "page-1",
            "requirements": [{"id": "req-1", "code": "R-1", "title": "Login"}],
        },
    )
    job_id = created["job"]["id"]
    runtime.handle_invoke("ai/job-cancel", {"_host": HOST, **V1, "jobId": job_id})
    # A fresh runner that never claimed the cancelled job must still be able to record the apply.
    marked = runtime.handle_invoke(
        "ai/job-mark-applied",
        {
            "_host": HOST,
            **V1,
            "jobId": job_id,
            "driverId": "runner-new",
            "applied": True,
            "count": 0,
        },
    )
    assert marked["ok"] is True, marked
    assert marked["job"]["applied"] is True


def test_resume_clears_previous_apply_bookkeeping(worker_runtime: Any) -> None:
    worker, runtime = worker_runtime
    created = runtime.handle_invoke(
        "ai/job-create",
        {
            "_host": HOST,
            **V1,
            "driverId": "runner-1",
            "requirements": [{"id": "req-1", "code": "R-1", "title": "Login"}],
        },
    )
    job_id = created["job"]["id"]
    runtime.handle_invoke(
        "ai/job-mark-applied",
        {"_host": HOST, **V1, "jobId": job_id, "driverId": "runner-1", "applied": True, "count": 3},
    )
    resumed = runtime.handle_invoke(
        "ai/job-resume",
        {"_host": HOST, **V1, "jobId": job_id, "driverId": "runner-2", "retryFailed": True},
    )
    assert resumed["job"]["applied"] is False
    assert resumed["job"]["appliedCount"] == 0
    assert resumed["job"]["applyError"] == ""


def test_list_pending_covers_running_and_unapplied_settled_jobs(worker_runtime: Any) -> None:
    worker, runtime = worker_runtime
    store = runtime.store
    req = [{"id": "req-1", "code": "R-1", "title": "Login"}]
    running = store.create_generation_job(
        tenant_id="t-1",
        project_id="p-1",
        project_version_id="ver-1",
        owner_id="u-1",
        driver_id="",
        requirements=req,
        batch_size=5,
    )
    settled = store.create_generation_job(
        tenant_id="t-1",
        project_id="p-2",
        project_version_id="ver-2",
        owner_id="u-2",
        driver_id="",
        requirements=req,
        batch_size=5,
    )
    store.close_generation_batch(
        tenant_id="t-1",
        project_id="p-2",
        project_version_id="ver-2",
        owner_id="u-2",
        job_id=settled["id"],
        batch_index=0,
        driver_id="",
    )
    interrupted = store.create_generation_job(
        tenant_id="t-1",
        project_id="p-3",
        project_version_id="ver-3",
        owner_id="u-3",
        driver_id="",
        requirements=req,
        batch_size=5,
    )
    store.interrupt_generation_job(
        tenant_id="t-1",
        project_id="p-3",
        project_version_id="ver-3",
        owner_id="u-3",
        job_id=interrupted["id"],
        stale_seconds=0,
    )

    foreign = store.create_generation_job(
        tenant_id="t-2",
        project_id="p-4",
        project_version_id="ver-4",
        owner_id="u-4",
        driver_id="",
        requirements=req,
        batch_size=5,
    )

    result = runtime.handle_invoke(
        "ai/job-list-pending", {"_host": {"tenantId": "t-1", "projectId": ""}, "allTenants": True}
    )
    ids = {row["id"] for row in result["jobs"]}
    assert running["id"] in ids and settled["id"] in ids and foreign["id"] in ids
    assert interrupted["id"] not in ids

    tenant_scoped = runtime.handle_invoke(
        "ai/job-list-pending", {"_host": {"tenantId": "t-1", "projectId": ""}}
    )
    scoped_ids = {row["id"] for row in tenant_scoped["jobs"]}
    assert scoped_ids == ids - {foreign["id"]}

    # Applied jobs are done; they must not be re-driven on every restart.
    store.mark_generation_job_applied(
        tenant_id="t-1",
        project_id="p-2",
        project_version_id="ver-2",
        owner_id="u-2",
        job_id=settled["id"],
        driver_id="",
        applied=True,
    )
    again = runtime.handle_invoke(
        "ai/job-list-pending", {"_host": {"tenantId": "t-1", "projectId": ""}, "allTenants": True}
    )
    assert settled["id"] not in {row["id"] for row in again["jobs"]}
    assert running["id"] in {row["id"] for row in again["jobs"]}


def test_prepare_generate_returns_chat_metadata(worker_runtime: Any) -> None:
    worker, runtime = worker_runtime
    requirements = [{"id": "req-1", "code": "R-1", "title": "Login"}]
    for language, title_part, user_label in (
        ("zh", "用例生成", "【用户提示词】"),
        ("en", "Test case generation", "[User prompt]"),
    ):
        created = runtime.handle_invoke(
            "ai/job-create",
            {
                "_host": HOST,
                **V1,
                "language": language,
                "driverId": "runner-1",
                "requirements": requirements,
            },
        )
        prep = runtime.handle_invoke(
            "ai/prepare-generate",
            {
                "_host": HOST,
                **V1,
                "language": language,
                "jobId": created["job"]["id"],
                "batchIndex": 0,
            },
        )
        assert prep["ok"] is True
        assert title_part in prep["chatTitle"]
        assert user_label in prep["userMessage"]
        assert prep["prompt"] in prep["userMessage"]


# ---------- runner: fakes ----------


class _FakeWorker:
    """Minimal in-memory version of the test-cases worker's ai/job-* actions."""

    def __init__(self, batch_count: int = 1, concurrency: int = 2) -> None:
        self.job: dict[str, Any] = {
            "id": "job-1",
            "status": "running",
            "driverId": "",
            "language": "zh",
            "applied": False,
            "appliedCount": 0,
            "applyError": "",
            "concurrency": concurrency,
            "truncated": False,
            "requirements": [],
            "rejected": [],
            "warnings": [],
            "batches": [
                {"index": index, "status": "pending", "error": "", "itemCount": 0, "codes": []}
                for index in range(batch_count)
            ],
        }
        self.items: list[dict[str, Any]] = []
        self.calls: list[str] = []
        # 每个 invoke 的 (action, _host)：钉「注入只发生在拼提示词那一步」。
        self.hosts: list[tuple[str, Any]] = []
        self.prepared: list[int] = []
        self.parsed: list[int] = []
        self.failed: list[int] = []
        self.interrupt_reasons: list[str] = []
        self.applied_batches: list[list[dict[str, Any]]] = []
        self.discarded = False

    def _status(self) -> str:
        statuses = [str(b.get("status") or "pending") for b in self.job["batches"]]
        if any(status not in ("done", "failed", "interrupted", "cancelled") for status in statuses):
            return "running"
        if "cancelled" in statuses:
            return "cancelled"
        if "interrupted" in statuses:
            return "interrupted"
        return "partial" if "failed" in statuses else "done"

    def view(self) -> dict[str, Any]:
        batches = self.job["batches"]
        done = sum(1 for b in batches if b["status"] == "done")
        failed = sum(1 for b in batches if b["status"] == "failed")
        cancelled = sum(1 for b in batches if b["status"] == "cancelled")
        return {
            **self.job,
            "status": self._status(),
            "progress": {
                "batchCount": len(batches),
                "doneBatches": done,
                "failedBatches": failed,
                "cancelledBatches": cancelled,
                "pendingBatches": len(batches) - done - failed - cancelled,
                "itemCount": len(self.items),
            },
            "batches": [dict(b) for b in batches],
            "items": list(self.items),
        }

    def cancel_job(self) -> None:
        for batch in self.job["batches"]:
            if batch["status"] in ("pending", "running"):
                batch["status"] = "cancelled"

    async def invoke(
        self, action: str, payload: dict[str, Any], tenant: str = "t-1", timeout: float = 5.0
    ) -> dict[str, Any]:
        self.calls.append(action)
        self.hosts.append((action, payload.get("_host")))
        if action == "ai/job-resume":
            status = self._status()
            if status == "cancelled":
                return {"ok": False, "code": "job_cancelled", "message": "cancelled"}
            self.job["driverId"] = str(payload.get("driverId") or "")
            self.job["applied"] = False
            self.job["appliedCount"] = 0
            self.job["applyError"] = ""
            reset = {"running", "interrupted"}
            if payload.get("retryFailed"):
                reset.add("failed")
            for batch in self.job["batches"]:
                if batch["status"] in reset:
                    batch["status"] = "pending"
                    batch["error"] = ""
            return {"ok": True, "job": self.view()}
        if action == "ai/job-get":
            return {"ok": True, "job": self.view()}
        if action == "ai/job-state":
            view = self.view()
            for key in ("items", "requirements", "rejected", "warnings"):
                view.pop(key, None)
            view["batches"] = [
                {"index": batch["index"], "status": batch["status"]} for batch in view["batches"]
            ]
            view["savedCount"] = sum(
                1
                for item in self.items
                if isinstance(item, dict) and item.get("saved") is True
            )
            return {"ok": True, "job": view}
        if action == "ai/prepare-generate":
            index = int(payload["batchIndex"])
            self.prepared.append(index)
            return {
                "ok": True,
                "prompt": f"prompt-{index}",
                "systemPrompt": "system",
                "chatTitle": "用例生成 · R-1",
                "userMessage": "【用户提示词】",
            }
        if action == "ai/parse-generate":
            index = int(payload["batchIndex"])
            self.parsed.append(index)
            self.job["batches"][index]["status"] = "done"
            self.job["batches"][index]["itemCount"] = 1
            self.items.append(
                {
                    "title": f"case-{index}",
                    "requirement": {"id": "req-1", "code": "R-1", "title": "Login"},
                }
            )
            return {"ok": True, "items": self.items[-1:], "job": self.view()}
        if action == "ai/job-batch":
            index = int(payload["batchIndex"])
            self.failed.append(index)
            self.job["batches"][index]["status"] = "failed"
            self.job["batches"][index]["error"] = str(payload.get("error") or "")
            return {"ok": True, "job": self.view()}
        if action == "cases/apply-ai":
            self.applied_batches.append(list(payload.get("items") or []))
            return {"ok": True, "created": payload.get("items") or [], "skipped": []}
        if action == "ai/job-mark-applied":
            self.job["applied"] = bool(payload.get("applied"))
            self.job["appliedCount"] = int(payload.get("count") or 0)
            self.job["applyError"] = str(payload.get("error") or "")
            return {"ok": True, "job": self.view()}
        if action == "ai/job-discard":
            self.discarded = True
            return {"ok": True}
        if action == "ai/job-heartbeat":
            return {"ok": True}
        if action == "ai/job-interrupt":
            reason = str(payload.get("reason") or "")
            self.interrupt_reasons.append(reason)
            for batch in self.job["batches"]:
                if batch["status"] in ("pending", "running"):
                    batch["status"] = "interrupted"
                    batch["error"] = reason
            return {"ok": True, "job": self.view()}
        if action == "ai/job-list-pending":
            return {"ok": True, "jobs": [self.recovery_row()]}
        if action == "ai/job-cancel":
            self.cancel_job()
            return {"ok": True, "job": self.view()}
        raise AssertionError(f"unexpected action {action}")

    def recovery_row(self) -> dict[str, Any]:
        return {
            "id": self.job["id"],
            "tenantId": "t-1",
            "projectId": "p-1",
            "projectVersionId": "ver-1",
            "ownerId": "u-1",
            "driverId": "",
            "status": self._status(),
            "language": "zh",
            "applied": bool(self.job["applied"]),
        }


class _FakeRuntime:
    def __init__(self, worker: _FakeWorker, spec: Any | None = None) -> None:
        manifest = SimpleNamespace(
            name="Test Cases",
            ai_jobs=spec or PluginAiJobsSpec(driver="server"),
            entry=SimpleNamespace(
                action_permissions={
                    "ai/job-create": "project.view",
                    "ai/job-resume": "project.view",
                    "ai/job-cancel": "project.view",
                    "ai/job-get": "project.view",
                    "ai/job-heartbeat": "project.view",
                    "ai/job-interrupt": "project.view",
                    "ai/prepare-generate": "project.view",
                    "ai/parse-generate": "project.view",
                    "ai/job-batch": "project.view",
                    "ai/job-discard": "project.view",
                    "cases/apply-ai": "project.write",
                }
            ),
        )
        self.host = SimpleNamespace(
            entries=[SimpleNamespace(id=PLUGIN_ID, state="active", manifest=manifest)],
            contributions=[SimpleNamespace(plugin_id=PLUGIN_ID, point="t1.client", value=worker)],
        )
        self.core = SimpleNamespace(
            identity=SimpleNamespace(
                _users={"u-1": {"displayName": "Tester", "role": "admin", "email": "", "orgId": ""}}
            )
        )
        self.access_checks = 0
        self.access_error: ServiceError | None = None
        self.denied_permissions: set[str] = set()

    def allowed(self, permission: str | None) -> bool:
        return bool(permission) and permission not in self.denied_permissions

    async def check_project_plugin_access_async(self, plugin_id: str, *, method: str, project_id: str):
        self.access_checks += 1
        if self.access_error is not None:
            raise self.access_error

    async def _resolve_t1_ai_limits(self, tenant_id: str, project_id: str) -> Any:
        return SimpleNamespace(
            context_window_tokens=128_000,
            max_prompt_chars=30_000,
            max_system_chars=4_000,
            max_output_tokens=8_192,
            default_output_tokens=8_192,
            concurrency=2,
        )


@pytest.fixture()
def runner_env(monkeypatch: pytest.MonkeyPatch):
    from wharttest_server import plugin_ai_jobs

    worker = _FakeWorker()
    rt = _FakeRuntime(worker)
    monkeypatch.setattr(plugin_ai_jobs, "_RETRY_DELAYS", (0.0, 0.0, 0.0))

    async def prepare(_rt: Any, **kwargs: Any) -> Any:
        body = kwargs.get("body") if isinstance(kwargs.get("body"), dict) else {}
        return SimpleNamespace(prompt=str(body.get("prompt") or "p"))

    async def run(_rt: Any, _setup: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"text": "answer", "chatSessionId": None}

    monkeypatch.setattr(plugin_ai_jobs, "prepare_plugin_ai_turn", prepare)
    monkeypatch.setattr(plugin_ai_jobs, "run_plugin_ai_turn", run)
    runner = plugin_ai_jobs.PluginAiJobRunner(rt)
    return plugin_ai_jobs, runner, worker, rt


def _scope() -> dict[str, Any]:
    return {
        "plugin_id": PLUGIN_ID,
        "job_id": "job-1",
        "tenant_id": "t-1",
        "project_id": "p-1",
        "project_version_id": "ver-1",
        "owner_id": "u-1",
        "owner_display_name": "Tester",
        "language": "zh",
    }


async def _wait_until(predicate: Any, timeout: float = 3.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


# ---------- runner behaviour ----------


async def test_runner_drives_batches_and_applies(runner_env: Any) -> None:
    _module, runner, worker, _rt = runner_env
    worker.job["batches"] = [
        {"index": 0, "status": "pending", "error": "", "itemCount": 0, "codes": []},
        {"index": 1, "status": "pending", "error": "", "itemCount": 0, "codes": []},
    ]
    runner.ensure(**_scope())
    await _wait_until(lambda: worker.job["applied"] is True)

    assert worker.prepared == [0, 1]
    assert worker.parsed == [0, 1]
    assert sum(len(chunk) for chunk in worker.applied_batches) == 2
    assert {item["title"] for chunk in worker.applied_batches for item in chunk} == {"case-0", "case-1"}
    assert worker.job["applied"] is True
    assert worker.job["appliedCount"] == 2
    assert worker.discarded is False
    assert "ai/job-heartbeat" not in worker.calls  # the turn finished before the first 15s beat


async def test_runner_passes_the_job_environment_into_the_turn_body(
    runner_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """插件 prepare 响应带回的任务环境 id 进回合 body：宿主据此解析 `_host.environment`。"""
    _module, runner, worker, _rt = runner_env
    original = worker.invoke

    async def invoke(action: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        result = await original(action, payload, **kwargs)
        if action == "ai/prepare-generate":
            result = {**result, "environmentId": "env-job"}
        return result

    worker.invoke = invoke  # type: ignore[method-assign]
    bodies: list[dict[str, Any]] = []

    async def prepare(_rt: Any, **kwargs: Any) -> Any:
        body = kwargs.get("body") if isinstance(kwargs.get("body"), dict) else {}
        bodies.append(dict(body))
        return SimpleNamespace(prompt=str(body.get("prompt") or "p"))

    monkeypatch.setattr(_module, "prepare_plugin_ai_turn", prepare)
    worker.job["batches"] = [{"index": 0, "status": "pending", "error": "", "itemCount": 0, "codes": []}]
    runner.ensure(**_scope())
    await _wait_until(lambda: worker.job["applied"] is True)

    assert len(bodies) == 1
    assert bodies[0]["environmentId"] == "env-job"


async def test_runner_retries_transient_model_failure(
    runner_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _module, runner, worker, _rt = runner_env
    attempts = {"n": 0}

    async def flaky(_rt: Any, _setup: Any, **_kwargs: Any) -> dict[str, Any]:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise ServiceError("plugin_ai_failed", "upstream exploded", http_status=502)
        return {"text": "answer"}

    monkeypatch.setattr(_module, "run_plugin_ai_turn", flaky)
    runner.ensure(**_scope())
    await _wait_until(lambda: worker.job["applied"] is True)
    assert attempts["n"] == 2
    assert worker.parsed == [0]
    assert worker.failed == []


async def test_runner_deletes_failed_attempt_chat_session_before_retry(
    runner_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """每次自动重试只保留最终一次对话会话：失败尝试写下的半截/错误会话先清掉。"""
    _module, runner, worker, rt = runner_env
    deleted: list[tuple[str, str, str]] = []

    class _Chat:
        async def delete_session_async(
            self, session_id: str, *, owner_user_id: str | None = None, tenant_id: str | None = None
        ) -> dict[str, Any]:
            deleted.append((session_id, str(owner_user_id), str(tenant_id)))
            return {"deleted": session_id}

    rt.core.chat = _Chat()  # type: ignore[attr-defined]
    attempts = {"n": 0}

    async def flaky(_rt: Any, _setup: Any, **_kwargs: Any) -> dict[str, Any]:
        attempts["n"] += 1
        if attempts["n"] < 3:
            exc = ServiceError("plugin_ai_failed", "upstream exploded", http_status=502)
            exc.chat_session_id = f"cs-failed-{attempts['n']}"
            raise exc
        return {"text": "answer"}

    monkeypatch.setattr(_module, "run_plugin_ai_turn", flaky)
    runner.ensure(**_scope())
    await _wait_until(lambda: worker.job["applied"] is True)
    assert attempts["n"] == 3
    assert deleted == [
        ("cs-failed-1", "u-1", "t-1"),
        ("cs-failed-2", "u-1", "t-1"),
    ]


async def test_runner_keeps_final_failed_attempt_chat_session(
    runner_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """永久失败的最终记录保留（用户能看到失败原因），不误删成一条记录都没有。"""
    _module, runner, worker, rt = runner_env
    deleted: list[str] = []

    class _Chat:
        async def delete_session_async(self, session_id: str, **_kwargs: Any) -> dict[str, Any]:
            deleted.append(session_id)
            return {"deleted": session_id}

    rt.core.chat = _Chat()  # type: ignore[attr-defined]

    async def permanent(_rt: Any, _setup: Any, **_kwargs: Any) -> dict[str, Any]:
        exc = ServiceError("plugin_ai_max_iters", "步数到顶", http_status=502)
        exc.chat_session_id = "cs-final"
        raise exc

    monkeypatch.setattr(_module, "run_plugin_ai_turn", permanent)
    runner.ensure(**_scope())
    await _wait_until(lambda: worker.failed == [0])
    assert deleted == []


async def test_runner_exposes_live_chat_sessions_and_forgets_a_retried_one(
    runner_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """任务视图带得出各批次的系统会话：回合一登记就入册，重试换新会话，旧会话先出册再删。

    页面据此在「开始生成」后打开 AI 对话并聚焦到正在跑的那条系统会话；任务落定、runner
    退出后不再带（那时页面早已打开）。
    """
    _module, runner, worker, rt = runner_env
    registered_at_delete: list[list[dict[str, Any]]] = []

    class _Chat:
        async def delete_session_async(self, _session_id: str, **_kwargs: Any) -> dict[str, Any]:
            registered_at_delete.append(runner.chat_sessions(PLUGIN_ID, "job-1"))
            return {"deleted": True}

    rt.core.chat = _Chat()  # type: ignore[attr-defined]
    first_attempt = asyncio.Event()
    second_attempt = asyncio.Event()
    release_first = asyncio.Event()
    release_second = asyncio.Event()
    attempts = {"n": 0}

    async def flaky(
        _rt: Any, _setup: Any, on_turn_started: Any = None, **_kwargs: Any
    ) -> dict[str, Any]:
        attempts["n"] += 1
        on_turn_started(f"cs-{attempts['n']}")
        if attempts["n"] == 1:
            first_attempt.set()
            await release_first.wait()
            exc = ServiceError("plugin_ai_failed", "upstream exploded", http_status=502)
            exc.chat_session_id = "cs-1"
            raise exc
        second_attempt.set()
        await release_second.wait()
        return {"text": "answer"}

    monkeypatch.setattr(_module, "run_plugin_ai_turn", flaky)
    worker.job["batches"] = [
        {"index": 0, "status": "pending", "error": "", "itemCount": 0, "codes": []}
    ]
    try:
        runner.ensure(**_scope())
        # 第一次尝试在跑：任务视图里是它的会话，按批次序。
        await asyncio.wait_for(first_attempt.wait(), 3)
        assert runner.chat_sessions(PLUGIN_ID, "job-1") == [
            {"batchIndex": 0, "sessionId": "cs-1"}
        ]

        # 失败重试：旧会话删除的那一刻已经不在册（任务视图不会把页面带到一条正在删除的会话上）。
        release_first.set()
        await asyncio.wait_for(second_attempt.wait(), 3)
        assert attempts["n"] == 2
        assert registered_at_delete == [[]]
        assert runner.chat_sessions(PLUGIN_ID, "job-1") == [
            {"batchIndex": 0, "sessionId": "cs-2"}
        ]

        release_second.set()
        await _wait_until(lambda: worker.job["applied"] is True)
        await _wait_until(lambda: not runner._runs)
        assert runner.chat_sessions(PLUGIN_ID, "job-1") == []
    finally:
        release_first.set()
        release_second.set()


def test_decorate_plugin_ai_job_attaches_live_sessions_to_the_job_view(
    runner_env: Any,
) -> None:
    """页面拿到的任务视图带 job.chatSessions（批次序）；别的任务 / 没有会话 / 不是任务视图原样不动。"""
    _module, runner, _worker, rt = runner_env
    run = _module._JobRun()
    run.chat_sessions = {1: "cs-b", 0: "cs-a"}
    runner._runs[(PLUGIN_ID, "job-1")] = run
    _module._RUNNERS[rt] = runner
    try:
        view = {"ok": True, "job": {"id": "job-1", "status": "running"}}
        _module.decorate_plugin_ai_job(rt, plugin_id=PLUGIN_ID, result=view)
        assert view["job"]["chatSessions"] == [
            {"batchIndex": 0, "sessionId": "cs-a"},
            {"batchIndex": 1, "sessionId": "cs-b"},
        ]

        other = {"ok": True, "job": {"id": "job-2", "status": "running"}}
        _module.decorate_plugin_ai_job(rt, plugin_id=PLUGIN_ID, result=other)
        assert other == {"ok": True, "job": {"id": "job-2", "status": "running"}}
        untouched = {"ok": True, "items": []}
        _module.decorate_plugin_ai_job(rt, plugin_id=PLUGIN_ID, result=untouched)
        assert untouched == {"ok": True, "items": []}
        _module.decorate_plugin_ai_job(rt, plugin_id=PLUGIN_ID, result=[1, 2])

        # 装饰只是锦上添花：登记表出任何错都不能把任务视图弄丢。
        class _Broken:
            def chat_sessions(self, *_args: Any) -> list[dict[str, Any]]:
                raise RuntimeError("boom")

        _module._RUNNERS[rt] = _Broken()
        _module.decorate_plugin_ai_job(rt, plugin_id=PLUGIN_ID, result=view)
        assert view["job"]["chatSessions"] == [
            {"batchIndex": 0, "sessionId": "cs-a"},
            {"batchIndex": 1, "sessionId": "cs-b"},
        ]
    finally:
        _module._RUNNERS.pop(rt, None)
        runner._runs.clear()


async def test_runner_reports_permanent_parse_failure_without_retry(runner_env: Any) -> None:
    _module, runner, worker, _rt = runner_env
    original = worker.invoke

    async def invoke(action: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        if action == "ai/parse-generate":
            worker.calls.append(action)
            return {"ok": False, "code": "ai_output_invalid", "message": "无法解析"}
        return await original(action, payload, **kwargs)

    worker.invoke = invoke  # type: ignore[method-assign]
    runner.ensure(**_scope())
    await _wait_until(lambda: worker.failed == [0])
    assert worker.parsed == []
    assert worker.discarded is False


async def test_runner_applies_again_after_retry_failed(runner_env: Any) -> None:
    _module, runner, worker, _rt = runner_env
    worker.job["batches"] = [
        {"index": 0, "status": "pending", "error": "", "itemCount": 0, "codes": []},
        {"index": 1, "status": "pending", "error": "", "itemCount": 0, "codes": []},
    ]
    original = worker.invoke
    fail_once = {"batch1": True}

    async def invoke(action: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        if action == "ai/parse-generate" and int(payload["batchIndex"]) == 1 and fail_once["batch1"]:
            return {"ok": False, "code": "ai_output_invalid", "message": "bad output"}
        return await original(action, payload, **kwargs)

    worker.invoke = invoke  # type: ignore[method-assign]
    runner.ensure(**_scope())
    await _wait_until(
        lambda: worker.job["applied"] is True and worker.job["batches"][1]["status"] == "failed"
    )
    assert worker.discarded is False  # partial keeps the failed batch for retry
    first_items = sum(len(chunk) for chunk in worker.applied_batches)
    assert first_items == 1

    # The page's retryFailed resume resets the failed batch and the apply bookkeeping, then a new
    # runner claims the job. Model output now parses, so the second pass must apply both items.
    fail_once["batch1"] = False
    await _wait_until(lambda: not runner._runs)
    result = await worker.invoke(
        "ai/job-resume",
        {
            "jobId": "job-1",
            "driverId": "runner-next",
            "retryFailed": True,
            "projectVersionId": "ver-1",
        },
    )
    assert result["job"]["applied"] is False
    runner.ensure(**_scope())
    await _wait_until(lambda: worker.job["applied"] is True)
    assert sum(len(chunk) for chunk in worker.applied_batches) == 2 + first_items
    assert worker.job["appliedCount"] == 2


async def test_runner_cancel_stops_inflight_call_and_applies_done_batches(
    runner_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _module, runner, worker, _rt = runner_env
    worker.job["batches"] = [
        {"index": 0, "status": "pending", "error": "", "itemCount": 0, "codes": []},
        {"index": 1, "status": "pending", "error": "", "itemCount": 0, "codes": []},
    ]
    started = asyncio.Event()
    blocker = asyncio.Event()
    done_batches: set[int] = set()

    async def selective(_rt: Any, setup: Any, **_kwargs: Any) -> dict[str, Any]:
        index = int(str(setup.prompt).rsplit("-", 1)[-1])
        if index == 0:
            return {"text": "answer"}
        started.set()
        try:
            await blocker.wait()
        finally:
            done_batches.add(index)
        return {"text": "answer"}

    monkeypatch.setattr(_module, "run_plugin_ai_turn", selective)
    runner.ensure(**_scope())
    await _wait_until(lambda: started.is_set())
    await _wait_until(lambda: worker.parsed == [0])
    # The page's ai/job-cancel marks the worker job cancelled just before signalling the runner.
    worker.cancel_job()
    runner.cancel(PLUGIN_ID, "job-1")
    await _wait_until(lambda: worker.job["applied"] is True)
    await _wait_until(lambda: done_batches == {1})

    assert worker.parsed == [0]  # the completed batch was persisted and applied
    assert sum(len(chunk) for chunk in worker.applied_batches) == 1
    assert worker.discarded is False  # cancelled rows stay for the page's "saved N" note


async def test_cancelled_job_with_done_items_applies_once(runner_env: Any) -> None:
    _module, runner, worker, _rt = runner_env
    worker.job["batches"][0]["status"] = "done"
    worker.items.append(
        {"title": "case-0", "requirement": {"id": "req-1", "code": "R-1", "title": "Login"}}
    )
    worker.cancel_job()
    runner.ensure(**_scope())
    await _wait_until(lambda: worker.job["applied"] is True)
    assert worker.job["appliedCount"] == 1
    assert sum(len(chunk) for chunk in worker.applied_batches) == 1


async def test_zero_item_settled_job_is_marked_applied(runner_env: Any) -> None:
    _module, runner, worker, _rt = runner_env
    # All batches failed / the model returned no usable case: the job settles with zero items.
    worker.job["batches"][0]["status"] = "failed"
    runner.ensure(**_scope())
    await _wait_until(lambda: worker.job["applied"] is True)
    assert worker.job["appliedCount"] == 0
    assert sum(len(chunk) for chunk in worker.applied_batches) == 0
    assert worker.discarded is False


async def test_runner_recovers_unfinished_jobs(runner_env: Any) -> None:
    _module, runner, worker, _rt = runner_env
    await runner.recover()
    await _wait_until(lambda: worker.job["applied"] is True)
    assert "ai/job-resume" in worker.calls


async def test_hook_only_starts_when_page_opted_into_server_driver(runner_env: Any) -> None:
    module, _runner, worker, rt = runner_env
    module.on_plugin_action(
        rt,
        plugin_id=PLUGIN_ID,
        action="ai/job-create",
        payload={"driver": "page", **V1},
        result={"ok": True, "job": worker.view()},
        tenant_id="t-1",
        user_id="u-1",
        project_id="p-1",
    )
    await asyncio.sleep(0.05)
    assert "ai/job-resume" not in worker.calls

    module.on_plugin_action(
        rt,
        plugin_id=PLUGIN_ID,
        action="ai/job-create",
        payload={"driver": "server", **V1},
        result={"ok": True, "job": worker.view()},
        tenant_id="t-1",
        user_id="u-1",
        project_id="p-1",
    )
    await _wait_until(lambda: "ai/job-resume" in worker.calls)
    await _wait_until(lambda: worker.job["applied"] is True)


async def test_runner_interrupts_job_when_apply_permission_is_missing(runner_env: Any) -> None:
    _module, runner, worker, rt = runner_env
    rt.denied_permissions = {"project.write"}
    runner.ensure(**_scope())
    await _wait_until(lambda: worker.job["batches"][0]["status"] == "interrupted")
    assert "ai/job-resume" not in worker.calls
    assert worker.discarded is False


async def test_hook_redrives_a_settled_but_unapplied_job(runner_env: Any) -> None:
    module, _runner, worker, rt = runner_env
    worker.job["batches"][0]["status"] = "done"
    worker.items.append(
        {"title": "case-0", "requirement": {"id": "req-1", "code": "R-1", "title": "Login"}}
    )
    module.on_plugin_action(
        rt,
        plugin_id=PLUGIN_ID,
        action="ai/job-get",
        payload={"driver": "server", **V1},
        result={"ok": True, "job": worker.view()},
        tenant_id="t-1",
        user_id="u-1",
        project_id="p-1",
    )
    await _wait_until(lambda: worker.job["applied"] is True)


async def test_runner_stops_when_project_access_is_revoked(runner_env: Any) -> None:
    _module, runner, worker, rt = runner_env
    rt.access_error = ServiceError("plugin_readonly_in_project", "read only", http_status=403)
    runner.ensure(**_scope())
    await _wait_until(lambda: worker.job["batches"][0]["status"] == "interrupted")
    assert "ai/job-resume" not in worker.calls
    assert "ai/job-interrupt" in worker.calls


async def test_runner_injects_test_accounts_only_into_prepare(runner_env: Any) -> None:
    """environment:read 的项目级插件在拼提示词那一步拿到 _host.environmentTestAccounts。

    环境摘要取不到（ServiceError）或插件没声明能力位时跳过注入，不阻塞生成；
    簿记 / 解析调用永远不带这个键。
    """
    from wharttest_server.runtime.install_dispatch import _plugin_wants_environment

    _module, runner, worker, rt = runner_env
    manifest = rt.host.entries[0].manifest
    manifest.capabilities = ["environment:read"]
    manifest.client = SimpleNamespace(scope="project")
    assert _plugin_wants_environment(manifest) is True

    async def describe_environments_for_ai(_tenant: str, _project: str) -> dict[str, Any]:
        return {
            "items": [
                {
                    "id": "env-1",
                    "name": "测试环境",
                    "isDefault": True,
                    "testAccounts": [
                        {"account": "admin", "password": "admin123", "role": "管理员"},
                    ],
                },
                {"id": "env-2", "name": "空账号环境", "isDefault": False, "testAccounts": []},
            ],
            "total": 2,
        }

    rt.core.project_config = SimpleNamespace(
        describe_environments_for_ai=describe_environments_for_ai
    )
    runner.ensure(**_scope())
    await _wait_until(lambda: worker.job["applied"] is True)

    prepared_hosts = [host for action, host in worker.hosts if action == "ai/prepare-generate"]
    assert prepared_hosts and all(isinstance(host, dict) for host in prepared_hosts)
    for host in prepared_hosts:
        assert host["environmentTestAccounts"] == [
            {
                "environmentId": "env-1",
                "environmentName": "测试环境",
                "isDefault": True,
                "accounts": [{"account": "admin", "password": "admin123", "role": "管理员"}],
            }
        ]
    other_hosts = [host for action, host in worker.hosts if action != "ai/prepare-generate"]
    assert other_hosts
    assert all("environmentTestAccounts" not in (host or {}) for host in other_hosts)


async def test_runner_skips_test_accounts_without_capability_or_when_unavailable(runner_env: Any) -> None:
    _module, runner, worker, rt = runner_env
    # 没声明 environment:read（_FakeRuntime 的清单默认没有 capabilities / client）：不取数、不注入。
    calls: list[tuple[str, str]] = []

    async def describe_environments_for_ai(_tenant: str, _project: str) -> dict[str, Any]:
        calls.append((_tenant, _project))
        return {"items": [], "total": 0}

    rt.core.project_config = SimpleNamespace(
        describe_environments_for_ai=describe_environments_for_ai
    )
    runner.ensure(**_scope())
    await _wait_until(lambda: worker.job["applied"] is True)
    assert calls == []
    assert worker.prepared, "无能力位时任务照常推进"
    assert all("environmentTestAccounts" not in (host or {}) for _, host in worker.hosts)

    # 声明了能力位但环境数据当前不可用：跳过注入，生成照常推进（新批次驱动，避免空转）。
    manifest = rt.host.entries[0].manifest
    manifest.capabilities = ["environment:read"]
    manifest.client = SimpleNamespace(scope="project")

    async def broken(_tenant: str, _project: str) -> dict[str, Any]:
        raise ServiceError("project_config_unavailable", "unavailable", http_status=503)

    rt.core.project_config = SimpleNamespace(describe_environments_for_ai=broken)
    # 第一轮驱动的任务还要走 finally（取消心跳 / 弹出登记）：ensure 是幂等的，任务没收尾就不会再起。
    await _wait_until(lambda: (PLUGIN_ID, "job-1") not in runner._runs)
    worker.job["batches"] = [
        {"index": 0, "status": "pending", "error": "", "itemCount": 0, "codes": []}
    ]
    worker.job["applied"] = False
    worker.job["appliedCount"] = 0
    worker.job["applyError"] = ""
    worker.items.clear()
    worker.calls.clear()
    worker.hosts.clear()
    worker.prepared.clear()
    worker.parsed.clear()
    runner.ensure(**_scope())
    await _wait_until(lambda: worker.job["applied"] is True)
    assert worker.prepared, "环境数据不可用时任务照常推进"
    assert all("environmentTestAccounts" not in (host or {}) for _, host in worker.hosts)


async def test_runner_interrupt_writes_reason_to_batches(runner_env: Any) -> None:
    """WHTEST-2348：权限校验不通过的中断任务，被中断批次带可读原因，页面不再是裸「已中断」。"""
    _module, runner, worker, rt = runner_env
    rt.access_error = ServiceError("plugin_readonly_in_project", "read only", http_status=403)
    runner.ensure(**_scope())
    await _wait_until(lambda: worker.job["batches"][0]["status"] == "interrupted")
    assert worker.interrupt_reasons and "项目访问" in worker.interrupt_reasons[-1]
    for batch in worker.job["batches"]:
        if batch["status"] == "interrupted":
            assert "项目访问" in str(batch.get("error") or "")


async def test_runner_fails_batch_on_max_iters_without_retry(
    runner_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """步数上限是永久错误：批次按原因上报失败，不重试三次白烧整轮工具预算（WHTEST-2348）。"""
    _module, runner, worker, _rt = runner_env
    attempts = {"n": 0}

    async def exceed(_rt: Any, _setup: Any, **_kwargs: Any) -> dict[str, Any]:
        attempts["n"] += 1
        raise ServiceError(
            "plugin_ai_max_iters",
            "本轮已达到最大工具调用步数上限（48 步），回复被提前终止。",
            http_status=502,
        )

    monkeypatch.setattr(_module, "run_plugin_ai_turn", exceed)
    runner.ensure(**_scope())
    await _wait_until(lambda: worker.failed == [0])
    assert attempts["n"] == 1
    assert worker.parsed == []


async def test_runner_rate_limit_cooldown_defers_sibling_batches(
    runner_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """一个批次撞上游限流后，整池冷却：排队的批次推迟发起（不再叠罗汉打爆速率限制）。"""
    _module, runner, worker, _rt = runner_env
    monkeypatch.setattr(_module, "_RATE_LIMIT_COOLDOWN_SECONDS", 0.6)
    monkeypatch.setattr(_module, "_COOLDOWN_POLL_SECONDS", 0.05)
    worker.job["batches"] = [
        {"index": index, "status": "pending", "error": "", "itemCount": 0, "codes": []}
        for index in range(3)
    ]
    loop = asyncio.get_running_loop()
    fail_at = {"t": 0.0}
    first_prepare_after_cooldown = {"t": 0.0}
    attempts = {"n": 0}

    async def rate_limited_once(_rt: Any, _setup: Any, **_kwargs: Any) -> dict[str, Any]:
        attempts["n"] += 1
        if attempts["n"] == 1:
            fail_at["t"] = loop.time()
            raise ServiceError("plugin_ai_failed", "Error code: 429 - too many requests", http_status=502)
        return {"text": "answer"}

    monkeypatch.setattr(_module, "run_plugin_ai_turn", rate_limited_once)
    original = worker.invoke

    async def invoke(action: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        if action == "ai/prepare-generate":
            index = int(payload.get("batchIndex"))
            if index == 2 and not first_prepare_after_cooldown["t"]:
                first_prepare_after_cooldown["t"] = loop.time()
        return await original(action, payload, **kwargs)

    worker.invoke = invoke  # type: ignore[method-assign]
    runner.ensure(**_scope())
    await _wait_until(lambda: worker.job["applied"] is True, timeout=8.0)

    assert fail_at["t"] > 0 and first_prepare_after_cooldown["t"] > 0
    # 并发 2：批次 0/1 先跑，批次 2 排队。批次 0 撞限流后冷却 0.6s，批次 2 的首次
    # 尝试必须晚于冷却窗口（放宽到 0.4s 防计时抖动）。
    assert first_prepare_after_cooldown["t"] - fail_at["t"] >= 0.4
    # 批次 0 一次失败 + 一次成功重试，批次 1/2 各一次成功；并发下完成顺序不固定。
    assert attempts["n"] == 4
    assert sorted(worker.parsed) == [0, 1, 2]
    assert worker.failed == []


# ---------- 回合被停止 / 执行器失联：任务状态必达收口 ----------


async def test_runner_reports_a_batch_whose_turn_ended_by_cancellation(
    runner_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """回合层漏出的 CancelledError 不是「批次无声退出」：批次按「已停止」上报失败，任务收敛。

    对话面板停止后台回合后，回合任务若以「被取消」收场，CancelledError 会穿到这里。此前它被
    原样 re-raise：批次任务退出而任务行还是 pending，驱动循环随即把同一批次重新拉起（新会话、
    再生成一遍）——用户停掉的那条需求被悄悄重跑，循环永不收敛。
    """
    _module, runner, worker, _rt = runner_env
    attempts = {"n": 0}

    async def leaked_cancel(_rt: Any, _setup: Any, **_kwargs: Any) -> dict[str, Any]:
        attempts["n"] += 1
        raise asyncio.CancelledError()

    monkeypatch.setattr(_module, "run_plugin_ai_turn", leaked_cancel)
    runner.ensure(**_scope())
    try:
        await _wait_until(lambda: worker.job["applied"] is True)
    finally:
        await runner.shutdown()
    assert attempts["n"] == 1
    assert worker.failed == [0]
    assert worker.job["batches"][0]["error"] == _module._TURN_STOPPED_MESSAGE
    assert worker.view()["status"] == "partial"


async def test_runner_survives_a_transient_worker_outage_in_the_drive_loop(
    runner_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """驱动循环里读任务状态遇到 worker 短暂不可用：退避重试，任务照常收敛。"""
    _module, runner, worker, _rt = runner_env
    monkeypatch.setattr(_module, "_STATE_RETRY_DELAYS", (0.0, 0.0, 0.0, 0.0))
    original = worker.invoke
    outage = {"left": 1}

    async def invoke(action: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        if action == "ai/job-state" and outage["left"] > 0:
            outage["left"] -= 1
            raise ServiceError("plugin_worker_unavailable", "worker restarting", http_status=503)
        return await original(action, payload, **kwargs)

    worker.invoke = invoke  # type: ignore[method-assign]
    runner.ensure(**_scope())
    await _wait_until(lambda: worker.job["applied"] is True)
    assert outage["left"] == 0
    assert worker.prepared == [0]
    assert worker.failed == []


async def test_runner_interrupts_the_job_when_the_worker_stays_unreachable(
    runner_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """任务状态一直读不到（worker 持续不可用）：执行器退出前把任务标成「已中断」并写明原因。

    此前执行器记一条日志就退出：任务行停在 running，没有任何东西再驱动它，页面永远显示
    「生成中」。标成已中断后页面给出原因与「继续生成」。
    """
    _module, runner, worker, _rt = runner_env
    monkeypatch.setattr(_module, "_STATE_RETRY_DELAYS", (0.0, 0.0))
    original = worker.invoke

    async def invoke(action: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        if action == "ai/job-state":
            raise ServiceError("plugin_worker_unavailable", "down", http_status=503)
        return await original(action, payload, **kwargs)

    worker.invoke = invoke  # type: ignore[method-assign]
    runner.ensure(**_scope())
    await _wait_until(lambda: worker.job["batches"][0]["status"] == "interrupted")
    await _wait_until(lambda: not runner._runs)
    assert worker.interrupt_reasons and "已暂停" in worker.interrupt_reasons[-1]
    assert worker.prepared == []
    assert worker.job["batches"][0]["error"] == worker.interrupt_reasons[-1]


async def test_runner_retries_a_lost_failure_report_without_killing_sibling_batches(
    runner_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """失败上报的应答丢了（worker 不可用）：重试这一条上报，不连带取消同任务的其它批次。

    此前上报失败直接 `_stop_run`：同任务在途的其它批次被取消且不上报，任务行停在 running，
    页面永远显示「生成中」；被用户停止的那一批还会在之后被重新拉起时再生成一遍。
    """
    _module, runner, worker, _rt = runner_env
    monkeypatch.setattr(_module, "_REPORT_RETRY_DELAYS", (0.0, 0.0))
    worker.job["batches"] = [
        {"index": 0, "status": "pending", "error": "", "itemCount": 0, "codes": []},
        {"index": 1, "status": "pending", "error": "", "itemCount": 0, "codes": []},
    ]
    original = worker.invoke
    lost = {"left": 2}
    sibling_release = asyncio.Event()
    sibling_started = asyncio.Event()

    async def invoke(action: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        if action == "ai/job-batch" and payload.get("status") == "failed" and lost["left"] > 0:
            lost["left"] -= 1
            raise ServiceError("plugin_worker_unavailable", "down", http_status=503)
        return await original(action, payload, **kwargs)

    async def turn(_rt: Any, setup: Any, **_kwargs: Any) -> dict[str, Any]:
        index = int(str(setup.prompt).rsplit("-", 1)[-1])
        if index == 0:
            raise ServiceError("plugin_ai_turn_stopped", _module._TURN_STOPPED_MESSAGE, 409)
        sibling_started.set()
        await sibling_release.wait()
        return {"text": "answer"}

    worker.invoke = invoke  # type: ignore[method-assign]
    monkeypatch.setattr(_module, "run_plugin_ai_turn", turn)
    runner.ensure(**_scope())
    await asyncio.wait_for(sibling_started.wait(), 3)
    try:
        await _wait_until(lambda: lost["left"] == 0)
        await asyncio.sleep(0.05)
        # 上报重试期间：兄弟批次没有被连带取消，任务也没有被判「已中断」。
        assert worker.interrupt_reasons == []
        assert worker.parsed == []  # 兄弟批次仍在跑（还没放行）
    finally:
        sibling_release.set()
    await _wait_until(lambda: worker.job["applied"] is True)
    assert worker.failed == [0]
    assert worker.parsed == [1]
    assert [batch["status"] for batch in worker.job["batches"]] == ["failed", "done"]


async def test_page_poll_redrives_a_running_job_without_a_live_runner(runner_env: Any) -> None:
    """页面轮询（带 driver:"server"）发现 running 任务却没有执行器：重新拉起执行器跑完剩余批次。

    执行器异常退出、进程重启前遗留的任务都靠这条安全网收敛，「生成中」不会因为执行器没了
    而永远挂着。
    """
    module, runner, worker, rt = runner_env
    assert (PLUGIN_ID, "job-1") not in runner._runs
    module.on_plugin_action(
        rt,
        plugin_id=PLUGIN_ID,
        action="ai/job-get",
        payload={"driver": "server", **V1},
        result={"ok": True, "job": worker.view()},
        tenant_id="t-1",
        user_id="u-1",
        project_id="p-1",
    )
    await _wait_until(lambda: worker.job["applied"] is True)
