"""Tool-driven test-case generation (`aiJobs.tools`) and the case tools behind it.

The test-cases plugin's generation batches no longer parse a JSON answer: the job attaches the
plugin's own `aiTools`, the model writes every case with `create_test_case`, and the batch is
closed with `ai/job-batch {status: "done"}`. These tests pin the contract, the fail-closed job
scope of every tool, the dedupe rule (same title OR the very same steps under the same
requirement) and the job view's bookkeeping of what the tools saved, whatever became of a batch.

Isolated to tmp_path; never touches data/ or the local development database.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = pytest.mark.heavy

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "bundled-plugins" / "test-cases"
BACKEND_DIR = PLUGIN_DIR / "backend"
PLUGIN_ID = "com.wharttest.test-cases"

HOST = {"tenantId": "t-1", "projectId": "p-1", "userId": "u-1", "userDisplayName": "Tester"}
V1 = {"projectVersionId": "ver-1"}
V2 = {"projectVersionId": "ver-2"}


# ---------- module loading ----------


def _exec_module(key: str, filename: str) -> Any:
    cached = sys.modules.get(key)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(key, BACKEND_DIR / filename)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[key] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_store() -> Any:
    return _exec_module("_tc_tool_store", "store.py")


def _load_worker() -> Any:
    _exec_module("_tc_tool_ai_prompts", "ai_prompts.py")
    _exec_module("_tc_tool_xlsx", "xlsx.py")
    # worker.py imports its siblings by their bare names; alias them for the module body.
    saved = {name: sys.modules.get(name) for name in ("store", "ai_prompts", "exports", "imports", "xlsx")}
    for name in ("store", "ai_prompts", "xlsx", "exports", "imports"):
        module = sys.modules.get("_tc_tool_" + name) or _exec_module("_tc_tool_" + name, f"{name}.py")
        sys.modules[name] = module
    try:
        return _exec_module("_tc_tool_worker", "worker.py")
    finally:
        for name, mod in saved.items():
            if mod is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod


# ---------- fixtures ----------


def _job_requirements(count: int) -> list[dict[str, Any]]:
    return [
        {
            "id": f"req-{index}",
            "code": f"REQ-{index:04d}",
            "title": f"需求 {index}",
            "description": f"描述 {index}",
            "moduleName": "登录",
        }
        for index in range(count)
    ]


class _Runtime:
    def __init__(self, tmp_path: Path) -> None:
        store_mod = _load_store()
        worker = _load_worker()
        self.store_mod = store_mod
        self.store = store_mod.TestCasesStore(tmp_path / "data")
        self.rt = worker.TestCasesRuntime(self.store)

    def call(
        self,
        action: str,
        payload: dict[str, Any] | None = None,
        *,
        host: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        res = self.rt.handle_invoke(action, {**(payload or {}), "_host": host or HOST})
        assert res.get("ok") is True, f"{action} -> {res}"
        return res

    def error(
        self,
        action: str,
        code: str,
        payload: dict[str, Any] | None = None,
        *,
        host: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        res = self.rt.handle_invoke(action, {**(payload or {}), "_host": host or HOST})
        assert res.get("ok") is False and res.get("code") == code, f"{action} -> {res}"
        return res

    def create_job(self, *, version: dict[str, Any] | None = None, count: int = 1) -> dict[str, Any]:
        return self.call(
            "ai/job-create",
            {**(version or V1), "requirements": _job_requirements(count), "driverId": "runner-1"},
        )["job"]

    def create_wide_job(
        self, requirements: list[dict[str, Any]] | None = None, *, count: int = 2
    ) -> dict[str, Any]:
        """Legacy / hand-built multi-requirement batch (new jobs batch one requirement each)."""
        reqs = requirements if requirements is not None else _job_requirements(count)
        return self.store.create_generation_job(
            tenant_id="t-1",
            project_id="p-1",
            project_version_id="ver-1",
            owner_id="u-1",
            driver_id="runner-1",
            requirements=reqs,
            batch_size=max(len(reqs), 1),
            language="zh",
        )

    @staticmethod
    def tool_host(job_id: str, batch_index: int, driver: str = "runner-1") -> dict[str, Any]:
        return {**HOST, "aiJob": {"jobId": job_id, "batchIndex": batch_index, "driverId": driver}}

    def tool(
        self,
        action: str,
        job: dict[str, Any] | None,
        payload: dict[str, Any],
        *,
        batch_index: int = 0,
        driver: str = "runner-1",
        host: dict[str, Any] | None = None,
        version: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        host = host if host is not None else self.tool_host(job["id"], batch_index, driver)
        base = V1 if version is None else version
        return self.rt.handle_invoke(action, {**base, **payload, "_host": host})


def _create_case(rt: _Runtime, job: dict[str, Any], **payload: Any) -> dict[str, Any]:
    body = {
        "title": "登录成功",
        "requirementCode": "REQ-0000",
        "caseType": "异常",
        "priority": "P1",
        "preconditions": "已注册",
        "steps": [{"action": "输入验证码", "expected": "登录成功"}],
    }
    body.update(payload)
    return rt.tool("cases/tool-create", job, body)


# ---------- manifest contract ----------


def test_manifest_declares_tool_mode_and_case_tools() -> None:
    from wharttest_contracts.manifest import PluginManifest

    manifest = PluginManifest.model_validate(
        yaml.safe_load((PLUGIN_DIR / "wharttest.plugin.yaml").read_text(encoding="utf-8"))
    )
    assert manifest.ai_jobs is not None
    assert manifest.ai_jobs.driver == "server"
    assert manifest.ai_jobs.tools == [
        "list_test_cases",
        "get_test_case",
        "create_test_case",
        "update_test_case",
        "delete_test_case",
    ]
    assert manifest.ai_jobs.max_tool_iters == 48
    tools = {tool.name: tool for tool in manifest.ai_tools}
    # AI 优化's suggestion tool is read-tier page state, and create_module is for direct/MCP calls,
    # so neither is mounted inside generation jobs.
    assert set(tools) == set(manifest.ai_jobs.tools) | {"suggest_case_improvement", "create_module"}
    assert tools["create_module"].mode == "write"
    assert tools["list_test_cases"].mode == "read"
    assert tools["get_test_case"].mode == "read"
    assert tools["create_test_case"].mode == "write"
    assert tools["update_test_case"].mode == "write"
    assert tools["delete_test_case"].mode == "write"
    assert tools["suggest_case_improvement"].mode == "read"
    perms = manifest.entry.action_permissions  # type: ignore[union-attr]
    assert perms["cases/tool-create"] == "plugin.data.write"
    assert perms["cases/tool-update"] == "plugin.data.write"
    assert perms["cases/tool-delete"] == "plugin.data.write"
    assert perms["cases/tool-list"] == "project.view"
    assert perms["cases/tool-get"] == "project.view"
    assert perms["ai/improve-suggest"] == "project.view"
    assert "ai/improve-begin" in perms and "ai/improve-finish" in perms
    # The JSON-mode actions are gone; the prepare step still builds the batch prompt.
    assert "ai/parse-generate" not in perms and "cases/apply-ai" not in perms
    assert "ai/parse-improve" not in perms
    assert perms["ai/prepare-generate"] == "project.view"


# ---------- tool-create: records, module, tags, dedupe ----------


def test_tool_create_records_the_case_on_its_batch_and_dedupes(tmp_path: Path) -> None:
    rt = _Runtime(tmp_path)
    job = rt.create_job(count=1)

    created = _create_case(rt, job, title="输入错误验证码提示错误")
    assert created["ok"] is True
    assert created["created"] is True and created["duplicate"] is False
    case = created["case"]
    assert case["origin"] == "ai" and case["status"] == "pending"
    assert case["module"] == "登录"  # the requirement snapshot's module
    assert case["tags"] == ["异常"]
    assert case["requirements"][0]["id"] == "req-0"

    # Same title under the same requirement: reported, not created twice.
    duplicate = _create_case(
        rt,
        job,
        title="输入错误验证码提示错误",
        steps=[{"action": "别的路径", "expected": "别的结果"}],
    )
    assert duplicate["created"] is False and duplicate["duplicate"] is True
    assert duplicate["case"]["code"] == case["code"]
    # A rewritten title with the very same steps is still the same scenario.
    same_steps = _create_case(rt, job, title="换个标题重写")
    assert same_steps["duplicate"] is True and same_steps["case"]["id"] == case["id"]

    view = rt.call("ai/job-get", V1)["job"]
    assert view["applied"] is False
    # Pending batches carry their duplicates but the counters only follow done batches.
    assert view["progress"]["itemCount"] == 1 and view["progress"]["rejectedCount"] == 0
    assert view["batches"][0]["itemCount"] == 1 and view["batches"][0]["status"] == "pending"
    assert view["items"][0]["code"] == case["code"] and view["items"][0]["saved"] is True

    closed = rt.call(
        "ai/job-batch",
        {**V1, "jobId": job["id"], "batchIndex": 0, "status": "done", "driverId": "runner-1"},
    )["job"]
    assert closed["status"] == "done" and closed["warnings"] == ["duplicates:2"]
    assert closed["batches"][0]["status"] == "done"
    closed_view = rt.call("ai/job-get", V1)["job"]
    assert closed_view["progress"]["rejectedCount"] == 2


def test_tool_created_cases_carry_the_source_document_in_their_link_snapshot(tmp_path: Path) -> None:
    """The AI picker's documentName rides with the job's requirement snapshot and lands in the
    linked-requirement snapshot of every case written from the batch (the tree groups by it)."""
    rt = _Runtime(tmp_path)
    job = rt.create_wide_job(
        [
            {
                "id": "req-doc",
                "code": "REQ-7000",
                "title": "带文档的需求",
                "moduleName": "登录",
                "documentId": "doc-7",
                "documentName": "《登录模块需求说明书》",
            },
            {"id": "req-nodoc", "code": "REQ-7001", "title": "没带文档的需求", "moduleName": "登录"},
        ]
    )
    created = rt.tool(
        "cases/tool-create",
        job,
        {"title": "登录成功", "requirementCode": "REQ-7000", "steps": [{"action": "a", "expected": "b"}]},
    )
    assert created["created"] is True
    case = rt.call("cases/get", {**V1, "id": created["case"]["id"]})["item"]
    assert case["requirements"] == [
        {
            "id": "req-doc",
            "code": "REQ-7000",
            "title": "带文档的需求",
            "moduleName": "登录",
            "documentId": "doc-7",
            "documentName": "《登录模块需求说明书》",
        }
    ]
    # A batch requirement without documentName writes the legacy shape: no document members.
    created = rt.tool(
        "cases/tool-create",
        job,
        {"title": "登录失败", "requirementCode": "REQ-7001", "steps": [{"action": "a", "expected": "b"}]},
    )
    case = rt.call("cases/get", {**V1, "id": created["case"]["id"]})["item"]
    assert case["requirements"] == [
        {"id": "req-nodoc", "code": "REQ-7001", "title": "没带文档的需求", "moduleName": "登录"}
    ]
    # Oversized document names are clipped to the snapshot limit, not rejected.
    long_name = "名" * 300
    job = rt.call(
        "ai/job-create",
        {
            **V1,
            "requirements": [
                {"id": "req-long", "code": "REQ-7002", "title": "长名需求", "documentName": long_name}
            ],
            "driverId": "runner-1",
        },
    )["job"]
    created = rt.tool(
        "cases/tool-create",
        job,
        {"title": "长名用例", "requirementCode": "REQ-7002", "steps": [{"action": "a", "expected": "b"}]},
    )
    case = rt.call("cases/get", {**V1, "id": created["case"]["id"]})["item"]
    assert case["requirements"][0]["documentName"] == "名" * _load_store().MAX_REF_DOC_NAME


# ---------- tool-create: requirement resolution is fail-closed ----------


def test_tool_requirement_resolution_is_fail_closed(tmp_path: Path) -> None:
    rt = _Runtime(tmp_path)

    # New jobs batch one requirement per turn; a legacy / hand-built multi-requirement batch
    # still needs the model to say which requirement the case belongs to.
    multi = rt.store.create_generation_job(
        tenant_id="t-1",
        project_id="p-1",
        project_version_id="ver-1",
        owner_id="u-1",
        driver_id="runner-1",
        requirements=_job_requirements(2),
        batch_size=2,
        language="zh",
    )
    missing = _create_case(rt, multi, requirementCode=None)
    assert missing["ok"] is False and missing["code"] == "requirement_required"
    unknown_code = _create_case(rt, multi, requirementCode="REQ-9999")
    assert unknown_code["ok"] is False and unknown_code["code"] == "unknown_requirement"
    unknown_id = _create_case(rt, multi, requirementCode=None, requirementId="req-nope")
    assert unknown_id["ok"] is False and unknown_id["code"] == "unknown_requirement"

    # A single-requirement batch is unambiguous.
    single = rt.create_job(count=1)
    auto = _create_case(rt, single, requirementCode=None, title="自动归属")
    assert auto["created"] is True and auto["case"]["requirements"][0]["id"] == "req-0"

    # Outside a job there is no batch snapshot to resolve a code against; only ids are accepted.
    code_only = rt.tool(
        "cases/tool-create",
        None,
        {"title": "无任务", "requirementCode": "REQ-0000", "steps": [{"action": "a"}]},
        host=HOST,
    )
    assert code_only["ok"] is False and code_only["code"] == "invalid_input"
    no_version = rt.tool(
        "cases/tool-create",
        None,
        {"title": "无版本", "steps": [{"action": "a"}]},
        host=HOST,
        version={},
    )
    assert no_version["ok"] is False and no_version["code"] == "version_required"
    unlinked = rt.tool(
        "cases/tool-create",
        None,
        {"title": "无关联需求的用例", "steps": [{"action": "a", "expected": "b"}]},
        host=HOST,
    )
    assert unlinked["created"] is True and unlinked["case"]["requirements"] == []


# ---------- tool-create: closed / cancelled / unknown jobs ----------


def test_tool_writes_refuse_cancelled_and_closed_batches(tmp_path: Path) -> None:
    rt = _Runtime(tmp_path)

    job = rt.create_job(count=1)
    rt.call(
        "ai/job-batch",
        {**V1, "jobId": job["id"], "batchIndex": 0, "status": "done", "driverId": "runner-1"},
    )
    before = rt.call("cases/list", V1)["total"]
    closed = _create_case(rt, job, title="批次已结束")
    assert closed["ok"] is False and closed["code"] == "job_batch_closed"
    # The case and its batch record stand or fall together: nothing was written.
    assert rt.call("cases/list", V1)["total"] == before

    cancelled_job = rt.create_job(count=1)
    rt.call(
        "ai/job-cancel",
        {**V1, "jobId": cancelled_job["id"], "driverId": "runner-1"},
    )
    stopped = _create_case(rt, cancelled_job, title="取消后写入")
    assert stopped["ok"] is False and stopped["code"] == "job_cancelled"
    assert rt.call("cases/list", V1)["total"] == before

    unknown = _create_case(rt, {"id": "j-nope"}, title="找不到任务")
    assert unknown["ok"] is False and unknown["code"] == "job_not_found"
    fresh = rt.create_job(count=1)
    bad_batch = rt.tool(
        "cases/tool-create",
        fresh,
        {"title": "坏批次", "steps": [{"action": "a"}]},
        batch_index=9,
    )
    assert bad_batch["ok"] is False and bad_batch["code"] == "invalid_input"
    malformed = rt.tool(
        "cases/tool-create",
        job,
        {"title": "坏上下文", "steps": [{"action": "a"}]},
        host={**HOST, "aiJob": {"jobId": job["id"]}},
    )
    assert malformed["ok"] is False and malformed["code"] == "invalid_input"


# ---------- read tools: job-version scope ----------


def test_read_tools_are_scoped_to_the_job_version(tmp_path: Path) -> None:
    rt = _Runtime(tmp_path)
    other = rt.call(
        "cases/create",
        {**V2, "title": "另一个版本的用例", "requirements": [{"id": "req-v2", "code": "REQ-V2"}]},
    )["item"]
    job = rt.create_job(count=1)  # ver-1
    created = _create_case(rt, job, title="本版本的用例")
    assert created["created"] is True

    inside = rt.tool("cases/tool-list", job, {"keyword": ""})
    assert [item["code"] for item in inside["items"]] == [created["case"]["code"]]
    # An explicit projectVersionId cannot widen a generation turn's view beyond its own version.
    smuggled = rt.tool("cases/tool-list", job, {"projectVersionId": "ver-2"})
    assert [item["code"] for item in smuggled["items"]] == [created["case"]["code"]]
    outside_v2 = rt.tool("cases/tool-list", None, {}, host=HOST, version=V2)
    assert [item["code"] for item in outside_v2["items"]] == [other["code"]]
    all_versions = rt.tool("cases/tool-list", None, {}, host=HOST, version={})
    assert {item["code"] for item in all_versions["items"]} == {
        created["case"]["code"],
        other["code"],
    }

    # Newly created empty module directories are included in cases/tool-list for dedup checks.
    rt.call("modules/create", {**V2, "name": "空目录 / 子目录"})
    outside_v2_with_mod = rt.tool("cases/tool-list", None, {}, host=HOST, version=V2)
    assert "空目录 / 子目录" in outside_v2_with_mod["modules"]

    # get_test_case: by id or code, but inside a job only the job's version is reachable.
    by_code = rt.tool("cases/tool-get", job, {"caseCode": created["case"]["code"]})
    assert by_code["case"]["id"] == created["case"]["id"]
    foreign = rt.tool("cases/tool-get", job, {"caseId": other["id"]})
    assert foreign["ok"] is False and foreign["code"] == "not_found"
    foreign_outside = rt.tool("cases/tool-get", None, {"caseId": other["id"]}, host=HOST)
    assert foreign_outside["case"]["id"] == other["id"]
    missing_ref = rt.tool("cases/tool-get", job, {}, host=rt.tool_host(job["id"], 0))
    assert missing_ref["ok"] is False and missing_ref["code"] == "invalid_input"


# ---------- update tool ----------


def test_tool_update_edits_the_case_and_keeps_its_requirement(tmp_path: Path) -> None:
    rt = _Runtime(tmp_path)
    job = rt.create_wide_job(count=2)
    case = _create_case(rt, job, title="初始标题")["case"]

    updated = rt.tool(
        "cases/tool-update",
        job,
        {
            "caseCode": case["code"],
            "title": "改好的标题",
            "priority": "P0",
            "steps": [{"action": "新步骤", "expected": "新结果"}],
        },
    )["item"]
    assert updated["title"] == "改好的标题" and updated["priority"] == "P0"
    assert [step["action"] for step in updated["steps"]] == ["新步骤"]
    # The linked-requirement snapshot survives an edit that does not mention it.
    assert updated["requirements"][0] == {
        "id": "req-0",
        "code": "REQ-0000",
        "title": "需求 0",
        "moduleName": "登录",
    }

    # Re-linking resolves through the batch snapshot and merges: the first link stays.
    relinked = rt.tool(
        "cases/tool-update",
        job,
        {"caseId": case["id"], "requirementCode": "REQ-0001"},
    )["item"]
    assert [ref["id"] for ref in relinked["requirements"]] == ["req-0", "req-1"]
    assert relinked["requirements"][1]["code"] == "REQ-0001"
    # Re-linking the same requirement refreshes its snapshot without duplicating the link.
    again = rt.tool(
        "cases/tool-update",
        job,
        {"caseId": case["id"], "requirementCode": "REQ-0001"},
    )["item"]
    assert [ref["id"] for ref in again["requirements"]] == ["req-0", "req-1"]

    no_fields = rt.tool("cases/tool-update", job, {"caseId": case["id"]})
    assert no_fields["ok"] is False and no_fields["code"] == "invalid_input"
    unknown_case = rt.tool("cases/tool-update", job, {"caseId": "tc-nope", "title": "x"})
    assert unknown_case["ok"] is False and unknown_case["code"] == "not_found"


def test_tool_update_outside_job_never_wipes_the_stored_requirement_snapshot(tmp_path: Path) -> None:
    """WHTEST-1768：任务外重挂已关联的需求只补缺失字段，不得用空快照整条替换已存引用。"""
    rt = _Runtime(tmp_path)
    created = rt.call(
        "cases/create",
        {
            **V1,
            "title": "带完整快照的用例",
            "steps": [{"action": "a", "expected": "e"}],
            "requirements": [
                {
                    "id": "req-rich",
                    "code": "REQ-2026-0001",
                    "title": "富快照需求",
                    "moduleId": "mod-1",
                    "moduleName": "登录",
                    "documentId": "doc-1",
                }
            ],
        },
    )["item"]
    rich = {
        "id": "req-rich",
        "code": "REQ-2026-0001",
        "title": "富快照需求",
        "moduleId": "mod-1",
        "moduleName": "登录",
        "documentId": "doc-1",
    }

    # 任务外只传 requirementId（解析快照缺席，工具侧只有空占位）：已存引用原样保留。
    relinked = rt.tool(
        "cases/tool-update",
        None,
        {"caseId": created["id"], "requirementId": "req-rich"},
        host=HOST,
    )["item"]
    assert relinked["requirements"] == [rich]

    # 新关联带 requirementRef：存解析出的快照，不带空字符串占位。
    added = rt.tool(
        "cases/tool-update",
        None,
        {
            "caseId": created["id"],
            "requirementId": "req-new",
            "requirementRef": {"id": "req-new", "code": "REQ-2026-0042", "title": "新需求"},
        },
        host=HOST,
    )["item"]
    assert [ref["id"] for ref in added["requirements"]] == ["req-rich", "req-new"]
    assert added["requirements"][1] == {"id": "req-new", "code": "REQ-2026-0042", "title": "新需求"}

    # 任务外仅传编号仍然拒绝（没有批次可解析编号）。
    code_only = rt.tool(
        "cases/tool-update",
        None,
        {"caseId": created["id"], "requirementCode": "REQ-2026-0042"},
        host=HOST,
    )
    assert code_only["ok"] is False and code_only["code"] == "invalid_input"


def test_tool_routes_enforce_the_case_step_limit_instead_of_the_prompt_budget(tmp_path: Path) -> None:
    """WHTEST-1771：工具路由按用例上限（50 步）严格校验，不再按提示词预算静默截到 15 步。"""
    rt = _Runtime(tmp_path)
    job = rt.create_job(count=1)
    steps = [{"action": f"步骤 {index}", "expected": f"结果 {index}"} for index in range(1, 21)]
    created = rt.tool(
        "cases/tool-create",
        job,
        {"title": "二十步用例", "steps": steps, "requirementCode": "REQ-0000"},
    )["case"]
    stored = rt.call("cases/get", {"id": created["id"]})["item"]
    assert [step["action"] for step in stored["steps"]] == [f"步骤 {index}" for index in range(1, 21)]

    # 16–50 步整体替换如实落库，不再静默截到 15 步。
    replacement = [{"action": f"改 {index}", "expected": ""} for index in range(1, 26)]
    updated = rt.tool(
        "cases/tool-update",
        job,
        {"caseCode": created["code"], "steps": replacement},
    )["item"]
    assert [step["action"] for step in updated["steps"]] == [f"改 {index}" for index in range(1, 26)]

    # 超过用例上限（50 步）明确报错，而不是截断后报成功。
    too_many = [{"action": f"超 {index}"} for index in range(1, 52)]
    rejected = rt.tool("cases/tool-update", job, {"caseId": created["id"], "steps": too_many})
    assert rejected["ok"] is False and rejected["code"] == "invalid_input"


def test_tool_update_never_clears_steps_or_creates_duplicates(tmp_path: Path) -> None:
    rt = _Runtime(tmp_path)
    job = rt.create_job(count=1)
    first = _create_case(
        rt, job, title="用例一", steps=[{"action": "a", "expected": "e"}]
    )["case"]
    second = _create_case(
        rt, job, title="用例二", steps=[{"action": "b", "expected": "f"}]
    )["case"]

    # Steps cannot be cleared (the create tool has the same guard).
    cleared = rt.tool("cases/tool-update", job, {"caseId": second["id"], "steps": []})
    assert cleared["ok"] is False and cleared["code"] == "invalid_input"
    # An edit that turns this case into another existing one is reported, not written.
    duplicate = rt.tool("cases/tool-update", job, {"caseId": second["id"], "title": "用例一"})
    assert duplicate["ok"] is True and duplicate["updated"] is False
    assert duplicate["duplicate"] is True and duplicate["case"]["code"] == first["code"]
    unchanged = rt.call("cases/get", {**V1, "id": second["id"]})["item"]
    assert unchanged["title"] == "用例二"
    # The very same steps as another case are a duplicate too.
    same_steps = rt.tool(
        "cases/tool-update",
        job,
        {"caseId": second["id"], "steps": [{"action": "a", "expected": "e"}]},
    )
    assert same_steps["duplicate"] is True
    # Its own title / steps never duplicate itself.
    same = rt.tool("cases/tool-update", job, {"caseId": second["id"], "title": "用例二"})
    assert same["ok"] is True and same["updated"] is True and same["duplicate"] is False


def test_tool_update_checks_every_requirement_it_stays_linked_to(tmp_path: Path) -> None:
    """改关联需求时去重覆盖合并后的全部需求组，不再只看合并列表的第一条（WHTEST-1446）。"""
    rt = _Runtime(tmp_path)
    job = rt.create_wide_job(count=2)
    other = _create_case(
        rt,
        job,
        title="登录成功",
        requirementCode="REQ-0001",
        steps=[{"action": "关闭浏览器", "expected": "已关闭"}],
    )["case"]
    case = _create_case(
        rt, job, title="退出登录", requirementCode="REQ-0000"
    )["case"]

    # 改联到 REQ-0001 并改成与那条同标题：旧实现只比 REQ-0000 组，漏判后照写。
    duplicate = rt.tool(
        "cases/tool-update",
        job,
        {"caseId": case["id"], "requirementCode": "REQ-0001", "title": "登录成功"},
    )
    assert duplicate["ok"] is True and duplicate["updated"] is False
    assert duplicate["duplicate"] is True and duplicate["case"]["id"] == other["id"]
    unchanged = rt.call("cases/get", {**V1, "id": case["id"]})["item"]
    assert unchanged["title"] == "退出登录"
    assert [ref["id"] for ref in unchanged["requirements"]] == ["req-0"]

    # 先合法地补上 REQ-0001 关联，再把步骤改成 REQ-0001 组里已有的那一份：同样命中。
    relinked = rt.tool(
        "cases/tool-update",
        job,
        {"caseId": case["id"], "requirementCode": "REQ-0001", "title": "退出登录二"},
    )["item"]
    assert [ref["id"] for ref in relinked["requirements"]] == ["req-0", "req-1"]
    same_steps = rt.tool(
        "cases/tool-update",
        job,
        {"caseId": case["id"], "steps": [{"action": "关闭浏览器", "expected": "已关闭"}]},
    )
    assert same_steps["duplicate"] is True and same_steps["case"]["id"] == other["id"]


def test_update_case_ai_dedup_runs_in_the_write_transaction(tmp_path: Path) -> None:
    """WHTEST-1445：工具保存的去重与写入同一事务，拒绝时什么都不落。"""
    rt = _Runtime(tmp_path)
    job = rt.create_job(count=1)
    first = _create_case(
        rt, job, title="用例一", steps=[{"action": "一", "expected": "一"}]
    )["case"]
    second = _create_case(
        rt, job, title="用例二", steps=[{"action": "二", "expected": "二"}]
    )["case"]
    store_error = rt.store_mod.StoreError

    with pytest.raises(store_error) as raised:
        rt.store.update_case(
            "t-1",
            "p-1",
            second["id"],
            patch={"title": "用例一"},
            actor="u-1",
            ai_dedup_exclude=second["id"],
        )
    assert raised.value.code == "ai_duplicate"
    assert raised.value.details is not None
    existing = raised.value.details["existing"]
    assert existing["code"] == first["code"] and existing["id"] == first["id"]

    # Nothing was written: the case keeps its title and gains no history entry.
    unchanged = rt.store.get_case("t-1", "p-1", second["id"])
    assert unchanged["title"] == "用例二"
    assert [h["action"] for h in unchanged["history"]] == ["create"]

    # A save that changes nothing passes the same check (itself excluded).
    noop = rt.store.update_case(
        "t-1", "p-1", second["id"], patch={}, actor="u-1", ai_dedup_exclude=second["id"]
    )
    assert noop["title"] == "用例二"


def test_page_update_is_not_subject_to_the_ai_dedupe(tmp_path: Path) -> None:
    """页面保存不带 ai_dedup：把标题改成与另一条相同仍照写（去重只收工具路径）。"""
    rt = _Runtime(tmp_path)
    job = rt.create_job(count=1)
    _create_case(rt, job, title="用例一", steps=[{"action": "一", "expected": "一"}])
    second = _create_case(
        rt, job, title="用例二", steps=[{"action": "二", "expected": "二"}]
    )["case"]
    page = rt.call("cases/update", {**V1, "id": second["id"], "title": "用例一"})
    assert page["item"]["title"] == "用例一"


# ---------- case tools never create directories ----------


def test_tool_create_in_a_job_takes_the_requirement_module_whatever_module_says(
    tmp_path: Path,
) -> None:
    """Directories are created by people in the page's sidebar tree, never by a model: a
    generated case belongs to its requirement's module, so the sidebar tree files it under that
    requirement and never grows a directory the model made up."""
    rt = _Runtime(tmp_path)
    job = rt.create_job(count=1)

    nested = _create_case(rt, job, module="登录 / 异常登录")
    other = _create_case(
        rt, job, title="第二条", module="别的目录", steps=[{"action": "二", "expected": "二"}]
    )
    assert nested["case"]["module"] == "登录" and other["case"]["module"] == "登录"
    # The directory index holds the requirement's module only, which merges into that module's
    # node instead of showing up under 未关联需求.
    listing = rt.call("cases/list", {**V1, "withModuleTree": True})
    assert [entry["name"] for entry in listing["moduleTree"]["modules"]] == ["登录"]


def test_tool_update_in_a_job_leaves_the_module_alone(tmp_path: Path) -> None:
    rt = _Runtime(tmp_path)
    job = rt.create_job(count=1)
    case = _create_case(rt, job)["case"]

    updated = rt.tool(
        "cases/tool-update", job, {"caseId": case["id"], "module": "新模块", "priority": "P0"}
    )
    assert updated["updated"] is True
    assert updated["item"]["module"] == "登录" and updated["item"]["priority"] == "P0"
    # A module on its own leaves nothing to change: refused rather than moving the case.
    rt.error(
        "cases/tool-update",
        "invalid_input",
        {**V1, "caseId": case["id"], "module": "新模块"},
        host=_Runtime.tool_host(job["id"], 0),
    )


def test_case_tools_outside_a_job_bind_to_existing_directories_only(tmp_path: Path) -> None:
    """Outside a job (platform chat, MCP) a caller may file a case in a directory, but only one
    that is already there: a name that does not exist yet is refused with a reason, and nothing
    is created behind the caller's back."""
    rt = _Runtime(tmp_path)
    rt.call("modules/create", {**V1, "name": "回归测试"})
    ref = {"id": "req-ext", "code": "REQ-9001", "title": "外部需求", "moduleName": "登录模块"}
    body: dict[str, Any] = {**V1, "requirementId": "req-ext", "requirementRef": ref}

    def create(title: str, **extra: Any) -> dict[str, Any]:
        steps = [{"action": f"步骤：{title}", "expected": "通过"}]
        return rt.call("cases/tool-create", {**body, "title": title, "steps": steps, **extra})["case"]

    # No module: the requirement's own, which needs no directory to exist first.
    linked = create("默认归属")
    assert linked["module"] == "登录模块"
    # The requirement's module, or a directory someone created in the sidebar tree: bound as asked.
    assert create("点名需求模块", module="登录模块")["module"] == "登录模块"
    assert create("放进已有目录", module="回归测试")["module"] == "回归测试"
    # A directory that does not exist: refused, and not created.
    refused = rt.error(
        "cases/tool-create",
        "invalid_input",
        {
            **body,
            "title": "要新目录",
            "module": "全新目录",
            "steps": [{"action": "一", "expected": "一"}],
        },
    )
    assert "左侧树" in refused["message"]

    moved = rt.call("cases/tool-update", {**V1, "caseId": linked["id"], "module": "回归测试"})
    assert moved["item"]["module"] == "回归测试"
    rt.error(
        "cases/tool-update", "invalid_input", {**V1, "caseId": linked["id"], "module": "另一个新目录"}
    )

    listing = rt.call("cases/list", {**V1, "withModuleTree": True})
    names = sorted(entry["name"] for entry in listing["moduleTree"]["modules"])
    assert names == sorted(["登录模块", "回归测试"])


