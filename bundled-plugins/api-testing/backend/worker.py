"""T1 JSON-RPC 2.0 stdio worker for the WHartTest API Testing plugin, built on the backend SDK.

The SDK owns the protocol loop (`PluginWorker`), host-context parsing (`HostContext`) and the
notification queue; this module keeps the plugin's action handlers, the run engine wiring and
the domain-aware frame fitter. Business failures are returned in the result as
``{ok: false, code, message, ...details}``; an unknown action raises so the protocol loop
answers -32601.
"""

from __future__ import annotations

import base64
import binascii
import copy
import json
import math
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin

from wharttest_plugin_sdk import (
    ActionContext,
    AiLimits,
    HostContext,
    HostFilesClient,
    HostNodeHttpClient,
    HostRpcError,
    NotificationQueue,
    PluginWorker,
)

import dataset
import dbquery
import scripts
from ai_prompts import (
    AiOutputError,
    build_apis_prompt,
    build_cases_prompt,
    masked_api_view,
)
from ai_prompts import (
    batch_size as ai_batch_size,
)
from executor import (
    DEBUG_BODY_CHARS,
    DEBUG_HOOK_BUDGET_MS,
    MAX_ASSERTIONS,
    MAX_DEBUG_REQUEST_CHARS,
    MAX_EXTRACTS,
    MAX_HOOK_LOG_ROWS,
    MAX_UPLOAD_FILE_BYTES,
    InvalidInput,
    LoadedFile,
    RunEngine,
    SendFn,
    _multipart_loaded_parts,
    apply_post_hooks,
    apply_pre_hooks,
    build_outcome,
    build_request,
    environment_variables,
    extract_previews,
    known_secrets,
    mask_hook_value,
    masked_environment,
    merge_unified_post,
    normalize_assertions,
    normalize_extracts,
    normalize_request,
    preview_request,
    redact_body,
    redact_text,
    render_template,
    request_secrets,
    run_sql_hook,
    script_request_info,
    script_secrets,
    sweep_secrets,
    template_request_secrets,
    template_variables,
)
from exports import build_openapi_export, build_run_report
from importers import MAX_FILE_BYTES as MAX_IMPORT_BYTES
from importers import parse_fetched, parse_import
from outbound import DEFAULT_TIMEOUT_SECONDS, OutboundError, PreparedRequest, mask_headers, send
from store import (
    CASE_CHANGE_FIELDS,
    CASE_CHANGE_STATES,
    DEFAULT_TOOL_PAGE_SIZE,
    MAX_CASE_CHANGE_FIELDS,
    MAX_CASE_CHANGE_NOTIFY,
    MAX_TOOL_PAGE_SIZE,
    RUN_FINAL_STATUSES,
    TEST_CASE_STATUSES,
    ApiTestingStore,
    StoreError,
)

PLUGIN_ID = "com.wharttest.api-testing"
PLUGIN_VERSION = "0.6.0"
# AI generation snapshots are reference data: oversized page inputs are clipped, not rejected.
_MAX_AI_CASE_PRECONDITIONS = 5000
_MAX_AI_CASE_STEPS = 30
_MAX_AI_STEP_TEXT = 500
_MAX_AI_API_DESCRIPTION = 4000
_MAX_AI_API_PARAMS = 30
_JOB_NOT_FOUND_MESSAGE = "生成任务不存在或已失效。"
# The host reads worker stdout through a 1 MiB line reader: one longer frame kills the worker.
MAX_FRAME_BYTES = 900_000
# Response body ceilings tried in order when a run detail does not fit into a single frame
# (a stored preview is at most 8 KB, so the first ceiling already cuts something).
_BODY_CAPS = (4096, 1024, 256, 0)
# Report detail levels: request / response bodies are given up before any result row is dropped.
_REPORT_BODY_CAPS = (4096, 1024, 256, 64, 0)
# runs/get hands out one page of results at a time (contract §9.3).
RESULT_PAGE_SIZE = 100
RESULT_PAGE_MAX = 200
# One batch execution serializes test item and scenario entries; beyond this the progress rewrites
# and the wall clock get out of hand — the page asks the user to split the selection (WHTEST-829).
MAX_RUN_ITEMS = 500
# AI 自测（ai/run-cases / ai/get-run）：宿主的 aiTools invoker 对一次工具调用只等 20 秒，
# 且 T1 client 的锁把页面轮询与工具调用串在同一条队上——任何「在动作里等待执行」的写法都会
# 占住唯一的服务通道，把排队方的预算吃光（并行轮询的后几个必然超时）。所以两个动作都零等待：
# run_cases 启动执行后立即返回 run id，get_run 只读当前状态与部分计数；等待发生在模型的两轮
# 之间（宿主 invoker 之外），worker 主循环全程可服务其它调用。
AI_TOOL_MAX_RUN_IDS = 10
# 一次自测最多带多少条（接口用例 + 场景用例之和）：生成回合的一批本来就小，这是防呆上限；
# 请求数预算仍由 _launch_run 的 MAX_RUN_ITEMS 把关。
AI_TOOL_MAX_TARGETS = 30
# 提取值旁路的内存缓存：落库的 extracts 预览对凭据形名字一律掩码（「原始值不持久化」是既有
# 不变量），而「登录拿 token → 写进环境变量」的自测流程需要模型拿到真实值——只在 worker
# 进程内按 run_id 短存（LRU + TTL），执行进程重启后 get_run 仍能从落库掩码里回变量名，
# 模型重跑登录用例即可恢复。
AI_TOOL_EXTRACTED_CACHE_RUNS = 64
AI_TOOL_EXTRACTED_TTL_SECONDS = 3600.0
AI_TOOL_EXTRACTED_MAX_VARS = 32
AI_TOOL_EXTRACTED_MAX_VALUE_CHARS = 500
# URL import follows at most three redirects; every hop is re-checked by the outbound guard.
MAX_IMPORT_REDIRECTS = 3
# Debug drafts travel back in one RPC frame when the API is selected again; keep them well below
# the 900 KB frame ceiling (the send path itself still accepts much larger one-off bodies).
MAX_DEBUG_DRAFT_CHARS = 256 * 1024
# One download may span several hops; the whole call must stay under the host's 60 s RPC timeout
# (each hop also pays up to 5 s of DNS resolution before its own budget starts).
IMPORT_TOTAL_BUDGET_SECONDS = 45.0
_IMPORT_DOCUMENT_ACCEPT = "application/json, application/yaml, text/yaml, text/plain;q=0.9, */*;q=0.8"
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_RUN_SUMMARY_KEYS = (
    "id",
    "code",
    "name",
    "status",
    "environmentId",
    "environmentName",
    "total",
    "passed",
    "failed",
    "error",
    "durationMs",
    "versionId",
    "createdAt",
    "finishedAt",
)
# debug/send answers these as a business error (the request itself was refused or malformed);
# every other send failure is a normal response with ``error`` set, because the request was fine.
_DEBUG_ERROR_CODES = frozenset(
    {"target_blocked", "target_not_allowed", "invalid_url", "request_error", "hook_failed"}
)
# A write tool refuses a save because the row already exists; the job lists these as ignored.
_REFUSAL_REASONS = frozenset(
    {"duplicate_scenario", "duplicate_item", "duplicate_name", "test_case_already_linked"}
)
_EMPTY_STATUS: dict[str, Any] = {
    "hasVersion": False,
    "versionScope": "all",
    "counts": {"apis": 0, "tests": 0, "scenarios": 0, "models": 0, "environments": 0, "runs": 0, "suites": 0},
    "lastRun": None,
    "defaultEnvironmentId": None,
    "activeRunId": None,
}


@dataclass(frozen=True)
class _Scope:
    tenant: str
    project: str
    actor: str
    # 项目出网白名单（WHTEST-826）：宿主注入的 _host.outboundTargets，只进守卫、不落库。
    # 元组默认空 = 白名单缺失 / 为空时守卫按全部拒绝处理（fail-closed）。
    outbound_targets: tuple[str, ...] = ()
    # 操作人 userId（_host.userId）：只进通知事件的 actorId，展示名仍在 actor。
    actor_id: str = ""
    # 宿主按 environmentId 解析好的项目环境（全局合并 + 数据库账号密码已解出）：
    # 只给执行引擎用，绝不回给页面。
    environment: dict[str, Any] | None = None
    # 服务端 AI 任务的回合坐标（_host.aiJob = { jobId, batchIndex }）：只有宿主的任务 runner
    # 会在它驱动的回合里注入。写工具据此把新建的条目记到任务与批次上；任务已结束则拒绝写入。
    ai_job: dict[str, Any] | None = None
    # 模型侧预算（_host.aiLimits）：并发提示与提示词字符预算；宿主没给时用本插件的设计值。
    ai_limits: AiLimits | None = None
    # 环境测试账号（_host.environmentTestAccounts，docs/PROJECT-CONFIG.md §15）：AI 任务 runner
    # 对声明 environment:read 的项目级插件注入，只进生成提示词的测试账号段，不落库。
    environment_test_accounts: tuple[Mapping[str, Any], ...] = ()
    # 环境摘要（_host.environmentSummaries，describe_environments_for_ai 的脱敏视图）：宿主在
    # 声明 environment:read 的项目级插件的插件 AI 回合里注入，只进 ai/get-environment 读工具，
    # 不落库、不进执行引擎（执行环境仍走按 environmentId 解析注入的 _host.environment）。
    environment_summaries: tuple[Mapping[str, Any], ...] = ()
    # 基座统一文件服务客户端（reverse RPC `host.files.*`）：只在宿主握手广告 host.files 时可用，
    # 旧宿主 / 直调测试为 None，文件读取回退插件自己的 api_files 表。
    files: HostFilesClient | None = None
    # 执行节点代发 HTTP 客户端（reverse RPC `host.node.httpRequest`）：宿主广告 host.node.http 时可用。
    node_http: HostNodeHttpClient | None = None
    # 宿主按 node:read 解析的节点信息（仅公开档案，不含凭据）。
    execution_node: dict[str, Any] | None = None
    execution_nodes: tuple[dict[str, Any], ...] = ()


@dataclass
class _ActiveRun:
    cancel: threading.Event
    thread: threading.Thread | None = None


@dataclass
class _NodeRunState:
    tenant_id: str
    project_id: str
    run_id: str
    node_id: str
    actor_id: str
    outbound_targets: tuple[str, ...]
    environment: dict[str, Any] | None
    prefetched_files: dict[str, LoadedFile]
    plan: list[tuple[str, dict[str, Any] | None, dict[str, Any] | None]]
    stop_on_fail: bool
    insecure: bool
    secrets: list[str]
    failure: str | None
    cancel: threading.Event
    cursor: int = 0
    seq: int = 0
    stopped: bool = False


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


def _average(part: int, whole: int) -> float:
    """Payload value of the per-API case average: a count, not a percentage, rounded to two decimals.

    A zero denominator (no APIs yet) averages to 0 — an empty project has no average to show.
    """
    if whole <= 0:
        return 0
    return round(part / whole, 2)


#: Every metric declared under ``overview.metrics`` in the manifest, id → payload builder over the counts of
#: ``store.quality_metrics``. The manifest and this table are pinned against each other by a drift test.
#: 目录按《质量指标》清单收口为 8 条（接口自动化 §12–19）：执行通过率是「通过 ÷ 已执行（通过 + 失败 +
#: 错误，跳过不计）」，与 #22 UI 自动化同一口径。
_OVERVIEW_METRICS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "apis-total": lambda m: {"format": "number", "value": int(m["apis"]), "total": None},
    "api-cases-single-total": lambda m: {"format": "number", "value": int(m["testItems"]), "total": None},
    "api-cases-per-api": lambda m: {
        "format": "number",
        "value": _average(int(m["testItems"]), int(m["apis"])),
        "total": None,
    },
    "api-single-case-coverage": lambda m: {
        "format": "number",
        **_ratio(int(m["apisCovered"]), int(m["apis"])),
    },
    "api-cases-scenario-total": lambda m: {"format": "number", "value": int(m["scenarios"]), "total": None},
    # The denominator (the functional-case total) belongs to the Test Cases plugin: only the numerator
    # (automated API cases = test items + scenarios) is answered here, the host divides
    # (manifest ``denominator``).
    "api-automation-coverage": lambda m: {
        "format": "number",
        "value": int(m["testItems"]) + int(m["scenarios"]),
        "total": None,
    },
    "api-single-run-pass-rate": lambda m: {
        "format": "number",
        **_ratio(int(m["itemRun"]["passed"]), int(m["itemRun"]["executed"])),
    },
    "api-scenario-run-pass-rate": lambda m: {
        "format": "number",
        **_ratio(int(m["scenarioRun"]["passed"]), int(m["scenarioRun"]["executed"])),
    },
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
    language = _text(payload.get("language")).lower()
    return language if language in ("zh", "en") else "zh"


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


def _require_id(payload: dict[str, Any], label: str) -> str:
    value = _text(payload.get(label))
    if not value:
        raise StoreError("invalid_input", f"缺少参数 {label}。")
    return value


def _read_version(payload: dict[str, Any]) -> str | None:
    """Version filter of a read action: the given version, unless ``allVersions`` is set."""
    if _to_bool(payload.get("allVersions")):
        return None
    return _optional(payload, "projectVersionId")


def _debug_draft_request(raw: Any) -> dict[str, Any]:
    """Normalize one debug draft. An unfinished draft may still have an empty path."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise InvalidInput("调试参数必须是对象。")
    path = str(raw.get("path") or "").strip()
    normalized = normalize_request(
        {**raw, "path": path or "http://draft.invalid/", "method": raw.get("method") or "GET"},
        max_chars=MAX_DEBUG_DRAFT_CHARS,
        # 草稿是输入的中间态：SQL 钩子打到一半（? 和参数数量对不上）也要能自动保存（WHTEST-1716）。
        lenient_hooks=True,
    )
    # 与 debug/send 的 normalize_request 同一口径：路径最多 4096，草稿里不能显示得比实际发送更长。
    normalized["path"] = path[:4096]
    return normalized


def _debug_draft_assertions(raw: Any) -> list[dict[str, str]]:
    """Lenient draft copy of the debug panel's assertions: unfinished rows are kept, bounded."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise InvalidInput("断言 assertions 必须是数组。")
    out: list[dict[str, str]] = []
    for item in raw[:MAX_ASSERTIONS]:
        if not isinstance(item, dict):
            continue
        value = item.get("value")
        out.append(
            {
                "id": str(item.get("id") or "").strip()[:64],
                "source": str(item.get("source") or "status").strip()[:20],
                "property": str(item.get("property") or "")[:500],
                "operator": str(item.get("operator") or "eq").strip()[:40],
                "value": "" if value is None else str(value)[:2000],
            }
        )
    return out


def _debug_draft_extracts(raw: Any) -> list[dict[str, str]]:
    """Lenient draft copy of the debug panel's extracts: unfinished rows are kept, bounded."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise InvalidInput("变量提取 extracts 必须是数组。")
    out: list[dict[str, str]] = []
    for item in raw[:MAX_EXTRACTS]:
        if not isinstance(item, dict):
            continue
        out.append(
            {
                "variable": str(item.get("variable") or "")[:64],
                "source": str(item.get("source") or "json").strip()[:20],
                "property": str(item.get("property") or "")[:500],
            }
        )
    return out


def _require_version(payload: dict[str, Any]) -> str:
    version_id = _text(payload.get("projectVersionId"))
    if not version_id:
        raise StoreError("version_required", "请先在顶栏选择或创建项目版本")
    return version_id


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
        number = default if value is None or value == "" else int(value)
    except (TypeError, ValueError):
        number = default
    return max(0, min(maximum, number))


def _page_response(run: dict[str, Any], page: list[dict[str, Any]], offset: int, total: int) -> dict[str, Any]:
    return {
        "item": {**run, "results": page},
        "resultsTotal": total,
        "resultsTruncated": offset > 0 or offset + len(page) < total,
        "nextResultOffset": offset + len(page) if offset + len(page) < total else None,
    }


def _base64_export(filename: str, mime_type: str, content: bytes) -> dict[str, str]:
    return {
        "filename": filename,
        "mimeType": mime_type,
        "contentBase64": base64.b64encode(content).decode("ascii"),
    }


# ---------- AI generation inputs ----------


def _ai_concurrency(scope: _Scope) -> int:
    """Model concurrency hint for the runner's batch pool (platform default 8, clamp 1-1024)."""
    limits = scope.ai_limits
    return limits.concurrency_or(8) if limits is not None else 8


def _ai_max_prompt_chars(scope: _Scope) -> int | None:
    """The host's prompt budget for one call; absent / invalid means "use the design budget"."""
    limits = scope.ai_limits
    return limits.max_prompt_chars if limits is not None else None


def _ai_test_accounts(scope: _Scope) -> list[dict[str, Any]]:
    """Host-injected environment test accounts (docs/PROJECT-CONFIG.md §15) for the generation prompt.

    只在服务端声明了 ``environment:read`` 的项目级插件、且由 AI 任务 runner 注入时出现
    （``_host.environmentTestAccounts``）；直接调用与伪造的 `_host` 在宿主侧已剥离，这里只做形状收窄。
    """
    return [item for item in scope.environment_test_accounts if isinstance(item, dict)]


def _ai_driver_id(payload: dict[str, Any]) -> str:
    driver = _text(payload.get("driverId"))[:64]
    if not driver:
        raise StoreError("invalid_input", "缺少执行器标识。")
    return driver


def _ai_optional_driver_id(payload: dict[str, Any]) -> str:
    """Like `_ai_driver_id` but empty is allowed (page create / resume / cancel / discard)."""
    return _text(payload.get("driverId"))[:64]


def _ai_job_id(payload: dict[str, Any]) -> str:
    job_id = _text(payload.get("jobId"))
    if not job_id or len(job_id) > 64:
        raise StoreError("invalid_input", "缺少有效的生成任务 ID。")
    return job_id


def _ai_batch_index(payload: dict[str, Any]) -> int:
    index = _bounded_int(payload.get("batchIndex"), -1, 10**6)
    if index < 0:
        raise StoreError("invalid_input", "缺少有效的批次序号。")
    return index


