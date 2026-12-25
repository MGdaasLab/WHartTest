"""接口测试域内置工具（wharttest__api_testing_generate / job_get，WHTEST-2297）的单元与装配回归。

覆盖：
1. apis 模式成功路径：ai/job-create（driver=server，只传接口 id，快照由 worker 自取）
   → notify 钩子让 runner 认领 → 轮询至 applied → 读取完整结果 → 全成功任务 discard；
2. cases 模式：用例快照按页面同一条口径从 test-cases 插件 cases/tool-get 取齐（id / 标题 /
   步骤 / 版本）随 job-create 传入，快照版本与目标版本不一致在工具侧拦截；
3. 输入护栏：apis 模式拒收 caseIds、cases 模式缺 caseIds、用例不存在不触达 job-create；
4. 轮询超时返回可读错误并保留任务行；同版本任务行被顶掉时报 generation_superseded；
5. 终态轮询与最终读取之间页面抢先丢弃任务行时按摘要视图收口，不误报 job_lost；
6. 远程 MCP 通道（platform_mcp_call_channel）：生成建任务后立即返回句柄、不轮询；
   job_get 运行中回进度、终态收尾、任务缺失 / 被顶掉回可读错误；
7. spec 进审批清单「接口测试」分类且 approval=always，工具注册进平台 MCP 注册表。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from wharttest_ai import (
    API_TESTING_GENERATE_TOOL_NAME,
    API_TESTING_IMPORT_APIS_TOOL_NAME,
    API_TESTING_JOB_GET_TOOL_NAME,
    API_TESTING_READ_TOOL_NAMES,
    API_TESTING_TOOL_NAMES,
    API_TESTING_WRITE_TOOL_NAMES,
    DomainDeps,
    build_api_testing_tools,
    get_platform_tool,
    list_builtin_tool_metadata,
    platform_mcp_call_channel,
)
from wharttest_ai.api_testing_tools import (
    ApiTestingGenerateCaseRef as CaseRef,
)
from wharttest_ai.api_testing_tools import (
    ApiTestingGenerateInput as GenerateArgs,
)
from wharttest_ai.api_testing_tools import (
    ApiTestingImportApisInput,
    ApiTestingImportItemInput,
    ApiTestingImportParamInput,
)
from wharttest_ai.api_testing_tools import (
    ApiTestingJobGetInput as JobGetArgs,
)
from wharttest_ai.domain_plugin_registration import unregister_domain_plugin_tools
from wharttest_server import create_app

GenerateArgs.__test__ = False  # type: ignore[attr-defined]
CaseRef.__test__ = False  # type: ignore[attr-defined]
JobGetArgs.__test__ = False  # type: ignore[attr-defined]


class FakeInvoker:
    def __init__(self, results: dict[str, Any] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._results = dict(results or {})

    def set(self, action: str, result: Any) -> None:
        self._results[action] = result

    async def __call__(
        self, plugin_id: str, action: str, payload: dict[str, Any], *, project_id: str, method: str = "POST"
    ) -> Any:
        self.calls.append((action, dict(payload)))
        assert project_id == "p-1"
        result = self._results.get(action)
        if isinstance(result, Exception):
            raise result
        if callable(result) and not isinstance(result, type):
            return result(action, payload)
        if isinstance(result, list):  # 逐次弹出的轮询视图脚本
            return result.pop(0)
        return result


def make_deps(
    invoker: FakeInvoker,
    *,
    notify: Any = None,
) -> DomainDeps:
    return DomainDeps(
        resolve_project_context=lambda requested=None: ("t-1", "p-1", "演示项目"),
        invoke_plugin_action=invoker,
        one_shot_factory=None,
        notify_plugin_action=notify,
        current_user_id=lambda: "u-alice",
    )


def case_snapshot(case_id: str, *, version_id: str = "pv-9") -> dict[str, Any]:
    return {
        "id": case_id,
        "code": "TC-0001",
        "title": "登录成功",
        "module": "登录",
        "priority": "P1",
        "status": "approved",
        "preconditions": "已注册账号",
        "steps": [{"action": "输入正确账号密码", "expected": "进入首页"}],
        "versionId": version_id,
    }


def default_results(poll_views: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    running = {
        "ok": True,
        "job": {
            "id": "job-1",
            "status": "running",
            "applied": False,
            "appliedCount": 0,
            "applyError": "",
            "progress": {"batchCount": 2, "doneBatches": 0, "failedBatches": 0, "scenarioCount": 0, "testItemCount": 0},
        },
    }
    done_summary = {
        "ok": True,
        "job": {
            "id": "job-1",
            "status": "done",
            "applied": True,
            "appliedCount": 5,
            "applyError": "",
            "truncated": False,
            "progress": {
                "batchCount": 2,
                "doneBatches": 2,
                "failedBatches": 0,
                "scenarioCount": 1,
                "testItemCount": 4,
                "reusedCount": 2,
                "rejectedCount": 1,
            },
        },
    }
    full = {
        "ok": True,
        "job": {
            "id": "job-1",
            "status": "done",
            "applied": True,
            "appliedCount": 5,
            "applyError": "",
            "truncated": False,
            "summary": "已生成 SC-0001 与 4 条接口用例。",
            "rejected": [{"name": "登录成功", "reason": "duplicate_scenario"}],
            "progress": {
                "batchCount": 2,
                "doneBatches": 2,
                "failedBatches": 0,
                "scenarioCount": 1,
                "testItemCount": 4,
                "reusedCount": 2,
                "rejectedCount": 1,
            },
        },
    }
    polls = poll_views if poll_views is not None else [running, done_summary]
    return {
        "cases/tool-get": lambda action, payload: {"case": case_snapshot(str(payload.get("caseId") or "case-1"))},
        # 版本分组依据（版本范围挑选口径）：全量清单解析接口所属版本。
        "apis/list": {
            "ok": True,
            "items": [
                {"id": "api-1", "versionId": "pv-9"},
                {"id": "api-2", "versionId": "pv-9"},
            ],
        },
        "ai/job-create": {"ok": True, "job": {"id": "job-1", "status": "running"}},
        "ai/job-get": [*polls, full],
        "ai/job-discard": {"ok": True},
    }


def _run(coro: Any) -> dict[str, Any]:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def build_tools(
    invoker: FakeInvoker,
    *,
    notify: Any = None,
    poll_budget_seconds: float = 5,
    poll_interval_seconds: float = 0.01,
) -> dict[str, Any]:
    deps = make_deps(invoker, notify=notify)
    return {
        t.name: t
        for t in build_api_testing_tools(
            deps=deps,
            default_project_version=lambda t, p: "pv-9",
            poll_interval_seconds=poll_interval_seconds,
            poll_budget_seconds=poll_budget_seconds,
        )
    }


def test_api_testing_generate_apis_mode_success_claims_runner_and_discards() -> None:
    invoker = FakeInvoker(default_results())
    notifies: list[tuple[str, str]] = []

    def notify(plugin_id, action, payload, result, *, tenant_id, user_id, project_id):
        notifies.append((action, user_id))

    tools = build_tools(invoker, notify=notify)
    result = _run(
        tools[API_TESTING_GENERATE_TOOL_NAME].handler(
            GenerateArgs(mode="apis", apiIds=["api-1", "api-1", "api-2"])
        )
    )
    assert result["ok"] is True
    assert result["status"] == "done"
    assert result["scenarioCount"] == 1 and result["testItemCount"] == 4
    assert result["rejectedCount"] == 1
    assert result["summary"].startswith("已生成")
    assert result["rejected"] == [{"name": "登录成功", "reason": "duplicate_scenario"}]
    assert result["discarded"] is True
    actions = [action for action, _ in invoker.calls]
    assert actions == [
        "apis/list",
        "ai/job-create",
        "ai/job-get",
        "ai/job-get",
        "ai/job-get",
        "ai/job-discard",
    ]
    create_payload = invoker.calls[1][1]
    assert create_payload["driver"] == "server"
    assert create_payload["mode"] == "apis"
    assert create_payload["apiIds"] == ["api-1", "api-2"]
    assert create_payload["projectVersionId"] == "pv-9"
    assert "cases" not in create_payload
    # notify 钩子按页面契约触发（create 认领 + 每次轮询兜底再驱动）
    assert [action for action, _ in notifies] == ["ai/job-create", "ai/job-get", "ai/job-get"]
    assert all(user_id == "u-alice" for _, user_id in notifies)
    # 轮询用紧凑视图；最终读取带完整视图
    assert invoker.calls[2][1]["summary"] is True
    assert invoker.calls[4][1]["summary"] is False


def test_api_testing_generate_cases_mode_resolves_snapshots_via_test_cases_plugin() -> None:
    invoker = FakeInvoker(default_results())
    tools = build_tools(invoker)
    result = _run(
        tools[API_TESTING_GENERATE_TOOL_NAME].handler(
            GenerateArgs(
                mode="cases",
                apiIds=["api-1"],
                caseIds=[CaseRef(caseId="case-1"), CaseRef(caseId="case-1")],
                environmentId="env-1",
            )
        )
    )
    assert result["ok"] is True
    actions = [action for action, _ in invoker.calls]
    # 快照解析（每条一次 tool-get，重复 id 去重后只取一次）→ 版本解析 → job-create → 轮询 → 读取 → 丢弃
    assert actions == [
        "cases/tool-get",
        "apis/list",
        "ai/job-create",
        "ai/job-get",
        "ai/job-get",
        "ai/job-get",
        "ai/job-discard",
    ]
    create_payload = invoker.calls[2][1]
    assert create_payload["mode"] == "cases"
    assert create_payload["environmentId"] == "env-1"
    cases = create_payload["cases"]
    assert len(cases) == 1
    assert cases[0]["id"] == "case-1"
    assert cases[0]["title"] == "登录成功"
    assert cases[0]["versionId"] == "pv-9"
    assert cases[0]["steps"] == [{"action": "输入正确账号密码", "expected": "进入首页"}]


def test_api_testing_generate_cases_mode_version_mismatch_rejected_before_create() -> None:
    invoker = FakeInvoker(default_results())
    invoker.set(
        "cases/tool-get",
        lambda action, payload: {"case": case_snapshot(str(payload.get("caseId") or "case-1"), version_id="pv-old")},
    )
    tools = build_tools(invoker)
    result = _run(
        tools[API_TESTING_GENERATE_TOOL_NAME].handler(
            GenerateArgs(mode="cases", apiIds=["api-1"], caseIds=[CaseRef(caseId="case-1")])
        )
    )
    assert result["ok"] is False
    assert result["code"] == "invalid_input"
    assert "pv-9" in result["message"] and "pv-old" in result["message"]
    assert all(action != "ai/job-create" for action, _ in invoker.calls)


def test_api_testing_generate_input_guards() -> None:
    invoker = FakeInvoker(default_results())
    invoker.set("cases/tool-get", {"case": {}})  # 查不到用例
    tools = build_tools(invoker)

    # apis 模式不接收 caseIds
    apis_with_cases = _run(
        tools[API_TESTING_GENERATE_TOOL_NAME].handler(
            GenerateArgs(mode="apis", apiIds=["api-1"], caseIds=[CaseRef(caseId="case-1")])
        )
    )
    assert apis_with_cases["ok"] is False and apis_with_cases["code"] == "invalid_input"

    # cases 模式缺 caseIds
    cases_without_ids = _run(
        tools[API_TESTING_GENERATE_TOOL_NAME].handler(GenerateArgs(mode="cases", apiIds=["api-1"]))
    )
    assert cases_without_ids["ok"] is False and cases_without_ids["code"] == "invalid_input"

    # apiIds 去重后为空（schema 层 min_length 已挡 []，这里钉「全是无效值」的路径）
    no_apis = _run(tools[API_TESTING_GENERATE_TOOL_NAME].handler(GenerateArgs(mode="apis", apiIds=[""])))
    assert no_apis["ok"] is False and no_apis["code"] == "invalid_input"

    # 用例查不到：可读错误，不触达 job-create
    missing_case = _run(
        tools[API_TESTING_GENERATE_TOOL_NAME].handler(
            GenerateArgs(mode="cases", apiIds=["api-1"], caseIds=[CaseRef(caseId="case-404")])
        )
    )
    assert missing_case["ok"] is False and missing_case["code"] == "case_not_found"
    assert "case-404" in missing_case["message"]
    # 输入护栏全部在工具侧拦截：只查过一次用例详情，没有任何 ai/* 动作触达插件
    assert [action for action, _ in invoker.calls] == ["cases/tool-get"]


def test_api_testing_generate_apply_error_returns_readable_error() -> None:
    invoker = FakeInvoker(
        default_results(
            poll_views=[
                {
                    "ok": True,
                    "job": {
                        "id": "job-1",
                        "status": "done",
                        "applied": False,
                        "appliedCount": 0,
                        "applyError": "收尾写库失败",
                        "progress": {"batchCount": 1, "doneBatches": 1, "failedBatches": 0},
                    },
                }
            ]
        )
    )
    tools = build_tools(invoker)
    result = _run(
        tools[API_TESTING_GENERATE_TOOL_NAME].handler(GenerateArgs(mode="apis", apiIds=["api-1"]))
    )
    assert result["ok"] is False
    assert result["code"] == "apply_failed"
    assert "收尾写库失败" in result["message"]
    assert "job-1" in result["message"]


def test_api_testing_generate_timeout_keeps_job_for_page_retry() -> None:
    running_only = {
        "ok": True,
        "job": {
            "id": "job-1",
            "status": "running",
            "applied": False,
            "appliedCount": 0,
            "applyError": "",
            "progress": {"batchCount": 2, "doneBatches": 0, "failedBatches": 0},
        },
    }
    invoker = FakeInvoker(default_results())
    # 轮询脚本元素本身就是响应（ok + job）：预算 0.05s / 间隔 0.01s，20 拍足够让预算先到，
    # 不给「脚本耗尽」留机会（脚本耗尽的 IndexError 会变成 plugin_unreachable，不是本用例目标）。
    invoker.set("ai/job-get", [running_only] * 20)
    tools = build_tools(invoker, poll_budget_seconds=0.05)
    result = _run(
        tools[API_TESTING_GENERATE_TOOL_NAME].handler(GenerateArgs(mode="apis", apiIds=["api-1"]))
    )
    assert result["ok"] is False
    assert result["code"] == "generation_timeout"
    assert "job-1" in result["message"]
    # 任务行不会被工具丢弃（runner 继续跑，页面或再次调用可接续）
    assert all(action != "ai/job-discard" for action, _ in invoker.calls)


def test_api_testing_generate_superseded_row_is_reported_not_misread() -> None:
    """ai/job-get 按「owner × 版本」单行取任务：同版本被新的生成任务顶掉时，轮询读到的 id
    与创建时不一致——如实报告 generation_superseded，不把新任务的进度与结果当自己的。"""
    replaced = {
        "ok": True,
        "job": {
            "id": "job-other",
            "status": "running",
            "applied": False,
            "appliedCount": 0,
            "applyError": "",
            "progress": {"batchCount": 1, "doneBatches": 0, "failedBatches": 0},
        },
    }
    invoker = FakeInvoker(default_results())
    # replaced 本身就是响应（ok + job）：第一拍即读到别的任务行。
    invoker.set("ai/job-get", [replaced])
    tools = build_tools(invoker)
    result = _run(
        tools[API_TESTING_GENERATE_TOOL_NAME].handler(GenerateArgs(mode="apis", apiIds=["api-1"]))
    )
    assert result["ok"] is False
    assert result["code"] == "generation_superseded"
    assert "job-1" in result["message"] and "job-other" not in result["message"]


def test_api_testing_generate_survives_page_discard_before_final_read() -> None:
    """终态轮询与最终读取之间，接口测试 AI 弹窗可能收养了这个任务并按页面成功收尾契约
    把全成功的任务行丢弃：最终完整视图读取落空时按刚轮询到的终态摘要视图收口，不把
    已成功的生成误报成 job_lost。"""
    done_summary = {
        "ok": True,
        "job": {
            "id": "job-1",
            "status": "done",
            "applied": True,
            "appliedCount": 5,
            "applyError": "",
            "truncated": False,
            "progress": {
                "batchCount": 2,
                "doneBatches": 2,
                "failedBatches": 0,
                "scenarioCount": 1,
                "testItemCount": 4,
                "rejectedCount": 1,
            },
        },
    }
    invoker = FakeInvoker(default_results())
    # 轮询脚本：done summary 即收口，第二拍（完整视图读取）页面已把行丢弃；
    # 随后的清理 discard 同样落空（行已没了）。
    invoker.set("ai/job-get", [done_summary, {"ok": True, "job": None}])
    from wharttest_ai.domain_plugin_common import DomainActionError

    invoker.set("ai/job-discard", DomainActionError("job_not_found", "任务不存在。"))
    tools = build_tools(invoker)
    result = _run(
        tools[API_TESTING_GENERATE_TOOL_NAME].handler(GenerateArgs(mode="apis", apiIds=["api-1"]))
    )
    assert result["ok"] is True
    assert result["status"] == "done"
    assert result["scenarioCount"] == 1 and result["testItemCount"] == 4
    assert result["rejected"] == []  # 摘要视图没有 rejected，明细以插件页面为准
    assert result["discarded"] is False  # 行已不存在：清理尽力而为，不影响成功结论
    assert "4" in result["message"]


def test_api_testing_generate_groups_apis_by_their_own_version() -> None:
    """全部版本模式跨版本勾选（版本范围挑选口径）：接口清单解析出各接口所属版本，按版本
    分组各建一个任务，逐组轮询收口后合并计数；指令版本只兜底清单里没有的接口。"""
    invoker = FakeInvoker(default_results())
    invoker.set(
        "apis/list",
        {
            "ok": True,
            "items": [
                {"id": "api-1", "versionId": "pv-9"},
                {"id": "api-2", "versionId": "pv-old"},
            ],
        },
    )
    progress = {
        "batchCount": 1,
        "doneBatches": 1,
        "failedBatches": 0,
        "scenarioCount": 1,
        "testItemCount": 2,
        "reusedCount": 1,
        "rejectedCount": 0,
    }
    running = lambda job_id: {  # noqa: E731
        "ok": True,
        "job": {"id": job_id, "status": "running", "applied": False, "appliedCount": 0, "applyError": "", "progress": progress},
    }
    done = lambda job_id: {  # noqa: E731
        "ok": True,
        "job": {"id": job_id, "status": "done", "applied": True, "appliedCount": 3, "applyError": "", "truncated": False, "progress": progress},
    }
    full = lambda job_id: {  # noqa: E731
        "ok": True,
        "job": {
            "id": job_id,
            "status": "done",
            "applied": True,
            "appliedCount": 3,
            "applyError": "",
            "truncated": False,
            "summary": "ok",
            "rejected": [],
            "progress": progress,
        },
    }
    invoker.set(
        "ai/job-create",
        [
            {"ok": True, "job": {"id": "job-1", "status": "running"}},
            {"ok": True, "job": {"id": "job-2", "status": "running"}},
        ],
    )
    # 调用序：create(pv-9) → create(pv-old) → 每拍两组各一次 summary → 收尾按组读全量。
    invoker.set(
        "ai/job-get",
        [
            running("job-1"),
            running("job-2"),
            done("job-1"),
            done("job-2"),
            full("job-1"),
            full("job-2"),
        ],
    )
    tools = build_tools(invoker)
    result = _run(
        tools[API_TESTING_GENERATE_TOOL_NAME].handler(GenerateArgs(mode="apis", apiIds=["api-1", "api-2"]))
    )
    assert result["ok"] is True
    assert result["projectVersions"] == ["pv-9", "pv-old"]
    assert result["scenarioCount"] == 2 and result["testItemCount"] == 4
    assert [group["projectVersionId"] for group in result["groups"]] == ["pv-9", "pv-old"]
    assert [group["jobId"] for group in result["groups"]] == ["job-1", "job-2"]
    creates = [payload for action, payload in invoker.calls if action == "ai/job-create"]
    assert [(c["projectVersionId"], c["apiIds"]) for c in creates] == [
        ("pv-9", ["api-1"]),
        ("pv-old", ["api-2"]),
    ]
    discards = [payload for action, payload in invoker.calls if action == "ai/job-discard"]
    assert discards == [
        {"jobId": "job-1", "projectVersionId": "pv-9"},
        {"jobId": "job-2", "projectVersionId": "pv-old"},
    ]


@pytest.fixture
def gateway_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app()
    yield app.state.runtime.core.ai_gateway
    unregister_domain_plugin_tools()


def test_api_testing_tool_spec_in_approval_catalog_and_platform_mcp(gateway_env: Any) -> None:
    by_name = {item["name"]: item for item in list_builtin_tool_metadata()}
    spec = by_name[API_TESTING_GENERATE_TOOL_NAME]
    assert (spec["mode"], spec["approval"], spec["category"], spec["risk"]) == ("写", "always", "接口测试", "中风险")
    catalog = gateway_env.get_tool_approval_rules()
    listed = {item["name"]: item for item in catalog["builtinTools"]}
    assert listed[API_TESTING_GENERATE_TOOL_NAME]["approval"] == "always"
    assert listed[API_TESTING_GENERATE_TOOL_NAME]["category"] == "接口测试"
    assert get_platform_tool(API_TESTING_GENERATE_TOOL_NAME) is not None
    assert API_TESTING_GENERATE_TOOL_NAME in {t["name"] for t in gateway_env.platform_tools()}
    assert API_TESTING_IMPORT_APIS_TOOL_NAME in by_name
    assert listed[API_TESTING_IMPORT_APIS_TOOL_NAME]["approval"] == "always"
    assert listed[API_TESTING_IMPORT_APIS_TOOL_NAME]["category"] == "接口测试"
    assert get_platform_tool(API_TESTING_IMPORT_APIS_TOOL_NAME) is not None
    assert API_TESTING_IMPORT_APIS_TOOL_NAME in {t["name"] for t in gateway_env.platform_tools()}
    assert API_TESTING_WRITE_TOOL_NAMES == {
        API_TESTING_GENERATE_TOOL_NAME,
        API_TESTING_IMPORT_APIS_TOOL_NAME,
    }
    assert API_TESTING_READ_TOOL_NAMES == {API_TESTING_JOB_GET_TOOL_NAME}
    assert API_TESTING_TOOL_NAMES == API_TESTING_WRITE_TOOL_NAMES | API_TESTING_READ_TOOL_NAMES


# ---------- 远程 MCP 通道：异步句柄 + job_get 轮询（外部 agent 经 /api/v1/mcp） ----------


def test_api_testing_generate_mcp_channel_returns_job_handle_without_polling() -> None:
    """远程通道上生成立即返回任务句柄：建任务 + notify 后不再轮询，等待交调用方 job_get。"""
    invoker = FakeInvoker(default_results())
    notifies: list[str] = []

    def notify(plugin_id, action, payload, result, *, tenant_id, user_id, project_id):
        notifies.append(action)

    tools = build_tools(invoker, notify=notify)
    with platform_mcp_call_channel():
        result = _run(
            tools[API_TESTING_GENERATE_TOOL_NAME].handler(GenerateArgs(mode="apis", apiIds=["api-1"]))
        )
    assert result["ok"] is True and result["accepted"] is True
    assert result["mode"] == "apis"
    assert result["jobs"] == [{"projectVersionId": "pv-9", "jobId": "job-1"}]
    assert result["projectVersionId"] == "pv-9" and result["jobId"] == "job-1"
    assert "wharttest__api_testing_job_get" in result["message"]
    actions = [action for action, _ in invoker.calls]
    assert actions == ["apis/list", "ai/job-create"]
    assert notifies == ["ai/job-create"]


def test_api_testing_job_get_running_returns_progress() -> None:
    invoker = FakeInvoker(
        {
            "ai/job-get": {
                "ok": True,
                "job": {
                    "id": "job-1",
                    "status": "running",
                    "applied": False,
                    "appliedCount": 0,
                    "applyError": "",
                    "progress": {"batchCount": 2, "doneBatches": 1, "failedBatches": 0},
                },
            }
        }
    )
    tools = build_tools(invoker)
    result = _run(tools[API_TESTING_JOB_GET_TOOL_NAME].handler(JobGetArgs(projectVersionId="pv-9")))
    assert result["ok"] is True and result["running"] is True
    assert result["jobId"] == "job-1" and result["progress"]["doneBatches"] == 1
    assert "wharttest__api_testing_job_get" in result["message"]
    assert invoker.calls == [("ai/job-get", {"summary": False, "projectVersionId": "pv-9"})]


def test_api_testing_job_get_terminal_settles_and_discards() -> None:
    full = {
        "ok": True,
        "job": {
            "id": "job-1",
            "status": "done",
            "applied": True,
            "appliedCount": 5,
            "applyError": "",
            "truncated": False,
            "summary": "已生成 SC-0001 与 4 条接口用例。",
            "rejected": [{"name": "登录成功", "reason": "duplicate_scenario"}],
            "progress": {
                "batchCount": 2,
                "doneBatches": 2,
                "failedBatches": 0,
                "scenarioCount": 1,
                "testItemCount": 4,
                "reusedCount": 2,
                "rejectedCount": 1,
            },
        },
    }
    invoker = FakeInvoker({})
    # job_get 第一次读取即全量终态视图；settle 内部再读一次（ai/job-get 单行），随后丢弃。
    invoker.set("ai/job-get", [full, full])
    invoker.set("ai/job-discard", {"ok": True})
    tools = build_tools(invoker)
    result = _run(
        tools[API_TESTING_JOB_GET_TOOL_NAME].handler(
            JobGetArgs(projectVersionId="pv-9", jobId="job-1")
        )
    )
    assert result["ok"] is True and result["status"] == "done"
    assert result["scenarioCount"] == 1 and result["testItemCount"] == 4
    assert result["rejected"] == [{"name": "登录成功", "reason": "duplicate_scenario"}]
    assert result["discarded"] is True
    actions = [action for action, _ in invoker.calls]
    assert actions == ["ai/job-get", "ai/job-get", "ai/job-discard"]


def test_api_testing_job_get_missing_and_superseded_are_readable() -> None:
    # 行不存在：全成功任务可能已被收尾清理，指出替代核对路径。
    missing = FakeInvoker({"ai/job-get": {"ok": True, "job": None}})
    tools = build_tools(missing)
    result = _run(tools[API_TESTING_JOB_GET_TOOL_NAME].handler(JobGetArgs(projectVersionId="pv-9")))
    assert result["ok"] is False and result["code"] == "job_not_found"

    # 行被同版本的新任务顶掉（带期望 jobId 时）：如实报替换，不把别人的任务当这条返回。
    replaced = FakeInvoker(
        {
            "ai/job-get": {
                "ok": True,
                "job": {"id": "job-new", "status": "running", "applied": False, "appliedCount": 0, "applyError": ""},
            }
        }
    )
    tools = build_tools(replaced)
    result = _run(
        tools[API_TESTING_JOB_GET_TOOL_NAME].handler(
            JobGetArgs(projectVersionId="pv-9", jobId="job-old")
        )
    )
    assert result["ok"] is False and result["code"] == "generation_superseded"
    assert "job-old" in result["message"] and "job-new" in result["message"]


def test_api_testing_job_get_requires_version_when_project_has_none() -> None:
    invoker = FakeInvoker({})
    deps = DomainDeps(
        resolve_project_context=lambda requested=None: ("t-1", "p-1", "演示项目"),
        invoke_plugin_action=invoker,
        one_shot_factory=None,
        current_user_id=lambda: "u-alice",
    )
    tools = {
        t.name: t
        for t in build_api_testing_tools(deps=deps)  # 不注入 default_project_version
    }
    result = _run(tools[API_TESTING_JOB_GET_TOOL_NAME].handler(JobGetArgs()))
    assert result["ok"] is False and result["code"] == "version_required"
    assert "projectVersionId" in result["message"]
    assert invoker.calls == []  # 版本缺失在工具侧拦截，不触达插件


def test_api_testing_import_apis_tool_persists_captured_apis_and_returns_ids() -> None:
    captured_calls: list[tuple[str, dict[str, Any]]] = []

    async def _invoke(plugin_id: str, action: str, payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        assert plugin_id == "com.wharttest.api-testing"
        captured_calls.append((action, dict(payload)))
        return {
            "created": 1,
            "updated": 0,
            "skipped": 1,
            "items": [
                {
                    "id": "api-101",
                    "code": "API-001",
                    "name": "查询项目列表",
                    "method": "GET",
                    "path": "/api/v1/projects",
                    "module": "项目管理",
                }
            ],
        }

    deps = DomainDeps(
        resolve_project_context=lambda _pid=None: ("t-1", "proj-1", "演示项目"),
        invoke_plugin_action=_invoke,
        one_shot_factory=lambda: None,
    )
    tools = {
        t.name: t
        for t in build_api_testing_tools(deps=deps, default_project_version=lambda _t, _p: "pv-9")
    }
    res = _run(
        tools[API_TESTING_IMPORT_APIS_TOOL_NAME].handler(
            ApiTestingImportApisInput(
                items=[
                    ApiTestingImportItemInput(
                        name="查询项目列表",
                        method="GET",
                        path="api/v1/projects",
                        module="项目管理",
                        params=[ApiTestingImportParamInput(name="page", **{"in": "query"}, example="1")],
                    ),
                    ApiTestingImportItemInput(
                        name="创建项目",
                        method="POST",
                        path="/api/v1/projects",
                        contentType="application/json",
                        bodyExample='{"name":"[AUTO-TEST] demo"}',
                    ),
                ]
            )
        )
    )
    assert res["ok"] is True, res
    assert res["projectVersionId"] == "pv-9"
    assert res["created"] == 1 and res["skipped"] == 1
    assert res["items"][0]["id"] == "api-101"
    assert len(captured_calls) == 1
    action, sent = captured_calls[0]
    assert action == "apis/apply-import"
    assert sent["projectVersionId"] == "pv-9"
    assert sent["sourceName"] == "browser-capture"
    assert sent["items"][0]["path"] == "/api/v1/projects"
    assert sent["items"][0]["params"][0]["in"] == "query"
    assert sent["items"][1]["bodyExample"] == '{"name":"[AUTO-TEST] demo"}'


def test_api_testing_generate_retry_job_id_resumes_failed_batches() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    poll_count = 0

    async def _invoke(plugin_id: str, action: str, payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        nonlocal poll_count
        assert plugin_id == "com.wharttest.api-testing"
        calls.append((action, dict(payload)))
        if action == "ai/job-resume":
            assert payload["jobId"] == "job-partial-1"
            assert payload["retryFailed"] is True
            assert payload["projectVersionId"] == "pv-2"
            return {"ok": True, "job": {"id": "job-partial-1", "status": "running"}}
        if action == "ai/job-get":
            poll_count += 1
            return {
                "ok": True,
                "job": {
                    "id": "job-partial-1",
                    "status": "done",
                    "applied": True,
                    "truncated": False,
                    "progress": {
                        "scenarioCount": 2,
                        "testItemCount": 5,
                        "reusedCount": 0,
                        "rejectedCount": 0,
                        "failedBatches": 0,
                    },
                    "rejected": [],
                    "summary": "重试完成",
                },
            }
        if action == "ai/job-discard":
            return {"ok": True}
        raise AssertionError(f"unexpected action: {action}")

    deps = DomainDeps(
        resolve_project_context=lambda _pid=None: ("t-1", "proj-1", "演示项目"),
        invoke_plugin_action=_invoke,
        one_shot_factory=lambda: None,
    )
    tools = {
        t.name: t
        for t in build_api_testing_tools(
            deps=deps,
            default_project_version=lambda _t, _p: "pv-2",
            poll_interval_seconds=0.01,
            poll_budget_seconds=2.0,
        )
    }
    res = _run(
        tools[API_TESTING_GENERATE_TOOL_NAME].handler(
            GenerateArgs(mode="apis", retryJobId="job-partial-1", projectVersionId="pv-2")
        )
    )
    assert res["ok"] is True, res
    assert res["jobId"] == "job-partial-1"
    assert res["status"] == "done"
    assert res["testItemCount"] == 5
    assert [a for a, _ in calls][0] == "ai/job-resume"