def test_tool_update_reports_its_change_on_the_batch(tmp_path: Path) -> None:
    """WHTEST-1444：任务内的工具更新把变更记在批次上，随任务视图回来由页面代发通知。"""
    rt = _Runtime(tmp_path)
    job = rt.create_job(count=1)
    case = _create_case(rt, job, title="初始标题")["case"]

    updated = rt.tool("cases/tool-update", job, {"caseId": case["id"], "title": "改后标题"})
    assert updated["updated"] is True
    view = rt.call("ai/job-get", V1)["job"]
    (change,) = view["caseChanges"]
    assert change["id"] == case["id"] and change["change"] == "changed"
    assert change["fields"] == ["title"] and change["title"] == "改后标题"

    # 内容一个字段都没动的保存不带通知。
    rt.tool("cases/tool-update", job, {"caseId": case["id"], "title": "改后标题"})
    assert len(rt.call("ai/job-get", V1)["job"]["caseChanges"]) == 1

    # 每条用例各占一条，同一条重复改保留最后一次的口径。
    second = _create_case(
        rt, job, title="第二条", steps=[{"action": "二", "expected": "二"}]
    )["case"]
    rt.tool("cases/tool-update", job, {"caseId": second["id"], "priority": "P2"})
    rt.tool("cases/tool-update", job, {"caseId": case["id"], "priority": "P0"})
    view = rt.call("ai/job-get", V1)["job"]
    assert [c["id"] for c in view["caseChanges"]] == [case["id"], second["id"]]
    first_change = next(c for c in view["caseChanges"] if c["id"] == case["id"])
    assert first_change["fields"] == ["priority"] and first_change["priority"] == "P0"

    # 批次结束后再更新：变更本身照常生效，通知记账跳过（批次已不再收记录）。
    rt.call(
        "ai/job-batch",
        {**V1, "jobId": job["id"], "batchIndex": 0, "status": "done", "driverId": "runner-1"},
    )
    rt.tool("cases/tool-update", job, {"caseId": second["id"], "preconditions": "批次结束后补充"})
    view = rt.call("ai/job-get", V1)["job"]
    still = next(c for c in view["caseChanges"] if c["id"] == second["id"])
    assert still["fields"] == ["priority"] and still["priority"] == "P2"