def _ai_case_input(raw: Any) -> dict[str, Any]:
    """Normalize one test-case snapshot handed over by the page (reference data, clipped)."""
    if not isinstance(raw, dict):
        raise StoreError("invalid_input", "测试用例快照必须是对象。")
    case_id = _text(raw.get("id"))
    if (
        not case_id
        or len(case_id) > 128
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in case_id)
    ):
        raise StoreError("invalid_input", "测试用例 ID 不合法。")
    title = _text(raw.get("title"))
    if not title:
        raise StoreError("invalid_input", "测试用例标题不能为空。")
    priority = _text(raw.get("priority")).upper()
    status = _text(raw.get("status")).lower()
    steps: list[dict[str, str]] = []
    for step in raw.get("steps") or []:
        if not isinstance(step, dict):
            continue
        action = _text(step.get("action"))[:_MAX_AI_STEP_TEXT]
        expected = _text(step.get("expected"))[:_MAX_AI_STEP_TEXT]
        if action or expected:
            steps.append({"action": action, "expected": expected})
        if len(steps) >= _MAX_AI_CASE_STEPS:
            break
    return {
        "id": case_id,
        "code": _text(raw.get("code"))[:64],
        "title": title[:200],
        "module": _text(raw.get("module"))[:100],
        "priority": priority if priority in ("P0", "P1", "P2") else "P1",
        "status": status if status in ("draft", "pending", "approved", "rejected") else "draft",
        "preconditions": _text(raw.get("preconditions"))[:_MAX_AI_CASE_PRECONDITIONS],
        "steps": steps,
        "versionId": _text(raw.get("versionId"))[:64],
    }


def _ai_api_snapshot(api: dict[str, Any]) -> dict[str, Any]:
    """What the prompt / apply needs from one API definition (stable across later edits)."""
    return {
        "id": str(api.get("id") or ""),
        "code": str(api.get("code") or ""),
        "name": str(api.get("name") or ""),
        "method": str(api.get("method") or ""),
        "path": str(api.get("path") or ""),
        "module": str(api.get("module") or ""),
        "summary": str(api.get("summary") or ""),
        "description": str(api.get("description") or "")[:_MAX_AI_API_DESCRIPTION],
        "params": [p for p in api.get("params") or [] if isinstance(p, dict)][:_MAX_AI_API_PARAMS],
        "bodyExample": api.get("bodyExample"),
        "contentType": api.get("contentType"),
        "bodyFields": [f for f in api.get("bodyFields") or [] if isinstance(f, dict)][:20],
    }


def _ai_job_view_with_concurrency(job: dict[str, Any], scope: _Scope) -> dict[str, Any]:
    return {**job, "concurrency": _ai_concurrency(scope)}


def _ai_job_summary(job: dict[str, Any], scope: _Scope) -> dict[str, Any]:
    """Summary returned by parse / failure responses: no row lists or input lists again."""
    return {
        **{
            key: value
            for key, value in job.items()
            # The counts in `progress` stay; the lists of created / refused rows do not.
            if key not in ("items", "created", "rejected", "cases", "apis")
        },
        "concurrency": _ai_concurrency(scope),
    }


def _ai_chat_title(mode: str, codes: list[str], language: str) -> str:
    """AI-conversation title for one generation call (the runner records every call)."""
    is_en = language == "en"
    head = "API test generation" if is_en else "接口测试生成"
    shown = [code for code in codes if code]
    if shown:
        joined = ", ".join(shown[:3]) if is_en else "、".join(shown[:3])
        if len(shown) > 3:
            joined += f" +{len(shown) - 3}"
        return f"{head} · {joined}"
    return head


# ---------- linked test-case change notifications ----------


def _case_changes_input(raw: Any) -> list[dict[str, Any]]:
    """`changes` of links/notify-case-change: 1–200 `{id, change, fields?, code?, title?, …}`.

    The whole batch is validated before anything is marked, so a malformed entry never leaves
    half of it applied. A repeated id keeps its last entry (the latest notification wins). The
    snapshot fields only refresh a snapshot that is clipped the same way, so they are clipped too
    instead of being rejected; a `deleted` case has nothing left to refresh.
    """
    if not isinstance(raw, list) or not raw:
        raise StoreError("invalid_input", "缺少用例变更列表。")
    if len(raw) > MAX_CASE_CHANGE_NOTIFY:
        raise StoreError(
            "invalid_input", f"一次最多通知 {MAX_CASE_CHANGE_NOTIFY} 条用例的变更。"
        )
    changes: dict[str, dict[str, Any]] = {}
    for item in raw:
        if not isinstance(item, dict):
            raise StoreError("invalid_input", "用例变更条目必须是对象。")
        case_id = _text(item.get("id"))
        if (
            not case_id
            or len(case_id) > 128
            or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in case_id)
        ):
            raise StoreError("invalid_input", "测试用例 ID 不合法。")
        state = _text(item.get("change")).lower()
        if state not in CASE_CHANGE_STATES:
            raise StoreError("invalid_input", "用例变更类型必须是 deleted / changed。")
        fields: list[str] = []
        raw_fields = item.get("fields")
        for field in raw_fields if isinstance(raw_fields, list) else []:
            name = _text(field)
            # Only the provider's public field names are kept: they are shown to the user as-is.
            if name in CASE_CHANGE_FIELDS and name not in fields:
                fields.append(name)
            if len(fields) >= MAX_CASE_CHANGE_FIELDS:
                break
        priority = _text(item.get("priority")).upper()
        status = _text(item.get("status")).lower()
        changes[case_id] = {
            "id": case_id,
            "change": state,
            "fields": fields,
            "code": _text(item.get("code"))[:64],
            "title": _text(item.get("title"))[:200],
            "module": _text(item.get("module"))[:100],
            "priority": priority if priority in ("P0", "P1", "P2") else "",
            "status": status if status in TEST_CASE_STATUSES else "",
        }
    return list(changes.values())


def _ai_job_from_host(host: HostContext) -> dict[str, Any] | None:
    """`_host.aiJob` = `{ jobId, batchIndex }`: the server-driven turn this call belongs to.

    Only the host's job runner injects it; the SDK already fails closed on a malformed or
    incomplete object (``ai_job`` is then ``None``), so an ordinary page save is never misfiled
    into a task.
    """
    job = host.ai_job
    if job is None:
        return None
    return {"jobId": job.job_id, "batchIndex": job.batch_index}


def _case_tool_view(test_case: dict[str, Any] | None) -> dict[str, Any] | None:
    """The linked case of a row as a read tool shows it: what identifies it, nothing more."""
    if not isinstance(test_case, dict):
        return None
    return {
        "id": test_case.get("id"),
        "code": test_case.get("code", ""),
        "title": test_case.get("title", ""),
        "status": test_case.get("status", ""),
    }


# ---------- environment summaries (ai/get-environment) ----------
# _host.environmentSummaries 只出现在插件 AI 回合的工具调用里（宿主对声明 environment:read 的
# 项目级插件注入 describe_environments_for_ai 的脱敏视图）。宿主注入的已无请求头值 / 函数内容 /
# 数据库账号密码，worker 端仍按不可信数据收口一次：只留本工具用到的键、逐字段限长、条数封顶。
_MAX_ENVIRONMENT_SUMMARIES = 20
_MAX_ENV_SUMMARY_FIELD_CHARS = 256
_MAX_ENV_SUMMARY_ENTRIES = 60
_ENV_SUMMARY_ACCOUNT_KEYS = ("account", "password", "role")


def _env_summary_entries(raw: Any, keys: tuple[str, ...]) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        entry = {key: _text(item.get(key))[:_MAX_ENV_SUMMARY_FIELD_CHARS] for key in keys}
        if any(entry.values()):
            entries.append(entry)
        if len(entries) >= _MAX_ENV_SUMMARY_ENTRIES:
            break
    return entries


def narrow_environment_summaries(raw: Any) -> tuple[dict[str, Any], ...]:
    """Narrow the host-injected AI environment summaries to the keys this tool hands out.

    测试账号是环境里有意明文的低敏感测试凭据（生成登录 / 权限类用例的测试数据），保留
    {account, password, role}；请求头与函数只留名称，数据库只留密钥引用名与取值键名。
    """
    if not isinstance(raw, list):
        return ()
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict) or not _text(item.get("id")):
            continue
        database = item.get("database")
        view_database: dict[str, Any] | None = None
        if isinstance(database, dict):
            view_database = {
                "secretName": _text(database.get("secretName"))[:_MAX_ENV_SUMMARY_FIELD_CHARS],
                "usernameKey": _text(database.get("usernameKey"))[:80] or "username",
                "passwordKey": _text(database.get("passwordKey"))[:80] or "password",
                "hasSecret": bool(database.get("hasSecret")),
            }
        out.append(
            {
                "id": _text(item.get("id"))[:_MAX_ENV_SUMMARY_FIELD_CHARS],
                "name": _text(item.get("name"))[:_MAX_ENV_SUMMARY_FIELD_CHARS],
                "baseUrl": _text(item.get("baseUrl"))[:_MAX_ENV_SUMMARY_FIELD_CHARS],
                "isDefault": bool(item.get("isDefault")),
                "variables": _env_summary_entries(item.get("variables"), ("key", "value")),
                # 项目级全局变量（运行时合并规则：全局打底、环境同名覆盖）——模型判断
                # {{name}} 有没有来源 / 写到哪一层需要两层同时可见。
                "globalVariables": _env_summary_entries(item.get("globalVariables"), ("key", "value")),
                "headerNames": [
                    _text(name)[:_MAX_ENV_SUMMARY_FIELD_CHARS]
                    for name in item.get("headerNames") or []
                    if isinstance(name, str) and _text(name)
                ][:_MAX_ENV_SUMMARY_ENTRIES],
                "functionNames": [
                    _text(name)[:_MAX_ENV_SUMMARY_FIELD_CHARS]
                    for name in item.get("functionNames") or []
                    if isinstance(name, str) and _text(name)
                ][:_MAX_ENV_SUMMARY_ENTRIES],
                "database": view_database,
                "testAccounts": _env_summary_entries(item.get("testAccounts"), _ENV_SUMMARY_ACCOUNT_KEYS),
            }
        )
        if len(out) >= _MAX_ENVIRONMENT_SUMMARIES:
            break
    return tuple(out)


# ---------- frame guard ----------


def _frame_size(res: dict[str, Any]) -> int:
    return len(json.dumps(res, ensure_ascii=False).encode("utf-8"))


def _trim_bodies(node: Any, cap: int) -> None:
    """Cut every response body preview in a result tree down to ``cap`` characters (in place)."""
    if not isinstance(node, dict):
        return
    response = node.get("response")
    if isinstance(response, dict) and isinstance(response.get("body"), str):
        body = response["body"]
        if len(body) > cap:
            response["body"] = body[:cap]
            response["truncated"] = True
    for step in node.get("steps") or []:
        _trim_bodies(step, cap)


def _clip_item(entry: Any, text_cap: int, body_cap: int) -> Any:
    if not isinstance(entry, dict):
        return entry
    clipped = dict(entry)
    for key, limit in (("description", text_cap), ("bodyExample", body_cap), ("body", body_cap)):
        value = clipped.get(key)
        if isinstance(value, str) and len(value) > limit:
            clipped[key] = value[:limit]
    return clipped


# Top-level lists of records an action may return next to ``item``. ``removedFromScenarios``
# must degrade in-frame too (WHTEST-1786): the delete has already committed when the reply is
# framed, so an oversized name list may never fail the whole call.
_FIT_LIST_KEYS = ("items", "removedFromScenarios", "created")
# What a degraded ``created`` row keeps: it is already persisted, so its identity must survive.
_CREATED_ROW_KEYS = ("id", "code", "name", "apiId", "versionId")


