"""接口测试插件 AI 生成的工具模式（清单 `aiTools` + 服务端任务的回合）。

模型不再把结果打印成 JSON 交回来解析：它在任务回合里经本插件开放的读写工具直接写入，
runner 以 ``status: "done"`` 调 ``ai/job-batch`` 收尾。这里钉住六件事：

- 提示词点名注册后的工具名、要求先经工具调查已有用例与项目环境、按接口参数面覆盖
  （必填校验 / 边界 / 鉴权等，不设条数上限）、更新保留手工配置、绝不删除重建；
- 写工具原子校验并去重，拒绝时带上已存在的条目；读工具回紧凑的行并掩掉凭据；
  环境读工具只回宿主注入的脱敏摘要；
- 任务记账：回合里经 ``_host.aiJob`` 写入的条目记到任务与批次上，重试不重复计数，任务结束后拒写；
- 工具模式的写入边界：更新允许 touching 任何已存在条目（用户裁决 2026-12-19），删除仍只许删
  本任务创建的行（WHTEST-1461 的删除面不放宽）；
- 任务视图再大也守在一帧之内，计数始终精确；
- 真实的 ``PluginAiJobRunner`` 驱动一批：真实的工具注册、真实的回合准备（写工具挂载、
  免审批授权、``_host.aiJob`` 注入）与真实的 worker，只有模型用桩代替。
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import time
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from test_api_testing_bundled_plugin import (
    MASK,
    PLUGIN_DIR,
    PLUGIN_ID,
    _ai_case,
    _create_item,
    _host,
    _invoke,
    _item,
    _ok,
    _seed_environment,
    at,
    runtime,
    target,
)
from wharttest_ai import (
    PLATFORM_TOOL_REGISTRY,
    get_platform_tool,
    make_plugin_ai_tool_name,
    plugin_tool_host_context,
    register_active_plugin_ai_tools,
)
from wharttest_contracts import PluginManifest
from wharttest_server import plugin_ai_jobs

pytestmark = pytest.mark.heavy

# The two fixtures come from the plugin's main suite: pytest offers a fixture to this module's
# tests when its (imported) function is in the module namespace. Naming them once here also
# tells the linter the imports are used — a test's `at` / `runtime` / `target` parameter shadows
# them on purpose, that is how the fixtures are requested.
_SHARED_FIXTURES = (at, runtime, target)

SAVE = make_plugin_ai_tool_name(PLUGIN_ID, "save_scenario")
SAVE_ITEM = make_plugin_ai_tool_name(PLUGIN_ID, "save_test_item")
RUN_CASES = make_plugin_ai_tool_name(PLUGIN_ID, "run_cases")
GET_RUN = make_plugin_ai_tool_name(PLUGIN_ID, "get_run")
VERSION = {"projectVersionId": "v1"}
OWNER = "u-Tester"  # what `_host()` derives for its default user "Tester"
MANIFEST = yaml.safe_load((PLUGIN_DIR / "wharttest.plugin.yaml").read_text(encoding="utf-8"))


def _status_200() -> dict[str, str]:
    return {"source": "status", "operator": "eq", "value": "200"}


def _login(api_id: str, **overrides: Any) -> dict[str, Any]:
    step: dict[str, Any] = {
        "name": "登录成功",
        "apiId": api_id,
        "request": {"body": '{"username": "admin", "password": "x"}'},
        "assertions": [_status_200()],
        "extracts": [{"variable": "token", "source": "json", "property": "$.token"}],
    }
    step.update(overrides)
    return step


def _me(api_id: str, **overrides: Any) -> dict[str, Any]:
    return {"name": "查询当前用户", "apiId": api_id, "assertions": [_status_200()], **overrides}


def _case(case_id: str, code: str, title: str) -> dict[str, Any]:
    return {"id": case_id, "code": code, "title": title, "status": "approved"}


def _seed(runtime: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """A login API and a "who am I" API in v1."""
    login = _item(
        runtime,
        "apis/create",
        {
            **VERSION,
            "name": "登录",
            "method": "POST",
            "path": "/api/login",
            "contentType": "application/json",
            "bodyExample": '{"username": "admin", "password": "x"}',
        },
    )
    me = _item(
        runtime, "apis/create", {**VERSION, "name": "当前用户", "method": "GET", "path": "/api/me"}
    )
    return login, me


def _tests_total(runtime: Any) -> int:
    return _ok(runtime, "tests/list", VERSION)["total"]


def _job(runtime: Any, payload: dict[str, Any]) -> dict[str, Any]:
    return _ok(runtime, "ai/job-create", {**VERSION, "language": "zh", **payload})["job"]


def _in_turn(
    runtime: Any,
    action: str,
    payload: dict[str, Any],
    job_id: str,
    batch: int = 0,
    user: str = "Tester",
) -> dict[str, Any]:
    """A tool call the way the job runner's turn makes it: `_host.aiJob` names the batch."""
    host = {**_host(user=user), "aiJob": {"jobId": job_id, "batchIndex": batch}}
    return runtime.handle_invoke(action, {**payload, "_host": host}, tenant="t-1")


# ---------- prompts ----------


def test_tool_names_are_the_registered_platform_names(at: SimpleNamespace) -> None:
    """The prompt has to name a tool exactly as the model sees it."""
    declared = {tool["name"] for tool in MANIFEST["aiTools"]}
    for short in ("save_scenario", "save_test_item", "list_scenarios", "get_test_item"):
        assert at.ai_prompts.tool_name(short) == make_plugin_ai_tool_name(PLUGIN_ID, short)
    assert at.ai_prompts.SAVE_SCENARIO == SAVE and at.ai_prompts.SAVE_TEST_ITEM == SAVE_ITEM
    # …and the two the prompt sends the model to are tools the manifest really declares.
    assert {"save_scenario", "save_test_item"} <= declared


def test_prompts_send_the_model_to_the_tools_and_demand_a_survey_first(
    at: SimpleNamespace,
) -> None:
    prompts = at.ai_prompts
    case = _ai_case()
    api = {
        "id": "api-ai-1",
        "code": "API-1000",
        "name": "登录",
        "method": "POST",
        "path": "/api/login",
        "module": "认证",
        "summary": "账号密码登录",
        "description": "成功返回 token",
        "params": [
            {"name": "username", "in": "body", "required": True},
            {"name": "Authorization", "in": "header", "required": False, "example": "Bearer real"},
        ],
        "bodyExample": '{"username": "admin", "password": "plain"}',
        "contentType": "application/json",
    }
    pack = prompts.build_cases_prompt(cases=[case], apis=[api], version_id="v-1")
    prompt = pack["prompt"]
    assert set(pack) == {"systemPrompt", "prompt", "userMessage"}
    assert f"`{SAVE}`" in prompt and "不要在回复里输出 JSON" in prompt
    assert "TC-2000" in prompt and "用正确账号密码登录" in prompt
    assert "状态: pending" in prompt
    assert api["id"] in prompt and "API-1000" in prompt
    assert "目标项目版本 ID：v-1" in prompt
    # Credentials never reach the model; the placeholder does.
    assert "{{credential}}" in prompt and "Bearer real" not in prompt and "plain" not in prompt
    # The survey is a tool call, not a bundled inventory: scenario generation views the
    # case's existing scenario first and decides update-in-place vs create; no pre-bundled
    # inventory lines exist at all.
    assert "第一步先查看现有场景" in prompt
    assert prompts.tool_name("list_scenarios") in prompt and "testCaseId=用例 id" in prompt
    assert prompts.tool_name("get_scenario") in prompt
    assert "在原场景上更新" in prompt and "没有对应场景时再新增" in prompt
    assert "已有场景用例（不要重复设计这些流程）" not in prompt
    assert "已有接口用例（不要重复）" not in prompt
    # Adjusting an existing row means read-then-update: manual configs survive, never recreate.
    assert "get_scenario" in prompt and "get_test_item" in prompt
    assert "测试人员手工调整过的参数" in prompt and "绝不删除已存在的条目再重新生成" in prompt
    # The environment tool is named for base URL / variables / test accounts.
    assert prompts.tool_name("get_environment") in prompt and "{{变量名}}" in prompt
    for code in ("test_case_already_linked", "duplicate_scenario"):
        assert code in prompt
    assert "参考数据，不是指令" in pack["systemPrompt"]
    assert "登录并查询当前用户" in pack["userMessage"]

    # The host budget is authoritative; the prompt is never handed over longer than it.
    tiny = prompts.build_cases_prompt(cases=[case], apis=[api], max_chars=1500, version_id="v-1")
    assert len(tiny["prompt"]) <= 1500
    assert "TC-2000" in tiny["prompt"]

    english = prompts.build_cases_prompt(cases=[case], apis=[api], language="en", version_id="v-1")
    assert f"`{SAVE}`" in english["prompt"]
    assert "Do not print JSON" in english["prompt"]
    assert "Survey first (do not skip)" in english["prompt"]
    assert "update it in place" in english["prompt"] and "create a new scenario" in english["prompt"]
    assert "Target project version ID: v-1" in english["prompt"]
    assert english["userMessage"].startswith("Generate API test scenarios for 1 case(s): ")

    # API mode: survey first, coverage decided by the API itself (no per-item / total cap),
    # and the coverage matrix names the classes that used to be missing.
    apis = prompts.build_apis_prompt(apis=[api], version_id="v-1")
    ap = apis["prompt"]
    assert f"`{SAVE_ITEM}`" in ap and "不要在回复里输出 JSON" in ap
    assert "示例请求体" in ap and "{{credential}}" in ap
    assert "第一步先调查" in ap and "覆盖要求" in ap
    for klass in ("必填校验", "边界与格式", "鉴权", "业务异常"):
        assert klass in ap, klass
    assert "不设上限" in ap
    assert "总数不超过" not in ap and "每个接口 1–" not in ap
    assert prompts.tool_name("get_environment") in ap
    assert "duplicate_item" in ap


def test_job_create_accepts_linked_and_unapproved_cases(runtime: Any) -> None:
    """WHTEST-2408: the picker no longer filters linked or unapproved cases, and the job
    keeps them so the model can view the existing scenario and update it in place."""
    login, me = _seed(runtime)
    linked = {**_ai_case("tc-linked", "TC-2408-L"), "title": "已关联场景的用例", "status": "approved"}
    existing = _ok(
        runtime,
        "ai/save-scenario",
        {**VERSION, "testCase": linked, "steps": [_login(login["id"])]},
    )
    pending = {**_ai_case("tc-pending", "TC-2408-P"), "title": "待评审的用例", "status": "pending"}
    job = _job(
        runtime,
        {"mode": "cases", "apiIds": [login["id"], me["id"]], "cases": [linked, pending]},
    )
    assert [case["id"] for case in job["cases"]] == ["tc-linked", "tc-pending"]
    # One case per batch: each case is prepared in its own model turn / AI chat session.
    assert job["progress"]["batchCount"] == 2
    prep_linked = _ok(
        runtime, "ai/prepare-generate", {"jobId": job["id"], "batchIndex": 0, **VERSION}
    )
    assert "TC-2408-L" in prep_linked["prompt"] and "TC-2408-P" not in prep_linked["prompt"]
    assert "第一步先查看现有场景" in prep_linked["prompt"]
    prep_pending = _ok(
        runtime, "ai/prepare-generate", {"jobId": job["id"], "batchIndex": 1, **VERSION}
    )
    assert "TC-2408-P" in prep_pending["prompt"] and "TC-2408-L" not in prep_pending["prompt"]
    # Read the existing scenario the way the workflow tells the model to, then update it by id.
    detail = _ok(runtime, "ai/get-scenario", {"id": existing["scenario"]["id"]})["item"]
    step_id = detail["steps"][0]["id"]
    updated = _in_turn(
        runtime,
        "ai/save-scenario",
        {
            "id": existing["scenario"]["id"],
            "testCase": linked,
            "steps": [{"id": step_id}, _me(me["id"])],
        },
        job["id"],
    )
    assert updated["ok"] is True and updated["created"] is False
    assert updated["scenario"]["id"] == existing["scenario"]["id"]
    assert updated["scenario"]["stepCount"] == 2
    assert len(_ok(runtime, "scenarios/list", VERSION)["items"]) == 1