def test_tool_delete_supports_direct_mcp_and_job_scope(tmp_path: Path) -> None:
    """delete_test_case works from MCP directly; inside a job it stays version-scoped and files a
    `deleted` notice so linked plugins get marked like a page delete."""
    rt = _Runtime(tmp_path)
    job = rt.create_job(count=1)
    direct_case = _create_case(rt, job, title="直接删除的用例")["case"]
    direct = rt.call(
        "cases/tool-delete",
        {**V1, "caseCode": direct_case["code"]},
        host=HOST,
    )
    assert direct["deleted"] is True and direct["case"]["code"] == direct_case["code"]
    rt.error("cases/get", "not_found", {"id": direct_case["id"]})

    created = _create_case(rt, job, title="将被删除的用例")
    case = created["case"]
    deleted = rt.tool("cases/tool-delete", job, {"caseId": case["id"]})
    assert deleted["deleted"] is True
    # The case is gone; deleting it again reads as not found.
    rt.error("cases/tool-delete", "not_found", {"caseId": case["id"]},
             host=rt.tool_host(job["id"], 0))

    view = rt.call("ai/job-get", V1)["job"]
    (change,) = view["caseChanges"]
    assert change["id"] == case["id"] and change["change"] == "deleted"
    assert change["code"] == case["code"] and change["title"] == "将被删除的用例"
    # Deletions are not generation results: the saved count only counts what was created.
    state = rt.call("ai/job-state", V1)["job"]
    assert state["savedCount"] == 2 and state["progress"]["itemCount"] == 2

    # 只能删本任务版本的用例：另一版本的用例按不存在处理（按编号寻址也一样）。
    other = rt.call(
        "cases/create",
        {
            **V2,
            "title": "别的版本的用例",
            "steps": [{"action": "一", "expected": "一"}],
            "requirements": [{"id": "req-0", "code": "REQ-0000", "title": "需求 0"}],
        },
    )["item"]
    job_host = rt.tool_host(job["id"], 0)
    rt.error("cases/tool-delete", "not_found", {"caseId": other["id"]}, host=job_host)
    rt.error("cases/tool-delete", "not_found", {"caseCode": other["code"]}, host=job_host)


