"""whart-ui model-driven execution engine for the WHartTest UI Automation plugin.

Optional execution engine alongside the Playwright step engine
(browser_engine.execute_cases_playwright). Each UI case is flattened into one natural
language goal and executed as a single "whart-ui run" CLI task on the worker machine
(pure model-driven web automation, local Qwen3 UI decision model). Results are recorded
per task: pass/fail comes from the CLI exit code plus a redacted output excerpt. The CLI
also writes a structured result via ``--out <file>`` (``{results: [...]}`` with a per-step
``trace``); we render that trace into the case log as an observability add-on placed right
after the verdict line, before the goal text and output echo (t-955) - a missing/broken
--out file degrades to one warning line and never changes pass/fail. whart-ui 0.2.0 adds
--max-goal-chars（默认 2000 会在长目标上静默截断）and --screenshot-dir/--screenshot-mode:
a one-shot --help capability probe gates them in the argv（旧版自动降级不传）; every-step
screenshots are collected through the artifact channel into the result row screenshotId
(last shot) with per-step 📱→📷 markers in the step log, and the per-task screenshot temp
directory is always removed with the task's process. Step log lines carry a 📷 marker when
that step has a stored screenshot.

Security invariants (same red lines as the Playwright engine):

* the project outbound allowlist is enforced on the environment base URL through the
  existing outbound.validate_url before any case runs - an empty/missing whitelist
  denies every target (fail-closed), and no -s/--site alias is ever used (the URL is
  pinned to the selected project environment);
* 执行记录中的账号密码按用户裁决（2026-12-13）明文展示：goal_log、命令行回显的 --goal 与
  --out 步骤行的「值=」均渲染替换后的真实值，HTML 报告导出同样会带明文，分享执行记录需
  注意范围；
* URL 保持 redact_url（URL query 参数非用例凭据，维持既有脱敏口径）；CLI stdout/stderr
  摘要（输出回显段）内容不可控，仍过 redact.sweep_secrets；
* the composed goal carries rendered credential values (the model needs them to drive
  the UI). When the CLI advertises ``--goal-file`` (same one-shot --help capability
  probe, WHTEST-1407) the goal goes through a 0600 temp file and argv only carries the
  file path, so plaintext credentials never appear in the host process list; the file is
  unlinked right after the CLI process ends, kill paths included. CLIs without the flag
  keep the ``--goal`` argv fallback (unknown flags hard-fail on old versions) — that
  residual argv exposure ends once the installed whart-ui ships ``--goal-file``. The
  stored goal log keeps those values verbatim per the user ruling above, and every task
  log carries PLAINTEXT_SCOPE_NOTICE (execution details and the HTML report export both
  include plaintext credentials — mind the audience before sharing); whart-ui's own
  login state (~/.whart-ui) stays user-owned and is never read or written here.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from browser_engine import EngineError, env_variables_and_secrets, render_template
from outbound import validate_url
from redact import is_sensitive_name, redact_url, sweep_secrets

ENGINE_PLAYWRIGHT = "playwright"
ENGINE_WHART_UI = "whart-ui"
WHART_UI_BIN = "whart-ui"

# 有头模式（--headed）在无图形显示的服务器上必然起不来浏览器：不发起 whart-ui run，
# 直接按失败记录这条可读原因（worker.runs/start 提交侧同因预判，文案保持同源）。
HEADED_NO_DISPLAY_MESSAGE = (
    "当前服务器无图形显示环境，有头模式无法启动浏览器；"
    "请改用无头模式，或在服务器上配置 DISPLAY / VNC 后重试"
)

HEALTH_TIMEOUT_SECONDS = 60.0
DEFAULT_CASE_TIMEOUT_SECONDS = 600
CASE_TIMEOUT_FLOOR_SECONDS = 30
CASE_TIMEOUT_CEILING_SECONDS = 3600
# Output kept per case in the stored log (chars): enough to explain a failure, small
# enough to keep results_json and the T1 frame within budget. The goal log is stored
# verbatim per the 2026-12-13 user ruling (no secret sweep) and only clipped here.
GOAL_LOG_LIMIT = 1200
OUTPUT_LOG_LIMIT = 2000
# WHTEST-1407 范围提示：按用户裁决（2026-12-13）执行记录明文展示账号密码，且 HTML 报告导出
# 会原样携带任务日志。提示独立成行（UI 分区解析归入 notes，不进命令行 mono 行），执行详情
# 与导出文件都会带明文，分享前请注意范围。
PLAINTEXT_SCOPE_NOTICE = (
    "范围提示：执行详情与 HTML 报告导出均按用户裁决（2026-12-13）明文展示账号密码，分享前请注意范围。"
)
# --out structured result (verified against upstream whart-ui src/runner.js): each record
# carries `trace` (list of per-step dicts: step/op/id/label/value/ok/changed/error/...)
# and `steps` (the step *count*, an int). Every rendered field is capped so a chatty run
# cannot blow up the stored log; the whole section is observability-only.
STEP_SUMMARY_LIMIT = 120
STEP_URL_LIMIT = 200
STEPS_LOG_MAX = 50
# whart-ui 0.2.0 新增选项的能力探测（t-968）：一次 --help（exit 0）按特征串判定，按二进制
# 缓存进程级结果；探测失败不缓存——本机装好/升级 CLI 后下一轮运行即可拿到新能力，无需重启。
# 旧版 CLI 不认识的选项会直接报错退出，所以能力缺失时 argv 自动降级不传（向后兼容）。
CAPABILITY_PROBE_TIMEOUT_SECONDS = 20.0
CAPABILITY_MAX_GOAL_CHARS = "max-goal-chars"
CAPABILITY_SCREENSHOTS = "screenshots"
# WHTEST-1407: CLI 把目标经 0600 临时文件读入（argv 只留 --goal-file <路径>），明文账号密码
# 不再出现在宿主机进程列表。旧版 CLI 不认识该选项会直接报错退出，所以仍按 --help 能力探测
# 决定是否启用；探测不到时回落 argv 明文（残余风险见模块 docstring 安全红线一节）。
CAPABILITY_GOAL_FILE = "goal-file"
_CAPABILITY_HELP_MARKERS = {
    CAPABILITY_MAX_GOAL_CHARS: "--max-goal-chars",
    CAPABILITY_SCREENSHOTS: "--screenshot-dir",
    CAPABILITY_GOAL_FILE: "--goal-file",
}
# 截图模式固定 every-step（每步留证）；单用例入库张数对齐步骤展示上限，防止 max-steps
# 拉满时 artifact 体积失控。
SCREENSHOT_MODE_EVERY_STEP = "every-step"
SCREENSHOT_COLLECT_MAX = STEPS_LOG_MAX
_SCREENSHOT_SUFFIXES = (".png", ".jpg", ".jpeg")
_SCREENSHOT_STEM_MAX = 60
_SHOT_STEP_RE = re.compile(r"step[_-]?(\d+)")
# trace 动作 op → 中文动词（面向用户渲染）；未知 op 原样展示（不猜）。done 不是页面
# 动作而是模型的完成判定，保持既有「模型判定任务完成」语义。
_STEP_OP_VERBS: dict[str, str] = {
    "fill": "填写",
    "click": "点击",
    "navigate": "打开页面",
    "goto": "打开页面",
    "open": "打开页面",
    "wait": "等待",
    "scroll": "滚动",
    "select": "选择",
    "press": "按键",
    "done": "模型判定任务完成",
}
_CLI_POLL_SECONDS = 0.2
# WHTEST-1408: killpg 后回收直连子进程的宽限（SIGKILL 不可阻塞，超时只可能是管道/等待态异常）。
_TREE_REAP_SECONDS = 5.0


@dataclass(frozen=True)
class CliOutcome:
    """Result of one whart-ui CLI invocation (health check or case task)."""

    returncode: int | None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    cancelled: bool = False
    spawn_error: str = ""


def case_timeout_seconds() -> float:
    """Per-case subprocess ceiling (seconds): WHARTTEST_UI_WHART_UI_CASE_TIMEOUT or 10 min."""
    raw = str(os.environ.get("WHARTTEST_UI_WHART_UI_CASE_TIMEOUT") or "").strip()
    try:
        value = float(raw)
    except ValueError:
        return float(DEFAULT_CASE_TIMEOUT_SECONDS)
    return max(CASE_TIMEOUT_FLOOR_SECONDS, min(CASE_TIMEOUT_CEILING_SECONDS, value))


def _kill_process_tree(proc: subprocess.Popen[str]) -> None:
    """SIGKILL the CLI's whole process group and reap the direct child (WHTEST-1408).

    The CLI is spawned with ``start_new_session`` (POSIX), so it leads its own process
    group and ``killpg`` reaches the Playwright browser tree it derived — killing only
    the direct child left half-started Chromium processes behind after timeout / cancel.
    Non-POSIX hosts keep the direct-child kill (same reach as before this fix); the
    Windows equivalent would be a Job Object, which this engine does not manage.
    """
    if os.name == "posix":
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except OSError:
            # group already gone (child reaped / never started) — direct kill below is
            # belt-and-braces, never a second signal to a recycled pgid: getpgid() either
            # resolved above or the pgid belonged to the dead child.
            pass
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=_TREE_REAP_SECONDS)
    except subprocess.TimeoutExpired:
        # SIGKILL'd processes cannot run code; only a wedged wait() can land here — the
        # run thread must stay live, the pipes are drained by the caller's communicate.
        pass


def _run_cli(
    args: list[str],
    *,
    timeout_seconds: float,
    cancel_event: threading.Event | None = None,
) -> CliOutcome:
    """Run a whart-ui CLI command with a hard wall-clock ceiling and cancel support.

    The child runs in its own session (POSIX), so when the timeout expires or the run is
    cancelled the whole derived process tree is killed via the process group and reaped
    (WHTEST-1408) — a hung model endpoint can never keep browsers or the run thread alive
    forever.
    """
    deadline = time.monotonic() + max(1.0, timeout_seconds)
    try:
        proc = subprocess.Popen(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            # own session/process group: timeout & cancel killpg the whole tree
            start_new_session=(os.name == "posix"),
        )
    except OSError as exc:
        return CliOutcome(returncode=None, spawn_error=str(exc))
    while True:
        if cancel_event is not None and cancel_event.is_set():
            _kill_process_tree(proc)
            return CliOutcome(returncode=proc.returncode, cancelled=True)
        try:
            out, err = proc.communicate(timeout=_CLI_POLL_SECONDS)
            return CliOutcome(returncode=proc.returncode, stdout=out or "", stderr=err or "")
        except subprocess.TimeoutExpired:
            if time.monotonic() >= deadline:
                _kill_process_tree(proc)
                try:
                    out, err = proc.communicate(timeout=5.0)
                except subprocess.TimeoutExpired:  # kill may still leave pipes busy
                    out, err = "", ""
                return CliOutcome(
                    returncode=proc.returncode,
                    stdout=out or "",
                    stderr=err or "",
                    timed_out=True,
                )


def has_graphical_display(env: Mapping[str, str] | None = None) -> bool:
    """True when this process environment exposes a usable graphical display.

    --headed launches a visible Chrome window: it needs X11 (DISPLAY) or Wayland
    (WAYLAND_DISPLAY). Whitespace-only values count as missing, so a botched shell
    export cannot slip through the fail-fast.
    """
    environ = os.environ if env is None else env
    return bool(
        str(environ.get("DISPLAY") or "").strip()
        or str(environ.get("WAYLAND_DISPLAY") or "").strip()
    )


def default_health_check() -> tuple[bool, str]:
    """whart-ui health availability probe: exit 0 means the local model endpoint is usable."""
    outcome = _run_cli([WHART_UI_BIN, "health"], timeout_seconds=HEALTH_TIMEOUT_SECONDS)
    if outcome.cancelled:
        return False, "whart-ui health 检查已取消。"
    if outcome.returncode == 0:
        return True, ""
    hint = "whart-ui 模型端点不可用：请在本机运行 whart-ui setup 初始化本地模型（或执行 whart-ui health 手动核查）后重试。"
    detail = outcome.spawn_error or _summarize_text(outcome.stdout, outcome.stderr)
    if detail:
        hint = f"{hint}（{detail}）"
    return False, hint


_CAPABILITY_CACHE: dict[str, frozenset[str]] = {}
_CAPABILITY_LOCK = threading.Lock()


def _probe_capabilities(bin_path: str, runner: Callable[..., CliOutcome]) -> frozenset[str]:
    """Supported 0.2.0 feature names, read off one --help invocation (exit 0 required)."""
    outcome = runner([bin_path, "--help"], timeout_seconds=CAPABILITY_PROBE_TIMEOUT_SECONDS)
    if outcome.cancelled or outcome.returncode != 0:
        return frozenset()
    help_text = outcome.stdout or ""
    return frozenset(name for name, marker in _CAPABILITY_HELP_MARKERS.items() if marker in help_text)


def cli_capabilities(prober: Callable[[], frozenset[str]] | None = None) -> frozenset[str]:
    """Capability flags of the local whart-ui CLI, probed once per binary and cached.

    Injected prober（测试注入）bypasses the cache. Failed probes are not cached: a CLI that
    could not answer --help（未安装 / 旧版异常）must not pin the process to the degraded
    argv for its lifetime — the next run re-probes and picks up an upgrade without restart.
    """
    if prober is not None:
        return prober()
    with _CAPABILITY_LOCK:
        cached = _CAPABILITY_CACHE.get(WHART_UI_BIN)
    if cached is not None:
        return cached
    caps = _probe_capabilities(WHART_UI_BIN, _run_cli)
    if caps:
        with _CAPABILITY_LOCK:
            _CAPABILITY_CACHE[WHART_UI_BIN] = caps
    return caps


def screenshot_cli_args(caps: frozenset[str], shot_dir: str | None) -> list[str]:
    """argv additions for the new options: goal never silently truncated, shots when stored.

    --max-goal-chars 0 只在 CLI 声明支持时传（旧版会拒绝未知选项直接退出）；截图选项还要求
    调用方提供了 artifact 入库通道——没有通道时截图只会白写磁盘、残留敏感像素。
    """
    args: list[str] = []
    if CAPABILITY_MAX_GOAL_CHARS in caps:
        args += ["--max-goal-chars", "0"]
    if shot_dir:
        args += ["--screenshot-dir", shot_dir, "--screenshot-mode", SCREENSHOT_MODE_EVERY_STEP]
    return args


def capability_command_echo(caps: frozenset[str], shot_dir: str | None) -> str:
    """The same options for the 任务日志 argv echo（只回显实际传了的参数）。"""
    parts = []
    if CAPABILITY_MAX_GOAL_CHARS in caps:
        parts.append(" --max-goal-chars 0")
    if shot_dir:
        parts.append(f" --screenshot-dir {shot_dir} --screenshot-mode {SCREENSHOT_MODE_EVERY_STEP}")
    return "".join(parts)


def make_screenshot_dir(caps: frozenset[str], artifact_saver: Callable[..., str] | None) -> str | None:
    """Per-task screenshot temp dir, or None when shots are not both supported and storable."""
    if artifact_saver is None or CAPABILITY_SCREENSHOTS not in caps:
        return None
    try:
        return tempfile.mkdtemp(prefix="whart-ui-shots-")
    except OSError:
        # 无处落盘就不请求截图：CLI 没有 --screenshot-dir 时默认行为不受影响。
        return None


def _shot_mime(suffix: str) -> str:
    return "image/png" if suffix == ".png" else "image/jpeg"


def _shot_display_name(upstream_name: str, index: int) -> str:
    """Neutral artifact display name: order prefix + sanitized upstream stem.

    上游文件名可能携带任务/goal 派生文本，入库名只保留 [A-Za-z0-9._-] 并截断——目标原文
    与凭据绝不经截图文件名进入 artifact 通道（store 侧还有一层 / 与反斜杠归一兜底）。
    """
    stem = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.splitext(upstream_name)[0]).strip("._")
    suffix = os.path.splitext(upstream_name)[1].lower()
    if suffix not in _SCREENSHOT_SUFFIXES:
        suffix = ".png"
    return f"whart-ui-{index:02d}-{stem[:_SCREENSHOT_STEM_MAX] or 'shot'}{suffix}"


_SHOT_NAME_PREFIX_RE = re.compile(r"^whart-ui-\d+-")


def _shot_short_name(display_name: str) -> str:
    """screenshotNames 条目：展示名去 whart-ui-NN- 前缀与扩展名（如 step_2_fill）。"""
    return os.path.splitext(_SHOT_NAME_PREFIX_RE.sub("", display_name))[0]


def collect_screenshots(
    record: dict[str, Any] | None,
    shot_dir: str | None,
    artifact_saver: Callable[..., str] | None,
) -> tuple[list[str], dict[int, int], list[str]]:
    """Store every screenshot in the shot dir (name order) via the artifact channel.

    Returns (artifact_ids, {trace step -> 1-based shot order}, short names aligned with
    the ids). The dir listing is the source of truth（shots survive a killed child whose
    --out never landed）; the --out screenshots entries（0.2.0: {step, name, path}）supply
    the step mapping for the camera step markers, with the step_N_ filename pattern as
    fallback. Oversized / empty saves（saver 返回 ""）are skipped silently — collection
    never affects pass/fail.
    """
    if not shot_dir or artifact_saver is None:
        return [], {}, []
    try:
        files = sorted(
            path
            for path in Path(shot_dir).iterdir()
            if path.is_file() and path.suffix.lower() in _SCREENSHOT_SUFFIXES
        )
    except OSError:
        return [], {}, []
    step_by_name: dict[str, int] = {}
    if isinstance(record, dict):
        for entry in record.get("screenshots") or []:
            if isinstance(entry, dict):
                name = os.path.basename(str(entry.get("path") or entry.get("name") or ""))
                step = entry.get("step")
                if name and isinstance(step, int):
                    step_by_name[name] = step
    art_ids: list[str] = []
    shot_marks: dict[int, int] = {}
    shot_names: list[str] = []
    for index, path in enumerate(files[:SCREENSHOT_COLLECT_MAX], start=1):
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        match = _SHOT_STEP_RE.search(path.name)
        step = step_by_name.get(path.name)
        if step is None and match:
            step = int(match.group(1))
        display_name = _shot_display_name(path.name, index)
        art_id = str(
            artifact_saver(
                raw,
                filename=display_name,
                mime_type=_shot_mime(path.suffix.lower()),
            )
        )
        if art_id:
            art_ids.append(art_id)
            shot_names.append(_shot_short_name(display_name))
            if step:
                shot_marks[step] = len(art_ids)
    return art_ids, shot_marks, shot_names


def build_case_goal(case: dict[str, Any], variables: dict[str, str]) -> str:
    """Flatten one structured case into the natural language goal sent to whart-ui."""
    lines: list[str] = []
    name = str(case.get("name") or "").strip()
    if name:
        lines.append(f"测试目标：{name}")
    description = str(case.get("description") or "").strip()
    if description:
        lines.append(f"用例描述：{description}")
    preconditions = str(case.get("preconditions") or "").strip()
    if preconditions:
        lines.append(f"前置条件：{preconditions}")
    steps = [s for s in (case.get("steps") or []) if isinstance(s, dict) and not s.get("disabled")]
    if steps:
        lines.append("执行步骤：")
        for idx, step in enumerate(steps, start=1):
            label = str(step.get("name") or "").strip() or str(step.get("action") or "").strip()
            value = render_template(str(step.get("value") or ""), variables).strip()
            expected = str(step.get("expected") or "").strip()
            piece = f"{idx}. {label}" if label else f"{idx}. {str(step.get('action') or '')}"
            if value:
                piece += f"（输入/取值：{value}）"
            if expected:
                piece += f"，预期：{expected}"
            lines.append(piece)
    lines.append("请按以上用例在页面上逐步执行并完成验证。")
    return "\n".join(lines)


def case_goal(case: dict[str, Any], variables: dict[str, str]) -> str:
    """Per-case goal priority (t-970): stored goal first, flatten fallback.

    用例存储了 whart-ui 执行目标（whartUiGoal 非空且未过期 whartUiGoalStale）时直接用——
    省去生成时间；否则把结构化用例拍平成自然语言目标。存储目标视为最终文本、不再做变量
    替换（拍平路径才做 render_template）。
    """
    stored = str(case.get("whartUiGoal") or "").strip()
    if stored and not bool(case.get("whartUiGoalStale")):
        return stored
    return build_case_goal(case, variables)


def _case_secrets(case: dict[str, Any], variables: dict[str, str], env_secrets: set[str]) -> set[str]:
    """Secret values kept out of the remaining redacted surfaces.

    Environment secrets (flagged or sensitive-named variables) plus any literal step value
    whose label looks like a credential. 用户裁决（2026-12-13）后 goal_log 与步骤值不再掩码，
    这组值只剩两个用途：URL 的 redact_url 与 CLI stdout/stderr 摘要（输出回显段）的 sweep。
    """
    secrets = set(env_secrets)
    for step in case.get("steps") or []:
        if not isinstance(step, dict):
            continue
        value = render_template(str(step.get("value") or ""), variables).strip()
        if not value:
            continue
        label = " ".join(str(step.get(key) or "") for key in ("name", "target", "value") if step.get(key))
        if is_sensitive_name(label):
            secrets.add(value)
    return secrets


def case_secrets(case: dict[str, Any], variables: dict[str, str], env_secrets: set[str]) -> set[str]:
    """Public alias of _case_secrets.

    节点执行模式（t-1014 切片B）在 worker 侧组装执行计划时，用同一口径算出每条用例的脱敏
    密钥集，结果回传时按它做 URL 脱敏与输出回显 sweep——口径必须与本地引擎完全一致，故
    收口在这里导出别名供 worker 使用。
    """
    return _case_secrets(case, variables, env_secrets)


def _summarize_text(stdout: str, stderr: str) -> str:
    parts = [p.strip() for p in (stdout, stderr) if p and p.strip()]
    return " | ".join(parts)


def _redact_excerpt(text: str, secrets: set[str]) -> str:
    redacted = sweep_secrets(text, secrets)
    if len(redacted) > OUTPUT_LOG_LIMIT:
        return redacted[:OUTPUT_LOG_LIMIT] + "…（输出已截断）"
    return redacted


def _make_out_path() -> str:
    """Create the unique empty ``--out`` file for one case (0600, temp dir)."""
    fd, path = tempfile.mkstemp(prefix="whart-ui-out-")
    os.close(fd)
    return path


def _discard_out_file(path: str) -> None:
    """Best-effort removal of the ``--out`` / ``--goal-file`` temp file (kill paths too)."""
    try:
        os.unlink(path)
    except OSError:
        pass


def _make_goal_file(goal: str) -> str:
    """Write the composed goal to one 0600 temp file for ``--goal-file`` (WHTEST-1407).

    mkstemp guarantees owner-only (0600) permissions at creation; the CLI then reads the
    goal from the file path carried in argv instead of the plaintext itself, so account
    passwords never appear in the host process list. The file lives exactly as long as
    the CLI process and is unlinked in the caller's finally (timeout / cancel included).
    """
    fd, path = tempfile.mkstemp(prefix="whart-ui-goal-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(goal)
    except BaseException:
        # the fd is closed by the context manager even on failure; never leave the
        # plaintext goal behind on a half-written write.
        _discard_out_file(path)
        raise
    return path


def _clip(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit] + "…"


def _load_out_record(path: str) -> tuple[dict[str, Any] | None, str]:
    """Best-effort read of the CLI ``--out`` JSON (``{results: [...]}``, one task per run).

    Returns ``(record, warning)``: any missing/broken file degrades to a one-line warning;
    pass/fail stays with the exit code and must never depend on this file.
    """
    try:
        with open(path, encoding="utf-8") as fh:
            payload = json.load(fh)
    except FileNotFoundError:
        return None, "--out 结果文件未生成（CLI 未写入），跳过步骤轨迹。"
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        # json.JSONDecodeError is a ValueError subclass; unreadable/garbled file -> ignore.
        return None, f"--out 结果文件解析失败，已忽略（{type(exc).__name__}）。"
    results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(results, list) or not results or not isinstance(results[0], dict):
        return None, "--out results 为空或结构不符，已忽略。"
    return results[0], ""


def _trace_entries(record: dict[str, Any]) -> list[dict[str, Any]]:
    """Per-step entries from the --out record (upstream keeps them in ``trace``).

    ``steps`` holds the step *count* upstream; a list under ``steps`` is accepted
    defensively in case a future CLI moves the array there.
    """
    for key in ("trace", "steps"):
        entries = record.get(key)
        if isinstance(entries, list):
            return [entry for entry in entries if isinstance(entry, dict)]
    return []


def _step_summary(entry: dict[str, Any]) -> str:
    """One-line readable summary for a trace entry (clipped by caller).

    步骤值按用户裁决（2026-12-13）原样展示 CLI 上报内容，平台侧不再额外掩码。
    格式：中文动词 「label」值=xxx + 尾注（已变更/回退定位/失败）；不输出内部元素编号
    （id，形如 eN）与英文动作原词。未知 op 原样兜底；无 op（模型输出没解析成动作）
    时保留 raw 原文便于排查。
    """
    op = str(entry.get("op") or "").strip()
    if op:
        parts: list[str] = [_STEP_OP_VERBS.get(op, op)]
        label = str(entry.get("label") or "").strip()
        value = str(entry.get("value") or "")
        if label:
            parts.append(f"「{label}」值={value}" if value else f"「{label}」")
        elif value:
            parts.append(f"值={value}")
    else:
        # decision-level failure (model output not parseable) additionally carries raw text
        parts = ["模型输出无法解析"]
        raw = str(entry.get("raw") or "").strip()
        if raw:
            parts.append(f"原始输出：{raw}")
    summary = " ".join(parts)
    if entry.get("changed"):
        summary += "（已变更）"
    if entry.get("fallback"):
        summary += "（回退定位）"
    error = str(entry.get("error") or "").strip()
    if error:
        summary += f"（失败：{error}）"
    return summary


def _step_line(index: int, entry: dict[str, Any], secrets: set[str], shot_no: int = 0) -> str:
    """One rendered step line: 序号 + 中文动词摘要（截 120）+ 页面 URL（若有；脱敏后截 200）+ 成败."""
    # 用户裁决（2026-12-13）：步骤行「值=」如实展示 CLI 上报的真实值，平台侧不额外再掩码；
    # URL 仍过 redact_url（URL 参数非用例凭据，保持既有口径）。
    summary = _clip(_step_summary(entry), STEP_SUMMARY_LIMIT)
    url = ""
    raw_url = str(entry.get("url") or "").strip()
    if raw_url:
        # redact before clipping: a truncated query value must never leak a partial secret
        url = f"（页面：{_clip(redact_url(raw_url, secrets), STEP_URL_LIMIT)}）"
    verdict = "成功" if entry.get("ok") else "失败"
    # 📷 标记该步有截图入库（符号通用，不新增 i18n 键）；📷N 的 N 对应结果行
    # screenshotIds 里该截图的 1-based 序号（📷2 → 第 2 张），与前端逐张按钮对号。
    shot_mark = f" 📷{shot_no}" if shot_no else ""
    return f"  {index}. {summary}{url} -> {verdict}{shot_mark}"


def _render_steps_section(
    record: dict[str, Any],
    secrets: set[str],
    shot_marks: Mapping[int, int] | None = None,
) -> str:
    """Render the 模型执行步骤（N 步） log section from the --out trace (capped)."""
    entries = _trace_entries(record)
    if not entries:
        return ""
    marks = shot_marks or {}
    lines = [f"模型执行步骤（{len(entries)} 步）："]
    for index, entry in enumerate(entries[:STEPS_LOG_MAX], start=1):
        entry_step = entry.get("step")
        shot_no = marks.get(entry_step, 0) if isinstance(entry_step, int) else 0
        lines.append(_step_line(index, entry, secrets, shot_no))
    if len(entries) > STEPS_LOG_MAX:
        lines.append(f"  …（共 {len(entries)} 步，已达展示上限，仅保留前 {STEPS_LOG_MAX} 步）")
    return "\n".join(lines)


def _final_url(record: dict[str, Any], secrets: set[str]) -> str:
    """Redacted ``final_url`` for the result row and the log (empty when absent)."""
    raw = str(record.get("final_url") or "").strip()
    if not raw:
        return ""
    return _clip(redact_url(raw, secrets), STEP_URL_LIMIT)


def execute_cases_whart_ui(
    cases: list[dict[str, Any]],
    *,
    environment: dict[str, Any] | None,
    cancel_event: threading.Event,
    stop_on_fail: bool = False,
    headless: bool | None = None,
    allowed_targets: Sequence[str] | None = (),
    on_progress: Callable[[list[dict[str, Any]], int, int, int, int], None] | None = None,
    case_timeout: float | None = None,
    health_checker: Callable[[], tuple[bool, str]] | None = None,
    cli_runner: Callable[..., CliOutcome] | None = None,
    artifact_saver: Callable[..., str] | None = None,
    capability_probe: Callable[[], frozenset[str]] | None = None,
) -> tuple[str, list[dict[str, Any]], int, int, int, int, str]:
    """Execute cases one whart-ui task each; returns the same tuple shape as Playwright runs.

    Raises EngineError when the local whart-ui model endpoint is unhealthy and
    OutboundError when the environment base URL is missing, malformed or refused by the
    project outbound whitelist - both abort the whole run with a readable reason.
    """
    check = health_checker or default_health_check
    runner = cli_runner or _run_cli
    ok, health_msg = check()
    if not ok:
        raise EngineError("whart_ui_unavailable", health_msg)

    base_url = str((environment or {}).get("baseUrl") or "").strip()
    # 同一条出站红线：环境地址必须先过白名单校验（解析 DNS），不合法 / 不在白名单直接整轮失败。
    checked = validate_url(base_url, resolve_dns=True, allowed=allowed_targets)
    landing_url = redact_url(checked.url, set())
    variables, env_secrets = env_variables_and_secrets(environment)
    timeout = case_timeout if case_timeout is not None else case_timeout_seconds()
    headed = ["--headed"] if headless is False else []
    if headed and not has_graphical_display():
        # Fail-fast: no whart-ui run is spawned at all when --headed has no display to
        # attach to - every case is recorded failed with the same readable reason the
        # runs/start submit-side pre-check (worker.py) reports.
        blocked = [
            _task_row(case, "failed", 0, HEADED_NO_DISPLAY_MESSAGE, landing_url)
            for case in cases
        ]
        if on_progress is not None:
            on_progress(blocked, 0, len(blocked), 0, 0)
        return "done", blocked, 0, len(blocked), 0, 0, ""

    # 0.2.0 能力探测（进程级缓存）：支持才带 --max-goal-chars 0 / --screenshot-*；旧版降级
    # 不传（向后兼容）。截图目录每用例独立、用完即清（与 --out 文件同一生命周期红线）。
    caps = cli_capabilities(capability_probe)
    results: list[dict[str, Any]] = []
    passed = failed = error = skipped = 0
    cancelled = False
    halted = False

    for case in cases:
        if cancel_event.is_set():
            cancelled = True
            skipped += 1
            results.append(_task_row(case, "skipped", 0, "执行已取消", landing_url))
            if on_progress is not None:
                on_progress(results, passed, failed, error, skipped)
            continue
        if halted:
            skipped += 1
            results.append(
                _task_row(case, "skipped", 0, "前置用例失败（套件已开启失败即停）", landing_url)
            )
            if on_progress is not None:
                on_progress(results, passed, failed, error, skipped)
            continue

        t0 = time.monotonic()
        secrets = _case_secrets(case, variables, env_secrets)
        stored_goal = str(case.get("whartUiGoal") or "").strip()
        goal = case_goal(case, variables)
        # The --out file lives exactly as long as this case's process: created before the
        # spawn and always unlinked afterwards (timeout kill / cancel kill included), so
        # no result JSON echoing the rendered goal context is ever left on the worker disk.
        out_path = _make_out_path()
        # WHTEST-1407: the composed goal carries rendered credential values. When the CLI
        # advertises --goal-file it goes through a 0600 temp file and argv only carries
        # the path; CLIs without the flag keep the --goal argv fallback (probe-gated:
        # unknown flags hard-fail on old versions). The file is unlinked right after the
        # process ends, kill paths included.
        goal_path = _make_goal_file(goal) if CAPABILITY_GOAL_FILE in caps else ""
        shot_dir = make_screenshot_dir(caps, artifact_saver)
        shot_ids: list[str] = []
        shot_marks: dict[int, int] = {}
        shot_names: list[str] = []
        try:
            outcome = runner(
                [
                    WHART_UI_BIN,
                    "run",
                    "--url",
                    checked.url,
                    *(["--goal-file", goal_path] if goal_path else ["--goal", goal]),
                    *headed,
                    *screenshot_cli_args(caps, shot_dir),
                    "--out",
                    out_path,
                ],
                timeout_seconds=timeout,
                cancel_event=cancel_event,
            )
            record, out_warning = (None, "") if outcome.cancelled else _load_out_record(out_path)
            if not outcome.cancelled:
                # 截图入库（超时/失败的落盘截图同样收——卡住的现场最有价值）；取消不收。
                shot_ids, shot_marks, shot_names = collect_screenshots(record, shot_dir, artifact_saver)
        finally:
            _discard_out_file(out_path)
            if goal_path:
                _discard_out_file(goal_path)
            if shot_dir:
                shutil.rmtree(shot_dir, ignore_errors=True)
        duration = max(0, int((time.monotonic() - t0) * 1000))
        if outcome.cancelled:
            cancelled = True
            skipped += 1
            results.append(_task_row(case, "skipped", duration, "执行已取消", landing_url))
            if on_progress is not None:
                on_progress(results, passed, failed, error, skipped)
            continue
        excerpt = _redact_excerpt(_summarize_text(outcome.stdout, outcome.stderr), secrets)
        # 用户裁决（2026-12-13）：执行记录不隐藏密码 —— goal_log 按替换后的真实值落盘（不再过
        # sweep_secrets），仅保留 GOAL_LOG_LIMIT 长度截断；命令行回显同样用未掩码 goal。HTML
        # 报告导出同样会带明文，分享执行记录需注意范围。
        goal_log = goal
        if len(goal_log) > GOAL_LOG_LIMIT:
            goal_log = goal_log[:GOAL_LOG_LIMIT] + "…（已截断）"
        # 任务日志第一行回显实际 argv（结论行与后续各段之前）：argv 真实值仍驱动模型，落盘
        # 口径按用户裁决（2026-12-13）—— URL 过 redact_url、goal 用未掩码的真实 goal（goal
        # 为多行文本，回显压成单行）；--goal-file 通道时 argv 只回显文件路径，目标全文仍在
        # 下方「目标：」段明文展示（WHTEST-1407）。"whart-ui" 即 WHART_UI_BIN。
        command_line = (
            "命令：whart-ui run --url "
            + redact_url(checked.url)
            + (f" --goal-file {goal_path}" if goal_path else " --goal " + goal_log.replace("\n", " "))
            + (" --headed" if headed else "")
            + capability_command_echo(caps, shot_dir)
            + f" --out {out_path}"
            + "（URL 已脱敏；账号密码按用户裁决 2026-12-13 明文展示）"
        )
        # --out 可观测段（模型执行步骤 / 最终页面 URL / 模型侧耗时；--out 缺失或损坏时退化为
        # 一行告警）紧随结论行前置，目标全文与输出回显后置 —— CLI 的输出会把目标原文再复述
        # 一遍，长文本会把最有信息量的步骤轨迹顶到底部（t-955）。步骤值与目标全文按用户裁决
        # （2026-12-13）明文展示，URL 保持 redact_url；成败判定仍只看退出码，--out 只作可观测
        # 性补充。
        observability: list[str] = []
        final_url = ""
        if record is not None:
            final_url = _final_url(record, secrets)
            steps_section = _render_steps_section(record, secrets, shot_marks or None)
            if steps_section:
                observability.append(steps_section)
            if final_url:
                observability.append(f"最终页面 URL：{final_url}")
            elapsed_ms = record.get("elapsed_ms")
            if isinstance(elapsed_ms, (int, float)) and not isinstance(elapsed_ms, bool):
                observability.append(
                    f"模型侧耗时 {int(elapsed_ms)} ms（whart-ui --out 上报的模型执行耗时，区别于平台计时）"
                )
        elif out_warning:
            observability.append(f"--out 增强信息不可用：{out_warning}")
        log_text = "\n".join(
            [*observability, f"目标：{goal_log}", f"输出：{excerpt or '（无输出）'}"]
        )
        row_url = final_url or landing_url
        if outcome.timed_out:
            failed += 1
            halted = bool(stop_on_fail)
            message = (
                f"{command_line}\n"
                f"whart-ui 执行超时（单用例上限 {int(timeout)} 秒），子进程已终止。\n"
                f"{PLAINTEXT_SCOPE_NOTICE}\n{log_text}"
            )
            results.append(_task_row(case, "failed", duration, message, row_url))
        elif outcome.returncode == 0:
            passed += 1
            message = f"{command_line}\nwhart-ui 执行成功（exit 0）。\n{PLAINTEXT_SCOPE_NOTICE}\n{log_text}"
            results.append(_task_row(case, "passed", duration, message, row_url))
        else:
            failed += 1
            halted = bool(stop_on_fail)
            reason = f"exit {outcome.returncode}" if outcome.returncode is not None else outcome.spawn_error
            message = f"{command_line}\nwhart-ui 执行失败（{reason}）。\n{PLAINTEXT_SCOPE_NOTICE}\n{log_text}"
            results.append(_task_row(case, "failed", duration, message, row_url))
        # t-970: 失败且有存储目标 → 结果行带 goalStale，worker 收尾把用例目标置过期（文本保留）。
        if stored_goal and results[-1]["status"] == "failed":
            results[-1]["goalStale"] = True
        if shot_ids:
            # 结果行带全量截图数组（前端逐张渲染查看入口）；screenshotId 仍 = 最后一张
            # （最终现场，向后兼容既有测试/前端），其余各步经 📷N 步骤标记可对号。
            results[-1]["screenshotId"] = shot_ids[-1]
            results[-1]["screenshotIds"] = list(shot_ids)
            results[-1]["screenshotNames"] = list(shot_names)
        if on_progress is not None:
            on_progress(results, passed, failed, error, skipped)

    final_status = "cancelled" if cancelled else "done"
    return final_status, results, passed, failed, error, skipped, ("执行已取消" if cancelled else "")


# 免用例目标执行（t-968）的结果任务行显示名：goal 全文落在目标段与执行记录 name（截 160）里。
GOAL_RUN_TASK_NAME = "AI 目标执行"


def _clip_goal_log(goal: str) -> str:
    """Goal text as stored in the task log: verbatim (2026-12-13 ruling), length-capped only."""
    if len(goal) > GOAL_LOG_LIMIT:
        return goal[:GOAL_LOG_LIMIT] + "…（已截断）"
    return goal


def _task_log_message(
    *,
    command_line: str,
    verdict_line: str,
    observability: list[str],
    goal_log: str,
    excerpt: str,
) -> str:
    """One task log in the shared section order (t-955): 命令 → 结论 → 范围提示 → 可观测段 → 目标 → 输出."""
    return "\n".join(
        [command_line, verdict_line, PLAINTEXT_SCOPE_NOTICE, *observability, f"目标：{goal_log}", f"输出：{excerpt or '（无输出）'}"]
    )


def _run_whart_ui_task(
    *,
    goal: str,
    checked_url: str,
    headed: list[str],
    max_steps: int | None,
    secrets: set[str],
    timeout: float,
    landing_url: str,
    task_name: str,
    cancel_event: threading.Event,
    runner: Callable[..., CliOutcome],
    caps: frozenset[str] = frozenset(),
    shot_dir: str | None = None,
    artifact_saver: Callable[..., str] | None = None,
) -> tuple[dict[str, Any], int]:
    """Execute one whart-ui CLI task and build its result row (used by the goal-run path).

    The composed ``goal`` is the text actually sent to the model: goal runs (t-968) pass the
    user text verbatim. The case path keeps its own inline assembly untouched (t-931); this
    helper reuses the same module-level building blocks (--out 解析 / 步骤渲染 / 脱敏口径 /
    0.2.0 新参数与截图入库). Returns ``(result_row, duration_ms)``; row.status is passed /
    failed / skipped (cancel).
    """
    t0 = time.monotonic()
    # The --out file lives exactly as long as this task's process: created before the spawn
    # and always unlinked afterwards (timeout kill / cancel kill included), so no result JSON
    # echoing the goal context is ever left on the worker disk.
    out_path = _make_out_path()
    # WHTEST-1407: same goal channel as the case path — 0600 temp file when the CLI
    # advertises --goal-file, argv carries only the file path; --goal fallback otherwise.
    goal_path = _make_goal_file(goal) if CAPABILITY_GOAL_FILE in caps else ""
    shot_ids: list[str] = []
    shot_marks: dict[int, int] = {}
    shot_names: list[str] = []
    try:
        outcome = runner(
            [
                WHART_UI_BIN,
                "run",
                "--url",
                checked_url,
                *(["--goal-file", goal_path] if goal_path else ["--goal", goal]),
                *headed,
                *(["--max-steps", str(max_steps)] if max_steps else []),
                *screenshot_cli_args(caps, shot_dir),
                "--out",
                out_path,
            ],
            timeout_seconds=timeout,
            cancel_event=cancel_event,
        )
        record, out_warning = (None, "") if outcome.cancelled else _load_out_record(out_path)
        if not outcome.cancelled:
            # 截图入库（超时/失败的落盘截图同样收——卡住的现场最有价值）；取消不收。
            shot_ids, shot_marks, shot_names = collect_screenshots(record, shot_dir, artifact_saver)
    finally:
        _discard_out_file(out_path)
        if goal_path:
            _discard_out_file(goal_path)
        if shot_dir:
            shutil.rmtree(shot_dir, ignore_errors=True)
    duration = max(0, int((time.monotonic() - t0) * 1000))
    task = {"id": "", "code": "", "name": task_name}
    if outcome.cancelled:
        return _task_row(task, "skipped", duration, "执行已取消", landing_url), duration
    excerpt = _redact_excerpt(_summarize_text(outcome.stdout, outcome.stderr), secrets)
    goal_log = _clip_goal_log(goal)
    # 任务日志第一行回显实际 argv（结论行与后续各段之前）：argv 真实值仍驱动模型，落盘
    # 口径按用户裁决（2026-12-13）—— URL 过 redact_url、goal 用未掩码的真实 goal（goal
    # 为多行文本，回显压成单行）；--goal-file 通道时 argv 只回显文件路径，目标全文仍在
    # 下方「目标：」段明文展示（WHTEST-1407）。"whart-ui" 即 WHART_UI_BIN。
    command_line = (
        "命令：whart-ui run --url "
        + redact_url(checked_url)
        + (f" --goal-file {goal_path}" if goal_path else " --goal " + goal_log.replace("\n", " "))
        + (" --headed" if headed else "")
        + (f" --max-steps {max_steps}" if max_steps else "")
        + capability_command_echo(caps, shot_dir)
        + f" --out {out_path}"
        + "（URL 已脱敏；账号密码按用户裁决 2026-12-13 明文展示）"
    )
    # --out 可观测段（模型执行步骤 / 最终页面 URL / 模型侧耗时；--out 缺失或损坏时退化为
    # 一行告警）紧随结论行前置，目标全文与输出回显后置 —— CLI 的输出会把目标原文再复述
    # 一遍，长文本会把最有信息量的步骤轨迹顶到底部（t-955）。步骤值与目标全文按用户裁决
    # （2026-12-13）明文展示，URL 保持 redact_url；成败判定仍只看退出码，--out 只作可观测
    # 性补充。
    observability: list[str] = []
    final_url = ""
    if record is not None:
        final_url = _final_url(record, secrets)
        steps_section = _render_steps_section(record, secrets, shot_marks or None)
        if steps_section:
            observability.append(steps_section)
        if final_url:
            observability.append(f"最终页面 URL：{final_url}")
        elapsed_ms = record.get("elapsed_ms")
        if isinstance(elapsed_ms, (int, float)) and not isinstance(elapsed_ms, bool):
            observability.append(
                f"模型侧耗时 {int(elapsed_ms)} ms（whart-ui --out 上报的模型执行耗时，区别于平台计时）"
            )
    elif out_warning:
        observability.append(f"--out 增强信息不可用：{out_warning}")
    row_url = final_url or landing_url
    if outcome.timed_out:
        status = "failed"
        verdict_line = f"whart-ui 执行超时（单任务上限 {int(timeout)} 秒），子进程已终止。"
    elif outcome.returncode == 0:
        status = "passed"
        verdict_line = "whart-ui 执行成功（exit 0）。"
    else:
        status = "failed"
        reason = f"exit {outcome.returncode}" if outcome.returncode is not None else outcome.spawn_error
        verdict_line = f"whart-ui 执行失败（{reason}）。"
    row = _task_row(
        task,
        status,
        duration,
        _task_log_message(
            command_line=command_line,
            verdict_line=verdict_line,
            observability=observability,
            goal_log=goal_log,
            excerpt=excerpt,
        ),
        row_url,
    )
    if shot_ids:
        # 与用例路径同口径：结果行带全量截图数组，screenshotId 仍 = 最后一张（向后兼容）。
        row["screenshotId"] = shot_ids[-1]
        row["screenshotIds"] = list(shot_ids)
        row["screenshotNames"] = list(shot_names)
    return row, duration


def execute_goal_whart_ui(
    goal: str,
    *,
    environment: dict[str, Any] | None,
    cancel_event: threading.Event,
    headless: bool | None = None,
    max_steps: int | None = None,
    allowed_targets: Sequence[str] | None = (),
    on_progress: Callable[[list[dict[str, Any]], int, int, int, int], None] | None = None,
    case_timeout: float | None = None,
    health_checker: Callable[[], tuple[bool, str]] | None = None,
    cli_runner: Callable[..., CliOutcome] | None = None,
    artifact_saver: Callable[..., str] | None = None,
    capability_probe: Callable[[], frozenset[str]] | None = None,
) -> tuple[str, list[dict[str, Any]], int, int, int, int, str]:
    """Execute one free-form natural language goal directly (no stored case); t-968.

    Same safety assembly as ``execute_cases_whart_ui``: health pre-check, project outbound
    whitelist on the environment base URL, headed-without-display fail-fast, single-task
    wall-clock ceiling and the --out step trace. The only difference: the goal is the user
    text verbatim (never flattened from a case), and the run carries exactly one task row.
    Raises ``EngineError`` (unhealthy model endpoint) / ``OutboundError`` (missing, malformed
    or non-whitelisted base URL) before anything is recorded as a task result.
    """
    check = health_checker or default_health_check
    runner = cli_runner or _run_cli
    ok, health_msg = check()
    if not ok:
        raise EngineError("whart_ui_unavailable", health_msg)

    base_url = str((environment or {}).get("baseUrl") or "").strip()
    # 同一条出站红线：环境地址必须先过白名单校验（解析 DNS），不合法 / 不在白名单直接整轮失败。
    checked = validate_url(base_url, resolve_dns=True, allowed=allowed_targets)
    landing_url = redact_url(checked.url, set())
    _variables, env_secrets = env_variables_and_secrets(environment)
    secrets = set(env_secrets)
    timeout = case_timeout if case_timeout is not None else case_timeout_seconds()
    headed = ["--headed"] if headless is False else []
    if headed and not has_graphical_display():
        # Fail-fast: no whart-ui run is spawned when --headed has no display; the single task
        # is recorded failed with the same readable reason the runs/start-goal submit-side
        # pre-check (worker.py) reports.
        blocked = [
            _task_row({"id": "", "code": "", "name": GOAL_RUN_TASK_NAME}, "failed", 0, HEADED_NO_DISPLAY_MESSAGE, landing_url)
        ]
        if on_progress is not None:
            on_progress(blocked, 0, 1, 0, 0)
        return "done", blocked, 0, 1, 0, 0, ""

    # 0.2.0 能力探测与截图目录：与用例路径同一套门控（支持才传 / 有入库通道才截图）。
    caps = cli_capabilities(capability_probe)
    shot_dir = make_screenshot_dir(caps, artifact_saver)
    row, _duration = _run_whart_ui_task(
        goal=goal,
        checked_url=checked.url,
        headed=headed,
        max_steps=max_steps,
        secrets=secrets,
        timeout=timeout,
        landing_url=landing_url,
        task_name=GOAL_RUN_TASK_NAME,
        cancel_event=cancel_event,
        runner=runner,
        caps=caps,
        shot_dir=shot_dir,
        artifact_saver=artifact_saver,
    )
    results = [row]
    if row["status"] == "passed":
        passed, failed, error, skipped = 1, 0, 0, 0
    elif row["status"] == "skipped":
        passed, failed, error, skipped = 0, 0, 0, 1
    else:
        passed, failed, error, skipped = 0, 1, 0, 0
    cancelled = row["status"] == "skipped"
    if on_progress is not None:
        on_progress(results, passed, failed, error, skipped)
    final_status = "cancelled" if cancelled else "done"
    return final_status, results, passed, failed, error, skipped, ("执行已取消" if cancelled else "")

def _task_row(case: dict[str, Any], status: str, duration_ms: int, message: str, last_url: str) -> dict[str, Any]:
    """Task-level result row; last_url carries the redacted --out final_url when available."""
    return {
        "caseId": str(case.get("id") or ""),
        "code": str(case.get("code") or ""),
        "name": str(case.get("name") or ""),
        "status": status,
        "durationMs": duration_ms,
        "message": message,
        "steps": [],
        "lastUrl": last_url,
        "screenshotId": "",
        "screenshotIds": [],
        "screenshotNames": [],
        "blockedRequests": [],
    }


def task_row(case: dict[str, Any], status: str, duration_ms: int, message: str, last_url: str) -> dict[str, Any]:
    """Public alias of _task_row.

    节点执行模式（t-1014 切片B）回传结果适配为任务级结果行、以及收尾补 skipped 行时复用
    同一行形状，避免 worker 侧再手写一份字段漂移。
    """
    return _task_row(case, status, duration_ms, message, last_url)


def build_node_task_row(
    case: dict[str, Any],
    *,
    status: str,
    duration_ms: int,
    checked_url: str,
    headed: bool,
    node_name: str,
    exit_code: int | None,
    timed_out: bool,
    goal: str,
    node_output: str,
    record: dict[str, Any] | None,
    record_warning: str,
    secrets: set[str],
    landing_url: str,
    screenshot_ids: Sequence[str] | None = None,
    timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """Compose one node-mode task result row (t-1014 切片B, runs/node-result).

    The whart-ui CLI ran on the execution node; the worker adapts the reported outcome into the
    same task-level row and the same task-log section order as the local engine (命令 → 结论 →
    范围提示 → --out 可观测段 → 目标 → 输出), so the T2 page renders it through the shared
    section parser unchanged. Pass/fail stays with the reported exit code / timeout — the --out
    record is observability only. 口径与本地引擎逐项一致：URL 过 redact_url、节点输出摘要过
    sweep_secrets 并按 OUTPUT_LOG_LIMIT 截断、目标全文按用户裁决（2026-12-13）明文展示仅截长。
    """
    command_line = (
        f"命令：whart-ui run --url {redact_url(checked_url)}"
        + (" --headed" if headed else "")
        + f"（在执行节点「{node_name or '执行节点'}」上由节点引擎执行；URL 已脱敏）"
    )
    if timed_out:
        limit = int(timeout_seconds) if timeout_seconds else 0
        verdict_line = (
            f"whart-ui 执行超时（单用例上限 {limit} 秒），子进程已终止。"
            if limit
            else "whart-ui 执行超时，子进程已终止。"
        )
    elif exit_code == 0:
        verdict_line = "whart-ui 执行成功（exit 0）。"
    else:
        reason = f"exit {exit_code}" if exit_code is not None else "节点未返回退出码"
        verdict_line = f"whart-ui 执行失败（{reason}）。"
    observability: list[str] = []
    final_url = ""
    if record is not None:
        final_url = _final_url(record, secrets)
        steps_section = _render_steps_section(record, secrets)
        if steps_section:
            observability.append(steps_section)
        if final_url:
            observability.append(f"最终页面 URL：{final_url}")
        elapsed_ms = record.get("elapsed_ms")
        if isinstance(elapsed_ms, (int, float)) and not isinstance(elapsed_ms, bool):
            observability.append(
                f"模型侧耗时 {int(elapsed_ms)} ms（whart-ui --out 上报的模型执行耗时，区别于平台计时）"
            )
    elif record_warning:
        observability.append(f"--out 增强信息不可用：{record_warning}")
    row = _task_row(
        case,
        status,
        duration_ms,
        _task_log_message(
            command_line=command_line,
            verdict_line=verdict_line,
            observability=observability,
            goal_log=_clip_goal_log(goal),
            excerpt=_redact_excerpt(node_output, secrets),
        ),
        final_url or landing_url,
    )
    ids = [str(i).strip() for i in (screenshot_ids or []) if str(i).strip()]
    if ids:
        row["screenshotId"] = ids[-1]
        row["screenshotIds"] = list(ids)
    return row


def _node_step_status(raw: Any) -> str:
    """Map one CLI step status onto the platform step statuses (unknown → failed)."""
    value = str(raw or "").strip().lower()
    if value in ("passed", "failed", "error", "skipped"):
        return value
    if value in ("skipped", "disabled"):
        return "skipped"
    return "failed"


def _node_step_int(raw: Any) -> int:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        try:
            return int(str(raw).strip())
        except (TypeError, ValueError):
            return 0
    return int(raw)


def map_node_steps(
    record: dict[str, Any] | None,
    secrets: set[str],
    screenshot_refs: Sequence[Mapping[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Map the steps CLI ``--out`` ``steps[]`` entries onto platform step results (t-1014 切片E).

    每条 CLI 步骤 {index,status,message,usedLocator,locatorHealed,screenshot,screenshotError,
    durationMs} 映射为平台步骤行（与本地 Playwright 步骤同形状）；message 过 sweep_secrets
    （secrets 与 goal 口径同源），screenshot 文件名经基名匹配映射回 import-chunk 回流的
    artifactId（screenshotId）。截图是每步必留的证据（WHTEST-2238）：节点侧截到了却没回流入库、
    或节点侧就没截到的步骤，缺失原因写进 message 明示——截图采集仍然只降级可观测性，绝不改变
    步骤 / 用例成败。
    """
    entries: Any = record.get("steps") if isinstance(record, dict) else None
    if not isinstance(entries, list):
        entries = []
    refs_by_name: dict[str, Mapping[str, str]] = {}
    for ref in screenshot_refs or []:
        src = str((ref or {}).get("srcName") or "").replace("\\", "/")
        base = src.rsplit("/", 1)[-1].strip().lower()
        if base:
            refs_by_name.setdefault(base, ref)
    mapped: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        shot_id = ""
        shot_raw = str(entry.get("screenshot") or "").strip()
        if shot_raw:
            base = shot_raw.replace("\\", "/").rsplit("/", 1)[-1].strip().lower()
            ref = refs_by_name.get(base)
            if ref is not None:
                shot_id = str(ref.get("artifactId") or "")
        message = sweep_secrets(str(entry.get("message") or ""), secrets)
        # 缺失必须可见：screenshot 有值而 screenshotId 为空 = 节点截到了、回流 / 入库丢了这一张；
        # screenshotError 有值 = 节点侧就没截到（托管 runner 记的原因）。runner 已把显式截图步骤的
        # 失败原因写进 message，这里不重复追加。
        shot_notes: list[str] = []
        if shot_raw and not shot_id:
            shot_notes.append(f"截图保存失败（{sweep_secrets(shot_raw, secrets)[:120]}）")
        shot_error = sweep_secrets(str(entry.get("screenshotError") or "").strip(), secrets)[:200]
        if shot_error and shot_error not in message:
            shot_notes.append(f"截图失败：{shot_error}")
        if shot_notes:
            message = "；".join([message, *shot_notes]) if message else "；".join(shot_notes)
        raw_target = entry.get("target")
        target = (
            sweep_secrets(str(raw_target), secrets)
            if raw_target not in (None, "")
            else None
        )
        raw_extracted = entry.get("extracted")
        extracted: dict[str, str] | None = None
        if isinstance(raw_extracted, dict):
            extracted = {
                "name": str(raw_extracted.get("name") or ""),
                "value": sweep_secrets(str(raw_extracted.get("value") or ""), secrets)[:300],
            }
        mapped.append(
            {
                "stepId": str(entry.get("stepId") or ""),
                "no": _node_step_int(entry.get("index")),
                "name": sweep_secrets(str(entry.get("name") or ""), secrets),
                "action": str(entry.get("action") or ""),
                "target": target,
                "value": sweep_secrets(str(entry.get("value") or ""), secrets)[:500],
                "status": _node_step_status(entry.get("status")),
                "durationMs": max(0, _node_step_int(entry.get("durationMs"))),
                "message": message,
                "screenshotId": shot_id,
                "locatorHealed": bool(entry.get("locatorHealed")),
                "usedLocator": entry.get("usedLocator"),
                "extracted": extracted,
                "domSnapshot": sweep_secrets(str(entry.get("domSnapshot") or ""), secrets)[:4000],
                "blockedRequests": [],
            }
        )
    return mapped