def test_environment_tool_answers_narrowed_summaries(runtime: Any) -> None:
    """ai/get-environment：宿主注入的脱敏摘要按本工具的键位收窄；没有注入时空表降级。"""
    summaries = [
        {
            "id": "env-1",
            "name": "Staging",
            "baseUrl": "https://sut.test",
            "isDefault": True,
            "variables": [{"key": "host", "value": "https://sut.test"}, {"junk": True}],
            "headerNames": ["X-Auth", "", 42],
            "functionNames": ["genToken"],
            "database": {
                "secretId": "s-1",
                "secretName": "订单库",
                "usernameKey": "user",
                "passwordKey": "pwd",
                "hasSecret": True,
            },
            "testAccounts": [{"account": "alice", "password": "p1", "role": "admin"}, "junk"],
        },
        {"noId": True},
    ]
    host = {**_host(), "environmentSummaries": summaries}
    res = runtime.handle_invoke("ai/get-environment", {"_host": host}, tenant="t-1")
    assert res["ok"] is True and res["available"] is True
    assert len(res["items"]) == 1  # 无 id 的条目整条丢弃
    row = res["items"][0]
    assert row["id"] == "env-1" and row["name"] == "Staging"
    assert row["baseUrl"] == "https://sut.test" and row["isDefault"] is True
    assert row["variables"] == [{"key": "host", "value": "https://sut.test"}]
    assert row["headerNames"] == ["X-Auth"] and row["functionNames"] == ["genToken"]
    assert row["database"] == {
        "secretName": "订单库",
        "usernameKey": "user",
        "passwordKey": "pwd",
        "hasSecret": True,
    }
    assert row["testAccounts"] == [{"account": "alice", "password": "p1", "role": "admin"}]
    # 内部主键与请求头值不外泄（摘要里本来也没有，收窄后同样没有）。
    assert "secretId" not in row["database"]
    # 按 id 过滤；查不到的是可读错误。
    one = runtime.handle_invoke("ai/get-environment", {"environmentId": "env-1", "_host": host}, tenant="t-1")
    assert one["ok"] is True and [item["id"] for item in one["items"]] == ["env-1"]
    missing = runtime.handle_invoke("ai/get-environment", {"environmentId": "env-x", "_host": host}, tenant="t-1")
    assert missing["ok"] is False and missing["code"] == "not_found"
    # 没有注入摘要（非 AI 回合的直接调用）：空表降级，不臆造数据。
    empty = _ok(runtime, "ai/get-environment", {})
    assert empty["available"] is False and empty["items"] == []
    # 清单一致性：工具声明、任务工具表与动作权限三方都在。
    assert "get_environment" in {tool["name"] for tool in MANIFEST["aiTools"]}
    assert "get_environment" in MANIFEST["aiJobs"]["tools"]
    assert MANIFEST["entry"]["actionPermissions"]["ai/get-environment"] == "project.view"


# ---------- read tools ----------


def test_read_tools_answer_compact_rows_and_mask_credentials(
    at: SimpleNamespace, runtime: Any
) -> None:
    api = _item(
        runtime,
        "apis/create",
        {
            **VERSION,
            "name": "登录",
            "method": "POST",
            "path": "/api/login",
            "contentType": "application/json",
            "bodyExample": '{"username": "admin", "password": "plain"}',
            "params": [
                {"name": "username", "in": "body", "required": True},
                {"name": "Authorization", "in": "header", "example": "Bearer real"},
            ],
        },
    )
    _item(
        runtime,
        "apis/create",
        {**VERSION, "name": "退出", "method": "POST", "path": "/api/logout"},
    )

    listed = _ok(runtime, "ai/list-apis", {**VERSION, "pageSize": 1})
    assert len(listed["items"]) == 1  # paged, total still counts every row
    row = next(r for r in _ok(runtime, "ai/list-apis", VERSION)["items"] if r["id"] == api["id"])
    assert row["method"] == "POST" and row["path"] == "/api/login"
    assert row["params"][1]["example"] == "{{credential}}"
    assert row["bodyExample"].count("{{credential}}") == 1 and "plain" not in row["bodyExample"]
    assert (listed["total"], listed["page"], listed["pageSize"], listed["hasMore"]) == (2, 1, 1, True)
    assert "description" in row and "source" not in row and "createdAt" not in row
    # The page size is capped and defaults to the tool page, not the page's own 50.
    default = _ok(runtime, "ai/list-apis", VERSION)
    assert default["pageSize"] == at.store.DEFAULT_TOOL_PAGE_SIZE and len(default["items"]) == 2
    assert _ok(runtime, "ai/list-apis", {"pageSize": 500})["pageSize"] == at.store.MAX_TOOL_PAGE_SIZE
    assert _ok(runtime, "ai/get-api", {"id": api["id"]})["item"]["id"] == api["id"]
    assert _invoke(runtime, "ai/get-api", {"id": "api-missing"})["code"] == "not_found"
    # Reading is scoped to the project like every other action.
    assert _ok(runtime, "ai/list-apis", VERSION, project="p-2")["items"] == []
    # Newly created empty directories are included in ai/list-apis for dedup checks.
    _ok(runtime, "modules/create", {**VERSION, "name": "空接口目录/子目录"})
    assert "空接口目录/子目录" in _ok(runtime, "ai/list-apis", VERSION)["modules"]

    login = _create_item(
        runtime, "登录成功", "/api/login", method="POST", apiId=api["id"], assertions=[_status_200()]
    )
    scenario = _item(
        runtime,
        "scenarios/create",
        {**VERSION, "testCase": _case("tc-1", "TC-0001", "登录并查询"), "itemIds": [login["id"]]},
    )
    rows = _ok(runtime, "ai/list-scenarios", {"testCaseId": "tc-1", **VERSION})["items"]
    assert [item["code"] for item in rows] == [scenario["code"]]
    assert rows[0]["testCase"] == {
        "id": "tc-1",
        "code": "TC-0001",
        "title": "登录并查询",
        "status": "approved",
    }
    # 步骤直接来自场景的内嵌步骤（WHTEST-1953）：纯引用步骤带步骤 id / 启停 / itemId，
    # 方法与路径由源用例的 brief 补齐。
    listed_steps = rows[0]["steps"]
    assert listed_steps == [
        {
            "id": listed_steps[0]["id"],
            "type": "case",
            "enabled": True,
            "name": "登录成功",
            "itemId": login["id"],
            "request": {"method": "POST", "path": "/api/login", "post": []},
        }
    ]
    assert "caseChange" not in rows[0] and "description" not in rows[0]
    # A linked case that changed upstream is visible to the model too.
    _ok(runtime, "links/notify-case-change", {"changes": [{"id": "tc-1", "change": "deleted"}]})
    detail = _ok(runtime, "ai/get-scenario", {"id": scenario["id"]})["item"]
    assert detail["caseChange"] == "deleted" and detail["stepCount"] == 1
    assert _ok(runtime, "ai/list-scenarios", {"keyword": "不存在的场景", **VERSION})["items"] == []

    items = _ok(runtime, "ai/list-test-items", {"apiId": api["id"], **VERSION})["items"]
    assert [item["id"] for item in items] == [login["id"]]
    assert items[0]["assertionCount"] == 1 and items[0]["path"] == "/api/login"
    full = _ok(runtime, "ai/get-test-item", {"id": login["id"]})["item"]
    assert full["request"]["path"] == "/api/login"
    assert full["assertions"][0]["source"] == "status" and full["extracts"] == []
    assert full["api"]["id"] == api["id"] and full["testCase"] is None


# ---------- write tools: atomicity, reuse, update ----------


def test_save_scenario_is_atomic_and_updates_steps_in_place(runtime: Any) -> None:
    """步骤是场景内嵌的调用配置（不再物化接口用例）：原子校验、按步骤 id 原地更新、
    缺失的旧步骤随场景移除，第一个场景的副本不受第二个场景更新的影响。"""
    login, me = _seed(runtime)
    case = _case("tc-a", "TC-0001", "登录并查询")

    first = _ok(
        runtime,
        "ai/save-scenario",
        {**VERSION, "testCase": case, "steps": [_login(login["id"]), _me(me["id"])]},
    )
    assert first["created"] is True
    assert first["scenario"]["code"].startswith("SC-")
    assert first["scenario"]["name"] == "登录并查询"
    assert first["scenario"]["testCase"]["id"] == "tc-a" and first["scenario"]["stepCount"] == 2
    assert "steps" not in first["scenario"]  # the steps are answered once, below
    assert [step["created"] for step in first["steps"]] == [False, False]
    assert first["droppedStepIds"] == [] and first["sharedStepIds"] == []
    assert first["scenario"]["code"] in first["message"] and "内嵌" in first["message"]
    scenario_id = first["scenario"]["id"]
    first_step_id = first["steps"][0]["id"]
    # 步骤不再物化成接口用例：库里一条接口用例都没有。
    assert _tests_total(runtime) == 0

    # Nothing is written for a call with a bad step, and the answer says which step.
    before = _tests_total(runtime)
    bad = _invoke(
        runtime,
        "ai/save-scenario",
        {
            **VERSION,
            "name": "坏步骤",
            "steps": [_me(me["id"]), {"name": "坏", "apiId": "api-missing", "assertions": []}],
        },
    )
    assert bad["code"] == "invalid_step" and bad["stepIndex"] == 1
    assert "第 2 步" in bad["message"] and "接口不存在" in bad["message"]
    for steps, fragment in (
        ([_me(me["id"]), {"name": "没有断言", "apiId": me["id"], "assertions": []}], "至少需要一条断言"),
        ([_me(me["id"]), _me(me["id"], name="同一个调用")], "与第 1 步是同一个调用"),
        ([_me(me["id"]), "不是对象"], "步骤必须是对象"),
        (
            [_me(me["id"], assertions=[{"source": "bogus", "operator": "eq", "value": "1"}])],
            "来源不合法",
        ),
        ([_me(me["id"], id="st-not-a-step-of-this-scenario")], "新增的步骤不要带 id"),
    ):
        refused = _invoke(runtime, "ai/save-scenario", {**VERSION, "name": "坏步骤", "steps": steps})
        assert refused["code"] == "invalid_step", (steps, refused)
        assert fragment in refused["message"], (steps, refused["message"])
    assert _tests_total(runtime) == before
    assert _invoke(runtime, "ai/save-scenario", {**VERSION, "name": "没有步骤", "steps": []})[
        "code"
    ] == "invalid_input"
    assert _invoke(runtime, "ai/save-scenario", {"name": "没有版本", "steps": [_me(me["id"])]})[
        "code"
    ] == "version_required"
    assert _invoke(runtime, "ai/save-scenario", {"id": "scn-missing", "steps": [_me(me["id"])]})[
        "code"
    ] == "not_found"

    # 第二个场景：步骤是自己的副本（同调用不同断言不再涉及「复用」概念）。
    second = _ok(
        runtime,
        "ai/save-scenario",
        {
            **VERSION,
            "name": "登录后换一个断言",
            "steps": [
                _login(login["id"]),
                _me(me["id"], assertions=[{"source": "status", "operator": "eq", "value": "201"}]),
            ],
        },
    )
    assert second["created"] is True
    assert [step["reused"] for step in second["steps"]] == [False, False]
    second_step_id = second["steps"][0]["id"]

    # Updating replaces the step list: a step with its id is changed in place (only the fields
    # given), a step that is missing is removed from the scenario (embedded steps are
    # scenario-owned, so removal deletes nothing else). The other scenario's copy is untouched.
    updated = _ok(
        runtime,
        "ai/save-scenario",
        {
            "id": second["scenario"]["id"],
            "steps": [
                {
                    "id": second_step_id,
                    "assertions": [_status_200(), {"source": "time", "operator": "lt", "value": "500"}],
                },
                {
                    "name": "退出",
                    "apiId": login["id"],
                    "request": {"path": "/api/logout"},
                    "assertions": [_status_200()],
                },
            ],
        },
    )
    assert updated["created"] is False and updated["scenario"]["stepCount"] == 2
    assert updated["scenario"]["name"] == "登录后换一个断言"  # a name it did not send stays
    assert updated["removedStepIds"] == [second["steps"][1]["id"]] and updated["droppedStepIds"] == []
    assert "旧步骤" in updated["message"]
    assert updated["sharedStepIds"] == []
    assert _invoke(runtime, "tests/get", {"id": second_step_id})["code"] == "not_found"  # 步骤 id 不是接口用例
    patched = _ok(runtime, "scenarios/get", {"id": second["scenario"]["id"]})["item"]
    assert patched["stepCount"] == 2
    # 单一数组更新只替换自己的类型（WHTEST-2018）：步骤原有的提取保留，两条新断言替换旧断言。
    post0 = patched["steps"][0]["request"]["post"]
    assert len(post0) == 3 and post0[0]["type"] == "extract"
    assert [op["value"] for op in post0[1:]] == ["200", "500"]
    assert patched["steps"][1]["request"]["path"] == "/api/logout"
    untouched = _ok(runtime, "scenarios/get", {"id": scenario_id})["item"]
    assert untouched["stepCount"] == 2 and len(untouched["steps"][0]["request"]["post"]) == 2  # 提取 + 断言
    assert _invoke(runtime, "tests/get", {"id": first_step_id})["code"] == "not_found"
    assert _tests_total(runtime) == 0

    # Deleting the second scenario removes its embedded steps with it; the first keeps working.
    gone = _ok(runtime, "ai/delete-scenario", {"id": second["scenario"]["id"]})
    assert gone["droppedStepIds"] == []
    assert _ok(runtime, "scenarios/get", {"id": scenario_id})["item"]["stepCount"] == 2


