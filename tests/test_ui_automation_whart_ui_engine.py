"""whart-ui model-driven engine path tests for the bundled UI Automation plugin (t-931).

Engine module is exercised with a mocked CLI runner / real subprocess for timeout &
cancel semantics; the runs/start plumbing is exercised through UiAutomationRuntime:
success / failure / health unavailable / timeout / invalid URL / outbound denial,
engine field recording, and legacy rows (engine='') reading back as playwright.
"""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.heavy

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "bundled-plugins" / "ui-automation"
BACKEND_DIR = PLUGIN_DIR / "backend"  # 后端 worker 与同级模块在 backend/


def _step_log_text(msg: str) -> str:
    """消息里「模型执行步骤」小节的步骤行文本。

    元素编号（eN）外泄断言只扫这些行：命令回显带随机输出目录名（mkstemp 的
    whart-ui-out-XXXXXXXX 随机后缀），随机串可能碰巧含 e7/e8 这类字样，扫整条消息
    会把目录名误判成编号外泄——t-956 断言的口径收窄到步骤日志本身。
    """
    lines = msg.splitlines()
    start = next((i for i, line in enumerate(lines) if line.startswith("模型执行步骤")), None)
    if start is None:
        return ""
    step_lines: list[str] = []
    for line in lines[start + 1 :]:
        stripped = line.strip()
        if not stripped:
            continue
        if not re.match(r"^\d+\. ", stripped):
            break
        step_lines.append(stripped)
    return "\n".join(step_lines)


def _load_modules() -> dict[str, Any]:
    """Load ui-automation modules under isolated sys.modules aliases (same pattern as sibling files)."""
    cache_key = "_wharttest_ui_automation_loaded"
    cached = sys.modules.get(cache_key)
    if cached is not None:
        if "whart_ui_engine" not in cached:
            # An older sibling loader built the cache before whart_ui_engine existed; its worker
            # still imported the module plainly, and that instance stays consistent with it.
            leftover = sys.modules.get("whart_ui_engine")
            assert leftover is not None, "cached loader lost the whart_ui_engine module"
            cached["whart_ui_engine"] = leftover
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
        "whart_ui_engine",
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


_ENV = {
    "id": "env-staging",
    "name": "Staging",
    "baseUrl": "http://127.0.0.1:8080",
    "variables": [
        {"key": "ADMIN_USER", "value": "alice"},
        {"key": "ADMIN_PASSWORD", "value": "SuperSecret99!"},
    ],
}


def _case(idx: int, name: str = "管理员正常登录", steps: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "id": f"case-{idx}",
        "code": f"UIC-{idx:04d}",
        "name": name,
        "description": "验证登录成功后跳转工作台",
        "preconditions": "已有管理员账号",
        "steps": steps
        or [
            {"no": 1, "name": "打开登录页", "action": "goto", "value": "/login"},
            {"no": 2, "name": "输入密码", "action": "fill", "value": "{{ADMIN_PASSWORD}}"},
            {"no": 3, "name": "点击登录", "action": "click"},
        ],
    }


def _healthy() -> tuple[bool, str]:
    return True, ""


# ---------- engine module: goal composition & CLI task execution ----------


def test_goal_composition_renders_variables_and_skips_disabled() -> None:
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    case = _case(1)
    case["steps"].append({"no": 4, "name": "禁用步骤", "action": "click", "disabled": True})
    goal = engine.build_case_goal(case, {"ADMIN_PASSWORD": "SuperSecret99!"})
    assert "测试目标：管理员正常登录" in goal
    assert "用例描述：验证登录成功后跳转工作台" in goal
    assert "前置条件：已有管理员账号" in goal
    assert "执行步骤：" in goal
    assert "1. 打开登录页（输入/取值：/login）" in goal
    assert "2. 输入密码（输入/取值：SuperSecret99!）" in goal
    assert "3. 点击登录" in goal
    assert "禁用步骤" not in goal
    assert "{{ADMIN_PASSWORD}}" not in goal
    assert "请按以上用例在页面上逐步执行并完成验证。" in goal


def test_execute_rows_pass_fail_arg_shape_and_progress() -> None:
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    calls: list[list[str]] = []
    timeouts: list[float] = []

    def fake_cli(args: list[str], *, timeout_seconds: float, cancel_event: Any = None) -> Any:
        calls.append(list(args))
        timeouts.append(timeout_seconds)
        if len(calls) == 1:
            return engine.CliOutcome(returncode=0, stdout="任务完成", stderr="")
        return engine.CliOutcome(returncode=2, stdout="", stderr="模型未能点击提交按钮")

    seen: list[tuple[int, int, int, int]] = []
    status, results, passed, failed, error, skipped, err_msg = engine.execute_cases_whart_ui(
        [_case(1), _case(2, "密码错误提示")],
        environment=dict(_ENV),
        cancel_event=threading.Event(),
        case_timeout=600,
        allowed_targets=("127.0.0.1",),
        on_progress=lambda _r, p, f, e, s: seen.append((p, f, e, s)),
        cli_runner=fake_cli,
        health_checker=_healthy,
    )
    assert (status, passed, failed, error, skipped, err_msg) == ("done", 1, 1, 0, 0, "")
    assert seen == [(1, 0, 0, 0), (1, 1, 0, 0)]
    assert timeouts == [600, 600]
    # URL locked to the project environment base address: --url is used, never a -s/--site alias
    for args in calls:
        assert args[:5] == ["whart-ui", "run", "--url", "http://127.0.0.1:8080", "--goal"]
        assert "-s" not in args and "--site" not in args
    ok_row, fail_row = results
    assert ok_row["status"] == "passed" and ok_row["steps"] == []
    assert "exit 0" in ok_row["message"] and "任务完成" in ok_row["message"]
    assert fail_row["status"] == "failed" and "exit 2" in fail_row["message"]
    assert "模型未能点击提交按钮" in fail_row["message"]
    # t-953: the task log opens with the command echo - first line, before the
    # 成功/失败 line and the goal text; headless default shows no --headed.
    ok_first, fail_first = ok_row["message"].splitlines()[0], fail_row["message"].splitlines()[0]
    assert ok_first.startswith("命令：whart-ui run --url http://127.0.0.1:8080 --goal")
    assert fail_first.startswith("命令：whart-ui run --url http://127.0.0.1:8080 --goal")
    # 用户裁决（2026-12-13）：命令行回显的 --goal 显示替换后的真实账号密码
    assert "SuperSecret99!" in ok_first and "SuperSecret99!" in fail_first
    assert "--headed" not in ok_first and "--headed" not in fail_first
    for stored in (ok_row["message"], fail_row["message"]):
        # 用户裁决（2026-12-13）：执行记录目标文本明文展示真实值（不再掩码）
        assert "SuperSecret99!" in stored
        assert "（URL 已脱敏；账号密码按用户裁决 2026-12-13 明文展示）" in stored
    assert ok_row["lastUrl"] == "http://127.0.0.1:8080"
    assert ok_row["screenshotId"] == "" and ok_row["blockedRequests"] == []


def test_headed_flag_follows_headless_option(monkeypatch: pytest.MonkeyPatch) -> None:
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    monkeypatch.setenv("DISPLAY", ":99")  # headed mode requires a display to proceed
    calls: list[list[str]] = []

    def fake_cli(args: list[str], *, timeout_seconds: float, cancel_event: Any = None) -> Any:
        calls.append(list(args))
        return engine.CliOutcome(returncode=0)

    common = dict(
        environment=dict(_ENV),
        cancel_event=threading.Event(),
        allowed_targets=("127.0.0.1",),
        cli_runner=fake_cli,
        health_checker=_healthy,
    )
    headed_row = engine.execute_cases_whart_ui([_case(1)], headless=False, **common)[1][0]  # type: ignore[arg-type]
    assert "--headed" in calls[0]
    headed_first = headed_row["message"].splitlines()[0]
    assert headed_first.startswith("命令：whart-ui run --url") and "--headed" in headed_first
    headless_row = engine.execute_cases_whart_ui([_case(1)], headless=True, **common)[1][0]  # type: ignore[arg-type]
    assert "--headed" not in calls[1]
    headless_first = headless_row["message"].splitlines()[0]
    assert headless_first.startswith("命令：whart-ui run --url") and "--headed" not in headless_first


def test_has_graphical_display_detection_matrix() -> None:
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    assert engine.has_graphical_display({"DISPLAY": ":0"}) is True
    assert engine.has_graphical_display({"WAYLAND_DISPLAY": "wayland-0"}) is True
    assert engine.has_graphical_display({"DISPLAY": ":0", "WAYLAND_DISPLAY": "wayland-0"}) is True
    assert engine.has_graphical_display({}) is False
    assert engine.has_graphical_display({"DISPLAY": "   "}) is False  # whitespace-only export
    assert engine.has_graphical_display({"WAYLAND_DISPLAY": ""}) is False


def test_headed_without_display_fails_fast_without_spawning_cli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    calls: list[list[str]] = []

    def fake_cli(args: list[str], *, timeout_seconds: float, cancel_event: Any = None) -> Any:
        calls.append(list(args))
        return engine.CliOutcome(returncode=0)

    seen: list[tuple[int, int, int, int]] = []
    status, results, passed, failed, error, skipped, err_msg = engine.execute_cases_whart_ui(
        [_case(1), _case(2, "第二条")],
        environment=dict(_ENV),
        cancel_event=threading.Event(),
        stop_on_fail=False,
        headless=False,
        allowed_targets=("127.0.0.1",),
        on_progress=lambda _r, p, f, e, s: seen.append((p, f, e, s)),
        cli_runner=fake_cli,
        health_checker=_healthy,
    )
    assert calls == [], "no whart-ui run may be spawned without a display in headed mode"
    assert (status, passed, failed, error, skipped, err_msg) == ("done", 0, 2, 0, 0, "")
    assert seen == [(0, 2, 0, 0)]
    for row in results:
        assert row["status"] == "failed"
        assert row["message"] == engine.HEADED_NO_DISPLAY_MESSAGE
        assert "无图形显示环境" in row["message"] and "无头模式" in row["message"]
        assert row["lastUrl"] == "http://127.0.0.1:8080" and row["screenshotId"] == ""
    # headless runs keep working without a display
    engine.execute_cases_whart_ui(
        [_case(1)],
        environment=dict(_ENV),
        cancel_event=threading.Event(),
        allowed_targets=("127.0.0.1",),
        cli_runner=fake_cli,
        health_checker=_healthy,
    )
    assert len(calls) == 1 and "--headed" not in calls[0]

def test_credentials_plaintext_in_goal_and_command_echo_per_user_decision() -> None:
    """用户裁决（2026-12-13）：执行记录不隐藏密码 —— 目标文本与命令行回显显示真实值。"""
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    redact = mods["redact"]

    def fake_cli(args: list[str], *, timeout_seconds: float, cancel_event: Any = None) -> Any:
        goal = args[5]
        # the model receives the rendered credential (it has to type it)
        assert "SuperSecret99!" in goal
        return engine.CliOutcome(returncode=0, stdout="已填写 SuperSecret99! 并提交")

    row = engine.execute_cases_whart_ui(
        [_case(1)],
        environment=dict(_ENV),
        cancel_event=threading.Event(),
        allowed_targets=("127.0.0.1",),
        cli_runner=fake_cli,
        health_checker=_healthy,
    )[1][0]
    msg = row["message"]
    first = msg.splitlines()[0]
    # 目标文本与命令行回显均按替换后的真实值渲染（用户裁决 2026-12-13）
    assert "输入/取值：SuperSecret99!" in msg
    assert first.startswith("命令：whart-ui run --url http://127.0.0.1:8080 --goal")
    assert "SuperSecret99!" in first
    # CLI stdout 摘要（输出回显段）内容不可控，仍按既有 sweep 掩码 —— 平台只控制自己拼装的段落
    assert "已填写 " + redact.MASK + " 并提交" in msg