def test_tool_delete_after_batch_close_still_deletes_and_skips_the_notice(tmp_path: Path) -> None:
    """批次收口后删除照常生效，通知记账跳过——与工具更新的口径一致。"""
    rt = _Runtime(tmp_path)
    job = rt.create_job(count=1)
    first = _create_case(rt, job, title="批次内删除")["case"]
    rt.call(
        "ai/job-batch",
        {**V1, "jobId": job["id"], "batchIndex": 0, "status": "done", "driverId": "runner-1"},
    )
    rt.tool("cases/tool-delete", job, {"caseCode": first["code"]})
    rt.error("cases/get", "not_found", {"id": first["id"]})
    # The batch closed before the delete: its notice never lands.
    assert rt.call("ai/job-get", V1)["job"]["caseChanges"] == []


# ---------- job view bookkeeping ----------


def test_job_state_reports_the_saved_count_for_the_runner(tmp_path: Path) -> None:
    """The runner settles a tool job by `savedCount`: real records only, never JSON drafts."""
    rt = _Runtime(tmp_path)
    job = rt.create_job(count=1)
    state = rt.call("ai/job-state", V1)["job"]
    assert state["savedCount"] == 0 and state["progress"]["itemCount"] == 0
    saved = _create_case(rt, job, title="失败批次里保存的用例")
    assert saved["created"] is True
    state = rt.call("ai/job-state", V1)["job"]
    assert state["savedCount"] == 1 and state["progress"]["itemCount"] == 1