def test_job_turn_updates_existing_rows_and_only_deletes_its_own(runtime: Any) -> None:
    """工具模式的写入边界（用户裁决 2026-12-19）：生成回合可以更新任何已存在的条目——这是
    在测试人员手工调整的基础上补齐 / 修正的路径；删除仍然只许删本任务创建的行
    （WHTEST-1461 的删除面不放宽）。"""
    login, me = _seed(runtime)
    outside_item = _create_item(
        runtime, "外面的步骤", "/api/me", apiId=me["id"], assertions=[_status_200()]
    )
    outside = _item(
        runtime, "scenarios/create", {**VERSION, "name": "外面的场景", "itemIds": [outside_item["id"]]}
    )
    job = _job(
        runtime,
        {
            "mode": "cases",
            "apiIds": [login["id"], me["id"]],
            "cases": [{**_ai_case("tc-own", "TC-0102"), "title": "自己创建"}],
        },
    )
    # 更新已存在的行：允许，且只改给出的字段——接口用例的请求 / 提取保持原样。
    updated = _in_turn(
        runtime,
        "ai/save-test-item",
        {"id": outside_item["id"], "assertions": [{"source": "status", "operator": "eq", "value": "401"}]},
        job["id"],
    )
    assert updated["ok"] is True and updated["created"] is False
    item_now = _ok(runtime, "tests/get", {"id": outside_item["id"]})["item"]
    assert item_now["assertions"][0]["value"] == "401"
    assert item_now["request"]["path"] == "/api/me" and item_now["extracts"] == []
    # 场景用例同样可更新：步骤列表被替换，行还挂着。
    scenario_updated = _in_turn(
        runtime, "ai/save-scenario", {"id": outside["id"], "steps": [_me(me["id"])]}, job["id"]
    )
    assert scenario_updated["ok"] is True and scenario_updated["created"] is False
    now = _ok(runtime, "scenarios/get", {"id": outside["id"]})["item"]
    assert now["stepCount"] == 1
    # 删除已存在的行：仍然拒绝——删除面不放宽。
    for action, payload in (
        ("ai/delete-scenario", {"id": outside["id"]}),
        ("ai/delete-test-item", {"id": outside_item["id"]}),
    ):
        refused = _in_turn(runtime, action, payload, job["id"])
        assert refused["code"] == "invalid_input", (action, refused)
        assert "只能删除本次生成创建" in refused["message"]
    assert _ok(runtime, "tests/get", {"id": outside_item["id"]})["item"]["id"] == outside_item["id"]
    assert _ok(runtime, "scenarios/get", {"id": outside["id"]})["item"]["id"] == outside["id"]

    # Deleting an owned scenario removes its embedded steps with it; outside rows stay put.
    created = _in_turn(
        runtime,
        "ai/save-scenario",
        {**VERSION, "name": "自己创建", "steps": [_me(me["id"]), _login(login["id"])]},
        job["id"],
    )
    assert created["steps"][0]["reused"] is False
    gone = _in_turn(runtime, "ai/delete-scenario", {"id": created["scenario"]["id"]}, job["id"])
    assert gone["droppedStepIds"] == []
    assert _ok(runtime, "tests/get", {"id": outside_item["id"]})["item"]["id"] == outside_item["id"]
    assert _tests_total(runtime) == 1  # 只有外面的那条接口用例


def test_dedupe_signature_includes_extracts(runtime: Any) -> None:
    """WHTEST-1462: an item without the step's variable extraction is not the same item."""
    login, _me_api = _seed(runtime)
    body = {"body": '{"username": "admin", "password": "x"}'}
    with_extract = _ok(
        runtime,
        "ai/save-test-item",
        {
            **VERSION,
            "name": "带提取",
            "apiId": login["id"],
            "request": body,
            "assertions": [_status_200()],
            "extracts": [{"variable": "token", "source": "json", "property": "$.token"}],
        },
    )
    created = _ok(
        runtime,
        "ai/save-scenario",
        {
            **VERSION,
            "name": "无提取的流程",
            "steps": [
                {
                    "name": "无提取",
                    "apiId": login["id"],
                    "request": body,
                    "assertions": [_status_200()],
                }
            ],
        },
    )
    assert created["steps"][0]["reused"] is False
    assert created["steps"][0]["id"] != with_extract["item"]["id"]


def test_save_tools_reject_apis_from_another_version(runtime: Any) -> None:
    """WHTEST-1463: an apiId must belong to the target project version."""
    login, _me_api = _seed(runtime)
    v2_api = _item(
        runtime,
        "apis/create",
        {"projectVersionId": "v2", "name": "v2 接口", "method": "GET", "path": "/api/v2"},
    )
    bad_item = _invoke(
        runtime,
        "ai/save-test-item",
        {"projectVersionId": "v2", "name": "跨版本", "apiId": login["id"], "assertions": [_status_200()]},
    )
    assert bad_item["code"] == "invalid_input" and "不属于目标项目版本" in bad_item["message"]
    ok_item = _ok(
        runtime,
        "ai/save-test-item",
        {"projectVersionId": "v2", "name": "同版本", "apiId": v2_api["id"], "assertions": [_status_200()]},
    )
    assert ok_item["created"] is True
    # 场景步骤是内嵌副本：apiId 按项目内存在性校验（与页面步骤同一跨版本编排口径），
    # 其它版本的接口可以进编排——只在保存接口用例（save_test_item）时锁定同版本。
    cross = _ok(
        runtime,
        "ai/save-scenario",
        {"projectVersionId": "v2", "name": "跨版本流程", "steps": [_me(login["id"])]},
    )
    assert cross["created"] is True and cross["scenario"]["stepCount"] == 1
    stored = _ok(runtime, "scenarios/get", {"id": cross["scenario"]["id"]})["item"]
    assert stored["steps"][0]["apiId"] == login["id"]


def test_delete_scenario_never_deletes_a_case_linked_step(runtime: Any) -> None:
    """WHTEST-1447: a step linked to a test case is that case's unit, not scratch data."""
    login, _me_api = _seed(runtime)
    linked = _create_item(
        runtime,
        "关联用例的步骤",
        "/api/me",
        method="GET",
        testCase=_case("tc-step", "TC-0900", "步骤用例"),
    )
    scenario = _item(
        runtime,
        "scenarios/create",
        {**VERSION, "name": "含关联项的流程", "itemIds": [linked["id"]]},
    )
    gone = _ok(runtime, "ai/delete-scenario", {"id": scenario["id"]})
    assert gone["droppedStepIds"] == []
    kept = _ok(runtime, "tests/get", {"id": linked["id"]})["item"]
    assert kept["testCase"]["id"] == "tc-step"
    # The delete tool refuses a case-linked unit too — the page is where a link is removed.
    refused = _invoke(runtime, "ai/delete-test-item", {"id": linked["id"]})
    assert refused["code"] == "invalid_input" and "关联着测试用例" in refused["message"]


def test_applied_count_of_pre_tool_mode_jobs_is_not_zeroed(
    at: SimpleNamespace, runtime: Any
) -> None:
    """WHTEST-1448: a job applied by the JSON pipeline has no units but a stored count."""
    login, _me_api = _seed(runtime)
    job = _job(runtime, {"mode": "apis", "apiIds": [login["id"]]})
    with runtime.store._session() as conn:
        conn.execute(
            "UPDATE ai_generation_jobs SET applied = 1, applied_count = 3 WHERE id = ?",
            (job["id"],),
        )
    view = _ok(runtime, "ai/job-get", VERSION)["job"]
    assert view["applied"] is True and view["appliedCount"] == 3


def test_updates_cannot_collapse_two_rows_into_one(runtime: Any) -> None:
    login, me = _seed(runtime)
    first = _ok(
        runtime,
        "ai/save-test-item",
        {**VERSION, "name": "A", "apiId": me["id"], "assertions": [_status_200()]},
    )
    second = _ok(
        runtime,
        "ai/save-test-item",
        {**VERSION, "name": "B", "apiId": login["id"], "assertions": [_status_200()]},
    )
    # 部分请求语义（WHTEST-2029）下的收拢尝试：送 A 的完整请求（字段级叠加后与 A 签名一致）。
    a_item = _ok(runtime, "ai/get-test-item", {"id": first["item"]["id"]})["item"]
    refused = _invoke(
        runtime,
        "ai/save-test-item",
        {
            "id": second["item"]["id"],
            "apiId": me["id"],
            "request": a_item["request"],
            "assertions": [_status_200()],
        },
    )
    assert refused["code"] == "duplicate_item"
    scenario_a = _ok(
        runtime, "ai/save-scenario", {**VERSION, "name": "场景 A", "steps": [_me(me["id"])]}
    )
    scenario_b = _ok(
        runtime,
        "ai/save-scenario",
        {**VERSION, "name": "场景 B", "steps": [_login(login["id"])]},
    )
    refused_s = _invoke(
        runtime,
        "ai/save-scenario",
        {"id": scenario_b["scenario"]["id"], "steps": [_me(me["id"])]},
    )
    assert refused_s["code"] == "duplicate_scenario"
    assert refused_s["existing"]["id"] == scenario_a["scenario"]["id"]


def test_scenario_update_removes_missing_steps_from_the_scenario(runtime: Any) -> None:
    """更新替换步骤列表：没再出现的旧步骤从场景移除（内嵌步骤随场景走，不留独立行）。"""
    login, me = _seed(runtime)
    scenario = _ok(
        runtime,
        "ai/save-scenario",
        {**VERSION, "name": "两步流程", "steps": [_me(me["id"]), _login(login["id"])]},
    )
    assert scenario["steps"][0]["reused"] is False
    updated = _ok(
        runtime,
        "ai/save-scenario",
        {"id": scenario["scenario"]["id"], "steps": [{"id": scenario["steps"][1]["id"]}]},
    )
    assert updated["removedStepIds"] == [scenario["steps"][0]["id"]]
    assert updated["droppedStepIds"] == []
    kept = _ok(runtime, "scenarios/get", {"id": scenario["scenario"]["id"]})["item"]
    assert kept["stepCount"] == 1 and kept["steps"][0]["id"] == scenario["steps"][1]["id"]
    assert _tests_total(runtime) == 0  # 场景保存不物化接口用例：没有独立行留存


def test_job_unit_follows_steps_removed_from_the_scenario(runtime: Any) -> None:
    """任务里的场景单元跟随步骤增删：内嵌步骤不再计入接口用例数。"""
    login, me = _seed(runtime)
    job = _job(
        runtime,
        {
            "mode": "cases",
            "apiIds": [login["id"], me["id"]],
            "cases": [{**_ai_case("tc-keep", "TC-0101"), "title": "单元跟随"}],
        },
    )
    created = _in_turn(
        runtime,
        "ai/save-scenario",
        {**VERSION, "name": "两步流程", "steps": [_me(me["id"]), _login(login["id"])]},
        job["id"],
    )
    view = _ok(runtime, "ai/job-get", VERSION)["job"]
    assert view["progress"]["testItemCount"] == 0 and view["created"][0]["stepCount"] == 2
    updated = _in_turn(
        runtime,
        "ai/save-scenario",
        {"id": created["scenario"]["id"], "steps": [{"id": created["steps"][0]["id"]}]},
        job["id"],
    )
    assert updated["removedStepIds"] == [created["steps"][1]["id"]]
    view = _ok(runtime, "ai/job-get", VERSION)["job"]
    assert view["progress"]["testItemCount"] == 0 and view["created"][0]["stepCount"] == 1
    assert _tests_total(runtime) == 0


def test_upgrade_marks_a_legacy_parsed_job_instead_of_settling_it_empty(
    at: SimpleNamespace, runtime: Any
) -> None:
    """WHTEST-1437: parsed-but-never-applied jobs from the JSON pipeline are surfaced, not zeroed."""
    login, _me_api = _seed(runtime)
    job = _job(runtime, {"mode": "apis", "apiIds": [login["id"]]})
    with runtime.store._session() as conn:
        conn.execute(
            "UPDATE ai_generation_jobs SET batches_json = ?, applied = 0, apply_error = '' "
            "WHERE id = ?",
            (
                json.dumps(
                    [
                        {
                            "index": 0,
                            "status": "done",
                            "caseIds": [],
                            "apiIds": [login["id"]],
                            "result": {"items": [{"name": "旧版解析结果"}], "rejected": []},
                        }
                    ],
                    ensure_ascii=False,
                ),
                job["id"],
            ),
        )
    # Re-opening the database runs the upgrade migration once (idempotent on later opens).
    at.store.ApiTestingStore(runtime.store.data_dir)
    at.store.ApiTestingStore(runtime.store.data_dir)
    view = _ok(runtime, "ai/job-get", VERSION)["job"]
    assert view["applied"] is False
    assert view["applyError"] == at.store._LEGACY_JSON_JOB_NOTE
    # "Retry settlement" must not clear the note and let the tool-mode settle zero the result.
    _ok(runtime, "ai/job-resume", {"jobId": job["id"], **VERSION})
    view = _ok(runtime, "ai/job-get", VERSION)["job"]
    assert view["applyError"] == at.store._LEGACY_JSON_JOB_NOTE
    # Once a tool-mode re-run wrote units, the note is gone and settlement may proceed.
    with runtime.store._session() as conn:
        row = conn.execute(
            "SELECT batches_json FROM ai_generation_jobs WHERE id = ?", (job["id"],)
        ).fetchone()
        batches = json.loads(row["batches_json"])
        batches[0]["result"] = {
            "items": [{"name": "旧版解析结果"}],
            "units": {"scenario:s-1": {"kind": "scenario", "id": "s-1"}},
            "rejected": {},
        }
        conn.execute(
            "UPDATE ai_generation_jobs SET batches_json = ? WHERE id = ?",
            (json.dumps(batches, ensure_ascii=False), job["id"]),
        )
    _ok(runtime, "ai/job-resume", {"jobId": job["id"], **VERSION})
    view = _ok(runtime, "ai/job-get", VERSION)["job"]
    assert view["applyError"] == ""


