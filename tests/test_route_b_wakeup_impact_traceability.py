"""Route B regression tests:
- B1: Read-only project changeset & commit-changes tools, requirement_code_compare detail output,
      and traceability_matrix requirementCodes filtering + orphan asset audit.
- B2: Configurable proactive wakeup execution modes (readonly / analyze / controlled_exec)
      with fail-closed validation, strict tool allowlisting, and execution constraints.
- B3: Built-in traceability backfill SOP template (`builtin-traceability-backfill`).
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from wharttest_ai.domain_plugin_common import DomainDeps
from wharttest_ai.project_setup_tools import (
    PROJECT_COMMIT_CHANGES_TOOL_NAME,
    PROJECT_VERSION_CHANGESET_TOOL_NAME,
    build_project_setup_tools,
)
from wharttest_ai.requirement_tools import build_requirement_tools
from wharttest_ai.traceability_tools import build_traceability_tools
from wharttest_ai.wakeup_tools import WakeupUpsertInput, build_wakeup_tools
from wharttest_contracts import ServiceError
from wharttest_server.proactive_runtime import ChatEventHub, ProactiveWakeupRunner
from wharttest_services.sops import (
    BUILTIN_SOP_IDS,
    BUILTIN_TRACEABILITY_BACKFILL_SOP_ID,
    CoreSopService,
    get_builtin_sop_record,
)
from wharttest_services.wakeups.service import CoreAgentWakeupService


# ---------------------------------------------------------------------------
# Pillar B1: Changeset / Commit Changes / Code Compare Detail / Traceability
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_project_changeset_and_commit_changes_tools() -> None:
    async def _fetch_changeset(pid: str | None, vid: str | None, base_id: str | None) -> dict[str, Any]:
        return {
            "projectId": pid or "p-1",
            "versionId": vid or "v-2",
            "versionName": "v1.2",
            "baselineVersionId": base_id or "v-1",
            "baselineVersionName": "v1.1",
            "status": "ready",
            "truncated": False,
            "commits": [
                {
                    "repoId": "repo-api",
                    "repoName": "backend-api",
                    "sha": "a" * 40,
                    "summary": "feat(order): support refund status",
                    "committedAt": "2026-12-23T01:00:00Z",
                },
                {
                    "repoId": "repo-web",
                    "repoName": "frontend-web",
                    "sha": "b" * 40,
                    "summary": "ui: render refund tag",
                    "committedAt": "2026-12-23T01:05:00Z",
                },
            ],
            "files": [
                {"repoId": "repo-api", "repoName": "backend-api", "path": "src/orders/refund.py", "status": "modified"},
                {"repoId": "repo-web", "repoName": "frontend-web", "path": "src/pages/Order.tsx", "status": "modified"},
            ],
        }

    async def _fetch_commit_changes(pid: str | None, repo_id: str, sha: str) -> dict[str, Any]:
        return {
            "projectId": pid or "p-1",
            "repoId": repo_id,
            "sha": sha,
            "filesTotal": 2,
            "truncated": False,
            "files": [
                {
                    "path": "src/orders/refund.py",
                    "status": "modified",
                    "binary": False,
                    "additions": 12,
                    "deletions": 2,
                    "patch": "@@ -1,2 +1,4 @@\n-status = 'open'\n+status = 'refunded'\n",
                },
                {
                    "path": "assets/icon.png",
                    "status": "added",
                    "binary": True,
                    "beforeSize": 0,
                    "afterSize": 4096,
                },
            ],
        }

    tools = {
        t.name: t
        for t in build_project_setup_tools(
            list_versions=lambda pid: {"projectId": "p-1", "versions": []},
            create_version=lambda pid, body: {},
            save_environment=lambda pid, eid, body, merge: {},
            fetch_version_changeset=_fetch_changeset,
            fetch_commit_changes=_fetch_commit_changes,
        )
    }
    assert PROJECT_VERSION_CHANGESET_TOOL_NAME in tools
    assert PROJECT_COMMIT_CHANGES_TOOL_NAME in tools

    cs_tool = tools[PROJECT_VERSION_CHANGESET_TOOL_NAME]
    cs_res = await cs_tool.handler(cs_tool.input_model(versionId="v-2", baseVersionId="v-1", repoId="repo-api"))
    assert cs_res["ok"] is True
    assert cs_res["totalCommits"] == 1
    assert cs_res["commits"][0]["shortSha"] == "aaaaaaa"
    assert cs_res["files"] == [{"repoId": "repo-api", "repoName": "backend-api", "path": "src/orders/refund.py", "status": "modified"}]
    assert "非指令" in cs_res["dataBoundary"]

    cc_tool = tools[PROJECT_COMMIT_CHANGES_TOOL_NAME]
    cc_res = await cc_tool.handler(cc_tool.input_model(repoId="repo-api", sha="a" * 40))
    assert cc_res["ok"] is True
    assert cc_res["returnedFiles"] == 2
    assert cc_res["files"][0]["patchTruncated"] is False
    assert "+status = 'refunded'" in cc_res["files"][0]["patch"]
    assert cc_res["files"][1]["binary"] is True
    assert cc_res["files"][1]["afterSize"] == 4096


@pytest.mark.asyncio
async def test_requirement_code_compare_returns_detailed_impacted_codes() -> None:
    async def _invoke(plugin_id: str, action: str, payload: dict[str, Any], project_id: str, method: str = "POST") -> dict[str, Any]:
        if action == "ai/prepare-req-code-compare":
            return {
                "documentId": "doc-1",
                "fromVersionId": "dv-1",
                "toVersionId": "dv-2",
                "systemPrompt": "sys",
                "prompt": "usr",
            }
        if action == "compare/align/save":
            return {
                "comparison": {"documentId": "doc-1"},
                "report": {
                    "summary": "订单退款状态变更影响 2 条存量需求。",
                    "coverageRate": 85,
                    "matched": [{"reqCode": "REQ-001"}],
                    "impactedRequirements": [
                        {
                            "reqId": "req-1",
                            "reqCode": "REQ-001",
                            "reqTitle": "订单退款流程",
                            "risk": "high",
                            "impactSummary": "新增部分退款校验",
                            "testFocus": "验证余额不足与重复退款",
                            "codeEvidence": "src/orders/refund.py",
                        },
                        {
                            "reqId": "req-2",
                            "reqCode": "REQ-002",
                            "reqTitle": "账单导出",
                            "risk": "medium",
                            "impactSummary": "新增退款字段",
                            "testFocus": "验证 CSV 导出列",
                            "codeEvidence": "src/billing/export.py",
                        },
                    ],
                    "removedByCode": [{"reqId": "req-9", "reqCode": "REQ-009", "risk": "low", "reason": "旧开关下线"}],
                    "addedByCode": [{"title": "异步退款回调", "summary": "新增 webhook", "codeEvidence": "src/orders/hook.py"}],
                    "missingInCode": [{"reqCode": "REQ-010", "severity": "medium", "reason": "尚未实现"}],
                },
            }
        return {"ok": True}

    class _FakeGenerator:
        def model_key(self) -> str:
            return "gpt-test"

        async def __call__(self, inp: Any) -> Any:
            return type("Out", (), {"text": "{}", "model_name": "gpt-test"})()

    async def _one_shot_factory(tenant_id: str, project_id: str) -> _FakeGenerator:
        return _FakeGenerator()

    deps = DomainDeps(
        resolve_project_context=lambda pid: ("t-1", pid or "p-1", "Demo"),
        invoke_plugin_action=_invoke,
        one_shot_factory=_one_shot_factory,
    )
    tools = {t.name: t for t in build_requirement_tools(deps=deps)}
    cmp_tool = tools["wharttest__requirement_code_compare"]
    res = await cmp_tool.handler(cmp_tool.input_model(mode="incremental", documentId="doc-1"))
    assert res["ok"] is True
    assert res["impactedCount"] == 2
    assert res["impactedRequirementIds"] == ["req-1", "req-2"]
    assert res["impactedReqCodes"] == ["REQ-001", "REQ-002"]
    assert res["impactedRequirements"][0]["testFocus"] == "验证余额不足与重复退款"
    assert res["removedByCode"][0]["reqCode"] == "REQ-009"
    assert res["addedByCode"][0]["title"] == "异步退款回调"
    assert res["missingInCode"][0]["reqCode"] == "REQ-010"


@pytest.mark.asyncio
async def test_traceability_matrix_filters_by_req_codes_and_audits_orphans() -> None:
    async def _invoke(plugin_id: str, action: str, payload: dict[str, Any], project_id: str, method: str = "POST") -> dict[str, Any]:
        if plugin_id == "com.wharttest.requirements" and action == "requirements/list":
            return {
                "items": [
                    {"id": "req-1", "code": "REQ-001", "title": "订单退款", "priority": "P0"},
                    {"id": "req-2", "code": "REQ-002", "title": "用户登录", "priority": "P1"},
                ]
            }
        if plugin_id == "com.wharttest.test-cases" and action == "cases/list-by-requirements":
            return {
                "byRequirement": {
                    "req-1": {"cases": [{"id": "tc-1", "code": "TC-001", "title": "退款正常流", "priority": "P0", "status": "approved"}]}
                }
            }
        if plugin_id == "com.wharttest.test-cases" and action == "cases/list":
            return {
                "items": [
                    {"id": "tc-1", "code": "TC-001", "title": "退款正常流", "requirements": [{"id": "req-1"}]},
                    {"id": "tc-orphan", "code": "TC-999", "title": "存量未挂需求用例", "module": "订单", "priority": "P2", "requirements": []},
                ]
            }
        if plugin_id == "com.wharttest.api-testing" and action == "tests/list":
            return {
                "items": [
                    {"id": "api-1", "name": "发起退款", "method": "POST", "path": "/api/refund", "testCase": {"id": "tc-1"}},
                    {"id": "api-orphan", "name": "健康检查", "method": "GET", "path": "/api/health"},
                ]
            }
        if plugin_id == "com.wharttest.api-testing" and action == "scenarios/list":
            return {
                "items": [
                    {"id": "sc-orphan", "code": "SC-009", "name": "孤儿场景"},
                ]
            }
        if plugin_id == "com.wharttest.api-testing" and action == "runs/list":
            return {"items": []}
        if plugin_id == "com.wharttest.ui-automation" and action == "cases/list":
            return {
                "items": [
                    {"id": "ui-1", "code": "UI-001", "name": "退款页提单", "requirements": [{"id": "req-1"}]},
                    {"id": "ui-orphan", "code": "UI-099", "name": "孤儿页面巡检", "requirements": []},
                ]
            }
        if plugin_id == "com.wharttest.ui-automation" and action == "runs/list":
            return {"items": []}
        return {"items": []}

    async def _unused_factory(tenant_id: str, project_id: str) -> Any:
        raise AssertionError("not used")

    deps = DomainDeps(
        resolve_project_context=lambda pid: ("t-1", "p-1", "Demo"),
        invoke_plugin_action=_invoke,
        one_shot_factory=_unused_factory,
    )
    tool = build_traceability_tools(deps=deps)[0]
    res = await tool.handler(
        tool.input_model(requirementCodes=["req-001"], includeOrphans=True)
    )
    assert res["ok"] is True
    assert len(res["rows"]) == 1
    assert res["rows"][0]["code"] == "REQ-001"
    assert res["rows"][0]["apiItems"][0]["id"] == "api-1"
    assert res["rows"][0]["uiCases"][0]["id"] == "ui-1"
    assert res["summary"]["orphanCounts"] == {
        "testCasesWithoutRequirement": 1,
        "apiItemsWithoutTestCase": 1,
        "scenariosWithoutTestCase": 1,
        "uiCasesWithoutRequirement": 1,
    }
    assert res["orphans"]["testCasesWithoutRequirement"][0]["code"] == "TC-999"
    assert res["orphans"]["apiItemsWithoutTestCase"][0]["id"] == "api-orphan"
    assert res["orphans"]["scenariosWithoutTestCase"][0]["id"] == "sc-orphan"
    assert res["orphans"]["uiCasesWithoutRequirement"][0]["code"] == "UI-099"


# ---------------------------------------------------------------------------
# Pillar B2: Configurable Proactive Wakeup Execution Policy
# ---------------------------------------------------------------------------


def test_wakeup_service_execution_mode_validation_and_persistence() -> None:
    svc = CoreAgentWakeupService()

    # Default is readonly
    w_ro = svc.create_wakeup(
        tenant_id="t-1",
        user_id="u-1",
        name="每日巡检",
        trigger_type="cron",
        cron_expr="0 9 * * *",
        prompt="巡检",
    )
    assert w_ro["executionMode"] == "readonly"
    assert w_ro["allowedExecTools"] == []

    # Invalid executionMode -> 400
    with pytest.raises(ServiceError) as exc_mode:
        svc.create_wakeup(
            tenant_id="t-1",
            user_id="u-1",
            name="非法模式",
            trigger_type="repo_sync",
            prompt="test",
            execution_mode="superuser",
        )
    assert exc_mode.value.code == "invalid_execution_mode"

    # controlled_exec requires bound project
    with pytest.raises(ServiceError) as exc_proj:
        svc.create_wakeup(
            tenant_id="t-1",
            user_id="u-1",
            name="缺项目",
            trigger_type="repo_sync",
            prompt="test",
            execution_mode="controlled_exec",
            allowed_exec_tools=["api_run"],
        )
    assert exc_proj.value.code == "wakeup_project_required"

    # controlled_exec requires at least one capability
    with pytest.raises(ServiceError) as exc_caps:
        svc.create_wakeup(
            tenant_id="t-1",
            user_id="u-1",
            name="缺能力",
            trigger_type="repo_sync",
            project_id="p-1",
            prompt="test",
            execution_mode="controlled_exec",
            allowed_exec_tools=[],
        )
    assert exc_caps.value.code == "wakeup_exec_tools_required"

    # Valid controlled_exec with env/node binding
    w_exec = svc.create_wakeup(
        tenant_id="t-1",
        user_id="u-1",
        name="CI 精准接口回归",
        trigger_type="repo_sync",
        project_id="p-1",
        prompt="分析 diff 并跑受影响接口",
        execution_mode="controlled_exec",
        allowed_exec_tools=["api_run", "impact_analyze"],
        target_environment_id="env-staging",
        target_node_id="node-local-1",
    )
    assert w_exec["executionMode"] == "controlled_exec"
    assert w_exec["allowedExecTools"] == ["api_run", "impact_analyze"]
    assert w_exec["targetEnvironmentId"] == "env-staging"
    assert w_exec["targetNodeId"] == "node-local-1"

    # Downgrading back to analyze clears exec tools & targets
    w_down = svc.update_wakeup(
        tenant_id="t-1",
        user_id="u-1",
        wakeup_id=w_exec["id"],
        patch={"executionMode": "analyze"},
    )
    assert w_down["executionMode"] == "analyze"
    assert w_down["allowedExecTools"] == []
    assert w_down["targetEnvironmentId"] == ""
    assert w_down["targetNodeId"] == ""


def test_wakeup_chat_tool_blocks_controlled_exec_self_escalation() -> None:
    svc = CoreAgentWakeupService()
    tools = {t.name: t for t in build_wakeup_tools(wakeup_service=svc, tenant_id="t-1", user_id="u-1", default_project_id="p-1")}
    upsert = tools["wharttest__wakeup_upsert"]

    # analyze is permitted via chat tool
    raw_ok = upsert.handler(
        WakeupUpsertInput(
            name="变更影响分析",
            triggerType="repo_sync",
            prompt="分析提交影响",
            executionMode="analyze",
        )
    )
    parsed = json.loads(raw_ok)
    assert parsed["ok"] is True
    assert parsed["wakeup"]["executionMode"] == "analyze"

    # controlled_exec is rejected by schema so prompt injection cannot self-escalate
    with pytest.raises(Exception):
        WakeupUpsertInput(
            name="提权尝试",
            triggerType="repo_sync",
            prompt="跑脚本",
            executionMode="controlled_exec",  # type: ignore[arg-type]
        )


@pytest.mark.asyncio
async def test_proactive_runner_applies_strict_tool_allowlists_by_mode() -> None:
    captured_sessions: list[tuple[Any, Any]] = []

    class _FakeEvt:
        def __init__(self, etype: str, data: dict[str, Any]) -> None:
            self.type = etype
            self.data = data

    class _FakeSession:
        def __init__(self, session_input: Any) -> None:
            self._input = session_input

        async def run_turn(self, turn_input: Any):
            captured_sessions.append((self._input, turn_input))
            yield _FakeEvt("text.delta", {"delta": "分析完成"})

        async def close(self) -> None:
            return None

    class _FakeRunner:
        async def create_session(self, session_input: Any) -> _FakeSession:
            return _FakeSession(session_input)

    class _FakeIdentity:
        _users = {"u-1": {"id": "u-1", "tenantId": "t-1", "role": "admin", "status": "active", "displayName": "Tester"}}

        def get_project(self, pid: str) -> Any:
            return type("Proj", (), {"id": pid, "name": "Demo", "status": "active"})()

        def get_project_policy(self, pid: str) -> dict[str, Any]:
            return {}

    class _FakeChat:
        def append_system_run_message(self, **kwargs: Any) -> tuple[dict[str, Any], dict[str, Any]]:
            return ({"id": "sess-1", "unreadCount": 1}, {"id": "msg-1", "content": kwargs["content"]})

    class _FakeMemory:
        async def get_auto_memory_async(self, tid: str, uid: str) -> bool:
            return True

        async def get_main_prompt_async(self, tid: str, uid: str) -> dict[str, Any]:
            return {}

    class _FakeProjectConfig:
        async def list_project_models_runtime(self, tid: str, pid: str) -> list[dict[str, Any]]:
            return []

        async def list_repos(self, tid: str, pid: str) -> list[dict[str, Any]]:
            return []

        async def list_versions(self, tid: str, pid: str) -> list[dict[str, Any]]:
            return []

    class _FakeGateway:
        def resolve_module_model(self, module: str, model_id: str | None = None, **kwargs: Any) -> dict[str, Any]:
            return {"name": "mock-llm", "modelId": "mock-1", "baseUrl": "https://llm.local"}

    class _FakeNotifications:
        async def submit_event_async(self, event: Any) -> None:
            return None

    wakeup_svc = CoreAgentWakeupService()

    class _FakeCore:
        agent_wakeups = wakeup_svc
        identity = _FakeIdentity()
        chat = _FakeChat()
        agent_memory = _FakeMemory()
        project_config = _FakeProjectConfig()
        ai_gateway = _FakeGateway()
        notifications = _FakeNotifications()

    class _FakeRt:
        core = _FakeCore()
        agent_runner = _FakeRunner()
        persistence = type("P", (), {"memory_only": True})()

        def allowed(self, perm: str) -> bool:
            return True

        async def persist_state_async(self, only: str | None = None) -> None:
            return None

    runner = ProactiveWakeupRunner(_FakeRt(), ChatEventHub())  # type: ignore[arg-type]

    # 1. analyze mode
    w_analyze = wakeup_svc.create_wakeup(
        tenant_id="t-1",
        user_id="u-1",
        name="只读变更分析",
        trigger_type="repo_sync",
        project_id="p-1",
        prompt="分析本次提交影响",
        execution_mode="analyze",
    )
    res_a = await runner.execute_wakeup_async(w_analyze, trigger_source="repo_sync:webhook")
    assert res_a["status"] == "succeeded"
    sess_a, _turn_a = captured_sessions[-1]
    assert sess_a.metadata["restrictTools"] is True
    assert sess_a.metadata["wakeupExecutionMode"] == "analyze"
    assert "只读分析档" in sess_a.metadata["systemPrompt"]
    assert "autoApprovedTools" not in sess_a.metadata
    assert "wharttest__project_version_changeset" in sess_a.mcp_tools
    assert "wharttest__project_commit_changes" in sess_a.mcp_tools
    assert "wharttest__traceability_matrix" in sess_a.mcp_tools
    assert "wharttest__plugin_com_wharttest_api_testing__run_cases" not in sess_a.mcp_tools

    # 2. controlled_exec mode with api_run only + bound env/node
    w_exec = wakeup_svc.create_wakeup(
        tenant_id="t-1",
        user_id="u-1",
        name="受控接口回归",
        trigger_type="repo_sync",
        project_id="p-1",
        prompt="分析影响并跑接口回归",
        execution_mode="controlled_exec",
        allowed_exec_tools=["api_run"],
        target_environment_id="env-1",
        target_node_id="node-1",
    )
    res_e = await runner.execute_wakeup_async(w_exec, trigger_source="repo_sync:webhook")
    assert res_e["status"] == "succeeded"
    sess_e, turn_e = captured_sessions[-1]
    assert sess_e.metadata["restrictTools"] is True
    assert sess_e.metadata["wakeupExecutionMode"] == "controlled_exec"
    assert "受控回归执行档" in sess_e.metadata["systemPrompt"]
    assert "wharttest__plugin_com_wharttest_api_testing__run_cases" in sess_e.mcp_tools
    assert "wharttest__plugin_com_wharttest_api_testing__run_cases" in sess_e.metadata["autoApprovedTools"]
    assert "wharttest__ui_run_start" not in sess_e.mcp_tools
    assert "wharttest__wakeup_upsert" not in sess_e.mcp_tools
    assert "<execution_constraints>" in turn_e.prompt
    assert "env-1" in turn_e.prompt and "node-1" in turn_e.prompt


# ---------------------------------------------------------------------------
# Pillar B3: Built-in Traceability Backfill SOP
# ---------------------------------------------------------------------------


def test_builtin_traceability_backfill_sop_present_and_immutable() -> None:
    assert BUILTIN_TRACEABILITY_BACKFILL_SOP_ID in BUILTIN_SOP_IDS
    rec = get_builtin_sop_record(BUILTIN_TRACEABILITY_BACKFILL_SOP_ID)
    assert rec is not None
    assert rec["builtin"] is True
    assert rec["isDefault"] is False
    assert len(rec["steps"]) == 4
    assert "includeOrphans=true" in rec["steps"][0]["description"]
    # Guides agent to use task board (TaskCreate/TaskUpdate/TaskList) and subagents (wharttest__subagent_run)
    for token in ("TaskCreate", "TaskUpdate", "TaskList", "wharttest__subagent_run", "bridge/call", "wharttest__plugin_"):
        assert token in rec["instructions"]
    assert "TaskCreate" in rec["steps"][0]["description"]
    assert "wharttest__subagent_run" in rec["steps"][0]["description"]
    assert "wharttest__subagent_run" in rec["steps"][1]["description"]
    assert "TaskUpdate" in rec["steps"][2]["description"]
    assert "bridge/call" in rec["steps"][2]["description"]
    assert "TaskList" in rec["steps"][3]["description"]

    svc = CoreSopService()
    listed = svc.list_sops(tenant_id="t-1", user_id="u-1")
    ids = [item["id"] for item in listed["items"]]
    assert BUILTIN_TRACEABILITY_BACKFILL_SOP_ID in ids

    # Immutable: cannot delete
    with pytest.raises(ServiceError):
        svc.delete_sop(BUILTIN_TRACEABILITY_BACKFILL_SOP_ID, tenant_id="t-1", user_id="u-1", can_manage=True)