def build_node_steps_row(
    case: dict[str, Any],
    *,
    status: str,
    duration_ms: int,
    checked_url: str,
    headed: bool,
    node_name: str,
    exit_code: int | None,
    timed_out: bool,
    node_output: str,
    record: dict[str, Any] | None,
    record_warning: str,
    secrets: set[str],
    landing_url: str,
    screenshot_refs: Sequence[Mapping[str, str]] | None = None,
    timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """Compose one node-mode steps result row (t-1014 切片E, runs/node-result kind=steps).

    CLI ``whart-ui steps`` ran on the execution node; the worker adapts the reported outcome
    into the same case-row shape as the local Playwright engine (steps[] 明细 + lastUrl +
    screenshotIds), so the T2 page renders it through the shared step renderer unchanged.
    成败只看回传的 caseStatus / 退出码（本地引擎口径：failed 与 error 都计入终止语义）；
    URL 过 redact_url、输出与步骤 message 过 sweep_secrets 并按 OUTPUT_LOG_LIMIT 截断。
    """
    managed_pw = isinstance(record, dict) and str(record.get("runner") or "") == "node-playwright"
    engine_name = "Playwright 步骤引擎（Node.js）" if managed_pw else "whart-ui steps"
    if managed_pw:
        command_line = (
            f"命令：node runner.mjs --steps-file <0600 步骤文件> --url {redact_url(checked_url)}"
            + (" --headed" if headed else "")
            + f"（在执行节点「{node_name or '执行节点'}」上由 {engine_name} 执行；URL 已脱敏）"
        )
    else:
        command_line = (
            f"命令：whart-ui steps --steps-file <0600 步骤文件> --url {redact_url(checked_url)}"
            + (" --headed" if headed else "")
            + f"（在执行节点「{node_name or '执行节点'}」上由节点引擎执行；URL 已脱敏）"
        )
    if timed_out:
        limit = int(timeout_seconds) if timeout_seconds else 0
        verdict_line = (
            f"{engine_name} 执行超时（单用例上限 {limit} 秒），子进程已终止。"
            if limit
            else f"{engine_name} 执行超时，子进程已终止。"
        )
    elif exit_code == 0:
        verdict_line = f"{engine_name} 执行成功（exit 0）。"
    else:
        reason = f"exit {exit_code}" if exit_code is not None else "节点未返回退出码"
        verdict_line = f"{engine_name} 执行失败（{reason}）。"
    observability: list[str] = []
    final_url = ""
    if record is not None:
        raw_final = str(record.get("finalUrl") or record.get("final_url") or "").strip()
        if raw_final:
            final_url = _clip(redact_url(raw_final, secrets), STEP_URL_LIMIT)
            observability.append(f"最终页面 URL：{final_url}")
    elif record_warning:
        observability.append(f"--out 增强信息不可用：{record_warning}")
    steps = map_node_steps(record, secrets, screenshot_refs)
    shot_ids: list[str] = []
    shot_names: list[str] = []
    for ref in screenshot_refs or []:
        artifact_id = str((ref or {}).get("artifactId") or "").strip()
        if artifact_id:
            shot_ids.append(artifact_id)
            shot_names.append(str((ref or {}).get("name") or ""))
    row = _task_row(
        case,
        status,
        duration_ms,
        _task_log_message(
            command_line=command_line,
            verdict_line=verdict_line,
            observability=observability,
            goal_log="",
            excerpt=_redact_excerpt(node_output, secrets),
        ),
        final_url or landing_url,
    )
    row["steps"] = steps
    if shot_ids:
        row["screenshotId"] = shot_ids[-1]
        row["screenshotIds"] = list(shot_ids)
        row["screenshotNames"] = list(shot_names)
    return row


__all__ = [
    "ENGINE_PLAYWRIGHT",
    "ENGINE_WHART_UI",
    "CAPABILITY_GOAL_FILE",
    "CAPABILITY_MAX_GOAL_CHARS",
    "CAPABILITY_PROBE_TIMEOUT_SECONDS",
    "CAPABILITY_SCREENSHOTS",
    "PLAINTEXT_SCOPE_NOTICE",
    "CliOutcome",
    "GOAL_RUN_TASK_NAME",
    "HEADED_NO_DISPLAY_MESSAGE",
    "SCREENSHOT_COLLECT_MAX",
    "SCREENSHOT_MODE_EVERY_STEP",
    "WHART_UI_BIN",
    "capability_command_echo",
    "case_timeout_seconds",
    "cli_capabilities",
    "collect_screenshots",
    "build_case_goal",
    "build_node_task_row",
    "build_node_steps_row",
    "map_node_steps",
    "case_goal",
    "case_secrets",
    "task_row",
    "default_health_check",
    "execute_cases_whart_ui",
    "execute_goal_whart_ui",
    "has_graphical_display",
    "make_screenshot_dir",
    "screenshot_cli_args",
]