# ---------- engine module: --out structured result (t-954) ----------


def _out_arg(args: list[str]) -> str:
    """Path of the --out file the engine handed to this CLI invocation."""
    return args[args.index("--out") + 1]


def _write_out(path: str, record: dict[str, Any]) -> None:
    """Fake-CLI helper: persist one upstream-style --out payload ({results: [record]})."""
    Path(path).write_text(json.dumps({"results": [record]}, ensure_ascii=False), encoding="utf-8")


def _record_cli(engine: Any, record: dict[str, Any], calls: list[list[str]]) -> Any:
    """Fake CLI runner that writes the given --out record and exits 0."""

    def fake_cli(args: list[str], *, timeout_seconds: float, cancel_event: Any = None) -> Any:
        calls.append(list(args))
        _write_out(_out_arg(args), record)
        return engine.CliOutcome(returncode=0)

    return fake_cli


def test_out_record_renders_steps_final_url_elapsed_and_masks_urls() -> None:
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    redact = mods["redact"]
    record = {
        "task_id": "single",
        "terminated_by": "model_done",
        "steps": 3,
        "trace": [
            # id 沿用 whart-ui 真实的内部元素编号形态（eN）：渲染后不得出现在日志里
            {"step": 1, "op": "fill", "id": "e3", "label": "密码输入框", "value": "SuperSecret99!", "ok": True, "changed": True, "error": "", "latency_ms": 800},
            {"step": 2, "op": "click", "id": "e4", "label": "登录按钮", "value": "", "ok": True, "changed": True, "error": "", "latency_ms": 640},
            {"step": 3, "op": "done", "ok": True, "latency_ms": 300},
        ],
        "final_url": "http://127.0.0.1:8080/dashboard?token=SuperSecret99!",
        "error": "",
        "elapsed_ms": 12345,
    }
    calls: list[list[str]] = []
    row = engine.execute_cases_whart_ui(
        [_case(1)],
        environment=dict(_ENV),
        cancel_event=threading.Event(),
        allowed_targets=("127.0.0.1",),
        cli_runner=_record_cli(engine, record, calls),
        health_checker=_healthy,
    )[1][0]
    # --out is appended to the real argv (goal still at position 5, never a -s/--site alias)
    assert calls[0][:5] == ["whart-ui", "run", "--url", "http://127.0.0.1:8080", "--goal"]
    assert calls[0][-2:] == ["--out", _out_arg(calls[0])]
    assert "-s" not in calls[0] and "--site" not in calls[0]
    msg = row["message"]
    assert row["status"] == "passed" and "exit 0" in msg

    def _line_index(prefix: str) -> int:
        return next(i for i, line in enumerate(msg.splitlines()) if line.startswith(prefix))

    # t-955: 模型执行步骤小节紧跟命令行与结论行、位于目标全文与输出回显之前 —— CLI 会把目标
    # 原文复述一遍，长文本不得把步骤轨迹顶到底部；--out 各小节相对顺序固定。
    assert _line_index("命令：") < _line_index("whart-ui 执行成功")
    assert _line_index("whart-ui 执行成功") < _line_index("模型执行步骤（3 步）：")
    assert _line_index("模型执行步骤（3 步）：") < _line_index("最终页面 URL：")
    assert _line_index("最终页面 URL：") < _line_index("模型侧耗时")
    assert _line_index("模型侧耗时") < _line_index("目标：")
    assert _line_index("目标：") < _line_index("输出：")
    assert "模型执行步骤（3 步）：" in msg
    # t-956: 步骤行改中文动词渲染，内部元素编号（eN）与英文动作原词不再输出
    # 用户裁决（2026-12-13）：步骤行「值=」如实展示 CLI 上报的真实值，平台侧不额外再掩码
    assert "1. 填写 「密码输入框」值=SuperSecret99!（已变更） -> 成功" in msg
    assert "2. 点击 「登录按钮」（已变更） -> 成功" in msg
    assert "3. 模型判定任务完成 -> 成功" in msg
    step_log = _step_log_text(msg)
    assert step_log, "应渲染出模型执行步骤行"
    assert "e3" not in step_log and "e4" not in step_log, "内部元素编号不得出现在步骤日志"
    # URL 参数仍按 redact_url 掩码（URL 非用例凭据，保持既有口径）
    assert "最终页面 URL：http://127.0.0.1:8080/dashboard?token=" + redact.MASK in msg
    assert row["lastUrl"] == "http://127.0.0.1:8080/dashboard?token=" + redact.MASK
    assert "模型侧耗时 12345 ms" in msg and "区别于平台计时" in msg
    # the temp --out file is removed once the case is done
    assert not Path(_out_arg(calls[0])).exists()


def test_out_trace_failures_and_parse_failure_entries_render() -> None:
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    record = {
        "terminated_by": "exception",
        "steps": 3,
        "trace": [
            {"step": 1, "op": "click", "id": "#submit", "label": "提交按钮", "ok": False, "changed": False, "error": "元素不可见", "latency_ms": 500},
            {"step": 2, "raw": "{\"op\": broken", "ok": False, "error": "JSON解析失败", "latency_ms": 420},
        ],
        "final_url": "http://127.0.0.1:8080/login",
        "elapsed_ms": 9000,
    }
    row = engine.execute_cases_whart_ui(
        [_case(1)],
        environment=dict(_ENV),
        cancel_event=threading.Event(),
        allowed_targets=("127.0.0.1",),
        cli_runner=_record_cli(engine, record, []),
        health_checker=_healthy,
    )[1][0]
    msg = row["message"]
    assert "1. 点击 「提交按钮」（失败：元素不可见） -> 失败" in msg
    assert '2. 模型输出无法解析 原始输出：{"op": broken（失败：JSON解析失败） -> 失败' in msg
    assert "最终页面 URL：http://127.0.0.1:8080/login" in msg
    assert row["lastUrl"] == "http://127.0.0.1:8080/login"


def test_out_trace_unknown_op_verbatim_and_fallback_note() -> None:
    """t-956: 未知动作原样兜底（不猜），回退定位以尾注呈现，id 不外泄。"""
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    record = {
        "terminated_by": "model_done",
        "steps": 3,
        "trace": [
            {"step": 1, "op": "hover", "id": "e7", "label": "头像", "ok": True, "fallback": True, "latency_ms": 10},
            {"step": 2, "op": "press", "id": "e8", "label": "", "value": "Enter", "ok": True, "latency_ms": 5},
            {"step": 3, "op": "done", "ok": True},
        ],
    }
    row = engine.execute_cases_whart_ui(
        [_case(1)],
        environment=dict(_ENV),
        cancel_event=threading.Event(),
        allowed_targets=("127.0.0.1",),
        cli_runner=_record_cli(engine, record, []),
        health_checker=_healthy,
    )[1][0]
    msg = row["message"]
    assert "1. hover 「头像」（回退定位） -> 成功" in msg
    assert "2. 按键 值=Enter -> 成功" in msg
    assert "3. 模型判定任务完成 -> 成功" in msg
    step_log = _step_log_text(msg)
    assert step_log, "应渲染出模型执行步骤行"
    assert "e7" not in step_log and "e8" not in step_log, "内部元素编号不得出现在步骤日志"


def test_out_steps_capped_at_fifty_with_truncation_note() -> None:
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    record = {
        "terminated_by": "max_steps",
        "steps": 55,
        "trace": [
            {"step": i, "op": "click", "id": f"#btn-{i}", "label": "", "ok": True, "changed": True, "error": "", "latency_ms": 10}
            for i in range(1, 56)
        ],
        "final_url": "http://127.0.0.1:8080/list",
        "elapsed_ms": 55000,
    }
    row = engine.execute_cases_whart_ui(
        [_case(1)],
        environment=dict(_ENV),
        cancel_event=threading.Event(),
        allowed_targets=("127.0.0.1",),
        cli_runner=_record_cli(engine, record, []),
        health_checker=_healthy,
    )[1][0]
    msg = row["message"]
    assert "模型执行步骤（55 步）：" in msg
    rendered = [line for line in msg.splitlines() if line.startswith("  ") and "-> 成功" in line]
    assert len(rendered) == 50
    assert "50. 点击（已变更） -> 成功" in msg
    assert "#btn-51" not in msg
    assert "仅保留前 50 步" in msg


def test_out_missing_file_only_warns_and_keeps_exit_code_semantics() -> None:
    mods = _load_modules()
    engine = mods["whart_ui_engine"]

    def silent_cli(args: list[str], *, timeout_seconds: float, cancel_event: Any = None) -> Any:
        # CLI never writes --out: the engine-created empty file fails to parse -> warning
        return engine.CliOutcome(returncode=0)

    def removing_cli(args: list[str], *, timeout_seconds: float, cancel_event: Any = None) -> Any:
        # file vanished before the engine read it -> the FileNotFoundError warning branch
        Path(_out_arg(args)).unlink(missing_ok=True)
        return engine.CliOutcome(returncode=0)

    for runner in (silent_cli, removing_cli):
        row = engine.execute_cases_whart_ui(
            [_case(1)],
            environment=dict(_ENV),
            cancel_event=threading.Event(),
            allowed_targets=("127.0.0.1",),
            cli_runner=runner,
            health_checker=_healthy,
        )[1][0]
        assert row["status"] == "passed", "pass/fail stays exit-code based without --out"
        assert "--out 增强信息不可用" in row["message"]
        assert "模型执行步骤" not in row["message"]
        assert row["lastUrl"] == "http://127.0.0.1:8080"  # falls back to the landing URL
    row = engine.execute_cases_whart_ui(
        [_case(1)],
        environment=dict(_ENV),
        cancel_event=threading.Event(),
        allowed_targets=("127.0.0.1",),
        cli_runner=silent_cli,
        health_checker=_healthy,
    )[1][0]
    assert "--out 结果文件解析失败，已忽略（JSONDecodeError）" in row["message"]
    row = engine.execute_cases_whart_ui(
        [_case(1)],
        environment=dict(_ENV),
        cancel_event=threading.Event(),
        allowed_targets=("127.0.0.1",),
        cli_runner=removing_cli,
        health_checker=_healthy,
    )[1][0]
    assert "--out 结果文件未生成（CLI 未写入）" in row["message"]


def test_out_broken_json_only_warns_and_failure_still_fails() -> None:
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    out_paths: list[str] = []

    def broken_cli(args: list[str], *, timeout_seconds: float, cancel_event: Any = None) -> Any:
        path = _out_arg(args)
        out_paths.append(path)
        Path(path).write_text("{not-json", encoding="utf-8")
        return engine.CliOutcome(returncode=2, stderr="模型放弃")

    row = engine.execute_cases_whart_ui(
        [_case(1)],
        environment=dict(_ENV),
        cancel_event=threading.Event(),
        allowed_targets=("127.0.0.1",),
        cli_runner=broken_cli,
        health_checker=_healthy,
    )[1][0]
    assert row["status"] == "failed" and "exit 2" in row["message"]
    assert "--out 增强信息不可用" in row["message"] and "解析失败" in row["message"]
    assert "模型执行步骤" not in row["message"]
    # the broken temp file is still cleaned up
    assert len(out_paths) == 1 and not Path(out_paths[0]).exists()