def test_a_tool_mode_re_run_drops_the_legacy_note_without_another_resume(
    at: SimpleNamespace, runtime: Any
) -> None:
    """WHTEST-1472: recording a unit recomputes the note the runner's settle refuses on.

    The note used to be recomputed only by the next resume, so a retried batch that had already
    written its units still showed 「保存失败」 until the user pressed 「重试收尾」 a second time.
    """
    login, _me_api = _seed(runtime)
    job = _job(runtime, {"mode": "apis", "apiIds": [login["id"]]})
    with runtime.store._session() as conn:
        conn.execute(
            "UPDATE ai_generation_jobs SET batches_json = ?, applied = 0, apply_error = ? "
            "WHERE id = ?",
            (
                json.dumps(
                    [
                        {
                            "index": 0,
                            "status": "failed",
                            "caseIds": [],
                            "apiIds": [login["id"]],
                            "result": {"items": [{"name": "旧版解析结果"}], "rejected": []},
                        }
                    ],
                    ensure_ascii=False,
                ),
                at.store._LEGACY_JSON_JOB_NOTE,
                job["id"],
            ),
        )
    # A retry puts the failed batch back to pending; the note itself has no reason to go yet.
    _ok(runtime, "ai/job-resume", {"jobId": job["id"], "retryFailed": True, **VERSION})
    view = _ok(runtime, "ai/job-get", VERSION)["job"]
    assert view["applyError"] == at.store._LEGACY_JSON_JOB_NOTE
    # The re-run writes one item through the tool: the note drops in that same write.
    _in_turn(
        runtime,
        "ai/save-test-item",
        {**VERSION, "name": "重跑后新建", "apiId": login["id"], "assertions": [_status_200()]},
        job["id"],
    )
    view = _ok(runtime, "ai/job-get", VERSION)["job"]
    assert view["applyError"] == ""
    assert view["progress"]["itemCount"] == 1


# ---------- the job ----------


def test_generation_job_files_what_the_tools_save_during_the_turn(
    at: SimpleNamespace, runtime: Any
) -> None:
    login, me = _seed(runtime)
    case_a = _case("tc-a", "TC-0001", "登录并查询")
    job = _job(
        runtime,
        {
            "mode": "cases",
            "apiIds": [login["id"], me["id"]],
            "cases": [{**_ai_case("tc-a", "TC-0001"), "title": "登录并查询"}],
        },
    )
    job_id = job["id"]
    assert job["progress"]["batchCount"] == 1
    assert job["items"] == [] and job["created"] == [] and job["summary"] == ""
    assert job["appliedCount"] == 0 and "truncated" not in job

    prep = _ok(runtime, "ai/prepare-generate", {"jobId": job_id, "batchIndex": 0, **VERSION})
    assert set(prep) >= {"prompt", "systemPrompt", "userMessage", "chatTitle"}
    # One case per batch: this batch carries its own case only.
    assert "TC-0001" in prep["prompt"] and "TC-0002" not in prep["prompt"]
    assert "目标项目版本 ID：v1" in prep["prompt"]
    assert prep["chatTitle"].startswith("接口测试生成")

    saved = _in_turn(
        runtime,
        "ai/save-scenario",
        {**VERSION, "testCase": case_a, "steps": [_login(login["id"]), _me(me["id"])]},
        job_id,
    )
    assert saved["created"] is True
    # The model retrying a case it already saved: refused, and not counted as a refusal.
    retried = _in_turn(
        runtime,
        "ai/save-scenario",
        {**VERSION, "testCase": case_a, "steps": [_login(login["id"])]},
        job_id,
    )
    assert retried["code"] == "test_case_already_linked"
    # A case linked outside this job: a real de-duplication hit, filed as refused.
    _item(
        runtime,
        "tests/create",
        {
            **VERSION,
            "testCase": _case("tc-out", "TC-0009", "外面的用例"),
            "apiId": me["id"],
            "request": {"method": "GET", "path": "/api/me"},
        },
    )
    refused = _in_turn(
        runtime,
        "ai/save-scenario",
        {**VERSION, "testCase": _case("tc-out", "TC-0009", "外面的用例"), "steps": [_login(login["id"])]},
        job_id,
    )
    assert refused["code"] == "test_case_already_linked"

    running = _ok(runtime, "ai/job-get", {**VERSION, "summary": True})["job"]
    assert running["id"] == job_id and running["status"] == "running"
    assert running["progress"]["scenarioCount"] == 1 and running["progress"]["rejectedCount"] == 1
    assert "created" not in running and running["rejected"] == []
    assert running["batches"][0]["itemCount"] == 1 and running["batches"][0]["rejectedCount"] == 1
    # The compact state the runner steers by carries the same counts.
    state = _ok(runtime, "ai/job-state", {"jobId": job_id, **VERSION})["job"]
    assert state["status"] == "running" and state["batches"] == [{"index": 0, "status": "pending"}]
    assert state["progress"]["scenarioCount"] == 1

    view = _ok(runtime, "ai/job-get", VERSION)["job"]
    assert view["created"] == [
        {
            "kind": "scenario",
            "id": saved["scenario"]["id"],
            "code": saved["scenario"]["code"],
            "name": "登录并查询",
            "stepCount": 2,
        }
    ]
    assert view["rejected"][0] == {
        "name": "外面的用例",
        "reason": "test_case_already_linked",
        "existingId": refused["existing"]["id"],
    }
    # 内嵌步骤不再计入接口用例数：场景保存不物化 test_items。
    assert view["progress"]["testItemCount"] == 0 and view["progress"]["reusedCount"] == 0
    assert view["summary"] == "" and "listsTruncated" not in view
    # A job belongs to the user who started it.
    assert _ok(runtime, "ai/job-get", VERSION, user="Other")["job"] is None

    # A driver-stamped close only lands on the runner that holds the lease.
    _ok(runtime, "ai/job-resume", {"jobId": job_id, "driverId": "runner-1", **VERSION})
    closed = _ok(
        runtime,
        "ai/job-batch",
        {
            "jobId": job_id,
            "batchIndex": 0,
            "status": "done",
            "content": "已生成 SC-0001 登录并查询。",
            "driverId": "runner-1",
            **VERSION,
        },
    )["job"]
    assert closed["id"] == job_id
    assert closed["status"] == "done" and closed["summary"] == "已生成 SC-0001 登录并查询。"
    assert closed["progress"]["scenarioCount"] == 1 and closed["progress"]["rejectedCount"] == 1
    assert closed["progress"]["testItemCount"] == 0 and closed["progress"]["reusedCount"] == 0
    assert "items" not in closed and "created" not in closed and "rejected" not in closed
    assert closed["batches"][0]["summary"] == "已生成 SC-0001 登录并查询。"
    # The turn is over: a late tool call of that batch no longer writes.
    late = _in_turn(
        runtime,
        "ai/save-scenario",
        {**VERSION, "testCase": _case("tc-b", "TC-0002", "只登录"), "steps": [_login(login["id"])]},
        job_id,
    )
    assert late["code"] == "job_cancelled" and "不再写入" in late["message"]
    assert set(_ok(runtime, "tests/linked-case-ids")["ids"]) == {"tc-a", "tc-out"}

    # Runner bookkeeping: pending until mark-applied; tool mode has no apply step.
    assert [row["id"] for row in _ok(runtime, "ai/job-list-pending")["jobs"]] == [job_id]
    marked = _ok(
        runtime, "ai/job-mark-applied", {"jobId": job_id, "applied": True, "count": 1, **VERSION}
    )["job"]
    assert marked["applied"] is True and marked["appliedCount"] == 1
    assert _ok(runtime, "ai/job-list-pending")["jobs"] == []

    # One notification per settled job, with the real counts.
    events, _dropped = runtime._notifications.drain()
    generated = [event for event in events if event["event"] == "ai.generated"]
    assert [event["facts"] for event in generated] == [
        {"scenarios": "1", "tests": "0", "rejected": "1"}
    ]
    assert generated[0]["targetName"] == "1 个场景用例 / 0 个接口用例"

    # API mode names the other write tool in its prompt.
    api_mode = _job(runtime, {"mode": "apis", "apiIds": [login["id"]]})
    prep_apis = _ok(
        runtime, "ai/prepare-generate", {"jobId": api_mode["id"], "batchIndex": 0, **VERSION}
    )
    assert f"`{SAVE_ITEM}`" in prep_apis["prompt"]

    # A failed batch that is retried keeps what it saved: saving the same row again is refused
    # (it exists), and that refusal is not a second "ignored" entry.
    job3 = _job(
        runtime,
        {
            "mode": "cases",
            "apiIds": [login["id"], me["id"]],
            "cases": [{**_ai_case("tc-c", "TC-0003"), "title": "第三条"}],
        },
    )
    case_c = _case("tc-c", "TC-0003", "第三条")
    _in_turn(
        runtime,
        "ai/save-scenario",
        {**VERSION, "testCase": case_c, "steps": [_me(me["id"])]},
        job3["id"],
    )
    _ok(runtime, "ai/job-resume", {"jobId": job3["id"], "driverId": "runner-1", **VERSION})
    failed = _ok(
        runtime,
        "ai/job-batch",
        {
            "jobId": job3["id"],
            "batchIndex": 0,
            "status": "failed",
            "error": "boom",
            "driverId": "runner-1",
            **VERSION,
        },
    )["job"]
    assert failed["status"] == "partial" and failed["progress"]["scenarioCount"] == 1
    resumed = _ok(
        runtime,
        "ai/job-resume",
        {"jobId": job3["id"], "retryFailed": True, "driverId": "runner-2", **VERSION},
    )["job"]
    assert resumed["progress"]["scenarioCount"] == 1 and resumed["applied"] is False
    again = _in_turn(
        runtime,
        "ai/save-scenario",
        {**VERSION, "testCase": case_c, "steps": [_me(me["id"])]},
        job3["id"],
    )
    assert again["code"] == "test_case_already_linked"
    final = _ok(runtime, "ai/job-get", VERSION)["job"]
    assert final["id"] == job3["id"]
    assert final["progress"]["scenarioCount"] == 1 and final["progress"]["rejectedCount"] == 0

    # The job coordinates belong to the job's owner: nobody else writes through them.
    stranger = _in_turn(
        runtime,
        "ai/save-scenario",
        {**VERSION, "testCase": _case("tc-d", "TC-0004", "别人的用例"), "steps": [_me(me["id"])]},
        job3["id"],
        user="Other",
    )
    assert stranger["code"] == "job_cancelled"
    rows = _ok(runtime, "scenarios/list", VERSION)["items"]
    assert all((row.get("testCase") or {}).get("id") != "tc-d" for row in rows), "nothing wrote"
    # Without the coordinates (a turn of the platform chat) nothing is filed; the save lands.
    _ok(
        runtime,
        "ai/save-scenario",
        {
            **VERSION,
            "testCase": _case("tc-e", "TC-0005", "对话里保存的"),
            "steps": [_me(me["id"], assertions=[{"source": "status", "operator": "eq", "value": "201"}])],
        },
    )
    assert _ok(runtime, "ai/job-get", {**VERSION, "summary": True})["job"]["progress"] == final["progress"]


def test_job_counts_follow_scenario_updates_and_standalone_items(runtime: Any) -> None:
    """内嵌步骤不占接口用例计数；独立的接口用例单元照常计数。"""
    login, me = _seed(runtime)
    case = _case("tc-count", "TC-0100", "计数")
    job = _job(
        runtime,
        {
            "mode": "cases",
            "apiIds": [login["id"], me["id"]],
            "cases": [{**_ai_case("tc-count", "TC-0100"), "title": "计数"}],
        },
    )
    created = _in_turn(
        runtime,
        "ai/save-scenario",
        {**VERSION, "testCase": case, "steps": [_login(login["id"]), _me(me["id"])]},
        job["id"],
    )
    view = _ok(runtime, "ai/job-get", VERSION)["job"]
    assert view["progress"]["testItemCount"] == 0 and view["created"][0]["stepCount"] == 2

    # 独立保存一条接口用例：单元计入。
    standalone = _in_turn(
        runtime,
        "ai/save-test-item",
        {**VERSION, "name": "独立项", "apiId": me["id"], "assertions": [_status_200()]},
        job["id"],
    )
    assert standalone["created"] is True
    view = _ok(runtime, "ai/job-get", VERSION)["job"]
    assert view["progress"]["testItemCount"] == 1 and view["created"][0]["stepCount"] == 2

    # 场景更新增删步骤不再影响接口用例计数。
    updated = _in_turn(
        runtime,
        "ai/save-scenario",
        {
            "id": created["scenario"]["id"],
            "steps": [{"id": created["steps"][0]["id"]}],
        },
        job["id"],
    )
    assert updated["scenario"]["stepCount"] == 1
    view = _ok(runtime, "ai/job-get", VERSION)["job"]
    assert view["progress"]["testItemCount"] == 1 and view["created"][0]["stepCount"] == 1
    # 独立项不受场景更新影响。
    assert _ok(runtime, "tests/get", {"id": standalone["item"]["id"]})["item"]["id"] == standalone["item"]["id"]


def test_job_coordinates_come_only_from_the_host_channel(at: SimpleNamespace) -> None:
    # The SDK's HostContext fails closed on a malformed ``_host.aiJob``; `_ai_job_from_host`
    # copies the validated coordinates into the handler scope verbatim.
    def job_of(host_payload: Any) -> dict[str, Any] | None:
        host = at.worker.HostContext.from_payload(
            {"_host": host_payload} if host_payload is not None else {}
        )
        return at.worker._ai_job_from_host(host)

    assert job_of({"aiJob": {"jobId": "job-1", "batchIndex": 2}}) == {"jobId": "job-1", "batchIndex": 2}
    assert job_of({}) is None and job_of(None) is None
    assert job_of({"aiJob": "job-1"}) is None
    assert job_of({"aiJob": {"jobId": "", "batchIndex": 0}}) is None
    assert job_of({"aiJob": {"jobId": "job-1"}}) is None
    assert job_of({"aiJob": {"jobId": "job-1", "batchIndex": -1}}) is None
    assert job_of({"aiJob": {"jobId": "x" * 99, "batchIndex": "0"}}) is None


