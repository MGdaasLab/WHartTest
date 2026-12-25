"""T1 JSON-RPC 2.0 stdio worker for the WHartTest UI Automation plugin."""

from __future__ import annotations

import base64
import copy
import importlib.util
import json
import math
import os
import shutil
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ai_prompts import (
    AiOutputError,
    build_diagnose_prompt,
    build_edit_prompt,
    build_generate_prompt,
    build_goal_prompt,
    build_locator_prompt,
    build_repair_prompt,
    parse_diagnose_response,
    parse_edit_response,
    parse_generate_response,
    parse_goal_response,
    parse_locator_response,
    parse_repair_response,
)
from browser_engine import (
    EngineError,
    destructive_steps_in,
    env_variables_and_secrets,
    probe_engine_status,
    probe_page_playwright,
    verify_cases_playwright,
)
from host_context import (
    ENVIRONMENT_MISSING,
    execution_node,
    execution_nodes,
    headless_option,
    narrow_environment,
    narrow_environment_summaries,
    narrow_node,
    probe_account,
    require_environment_for,
    require_online_node,
    runtime_environment,
    selected_environment,
)
from host_context import (
    message as host_message,
)
from outbound import OutboundError, combine_url, validate_url
from probe_page import extract_start_target, is_login_page
from redact import redact_url
from script_export import (
    build_cases_csv,
    build_run_report,
    build_script_zip,
    collect_upload_files,
    generate_playwright_script,
    pom_export_warnings,
    upload_export_warnings,
)
from store import (
    MAX_ARTIFACT_BYTES,
    MAX_FILTER_REQUIREMENT_IDS,
    RUN_ACTIVE_STATUSES,
    StoreError,
    UiAutomationStore,
    normalize_locator,
    normalize_whart_ui_goal,
    requirement_field_input,
)
from whart_ui_engine import (
    ENGINE_PLAYWRIGHT,
    ENGINE_WHART_UI,
    GOAL_RUN_TASK_NAME,
    build_node_steps_row,
    build_node_task_row,
    case_goal,
    case_secrets,
    case_timeout_seconds,
    task_row,
)

PLUGIN_ID = "com.wharttest.ui-automation"
PLUGIN_VERSION = "0.1.0"
# Host reads stdout via a 1 MiB line reader; keep every serialized frame safely under 900 KB.
MAX_FRAME_BYTES = 900_000
# artifacts/get 分块取回（大产物如 Playwright trace zip）：每片字节数默认 512 KB、上限 640 KB。
# 640 KB base64 后 ≈ 874 KB，加 JSON 开销仍在 MAX_FRAME_BYTES 内——超过 640 KB 单片就会撑爆
# T1 stdio 单帧（这正是历史上 trace 只能设 600 KB 的原因，现由分页解决，见 browser_engine.MAX_TRACE_BYTES）。
CHUNK_DEFAULT_BYTES = 512 * 1024
CHUNK_MAX_BYTES = 640 * 1024
# 在线回放（免下载）：把本进程 playwright 驱动包自带的网页版 trace viewer（纯静态应用）
# 一次性复制到插件数据目录，由服务端只读路由对外提供；trace zip 本体走另一条按 artifacts
# 表登记放行的路由。viewer 资源目录与 zip 目录严格分离，路径全部 fail-closed。
TRACE_VIEWER_DIRNAME = "trace-viewer"
# Playwright 驱动包内 traceViewer 静态应用的相对位置（随 playwright 版本可能调整，逐段探测）。
_TRACE_VIEWER_SOURCE_SEGMENTS = ("driver", "package", "lib", "vite", "traceViewer")
MAX_EXPORT_BYTES = 600 * 1024
MAX_EXPORT_ROWS = 5000
MAX_RUN_CASES = 200
# runs/start-goal（免用例目标执行，对话工具 wharttest__ui_goal_run）：目标长度上限与
# whart-ui --max-steps 的合法步数上限（工具层 pydantic 同口径）。
MAX_GOAL_CHARS = 2000
MAX_GOAL_STEPS = 200
RESULT_PAGE_SIZE = 50
RESULT_PAGE_MAX = 100
# ai/prepare-edit / ai/prepare-goal（对话工具）按编号扫描用例的分页上限（防止异常大库无限翻页）。
_MAX_PAGE_SCAN_PAGES = 50
# WHTEST-965: one T1 worker serves every project, so the per-project "single active run"
# rule alone lets N projects launch N Chromiums at once. A worker-level slot cap bounds the
# total number of concurrent browser sessions; runs beyond it stay queued (cancel-aware),
# and a URL inspection waits briefly then reports busy instead of piling on.
MAX_CONCURRENT_BROWSER_SESSIONS = 4
MAX_CONCURRENT_BROWSER_SESSIONS_CAP = 8
MAX_APPLY_CASES = 30
INSPECT_SLOT_WAIT_SECONDS = 15.0
_SLOT_POLL_SECONDS = 0.2
# 交互式抓取会话兜底：worker 内存态、单会话，30 分钟无抓取 / 无活动即过期（t-1009：登录类
# 操作常常超过旧 10 分钟租期）；UI 侧另有手动「延时 10 分钟」续租。会话只存在于所选执行节点
# 上（「服务器本机」有头会话已移除）；TTL 兜底只从注册表忘记会话、不在服务端强杀节点浏览器
# ——节点侧由用户显式关闭，或下次 open 被节点 CLI 的同路径存活守卫拒绝后经「关闭浏览器」回收。
INSPECT_NODE_SESSION_TTL_SECONDS = 1800.0
# WHTEST-1409: TTL 兜底原先只在下一次 inspect 调用时惰性清扫——被弃用的会话会长期占住
# 浏览器槽位并阻塞 runs/start。worker 内加一条低频定时清扫线程主动回收；等待浏览器槽位
# 之前也先扫一次，保证排队请求拿到的是「此刻真实空闲」的槽位。
INSPECT_SWEEP_INTERVAL_SECONDS = 60.0
INSPECT_SWEEP_MIN_INTERVAL_SECONDS = 0.05
# 节点执行模式（t-1014 切片B/E）：两种引擎的浏览器都开在所选执行节点机器上，worker 不再
# 本机起执行线程——宿主经 runs/node-next 逐条接单、runs/node-result 收结果、runs/node-finalize
# 收尾；节点侧截图等产物经 artifacts/import-chunk 分块回传入产物库。分块上限按 T1 单帧预算
# 定：600KB base64（解码 ≈450KB）远在 900KB 帧内，块数与并发组装缓冲也设上限防内存失控。
# 节点编排启动超时兜底：runs/start* 创建 queued 记录后等待宿主 runs/node-run → runs/node-next
# 的最大窗口。超过此窗口仍未进入 running（如触发请求丢失 / 客户端异常断开且补偿失败），
# worker 主动按失败收尾并释放项目单活名额，避免记录永久卡死在「排队中」。
NODE_RUN_START_TIMEOUT_SECONDS = 120.0
# WHTEST-2404 孤儿执行收尾的最小时龄：覆盖「runs/create 落库 → 内存注册」的正常窗口
# （毫秒级），并给触发链路留出自然延迟余量；超过此时龄仍无任何内存状态接管的在途记录
# 由兜底清扫按失败收尾，避免幽灵记录永久占住项目排队名额。
ORPHAN_RUN_SWEEP_MIN_AGE_SECONDS = 60.0
NODE_IMPORT_CHUNK_MAX_B64 = 600 * 1024
NODE_IMPORT_CHUNK_TOTAL_MAX = 4096
MAX_NODE_IMPORT_BUFFERS = 8
# ai/probe-page（t-1095「AI 生成用例先探真实页面再编写」）：目标文本上限与自然语言目标
# 同口径（2000），caseIds 上限 50；探页超时与浏览器槽位等待窗口同口径。
PROBE_MAX_GOAL_CHARS = 2000
PROBE_MAX_CASES = 50
# 探页快照（t-1094：元素库下线，探页不入库）：worker 进程内存态，probeId → {url, title,
# elements, testAccountUsed, createdAt}。容量封顶淘汰最旧；TTL 兜底过期；prepare-generate
# 取用即淘汰（消费一次）——快照只在「探页 → 生成」这一次往返内有效，不落任何存储。
PROBE_SNAPSHOT_MAX = 32
PROBE_SNAPSHOT_TTL_SECONDS = 1800.0
# diagnose/prepare（对话工具 wharttest__ui_case_repair 第一步）失败上下文聚合的展示口径：
# 步骤清单最多 50 行、单字段限长，失败信息 1500 字、DOM 快照摘录 4000 字——喂给模型的
# 部分由 build_diagnose_prompt 按既有口径再截断（message 1500 / DOM 10000）。
DIAGNOSE_STEP_ROWS_MAX = 50
DIAGNOSE_FIELD_CHARS = 200
DIAGNOSE_MESSAGE_CHARS = 1500
DIAGNOSE_SNAPSHOT_CHARS = 4000
# diagnose/parse-apply（第三步）接受的模型定位器修正条数上限（超出部分忽略并如实说明）。
DIAGNOSE_FIXES_MAX = 5
# diagnose/prepare-repair（对话修复循环，t-1220）的轮数上限缺省值：对话工具按 runId:caseId
# 计轮数并在同值处收口；这里只是 prepare-repair 未显式收到 maxRounds 时的兜底口径。
REPAIR_MAX_ROUNDS = 3


def _browser_slot_limit() -> int:
    raw = str(os.environ.get("WHARTTEST_UI_MAX_CONCURRENT_RUNS") or "").strip()
    try:
        value = int(raw)
    except ValueError:
        return MAX_CONCURRENT_BROWSER_SESSIONS
    return max(1, min(MAX_CONCURRENT_BROWSER_SESSIONS_CAP, value))


# ---------- node-mode helpers (t-1014) ----------


# runs/node-run 触发回执特有的键（宿主 resolve_node_run_command 的返回）：出现任一即按触发回执收窄。
_NODE_RUN_RECEIPT_KEYS = ("started", "runId", "queued", "alreadyRunning")


def _narrow_node_exec(raw: Any) -> dict[str, Any] | None:
    """Keep only the fields the worker needs from the host's node-command bridge result.

    _host.nodeExec 承载两种宿主回执，各留各的白名单字段：
    - 抓取桥结果（nodeInspect op）：op / ok / sessionId / …；
    - runs/node-run 触发回执：started / alreadyRunning / queued / runId / nodeId。排队标记与
      激活目标必须原样保留——runs/node-run 靠它们区分「已排队」与「已启动」；按抓取形状收窄
      会把它们全部丢掉，排队中的执行随即被确认动作按 not_found 拒绝（WHTEST-2517）。
    """
    if not isinstance(raw, dict):
        return None
    if any(key in raw for key in _NODE_RUN_RECEIPT_KEYS):
        return {
            "started": bool(raw.get("started")),
            "alreadyRunning": bool(raw.get("alreadyRunning")),
            "queued": bool(raw.get("queued")),
            "runId": _text(raw.get("runId")),
            "nodeId": _text(raw.get("nodeId")),
        }
    result = raw.get("result")
    return {
        "op": _text(raw.get("op")),
        "ok": bool(raw.get("ok")),
        "sessionId": _text(raw.get("sessionId")),
        "exitCode": raw.get("exitCode"),
        "timedOut": bool(raw.get("timedOut")),
        # 失败诊断（CLI stderr/stdout 摘要）只用于展示，再截一层防极端长文本进响应。
        "message": _text(raw.get("message"))[:600],
        "result": result if isinstance(result, dict) else None,
    }




def trace_viewer_source() -> Path | None:
    """Locate the bundled web trace viewer inside this interpreter's playwright driver package.

    只读探测、不做任何落盘：driver 包缺（未安装 playwright 或布局变化）返回 None，由调用方
    给出可读报错。探测基于 playwright 包自身的安装位置，不依赖宿主 venv 的绝对路径。
    """
    spec = importlib.util.find_spec("playwright")
    origin = getattr(spec, "origin", None) if spec is not None else None
    if not origin:
        return None
    candidate = Path(origin).parent
    for segment in _TRACE_VIEWER_SOURCE_SEGMENTS:
        candidate = candidate / segment
    if candidate.is_dir() and (candidate / "index.html").is_file():
        return candidate
    return None


def ensure_trace_viewer_assets(data_dir: Path | str, *, source: Path | None = None) -> Path:
    """Idempotently mirror the static trace viewer into ``data_dir/trace-viewer/``.

    幂等口径：目标已有 index.html 且文件数与源一致（含子目录）即视为就绪直接跳过；
    缺了再整树补拷。source 仅供测试注入；真实调用一律取本进程 playwright 驱动包。
    """
    target = Path(data_dir) / TRACE_VIEWER_DIRNAME
    src = source if source is not None else trace_viewer_source()
    if src is None or not (src / "index.html").is_file():
        raise StoreError(
            "viewer_unavailable",
            "本机 playwright 驱动包缺少网页版 trace viewer 静态资源，无法在线回放；请安装/修复 playwright 后重试。",
        )

    def _count(root: Path) -> int:
        return sum(1 for p in root.rglob("*") if p.is_file())

    if (target / "index.html").is_file() and _count(target) == _count(src):
        return target
    shutil.copytree(src, target, dirs_exist_ok=True)
    if not (target / "index.html").is_file():
        raise StoreError("viewer_unavailable", "trace viewer 静态资源复制失败，请重试或改用下载后本地查看。")
    return target


_RUN_SUMMARY_KEYS = (
    "id",
    "code",
    "name",
    "status",
    "environmentId",
    "environmentName",
    "nodeId",
    "nodeName",
    "browser",
    "headless",
    "total",
    "passed",
    "failed",
    "error",
    "skipped",
    "passRate",
    "durationMs",
    "versionId",
    "engine",
    "createdAt",
    "startedAt",
    "finishedAt",
)


@dataclass(frozen=True)
class _Scope:
    tenant: str
    project: str
    actor: str
    # 项目出网白名单（WHTEST-948）：宿主注入的 _host.outboundTargets，只进守卫、不落库。
    # 元组默认空 = 白名单缺失 / 为空时守卫按全部拒绝处理（fail-closed）。
    outbound_targets: tuple[str, ...] = ()
    # 项目环境 / 执行节点：只认宿主按清单能力位（environment:read / node:read）注入的这两份。
    # 进入 worker 的只有本插件用得到的键（环境地址与变量、节点公开档案）——请求头、函数、
    # 数据库凭据在 host_context 的入口就被丢弃，不进 worker 的状态、存储与响应。
    environment: dict[str, Any] | None = None
    # host.ai.complete 回合内 aiTool 调用（environment/summary）专用的环境摘要整表：该路径
    # 由 AgentScope 工具执行器直连 T1 worker、不经 T1 HTTP dispatch，没有按所选 id 解析的
    # _host.environment；宿主把 describe_environments_for_ai 摘要注入 _host.environmentSummaries
    # （清单声明 environment:read 才注入）。逐条经 narrow_environment_summaries 收窄。
    environment_summaries: tuple[dict[str, Any], ...] = ()
    execution_node: dict[str, Any] | None = None
    execution_nodes: tuple[dict[str, Any], ...] = ()
    # 节点命令桥回执（node:exec），worker 只读不触发，经 _narrow_node_exec 按形状收窄：
    # 抓取桥结果（t-1010）= 宿主在本 invoke 前按结构化 nodeInspect op 执行的节点命令结果；
    # 触发回执（t-1018）= runs/node-run 时宿主编排钩子的启动 / 排队回执。
    node_exec: dict[str, Any] | None = None


@dataclass
class _NodeRunState:
    """In-memory orchestration state of one node-mode run (t-1014 切片B/E).

    runs/start（两种引擎）与 runs/start-goal 只创建 queued 记录并返回编排计划；真正的执行
    循环由宿主驱动（node-next / node-result / node-finalize），worker 在内存里持游标与累计
    结果。计划项带 kind 分派：goal=whart-ui 模型驱动（明文 goal 只经宿主↔worker 的 T1 通道
    传输，绝不落库、不进任何响应快照）；steps=Playwright 步骤引擎（原始步骤 + variables/
    secrets 原样透传给节点 CLI 渲染）。结果行按本地引擎口径适配后经 update_run_progress /
    finish_run 落库。
    """

    tenant: str
    project: str
    run_id: str
    node_id: str
    node_name: str
    base_url: str
    landing_url: str
    headed: bool
    timeout_ms: int
    stop_on_fail: bool
    # 计划项 = 公共字段（caseId/code/name/kind/headed/timeoutMs/url；goal 项另带 goal 与
    # maxSteps，steps 项另带 stepsSpec）+ 下划线内部字段（_secrets 脱敏密钥集 / _storedGoal
    # 存储目标标记 / _goalBackfill 回填资格标记 / _landingUrl 展示回落地址）。
    plan: list[dict[str, Any]]
    cursor: int = 0
    started: bool = False
    cancelled: bool = False
    halted: bool = False
    inflight: str = ""
    results: list[dict[str, Any]] = field(default_factory=list)
    passed: int = 0
    failed: int = 0
    error: int = 0
    skipped: int = 0
    stale_case_ids: list[str] = field(default_factory=list)
    # t-1062 执行回填：caseId → 本次实际发送的目标文本（拍平渲染原文），finalize 收尾统一落库。
    backfill_goals: dict[str, str] = field(default_factory=dict)
    # 启动超时兜底基准时间戳（单调时钟），仅供判定「一直未进入 runs/node-next」的僵尸 queued。
    created_at_mono: float = field(default_factory=time.monotonic)
    # WHTEST-2404 排队：排队等待槽位时由宿主触发钩子随 runs/queue-activate 传入的触发者
    # 身份上下文（快照 dict，字段见宿主 _identity_payload）。链式激活后宿主用它重建编排
    # 身份（谁的执行按谁的权限跑），绝不落库、只在本进程内存里随排队项转交。
    identity: dict[str, Any] | None = None


_Handler = Callable[[Any, _Scope, dict[str, Any]], dict[str, Any]]
_HANDLERS: dict[str, _Handler] = {}


def _action(name: str) -> Callable[[_Handler], _Handler]:
    def _register(handler: _Handler) -> _Handler:
        _HANDLERS[name] = handler
        return handler

    return _register


# ---------- project-overview metrics (docs/前端插件契约.md §9) ----------


def _ratio(part: int, whole: int) -> dict[str, Any]:
    """Payload tail of a rate metric: ``value`` is the percentage (0–100, rounded half up), ``total`` is 100.

    The host draws the three number chart types from that shape (stat "87 ／ 100", gauge and progress 87%).
    A zero denominator means there is nothing to take the rate of yet: ``total`` is then ``None``, so the
    gauge and progress fall back to the number card instead of drawing an arc that reads as a measured 0%.
    """
    if whole <= 0:
        return {"value": 0, "total": None}
    return {"value": math.floor(part * 100 / whole + 0.5), "total": 100}


def _pass_rate_verdicts(m: dict[str, Any]) -> dict[str, Any]:
    """Payload of the pass-rate metric: passed ÷ executed over finished runs (skipped never ran).

    《质量指标》§22 的口径：自动化执行通过用例数 ÷ 自动化执行用例总数——通过 + 失败 + 错误，被跳过的不计。
    """
    return {
        "format": "number",
        **_ratio(int(m["runResults"]["passed"]), int(m["runExecuted"])),
    }


#: Every metric declared under ``overview.metrics`` in the manifest, id → payload builder over the counts of
#: ``store.quality_metrics``. The manifest and this table are pinned against each other by a drift test.
#: 目录按《质量指标》清单收口为 3 条（UI 自动化 §20-§22）。
_OVERVIEW_METRICS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "cases-total": lambda m: {"format": "number", "value": int(m["total"]), "total": None},
    # The denominator (the functional-case total) belongs to the Test Cases plugin: only the numerator
    # (UI automation cases) is answered here, the host divides (manifest ``denominator``).
    "ui-automation-coverage": lambda m: {"format": "number", "value": int(m["total"]), "total": None},
    "ui-run-pass-rate": _pass_rate_verdicts,
}


# ---------- payload helpers ----------


