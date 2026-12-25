"""wharttest__ui_goal_suggest / wharttest__ui_locator_suggest（t-1209 纯生成转交链路）。

覆盖（分两层，都不做真实模型调用）：
- worker 确定性动作：``ai/parse-goal``（剥围栏 / 引号，不落库）、``ai/prepare-goal`` 的 draft
  草稿入参（未保存用例按编辑器内容组装提示词；与 caseId / caseCode 二选一）、目标 / 定位器
  推荐占位 kind（goal_suggest_job / locator_suggest_job）在 page-runs 通道的占位 / 认领 / 删行；
- 工具编排（packages/ai，桩模型 + 桩派发）：页面转交占位扫描认领 → prepare → 一次性模型 →
  parse → 生成文本回填占位 progress.result（status=done，不删行、不落库）；草稿优先于
  caseId；busy 拒绝；模型失败 / 空结果回填 status=error；定位器无占位且无意图报可读错误。
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from wharttest_ai.ui_automation_tools import (
    UI_GOAL_SUGGEST_TOOL_NAME,
    UI_LOCATOR_SUGGEST_TOOL_NAME,
    UiGoalSuggestInput,
    UiLocatorSuggestInput,
    build_ui_automation_tools,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "bundled-plugins" / "ui-automation" / "backend"


def _load_modules() -> dict[str, Any]:
    """Load ui-automation modules under isolated sys.modules aliases (同 bundled_plugin 测试口径)。"""
    plugin_path = str(BACKEND_DIR)
    cache_key = "_wharttest_ui_automation_loaded"
    cached = sys.modules.get(cache_key)
    if cached is not None:
        return cached  # type: ignore[return-value]
    prev_path = list(sys.path)
    saved_collisions: dict[str, Any] = {}
    local_names = (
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
    for name in local_names:
        if name in sys.modules:
            saved_collisions[name] = sys.modules.pop(name)
    sys.path.insert(0, plugin_path)
    loaded: dict[str, Any] = {}
    try:
        for name in local_names:
            spec = importlib.util.spec_from_file_location(name, BACKEND_DIR / f"{name}.py")
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            sys.modules[name] = mod
            spec.loader.exec_module(mod)
            loaded[name] = mod
    finally:
        sys.path[:] = prev_path
        for name in local_names:
            sys.modules.pop(name, None)
        sys.modules.update(saved_collisions)
    sys.modules[cache_key] = loaded  # type: ignore[assignment]
    return loaded


def _run(coro: Any) -> dict[str, Any]:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


# ---------- worker 确定性动作（ai/parse-goal、ai/prepare-goal draft、page-run kinds） ----------

def _worker_env(tmp_path: Path) -> Any:
    mods = _load_modules()
    store = mods["store"].UiAutomationStore(Path(tmp_path) / "ua-data")
    rt = mods["worker"].UiAutomationRuntime(store)
    host = {"tenantId": "t-1", "projectId": "p-ui", "userId": "u-1", "userDisplayName": "Alice"}
    return SimpleNamespace(mods=mods, store=store, rt=rt, host=host)


def test_ai_parse_goal_strips_fences_and_quotes_without_persisting(tmp_path: Path) -> None:
    env = _worker_env(tmp_path)
    res = env.rt.handle_invoke("ai/parse-goal", {"_host": env.host, "content": "```text\n打开登录页并验证跳转\n```"})
    assert res["ok"] is True and res["goal"] == "打开登录页并验证跳转"
    quoted = env.rt.handle_invoke("ai/parse-goal", {"_host": env.host, "content": "“带引号包装的目标”"})
    assert quoted["goal"] == "带引号包装的目标"
    assert env.rt.handle_invoke("ai/parse-goal", {"_host": env.host, "content": "   "})["goal"] == ""


def test_ai_prepare_goal_draft_builds_prompt_from_editor_content(tmp_path: Path) -> None:
    env = _worker_env(tmp_path)
    res = env.rt.handle_invoke(
        "ai/prepare-goal",
        {
            "_host": env.host,
            "language": "zh",
            "draft": {
                "name": "草稿用例",
                "description": "编辑器里的描述",
                "preconditions": "",
                "steps": [
                    {"name": "打开登录页", "action": "goto", "value": "/login"},
                    {"name": "禁用步骤", "action": "click", "disabled": True},
                ],
            },
        },
    )
    assert res["ok"] is True
    # 草稿无落库身份：caseId / caseCode 为空，提示词只吃编辑器内容。
    assert res["caseId"] == "" and res["caseCode"] == ""
    assert "草稿用例" in res["prompt"] and "编辑器里的描述" in res["prompt"]
    assert "打开登录页（输入/取值：/login）" in res["prompt"]
    # 禁用步骤不进提示词（build_goal_prompt 既有口径）。
    assert "禁用步骤" not in res["prompt"]


def test_ai_prepare_goal_draft_conflicts_and_empty_draft_are_readable(tmp_path: Path) -> None:
    env = _worker_env(tmp_path)
    conflict = env.rt.handle_invoke(
        "ai/prepare-goal",
        {"_host": env.host, "caseId": "case-1", "draft": {"name": "x"}},
    )
    assert conflict["ok"] is False and conflict["code"] == "invalid_input"
    empty = env.rt.handle_invoke("ai/prepare-goal", {"_host": env.host, "draft": {"steps": []}})
    assert empty["ok"] is False and empty["code"] == "invalid_input"


def test_suggest_page_run_kinds_are_registered(tmp_path: Path) -> None:
    env = _worker_env(tmp_path)
    for kind in ("goal_suggest_job", "locator_suggest_job"):
        acquired = env.rt.handle_invoke(
            "ai/page-run-save",
            {"_host": env.host, "kind": kind, "runKey": "k-1", "progress": {"handoffPending": True}, "acquire": True},
        )
        assert acquired["ok"] is True and acquired["busy"] is False and acquired["created"] is True
        rows = env.rt.handle_invoke("ai/page-runs", {"_host": env.host, "kind": kind})
        assert [str(row["runKey"]) for row in rows["runs"]] == ["k-1"]
        # 同范围原子占位 busy（行按发起人隔离，认领语义由 store 兜底）。
        busy = env.rt.handle_invoke(
            "ai/page-run-save",
            {"_host": env.host, "kind": kind, "runKey": "k-1", "progress": {}, "acquire": True},
        )
        assert busy["busy"] is True
        deleted = env.rt.handle_invoke("ai/page-run-delete", {"_host": env.host, "kind": kind, "runKey": "k-1"})
        assert deleted["ok"] is True
    # 未登记的 kind 照旧 fail-closed。
    bad = env.rt.handle_invoke(
        "ai/page-run-save",
        {"_host": env.host, "kind": "unknown_job", "runKey": "k", "acquire": True},
    )
    assert bad["ok"] is False and bad["code"] == "invalid_request"


def test_locator_validators_reject_volatile_ids_and_verify_strict_uniqueness() -> None:
    mods = _load_modules()
    ai_prompts = mods["ai_prompts"]
    engine = mods["browser_engine"]

    # 动态 ID 在 parse_generate_response / parse_locator_response 中被拒绝
    bad_gen = '{"cases":[{"name":"登录","steps":[{"name":"输入","action":"fill","locator":{"strategy":"css","value":"#el-id-4923-1"},"value":"a"}]}]}'
    try:
        ai_prompts.parse_generate_response(content=bad_gen, existing_names=set())
        raise AssertionError("should reject #el-id-*")
    except ai_prompts.AiOutputError as exc:
        assert "el-id-4923-1" in exc.message

    bad_loc = '{"primary":{"strategy":"css","value":"#el-id-888-2"},"fallbacks":[{"strategy":"css","value":"#rc_select_0"},{"strategy":"css","value":"input[placeholder=\'账号\']"}]}'
    try:
        ai_prompts.parse_locator_response(bad_loc)
        raise AssertionError("should reject volatile primary locator")
    except ai_prompts.AiOutputError as exc:
        assert "el-id-888-2" in exc.message

    # 备选定位器中的易变 ID 被过滤，稳定定位器保留
    ok_loc = '{"primary":{"strategy":"css","value":"input[placeholder=\'账号\']"},"fallbacks":[{"strategy":"css","value":"#el-id-1-2"},{"strategy":"role","value":"textbox:账号"}]}'
    parsed = ai_prompts.parse_locator_response(ok_loc)
    assert parsed["primary"]["value"] == "input[placeholder='账号']"
    assert [f["value"] for f in parsed["fallbacks"]] == ["textbox:账号"]

    # _exec_with_fallback(strict_unique=True) 在命中多个元素时显式报错
    class _DupLoc:
        class _First:
            def wait_for(self, state: str = "attached", timeout: int = 1000) -> None:
                _ = (state, timeout)

        first = _First()

        def count(self) -> int:
            return 2

    class _FakePage:
        def get_by_placeholder(self, _val: str) -> _DupLoc:
            return _DupLoc()

    try:
        engine._exec_with_fallback(
            _FakePage(),
            [{"strategy": "placeholder", "value": "搜索"}],
            {},
            1000,
            lambda loc, to: loc,
            strict_unique=True,
        )
        raise AssertionError("should fail when locator matches > 1 element")
    except ValueError as exc:
        assert "不唯一" in str(exc) and "2" in str(exc)


# ---------- 工具编排（packages/ai：桩模型 + 桩派发） ----------

class FakeOneShot:
    """一次性模型出口桩：记录提示词，按脚本返回文本。"""

    def __init__(self, outputs: list[str] | str) -> None:
        self._outputs = [outputs] if isinstance(outputs, str) else list(outputs)
        self.prompts: list[tuple[str, str]] = []

    def model_key(self) -> str:
        return "mock-model-id"

    async def __call__(self, input: Any) -> Any:  # noqa: A002 - 契约形参名
        self.prompts.append((input.system_prompt, input.prompt))
        text = self._outputs.pop(0) if len(self._outputs) > 1 else self._outputs[0]
        return type("OneShotOutput", (), {"text": text, "model_name": "m", "model_id": "mock-model-id"})()


class FailOneShot:
    """一次性模型出口桩：调用即抛（模型失败回填 status=error 的回归）。"""

    def model_key(self) -> str:
        return "mock-model-id"

    async def __call__(self, input: Any) -> Any:  # noqa: A002 - 契约形参名
        raise ValueError("model boom")


class FakeInvoker:
    """插件动作派发桩：记录调用序列，按动作映射预设返回或异常。"""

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
        return result


def make_deps(invoker: FakeInvoker, one_shot: Any) -> Any:
    from wharttest_ai.domain_plugin_common import DomainDeps

    async def _resolved(one_shot: Any) -> Any:
        return one_shot

    return DomainDeps(
        resolve_project_context=lambda requested=None: ("t-1", "p-1", "演示项目"),
        invoke_plugin_action=invoker,
        one_shot_factory=lambda tenant_id, project_id: _resolved(one_shot),
    )


def default_results() -> dict[str, Any]:
    return {
        "ai/page-run-save": {"ok": True, "created": True, "busy": False, "run": {"runKey": "k"}},
        "ai/page-run-delete": {"ok": True, "deleted": True},
        "ai/prepare-goal": {"systemPrompt": "sys", "prompt": "user-prompt", "caseId": "case-1", "caseCode": "UIC-0009"},
        "ai/parse-goal": {"goal": "打开登录页，输入账号密码并登录，验证进入工作台"},
        "ai/prepare-locator": {"systemPrompt": "sys", "prompt": "user-prompt"},
        "ai/parse-locator": {
            "recommendation": {
                "elementName": "提交按钮",
                "primary": {"strategy": "testid", "value": "#submit"},
                "fallbacks": [{"strategy": "css", "value": "button.primary"}],
                "reason": "语义稳定",
            }
        },
    }


def _handoff_row(kind: str, run_key: str, progress: dict[str, Any]) -> dict[str, Any]:
    return {
        "kind": kind,
        "runKey": run_key,
        "status": "running",
        "progress": {"handoffPending": True, **progress},
        "startedAt": "2026-01-01T00:00:00Z",
        "updatedAt": "2026-01-01T00:00:00Z",
    }


def test_ui_goal_suggest_adopts_handoff_and_writes_result_back() -> None:
    invoker = FakeInvoker({
        "ai/page-runs": {
            "ok": True,
            "runs": [_handoff_row("goal_suggest_job", "ui-goal-suggest:case-1", {"caseId": "case-1"})],
            "serverNow": "2026-01-01T00:00:00Z",
        },
        **default_results(),
    })
    one_shot = FakeOneShot("模型原始输出")
    tools = {t.name: t for t in build_ui_automation_tools(deps=make_deps(invoker, one_shot))}
    result = _run(tools[UI_GOAL_SUGGEST_TOOL_NAME].handler(UiGoalSuggestInput(caseId="case-1")))
    assert result["ok"] is True
    assert result["goal"] == "打开登录页，输入账号密码并登录，验证进入工作台"
    assert result["draftBased"] is False
    actions = [action for action, _ in invoker.calls]
    # 页面转交占位扫描 → 原子认领 → prepare → 续租 → 模型 → parse → 结果回填（不删行、不落库）。
    assert actions == [
        "ai/page-runs",
        "ai/page-run-save",
        "ai/prepare-goal",
        "ai/page-run-save",
        "ai/parse-goal",
        "ai/page-run-save",
    ]
    adopt = invoker.calls[1][1]
    assert adopt["acquire"] is True and adopt["adoptHandoff"] is True
    assert adopt["runKey"] == "ui-goal-suggest:case-1"
    assert invoker.calls[2][1]["caseId"] == "case-1"
    assert one_shot.prompts == [("sys", "user-prompt")]
    final = invoker.calls[-1][1]
    assert final["progress"]["status"] == "done"
    assert final["progress"]["result"] == {"goal": "打开登录页，输入账号密码并登录，验证进入工作台"}
    assert "ai/page-run-delete" not in actions


def test_ui_goal_suggest_prefers_editor_draft_over_case_id() -> None:
    draft = {"name": "草稿用例", "steps": [{"name": "打开页", "action": "goto"}]}
    invoker = FakeInvoker({
        "ai/page-runs": {
            "ok": True,
            "runs": [_handoff_row("goal_suggest_job", "ui-goal-suggest:case-1", {"caseId": "case-1", "draft": draft})],
            "serverNow": "2026-01-01T00:00:00Z",
        },
        **default_results(),
    })
    tools = {t.name: t for t in build_ui_automation_tools(deps=make_deps(invoker, FakeOneShot("x")))}
    result = _run(tools[UI_GOAL_SUGGEST_TOOL_NAME].handler(UiGoalSuggestInput(caseId="case-1")))
    assert result["ok"] is True and result["draftBased"] is True
    prepared = invoker.calls[2][1]
    # 页面转交的编辑器草稿优先（与页面现状一致：目标按编辑器此刻内容生成）。
    assert prepared["draft"] == draft
    assert prepared["caseId"] is None and prepared["caseCode"] is None


def test_ui_goal_suggest_busy_rejects_without_generation() -> None:
    # 扫描到待认领占位，但原子认领时对方刚抢先（busy）：拒绝且不写任何数据。
    invoker = FakeInvoker({
        **default_results(),
        # default_results 之后再覆盖：扫描命中待认领行，但原子认领撞上对方刚抢先（busy）。
        "ai/page-runs": {
            "ok": True,
            "runs": [_handoff_row("goal_suggest_job", "ui-goal-suggest:case-1", {"caseId": "case-1"})],
            "serverNow": "2026-01-01T00:00:00Z",
        },
        "ai/page-run-save": {"ok": True, "created": False, "busy": True, "run": {}},
    })
    tools = {t.name: t for t in build_ui_automation_tools(deps=make_deps(invoker, FakeOneShot("x")))}
    result = _run(tools[UI_GOAL_SUGGEST_TOOL_NAME].handler(UiGoalSuggestInput(caseId="case-1")))
    assert result["ok"] is False and result["code"] == "goal_suggest_in_progress"
    actions = [action for action, _ in invoker.calls]
    assert "ai/prepare-goal" not in actions
    # busy 不写任何占位数据（那行属于对方的进行中展示）。
    assert actions.count("ai/page-run-save") == 1


def test_ui_goal_suggest_writes_error_back_on_model_failure() -> None:
    invoker = FakeInvoker({
        "ai/page-runs": {
            "ok": True,
            "runs": [_handoff_row("goal_suggest_job", "ui-goal-suggest:case-1", {"caseId": "case-1"})],
            "serverNow": "2026-01-01T00:00:00Z",
        },
        **default_results(),
    })
    tools = {t.name: t for t in build_ui_automation_tools(deps=make_deps(invoker, FailOneShot()))}
    result = _run(tools[UI_GOAL_SUGGEST_TOOL_NAME].handler(UiGoalSuggestInput(caseId="case-1")))
    assert result["ok"] is False and result["code"] == "one_shot_failed"
    final = invoker.calls[-1][1]
    # 失败回填占位（status=error + 可读错误）：页面轮询立即收敛；行不删、用例数据不动。
    assert final["progress"]["status"] == "error"
    assert "一次性模型" in str(final["progress"]["error"])


def test_ui_goal_suggest_empty_goal_is_readable_error() -> None:
    results = default_results()
    results["ai/parse-goal"] = {"goal": "   "}
    invoker = FakeInvoker({
        "ai/page-runs": {
            "ok": True,
            "runs": [_handoff_row("goal_suggest_job", "ui-goal-suggest:case-1", {"caseId": "case-1"})],
            "serverNow": "2026-01-01T00:00:00Z",
        },
        **results,
    })
    tools = {t.name: t for t in build_ui_automation_tools(deps=make_deps(invoker, FakeOneShot("x")))}
    result = _run(tools[UI_GOAL_SUGGEST_TOOL_NAME].handler(UiGoalSuggestInput(caseId="case-1")))
    assert result["ok"] is False and result["code"] == "ai_output_invalid"
    assert invoker.calls[-1][1]["progress"]["status"] == "error"


def test_ui_goal_suggest_requires_target_without_handoff() -> None:
    invoker = FakeInvoker({
        "ai/page-runs": {"ok": True, "runs": [], "serverNow": "2026-01-01T00:00:00Z"},
        **default_results(),
    })
    tools = {t.name: t for t in build_ui_automation_tools(deps=make_deps(invoker, FakeOneShot("x")))}
    result = _run(tools[UI_GOAL_SUGGEST_TOOL_NAME].handler(UiGoalSuggestInput()))
    assert result["ok"] is False and result["code"] == "invalid_input"


def test_ui_locator_suggest_adopts_handoff_and_writes_recommendation_back() -> None:
    invoker = FakeInvoker({
        "ai/page-runs": {
            "ok": True,
            "runs": [
                _handoff_row(
                    "locator_suggest_job",
                    "ui-locator-suggest:abc",
                    {"intent": "提交按钮", "domSnapshot": "<button>提交</button>"},
                )
            ],
            "serverNow": "2026-01-01T00:00:00Z",
        },
        **default_results(),
    })
    one_shot = FakeOneShot("模型原始输出")
    tools = {t.name: t for t in build_ui_automation_tools(deps=make_deps(invoker, one_shot))}
    result = _run(
        tools[UI_LOCATOR_SUGGEST_TOOL_NAME].handler(UiLocatorSuggestInput(intent="提交按钮"))
    )
    assert result["ok"] is True
    assert result["locator"] == {"strategy": "testid", "value": "#submit"}
    assert result["reason"] == "语义稳定"
    actions = [action for action, _ in invoker.calls]
    assert actions == [
        "ai/page-runs",
        "ai/page-run-save",
        "ai/prepare-locator",
        "ai/page-run-save",
        "ai/parse-locator",
        "ai/page-run-save",
    ]
    # 占位载荷为准：意图与 DOM 快照来自页面转交那一刻的内容。
    prepared = invoker.calls[2][1]
    assert prepared["intent"] == "提交按钮"
    assert prepared["domSnapshot"] == "<button>提交</button>"
    assert one_shot.prompts == [("sys", "user-prompt")]
    final = invoker.calls[-1][1]
    assert final["progress"]["status"] == "done"
    assert final["progress"]["result"]["primary"] == {"strategy": "testid", "value": "#submit"}
    # 纯生成：不写任何用例数据。
    assert "cases/apply-locator-fix" not in actions and "ai/page-run-delete" not in actions


def test_ui_locator_suggest_requires_intent_without_handoff() -> None:
    invoker = FakeInvoker({
        "ai/page-runs": {"ok": True, "runs": [], "serverNow": "2026-01-01T00:00:00Z"},
        **default_results(),
    })
    tools = {t.name: t for t in build_ui_automation_tools(deps=make_deps(invoker, FakeOneShot("x")))}
    result = _run(tools[UI_LOCATOR_SUGGEST_TOOL_NAME].handler(UiLocatorSuggestInput()))
    assert result["ok"] is False and result["code"] == "invalid_input"


def test_ui_locator_suggest_invalid_recommendation_writes_error_back() -> None:
    results = default_results()
    results["ai/parse-locator"] = {"recommendation": {"primary": {"strategy": "testid", "value": "  "}}}
    invoker = FakeInvoker({
        "ai/page-runs": {
            "ok": True,
            "runs": [
                _handoff_row("locator_suggest_job", "ui-locator-suggest:abc", {"intent": "提交按钮"}),
            ],
            "serverNow": "2026-01-01T00:00:00Z",
        },
        **results,
    })
    tools = {t.name: t for t in build_ui_automation_tools(deps=make_deps(invoker, FakeOneShot("x")))}
    result = _run(
        tools[UI_LOCATOR_SUGGEST_TOOL_NAME].handler(UiLocatorSuggestInput(intent="提交按钮"))
    )
    assert result["ok"] is False and result["code"] == "ai_output_invalid"
    assert invoker.calls[-1][1]["progress"]["status"] == "error"