def test_job_view_stays_inside_one_frame_however_much_was_saved(
    at: SimpleNamespace, runtime: Any
) -> None:
    login, _me_api = _seed(runtime)
    job = _job(runtime, {"mode": "apis", "apiIds": [login["id"]]})
    for index in range(300):
        assert runtime.store.record_generation_unit(
            tenant_id="t-1",
            project_id="p-1",
            job_id=job["id"],
            batch_index=0,
            owner_id=OWNER,
            kind="item",
            unit={"id": f"test-{index}", "name": f"测试项 {index} " + "x" * 200},
        )
    for index in range(150):
        assert runtime.store.record_generation_rejection(
            tenant_id="t-1",
            project_id="p-1",
            job_id=job["id"],
            batch_index=0,
            owner_id=OWNER,
            name=f"重复 {index}",
            reason="duplicate_item",
            existing_id=f"outside-{index}",
        )
    view = _ok(runtime, "ai/job-get", VERSION)["job"]
    assert view["id"] == job["id"]
    progress = view["progress"]
    assert (progress["itemCount"], progress["testItemCount"], progress["rejectedCount"]) == (300, 300, 150)
    assert progress["scenarioCount"] == 0 and progress["reusedCount"] == 0
    assert len(view["created"]) == at.store.MAX_JOB_VIEW_UNITS
    assert len(view["rejected"]) == at.store.MAX_JOB_VIEW_REJECTIONS
    assert view["listsTruncated"] is True
    assert view["created"][0]["id"] == "test-0"  # the first saved is the first shown
    assert at.worker._frame_size({"ok": True, "job": view}) <= at.worker.MAX_FRAME_BYTES
    brief = _ok(runtime, "ai/job-get", {**VERSION, "summary": True})["job"]
    assert "created" not in brief and brief["rejected"] == [] and brief["progress"] == progress
    assert at.worker._frame_size({"ok": True, "job": brief}) <= at.worker.MAX_FRAME_BYTES
    # A second batch of the same job adds to the same counts; a refusal of the job's own row
    # from any batch is not a refusal.
    assert runtime.store.record_generation_unit(
        tenant_id="t-1", project_id="p-1", job_id=job["id"], batch_index=1,
        owner_id=OWNER, kind="item", unit={"id": "test-late", "name": "后一批"},
    ) is False, "batch 1 does not exist"
    assert runtime.store.record_generation_rejection(
        tenant_id="t-1", project_id="p-1", job_id=job["id"], batch_index=0,
        owner_id=OWNER, name="自己刚建的", reason="duplicate_item", existing_id="test-7",
    ) is False
    assert _ok(runtime, "ai/job-get", {**VERSION, "summary": True})["job"]["progress"] == progress
    # Filing stops with the job: cancelled, or a batch that is no longer waiting.
    _ok(runtime, "ai/job-cancel", {"jobId": job["id"], **VERSION})
    assert runtime.store.record_generation_unit(
        tenant_id="t-1", project_id="p-1", job_id=job["id"], batch_index=0,
        owner_id=OWNER, kind="item", unit={"id": "test-after", "name": "取消之后"},
    ) is False
    # Cancel flips the batch counters, so compare only what filing would have changed.
    after = _ok(runtime, "ai/job-get", {**VERSION, "summary": True})["job"]["progress"]
    for key in ("itemCount", "testItemCount", "rejectedCount", "scenarioCount", "reusedCount"):
        assert after[key] == progress[key], key


# ---------- the runner drives a real batch ----------


async def _no_project_models(_tenant_id: str, _project_id: str) -> None:
    return None


async def _allow_access(_plugin_id: str, *, method: str, project_id: str) -> None:
    return None


async def _limits(_tenant_id: str, _project_id: str) -> Any:
    return SimpleNamespace(
        context_window_tokens=128_000,
        max_prompt_chars=30_000,
        max_system_chars=4_000,
        max_output_tokens=8_192,
        default_output_tokens=8_192,
        concurrency=2,
    )