def _to_bool(value: Any, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    low = str(value).strip().lower()
    if low in ("1", "true", "yes", "on"):
        return True
    if low in ("0", "false", "no", "off", ""):
        return False
    return default


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _optional(payload: dict[str, Any], key: str) -> str | None:
    return _text(payload.get(key)) or None


def _language(payload: dict[str, Any]) -> str:
    lang = _text(payload.get("language")).lower()
    return lang if lang in ("zh", "en") else "zh"


def _engine_option(payload: dict[str, Any]) -> str:
    """Execution engine selection: default (and legacy) = Playwright step engine."""
    raw = _text(payload.get("engine")).lower().replace("_", "-")
    if not raw or raw == ENGINE_PLAYWRIGHT:
        return ENGINE_PLAYWRIGHT
    if raw == ENGINE_WHART_UI:
        return ENGINE_WHART_UI
    raise StoreError(
        "invalid_input",
        f"不支持的执行引擎：{raw}（可选：playwright=Playwright 步骤引擎、whart-ui=模型驱动引擎）。",
    )


def _id_list(raw: Any, label: str) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        parts: list[Any] = raw.split(",")
    elif isinstance(raw, list):
        parts = raw
    else:
        raise StoreError("invalid_input", f"{label} 必须是数组。")
    return list(dict.fromkeys(str(item).strip() for item in parts if str(item).strip()))


def _filter_requirement_ids(raw: Any) -> list[str]:
    """cases/list 的 requirementIds 需求筛选：数组或逗号分隔（GET 查询串只串行化标量）、
    去空去重；上限与 test-cases 同量级——树分组点击一次会带整组的 id。"""
    values = raw if isinstance(raw, list) else str(raw or "").split(",")
    req_ids: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            raise StoreError("invalid_input", "需求筛选的 ID 必须是字符串。")
        text = value.strip()
        if not text or text in seen:
            continue
        seen.add(text)
        req_ids.append(text)
    if len(req_ids) > MAX_FILTER_REQUIREMENT_IDS:
        raise StoreError(
            "invalid_input", f"一次最多按 {MAX_FILTER_REQUIREMENT_IDS} 条需求筛选。"
        )
    return req_ids



def _require_id(payload: dict[str, Any], key: str) -> str:
    val = _text(payload.get(key))
    if not val:
        raise StoreError("invalid_input", f"缺少参数 {key}。")
    return val


def _read_version(payload: dict[str, Any]) -> str | None:
    if _to_bool(payload.get("allVersions")):
        return None
    return _optional(payload, "projectVersionId")


def _require_version(payload: dict[str, Any]) -> str:
    vid = _text(payload.get("projectVersionId"))
    if not vid:
        raise StoreError("version_required", "请先在顶栏选择或创建项目版本")
    return vid


def _page(payload: dict[str, Any]) -> tuple[int, int]:
    try:
        page = max(1, int(payload.get("page") or 1))
    except (TypeError, ValueError):
        page = 1
    try:
        size = int(payload.get("pageSize") or 50)
    except (TypeError, ValueError):
        size = 50
    return page, max(1, min(200, size))


def _bounded_int(value: Any, default: int, maximum: int) -> int:
    try:
        num = default if value is None or value == "" else int(value)
    except (TypeError, ValueError):
        num = default
    return max(0, min(maximum, num))


def _stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%d-%H%M%S")


def _base64_export(filename: str, mime_type: str, content: bytes) -> dict[str, str]:
    return {
        "filename": filename,
        "mimeType": mime_type,
        "contentBase64": base64.b64encode(content).decode("ascii"),
    }


# ---------- frame budget guard ----------


def _frame_size(obj: dict[str, Any]) -> int:
    return len(json.dumps(obj, ensure_ascii=False).encode("utf-8"))


def _strip_dom_snapshots(results: list[dict[str, Any]], cap: int) -> None:
    for row in results:
        if not isinstance(row, dict):
            continue
        for step in row.get("steps") or []:
            if isinstance(step, dict) and isinstance(step.get("domSnapshot"), str):
                if len(step["domSnapshot"]) > cap:
                    step["domSnapshot"] = step["domSnapshot"][:cap]


def _page_response(run: dict[str, Any], page: list[dict[str, Any]], offset: int, total: int) -> dict[str, Any]:
    end = offset + len(page)
    return {
        "item": {**run, "results": page},
        "resultsTotal": total,
        "resultsTruncated": offset > 0 or end < total,
        "nextResultOffset": end if end < total else None,
    }


def _run_page(run: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    results = [item for item in run.get("results") or [] if isinstance(item, dict)]
    total = len(results)
    offset = _bounded_int(payload.get("resultOffset"), 0, 10**9)
    limit = max(1, _bounded_int(payload.get("resultLimit"), RESULT_PAGE_SIZE, RESULT_PAGE_MAX))
    page = copy.deepcopy(results[offset : offset + limit])
    response = _page_response(run, page, offset, total)
    while len(page) > 1 and _frame_size({"ok": True, **response}) > MAX_FRAME_BYTES:
        page = page[: len(page) // 2]
        response = _page_response(run, page, offset, total)
    return response


def _shrink_verification_snapshots(res: dict[str, Any], *, element_cap: int, text_cap: int) -> dict[str, Any]:
    """Deep-copy a verification payload with pageSnapshot elements/text shrunk to the caps."""
    candidate = copy.deepcopy(res)
    for row in candidate.get("verification", {}).get("results", []) or []:
        if not isinstance(row, dict):
            continue
        snap = row.get("pageSnapshot")
        if not isinstance(snap, dict):
            continue
        elements = snap.get("elements")
        if isinstance(elements, list):
            kept: list[Any] = []
            for el in elements[:element_cap]:
                if not isinstance(el, dict):
                    continue
                slim = dict(el)
                for field in ("name", "description", "tag"):
                    value = slim.get(field)
                    if isinstance(value, str) and len(value) > text_cap:
                        slim[field] = value[:text_cap]
                loc = slim.get("locator")
                if isinstance(loc, dict) and isinstance(loc.get("value"), str) and len(loc["value"]) > text_cap:
                    slim["locator"] = {**loc, "value": loc["value"][:text_cap]}
                fallbacks = slim.get("fallbacks")
                if isinstance(fallbacks, list):
                    slim["fallbacks"] = [fb for fb in fallbacks[:2] if isinstance(fb, dict)]
                kept.append(slim)
            snap["elements"] = kept
        title = snap.get("title")
        if isinstance(title, str) and len(title) > text_cap:
            snap["title"] = title[:text_cap]
    return candidate


def _fit_frame(res: dict[str, Any]) -> dict[str, Any]:
    framed = {"ok": True, **res}
    if _frame_size(framed) <= MAX_FRAME_BYTES:
        return framed
    # ai/verify-cases 响应（J1dwnddM9WsmTgRT）：verification.results[].pageSnapshot 带实时
    # 抓取的已验活元素（极端页面可到数百 KB），不裁剪会让整个验证动作报 result_too_large
    # 白跑。先逐级裁快照（元素数 → 文本长度 → 整个快照丢弃），都不够再落到通用裁剪。
    if isinstance(framed.get("verification"), dict) and isinstance(framed["verification"].get("results"), list):
        for element_cap, text_cap in ((12, 300), (4, 120), (0, 0)):
            candidate = _shrink_verification_snapshots(framed, element_cap=element_cap, text_cap=text_cap)
            candidate["truncated"] = True
            if _frame_size(candidate) <= MAX_FRAME_BYTES:
                return candidate
    item = framed.get("item")
    if isinstance(item, dict) and isinstance(item.get("results"), list):
        for cap in (2000, 500, 0):
            candidate = {**framed, "item": {**item, "results": copy.deepcopy(item["results"])}, "truncated": True}
            _strip_dom_snapshots(candidate["item"]["results"], cap)
            if _frame_size(candidate) <= MAX_FRAME_BYTES:
                return candidate
    for key in ("items", "created", "elements"):
        entries = framed.get(key)
        if not isinstance(entries, list) or not entries:
            continue
        kept = list(entries)
        while kept:
            candidate = {
                **framed,
                key: kept,
                "truncated": True,
                "returned": len(kept),
                f"{key}Total": len(entries),
            }
            if _frame_size(candidate) <= MAX_FRAME_BYTES:
                return candidate
            del kept[len(kept) // 2 :]
    raise StoreError("result_too_large", "返回数据超过单次响应上限，请缩小筛选范围或分批操作。")


# ---------- ai/verify-cases 墙钟预算与异步任务（J1dwnddM2WeBM4J5） ----------
#
# T1 单次 RPC 上限 = manifest entry.timeout（90s，dispatch 侧钳制 [1, 120]）：同步验证的
# 墙钟预算缺省 60s（留出校验 / 槽位等待 / 浏览器启动余量），环境变量覆盖后钳制到
# [VERIFY_TIME_BUDGET_FLOOR, VERIFY_TIME_BUDGET_CEILING]，绝不允许把同步路径调回可能超过
# 90s 的区间（修复口径是异步任务/分段执行，不是调大超时）。超预算候选一律按「未实操
# 验证 = 不通过」收口（引擎侧 fail-closed），长批次改走 async=true 的 verifyJob 轮询。
VERIFY_TIME_BUDGET_ENV = "WHARTTEST_UI_VERIFY_TIME_BUDGET_SECONDS"
VERIFY_TIME_BUDGET_DEFAULT_SECONDS = 60.0
VERIFY_TIME_BUDGET_FLOOR_SECONDS = 10.0
VERIFY_TIME_BUDGET_CEILING_SECONDS = 75.0
# 异步验证（async=true）不受 T1 单次 RPC 90s 上限约束，单独给更宽裕的墙钟预算（默认 300s、上限 600s）。
VERIFY_ASYNC_TIME_BUDGET_ENV = "WHARTTEST_UI_VERIFY_ASYNC_TIME_BUDGET_SECONDS"
VERIFY_ASYNC_TIME_BUDGET_DEFAULT_SECONDS = 300.0
VERIFY_ASYNC_TIME_BUDGET_CEILING_SECONDS = 600.0
# 异步验证任务注册表：worker 进程内存态，容量封顶淘汰最旧、TTL 兜底过期；归属按
# 租户 / 项目 fail-closed（跨项目与不存在同报 verify_job_not_found，不泄露存在性）。
VERIFY_JOB_MAX = 16
VERIFY_JOB_TTL_SECONDS = 1800.0
VERIFY_JOB_ID_PREFIX = "vfy-"
VERIFY_JOB_POLL_ACTION = "ai/verify-status"
VERIFY_JOB_MISSING_MESSAGE = "验证任务不存在或已过期：请重新发起 ai/verify-cases。"
VERIFY_JOB_ERROR_MAX_CHARS = 600


def verify_time_budget_seconds() -> float:
    """Sync verify wall-clock budget in seconds (env-overridable, clamped, never > 75s)."""
    raw = str(os.environ.get(VERIFY_TIME_BUDGET_ENV) or "").strip()
    value = VERIFY_TIME_BUDGET_DEFAULT_SECONDS
    if raw:
        try:
            value = float(raw)
        except ValueError:
            value = VERIFY_TIME_BUDGET_DEFAULT_SECONDS
    return max(VERIFY_TIME_BUDGET_FLOOR_SECONDS, min(VERIFY_TIME_BUDGET_CEILING_SECONDS, value))


def verify_async_time_budget_seconds() -> float:
    """Async verify wall-clock budget in seconds (env-overridable, clamped to 10–600s)."""
    raw = str(os.environ.get(VERIFY_ASYNC_TIME_BUDGET_ENV) or "").strip()
    value = VERIFY_ASYNC_TIME_BUDGET_DEFAULT_SECONDS
    if raw:
        try:
            value = float(raw)
        except ValueError:
            value = VERIFY_ASYNC_TIME_BUDGET_DEFAULT_SECONDS
    return max(
        VERIFY_TIME_BUDGET_FLOOR_SECONDS,
        min(VERIFY_ASYNC_TIME_BUDGET_CEILING_SECONDS, value),
    )


class UiAutomationRuntime:
    """In-worker coordinator binding store, node-mode orchestration, AI prompts, and exporters."""

    def __init__(
        self,
        store: UiAutomationStore | None = None,
        *,
        page_prober: Callable[..., dict[str, Any]] | None = None,
        case_verifier: Callable[..., dict[str, Any]] | None = None,
        max_concurrent_runs: int | None = None,
        host_rpc: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self.store = store or UiAutomationStore()
        # 宿主反向 RPC（ctx.files，hello 广告 host.files 时由 main() 注入）：导出脚本读取
        # upload 步骤引用的基座文件字节；缺省 None = 旧宿主不支持，按文件不可用降级（显式告警）。
        self._host_rpc = host_rpc
        # ai/probe-page（t-1095）：探页引擎走可注入的引擎入口，单测用假探针。
        self._page_prober = page_prober or probe_page_playwright
        # ai/verify-cases：入库前真浏览器逐步实操验证入口，单测可注入假验证器。
        self._case_verifier = case_verifier or verify_cases_playwright
        # 节点编排状态（t-1014 切片B/E）：两种引擎的 runs/start 与 runs/start-goal 创建
        # queued 记录后的执行循环由宿主驱动；worker 内存态只持计划与游标，node-finalize
        # 收尾后即从注册表移除。基座不再本机执行用例（无本地执行线程）。
        self._node_runs: dict[str, _NodeRunState] = {}
        self._node_lock = threading.Lock()
        # WHTEST-2404 执行排队：同项目已有激活编排时，后续 runs/start* 的完整计划（含 goal
        # 明文等内存态）在这里按 FIFO 等待，槽位空闲时经 runs/queue-activate（触发钩子）或
        # runs/node-finalize 的链式交接搬入 _node_runs。排队项绝不落库（重启即随启动清扫
        # 按失败收尾），与激活态共用 _node_lock。
        self._pending_runs: dict[tuple[str, str], deque[_NodeRunState]] = {}
        # artifacts/import-chunk 分块组装缓冲（节点侧产物上传）：按 (tenant, project, runId, name)
        # 组装，任何异常即丢弃半截；缓冲数量与单笔总量均有上限。
        self._import_buffers: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        self._import_lock = threading.Lock()
        # 探页快照注册表（t-1094：元素库下线后探页不入库）：worker 进程内存态，见模块头
        # PROBE_SNAPSHOT_* 常量——容量封顶淘汰最旧、TTL 兜底过期、prepare-generate 取用即淘汰。
        self._probe_snapshots: dict[str, dict[str, Any]] = {}
        self._probe_lock = threading.Lock()
        # ai/verify-cases 异步任务注册表（J1dwnddM2WeBM4J5）：verifyJobId → {tenant, project,
        # status, verification|error, ...}。worker 进程内存态：容量封顶淘汰最旧、TTL 兜底过期，
        # 归属按租户 / 项目 fail-closed（跨项目与不存在同报 verify_job_not_found）。
        self._verify_jobs: dict[str, dict[str, Any]] = {}
        self._verify_jobs_lock = threading.Lock()
        limit = (
            max(1, min(MAX_CONCURRENT_BROWSER_SESSIONS_CAP, int(max_concurrent_runs)))
            if max_concurrent_runs is not None
            else _browser_slot_limit()
        )
        self._browser_slots = threading.BoundedSemaphore(limit)

    def set_host_rpc(
        self, host_rpc: Callable[[str, dict[str, Any]], dict[str, Any]] | None
    ) -> None:
        """绑定 / 解绑宿主反向 RPC（hello 广告 host.files 时由 main() 注入）。"""
        self._host_rpc = host_rpc

    def _acquire_browser_slot(self, *, timeout: float | None = None) -> bool:
        """Wait for a free browser slot (WHTEST-965), bounded for probes.

        用例执行已全部节点化（t-1014 切片E），浏览器槽位只剩真实页面探查（ai/probe-page）
        在用：调用方带有限 timeout，等不到就报 busy，绝不阻塞 RPC。
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            if self._browser_slots.acquire(timeout=_SLOT_POLL_SECONDS):
                return True
            if deadline is not None and time.monotonic() >= deadline:
                return False

    def _scope(self, payload: dict[str, Any], tenant_fallback: str) -> _Scope:
        host = payload.get("_host") if isinstance(payload.get("_host"), dict) else {}
        tenant = str(host.get("tenantId") or tenant_fallback or "t-1").strip() or "t-1"
        project = str(host.get("projectId") or "").strip()
        actor = str(host.get("userDisplayName") or host.get("userId") or "system").strip() or "system"
        # 出网白名单只认宿主注入的这份（客户端伪造的 _host 会被宿主整键剥掉）：
        # 形状不对就当空表 —— 空表在守卫里是全部拒绝。
        raw_targets = host.get("outboundTargets")
        targets: tuple[str, ...] = ()
        if isinstance(raw_targets, list):
            targets = tuple(
                dict.fromkeys(str(item).strip() for item in raw_targets if str(item).strip())
            )
        return _Scope(
            tenant=tenant,
            project=project,
            actor=actor,
            outbound_targets=targets,
            environment=narrow_environment(host.get("environment")),
            environment_summaries=tuple(narrow_environment_summaries(host.get("environmentSummaries"))),
            execution_node=narrow_node(host.get("executionNode")),
            execution_nodes=tuple(execution_nodes(host.get("executionNodes"))),
            node_exec=_narrow_node_exec(host.get("nodeExec")),
        )

    def handle_invoke(self, action: str, payload: dict[str, Any], *, tenant: str = "t-1") -> dict[str, Any]:
        key = str(action or "status").strip().strip("/").lower()
        handler = _HANDLERS.get(key)
        if handler is None:
            raise ValueError(f"Unsupported action: {action}")
        scope = self._scope(payload, tenant)
        if key not in ("setup", "engine/status") and not scope.project:
            return {"ok": False, "code": "project_required", "message": "缺少项目上下文。"}
        try:
            res = handler(self, scope, payload)
            return _fit_frame(res)
        except (StoreError, OutboundError, EngineError, AiOutputError) as exc:
            return {"ok": False, "code": exc.code, "message": exc.message}

    # ---------- host files (reverse RPC `host.files.*`) ----------

    def _host_file_call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        call = self._host_rpc
        if call is None:
            raise StoreError(
                "host_files_unavailable",
                "当前宿主不支持基座文件服务（host.files），无法读取上传步骤引用的文件。",
            )
        return call(method, params)

    def _host_file_meta(self, file_id: str) -> dict[str, Any] | None:
        try:
            res = self._host_file_call(
                "host.files.get", {"fileId": file_id, "includeContent": False}
            )
        except StoreError as exc:
            if exc.code in ("file_not_found", "host_files_unavailable"):
                return None
            raise
        item = res.get("item") if isinstance(res, dict) else None
        return dict(item) if isinstance(item, dict) else None

    def _host_file_bytes(self, file_id: str) -> bytes | None:
        try:
            res = self._host_file_call(
                "host.files.get", {"fileId": file_id, "includeContent": True}
            )
        except StoreError as exc:
            if exc.code in ("file_not_found", "host_files_unavailable"):
                return None
            raise
        raw_b64 = res.get("contentBase64") if isinstance(res, dict) else None
        if not isinstance(raw_b64, str) or not raw_b64.strip():
            return None
        try:
            return base64.b64decode("".join(raw_b64.split()), validate=True)
        except ValueError as exc:
            raise StoreError("file_content_invalid", "上传文件内容不是合法的 base64 编码。") from exc

    def _available_upload_ids(self, cases: list[dict[str, Any]]) -> set[str]:
        available: set[str] = set()
        for ref in collect_upload_files(cases):
            if self._host_file_meta(ref["fileId"]) is not None:
                available.add(ref["fileId"])
        return available

    def _load_upload_contents(self, cases: list[dict[str, Any]]) -> tuple[dict[str, bytes], set[str]]:
        contents: dict[str, bytes] = {}
        for ref in collect_upload_files(cases):
            raw = self._host_file_bytes(ref["fileId"])
            if raw is not None:
                contents[ref["fileId"]] = raw
        return contents, set(contents)

    @staticmethod
    def _resolve_env(scope: _Scope, payload: dict[str, Any]) -> dict[str, Any] | None:
        """The project environment selected for this call, as resolved and injected by the host."""
        return selected_environment(scope.environment, payload)

    @staticmethod
    def _resolve_node(scope: _Scope, payload: dict[str, Any]) -> dict[str, Any] | None:
        """The execution node selected for this run, as validated and injected by the host."""
        return execution_node(scope.execution_node, payload)

    # ---------- setup & status ----------

    @_action("setup")
    def _setup(self, _scope: _Scope, _payload: dict[str, Any]) -> dict[str, Any]:
        # Fast (< 1s) non-blocking environment probe for dep_provisioner's 15s setupAction hook.
        engine = probe_engine_status(self.store.data_dir)
        return {"engine": engine, "ready": engine["ready"]}

    @_action("engine/status")
    def _engine_status(self, _scope: _Scope, _payload: dict[str, Any]) -> dict[str, Any]:
        return {"engine": probe_engine_status(self.store.data_dir)}

    @_action("status")
    def _status(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        summary = self.store.status_summary(
            scope.tenant, scope.project, project_version_id=_read_version(payload)
        )
        summary["engine"] = probe_engine_status(self.store.data_dir)
        # 在线节点摘要（t-1014 切片B）：页面横幅按「用例执行跑在所选执行节点上」取准确口径，
        # 统计来源就是宿主按 node:read 注入的当前用户可见节点列表（含在线状态）。
        summary["onlineNodeCount"] = sum(
            1 for node in scope.execution_nodes if str(node.get("status") or "") == "online"
        )
        return summary

    @_action("overview/metric")
    def _overview_metric(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """项目概览的指标数据（docs/前端插件契约.md §9）：基座统一绘制概览图表卡，worker 按清单声明的指标供数。

        未声明的 id 一律 ``metric_not_found``——宿主按 404 呈现，不会把错误形状透传给图表卡。
        """
        metric = str(payload.get("metric") or "")
        builder = _OVERVIEW_METRICS.get(metric)
        if builder is None:
            return {"ok": False, "code": "metric_not_found", "message": f"Unknown overview metric: {metric}"}
        counts = self.store.quality_metrics(
            scope.tenant, scope.project, project_version_id=_read_version(payload)
        )
        return {"ok": True, **builder(counts)}

    # ---------- project environment & execution nodes (host-resolved) ----------

    @_action("migration/legacy-environments")
    def _legacy_environments(self, scope: _Scope, _payload: dict[str, Any]) -> dict[str, Any]:
        # Read-only: names and addresses of the environments this plugin owned before they moved
        # to the project environments. Only the migration notice and the same-name mapping read it.
        items = self.store.list_legacy_environments(scope.tenant, scope.project)
        return {"items": items, "total": len(items)}

    @_action("execution-nodes/list")
    def _execution_nodes_list(self, scope: _Scope, _payload: dict[str, Any]) -> dict[str, Any]:
        # The list is whatever the host injected for the current user (public ∪ own private, and
        # only for callers allowed to see nodes); the worker never looks nodes up by itself.
        items = list(scope.execution_nodes)
        return {"items": items, "total": len(items)}

    # ---------- UI test cases ----------

    @_action("cases/list")
    def _cases_list(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        page, size = _page(payload)
        version_id = _read_version(payload)
        result = self.store.list_cases(
            scope.tenant,
            scope.project,
            project_version_id=version_id,
            keyword=_optional(payload, "keyword"),
            module=_optional(payload, "module"),
            # 目录层级筛选（t-1242）：侧栏目录树点节点带 moduleId，store 展开为「节点 + 全部
            # 子孙」的目录 id 集合。页面左侧树只渲染 modules 元数据（目录实体），不再带需求树。
            module_id=_optional(payload, "moduleId"),
            priority=_text(payload.get("priority")).upper() or None,
            # 需求筛选：cases.list@1 开放接口 inputSchema 登记的入参，留给消费方（AI 工具 /
            # 其它插件）；页面自己不再按需求筛选用例。
            requirement_id=_text(payload.get("requirementId")),
            requirement_ids=_filter_requirement_ids(payload.get("requirementIds")),
            page=page,
            page_size=size,
            sort_by=_text(payload.get("sortBy")),
            sort_dir=_text(payload.get("sortDir")).lower(),
        )
        # 用例列表「执行结果」列：为当前页 items 附加最近一次执行结果（从未执行为 null）；
        # 评审流转已整体移除、用例只看执行结果——没有 status 投影也没有 status 筛选。
        latest = self.store.latest_exec_by_case(
            scope.tenant,
            scope.project,
            {str(i.get("id") or ""): str(i.get("versionId") or "") for i in result["items"]},
            project_version_id=version_id,
        )
        for item in result["items"]:
            item["latestExec"] = latest.get(str(item.get("id") or ""))
        # 模型并发（t-1316）：宿主注入的 _host.aiLimits.concurrency（随模型配置走，
        # 缺省 8、钳制 1-1024），作为页面分批转交的排队长度的提示值。
        try:
            ai_concurrency = max(1, min(1024, int((payload.get("_host") or {}).get("aiLimits", {}).get("concurrency", 8))))
        except (TypeError, ValueError):
            ai_concurrency = 8
        result["aiConcurrency"] = ai_concurrency
        return result

    @_action("cases/get")
    def _cases_get(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        return {"item": self.store.get_case(scope.tenant, scope.project, _require_id(payload, "id"))}

    @_action("cases/create")
    def _cases_create(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        vid = _require_version(payload)
        origin = _text(payload.get("origin")) or "manual"
        return {
            "item": self.store.create_case(
                scope.tenant,
                scope.project,
                vid,
                payload,
                actor=scope.actor,
                origin=origin,
                language=_language(payload),
            )
        }

    @_action("cases/update")
    def _cases_update(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "item": self.store.update_case(
                scope.tenant,
                scope.project,
                _require_id(payload, "id"),
                payload,
                actor=scope.actor,
                language=_language(payload),
            )
        }

    @_action("cases/duplicate")
    def _cases_duplicate(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "item": self.store.duplicate_case(
                scope.tenant,
                scope.project,
                _require_id(payload, "id"),
                actor=scope.actor,
                language=_language(payload),
            )
        }

    @_action("cases/delete")
    def _cases_delete(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        removed = self.store.delete_case(scope.tenant, scope.project, _require_id(payload, "id"))
        return {"removedFromSuites": removed}

    @_action("cases/apply-ai")
    def _cases_apply_ai(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        vid = _require_version(payload)
        raw_items = payload.get("items")
        if not isinstance(raw_items, list) or not raw_items:
            raise StoreError("invalid_input", "AI 未解析出可保存的用例。")
        origin = _text(payload.get("origin")) or "ai"
        lang = _language(payload)
        # 用例 ↔ 需求（参照 test-cases 的生成批次落库）：生成来源选了需求（或带需求关联
        # 的用例）时，页面把选中的需求快照随本动作传入，批次内每条落库用例都写同一份
        # requirement_ids；payload 不带字段就不写（与既有调用方完全兼容）。
        req_refs = (
            requirement_field_input(payload)
            if "requirements" in payload or "requirementIds" in payload
            else None
        )
        existing = self.store.existing_case_names(scope.tenant, scope.project, vid)
        created: list[dict[str, Any]] = []
        skipped: list[dict[str, str]] = []
        # 目录归属跟着条目走：按测试用例生成时条目带 modulePath（来源测试用例的目录链），store
        # 按链逐级复用 / 创建目录并归到末级；不带时沿用条目自带的 module 文本（自由描述目标的
        # 生成，按名自动注册顶级目录）。
        for entry in raw_items[:MAX_APPLY_CASES]:
            if not isinstance(entry, dict):
                continue
            name = _text(entry.get("name"))
            if not name:
                skipped.append({"name": "", "reason": "invalid"})
                continue
            if name.lower() in existing:
                skipped.append({"name": name, "reason": "duplicate"})
                continue
            item = self.store.create_case(
                scope.tenant,
                scope.project,
                vid,
                entry if req_refs is None else {**entry, "requirements": req_refs},
                actor=scope.actor,
                origin=origin,
                language=lang,
            )
            existing.add(name.lower())
            created.append(item)
        return {"created": created, "skipped": skipped}

    @_action("cases/apply-locator-fix")
    def _cases_apply_locator_fix(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        case_id = _require_id(payload, "caseId")
        step_id = _optional(payload, "stepId")
        step_no = _bounded_int(payload.get("stepNo"), 0, 1000)
        new_loc = normalize_locator(payload.get("locator"))
        new_timeout = _bounded_int(payload.get("timeoutMs"), 0, 120_000)
        case = self.store.get_case(scope.tenant, scope.project, case_id)
        steps = copy.deepcopy(case.get("steps") or [])
        matched = False
        for step in steps:
            if (step_id and step.get("id") == step_id) or (not step_id and step_no and step.get("no") == step_no):
                # Switch step to the repaired locator (clear stale element ref if it pointed to an outdated selector).
                step["pageId"] = ""
                step["elementId"] = ""
                step["locator"] = new_loc
                if new_timeout > 0:
                    step["timeoutMs"] = new_timeout
                matched = True
                break
        if not matched:
            raise StoreError("not_found", "未找到对应的用例步骤。")
        updated = self.store.update_case(
            scope.tenant,
            scope.project,
            case_id,
            {"steps": steps},
            actor=scope.actor,
            language=_language(payload),
        )
        return {"item": updated}

    # ---------- modules ----------

    @_action("modules/list")
    def _modules_list(self, scope: _Scope, _payload: dict[str, Any]) -> dict[str, Any]:
        items = self.store.list_modules(scope.tenant, scope.project)
        return {"items": items, "total": len(items)}

    @_action("modules/create")
    def _modules_create(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        return {"item": self.store.create_module(scope.tenant, scope.project, payload, actor=scope.actor)}

    @_action("modules/rename")
    def _modules_rename(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        item = self.store.rename_module(
            scope.tenant, scope.project, _require_id(payload, "id"), payload, actor=scope.actor
        )
        return {"item": item, "movedCases": int(item.get("movedCases", 0))}

    @_action("modules/delete")
    def _modules_delete(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        # 层级语义（t-1242）：movedCases = 挪回未分组的用例数，movedSubmodules = 上移一级的子模块数。
        result = self.store.delete_module(scope.tenant, scope.project, _require_id(payload, "id"))
        return {"movedCases": int(result["movedCases"]), "movedSubmodules": int(result["movedSubmodules"])}

    # ---------- suites ----------

    @_action("suites/list")
    def _suites_list(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        page, size = _page(payload)
        return self.store.list_suites(
            scope.tenant,
            scope.project,
            project_version_id=_read_version(payload),
            keyword=_optional(payload, "keyword"),
            page=page,
            page_size=size,
            sort_by=_text(payload.get("sortBy")),
            sort_dir=_text(payload.get("sortDir")).lower(),
        )

    @_action("suites/get")
    def _suites_get(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        return {"item": self.store.get_suite(scope.tenant, scope.project, _require_id(payload, "id"))}

    @_action("suites/create")
    def _suites_create(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        vid = _require_version(payload)
        return {"item": self.store.create_suite(scope.tenant, scope.project, vid, payload, actor=scope.actor)}

    @_action("suites/update")
    def _suites_update(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        return {"item": self.store.update_suite(scope.tenant, scope.project, _require_id(payload, "id"), payload)}

    @_action("suites/delete")
    def _suites_delete(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        self.store.delete_suite(scope.tenant, scope.project, _require_id(payload, "id"))
        return {}

    # ---------- runs & artifacts ----------

    def _sweep_stale_node_runs(
        self,
        *,
        now: float | None = None,
        timeout_seconds: float | None = None,
    ) -> int:
        """Finalize queued node-run states that never started within the start window."""
        current = time.monotonic() if now is None else now
        limit = NODE_RUN_START_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
        expired: list[_NodeRunState] = []
        with self._node_lock:
            for run_id, state in list(self._node_runs.items()):
                if not state.started and (current - state.created_at_mono) >= limit:
                    expired.append(self._node_runs.pop(run_id))
        swept = 0
        for state in expired:
            try:
                run = self.store.get_run(state.tenant, state.project, state.run_id)
                if run["status"] == "queued":
                    self.store.finish_run(
                        state.tenant,
                        state.project,
                        state.run_id,
                        status="failed",
                        error_message="等待执行节点启动超时，已自动按失败收尾。",
                    )
                    swept += 1
            except Exception as exc:  # noqa: BLE001 - 兜底清扫失败不应阻塞正常请求
                print(
                    f"[ui-automation] stale node-run sweep failed (run={state.run_id}): {exc}",
                    file=sys.stderr,
                    flush=True,
                )
        # WHTEST-2404 孤儿收尾：内存里既无激活态也无排队项的在途记录（宿主编排收尾调用
        # 失败等留下的幽灵）永远不会被任何循环接管，会永久占住项目排队名额——按失败收尾。
        # 最小时龄覆盖「落库与内存注册之间」的正常窗口；宿主循环在途时激活态一定存在。
        # 全库扫描与启动清扫（store 初始化把遗留 active 一律置败）同口径：内部卫生清理，
        # 不经任何用户读路径。
        try:
            active_ids = set(self._node_runs.keys()) | self._pending_run_ids()
            swept += self.store.fail_orphan_active_runs(
                "",
                "",
                exclude_ids=active_ids,
                min_age_seconds=ORPHAN_RUN_SWEEP_MIN_AGE_SECONDS,
            )
        except Exception as exc:  # noqa: BLE001 - 兜底清扫失败不应阻塞正常请求
            print(
                f"[ui-automation] orphan run sweep failed: {exc}",
                file=sys.stderr,
                flush=True,
            )
        return swept

    def _pending_run_ids(self) -> set[str]:
        with self._node_lock:
            return {state.run_id for queue in self._pending_runs.values() for state in queue}

    def _register_node_plan(self, state: _NodeRunState) -> bool:
        """注册 runs/start* 刚创建的执行：项目槽位空闲即激活，否则按 FIFO 入队等待。

        返回 True = 已进入排队（响应带 queued=true，前端提示排队后照常触发编排——触发
        钩子经 runs/queue-activate 询问激活时机）；False = 已直接激活为编排态，走既有
        触发链路。「空闲」判定与入队在 _node_lock 下原子完成，与链式交接、取消、清扫互斥。
        """
        key = (state.tenant, state.project)
        with self._node_lock:
            active = any(
                s.tenant == state.tenant and s.project == state.project
                for s in self._node_runs.values()
            )
            queue = self._pending_runs.get(key)
            if not active and not queue:
                self._node_runs[state.run_id] = state
                return False
            if queue is None:
                queue = deque()
                self._pending_runs[key] = queue
            queue.append(state)
            return True

    def _pop_next_pending_locked(self, tenant: str, project: str) -> _NodeRunState | None:
        """在已持有 _node_lock 的前提下弹出队首排队项并激活为编排态；无排队项返回 None。

        只在「本项目已无激活编排」时才弹出（链式交接由 finalize 收尾后调用，天然空闲；
        queue-activate 侧则必须先自查）。激活即重置启动超时基准——120 秒兜底窗口从
        「获得编排资格」起算，而不是从排队的那一刻。
        """
        queue = self._pending_runs.get((tenant, project))
        if not queue:
            self._pending_runs.pop((tenant, project), None)
            return None
        state = queue.popleft()
        if not queue:
            self._pending_runs.pop((tenant, project), None)
        state.created_at_mono = time.monotonic()
        self._node_runs[state.run_id] = state
        return state

    def _project_has_active_locked(self, tenant: str, project: str) -> bool:
        return any(
            s.tenant == tenant and s.project == project for s in self._node_runs.values()
        )

    @_action("runs/list")
    def _runs_list(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        self._sweep_stale_node_runs()
        page, size = _page(payload)
        return self.store.list_runs(
            scope.tenant,
            scope.project,
            project_version_id=_read_version(payload),
            page=page,
            page_size=size,
            sort_by=_text(payload.get("sortBy")),
            sort_dir=_text(payload.get("sortDir")).lower(),
        )

    @_action("runs/get")
    def _runs_get(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        self._sweep_stale_node_runs()
        run = self.store.get_run(scope.tenant, scope.project, _require_id(payload, "runId"))
        return _run_page(run, payload)

    @_action("runs/start")
    def _runs_start(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        self._sweep_stale_node_runs()
        vid = _require_version(payload)
        engine = _engine_option(payload)
        case_ids = _id_list(payload.get("caseIds"), "caseIds")
        suite_ids = _id_list(payload.get("suiteIds"), "suiteIds")
        if not case_ids and not suite_ids:
            raise StoreError("invalid_input", "请至少选择一条 UI 用例或测试套件。")
        # 在哪里跑（执行节点）：两种引擎一律节点执行（t-1014 切片E 用户裁决——UI 自动化整体
        # 下发执行节点，基座不执行、也没有对应环境），必须由用户显式选择且在线；宿主已按
        # 当前用户校验可见性——先于读库校验（与既有提交侧顺序一致，失败不读库）。
        node = require_online_node(self._resolve_node(scope, payload), payload)

        resolved_cases: list[dict[str, Any]] = []
        seen_case_ids: set[str] = set()
        stop_on_fail = _to_bool(payload.get("stopOnFail"), default=False)
        suite_names: list[str] = []
        for sid in suite_ids:
            suite = self.store.get_suite(scope.tenant, scope.project, sid)
            suite_names.append(suite["name"])
            if suite.get("stopOnFail"):
                stop_on_fail = True
            for cid in suite.get("caseIds") or []:
                if cid in seen_case_ids:
                    continue
                seen_case_ids.add(cid)
                resolved_cases.append(self.store.get_case(scope.tenant, scope.project, cid))
        for cid in case_ids:
            if cid in seen_case_ids:
                continue
            seen_case_ids.add(cid)
            resolved_cases.append(self.store.get_case(scope.tenant, scope.project, cid))

        if not resolved_cases:
            raise StoreError("invalid_input", "所选套件中没有可执行的用例。")
        if len(resolved_cases) > MAX_RUN_CASES:
            raise StoreError("too_many_items", f"单次最多执行 {MAX_RUN_CASES} 条 UI 用例，请分批执行。")

        # 被测系统在哪（项目环境）由宿主按所选 id 解析后注入；旧环境 id 或已删除的环境一律报
        # 「环境缺失」，相对路径没有基础地址时也不启动浏览器——不回落、不乱跑。
        env = self._resolve_env(scope, payload)
        require_environment_for(env, resolved_cases, _language(payload))
        runtime_env = runtime_environment(env, payload)
        headless_override = (
            runtime_env["headless"] if runtime_env is not None else headless_option(payload)
        )
        default_name = (
            suite_names[0]
            if len(suite_names) == 1 and not case_ids
            else (resolved_cases[0]["name"] if len(resolved_cases) == 1 else f"批量执行 ({len(resolved_cases)} 条用例)")
        )
        run_name = _text(payload.get("name")) or default_name

        # 两种引擎都走节点编排（t-1014 切片E）：whart-ui=goal 计划、playwright=steps 计划；
        # 校验通过后创建 queued 记录并返回编排计划，由宿主经 runs/node-run 触发编排循环。
        return self._runs_start_node(
            scope,
            payload,
            vid=vid,
            engine=engine,
            env=env,
            runtime_env=runtime_env,
            resolved_cases=resolved_cases,
            suite_ids=suite_ids,
            stop_on_fail=stop_on_fail,
            headless_override=headless_override,
            run_name=run_name,
            node=node,
        )

    @_action("runs/start-goal")
    def _runs_start_goal(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """Start one free-form natural language goal on the whart-ui engine (t-968, 免用例).

        t-1014 切片E 节点化：与 runs/start 同一编排通道——执行节点必须显式选择且在线（宿主
        已按当前用户校验可见性）、项目环境地址必须存在（whart-ui 的唯一执行起点）。基座侧的
        有头显示预检不再适用（浏览器开在节点机器上，节点缺显示由节点侧 CLI 报可读错误）。
        通过后创建一条 engine=whart-ui、case_ids=[] 的执行记录，并把目标构造成单条合成用例
        的 goal 计划项（caseId=goal-<runId>，goal 字段即目标文本）走同一编排循环；结果回传
        按 goal 轮次口径落库（单条任务级行）。
        """
        self._sweep_stale_node_runs()
        vid = _require_version(payload)
        goal = _text(payload.get("goal"))
        if not goal:
            raise StoreError("invalid_input", "请填写自然语言测试目标。")
        if len(goal) > MAX_GOAL_CHARS:
            raise StoreError("invalid_input", f"测试目标过长（最多 {MAX_GOAL_CHARS} 字），请精简后重试。")
        # 在哪里跑（执行节点）：与 runs/start 同口径——必须由用户显式选择且在线，先于读库校验。
        node = require_online_node(self._resolve_node(scope, payload), payload)
        # 被测系统在哪（项目环境）：目标执行锁定环境地址，缺失不创建执行记录——不回落、不乱跑。
        env = self._resolve_env(scope, payload)
        if env is None or not str(env.get("baseUrl") or "").strip():
            raise StoreError(
                "environment_required",
                "whart-ui 模型驱动引擎需要项目环境的基础地址：请先选择环境，或到「项目配置 › 环境」里配置。",
            )
        runtime_env = runtime_environment(env, payload)
        headless = bool(runtime_env["headless"])
        raw_steps = payload.get("maxSteps")
        max_steps = None if raw_steps in (None, "") else _bounded_int(raw_steps, 1, MAX_GOAL_STEPS)
        # 出站白名单预检与 runs/start 节点分支同口径：环境地址先过 validate_url（解析 DNS、
        # 逐地址比对白名单），不合法 / 不在白名单提交即拒——不创建执行记录。
        base_url = str(runtime_env.get("baseUrl") or "").strip()
        checked = validate_url(base_url, resolve_dns=True, allowed=scope.outbound_targets)
        _variables, env_secrets = env_variables_and_secrets(runtime_env)
        timeout_ms = int(case_timeout_seconds() * 1000)
        headed = headless is False
        landing_url = redact_url(checked.url, set())
        run = self.store.create_run(
            scope.tenant,
            scope.project,
            vid,
            name=goal[:160],
            environment=env,
            node=node,
            case_ids=[],
            suite_ids=[],
            total=1,
            headless=headless,
            actor=scope.actor,
            engine=ENGINE_WHART_UI,
        )
        # 合成用例的 goal 计划项：caseId 用合成值（goal-<runId>），goal 字段即目标文本，
        # maxSteps 原样随计划下发（桥按既有 --max-steps 通道传递）。
        plan = [
            {
                "caseId": f"goal-{run['id']}",
                "code": "",
                "name": GOAL_RUN_TASK_NAME,
                "kind": "goal",
                "goal": goal,
                "maxSteps": max_steps,
                "headed": headed,
                "timeoutMs": timeout_ms,
                "url": checked.url,
                "_secrets": set(env_secrets),
                "_landingUrl": landing_url,
            }
        ]
        if _frame_size({"ok": True, "mode": "node", "plan": self._node_case_public(plan[0])}) > MAX_FRAME_BYTES:
            raise StoreError("result_too_large", "测试目标过长，超出单帧上限，请精简后重试。")
        queued = self._register_node_plan(
            _NodeRunState(
                tenant=scope.tenant,
                project=scope.project,
                run_id=run["id"],
                node_id=str(node.get("nodeId") or ""),
                node_name=str(node.get("name") or ""),
                base_url=checked.url,
                landing_url=landing_url,
                headed=headed,
                timeout_ms=timeout_ms,
                stop_on_fail=False,
                plan=plan,
            )
        )
        return {
            "item": {key: run[key] for key in _RUN_SUMMARY_KEYS},
            "mode": "node",
            "runId": run["id"],
            # WHTEST-2404：true = 项目槽位被占、已按 FIFO 排队（触发钩子照常询问激活时机）。
            "queued": queued,
            "plan": [self._node_case_public(plan[0])],
        }

    @_action("runs/cancel")
    def _runs_cancel(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        self._sweep_stale_node_runs()
        run_id = _require_id(payload, "runId")
        run = self.store.get_run(scope.tenant, scope.project, run_id)
        if run["status"] == "cancelled":
            # 重复 / 并发取消幂等（WHEST-2136）：已取消直接回执，不再按「已结束」拒绝。
            return _run_page(run, payload)
        if run["status"] not in ("queued", "running"):
            raise StoreError("invalid_state", "该执行已结束，不能取消。")
        with self._node_lock:
            node_state = self._node_runs.get(run_id)
            node_owned = (
                node_state is not None
                and node_state.tenant == scope.tenant
                and node_state.project == scope.project
            )
            node_started = bool(node_state.started) if (node_owned and node_state is not None) else False
            if node_owned and node_state is not None:
                # 节点编排（t-1014 切片B/E）：置位取消标记并**立即落库终态**（WHEST-2136）。
                # 旧行为只置位、等宿主编排循环在下一条 node-next 才落库——已启动的执行在
                # 在途用例跑完前（单用例上限默认 10 分钟）一直停在 running：页面看不到任何
                # 变化，还占住项目「单活动执行」名额。现在页面轮询当即看到「已取消」、名额
                # 立即释放；宿主循环在下一条 runs/node-next 收到 done:cancelled 收尾，未
                # 接单用例由 runs/node-finalize 补 skipped「执行已取消」行（口径与本地引擎
                # 一致），在途用例的迟到结果由 runs/node-result 忽略，绝不把已取消的执行
                # 改回运行中。
                node_state.cancelled = True
                if not node_started:
                    # 尚未进入 runs/node-next（如 runs/node-run 漏调或触发失败）：没有在途
                    # 编排可以等，移除内存态——迟到的 node-next / node-run 按 not_found
                    # 拒绝，绝不把已取消记录重新拉起。
                    del self._node_runs[run_id]
            # WHTEST-2404：排队等待槽位的记录同样直接落终态并移出排队——排队只是等待
            # 编排资格，取消语义与激活态一致，迟到的链式交接 / queue-activate 不再拉起它。
            queue = self._pending_runs.get((scope.tenant, scope.project))
            if queue is not None:
                for pending_state in list(queue):
                    if pending_state.run_id == run_id:
                        queue.remove(pending_state)
                if not queue:
                    self._pending_runs.pop((scope.tenant, scope.project), None)
        # 已启动 / 未启动 / 编排状态丢失（worker 重启等）一律立即按取消落库并释放名额。
        self.store.finish_run(scope.tenant, scope.project, run_id, status="cancelled", error_message="执行已取消")
        run = self.store.get_run(scope.tenant, scope.project, run_id)
        return _run_page(run, payload)

    @_action("runs/delete")
    def _runs_delete(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        self.store.delete_run(scope.tenant, scope.project, _require_id(payload, "runId"))
        return {}

    # ---------- node-mode orchestration (t-1014 切片B/E)：宿主编排的两种引擎节点执行 ----------

    @staticmethod
    def _node_case_public(item: dict[str, Any]) -> dict[str, Any]:
        """单条计划项公共字段投影（内部 _secrets/_storedGoal/_landingUrl 绝不进响应）。

        kind 必带；goal 项另带 goal（maxSteps 仅 runs/start-goal 的合成用例有）；steps 项
        另带 stepsSpec（原始步骤 + variables/secrets 透传，节点 CLI 渲染）。
        """
        keys = ("caseId", "code", "name", "kind", "headed", "timeoutMs", "url")
        out = {key: item[key] for key in keys}
        if "goal" in item:
            out["goal"] = item["goal"]
        if item.get("maxSteps") is not None:
            out["maxSteps"] = item["maxSteps"]
        if "stepsSpec" in item:
            out["stepsSpec"] = item["stepsSpec"]
        return out

    @staticmethod
    def _node_plan_public(plan: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """计划公共字段投影（内部 _secrets/_storedGoal/_landingUrl 绝不进响应）。"""
        return [UiAutomationRuntime._node_case_public(item) for item in plan]

    def _runs_start_node(
        self,
        scope: _Scope,
        payload: dict[str, Any],
        *,
        vid: str,
        engine: str,
        env: dict[str, Any] | None,
        runtime_env: dict[str, Any] | None,
        resolved_cases: list[dict[str, Any]],
        suite_ids: list[str],
        stop_on_fail: bool,
        headless_override: bool,
        run_name: str,
        node: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """两种引擎的节点执行提交（t-1014 切片B/E）：不本机起线程，改为下发编排计划。

        在线节点已在调用方先于读库校验；这里继续项目环境地址与出站白名单预检（fail-closed）：
        环境地址先过 validate_url（解析 DNS、逐地址比对白名单），不合法 / 不在白名单提交即拒
        ——不创建执行记录。通过后创建 queued 记录并返回 mode=node + runId + plan；计划按引擎
        分派 kind：goal=whart-ui（goal 用 case_goal 渲染变量，含明文凭据，仅经宿主↔worker 的
        T1 通道传输）｜steps=playwright（stepsSpec 携带 ui_cases 存储的原始步骤对象，
        variables/secrets 与 goal 口径同源、渲染前透传给节点 CLI）。secrets 统一用 case_secrets
        同口径预计算供结果回传脱敏。有头模式的显示环境在节点机器上，基座无图形显示不再拦截
        （headed 原样随计划下发）。触发编排是独立的第二步（runs/node-run），本动作只创建与
        返回，绝不在这里启动执行。
        """
        base_url = str((runtime_env or {}).get("baseUrl") or "").strip()
        if not base_url:
            # 两种引擎都锁定项目环境地址执行（不用 -s 站点别名）：没有基础地址就没有可跑的起点。
            engine_label = "whart-ui 模型驱动引擎" if engine == ENGINE_WHART_UI else "Playwright 步骤引擎"
            raise StoreError(
                "environment_required",
                f"{engine_label}需要项目环境的基础地址：请先选择环境，或到「项目配置 › 环境」里配置。",
            )
        checked = validate_url(base_url, resolve_dns=True, allowed=scope.outbound_targets)
        variables, env_secrets = env_variables_and_secrets(runtime_env)
        timeout_ms = int(case_timeout_seconds() * 1000)
        headed = headless_override is False
        landing_url = redact_url(checked.url, set())
        goal_mode = engine == ENGINE_WHART_UI
        plan: list[dict[str, Any]] = []
        for case in resolved_cases:
            secrets = case_secrets(case, variables, env_secrets)
            item: dict[str, Any] = {
                "caseId": str(case["id"]),
                "code": str(case.get("code") or ""),
                "name": str(case.get("name") or ""),
                "kind": "goal" if goal_mode else "steps",
                "headed": headed,
                "timeoutMs": timeout_ms,
                "url": checked.url,
                "_secrets": secrets,
                "_landingUrl": landing_url,
            }
            if goal_mode:
                item["goal"] = case_goal(case, variables)
                stored_goal = str(case.get("whartUiGoal") or "").strip()
                item["_storedGoal"] = bool(stored_goal)
                # t-1062 回填资格：目标文本为空或已过期 = 本轮没有可直接复用的已存目标，
                # 执行用拍平渲染文本，结束后回填；未过期已存目标绝不回填覆盖。
                item["_goalBackfill"] = not stored_goal or bool(case.get("whartUiGoalStale"))
            else:
                # steps 契约（与切片D钉死）：ui_cases 存储的原始步骤对象原样进 stepsSpec，
                # variables/secrets 与 goal 口径同源、渲染前透传（渲染由节点 CLI 完成）。
                item["stepsSpec"] = {
                    "caseId": str(case["id"]),
                    "code": str(case.get("code") or ""),
                    "name": str(case.get("name") or ""),
                    "baseUrl": checked.url,
                    "variables": dict(variables),
                    "secrets": sorted(secrets),
                    "steps": list(case.get("steps") or []),
                }
            plan.append(item)
        # 计划帧预算：goal 明文随计划整帧下发，超预算提交即拒——绝不留下一个宿主拿不到计划、
        # 又占着「执行中」名额的悬空 queued 记录。
        if _frame_size({"ok": True, "mode": "node", "plan": self._node_plan_public(plan)}) > MAX_FRAME_BYTES:
            raise StoreError(
                "result_too_large",
                "执行计划超出单帧上限（用例数 × 目标长度），请减少单次执行的用例数后重试。",
            )
        run = self.store.create_run(
            scope.tenant,
            scope.project,
            vid,
            name=run_name[:160],
            environment=env,
            node=node,
            case_ids=[c["id"] for c in resolved_cases],
            suite_ids=suite_ids,
            total=len(resolved_cases),
            headless=headless_override,
            actor=scope.actor,
            engine=engine,
        )
        queued = self._register_node_plan(
            _NodeRunState(
                tenant=scope.tenant,
                project=scope.project,
                run_id=run["id"],
                node_id=str(node.get("nodeId") or ""),
                node_name=str(node.get("name") or ""),
                base_url=checked.url,
                landing_url=landing_url,
                headed=headed,
                timeout_ms=timeout_ms,
                stop_on_fail=stop_on_fail,
                plan=plan,
            )
        )
        return {
            "item": {key: run[key] for key in _RUN_SUMMARY_KEYS},
            "mode": "node",
            "runId": run["id"],
            # WHTEST-2404：true = 项目槽位被占、已按 FIFO 排队（触发钩子照常询问激活时机）。
            "queued": queued,
            "plan": self._node_plan_public(plan),
        }

    def _find_node_run(self, scope: _Scope, run_id: str) -> _NodeRunState:
        """The node-run state owned by the calling project (fail-closed, 404 style)."""
        state = self._node_runs.get(run_id)
        if state is None or state.tenant != scope.tenant or state.project != scope.project:
            raise StoreError(
                "not_found",
                "节点执行会话不存在：runId 需来自本次 runs/start / runs/start-goal 的返回。",
            )
        return state

    @_action("runs/node-next")
    def _runs_node_next(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """宿主逐条接单：首次调用把 run 置 running，随后按计划顺序发下一条或返回终态。

        取消（既有 runs/cancel 置位）→ done:cancelled；前置失败且 stop_on_fail → done:halted；
        计划全部发完 → done:finished。终态返回后宿主应调 runs/node-finalize 收尾落库。
        """
        state = self._find_node_run(scope, _require_id(payload, "runId"))
        with self._node_lock:
            if not state.started:
                state.started = True
                self.store.mark_run_running(state.tenant, state.project, state.run_id)
            if state.cancelled:
                return {"done": True, "status": "cancelled"}
            if state.halted:
                return {"done": True, "status": "halted"}
            if state.cursor >= len(state.plan):
                return {"done": True, "status": "finished"}
            item = state.plan[state.cursor]
            state.cursor += 1
            state.inflight = str(item["caseId"])
            return {"done": False, "case": self._node_case_public(item)}

    def _node_out_record(self, raw: Any) -> tuple[dict[str, Any] | None, str]:
        """Best-effort parse of the node-reported --out payload (same degrade口径 as the engine).

        节点宿主可传整份 results 包装（--out 文件原文）、已解析的单条任务记录或原文 JSON 字符串；
        任何缺失 / 损坏都退化为一行告警——成败判定只看退出码，绝不依赖此记录。
        """
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return None, "--out 结果未随结果回传（节点未写入），跳过步骤轨迹。"
        payload: Any = raw
        if isinstance(raw, str):
            try:
                payload = json.loads(raw)
            except ValueError as exc:
                return None, f"--out 结果解析失败，已忽略（{type(exc).__name__}）。"
        if isinstance(payload, dict):
            results = payload.get("results")
            if isinstance(results, list):
                if results and isinstance(results[0], dict):
                    return results[0], ""
                return None, "--out results 为空或结构不符，已忽略。"
            return payload, ""
        return None, "--out 结果结构不符，已忽略。"

    def _node_skip_row(self, item: dict[str, Any], state: _NodeRunState, reason: str) -> dict[str, Any]:
        """收尾补齐的 skipped 行（形状与本地引擎的取消 / 失败即停补行一致）。"""
        case = {"id": str(item["caseId"]), "code": str(item.get("code") or ""), "name": str(item.get("name") or "")}
        return task_row(case, "skipped", 0, reason, state.landing_url)

    @_action("runs/node-result")
    def _runs_node_result(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """宿主回传单条结果：按计划项 kind 适配为本地引擎同口径的结果行并更新进度。

        成败以桥回传的 caseStatus（passed/failed；steps 用例遇旧 CLI 为 error）为准，缺省回退
        exitCode / timedOut；任务日志段落顺序与本地引擎一致（命令 → 结论 → 范围提示 → --out
        可观测段 → 目标 → 输出），URL 保持 redact_url、输出与步骤 message 过 sweep_secrets，
        goal 全文按用户裁决（2026-12-13）明文展示。结果必须按 runs/node-next 的接单顺序逐条
        回传（fail-closed：错序 / 未接单先回传一律拒绝）。
        """
        state = self._find_node_run(scope, _require_id(payload, "runId"))
        case_id = _require_id(payload, "caseId")
        with self._node_lock:
            if state.cancelled:
                # 取消后的迟到结果一律忽略（WHEST-2136，口径与本地引擎一致）：该用例由
                # runs/node-finalize 补 skipped「执行已取消」行——不改正文统计、不清
                # inflight（收尾靠它对账补行），更不得触碰已落库的 cancelled 终态。
                return {"accepted": False, "ignored": True}
            if not state.inflight:
                raise StoreError("invalid_input", "当前没有待回传结果的用例：请先调 runs/node-next 接单。")
            if case_id != state.inflight:
                raise StoreError(
                    "invalid_input",
                    "结果与当前接单用例不一致：请按 runs/node-next 的接单顺序逐条回传。",
                )
            item = next((p for p in state.plan if str(p["caseId"]) == case_id), None)
            if item is None:  # inflight 恒来自 plan；防御式兜底，不靠它做安全边界。
                raise StoreError("not_found", "接单用例不在执行计划中。")
            raw_exit = payload.get("exitCode")
            if isinstance(raw_exit, bool) or not isinstance(raw_exit, (int, float)):
                exit_code: int | None = None
            else:
                exit_code = int(raw_exit)
            timed_out = _to_bool(payload.get("timedOut"))
            exit_ok = not timed_out and exit_code == 0
            # caseStatus 是桥侧的 case 级判定：passed/failed；steps 旧 CLI 降级为 error（整条
            # 落 error 可读文案，同轮其余用例继续）。缺省（旧宿主）回退退出码口径。
            reported = str(payload.get("caseStatus") or "").strip().lower()
            if reported in ("passed", "failed", "error"):
                status = reported
            else:
                status = "passed" if exit_ok else "failed"
            duration_ms = _bounded_int(payload.get("durationMs"), 0, 10**9)
            record, record_warning = self._node_out_record(payload.get("outRecord"))
            shot_refs: list[dict[str, str]] = []
            shot_raw = payload.get("screenshots")
            if isinstance(shot_raw, list):
                shot_refs = [
                    {
                        "artifactId": str(ref.get("artifactId") or ""),
                        "name": str(ref.get("name") or ""),
                        "srcName": str(ref.get("srcName") or ""),
                    }
                    for ref in shot_raw
                    if isinstance(ref, dict) and str(ref.get("artifactId") or "").strip()
                ]
            shot_raw_ids = payload.get("screenshotArtifactIds")
            shot_ids = (
                [str(x).strip() for x in shot_raw_ids if str(x).strip()]
                if isinstance(shot_raw_ids, list)
                else [ref["artifactId"] for ref in shot_refs]
            )
            row: dict[str, Any]
            if str(item.get("kind") or "goal") == "steps":
                # steps 契约（t-1014 切片E）：CLI --out 的 steps[] 逐条映射为平台步骤结果
                # （status/message/usedLocator/locatorHealed/screenshotId/durationMs），secrets
                # 走既有 sweep/redact 口径，截图凭 srcName 基名映射回 import-chunk 回流的 id。
                row = build_node_steps_row(
                    {"id": case_id, "code": str(item.get("code") or ""), "name": str(item.get("name") or "")},
                    status=status,
                    duration_ms=duration_ms,
                    checked_url=state.base_url,
                    headed=bool(item["headed"]),
                    node_name=state.node_name,
                    exit_code=exit_code if reported != "error" else None,
                    timed_out=timed_out,
                    node_output=_text(payload.get("message")),
                    record=record,
                    record_warning=record_warning,
                    secrets=item["_secrets"],
                    landing_url=str(item["_landingUrl"]),
                    screenshot_refs=shot_refs,
                    timeout_seconds=state.timeout_ms / 1000,
                )
            else:
                row = build_node_task_row(
                    {"id": case_id, "code": str(item.get("code") or ""), "name": str(item.get("name") or "")},
                    status=status,
                    duration_ms=duration_ms,
                    checked_url=state.base_url,
                    headed=bool(item["headed"]),
                    node_name=state.node_name,
                    exit_code=exit_code,
                    timed_out=timed_out,
                    goal=str(item["goal"]),
                    node_output=_text(payload.get("message")),
                    record=record,
                    record_warning=record_warning,
                    secrets=item["_secrets"],
                    landing_url=str(item["_landingUrl"]),
                    screenshot_ids=shot_ids,
                    timeout_seconds=state.timeout_ms / 1000,
                )
            # 终止语义与本地引擎一致：passed 计通过；failed / error 计各自失败桶，且都触发
            # 失败即停；skipped 只由收尾补行产生。
            if status == "passed":
                state.passed += 1
            elif status == "error":
                state.error += 1
                if state.stop_on_fail:
                    state.halted = True
            else:
                state.failed += 1
                if str(item.get("kind") or "goal") == "goal" and item.get("_storedGoal"):
                    # t-970 同口径：结果行带 goalStale 标记，收尾时把目标置过期（文本保留供参考）。
                    row["goalStale"] = True
                    state.stale_case_ids.append(case_id)
                if state.stop_on_fail:
                    state.halted = True
            # t-1062 执行回填：本轮没有可直接复用的已存目标时（无目标任何结果皆回填；目标
            # 已过期仅通过时回填——失败不改写用户存的文本、走既有 goalStale 口径），把实际
            # 发送的目标文本记入回填集，finalize 收尾统一落库。skipped 行不经 node-result，
            # 天然不回填；回填集按 caseId 去重（幂等：同一用例并发只回填一次）。
            if (
                item.get("_goalBackfill")
                and (not item.get("_storedGoal") or status == "passed")
                and str(item.get("goal") or "").strip()
            ):
                row["goalBackfilled"] = True
                state.backfill_goals[case_id] = str(item["goal"])
            state.results.append(row)
            state.inflight = ""
            self.store.update_run_progress(
                state.tenant,
                state.project,
                state.run_id,
                results=state.results,
                passed=state.passed,
                failed=state.failed,
                error=state.error,
                skipped=state.skipped,
            )
        return {"accepted": True}

    @_action("runs/node-run")
    def _runs_node_run(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """触发编排的立即确认动作（t-1018 收尾衔接）：不在 worker 侧启动任何执行。

        宿主 dispatch 钩子已先行 fail-closed 门禁（node:exec 能力位 / node.exec 权限 / 节点
        可见性 / runId 形状与一致性 / T1 通道存在），并经 runs/queue-activate 询问过激活
        时机（回执经 _host.nodeExec 注入：started=true 已启动编排 / queued=true 项目槽位
        被占仍在排队）。本动作确认「run 存在、节点引擎、尚未收尾」后立即回执；真正的编排
        循环由宿主钩子在后台启动（回执 started / alreadyRunning，重复触发由宿主单例注册表
        幂等），worker 侧确认可重入。T1 通道缺失时宿主直接 503 node_run_gateway_missing，
        不会到达这里。
        """
        run_id = _require_id(payload, "runId")
        run = self.store.get_run(scope.tenant, scope.project, run_id)
        if run["status"] not in ("queued", "running"):
            raise StoreError("invalid_state", "该执行已结束，不能重复触发。")
        if run["engine"] not in (ENGINE_PLAYWRIGHT, ENGINE_WHART_UI):
            raise StoreError("invalid_state", "该执行不是节点引擎执行，无需触发编排。")
        hook_exec = scope.node_exec if isinstance(scope.node_exec, dict) else {}
        hook_target = str(hook_exec.get("runId") or "")
        # WHTEST-2404：钩子回执 queued（槽位被占）或激活目标是队首别的 run（本次触发的
        # run 按 FIFO 仍在排队）都属正常排队，不是触发失败——不要求激活态存在。
        queued = bool(hook_exec.get("queued")) or (bool(hook_target) and hook_target != run_id)
        if not queued:
            # 钩子已确认本 run 的编排启动（或幂等在途）：激活态必须真实存在，缺失按 404
            # 拒绝（编排状态丢失属异常路径，不静默放行）。
            self._find_node_run(scope, run_id)
        return {
            "ok": True,
            # true = 项目槽位被占仍在排队，前端提示排队（不是失败、不补偿取消）。
            "queued": queued,
            "nodeRun": scope.node_exec,
        }

    @_action("runs/queue-activate")
    def _runs_queue_activate(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """宿主触发钩子询问：runId 现在能不能起编排（WHTEST-2404 排队）。

        - runId 已是激活态（重复触发 / 链式交接已激活）→ {"activated": true, "alreadyActive": true}；
        - 项目槽位空闲 → 激活队首（可能是 runId 自己，也可能是排得更早的执行）并回执
          {"activated": true, "activatedRunId": …, "identity": 队首携带的触发者身份}；
        - 槽位被占 → {"activated": false, "queued": true}，并把触发者身份快照并入其排队项。

        identity 是宿主触发请求的身份上下文快照（字段由宿主 _identity_payload 定义），链式
        激活后宿主用它重建编排身份（谁的执行按谁的权限跑）；只在 worker 进程内存里随排队项
        转交，绝不落库、不进任何面向用户的响应快照。
        """
        run_id = _require_id(payload, "runId")
        identity = payload.get("identity") if isinstance(payload.get("identity"), dict) else None
        run = self.store.get_run(scope.tenant, scope.project, run_id)
        if run["status"] not in ("queued", "running"):
            raise StoreError("invalid_state", "该执行已结束，无法触发编排。")
        with self._node_lock:
            if run_id in self._node_runs:
                return {
                    "activated": True,
                    "alreadyActive": True,
                    "activatedRunId": run_id,
                    "queued": False,
                }
            queue = self._pending_runs.get((scope.tenant, scope.project))
            if identity is not None and queue is not None:
                for pending_state in queue:
                    if pending_state.run_id == run_id:
                        pending_state.identity = identity
                        break
            if not self._project_has_active_locked(scope.tenant, scope.project):
                head = self._pop_next_pending_locked(scope.tenant, scope.project)
                if head is not None:
                    if head.identity is None:
                        # 队首的触发者身份缺失（其触发请求丢失 / 未能到达）：以当前触发者
                        # 的身份兜底——双方都已通过 runs/start 与触发的门禁，只是排队项
                        # 没等到自己的触发回执。
                        head.identity = identity
                    return {
                        "activated": True,
                        "alreadyActive": False,
                        "activatedRunId": head.run_id,
                        "queued": False,
                        "identity": head.identity,
                    }
            return {"activated": False, "alreadyActive": False, "activatedRunId": "", "queued": True}

    def _chain_next_after_finalize(self, tenant: str, project: str) -> dict[str, Any] | None:
        """收尾后链式交接（WHTEST-2404）：本项目已无激活编排且队首有排队项时激活它。

        返回随 finalize 响应交给宿主的 next 信息（宿主按 identity 重建编排上下文接力跑）；
        无排队项返回 None。激活即重置启动超时基准——120 秒兜底窗口从获得编排资格起算。
        """
        next_state: _NodeRunState | None = None
        with self._node_lock:
            if not self._project_has_active_locked(tenant, project):
                next_state = self._pop_next_pending_locked(tenant, project)
        if next_state is None:
            return None
        return {
            "runId": next_state.run_id,
            "nodeId": next_state.node_id,
            "identity": next_state.identity,
        }

    @_action("runs/node-finalize")
    def _runs_node_finalize(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """宿主收尾：补齐未回传 / 未接单用例的 skipped 行并 finish_run 落库终态。

        取消 → cancelled；宿主报 error → failed；其余 → done。未回传结果的在途用例与未接单
        的剩余用例补 skipped 行（口径与本地引擎一致），保证 total 与结果行可对账。状态已不在
        （重复收尾 / worker 重启丢失）时幂等兜底：仍在进行中的记录按失败收尾，避免永久挂起。
        收尾后经 _chain_next_after_finalize 链式交接队首排队项（响应 next 字段，宿主接力）。
        """
        run_id = _require_id(payload, "runId")
        error = _text(payload.get("error"))
        with self._node_lock:
            state = self._node_runs.get(run_id)
            owned = state is not None and state.tenant == scope.tenant and state.project == scope.project
            if owned:
                del self._node_runs[run_id]
        if not owned:
            run = self.store.get_run(scope.tenant, scope.project, run_id)
            if run["status"] in RUN_ACTIVE_STATUSES:
                self.store.finish_run(
                    scope.tenant,
                    scope.project,
                    run_id,
                    status="failed",
                    error_message=error or "节点执行状态丢失，已按失败收尾。",
                )
            result = {"finished": True}
            chained = self._chain_next_after_finalize(scope.tenant, scope.project)
            if chained is not None:
                result["next"] = chained
            return result
        if state.inflight:
            item = next((p for p in state.plan if str(p["caseId"]) == state.inflight), None)
            if item is not None:
                reason = (
                    "执行已取消"
                    if state.cancelled
                    else "前置用例失败（套件已开启失败即停）" if state.halted else "节点未回传该用例结果"
                )
                state.results.append(self._node_skip_row(item, state, reason))
                state.skipped += 1
            state.inflight = ""
        while state.cursor < len(state.plan):
            item = state.plan[state.cursor]
            state.cursor += 1
            reason = (
                "执行已取消"
                if state.cancelled
                else "前置用例失败（套件已开启失败即停）" if state.halted else "执行已中止"
            )
            state.results.append(self._node_skip_row(item, state, reason))
            state.skipped += 1
        final_status = "failed" if error else ("cancelled" if state.cancelled else "done")
        error_message = error or ("执行已取消" if state.cancelled else "")
        self.store.finish_run(
            state.tenant,
            state.project,
            state.run_id,
            status=final_status,
            results=state.results,
            passed=state.passed,
            failed=state.failed,
            error=state.error,
            skipped=state.skipped,
            error_message=error_message,
        )
        if state.stale_case_ids:
            self.store.mark_whart_ui_goal_stale(state.tenant, state.project, state.stale_case_ids)
        # t-1062 执行回填收尾：run 已先行 finish_run 落库，这里逐用例回填目标文本（state 已
        # 移出注册表，重复 finalize 不会二次回填）；写库失败只记告警日志，绝不影响结果状态。
        for backfill_case_id, goal_text in state.backfill_goals.items():
            try:
                self.store.save_whart_ui_goal(state.tenant, state.project, backfill_case_id, goal_text)
            except Exception as exc:  # 回填是执行辅助写，失败不改变本轮结果（t-1062）。
                print(
                    f"[ui-automation] goal backfill failed (run={state.run_id} "
                    f"case={backfill_case_id}): {exc}",
                    file=sys.stderr,
                    flush=True,
                )
        result: dict[str, Any] = {"finished": True}
        chained = self._chain_next_after_finalize(state.tenant, state.project)
        if chained is not None:
            result["next"] = chained
        return result

    @_action("artifacts/import-chunk")
    def _artifacts_import_chunk(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """节点侧产物分块入库（t-1014 切片B）：每块 base64 不超过 600KB，末块组装落产物库。

        契约与切片A宿主编排对齐：seq 从 1 起、total=块数、末块响应 {"artifactId"}。runId 归属
        先按租户 / 项目 fail-closed 校验（同 artifacts/get 口径）。块必须从 seq 1 起按序到达：
        乱序 / 重复 / 总块数或 MIME 不一致 / 非法 base64 / 单块超限一律报错并丢弃半截组装
        （下次重传从 seq 1 重新开始，绝不落半截产物），组装总量受产物库单文件上限约束。
        """
        run_id = _require_id(payload, "runId")
        name = _text(payload.get("name"))
        if not name:
            raise StoreError("invalid_input", "缺少产物文件名 name。")
        mime = _text(payload.get("mime")) or "application/octet-stream"
        # 归属校验：跨项目 / 不存在的 run 一律 not_found（不泄露存在性）。
        self.store.get_run(scope.tenant, scope.project, run_id)
        seq = payload.get("seq")
        total = payload.get("total")
        content_b64 = payload.get("contentB64")
        with self._import_lock:
            key = (scope.tenant, scope.project, run_id, name)
            buf = self._import_buffers.get(key)
            if buf is None:
                if not isinstance(seq, int) or isinstance(seq, bool) or seq != 1:
                    raise StoreError("invalid_input", "分块上传必须从 seq 1 开始按序到达。")
                if (
                    not isinstance(total, int)
                    or isinstance(total, bool)
                    or not 1 <= total <= NODE_IMPORT_CHUNK_TOTAL_MAX
                ):
                    raise StoreError(
                        "invalid_input",
                        f"分块总数 total 必须在 1..{NODE_IMPORT_CHUNK_TOTAL_MAX} 之间。",
                    )
                if len(self._import_buffers) >= MAX_NODE_IMPORT_BUFFERS:
                    raise StoreError(
                        "import_busy",
                        "已有分块组装在进行中：请完成或等待当前上传结束后重试。",
                    )
                buf = {"mime": mime, "total": total, "next_seq": 1, "parts": [], "size": 0}
                self._import_buffers[key] = buf

            def _discard(exc: StoreError) -> StoreError:
                # 异常即丢弃半截组装：绝不落半截产物，下次重传从 seq 1 重新开始。
                self._import_buffers.pop(key, None)
                return exc

            if buf["mime"] != mime or buf["total"] != total:
                raise _discard(
                    StoreError("invalid_input", "分块元信息与已开始的组装不一致，本次上传已重置，请从 seq 1 重新上传。")
                )
            if not isinstance(seq, int) or isinstance(seq, bool) or seq != buf["next_seq"]:
                raise _discard(
                    StoreError(
                        "invalid_input",
                        f"分块乱序：期望 seq {buf['next_seq']}，实际收到 {seq}，本次上传已重置，请从 seq 1 重新上传。",
                    )
                )
            if not isinstance(content_b64, str) or not content_b64:
                raise _discard(StoreError("invalid_input", "缺少分块内容 contentB64，本次上传已重置。"))
            if len(content_b64) > NODE_IMPORT_CHUNK_MAX_B64:
                raise _discard(
                    StoreError(
                        "invalid_input",
                        f"单块 base64 超过 {NODE_IMPORT_CHUNK_MAX_B64 // 1024} KB 上限，本次上传已重置。",
                    )
                )
            try:
                raw = base64.b64decode(content_b64, validate=True)
            except ValueError:
                # binascii.Error 是 ValueError 子类：非法 base64 一律拒绝并重置。
                raise _discard(StoreError("invalid_input", "分块内容不是合法 base64，本次上传已重置。")) from None
            if buf["size"] + len(raw) > MAX_ARTIFACT_BYTES:
                raise _discard(StoreError("artifact_too_large", "产物超过单文件大小上限，已整笔拒绝并重置本次上传。"))
            buf["parts"].append(raw)
            buf["size"] += len(raw)
            if seq < buf["total"]:
                buf["next_seq"] = seq + 1
                return {"received": seq, "total": buf["total"], "done": False}
            # 末块（seq == total）：组装落产物库并返回 artifactId。
            data = b"".join(buf["parts"])
            del self._import_buffers[key]
        art_id = self.store.save_artifact(
            scope.tenant, scope.project, data, run_id=run_id, mime_type=mime, filename=name
        )
        if not art_id:
            raise StoreError("artifact_too_large", "产物超过单文件大小上限，已整笔拒绝。")
        return {"artifactId": art_id}

    @_action("artifacts/get")
    def _artifacts_get(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """Serve one artifact, chunked when it cannot fit a single T1 stdio frame.

        - 不带 offset 且产物 ≤ CHUNK_MAX_BYTES：一次回传全量（旧结构原样，截图等旧路径零影响）。
        - 不带 offset 且产物更大：只回元信息（chunked=true，无 base64）——单帧装不下，调用方按
          sizeBytes 循环分块取回。
        - 带 offset：按 {filename, mimeType, size, contentBase64(该片), offset, total, done} 分页；
          offset 越界 / 非法报可读错误，limit 缺省 512 KB、钳制在 CHUNK_MAX_BYTES 内。

        WHTEST-1410：元信息与分片路径都不再整文件读入内存——探针走 get_artifact_meta，
        分片走 get_artifact_slice（seek 只读所需区间），500 MiB 级 trace zip 每片只占
        一片的内存。
        """
        artifact_id = _require_id(payload, "artifactId")
        meta = self.store.get_artifact_meta(scope.tenant, scope.project, artifact_id)
        # 对外响应形状与既有契约逐键一致（不带 runId）。
        meta = {k: meta[k] for k in ("id", "mimeType", "sizeBytes", "filename")}
        size = meta["sizeBytes"]
        if payload.get("offset") is None:
            if size <= CHUNK_MAX_BYTES:
                art = self.store.get_artifact(scope.tenant, scope.project, artifact_id)
                return {**meta, "dataBase64": base64.b64encode(art["bytes"]).decode("ascii")}
            return {**meta, "chunked": True}
        try:
            offset = int(payload["offset"])
        except (TypeError, ValueError):
            raise StoreError("invalid_input", "分块偏移量必须是整数。") from None
        if offset < 0 or offset >= max(size, 1):
            raise StoreError(
                "invalid_input",
                f"分块偏移越界：offset {offset} 超出产物大小（{size} 字节），请从 0 开始取。",
            )
        limit = max(1, _bounded_int(payload.get("limit"), CHUNK_DEFAULT_BYTES, CHUNK_MAX_BYTES))
        end = min(offset + limit, size)
        raw = self.store.get_artifact_slice(
            scope.tenant, scope.project, artifact_id, offset, end - offset
        )["bytes"]
        return {
            "filename": meta.get("filename", ""),
            "mimeType": meta["mimeType"],
            "size": size,
            "contentBase64": base64.b64encode(raw).decode("ascii"),
            "offset": offset,
            "total": size,
            "done": end >= size,
        }

    @_action("trace/viewer-prepare")
    def _trace_viewer_prepare(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """Prepare an in-platform trace replay (免下载) for one stored trace zip.

        校验顺序与 artifacts/get 同口径（跨项目一律 not_found 不泄露存在性）→ 只放行
        application/zip 产物 → 幂等确保 viewer 静态资源就绪。只回相对路径，不含主机名：
        前端用 location.origin 拼（T2 沙箱内拿到的也是宿主页的真实源），服务端两条只读路由
        （viewer 静态资源 / 登记 zip）按同源会话鉴权提供内容。
        """
        artifact_id = _require_id(payload, "artifactId")
        # WHTEST-1410：只需要 mime / filename 做闸门，不把整个 trace zip 读进内存。
        art = self.store.get_artifact_meta(scope.tenant, scope.project, artifact_id)
        if art["mimeType"] != "application/zip":
            raise StoreError("invalid_input", "只有失败用例留存的 trace zip 支持在线回放。")
        ensure_trace_viewer_assets(self.store.data_dir)
        base = f"/api/v1/plugin-trace/{PLUGIN_ID}"
        return {
            "viewerBase": f"{base}/viewer/",
            "traceUrl": f"{base}/artifact/{artifact_id}.zip",
            "filename": art.get("filename", "") or f"{artifact_id}.zip",
        }

    # ---------- AI probe-page（t-1095：生成前先探真实页面） ----------

    def _store_probe_snapshot(
        self,
        scope: _Scope,
        *,
        url: str,
        title: str,
        elements: list[Any],
        test_account_used: bool,
        login_url: str = "",
        login_elements: list[Any] | None = None,
    ) -> str:
        """Register one probe snapshot in worker memory and return its ``probeId``.

        元素库已下线（t-1094）：探页结果不再落库，只作为本次「探页 → 生成」往返的内存
        快照。写入前先清过期条目，容量到达 ``PROBE_SNAPSHOT_MAX`` 时淘汰最旧；租户 /
        项目归属随条目保存，取用按同一归属 fail-closed（跨项目与不存在同口径）。
        """
        probe_id = f"probe-{os.urandom(6).hex()}"
        now = time.monotonic()
        snapshot: dict[str, Any] = {
            "url": url,
            "title": title,
            "elements": copy.deepcopy(elements),
            "testAccountUsed": test_account_used,
            "createdAt": datetime.now(UTC).isoformat(),
        }
        if login_url:
            snapshot["loginUrl"] = login_url
        if login_elements:
            snapshot["loginElements"] = copy.deepcopy(login_elements)
        with self._probe_lock:
            expired = [key for key, e in self._probe_snapshots.items() if e["expires"] <= now]
            for key in expired:
                self._probe_snapshots.pop(key, None)
            while len(self._probe_snapshots) >= PROBE_SNAPSHOT_MAX:
                oldest = min(self._probe_snapshots, key=lambda k: self._probe_snapshots[k]["created"])
                self._probe_snapshots.pop(oldest, None)
            self._probe_snapshots[probe_id] = {
                "tenant": scope.tenant,
                "project": scope.project,
                "created": now,
                "expires": now + PROBE_SNAPSHOT_TTL_SECONDS,
                "snapshot": snapshot,
            }
        return probe_id

    def _take_probe_snapshot(self, scope: _Scope, probe_id: str) -> dict[str, Any]:
        """Consume one probe snapshot by ``probeId``（取用即淘汰，过期 / 跨项目同报 probe_not_found）。"""
        with self._probe_lock:
            entry = self._probe_snapshots.get(probe_id)
            owned = (
                entry is not None and entry["tenant"] == scope.tenant and entry["project"] == scope.project
            )
            fresh = owned and entry["expires"] > time.monotonic()
            if owned:
                # 消费即淘汰：无论新鲜与否都只允许取用一次（过期同样作废）。
                self._probe_snapshots.pop(probe_id, None)
        if not fresh:
            raise StoreError(
                "probe_not_found",
                "探页快照不存在或已过期：请重新执行真实页面探查后再生成用例。",
            )
        return entry["snapshot"]

    def _probe_case_texts(self, scope: _Scope, case_ids: list[str]) -> list[str]:
        """用例文本（描述 / 前置 / 步骤值）：起始地址提取的第二路语料，按入参顺序。"""
        texts: list[str] = []
        for case_id in case_ids[:PROBE_MAX_CASES]:
            case = self.store.get_case(scope.tenant, scope.project, case_id)
            texts.append(str(case.get("description") or ""))
            texts.append(str(case.get("preconditions") or ""))
            for step in case.get("steps") or []:
                if isinstance(step, dict):
                    texts.append(str(step.get("value") or ""))
        return texts

    @staticmethod
    def _probe_warnings(scrape: dict[str, Any], lang: str) -> list[str]:
        """探页结果的可读警告：登录未完成 / 登录后仍像登录页 / 出网拦截残留。"""
        warnings: list[str] = []
        if scrape.get("loginDetected") and not scrape.get("loginAttempted"):
            warnings.append(
                "检测到登录页但未执行登录（环境未配置可用测试账号，或登录表单推不出完整字段），快照为未登录状态。"
                if lang != "en"
                else "Login page detected but not attempted (no usable test account or derivable form fields); the snapshot is unauthenticated."
            )
        elif scrape.get("loginAttempted") and is_login_page(scrape.get("elements")):
            warnings.append(
                "登录尝试后页面仍像登录页，快照可能未登录成功。"
                if lang != "en"
                else "The page still looks like a login page after the attempt; the snapshot may be unauthenticated."
            )
        blocks = len(scrape.get("blockedRequests") or [])
        if blocks:
            warnings.append(
                f"{blocks} 个子请求被出网白名单拦截，快照可能不完整。"
                if lang != "en"
                else f"{blocks} subrequests were blocked by the outbound allowlist; the snapshot may be incomplete."
            )
        return warnings

    @_action("ai/probe-page")
    def _ai_probe_page(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """AI 生成前的真实页面探查：开真实浏览器抓可交互元素，存 worker 内存快照（probeId）。

        起始地址从 goal / caseIds 对应用例文本提取（probe_page 纯函数，正则），提取不到
        回落环境地址首页；登录页检测 + 环境测试账号的自动登录尝试在引擎里完成（t-1095）。
        元素库已下线（t-1094）：结果不再入库，只存 worker 内存快照（容量 / TTL 见模块头
        常量），prepare-generate 按 probeId 取用即淘汰。出网守卫与浏览器槽位语义与既有
        抓取链路完全一致，不绕过。nodeId 必填且必须是在线节点（与 runs 同口径 fail-closed）：
        前端自动决策节点，探页与其同源校验。
        """
        goal = _text(payload.get("goal"))
        if len(goal) > PROBE_MAX_GOAL_CHARS:
            raise StoreError("invalid_input", f"测试目标长度不能超过 {PROBE_MAX_GOAL_CHARS} 字符。")
        case_ids = _id_list(payload.get("caseIds"), "caseIds")
        if len(case_ids) > PROBE_MAX_CASES:
            raise StoreError("invalid_input", f"caseIds 一次最多 {PROBE_MAX_CASES} 个。")
        if not goal and not case_ids:
            raise StoreError("invalid_input", "请填写测试目标或选择用例：探页需要知道要打开哪个页面。")
        # 探页在基座本地真实浏览器执行（元素抓取回退链路，与 inspect-url 同源），执行节点只是
        # 「上次选择」的记忆回显：不再强制要求在线——否则多节点记忆失效时一条纯本地的探页被
        # node_missing / node_offline 误挡死（误报「所选执行节点离线/未选择执行节点」）。显式传了
        # nodeId 时仍按宿主注入的公开档案回显（跨项目 / 不可见 id 宿主注入为空，自然回空），
        # 离线 / 缺失只降级为探页 warnings，不阻断。
        try:
            node = self._resolve_node(scope, payload)
        except StoreError:
            # 记忆的节点已删除 / 不可解析（host 未按该 id 注入档案）：同离线口径降级为警告，
            # 绝不把一条纯本地的探页挡死在节点校验上。
            node = None
        node_warnings: list[str] = []
        if _text(payload.get("nodeId")) and (node is None or node.get("status") != "online"):
            node_warnings.append(
                "记忆的执行节点当前不可用：本次探页在基座本地浏览器执行；用例执行仍需选择在线节点。"
                if _language(payload) != "en"
                else "The remembered execution node is unavailable: this probe runs in the base's local browser; case runs still need an online node."
            )
            node = None
        lang = _language(payload)
        env = self._resolve_env(scope, payload)
        base_url = str((env or {}).get("baseUrl") or "").strip()
        target = extract_start_target(goal, *self._probe_case_texts(scope, case_ids))
        if target is None:
            if not base_url:
                raise StoreError("environment_required", host_message("environment_required", lang))
            url = base_url
        elif target.startswith("/"):
            if not base_url:
                raise StoreError("environment_required", host_message("environment_required", lang))
            url = combine_url(target, base_url)
        else:
            url = combine_url(target, base_url)
        account = probe_account(env)
        runtime_env = runtime_environment(env, payload)

        def _save_shot(raw_bytes: bytes) -> str:
            return self.store.save_artifact(scope.tenant, scope.project, raw_bytes, run_id="inspect")

        # 探页也起真实浏览器：占用与 inspect-url 同一个槽位池（WHTEST-965），等不到报 busy。
        if not self._acquire_browser_slot(timeout=INSPECT_SLOT_WAIT_SECONDS):
            raise StoreError("browser_busy", "浏览器并发已达上限，请稍后重试真实页面探查。")
        try:
            scrape = self._page_prober(
                url,
                environment=runtime_env,
                artifact_saver=_save_shot,
                data_dir=self.store.data_dir,
                allowed_targets=scope.outbound_targets,
                account=account,
            )
        finally:
            self._browser_slots.release()

        elements = scrape.get("elements") or []
        if not elements:
            raise StoreError(
                "probe_no_elements",
                "页面已打开但没有抓到可交互元素：请确认目标页面可达后重试。",
            )
        final_url = str(scrape.get("url") or url)
        # 元素库已下线（t-1094）：探页结果只存 worker 内存快照（probeId 引用，
        # prepare-generate 取用即淘汰），不写任何页面对象。
        probe_id = self._store_probe_snapshot(
            scope,
            url=final_url,
            title=str(scrape.get("title") or ""),
            elements=elements,
            test_account_used=bool(scrape.get("loginAttempted")),
            login_url=str(scrape.get("loginUrl") or ""),
            login_elements=scrape.get("loginElements") if isinstance(scrape.get("loginElements"), list) else None,
        )
        return {
            "probe": {
                "probeId": probe_id,
                "url": final_url,
                "title": str(scrape.get("title") or ""),
                "elementCount": len(elements),
                "loginAttempted": bool(scrape.get("loginAttempted")),
                "nodeId": str((node or {}).get("nodeId") or ""),
                "warnings": [*node_warnings, *self._probe_warnings(scrape, lang)],
            }
        }

    @_action("ai/verify-cases")
    def _ai_verify_cases(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """在真实浏览器里逐步实操验证 AI 生成的候选 UI 用例（入库前硬门控）。

        每条候选步步真实点击/填充/断言；失败时趁页面停在现场抓取经过 Playwright 实测验活的
        实时页面元素返回，供下一轮闭环修复。未实际点击验证通过的用例严禁落库。
        """
        raw_items = payload.get("items")
        if not isinstance(raw_items, list) or not raw_items:
            raise StoreError("invalid_input", "items 必须为非空用例数组。")
        # 原始下标映射（J1dwnddM38SzBhif）：先过滤非 dict 项会把位置压扁，结果行必须按
        # 调用方原始 candidate_items 的下标回传，否则修复轮次把结果对到错误的候选上。
        indexed = [(pos, item) for pos, item in enumerate(raw_items[:MAX_APPLY_CASES]) if isinstance(item, dict)]
        if not indexed:
            raise StoreError("invalid_input", "items 中没有合法用例对象。")
        items = [item for _, item in indexed]
        indexes = [pos for pos, _ in indexed]
        # 破坏性护栏（J1dwnddMVwn11XFR）：删除/提交类危险步骤默认拒绝执行，只有调用方
        # 显式带 confirmDestructive=true（用户确认后的口径）才允许真实实操。
        confirm_destructive = payload.get("confirmDestructive") is True
        is_async = payload.get("async") is True
        budget = verify_async_time_budget_seconds() if is_async else verify_time_budget_seconds()
        require_online_node(self._resolve_node(scope, payload), payload)
        env = self._resolve_env(scope, payload)
        runtime_env = runtime_environment(env, payload)
        headless = bool(runtime_env["headless"]) if isinstance(runtime_env, dict) else headless_option(payload)
        if is_async:
            # 异步任务口径（J1dwnddM2WeBM4J5）：同步契约受墙钟预算约束，长批次走 verifyJob
            # 立即回执 + ai/verify-status 轮询（与插件既有 job/run 模式同构），不再把单次
            # T1 RPC（≤90s）拖超时、也不再把 worker 队列拖到假死。
            return self._start_verify_job(
                scope,
                items=items,
                indexes=indexes,
                runtime_env=runtime_env,
                headless=headless,
                budget=budget,
                confirm_destructive=confirm_destructive,
            )
        if not self._acquire_browser_slot(timeout=INSPECT_SLOT_WAIT_SECONDS):
            raise StoreError("browser_busy", "浏览器并发已达上限，请稍后重试用例实操验证。")
        try:
            verification = self._case_verifier(
                items,
                environment=runtime_env,
                data_dir=self.store.data_dir,
                allowed_targets=scope.outbound_targets,
                headless=headless,
                indexes=indexes,
                time_budget_seconds=budget,
                confirm_destructive=confirm_destructive,
            )
        finally:
            self._browser_slots.release()
        return {"verification": verification, "timeBudgetSeconds": budget}

    def _start_verify_job(
        self,
        scope: _Scope,
        *,
        items: list[dict[str, Any]],
        indexes: list[int],
        runtime_env: dict[str, Any] | None,
        headless: bool,
        budget: float,
        confirm_destructive: bool,
    ) -> dict[str, Any]:
        """Register one async verify job and run it on a daemon thread; return the receipt.

        立即回执 {"verifyJob": {verifyJobId, status: "running", itemCount, pollAction}}：
        验证在后台线程占同一浏览器槽位池执行，结果与失败原因都落在注册表里，由
        ai/verify-status 按 verifyJobId 轮询取用；注册表容量封顶淘汰最旧、TTL 兜底过期。
        """
        verify_job_id = f"{VERIFY_JOB_ID_PREFIX}{os.urandom(6).hex()}"
        now = time.monotonic()
        with self._verify_jobs_lock:
            expired = [key for key, e in self._verify_jobs.items() if e["expires"] <= now]
            for key in expired:
                self._verify_jobs.pop(key, None)
            while len(self._verify_jobs) >= VERIFY_JOB_MAX:
                oldest = min(self._verify_jobs, key=lambda k: self._verify_jobs[k]["created"])
                self._verify_jobs.pop(oldest, None)
            self._verify_jobs[verify_job_id] = {
                "tenant": scope.tenant,
                "project": scope.project,
                "created": now,
                "expires": now + VERIFY_JOB_TTL_SECONDS,
                "status": "running",
                "itemCount": len(items),
                "timeBudgetSeconds": budget,
                "startedAt": datetime.now(UTC).isoformat(),
                "finishedAt": "",
                "verification": None,
                "error": "",
            }
        thread = threading.Thread(
            target=self._run_verify_job,
            args=(verify_job_id, scope, items, indexes, runtime_env, headless, budget, confirm_destructive),
            daemon=True,
            name=f"ui-verify-{verify_job_id}",
        )
        thread.start()
        return {
            "verifyJob": {
                "verifyJobId": verify_job_id,
                "status": "running",
                "itemCount": len(items),
                "timeBudgetSeconds": budget,
                "pollAction": VERIFY_JOB_POLL_ACTION,
            },
        }

    def _run_verify_job(
        self,
        verify_job_id: str,
        scope: _Scope,
        items: list[dict[str, Any]],
        indexes: list[int],
        runtime_env: dict[str, Any] | None,
        headless: bool,
        budget: float,
        confirm_destructive: bool,
    ) -> None:
        """Background body of one async verify job; never raises (failures land in the registry)."""
        verification: dict[str, Any] | None = None
        error = ""
        if not self._acquire_browser_slot(timeout=INSPECT_SLOT_WAIT_SECONDS):
            error = "浏览器并发已达上限，异步验证任务排队失败：请稍后重试。"
        else:
            try:
                verification = self._case_verifier(
                    items,
                    environment=runtime_env,
                    data_dir=self.store.data_dir,
                    allowed_targets=scope.outbound_targets,
                    headless=headless,
                    indexes=indexes,
                    time_budget_seconds=budget,
                    confirm_destructive=confirm_destructive,
                )
            except Exception as exc:  # noqa: BLE001 - 后台任务自己兜住，可读原因进注册表
                error = f"用例实操验证失败（{type(exc).__name__}）：{exc}"[:VERIFY_JOB_ERROR_MAX_CHARS]
            finally:
                self._browser_slots.release()
        with self._verify_jobs_lock:
            entry = self._verify_jobs.get(verify_job_id)
            if entry is None:
                return
            if verification is not None:
                entry["status"] = "done"
                entry["verification"] = verification
            else:
                entry["status"] = "failed"
                entry["error"] = error or "用例实操验证失败，请稍后重试。"
            entry["finishedAt"] = datetime.now(UTC).isoformat()
            entry["expires"] = time.monotonic() + VERIFY_JOB_TTL_SECONDS

    @_action("ai/verify-status")
    def _ai_verify_status(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """轮询一次异步验证任务（async=true 回执里的 verifyJobId）。

        归属按租户 / 项目 fail-closed：跨项目与不存在同报 verify_job_not_found（不泄露
        存在性）。done 时响应带与同步契约同形的 verification；running 时只带回执。
        """
        verify_job_id = _text(payload.get("verifyJobId"))
        if not verify_job_id:
            raise StoreError("invalid_input", "verifyJobId 必填：请传 ai/verify-cases 回执里的任务 id。")
        with self._verify_jobs_lock:
            entry = self._verify_jobs.get(verify_job_id)
            owned = (
                entry is not None
                and entry["tenant"] == scope.tenant
                and entry["project"] == scope.project
                and entry["expires"] > time.monotonic()
            )
            view: dict[str, Any] = dict(entry) if owned else {}
        if not owned:
            raise StoreError("verify_job_not_found", VERIFY_JOB_MISSING_MESSAGE)
        receipt = {
            "verifyJobId": verify_job_id,
            "status": str(view.get("status") or "running"),
            "itemCount": int(view.get("itemCount") or 0),
            "timeBudgetSeconds": view.get("timeBudgetSeconds"),
            "startedAt": str(view.get("startedAt") or ""),
            "finishedAt": str(view.get("finishedAt") or ""),
            "pollAction": VERIFY_JOB_POLL_ACTION,
        }
        response: dict[str, Any] = {"verifyJob": receipt}
        if view.get("status") == "failed":
            response["error"] = str(view.get("error") or "")
        if view.get("status") == "done":
            response["verification"] = view.get("verification")
        return response

    # ---------- page runs（页面 AI 任务「进行中」占位，t-1122） ----------

    @_action("ai/page-runs")
    def _ai_page_runs(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """按发起人列出页面 AI 任务占位（serverNow 与 updatedAt 同一时钟，页面只比差值判活）。"""
        owner_id = self._page_run_owner(scope, payload)
        kind_filter = str(payload.get("kind") or "").strip()
        runs = self.store.list_page_runs(
            scope.tenant, scope.project, owner_id,
            kind=kind_filter or None,
        )
        return {"ok": True, "runs": runs, "serverNow": self.store.now_iso()}

    @_action("ai/page-run-save")
    def _ai_page_run_save(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """占位续租 / 页面转交占位创建；acquire=True 走服务端原子占位（busy 即对方已抢先）。

        与需求插件 ai/page-run-save 同一契约：不带 acquire 保持 upsert 语义（普通回写
        handoffId 的合并语义不变）；adoptHandoff=True 时存活的手 Pending 占位由对话工具
        原子认领（清标记 + 刷新租期），其余存活行维持 busy。owner 按宿主注入的 userId，
        请求里给不出别人的。
        """
        owner_id = self._page_run_owner(scope, payload)
        run_kind = str(payload.get("kind") or "").strip()
        run_key = str(payload.get("runKey") or "").strip()
        raw_progress = payload.get("progress")
        progress = raw_progress if isinstance(raw_progress, dict) else None
        if payload.get("acquire") is True:
            acquired = self.store.acquire_page_run(
                scope.tenant,
                scope.project,
                owner_id,
                kind=run_kind,
                run_key=run_key,
                progress=progress,
                adopt_handoff=payload.get("adoptHandoff") is True,
            )
            return {
                "ok": True,
                "run": acquired["run"],
                "created": acquired["created"],
                "busy": acquired["busy"],
            }
        saved_run = self.store.save_page_run(
            scope.tenant, scope.project, owner_id, kind=run_kind, run_key=run_key, progress=progress
        )
        return {"ok": True, "run": saved_run}

    @_action("ai/page-run-delete")
    def _ai_page_run_delete(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """收尾删行（成功 / 失败都删）；缺失键按已删处理。"""
        owner_id = self._page_run_owner(scope, payload)
        deleted = self.store.delete_page_run(
            scope.tenant,
            scope.project,
            owner_id,
            kind=str(payload.get("kind") or "").strip(),
            run_key=str(payload.get("runKey") or "").strip(),
        )
        return {"ok": True, "deleted": deleted}

    @_action("ai/page-run-settle")
    def _ai_page_run_settle(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """转交回合结束时平台调用（apps/server chat_handoff_settle）：按转交 id 收口这次转交登记的占位行。

        会话在任务工具认领之前就被停止 / 出错 / 没执行就结束时，占位行此前只能等 150 秒租期
        （目标 / 定位生成一直转圈、同范围再次发起被拒）。owner 按宿主注入的 userId 隔离。
        """
        owner_id = self._page_run_owner(scope, payload)
        settled = self.store.settle_page_runs_by_handoff(
            scope.tenant,
            scope.project,
            owner_id,
            handoff_id=str(payload.get("handoffId") or ""),
            status=str(payload.get("status") or ""),
            error=str(payload.get("error") or ""),
            unadopted_only=payload.get("unadoptedOnly") is True,
        )
        return {"ok": True, "settled": settled}

    @staticmethod
    def _page_run_owner(scope: _Scope, payload: dict[str, Any]) -> str:
        """占位行按发起人隔离：owner 取宿主注入的 userId（缺失回落 actor）。"""
        host = payload.get("_host") if isinstance(payload.get("_host"), dict) else {}
        return str(host.get("userId") or scope.actor or "").strip() or "admin"

    # ---------- AI helpers ----------

    # ---------- AI helpers ----------

    def _tool_environment(
        self, scope: _Scope, payload: dict[str, Any], lang: str
    ) -> dict[str, Any] | None:
        """Resolve the environment a read-only aiTool call asks about.

        environmentId 指定时的归属校验走两条既有通道：T1 HTTP dispatch 路径宿主已按所选
        id 解析注入 _host.environment，与所选不一致即 environment_missing（fail-closed，
        selected_environment 同口径）；aiTool 路径查宿主注入的摘要表，查不到同样报
        environment_missing。未指定时取默认环境（无默认且仅一个环境取它）；多环境且无默认
        返回 None，由调用方回环境清单让模型选定后重查。
        """
        selected = _text(payload.get("environmentId"))
        if selected and scope.environment is not None:
            if scope.environment.get("id") != selected:
                raise StoreError(ENVIRONMENT_MISSING, host_message(ENVIRONMENT_MISSING, lang))
            return scope.environment
        if not selected:
            if scope.environment is not None:
                return scope.environment
            defaults = [e for e in scope.environment_summaries if e.get("isDefault")]
            if len(defaults) == 1:
                return defaults[0]
            if not defaults and len(scope.environment_summaries) == 1:
                return scope.environment_summaries[0]
            if not scope.environment_summaries:
                raise StoreError(ENVIRONMENT_MISSING, host_message(ENVIRONMENT_MISSING, lang))
            return None
        for summary in scope.environment_summaries:
            if summary.get("id") == selected:
                return summary
        raise StoreError(ENVIRONMENT_MISSING, host_message(ENVIRONMENT_MISSING, lang))

    @_action("environment/summary")
    def _environment_summary(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """只读环境摘要（清单 aiTool get_environment 的后端动作）。

        返回被测系统访问地址（baseUrl）与测试账号（账号 / 密码 / 角色，docs/PROJECT-CONFIG.md
        §15：有意明文的低敏感测试凭据，仅作登录 / 权限类用例的生成数据）。AI 生成回合经
        enablePluginReadTools 挂载 get_environment 后由模型主动查询，替代把环境数据注入
        生成提示词——模型自己拿真实 URL 与账号，不再编造。数据只读，不落任何存储。
        """
        lang = _language(payload)
        env = self._tool_environment(scope, payload, lang)
        if env is None:
            # 多环境且未设默认：回可选拾取清单（不含测试账号），模型选定后带 id 重查。
            return {
                "environments": [
                    {
                        "id": summary.get("id", ""),
                        "name": summary.get("name", ""),
                        "baseUrl": summary.get("baseUrl", ""),
                        "isDefault": bool(summary.get("isDefault")),
                    }
                    for summary in scope.environment_summaries
                ],
                "message": host_message("environment_ambiguous", lang),
            }
        return {
            "environment": {
                "id": str(env.get("id") or ""),
                "name": str(env.get("name") or ""),
                "baseUrl": str(env.get("baseUrl") or ""),
                "isDefault": bool(env.get("isDefault")),
                "testAccounts": [
                    {key: str(item.get(key) or "") for key in ("account", "password", "role")}
                    for item in env.get("testAccounts") or []
                    if isinstance(item, dict)
                ],
            }
        }

    @_action("ai/prepare-generate")
    def _ai_prepare_generate(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        vid = _read_version(payload)
        existing = self.store.existing_case_names(scope.tenant, scope.project, vid)
        source_items = payload.get("sourceItems") if isinstance(payload.get("sourceItems"), list) else []
        goal = _text(payload.get("goal"))
        if not goal and not source_items:
            raise StoreError("invalid_input", "请填写测试场景描述，或从测试用例/需求导入参考条目。")
        # t-1094：可选 probeId —— 生成前 ai/probe-page 存进 worker 内存的页面快照。传入时
        # 取用（消费即淘汰）并把真实页面元素快照注入提示词（按不可信数据边界清洗 / 限长 /
        # 截断）；不传或快照已淘汰时报可读 probe_not_found，前端降级为不带 probeId 重新发起。
        # 默认不注入环境数据（保留 enablePluginReadTools 走 get_environment 工具的既有行为）；
        # 仅当调用方显式传 includeEnvironment=True（如无工具的 wharttest__ui_case_generate
        # run_one_shot 链路）时，将宿主已脱敏收口的 scope.environment（baseUrl + testAccounts）
        # 注入提示词，避免无工具模型因查不到环境而输出空账号/空密码。
        probe_id = _optional(payload, "probeId")
        probe_snapshot = self._take_probe_snapshot(scope, probe_id) if probe_id else None
        env_ctx = None
        if payload.get("includeEnvironment") is True:
            env = self._resolve_env(scope, payload)
            if isinstance(env, dict):
                env_ctx = {
                    "name": str(env.get("name") or ""),
                    "baseUrl": str(env.get("baseUrl") or ""),
                    "testAccounts": [
                        {key: str(item.get(key) or "") for key in ("account", "password", "role")}
                        for item in env.get("testAccounts") or []
                        if isinstance(item, dict)
                    ],
                }
        repair_feedback = (
            payload.get("repairFeedback") if isinstance(payload.get("repairFeedback"), list) else None
        )
        return build_generate_prompt(
            goal=goal,
            source_items=source_items,
            existing_names=existing,
            language=_language(payload),
            probe_snapshot=probe_snapshot,
            environment_context=env_ctx,
            repair_feedback=repair_feedback,
        )

    @_action("ai/parse-generate")
    def _ai_parse_generate(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        vid = _optional(payload, "projectVersionId")
        existing = self.store.existing_case_names(scope.tenant, scope.project, vid)
        # 元素库已下线：模型输出的 pageId / elementId 一律清空（解析器不再查元素库映射）。
        return parse_generate_response(
            content=str(payload.get("content") or ""),
            existing_names=existing,
        )

    def _diagnose_failure_context(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """聚合一次执行中某条用例的失败上下文（诊断与修复链路共用的确定性数据源）。

        输出 = 结构化失败上下文（用例名 / 步骤清单 / 失败步骤号与错误 / 最终 URL / 失败截图
        引用 / 相关定位器 / 失败那次的执行配置快照）+ ``build_diagnose_prompt`` 提示词束。
        纯读代码、不做模型调用（C9：模型调用收口在 packages/ai）；长文本按展示口径截断防
        超大帧，喂给模型的部分由 build_diagnose_prompt 再按既有口径截断。
        """
        run = self.store.get_run(scope.tenant, scope.project, _require_id(payload, "runId"))
        case_id = _require_id(payload, "caseId")
        step_no = _bounded_int(payload.get("stepNo"), 0, 1000)
        target_case = next((r for r in run.get("results") or [] if r.get("caseId") == case_id), None)
        if not target_case:
            raise StoreError("not_found", "执行记录中未找到该用例结果。")
        steps = [s for s in target_case.get("steps") or [] if isinstance(s, dict)]
        failed_step = None
        if step_no:
            failed_step = next((s for s in steps if int(s.get("no") or 0) == step_no), None)
        if failed_step is None:
            failed_step = next((s for s in steps if s.get("status") in ("failed", "error")), None)
        if failed_step is None:
            raise StoreError("invalid_input", "该用例本次执行没有失败步骤。")
        failed_no = int(failed_step.get("no") or 0)
        step_rows = [
            {
                "no": int(s.get("no") or 0),
                "name": _text(s.get("name"))[:120],
                "action": _text(s.get("action"))[:40],
                "target": _text(s.get("target"))[:DIAGNOSE_FIELD_CHARS],
                "status": _text(s.get("status"))[:20],
            }
            for s in steps[:DIAGNOSE_STEP_ROWS_MAX]
        ]
        shot_ids = [str(x) for x in target_case.get("screenshotIds") or [] if _text(x)]
        if not shot_ids and _text(target_case.get("screenshotId")):
            shot_ids = [_text(target_case.get("screenshotId"))]
        step_shot = _text(failed_step.get("screenshotId"))
        if step_shot and step_shot not in shot_ids:
            shot_ids.append(step_shot)
        prompt_bundle = build_diagnose_prompt(
            case_name=str(target_case.get("name") or ""),
            case_code=str(target_case.get("code") or ""),
            failed_step=failed_step,
            last_url=str(target_case.get("lastUrl") or ""),
            language=_language(payload),
        )
        used_locator = failed_step.get("usedLocator")
        return {
            **prompt_bundle,
            "runId": str(run.get("id") or ""),
            "runCode": str(run.get("code") or ""),
            "runName": str(run.get("name") or ""),
            "runStatus": str(run.get("status") or ""),
            "engine": str(run.get("engine") or "playwright"),
            "nodeId": str(run.get("nodeId") or ""),
            "nodeName": str(run.get("nodeName") or ""),
            "environmentId": str(run.get("environmentId") or ""),
            "environmentName": str(run.get("environmentName") or ""),
            "headless": _to_bool(run.get("headless"), default=True),
            "versionId": str(run.get("versionId") or ""),
            "caseId": case_id,
            "caseCode": str(target_case.get("code") or ""),
            "caseName": str(target_case.get("name") or ""),
            "lastUrl": str(target_case.get("lastUrl") or ""),
            "steps": step_rows,
            "failedStep": {
                "stepId": str(failed_step.get("stepId") or ""),
                "stepNo": failed_no,
                "name": _text(failed_step.get("name"))[:120],
                "action": _text(failed_step.get("action"))[:40],
                "target": _text(failed_step.get("target"))[:DIAGNOSE_FIELD_CHARS],
                "usedLocator": used_locator if isinstance(used_locator, dict) else None,
                "locatorHealed": _to_bool(failed_step.get("locatorHealed")),
                "message": _text(failed_step.get("message"))[:DIAGNOSE_MESSAGE_CHARS],
                "domSnapshot": _text(failed_step.get("domSnapshot"))[:DIAGNOSE_SNAPSHOT_CHARS],
            },
            "screenshotIds": shot_ids[:20],
            "stepId": str(failed_step.get("stepId") or ""),
            "stepNo": failed_no,
        }

    @_action("ai/prepare-diagnose")
    def _ai_prepare_diagnose(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        # 旧页面直连诊断入口：数据部分已并入 _diagnose_failure_context（diagnose/prepare 同源）。
        ctx = self._diagnose_failure_context(scope, payload)
        return {
            "systemPrompt": ctx["systemPrompt"],
            "prompt": ctx["prompt"],
            "sessionTitle": ctx["sessionTitle"],
            "caseId": ctx["caseId"],
            "stepId": ctx["stepId"],
            "stepNo": ctx["stepNo"],
        }

    @_action("ai/parse-diagnose")
    def _ai_parse_diagnose(self, _scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        return {"diagnosis": parse_diagnose_response(str(payload.get("content") or ""))}

    # ---------- diagnose/repair（对话工具 wharttest__ui_case_repair 的确定性两步，t-1208） ----------

    @_action("diagnose/prepare")
    def _diagnose_prepare(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """对话修复第一步：聚合失败上下文并组装诊断提示词（纯确定性，无模型调用）。

        packages/ai 只把返回的 systemPrompt / prompt 原样喂给一次性模型出口（C9：提示词
        组装收口在本插件 worker）；结构化上下文字段供工具做进度上报与结果摘要。
        """
        return self._diagnose_failure_context(scope, payload)

    @_action("diagnose/parse-apply")
    def _diagnose_parse_apply(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """对话修复第三步：解析模型修复结论 → 写回定位器 → 按失败配置重建执行记录。

        走既有 ``parse_diagnose_response``（解析失败报可读错误）→ ``cases/apply-locator-fix``
        同一写回通道 → ``runs/start``（沿用失败 run 快照的引擎 / 环境 / 节点 / 无头配置）。
        纯确定性代码、不做模型调用；runs/start 只创建 queued 记录，节点编排触发
        （runs/node-run）由对话工具按返回的 runId 追加发起。模型未给出可写回的修正
        （非定位器类失败）不改用例、不重跑，只返回分析结论。
        """
        run = self.store.get_run(scope.tenant, scope.project, _require_id(payload, "runId"))
        case_id = _require_id(payload, "caseId")
        diagnosis = parse_diagnose_response(str(payload.get("content") or ""))
        ctx = self._diagnose_failure_context(scope, payload)
        fix_warnings: list[str] = []
        # 修正清单：模型给出逐条 locatorFixes（自带步骤定位）时按条应用；否则回退到单条
        # suggestedLocator 应用在失败步骤上（与旧页面诊断链路同口径）。
        fixes: list[dict[str, Any]] = []
        raw_fixes = diagnosis.get("locatorFixes")
        if isinstance(raw_fixes, list) and raw_fixes:
            for raw in raw_fixes[:DIAGNOSE_FIXES_MAX]:
                fixes.append(
                    {
                        "stepId": _text(raw.get("stepId")) or ctx["stepId"],
                        "stepNo": _bounded_int(raw.get("stepNo"), 0, 1000) or ctx["stepNo"],
                        "locator": raw.get("locator"),
                        "timeoutMs": int(raw.get("timeoutMs") or 0)
                        or int(diagnosis.get("recommendedTimeoutMs") or 0),
                    }
                )
            if len(raw_fixes) > DIAGNOSE_FIXES_MAX:
                fix_warnings.append(
                    f"模型给出 {len(raw_fixes)} 条定位器修正，超出单次上限只应用前 {DIAGNOSE_FIXES_MAX} 条。"
                )
        elif diagnosis.get("suggestedLocator"):
            fixes.append(
                {
                    "stepId": ctx["stepId"],
                    "stepNo": ctx["stepNo"],
                    "locator": diagnosis.get("suggestedLocator"),
                    "timeoutMs": int(diagnosis.get("recommendedTimeoutMs") or 0),
                }
            )
        auto_fixable = bool(fixes) and diagnosis.get("autoFixable") is not False
        applied_fixes: list[dict[str, Any]] = []
        if auto_fixable:
            # 修正目标按当前用例步骤解析：先按 stepId 精确命中，再按 stepNo 兜底（节点模式
            # 的执行结果只有步骤序号、没有平台 stepId；步骤被编辑过时序号仍是最稳锚点）。
            case_now = self.store.get_case(scope.tenant, scope.project, case_id)
            case_steps = [s for s in case_now.get("steps") or [] if isinstance(s, dict)]

            def _resolve_target(step_id: str, step_no: int) -> dict[str, Any] | None:
                if step_id:
                    hit = next((s for s in case_steps if str(s.get("id") or "") == step_id), None)
                    if hit is not None:
                        return hit
                if step_no:
                    hit = next((s for s in case_steps if int(s.get("no") or 0) == step_no), None)
                    if hit is not None:
                        return hit
                return None

            for fix in fixes:
                target = _resolve_target(str(fix["stepId"] or ""), int(fix["stepNo"] or 0))
                if target is None:
                    fix_warnings.append(
                        f"步骤 #{fix['stepNo']} 定位器写回失败：当前用例里没有对应的步骤。"
                    )
                    continue
                try:
                    self._cases_apply_locator_fix(
                        scope,
                        {
                            "caseId": case_id,
                            "stepId": str(target.get("id") or ""),
                            "stepNo": int(target.get("no") or 0),
                            "locator": fix["locator"],
                            "timeoutMs": fix["timeoutMs"],
                            "language": _language(payload),
                        },
                    )
                except StoreError as exc:
                    # 单条修正写回失败不放弃其余修正：跳过并如实说明；全部失败则不重跑。
                    fix_warnings.append(f"步骤 #{fix['stepNo']} 定位器写回失败：{exc.message}")
                    continue
                applied_fixes.append(
                    {
                        "stepId": str(target.get("id") or ""),
                        "stepNo": int(target.get("no") or 0),
                        "locator": fix["locator"],
                        "timeoutMs": fix["timeoutMs"],
                    }
                )
        rerun: dict[str, Any] | None = None
        if applied_fixes:
            runs_payload = {
                "projectVersionId": _text(payload.get("projectVersionId"))
                or str(run.get("versionId") or ""),
                "engine": str(run.get("engine") or "playwright"),
                "nodeId": _text(payload.get("nodeId")) or str(run.get("nodeId") or ""),
                "environmentId": _text(payload.get("environmentId"))
                or (str(run.get("environmentId")) or None),
                "headless": _to_bool(run.get("headless"), default=True),
                "caseIds": [case_id],
                "language": _language(payload),
            }
            try:
                started = self._runs_start(scope, runs_payload)
            except (StoreError, OutboundError, EngineError) as exc:
                # 修复已写回但重跑发起失败：报错必须同时说明两件事，不让用户以为改坏了。
                raise StoreError(
                    exc.code,
                    f"定位器修复已写回（{len(applied_fixes)} 处），但重跑发起失败：{exc.message}",
                ) from None
            item = started.get("item") if isinstance(started.get("item"), dict) else {}
            rerun = {
                "runId": str(item.get("id") or ""),
                "runCode": str(item.get("code") or ""),
                "status": str(item.get("status") or ""),
                "engine": str(item.get("engine") or runs_payload["engine"]),
                "nodeName": str(item.get("nodeName") or ""),
                "environmentName": str(item.get("environmentName") or ""),
                "total": item.get("total") if isinstance(item.get("total"), int) else None,
            }
        if not auto_fixable:
            message = "本次失败没有给出可自动修复的定位器（非定位漂移类问题）：用例保持不变，未重新发起执行。"
        elif not applied_fixes:
            message = "模型给出的定位器修正均未能写回：用例保持不变，未重新发起执行。"
        else:
            new_code = str((rerun or {}).get("runCode") or "")
            message = (
                f"已按模型结论写回 {len(applied_fixes)} 处定位器修正，并已按失败那次的执行配置"
                f"重建该用例的执行（新执行 {new_code or '已创建'}，待编排触发）。"
            )
        return {
            "ok": True,
            "diagnosis": diagnosis,
            "autoFixable": auto_fixable,
            "appliedFixes": applied_fixes,
            "fixWarnings": fix_warnings,
            "rerun": rerun,
            "message": message,
        }

    @_action("diagnose/prepare-repair")
    def _diagnose_prepare_repair(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """对话修复轮次的提示词准备（t-1220）：失败上下文 + 当前用例完整内容 → 修复提示词。

        失败上下文与 diagnose/prepare 同源（``_diagnose_failure_context``，第 2 轮起 runId 传
        上一轮重跑的新执行即可读到最新失败现场）；提示词按 build_repair_prompt 组装——明确
        允许并鼓励修改定位器 / 步骤参数 / 断言期望、增删步骤（保留原测试意图），输出结构化
        JSON。纯确定性代码、不做模型调用；history 为工具带来的前几轮摘要（渲染前再截断）。
        """
        ctx = self._diagnose_failure_context(scope, payload)
        case = self.store.get_case(scope.tenant, scope.project, ctx["caseId"])
        round_no = _bounded_int(payload.get("roundNo"), 0, 1000) or 1
        max_rounds = _bounded_int(payload.get("maxRounds"), 0, 100) or REPAIR_MAX_ROUNDS
        history = payload.get("history") if isinstance(payload.get("history"), list) else []
        bundle = build_repair_prompt(
            case=case,
            failure=ctx,
            round_no=round_no,
            max_rounds=max_rounds,
            history=history,
            language=_language(payload),
        )
        return {
            "systemPrompt": bundle["systemPrompt"],
            "prompt": bundle["prompt"],
            "sessionTitle": bundle["sessionTitle"],
            "runId": ctx["runId"],
            "runCode": ctx["runCode"],
            "caseId": ctx["caseId"],
            "caseCode": ctx["caseCode"],
            "caseName": ctx["caseName"],
            "stepId": ctx["stepId"],
            "stepNo": ctx["stepNo"],
            "engine": ctx["engine"],
            "nodeId": ctx["nodeId"],
            "environmentId": ctx["environmentId"],
            "versionId": ctx["versionId"],
            "headless": ctx["headless"],
        }

    @_action("diagnose/parse-repair")
    def _diagnose_parse_repair(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """对话修复第二步：解析模型修复方案（分析 + 修改后完整步骤数组 + 修改说明）。

        走 ``parse_repair_response``（与 parse-edit 同一白名单校验，解析失败报可读错误）；
        写回由对话工具经 cases/update 完成（不在本动作里写库）。对「新增 / 内容有变化」的
        步骤按 browser_engine 同一份名单标记删除 / 支付 / 提交类危险步骤（confirmDestructive
        护栏不变）：对话工具据此拦截自动重跑，用例不改、执行不发。
        """
        case = self.store.get_case(scope.tenant, scope.project, _require_id(payload, "caseId"))
        parsed = parse_repair_response(content=str(payload.get("content") or ""), original=case)
        changed_nos = [int(n) for n in parsed.get("changedStepNos") or []]
        steps = parsed.get("steps") if isinstance(parsed.get("steps"), list) else []
        destructive = destructive_steps_in([steps[no - 1] for no in changed_nos if 0 < no <= len(steps)])
        return {
            "analysis": parsed.get("analysis") or {},
            "changes": parsed.get("changes") or "",
            "steps": steps,
            "changed": parsed.get("changed") is True,
            "changedStepNos": changed_nos,
            "destructiveSteps": [
                {"stepNo": _bounded_int(d.get("no"), 0, 1000), "name": _text(d.get("name"))[:120]}
                for d in destructive
            ],
        }
    @_action("ai/prepare-locator")
    def _ai_prepare_locator(self, _scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        intent = _text(payload.get("intent"))
        if not intent:
            raise StoreError("invalid_input", "请描述要定位的元素意图。")
        return build_locator_prompt(
            intent=intent,
            dom_snapshot=str(payload.get("domSnapshot") or ""),
            url=_text(payload.get("url")),
            language=_language(payload),
        )

    @_action("ai/parse-locator")
    def _ai_parse_locator(self, _scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        return {"recommendation": parse_locator_response(str(payload.get("content") or ""))}

    @_action("ai/prepare-edit")
    def _ai_prepare_edit(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """AI 编辑既有用例的提示词准备：解析目标用例（ID 或编号）并组装编辑提示词。"""
        instruction = _text(payload.get("instruction"))
        if not instruction:
            raise StoreError("invalid_input", "请描述对用例的修改意图。")
        if len(instruction) > 4000:
            raise StoreError("invalid_input", "修改意图长度不能超过 4000 字符。")
        case = self._resolve_case_for_edit(scope, payload)
        return {
            **build_edit_prompt(case=case, instruction=instruction, language=_language(payload)),
            "caseId": str(case.get("id") or ""),
            "caseCode": str(case.get("code") or ""),
            "versionId": str(case.get("versionId") or ""),
        }

    def _resolve_case_for_edit(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """按 caseId 或 caseCode 精确解析目标用例（编号按项目唯一，跨版本可查）；两者皆缺报可读错误。"""
        case_id = _optional(payload, "caseId")
        case_code = _optional(payload, "caseCode")
        if case_id:
            return self.store.get_case(scope.tenant, scope.project, case_id)
        if case_code:
            wanted = case_code.strip().lower()
            page = 1
            while page <= _MAX_PAGE_SCAN_PAGES:
                batch = self.store.list_cases(scope.tenant, scope.project, keyword=case_code, page=page, page_size=200)
                for item in batch.get("items") or []:
                    if str(item.get("code") or "").strip().lower() == wanted:
                        return self.store.get_case(scope.tenant, scope.project, str(item.get("id") or ""))
                total = int(batch.get("total") or 0)
                if not batch.get("items") or page * 200 >= total:
                    break
                page += 1
            raise StoreError("not_found", f"未找到编号为 {case_code} 的 UI 用例，请确认编号（可在用例列表查看）。")
        raise StoreError("invalid_input", "请提供用例 ID（caseId）或编号（caseCode）。")

    @_action("ai/parse-edit")
    def _ai_parse_edit(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """严格校验模型给出的修改后用例，并对齐原用例产出 diff 摘要（模型输出按不可信数据处理）。"""
        original = self.store.get_case(scope.tenant, scope.project, _require_id(payload, "caseId"))
        # 元素库已下线：模型输出的 pageId / elementId 一律清空（解析器不再查元素库映射）。
        return parse_edit_response(
            content=str(payload.get("content") or ""),
            original=original,
        )

    @_action("ai/apply-edit")
    def _ai_apply_edit(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """AI 编辑结果落库：store.update_case 单一入口，保留用例 id / 编号与审计历史语义。"""
        case_id = _require_id(payload, "caseId")
        case = self.store.get_case(scope.tenant, scope.project, case_id)
        expected_version = _text(payload.get("expectedVersionId"))
        if expected_version and str(case.get("versionId") or "") != expected_version:
            # prepare 与 apply 之间用例版本归属发生变化（克隆 / 迁移）：拒绝写回，避免改错版本的用例。
            raise StoreError(
                "version_mismatch",
                "该用例已不在编辑时的项目版本中（可能被克隆或迁移），请重新发起修改。",
            )
        updates = payload.get("updates")
        if not isinstance(updates, dict) or not updates:
            raise StoreError("invalid_input", "缺少要写回的用例修改内容。")
        updated = self.store.update_case(
            scope.tenant,
            scope.project,
            case_id,
            updates,
            actor=scope.actor,
            language=_language(payload),
        )
        return {"item": updated}

    @_action("ai/prepare-goal")
    def _ai_prepare_goal(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """生成 whart-ui 执行目标的提示词准备（t-970）：解析目标用例并组装生成提示词。

        输入是「用例此刻的最新内容」（name / description / preconditions / steps），模型据此
        产出单段可执行的自然语言目标；instruction 为可选补充说明。与 prepare-edit 共用
        caseId / caseCode 解析（编号按项目唯一、跨版本可查）。t-1209 新增 draft 入参：对话工具
        wharttest__ui_goal_suggest 为「尚未保存的新用例」生成目标时，页面把编辑器当前内容
        （不可信数据）放进转交占位，工具认领后原样转来——此时不做任何落库，直接按草稿内容
        组装提示词（清洗口径与已存用例一致）。
        """
        instruction = _text(payload.get("instruction"))
        if len(instruction) > 4000:
            raise StoreError("invalid_input", "补充说明长度不能超过 4000 字符。")
        raw_draft = payload.get("draft")
        draft = raw_draft if isinstance(raw_draft, dict) else None
        if draft is not None and (_text(payload.get("caseId")) or _text(payload.get("caseCode"))):
            raise StoreError("invalid_input", "draft 与 caseId / caseCode 只能二选一提供。")
        if draft is not None:
            case = self._clean_draft_case(draft)
        else:
            case = self._resolve_case_for_edit(scope, payload)
        return {
            **build_goal_prompt(case=case, instruction=instruction, language=_language(payload)),
            "caseId": str(case.get("id") or ""),
            "caseCode": str(case.get("code") or ""),
            "versionId": str(case.get("versionId") or ""),
            "wasStale": bool(case.get("whartUiGoalStale")),
            "hadGoal": bool(str(case.get("whartUiGoal") or "").strip()),
        }

    @staticmethod
    def _clean_draft_case(raw: dict[str, Any]) -> dict[str, Any]:
        """清洗「未保存用例」的编辑器草稿（t-1209，按不可信数据清洗，不做任何落库）。

        字段清洗与 store 保存路径同口径（名称 200 / 描述与前置 2000 / 步骤值 500），步骤最多
        50 条；内容全空时报可读错误——没有可改写的内容就没有目标可生成。
        """
        steps_raw = raw.get("steps") if isinstance(raw.get("steps"), list) else []
        steps: list[dict[str, Any]] = []
        for item in steps_raw[:50]:
            if not isinstance(item, dict):
                continue
            steps.append(
                {
                    "name": _text(item.get("name"))[:200],
                    "action": _text(item.get("action"))[:40],
                    "value": _text(item.get("value"))[:500],
                    "expected": _text(item.get("expected"))[:500],
                    "disabled": _to_bool(item.get("disabled"), default=False),
                }
            )
        name = _text(raw.get("name"))[:200]
        description = _text(raw.get("description"))[:2000]
        preconditions = _text(raw.get("preconditions"))[:2000]
        if not name and not description and not preconditions and not steps:
            raise StoreError("invalid_input", "用例还没有内容：请先填写名称、描述或步骤再生成执行目标。")
        return {"name": name, "description": description, "preconditions": preconditions, "steps": steps}

    @_action("ai/parse-goal")
    def _ai_parse_goal(self, _scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """清洗模型输出的执行目标（t-1209 纯生成链路）：剥围栏 / 引号包装，不落库。

        与 ai/apply-goal 的解析同源（parse_goal_response + normalize_whart_ui_goal）；
        区别只在写库——目标文本由调用方回填页面转交占位，是否保存由用户在编辑器里完成。
        """
        return {"goal": normalize_whart_ui_goal(parse_goal_response(str(payload.get("content") or "")))}

    @_action("ai/apply-goal")
    def _ai_apply_goal(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """生成的执行目标落库（t-970）：清洗 + 非空 / 长度校验后写入 whart_ui_goal 并清 stale。

        走 store.update_case 单一入口；只带目标字段（不覆盖其它字段）。
        """
        case_id = _require_id(payload, "caseId")
        goal = normalize_whart_ui_goal(parse_goal_response(str(payload.get("goal") or "")))
        if not goal:
            raise StoreError("ai_output_invalid", "模型未生成有效的 whart-ui 执行目标，请重试。")
        case = self.store.get_case(scope.tenant, scope.project, case_id)
        expected_version = _text(payload.get("expectedVersionId"))
        if expected_version and str(case.get("versionId") or "") != expected_version:
            raise StoreError(
                "version_mismatch",
                "该用例已不在生成目标时的项目版本中（可能被克隆或迁移），请重新发起生成。",
            )
        updated = self.store.update_case(
            scope.tenant,
            scope.project,
            case_id,
            {"whartUiGoal": goal, "whartUiGoalStale": False},
            actor=scope.actor,
            language=_language(payload),
        )
        return {
            "goal": goal,
            "goalChars": len(goal),
            "caseId": str(updated.get("id") or case_id),
            "caseCode": str(updated.get("code") or ""),
            "staleCleared": bool(updated.get("whartUiGoalStale") is False),
        }

    # ---------- exports & library ----------

    def _resolve_script_targets(
        self, scope: _Scope, payload: dict[str, Any]
    ) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        suite_id = _optional(payload, "suiteId")
        if suite_id:
            suite = self.store.get_suite(scope.tenant, scope.project, suite_id)
            cases = [self.store.get_case(scope.tenant, scope.project, cid) for cid in suite.get("caseIds") or []]
            if not cases:
                raise StoreError("invalid_input", "该套件没有用例，无法导出脚本。")
            return cases, suite
        case_ids = _id_list(payload.get("caseIds") or payload.get("caseId"), "caseIds")
        if not case_ids:
            raise StoreError("invalid_input", "请选择要导出脚本的用例或套件。")
        return [self.store.get_case(scope.tenant, scope.project, cid) for cid in case_ids[:50]], None

    @_action("exports/script-preview")
    def _exports_script_preview(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        cases, suite = self._resolve_script_targets(scope, payload)
        # The generator needs the real variable values (WHTEST-959) to detect manually typed
        # credentials in step text and rewrite them to env-var reads; secret values never leave
        # the generator — only key names do.
        env = runtime_environment(self._resolve_env(scope, payload), payload)
        # 元素库已下线（t-1094）：导出器不再有元素库映射可查，步骤定位器一律来自用例自身。
        # 存量引用元素库（POM）的步骤不再静默降级成注释：脚本本体生成显式失败的 AssertionError，
        # 响应带 warnings 明示哪些步骤缺失了定位器（前端据此提示补齐后重新导出）。
        # upload 步骤同理：引用的基座文件缺失时脚本本体显式失败，响应的 warnings 列出缺失文件。
        available_uploads = self._available_upload_ids(cases)
        filename, code = generate_playwright_script(
            cases,
            environment=env,
            element_map={},
            suite=suite,
            available_upload_ids=available_uploads,
        )
        return {
            "filename": filename,
            "code": code,
            "caseCount": len(cases),
            "warnings": [
                *pom_export_warnings(cases, {}),
                *upload_export_warnings(cases, available_uploads),
            ],
        }

    @_action("exports/script-zip")
    def _exports_script_zip(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        cases, suite = self._resolve_script_targets(scope, payload)
        # Same contract as the preview (WHTEST-959).
        env = runtime_environment(self._resolve_env(scope, payload), payload)
        upload_contents, available_uploads = self._load_upload_contents(cases)
        zip_name, raw_zip = build_script_zip(
            cases,
            environment=env,
            element_map={},
            suite=suite,
            upload_contents=upload_contents,
            available_upload_ids=available_uploads,
        )
        if len(raw_zip) > MAX_EXPORT_BYTES:
            raise StoreError(
                "result_too_large",
                "导出脚本包过大（含上传文件），请减少单次导出的用例数量或改用更小的上传文件。",
            )
        return {
            **_base64_export(zip_name, "application/zip", raw_zip),
            "caseCount": len(cases),
            "warnings": [
                *pom_export_warnings(cases, {}),
                *upload_export_warnings(cases, available_uploads),
            ],
        }

    @_action("exports/cases")
    def _exports_cases(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        filters = {
            "project_version_id": _read_version(payload),
            "keyword": _optional(payload, "keyword"),
            "module": _optional(payload, "module"),
            # 层级筛选（t-1242）：树侧栏筛选态导出沿用同一「节点 + 全部子孙」口径。
            "module_id": _optional(payload, "moduleId"),
            "priority": _text(payload.get("priority")).upper() or None,
        }
        items: list[dict[str, Any]] = []
        total = 0
        page = 1
        while len(items) < MAX_EXPORT_ROWS:
            batch = self.store.list_cases(scope.tenant, scope.project, **filters, page=page, page_size=200)
            items.extend(batch["items"])
            total = int(batch["total"])
            if not batch["items"] or len(items) >= total:
                break
            page += 1
        lang = _language(payload)
        while True:
            content = build_cases_csv(items, language=lang).encode("utf-8")
            if len(content) <= MAX_EXPORT_BYTES or len(items) <= 1:
                break
            items = items[: max(1, len(items) * 7 // 10)]
        return {
            **_base64_export(f"ui-cases-{_stamp()}.csv", "text/csv; charset=utf-8", content),
            "truncated": len(items) < total,
            "exported": len(items),
            "total": total,
        }

    @_action("exports/run")
    def _exports_run(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """HTML 报告骨架：截图以 ``wht-shot:`` 占位符引用，由插件页面取回后填充并下载。

        骨架只有文本、受 T1 单帧预算约束；截图字节不再经这里回传（WHTEST-2238：旧实现整份
        报告的全部截图共用 340 KB 预算，超出即丢，于是「部分执行无截图」）。
        """
        run = self.store.get_run(scope.tenant, scope.project, _require_id(payload, "runId"))

        def _shot_meta(art_id: str) -> dict[str, Any] | None:
            # 只取元信息（体积 / 是否仍在）：占位符要带体积，页面据此决定嵌原图还是缩略图。
            try:
                return self.store.get_artifact_meta(scope.tenant, scope.project, art_id)
            except StoreError:
                return None

        report_html, exported, truncated = build_run_report(
            run,
            project_name=_text(payload.get("projectName")) or scope.project,
            version_name=_text(payload.get("versionName")) or run["versionId"],
            artifact_loader=_shot_meta,
            language=_language(payload),
        )
        return {
            **_base64_export(f"ui-report-{run['code']}.html", "text/html", report_html.encode("utf-8")),
            "exported": exported,
            "total": len(run.get("results") or []),
            "truncated": truncated,
        }

    @_action("library/clone-from-version")
    def _library_clone(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        to_version_id = _require_version(payload)
        return self.store.clone_from_version(
            scope.tenant,
            scope.project,
            from_version_id=_require_id(payload, "fromVersionId"),
            to_version_id=to_version_id,
            actor=scope.actor,
            from_version_name=_optional(payload, "fromVersionName"),
        )


def _reply(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    runtime = UiAutomationRuntime()
    capability_token: str | None = None
    host_rpc_enabled = False
    host_rpc_seq = 0

    def _host_rpc_call(rpc_method: str, rpc_params: dict[str, Any]) -> dict[str, Any]:
        """Send one reverse host RPC request (`host.files.get`) while an invoke is in flight.

        Mirrors the SDK worker's synchronous channel: the host is waiting for our invoke result
        and serializes calls, so only the matching response frame can arrive for this id.
        """
        nonlocal host_rpc_seq
        if not host_rpc_enabled:
            raise StoreError("host_files_unavailable", "当前宿主不支持基座文件服务（host.files）。")
        host_rpc_seq += 1
        frame_id = f"host-{os.getpid()}-{host_rpc_seq}"
        _reply(
            {
                "jsonrpc": "2.0",
                "id": frame_id,
                "method": rpc_method,
                "params": dict(rpc_params or {}),
            }
        )
        for _ in range(32):
            raw = sys.stdin.readline()
            if not raw:
                raise StoreError("host_files_unavailable", "宿主通道已关闭，无法读取上传步骤引用的文件。")
            text = raw.strip()
            if not text:
                continue
            try:
                message = json.loads(text)
            except json.JSONDecodeError:
                continue
            if not isinstance(message, dict) or message.get("id") != frame_id:
                continue
            error = message.get("error")
            if isinstance(error, dict):
                data = error.get("data") if isinstance(error.get("data"), dict) else {}
                raise StoreError(
                    str(data.get("code") or "host_rpc_error"),
                    str(error.get("message") or "宿主文件服务调用失败。"),
                )
            result = message.get("result")
            return dict(result) if isinstance(result, dict) else {}
        raise StoreError("host_rpc_error", "宿主未返回文件服务响应。")

    while True:
        raw_line = sys.stdin.readline()
        if not raw_line:
            break
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            _reply({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            continue

        req_id = req.get("id")
        method = str(req.get("method") or "")
        params: dict[str, Any] = req.get("params") or {}

        if method == "hello":
            proto = str(params.get("protocolVersion") or "wharttest.rpc/1")
            if proto not in ("wharttest.rpc/1", "wharttest.rpc/0"):
                _reply(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "status": "deny",
                            "pluginVersion": PLUGIN_VERSION,
                            "methods": [],
                            "pid": os.getpid(),
                            "reason": f"protocol_version_mismatch: {proto}",
                        },
                    }
                )
                continue
            capability_token = str(params.get("capabilityToken") or "") or None
            raw_host_caps = params.get("hostCapabilities")
            if not isinstance(raw_host_caps, (list, tuple)):
                raw_host_caps = params.get("host_capabilities")
            host_caps = (
                {str(item) for item in raw_host_caps}
                if isinstance(raw_host_caps, (list, tuple))
                else set()
            )
            host_rpc_enabled = "host.files" in host_caps
            runtime.set_host_rpc(_host_rpc_call if host_rpc_enabled else None)
            _reply(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "status": "accept",
                        "pluginVersion": PLUGIN_VERSION,
                        "methods": ["hello", "health", "invoke", "renew", "shutdown"],
                        "pid": os.getpid(),
                    },
                }
            )
        elif method in ("health", "ping"):
            _reply(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "ok": True,
                        "pid": os.getpid(),
                        "transport": "jsonrpc/stdio",
                        "protocolVersion": "wharttest.rpc/1",
                        "hasToken": capability_token is not None,
                    },
                }
            )
        elif method == "renew":
            new_token = params.get("capabilityToken") or params.get("capability_token")
            if isinstance(new_token, str) and new_token:
                capability_token = new_token
            _reply({"jsonrpc": "2.0", "id": req_id, "result": {"ok": True, "renewed": True}})
        elif method == "invoke":
            refreshed = params.get("capabilityToken") or params.get("capability_token")
            if isinstance(refreshed, str) and refreshed:
                capability_token = refreshed
            action = str(params.get("action") or "status")
            payload = params.get("payload") if isinstance(params.get("payload"), dict) else {}
            tenant = str(params.get("tenant") or "t-1")
            try:
                res = runtime.handle_invoke(action, payload, tenant=tenant)
                _reply({"jsonrpc": "2.0", "id": req_id, "result": res})
            except ValueError as exc:
                _reply({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": str(exc)}})
            except Exception as exc:  # noqa: BLE001
                print(
                    f"[ui-automation] unhandled invoke error ({type(exc).__name__}): {exc}",
                    file=sys.stderr,
                    flush=True,
                )
                _reply({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": "Worker internal error"}})
        elif method == "shutdown":
            _reply({"jsonrpc": "2.0", "id": req_id, "result": {"ok": True}})
            break
        else:
            _reply({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}})


if __name__ == "__main__":
    main()