def test_out_summary_and_url_fields_are_clipped() -> None:
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    record = {
        "terminated_by": "model_done",
        "steps": 2,
        "trace": [
            {"step": 1, "op": "click", "id": "", "label": "", "ok": False, "error": "x" * 300, "url": "http://127.0.0.1:8080/pad" + "y" * 300},
            {"step": 2, "op": "done", "ok": True},
        ],
    }
    row = engine.execute_cases_whart_ui(
        [_case(1)],
        environment=dict(_ENV),
        cancel_event=threading.Event(),
        allowed_targets=("127.0.0.1",),
        cli_runner=_record_cli(engine, record, []),
        health_checker=_healthy,
    )[1][0]
    msg = row["message"]
    # summary clipped at 120 chars (then an ellipsis): "点击（失败：" prefix eats 6 chars
    assert "x" * 114 in msg and "x" * 115 not in msg
    # url redacted then clipped at 200 chars: 25-char prefix + 175 y's
    assert "http://127.0.0.1:8080/pad" + "y" * 175 in msg
    assert "y" * 176 not in msg
    # no final_url in the record -> lastUrl falls back to the landing URL, no URL log line
    assert "最终页面 URL：" not in msg
    assert row["lastUrl"] == "http://127.0.0.1:8080"


def test_out_temp_file_cleaned_up_on_timeout_and_cancel(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    # Real kill semantics: a fake whart-ui binary that writes --out then hangs until killed.
    fake_bin = tmp_path / "fake-whart-ui"
    fake_bin.write_text(
        "#!/bin/sh\n"
        "out=\"\"\n"
        "while [ $# -gt 0 ]; do\n"
        "  if [ \"$1\" = \"--out\" ]; then out=\"$2\"; fi\n"
        "  shift\n"
        "done\n"
        "[ -n \"$out\" ] && printf '{\"results\": []}' > \"$out\"\n"
        "exec sleep 30\n",
        encoding="utf-8",
    )
    fake_bin.chmod(0o755)
    monkeypatch.setattr(engine, "WHART_UI_BIN", str(fake_bin))
    no_caps = lambda: frozenset()  # noqa: E731  (fake binary cannot answer a real --help probe)
    # timeout kill: the killed child's --out file must not survive
    status, results, _p, failed, _e, _s, _m = engine.execute_cases_whart_ui(
        [_case(1)],
        environment=dict(_ENV),
        cancel_event=threading.Event(),
        case_timeout=1,
        allowed_targets=("127.0.0.1",),
        health_checker=_healthy,
        capability_probe=no_caps,
    )
    assert (status, failed) == ("done", 1)
    assert "超时" in results[0]["message"]
    assert "--out 增强信息不可用" in results[0]["message"]  # child wrote an empty results list
    # cancel kill: same guarantee
    cancel = threading.Event()

    def set_soon() -> None:
        time.sleep(0.3)
        cancel.set()

    threading.Thread(target=set_soon, daemon=True).start()
    status, results, _p, _f, _e, _s, _m = engine.execute_cases_whart_ui(
        [_case(1)],
        environment=dict(_ENV),
        cancel_event=cancel,
        case_timeout=30,
        allowed_targets=("127.0.0.1",),
        health_checker=_healthy,
        capability_probe=no_caps,
    )
    assert status == "cancelled"
    assert results[0]["status"] == "skipped"
    # no whart-ui-out-* temp file from either run survives anywhere
    leftovers = list(Path(tempfile.gettempdir()).glob("whart-ui-out-*"))
    assert leftovers == [], f"--out temp files leaked: {leftovers}"


def test_command_echo_shows_real_goal_and_masks_url_query() -> None:
    """用户裁决（2026-12-13）：命令行回显的 --goal 明文展示真实值，URL query 仍掩码。"""
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    redact = mods["redact"]

    def fake_cli(args: list[str], *, timeout_seconds: float, cancel_event: Any = None) -> Any:
        # argv keeps the real values (the model must type them); the stored log keeps them
        # verbatim per the 2026-12-13 user ruling, only URL query params stay redacted
        assert "s3cr3t-token" in args[3] and "SuperSecret99!" in args[5]
        return engine.CliOutcome(returncode=0, stdout="任务完成")

    env = {**_ENV, "baseUrl": "http://127.0.0.1:8080/?token=s3cr3t-token"}
    row = engine.execute_cases_whart_ui(
        [_case(1)],
        environment=env,
        cancel_event=threading.Event(),
        allowed_targets=("127.0.0.1",),
        cli_runner=fake_cli,
        health_checker=_healthy,
    )[1][0]
    lines = row["message"].splitlines()
    # order: 命令 echo first -> 成功/失败 line -> 明文范围提示（WHTEST-1407）-> --out 不可用
    # 告警（占可观测段位置，t-955）-> 目标 -> 输出；本用例的 CLI 不写 --out，引擎自建的空
    # 结果文件解析失败退化为告警行。
    assert lines[0].startswith("命令：whart-ui run --url")
    assert lines[1].startswith("whart-ui 执行成功（exit 0）")
    assert lines[2] == engine.PLAINTEXT_SCOPE_NOTICE
    assert lines[3].startswith("--out 增强信息不可用")
    goal_i = next(i for i, line in enumerate(lines) if line.startswith("目标："))
    out_i = next(i for i, line in enumerate(lines) if line.startswith("输出："))
    assert 3 < goal_i < out_i
    assert "token=" + redact.MASK in lines[0]  # URL query credential masked
    assert "SuperSecret99!" in lines[0]  # goal credential verbatim（用户裁决 2026-12-13）
    assert "（URL 已脱敏；账号密码按用户裁决 2026-12-13 明文展示）" in lines[0]
    assert "s3cr3t-token" not in row["message"]  # URL query credential stays masked
    assert "SuperSecret99!" in row["message"]  # goal credential verbatim
    assert "输入/取值：SuperSecret99!" in row["message"]


def test_goal_log_still_truncated_at_limit_with_plaintext_values() -> None:
    """用户裁决（2026-12-13）后 GOAL_LOG_LIMIT 截断仍生效：明文落盘但按长度截断。"""
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    case = _case(1)
    case["description"] = "甲" * 1100  # push the composed goal past the 1200-char cap
    record = {"terminated_by": "model_done", "steps": 3, "trace": [{"step": 1, "op": "done", "ok": True}]}
    row = engine.execute_cases_whart_ui(
        [case],
        environment=dict(_ENV),
        cancel_event=threading.Event(),
        allowed_targets=("127.0.0.1",),
        cli_runner=_record_cli(engine, record, []),
        health_checker=_healthy,
    )[1][0]
    msg = row["message"]
    goal = engine.build_case_goal(case, {"ADMIN_PASSWORD": "SuperSecret99!"})
    assert len(goal) > engine.GOAL_LOG_LIMIT
    # 截断仍生效：目标段只保留前 GOAL_LOG_LIMIT 个字符并带省略尾注
    assert f"目标：{goal[: engine.GOAL_LOG_LIMIT]}…（已截断）" in msg
    assert goal not in msg
    # 截断窗口内的真实密码原样保留（明文 + 截断同时成立）
    assert "输入/取值：SuperSecret99!" in goal[: engine.GOAL_LOG_LIMIT]
    assert "输入/取值：SuperSecret99!" in msg


def test_health_unavailable_short_circuits_before_any_cli_call() -> None:
    mods = _load_modules()
    engine = mods["whart_ui_engine"]

    def fake_cli(args: list[str], *, timeout_seconds: float, cancel_event: Any = None) -> Any:
        raise AssertionError("health failure must short-circuit before any CLI task")

    with pytest.raises(mods["browser_engine"].EngineError) as exc:
        engine.execute_cases_whart_ui(
            [_case(1)],
            environment=dict(_ENV),
            cancel_event=threading.Event(),
            allowed_targets=("127.0.0.1",),
            cli_runner=fake_cli,
            health_checker=lambda: (False, "whart-ui 模型端点不可用：请在本机运行 whart-ui setup 初始化本地模型。"),
        )
    assert exc.value.code == "whart_ui_unavailable"
    assert "whart-ui setup" in exc.value.message


def test_invalid_or_refused_base_url_fails_closed() -> None:
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    outbound = mods["outbound"]
    called: list[list[str]] = []

    def fake_cli(args: list[str], *, timeout_seconds: float, cancel_event: Any = None) -> Any:
        called.append(list(args))
        return engine.CliOutcome(returncode=0)

    common = dict(
        cancel_event=threading.Event(),
        allowed_targets=("127.0.0.1",),
        cli_runner=fake_cli,
        health_checker=_healthy,
    )
    # malformed URL (no scheme)
    with pytest.raises(outbound.OutboundError) as bad:
        engine.execute_cases_whart_ui(
            [_case(1)],
            environment={"id": "e", "name": "E", "baseUrl": "not a url", "variables": []},
            **common,  # type: ignore[arg-type]
        )
    assert bad.value.code == "invalid_url"
    # empty base URL
    with pytest.raises(outbound.OutboundError) as empty:
        engine.execute_cases_whart_ui(
            [_case(1)],
            environment={"id": "e", "name": "E", "baseUrl": "", "variables": []},
            **common,  # type: ignore[arg-type]
        )
    assert empty.value.code == "invalid_url"
    # project outbound whitelist missing -> fail-closed denial (WHTEST-948), no CLI call
    with pytest.raises(outbound.OutboundError) as denied:
        engine.execute_cases_whart_ui(
            [_case(1)],
            environment=dict(_ENV),
            cancel_event=threading.Event(),
            allowed_targets=(),
            cli_runner=fake_cli,
            health_checker=_healthy,
        )
    assert denied.value.code == "target_not_allowed"
    assert called == []


def test_timeout_and_cancel_child_process_semantics() -> None:
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    sleep_bin = shutil.which("sleep") or "/bin/sleep"
    # a child that never finishes is killed at the ceiling and reported as timed out
    outcome = engine._run_cli([sleep_bin, "30"], timeout_seconds=1.0)
    assert outcome.timed_out is True and outcome.cancelled is False
    # a cancelled run kills the child promptly and reports cancellation
    cancel = threading.Event()

    def set_soon() -> None:
        time.sleep(0.3)
        cancel.set()

    threading.Thread(target=set_soon, daemon=True).start()
    outcome = engine._run_cli([sleep_bin, "30"], timeout_seconds=30.0, cancel_event=cancel)
    assert outcome.cancelled is True and outcome.timed_out is False
    # missing binary surfaces as a readable outcome, never an exception
    outcome = engine._run_cli(["/nonexistent-whart-ui-helper"], timeout_seconds=5.0)
    assert outcome.returncode is None and outcome.spawn_error


def test_timeout_marks_case_failed_with_ceiling() -> None:
    mods = _load_modules()
    engine = mods["whart_ui_engine"]

    def fake_cli(args: list[str], *, timeout_seconds: float, cancel_event: Any = None) -> Any:
        assert timeout_seconds == 5
        return engine.CliOutcome(returncode=None, stdout="step 3 done", timed_out=True)

    status, results, passed, failed, error, skipped, err_msg = engine.execute_cases_whart_ui(
        [_case(1)],
        environment=dict(_ENV),
        cancel_event=threading.Event(),
        case_timeout=5,
        allowed_targets=("127.0.0.1",),
        cli_runner=fake_cli,
        health_checker=_healthy,
    )
    assert (status, passed, failed, error, skipped, err_msg) == ("done", 0, 1, 0, 0, "")
    assert "超时" in results[0]["message"] and "5 秒" in results[0]["message"]


def test_stop_on_fail_skips_remaining_tasks() -> None:
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    calls: list[list[str]] = []

    def fake_cli(args: list[str], *, timeout_seconds: float, cancel_event: Any = None) -> Any:
        calls.append(list(args))
        if len(calls) == 1:
            return engine.CliOutcome(returncode=1, stderr="模型放弃了")
        return engine.CliOutcome(returncode=0)

    status, results, passed, failed, error, skipped, err_msg = engine.execute_cases_whart_ui(
        [_case(1), _case(2, "第二条")],
        environment=dict(_ENV),
        cancel_event=threading.Event(),
        stop_on_fail=True,
        allowed_targets=("127.0.0.1",),
        cli_runner=fake_cli,
        health_checker=_healthy,
    )
    assert (status, passed, failed, skipped) == ("done", 0, 1, 1)
    assert len(calls) == 1, "stop-on-fail must not launch the next task"
    assert results[1]["status"] == "skipped" and "前置用例失败" in results[1]["message"]


# ---------- runs/start plumbing: engine field, node plans for both engines ----------


def _wait_finished(rt: Any, host: dict[str, Any], run_id: str, timeout: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        got = rt.handle_invoke("runs/get", {"_host": host, "runId": run_id})
        last = got["item"]
        if last["status"] in ("done", "failed", "cancelled"):
            return last
        time.sleep(0.02)
    raise AssertionError(f"run did not finish in time: {last.get('status')}")


def _make_runtime(tmp_path: Any, mods: dict[str, Any], calls: list[dict[str, Any]]) -> tuple[Any, Any]:
    store_mod = mods["store"]
    worker_mod = mods["worker"]
    rt = worker_mod.UiAutomationRuntime(store_mod.UiAutomationStore(tmp_path / "ua-whart"))
    return rt, []


def test_runs_start_whart_ui_engine_returns_node_plan(tmp_path: Any) -> None:
    """t-1014 切片B/E：两种引擎都不再本机起线程——runs/start 返回节点编排计划。"""
    mods = _load_modules()
    calls: list[dict[str, Any]] = []
    rt, pw_calls = _make_runtime(tmp_path, mods, calls)
    host = {"tenantId": "t-1", "projectId": "p-ui", "userId": "u-1", "userDisplayName": "Alice"}
    node = {"nodeId": "node-1", "name": "CI 测试机", "status": "online", "osName": "posix", "arch": "amd64"}
    scoped = {
        **host,
        "environment": dict(_ENV),
        "executionNode": node,
        "outboundTargets": ["127.0.0.1"],  # 提交侧白名单预检（fail-closed）
    }

    c1 = rt.handle_invoke(
        "cases/create",
        {
            "_host": host,
            "projectVersionId": "v-1",
            "name": "管理员正常登录",
            "module": "认证中心",
            "priority": "P0",
            "steps": [
                {"action": "goto", "name": "打开登录页", "value": "/login"},
                {"action": "click", "name": "点击登录"},
            ],
        },
    )
    assert c1["ok"] is True
    c2 = rt.handle_invoke(
        "cases/create",
        {
            "_host": host,
            "projectVersionId": "v-1",
            "name": "点击登录按钮",
            "module": "认证中心",
            "steps": [{"action": "click", "name": "点击登录"}],
        },
    )
    assert c2["ok"] is True
    c1_id, c2_id = c1["item"]["id"], c2["item"]["id"]

    # unknown engine value -> rejected at submit time
    bad = rt.handle_invoke(
        "runs/start",
        {"_host": scoped, "projectVersionId": "v-1", "caseIds": [c1_id], "nodeId": "node-1", "environmentId": _ENV["id"], "engine": "wat"},
    )
    assert bad["ok"] is False and bad["code"] == "invalid_input"

    # whart-ui pins the project environment base URL: without it the run is refused up front
    node_only = {**host, "executionNode": node}
    no_env = rt.handle_invoke(
        "runs/start",
        {"_host": node_only, "projectVersionId": "v-1", "caseIds": [c2_id], "nodeId": "node-1", "engine": "whart-ui"},
    )
    assert no_env["ok"] is False and no_env["code"] == "environment_required"
    empty_base = {**scoped, "environment": {"id": "env-staging", "name": "Staging", "baseUrl": "", "variables": []}}
    no_base = rt.handle_invoke(
        "runs/start",
        {"_host": empty_base, "projectVersionId": "v-1", "caseIds": [c2_id], "nodeId": "node-1", "environmentId": "env-staging", "engine": "whart-ui"},
    )
    assert no_base["ok"] is False and no_base["code"] == "environment_required"

    # whart-ui run: 提交即返回节点编排计划——不再本机起执行线程、不触发任何 runner。
    run_start = rt.handle_invoke(
        "runs/start",
        {
            "_host": scoped,
            "projectVersionId": "v-1",
            "caseIds": [c1_id, c2_id],
            "nodeId": "node-1",
            "environmentId": _ENV["id"],
            "engine": "whart-ui",
            "headless": False,
        },
    )
    assert run_start["ok"] is True, run_start
    item = run_start["item"]
    assert item["engine"] == "whart-ui" and item["status"] == "queued"
    assert item["nodeName"] == "CI 测试机" and item["nodeId"] == "node-1"
    assert run_start["mode"] == "node" and run_start["runId"] == item["id"]
    plan = run_start["plan"]
    assert [p["caseId"] for p in plan] == [c1_id, c2_id]
    assert all(p["headed"] is True and p["url"] == "http://127.0.0.1:8080" for p in plan)
    assert all(isinstance(p["timeoutMs"], int) and p["timeoutMs"] > 0 for p in plan)
    # goal 按 case_goal 同口径渲染（变量替换口径由 test_ui_automation_node_runs.py 覆盖）
    assert "测试目标：管理员正常登录" in plan[0]["goal"]
    assert "1. 打开登录页（输入/取值：/login）" in plan[0]["goal"]
    assert "{{" not in plan[0]["goal"]
    # 编排状态已登记（游标 / 结果由宿主经 node-next / node-result 驱动），无本地线程。
    assert run_start["runId"] in rt._node_runs
    assert calls == [] and pw_calls == []
    got = rt.store.get_run("t-1", "p-ui", item["id"])
    assert got["status"] == "queued" and got["total"] == 2 and got["headless"] is False

    # 节点编排的 queued 记录占住「单活动执行」名额：走完宿主收尾协议再起下一轮。
    rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": item["id"]})

    # legacy default: payload without engine keeps the Playwright step engine——切片E 后同样
    # 走节点编排（kind=steps 计划），不再有基座本机线程。
    pw_start = rt.handle_invoke(
        "runs/start",
        {"_host": scoped, "projectVersionId": "v-1", "caseIds": [c2_id], "nodeId": "node-1", "environmentId": _ENV["id"]},
    )
    assert pw_start["ok"] is True and pw_start["item"]["engine"] == "playwright"
    assert pw_start["mode"] == "node"
    assert pw_start["plan"][0]["kind"] == "steps"
    assert pw_start["plan"][0]["stepsSpec"]["steps"][0]["action"] == "click"
    assert pw_start["runId"] in rt._node_runs
    rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": pw_start["runId"]})


# t-1014 切片B：runs/start(whart-ui) 的本地线程与 health 预检已随节点编排移除——本地
# whart-ui health 不可用的整轮失败语义只剩 runs/start-goal 承载
# （test_runs_start_goal_health_failure_and_outbound_denial_fail_run 覆盖）。

def test_runs_start_whart_ui_headed_runs_on_node_without_display(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """t-1014 切片B/E：有头模式由节点机器的显示环境承接，基座无图形显示不再拦截提交。"""
    mods = _load_modules()
    store_mod = mods["store"]
    worker_mod = mods["worker"]
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    st = store_mod.UiAutomationStore(tmp_path / "ua-headed-gate")
    rt = worker_mod.UiAutomationRuntime(st)
    host = {"tenantId": "t-1", "projectId": "p-ui", "userId": "u-1", "userDisplayName": "Alice"}
    scoped = {
        **host,
        "environment": dict(_ENV),
        "executionNode": {"nodeId": "node-1", "name": "CI", "status": "online"},
        "outboundTargets": ["127.0.0.1"],  # 提交侧白名单预检（fail-closed）
    }
    c = rt.handle_invoke(
        "cases/create",
        {"_host": host, "projectVersionId": "v-1", "name": "只点一下", "steps": [{"action": "click", "name": "点击"}]},
    )
    assert c["ok"] is True
    payload = {
        "_host": scoped,
        "projectVersionId": "v-1",
        "caseIds": [c["item"]["id"]],
        "nodeId": "node-1",
        "environmentId": _ENV["id"],
        "engine": "whart-ui",
    }
    # 无本地显示 + 显式有头 -> 照常受理：有头浏览器开在节点机器上，headed 随计划下发
    ok = rt.handle_invoke("runs/start", {**payload, "headless": False})
    assert ok["ok"] is True, ok
    assert ok["mode"] == "node" and ok["plan"][0]["headed"] is True
    assert ok["item"]["headless"] is False
    assert st.list_runs("t-1", "p-ui")["total"] == 1


# ---------- goal run: 免用例目标直接驱动（t-968） ----------


def test_goal_run_engine_passes_user_goal_and_renders_out_record() -> None:
    """目标即用户文本（不走用例拍平），--max-steps / --out 步骤轨迹与命令回显同口径。"""
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    goal = "打开登录页，用正确账号登录并验证跳转到工作台"
    record = {
        "terminated_by": "model_done",
        "steps": 2,
        "trace": [
            {"step": 1, "op": "fill", "id": "e1", "label": "账号", "value": "alice", "ok": True, "changed": True, "error": ""},
            {"step": 2, "op": "done", "ok": True},
        ],
        "final_url": "http://127.0.0.1:8080/dashboard",
        "elapsed_ms": 4321,
    }
    calls: list[list[str]] = []
    status, results, passed, failed, error, skipped, err_msg = engine.execute_goal_whart_ui(
        goal,
        environment=dict(_ENV),
        cancel_event=threading.Event(),
        max_steps=40,
        allowed_targets=("127.0.0.1",),
        cli_runner=_record_cli(engine, record, calls),
        health_checker=_healthy,
    )
    assert (status, passed, failed, error, skipped, err_msg) == ("done", 1, 0, 0, 0, "")
    args = calls[0]
    # --goal 携带的就是用户目标原文，绝无 build_case_goal 的「测试目标：/执行步骤：」拍平包装
    assert args[:6] == ["whart-ui", "run", "--url", "http://127.0.0.1:8080", "--goal", goal]
    assert "--max-steps" in args and args[args.index("--max-steps") + 1] == "40"
    assert args[-2:] == ["--out", _out_arg(args)]
    assert "-s" not in args and "--site" not in args
    row = results[0]
    assert row["caseId"] == "" and row["code"] == "" and row["name"] == engine.GOAL_RUN_TASK_NAME
    assert row["status"] == "passed" and row["steps"] == []
    lines = row["message"].splitlines()
    assert lines[0].startswith("命令：whart-ui run --url http://127.0.0.1:8080 --goal")
    assert goal in lines[0] and "--max-steps 40" in lines[0]
    assert lines[1].startswith("whart-ui 执行成功（exit 0）")
    assert "1. 填写 「账号」值=alice（已变更） -> 成功" in row["message"]
    assert "2. 模型判定任务完成 -> 成功" in row["message"]
    assert "最终页面 URL：http://127.0.0.1:8080/dashboard" in row["message"]
    assert "模型侧耗时 4321 ms" in row["message"]
    assert row["lastUrl"] == "http://127.0.0.1:8080/dashboard"
    assert not Path(_out_arg(args)).exists()


def test_goal_run_engine_health_url_and_whitelist_fail_closed() -> None:
    """health 预检失败 / 环境地址缺失或出不了白名单：与既有引擎同因整轮失败、不派生 CLI。"""
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    outbound = mods["outbound"]

    def no_cli(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("pre-check failure must not spawn any CLI task")

    with pytest.raises(mods["browser_engine"].EngineError) as health:
        engine.execute_goal_whart_ui(
            "打开首页",
            environment=dict(_ENV),
            cancel_event=threading.Event(),
            allowed_targets=("127.0.0.1",),
            cli_runner=no_cli,
            health_checker=lambda: (False, "whart-ui 模型端点不可用：请在本机运行 whart-ui setup 初始化本地模型。"),
        )
    assert health.value.code == "whart_ui_unavailable"
    with pytest.raises(outbound.OutboundError) as bad:
        engine.execute_goal_whart_ui(
            "打开首页",
            environment={"id": "e", "name": "E", "baseUrl": "not a url", "variables": []},
            cancel_event=threading.Event(),
            allowed_targets=("127.0.0.1",),
            cli_runner=no_cli,
            health_checker=_healthy,
        )
    assert bad.value.code == "invalid_url"
    with pytest.raises(outbound.OutboundError) as denied:
        engine.execute_goal_whart_ui(
            "打开首页",
            environment=dict(_ENV),
            cancel_event=threading.Event(),
            allowed_targets=(),
            cli_runner=no_cli,
            health_checker=_healthy,
        )
    assert denied.value.code == "target_not_allowed"


def test_goal_run_engine_headed_without_display_fails_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    calls: list[list[str]] = []

    def fake_cli(args: list[str], *, timeout_seconds: float, cancel_event: Any = None) -> Any:
        calls.append(list(args))
        return engine.CliOutcome(returncode=0)

    status, results, passed, failed, error, skipped, err_msg = engine.execute_goal_whart_ui(
        "打开首页",
        environment=dict(_ENV),
        cancel_event=threading.Event(),
        headless=False,
        allowed_targets=("127.0.0.1",),
        cli_runner=fake_cli,
        health_checker=_healthy,
    )
    assert calls == [], "no whart-ui run may be spawned without a display in headed mode"
    assert (status, passed, failed, error, skipped, err_msg) == ("done", 0, 1, 0, 0, "")
    row = results[0]
    assert row["status"] == "failed" and row["message"] == engine.HEADED_NO_DISPLAY_MESSAGE
    assert row["lastUrl"] == "http://127.0.0.1:8080" and row["name"] == engine.GOAL_RUN_TASK_NAME


def test_goal_run_engine_timeout_and_cancel_semantics() -> None:
    mods = _load_modules()
    engine = mods["whart_ui_engine"]

    def timed_out_cli(args: list[str], *, timeout_seconds: float, cancel_event: Any = None) -> Any:
        assert timeout_seconds == 5
        return engine.CliOutcome(returncode=None, stdout="步骤 3 完成", timed_out=True)

    status, results, passed, failed, error, skipped, err_msg = engine.execute_goal_whart_ui(
        "打开首页",
        environment=dict(_ENV),
        cancel_event=threading.Event(),
        case_timeout=5,
        allowed_targets=("127.0.0.1",),
        cli_runner=timed_out_cli,
        health_checker=_healthy,
    )
    assert (status, passed, failed, error, skipped, err_msg) == ("done", 0, 1, 0, 0, "")
    assert "超时" in results[0]["message"] and "5 秒" in results[0]["message"]

    def cancelled_cli(args: list[str], *, timeout_seconds: float, cancel_event: Any = None) -> Any:
        return engine.CliOutcome(returncode=None, cancelled=True)

    status2, results2, passed2, failed2, error2, skipped2, err_msg2 = engine.execute_goal_whart_ui(
        "打开首页",
        environment=dict(_ENV),
        cancel_event=threading.Event(),
        allowed_targets=("127.0.0.1",),
        cli_runner=cancelled_cli,
        health_checker=_healthy,
    )
    assert (status2, passed2, failed2, skipped2, err_msg2) == ("cancelled", 0, 0, 1, "执行已取消")
    assert results2[0]["status"] == "skipped" and "执行已取消" in results2[0]["message"]


# ---------- runs/start-goal plumbing: 记录落库字段 / 节点与环境门禁 / 失败与取消（t-968） ----------


_GOAL_DEFAULT_ENV = dict(_ENV)


def _goal_host(
    node: dict[str, Any] | None = None,
    env: dict[str, Any] | None = _GOAL_DEFAULT_ENV,
    targets: list[str] | tuple[str, ...] | None = ("127.0.0.1",),
) -> dict[str, Any]:
    host: dict[str, Any] = {"tenantId": "t-1", "projectId": "p-ui", "userId": "u-1", "userDisplayName": "Alice"}
    if node is not None:
        host["executionNode"] = node
    if env is not None:
        host["environment"] = dict(env)
    # 切片E 节点化：goal 提交侧同样做出站白名单预检，宿主注入的目标表默认放行本机地址。
    if targets is not None:
        host["outboundTargets"] = list(targets)
    return host


_ONLINE_NODE = {"nodeId": "node-1", "name": "CI 测试机", "status": "online", "osName": "posix", "arch": "amd64"}
_GOAL_TEXT = "打开登录页，用正确账号登录并验证跳转到工作台"


def _passed_goal_row(name: str) -> dict[str, Any]:
    return {
        "caseId": "",
        "code": "",
        "name": name,
        "status": "passed",
        "durationMs": 1500,
        "message": "命令：whart-ui run --url http://127.0.0.1:8080 --goal 目标（URL 已脱敏）\nwhart-ui 执行成功（exit 0）。",
        "steps": [],
        "lastUrl": "http://127.0.0.1:8080/dashboard",
        "screenshotId": "",
        "blockedRequests": [],
    }


def test_runs_start_goal_end_to_end_records_fields(tmp_path: Any) -> None:
    """切片E 节点化：goal 轮次构造合成用例的 goal 计划（caseId=goal-<runId>、goal 即目标文本），
    node-result 回传后按 goal 轮次口径落单条任务级行。"""
    mods = _load_modules()
    store_mod = mods["store"]
    worker_mod = mods["worker"]
    engine_mod = mods["whart_ui_engine"]
    st = store_mod.UiAutomationStore(tmp_path / "ua-goal-e2e")
    rt = worker_mod.UiAutomationRuntime(st)
    scoped = _goal_host(_ONLINE_NODE)
    host = {"tenantId": "t-1", "projectId": "p-ui"}
    start = rt.handle_invoke(
        "runs/start-goal",
        {
            "_host": scoped,
            "projectVersionId": "v-1",
            "goal": _GOAL_TEXT,
            "nodeId": "node-1",
            "environmentId": _ENV["id"],
            "headless": True,
            "maxSteps": 40,
        },
    )
    assert start["ok"] is True, start
    item = start["item"]
    assert item["engine"] == "whart-ui" and item["status"] == "queued"
    assert item["total"] == 1 and item["nodeName"] == "CI 测试机" and item["environmentName"] == "Staging"
    assert start["mode"] == "node" and start["runId"] == item["id"]
    # 合成用例计划：caseId=goal-<runId>，goal 字段即目标文本，maxSteps 原样随计划下发。
    plan_item = start["plan"][0]
    assert plan_item["caseId"] == f"goal-{item['id']}"
    assert plan_item["kind"] == "goal" and plan_item["goal"] == _GOAL_TEXT
    assert plan_item["maxSteps"] == 40 and plan_item["headed"] is False
    assert plan_item["url"] == "http://127.0.0.1:8080"
    # 编排照常驱动：接单 → 回传（含 outRecord）→ 收尾，落 goal 轮次记录。
    first = rt.handle_invoke("runs/node-next", {"_host": host, "runId": item["id"]})
    assert first["done"] is False and first["case"]["caseId"] == f"goal-{item['id']}"
    rt.handle_invoke(
        "runs/node-result",
        {
            "_host": host,
            "runId": item["id"],
            "caseId": f"goal-{item['id']}",
            "exitCode": 0,
            "timedOut": False,
            "message": "节点 whart-ui 执行成功（exit 0）。",
            "durationMs": 900,
            "caseStatus": "passed",
        },
    )
    rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": item["id"]})
    run = rt.handle_invoke("runs/get", {"_host": host, "runId": item["id"]})["item"]
    assert run["status"] == "done" and run["engine"] == "whart-ui"
    assert run["passed"] == 1 and run["failed"] == 0 and run["passRate"] == 100
    assert run["name"] == _GOAL_TEXT, "执行记录 name = 目标全文（160 字内不截断）"
    assert run["caseIds"] == [] and run["suiteIds"] == []
    assert run["nodeId"] == "node-1" and run["nodeName"] == "CI 测试机"
    assert run["environmentId"] == _ENV["id"]
    assert run["headless"] is True
    row = run["results"][0]
    assert row["name"] == engine_mod.GOAL_RUN_TASK_NAME and row["status"] == "passed"
    assert row["caseId"] == f"goal-{item['id']}" and row["code"] == ""
    assert "目标：" in row["message"] and _GOAL_TEXT in row["message"]


def test_runs_start_goal_submit_side_gates(tmp_path: Any) -> None:
    """提交侧门禁：无目标 / 超长目标 / 节点缺失或离线 / 环境缺失，一律不创建记录；有头无本地显示不再拦截。"""
    mods = _load_modules()
    store_mod = mods["store"]
    worker_mod = mods["worker"]
    st = store_mod.UiAutomationStore(tmp_path / "ua-goal-gates")
    rt = worker_mod.UiAutomationRuntime(st)
    base = {"projectVersionId": "v-1", "goal": _GOAL_TEXT, "nodeId": "node-1", "environmentId": _ENV["id"]}

    no_goal = rt.handle_invoke("runs/start-goal", {"_host": _goal_host(_ONLINE_NODE), **base, "goal": "   "})
    assert no_goal["ok"] is False and no_goal["code"] == "invalid_input"
    long_goal = rt.handle_invoke(
        "runs/start-goal",
        {"_host": _goal_host(_ONLINE_NODE), **base, "goal": "甲" * 2001},
    )
    assert long_goal["ok"] is False and long_goal["code"] == "invalid_input"
    assert "2000" in long_goal["message"]

    no_node = rt.handle_invoke("runs/start-goal", {"_host": _goal_host(None), **base})
    assert no_node["ok"] is False and no_node["code"] == "node_missing"
    offline_node = dict(_ONLINE_NODE, status="offline")
    node_off = rt.handle_invoke("runs/start-goal", {"_host": _goal_host(offline_node), **base})
    assert node_off["ok"] is False and node_off["code"] == "node_offline"
    mismatched = rt.handle_invoke(
        "runs/start-goal",
        {"_host": _goal_host(_ONLINE_NODE), **base, "nodeId": "node-9"},
    )
    assert mismatched["ok"] is False and mismatched["code"] == "node_missing"

    no_env = rt.handle_invoke(
        "runs/start-goal",
        {"_host": _goal_host(_ONLINE_NODE, env=None), **base, "environmentId": None},
    )
    assert no_env["ok"] is False and no_env["code"] == "environment_required"
    empty_base_env = dict(_ENV, baseUrl="")
    no_base = rt.handle_invoke(
        "runs/start-goal",
        {"_host": _goal_host(_ONLINE_NODE, env=empty_base_env), **base},
    )
    assert no_base["ok"] is False and no_base["code"] == "environment_required"
    unresolved_env = rt.handle_invoke(
        "runs/start-goal",
        {"_host": _goal_host(_ONLINE_NODE), **base, "environmentId": "env-gone"},
    )
    assert unresolved_env["ok"] is False and unresolved_env["code"] == "environment_missing"

    # 切片E：有头模式的显示环境在节点机器上，基座无图形显示不再拦截提交（headed 随计划下发）。
    ok = rt.handle_invoke("runs/start-goal", {"_host": _goal_host(_ONLINE_NODE), **base, "headless": False})
    assert ok["ok"] is True, ok
    assert ok["plan"][0]["headed"] is True
    assert st.list_runs("t-1", "p-ui")["total"] == 1
    rt.handle_invoke("runs/node-finalize", {"_host": {"tenantId": "t-1", "projectId": "p-ui"}, "runId": ok["runId"]})


def test_runs_start_goal_outbound_denial_rejected_at_submit(tmp_path: Any) -> None:
    """切片E 节点化：URL 出不了白名单提交即拒（不创建记录）；health 职责已移至宿主编排循环
    （test_ui_node_run_orchestrator.py 覆盖），worker 侧不再有本地 health 失败路径。"""
    mods = _load_modules()
    store_mod = mods["store"]
    worker_mod = mods["worker"]
    st = store_mod.UiAutomationStore(tmp_path / "ua-goal-outbound")
    rt = worker_mod.UiAutomationRuntime(st)
    payload = {
        "_host": _goal_host(_ONLINE_NODE, targets=("203.0.113.0/24",)),
        "projectVersionId": "v-1",
        "goal": _GOAL_TEXT,
        "nodeId": "node-1",
        "environmentId": _ENV["id"],
    }
    denied = rt.handle_invoke("runs/start-goal", dict(payload))
    assert denied["ok"] is False and denied["code"] == "target_not_allowed", denied
    assert st.list_runs("t-1", "p-ui")["total"] == 0

    # 白名单缺失 = 全拒（fail-closed 口径与 runs/start 一致）。
    empty = rt.handle_invoke(
        "runs/start-goal",
        {"_host": _goal_host(_ONLINE_NODE, targets=()), "projectVersionId": "v-1", "goal": _GOAL_TEXT, "nodeId": "node-1", "environmentId": _ENV["id"]},
    )
    assert empty["ok"] is False and empty["code"] == "target_not_allowed"
    assert st.list_runs("t-1", "p-ui")["total"] == 0


def test_runs_start_goal_timeout_row_and_cancel(tmp_path: Any) -> None:
    """节点编排口径：超时回传 → 任务行失败落库；取消置位 → 收尾补 skipped、整轮 cancelled。"""
    mods = _load_modules()
    store_mod = mods["store"]
    worker_mod = mods["worker"]
    engine_mod = mods["whart_ui_engine"]
    host = {"tenantId": "t-1", "projectId": "p-ui"}
    payload = {
        "_host": _goal_host(_ONLINE_NODE),
        "projectVersionId": "v-1",
        "goal": _GOAL_TEXT,
        "nodeId": "node-1",
        "environmentId": _ENV["id"],
    }

    # 超时：桥回传 caseStatus=failed + timedOut → 任务行失败落库，通过率按单任务结算。
    st = store_mod.UiAutomationStore(tmp_path / "ua-goal-timeout")
    rt = worker_mod.UiAutomationRuntime(st)
    start = rt.handle_invoke("runs/start-goal", dict(payload))
    assert start["ok"] is True
    goal_case_id = f"goal-{start['item']['id']}"
    rt.handle_invoke("runs/node-next", {"_host": host, "runId": start["item"]["id"]})
    rt.handle_invoke(
        "runs/node-result",
        {
            "_host": host,
            "runId": start["item"]["id"],
            "caseId": goal_case_id,
            "exitCode": None,
            "timedOut": True,
            "message": "节点 whart-ui 执行超时（单用例上限 600 秒），子进程已终止。",
            "durationMs": 600000,
            "caseStatus": "failed",
        },
    )
    rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": start["item"]["id"]})
    run = rt.handle_invoke("runs/get", {"_host": host, "runId": start["item"]["id"]})["item"]
    assert run["status"] == "done" and run["passed"] == 0 and run["failed"] == 1
    assert "超时" in run["results"][0]["message"]
    assert run["results"][0]["name"] == engine_mod.GOAL_RUN_TASK_NAME

    # 取消：queued/running 时置位 → node-next 返回 done:cancelled → 收尾补 skipped 行。
    st2 = store_mod.UiAutomationStore(tmp_path / "ua-goal-cancel")
    rt2 = worker_mod.UiAutomationRuntime(st2)
    start2 = rt2.handle_invoke("runs/start-goal", dict(payload))
    assert start2["ok"] is True
    run_id = start2["item"]["id"]
    rt2.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    cancel = rt2.handle_invoke("runs/cancel", {"_host": host, "runId": run_id})
    assert cancel["ok"] is True
    nxt = rt2.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    assert nxt["done"] is True and nxt["status"] == "cancelled"
    rt2.handle_invoke("runs/node-finalize", {"_host": host, "runId": run_id})
    finished = rt2.handle_invoke("runs/get", {"_host": host, "runId": run_id})["item"]
    assert finished["status"] == "cancelled" and finished["skipped"] == 1
    assert finished["results"][0]["status"] == "skipped"


def test_manifest_and_worker_register_runs_start_goal() -> None:
    """清单登记 runs/start-goal: project.write，worker 侧注册同名动作处理器。"""
    import yaml

    raw = yaml.safe_load((PLUGIN_DIR / "wharttest.plugin.yaml").read_text(encoding="utf-8"))
    assert raw["entry"]["actionPermissions"]["runs/start-goal"] == "plugin.data.write"
    mods = _load_modules()
    assert "runs/start-goal" in set(mods["worker"]._HANDLERS)



# ---------- whart-ui 0.2.0: 能力探测 / 目标不截断 / 截图入库与清理 ----------


_PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"fake-png-payload"


def _shot_record() -> dict[str, Any]:
    """Upstream 0.2.0 style --out record: trace + screenshots[{step, name, path}]."""
    return {
        "schema_version": 2,
        "terminated_by": "model_done",
        "steps": 3,
        "elapsed_ms": 8539,
        "trace": [
            {"step": 1, "op": "click", "id": "e1", "label": "账号密码登录", "value": "", "ok": True, "error": ""},
            {"step": 2, "op": "click", "id": "e7", "label": "登 录", "value": "", "ok": True, "error": ""},
            {"step": 3, "op": "done", "ok": True},
        ],
        "screenshots": [
            {"step": 1, "name": "step_1_click", "path": "/tmp/shots/step_1_click.png"},
            {"step": 2, "name": "step_2_click", "path": "/tmp/shots/step_2_click.png"},
        ],
        "final_url": "http://127.0.0.1:8080/app/login",
        "error": "",
    }


def _shot_writer_cli(engine: Any, calls: list[list[str]], record: dict[str, Any], shots: bool) -> Any:
    """Fake CLI that drops PNG shots into the --screenshot-dir it was handed, then writes --out."""

    def fake_cli(args: list[str], *, timeout_seconds: float, cancel_event: Any = None) -> Any:
        calls.append(list(args))
        if shots:
            shot_dir = Path(args[args.index("--screenshot-dir") + 1])
            (shot_dir / "step_1_click.png").write_bytes(_PNG_BYTES)
            (shot_dir / "step_2_click.png").write_bytes(_PNG_BYTES)
        _write_out(_out_arg(args), record)
        return engine.CliOutcome(returncode=0)

    return fake_cli


def _recording_saver(saved: list[tuple[bytes, str, str]]) -> Any:
    def saver(raw: bytes, filename: str = "", mime_type: str = "image/jpeg") -> str:
        saved.append((bytes(raw), filename, mime_type))
        return f"art-{len(saved)}"

    return saver


def test_capability_probe_reads_help_and_caches_success_only(monkeypatch: pytest.MonkeyPatch) -> None:
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    # --help 文本含两个特征串 -> 两项能力都识别；缺特征串 / 非零退出 / 取消 -> 空能力
    outcome_v02 = engine.CliOutcome(returncode=0, stdout="  --screenshot-dir <d>  ...\n  --max-goal-chars <n>  ...")
    assert engine._probe_capabilities("fake-bin", lambda *a, **k: outcome_v02) == frozenset(
        {"max-goal-chars", "screenshots"}
    )
    legacy = engine.CliOutcome(returncode=0, stdout="  --url <url> ...")
    assert engine._probe_capabilities("fake-bin", lambda *a, **k: legacy) == frozenset()
    failed = engine.CliOutcome(returncode=1, stderr="unknown option")
    assert engine._probe_capabilities("fake-bin", lambda *a, **k: failed) == frozenset()
    cancelled = engine.CliOutcome(returncode=None, cancelled=True)
    assert engine._probe_capabilities("fake-bin", lambda *a, **k: cancelled) == frozenset()

    # 进程级缓存：同一二进制只探测一次；注入 prober 绕过缓存；探测失败不落缓存
    engine._CAPABILITY_CACHE.clear()
    counter = {"n": 0}

    def counting_runner(args: list[str], *, timeout_seconds: float, cancel_event: Any = None) -> Any:
        counter["n"] += 1
        return engine.CliOutcome(returncode=0, stdout="--screenshot-dir <d> --max-goal-chars <n>")

    monkeypatch.setattr(engine, "_run_cli", counting_runner)
    caps1 = engine.cli_capabilities()
    caps2 = engine.cli_capabilities()
    assert caps1 == caps2 == frozenset({"max-goal-chars", "screenshots"})
    assert counter["n"] == 1, "second lookup must be served from the cache"
    assert engine.cli_capabilities(lambda: frozenset({"screenshots"})) == frozenset({"screenshots"})
    assert counter["n"] == 1
    engine._CAPABILITY_CACHE.clear()


def test_case_path_passes_020_args_collects_shots_and_cleans_up() -> None:
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    record = _shot_record()
    calls: list[list[str]] = []
    saved: list[tuple[bytes, str, str]] = []
    row = engine.execute_cases_whart_ui(
        [_case(1)],
        environment=dict(_ENV),
        cancel_event=threading.Event(),
        allowed_targets=("127.0.0.1",),
        cli_runner=_shot_writer_cli(engine, calls, record, shots=True),
        health_checker=_healthy,
        artifact_saver=_recording_saver(saved),
        capability_probe=lambda: frozenset({"max-goal-chars", "screenshots"}),
    )[1][0]
    args = calls[0]
    # 新参数按序落在 --goal 之后、--out 之前：目标永不静默截断 + 每步截图
    assert args[args.index("--max-goal-chars") + 1] == "0"
    assert args[args.index("--screenshot-mode") + 1] == "every-step"
    shot_dir = args[args.index("--screenshot-dir") + 1]
    assert args.index("--screenshot-mode") < args.index("--out")
    assert "-s" not in args and "--site" not in args
    # 入库：两张 PNG 按目录名序、脱敏展示名、image/png MIME 走既有 artifact 通道
    assert len(saved) == 2 and all(blob == _PNG_BYTES for blob, _n, _m in saved)
    assert saved[0][1] == "whart-ui-01-step_1_click.png" and saved[0][2] == "image/png"
    assert saved[1][1] == "whart-ui-02-step_2_click.png"
    # 结果行带全量截图数组（t-969）；screenshotId 仍 = 最后一张（向后兼容）
    assert row["screenshotIds"] == ["art-1", "art-2"]
    assert row["screenshotNames"] == ["step_1_click", "step_2_click"]
    assert row["screenshotId"] == "art-2" == row["screenshotIds"][-1]
    # 步骤行 📷N：N 对应 screenshotIds 里该截图的 1-based 序号，done 步（无截图）不带
    lines = [line for line in row["message"].splitlines() if line.startswith("  ") and "-> " in line]
    assert lines[0].endswith("-> 成功 📷1") and lines[1].endswith("-> 成功 📷2")
    assert lines[2].endswith("-> 成功") and "📷" not in lines[2]
    # 命令回显带实际传入的新参数
    echo = row["message"].splitlines()[0]
    assert "--max-goal-chars 0" in echo and "--screenshot-mode every-step" in echo
    # 临时目录与 --out 文件一样用完即清（超时 / 取消 kill 路径见下方 fake-binary 用例）
    assert not Path(shot_dir).exists()
    assert not Path(_out_arg(args)).exists()
    assert list(Path(tempfile.gettempdir()).glob("whart-ui-shots-*")) == []


def test_legacy_cli_degrades_without_new_args() -> None:
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    calls: list[list[str]] = []
    saved: list[tuple[bytes, str, str]] = []
    row = engine.execute_cases_whart_ui(
        [_case(1)],
        environment=dict(_ENV),
        cancel_event=threading.Event(),
        allowed_targets=("127.0.0.1",),
        cli_runner=_shot_writer_cli(engine, calls, _shot_record(), shots=False),
        health_checker=_healthy,
        artifact_saver=_recording_saver(saved),
        capability_probe=lambda: frozenset(),
    )[1][0]
    args = calls[0]
    # 旧版 CLI 不认识新选项：三项一律不传，命令回显同样不带
    assert "--max-goal-chars" not in args
    assert "--screenshot-dir" not in args and "--screenshot-mode" not in args
    assert "--out" in args
    echo = row["message"].splitlines()[0]
    assert "--max-goal-chars" not in echo and "--screenshot-dir" not in echo
    assert saved == [] and row["screenshotId"] == "" and "📷" not in row["message"]
    assert row["screenshotIds"] == [] and row["screenshotNames"] == []
    assert row["status"] == "passed"


def test_goal_truncation_arg_needs_capability_screenshots_need_channel() -> None:
    """--max-goal-chars 0 只看能力；--screenshot-* 还要求有 artifact 入库通道（否则白写磁盘）。"""
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    calls: list[list[str]] = []
    both_caps = lambda: frozenset({"max-goal-chars", "screenshots"})  # noqa: E731
    engine.execute_cases_whart_ui(
        [_case(1)],
        environment=dict(_ENV),
        cancel_event=threading.Event(),
        allowed_targets=("127.0.0.1",),
        cli_runner=_shot_writer_cli(engine, calls, _shot_record(), shots=False),
        health_checker=_healthy,
        artifact_saver=None,
        capability_probe=both_caps,
    )
    args = calls[0]
    assert args[args.index("--max-goal-chars") + 1] == "0"
    assert "--screenshot-dir" not in args and "--screenshot-mode" not in args


def test_case_path_without_screenshots_keeps_empty_id_and_no_marker() -> None:
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    calls: list[list[str]] = []
    saved: list[tuple[bytes, str, str]] = []
    record = {"terminated_by": "model_done", "steps": 1, "trace": [{"step": 1, "op": "done", "ok": True}]}
    row = engine.execute_cases_whart_ui(
        [_case(1)],
        environment=dict(_ENV),
        cancel_event=threading.Event(),
        allowed_targets=("127.0.0.1",),
        cli_runner=_shot_writer_cli(engine, calls, record, shots=False),
        health_checker=_healthy,
        artifact_saver=_recording_saver(saved),
        capability_probe=lambda: frozenset({"max-goal-chars", "screenshots"}),
    )[1][0]
    # CLI 支持但本轮没产生任何截图：screenshotId 保持空、数组为空、无 📷、入库零调用
    assert row["screenshotId"] == "" and saved == [] and "📷" not in row["message"]
    assert row["screenshotIds"] == [] and row["screenshotNames"] == []
    assert row["status"] == "passed"


def test_dropped_saves_never_break_the_row() -> None:
    """saver 返回 ""（超限/空保存，store 契约）时截图被静默跳过，成败判定不受影响。"""
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    calls: list[list[str]] = []

    def over_budget_saver(raw: bytes, filename: str = "", mime_type: str = "image/jpeg") -> str:
        return ""

    row = engine.execute_cases_whart_ui(
        [_case(1)],
        environment=dict(_ENV),
        cancel_event=threading.Event(),
        allowed_targets=("127.0.0.1",),
        cli_runner=_shot_writer_cli(engine, calls, _shot_record(), shots=True),
        health_checker=_healthy,
        artifact_saver=over_budget_saver,
        capability_probe=lambda: frozenset({"max-goal-chars", "screenshots"}),
    )[1][0]
    assert row["status"] == "passed" and row["screenshotId"] == ""
    assert row["screenshotIds"] == [] and row["screenshotNames"] == []
    shot_dir = calls[0][calls[0].index("--screenshot-dir") + 1]
    assert not Path(shot_dir).exists()


def test_goal_path_passes_020_args_and_collects_shots() -> None:
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    goal = "打开登录页，检查登录元素存在"
    calls: list[list[str]] = []
    saved: list[tuple[bytes, str, str]] = []
    status, results, passed, failed, error, skipped, err_msg = engine.execute_goal_whart_ui(
        goal,
        environment=dict(_ENV),
        cancel_event=threading.Event(),
        max_steps=6,
        allowed_targets=("127.0.0.1",),
        cli_runner=_shot_writer_cli(engine, calls, _shot_record(), shots=True),
        health_checker=_healthy,
        artifact_saver=_recording_saver(saved),
        capability_probe=lambda: frozenset({"max-goal-chars", "screenshots"}),
    )
    assert (status, passed, failed, error, skipped, err_msg) == ("done", 1, 0, 0, 0, "")
    args = calls[0]
    # goal 仍在位置 5（用户原文），--max-steps 保留，新参数在 --out 之前
    assert args[:6] == ["whart-ui", "run", "--url", "http://127.0.0.1:8080", "--goal", goal]
    assert args[args.index("--max-steps") + 1] == "6"
    assert args[args.index("--max-goal-chars") + 1] == "0"
    assert args[args.index("--screenshot-mode") + 1] == "every-step"
    shot_dir = args[args.index("--screenshot-dir") + 1]
    assert args.index("--screenshot-mode") < args.index("--out")
    row = results[0]
    assert row["screenshotIds"] == ["art-1", "art-2"]
    assert row["screenshotNames"] == ["step_1_click", "step_2_click"]
    assert row["screenshotId"] == "art-2" == row["screenshotIds"][-1]
    lines = [line for line in row["message"].splitlines() if line.startswith("  ") and "-> " in line]
    assert lines[0].endswith("-> 成功 📷1") and lines[2].endswith("-> 成功")
    echo = row["message"].splitlines()[0]
    assert "--max-goal-chars 0" in echo and "--screenshot-mode every-step" in echo
    assert not Path(shot_dir).exists()
    # goal 路径旧版降级同样不传
    calls2: list[list[str]] = []
    engine.execute_goal_whart_ui(
        goal,
        environment=dict(_ENV),
        cancel_event=threading.Event(),
        allowed_targets=("127.0.0.1",),
        cli_runner=_shot_writer_cli(engine, calls2, _shot_record(), shots=False),
        health_checker=_healthy,
        artifact_saver=_recording_saver(saved),
        capability_probe=lambda: frozenset(),
    )
    assert "--max-goal-chars" not in calls2[0] and "--screenshot-dir" not in calls2[0]


def test_worker_artifacts_import_chunk_into_goal_run(tmp_path: Any) -> None:
    """切片E 节点化：goal 轮次的截图经 artifacts/import-chunk 入库（宿主桥回传分块，归到本轮 run）。"""
    mods = _load_modules()
    store_mod = mods["store"]
    worker_mod = mods["worker"]
    st = store_mod.UiAutomationStore(tmp_path / "ua-saver-wiring")
    rt = worker_mod.UiAutomationRuntime(st)
    host = {"tenantId": "t-1", "projectId": "p-ui"}
    start2 = rt.handle_invoke(
        "runs/start-goal",
        {"_host": _goal_host(_ONLINE_NODE), "projectVersionId": "v-1", "goal": _GOAL_TEXT, "nodeId": "node-1", "environmentId": _ENV["id"]},
    )
    assert start2["ok"] is True
    run_id = start2["item"]["id"]
    raw = _PNG_BYTES
    chunk = base64.b64encode(raw).decode("ascii")
    imported = rt.handle_invoke(
        "artifacts/import-chunk",
        {"_host": host, "runId": run_id, "name": "whart-ui-01-y.png", "mime": "image/png", "seq": 1, "total": 1, "contentB64": chunk},
    )
    assert imported["ok"] is True and imported["artifactId"], imported
    art2 = st.get_artifact("t-1", "p-ui", imported["artifactId"])
    assert art2["runId"] == run_id and art2["bytes"] == raw
    # 收尾不删产物：goal 轮次记录与其截图产物同存。
    rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": run_id})


def test_legacy_row_without_engine_reads_back_as_playwright(tmp_path: Any) -> None:
    mods = _load_modules()
    calls: list[dict[str, Any]] = []
    rt, _pw = _make_runtime(tmp_path, mods, calls)
    host = {"tenantId": "t-1", "projectId": "p-ui", "userId": "u-1", "userDisplayName": "Alice"}
    scoped = {
        **host,
        "environment": dict(_ENV),
        "executionNode": {"nodeId": "node-1", "name": "CI", "status": "online"},
        "outboundTargets": ["127.0.0.1"],
    }
    c = rt.handle_invoke(
        "cases/create",
        {"_host": host, "projectVersionId": "v-1", "name": "只点一下", "steps": [{"action": "click", "name": "点击"}]},
    )
    start = rt.handle_invoke(
        "runs/start",
        {"_host": scoped, "projectVersionId": "v-1", "caseIds": [c["item"]["id"]], "nodeId": "node-1", "environmentId": _ENV["id"]},
    )
    assert start["ok"] is True
    run_id = start["item"]["id"]
    rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": run_id})
    # simulate a legacy row written before the engine column existed
    with rt.store._conn() as conn:
        conn.execute("UPDATE runs SET engine = '' WHERE id = ?", (run_id,))
    got = rt.handle_invoke("runs/get", {"_host": host, "runId": run_id})
    assert got["item"]["engine"] == "playwright"


# ---------- WHTEST-1407 / WHTEST-1408 回归：目标安全通道与子进程整树回收 ----------


@pytest.mark.skipif(os.name != "posix", reason="--goal-file 权限断言与进程组 kill 均为 POSIX 口径")
def test_whattest_1407_goal_file_channel_keeps_goal_out_of_argv() -> None:
    """CLI 声明 --goal-file 时：goal 走 0600 临时文件，argv 只有文件路径，用完即删。"""
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    # 全局临时目录与本机其它进程 / 测试运行共享（并行套件、上一次崩溃残留都可能占着同名
    # 文件）；本用例钉的红线是「本轮不遗留」，不是「全机 /tmp 为空」——先记下既有文件，
    # 收尾只断言没有新增。
    pre_existing = set(Path(tempfile.gettempdir()).glob("whart-ui-goal-*"))
    calls: list[list[str]] = []
    captured: dict[str, Any] = {}

    def fake_cli(args: list[str], *, timeout_seconds: float, cancel_event: Any = None) -> Any:
        calls.append(list(args))
        goal_path = args[args.index("--goal-file") + 1]
        captured["goal_path"] = goal_path
        captured["mode"] = os.stat(goal_path).st_mode & 0o777
        captured["content"] = Path(goal_path).read_text(encoding="utf-8")
        _write_out(_out_arg(args), _shot_record())
        return engine.CliOutcome(returncode=0)

    status, results, passed, failed, _e, _s, _m = engine.execute_cases_whart_ui(
        [_case(1)],
        environment=dict(_ENV),
        cancel_event=threading.Event(),
        allowed_targets=("127.0.0.1",),
        cli_runner=fake_cli,
        health_checker=_healthy,
        capability_probe=lambda: frozenset({"goal-file", "max-goal-chars"}),
    )
    assert (status, passed, failed) == ("done", 1, 0)
    args = calls[0]
    assert "--goal" not in args and "--goal-file" in args
    # 明文凭据绝不出现在 argv（宿主机进程列表可见面）：目标原文与渲染后的密码都不在
    joined = "\x00".join(args)
    assert "SuperSecret99!" not in joined
    assert "输入密码" not in joined
    # 文件存在期权限 0600、内容为完整合成目标；执行结束后立即删除
    assert captured["mode"] == 0o600
    assert "SuperSecret99!" in captured["content"]
    assert "请按以上用例在页面上逐步执行并完成验证。" in captured["content"]
    assert not Path(captured["goal_path"]).exists()
    assert set(Path(tempfile.gettempdir()).glob("whart-ui-goal-*")) - pre_existing == set()
    # 命令行回显反映真实 argv（只有路径，不含明文）；目标段仍按用户裁决 2026-12-13 明文展示
    # （合成目标为多行，「目标：」只标记首行，密码在步骤行里）
    lines = results[0]["message"].splitlines()
    assert lines[0].startswith("命令：whart-ui run --url http://127.0.0.1:8080 --goal-file")
    assert "SuperSecret99!" not in lines[0]
    assert any(line.startswith("目标：") for line in lines)
    assert "SuperSecret99!" in results[0]["message"]
    assert engine.PLAINTEXT_SCOPE_NOTICE in results[0]["message"]


@pytest.mark.skipif(os.name != "posix", reason="进程组 kill 为 POSIX 口径")
def test_whattest_1407_goal_file_discarded_on_timeout_and_cancel() -> None:
    """超时 / 取消 kill 路径同样删除 --goal-file 临时文件（与 --out 同一生命周期红线）。"""
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    # 同上：只钉「本轮不遗留」，既有残留（并行运行 / 崩溃遗留）不计入断言。
    pre_existing = set(Path(tempfile.gettempdir()).glob("whart-ui-goal-*"))
    seen_paths: list[str] = []

    def timed_out_cli(args: list[str], *, timeout_seconds: float, cancel_event: Any = None) -> Any:
        seen_paths.append(args[args.index("--goal-file") + 1])
        return engine.CliOutcome(returncode=None, timed_out=True)

    status, results, *_rest = engine.execute_cases_whart_ui(
        [_case(1)],
        environment=dict(_ENV),
        cancel_event=threading.Event(),
        allowed_targets=("127.0.0.1",),
        cli_runner=timed_out_cli,
        health_checker=_healthy,
        capability_probe=lambda: frozenset({"goal-file"}),
    )
    assert status == "done" and results[0]["status"] == "failed"
    for goal_path in seen_paths:
        assert not Path(goal_path).exists()

    cancel = threading.Event()
    seen_paths.clear()

    def cancelled_cli(args: list[str], *, timeout_seconds: float, cancel_event: Any = None) -> Any:
        seen_paths.append(args[args.index("--goal-file") + 1])
        cancel.set()
        return engine.CliOutcome(returncode=None, cancelled=True)

    status, results, *_rest = engine.execute_cases_whart_ui(
        [_case(2, "第二条")],
        environment=dict(_ENV),
        cancel_event=cancel,
        allowed_targets=("127.0.0.1",),
        cli_runner=cancelled_cli,
        health_checker=_healthy,
        capability_probe=lambda: frozenset({"goal-file"}),
    )
    assert status == "cancelled" and results[0]["status"] == "skipped"
    for goal_path in seen_paths:
        assert not Path(goal_path).exists()
    assert set(Path(tempfile.gettempdir()).glob("whart-ui-goal-*")) - pre_existing == set()


def test_whattest_1407_goal_run_path_uses_goal_file_when_capable() -> None:
    """免用例目标执行（t-968）同一通道：--goal-file + 0600 + 用完即删 + 回显只有路径。"""
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    calls: list[list[str]] = []
    captured: dict[str, Any] = {}

    def fake_cli(args: list[str], *, timeout_seconds: float, cancel_event: Any = None) -> Any:
        calls.append(list(args))
        goal_path = args[args.index("--goal-file") + 1]
        captured["goal_path"] = goal_path
        captured["mode"] = os.stat(goal_path).st_mode & 0o777
        captured["content"] = Path(goal_path).read_text(encoding="utf-8")
        return engine.CliOutcome(returncode=0)

    status, results, passed, failed, error, skipped, _m = engine.execute_goal_whart_ui(
        "打开后台并保存设置（密码 SuperSecret99!）",
        environment=dict(_ENV),
        cancel_event=threading.Event(),
        allowed_targets=("127.0.0.1",),
        cli_runner=fake_cli,
        health_checker=_healthy,
        capability_probe=lambda: frozenset({"goal-file"}),
    )
    assert (status, passed, failed, error, skipped) == ("done", 1, 0, 0, 0)
    args = calls[0]
    assert "--goal" not in args and args[args.index("--goal-file") + 1] == captured["goal_path"]
    assert captured["mode"] == 0o600
    assert captured["content"] == "打开后台并保存设置（密码 SuperSecret99!）"
    assert not Path(captured["goal_path"]).exists()
    lines = results[0]["message"].splitlines()
    assert lines[0].startswith("命令：whart-ui run --url http://127.0.0.1:8080 --goal-file")
    assert "SuperSecret99!" not in lines[0]
    assert any(line.startswith("目标：") and "SuperSecret99!" in line for line in lines)


def test_whattest_1407_goal_argv_fallback_without_cli_support() -> None:
    """旧版 CLI 未声明 --goal-file：保持既有 --goal argv 协议（对外行为兼容的正例）。"""
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    calls: list[list[str]] = []
    row = engine.execute_cases_whart_ui(
        [_case(1)],
        environment=dict(_ENV),
        cancel_event=threading.Event(),
        allowed_targets=("127.0.0.1",),
        cli_runner=_record_cli(engine, _shot_record(), calls),
        health_checker=_healthy,
        capability_probe=lambda: frozenset(),
    )[1][0]
    args = calls[0]
    assert "--goal-file" not in args
    assert args[args.index("--goal") + 1].startswith("测试目标：管理员正常登录")
    assert "SuperSecret99!" in args[args.index("--goal") + 1]
    assert row["status"] == "passed"
    # 兼容路径的任务日志同样带明文范围提示（WHTEST-1407 后半条）
    assert engine.PLAINTEXT_SCOPE_NOTICE in row["message"]


@pytest.mark.skipif(os.name != "posix", reason="start_new_session / killpg 均为 POSIX 口径")
def test_whattest_1408_subprocess_runs_in_own_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """Popen 必须 start_new_session（自有进程组），超时 / 取消才能 killpg 整树而不误伤调用方。"""
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    captured: dict[str, Any] = {}
    real_popen = subprocess.Popen
    sleep_bin = shutil.which("sleep") or "/bin/sleep"

    def recording_popen(args: list[str], **kwargs: Any) -> Any:
        captured.update(kwargs)
        return real_popen(args, **kwargs)

    monkeypatch.setattr(engine.subprocess, "Popen", recording_popen)
    outcome = engine._run_cli([sleep_bin, "0"], timeout_seconds=5.0)
    assert outcome.returncode == 0 and outcome.timed_out is False
    assert captured.get("start_new_session") is True


@pytest.mark.skipif(os.name != "posix", reason="进程组整树回收为 POSIX 口径")
def test_whattest_1408_timeout_kills_whole_process_tree(tmp_path: Any) -> None:
    """超时 kill 必须回收 CLI 派生的整棵进程树（进程组），而不只是直连子进程。

    fake CLI 先落自己的 pid、再派生一个 sleep 子进程并等待：修复前只 kill 直连子进程时
    sleep 存活，测试失败；修复后 killpg 连同 sleep 一起回收。
    """
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    sleep_bin = shutil.which("sleep") or "/bin/sleep"
    script = tmp_path / "fake_whart_ui_tree.sh"
    pids_file = tmp_path / "tree-pids"
    script.write_text(
        "#!/bin/bash\n"
        f"echo $$ > {pids_file}\n"
        f"{sleep_bin} 300 &\n"
        f"echo $! >> {pids_file}\n"
        "wait\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    outcome = engine._run_cli(["/bin/bash", str(script)], timeout_seconds=1.0)
    assert outcome.timed_out is True
    pids = [int(x) for x in pids_file.read_text(encoding="utf-8").split()]
    assert len(pids) == 2, "fake CLI must record both its own and its child's pid"

    def _alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True

    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and any(_alive(pid) for pid in pids):
        time.sleep(0.05)
    assert not any(_alive(pid) for pid in pids), f"process tree members still alive: {pids}"


@pytest.mark.skipif(os.name != "posix", reason="进程组整树回收为 POSIX 口径")
def test_whattest_1408_cancel_kills_whole_process_tree(tmp_path: Any) -> None:
    """取消 kill 走同一条 killpg 路径：取消后整棵派生进程树（含浏览器子进程）都被回收。"""
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    sleep_bin = shutil.which("sleep") or "/bin/sleep"
    script = tmp_path / "fake_whart_ui_tree_cancel.sh"
    pids_file = tmp_path / "tree-pids-cancel"
    script.write_text(
        "#!/bin/bash\n"
        f"echo $$ > {pids_file}\n"
        f"{sleep_bin} 300 &\n"
        f"echo $! >> {pids_file}\n"
        "wait\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    cancel = threading.Event()

    def set_soon() -> None:
        time.sleep(0.3)
        cancel.set()

    threading.Thread(target=set_soon, daemon=True).start()
    outcome = engine._run_cli(["/bin/bash", str(script)], timeout_seconds=30.0, cancel_event=cancel)
    assert outcome.cancelled is True
    pids = [int(x) for x in pids_file.read_text(encoding="utf-8").split()]
    assert len(pids) == 2

    def _alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True

    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and any(_alive(pid) for pid in pids):
        time.sleep(0.05)
    assert not any(_alive(pid) for pid in pids), f"process tree members still alive: {pids}"