def _fit_frame(res: dict[str, Any]) -> dict[str, Any]:
    """Hard budget for one reply: the host kills the worker on a frame above 1 MiB.

    Producers budget their own payload (paging, previews, exports); whatever still overflows is
    degraded here instead of failing, and the reply says so with ``truncated`` / ``returned``.
    """
    framed = {"ok": True, **res}

    def fits(candidate: dict[str, Any]) -> bool:
        return _frame_size(candidate) <= MAX_FRAME_BYTES

    if fits(framed):
        return framed
    item = framed.get("item")
    if isinstance(item, dict) and isinstance(item.get("results"), list):
        for cap in _BODY_CAPS:
            trimmed = {
                **framed,
                "item": {**item, "results": copy.deepcopy(item["results"])},
                "truncated": True,  # response previews were cut below what is stored
            }
            for result in trimmed["item"]["results"]:
                _trim_bodies(result, cap)
            if fits(trimmed):
                return trimmed
    for key in _FIT_LIST_KEYS:
        entries = framed.get(key)
        if not isinstance(entries, list) or not entries:
            continue
        base = framed
        if key == "created":
            # Every created row is already persisted and has to stay reported: thin them first.
            slim = [_slim_created(entry) for entry in entries]
            base = {**framed, key: slim, "slim": True}
            if fits(base):
                return base
        else:
            for text_cap, body_cap in ((2000, 4000), (200, 500)):
                clipped = [_clip_item(entry, text_cap, body_cap) for entry in entries]
                candidate = {**framed, key: clipped}
                if clipped != entries:
                    candidate["truncated"] = True  # long texts were cut, no row was lost
                if fits(candidate):
                    return candidate
            base = {**framed, key: clipped}
        # Still too large: hand out the leading rows that fit and say how many are missing.
        kept = list(base[key])
        while kept:
            trimmed = {
                **base,
                key: kept,
                "truncated": True,
                "returned": len(kept),
                f"{key}Total": len(entries),
            }
            if fits(trimmed):
                return trimmed
            del kept[len(kept) // 2 :]
        if key == "created":
            # Not even one row fits, yet they are all persisted: report the count instead of
            # failing, otherwise the page would show an error and invite a retry that saves twice.
            return {**base, key: [], "truncated": True, "returned": 0, f"{key}Total": len(entries)}
    raise StoreError("result_too_large", "返回数据超过单次响应上限，请缩小筛选范围或分批操作。")


def _slim_created(row: Any) -> Any:
    if not isinstance(row, dict):
        return row
    return {key: row[key] for key in _CREATED_ROW_KEYS if key in row}


def _failed_response(message: str) -> dict[str, Any]:
    return {
        "statusCode": None,
        "statusText": "",
        "durationMs": 0,
        "size": 0,
        "headers": {},
        "body": "",
        "truncated": False,
        "error": message,
    }


class ApiTestingRuntime:
    """Action dispatcher binding the store, importers, exporter and the run engine."""

    def __init__(
        self,
        store: ApiTestingStore | None = None,
        *,
        sender: SendFn = send,
        notifications: NotificationQueue | None = None,
    ) -> None:
        self.store = store or ApiTestingStore()
        self._sender = sender
        self._engine = RunEngine(self.store, sender=sender, extracted_sink=self._record_extracted)
        self._active: dict[str, _ActiveRun] = {}
        self._node_runs: dict[str, _NodeRunState] = {}
        self._active_lock = threading.Lock()
        # run_id → (最后更新时刻, {变量名: 原始提取值})；由 RunEngine 的 extracted_sink 喂入。
        self._extracted: dict[str, tuple[float, dict[str, str]]] = {}
        self._extracted_lock = threading.Lock()
        self._notifications = (
            notifications if notifications is not None else NotificationQueue()
        )
        self.store.recover_interrupted_runs()

    @property
    def notifications(self) -> NotificationQueue:
        return self._notifications

    @staticmethod
    def _scope_for(
        payload: dict[str, Any],
        host: HostContext,
        files: HostFilesClient | None = None,
        node_http: HostNodeHttpClient | None = None,
    ) -> _Scope:
        """Build the handler scope from the SDK-parsed host context.

        With an injected ``_host`` the identity comes from the host only. Without one (direct
        tool calls, unit tests) the display name and environment fall back to payload fields,
        and the outbound whitelist stays empty — fail-closed.
        """
        if host.has_host:
            actor = host.actor_name or "admin"
            actor_id = host.user_id
            environment = dict(host.environment) if host.environment else None
        else:
            # Direct invocation (e.g., AgentScope aiTools or unit test)
            actor = str(payload.get("actor") or "agent").strip() or "agent"
            actor_id = ""
            raw_environment = payload.get("environment")
            environment = raw_environment if isinstance(raw_environment, dict) else None
        raw_node = host.raw.get("executionNode") if isinstance(host.raw, Mapping) else None
        exec_node = dict(raw_node) if isinstance(raw_node, Mapping) else None
        raw_nodes = host.raw.get("executionNodes") if isinstance(host.raw, Mapping) else None
        exec_nodes = (
            tuple(dict(n) for n in raw_nodes if isinstance(n, Mapping))
            if isinstance(raw_nodes, (list, tuple))
            else ()
        )
        return _Scope(
            host.tenant_id,
            host.project_id,
            actor,
            host.outbound_targets,
            actor_id,
            environment,
            _ai_job_from_host(host),
            host.ai_limits,
            (host.raw.get("environmentTestAccounts") if isinstance(host.raw, Mapping) else ()) or (),
            narrow_environment_summaries(host.raw.get("environmentSummaries")),
            files,
            node_http,
            exec_node,
            exec_nodes,
        )

    def handle_invoke(
        self,
        action: str,
        payload: dict[str, Any],
        *,
        tenant: str = "t-1",
        host: HostContext | None = None,
        host_files: HostFilesClient | None = None,
        host_node_http: HostNodeHttpClient | None = None,
    ) -> dict[str, Any]:
        norm = action.strip().strip("/").lower()
        host_context = (
            host if host is not None else HostContext.from_payload(payload, default_tenant=tenant)
        )
        try:
            # Server-driven runner recovery: unfinished jobs of one tenant (or all tenants when
            # the control plane asks for the startup sweep). Internal action: not in the
            # manifest's actionPermissions, so an HTTP caller needs plugin.manage.
            if norm == "ai/job-list-pending":
                return {
                    "ok": True,
                    "jobs": self.store.list_pending_generation_jobs(
                        tenant_id=None if _to_bool(payload.get("allTenants")) else host_context.tenant_id
                    ),
                }
            scope = self._scope_for(payload, host_context, host_files, host_node_http)
            if not scope.project:
                if norm == "status":
                    # Liveness probe: without a project there is simply nothing to count.
                    return {"ok": True, **_EMPTY_STATUS}
                return {"ok": False, "code": "project_required", "message": "缺少有效的项目上下文。"}
            handler = _HANDLERS.get(norm)
            if handler is None:
                raise ValueError(f"Unknown action: {action}")
            return _fit_frame(handler(self, scope, payload))
        except (StoreError, OutboundError, InvalidInput, AiOutputError) as exc:
            # `details` (the row that made a write tool refuse a save) is what an agent reads to
            # fix its call; only the store sets it.
            return {
                "ok": False,
                "code": exc.code,
                "message": exc.message,
                **(getattr(exc, "details", None) or {}),
            }

    # ---------- shared helpers ----------

    def _environment_for(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any] | None:
        """优先用宿主按 ``environmentId`` 注入的项目环境；没注入时回退到插件旧库（升级前的环境）。"""
        environment = scope.environment
        requested = _text(payload.get("environmentId"))
        if environment is not None:
            if requested and str(environment.get("id") or "") != requested:
                raise StoreError("environment_unavailable", "所选环境不可用，请在项目环境里重新选择。")
            return environment
        if requested:
            return self.store.get_environment(scope.tenant, scope.project, requested, reveal=True)
        return self.store.default_environment(scope.tenant, scope.project, reveal=True)

    def _selected_environment(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        environment = self._environment_for(scope, payload)
        if environment is None:
            raise StoreError("invalid_input", "请先选择一个执行环境。")
        return environment

    @staticmethod
    def _file_from_host(scope: _Scope, file_id: str) -> LoadedFile | None:
        """Read one file from the base file service during an in-flight worker action."""
        if scope.files is None or not file_id:
            return None
        try:
            loaded = scope.files.get_bytes(file_id)
        except HostRpcError as exc:
            if exc.code == "file_not_found":
                return None
            raise StoreError("file_load_failed", "读取上传文件失败，请稍后重试。") from exc
        if loaded is None:
            return None
        meta, raw = loaded
        return LoadedFile(
            filename=str(meta.get("filename") or "file"),
            content_type=str(meta.get("contentType") or "application/octet-stream"),
            content=bytes(raw),
        )

    def _file_loader(self, scope: _Scope):
        cache: dict[str, LoadedFile | None] = {}

        def load(file_id: str) -> LoadedFile | None:
            key = str(file_id or "").strip()
            if not key:
                return None
            if key in cache:
                return cache[key]
            loaded = self._file_from_host(scope, key)
            if loaded is None:
                loaded = self.store.load_file(scope.tenant, scope.project, key)
            cache[key] = loaded
            return loaded

        return load

    @staticmethod
    def _collect_file_ids(value: Any, out: set[str]) -> None:
        """Every ``fileId`` under ``value``.

        A stored multipart request keeps its parts as a JSON string inside ``body``: walking
        dicts and lists alone never saw those file ids, so a run could not read a file the page
        had uploaded to the base file service and answered "文件…不存在或已被删除" (debug/send
        loads its files through ``_file_loader`` and was not affected).
        """
        if isinstance(value, dict):
            for key, val in value.items():
                if key == "fileId" and isinstance(val, str) and val.strip():
                    out.add(val.strip())
                elif (
                    key == "body"
                    and isinstance(val, str)
                    and str(value.get("bodyType") or "").strip().lower() == "multipart"
                ):
                    for part in _multipart_loaded_parts(val):
                        ApiTestingRuntime._collect_file_ids(part, out)
                elif isinstance(val, (dict, list)):
                    ApiTestingRuntime._collect_file_ids(val, out)
        elif isinstance(value, list):
            for entry in value:
                ApiTestingRuntime._collect_file_ids(entry, out)

    def _prefetch_run_files(
        self,
        scope: _Scope,
        items: Mapping[str, Mapping[str, Any]],
        scenarios: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, LoadedFile]:
        """Every base file the run may read, fetched now (reverse host RPC is only serviceable
        while this invoke is waiting on the worker, so the background run thread reads the
        snapshot this returns instead of calling back into the host — see ``_launch_run``).

        ``items`` / ``scenarios`` are the rows the launch already loaded. A scenario step may
        point at an item outside the run's own list; those are looked up in one batch.
        """
        if scope.files is None:
            return {}
        step_items: set[str] = set()
        for scenario in scenarios.values():
            for step in scenario.get("steps") or []:
                step_item = str(step.get("itemId") or "").strip() if isinstance(step, dict) else ""
                if step_item:
                    step_items.add(step_item)
        requests: list[Any] = [item.get("request") for item in items.values()]
        outside = step_items - items.keys()
        if outside:
            others = self.store.find_test_items(scope.tenant, scope.project, sorted(outside))
            requests.extend(item.get("request") for item in others.values())
        for scenario in scenarios.values():
            requests.extend(
                step.get("request")
                for step in scenario.get("steps") or []
                if isinstance(step, dict)
            )
        ids: set[str] = set()
        for request in requests:
            self._collect_file_ids(request, ids)
        prefetched: dict[str, LoadedFile] = {}
        for file_id in ids:
            loaded = self._file_from_host(scope, file_id)
            if loaded is not None:
                prefetched[file_id] = loaded
        return prefetched

    def _run_thread(
        self,
        tenant_id: str,
        project_id: str,
        run_id: str,
        cancel: threading.Event,
        outbound_targets: tuple[str, ...] = (),
        actor_id: str = "",
        environment: dict[str, Any] | None = None,
        prefetched_files: dict[str, LoadedFile] | None = None,
    ) -> None:
        try:
            self._engine.execute(
                tenant_id,
                project_id,
                run_id,
                cancel.is_set,
                allowed_targets=outbound_targets,
                environment=environment,
                prefetched_files=prefetched_files,
            )
        finally:
            with self._active_lock:
                self._active.pop(run_id, None)
            # 引擎保证返回时 run 已落在终态（异常也会落 failed），此刻计数已是最终值；
            # 上报失败只记 stderr，绝不让执行线程挂掉。
            self._notify_run_finished(tenant_id, project_id, run_id, actor_id=actor_id)

    def _notify_run_finished(self, tenant: str, project: str, run_id: str, actor_id: str = "") -> None:
        """批量执行收尾后往通知队列放一条 run.finished（docs/NOTIFICATIONS.md §11）。

        cancelled 是用户自己点的取消，不通知；任何异常都吞在本地，只写一行 stderr。
        """
        try:
            run = self.store.get_run(tenant, project, run_id)
            if run["status"] not in ("done", "failed"):
                return
            # runs/start 对 name 没有长度上限，而契约对 targetName > 500 硬拒（整条事件被丢，
            # 发起人静默收不到）；宿主接入闸本来也只保留 120 字符，worker 侧先对齐（WHTEST-930）。
            target_name = str(run.get("name") or run.get("code") or run_id)[:120]
            self._notifications.put(
                {
                    "event": "run.finished",
                    "instanceKey": f"run:{run_id}",
                    "projectId": project,
                    "actorId": actor_id,
                    "targetId": run_id,
                    "targetName": target_name,
                    # 深链参数交给页面打开这次执行（runs/get 按 id 取）：传 id 而不是编号，
                    # 页面不必先翻列表把编号换成 id。
                    "linkQuery": f"?runId={run_id}",
                    "facts": {
                        "status": str(run["status"]),
                        "total": str(int(run.get("total") or 0)),
                        "passed": str(int(run.get("passed") or 0)),
                        "failed": str(int(run.get("failed") or 0)),
                    },
                }
            )
        except Exception as exc:  # noqa: BLE001 - 通知只是旁路，失败不能影响执行线程
            print(
                f"[api-testing] notify run.finished failed ({type(exc).__name__}): {exc}",
                file=sys.stderr,
                flush=True,
            )

    def _reap_stale_run(self, scope: _Scope) -> None:
        """Refuse a second concurrent run; an "active" run no thread owns belongs to a dead worker."""
        run_id = self.store.active_run_id(scope.tenant, scope.project)
        if run_id is None:
            return
        with self._active_lock:
            alive = run_id in self._active
        if alive:
            raise StoreError("run_in_progress", "当前项目已有一个执行正在进行，请等它结束或先取消。")
        self.store.finish_run(
            scope.tenant,
            scope.project,
            run_id,
            status="failed",
            error_message="执行线程已不存在，执行被中断",
        )
        # 死进程留下的 run 已当场收尾，这里同样要给宿主一条事件；发起人的 userId 无从得知，留空。
        self._notify_run_finished(scope.tenant, scope.project, run_id)

    # ---------- status ----------

    @_action("status")
    def _status(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        # hasVersion says whether a version is selected; versionScope says what the counts cover.
        version_id = _optional(payload, "projectVersionId")
        scope_version = _read_version(payload)
        return {
            "hasVersion": bool(version_id),
            "versionScope": "version" if scope_version else "all",
            **self.store.get_status(scope.tenant, scope.project, project_version_id=scope_version),
        }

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

    # ---------- 旧环境数据（升级兼容，页面不再提供管理入口） ----------
    # 环境已上移到项目配置；这些 action 只让升级前建的插件环境仍然可读 / 可执行，
    # 新页面只经 host.project.environments 读项目环境选项。

    @_action("environments/list")
    def _environments_list(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        return {"items": self.store.list_environments(scope.tenant, scope.project)}

    @_action("environments/get")
    def _environments_get(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        env_id = _require_id(payload, "id")
        return {"item": self.store.get_environment(scope.tenant, scope.project, env_id)}

    @_action("environments/create")
    def _environments_create(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        return {"item": self.store.create_environment(scope.tenant, scope.project, payload)}

    @_action("environments/update")
    def _environments_update(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        env_id = _require_id(payload, "id")
        return {"item": self.store.update_environment(scope.tenant, scope.project, env_id, payload)}

    @_action("environments/delete")
    def _environments_delete(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        self.store.delete_environment(scope.tenant, scope.project, _require_id(payload, "id"))
        return {}

    @_action("environments/set-default")
    def _environments_set_default(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        env_id = _require_id(payload, "id")
        return {"item": self.store.set_default_environment(scope.tenant, scope.project, env_id)}

    @_action("nodes/list")
    def _nodes_list(self, scope: _Scope, _payload: dict[str, Any]) -> dict[str, Any]:
        """Return visible execution nodes injected by the host (`listExecutionNodes: true`)."""
        return {"items": list(scope.execution_nodes)}

    # ---------- APIs ----------

    @_action("apis/list")
    def _apis_list(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        page, size = _page(payload)
        return self.store.list_apis(
            scope.tenant,
            scope.project,
            project_version_id=_read_version(payload),
            keyword=_optional(payload, "keyword"),
            match_cases=_to_bool(payload.get("matchCases")),
            method=_text(payload.get("method")).upper() or None,
            module=_optional(payload, "module"),
            page=page,
            page_size=size,
            # 树的全量取数：忽略分页一次拿整棵（上限 MAX_LIST_ALL）。
            list_all=_to_bool(payload.get("all")),
        )

    @_action("apis/get")
    def _apis_get(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        return {"item": self.store.get_api(scope.tenant, scope.project, _require_id(payload, "id"))}

    @_action("apis/import-preview")
    def _apis_import_preview(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        version_id = _optional(payload, "projectVersionId")
        existing = (
            self.store.existing_api_keys(scope.tenant, scope.project, version_id) if version_id else None
        )
        existing_models = (
            self.store.existing_model_names(scope.tenant, scope.project, version_id)
            if version_id
            else None
        )
        return parse_import(
            _text(payload.get("name")) or "import",
            payload.get("contentBase64"),
            existing=existing,
            existing_models=existing_models,
        )

    def _fetch_import_document(
        self, scope: _Scope, url: str, *, insecure_skip_verify: bool = False
    ) -> tuple[str, bytes]:
        """Download an API document for URL import through the same outbound guard as sends.

        Redirects are followed (at most ``MAX_IMPORT_REDIRECTS``) but each hop is validated again
        by ``send`` — the first hop's allowance does not extend to wherever it points. A cut-off
        body is refused instead of parsed: half a document must not become half an import.
        """
        current = url
        deadline = time.monotonic() + IMPORT_TOTAL_BUDGET_SECONDS
        for _ in range(MAX_IMPORT_REDIRECTS + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0.5:
                raise StoreError("timeout", "下载接口文档超时，请检查地址后重试。")
            response = self._sender(
                PreparedRequest("GET", current, headers=[("Accept", _IMPORT_DOCUMENT_ACCEPT)]),
                allowed_targets=scope.outbound_targets,
                insecure_skip_verify=insecure_skip_verify,
                max_response_bytes=MAX_IMPORT_BYTES,
                with_raw_body=True,
                timeout=min(DEFAULT_TIMEOUT_SECONDS, remaining),
            )
            status = int(response.get("statusCode") or 0)
            if status in _REDIRECT_STATUSES:
                location = next(
                    (
                        str(value or "").strip()
                        for name, value in (response.get("headers") or {}).items()
                        if str(name).lower() == "location"
                    ),
                    "",
                )
                if not location:
                    raise StoreError("fetch_failed", "下载接口文档失败：目标的重定向缺少跳转地址。")
                current = urljoin(current, location)
                continue
            if not 200 <= status < 300:
                raise StoreError("fetch_failed", f"下载接口文档失败：目标返回 HTTP {status}。")
            # A read that stopped early carries its own reason (connection cut short, read
            # timeout, transport failure); a body we stopped reading at the size ceiling has
            # none. Both must be refused: half a document must not become half an import.
            reason = str(response.get("error") or "").strip()
            if reason:
                raise StoreError("fetch_failed", f"下载接口文档失败：{reason}")
            if response.get("truncated"):
                raise StoreError(
                    "fetch_failed",
                    "下载接口文档失败：响应内容不完整或超过 20 MB，请确认地址后重试。",
                )
            raw = response.get("bodyBytes")
            if not isinstance(raw, (bytes, bytearray)):
                # A custom sender may not offer the raw bytes; the decoded text is the fallback.
                raw = str(response.get("body") or "").encode("utf-8", errors="replace")
            if not raw:
                raise StoreError("fetch_failed", "下载接口文档失败：目标返回了空内容。")
            return current, bytes(raw)
        raise StoreError("fetch_failed", "下载接口文档失败：重定向次数过多。")

    @_action("apis/import-preview-url")
    def _apis_import_preview_url(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        url = _text(payload.get("url"))
        if not url:
            raise StoreError("invalid_input", "请输入 Swagger / OpenAPI 文档地址。")
        final_url, raw = self._fetch_import_document(
            scope, url, insecure_skip_verify=_to_bool(payload.get("insecureSkipVerify"))
        )
        version_id = _optional(payload, "projectVersionId")
        existing = (
            self.store.existing_api_keys(scope.tenant, scope.project, version_id) if version_id else None
        )
        existing_models = (
            self.store.existing_model_names(scope.tenant, scope.project, version_id)
            if version_id
            else None
        )
        return parse_fetched(final_url, raw, existing=existing, existing_models=existing_models)

    @_action("apis/apply-import")
    def _apis_apply_import(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        # 同一次导入的模型先落库（models/apply-import 返回 idByName），接口落库带上它：
        # 字段行的 ``ref``（定义名）据此换成 modelId，引用闭环在导入这一次操作里建起来。
        model_id_by_name: dict[str, str] | None = None
        raw_map = payload.get("modelIdByName")
        if isinstance(raw_map, dict) and raw_map:
            model_id_by_name = {
                str(name)[:200]: str(mid)[:64]
                for name, mid in raw_map.items()
                if str(name or "").strip() and str(mid or "").strip()
            } or None
        return self.store.apply_import(
            scope.tenant,
            scope.project,
            _require_version(payload),
            source_name=_text(payload.get("sourceName")) or "import",
            items=payload.get("items"),
            source_ref=_optional(payload, "sourceRef"),
            update_existing=_to_bool(payload.get("updateExisting")),
            model_id_by_name=model_id_by_name,
        )

    @_action("apis/create")
    def _apis_create(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        version_id = _require_version(payload)
        return {"item": self.store.create_api(scope.tenant, scope.project, version_id, payload)}

    # Actions that address a record by id look it up within the project only: they work from the
    # "all versions" view too, so they must not demand the page's current version.
    @_action("apis/update")
    def _apis_update(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        api_id = _require_id(payload, "id")
        return {"item": self.store.update_api(scope.tenant, scope.project, api_id, payload)}

    # 接口状态手动标记（待测试 / 已测试）：update_api 不带 status，编辑定义不会顺带改状态。
    @_action("apis/set-status")
    def _apis_set_status(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        api_id = _require_id(payload, "id")
        status = payload.get("status")
        return {"item": self.store.set_api_status(scope.tenant, scope.project, api_id, status)}

    @_action("apis/delete")
    def _apis_delete(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        # 批量形态随既有动作走（清单的 actionPermissions 有 64 条上限，不再为批量操作另开动作）。
        if payload.get("ids") is not None:
            ids = _id_list(payload.get("ids"), "接口")
            if not ids:
                raise StoreError("invalid_input", "请选择要删除的接口。")
            return self.store.delete_apis(scope.tenant, scope.project, ids)
        # 接口名下的接口用例随接口一并删除；removedFromScenarios 告诉页面哪些场景被摘了步骤。
        return self.store.delete_api(scope.tenant, scope.project, _require_id(payload, "id"))

    # ---------- API directories ----------

    @_action("modules/create")
    def _modules_create(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        version_id = _require_version(payload)
        return self.store.create_module(
            scope.tenant, scope.project, version_id, payload.get("name")
        )

    @_action("modules/rename")
    def _modules_rename(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        return self.store.rename_module(
            scope.tenant, scope.project, payload.get("from"), payload.get("to")
        )

    @_action("modules/delete")
    def _modules_delete(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        # 删目录级联：目录子树里的接口与其名下接口用例一并删除（与单个删接口同一级联语义），
        # 场景步骤同步摘除并在响应里点名被动的场景。级联范围必须显式声明（WHTEST-1843）：
        # projectVersionId 只删该版本的同名子树（其它版本同名目录不受影响，跨版本绑定的用例
        # 仍随接口删除），allVersions 删全项目；两者都不带直接拒绝，绝不静默按全项目删。
        version_id = _read_version(payload)
        if version_id is None and not _to_bool(payload.get("allVersions")):
            raise StoreError("invalid_input", "删除目录必须声明范围：projectVersionId 或 allVersions。")
        return self.store.delete_module(scope.tenant, scope.project, payload.get("name"), version_id=version_id)

    # ---------- data models ----------

    @_action("models/list")
    def _models_list(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        page, size = _page(payload)
        return self.store.list_data_models(
            scope.tenant,
            scope.project,
            project_version_id=_read_version(payload),
            keyword=_optional(payload, "keyword"),
            page=page,
            page_size=size,
            sort_by=_optional(payload, "sortBy"),
            sort_dir=_optional(payload, "sortDir"),
        )

    @_action("models/get")
    def _models_get(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        return {"item": self.store.get_data_model(scope.tenant, scope.project, _require_id(payload, "id"))}

    @_action("models/update")
    def _models_update(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        # 编辑（WHTEST-2402）：改名称 / 说明、整体替换字段表，按 id 寻址、版本不变——
        # 接口侧引用按 modelId 走，改名与改字段都跟着生效，不做 model_in_use 拦截。
        return {
            "item": self.store.update_data_model(
                scope.tenant, scope.project, _require_id(payload, "id"), payload
            )
        }

    @_action("models/expand")
    def _models_expand(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        # 文档视图 / 示例生成的按需展开：按 id 批量取同版本引用的模型（含字段表），
        # 缺失的 id 不在返回的映射里，前端按「引用已失效」降级而不是整页报错。
        version_id = _require_version(payload)
        items = self.store.get_models_by_ids(
            scope.tenant, scope.project, version_id, payload.get("ids")
        )
        return {"models": {str(item["id"]): item for item in items}}

    @_action("models/apply-import")
    def _models_apply_import(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        # 与 apis/apply-import 同一契约：同名模型按 updateExisting 决定更新还是跳过。
        return self.store.apply_import_models(
            scope.tenant,
            scope.project,
            _require_version(payload),
            models=payload.get("models"),
            update_existing=_to_bool(payload.get("updateExisting")),
        )

    @_action("models/delete")
    def _models_delete(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        self.store.delete_data_model(scope.tenant, scope.project, _require_id(payload, "id"))
        return {}

    # ---------- test items ----------

    @_action("tests/list")
    def _tests_list(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        page, size = _page(payload)
        return self.store.list_test_items(
            scope.tenant,
            scope.project,
            project_version_id=_read_version(payload),
            keyword=_optional(payload, "keyword"),
            module=_optional(payload, "module"),
            linked=_text(payload.get("linked")).lower() or None,
            api_id=_optional(payload, "apiId"),
            # unbound 按互通契约保留（只增不改；页面已不再使用）：旧消费方仍可过滤存量未绑定行。
            unbound=_to_bool(payload.get("unbound")),
            page=page,
            page_size=size,
            # 树的全量取数：一个接口名下的用例一次拿完（上限 MAX_LIST_ALL）。
            list_all=_to_bool(payload.get("all")),
        )

    @_action("tests/get")
    def _tests_get(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        item_id = _require_id(payload, "id")
        return {"item": self.store.get_test_item(scope.tenant, scope.project, item_id)}

    @_action("tests/linked-case-ids")
    def _tests_linked_case_ids(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        return {"ids": self.store.linked_case_ids(scope.tenant, scope.project)}

    @_action("tests/create")
    def _tests_create(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        version_id = _require_version(payload)
        item = self.store.create_test_item(
            scope.tenant, scope.project, version_id, payload, actor=scope.actor
        )
        return {"item": item}

    @_action("tests/update")
    def _tests_update(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        item_id = _require_id(payload, "id")
        return {"item": self.store.update_test_item(scope.tenant, scope.project, item_id, payload)}

    @_action("tests/delete")
    def _tests_delete(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        if payload.get("ids") is not None:
            ids = _id_list(payload.get("ids"), "接口用例")
            if not ids:
                raise StoreError("invalid_input", "请选择要删除的接口用例。")
            return self.store.delete_test_items(scope.tenant, scope.project, ids)
        # The scenarios the item was removed from are reported so the page can tell the user.
        removed = self.store.delete_test_item(
            scope.tenant, scope.project, _require_id(payload, "id")
        )
        return {"removedFromScenarios": removed}

    @_action("tests/unlink")
    def _tests_unlink(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        item_id = _require_id(payload, "id")
        return {"item": self.store.unlink_test_item(scope.tenant, scope.project, item_id)}

    # ---------- scenarios ----------

    @_action("scenarios/list")
    def _scenarios_list(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        page, size = _page(payload)
        return self.store.list_scenarios(
            scope.tenant,
            scope.project,
            project_version_id=_read_version(payload),
            keyword=_optional(payload, "keyword"),
            page=page,
            page_size=size,
            sort_by=_optional(payload, "sortBy"),
            sort_dir=_optional(payload, "sortDir"),
        )

    @_action("scenarios/get")
    def _scenarios_get(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        scenario_id = _require_id(payload, "id")
        return {"item": self.store.get_scenario(scope.tenant, scope.project, scenario_id)}

    @_action("scenarios/parse-dataset")
    def _scenarios_parse_dataset(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """Parse an uploaded CSV into ``{filename, columns, rows}`` (nothing is stored here)."""
        filename = _text(payload.get("filename")) or "dataset.csv"
        content_base64 = payload.get("contentBase64")
        if not isinstance(content_base64, str) or not content_base64.strip():
            raise StoreError("invalid_input", "缺少 CSV 文件内容。")
        if len(content_base64) > (dataset.MAX_DATASET_FILE_BYTES // 3 + 1) * 4 + 16:
            raise StoreError("file_too_large", "CSV 文件不能超过 1 MB。")
        try:
            raw = base64.b64decode(content_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise StoreError("invalid_input", "文件内容不是合法的 base64 编码。") from exc
        if len(raw) > dataset.MAX_DATASET_FILE_BYTES:
            raise StoreError("file_too_large", "CSV 文件不能超过 1 MB。")
        try:
            parsed = dataset.parse_csv_bytes(filename, raw)
        except dataset.DatasetError as exc:
            raise StoreError("parse_failed", exc.message) from exc
        return {"dataset": parsed}

    @_action("scenarios/create")
    def _scenarios_create(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        version_id = _require_version(payload)
        item = self.store.create_scenario(scope.tenant, scope.project, version_id, payload)
        return {"item": item}

    @_action("scenarios/update")
    def _scenarios_update(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        scenario_id = _require_id(payload, "id")
        return {
            "item": self.store.update_scenario(
                scope.tenant, scope.project, scenario_id, payload
            )
        }

    @_action("scenarios/delete")
    def _scenarios_delete(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        if payload.get("ids") is not None:
            ids = _id_list(payload.get("ids"), "场景用例")
            if not ids:
                raise StoreError("invalid_input", "请选择要删除的场景用例。")
            return self.store.delete_scenarios(scope.tenant, scope.project, ids)
        self.store.delete_scenario(scope.tenant, scope.project, _require_id(payload, "id"))
        return {}

    @_action("scenarios/unlink")
    def _scenarios_unlink(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        scenario_id = _require_id(payload, "id")
        return {"item": self.store.unlink_scenario(scope.tenant, scope.project, scenario_id)}

    # ---------- linked test cases: change notifications (Test Cases → this plugin) ----------

    @_action("links/notify-case-change")
    def _links_notify_case_change(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """The Test Cases plugin reports deleted / changed cases (export `case_links.notify_change@1`).

        Addressed by case id across every version of the project: a case lives in its own plugin
        and version, and the links follow it wherever it was linked. The actor of the notification
        (who changed the case) is remembered on the mark for the page to show.
        """
        return {
            "changes": self.store.notify_case_changes(
                scope.tenant,
                scope.project,
                _case_changes_input(payload.get("changes")),
                actor=scope.actor,
            )
        }

    # ---------- runs ----------

    @_action("runs/list")
    def _runs_list(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        page, size = _page(payload)
        return self.store.list_runs(
            scope.tenant,
            scope.project,
            project_version_id=_read_version(payload),
            page=page,
            page_size=size,
            sort_by=_optional(payload, "sortBy"),
            sort_dir=_optional(payload, "sortDir"),
        )

    @_action("runs/get")
    def _runs_get(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        run = self.store.get_run(scope.tenant, scope.project, _require_id(payload, "id"))
        return self._run_page_response(scope, run, payload)

    def _run_page_response(
        self, scope: _Scope, run: dict[str, Any], payload: dict[str, Any]
    ) -> dict[str, Any]:
        """``runs/get`` shape: the run plus one page of results and the paging markers.

        Results are read page-by-page from the run_results table (WHTEST-832): no read path
        loads every result of a run just to hand out one page. When a single page still exceeds
        the frame budget it is halved; a lone oversized result falls back to ``_fit_frame``'s
        body trimming with ``truncated`` set — raising here would skip that graceful degradation
        and turn a readable detail page into an error (WHTEST-859).
        """
        offset = _bounded_int(payload.get("resultOffset"), 0, 10**9)
        limit = max(1, _bounded_int(payload.get("resultLimit"), RESULT_PAGE_SIZE, RESULT_PAGE_MAX))
        page, total, counts = self.store.get_run_results_page(
            scope.tenant, scope.project, run["id"], offset=offset, limit=limit
        )
        # Counters travel with the page (same transaction): the summary row and the results can
        # never disagree mid-run (WHTEST-832 follow-up — a two-transaction read returned
        # passed=0 next to a page that already had results).
        run = {**run, "passed": counts["passed"], "failed": counts["failed"], "error": counts["error"]}
        response = _page_response(run, page, offset, total)
        while len(page) > 1 and _frame_size({"ok": True, **response}) > MAX_FRAME_BYTES:
            page = page[: len(page) // 2]
            response = _page_response(run, page, offset, total)
        return response

    def _launch_run(
        self,
        scope: _Scope,
        *,
        version_id: str,
        name: str,
        item_ids: list[str],
        scenario_ids: list[str],
        environment_id: str = "",
        suite_id: str = "",
        suite_name: str = "",
        stop_on_fail: bool = False,
        node_id: str = "",
    ) -> dict[str, Any]:
        """批量执行的共享管道（runs/start 与 suites/run 同一口径）：单跑互斥、请求数
        预算、环境解析、建 run、后台线程（或节点编排）。返回 runs/start 形状的摘要。"""
        if not item_ids and not scenario_ids:
            raise StoreError("invalid_input", "请至少选择一个接口用例或场景用例。")
        clean_node_id = str(node_id or "").strip()
        if clean_node_id:
            self._require_online_execution_node(scope, clean_node_id)
        self._reap_stale_run(scope)
        # The budget counts REQUESTS, not entries: a scenario runs one request per step, so a
        # handful of 100-step scenarios would otherwise serialize 25k requests behind the
        # one-run-per-project lock and blow the results storage past its frame budget
        # (WHTEST-833, bounds the write side of WHTEST-829). Checked first — before the
        # environment and the per-item lookups — so oversized batches fail fast.
        total_requests = len(item_ids)
        total_iterations = len(item_ids)
        # Scenarios and items are each loaded in ONE store session, and the file prefetch below
        # reuses those rows. A lookup per id opens a SQLite connection per id; on the network
        # volume a deployment keeps its plugin data on that adds up to seconds before this call
        # has answered anything (WHTEST-2555).
        scenarios = self.store.find_scenarios(scope.tenant, scope.project, scenario_ids)
        for scenario_id in scenario_ids:
            scenario = scenarios.get(scenario_id)
            if scenario is None:
                # 内部 id 不回显（WHTEST-2359 同口径）；场景多半在别处被删，提示刷新。
                raise StoreError("not_found", "场景用例不存在或已被删除，请刷新后重试。")
            dataset = scenario.get("dataset")
            rows = dataset.get("rows") if isinstance(dataset, dict) else None
            iterations = len(rows) if isinstance(rows, list) and rows else 1
            total_iterations += iterations
            steps = scenario.get("steps") or []
            if steps:
                # 预算按会发请求的步骤计（case 引用与 api 副本各一次，wait 不算）；
                # 停用的步骤不会发请求，不计入（WHTEST-1976）；CSV 数据驱动按行数放大。
                per_iteration = sum(
                    1
                    for step in steps
                    if isinstance(step, dict)
                    and step.get("type") in ("case", "api")
                    and step.get("enabled", True)
                )
            else:
                per_iteration = len(scenario.get("itemIds") or [])
            total_requests += per_iteration * iterations
        if total_requests > MAX_RUN_ITEMS or total_iterations > MAX_RUN_ITEMS:
            raise StoreError(
                "invalid_input",
                f"一次最多执行 {MAX_RUN_ITEMS} 条请求 / 数据行（当前 {total_requests} 条请求、"
                f"{total_iterations} 条结果，场景数据按 CSV 行数 × 步骤数计），请分批执行。",
            )
        environment = self._selected_environment(scope, {"environmentId": environment_id})
        # 跳过 TLS 证书校验由环境配置统一管理（项目配置 › 环境）：宿主注入的环境已带
        # insecureSkipVerify；旧库回退路径读插件自己的 environments 表，同一字段。
        items = self.store.find_test_items(scope.tenant, scope.project, item_ids)
        if any(item_id not in items for item_id in item_ids):
            # 同上：内部 id 不回显（WHTEST-2359 同口径）。
            raise StoreError("not_found", "接口用例不存在或已被删除，请刷新后重试。")
        run = self.store.create_run(
            scope.tenant,
            scope.project,
            version_id,
            name=name,
            environment_id=str(environment["id"]),
            environment_name=str(environment.get("name") or ""),
            item_ids=item_ids,
            scenario_ids=scenario_ids,
            actor=scope.actor,
            suite_id=suite_id,
            suite_name=suite_name,
            stop_on_fail=stop_on_fail,
            planned_total=total_iterations,
        )
        # The host serializes calls per plugin: executing on this thread would block every poll.
        # The outbound whitelist is captured once, from the starting call's _host: the guard
        # judges the whole run by the policy in force when it started (WHTEST-826).
        cancel = threading.Event()
        # Reverse host RPC is only serviceable while this invoke is waiting on the worker:
        # prefetch every referenced base file here so the background run thread never calls
        # back into the host (it reads the in-memory snapshot in RunEngine).
        prefetched_files = self._prefetch_run_files(scope, items, scenarios)
        if clean_node_id:
            run_scope = run.get("scope") or {}
            plan = self._engine.build_plan(
                scope.tenant,
                scope.project,
                run_scope,
                items=items,
                scenarios=scenarios,
            )
            self.store.mark_run_running(scope.tenant, scope.project, run["id"])
            failure = None if environment else "执行环境不存在或已被删除"
            node_state = _NodeRunState(
                tenant_id=scope.tenant,
                project_id=scope.project,
                run_id=str(run["id"]),
                node_id=clean_node_id,
                actor_id=scope.actor_id,
                outbound_targets=scope.outbound_targets,
                environment=environment,
                prefetched_files=prefetched_files,
                plan=plan,
                stop_on_fail=bool(run_scope.get("stopOnFail")),
                insecure=bool(environment and environment.get("insecureSkipVerify")),
                secrets=known_secrets(environment),
                failure=failure,
                cancel=cancel,
            )
            with self._active_lock:
                self._active[run["id"]] = _ActiveRun(cancel, None)
                self._node_runs[run["id"]] = node_state
            summary = {key: run[key] for key in _RUN_SUMMARY_KEYS}
            summary["status"] = "running"
            summary["nodeId"] = clean_node_id
            summary["executionMode"] = "node"
            return {
                "item": summary,
                "executionMode": "node",
                "runId": str(run["id"]),
                "nodeId": clean_node_id,
            }
        thread = threading.Thread(
            target=self._run_thread,
            args=(
                scope.tenant,
                scope.project,
                run["id"],
                cancel,
                scope.outbound_targets,
                scope.actor_id,
                environment,
                prefetched_files,
            ),
            name=f"api-testing-run-{run['code']}",
            daemon=True,
        )
        with self._active_lock:
            self._active[run["id"]] = _ActiveRun(cancel, thread)
        thread.start()
        return {"item": {key: run[key] for key in _RUN_SUMMARY_KEYS}}

    @staticmethod
    def _require_online_execution_node(scope: _Scope, _node_id: str) -> None:
        if scope.execution_node is None:
            raise StoreError("node_not_found", "目标执行节点不存在或无权访问。")
        if str(scope.execution_node.get("status") or "").strip().lower() != "online":
            raise StoreError("node_offline", "目标执行节点当前不在线，请先启动节点连接。")

    @_action("runs/node-step")
    def _runs_node_step(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """Host-orchestrated single step for a node-mode API batch run."""
        run_id = _require_id(payload, "runId")
        with self._active_lock:
            state = self._node_runs.get(run_id)
        if state is None:
            return {"ok": True, "done": True, "status": "done"}
        if state.tenant_id != scope.tenant or state.project_id != scope.project:
            raise StoreError("not_found", "执行记录不存在。")

        def load_file(file_id: str) -> LoadedFile | None:
            cached = state.prefetched_files.get(file_id)
            if cached is not None:
                return cached
            return self.store.load_file(state.tenant_id, state.project_id, file_id)

        if state.cursor < len(state.plan):
            kind, entry, iteration = state.plan[state.cursor]
            state.cursor += 1
            state.seq += 1
            if scope.node_http is not None:
                active_sender = scope.node_http.make_sender(state.node_id)
            elif self._sender is not send:
                # Allow unit tests to inject a custom sender without reverse RPC plumbing.
                active_sender = self._sender
            else:
                raise StoreError(
                    "node_http_unavailable",
                    "当前宿主不支持执行节点 HTTP 通道（host.node.http），请升级平台宿主后重试。",
                )
            _row, state.stopped = self._engine.execute_plan_entry(
                state.tenant_id,
                state.project_id,
                state.run_id,
                state.seq,
                kind,
                entry,
                iteration,
                environment=state.environment,
                allowed_targets=state.outbound_targets,
                insecure=state.insecure,
                secrets=state.secrets,
                stop_on_fail=state.stop_on_fail,
                stopped=state.stopped,
                failure=state.failure,
                cancelled=state.cancel.is_set,
                load_file=load_file,
                sender=active_sender,
            )

        if state.cursor < len(state.plan):
            return {"ok": True, "done": False, "completed": state.cursor, "total": len(state.plan)}

        final_status = "failed" if state.failure else ("cancelled" if state.cancel.is_set() else "done")
        self.store.finish_run(
            state.tenant_id,
            state.project_id,
            state.run_id,
            status=final_status,
            error_message=state.failure,
        )
        with self._active_lock:
            self._node_runs.pop(run_id, None)
            self._active.pop(run_id, None)
        self._notify_run_finished(state.tenant_id, state.project_id, state.run_id, actor_id=state.actor_id)
        return {"ok": True, "done": True, "status": final_status}

    @_action("runs/node-finalize")
    def _runs_node_finalize(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """Defensive host fallback when a node-mode batch run aborts unexpectedly."""
        run_id = _require_id(payload, "runId")
        err_msg = _text(payload.get("error")) or "节点执行异常中止"
        with self._active_lock:
            state = self._node_runs.pop(run_id, None)
            self._active.pop(run_id, None)
        run = self.store.get_run(scope.tenant, scope.project, run_id)
        if run["status"] in ("queued", "running"):
            self.store.finish_run(scope.tenant, scope.project, run_id, status="failed", error_message=err_msg[:500])
            actor_id = state.actor_id if state is not None else scope.actor_id
            self._notify_run_finished(scope.tenant, scope.project, run_id, actor_id=actor_id)
        return {"ok": True}

    @_action("runs/start")
    def _runs_start(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        version_id = _require_version(payload)
        return self._launch_run(
            scope,
            version_id=version_id,
            name=_text(payload.get("name")),
            item_ids=_id_list(payload.get("itemIds"), "itemIds"),
            scenario_ids=_id_list(payload.get("scenarioIds"), "scenarioIds"),
            environment_id=_text(payload.get("environmentId")),
            node_id=_text(payload.get("nodeId")),
        )

    @_action("runs/cancel")
    def _runs_cancel(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        run_id = _require_id(payload, "runId")
        run = self.store.get_run(scope.tenant, scope.project, run_id)
        if run["status"] not in ("queued", "running"):
            raise StoreError("invalid_state", "该执行已结束，不能取消。")
        with self._active_lock:
            active = self._active.get(run_id)
        if active is None:
            # No thread owns it (a previous worker died mid-run): land it right here.
            self.store.finish_run(
                scope.tenant, scope.project, run_id, status="cancelled", error_message="执行已取消"
            )
            run = self.store.get_run(scope.tenant, scope.project, run_id)
            # 与 _reap_stale_run 同口径：当场收尾也要走一次上报入口；cancelled 会在里面被拦下。
            self._notify_run_finished(scope.tenant, scope.project, run_id)
        else:
            # Only the flag is set here: the run thread marks the remaining items and finishes.
            active.cancel.set()
        return self._run_page_response(scope, run, payload)

    @_action("runs/delete")
    def _runs_delete(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        self.store.delete_run(scope.tenant, scope.project, _require_id(payload, "runId"))
        return {}

    # ---------- suites（测试套件：用例 + 场景 + 环境的持久化批次） ----------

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
            sort_by=_optional(payload, "sortBy"),
            sort_dir=_optional(payload, "sortDir"),
        )

    @_action("suites/get")
    def _suites_get(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        return {"item": self.store.get_suite(scope.tenant, scope.project, _require_id(payload, "id"))}

    @_action("suites/create")
    def _suites_create(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        version_id = _require_version(payload)
        return {
            "item": self.store.create_suite(
                scope.tenant, scope.project, version_id, payload, actor=scope.actor
            )
        }

    @_action("suites/update")
    def _suites_update(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        suite_id = _require_id(payload, "id")
        return {"item": self.store.update_suite(scope.tenant, scope.project, suite_id, payload)}

    @_action("suites/delete")
    def _suites_delete(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        self.store.delete_suite(scope.tenant, scope.project, _require_id(payload, "id"))
        return {}

    @_action("suites/run")
    def _suites_run(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        suite = self.store.get_suite(scope.tenant, scope.project, _require_id(payload, "id"))
        suite_version_id = str(suite["versionId"])
        version_id = _read_version(payload) or suite_version_id
        if version_id != suite_version_id:
            # 版本 id 是内部编码（WHTEST-2359）：提示只给套件编号，可读版本名由页面预检时展示。
            raise StoreError(
                "invalid_input",
                f"测试套件 {suite['code']} 绑定在其他项目版本，请切换到该套件所属版本后执行。",
            )
        # 套件自带环境优先；套件没配环境时回退页头选择的环境。
        environment_id = str(suite["environmentId"] or "") or _text(payload.get("environmentId"))
        result = self._launch_run(
            scope,
            version_id=version_id,
            name=str(suite["name"]),
            item_ids=list(suite["itemIds"]),
            scenario_ids=list(suite["scenarioIds"]),
            environment_id=environment_id,
            suite_id=str(suite["id"]),
            suite_name=str(suite["name"]),
            stop_on_fail=bool(suite.get("stopOnFail")),
            node_id=_text(payload.get("nodeId")),
        )
        run = result.get("item") or {}
        run["suiteId"] = str(suite["id"])
        run["suiteName"] = str(suite["name"])
        return result

    # ---------- files (multipart/form-data 文件字段的上传存储) ----------

    @_action("files/upload")
    def _files_upload(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """Store one local file for a multipart file field; returns metadata only (never bytes)."""
        content_base64 = payload.get("contentBase64")
        if not isinstance(content_base64, str) or not content_base64.strip():
            raise StoreError("invalid_input", "缺少文件内容。")
        # Base64 length precheck before decoding (4 chars per 3 bytes + padding tolerance).
        if len(content_base64) > (MAX_UPLOAD_FILE_BYTES // 3 + 1) * 4 + 16:
            raise StoreError("file_too_large", "文件不能超过 4 MB。")
        try:
            content = base64.b64decode(content_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise StoreError("invalid_input", "文件内容不是合法的 base64 编码。") from exc
        if len(content) > MAX_UPLOAD_FILE_BYTES:
            raise StoreError("file_too_large", "文件不能超过 4 MB。")
        item = self.store.save_file(
            scope.tenant,
            scope.project,
            filename=_text(payload.get("filename")) or "file",
            content_type=_text(payload.get("contentType")),
            content=content,
        )
        return {"item": item}

    # ---------- debug console ----------

    @_action("debug/draft")
    def _debug_draft(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        api_id = _require_id(payload, "apiId")
        return self.store.get_api_debug_draft_state(scope.tenant, scope.project, api_id)

    @_action("debug/save-draft")
    def _debug_save_draft(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        api_id = _require_id(payload, "apiId")
        return self.store.save_api_debug_draft(
            scope.tenant,
            scope.project,
            api_id,
            _debug_draft_request(payload.get("request")),
            assertions=_debug_draft_assertions(payload.get("assertions")),
            extracts=_debug_draft_extracts(payload.get("extracts")),
        )

    @_action("debug/preview")
    def _debug_preview(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """Render the request (environment / variables / path params / auth applied) without sending."""
        if _to_bool(payload.get("noEnvironment")):
            environment = None
        else:
            environment = self._environment_for(scope, payload)
        base_url_override = _text(payload.get("baseUrl"))
        if base_url_override:
            environment = {**(environment or {}), "baseUrl": base_url_override}
        request = normalize_request(payload.get("request"), max_chars=MAX_DEBUG_REQUEST_CHARS)
        variables = environment_variables(environment)
        masked_variables = environment_variables(masked_environment(environment))
        # setVar 钩子没有副作用，预览按同一顺序应用；等待与脚本不执行（脚本设置的变量也未知）。
        for hook in request.get("pre") or []:
            if not isinstance(hook, dict) or not hook.get("enabled", True):
                continue
            if hook.get("type") != "setVar":
                continue
            name = str(hook.get("name") or "").strip()
            if not name:
                continue
            variables[name] = render_template(str(hook.get("value") or ""), variables)
            masked_variables[name] = render_template(str(hook.get("value") or ""), masked_variables)
        rendered = build_request(request, environment, variables, include_body=False)
        secrets = request_secrets(environment, rendered.headers)
        masked = masked_environment(environment)
        preview = preview_request(
            build_request(request, masked, masked_variables, include_body=False), secrets
        )
        has_scripts = any(
            isinstance(hook, dict) and hook.get("enabled", True) and hook.get("type") == "script"
            for hook in request.get("pre") or []
        )
        has_sql = any(
            isinstance(hook, dict) and hook.get("enabled", True) and hook.get("type") == "sql"
            for hook in request.get("pre") or []
        )
        return {"request": preview, "hasScripts": has_scripts, "hasSql": has_sql}

    @_action("debug/send")
    def _debug_send(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        if _to_bool(payload.get("noEnvironment")):
            # 页面明确选了「不使用环境」：不回退插件旧库里的默认环境。
            environment = None
        else:
            environment = self._environment_for(scope, payload)
        # 自定义地址优先：请求里带 baseUrl 时覆盖所选环境的 baseUrl（页面已不再提供单独的
        # Base URL 输入框，保留给其它客户端 / 兼容调用）；环境变量 / 请求头仍然生效。
        base_url_override = _text(payload.get("baseUrl"))
        if base_url_override:
            environment = {**(environment or {}), "baseUrl": base_url_override}
        # Not stored and only echoed as a 4 KB preview: the frame limit does not apply here, the
        # sender's own body limit does.
        request = normalize_request(payload.get("request"), max_chars=MAX_DEBUG_REQUEST_CHARS)
        assertions = normalize_assertions(payload.get("assertions"))
        extracts = normalize_extracts(payload.get("extracts"))
        # 统一后置操作：顶层两数组并入 request.post（post 已带规则项时原样保留），
        # 之后断言 / 提取随操作列表按序执行。调试发送不是部分更新：两数组随页面每次
        # 全量携带，post 与数组同源，不涉及 1918 的替换口径。
        request = merge_unified_post(request, assertions, extracts)
        # 页面在调试某个接口定义时带上 apiId：拿到 HTTP 响应后把它标成「已测试」（见下方落点）。
        debug_api_id = _optional(payload, "apiId")
        # 前置钩子：真实变量那份真的等待，预览那份随同一趟按顺序镜像（脚本只执行一次）；
        # 钩子设置的变量随后参与路径 / 参数 / 请求体的渲染。
        # 钩子预算（等待与脚本共用）用调试档（前后各最多 20s、合计 40s）：debug/send 是一次
        # 同步 RPC，宿主 60 秒就超时，钩子叠满也绝不能越过它把 worker 占死（WHTEST-1497/1525）。
        variables = environment_variables(environment)
        masked_variables = environment_variables(masked_environment(environment))
        script_request = script_request_info(request)
        # 前置脚本看到的是未渲染的原样请求：请求里自带的凭据也进脱敏集合（WHTEST-1526）。
        pre_secrets = template_request_secrets(environment, request)
        hook_logs: list[dict[str, str]] = []
        base_url = str((environment or {}).get("baseUrl") or "")
        # 跳过 TLS 证书校验只看所选环境的项目配置（insecureSkipVerify）：页面不再有会话级开关，
        # 「不使用环境」的自定义完整地址按开启校验处理。
        insecure_skip = bool(environment and environment.get("insecureSkipVerify"))

        def append_logs(phase: str, logs: Any) -> None:
            for entry in logs if isinstance(logs, list) else []:
                if not isinstance(entry, dict):
                    continue
                if len(hook_logs) >= MAX_HOOK_LOG_ROWS:
                    return
                hook_logs.append(
                    {"phase": phase, "level": str(entry.get("level") or "log"), "message": str(entry.get("message") or "")}
                )

        def hook_runner(
            phase: str, response_info: dict[str, Any] | None, secret_list: list[str]
        ) -> Callable[[dict[str, Any], float], dict[str, Any]]:
            def runner(hook: dict[str, Any], timeout_seconds: float) -> dict[str, Any]:
                active_secrets = script_secrets(secret_list, script_request, variables)
                result = scripts.run_script(
                    str(hook.get("code") or ""),
                    variables=variables,
                    request_info=script_request,
                    response_info=response_info,
                    allowed_targets=scope.outbound_targets,
                    insecure_skip_verify=insecure_skip,
                    base_url=base_url,
                    timeout_seconds=timeout_seconds,
                    redact=lambda value: sweep_secrets(redact_text(value), active_secrets),
                )
                append_logs(phase, result.get("logs"))
                changes: dict[str, Any] = {
                    "sets": result.get("sets") or {},
                    "unsets": result.get("unsets") or [],
                }
                if result.get("cancelled"):
                    changes["cancelled"] = True
                return changes

            return runner

        # SQL 钩子与等待 / 脚本共用同一份相位预算（apply_pre/post_hooks 里记账；
        # 预算见底明确失败，不静默跳过——WHTEST-1693/1701）。
        try:
            apply_pre_hooks(
                request.get("pre"),
                variables,
                masked=masked_variables,
                budget_ms=DEBUG_HOOK_BUDGET_MS,
                on_log=lambda level, message: append_logs(
                    "pre", [{"level": level, "message": message}]
                ),
                run_script=hook_runner("pre", None, pre_secrets),
                run_sql=lambda hook, cap: run_sql_hook(
                    environment, hook, variables, timeout_cap_ms=cap
                ),
                mask_value=lambda name, value: mask_hook_value(name, value, pre_secrets),
            )
        except scripts.ScriptError as exc:
            append_logs("pre", exc.logs)
            raise OutboundError("hook_failed", f"前置脚本执行失败：{exc.message}") from exc
        except dbquery.SqlHookError as exc:
            append_logs("pre", [{"level": "error", "message": exc.message}])
            raise OutboundError(
                "hook_failed", f"前置数据库查询失败：{sweep_secrets(exc.message, pre_secrets)}"
            ) from exc
        rendered = build_request(
            request,
            environment,
            variables,
            load_file=self._file_loader(scope),
        )
        secrets = request_secrets(environment, rendered.headers)
        # 调试台的请求 / 响应预览照旧展示用户刚填的原文（只有环境密钥 / 凭据头掩码）；
        # 后置脚本的 console 日志另用与前置同口径的请求凭据集合。
        post_secrets = sorted(set(pre_secrets) | set(secrets), key=len, reverse=True)
        masked = masked_environment(environment)
        preview = preview_request(
            build_request(request, masked, masked_variables, include_body=False), secrets
        )
        debug_node_id = _text(payload.get("nodeId"))
        if debug_node_id:
            self._require_online_execution_node(scope, debug_node_id)
            if scope.node_http is not None:
                active_sender = scope.node_http.make_sender(debug_node_id)
            elif self._sender is not send:
                active_sender = self._sender
            else:
                raise StoreError(
                    "node_http_unavailable",
                    "当前宿主不支持执行节点 HTTP 通道（host.node.http），请升级平台宿主后重试。",
                )
        else:
            active_sender = self._sender
        try:
            response = active_sender(
                PreparedRequest(rendered.method, rendered.url, rendered.headers, rendered.body),
                allowed_targets=scope.outbound_targets,
                insecure_skip_verify=insecure_skip,
            )
        except OutboundError as exc:
            if exc.code in _DEBUG_ERROR_CODES:
                raise
            response = _failed_response(exc.message)
        if debug_api_id and not response.get("error"):
            # 拿到 HTTP 响应即算「已测试」（连不上不算，4xx / 5xx 算：结果用户已经看到了）。
            # 尽力而为：接口不存在 / 状态写不进去都不吞掉这次发送的响应，页面本地也会乐观置位。
            try:
                self.store.set_api_status(scope.tenant, scope.project, debug_api_id, "tested")
            except (StoreError, sqlite3.Error):
                pass
        # 后置钩子在响应落地后执行：等待、设置变量与脚本（调试会话里只活这一次调用，不回显），
        # 钩子预算同样用调试档（WHTEST-1497/1525）。
        post_response = {
            "code": response.get("statusCode"),
            "status": str(response.get("statusText") or ""),
            "responseTime": int(response.get("durationMs") or 0),
            "headers": [[str(k), str(v)] for k, v in (response.get("headers") or {}).items()],
            "body": str(response.get("body") or "")[: scripts.SCRIPT_RESPONSE_BODY_CHARS],
            "truncated": bool(response.get("truncated")),
        }
        post_error: str | None = None
        hook_set: dict[str, str] = {}
        hook_written: set[str] = set()
        extracted_ops: dict[str, str] = {}
        assertion_rows: list[dict[str, Any]] = []
        raw_body = str(response.get("body") or "")
        outcome = (
            None
            if response.get("error")
            else build_outcome(
                response.get("statusCode"),
                response.get("headers") or {},
                raw_body,
                response.get("durationMs"),
            )
        )
        try:
            apply_post_hooks(
                request.get("post"),
                variables,
                budget_ms=DEBUG_HOOK_BUDGET_MS,
                set_vars=hook_set,
                hook_written=hook_written,
                outcome=outcome,
                secrets=secrets,
                assertions_out=assertion_rows,
                extracted_out=extracted_ops,
                on_log=lambda level, message: append_logs(
                    "post", [{"level": level, "message": message}]
                ),
                run_script=hook_runner("post", post_response, post_secrets),
                run_sql=lambda hook, cap: run_sql_hook(
                    environment, hook, variables, timeout_cap_ms=cap
                ),
            )
        except scripts.ScriptError as exc:
            append_logs("post", exc.logs)
            post_error = f"后置脚本执行失败：{exc.message}"
        except dbquery.SqlHookError as exc:
            message = sweep_secrets(exc.message, post_secrets)
            append_logs("post", [{"level": "error", "message": message}])
            post_error = f"后置数据库查询失败：{message}"
        body_text = redact_body(raw_body, secrets)
        headers = [
            (name, sweep_secrets(str(value or ""), secrets))
            for name, value in (response.get("headers") or {}).items()
        ]
        # 断言 / 提取已随统一操作列表按序执行：排在前面的提取 / 写入对后面的 variable 断言可见；
        # 写入先后由列表顺序决定（提取不再恒压过钩子，WHTEST-1946），hook_set 即按序累加表。
        extracted = {**hook_set}
        # 敏感名扫描覆盖 post 里的提取项：页面只送统一 post、不带顶层数组（WHTEST-1947）。
        extracts_for_mask = [
            *extracts,
            *(op for op in request.get("post") or [] if isinstance(op, dict) and op.get("type") == "extract"),
        ]
        extract_rows: list[dict[str, str]] = []
        if extracted:
            extract_rows = extract_previews(
                extracts_for_mask,
                extracted,
                secrets,
                extra_sensitive={
                    str(hook.get("name") or "")
                    for hook in request.get("post") or []
                    if isinstance(hook, dict)
                }
                | hook_written,
            )
        # A single exchange may show a long body; run results are the ones that stay small.
        return {
            "statusCode": response.get("statusCode"),
            "statusText": str(response.get("statusText") or ""),
            "durationMs": int(response.get("durationMs") or 0),
            "size": int(response.get("size") or 0),
            "headers": mask_headers(headers),
            "body": body_text[:DEBUG_BODY_CHARS],
            "truncated": bool(response.get("truncated")) or len(body_text) > DEBUG_BODY_CHARS,
            "error": response.get("error") or post_error,
            "request": preview,
            **({"assertions": assertion_rows} if assertion_rows else {}),
            **({"extracts": extract_rows} if extract_rows else {}),
            **({"hookLogs": hook_logs} if hook_logs else {}),
        }

    # ---------- exports ----------

    @_action("exports/run")
    def _exports_run(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        # `kind: "apis"` exports API definitions as OpenAPI JSON on the same read action.
        if _text(payload.get("kind")).lower() == "apis":
            apis = self.store.list_apis_for_export(
                scope.tenant,
                scope.project,
                project_version_id=_read_version(payload),
            )
            doc = build_openapi_export(apis)
            content = json.dumps(doc, ensure_ascii=False, indent=2).encode("utf-8")
            if len(content) > 600 * 1024:
                raise StoreError(
                    "result_too_large",
                    "导出的接口内容过大，请切换到单个版本或减少接口数量后重试。",
                )
            export = _base64_export("api-definitions.json", "application/json", content)
            # OpenAPI 里同方法 + 同路径只能保留一条（跨版本重复项会被跳过），计数按实际导出的操作数回报。
            exported = sum(len(operations) for operations in doc["paths"].values())
            return {**export, "count": exported}
        run = self.store.get_run(scope.tenant, scope.project, _require_id(payload, "runId"))
        # The report needs every result: read them once from the results store (the export's
        # own budget logic below is what trims, not the read).
        results, _total, _counts = self.store.get_run_results_page(
            scope.tenant, scope.project, run["id"], offset=0, limit=10**6
        )
        run["results"] = results
        language = _language(payload)
        total = len(run.get("results") or [])
        export: dict[str, Any] = {}
        for body_chars in _REPORT_BODY_CAPS:
            # Bodies are given up first; only when that is not enough are result rows left out.
            report, exported = build_run_report(
                run,
                project_name=_text(payload.get("projectName")) or scope.project,
                version_name=_text(payload.get("versionName")) or run["versionId"],
                language=language,
                body_chars=body_chars,
            )
            export = _base64_export(
                f"api-test-report-{run['code']}.html", "text/html", report.encode("utf-8")
            )
            if exported >= total:
                break
        return {
            **export,
            "truncated": exported < total or body_chars < _REPORT_BODY_CAPS[0],
            "exported": exported,
            "total": total,
        }

    # ---------- library ----------

    @_action("library/clone-from-version")
    def _library_clone(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        to_version_id = _require_version(payload)
        return self.store.clone_from_version(
            scope.tenant,
            scope.project,
            from_version_id=_require_id(payload, "fromVersionId"),
            to_version_id=to_version_id,
            actor=scope.actor,
        )

    # ---------- agent tools (manifest `aiTools`) ----------
    #
    # Six read tools answer with the rows the page sees, in a compact shape; four write tools
    # change the library through the same store methods a manual save uses. The generation turn
    # of `aiJobs` drives them, and so does any later turn of the conversation it was recorded in.

    @staticmethod
    def _tool_page(payload: dict[str, Any]) -> tuple[int, int]:
        page = _bounded_int(payload.get("page"), 1, 10**6) or 1
        size = _bounded_int(payload.get("pageSize"), DEFAULT_TOOL_PAGE_SIZE, MAX_TOOL_PAGE_SIZE) or 1
        return max(1, page), max(1, size)

    @staticmethod
    def _tool_page_info(total: int, page: int, size: int) -> dict[str, Any]:
        return {"total": total, "page": page, "pageSize": size, "hasMore": page * size < total}

    @staticmethod
    def _test_item_tool_view(item: dict[str, Any]) -> dict[str, Any]:
        test_case = item.get("testCase") if isinstance(item.get("testCase"), dict) else None
        api = item.get("api") if isinstance(item.get("api"), dict) else None
        view: dict[str, Any] = {
            "id": item["id"],
            "name": item["name"],
            "apiId": item.get("apiId"),
            "method": item.get("method", ""),
            "path": item.get("path", ""),
            "assertionCount": item.get("assertionCount", 0),
            "versionId": item.get("versionId", ""),
            "updatedAt": item.get("updatedAt", ""),
            "testCase": _case_tool_view(test_case),
        }
        if api is not None:
            view["api"] = {key: api.get(key) for key in ("id", "code", "name", "method", "path")}
        return view

    def _scenario_tool_view(
        self, item: dict[str, Any], steps: list[dict[str, Any]]
    ) -> dict[str, Any]:
        test_case = item.get("testCase") if isinstance(item.get("testCase"), dict) else None
        view: dict[str, Any] = {
            "id": item["id"],
            "code": item["code"],
            "name": item["name"],
            "stepCount": item.get("stepCount", 0),
            "versionId": item.get("versionId", ""),
            "updatedAt": item.get("updatedAt", ""),
            "testCase": _case_tool_view(test_case),
            "steps": steps,
        }
        if test_case and isinstance(test_case.get("change"), dict):
            # The linked case was deleted or changed upstream since the link was made.
            view["caseChange"] = test_case["change"].get("state")
        return view

    def _scenario_tool_steps(self, scope: _Scope, item: dict[str, Any]) -> list[dict[str, Any]]:
        """AI 读视图的步骤表（WHTEST-1953）：直接读场景的内嵌步骤，不再按 itemIds 反查——
        内嵌步骤模型下 itemIds 恒空，旧读法让模型永远看不到步骤（wait / 启停 / 副本全丢）。
        纯引用的 case 步骤用源用例的 brief 补名字与方法 / 路径（模型要看得见这一步调什么）。"""
        raw_steps = [step for step in item.get("steps") or [] if isinstance(step, dict)]
        ref_ids = [
            str(step.get("itemId"))
            for step in raw_steps
            if str(step.get("type") or "case") == "case" and not isinstance(step.get("request"), dict)
        ]
        briefs = self.store.test_item_briefs(scope.tenant, scope.project, ref_ids) if ref_ids else {}
        steps: list[dict[str, Any]] = []
        for step in raw_steps:
            stype = str(step.get("type") or "case")
            if stype == "wait":
                steps.append(
                    {
                        "id": str(step.get("id") or ""),
                        "type": "wait",
                        "enabled": step.get("enabled", True),
                        "name": str(step.get("name") or ""),
                        "ms": step.get("ms"),
                    }
                )
                continue
            rid = str(step.get("itemId") or step.get("apiId") or "")
            entry: dict[str, Any] = {
                "id": str(step.get("id") or ""),
                "type": stype,
                "enabled": step.get("enabled", True),
                "name": str(step.get("name") or ""),
                "request": {"method": "", "path": "", "post": []},
            }
            if stype == "case":
                entry["itemId"] = rid
            else:
                entry["apiId"] = rid
            req = step.get("request")
            if isinstance(req, dict):
                # 内嵌步骤的请求整体透出（WHTEST-2003）：裁成 method/path/post 会让模型的
                # 忠实回写清空 query / headers / body / auth / 前置操作。
                entry["request"] = req
            elif stype == "case" and rid in briefs:
                brief = briefs[rid]
                entry["name"] = entry["name"] or str(brief.get("name") or "")
                entry["request"] = {
                    "method": str(brief.get("method") or ""),
                    "path": str(brief.get("path") or ""),
                    "post": [],
                }
            steps.append(entry)
        return steps

    @_action("ai/list-apis")
    def _ai_list_apis(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        page, size = self._tool_page(payload)
        found = self.store.list_apis(
            scope.tenant,
            scope.project,
            project_version_id=_read_version(payload),
            keyword=_optional(payload, "keyword"),
            method=_text(payload.get("method")).upper() or None,
            module=_optional(payload, "module"),
            page=page,
            page_size=size,
        )
        views = self.store.get_apis(
            scope.tenant, scope.project, [str(api["id"]) for api in found["items"]]
        )
        items = [
            masked_api_view(views[str(api["id"])])
            for api in found["items"]
            if str(api["id"]) in views
        ]
        return {
            "items": items,
            "modules": found.get("modules") or [],
            **self._tool_page_info(found["total"], page, size),
        }

    @_action("ai/get-api")
    def _ai_get_api(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        api = self.store.get_api(scope.tenant, scope.project, _require_id(payload, "id"))
        return {"item": masked_api_view(api)}

    @_action("ai/list-scenarios")
    def _ai_list_scenarios(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        page, size = self._tool_page(payload)
        found = self.store.scenarios_tool_page(
            scope.tenant,
            scope.project,
            project_version_id=_read_version(payload),
            keyword=_optional(payload, "keyword"),
            test_case_id=_optional(payload, "testCaseId"),
            page=page,
            page_size=size,
        )
        rows = found["items"]
        items = []
        for row in rows:
            # 步骤直接来自场景的内嵌步骤（WHTEST-1953）：itemIds 在内嵌模型下恒空。
            items.append(self._scenario_tool_view(row, self._scenario_tool_steps(scope, row)))
        return {"items": items, **self._tool_page_info(found["total"], page, size)}

    @_action("ai/get-scenario")
    def _ai_get_scenario(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        item = self.store.get_scenario(scope.tenant, scope.project, _require_id(payload, "id"))
        raw_steps = [s for s in item.get("steps") or [] if isinstance(s, dict)]
        ref_ids = [
            str(s.get("itemId"))
            for s in raw_steps
            if str(s.get("type") or "case") == "case" and not isinstance(s.get("request"), dict)
        ]
        # 纯引用 case 步骤补全量内容（WHTEST-1995/2020）：只给 brief 时模型无法忠实回写——
        # 更新要么被拒一次（1991 守卫）、要么丢源用例的断言 / 提取。全量补齐（上限会静默
        # 物化出缺配置副本）；单键查询，条数受场景步骤数（≤500）约束。
        full_by_id: dict[str, dict[str, Any]] = {}
        for ref_id in dict.fromkeys(ref_ids):
            try:
                full_by_id[ref_id] = self.store.get_test_item(scope.tenant, scope.project, ref_id)
            except StoreError:
                pass
        steps = self._scenario_tool_steps(scope, item)
        for step in steps:
            full = full_by_id.get(str(step.get("itemId") or ""))
            if step.get("type") != "case" or not isinstance(full, dict):
                continue
            req = full.get("request") if isinstance(full.get("request"), dict) else {}
            step["apiId"] = str(full.get("apiId") or "")
            if not str(step.get("name") or ""):
                step["name"] = str(full.get("name") or "")
            # 整条请求透出（WHTEST-2003）：投影成 method/path/post 会让忠实回写清空其余字段。
            step["request"] = dict(req)
            step["assertions"] = full.get("assertions") or []
            step["extracts"] = full.get("extracts") or []
        return {"item": self._scenario_tool_view(item, steps)}

    @_action("ai/list-test-items")
    def _ai_list_test_items(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        page, size = self._tool_page(payload)
        found = self.store.list_test_items(
            scope.tenant,
            scope.project,
            project_version_id=_read_version(payload),
            keyword=_optional(payload, "keyword"),
            module=_optional(payload, "module"),
            linked=_text(payload.get("linked")).lower() or None,
            api_id=_optional(payload, "apiId"),
            page=page,
            page_size=size,
        )
        return {
            "items": [self._test_item_tool_view(item) for item in found["items"]],
            **self._tool_page_info(found["total"], page, size),
        }

    @_action("ai/get-test-item")
    def _ai_get_test_item(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        item = self.store.get_test_item(scope.tenant, scope.project, _require_id(payload, "id"))
        view = self._test_item_tool_view(item)
        view.update(
            {
                "request": item.get("request") or {},
                "assertions": item.get("assertions") or [],
                "extracts": item.get("extracts") or [],
            }
        )
        return {"item": view}

    @_action("ai/get-environment")
    def _ai_get_environment(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """Read-only environment config for generation turns (tool `get_environment`).

        数据来自宿主在插件 AI 回合里注入的 `_host.environmentSummaries`（声明 environment:read
        才有）：基础地址、变量、请求头名、函数名、数据库密钥引用与测试账号。没有注入（非
        AI 回合的直接调用）时回可读的空结果让模型按无环境继续，绝不臆造地址或账号。
        """
        summaries = scope.environment_summaries
        if not summaries:
            return {
                "ok": True,
                "available": False,
                "items": [],
                "message": "当前没有可用的项目环境配置（未配置或未注入环境摘要）："
                "按接口定义本身设计用例，不要臆造地址、变量或账号。",
            }
        items = [dict(item) for item in summaries]
        requested = _text(payload.get("environmentId"))
        if requested:
            items = [item for item in items if str(item.get("id")) == requested]
            if not items:
                raise StoreError(
                    "not_found",
                    "没有查到这个环境：用不带 environmentId 的调用查看全部环境，再按 id 引用。",
                )
        return {"ok": True, "available": True, "items": items}

    def _require_open_batch(self, scope: _Scope) -> None:
        """A write inside a server-driven turn only lands while its batch still waits for it.

        The runner cancels the turn when the user cancels the job; a tool call that was already
        on its way must not write after that.
        """
        job = scope.ai_job
        if job and not self.store.generation_batch_active(
            scope.tenant, scope.project, job["jobId"], job["batchIndex"], scope.actor_id
        ):
            raise StoreError(
                "job_cancelled",
                "这次生成已经结束或被取消，不再写入；需要继续请回到页面重新发起生成。",
            )

    def _require_job_owned(self, scope: _Scope, kind: str, entity_id: str) -> dict[str, Any] | None:
        """In a job turn a DELETE may only remove rows that job itself created.

        The turn is unattended, so a prompt-injected instruction must never be able to delete
        unrelated library data (WHTEST-1461). Saves are different (user decision 2026-12-19): a
        generation turn may update any existing row — that is how the model fills gaps without
        losing what testers tuned by hand — and the save tools therefore no longer gate on
        ownership; the adjust-existing-rows rule in the prompt tells the model to read first and
        change only what it needs. A chat turn (no `_host.aiJob`) keeps the usual approval gate.
        """
        job = scope.ai_job
        if not job:
            return None
        unit = self.store.generation_unit(
            tenant_id=scope.tenant,
            project_id=scope.project,
            job_id=job["jobId"],
            owner_id=scope.actor_id,
            kind=kind,
            entity_id=entity_id,
        )
        if unit is None:
            label = "场景用例" if kind == "scenario" else "接口用例"
            raise StoreError(
                "invalid_input",
                f"生成任务只能删除本次生成创建的{label}；其它{label}请在页面里删除。",
            )
        return unit

    def _file_refusal(self, scope: _Scope, exc: StoreError, name: str) -> None:
        """File a refused save under the job: it is what the page lists as ignored."""
        job = scope.ai_job
        if not job or exc.code not in _REFUSAL_REASONS:
            return
        existing = exc.details.get("existing") if isinstance(exc.details.get("existing"), dict) else {}
        self.store.record_generation_rejection(
            tenant_id=scope.tenant,
            project_id=scope.project,
            job_id=job["jobId"],
            batch_index=job["batchIndex"],
            owner_id=scope.actor_id,
            name=name[:120],
            reason=exc.code,
            existing_id=str(existing.get("id") or ""),
        )

    def _file_creation(self, scope: _Scope, kind: str, unit: dict[str, Any]) -> None:
        if scope.ai_job:
            self.store.record_generation_unit(
                tenant_id=scope.tenant,
                project_id=scope.project,
                job_id=scope.ai_job["jobId"],
                batch_index=scope.ai_job["batchIndex"],
                owner_id=scope.actor_id,
                kind=kind,
                unit=unit,
            )

    def _unfile(self, scope: _Scope, kind: str, entity_id: str) -> None:
        if scope.ai_job:
            self.store.unrecord_generation_unit(
                tenant_id=scope.tenant,
                project_id=scope.project,
                job_id=scope.ai_job["jobId"],
                batch_index=scope.ai_job["batchIndex"],
                owner_id=scope.actor_id,
                kind=kind,
                entity_id=entity_id,
            )

    # ---------- AI 保存的变量来源校验（不变量：入库产物引用的每个 {{name}} 都有可指认来源） ----------
    #
    # 未解析的占位符会原样发出去（render_template 既有语义）→ 引用无来源变量的用例对任何人
    # 都是死产物：AI 自测靠 set_environment_variables 能救活，人手工跑就是一场不透明的 401。
    # 来源三类：环境变量（含全局打底，宿主注入的合并视图 / 摘要并集）、同一执行单元内的提取
    # （本用例 extracts / 场景各步 extracts / case 步骤引用用例的 extracts）、既有数据的既有
    # 来源（更新场景时的数据集列）。页面手工保存不走这里（人工配置本来就是人自己的决定）。

    _MAX_LISTED_UNRESOLVED = 12

    @staticmethod
    def _collect_references(value: Any, out: set[str]) -> None:
        """递归收集字符串值里的 {{name}} 引用；dict 键与结构性字段不进（名称 / 说明不是模板）。"""
        if isinstance(value, str):
            out.update(template_variables(value))
        elif isinstance(value, dict):
            for item in value.values():
                ApiTestingRuntime._collect_references(item, out)
        elif isinstance(value, list):
            for item in value:
                ApiTestingRuntime._collect_references(item, out)

    @staticmethod
    def _extract_source_names(rows: Any) -> set[str]:
        return {
            str(row.get("variable") or "")
            for row in rows or []
            if isinstance(row, dict) and str(row.get("variable") or "")
        }

    def _environment_source_names(self, scope: _Scope) -> set[str]:
        """环境层来源：宿主注入的合并运行时环境优先（全局打底 + 环境覆盖已并好）；没有运行时
        环境（非任务回合）时退回摘要并集（各环境变量 ∪ 全局变量）——宽一点，但不漏判。"""
        names: set[str] = set()
        environment = scope.environment
        if isinstance(environment, dict):
            names |= set(environment_variables(environment).keys())
        for summary in scope.environment_summaries:
            for group in ("variables", "globalVariables"):
                rows = summary.get(group)
                if isinstance(rows, list):
                    names |= {
                        str(entry.get("key") or "")
                        for entry in rows
                        if isinstance(entry, dict) and str(entry.get("key") or "")
                    }
        return names

    def _reject_unresolved_references(self, scope: _Scope, payload: dict[str, Any], *, scenario: bool) -> None:
        # 环境信息完全缺失（直连调用 / 单测 / 未注入摘要的旧路径）时跳过校验：来源清单以
        # 环境为底，没有环境信息时把引用判成「无来源」必然误伤存量数据（如旧库环境里配的
        # 变量）。真实 AI 回合（声明 environment:read）恒有摘要或注入环境，校验都在。
        if scope.environment is None and not scope.environment_summaries:
            return
        sources = self._environment_source_names(scope)
        references: set[str] = set()
        if scenario:
            steps = [step for step in payload.get("steps") or [] if isinstance(step, dict)]
            for step in steps:
                request = step.get("request")
                if isinstance(request, dict):
                    self._collect_references(request, references)
                assertions = step.get("assertions")
                if isinstance(assertions, list):
                    self._collect_references(assertions, references)
                sources |= self._extract_source_names(step.get("extracts"))
                item_id = str(step.get("itemId") or "")
                if item_id:
                    # case 步骤运行时以源用例的身份执行，它的 extracts 会写进场景上下文
                    source_item = self.store.find_test_item(scope.tenant, scope.project, item_id)
                    if source_item is not None:
                        sources |= self._extract_source_names(source_item.get("extracts"))
            scenario_id = _text(payload.get("id"))
            if scenario_id:
                # 更新既有场景：数据集列名是步骤值与断言期望值的合法来源（步骤列表整体替换，
                # 引用可能指向保存时已存在的数据集列）
                existing = self.store.find_scenario(scope.tenant, scope.project, scenario_id)
                dataset = existing.get("dataset") if isinstance(existing, dict) else None
                columns = dataset.get("columns") if isinstance(dataset, dict) else None
                if isinstance(columns, list):
                    sources |= {str(column) for column in columns if str(column)}
        else:
            request = payload.get("request")
            if isinstance(request, dict):
                self._collect_references(request, references)
            assertions = payload.get("assertions")
            if isinstance(assertions, list):
                self._collect_references(assertions, references)
            sources |= self._extract_source_names(payload.get("extracts"))
            item_id = _text(payload.get("id"))
            if item_id:
                # 更新既有用例：未提及的既有提取保留原样（「只改给出的字段」），它们的变量
                # 名对本次提交的断言同样是合法来源
                existing = self.store.find_test_item(scope.tenant, scope.project, item_id)
                if existing is not None:
                    sources |= self._extract_source_names(existing.get("extracts"))
        unresolved = sorted(name for name in references if name not in sources)
        if not unresolved:
            return
        listed = unresolved[: self._MAX_LISTED_UNRESOLVED]
        suffix = f" 等共 {len(unresolved)} 个" if len(unresolved) > len(listed) else ""
        raise StoreError(
            "variable_unresolved",
            "这些变量没有来源（环境变量 / 全局变量 / 本用例提取都未提供）："
            + "、".join(listed)
            + suffix
            + "。修复任选其一：先用 set_environment_variables 把值写入当前环境"
            "（如登录拿到的 token），或在本用例 / 场景步骤里加 extracts 提取，或移除这些引用。",
        )

    @staticmethod
    def _sample_file_spec(part: dict[str, Any]) -> tuple[str, str]:
        raw_name = str(part.get("filename") or "").strip()
        key = str(part.get("key") or "file").strip()[:60] or "file"
        name = raw_name or f"{key}.docx"
        lower = name.lower()
        if lower.endswith((".md", ".markdown", ".txt", ".docx")):
            return ("markdown" if lower.endswith((".md", ".markdown", ".txt")) else "docx"), name
        stem = name.replace("\\", "/").rsplit("/", 1)[-1]
        stem = stem.rsplit(".", 1)[0][:80] or key
        return "docx", f"{stem}.docx"

    def _prepare_ai_file_parts(self, scope: _Scope, payload: dict[str, Any], *, scenario: bool) -> None:
        """Bind persisted base files to AI-authored multipart file fields before saving.

        The model may give an existing project file id; missing / unknown ids are resolved to an
        existing project test file (``purpose=api-testing``) or a newly generated persisted sample
        document so saved cases and scenarios stay re-runnable without re-uploading.
        """
        if scope.files is None:
            return
        requests: list[dict[str, Any]] = []
        if scenario:
            for step in payload.get("steps") or []:
                if isinstance(step, dict) and isinstance(step.get("request"), dict):
                    requests.append(step["request"])
        else:
            req = payload.get("request")
            if isinstance(req, dict):
                requests.append(req)
        if not requests:
            return
        available: list[dict[str, Any]] | None = None

        def list_available() -> list[dict[str, Any]]:
            nonlocal available
            if available is None:
                try:
                    available = list(scope.files.list_files(purpose="api-testing", limit=100))
                except HostRpcError as exc:
                    raise StoreError(
                        "file_store_unavailable", "读取项目文件库失败，请稍后重试。"
                    ) from exc
            return available

        def pick_existing(part: dict[str, Any]) -> dict[str, Any] | None:
            candidates = list_available()
            if not candidates:
                return None
            raw = str(part.get("filename") or "").strip().lower()
            if "." in raw:
                ext = raw[raw.rfind(".") :]
                for item in candidates:
                    if str(item.get("filename") or "").lower().endswith(ext):
                        return item
            return candidates[0]

        def ensure_part_file(part: dict[str, Any]) -> None:
            file_id = str(part.get("fileId") or "").strip()
            if file_id:
                try:
                    meta = scope.files.metadata(file_id)
                except HostRpcError as exc:
                    raise StoreError(
                        "file_store_unavailable", "读取项目文件失败，请稍后重试。"
                    ) from exc
                if meta is not None:
                    part["filename"] = str(meta.get("filename") or part.get("filename") or "file")
                    return
                part.pop("fileId", None)
            chosen = pick_existing(part)
            if chosen is None:
                kind, filename = self._sample_file_spec(part)
                title = str(part.get("key") or "示例文档").strip()[:80] or "示例文档"
                body = (
                    f"这是为接口测试自动生成的示例文档（字段：{title}）。\n"
                    "用于验证文件上传与解析流程；可在项目文件库中替换为真实业务文档。\n"
                )
                try:
                    chosen = scope.files.create_sample_document(
                        kind=kind,
                        title=title,
                        body=body,
                        filename=filename,
                        purpose="api-testing",
                    )
                except HostRpcError as exc:
                    raise StoreError(
                        "file_store_unavailable", "生成测试样例文档失败，请稍后重试。"
                    ) from exc
                list_available().insert(0, chosen)
            part["type"] = "file"
            part["fileId"] = str(chosen.get("id") or "")
            part["filename"] = str(chosen.get("filename") or part.get("filename") or "file")

        for request in requests:
            body_type = str(request.get("bodyType") or "").strip().lower()
            content_type = str(request.get("contentType") or "").lower()
            if body_type != "multipart" and "multipart/form-data" not in content_type:
                continue
            raw_body = request.get("body")
            parts: list[Any] | None = None
            if isinstance(raw_body, list):
                parts = raw_body
            elif isinstance(raw_body, str) and raw_body.strip():
                try:
                    parsed = json.loads(raw_body)
                except ValueError:
                    parsed = None
                if isinstance(parsed, list):
                    parts = parsed
            if not isinstance(parts, list):
                continue
            changed = False
            for part in parts:
                if not isinstance(part, dict):
                    continue
                if str(part.get("type") or "").strip().lower() != "file":
                    continue
                if part.get("enabled") is False:
                    continue
                ensure_part_file(part)
                changed = True
            if changed:
                request["bodyType"] = "multipart"
                if not str(request.get("contentType") or "").strip():
                    request["contentType"] = "multipart/form-data"
                request["body"] = json.dumps(parts, ensure_ascii=False, separators=(",", ":"))

    @_action("ai/save-api")
    def _ai_save_api(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        api_id = _optional(payload, "id")
        if api_id:
            item = self.store.update_api(scope.tenant, scope.project, api_id, payload)
            return {"ok": True, "created": False, "item": item, "message": f"已更新接口「{item.get('name') or api_id}」。"}
        version_id = _require_version(payload)
        method = str(payload.get("method") or "").strip().upper()
        path = str(payload.get("path") or "").strip()
        if method and path:
            listed = self.store.list_apis(
                scope.tenant,
                scope.project,
                project_version_id=version_id,
                method=method,
                list_all=True,
            )
            existing = next(
                (
                    row
                    for row in listed.get("items") or []
                    if str(row.get("method") or "").upper() == method
                    and str(row.get("path") or "").strip() == path
                ),
                None,
            )
            if existing is not None:
                item = self.store.update_api(scope.tenant, scope.project, str(existing["id"]), payload)
                return {"ok": True, "created": False, "duplicate": True, "item": item, "message": f"已按 method + path 复用并更新接口「{item.get('name') or existing['id']}」。"}
        item = self.store.create_api(scope.tenant, scope.project, version_id, payload)
        return {"ok": True, "created": True, "item": item, "message": f"已新建接口「{item.get('name')}」。"}

    @_action("ai/list-runs")
    def _ai_list_runs(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        page, size = _page(payload)
        return self.store.list_runs(
            scope.tenant,
            scope.project,
            project_version_id=_read_version(payload),
            page=page,
            page_size=size,
            sort_by=_optional(payload, "sortBy"),
            sort_dir=_optional(payload, "sortDir"),
        )

    @_action("ai/save-scenario")
    def _ai_save_scenario(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        self._require_open_batch(scope)
        self._prepare_ai_file_parts(scope, payload, scenario=True)
        self._reject_unresolved_references(scope, payload, scenario=True)
        # 更新不再要求任务所有权（用户裁决 2026-12-19）：生成回合可以在测试人员手工调整的
        # 基础上补齐 / 修正既有场景用例；sync_generation_scenario_unit 对非本任务创建的
        # 场景不入簿记（不成为任务的 unit，删除门槛照旧挡住它）。
        try:
            saved = self.store.save_scenario(
                scope.tenant,
                scope.project,
                version_id=_optional(payload, "projectVersionId"),
                scenario_id=_optional(payload, "id"),
                data=payload,
                actor=scope.actor,
            )
        except StoreError as exc:
            test_case = payload.get("testCase") if isinstance(payload.get("testCase"), dict) else {}
            self._file_refusal(
                scope, exc, _text(payload.get("name")) or _text(test_case.get("title"))
            )
            raise
        scenario = saved["scenario"]
        if scope.ai_job:
            # File the scenario (create) or refresh the unit this job already holds (update),
            # with the provenance of every step so a later delete can subtract it exactly.
            self.store.sync_generation_scenario_unit(
                tenant_id=scope.tenant,
                project_id=scope.project,
                job_id=scope.ai_job["jobId"],
                batch_index=scope.ai_job["batchIndex"],
                owner_id=scope.actor_id,
                scenario_id=str(scenario["id"]),
                created=saved["created"],
                unit={
                    "id": scenario["id"],
                    "code": scenario["code"],
                    "name": scenario["name"],
                },
                steps=[
                    {
                        "id": step["id"],
                        "created": bool(step.get("created")),
                        "reused": bool(step.get("reused")),
                    }
                    for step in saved["steps"]
                ],
            )
        label = f"{scenario['code']}「{scenario['name']}」"
        message = (
            f"已新建场景用例 {label}，共 {scenario['stepCount']} 步（步骤为场景内嵌的调用配置）。"
            if saved["created"]
            else f"已更新场景用例 {label}，现为 {scenario['stepCount']} 步。"
        )
        if saved.get("removedStepIds"):
            message += f" 从场景用例移除了 {len(saved['removedStepIds'])} 个旧步骤。"
        view = self._scenario_tool_view(scenario, [])
        view.pop("steps", None)
        return {
            "ok": True,
            "created": saved["created"],
            "scenario": view,
            "steps": saved["steps"],
            "droppedStepIds": saved["droppedStepIds"],
            "removedStepIds": saved.get("removedStepIds", []),
            "sharedStepIds": saved["sharedStepIds"],
            "message": message,
        }

    @_action("ai/save-test-item")
    def _ai_save_test_item(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        self._require_open_batch(scope)
        self._prepare_ai_file_parts(scope, payload, scenario=False)
        self._reject_unresolved_references(scope, payload, scenario=False)
        # 更新不再要求任务所有权（用户裁决 2026-12-19）：生成回合可以在测试人员手工调整的
        # 基础上补齐 / 修正既有接口用例；store 的更新只改给出的字段，未提及的配置保留。
        try:
            saved = self.store.save_test_item(
                scope.tenant,
                scope.project,
                version_id=_optional(payload, "projectVersionId"),
                item_id=_optional(payload, "id"),
                data=payload,
                actor=scope.actor,
            )
        except StoreError as exc:
            self._file_refusal(scope, exc, _text(payload.get("name")))
            raise
        item = saved["item"]
        if saved["created"]:
            self._file_creation(scope, "item", {"id": item["id"], "name": item["name"]})
        view = self._test_item_tool_view(item)
        view["bodyType"] = str(((item.get("request") or {}).get("bodyType")) or "none")
        done = "已新建接口用例" if saved["created"] else ("已更新接口用例" if saved["changed"] else "接口用例没有变化")
        return {
            "ok": True,
            "created": saved["created"],
            "changed": saved["changed"],
            "item": view,
            "message": f"{done}「{item['name']}」。",
        }

    @_action("ai/delete-api")
    def _ai_delete_api(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        if payload.get("ids") is not None:
            ids = _id_list(payload.get("ids"), "接口")
            if not ids:
                raise StoreError("invalid_input", "请选择要删除的接口。")
            result = self.store.delete_apis(scope.tenant, scope.project, ids)
            return {"ok": True, **result, "message": f"已删除 {result.get('deleted', 0)} 个接口。"}
        api_id = _require_id(payload, "id")
        result = self.store.delete_api(scope.tenant, scope.project, api_id)
        return {"ok": True, **result, "message": f"已删除接口 {api_id}。"}

    @_action("ai/delete-scenario")
    def _ai_delete_scenario(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        self._require_open_batch(scope)
        scenario_id = _require_id(payload, "id")
        unit = self._require_job_owned(scope, "scenario", scenario_id)
        drop_only_ids = None
        if unit is not None:
            drop_only_ids = {
                str(step.get("id") or "")
                for step in unit.get("steps") or []
                if isinstance(step, dict) and step.get("created")
            }
        gone = self.store.delete_scenario(
            scope.tenant,
            scope.project,
            scenario_id,
            drop_unused_steps=_to_bool(payload.get("dropUnusedSteps"), default=True),
            drop_only_ids=drop_only_ids,
        )
        self._unfile(scope, "scenario", gone["id"])
        for step_id in gone["droppedStepIds"]:
            self._unfile(scope, "item", step_id)
        message = f"已删除场景用例 {gone['code']}「{gone['name']}」。"
        if gone["droppedStepIds"]:
            message += f" 一并删除了 {len(gone['droppedStepIds'])} 个没有其它场景用例引用的接口用例。"
        return {"ok": True, **gone, "message": message}

    @_action("ai/delete-test-item")
    def _ai_delete_test_item(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        self._require_open_batch(scope)
        self._require_job_owned(scope, "item", _require_id(payload, "id"))
        item = self.store.find_test_item(scope.tenant, scope.project, _require_id(payload, "id"))
        removed = self.store.delete_test_item(
            scope.tenant, scope.project, _require_id(payload, "id"), refuse_linked=True
        )
        self._unfile(scope, "item", _require_id(payload, "id"))
        if scope.ai_job:
            # A step the job's own scenario held leaves that unit's counts with it (WHTEST-1425).
            self.store.forget_generation_step_item(
                tenant_id=scope.tenant,
                project_id=scope.project,
                job_id=scope.ai_job["jobId"],
                batch_index=scope.ai_job["batchIndex"],
                owner_id=scope.actor_id,
                item_id=_require_id(payload, "id"),
            )
        message = f"已删除接口用例「{(item or {}).get('name') or payload.get('id')}」。"
        if removed:
            names = "、".join(str(row.get("code") or "") for row in removed[:5])
            message += f" 它同时从 {len(removed)} 个场景用例里移除（{names}）。"
        return {"ok": True, "removedFromScenarios": removed, "message": message}

    # ---------- agent tools: generation self-test（清单 `aiTools` 的 run_cases / get_run） ----------
    #
    # 自测复用页面同一条 runs 管线（_launch_run）：单跑互斥、请求数预算、环境解析、执行记录
    # 与完成通知全部照旧——生成回合没有第二条执行引擎，AI 触发的执行与手工执行一样可查可取消。
    # 宿主的 aiTools invoker 对一次工具调用只等 20 秒，且同一把 worker 锁还要服务页面轮询，
    # 所以两个动作都零等待：启动 / 读状态立刻回，轮询的节奏由模型在自己两轮之间掌握。

    def _record_extracted(self, run_id: str, extracted: Mapping[str, str]) -> None:
        """RunEngine 的提取值旁路：只进进程内存，绝不落库（「原始值不持久化」不变量不破）。"""
        now = time.monotonic()
        with self._extracted_lock:
            for key in [
                k
                for k, (stamp, _) in self._extracted.items()
                if now - stamp > AI_TOOL_EXTRACTED_TTL_SECONDS
            ]:
                self._extracted.pop(key, None)
            while len(self._extracted) >= AI_TOOL_EXTRACTED_CACHE_RUNS:
                oldest = min(self._extracted, key=lambda k: self._extracted[k][0])
                self._extracted.pop(oldest, None)
            _, values = self._extracted.setdefault(run_id, (now, {}))
            for name, value in extracted.items():
                if len(values) < AI_TOOL_EXTRACTED_MAX_VARS:
                    values[str(name)[:64]] = str(value)[:AI_TOOL_EXTRACTED_MAX_VALUE_CHARS]
            self._extracted[run_id] = (now, values)

    def _extracted_values(self, run_id: str) -> dict[str, str]:
        with self._extracted_lock:
            entry = self._extracted.get(run_id)
        if entry is None:
            return {}
        stamp, values = entry
        if time.monotonic() - stamp > AI_TOOL_EXTRACTED_TTL_SECONDS:
            return {}
        return dict(values)

    def _self_test_run_name(
        self, scope: _Scope, item_ids: list[str], scenario_ids: list[str]
    ) -> str:
        """执行记录里一眼认得出的自测名字；行不存在时不猜，_launch_run 会校验并报错。"""
        parts: list[str] = []
        if scenario_ids:
            scenario = self.store.find_scenario(scope.tenant, scope.project, scenario_ids[0])
            if scenario is not None:
                parts.append(str(scenario.get("name") or ""))
        if item_ids:
            item = self.store.find_test_item(scope.tenant, scope.project, item_ids[0])
            if item is not None:
                parts.append(str(item.get("name") or ""))
        label = "、".join(part for part in parts if part)
        count = len(item_ids) + len(scenario_ids)
        if count > 1:
            label = f"{label} 等 {count} 条" if label else f"共 {count} 条"
        return f"AI 自测 · {label}" if label else "AI 自测"

    @staticmethod
    def _assertion_tool_rows(rows: Any) -> list[dict[str, Any]]:
        """只回失败的断言；expected / actual 落库时已脱敏，这里只做限长。"""
        out: list[dict[str, Any]] = []
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or row.get("success"):
                continue
            entry: dict[str, Any] = {
                "source": str(row.get("source") or ""),
                "property": str(row.get("property") or ""),
                "operator": str(row.get("operator") or ""),
                "expected": str(row.get("expected") or "")[:200],
                "actual": "" if row.get("actual") is None else str(row.get("actual"))[:200],
            }
            if row.get("error"):
                entry["error"] = str(row.get("error"))[:200]
            out.append(entry)
        return out

    @classmethod
    def _run_result_tool_view(cls, row: dict[str, Any]) -> dict[str, Any]:
        """一条自测结果的模型视图：不给请求 / 响应体，只给判定面（状态、错误、失败断言）与
        提取名单（值是落库掩码——真实值只经 run 级的 extractedVariables 旁路回模型）。"""
        response = row.get("response") if isinstance(row.get("response"), dict) else {}
        kind = str(row.get("kind") or "item")
        view: dict[str, Any] = {
            "kind": kind,
            "id": str(row.get("id") or ""),
            "code": str(row.get("code") or ""),
            "name": str(row.get("name") or ""),
            "status": str(row.get("status") or ""),
            "durationMs": int(row.get("durationMs") or 0),
            "statusCode": response.get("statusCode"),
            "error": str(row.get("error") or "")[:300],
        }
        extracts = [item for item in row.get("extracts") or [] if isinstance(item, dict)]
        if extracts:
            view["extracts"] = [
                {
                    "variable": str(item.get("variable") or "")[:64],
                    "value": str(item.get("value") or "")[:120],
                }
                for item in extracts[:MAX_EXTRACTS]
            ]
        if kind == "scenario":
            steps = [item for item in row.get("steps") or [] if isinstance(item, dict)]
            view["steps"] = [
                {
                    key: value
                    for key, value in cls._run_result_tool_view(step).items()
                    if key != "steps"
                }
                for step in steps[:AI_TOOL_MAX_TARGETS]
            ]
        else:
            view["failedAssertions"] = cls._assertion_tool_rows(row.get("assertions"))
        return view

    def _run_tool_response(self, scope: _Scope, run: dict[str, Any]) -> dict[str, Any]:
        """自测执行的回包：摘要永远在；跑完才附结果的紧凑视图（计数与结果同事务读，口径同
        runs/get 的 _run_page_response）。"""
        page, total, counts = self.store.get_run_results_page(
            scope.tenant, scope.project, run["id"], offset=0, limit=AI_TOOL_MAX_TARGETS
        )
        run = {**run, "passed": counts["passed"], "failed": counts["failed"], "error": counts["error"]}
        summary_keys = (
            "id",
            "code",
            "name",
            "status",
            "total",
            "passed",
            "failed",
            "error",
            "environmentName",
        )
        finished = run["status"] in RUN_FINAL_STATUSES
        response: dict[str, Any] = {
            "run": {key: run[key] for key in summary_keys if key in run},
            "finished": finished,
        }
        if finished:
            response["results"] = [
                self._run_result_tool_view(row) for row in page[:AI_TOOL_MAX_TARGETS]
            ]
            response["resultCount"] = total
            # 旁路的原始提取值（登录 token 等）：模型拿它喂 set_environment_variables。缓存
            # 丢了（进程重启 / TTL 过期）时不给假值——名单在每行的 extracts（掩码）里，
            # 提示模型重跑登录用例即可恢复。
            extracted = self._extracted_values(str(run["id"]))
            if extracted:
                response["extractedVariables"] = extracted
        else:
            response["hint"] = (
                "执行仍在进行：稍等后用 get_run 再查（一次调用可带多个 runIds 合并查询）；"
                "同一执行查了约 10 轮仍未结束时才按未验证处理并继续后面的工作。"
            )
        return response

    @_action("ai/run-cases")
    def _ai_run_cases(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """自测（工具 `run_cases`）：按 ID 执行已保存的接口用例 / 场景用例，复用 runs 管线。

        environmentId 缺省时与页面同一回退（宿主注入的当前环境——生成任务里就是弹窗选的环境
        → 插件旧库默认环境）；都没有时是 invalid_input「请先选择一个执行环境」——模型按提示词
        把它如实标为未验证。启动后立即返回（不等待执行，绝不占住 worker 主循环）：跑没跑完
        都回当前状态，轮询是模型经 get_run 自己做的事。
        """
        version_id = _require_version(payload)
        item_ids = _id_list(payload.get("itemIds"), "itemIds")
        scenario_ids = _id_list(payload.get("scenarioIds"), "scenarioIds")
        if not item_ids and not scenario_ids:
            raise StoreError("invalid_input", "请至少给出一个要执行的接口用例或场景用例 ID。")
        if len(item_ids) + len(scenario_ids) > AI_TOOL_MAX_TARGETS:
            raise StoreError("invalid_input", f"一次自测最多带 {AI_TOOL_MAX_TARGETS} 条。")
        node_id = _text(payload.get("nodeId"))
        result = self._launch_run(
            scope,
            version_id=version_id,
            name=self._self_test_run_name(scope, item_ids, scenario_ids),
            item_ids=item_ids,
            scenario_ids=scenario_ids,
            environment_id=_text(payload.get("environmentId")),
            node_id=node_id,
        )
        run = self.store.get_run(scope.tenant, scope.project, str(result["item"]["id"]))
        resp = self._run_tool_response(scope, run)
        if node_id:
            resp["executionMode"] = "node"
            resp["runId"] = str(run["id"])
            resp["nodeId"] = node_id
        return resp

    @_action("ai/get-run")
    def _ai_get_run(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """轮询自测执行（工具 `get_run`）：零等待——立刻回当前状态与部分计数，不在 worker
        里占用服务通道。`runIds`（≤30 个）把多批执行合并进一次查询；单个 `runId` 兼容旧用法。
        """
        raw_run_ids = payload.get("runIds")
        if isinstance(raw_run_ids, list) and raw_run_ids:
            run_ids: list[str] = []
            for entry in raw_run_ids:
                run_id = _text(entry)
                if run_id and run_id not in run_ids:
                    run_ids.append(run_id)
            if not run_ids:
                raise StoreError("invalid_input", "runIds 里没有可用的执行 ID。")
            if len(run_ids) > AI_TOOL_MAX_RUN_IDS:
                raise StoreError(
                    "invalid_input",
                    f"一次最多查 {AI_TOOL_MAX_RUN_IDS} 个执行，请分批查询。",
                )
            entries: list[dict[str, Any]] = [
                self._run_tool_response(
                    scope, self.store.get_run(scope.tenant, scope.project, run_id)
                )
                for run_id in run_ids
            ]
            pending = sum(1 for entry in entries if not entry["finished"])
            response: dict[str, Any] = {"runs": entries, "pending": pending}
            if pending:
                response["hint"] = (
                    "还有执行未结束：稍等后继续用 get_run 查询这些 runIds；"
                    "同一执行查了约 10 轮仍未结束时才按未验证处理并继续后面的工作。"
                )
            return response
        run_id = _require_id(payload, "runId")
        run = self.store.get_run(scope.tenant, scope.project, run_id)
        return self._run_tool_response(scope, run)

    # ---------- AI generation (docs/FRONTEND-PLUGIN-CONTRACT.md §8) ----------
    #
    # The control plane drives the model batches; these actions only create / expose the job,
    # build one batch's prompt, validate the answer and apply the settled units.

    def _ai_apis_for_version(
        self, scope: _Scope, version_id: str, api_ids: list[str]
    ) -> list[dict[str, Any]]:
        apis: list[dict[str, Any]] = []
        for api_id in api_ids:
            api = self.store.get_api(scope.tenant, scope.project, api_id)
            if str(api.get("versionId") or "") != version_id:
                raise StoreError("invalid_input", "所选接口不属于当前项目版本。")
            apis.append(_ai_api_snapshot(api))
        return apis

    @_action("ai/job-create")
    def _ai_job_create(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        version_id = _require_version(payload)
        mode = _text(payload.get("mode")).lower()
        if mode not in ("cases", "apis"):
            raise StoreError("invalid_input", "mode 必须是 cases 或 apis。")
        api_ids = _id_list(payload.get("apiIds"), "接口")
        if not api_ids:
            raise StoreError("invalid_input", "请选择至少一个接口。")
        apis = self._ai_apis_for_version(scope, version_id, api_ids)
        # 弹窗选择的执行环境随任务落库，自测（run_cases）按它执行：宿主的 HTTP dispatch 已按
        # payload.environmentId 解析好项目环境注入 `_host.environment`，名称在这里抓快照；
        # 没注入（项目里没有这个环境 / 裁剪过的运行时）名称留空，自测按「环境不可达」如实标未验证。
        environment_id = _text(payload.get("environmentId"))[:128]
        environment_name = ""
        if scope.environment is not None and str(scope.environment.get("id") or "") == environment_id:
            environment_name = _text(scope.environment.get("name"))[:100]
        cases: list[dict[str, Any]] = []
        if mode == "cases":
            raw_cases = payload.get("cases")
            if not isinstance(raw_cases, list) or not raw_cases:
                raise StoreError("invalid_input", "请选择至少一条测试用例。")
            seen: set[str] = set()
            for raw in raw_cases:
                case = _ai_case_input(raw)
                if case["versionId"] and case["versionId"] != version_id:
                    raise StoreError("invalid_input", "所选测试用例不属于当前项目版本。")
                if case["id"] in seen:
                    continue
                seen.add(case["id"])
                cases.append(case)
        size = ai_batch_size(mode, _ai_max_prompt_chars(scope))
        job = self.store.create_generation_job(
            tenant_id=scope.tenant,
            project_id=scope.project,
            project_version_id=version_id,
            owner_id=scope.actor_id or scope.actor,
            driver_id=_ai_optional_driver_id(payload),
            mode=mode,
            cases=cases,
            apis=apis,
            batch_size=size,
            language=_language(payload),
            environment_id=environment_id,
            environment_name=environment_name,
        )
        return {"ok": True, "job": _ai_job_view_with_concurrency(job, scope)}

    @_action("ai/job-list-pending")
    def _ai_job_list_pending(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        # Internal action (not in actionPermissions). The dispatch special-cases it before the
        # project check because the startup sweep calls it without a project context; this
        # handler exists so the contract test sees every runner action declared.
        return {
            "ok": True,
            "jobs": self.store.list_pending_generation_jobs(
                tenant_id=None if _to_bool(payload.get("allTenants")) else scope.tenant
            ),
        }

    @_action("ai/job-get")
    def _ai_job_get(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        job = self.store.get_generation_job(
            scope.tenant,
            scope.project,
            _require_version(payload),
            scope.actor_id or scope.actor,
            include_items=not _to_bool(payload.get("summary")),
        )
        return {"ok": True, "job": None if job is None else _ai_job_view_with_concurrency(job, scope)}

    @_action("ai/job-resume")
    def _ai_job_resume(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        job = self.store.resume_generation_job(
            tenant_id=scope.tenant,
            project_id=scope.project,
            project_version_id=_require_version(payload),
            owner_id=scope.actor_id or scope.actor,
            job_id=_ai_job_id(payload),
            driver_id=_ai_optional_driver_id(payload),
            retry_failed=_to_bool(payload.get("retryFailed")),
        )
        if job is None:
            raise StoreError("job_not_found", _JOB_NOT_FOUND_MESSAGE)
        return {"ok": True, "job": _ai_job_view_with_concurrency(job, scope)}

    @_action("ai/job-interrupt")
    def _ai_job_interrupt(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        job = self.store.interrupt_generation_job(
            tenant_id=scope.tenant,
            project_id=scope.project,
            project_version_id=_require_version(payload),
            owner_id=scope.actor_id or scope.actor,
            job_id=_ai_job_id(payload),
            stale_seconds=_bounded_int(payload.get("staleSeconds"), 90, 86_400),
        )
        if job is None:
            raise StoreError("job_not_found", _JOB_NOT_FOUND_MESSAGE)
        return {"ok": True, "job": _ai_job_view_with_concurrency(job, scope)}

    @_action("ai/job-heartbeat")
    def _ai_job_heartbeat(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        job = self.store.heartbeat_generation_job(
            tenant_id=scope.tenant,
            project_id=scope.project,
            project_version_id=_require_version(payload),
            owner_id=scope.actor_id or scope.actor,
            job_id=_ai_job_id(payload),
            driver_id=_ai_driver_id(payload),
        )
        if job is None:
            raise StoreError("job_not_found", _JOB_NOT_FOUND_MESSAGE)
        return {"ok": True}

    @_action("ai/job-cancel")
    def _ai_job_cancel(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        job = self.store.cancel_generation_job(
            tenant_id=scope.tenant,
            project_id=scope.project,
            project_version_id=_require_version(payload),
            owner_id=scope.actor_id or scope.actor,
            job_id=_ai_job_id(payload),
            driver_id=_ai_optional_driver_id(payload),
        )
        if job is None:
            raise StoreError("job_not_found", _JOB_NOT_FOUND_MESSAGE)
        return {"ok": True, "job": _ai_job_view_with_concurrency(job, scope)}

    @_action("ai/job-batch")
    def _ai_job_batch(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """Close one batch: `done` after a tool-mode turn, `failed` for a reported failure.

        Tool mode has no parse step — the model's saves are already in the library — so the
        runner closes the batch here with `status: "done"` (and the turn's closing text in
        `content`, when it sent one). A turn that ran out of steps keeps everything it saved.
        """
        status = _text(payload.get("status")).lower() or "failed"
        if status not in ("done", "failed"):
            raise StoreError("invalid_input", "批次状态只能是 done 或 failed。")
        version_id = _require_version(payload)
        owner_id = scope.actor_id or scope.actor
        before = self.store.get_generation_job(scope.tenant, scope.project, version_id, owner_id)
        if status == "done":
            job = self.store.store_generation_batch_result(
                tenant_id=scope.tenant,
                project_id=scope.project,
                project_version_id=version_id,
                owner_id=owner_id,
                job_id=_ai_job_id(payload),
                batch_index=_ai_batch_index(payload),
                summary=_text(payload.get("content")),
                driver_id=_ai_optional_driver_id(payload),
            )
        else:
            job = self.store.set_generation_batch_failed(
                tenant_id=scope.tenant,
                project_id=scope.project,
                project_version_id=version_id,
                owner_id=owner_id,
                job_id=_ai_job_id(payload),
                batch_index=_ai_batch_index(payload),
                error=_text(payload.get("error")),
                driver_id=_ai_optional_driver_id(payload),
            )
        if job is None:
            raise StoreError("job_not_found", _JOB_NOT_FOUND_MESSAGE)
        self._notify_ai_settled(before, job, scope)
        return {"ok": True, "job": _ai_job_summary(job, scope)}

    @_action("ai/job-state")
    def _ai_job_state(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """Compact job view for the runner: every batch index / status, no result payloads."""
        job = self.store.get_generation_job(
            scope.tenant,
            scope.project,
            _require_version(payload),
            scope.actor_id or scope.actor,
        )
        if job is None:
            return {"ok": True, "job": None}
        return {
            "ok": True,
            "job": {
                "id": job["id"],
                "status": job["status"],
                "driverId": job["driverId"],
                "language": job["language"],
                "applied": job["applied"],
                "appliedCount": job["appliedCount"],
                "applyError": job["applyError"],
                "concurrency": _ai_concurrency(scope),
                "progress": job["progress"],
                "batches": [
                    {"index": int(batch.get("index") or 0), "status": str(batch.get("status") or "")}
                    for batch in job.get("batches") or []
                ],
            },
        }

    @_action("ai/job-mark-applied")
    def _ai_job_mark_applied(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        job = self.store.mark_generation_job_applied(
            tenant_id=scope.tenant,
            project_id=scope.project,
            project_version_id=_require_version(payload),
            owner_id=scope.actor_id or scope.actor,
            job_id=_ai_job_id(payload),
            driver_id=_ai_optional_driver_id(payload),
            applied=_to_bool(payload.get("applied"), default=True),
            count=_bounded_int(payload.get("count"), 0, 100_000),
            error=_text(payload.get("error")),
        )
        if job is None:
            raise StoreError("job_not_found", _JOB_NOT_FOUND_MESSAGE)
        return {"ok": True, "job": _ai_job_summary(job, scope)}

    @_action("ai/job-discard")
    def _ai_job_discard(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        self.store.discard_generation_job(
            tenant_id=scope.tenant,
            project_id=scope.project,
            project_version_id=_require_version(payload),
            owner_id=scope.actor_id or scope.actor,
            job_id=_ai_job_id(payload),
            driver_id=_ai_optional_driver_id(payload),
        )
        return {"ok": True}

    @_action("ai/prepare-generate")
    def _ai_prepare_generate(self, scope: _Scope, payload: dict[str, Any]) -> dict[str, Any]:
        """One batch's prompt.

        The tools the turn may call, and its step budget, come from the manifest's
        `aiJobs.tools` / `maxToolIters` — the runner resolves and authorizes them itself. What
        the version already holds is no longer bundled here: the survey rule in the prompt sends
        the model through `list_scenarios` / `list_test_items` first, so a library of any size
        is seen in full instead of a capped snapshot.
        """
        version_id = _require_version(payload)
        batch = self.store.generation_batch(
            tenant_id=scope.tenant,
            project_id=scope.project,
            project_version_id=version_id,
            owner_id=scope.actor_id or scope.actor,
            job_id=_ai_job_id(payload),
            batch_index=_ai_batch_index(payload),
        )
        if batch is None:
            raise StoreError("job_not_found", _JOB_NOT_FOUND_MESSAGE)
        apis = batch["apis"]
        max_chars = _ai_max_prompt_chars(scope)
        test_accounts = _ai_test_accounts(scope)
        language = batch["language"]
        # 任务指定的执行环境：进提示词钉死自测的 environmentId，并随响应交回宿主 runner，
        # 由它把这个 id 放进批次回合的 body、宿主解析成 `_host.environment` 注入本轮 aiTool。
        environment_id = str(batch.get("environmentId") or "")
        environment_name = str(batch.get("environmentName") or "")
        if batch["mode"] == "cases":
            pack = build_cases_prompt(
                cases=batch["cases"],
                apis=apis,
                version_id=version_id,
                language=language,
                max_chars=max_chars,
                test_accounts=test_accounts,
                environment_id=environment_id,
                environment_name=environment_name,
            )
            codes = [str(case.get("code") or case.get("title") or "") for case in batch["cases"]]
        else:
            pack = build_apis_prompt(
                apis=apis,
                version_id=version_id,
                language=language,
                max_chars=max_chars,
                test_accounts=test_accounts,
                environment_id=environment_id,
                environment_name=environment_name,
            )
            codes = [str(api.get("code") or "") for api in apis]
        return {
            "ok": True,
            **pack,
            "chatTitle": _ai_chat_title(batch["mode"], codes, language),
            "environmentId": environment_id,
        }



    def _notify_ai_settled(
        self, before: dict[str, Any] | None, after: dict[str, Any], scope: _Scope
    ) -> None:
        """One event per settled job (parse / failure writes may settle the last batch)."""
        if before is None or before.get("status") != "running":
            return
        if after.get("status") not in ("done", "partial"):
            return
        progress = after.get("progress") or {}
        scenarios = int(progress.get("scenarioCount") or 0)
        tests = int(progress.get("testItemCount") or 0)
        if scenarios + tests <= 0:
            return
        try:
            self._notifications.put(
                {
                    "event": "ai.generated",
                    "instanceKey": f"ai:{after['id']}",
                    "projectId": scope.project,
                    "actorId": scope.actor_id,
                    "targetId": str(after["id"]),
                    "targetName": f"{scenarios} 个场景用例 / {tests} 个接口用例",
                    "linkQuery": "",
                    "facts": {
                        "scenarios": str(scenarios),
                        "tests": str(tests),
                        "rejected": str(int(progress.get("rejectedCount") or 0)),
                    },
                }
            )
        except Exception as exc:  # noqa: BLE001 - notifications are a side channel only
            print(
                f"[api-testing] notify ai.generated failed ({type(exc).__name__}): {exc}",
                file=sys.stderr,
                flush=True,
            )





def build_worker(runtime: ApiTestingRuntime | None = None) -> PluginWorker:
    """Build the T1 worker on the SDK protocol loop for this plugin's actions."""
    active = runtime or ApiTestingRuntime()
    worker = PluginWorker(
        PLUGIN_ID,
        PLUGIN_VERSION,
        # The runtime degrades every result with domain-aware clipping (`_fit_frame`) to the
        # same 900 KB result budget; keep that path instead of the SDK's opaque frame guard.
        frame_budget_bytes=None,
        notifications=active.notifications,
    )

    def handle_action(ctx: ActionContext) -> dict[str, Any]:
        return active.handle_invoke(
            ctx.action,
            ctx.payload,
            tenant=ctx.tenant,
            host=ctx.host,
            host_files=ctx.host_files,
            host_node_http=ctx.node_http,
        )

    for action_name in _HANDLERS:
        worker.register_action(action_name, handle_action)
    return worker


def main() -> None:
    build_worker().run()


if __name__ == "__main__":
    main()