def test_saved_cases_survive_failed_and_cancelled_batches(tmp_path: Path) -> None:
    rt = _Runtime(tmp_path)

    # The batch's turn fails after its tool already saved a case: the case stays, and the job
    # view counts it as generated even though the batch itself failed.
    failed_job = rt.create_job(count=1)
    saved = _create_case(rt, failed_job, title="失败批次里保存的用例")
    assert saved["created"] is True
    failed = rt.call(
        "ai/job-batch",
        {
            **V1,
            "jobId": failed_job["id"],
            "batchIndex": 0,
            "status": "failed",
            "error": "模型错误",
            "driverId": "runner-1",
        },
    )["job"]
    assert failed["status"] == "partial" and failed["progress"]["failedBatches"] == 1
    failed_view = rt.call("ai/job-get", V1)["job"]
    assert failed_view["progress"]["itemCount"] == 1
    assert [item["code"] for item in failed_view["items"]] == [saved["case"]["code"]]

    # Cancelling a job keeps what its tools already wrote the same way.
    cancelled_job = rt.create_job(count=1)
    kept = _create_case(
        rt,
        cancelled_job,
        title="取消前保存的用例",
        # Dedupe is per version + requirement across jobs too: distinct steps keep this a new case.
        steps=[{"action": "取消前的步骤", "expected": "通过"}],
    )
    assert kept["created"] is True
    cancelled = rt.call(
        "ai/job-cancel", {**V1, "jobId": cancelled_job["id"], "driverId": "runner-1"}
    )["job"]
    assert cancelled["status"] == "cancelled"
    cancelled_view = rt.call("ai/job-get", V1)["job"]
    assert cancelled_view["progress"]["itemCount"] == 1
    assert [item["code"] for item in cancelled_view["items"]] == [kept["case"]["code"]]

    # A late close report of a cancelled batch must not reopen it, and is not an error.
    closed = rt.call(
        "ai/job-batch",
        {
            **V1,
            "jobId": cancelled_job["id"],
            "batchIndex": 0,
            "status": "done",
            "driverId": "runner-1",
        },
    )["job"]
    assert closed["status"] == "cancelled" and closed["batches"][0]["status"] == "cancelled"
    assert rt.call("ai/job-get", V1)["job"]["progress"]["itemCount"] == 1


def test_prepare_generate_is_job_only(tmp_path: Path) -> None:
    rt = _Runtime(tmp_path)
    rt.error(
        "ai/prepare-generate",
        "invalid_input",
        {**V1, "requirements": _job_requirements(1)},
    )
    job = rt.create_job(count=1)
    prep = rt.call("ai/prepare-generate", {**V1, "jobId": job["id"], "batchIndex": 0})
    assert "create_test_case" in prep["prompt"]
    assert "需求 0" in prep["prompt"]