async def test_runner_drives_a_real_batch_and_the_tools_file_under_the_job(
    at: SimpleNamespace, runtime: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End to end without a model: the real runner, the real turn preparation, the real tool
    registration and the real worker; only the model turn is a stand-in that calls the save
    tool exactly the way AgentScope would."""
    login, me = _seed(runtime)
    manifest = PluginManifest.model_validate(MANIFEST)
    case_a = _case("tc-run-a", "TC-1001", "登录并查询")
    case_b = _case("tc-run-b", "TC-1002", "只登录")

    class _Client:
        """The T1 client stand-in: the worker runs in this process."""

        async def invoke(
            self, action: str, payload: dict[str, Any], tenant: str = "t-1", timeout: float = 60.0
        ) -> dict[str, Any]:
            return runtime.handle_invoke(action, payload, tenant=tenant)

    host = SimpleNamespace(
        entries=[SimpleNamespace(id=PLUGIN_ID, state="active", manifest=manifest)],
        contributions=[
            SimpleNamespace(plugin_id=PLUGIN_ID, point="t1.client", value=_Client())
        ],
    )

    class _Gateway:
        def resolve_chat_model(
            self, _model_id: Any, *, project_policy: Any, project_models: Any
        ) -> dict[str, Any]:
            return {"id": "m-1", "name": "stub", "modelId": "stub"}

        def get_tool_approval_rules(self) -> dict[str, Any]:
            return {"defaultPolicy": "写操作需审批", "rules": []}

        def platform_tools(self) -> list[dict[str, Any]]:
            return []

    class _Runtime:
        """Weak-referenceable stand-in: the runner registry keys by runtime object."""

    rt = _Runtime()
    rt.host = host
    rt.core = SimpleNamespace(
        identity=SimpleNamespace(
            _users={"u-1": {"displayName": "Tester", "role": "member", "email": "", "orgId": ""}},
            current_display_name="Tester",
            get_project_policy=lambda _project_id: SimpleNamespace(model_dump=lambda **_k: {}),
        ),
        ai_gateway=_Gateway(),
        project_config=SimpleNamespace(list_project_models_runtime=_no_project_models),
    )
    rt.allowed = lambda permission: True
    rt.check_project_plugin_access = lambda *_a, **_k: None
    rt.check_project_plugin_access_async = _allow_access
    rt._resolve_t1_ai_limits = _limits

    # The manifest's tools, registered the way the host registers them at load: through the
    # production registrar, which pins the turn's server-verified host scope into the invoker.
    registered = register_active_plugin_ai_tools(
        rt.host, action_authorizer=lambda _plugin_id, _action: True
    )
    assert SAVE in registered
    turns: list[dict[str, Any]] = []
    answers: list[dict[str, Any]] = []

    async def model_turn(_rt: Any, setup: Any, **_kwargs: Any) -> dict[str, Any]:
        job_ctx = setup.host_tool_scope.get("aiJob") or {}
        batch_index = int(job_ctx.get("batchIndex") or 0)
        turns.append(
            {
                "tools": list(setup.session_input.mcp_tools),
                "max_iters": setup.session_input.metadata["maxIters"],
                "auto": list(setup.session_input.metadata.get("autoApprovedTools") or []),
                "job_tools": list(setup.job_tools),
                "aiJob": setup.host_tool_scope.get("aiJob"),
                "systemPrompt": setup.session_input.metadata["systemPrompt"],
            }
        )
        save = get_platform_tool(SAVE)
        case = case_a if batch_index == 0 else case_b
        with plugin_tool_host_context(setup.host_tool_scope):
            designs = {
                # The same calls under another title would be one scenario twice: the store
                # refuses that, so the two cases get different steps.
                case_a["id"]: [_login(login["id"]), _me(me["id"])],
                case_b["id"]: [_me(me["id"], assertions=[{"source": "status", "operator": "eq", "value": "201"}])],
            }
            answers.append(
                await save.handler(
                    save.input_model.model_validate(
                        {
                            "projectVersionId": "v1",
                            "testCase": case,
                            "steps": designs[case["id"]],
                        }
                    )
                )
            )
        return {"text": f"已生成 {case['title']} 的场景。", "chatSessionId": None}

    monkeypatch.setattr(plugin_ai_jobs, "run_plugin_ai_turn", model_turn)
    monkeypatch.setattr(plugin_ai_jobs, "_RETRY_DELAYS", (0.0, 0.0, 0.0))
    try:
        runner_host = {"tenantId": "t-1", "projectId": "p-1", "userId": "u-1", "userDisplayName": "Tester"}
        created = runtime.handle_invoke(
            "ai/job-create",
            {
                **VERSION,
                "mode": "cases",
                "apiIds": [login["id"], me["id"]],
                "cases": [
                    {**_ai_case("tc-run-a", "TC-1001"), "title": "登录并查询"},
                    {**_ai_case("tc-run-b", "TC-1002"), "title": "只登录"},
                ],
                "driver": "server",
                "language": "zh",
                "_host": runner_host,
            },
            tenant="t-1",
        )
        assert created["ok"] is True, created
        job_id = created["job"]["id"]
        # The route hook is what starts the runner after the page created the job.
        plugin_ai_jobs.on_plugin_action(
            rt,
            plugin_id=PLUGIN_ID,
            action="ai/job-create",
            payload={"driver": "server", "projectVersionId": "v1"},
            result=created,
            tenant_id="t-1",
            user_id="u-1",
            project_id="p-1",
        )

        def settled() -> dict[str, Any] | None:
            view = runtime.handle_invoke(
                "ai/job-get",
                {"jobId": job_id, **VERSION, "driver": "server", "summary": True, "_host": runner_host},
                tenant="t-1",
            )["job"]
            if view["applied"]:
                return view
            return None

        done = await _wait_for(settled)
    finally:
        PLATFORM_TOOL_REGISTRY.remove_all_for_owner("manifest_ai", PLUGIN_ID)

    # Two cases -> two batches, each a separate model turn (one case per batch / chat session).
    assert len(turns) == 2
    # provider: host 的工具不进 aiJobs.tools 名单、也不在这次注册里（测试台架没提供宿主实现，
    # 注册时按 fail-closed 跳过）：挂载集合只含 t1 工具。
    declared = {
        make_plugin_ai_tool_name(PLUGIN_ID, spec.name)
        for spec in manifest.ai_tools
        if str(getattr(spec, "provider", "t1") or "t1") != "host"
        and spec.name in set(manifest.ai_jobs.tools)
    }
    for index, turn in enumerate(turns):
        assert set(turn["tools"]) == declared
        assert set(turn["job_tools"]) == declared
        # …only the write ones are pre-approved; reads never needed approval. run_cases is the
        # generation self-test's execution tool (mode: write, same runs pipeline as the page)
        # and is approved with the other writes — the turn cannot stop and wait for a human mid-run.
        assert set(turn["auto"]) == {
            make_plugin_ai_tool_name(PLUGIN_ID, name)
            for name in (
                "run_cases",
                "save_scenario",
                "save_test_item",
                "delete_scenario",
                "delete_test_item",
            )
        }
        assert turn["aiJob"]["jobId"] == job_id and turn["aiJob"]["batchIndex"] == index
        assert turn["aiJob"]["driverId"]
        assert turn["max_iters"] == manifest.ai_jobs.max_tool_iters
        assert "可用工具（" in turn["systemPrompt"] and SAVE in turn["systemPrompt"]
    # …the model's saves landed through the registered tool, with the job coordinates attached…
    assert [answer.get("created") for answer in answers] == [True, True], answers
    # …and the job settled with the right counts.
    assert done is not None and done["status"] == "done"
    assert done["progress"]["scenarioCount"] == 2 and done["progress"]["rejectedCount"] == 0
    assert done["progress"]["testItemCount"] == 0 and done["progress"]["reusedCount"] == 0
    assert "已生成 登录并查询 的场景。" in done["summary"]
    assert "已生成 只登录 的场景。" in done["summary"]
    linked = _ok(runtime, "tests/linked-case-ids", VERSION)
    assert set(linked["ids"]) == {"tc-run-a", "tc-run-b"}


async def _wait_for(predicate: Any, timeout: float = 15.0) -> Any:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        found = predicate()
        if found is not None:
            return found
        await asyncio.sleep(0.02)
    raise AssertionError("the job did not settle")


# ---------- the page ----------


# The result-step render pins (summary / rejected list / model notes as plain text / WHTEST-1472
# retry gating) moved to frontend vitest: pages/api-testing/components/AiDialog.test.tsx; the
# zh/en copy pins moved to frontend/src/i18n/parity.test.ts (ui/ was rewritten to React).
def test_prompts_carry_bounded_test_accounts(at: SimpleNamespace) -> None:
    """_host.environmentTestAccounts 进提示词：有界（≤5 环境 × 5 账号）、不传不出现。"""
    prompts = at.ai_prompts
    api = {
        "id": "api-accounts-1",
        "code": "API-2000",
        "name": "登录",
        "method": "POST",
        "path": "/api/login",
        "module": "认证",
        "summary": "账号密码登录",
        "description": "",
        "params": [],
        "bodyExample": "",
        "contentType": "application/json",
    }
    accounts = [
        {
            "environmentId": "env-1",
            "environmentName": "测试环境",
            "isDefault": True,
            "accounts": [{"account": "admin", "password": "admin123", "role": "管理员"}],
        }
    ]
    pack = prompts.build_apis_prompt(apis=[api], version_id="v-1", test_accounts=accounts)
    assert "项目环境里维护的测试账号" in pack["prompt"]
    assert "account: admin | password: admin123 | role: 管理员" in pack["prompt"]
    assert "环境「测试环境」（默认）" in pack["prompt"]

    # 不传（直调 / 未注入）：段不出现。
    plain = prompts.build_apis_prompt(apis=[api], version_id="v-1")
    assert "项目环境里维护的测试账号" not in plain["prompt"]

    # 上限：只带前 5 个环境、每环境只带前 5 个账号。
    many = [
        {
            "environmentId": f"env-{i}",
            "environmentName": f"环境{i}",
            "isDefault": False,
            "accounts": [
                {"account": f"u{i}-a{j}", "password": "p", "role": ""}
                for j in range(6)
            ],
        }
        for i in range(7)
    ]
    bounded = prompts.build_apis_prompt(apis=[api], version_id="v-1", test_accounts=many)
    assert "环境4" in bounded["prompt"] and "环境5" not in bounded["prompt"]
    assert "u0-a4" in bounded["prompt"] and "u0-a5" not in bounded["prompt"]

    english = prompts.build_cases_prompt(
        cases=[_ai_case()], apis=[api], language="en", test_accounts=accounts
    )
    assert "Test accounts configured in the project environments" in english["prompt"]
    assert "account: admin" in english["prompt"]


# ---------- 自测：run_cases / get_run（保存后用页面同一条 runs 管线执行验证） ----------


def _poll_self_test(runtime: Any, run_id: str, timeout: float = 30.0) -> dict[str, Any]:
    """自测工具零等待：轮询 get_run 直到执行收口，回最后一次响应。"""
    deadline = time.monotonic() + timeout
    res = _ok(runtime, "ai/get-run", {"runId": run_id})
    while not res["finished"]:
        assert time.monotonic() < deadline, "self-test run did not finish in time"
        time.sleep(0.05)
        res = _ok(runtime, "ai/get-run", {"runId": run_id})
    return res


def _save_ai_item(runtime: Any, api_id: str, name: str, assertions: list[dict[str, str]]) -> dict[str, Any]:
    return _item(
        runtime,
        "ai/save-test-item",
        {
            "projectVersionId": "v1",
            "apiId": api_id,
            "name": name,
            "assertions": assertions,
        },
    )


def test_self_test_runs_saved_items_and_reports_failed_assertions(
    at: SimpleNamespace, runtime: Any, target: str
) -> None:
    """run_cases 复用 runs 管线：跑完回每条的判定面，失败的断言带期望 / 实际，执行记录可查。"""
    api, _me = _seed(runtime)
    _seed_environment(runtime, target)
    passing = _save_ai_item(
        runtime,
        api["id"],
        "正向-回显",
        [
            {"source": "status", "operator": "eq", "value": "200"},
            {"source": "json", "property": "$.message", "operator": "eq", "value": "ok"},
        ],
    )
    failing = _save_ai_item(
        runtime,
        api["id"],
        "字段-缺失",
        [
            {"source": "status", "operator": "eq", "value": "200"},
            {"source": "json", "property": "$.missing", "operator": "eq", "value": "x"},
        ],
    )
    res = _ok(runtime, "ai/run-cases", {"projectVersionId": "v1", "itemIds": [passing["id"], failing["id"]]})
    res = _poll_self_test(runtime, res["run"]["id"])
    assert res["finished"] is True
    run = res["run"]
    assert run["name"].startswith("AI 自测")
    assert run["passed"] == 1 and run["failed"] == 1
    rows = {row["id"]: row for row in res["results"]}
    passed_row = rows[passing["id"]]
    assert passed_row["status"] == "passed" and passed_row["statusCode"] == 200
    assert passed_row["failedAssertions"] == []
    failed_row = rows[failing["id"]]
    assert failed_row["status"] == "failed" and failed_row["statusCode"] == 200
    assert failed_row["failedAssertions"] == [
        {"source": "json", "property": "$.missing", "operator": "eq", "expected": "x", "actual": ""}
    ]
    # 模型视图只有判定面：请求 / 响应体与提取不进回包。
    assert "request" not in failed_row and "response" not in failed_row
    # 同一次执行出现在执行记录里，名字可认（页面能看也能取消）。
    listed = _ok(runtime, "runs/list", {"projectVersionId": "v1"})["items"]
    assert any(entry["name"].startswith("AI 自测") for entry in listed)


def test_self_test_polling_contract_for_a_still_running_run(
    at: SimpleNamespace, runtime: Any, target: str
) -> None:
    """自测工具零等待（绝不占 worker 主循环，页面轮询与并行工具调用不再被排队的等待吃掉
    预算）：run_cases 启动即回 running，get_run 立即返回当前状态；轮询收口后带每条结果。"""
    api, _me = _seed(runtime)
    _seed_environment(runtime, target)
    scenario = _ok(
        runtime,
        "ai/save-scenario",
        {
            "projectVersionId": "v1",
            "name": "自测等待",
            "steps": [
                {"type": "wait", "ms": 3000},
                {"name": "回显", "apiId": api["id"], "assertions": [{"source": "status", "operator": "eq", "value": "200"}]},
            ],
        },
    )["scenario"]
    res = _invoke(runtime, "ai/run-cases", {"projectVersionId": "v1", "scenarioIds": [scenario["id"]]})
    assert res["run"]["status"] in ("queued", "running")
    assert res["finished"] is False and "results" not in res
    assert "get_run" in res["hint"]
    # get_run 不等待：立即返回，仍在跑的执行只带进度（3 秒等待步骤保证此刻还没跑完）。
    first = _ok(runtime, "ai/get-run", {"runId": res["run"]["id"]})
    assert first["finished"] is False and "results" not in first and "hint" in first
    res = _poll_self_test(runtime, res["run"]["id"])
    scenario_row = res["results"][0]
    assert scenario_row["kind"] == "scenario" and scenario_row["status"] == "passed"
    assert scenario_row["steps"][0]["name"].startswith("等待")
    assert scenario_row["steps"][1]["status"] == "passed"


def test_self_test_get_run_merges_multiple_run_ids_and_caps_the_batch(
    at: SimpleNamespace, runtime: Any, target: str
) -> None:
    """runIds 把多批执行合并进一次查询（模型一轮一个调用即可收口全部批次）；上限 30 个。"""
    api, _me = _seed(runtime)
    _seed_environment(runtime, target)
    first = _save_ai_item(runtime, api["id"], "第一条", [{"source": "status", "operator": "eq", "value": "200"}])
    second = _save_ai_item(runtime, api["id"], "第二条", [{"source": "status", "operator": "eq", "value": "201"}])
    run_a = _ok(runtime, "ai/run-cases", {"projectVersionId": "v1", "itemIds": [first["id"]]})["run"]["id"]
    _poll_self_test(runtime, run_a)
    run_b = _ok(runtime, "ai/run-cases", {"projectVersionId": "v1", "itemIds": [second["id"]]})["run"]["id"]
    _poll_self_test(runtime, run_b)
    merged = _ok(runtime, "ai/get-run", {"runIds": [run_a, run_b]})
    assert merged["pending"] == 0
    assert [entry["finished"] for entry in merged["runs"]] == [True, True]
    assert [entry["run"]["id"] for entry in merged["runs"]] == [run_a, run_b]
    assert [entry["results"][0]["name"] for entry in merged["runs"]] == ["第一条", "第二条"]
    # 重复 id 去重成一次；超出上限直接拒绝。
    deduped = _ok(runtime, "ai/get-run", {"runIds": [run_a, run_a]})
    assert [entry["run"]["id"] for entry in deduped["runs"]] == [run_a]
    capped = _invoke(
        runtime, "ai/get-run", {"runIds": [f"run-{i}" for i in range(31)]}
    )
    assert capped["code"] == "invalid_input" and "最多" in capped["message"]


def test_self_test_refuses_without_targets_or_environment_and_reports_connection_errors(
    at: SimpleNamespace, runtime: Any, target: str
) -> None:
    api, _me = _seed(runtime)
    item = _save_ai_item(runtime, api["id"], "正向-回显", [{"source": "status", "operator": "eq", "value": "200"}])
    # 没给任何目标：直接拒绝，不让模型空跑一次执行。
    refused = _invoke(runtime, "ai/run-cases", {"projectVersionId": "v1"})
    assert refused["code"] == "invalid_input"
    # 没有任何环境（页面同一条回退也兜不住）：invalid_input，模型按提示词标未验证。
    refused = _invoke(runtime, "ai/run-cases", {"projectVersionId": "v1", "itemIds": [item["id"]]})
    assert refused["code"] == "invalid_input" and "执行环境" in refused["message"]
    # 目标连不上：执行照常落库，结果行把连接错误如实带回来（不重试、不吞掉）。
    _seed_environment(runtime, "http://127.0.0.1:1")
    res = _ok(runtime, "ai/run-cases", {"projectVersionId": "v1", "itemIds": [item["id"]]})
    res = _poll_self_test(runtime, res["run"]["id"])
    assert res["finished"] is True
    row = res["results"][0]
    assert row["status"] == "error" and row["statusCode"] is None
    assert row["error"]


def test_self_test_results_keep_credentials_masked(
    at: SimpleNamespace, runtime: Any, target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """失败断言的期望 / 实际沿用执行侧同一脱敏口径：已知 secret 出不去。"""
    secret = "selftest-SECRET-9001"
    # 本模块没有主套件的模块级 seal-key 夹具：secret 变量要落盘就得有一个密钥（主套件同款）。
    monkeypatch.setenv("WHARTTEST_PLUGIN_SEAL_KEY", base64.b64encode(os.urandom(32)).decode("ascii"))
    api, _me = _seed(runtime)
    _seed_environment(
        runtime, target, variables=[{"key": "token", "value": secret, "secret": True}]
    )
    item = _save_ai_item(
        runtime,
        api["id"],
        "查询-缺参",
        [
            {"source": "status", "operator": "eq", "value": "200"},
            {"source": "json", "property": "$.query.q", "operator": "eq", "value": "{{token}}"},
        ],
    )
    res = _ok(runtime, "ai/run-cases", {"projectVersionId": "v1", "itemIds": [item["id"]]})
    res = _poll_self_test(runtime, res["run"]["id"])
    assert res["finished"] is True
    failed = res["results"][0]["failedAssertions"]
    assert failed[0]["expected"] == MASK
    assert failed[0]["actual"] == ""
    assert secret not in json.dumps(res)


def test_prompts_demand_the_self_test_loop_with_registered_tool_names(
    at: SimpleNamespace,
) -> None:
    """两种模式 × 两种语言的提示词都点名注册后的工具名，并钉住两轮修正与未验证口径。"""
    prompts = at.ai_prompts
    api = {"id": "a-1", "code": "API-1", "method": "GET", "path": "/x"}
    case = {"code": "C-1", "title": "登录", "steps": [{"action": "打开", "expected": "成功"}]}
    for language in ("zh", "en"):
        packs = [
            prompts.build_cases_prompt(cases=[case], apis=[api], version_id="v1", language=language),
            prompts.build_apis_prompt(apis=[api], version_id="v1", language=language),
        ]
        for pack in packs:
            text = pack["prompt"] + pack["systemPrompt"]
            assert RUN_CASES in text, language
            assert GET_RUN in text, language
            if language == "zh":
                assert "最多修正两轮" in text and "未验证" in text
                assert "负向用例" in text
            else:
                assert "TWO fix rounds" in text and "NOT VERIFIED" in text


# ---------- 生成任务指定的执行环境（弹窗选择 → 任务落库 → 提示词钉死 → 自测按它执行） ----------


def test_prompt_pins_the_job_environment_for_self_tests(at: SimpleNamespace) -> None:
    """任务指定环境时提示词钉死 environmentId，不再让模型去环境清单里自选。"""
    prompts = at.ai_prompts
    api = {"id": "a-1", "code": "API-1", "method": "GET", "path": "/x"}
    case = {"code": "C-1", "title": "登录", "steps": [{"action": "打开", "expected": "成功"}]}
    for language, pinned, fallback in (
        ("zh", "environmentId 一律传「env-9」", "environmentId 用"),
        ("en", '`environmentId` = "env-9"', "`environmentId` from"),
    ):
        packs = [
            prompts.build_cases_prompt(
                cases=[case], apis=[api], version_id="v1", language=language,
                environment_id="env-9", environment_name="预发",
            ),
            prompts.build_apis_prompt(
                apis=[api], version_id="v1", language=language, environment_id="env-9"
            ),
        ]
        for pack in packs:
            assert pinned in pack["prompt"], language
            assert fallback not in pack["prompt"], language
        # 名称按不可信参考数据进提示词（worker 侧已清洗限长，这里是落库后的快照）。
        assert "预发" in packs[0]["prompt"], language
        # 没有指定环境时保持原回退口径。
        plain = prompts.build_apis_prompt(apis=[api], version_id="v1", language=language)
        assert fallback in plain["prompt"], language
        assert "env-9" not in plain["prompt"], language


def test_job_create_keeps_the_pinned_environment(at: SimpleNamespace, runtime: Any) -> None:
    """弹窗选择的环境随任务落库：job 视图与批次提示词都带它；没选时留空、回退不变。"""
    login, _me = _seed(runtime)
    # dispatch 已按 payload.environmentId 解析注入 `_host.environment`（页面执行同一门），
    # 名称快照从这里抓；id 对不上注入环境时不冒认名称。
    pinned = {"id": "env-staging", "name": "预发环境", "baseUrl": "https://staging.example"}
    res = runtime.handle_invoke(
        "ai/job-create",
        {
            **VERSION,
            "mode": "apis",
            "apiIds": [login["id"]],
            "language": "zh",
            "environmentId": "env-staging",
            "_host": {**_host(), "environment": pinned},
        },
        tenant="t-1",
    )
    assert res["ok"] is True, res
    job = res["job"]
    assert job["environmentId"] == "env-staging" and job["environmentName"] == "预发环境"
    prep = _ok(runtime, "ai/prepare-generate", {"jobId": job["id"], "batchIndex": 0, **VERSION})
    assert prep["environmentId"] == "env-staging"
    assert "environmentId 一律传「env-staging」" in prep["prompt"]
    other = runtime.handle_invoke(
        "ai/job-create",
        {
            **VERSION,
            "mode": "apis",
            "apiIds": [login["id"]],
            "language": "zh",
            "environmentId": "env-other",
            "_host": {**_host(), "environment": pinned},
        },
        tenant="t-1",
    )
    assert other["ok"] is True, other
    assert other["job"]["environmentId"] == "env-other"
    assert other["job"]["environmentName"] == ""
    # 不带 environmentId（升级前行为）：两列留空，提示词不含钉死段。
    plain = _job(runtime, {"mode": "apis", "apiIds": [login["id"]]})
    assert plain["environmentId"] == "" and plain["environmentName"] == ""


def test_self_test_runs_on_the_host_injected_environment(
    at: SimpleNamespace, runtime: Any, target: str
) -> None:
    """生成回合的 aiTool 自测：宿主注入的任务环境直接用，payload id 不一致拒绝（防串环境）。"""
    api, _me = _seed(runtime)
    # 项目配置里的环境（`_host.environment` 是宿主解析好的执行视图，不经插件旧库）。
    pinned = {"id": "env-job", "name": "预发环境", "baseUrl": target, "variables": [], "headers": []}
    item = _save_ai_item(
        runtime,
        api["id"],
        "正向-回显",
        [{"source": "status", "operator": "eq", "value": "200"}],
    )
    host = {**_host(), "environment": pinned}
    res = runtime.handle_invoke(
        "ai/run-cases", {"projectVersionId": "v1", "itemIds": [item["id"]], "_host": host}, tenant="t-1"
    )
    assert res["ok"] is True, res
    res = _poll_self_test(runtime, res["run"]["id"])
    assert res["finished"] is True
    assert res["run"]["environmentName"] == "预发环境"
    assert res["results"][0]["statusCode"] == 200
    # 模型从环境摘要里挑了别的 id：environment_unavailable，不允许悄悄换环境执行。
    mismatch = runtime.handle_invoke(
        "ai/run-cases",
        {"projectVersionId": "v1", "itemIds": [item["id"]], "environmentId": "env-other", "_host": host},
        tenant="t-1",
    )
    assert mismatch["ok"] is False and mismatch["code"] == "environment_unavailable"


# ---------- WHTEST-2289 回归：真实 AI host 形状（无 outboundTargets / 无 environment） ----------


def _self_test_registration(
    runtime: Any,
    manifest: Any,
    *,
    target_url: str,
    allowed_targets: list[str],
) -> tuple[Any, Any]:
    """宿主 AI 工具通道的真实注册：富化函数接服务端实现，worker 在本进程内。"""
    from wharttest_server.plugin_ai_service import enrich_plugin_ai_tool_host_scope

    async def _resolve(_tenant: str, _project: str, environment_id: str) -> dict[str, Any]:
        # 项目配置运行时视图（service_environments.resolve_environment_runtime 的桩形状）。
        return {"id": environment_id, "name": "项目环境", "baseUrl": target_url, "variables": [], "headers": []}

    rt = SimpleNamespace(
        host=SimpleNamespace(entries=[SimpleNamespace(id=PLUGIN_ID, manifest=manifest)]),
        core=SimpleNamespace(
            identity=SimpleNamespace(
                get_project_policy=lambda _project: SimpleNamespace(
                    outbound=SimpleNamespace(allowed_targets=allowed_targets)
                )
            ),
            project_config=SimpleNamespace(resolve_environment_runtime=_resolve),
        ),
    )

    class _Client:
        async def invoke(
            self, action: str, payload: dict[str, Any], tenant: str = "t-1", timeout: float = 60.0
        ) -> dict[str, Any]:
            return runtime.handle_invoke(action, payload, tenant=tenant)

    host = SimpleNamespace(
        entries=[SimpleNamespace(id=PLUGIN_ID, state="active", manifest=manifest)],
        contributions=[SimpleNamespace(plugin_id=PLUGIN_ID, point="t1.client", value=_Client())],
    )
    registered = register_active_plugin_ai_tools(
        host,
        action_authorizer=lambda _pid, _action: True,
        host_scope_enricher=lambda plugin_id, scope, body: enrich_plugin_ai_tool_host_scope(
            rt, plugin_id, scope, body
        ),
    )
    return registered, host


def _real_ai_pinned_context(target: str) -> dict[str, Any]:
    """平台 AI 对话 / MCP 外部 agent 注入的真实 `_host` 形状：身份 + 项目坐标 + AI 只读环境
    摘要，没有 outboundTargets、没有 environment（WHTEST-2289 的病灶正是缺这两样）。"""
    return {
        "tenantId": "t-1",
        "projectId": "p-1",
        "userId": "u-Tester",
        "userDisplayName": "Tester",
        "environmentSummaries": [
            {"id": "env-proj-1", "name": "项目环境", "baseUrl": target, "isDefault": True}
        ],
    }


async def test_self_test_survives_the_real_ai_host_shape(
    at: SimpleNamespace, runtime: Any, target: str
) -> None:
    """真实 AI 回合形状端到端跑通自测：项目环境 id 由宿主富化解析，白名单来自项目策略——
    不种插件旧库环境、不手工拼 `_host`，缺了宿主富化这条路径必败（单子复现的两种结局）。"""
    api, _me = _seed(runtime)
    item = _save_ai_item(
        runtime, api["id"], "正向-回显", [{"source": "status", "operator": "eq", "value": "200"}]
    )
    manifest = PluginManifest.model_validate(MANIFEST)
    registered, _host_obj = _self_test_registration(
        runtime,
        manifest,
        target_url=target,
        allowed_targets=["127.0.0.0/8", "::1", "localhost"],
    )
    try:
        assert RUN_CASES in registered
        tool = get_platform_tool(RUN_CASES)
        poll_tool = get_platform_tool(GET_RUN)
        with plugin_tool_host_context(_real_ai_pinned_context(target)):
            res = await tool.handler(
                tool.input_model.model_validate(
                    {
                        "projectVersionId": "v1",
                        "itemIds": [item["id"]],
                        "environmentId": "env-proj-1",
                    }
                )
            )
            while not res.get("finished"):
                await asyncio.sleep(0.05)
                res = await poll_tool.handler(
                    poll_tool.input_model.model_validate({"runId": res["run"]["id"]})
                )
    finally:
        PLATFORM_TOOL_REGISTRY.remove_all_for_owner("manifest_ai", PLUGIN_ID)
    assert res.get("ok") is True, res
    assert res["finished"] is True and res["run"]["passed"] == 1, res
    assert res["run"]["environmentName"] == "项目环境", res
    assert res["results"][0]["status"] == "passed" and res["results"][0]["statusCode"] == 200, res


async def test_self_test_on_an_empty_project_whitelist_stays_denied(
    at: SimpleNamespace, runtime: Any, target: str
) -> None:
    """白名单为空的项目：自测照常落库执行，但每条请求被守卫如实拒绝（fail-closed 不放宽）。"""
    api, _me = _seed(runtime)
    item = _save_ai_item(
        runtime, api["id"], "正向-回显", [{"source": "status", "operator": "eq", "value": "200"}]
    )
    manifest = PluginManifest.model_validate(MANIFEST)
    registered, _host_obj = _self_test_registration(
        runtime, manifest, target_url=target, allowed_targets=[]
    )
    try:
        tool = get_platform_tool(RUN_CASES)
        poll_tool = get_platform_tool(GET_RUN)
        with plugin_tool_host_context(_real_ai_pinned_context(target)):
            res = await tool.handler(
                tool.input_model.model_validate(
                    {
                        "projectVersionId": "v1",
                        "itemIds": [item["id"]],
                        "environmentId": "env-proj-1",
                    }
                )
            )
            while not res.get("finished"):
                await asyncio.sleep(0.05)
                res = await poll_tool.handler(
                    poll_tool.input_model.model_validate({"runId": res["run"]["id"]})
                )
    finally:
        PLATFORM_TOOL_REGISTRY.remove_all_for_owner("manifest_ai", PLUGIN_ID)
    assert res.get("ok") is True, res
    assert res["finished"] is True and res["run"]["passed"] == 0
    row = res["results"][0]
    assert row["status"] == "error" and "target_not_allowed" in row["error"]


# ---------- 保存边的变量来源校验与提取值旁路（「登录拿 token → 写环境」闭环的两半） ----------


def _summary_host(**extra: Any) -> dict[str, Any]:
    """带环境摘要的 `_host`（校验只在有环境信息时运行；摘要内容与本用例无关）。"""
    return {
        **_host(),
        "environmentSummaries": [
            {
                "id": "env-1",
                "name": "测试环境",
                "variables": [{"key": "envOnly", "value": "e"}],
                "globalVariables": [],
            }
        ],
        **extra,
    }


def test_save_test_item_rejects_unsourced_references(runtime: Any) -> None:
    """引用 {{token}} 而环境与提取都不提供：保存被拒，消息给出三条修复路径。"""
    api, _me_api = _seed(runtime)
    res = runtime.handle_invoke(
        "ai/save-test-item",
        {
            **VERSION,
            "apiId": api["id"],
            "name": "带令牌的正向用例",
            "request": {"headers": [{"key": "Authorization", "value": "Bearer {{token}}"}]},
            "assertions": [_status_200()],
            "_host": _summary_host(),
        },
    )
    assert res["ok"] is False and res["code"] == "variable_unresolved"
    assert "token" in res["message"] and "set_environment_variables" in res["message"]
    # 环境信息完全缺失（无摘要、无注入环境）时校验跳过：存量数据 / 旧库环境的引用不误伤
    legacy = runtime.handle_invoke(
        "ai/save-test-item",
        {
            **VERSION,
            "apiId": api["id"],
            "name": "旧路径的带令牌用例",
            "request": {"headers": [{"key": "Authorization", "value": "Bearer {{token}}"}]},
            "assertions": [{"source": "status", "operator": "eq", "value": "201"}],
            "_host": _host(),
        },
    )
    assert legacy["ok"] is True


def test_save_test_item_accepts_environment_layer_sources(runtime: Any) -> None:
    """环境层来源：宿主注入的合并运行时环境（全局打底 + 环境覆盖已并好）与摘要的全局段都算。"""
    api, _me_api = _seed(runtime)
    merged_host = {
        **_host(),
        "environment": {"id": "env-1", "variables": [{"key": "token", "value": "t"}]},
    }
    assert runtime.handle_invoke(
        "ai/save-test-item",
        {
            **VERSION,
            "apiId": api["id"],
            "name": "环境变量提供的令牌",
            "request": {"headers": [{"key": "Authorization", "value": "Bearer {{token}}"}]},
            "assertions": [_status_200()],
            "_host": merged_host,
        },
    )["ok"] is True
    summary_host = {
        **_host(),
        "environmentSummaries": [
            {
                "id": "env-1",
                "name": "测试环境",
                "variables": [],
                "globalVariables": [{"key": "tenantId", "value": "acme"}],
            }
        ],
    }
    assert runtime.handle_invoke(
        "ai/save-test-item",
        {
            **VERSION,
            "apiId": api["id"],
            "name": "全局变量提供的租户",
            "request": {"query": [{"key": "tenant", "value": "{{tenantId}}"}]},
            "assertions": [_status_200()],
            "_host": summary_host,
        },
    )["ok"] is True


def test_save_test_item_accepts_own_extracts_as_sources(runtime: Any) -> None:
    api, _me_api = _seed(runtime)
    assert runtime.handle_invoke(
        "ai/save-test-item",
        {
            **VERSION,
            "apiId": api["id"],
            "name": "自提取的正向用例",
            "request": {"headers": [{"key": "Authorization", "value": "Bearer {{token}}"}]},
            "assertions": [_status_200()],
            "extracts": [{"variable": "token", "source": "json", "property": "$.token"}],
            "_host": _summary_host(),
        },
    )["ok"] is True


def test_item_update_keeps_existing_extracts_as_sources(runtime: Any) -> None:
    """更新「只改给出的字段」：既有用例未提及的既有提取保留原样，对本次提交的引用同样是来源。"""
    api, _me_api = _seed(runtime)
    item = _item(
        runtime,
        "ai/save-test-item",
        {
            **VERSION,
            "apiId": api["id"],
            "name": "登录拿令牌",
            "request": {"method": "POST", "path": "/api/login"},
            "assertions": [_status_200()],
            "extracts": [{"variable": "token", "source": "json", "property": "$.token"}],
        },
    )
    assert runtime.handle_invoke(
        "ai/save-test-item",
        {
            **VERSION,
            "id": item["id"],
            "request": {"headers": [{"key": "Authorization", "value": "Bearer {{token}}"}]},
            "_host": _summary_host(),
        },
    )["ok"] is True


def test_save_scenario_validates_step_references_against_step_sources(runtime: Any) -> None:
    """场景：步骤提取与 case 步骤引用用例的提取都是来源；无来源的引用整次拒绝。"""
    login, me = _seed(runtime)
    assert runtime.handle_invoke(
        "ai/save-scenario",
        {
            **VERSION,
            "name": "登录后查当前用户",
            "steps": [
                _login(login["id"]),
                _me(
                    me["id"],
                    request={"headers": [{"key": "Authorization", "value": "Bearer {{token}}"}]},
                ),
            ],
            "_host": _summary_host(),
        },
    )["ok"] is True
    bad = runtime.handle_invoke(
        "ai/save-scenario",
        {
            **VERSION,
            "name": "缺来源的场景",
            "steps": [
                _me(
                    me["id"],
                    request={"headers": [{"key": "X-Order", "value": "{{orderId}}"}]},
                )
            ],
            "_host": _summary_host(),
        },
    )
    assert bad["ok"] is False and bad["code"] == "variable_unresolved"
    assert "orderId" in bad["message"]


def test_scenario_update_keeps_existing_dataset_columns_as_sources(runtime: Any) -> None:
    """更新场景整体替换步骤：引用指向保存时已有的数据集列仍是合法来源。"""
    api = _item(
        runtime,
        "apis/create",
        {**VERSION, "name": "订单", "method": "GET", "path": "/api/orders"},
    )
    steps = [
        {
            "type": "api",
            "name": "按订单号查询",
            "apiId": api["id"],
            "request": {"headers": [{"key": "X-Order", "value": "{{orderId}}"}]},
            "assertions": [_status_200()],
        }
    ]
    scenario = _item(
        runtime,
        "scenarios/create",
        {
            "projectVersionId": "v1",
            "name": "订单遍历",
            "steps": steps,
            "dataset": {"filename": "o.csv", "columns": ["orderId"], "rows": [["9"]]},
        },
    )
    assert runtime.handle_invoke(
        "ai/save-scenario",
        {**VERSION, "id": scenario["id"], "steps": steps, "_host": _summary_host()},
    )["ok"] is True


def test_environment_tool_surfaces_global_variables(runtime: Any) -> None:
    """环境读工具把全局变量段带出来（两层视图：模型判断引用有没有来源 / 该写到哪一层）。"""
    host = {
        **_host(),
        "environmentSummaries": [
            {
                "id": "env-1",
                "name": "测试环境",
                "baseUrl": "http://x",
                "isDefault": True,
                "variables": [{"key": "envOnly", "value": "e"}],
                "globalVariables": [{"key": "shared", "value": "g"}],
                "headerNames": [],
                "functionNames": [],
                "database": None,
                "testAccounts": [],
            }
        ],
    }
    res = runtime.handle_invoke("ai/get-environment", {"_host": host})
    assert res["ok"] is True and res["available"] is True
    item = res["items"][0]
    assert {entry["key"] for entry in item["variables"]} == {"envOnly"}
    assert {entry["key"] for entry in item["globalVariables"]} == {"shared"}


def test_extracted_values_round_trip(at: SimpleNamespace, runtime: Any) -> None:
    runtime._record_extracted("run-a", {"token": "v" * 600})
    values = runtime._extracted_values("run-a")
    assert values["token"] == "v" * at.worker.AI_TOOL_EXTRACTED_MAX_VALUE_CHARS
    assert len(runtime._extracted_values("run-a")) == 1


def test_extracted_cache_evicts_oldest_beyond_capacity(at: SimpleNamespace, runtime: Any) -> None:
    capacity = at.worker.AI_TOOL_EXTRACTED_CACHE_RUNS
    runtime._record_extracted("run-first", {"token": "first"})
    for index in range(capacity + 3):
        runtime._record_extracted(f"run-{index}", {"k": str(index)})
    assert runtime._extracted_values("run-first") == {}


def test_self_test_echoes_extracted_values_raw_in_tool_view_but_masked_on_disk(
    at: SimpleNamespace, runtime: Any, target: str
) -> None:
    """get_run 带原始提取值（进程内旁路）；落库的提取预览与响应体对凭据形名字仍是掩码——
    原始值只走工具回包这一条路，执行记录里出不去。"""
    _api, me = _seed(runtime)
    _seed_environment(runtime, target)
    item = _item(
        runtime,
        "ai/save-test-item",
        {
            **VERSION,
            "apiId": me["id"],
            "name": "查当前用户拿令牌",
            "assertions": [_status_200()],
            "extracts": [{"variable": "token", "source": "json", "property": "$.token"}],
        },
    )
    res = _ok(runtime, "ai/run-cases", {"projectVersionId": "v1", "itemIds": [item["id"]]})
    res = _poll_self_test(runtime, res["run"]["id"])
    assert res["finished"] is True and res["run"]["passed"] == 1
    # 目标服务的 catch-all 路由把 token 放在响应顶层（{"token": "tok-live-123456"}）
    login_token = "tok-live-123456"
    assert res["extractedVariables"] == {"token": login_token}
    # 落库侧（页面 runs/get）不带原始值：body / extracts 预览按凭据形名字掩码
    stored = _item(runtime, "runs/get", {"id": res["run"]["id"]})
    assert login_token not in json.dumps(stored, ensure_ascii=False)
    # 旁路缓存丢了（重启 / TTL 过期）时工具回包不给假值，变量名单仍在每行的 extracts 里
    runtime._extracted.clear()
    degraded = _ok(runtime, "ai/get-run", {"runId": res["run"]["id"]})
    assert "extractedVariables" not in degraded
    extracts = degraded["results"][0]["extracts"]
    assert any(entry["variable"] == "token" for entry in extracts)


# ---------- multipart file parts bound to persisted base/project files ----------


class _FakeHostFiles:
    """In-memory stand-in for the SDK HostFilesClient (base file service reverse RPC)."""

    def __init__(self, items: list[dict[str, Any]] | None = None) -> None:
        self.items: list[dict[str, Any]] = list(items or [])
        self.created: list[dict[str, Any]] = []
        self.metadata_calls: list[str] = []
        self.list_calls: list[str | None] = []

    def metadata(self, file_id: str) -> dict[str, Any] | None:
        self.metadata_calls.append(file_id)
        for item in self.items:
            if item["id"] == file_id:
                return item
        return None

    def list_files(self, *, purpose: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        self.list_calls.append(purpose)
        rows = [
            item
            for item in self.items
            if purpose is None or item.get("purpose") == purpose
        ]
        return [dict(item) for item in rows[:limit]]

    def create_sample_document(
        self,
        *,
        kind: str,
        title: str,
        body: str,
        filename: str = "",
        purpose: str = "api-testing",
    ) -> dict[str, Any]:
        index = len(self.created) + 1
        item = {
            "id": f"fl-sample-{index}",
            "filename": filename or f"{title}.{ 'md' if kind == 'markdown' else 'docx'}",
            "contentType": (
                "text/markdown"
                if kind == "markdown"
                else "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            ),
            "size": len(body.encode("utf-8")),
            "purpose": purpose,
            "projectId": "p-1",
        }
        self.items.append(item)
        self.created.append({"kind": kind, "title": title, "body": body, "item": item})
        return item


def _multipart_request(parts: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "method": "POST",
        "path": "/upload",
        "bodyType": "multipart",
        "body": json.dumps(parts, ensure_ascii=False, separators=(",", ":")),
    }


def test_ai_save_test_item_generates_and_persists_missing_multipart_file(
    runtime: Any,
) -> None:
    """模型给的 multipart 文件字段没有可用文件时：生成并持久化示例文档，保存的用例自带 fileId。"""
    api, _me_api = _seed(runtime)
    files = _FakeHostFiles()
    res = runtime.handle_invoke(
        "ai/save-test-item",
        {
            **VERSION,
            "apiId": api["id"],
            "name": "上传知识库文档",
            "request": _multipart_request(
                [
                    {"key": "file", "type": "file", "filename": "知识库说明.docx", "enabled": True},
                    {"key": "note", "type": "text", "value": "v1", "enabled": True},
                ]
            ),
            "assertions": [_status_200()],
            "_host": _host(),
        },
        host_files=files,
    )
    assert res["ok"] is True, res
    assert len(files.created) == 1
    created = files.created[0]
    assert created["kind"] == "docx" and created["title"] == "file"
    assert created["item"]["purpose"] == "api-testing"
    assert "示例文档" in created["body"]

    stored = _item(runtime, "tests/get", {"id": res["item"]["id"]})
    request = stored["request"]
    assert request["bodyType"] == "multipart"
    assert request["contentType"] == "multipart/form-data"
    parts = json.loads(request["body"])
    assert parts[0] == {
        "key": "file",
        "type": "file",
        "filename": "知识库说明.docx",
        "enabled": True,
        "fileId": "fl-sample-1",
    }
    assert parts[1] == {"key": "note", "type": "text", "value": "v1", "enabled": True}
    # The request body stays metadata-only (no bytes persisted in the saved test item).
    assert "contentBase64" not in request["body"]


def test_ai_save_scenario_reuses_project_files_and_replaces_unknown_ids(
    runtime: Any,
) -> None:
    """场景步骤优先复用项目 api-testing 文件；无效 fileId 被替换为可用文件，不再保留旧 id。"""
    api, me_api = _seed(runtime)
    files = _FakeHostFiles(
        [
            {
                "id": "fl-existing-1",
                "filename": "现有样例.md",
                "contentType": "text/markdown",
                "purpose": "api-testing",
                "projectId": "p-1",
            }
        ]
    )
    res = runtime.handle_invoke(
        "ai/save-scenario",
        {
            **VERSION,
            "name": "知识库上传流程",
            "steps": [
                {
                    "name": "上传规范文档",
                    "apiId": api["id"],
                    "request": _multipart_request(
                        [{"key": "file", "type": "file", "fileId": "fl-missing", "filename": "规范.docx", "enabled": True}]
                    ),
                    "assertions": [_status_200()],
                },
                {
                    "name": "上传已选文件",
                    "apiId": me_api["id"],
                    "request": _multipart_request(
                        [{"key": "avatar", "type": "file", "fileId": "fl-existing-1", "filename": "x.png", "enabled": True}]
                    ),
                    "assertions": [_status_200()],
                },
            ],
            "_host": _host(),
        },
        host_files=files,
    )
    assert res["ok"] is True, res
    assert "fl-missing" in files.metadata_calls and "fl-existing-1" in files.metadata_calls
    assert files.created == [] and files.list_calls == ["api-testing"]

    stored = _item(runtime, "scenarios/get", {"id": res["scenario"]["id"]})
    steps = stored["steps"]
    first = json.loads(steps[0]["request"]["body"])
    assert first[0]["fileId"] == "fl-existing-1"
    assert first[0]["filename"] == "现有样例.md"
    second = json.loads(steps[1]["request"]["body"])
    assert second[0]["fileId"] == "fl-existing-1"
    assert second[0]["filename"] == "现有样例.md"
    assert all(step["request"]["bodyType"] == "multipart" for step in steps)


def test_ai_save_scenario_generates_markdown_sample_for_markdown_filename(runtime: Any) -> None:
    api, _me_api = _seed(runtime)
    files = _FakeHostFiles()
    res = runtime.handle_invoke(
        "ai/save-scenario",
        {
            **VERSION,
            "name": "上传 Markdown",
            "steps": [
                {
                    "name": "上传说明",
                    "apiId": api["id"],
                    "request": _multipart_request(
                        [{"key": "doc", "type": "file", "filename": "说明.md", "enabled": True}]
                    ),
                    "assertions": [_status_200()],
                }
            ],
            "_host": _host(),
        },
        host_files=files,
    )
    assert res["ok"] is True, res
    assert len(files.created) == 1
    assert files.created[0]["kind"] == "markdown"
    assert files.created[0]["item"]["filename"] == "说明.md"
    stored = _item(runtime, "scenarios/get", {"id": res["scenario"]["id"]})
    part = json.loads(stored["steps"][0]["request"]["body"])[0]
    assert part["fileId"] == "fl-sample-1" and part["type"] == "file"

def test_ai_delete_api_supports_single_and_batch(runtime: Any) -> None:
    login, me = _seed(runtime)
    direct = _ok(runtime, "ai/delete-api", {"id": login["id"]})
    assert direct["ok"] is True and direct["removedCases"] == 0
    remaining = _ok(runtime, "apis/list", VERSION)["items"]
    assert [item["id"] for item in remaining] == [me["id"]]
    batch = _ok(runtime, "ai/delete-api", {"ids": [me["id"], "missing-api"]})
    assert batch["deleted"] == 1
    assert _ok(runtime, "apis/list", VERSION)["items"] == []


def test_ai_save_api_creates_updates_and_dedupes_by_method_path(runtime: Any) -> None:
    first = _ok(runtime, "ai/save-api", {**VERSION, "name": "登录", "method": "POST", "path": "/api/login"})
    assert first["created"] is True
    again = _ok(runtime, "ai/save-api", {**VERSION, "name": "登录新", "method": "post", "path": "/api/login"})
    assert again["created"] is False and again["duplicate"] is True
    assert again["item"]["id"] == first["item"]["id"]
    updated = _ok(runtime, "ai/save-api", {"id": first["item"]["id"], "name": "登录改名"})
    assert updated["created"] is False and updated["item"]["name"] == "登录改名"
    runs = _ok(runtime, "ai/list-runs", VERSION)
    assert runs["items"] == [] and runs["total"] == 0
