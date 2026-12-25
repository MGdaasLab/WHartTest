"""测试用例域内置工具（wharttest__test_case_generate / list / get / update / job_get）的单元与装配回归。

覆盖：
1. 生成成功路径：需求快照（requirements/get + requirements/source-text）→ ai/job-create（driver=server）
   → notify 钩子让 runner 认领 → 轮询至 applied → 读取完整结果 → done 任务 discard；
2. 需求 ID 不存在 / 任务落库失败（applyError）的可读错误；
3. 轮询超时返回可读错误并保留任务行；
4. 远程 MCP 通道（platform_mcp_call_channel）：生成建任务后立即返回句柄、不轮询；
   job_get 运行中回进度、终态走同一套收尾、任务缺失 / 版本缺失回可读错误；
5. spec 进审批清单「测试用例」新分类组且 approval=always，工具注册进平台 MCP 注册表；
6. 会话查看 / 修改（WHTEST-1330）：list 过滤透传与摘要、get 按 caseId / caseCode、update
   字段清洗透传、判重应答（duplicate=true 不写入并返回既有用例）与缺定位 / 缺字段的可读错误。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from wharttest_ai import (
    TEST_CASE_GENERATE_TOOL_NAME,
    TEST_CASE_GET_TOOL_NAME,
    TEST_CASE_JOB_GET_TOOL_NAME,
    TEST_CASE_LIST_TOOL_NAME,
    TEST_CASE_READ_TOOL_NAMES,
    TEST_CASE_TOOL_NAMES,
    TEST_CASE_UPDATE_TOOL_NAME,
    TEST_CASE_WRITE_TOOL_NAMES,
    DomainDeps,
    build_test_case_tools,
    get_platform_tool,
    list_builtin_tool_metadata,
    platform_mcp_call_channel,
)
from wharttest_ai.domain_plugin_registration import unregister_domain_plugin_tools
from wharttest_ai.test_case_tools import (
    TestCaseGenerateInput as TestCaseGenerateArgs,
)
from wharttest_ai.test_case_tools import (
    TestCaseGetInput as TestCaseGetArgs,
)
from wharttest_ai.test_case_tools import (
    TestCaseJobGetInput as TestCaseJobGetArgs,
)
from wharttest_ai.test_case_tools import (
    TestCaseListInput as TestCaseListArgs,
)
from wharttest_ai.test_case_tools import (
    TestCaseStepInput as TestCaseStepArgs,
)
from wharttest_ai.test_case_tools import (
    TestCaseUpdateInput as TestCaseUpdateArgs,
)
from wharttest_server import create_app

# 模型名以 Test 开头会被 pytest 误当测试类收集：显式关闭。
TestCaseGenerateArgs.__test__ = False  # type: ignore[attr-defined]
TestCaseListArgs.__test__ = False  # type: ignore[attr-defined]
TestCaseGetArgs.__test__ = False  # type: ignore[attr-defined]
TestCaseJobGetArgs.__test__ = False  # type: ignore[attr-defined]
TestCaseUpdateArgs.__test__ = False  # type: ignore[attr-defined]
TestCaseStepArgs.__test__ = False  # type: ignore[attr-defined]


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
            # 按请求回显的桩（如 requirements/get 回显请求里的需求 id）。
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


def default_results(poll_views: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    running = {
        "ok": True,
        "job": {
            "id": "job-1",
            "status": "running",
            "applied": False,
            "appliedCount": 0,
            "applyError": "",
            "progress": {"requirementCount": 2, "batchCount": 1, "doneBatches": 0, "itemCount": 0},
        },
    }
    done_summary = {
        "ok": True,
        "job": {
            "id": "job-1",
            "status": "done",
            "applied": True,
            "appliedCount": 3,
            "applyError": "",
            "truncated": False,
            "progress": {"requirementCount": 2, "batchCount": 1, "doneBatches": 1, "itemCount": 3},
        },
    }
    full = {
        "ok": True,
        "job": {
            "id": "job-1",
            "status": "done",
            "applied": True,
            "appliedCount": 3,
            "applyError": "",
            "truncated": False,
            "items": [
                {"name": "登录成功", "module": "登录", "priority": "P1", "steps": [1, 2]},
                {"name": "密码错误提示", "module": "登录", "priority": "P2", "steps": [1]},
                {"name": "账号锁定", "module": "登录", "priority": "P1", "steps": [1]},
            ],
            "warnings": ["duplicates:1"],
            "batches": [{"index": 0, "status": "done", "requirementIds": ["req-1", "req-2"]}],
            "progress": {"requirementCount": 2, "batchCount": 1, "doneBatches": 1, "itemCount": 3},
        },
    }
    polls = poll_views if poll_views is not None else [running, done_summary]
    return {
        "requirements/get": lambda action, payload: {
            "requirement": {
                "id": payload.get("id") or "req-1",
                "code": "REQ-1",
                "title": "登录",
                "description": "手机号登录",
                "priority": "P1",
                "moduleName": "登录",
                "moduleId": "mod-1",
                "documentId": "doc-1",
                "documentName": "登录需求规格说明书",
                "docVersionId": "dver-1",
            }
        },
        "requirements/source-text": {
            "items": [
                {
                    "requirementId": "req-1",
                    "sourceText": "登录模块原文",
                    "sourceTitle": "登录",
                }
            ],
            "missing": [],
        },
        "ai/job-create": {"ok": True, "job": {"id": "job-1", "status": "running"}},
        # ai/job-get 依次返回轮询脚本（running → done summary），最后回完整视图
        "ai/job-get": [*polls, full],
        "ai/job-discard": {"ok": True, "deleted": "job-1"},
        # WHTEST-2228：落定后的变更确认（done 批次的需求）两侧各清一次标记。
        "cases/ack-requirement-changes": {"ok": True, "cases": 2},
        "requirements/ack-changes": {"ok": True, "cleared": 2, "missing": []},
    }


def _run(coro: Any) -> dict[str, Any]:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def test_test_case_generate_success_path_claims_runner_and_applies() -> None:
    invoker = FakeInvoker(default_results())
    notifies: list[tuple[str, str]] = []

    def notify(plugin_id, action, payload, result, *, tenant_id, user_id, project_id):
        notifies.append((action, user_id))

    deps = make_deps(invoker, notify=notify)
    tools = {
        t.name: t
        for t in build_test_case_tools(
            deps=deps,
            default_project_version=lambda t, p: "pv-9",
            poll_interval_seconds=0.01,
            poll_budget_seconds=5,
        )
    }
    result = _run(
        tools[TEST_CASE_GENERATE_TOOL_NAME].handler(
            TestCaseGenerateArgs(requirementIds=["req-1", "req-1", "req-2"])
        )
    )
    assert result["ok"] is True
    assert result["appliedCount"] == 3
    assert [c["name"] for c in result["cases"]] == ["登录成功", "密码错误提示", "账号锁定"]
    assert result["discarded"] is True
    assert result["acknowledged"] is True
    actions = [action for action, _ in invoker.calls]
    assert actions == [
        "requirements/get",
        "requirements/get",
        "requirements/source-text",
        "ai/job-create",
        "ai/job-get",
        "ai/job-get",
        "ai/job-get",
        # WHTEST-2228：done 批次的需求在收尾确认——快照 changed 标记与需求侧修订标记各清一次。
        "cases/ack-requirement-changes",
        "requirements/ack-changes",
        "ai/job-discard",
    ]
    # job-create 去重了重复 ID，快照带原文摘录；轮询用紧凑视图
    create_payload = invoker.calls[3][1]
    assert create_payload["driver"] == "server"
    assert [r["id"] for r in create_payload["requirements"]] == ["req-1", "req-2"]
    assert create_payload["requirements"][0]["sourceText"] == "登录模块原文"
    # 快照必须带全坐标名字：下游（UI 自动化复制目录链）按 documentName / moduleName 取名，
    # 缺名字段会退化成裸 id 建目录。
    assert create_payload["requirements"][0]["documentName"] == "登录需求规格说明书"
    assert invoker.calls[4][1]["summary"] is True
    # 收尾确认把 done 批次的需求 id 带上，且限定在当前项目版本内
    ack_payload = invoker.calls[7][1]
    assert ack_payload["requirementIds"] == ["req-1", "req-2"]
    assert ack_payload["projectVersionId"] == "pv-9"
    # notify 钩子按页面契约触发（create 认领 + 每次轮询兜底再驱动）
    assert [action for action, _ in notifies] == ["ai/job-create", "ai/job-get", "ai/job-get"]
    assert all(user_id == "u-alice" for _, user_id in notifies)


def test_test_case_generate_missing_requirement_returns_readable_error() -> None:
    invoker = FakeInvoker(default_results())
    invoker.set("requirements/get", {"requirement": {}})
    deps = make_deps(invoker)
    tools = {
        t.name: t
        for t in build_test_case_tools(deps=deps, poll_interval_seconds=0.01, poll_budget_seconds=5)
    }
    result = _run(
        tools[TEST_CASE_GENERATE_TOOL_NAME].handler(TestCaseGenerateArgs(requirementIds=["req-404"]))
    )
    assert result["ok"] is False
    assert result["code"] == "requirement_not_found"
    assert "req-404" in result["message"]
    assert all(action != "ai/job-create" for action, _ in invoker.calls)


def test_test_case_generate_apply_error_returns_readable_error() -> None:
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
                        "applyError": "cases/apply-ai 写入失败",
                        "progress": {"requirementCount": 2, "batchCount": 1, "itemCount": 3},
                    },
                }
            ]
        )
    )
    deps = make_deps(invoker)
    tools = {
        t.name: t
        for t in build_test_case_tools(deps=deps, poll_interval_seconds=0.01, poll_budget_seconds=5)
    }
    result = _run(
        tools[TEST_CASE_GENERATE_TOOL_NAME].handler(
            TestCaseGenerateArgs(requirementIds=["req-1"], projectVersionId="pv-9")
        )
    )
    assert result["ok"] is False
    assert result["code"] == "apply_failed"
    assert "cases/apply-ai 写入失败" in result["message"]
    assert "job-1" in result["message"]


def test_test_case_generate_timeout_keeps_job_for_page_retry() -> None:
    running_only = {
        "ok": True,
        "job": {
            "id": "job-1",
            "status": "running",
            "applied": False,
            "appliedCount": 0,
            "applyError": "",
            "progress": {"requirementCount": 2, "batchCount": 1, "itemCount": 0},
        },
    }
    invoker = FakeInvoker(default_results())
    # 轮询脚本元素本身就是响应：预算 0.05s / 间隔 0.01s，20 拍足够让预算先到，
    # 不给「脚本耗尽」留机会（脚本耗尽的 IndexError 会变成 plugin_unreachable，不是本用例目标）。
    invoker.set("ai/job-get", [{"ok": True, "job": running_only}] * 20)
    deps = make_deps(invoker)
    tools = {
        t.name: t
        for t in build_test_case_tools(
            deps=deps,
            poll_interval_seconds=0.01,
            poll_budget_seconds=0.05,
        )
    }
    result = _run(
        tools[TEST_CASE_GENERATE_TOOL_NAME].handler(
            TestCaseGenerateArgs(requirementIds=["req-1"], projectVersionId="pv-9")
        )
    )
    assert result["ok"] is False
    assert result["code"] == "generation_timeout"
    assert "job-1" in result["message"]
    # 任务行不会被工具丢弃（runner 继续跑，页面或再次调用可接续）
    assert all(action != "ai/job-discard" for action, _ in invoker.calls)


def test_test_case_generate_survives_page_discard_before_final_read() -> None:
    """终态轮询与最终读取之间，用例页的 AI 弹窗可能收养了这个任务并按页面成功收尾契约
    把 done 任务行丢弃（页面创建 / 转交的任务行，一个 owner 同版本只有一行）：最终完整
    视图读取落空时按刚轮询到的终态摘要视图收口，不把已成功的生成误报成 job_lost。"""
    from wharttest_ai.domain_plugin_common import DomainActionError

    done_summary = {
        "ok": True,
        "job": {
            "id": "job-1",
            "status": "done",
            "applied": True,
            "appliedCount": 3,
            "applyError": "",
            "truncated": False,
            "progress": {"requirementCount": 2, "batchCount": 1, "doneBatches": 1, "itemCount": 3},
        },
    }
    invoker = FakeInvoker(default_results())
    # 轮询脚本：done summary 即收口，第二拍（完整视图读取）页面已把行丢弃；
    # 随后的清理 discard 同样落空（行已没了）。
    invoker.set("ai/job-get", [done_summary, {"ok": True, "job": None}])
    invoker.set("ai/job-discard", DomainActionError("job_not_found", "任务不存在。"))
    deps = make_deps(invoker)
    tools = {
        t.name: t
        for t in build_test_case_tools(
            deps=deps,
            default_project_version=lambda t, p: "pv-9",
            poll_interval_seconds=0.01,
            poll_budget_seconds=5,
        )
    }
    result = _run(
        tools[TEST_CASE_GENERATE_TOOL_NAME].handler(TestCaseGenerateArgs(requirementIds=["req-1"]))
    )
    assert result["ok"] is True
    assert result["status"] == "done"
    assert result["appliedCount"] == 3
    assert result["cases"] == []  # 摘要视图没有 items，明细以插件页面为准
    assert result["discarded"] is False  # 行已不存在：清理尽力而为，不影响成功结论
    assert "3" in result["message"]


def test_test_case_generate_partial_only_acknowledges_done_batches() -> None:
    """WHTEST-2228：部分批次失败时只确认 done 批次的需求——失败批次保留变更标记等下一轮；
    任一确认动作失败不改变生成结果，只在结果里如实标注。"""
    from wharttest_ai.domain_plugin_common import DomainActionError

    partial_summary = {
        "ok": True,
        "job": {
            "id": "job-1",
            "status": "partial",
            "applied": True,
            "appliedCount": 1,
            "applyError": "",
            "truncated": False,
            "progress": {"requirementCount": 2, "batchCount": 2, "doneBatches": 1, "failedBatches": 1},
        },
    }
    full = {
        "ok": True,
        "job": {
            "id": "job-1",
            "status": "partial",
            "applied": True,
            "appliedCount": 1,
            "applyError": "",
            "truncated": False,
            "items": [{"name": "登录成功", "module": "登录", "priority": "P1", "steps": [1]}],
            "warnings": [],
            "batches": [
                {"index": 0, "status": "done", "requirementIds": ["req-1"]},
                {"index": 1, "status": "failed", "requirementIds": ["req-2"]},
            ],
            "progress": {"requirementCount": 2, "batchCount": 2, "doneBatches": 1, "failedBatches": 1},
        },
    }
    invoker = FakeInvoker(default_results(poll_views=[partial_summary]))
    invoker.set("ai/job-get", partial_summary)
    invoker.set("ai/job-get-full", None)  # 未用：完整读取走同一 action 的脚本末值
    invoker._results["ai/job-get"] = [partial_summary, full]
    # 需求侧确认失败：尽力而为，不掩盖 partial 的生成结果。
    invoker.set("requirements/ack-changes", DomainActionError("plugin_unreachable", "不可达"))
    deps = make_deps(invoker)
    tools = {
        t.name: t
        for t in build_test_case_tools(
            deps=deps,
            default_project_version=lambda t, p: "pv-9",
            poll_interval_seconds=0.01,
            poll_budget_seconds=5,
        )
    }
    result = _run(
        tools[TEST_CASE_GENERATE_TOOL_NAME].handler(TestCaseGenerateArgs(requirementIds=["req-1", "req-2"]))
    )
    assert result["ok"] is True
    assert result["status"] == "partial"
    assert result["acknowledged"] is False
    ack_calls = [payload for action, payload in invoker.calls if action == "cases/ack-requirement-changes"]
    assert ack_calls == [{"requirementIds": ["req-1"], "projectVersionId": "pv-9"}]
    # partial 任务保留在页面上（不 discard），失败批次可重试。
    assert all(action != "ai/job-discard" for action, _ in invoker.calls)


def test_test_case_generate_groups_requirements_by_their_own_version() -> None:
    """全部版本模式跨版本勾选（版本范围挑选口径）：快照自带的项目版本优先，按版本分组各建
    一个任务（指令版本只兜底无版本的需求），逐组轮询收口后合并结果并按各组版本确认变更。"""
    invoker = FakeInvoker(default_results())
    invoker.set(
        "requirements/get",
        lambda action, payload: {
            "requirement": {
                "id": payload.get("id"),
                "code": "REQ-1",
                "title": "登录",
                "priority": "P1",
                "moduleName": "登录",
                "moduleId": "mod-1",
                "documentId": "doc-1",
                "documentName": "登录需求规格说明书",
                "docVersionId": "dver-1",
                "projectVersionId": "pv-old" if payload.get("id") == "req-2" else "pv-9",
            }
        },
    )
    running = {
        "ok": True,
        "job": {
            "id": "job-1",
            "status": "running",
            "applied": False,
            "appliedCount": 0,
            "applyError": "",
            "progress": {"requirementCount": 1, "batchCount": 1, "doneBatches": 0, "itemCount": 0},
        },
    }
    done_summary = {
        "ok": True,
        "job": {
            "id": "job-1",
            "status": "done",
            "applied": True,
            "appliedCount": 3,
            "applyError": "",
            "truncated": False,
            "progress": {"requirementCount": 1, "batchCount": 1, "doneBatches": 1, "itemCount": 3},
        },
    }
    full = {
        "ok": True,
        "job": {
            "id": "job-1",
            "status": "done",
            "applied": True,
            "appliedCount": 3,
            "applyError": "",
            "truncated": False,
            "items": [{"name": "登录成功", "module": "登录", "priority": "P1", "steps": [1]}],
            "warnings": [],
            "batches": [{"index": 0, "status": "done", "requirementIds": ["req-1"]}],
            "progress": {"requirementCount": 1, "batchCount": 1, "doneBatches": 1, "itemCount": 3},
        },
    }
    full_other = {
        "ok": True,
        "job": {
            "id": "job-2",
            "status": "done",
            "applied": True,
            "appliedCount": 3,
            "applyError": "",
            "truncated": False,
            "items": [{"name": "旧版本登录", "module": "登录", "priority": "P1", "steps": [1]}],
            "warnings": [],
            "batches": [{"index": 0, "status": "done", "requirementIds": ["req-2"]}],
            "progress": {"requirementCount": 1, "batchCount": 1, "doneBatches": 1, "itemCount": 3},
        },
    }
    # 调用序：create(pv-9) → create(pv-old) → 每拍两组各一次 summary（run×2、done×2）
    # → 收尾按组读全量（full×2）。
    invoker.set(
        "ai/job-create",
        [
            {"ok": True, "job": {"id": "job-1", "status": "running"}},
            {"ok": True, "job": {"id": "job-2", "status": "running"}},
        ],
    )
    invoker.set(
        "ai/job-get",
        [
            running,
            running,
            done_summary,
            done_summary,
            full,
            full_other,
        ],
    )
    deps = make_deps(invoker)
    tools = {
        t.name: t
        for t in build_test_case_tools(
            deps=deps,
            default_project_version=lambda t, p: "pv-9",
            poll_interval_seconds=0.01,
            poll_budget_seconds=5,
        )
    }
    result = _run(
        tools[TEST_CASE_GENERATE_TOOL_NAME].handler(TestCaseGenerateArgs(requirementIds=["req-1", "req-2"]))
    )
    assert result["ok"] is True
    assert result["projectVersions"] == ["pv-9", "pv-old"]
    assert result["appliedCount"] == 6
    assert [group["projectVersionId"] for group in result["groups"]] == ["pv-9", "pv-old"]
    assert [group["jobId"] for group in result["groups"]] == ["job-1", "job-2"]
    creates = [payload for action, payload in invoker.calls if action == "ai/job-create"]
    assert [(c["projectVersionId"], [r["id"] for r in c["requirements"]]) for c in creates] == [
        ("pv-9", ["req-1"]),
        ("pv-old", ["req-2"]),
    ]
    acks = [payload for action, payload in invoker.calls if action == "cases/ack-requirement-changes"]
    assert acks == [
        {"requirementIds": ["req-1"], "projectVersionId": "pv-9"},
        {"requirementIds": ["req-2"], "projectVersionId": "pv-old"},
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


def test_test_case_tool_spec_in_approval_catalog_and_platform_mcp(gateway_env: Any) -> None:
    by_name = {item["name"]: item for item in list_builtin_tool_metadata()}
    spec = by_name[TEST_CASE_GENERATE_TOOL_NAME]
    assert (spec["mode"], spec["approval"], spec["category"], spec["risk"]) == ("写", "always", "测试用例", "中风险")
    catalog = gateway_env.get_tool_approval_rules()
    listed = {item["name"]: item for item in catalog["builtinTools"]}
    assert listed[TEST_CASE_GENERATE_TOOL_NAME]["approval"] == "always"
    assert listed[TEST_CASE_GENERATE_TOOL_NAME]["category"] == "测试用例"
    assert get_platform_tool(TEST_CASE_GENERATE_TOOL_NAME) is not None
    assert TEST_CASE_GENERATE_TOOL_NAME in {t["name"] for t in gateway_env.platform_tools()}
    # 生成 / 修改是写工具（默认策略「写操作需审批」下判定为 ASK），查看与任务轮询是读工具。
    assert TEST_CASE_WRITE_TOOL_NAMES == {TEST_CASE_GENERATE_TOOL_NAME, TEST_CASE_UPDATE_TOOL_NAME}
    assert TEST_CASE_READ_TOOL_NAMES == {
        TEST_CASE_LIST_TOOL_NAME,
        TEST_CASE_GET_TOOL_NAME,
        TEST_CASE_JOB_GET_TOOL_NAME,
    }
    assert TEST_CASE_TOOL_NAMES == TEST_CASE_WRITE_TOOL_NAMES | TEST_CASE_READ_TOOL_NAMES
    for name in (TEST_CASE_LIST_TOOL_NAME, TEST_CASE_GET_TOOL_NAME, TEST_CASE_JOB_GET_TOOL_NAME):
        assert (by_name[name]["mode"], by_name[name]["approval"], by_name[name]["category"]) == ("读", "never", "测试用例")
        assert get_platform_tool(name) is not None
    assert (by_name[TEST_CASE_UPDATE_TOOL_NAME]["mode"], by_name[TEST_CASE_UPDATE_TOOL_NAME]["approval"]) == ("写", "always")
    assert listed[TEST_CASE_UPDATE_TOOL_NAME]["approval"] == "always"
    assert get_platform_tool(TEST_CASE_UPDATE_TOOL_NAME) is not None


def _conversation_tools(invoker: FakeInvoker) -> dict[str, Any]:
    deps = make_deps(invoker)
    return {
        t.name: t
        for t in build_test_case_tools(deps=deps, default_project_version=lambda t, p: "pv-9")
    }


def test_test_case_list_passes_filters_and_summarizes() -> None:
    invoker = FakeInvoker(
        {
            "cases/tool-list": {
                "ok": True,
                "items": [
                    {
                        "id": "c-1",
                        "code": "TC-0001",
                        "title": "登录成功",
                        "module": "登录",
                        "priority": "P1",
                        "status": "pending",
                        "stepsCount": 3,
                        "requirements": ["REQ-0001"],
                    }
                ],
                "total": 1,
                "page": 1,
                "pageSize": 20,
            }
        }
    )
    tools = _conversation_tools(invoker)
    result = _run(
        tools[TEST_CASE_LIST_TOOL_NAME].handler(
            TestCaseListArgs(keyword="登录", priority="P1", status="pending", pageSize=20)
        )
    )
    assert result["ok"] is True
    assert result["projectVersionId"] == "pv-9"  # 省略版本时取默认版本
    assert result["total"] == 1 and result["returned"] == 1
    assert result["items"][0]["code"] == "TC-0001"
    assert "test_case_get" in result["hint"]
    payload = invoker.calls[0][1]
    assert invoker.calls[0][0] == "cases/tool-list"
    assert payload["keyword"] == "登录" and payload["priority"] == "P1" and payload["status"] == "pending"
    assert payload["projectVersionId"] == "pv-9" and payload["pageSize"] == 20


def test_test_case_get_requires_reference_and_returns_case() -> None:
    invoker = FakeInvoker(
        {"cases/tool-get": {"ok": True, "case": {"id": "c-1", "code": "TC-0001", "title": "登录成功", "steps": []}}}
    )
    tools = _conversation_tools(invoker)
    missing = _run(tools[TEST_CASE_GET_TOOL_NAME].handler(TestCaseGetArgs()))
    assert missing["ok"] is False and missing["code"] == "invalid_input"
    result = _run(tools[TEST_CASE_GET_TOOL_NAME].handler(TestCaseGetArgs(caseCode="TC-0001")))
    assert result["ok"] is True and result["case"]["code"] == "TC-0001"
    assert invoker.calls[-1][0] == "cases/tool-get"
    assert invoker.calls[-1][1] == {"caseId": None, "caseCode": "TC-0001"}


def test_test_case_update_passes_fields_and_reports_saved_case() -> None:
    invoker = FakeInvoker(
        {
            # requirementCode 先经需求插件解析成 ID（任务外插件只认 requirementId）。
            "requirements/get": {"requirement": {"id": "req-9", "code": "REQ-0001", "title": "登录"}},
            "cases/tool-update": {
                "ok": True,
                "updated": True,
                "duplicate": False,
                "item": {"id": "c-1", "code": "TC-0001", "title": "登录成功（含锁定分支）"},
            },
        }
    )
    tools = _conversation_tools(invoker)
    result = _run(
        tools[TEST_CASE_UPDATE_TOOL_NAME].handler(
            TestCaseUpdateArgs(
                caseCode="TC-0001",
                title="登录成功（含锁定分支）",
                priority="P0",
                steps=[TestCaseStepArgs(action="输入正确账号", expected="进入首页")],
                requirementCode="REQ-0001",
            )
        )
    )
    assert result["ok"] is True and result["updated"] is True and result["duplicate"] is False
    assert "TC-0001" in result["message"]
    assert [action for action, _ in invoker.calls] == ["requirements/get", "cases/tool-update"]
    assert invoker.calls[0][1] == {"id": None, "code": "REQ-0001"}
    payload = invoker.calls[1][1]
    assert payload["caseId"] is None and payload["caseCode"] == "TC-0001"
    assert payload["title"] == "登录成功（含锁定分支）" and payload["priority"] == "P0"
    assert payload["steps"] == [{"action": "输入正确账号", "expected": "进入首页"}]
    # 编号已在工具侧解析成 ID，并随解析出的快照一起传给插件（新关联不存空引用）。
    assert payload["requirementId"] == "req-9"
    assert payload["requirementRef"] == {"id": "req-9", "code": "REQ-0001", "title": "登录"}
    assert "requirementCode" not in payload


def test_test_case_update_requirement_id_is_validated_against_the_requirements_plugin() -> None:
    invoker = FakeInvoker(
        # 幻觉 ID：需求插件查不到这个 id（返回空）→ 工具侧可读报错，不触达插件写路由。
        {"requirements/get": {"requirement": {}}}
    )
    tools = _conversation_tools(invoker)
    result = _run(
        tools[TEST_CASE_UPDATE_TOOL_NAME].handler(
            TestCaseUpdateArgs(caseCode="TC-0001", requirementId="req-hallucinated")
        )
    )
    assert result["ok"] is False and result["code"] == "requirement_not_found"
    assert "req-hallucinated" in result["message"]
    assert invoker.calls[0][0] == "requirements/get"
    assert invoker.calls[0][1] == {"id": "req-hallucinated", "code": None}
    assert len(invoker.calls) == 1

    # 查到了但 id 对不上同样拒绝：可见性过滤 / 解析歧义不静默放行。
    invoker2 = FakeInvoker(
        {"requirements/get": {"requirement": {"id": "req-other", "code": "REQ-0002", "title": "其它"}}}
    )
    tools2 = _conversation_tools(invoker2)
    mismatched = _run(
        tools2[TEST_CASE_UPDATE_TOOL_NAME].handler(
            TestCaseUpdateArgs(caseCode="TC-0001", requirementId="req-hallucinated")
        )
    )
    assert mismatched["ok"] is False and mismatched["code"] == "requirement_not_found"
    assert all(action != "cases/tool-update" for action, _ in invoker2.calls)


def test_test_case_update_unknown_requirement_code_fails_before_plugin() -> None:
    invoker = FakeInvoker({"requirements/get": {"requirement": {}}})
    tools = _conversation_tools(invoker)
    result = _run(
        tools[TEST_CASE_UPDATE_TOOL_NAME].handler(
            TestCaseUpdateArgs(caseCode="TC-0001", requirementCode="REQ-404")
        )
    )
    assert result["ok"] is False and result["code"] == "requirement_not_found"
    assert "REQ-404" in result["message"]
    assert [action for action, _ in invoker.calls] == ["requirements/get"]


def test_test_case_update_rejects_oversized_fields_without_plugin_call() -> None:
    invoker = FakeInvoker({})
    tools = _conversation_tools(invoker)
    long_title = "标" * 250
    result = _run(
        tools[TEST_CASE_UPDATE_TOOL_NAME].handler(TestCaseUpdateArgs(caseCode="TC-0001", title=long_title))
    )
    assert result["ok"] is False and result["code"] == "invalid_input"
    # 报错带真实字数（WHTEST-1770），不是恒为上限 +1。
    assert "200" in result["message"] and "250" in result["message"]
    assert invoker.calls == []  # 超长输入在工具侧拦截，不触达插件


def test_test_case_update_duplicate_reports_existing_case_without_write() -> None:
    invoker = FakeInvoker(
        {
            "cases/tool-update": {
                "ok": True,
                "updated": False,
                "duplicate": True,
                "case": {"id": "c-2", "code": "TC-0002", "title": "密码错误提示"},
            }
        }
    )
    tools = _conversation_tools(invoker)
    result = _run(
        tools[TEST_CASE_UPDATE_TOOL_NAME].handler(
            TestCaseUpdateArgs(caseId="c-1", title="密码错误提示")
        )
    )
    assert result["ok"] is True and result["updated"] is False and result["duplicate"] is True
    assert result["case"]["code"] == "TC-0002"
    assert "TC-0002" in result["message"]


def test_test_case_update_rejects_missing_reference_and_empty_changes() -> None:
    invoker = FakeInvoker({})
    tools = _conversation_tools(invoker)
    no_ref = _run(tools[TEST_CASE_UPDATE_TOOL_NAME].handler(TestCaseUpdateArgs(title="新标题")))
    assert no_ref["ok"] is False and no_ref["code"] == "invalid_input"
    no_fields = _run(tools[TEST_CASE_UPDATE_TOOL_NAME].handler(TestCaseUpdateArgs(caseCode="TC-0001")))
    assert no_fields["ok"] is False and no_fields["code"] == "nothing_to_update"
    empty_steps = _run(
        tools[TEST_CASE_UPDATE_TOOL_NAME].handler(TestCaseUpdateArgs(caseCode="TC-0001", steps=[]))
    )
    assert empty_steps["ok"] is False and empty_steps["code"] == "invalid_input"
    assert invoker.calls == []  # 校验失败不触达插件



# ---------- 远程 MCP 通道：异步句柄 + job_get 轮询（外部 agent 经 /api/v1/mcp） ----------


def test_test_case_generate_mcp_channel_returns_job_handle_without_polling() -> None:
    """远程通道上生成立即返回任务句柄：建任务 + notify 后不再轮询，等待交调用方 job_get。"""
    invoker = FakeInvoker(default_results())
    notifies: list[str] = []

    def notify(plugin_id, action, payload, result, *, tenant_id, user_id, project_id):
        notifies.append(action)

    deps = make_deps(invoker, notify=notify)
    tools = {
        t.name: t
        for t in build_test_case_tools(
            deps=deps,
            default_project_version=lambda t, p: "pv-9",
            poll_interval_seconds=0.01,
            poll_budget_seconds=5,
        )
    }
    with platform_mcp_call_channel():
        result = _run(
            tools[TEST_CASE_GENERATE_TOOL_NAME].handler(
                TestCaseGenerateArgs(requirementIds=["req-1", "req-2"])
            )
        )
    assert result["ok"] is True and result["accepted"] is True
    assert result["jobs"] == [{"projectVersionId": "pv-9", "jobId": "job-1"}]
    # 单版本组保持顶层形状
    assert result["projectVersionId"] == "pv-9" and result["jobId"] == "job-1"
    assert "wharttest__test_case_job_get" in result["message"]
    # 只建任务 + notify 认领，没有任何轮询 / 收尾动作触达插件
    actions = [action for action, _ in invoker.calls]
    assert actions == ["requirements/get", "requirements/get", "requirements/source-text", "ai/job-create"]
    assert notifies == ["ai/job-create"]
    # AI 任务尚未轮询兜底：不做 job-discard / ack
    assert all(action not in {"ai/job-get", "ai/job-discard"} for action in actions)


def test_test_case_generate_process_channel_still_blocks_to_terminal() -> None:
    """进程内通道（默认）保持既有阻塞语义：轮询到终态并收尾，句柄路径只属于 MCP 通道。"""
    invoker = FakeInvoker(default_results())
    deps = make_deps(invoker)
    tools = {
        t.name: t
        for t in build_test_case_tools(
            deps=deps,
            default_project_version=lambda t, p: "pv-9",
            poll_interval_seconds=0.01,
            poll_budget_seconds=5,
        )
    }
    result = _run(
        tools[TEST_CASE_GENERATE_TOOL_NAME].handler(TestCaseGenerateArgs(requirementIds=["req-1"]))
    )
    assert result["ok"] is True and result["appliedCount"] == 3
    assert "accepted" not in result


def test_test_case_job_get_running_returns_progress() -> None:
    invoker = FakeInvoker(
        {
            "ai/job-get": {
                "ok": True,
                "job": {
                    "id": "job-1",
                    "status": "running",
                    "applied": False,
                    "appliedCount": 1,
                    "applyError": "",
                    "progress": {"requirementCount": 4, "batchCount": 2, "doneBatches": 1, "itemCount": 1},
                },
            }
        }
    )
    tools = _conversation_tools(invoker)
    result = _run(
        tools[TEST_CASE_JOB_GET_TOOL_NAME].handler(
            TestCaseJobGetArgs(jobId="job-1", projectVersionId="pv-9")
        )
    )
    assert result["ok"] is True and result["running"] is True
    assert result["jobId"] == "job-1" and result["appliedCount"] == 1
    assert result["progress"]["doneBatches"] == 1
    assert "wharttest__test_case_job_get" in result["message"]
    assert invoker.calls == [("ai/job-get", {"projectVersionId": "pv-9", "jobId": "job-1"})]


def test_test_case_job_get_terminal_settles_and_discards() -> None:
    done_summary = {
        "ok": True,
        "job": {
            "id": "job-1",
            "status": "done",
            "applied": True,
            "appliedCount": 3,
            "applyError": "",
            "truncated": False,
            "progress": {"requirementCount": 2, "batchCount": 1, "doneBatches": 1, "itemCount": 3},
        },
    }
    full = {
        "ok": True,
        "job": {
            "id": "job-1",
            "status": "done",
            "applied": True,
            "appliedCount": 3,
            "applyError": "",
            "truncated": False,
            "items": [
                {"name": "登录成功", "module": "登录", "priority": "P1", "steps": [1, 2]},
                {"name": "密码错误提示", "module": "登录", "priority": "P2", "steps": [1]},
                {"name": "账号锁定", "module": "登录", "priority": "P1", "steps": [1]},
            ],
            "warnings": ["duplicates:1"],
            "batches": [{"index": 0, "status": "done", "requirementIds": ["req-1", "req-2"]}],
            "progress": {"requirementCount": 2, "batchCount": 1, "doneBatches": 1, "itemCount": 3},
        },
    }
    invoker = FakeInvoker(default_results())
    # 第一次读取即终态（摘要视图）；settle 内部再读一次全量视图，随后按收尾契约清标记并丢弃。
    invoker.set("ai/job-get", [done_summary, full])
    tools = _conversation_tools(invoker)
    result = _run(
        tools[TEST_CASE_JOB_GET_TOOL_NAME].handler(
            TestCaseJobGetArgs(jobId="job-1", projectVersionId="pv-9")
        )
    )
    assert result["ok"] is True
    assert result["status"] == "done"
    assert [c["name"] for c in result["cases"]] == ["登录成功", "密码错误提示", "账号锁定"]
    assert result["discarded"] is True
    assert result["acknowledged"] is True
    actions = [action for action, _ in invoker.calls]
    assert actions.count("ai/job-get") == 2
    assert "cases/ack-requirement-changes" in actions and "requirements/ack-changes" in actions
    assert actions[-1] == "ai/job-discard"


def test_test_case_job_get_missing_job_returns_readable_error() -> None:
    invoker = FakeInvoker({"ai/job-get": {"ok": True, "job": None}})
    tools = _conversation_tools(invoker)
    result = _run(
        tools[TEST_CASE_JOB_GET_TOOL_NAME].handler(
            TestCaseJobGetArgs(jobId="job-gone", projectVersionId="pv-9")
        )
    )
    assert result["ok"] is False and result["code"] == "job_not_found"
    assert "job-gone" in result["message"]
    assert "wharttest__test_case_list" in result["message"]  # 指出可核对的替代入口


def test_test_case_job_get_requires_version_when_project_has_none() -> None:
    invoker = FakeInvoker({})
    deps = DomainDeps(
        resolve_project_context=lambda requested=None: ("t-1", "p-1", "演示项目"),
        invoke_plugin_action=invoker,
        one_shot_factory=None,
        current_user_id=lambda: "u-alice",
    )
    tools = {
        t.name: t
        for t in build_test_case_tools(deps=deps)  # 不注入 default_project_version
    }
    result = _run(
        tools[TEST_CASE_JOB_GET_TOOL_NAME].handler(TestCaseJobGetArgs(jobId="job-1"))
    )
    assert result["ok"] is False and result["code"] == "version_required"
    assert "projectVersionId" in result["message"]
    assert invoker.calls == []  # 版本缺失在工具侧拦截，不触达插件
