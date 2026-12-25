"""SQLite (WAL) persistence and on-disk screenshot artifact store for WHartTest UI Automation.

All rows carry ``tenant_id`` and ``project_id`` and every query filters strictly on both.
Page objects, cases, suites, and execution runs are version-scoped (``project_version_id``).
The ``environments`` table is legacy: environment configuration moved to the project
environments of the base platform and the table is no longer written; it is read once (names and
addresses only) for the migration notice. Screenshots are written under
``WHARTTEST_PLUGIN_DATA_DIR/artifacts/`` and referenced by ID so JSON-RPC frames stay well
below the host's 1 MiB line limit. Inspect screenshots have no run record to delete, so they
are bounded per project by count and TTL and pruned on save (WHTEST-962).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

DB_FILENAME = "ui_automation.sqlite3"
# artifacts.storage：产物的落盘形态登记。当前所有产物（截图与 trace zip）都按文件落盘到
# artifacts_dir 并以 rel_path 引用（WHTEST-962：避免大产物撑爆 T1 单帧），所以写入恒为
# 'file'；列本身用于产物形态的显式登记（在线回放路由只放行 storage='file' 的行），
# 预留 'db' 形态而不改既有读路径。旧库缺列时原地补列、旧行一律按 'file' 兼容读。
ARTIFACT_STORAGE_FILE = "file"
DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200
MAX_HISTORY = 50
MAX_STEPS_PER_CASE = 100
MAX_CASES_PER_SUITE = 200
MAX_ARTIFACT_BYTES = 550 * 1024  # keep single screenshot well under 1 MiB after base64
# WHTEST-1410: 流式拷贝的块大小（save_artifact_from_file）——trace zip 上限 500 MiB，
# 按块拷贝让峰值内存只有一块，而不是整个文件。
_ARTIFACT_COPY_CHUNK_BYTES = 1024 * 1024
# WHTEST-962: inspect screenshots (run_id="inspect") have no run record whose deletion would
# clean them, so they are bounded per project by count and age, pruned on each inspect save.
INSPECT_ARTIFACT_MAX_COUNT = 100
INSPECT_ARTIFACT_TTL_SECONDS = 7 * 24 * 3600
# Orphan sweep grace: a concurrent save may have written its file but not inserted the row yet.
INSPECT_ORPHAN_GRACE_SECONDS = 3600

PRIORITIES = ("P0", "P1", "P2")
# 页面 AI 任务「进行中」占位（与需求插件 ai_page_runs 同一套语义，t-1122）：
# kind=casegen_job / repair_job / goal_suggest_job / locator_suggest_job 的行按发起人隔离，
# 页面转交（handoffPending）由对话工具原子认领（t-1208 修复 kind=repair_job 钥匙
# ui-repair:{run}:{case}；t-1209 目标 / 定位器推荐 kind=goal_suggest_job / locator_suggest_job）。
# 租期 / 容量口径与需求插件一致（PAGE_RUN_LEASE_SECONDS 三方共用：页面判活、工具续租）。
PAGE_RUN_KINDS = frozenset({"casegen_job", "repair_job", "goal_suggest_job", "locator_suggest_job"})
# 结果消费类占位：对话工具把生成结果回填 progress（status=done / error）供页面轮询取回。转交回合
# 结束时的收口对它们写可读失败、行留给页面消费后删；其余 kind 只是「进行中」互斥占位，收口即删行。
PAGE_RUN_RESULT_KINDS = frozenset({"goal_suggest_job", "locator_suggest_job"})
PAGE_RUN_LEASE_SECONDS = 150
PAGE_RUN_MAX_PROGRESS_BYTES = 64 * 1024
PAGE_RUN_MAX_PER_OWNER = 20
# cases/list「最近执行状态」只认这三个用例级结果（skipped 是被失败策略跳过、不算执行）。
CASE_EXEC_STATUSES = ("passed", "failed", "error")
# 「最近执行状态」回扫窗口：按 created_at DESC 只看最近 200 条执行记录（可调常量），
# 首见即最新；窗口外的旧执行不再参与，避免大历史全量解析。
LATEST_EXEC_RUN_SCAN_LIMIT = 200
# whart-ui 执行目标（t-970）：用例级存储的自然语言目标。执行时非空且未过期直接用（省生成时间）；
# 为空或过期由模型按用例最新内容生成。存储目标是最终文本，执行时不再做变量替换。
MAX_GOAL_CHARS = 2000
# 用例 ↔ 需求关联（参照 test-cases 同构实现）：需求主数据归需求管理插件，本插件只在
# ui_cases.requirement_ids_json 存「引用快照」({id, code, title} + 可选来源文档 / 模块坐标)，
# 由页面经 requirements.list@1（optionalConsumes 弱依赖）选中后随保存载荷传入。快照式限长：
# 超长文本截断而非报错（展示元数据丢半个字不致命），形状错误才拒绝（fail-closed）。
MAX_REQUIREMENT_LINKS = 50
MAX_REF_ID = 128
MAX_REF_CODE = 64
MAX_REF_TITLE = 300
MAX_REF_DOC_NAME = 200
MAX_REF_MODULE_NAME = 200
# 模块名称长度上限（目录实体与用例上的模块名文本同一口径）。
MAX_MODULE_NAME = 120
# 目录链（modulePath，AI 按测试用例生成时复制来源目录结构）的层数上限：来源在别的插件，
# 超出部分截断而不是报错，异常深的来源不会在 UI 自动化里长出无限层目录。
MAX_MODULE_PATH_DEPTH = 8
# 列表行携带的关联需求预览条数（requirementCount 保留真实总数，详情行不带上限）。
_LIST_REQUIREMENT_PREVIEWS = 5
# cases/list 需求筛选的 id 上限（树分组点击一次可带整组 id，与 test-cases 同量级）。
MAX_FILTER_REQUIREMENT_IDS = 300
CASE_ORIGINS = ("manual", "ai", "interop")
RUN_ACTIVE_STATUSES = ("queued", "running")
RUN_FINAL_STATUSES = ("done", "cancelled", "failed")
# 项目执行排队上限（WHTEST-2404）：同项目在途执行记录（queued+running）的最大并发条数。
# 旧口径是「项目级单活动执行」直接拒绝第二个发起（run_in_progress）；现在改为排队等待，
# 超过上限才拒绝，防止无界堆积挤占名额。
RUN_QUEUE_LIMIT = 5
# 项目概览「最近执行通过率趋势」取最近多少条已结束的执行记录（一个点一条）。
LOCATOR_STRATEGIES = ("css", "xpath", "testid", "role", "text", "label", "placeholder")
STEP_ACTIONS = (
    "goto",
    "click",
    "dblclick",
    "fill",
    "type",
    "clear",
    "upload",
    "press",
    "select",
    "check",
    "uncheck",
    "hover",
    "wait",
    "scroll",
    "screenshot",
    "extract",
    "assert",
    "ai_hint",
)
ASSERT_TYPES = (
    "visible",
    "hidden",
    "enabled",
    "disabled",
    "checked",
    "textContains",
    "textEquals",
    "valueEquals",
    "attrEquals",
    "urlContains",
    "urlEquals",
    "titleContains",
    "countEquals",
)
EXTRACT_SOURCES = ("text", "value", "attr", "url", "title", "count")

_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}\Z")
_INTERRUPTED_MESSAGE = "插件进程重启，执行被中断"
_LOCK = threading.RLock()


class StoreError(Exception):
    """Domain validation, not-found, or state error surfaced cleanly to JSON-RPC."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# ---------- small helpers ----------


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc_now_ms() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex[:12]}"


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _loads(raw: Any, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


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


def _require_text(raw: Any, label: str, *, max_len: int = 200) -> str:
    text = str(raw or "").strip()
    if not text:
        raise StoreError("invalid_input", f"缺少{label}。")
    if len(text) > max_len:
        raise StoreError("invalid_input", f"{label}长度不能超过 {max_len} 字符。")
    return text


def _opt_text(raw: Any, *, max_len: int = 5000) -> str:
    text = str(raw or "").strip()
    if len(text) > max_len:
        raise StoreError("invalid_input", f"文本长度不能超过 {max_len} 字符。")
    return text


def _paging(page: Any, page_size: Any) -> tuple[int, int]:
    try:
        current = max(1, int(page or 1))
    except (TypeError, ValueError):
        current = 1
    try:
        size = max(1, min(MAX_PAGE_SIZE, int(page_size or DEFAULT_PAGE_SIZE)))
    except (TypeError, ValueError):
        size = DEFAULT_PAGE_SIZE
    return current, size


def _like(keyword: str) -> str:
    escaped = re.sub(r"([\\%_])", r"\\\1", str(keyword).strip().lower())
    return f"%{escaped}%"


def _resolve_sort(
    sort_by: Any,
    sort_dir: Any,
    allowed: dict[str, str] | frozenset[str],
    default_key: str,
    default_dir: str = "desc",
) -> tuple[str, str]:
    """校验列表排序字段 / 方向：白名单外的字段整体回落默认排序，非法方向回落默认方向。

    排序表达式只从白名单映射读取，绝不把请求参数拼进 SQL。
    """
    key = str(sort_by or "").strip()
    if key not in allowed:
        return default_key, default_dir
    raw_dir = str(sort_dir or "").strip().lower()
    direction = raw_dir if raw_dir in ("asc", "desc") else default_dir
    return key, direction


def _sort_order_sql(expr: str, direction: str, tiebreak: str) -> str:
    """拼白名单表达式 + 方向与稳定 tiebreaker（主键同值时跨页不重不漏）。"""
    dir_sql = "DESC" if direction == "desc" else "ASC"
    return f"{expr} {dir_sql} NULLS LAST, {tiebreak}"


# 列表排序白名单（字段 key → SQLite 表达式）：表达式只来自本表映射，不接收用户输入；
# 白名单外字段 / 非法方向由 _resolve_sort 回落默认排序（updated_at / created_at 倒序）。
_CASE_STEP_COUNT_SQL = (
    "CASE WHEN json_valid(steps_json) THEN "
    "CASE WHEN json_type(steps_json) = 'array' THEN json_array_length(steps_json) ELSE 0 END "
    "ELSE 0 END"
)
_SUITE_CASE_COUNT_SQL = (
    "CASE WHEN json_valid(case_ids_json) THEN "
    "CASE WHEN json_type(case_ids_json) = 'array' THEN json_array_length(case_ids_json) ELSE 0 END "
    "ELSE 0 END"
)
_CASE_SORT_EXPRESSIONS: dict[str, str] = {
    "code": "LOWER(code)",
    "name": "LOWER(name)",
    "module": "LOWER(module)",
    "priority": "priority",
    "stepCount": _CASE_STEP_COUNT_SQL,
    "updatedAt": "updated_at",
    "versionId": "project_version_id",
}
# latestExec 是 runs 聚合派生列，不在 SQL 列上，由 list_cases 在分页前单独排序。
_CASE_SORT_KEYS = frozenset({*_CASE_SORT_EXPRESSIONS, "latestExec"})
_CASE_DEFAULT_SORT = "updatedAt"
_CASE_DEFAULT_SORT_DIR = "desc"
_SUITE_SORT_EXPRESSIONS: dict[str, str] = {
    "code": "LOWER(code)",
    "name": "LOWER(name)",
    "caseCount": _SUITE_CASE_COUNT_SQL,
    "stopOnFail": "stop_on_fail",
    "updatedAt": "updated_at",
}
_SUITE_DEFAULT_SORT = "updatedAt"
_SUITE_DEFAULT_SORT_DIR = "desc"
_RUN_SORT_EXPRESSIONS: dict[str, str] = {
    "code": "LOWER(code)",
    "name": "LOWER(name)",
    "status": "status",
    "nodeName": "LOWER(node_name)",
    "progress": "CASE WHEN total > 0 THEN CAST(passed AS REAL) / total ELSE NULL END",
    "durationMs": (
        "CASE WHEN started_at IS NULL OR started_at = '' THEN 0 "
        "WHEN finished_at IS NOT NULL AND finished_at != '' THEN "
        "MAX(0, CAST(ROUND((julianday(finished_at) - julianday(started_at)) * 86400000) AS INTEGER)) "
        "WHEN status IN ('queued', 'running') THEN "
        "MAX(0, CAST(ROUND((julianday('now') - julianday(started_at)) * 86400000) AS INTEGER)) "
        "ELSE 0 END"
    ),
    "startedAt": "COALESCE(NULLIF(started_at, ''), created_at)",
    "createdAt": "created_at",
}
_RUN_DEFAULT_SORT = "createdAt"
_RUN_DEFAULT_SORT_DIR = "desc"
# 稳定 tiebreaker：code 在租户 / 项目内由 code_counters 递增保证唯一，id 兜底成严格全序。
_LIST_SORT_TIEBREAK = "code DESC, id ASC"


def _sort_case_ids_by_latest_exec(
    rows: list[sqlite3.Row],
    latest: dict[str, dict[str, str]],
    direction: str,
) -> list[str]:
    """latestExec 排序：有执行结果的在前（缺席恒排尾），方向只作用于状态序，同状态沿用默认 tiebreak。"""
    ranks = {"passed": 0, "failed": 1, "error": 2}
    # 默认 tiebreak = code DESC, id ASC：两次稳定排序（先 id 升序，再 code 降序）。
    ordered = sorted(rows, key=lambda row: str(row["id"]))
    ordered.sort(key=lambda row: str(row["code"] or ""), reverse=True)
    present: list[sqlite3.Row] = []
    absent: list[sqlite3.Row] = []
    for row in ordered:
        status = str((latest.get(str(row["id"])) or {}).get("status") or "")
        if status in ranks:
            present.append(row)
        else:
            absent.append(row)
    present.sort(
        key=lambda row: ranks[str(latest[str(row["id"])]["status"])],
        reverse=direction == "desc",
    )
    return [str(row["id"]) for row in present] + [str(row["id"]) for row in absent]


def _bounded_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        num = default if value is None or value == "" else int(value)
    except (TypeError, ValueError):
        num = default
    return max(minimum, min(maximum, num))


def _parse_ts(text: str | None) -> datetime | None:
    if not text:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    return None


def _elapsed_ms(started_at: str | None, finished_at: str | None, status: str) -> int | None:
    start = _parse_ts(started_at)
    if start is None:
        return None
    end = _parse_ts(finished_at)
    if end is None:
        end = datetime.now(UTC) if status in RUN_ACTIVE_STATUSES else None
    if end is None:
        return None
    return max(0, int((end - start).total_seconds() * 1000))


def normalize_priority(raw: Any, default: str = "P1") -> str:
    text = str(raw or default).strip().upper()
    return text if text in PRIORITIES else default


def normalize_tags(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",")]
    elif isinstance(raw, list):
        items = [str(part or "").strip() for part in raw]
    else:
        raise StoreError("invalid_input", "标签必须是字符串或数组。")
    cleaned: list[str] = []
    for tag in items:
        if not tag:
            continue
        if len(tag) > 32:
            raise StoreError("invalid_input", "单个标签长度不能超过 32 字符。")
        if tag not in cleaned:
            cleaned.append(tag)
        if len(cleaned) > 20:
            raise StoreError("invalid_input", "标签最多 20 个。")
    return cleaned


_VOLATILE_ID_SELECTOR_RE = re.compile(
    r"#(?P<id>:r[0-9a-z]+:|(?:rc_|el-id-|mui-|radix-|headlessui-|ant-[a-z]+-[0-9]+)[A-Za-z0-9_-]*|[0-9a-f]{8,})",
    re.IGNORECASE,
)


def find_volatile_id_in_locator(locator: dict[str, Any] | None) -> str | None:
    """Return the matched volatile framework-generated ID selector (e.g. ``#el-id-1234-5``), or None."""
    if not isinstance(locator, dict):
        return None
    strategy = str(locator.get("strategy") or "css").strip().lower()
    value = str(locator.get("value") or "").strip()
    if not value or strategy not in ("css", "xpath"):
        return None
    match = _VOLATILE_ID_SELECTOR_RE.search(value)
    if match:
        return match.group(0)
    if strategy == "xpath":
        attr_match = re.search(
            r"@id\s*=\s*['\"](:r[0-9a-z]+:|(?:rc_|el-id-|mui-|radix-|headlessui-|ant-[a-z]+-[0-9]+)[A-Za-z0-9_-]*|[0-9a-f]{8,})['\"]",
            value,
            re.IGNORECASE,
        )
        if attr_match:
            return attr_match.group(1)
    return None


def normalize_locator(raw: Any, *, allow_empty: bool = False) -> dict[str, str]:
    if raw is None:
        if allow_empty:
            return {"strategy": "css", "value": ""}
        raise StoreError("invalid_input", "缺少元素定位器。")
    if not isinstance(raw, dict):
        raise StoreError("invalid_input", "定位器必须是对象。")
    strategy = str(raw.get("strategy") or "css").strip().lower()
    if strategy not in LOCATOR_STRATEGIES:
        raise StoreError("invalid_input", f"不支持的定位策略：{strategy}。")
    value = str(raw.get("value") or "").strip()
    if not value and not allow_empty:
        raise StoreError("invalid_input", "定位器表达式不能为空。")
    if len(value) > 1000:
        raise StoreError("invalid_input", "定位器表达式长度不能超过 1000 字符。")
    return {"strategy": strategy, "value": value}


def normalize_steps(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise StoreError("invalid_input", "步骤必须是数组。")
    if len(raw) > MAX_STEPS_PER_CASE:
        raise StoreError("invalid_input", f"单条用例最多 {MAX_STEPS_PER_CASE} 个步骤。")
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise StoreError("invalid_input", f"第 {idx} 步格式不正确。")
        action = str(item.get("action") or "").strip()
        if action not in STEP_ACTIONS:
            raise StoreError("invalid_input", f"第 {idx} 步动作不支持：{action}。")
        locator_raw = item.get("locator")
        locator = (
            normalize_locator(locator_raw, allow_empty=True)
            if isinstance(locator_raw, dict)
            else {"strategy": "css", "value": ""}
        )
        assert_type = str(item.get("assertType") or "").strip()
        if action == "assert":
            if not assert_type:
                assert_type = "visible"
            if assert_type not in ASSERT_TYPES:
                raise StoreError("invalid_input", f"第 {idx} 步断言类型不支持：{assert_type}。")
        extract_source = str(item.get("extractSource") or "").strip()
        if action == "extract":
            if not extract_source:
                extract_source = "text"
            if extract_source not in EXTRACT_SOURCES:
                raise StoreError("invalid_input", f"第 {idx} 步提取来源不支持：{extract_source}。")
            extract_var = str(item.get("extractVar") or "").strip()
            if not extract_var or not _VAR_NAME_RE.match(extract_var):
                raise StoreError("invalid_input", f"第 {idx} 步提取变量名不合法。")
        else:
            extract_var = str(item.get("extractVar") or "").strip()
        file_id = str(item.get("fileId") or "").strip()
        file_name = _opt_text(item.get("fileName"), max_len=200)
        if action == "upload":
            if not str(locator.get("value") or "").strip():
                raise StoreError("invalid_input", f"第 {idx} 步上传动作缺少文件输入框定位器。")
            if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z", file_id):
                raise StoreError("invalid_input", f"第 {idx} 步上传动作缺少有效的已上传文件。")
            if not file_name:
                file_name = "file"
        else:
            file_id = ""
            file_name = ""
        step_id = str(item.get("id") or "").strip() or _new_id("st")
        step_row: dict[str, Any] = {
            "id": step_id,
            "no": idx,
            "name": _opt_text(item.get("name"), max_len=200),
            "action": action,
            "pageId": str(item.get("pageId") or "").strip(),
            "elementId": str(item.get("elementId") or "").strip(),
            "locator": locator,
            "value": _opt_text(item.get("value"), max_len=4000),
            "expected": _opt_text(item.get("expected"), max_len=2000),
            "assertType": assert_type,
            "attrName": _opt_text(item.get("attrName"), max_len=120),
            "extractSource": extract_source,
            "extractVar": extract_var,
            "timeoutMs": _bounded_int(item.get("timeoutMs"), 0, 0, 120_000),
            "screenshot": _to_bool(item.get("screenshot"), default=False),
            "continueOnFail": _to_bool(item.get("continueOnFail"), default=False),
            "disabled": _to_bool(item.get("disabled"), default=False),
            "note": _opt_text(item.get("note"), max_len=500),
        }
        if action == "upload":
            step_row["fileId"] = file_id
            step_row["fileName"] = file_name
        out.append(step_row)
    return out


def normalize_whart_ui_goal(raw: Any) -> str:
    """whart-ui 执行目标：可空文本，长度上限 MAX_GOAL_CHARS（空值归一为空串）。"""
    text = str(raw if raw is not None else "").strip()
    if len(text) > MAX_GOAL_CHARS:
        raise StoreError("invalid_input", f"whart-ui 执行目标长度不能超过 {MAX_GOAL_CHARS} 字符。")
    return text


# ---------- requirement link snapshots（用例 ↔ 需求，参照 test-cases 同构） ----------


def _clean_ref_id(value: Any, field: str) -> str:
    """关联需求 id：1-128 字符且不含控制字符（id 来自需求管理插件，按原样精确匹配）。"""
    text = value.strip() if isinstance(value, str) else ""
    if not text or len(text) > MAX_REF_ID or any(ord(ch) < 32 or ch == "\x7f" for ch in text):
        raise StoreError("invalid_input", f"缺少有效的{field}。")
    return text


def _ref_snapshot_text(value: Any, limit: int) -> str:
    """快照文本字段（code / title / 文档名 / 模块名）：任意标量收下，超长截断不报错。"""
    if isinstance(value, (dict, list)):
        return ""
    return str(value or "").strip()[:limit]


def _ref_snapshot_id(value: Any) -> str:
    """快照的可选坐标 id（documentId / moduleId）：空 / 形状不对归空串（仅展示用坐标）。"""
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text or len(text) > MAX_REF_ID or any(ord(ch) < 32 or ch == "\x7f" for ch in text):
        return ""
    return text


def _normalize_requirement_ref(entry: Any) -> dict[str, str] | None:
    """一条关联需求快照：对象带 {id, code, title} 与可选 {documentId, documentName, moduleId,
    moduleName}（坐标仅在非空时落库）；裸字符串是旧形态（只知道 id），补空 code / title。
    其余形状返回 None（由调用方决定是否拒绝）。"""
    ref: dict[str, str]
    if isinstance(entry, str):
        ref = {"id": _clean_ref_id(entry, "关联需求"), "code": "", "title": ""}
    elif isinstance(entry, dict):
        ref = {
            "id": _clean_ref_id(entry.get("id"), "关联需求"),
            "code": _ref_snapshot_text(entry.get("code"), MAX_REF_CODE),
            "title": _ref_snapshot_text(entry.get("title"), MAX_REF_TITLE),
        }
        document_id = _ref_snapshot_id(entry.get("documentId"))
        document_name = _ref_snapshot_text(entry.get("documentName"), MAX_REF_DOC_NAME)
        if document_id:
            ref["documentId"] = document_id
        if document_name:
            ref["documentName"] = document_name
        module_id = _ref_snapshot_id(entry.get("moduleId"))
        module_name = _ref_snapshot_text(entry.get("moduleName"), MAX_REF_MODULE_NAME)
        if module_id:
            ref["moduleId"] = module_id
        if module_name:
            ref["moduleName"] = module_name
    else:
        return None
    return ref


def normalize_requirement_refs(value: Any) -> list[dict[str, str]]:
    """关联需求数组：快照对象与旧形态 id 字符串可在同一数组混收；重复 id 折叠到首个、保序。
    形状错误才报 invalid_input，超长文本截断（快照式限长）。"""
    if value is None:
        return []
    if not isinstance(value, list):
        raise StoreError("invalid_input", "关联需求必须是数组。")
    if len(value) > MAX_REQUIREMENT_LINKS:
        raise StoreError("invalid_input", f"关联需求不能超过 {MAX_REQUIREMENT_LINKS} 条。")
    refs: list[dict[str, str]] = []
    seen: set[str] = set()
    for entry in value:
        ref = _normalize_requirement_ref(entry)
        if ref is None:
            raise StoreError("invalid_input", "关联需求条目必须是对象或需求 ID 字符串。")
        if ref["id"] in seen:
            continue
        seen.add(ref["id"])
        refs.append(ref)
    return refs


def requirement_field_input(payload: dict[str, Any]) -> list[dict[str, str]]:
    """保存载荷的关联需求字段：`requirements`（快照对象）优先，回落旧形态 `requirementIds`
    （id 字符串）；两者都缺返回 []。手工保存与 AI 生成落库（cases/apply-ai）共用这一个入口。"""
    if payload.get("requirements") is not None:
        return normalize_requirement_refs(payload["requirements"])
    if payload.get("requirementIds") is not None:
        return normalize_requirement_refs(payload["requirementIds"])
    return []


def load_requirement_refs(raw: Any) -> list[dict[str, Any]]:
    """ui_cases.requirement_ids_json → [{id, code, title[, documentId, documentName]
    [, moduleId, moduleName]}]。容忍损坏：非 JSON / 非数组 / 缺 id 的条目一律跳过，
    任何历史形态都不能让用例不可读。"""
    if not isinstance(raw, str):
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    refs: list[dict[str, Any]] = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        ref_id = str(entry.get("id") or "").strip()
        if not ref_id:
            continue
        ref: dict[str, Any] = {
            "id": ref_id,
            "code": str(entry.get("code") or ""),
            "title": str(entry.get("title") or ""),
        }
        for key in ("documentId", "documentName", "moduleId", "moduleName"):
            value = str(entry.get(key) or "")
            if value:
                ref[key] = value
        refs.append(ref)
    return refs


# ---------- store ----------


class UiAutomationStore:
    """SQLite (WAL) store + artifact directory isolated under ``WHARTTEST_PLUGIN_DATA_DIR``."""

    def __init__(self, data_dir: Path | str | None = None) -> None:
        base = data_dir or os.environ.get("WHARTTEST_PLUGIN_DATA_DIR") or "./.ui-automation-data"
        self.data_dir = Path(base).resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.artifacts_dir = self.data_dir / "artifacts"
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / DB_FILENAME
        self._init_db()

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        with _LOCK:
            conn = sqlite3.connect(str(self.db_path), timeout=30.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def _init_db(self) -> None:
        with self._conn() as conn:
            # t-1182：ui_modules 的一次性回填标记要先于建表判断（executescript 之后表必存在），
            # 只有「本库首次建表」才把存量用例的非空 DISTINCT module 回填成模块行；重开已建表
            # 的库不回填，避免把运行期已改名 / 已删除的模块复活。
            modules_table_new = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'ui_modules'"
                ).fetchone()
                is None
            )
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS code_counters (
                    tenant_id TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    seq INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (tenant_id, project_id, kind)
                );

                -- Legacy (kept, never written again): environment configuration moved to the
                -- project environments of the base platform. Only id / name / base_url / is_default
                -- are still read, for the one-time migration notice and the name/address mapping.
                CREATE TABLE IF NOT EXISTS environments (
                    id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    base_url TEXT NOT NULL DEFAULT '',
                    browser TEXT NOT NULL DEFAULT 'chromium',
                    headless INTEGER NOT NULL DEFAULT 1,
                    viewport_width INTEGER NOT NULL DEFAULT 1440,
                    viewport_height INTEGER NOT NULL DEFAULT 900,
                    timeout_ms INTEGER NOT NULL DEFAULT 15000,
                    slow_mo_ms INTEGER NOT NULL DEFAULT 0,
                    ignore_https_errors INTEGER NOT NULL DEFAULT 0,
                    variables_json TEXT NOT NULL DEFAULT '[]',
                    is_default INTEGER NOT NULL DEFAULT 0,
                    created_by TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_ua_env_scope ON environments (tenant_id, project_id);

                CREATE TABLE IF NOT EXISTS ui_cases (
                    id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    project_version_id TEXT NOT NULL,
                    code TEXT NOT NULL,
                    name TEXT NOT NULL,
                    module TEXT NOT NULL DEFAULT '',
                    -- 目录归属的关联键（ui_modules.id）；module 是末级目录名的冗余文本。存量库经
                    -- 下方 ALTER TABLE 原地补列并按模块名回填。
                    module_id TEXT NOT NULL DEFAULT '',
                    priority TEXT NOT NULL DEFAULT 'P1',
                    -- 评审流转已整体移除（用例只看执行结果）：status 列按历史数据口径保留
                    -- （存量行原值不动、新行落默认 'draft'），读投影 / 更新 / 筛选都不再读写它。
                    status TEXT NOT NULL DEFAULT 'draft',
                    origin TEXT NOT NULL DEFAULT 'manual',
                    description TEXT NOT NULL DEFAULT '',
                    preconditions TEXT NOT NULL DEFAULT '',
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    steps_json TEXT NOT NULL DEFAULT '[]',
                    -- 用例 ↔ 需求关联（参照 test-cases）：需求管理插件的引用快照数组，
                    -- 本插件不存需求主数据；存量库经下方 ALTER TABLE 原地补列。
                    requirement_ids_json TEXT NOT NULL DEFAULT '[]',
                    source_ref_json TEXT NOT NULL DEFAULT '{}',
                    history_json TEXT NOT NULL DEFAULT '[]',
                    -- whart-ui 执行目标（t-970）：非空且未过期时执行直接用；TEXT 允许 NULL，
                    -- 存量迁移（ALTER TABLE ADD COLUMN）旧行即 NULL，读路径按空串归一。
                    whart_ui_goal TEXT,
                    whart_ui_goal_stale INTEGER NOT NULL DEFAULT 0,
                    created_by TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_ua_cases_scope
                    ON ui_cases (tenant_id, project_id, project_version_id);

                CREATE TABLE IF NOT EXISTS test_suites (
                    id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    project_version_id TEXT NOT NULL,
                    code TEXT NOT NULL,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    case_ids_json TEXT NOT NULL DEFAULT '[]',
                    stop_on_fail INTEGER NOT NULL DEFAULT 0,
                    created_by TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_ua_suites_scope
                    ON test_suites (tenant_id, project_id, project_version_id);

                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    project_version_id TEXT NOT NULL,
                    code TEXT NOT NULL,
                    name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    environment_id TEXT NOT NULL DEFAULT '',
                    environment_name TEXT NOT NULL DEFAULT '',
                    node_id TEXT NOT NULL DEFAULT '',
                    node_name TEXT NOT NULL DEFAULT '',
                    browser TEXT NOT NULL DEFAULT 'chromium',
                    headless INTEGER NOT NULL DEFAULT 1,
                    -- 执行引擎（playwright | whart-ui）：旧库列缺失时按 playwright 读。
                    engine TEXT NOT NULL DEFAULT 'playwright',
                    case_ids_json TEXT NOT NULL DEFAULT '[]',
                    suite_ids_json TEXT NOT NULL DEFAULT '[]',
                    total INTEGER NOT NULL DEFAULT 0,
                    passed INTEGER NOT NULL DEFAULT 0,
                    failed INTEGER NOT NULL DEFAULT 0,
                    error INTEGER NOT NULL DEFAULT 0,
                    skipped INTEGER NOT NULL DEFAULT 0,
                    results_json TEXT NOT NULL DEFAULT '[]',
                    error_message TEXT NOT NULL DEFAULT '',
                    created_by TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    finished_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_ua_runs_scope
                    ON runs (tenant_id, project_id, project_version_id);

                CREATE TABLE IF NOT EXISTS artifacts (
                    id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    run_id TEXT NOT NULL DEFAULT '',
                    mime_type TEXT NOT NULL DEFAULT 'image/jpeg',
                    rel_path TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    filename TEXT NOT NULL DEFAULT '',
                    storage TEXT NOT NULL DEFAULT 'file',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_ua_artifacts_run
                    ON artifacts (tenant_id, project_id, run_id);

                -- AI 生成用例草稿（生成键 = 来源类型 + 关键参数摘要，同键唯一）。
                CREATE TABLE IF NOT EXISTS ai_case_gen_drafts (
                    id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    owner_id TEXT NOT NULL,
                    gen_key TEXT NOT NULL,
                    source_kind TEXT NOT NULL DEFAULT 'manual',
                    request_json TEXT NOT NULL DEFAULT '{}',
                    source_label TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'running',
                    result_json TEXT NOT NULL DEFAULT '',
                    error_message TEXT NOT NULL DEFAULT '',
                    started_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (tenant_id, project_id, owner_id, gen_key)
                );
                CREATE INDEX IF NOT EXISTS idx_ua_ai_drafts_owner
                    ON ai_case_gen_drafts (tenant_id, project_id, owner_id, updated_at DESC);

                -- 目录实体（t-1182 模块 → 目录树）：用例按 ui_cases.module_id 归属，module 文本是
                -- 末级目录名的冗余副本（改名 / 删除由写路径连带改写用例）；存量非空模块名在首次
                -- 建表时一次性回填成目录行（见下方回填逻辑）。
                -- 层级（t-1242）：parent_id 可空 = 顶级。名称只在同一上级下唯一（下方的
                -- idx_ua_modules_sibling_unique）：按测试用例生成时要原样复制来源目录结构，不同
                -- 文档下的同名功能模块必须能并存；旧库的项目内唯一表约束由启动迁移重建掉。
                CREATE TABLE IF NOT EXISTS ui_modules (
                    id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    parent_id TEXT,
                    sort INTEGER NOT NULL DEFAULT 0,
                    created_by TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_ua_modules_scope
                    ON ui_modules (tenant_id, project_id, sort);

                -- 页面 AI 任务「进行中」占位（t-1122，与需求插件 ai_page_runs 同语义）：
                -- 只存 running 一态，收尾由发起方删行；行按发起人隔离，跨页并发防护与
                -- 「页面转交占位 → 对话工具原子认领」都以本表为唯一事实源。
                CREATE TABLE IF NOT EXISTS ui_page_runs (
                    id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    owner_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    run_key TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'running',
                    progress_json TEXT NOT NULL DEFAULT '',
                    started_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (tenant_id, project_id, owner_id, kind, run_key)
                );
                CREATE INDEX IF NOT EXISTS idx_ua_page_runs_owner
                    ON ui_page_runs (tenant_id, project_id, owner_id, kind, updated_at DESC);
                """
            )
            # Databases created before execution nodes exist keep their runs table (CREATE TABLE IF
            # NOT EXISTS never touches it): add the node snapshot columns in place.
            run_columns = {str(row["name"]) for row in conn.execute("PRAGMA table_info(runs)").fetchall()}
            for column in ("node_id", "node_name", "engine"):
                if column not in run_columns:
                    conn.execute(
                        f"ALTER TABLE runs ADD COLUMN {column} TEXT NOT NULL "
                        + ("DEFAULT 'playwright'" if column == "engine" else "DEFAULT ''")
                    )
            # Databases created before trace artifacts carry a download filename: add the column
            # in place; old rows keep '' and the client falls back to an id-based name.
            art_columns = {str(row["name"]) for row in conn.execute("PRAGMA table_info(artifacts)").fetchall()}
            if "filename" not in art_columns:
                conn.execute("ALTER TABLE artifacts ADD COLUMN filename TEXT NOT NULL DEFAULT ''")
            if "storage" not in art_columns:
                # 旧行全部是文件产物（rel_path 落盘），原地补列默认即 'file'，读路径零变化。
                conn.execute(f"ALTER TABLE artifacts ADD COLUMN storage TEXT NOT NULL DEFAULT '{ARTIFACT_STORAGE_FILE}'")
            # t-970: databases created before case-level whart-ui goals exist keep their ui_cases
            # table (CREATE TABLE IF NOT EXISTS never touches it): add the goal columns in place.
            # 旧行 goal 为 NULL（读路径归一为空串 = 无存储目标）、stale 恒 0。
            case_columns = {str(row["name"]) for row in conn.execute("PRAGMA table_info(ui_cases)").fetchall()}
            if "requirement_ids_json" not in case_columns:
                # 用例 ↔ 需求关联：存量库原地补列，旧行即空数组（无关联），读路径零变化。
                conn.execute(
                    "ALTER TABLE ui_cases ADD COLUMN requirement_ids_json TEXT NOT NULL DEFAULT '[]'"
                )
            if "whart_ui_goal" not in case_columns:
                conn.execute("ALTER TABLE ui_cases ADD COLUMN whart_ui_goal TEXT")
            if "whart_ui_goal_stale" not in case_columns:
                conn.execute("ALTER TABLE ui_cases ADD COLUMN whart_ui_goal_stale INTEGER NOT NULL DEFAULT 0")
            if "module_id" not in case_columns:
                # 目录归属改按目录 id 关联：存量库原地补列，旧行先落空串，回填在目录迁移之后做。
                conn.execute("ALTER TABLE ui_cases ADD COLUMN module_id TEXT NOT NULL DEFAULT ''")
            # t-1242: databases created before module hierarchy exist keep their ui_modules table
            # (CREATE TABLE IF NOT EXISTS never touches it): add parent_id in place. Old rows keep
            # NULL (= top-level module), so the存量升级路径不需要任何数据回填；层级完整性
            # （父模块存在性 / 同项目内防环）由 store 写路径校验，不依赖外键。
            mod_columns = {str(row["name"]) for row in conn.execute("PRAGMA table_info(ui_modules)").fetchall()}
            if "parent_id" not in mod_columns:
                conn.execute("ALTER TABLE ui_modules ADD COLUMN parent_id TEXT")
            # Mark any previously active runs left over from an unexpected worker restart.
            now = _utc_now()
            conn.execute(
                "UPDATE runs SET status = 'failed', error_message = ?, finished_at = ? "
                "WHERE status IN ('queued', 'running')",
                (_INTERRUPTED_MESSAGE, now),
            )
            if modules_table_new:
                # t-1182：一次性幂等回填——存量 ui_cases 的非空 DISTINCT module → 模块行。
                # INSERT OR IGNORE 对撞名兜底（理论上首次建表必为空表），created_by 留空表迁移。
                backfill_rows = conn.execute(
                    "SELECT DISTINCT tenant_id, project_id, module FROM ui_cases WHERE module != ''"
                ).fetchall()
                for row in backfill_rows:
                    conn.execute(
                        "INSERT OR IGNORE INTO ui_modules "
                        "(id, tenant_id, project_id, name, sort, created_by, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, 0, '', ?, ?)",
                        (
                            _new_id("uim"),
                            str(row["tenant_id"]),
                            str(row["project_id"]),
                            str(row["module"]),
                            now,
                            now,
                        ),
                    )
            # 目录名称从「项目内唯一」放宽为「同一上级下唯一」（旧库的表级 UNIQUE 约束只能靠
            # 重建表去掉）：存量数据天然满足同级唯一，整表原样搬迁；重建后补回 scope 索引并建
            # 同级唯一索引。每次启动都走一遍，幂等。
            self._relax_module_name_uniqueness(conn)
            # 用例的目录归属回填：按（租户 / 项目 / 模块名）挂到同名目录行上。旧库首次升级时
            # 全部命中；之后每次启动只补极少数漏网行——滚动升级期间旧版本 worker 写入的行
            # （只有模块名、没有 module_id），以及 module_id 指向已不存在目录的悬空行。
            conn.execute(
                "UPDATE ui_cases SET module_id = COALESCE(("
                "SELECT m.id FROM ui_modules m "
                "WHERE m.tenant_id = ui_cases.tenant_id AND m.project_id = ui_cases.project_id "
                "AND m.name = ui_cases.module ORDER BY (m.parent_id IS NULL) DESC, m.sort ASC "
                "LIMIT 1), '') WHERE module != '' AND (module_id = '' OR NOT EXISTS ("
                "SELECT 1 FROM ui_modules m2 WHERE m2.id = ui_cases.module_id "
                "AND m2.tenant_id = ui_cases.tenant_id AND m2.project_id = ui_cases.project_id))"
            )

    @staticmethod
    def _relax_module_name_uniqueness(conn: sqlite3.Connection) -> None:
        """ui_modules 的名称唯一口径迁移：项目内唯一 → 同一上级下唯一。

        旧库的表级 ``UNIQUE (tenant_id, project_id, name)`` 在 SQLite 里无法单独删除，按
        ``PRAGMA index_list`` 的 origin='u' 识别到旧约束就重建表（新表结构、数据原样搬入）。
        没有其它表引用 ui_modules（无外键 / 触发器），重建只影响它自己；与本连接的其余启动
        语句在同一事务里提交。
        """
        legacy_unique = any(
            str(row["origin"]) == "u"
            for row in conn.execute("PRAGMA index_list(ui_modules)").fetchall()
        )
        if legacy_unique:
            conn.execute(
                "CREATE TABLE ui_modules_rebuilt ("
                "id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, project_id TEXT NOT NULL, "
                "name TEXT NOT NULL, parent_id TEXT, sort INTEGER NOT NULL DEFAULT 0, "
                "created_by TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
            )
            conn.execute(
                "INSERT INTO ui_modules_rebuilt (id, tenant_id, project_id, name, parent_id, sort, "
                "created_by, created_at, updated_at) "
                "SELECT id, tenant_id, project_id, name, parent_id, sort, created_by, created_at, "
                "updated_at FROM ui_modules"
            )
            conn.execute("DROP TABLE ui_modules")
            conn.execute("ALTER TABLE ui_modules_rebuilt RENAME TO ui_modules")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_ua_modules_scope ON ui_modules (tenant_id, project_id, sort)")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_ua_modules_sibling_unique "
            "ON ui_modules (tenant_id, project_id, COALESCE(parent_id, ''), name)"
        )

    def _next_code(self, conn: sqlite3.Connection, tenant: str, project: str, kind: str, prefix: str) -> str:
        conn.execute(
            "INSERT INTO code_counters (tenant_id, project_id, kind, seq) VALUES (?, ?, ?, 1) "
            "ON CONFLICT(tenant_id, project_id, kind) DO UPDATE SET seq = seq + 1",
            (tenant, project, kind),
        )
        row = conn.execute(
            "SELECT seq FROM code_counters WHERE tenant_id = ? AND project_id = ? AND kind = ?",
            (tenant, project, kind),
        ).fetchone()
        seq = int(row["seq"]) if row else 1
        return f"{prefix}-{seq:04d}"

    # ---------- artifact helpers ----------

    def _artifact_destination(
        self, tenant: str, project: str, run_id: str, art_id: str, mime_type: str
    ) -> tuple[Path, str]:
        """Resolve + validate one artifact's on-disk target (shared by both save paths)."""
        ext = {"image/png": "png", "application/zip": "zip"}.get(mime_type, "jpg")
        safe_tenant = re.sub(r"[^A-Za-z0-9._-]", "_", tenant) or "t"
        safe_project = re.sub(r"[^A-Za-z0-9._-]", "_", project) or "p"
        safe_run = re.sub(r"[^A-Za-z0-9._-]", "_", run_id or "inspect") or "inspect"
        rel = f"{safe_tenant}/{safe_project}/{safe_run}/{art_id}.{ext}"
        target = (self.artifacts_dir / rel).resolve()
        if self.artifacts_dir not in target.parents:
            raise StoreError("invalid_input", "非法的产物路径。")
        target.parent.mkdir(parents=True, exist_ok=True)
        return target, rel

    def _register_artifact_file(
        self,
        *,
        art_id: str,
        tenant: str,
        project: str,
        run_id: str,
        mime_type: str,
        filename: str,
        rel: str,
        target: Path,
        size: int,
    ) -> str:
        """Insert the artifact row for an already-written file; roll the file back on failure."""
        clean_filename = str(filename or "").replace("\\", "_").replace("/", "_").strip()
        safe_run = re.sub(r"[^A-Za-z0-9._-]", "_", run_id or "inspect") or "inspect"
        try:
            with self._conn() as conn:
                conn.execute(
                    "INSERT INTO artifacts (id, tenant_id, project_id, run_id, mime_type, rel_path, size_bytes, filename, storage, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        art_id,
                        tenant,
                        project,
                        run_id,
                        mime_type,
                        rel,
                        size,
                        clean_filename,
                        ARTIFACT_STORAGE_FILE,
                        _utc_now(),
                    ),
                )
                if safe_run == "inspect":
                    self._prune_inspect_artifacts(conn, tenant, project)
        except Exception:
            # WHTEST-962: the row insert failed after the file was written — roll the file back
            # so a failed save cannot leave an orphan on disk.
            target.unlink(missing_ok=True)
            self._prune_empty_artifact_dirs([target.parent])
            raise
        return art_id

    def save_artifact(
        self,
        tenant: str,
        project: str,
        data: bytes,
        *,
        run_id: str = "",
        mime_type: str = "image/jpeg",
        filename: str = "",
        max_bytes: int | None = None,
    ) -> str:
        """Store one artifact and return its id ("" when empty or over the size budget).

        Screenshots keep the frame-safe JPEG cap; larger kinds (e.g. Playwright trace zips) pass
        their own limit via max_bytes — oversized saves are refused whole, never truncated.
        filename is the display name served back by artifacts/get for the download dialog.
        """
        if not data:
            return ""
        if len(data) > (MAX_ARTIFACT_BYTES if max_bytes is None else max_bytes):
            return ""
        art_id = _new_id("art")
        target, rel = self._artifact_destination(tenant, project, run_id, art_id, mime_type)
        target.write_bytes(data)
        return self._register_artifact_file(
            art_id=art_id,
            tenant=tenant,
            project=project,
            run_id=run_id,
            mime_type=mime_type,
            filename=filename,
            rel=rel,
            target=target,
            size=len(data),
        )

    def save_artifact_from_file(
        self,
        tenant: str,
        project: str,
        src_path: Path | str,
        *,
        run_id: str = "",
        mime_type: str = "application/zip",
        filename: str = "",
        max_bytes: int | None = None,
    ) -> str:
        """Store one artifact by streaming ``src_path`` onto the artifact store in chunks.

        WHTEST-1410: trace zips are capped at 500 MiB — passing them through one ``bytes``
        object pinned that much memory per failed case. The copy runs in fixed chunks with
        a running size cap (same refusal semantics as ``save_artifact``: oversized saves are
        refused whole, never truncated), and a failed save rolls the partial file back like
        every other artifact write.
        """
        src = Path(src_path)
        limit = MAX_ARTIFACT_BYTES if max_bytes is None else max_bytes
        try:
            size = src.stat().st_size
        except OSError as exc:
            raise StoreError("invalid_input", f"产物源文件不可读：{type(exc).__name__}") from None
        if size == 0 or size > limit:
            return ""
        art_id = _new_id("art")
        target, rel = self._artifact_destination(tenant, project, run_id, art_id, mime_type)
        written = 0
        try:
            with src.open("rb") as src_fh, target.open("wb") as dst_fh:
                while True:
                    chunk = src_fh.read(_ARTIFACT_COPY_CHUNK_BYTES)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > limit:
                        # Defense in depth against a source that grew after the stat(): refuse
                        # whole, never truncate (same contract as save_artifact).
                        raise StoreError("artifact_too_large", "产物超过单文件大小上限，已整笔拒绝。")
                    dst_fh.write(chunk)
        except Exception:
            target.unlink(missing_ok=True)
            self._prune_empty_artifact_dirs([target.parent])
            raise
        return self._register_artifact_file(
            art_id=art_id,
            tenant=tenant,
            project=project,
            run_id=run_id,
            mime_type=mime_type,
            filename=filename,
            rel=rel,
            target=target,
            size=size,
        )

    def get_artifact_row(
        self, tenant: str, project: str, artifact_id: str
    ) -> tuple[sqlite3.Row, Path]:
        """Validate and resolve one artifact row + file path WITHOUT reading the payload.

        WHTEST-1410: the chunked fetch protocol must not re-read the whole file per slice;
        callers that only need metadata (or one slice) share this validation with
        ``get_artifact`` — same fail-closed口径（未登记 / 跨项目 / 文件缺失一律 not_found）.
        """
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM artifacts WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (artifact_id, tenant, project),
            ).fetchone()
        if row is None:
            raise StoreError("not_found", "截图不存在或无权访问。")
        if str(row["storage"] or ARTIFACT_STORAGE_FILE) != ARTIFACT_STORAGE_FILE:
            # 形态登记以外的行按「不存在」回（fail-closed）：当前没有非文件产物，纯防御。
            raise StoreError("not_found", "产物不存在或已清理。")
        path = (self.artifacts_dir / str(row["rel_path"])).resolve()
        if self.artifacts_dir not in path.parents or not path.is_file():
            raise StoreError("not_found", "截图文件已清理。")
        return row, path

    @staticmethod
    def _artifact_public_fields(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(row["id"]),
            "runId": str(row["run_id"]),
            "mimeType": str(row["mime_type"]),
            "sizeBytes": int(row["size_bytes"]),
            "filename": str(row["filename"] or ""),
        }

    def get_artifact_meta(self, tenant: str, project: str, artifact_id: str) -> dict[str, Any]:
        """Artifact metadata without reading the payload (chunked-fetch probe / mime gating)."""
        row, _path = self.get_artifact_row(tenant, project, artifact_id)
        return self._artifact_public_fields(row)

    def get_artifact_slice(
        self, tenant: str, project: str, artifact_id: str, offset: int, length: int
    ) -> dict[str, Any]:
        """Read only ``[offset, offset+length)`` of one artifact via seek (WHTEST-1410).

        Same fail-closed validation as ``get_artifact``; the payload is read slice-only so a
        500 MiB trace zip costs one chunk of memory per request, not the whole file.
        """
        if offset < 0 or length < 0:
            raise StoreError("invalid_input", "分块偏移与长度必须是非负整数。")
        row, path = self.get_artifact_row(tenant, project, artifact_id)
        size = int(row["size_bytes"])
        if offset >= max(size, 1):
            raise StoreError("invalid_input", f"分块偏移越界：offset {offset} 超出产物大小（{size} 字节）。")
        with path.open("rb") as fh:
            fh.seek(offset)
            data = fh.read(length)
        return {**self._artifact_public_fields(row), "bytes": data}

    def get_artifact(self, tenant: str, project: str, artifact_id: str) -> dict[str, Any]:
        row, path = self.get_artifact_row(tenant, project, artifact_id)
        return {**self._artifact_public_fields(row), "bytes": path.read_bytes()}

    def _prune_inspect_artifacts(self, conn: sqlite3.Connection, tenant: str, project: str) -> None:
        """Bound inspect screenshots per project: newest `INSPECT_ARTIFACT_MAX_COUNT` within TTL.

        WHTEST-962: inspect shots have no run record to delete, so without this they accumulate
        forever. Pruning piggybacks on each inspect save and only ever touches this project's
        inspect rows — run artifacts stay managed by `delete_run`.
        """
        cutoff = (datetime.now(UTC) - timedelta(seconds=INSPECT_ARTIFACT_TTL_SECONDS)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        rows = conn.execute(
            "SELECT id, rel_path FROM artifacts "
            "WHERE tenant_id = ? AND project_id = ? AND run_id IN ('inspect', '') "
            "AND (created_at < ? OR id NOT IN ("
            "    SELECT id FROM artifacts "
            "    WHERE tenant_id = ? AND project_id = ? AND run_id IN ('inspect', '') "
            "    ORDER BY created_at DESC, rowid DESC LIMIT ?"
            "))",
            (tenant, project, cutoff, tenant, project, INSPECT_ARTIFACT_MAX_COUNT),
        ).fetchall()
        if rows:
            conn.executemany(
                "DELETE FROM artifacts WHERE id = ?", [(str(row["id"]),) for row in rows]
            )
            dirs: set[Path] = set()
            for row in rows:
                path = (self.artifacts_dir / str(row["rel_path"])).resolve()
                if self.artifacts_dir in path.parents:
                    path.unlink(missing_ok=True)
                    dirs.add(path.parent)
            self._prune_empty_artifact_dirs(dirs)
        self._sweep_orphan_inspect_files(conn, tenant, project)

    def _sweep_orphan_inspect_files(self, conn: sqlite3.Connection, tenant: str, project: str) -> None:
        """Remove inspect files with no DB row (legacy orphans / crash between write and insert).

        Only files older than the grace window are touched: a concurrent save may have written
        its file but not inserted its row yet (WHTEST-962).
        """
        safe_tenant = re.sub(r"[^A-Za-z0-9._-]", "_", tenant) or "t"
        safe_project = re.sub(r"[^A-Za-z0-9._-]", "_", project) or "p"
        directory = self.artifacts_dir / safe_tenant / safe_project / "inspect"
        if not directory.is_dir():
            return
        known = {
            str(row["rel_path"])
            for row in conn.execute(
                "SELECT rel_path FROM artifacts WHERE tenant_id = ? AND project_id = ? "
                "AND run_id IN ('inspect', '')",
                (tenant, project),
            )
        }
        grace = time.time() - INSPECT_ORPHAN_GRACE_SECONDS
        for path in directory.iterdir():
            rel = f"{safe_tenant}/{safe_project}/inspect/{path.name}"
            if rel in known:
                continue
            try:
                if path.is_file() and path.stat().st_mtime <= grace:
                    path.unlink(missing_ok=True)
            except OSError:
                continue

    def _prune_empty_artifact_dirs(self, dirs: Iterable[Path]) -> None:
        """Drop artifact subdirectories once empty; a shared inspect dir with live files stays."""
        for directory in dirs:
            current = directory
            while current != self.artifacts_dir and self.artifacts_dir in current.parents:
                try:
                    current.rmdir()
                except OSError:
                    break
                current = current.parent

    def _cleanup_run_artifacts(self, conn: sqlite3.Connection, tenant: str, project: str, run_id: str) -> None:
        rows = conn.execute(
            "SELECT rel_path FROM artifacts WHERE tenant_id = ? AND project_id = ? AND run_id = ?",
            (tenant, project, run_id),
        ).fetchall()
        conn.execute(
            "DELETE FROM artifacts WHERE tenant_id = ? AND project_id = ? AND run_id = ?",
            (tenant, project, run_id),
        )
        dirs_to_prune: set[Path] = set()
        for row in rows:
            path = (self.artifacts_dir / str(row["rel_path"])).resolve()
            if self.artifacts_dir in path.parents:
                path.unlink(missing_ok=True)
                dirs_to_prune.add(path.parent)
        for directory in dirs_to_prune:
            if directory != self.artifacts_dir and directory.is_dir():
                shutil.rmtree(directory, ignore_errors=True)

    # ---------- legacy environments (read-only) ----------

    def list_legacy_environments(self, tenant: str, project: str) -> list[dict[str, Any]]:
        """Names and addresses of the environments this plugin owned before the move.

        The rows are never written again, and their variables (which may hold secrets) are not
        even selected: the list only feeds the one-time migration notice and the mapping of the
        old default environment onto a same-name / same-address project environment.
        """
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT id, name, base_url, is_default FROM environments "
                "WHERE tenant_id = ? AND project_id = ? ORDER BY is_default DESC, created_at ASC",
                (tenant, project),
            ).fetchall()
        return [
            {
                "id": str(row["id"]),
                "name": str(row["name"]),
                "baseUrl": str(row["base_url"] or ""),
                "isDefault": bool(row["is_default"]),
            }
            for row in rows
        ]

    # ---------- UI test cases ----------

    def _row_to_case(self, row: sqlite3.Row, *, include_full: bool = True) -> dict[str, Any]:
        steps = _loads(row["steps_json"], [])
        tags = _loads(row["tags_json"], [])
        history = _loads(row["history_json"], [])
        source_ref = _loads(row["source_ref_json"], {})
        links = load_requirement_refs(row["requirement_ids_json"])
        if include_full:
            refs = links
        else:
            # 列表行只带前几条关联需求预览（requirementCount 保留真实总数），
            # 防大列表 × 50 条关联把单帧撑爆（与 test-cases 的 brief 行同口径）。
            refs = links[:_LIST_REQUIREMENT_PREVIEWS]
        base: dict[str, Any] = {
            "id": str(row["id"]),
            "versionId": str(row["project_version_id"]),
            "code": str(row["code"]),
            "name": str(row["name"]),
            # 目录归属：module_id 是关联键；module 是末级目录名的冗余文本（对外契约 / 展示 /
            # 排序沿用），两者由写路径同步维护。
            "module": str(row["module"]),
            "moduleId": str(row["module_id"] or ""),
            "priority": str(row["priority"]),
            "origin": str(row["origin"]),
            "description": str(row["description"])[:300] if not include_full else str(row["description"]),
            "tags": tags,
            "requirements": refs,
            "stepCount": len(steps),
            "sourceRef": source_ref,
            # whart-ui 执行目标：列表与详情都带（goal 上限 2000 字符，帧大小可控）。
            "whartUiGoal": str(row["whart_ui_goal"] or ""),
            "whartUiGoalStale": bool(row["whart_ui_goal_stale"]),
            "createdBy": str(row["created_by"]),
            "createdAt": str(row["created_at"]),
            "updatedAt": str(row["updated_at"]),
        }
        if include_full:
            base["requirementIds"] = [ref["id"] for ref in refs]
            base["preconditions"] = str(row["preconditions"])
            base["steps"] = steps
            base["history"] = history
        else:
            base["requirementCount"] = len(links)
        return base

    def list_cases(
        self,
        tenant: str,
        project: str,
        *,
        project_version_id: str | None = None,
        keyword: str | None = None,
        module: str | None = None,
        module_id: str | None = None,
        priority: str | None = None,
        requirement_id: str = "",
        requirement_ids: list[str] | None = None,
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
        sort_by: str = "",
        sort_dir: str = "",
        include_steps: bool = False,
    ) -> dict[str, Any]:
        current, size = _paging(page, page_size)
        sort_key, sort_direction = _resolve_sort(
            sort_by, sort_dir, _CASE_SORT_KEYS, _CASE_DEFAULT_SORT, _CASE_DEFAULT_SORT_DIR
        )
        base_clauses = ["tenant_id = ?", "project_id = ?"]
        base_params: list[Any] = [tenant, project]
        if project_version_id:
            base_clauses.append("project_version_id = ?")
            base_params.append(project_version_id)
        if keyword:
            like = _like(keyword)
            base_clauses.append(
                "(LOWER(code) LIKE ? ESCAPE '\\' OR LOWER(name) LIKE ? ESCAPE '\\' "
                "OR LOWER(description) LIKE ? ESCAPE '\\')"
            )
            base_params.extend([like, like, like])
        if priority and priority.upper() in PRIORITIES:
            base_clauses.append("priority = ?")
            base_params.append(priority.upper())
        clauses = list(base_clauses)
        params = list(base_params)
        # 模块筛选：module = 末级模块名 CSV（既有口径，exports / 开放接口沿用；名称可在不同
        # 上级下重复，按名筛是「所有同名目录」）；module_id = 目录层级筛选（树侧栏点节点）：
        # 展开为「节点 + 全部子孙」的目录 id 集合，展开收口在 _module_subtree_ids。
        # 两者同给时各成一个条件（AND）。
        if module:
            mods = [m.strip() for m in module.split(",") if m.strip()]
            if mods:
                placeholders = ",".join("?" for _ in mods)
                clauses.append(f"module IN ({placeholders})")
                params.extend(mods)
        if module_id:
            with self._conn() as conn:
                subtree_ids = self._module_subtree_ids(conn, tenant, project, module_id.strip())
            if subtree_ids:
                placeholders = ",".join("?" for _ in subtree_ids)
                clauses.append(f"module_id IN ({placeholders})")
                params.extend(subtree_ids)
            else:
                # 目录已被删除（如筛选中被删后竞态刷新）：集合为空 = 无可命中目录，直接短路。
                clauses.append("0 = 1")
        # 需求筛选：cases.list@1 开放接口 inputSchema 登记的入参（requirementId 单值与
        # requirementIds 多选取并集），保留给消费方；页面自己的左侧树是目录树，不走这条筛选。
        # 快照列只由本 store 写成 JSON 数组，$.id 精确匹配（$.code 不会撞上），旧形态字符串
        # 元素与损坏 JSON 分别被 CASE 与 json_valid 兜住。
        wanted_req_ids: list[str] = []
        if requirement_id:
            wanted_req_ids.append(_clean_ref_id(requirement_id, "需求筛选"))
        for raw_id in requirement_ids or []:
            text = str(raw_id or "").strip()
            if text:
                wanted_req_ids.append(_clean_ref_id(text, "需求筛选"))
        req_filter_ids = list(dict.fromkeys(wanted_req_ids))
        if req_filter_ids:
            placeholders = ",".join("?" for _ in req_filter_ids)
            clauses.append(
                "EXISTS (SELECT 1 FROM json_each("
                "CASE WHEN json_valid(requirement_ids_json) "
                "THEN requirement_ids_json ELSE '[]' END) je "
                "WHERE (CASE WHEN je.type = 'object' "
                "THEN json_extract(je.value, '$.id') ELSE NULL END) "
                f"IN ({placeholders}))"
            )
            params.extend(req_filter_ids)
        where_full = " AND ".join(clauses)
        # latestExec 是跨 runs 的聚合派生列：先取过滤后的全部用例 id 算出最近执行状态，
        # 排序后再切页（保证跨页一致）；SQL 列排序则直接交给白名单 ORDER BY。
        latest_page_ids: list[str] | None = None
        if sort_key == "latestExec":
            with self._conn() as conn:
                id_rows = conn.execute(
                    f"SELECT id, project_version_id, code FROM ui_cases WHERE {where_full}",
                    params,
                ).fetchall()
            latest = self.latest_exec_by_case(
                tenant,
                project,
                {str(row["id"]): str(row["project_version_id"]) for row in id_rows},
                project_version_id=project_version_id,
            )
            latest_page_ids = _sort_case_ids_by_latest_exec(id_rows, latest, sort_direction)[
                (current - 1) * size : current * size
            ]
        with self._conn() as conn:
            total = int(
                conn.execute(f"SELECT COUNT(*) AS c FROM ui_cases WHERE {where_full}", params).fetchone()["c"]
            )
            if latest_page_ids is not None:
                rows = []
                if latest_page_ids:
                    placeholders = ",".join("?" for _ in latest_page_ids)
                    page_rows = conn.execute(
                        f"SELECT * FROM ui_cases WHERE {where_full} AND id IN ({placeholders})",
                        [*params, *latest_page_ids],
                    ).fetchall()
                    rows_by_id = {str(r["id"]): r for r in page_rows}
                    rows = [rows_by_id[case_id] for case_id in latest_page_ids if case_id in rows_by_id]
            else:
                order_sql = _sort_order_sql(
                    _CASE_SORT_EXPRESSIONS[sort_key], sort_direction, _LIST_SORT_TIEBREAK
                )
                rows = conn.execute(
                    f"SELECT * FROM ui_cases WHERE {where_full} ORDER BY {order_sql} LIMIT ? OFFSET ?",
                    [*params, size, (current - 1) * size],
                ).fetchall()
            # 全模块总数（t-1237）与模块 caseCount 同口径（仅 tenant/project，不带筛选与版本
            # 条件）：侧栏「全部模块」行的用例计数，含未分组用例，不随列表筛选变化。
            all_count = int(
                conn.execute(
                    "SELECT COUNT(*) AS c FROM ui_cases WHERE tenant_id = ? AND project_id = ?",
                    (tenant, project),
                ).fetchone()["c"]
            )
            # 模块元数据读 ui_modules 实体表（t-1182）：目录是项目级实体（含还没有用例的空
            # 目录），caseCount 按项目全量口径统计，供侧栏目录树与「删除模块挪回未分组」确认
            # 提示。层级（t-1242）：平铺行带 parentId，聚合计数与 modules/list 共用
            # _module_tree_rows。
            module_items = self._module_tree_rows(conn, tenant, project)
        return {
            "items": [self._row_to_case(r, include_full=include_steps) for r in rows],
            "total": total,
            "page": current,
            "pageSize": size,
            "allCount": all_count,
            "modules": [
                {
                    "id": str(item["id"]),
                    "name": str(item["name"]),
                    "parentId": str(item["parentId"]),
                    "caseCount": int(item["caseCount"]),
                }
                for item in module_items
            ],
        }

    def latest_exec_by_case(
        self,
        tenant: str,
        project: str,
        case_versions: dict[str, str],
        *,
        project_version_id: str | None = None,
    ) -> dict[str, dict[str, str]]:
        """cases/list 的轻量聚合：用例 id → 最近一次执行结果（通过 / 失败 / 错误）。

        按 created_at DESC 回扫最近 ``LATEST_EXEC_RUN_SCAN_LIMIT`` 条执行记录，首见即最新；
        先用 ``case_ids_json`` 粗筛，命中当前页用例才解析 ``results_json``。skipped（被失败
        策略跳过）不算执行，继续向更旧的记录找最近一次真实执行。``project_version_id`` 与
        cases/list 的版本过滤保持同一口径；另外每条结果还要求执行记录的版本与用例自己的
        版本一致（runs/start 不校验跨版本用例 id），保证「最近执行」不串版本。
        """
        wanted = {cid: vid for cid, vid in case_versions.items() if cid and vid}
        latest: dict[str, dict[str, str]] = {}
        remaining = set(wanted)
        if not remaining:
            return latest
        clauses = ["tenant_id = ?", "project_id = ?"]
        params: list[Any] = [tenant, project]
        if project_version_id:
            clauses.append("project_version_id = ?")
            params.append(project_version_id)
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT project_version_id, code, created_at, started_at, case_ids_json, results_json "
                f"FROM runs WHERE {' AND '.join(clauses)} "
                f"ORDER BY created_at DESC, code DESC LIMIT {LATEST_EXEC_RUN_SCAN_LIMIT}",
                params,
            ).fetchall()
        for row in rows:
            if not remaining:
                break
            run_case_ids = {str(cid) for cid in _loads(row["case_ids_json"], [])}
            if not remaining.intersection(run_case_ids):
                continue
            run_version = str(row["project_version_id"] or "")
            run_code = str(row["code"] or "")
            run_at = str(row["started_at"] or row["created_at"] or "")
            for result in _loads(row["results_json"], []):
                if not isinstance(result, dict):
                    continue
                case_id = str(result.get("caseId") or "")
                status = str(result.get("status") or "")
                if case_id in remaining and status in CASE_EXEC_STATUSES and run_version == wanted[case_id]:
                    latest[case_id] = {"status": status, "runCode": run_code, "runAt": run_at}
                    remaining.discard(case_id)
        return latest

    def get_case(self, tenant: str, project: str, case_id: str) -> dict[str, Any]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM ui_cases WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (case_id, tenant, project),
            ).fetchone()
        if row is None:
            raise StoreError("not_found", "UI 用例不存在。")
        return self._row_to_case(row, include_full=True)

    def existing_case_names(
        self, tenant: str, project: str, project_version_id: str | None = None
    ) -> set[str]:
        clauses = ["tenant_id = ?", "project_id = ?"]
        params: list[Any] = [tenant, project]
        if project_version_id:
            clauses.append("project_version_id = ?")
            params.append(project_version_id)
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT LOWER(name) AS n FROM ui_cases WHERE {' AND '.join(clauses)}", params
            ).fetchall()
        return {str(r["n"]).strip() for r in rows if r["n"]}

    def create_case(
        self,
        tenant: str,
        project: str,
        project_version_id: str,
        payload: dict[str, Any],
        *,
        actor: str,
        origin: str = "manual",
        language: str = "zh",
    ) -> dict[str, Any]:
        name = _require_text(payload.get("name"), "用例名称", max_len=200)
        priority = normalize_priority(payload.get("priority"))
        description = _opt_text(payload.get("description"), max_len=5000)
        preconditions = _opt_text(payload.get("preconditions"), max_len=5000)
        tags = normalize_tags(payload.get("tags"))
        steps = normalize_steps(payload.get("steps"))
        whart_ui_goal = normalize_whart_ui_goal(payload.get("whartUiGoal"))
        src = payload.get("sourceRef") if isinstance(payload.get("sourceRef"), dict) else {}
        source_ref = {str(k)[:64]: str(v)[:200] for k, v in list(src.items())[:8]}
        # 用例 ↔ 需求：保存载荷带 requirements / requirementIds 才写关联（AI 生成与导入
        # 落库共用这一入口，参照 test-cases）；都没带 = 无关联。
        requirement_refs = requirement_field_input(payload)
        safe_origin = origin if origin in CASE_ORIGINS else "manual"
        now = _utc_now()
        case_id = _new_id("uic")
        init_note = "Created" if language == "en" else "创建用例"
        history = [{"at": now, "by": actor, "action": "create", "note": init_note}]
        with self._conn() as conn:
            code = self._next_code(conn, tenant, project, "case", "UIC")
            # 目录归属可能要在同一事务里补建目录行（modulePath / 模块名自动注册），所以
            # 放在拿到连接之后解析。
            module_id, module = self._resolve_case_module(
                conn, tenant, project, payload, current_id="", current_name="", actor=actor
            )
            conn.execute(
                "INSERT INTO ui_cases (id, tenant_id, project_id, project_version_id, code, name, "
                "module, module_id, priority, origin, description, preconditions, tags_json, steps_json, "
                "requirement_ids_json, source_ref_json, history_json, whart_ui_goal, created_by, "
                "created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    case_id,
                    tenant,
                    project,
                    project_version_id,
                    code,
                    name,
                    module,
                    module_id,
                    priority,
                    safe_origin,
                    description,
                    preconditions,
                    _dumps(tags),
                    _dumps(steps),
                    _dumps(requirement_refs),
                    _dumps(source_ref),
                    _dumps(history),
                    whart_ui_goal,
                    actor,
                    now,
                    now,
                ),
            )
        return self.get_case(tenant, project, case_id)

    def update_case(
        self,
        tenant: str,
        project: str,
        case_id: str,
        payload: dict[str, Any],
        *,
        actor: str,
        language: str = "zh",
    ) -> dict[str, Any]:
        current = self.get_case(tenant, project, case_id)
        name = _require_text(payload.get("name", current["name"]), "用例名称", max_len=200)
        priority = normalize_priority(payload.get("priority", current["priority"]))
        description = _opt_text(payload.get("description", current["description"]), max_len=5000)
        preconditions = _opt_text(payload.get("preconditions", current["preconditions"]), max_len=5000)
        tags = normalize_tags(payload["tags"]) if "tags" in payload else current["tags"]
        steps = normalize_steps(payload["steps"]) if "steps" in payload else current["steps"]
        # 用例 ↔ 需求：payload 未带字段就不覆盖（向后兼容，与 whartUiGoal 同规则）；
        # 带了才整体替换（显式空数组 = 清空关联，与 test-cases 的保存即确认同语义）。
        requirements = (
            requirement_field_input(payload)
            if "requirements" in payload or "requirementIds" in payload
            else current["requirements"]
        )
        # whart-ui 执行目标：向后兼容——payload 不带字段就不覆盖；显式传入才更新。
        # 目标内容变化视为「重新生效」，stale 自动清零（除非 payload 显式给出 stale 值）。
        whart_ui_goal = (
            normalize_whart_ui_goal(payload["whartUiGoal"]) if "whartUiGoal" in payload else current["whartUiGoal"]
        )
        whart_ui_goal_stale = (
            _to_bool(payload["whartUiGoalStale"], default=False)
            if "whartUiGoalStale" in payload
            else (False if "whartUiGoal" in payload and whart_ui_goal != current["whartUiGoal"] else current["whartUiGoalStale"])
        )

        changed: list[str] = []
        if name != current["name"]:
            changed.append("name")
        if priority != current["priority"]:
            changed.append("priority")
        if description != current["description"]:
            changed.append("description")
        if preconditions != current["preconditions"]:
            changed.append("preconditions")
        if tags != current["tags"]:
            changed.append("tags")
        if steps != current["steps"]:
            changed.append("steps")
        if requirements != current["requirements"]:
            changed.append("requirements")
        if whart_ui_goal != current["whartUiGoal"]:
            changed.append("whartUiGoal")
        if whart_ui_goal_stale != current["whartUiGoalStale"]:
            changed.append("whartUiGoalStale")

        now = _utc_now()
        current_module_id = str(current.get("moduleId") or "")
        with self._conn() as conn:
            # 目录归属在同一事务里解析：载荷换挂目录时可能要补建目录行（modulePath /
            # 模块名自动注册）；一个归属键都没带就沿用当前归属。
            module_id, module = self._resolve_case_module(
                conn,
                tenant,
                project,
                payload,
                current_id=current_module_id,
                current_name=str(current["module"]),
                actor=actor,
            )
            if module_id != current_module_id or module != current["module"]:
                changed.append("module")
            if not changed:
                return current
            history = list(current.get("history") or [])
            note = (
                f"Updated: {', '.join(changed)}"
                if language == "en"
                else f"更新：{', '.join(changed)}"
            )
            history.append({"at": now, "by": actor, "action": "update", "fields": changed, "note": note})
            history = history[-MAX_HISTORY:]
            conn.execute(
                "UPDATE ui_cases SET name = ?, module = ?, module_id = ?, priority = ?, description = ?, "
                "preconditions = ?, tags_json = ?, steps_json = ?, requirement_ids_json = ?, "
                "whart_ui_goal = ?, whart_ui_goal_stale = ?, history_json = ?, updated_at = ? "
                "WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (
                    name,
                    module,
                    module_id,
                    priority,
                    description,
                    preconditions,
                    _dumps(tags),
                    _dumps(steps),
                    _dumps(requirements),
                    whart_ui_goal,
                    int(whart_ui_goal_stale),
                    _dumps(history),
                    now,
                    case_id,
                    tenant,
                    project,
                ),
            )
        return self.get_case(tenant, project, case_id)

    def mark_whart_ui_goal_stale(self, tenant: str, project: str, case_ids: Iterable[str]) -> int:
        """把本轮 whart-ui 执行失败且有存储目标的用例标记为目标过期（目标文本保留供参考）。

        只动确有存储目标的行；没有存储目标的用例失败不置过期（本来就没有可失效的东西）。
        返回实际置位的行数（幂等：已过期的再次置位不影响结果行数语义之外的任何行为）。
        """
        ids = sorted({str(cid or "").strip() for cid in case_ids if str(cid or "").strip()})
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        with self._conn() as conn:
            cur = conn.execute(
                f"UPDATE ui_cases SET whart_ui_goal_stale = 1 "
                f"WHERE tenant_id = ? AND project_id = ? "
                f"AND whart_ui_goal IS NOT NULL AND whart_ui_goal != '' "
                f"AND id IN ({placeholders})",
                [tenant, project, *ids],
            )
            return int(cur.rowcount)

    def save_whart_ui_goal(self, tenant: str, project: str, case_id: str, goal: str) -> bool:
        """执行回填（t-1062）：把本次实际发送给模型的目标文本写入 whart_ui_goal 并清 stale。

        与 mark_whart_ui_goal_stale 同为「执行辅助内容」的收尾写：只动目标两列，不碰用例
        本体、不写 history。文本按 normalize_whart_ui_goal 清洗（空文本
        直接跳过）；返回是否有行被更新（用例不存在时为 False）。
        """
        cleaned = normalize_whart_ui_goal(goal)
        if not cleaned:
            return False
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE ui_cases SET whart_ui_goal = ?, whart_ui_goal_stale = 0 "
                "WHERE tenant_id = ? AND project_id = ? AND id = ?",
                (cleaned, tenant, project, case_id),
            )
            return int(cur.rowcount) > 0

    def duplicate_case(
        self, tenant: str, project: str, case_id: str, *, actor: str, language: str = "zh"
    ) -> dict[str, Any]:
        """复制用例（副本）：拷贝用例本体，但**不带**源用例的 whart-ui 执行目标。

        WHTEST-1536 语义对齐（t-1009）：目标与用例内容一一对应，副本从复制那一刻起就是内容
        分叉的新用例——沿用源目标会静默执行与内容不匹配的旧目标，所以拷贝一律清空目标，
        由用户（或 AI 预生成）为副本重新生成。
        """
        src = self.get_case(tenant, project, case_id)
        suffix = " (Copy)" if language == "en" else "（副本）"
        name = f"{src['name'][: 200 - len(suffix)]}{suffix}"
        return self.create_case(
            tenant,
            project,
            src["versionId"],
            {
                "name": name,
                # 副本留在源用例的目录里：按目录 id 归属（名称可在不同上级下重复，按名会挂错）。
                "moduleId": src["moduleId"],
                "priority": src["priority"],
                "description": src["description"],
                "preconditions": src["preconditions"],
                "tags": src["tags"],
                "steps": src["steps"],
                # 需求关联随内容一起复制（追溯元数据，与版本克隆同语义；whart-ui 目标
                # 因「目标必须与内容一一对应」仍不复制，见 WHTEST-1536）。
                "requirements": src["requirements"],
            },
            actor=actor,
            origin="manual",
            language=language,
        )

    def delete_case(self, tenant: str, project: str, case_id: str) -> list[dict[str, str]]:
        self.get_case(tenant, project, case_id)
        removed_from: list[dict[str, str]] = []
        with self._conn() as conn:
            conn.execute(
                "DELETE FROM ui_cases WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (case_id, tenant, project),
            )
            suite_rows = conn.execute(
                "SELECT id, code, name, case_ids_json FROM test_suites WHERE tenant_id = ? AND project_id = ?",
                (tenant, project),
            ).fetchall()
            for row in suite_rows:
                cids = [str(c) for c in _loads(row["case_ids_json"], [])]
                if case_id in cids:
                    updated = [c for c in cids if c != case_id]
                    conn.execute(
                        "UPDATE test_suites SET case_ids_json = ?, updated_at = ? WHERE id = ?",
                        (_dumps(updated), _utc_now(), row["id"]),
                    )
                    removed_from.append(
                        {"id": str(row["id"]), "code": str(row["code"]), "name": str(row["name"])}
                    )
        return removed_from

    # ---------- modules ----------

    def _row_to_module(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(row["id"]),
            "name": str(row["name"]),
            # 层级（t-1242）：parent_id 空串 = 顶级模块（存量迁移行即顶级，无回填）。
            "parentId": str(row["parent_id"] or ""),
            "sort": int(row["sort"]),
            "createdBy": str(row["created_by"]),
            "createdAt": str(row["created_at"]),
            "updatedAt": str(row["updated_at"]),
        }

    def _module_tree_rows(self, conn: sqlite3.Connection, tenant: str, project: str) -> list[dict[str, Any]]:
        """层级化模块行（t-1242）：平铺列表（前端按 parentId 组树），聚合计数在本方法收口。

        caseCount = 自身 + 全部子孙的项目全量用例数（与「全部模块」allCount 同口径，不带
        筛选与版本条件）；list_modules 与 cases/list 的 modules 元数据都走本方法，保证
        「树侧栏计数」单一口径。父行已不存在的孤儿按顶级聚合（防级联误删后的防御性回落）。
        """
        rows = conn.execute(
            "SELECT m.*, (SELECT COUNT(*) FROM ui_cases c "
            "WHERE c.tenant_id = m.tenant_id AND c.project_id = m.project_id AND c.module_id = m.id) "
            "AS case_count FROM ui_modules m WHERE m.tenant_id = ? AND m.project_id = ? "
            "ORDER BY m.sort ASC, m.created_at ASC, m.name ASC",
            (tenant, project),
        ).fetchall()
        items: list[dict[str, Any]] = []
        for row in rows:
            item = self._row_to_module(row)
            item["caseCount"] = int(row["case_count"])
            items.append(item)
        by_id = {str(item["id"]): item for item in items}
        children: dict[str, list[str]] = {}
        roots: list[str] = []
        for item in items:
            mid = str(item["id"])
            pid = str(item["parentId"])
            if pid and pid in by_id:
                children.setdefault(pid, []).append(mid)
            else:
                roots.append(mid)

        def _aggregate(mid: str, stack: set[str]) -> int:
            total = int(by_id[mid]["caseCount"])
            stack.add(mid)
            for child_id in children.get(mid, []):
                if child_id not in stack:  # 防御：历史脏数据成环时不再内循环
                    total += _aggregate(child_id, stack)
            stack.discard(mid)
            return total

        for item in items:
            item["caseCount"] = _aggregate(str(item["id"]), set())
        return items

    def _module_subtree_ids(self, conn: sqlite3.Connection, tenant: str, project: str, module_id: str) -> list[str]:
        """节点 + 全部子孙的目录 id 集合（cases/list 的 moduleId 筛选口径）；目录不存在返回空。"""
        index = self._module_rows_light(conn, tenant, project)
        if module_id not in index:
            return []
        children: dict[str, list[str]] = {}
        for mid, (pid, _) in index.items():
            if pid and pid in index:
                children.setdefault(pid, []).append(mid)
        ids: list[str] = []
        seen: set[str] = set()
        stack = [module_id]
        while stack:
            mid = stack.pop()
            if mid in seen:
                continue
            seen.add(mid)
            ids.append(mid)
            stack.extend(children.get(mid, []))
        return ids

    def _validate_module_parent(
        self, conn: sqlite3.Connection, tenant: str, project: str, parent_id: Any, module_id: str
    ) -> str:
        """校验并归一父模块（同项目内防环）：返回空串（顶级）或存在的父模块 id。

        父模块必须存在于同项目（否则 module_parent_missing）；沿父链上溯撞到 ``module_id``
        即「把自身或子孙设为父」（module_parent_cycle）。新建（module_id 空串）天然无环，
        校验仍统一走本方法收口。
        """
        text = str(parent_id or "").strip()
        if not text:
            return ""
        if module_id and text == module_id:
            raise StoreError("module_parent_cycle", "父模块不能是模块自身。")
        row = conn.execute(
            "SELECT id, parent_id FROM ui_modules WHERE id = ? AND tenant_id = ? AND project_id = ?",
            (text, tenant, project),
        ).fetchone()
        if row is None:
            raise StoreError("module_parent_missing", "父模块不存在或已被删除。")
        seen: set[str] = set()
        current = str(row["parent_id"] or "")
        while current and current not in seen:
            if module_id and current == module_id:
                raise StoreError("module_parent_cycle", "父模块不能是自身的子孙模块。")
            seen.add(current)
            parent_row = conn.execute(
                "SELECT parent_id FROM ui_modules WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (current, tenant, project),
            ).fetchone()
            if parent_row is None:
                break
            current = str(parent_row["parent_id"] or "")
        return text

    def list_modules(self, tenant: str, project: str) -> list[dict[str, Any]]:
        """模块清单（含层级与聚合计数）：caseCount = 自身 + 全部子孙，口径收口在 _module_tree_rows。"""
        with self._conn() as conn:
            return self._module_tree_rows(conn, tenant, project)

    def get_module(self, tenant: str, project: str, module_id: str) -> dict[str, Any]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM ui_modules WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (module_id, tenant, project),
            ).fetchone()
        if row is None:
            raise StoreError("not_found", "模块不存在或已被删除。")
        return self._row_to_module(row)

    def _require_module_name(self, payload: dict[str, Any]) -> str:
        return _require_text(payload.get("name"), "模块名称", max_len=MAX_MODULE_NAME)

    @staticmethod
    def _module_rows_light(
        conn: sqlite3.Connection, tenant: str, project: str
    ) -> dict[str, tuple[str, str]]:
        """项目内目录索引 id → (上级 id, 名称)：子树展开与落位重名检查共用。"""
        return {
            str(row["id"]): (str(row["parent_id"] or ""), str(row["name"]))
            for row in conn.execute(
                "SELECT id, parent_id, name FROM ui_modules WHERE tenant_id = ? AND project_id = ?",
                (tenant, project),
            )
        }

    def _module_exists(
        self,
        conn: sqlite3.Connection,
        tenant: str,
        project: str,
        name: str,
        *,
        parent_id: str = "",
        exclude_id: str = "",
    ) -> bool:
        """同一上级下是否已有同名目录（名称唯一性的口径：同级不重名，不同上级下可以同名）。"""
        clauses = ["tenant_id = ?", "project_id = ?", "name = ?", "COALESCE(parent_id, '') = ?"]
        params: list[Any] = [tenant, project, name, parent_id]
        if exclude_id:
            clauses.append("id != ?")
            params.append(exclude_id)
        row = conn.execute(
            f"SELECT 1 FROM ui_modules WHERE {' AND '.join(clauses)} LIMIT 1", params
        ).fetchone()
        return row is not None

    def _next_module_sort(self, conn: sqlite3.Connection, tenant: str, project: str) -> int:
        row = conn.execute(
            "SELECT COALESCE(MAX(sort), 0) AS s FROM ui_modules WHERE tenant_id = ? AND project_id = ?",
            (tenant, project),
        ).fetchone()
        return int(row["s"]) + 1

    def _insert_module_row(
        self,
        conn: sqlite3.Connection,
        tenant: str,
        project: str,
        name: str,
        *,
        parent_id: str = "",
        actor: str = "system",
    ) -> str:
        """在当前事务里插入一行目录并返回 id（调用方已保证同级不重名）。"""
        module_id = _new_id("uim")
        now = _utc_now()
        conn.execute(
            "INSERT INTO ui_modules (id, tenant_id, project_id, name, parent_id, sort, created_by, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                module_id,
                tenant,
                project,
                name,
                parent_id or None,
                self._next_module_sort(conn, tenant, project),
                actor,
                now,
                now,
            ),
        )
        return module_id

    def create_module(self, tenant: str, project: str, payload: dict[str, Any], *, actor: str) -> dict[str, Any]:
        name = self._require_module_name(payload)
        with self._conn() as conn:
            # 层级（t-1242）：parentId 可选（缺省 / 空串 = 顶级）；新建节点天然无环，
            # 存在性校验仍统一走 _validate_module_parent 收口。
            parent_id = self._validate_module_parent(conn, tenant, project, payload.get("parentId"), "")
            if self._module_exists(conn, tenant, project, name, parent_id=parent_id):
                raise StoreError("module_exists", f"模块「{name}」已存在。")
            module_id = self._insert_module_row(
                conn, tenant, project, name, parent_id=parent_id, actor=actor
            )
        return self.get_module(tenant, project, module_id)

    def rename_module(
        self, tenant: str, project: str, module_id: str, payload: dict[str, Any], *, actor: str
    ) -> dict[str, Any]:
        """原子改名（可选拖挂父模块）：模块行与归在该模块下的用例的 module 文本在同一事务里改写。

        payload 带 ``parentId`` 键时同时调整层级（空串 = 移到顶级），防环校验收口在
        _validate_module_parent；不带键时层级不动（前端重命名入口只传 name）。名称只在同级
        唯一：改完名 / 拖到新上级后不能和那一层的既有目录撞名（随行子树的层级不变，无需再查）。
        返回改名后的模块行（movedCases = 连带改写的用例数，供前端提示）。
        """
        module = self.get_module(tenant, project, module_id)
        name = self._require_module_name(payload)
        next_parent = (
            str(payload.get("parentId") or "").strip()
            if "parentId" in payload
            else str(module.get("parentId") or "")
        )
        if name == module["name"] and next_parent == str(module.get("parentId") or ""):
            return module
        with self._conn() as conn:
            self._validate_module_parent(conn, tenant, project, next_parent, module_id)
            if self._module_exists(conn, tenant, project, name, parent_id=next_parent, exclude_id=module_id):
                raise StoreError("module_exists", f"模块「{name}」已存在。")
            now = _utc_now()
            conn.execute(
                "UPDATE ui_modules SET name = ?, parent_id = ?, updated_at = ? "
                "WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (name, next_parent or None, now, module_id, tenant, project),
            )
            moved = conn.execute(
                "UPDATE ui_cases SET module = ?, updated_at = ? "
                "WHERE tenant_id = ? AND project_id = ? AND module_id = ?",
                (name, now, tenant, project, module_id),
            ).rowcount
        result = self.get_module(tenant, project, module_id)
        result["movedCases"] = int(moved)
        return result

    def delete_module(self, tenant: str, project: str, module_id: str) -> dict[str, int]:
        """删除模块（层级语义，t-1242）：用例挪回未分组、子模块整体上移一级。

        - 归在该模块下的用例先挪回未分组（module=''，沿用 t-1182 口径）再删模块行；
        - 直接子模块上移一级（挂到被删模块的父级；被删的是顶级时子模块升为顶级），
          不阻断删除——与既有「删除模块连带处理」的非阻断 UX 一致；唯一的例外是子模块上移后
          会与上级目录下的既有模块撞名（名称同级唯一），这时拒绝并提示先改名，不替用户改名；
        - 返回 {movedCases: 挪回的用例数, movedSubmodules: 上移一级的子模块数}。
        """
        module = self.get_module(tenant, project, module_id)
        module_parent = str(module.get("parentId") or "")
        with self._conn() as conn:
            child_rows = conn.execute(
                "SELECT id, name FROM ui_modules WHERE parent_id = ? AND tenant_id = ? AND project_id = ?",
                (module_id, tenant, project),
            ).fetchall()
            for child in child_rows:
                # 被删模块自己很快就不在了：它让出的位置不算撞名（子模块恰好与父模块同名时可以顶上）。
                clash = conn.execute(
                    "SELECT 1 FROM ui_modules WHERE tenant_id = ? AND project_id = ? AND name = ? "
                    "AND COALESCE(parent_id, '') = ? AND id NOT IN (?, ?) LIMIT 1",
                    (tenant, project, str(child["name"]), module_parent, str(child["id"]), module_id),
                ).fetchone()
                if clash is not None:
                    raise StoreError(
                        "module_exists",
                        f"子模块「{child['name']}」上移后会与上级目录下的同名模块冲突，请先重命名再删除。",
                    )
            moved = conn.execute(
                "UPDATE ui_cases SET module = '', module_id = '', updated_at = ? "
                "WHERE tenant_id = ? AND project_id = ? AND module_id = ?",
                (_utc_now(), tenant, project, module_id),
            ).rowcount
            # 先删行再上移子模块：子模块与被删模块同名时，它要顶上的位置这时已经空出来。
            conn.execute(
                "DELETE FROM ui_modules WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (module_id, tenant, project),
            )
            promoted = conn.execute(
                "UPDATE ui_modules SET parent_id = ?, updated_at = ? "
                "WHERE parent_id = ? AND tenant_id = ? AND project_id = ?",
                (
                    module_parent or None,
                    _utc_now(),
                    module_id,
                    tenant,
                    project,
                ),
            ).rowcount
        return {"movedCases": int(moved), "movedSubmodules": int(promoted)}

    def _ensure_module_row(
        self, conn: sqlite3.Connection, tenant: str, project: str, name: Any, *, actor: str = "system"
    ) -> str:
        """在当前事务里幂等注册模块行并返回目录 id（用例保存 / AI 生成按模块名归属时自动建行）。

        同名目录已存在即复用，不存在则建为顶级。名称只在同级唯一，按名归属拿不到层级信息：
        多个同名目录时取排序最靠前的顶级目录。名称为空 / 超长不建行，返回空串（= 未分组）。
        """
        text = str(name or "").strip()
        if not text or len(text) > MAX_MODULE_NAME:
            return ""
        row = conn.execute(
            "SELECT id FROM ui_modules WHERE tenant_id = ? AND project_id = ? AND name = ? "
            "ORDER BY (parent_id IS NULL) DESC, sort ASC, created_at ASC LIMIT 1",
            (tenant, project, text),
        ).fetchone()
        if row is not None:
            return str(row["id"])
        return self._insert_module_row(conn, tenant, project, text, actor=actor)

    def ensure_module(self, tenant: str, project: str, name: Any, *, actor: str = "system") -> str:
        """按模块名幂等注册目录（测试 / 外部调用入口），返回目录 id。"""
        with self._conn() as conn:
            return self._ensure_module_row(conn, tenant, project, name, actor=actor)

    @staticmethod
    def _module_path_segments(raw: Any) -> list[str]:
        """目录链入参归一：字符串数组 → 逐段去首尾 / 折叠空白、去掉控制字符、限 MAX_MODULE_NAME，
        相邻同名段折叠（文档与功能模块同名时不产生「A / A」）、跳过空段，最多
        MAX_MODULE_PATH_DEPTH 段。目录链来自别的插件（按测试用例生成时复制来源目录结构），
        是数据边界：非数组整体按无效输入拒绝，坏段逐个跳过不报错。"""
        if not isinstance(raw, list):
            raise StoreError("invalid_input", "目录路径必须是数组。")
        segments: list[str] = []
        for item in raw:
            if not isinstance(item, str):
                continue
            text = " ".join(
                "".join(" " if ord(ch) < 32 or ch == "\x7f" else ch for ch in item).split()
            )[:MAX_MODULE_NAME].strip()
            if not text or (segments and segments[-1].casefold() == text.casefold()):
                continue
            segments.append(text)
            if len(segments) >= MAX_MODULE_PATH_DEPTH:
                break
        return segments

    def _ensure_module_path(
        self, conn: sqlite3.Connection, tenant: str, project: str, raw_path: Any, *, actor: str
    ) -> tuple[str, str]:
        """按目录链从顶级逐级落位，返回 (末级目录 id, 末级目录名)；归一后目录链为空返回空串对。

        每一级在「当前上级」下找同名目录，找不到才创建——按测试用例生成时复制来源目录结构
        的落库入口：来源有多少条用例落在同一目录下，目录也只建一次。
        """
        segments = self._module_path_segments(raw_path)
        if not segments:
            return "", ""
        parent_id = ""
        module_id = ""
        for segment in segments:
            row = conn.execute(
                "SELECT id FROM ui_modules WHERE tenant_id = ? AND project_id = ? AND name = ? "
                "AND COALESCE(parent_id, '') = ? ORDER BY sort ASC, created_at ASC LIMIT 1",
                (tenant, project, segment, parent_id),
            ).fetchone()
            module_id = (
                str(row["id"])
                if row is not None
                else self._insert_module_row(conn, tenant, project, segment, parent_id=parent_id, actor=actor)
            )
            parent_id = module_id
        return module_id, segments[-1]

    def _resolve_case_module(
        self,
        conn: sqlite3.Connection,
        tenant: str,
        project: str,
        payload: dict[str, Any],
        *,
        current_id: str,
        current_name: str,
        actor: str,
    ) -> tuple[str, str]:
        """保存载荷的目录归属 → (目录 id, 末级目录名)；可能要在当前事务里补建目录行。

        归属键的优先级从高到低：
        - ``modulePath``：目录链（如 ["需求文档", "登录"]）——逐级复用 / 创建后归到末级，
          AI 按测试用例生成走这条；链为空 = 来源用例未归类，落未分组；
        - ``moduleId``：目录 id（页面目录树下拉），空串 = 未分组；目录不存在按 module_not_found
          拒绝（fail-closed，不静默落别处）；
        - ``module``：模块名文本（旧调用方 / AI 工具按名归属）——同名目录已存在即复用，否则
          建为顶级；空串 = 未分组。
        一个归属键都没带：新建即未分组，更新沿用当前归属。
        """
        if "modulePath" in payload:
            return self._ensure_module_path(conn, tenant, project, payload.get("modulePath"), actor=actor)
        if "moduleId" in payload:
            module_id = str(payload.get("moduleId") or "").strip()
            if not module_id:
                return "", ""
            row = conn.execute(
                "SELECT name FROM ui_modules WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (module_id, tenant, project),
            ).fetchone()
            if row is None:
                raise StoreError("module_not_found", "目录不存在或已被删除。")
            return module_id, str(row["name"])
        if "module" in payload:
            name = _opt_text(payload.get("module"), max_len=MAX_MODULE_NAME)
            if not name:
                return "", ""
            return self._ensure_module_row(conn, tenant, project, name, actor=actor), name
        return current_id, current_name

    # ---------- test suites ----------

    def _row_to_suite(self, row: sqlite3.Row, *, cases_by_id: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
        case_ids = [str(c) for c in _loads(row["case_ids_json"], [])]
        suite: dict[str, Any] = {
            "id": str(row["id"]),
            "versionId": str(row["project_version_id"]),
            "code": str(row["code"]),
            "name": str(row["name"]),
            "description": str(row["description"]),
            "caseIds": case_ids,
            "caseCount": len(case_ids),
            "stopOnFail": bool(row["stop_on_fail"]),
            "createdBy": str(row["created_by"]),
            "createdAt": str(row["created_at"]),
            "updatedAt": str(row["updated_at"]),
        }
        if cases_by_id is not None:
            suite["cases"] = [
                cases_by_id[cid]
                if cid in cases_by_id
                else {"id": cid, "code": "—", "name": "已删除用例", "deleted": True}
                for cid in case_ids
            ]
        return suite

    def list_suites(
        self,
        tenant: str,
        project: str,
        *,
        project_version_id: str | None = None,
        keyword: str | None = None,
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
        sort_by: str = "",
        sort_dir: str = "",
    ) -> dict[str, Any]:
        current, size = _paging(page, page_size)
        sort_key, sort_direction = _resolve_sort(
            sort_by, sort_dir, _SUITE_SORT_EXPRESSIONS, _SUITE_DEFAULT_SORT, _SUITE_DEFAULT_SORT_DIR
        )
        order_sql = _sort_order_sql(
            _SUITE_SORT_EXPRESSIONS[sort_key], sort_direction, _LIST_SORT_TIEBREAK
        )
        clauses = ["tenant_id = ?", "project_id = ?"]
        params: list[Any] = [tenant, project]
        if project_version_id:
            clauses.append("project_version_id = ?")
            params.append(project_version_id)
        if keyword:
            like = _like(keyword)
            clauses.append("(LOWER(code) LIKE ? ESCAPE '\\' OR LOWER(name) LIKE ? ESCAPE '\\')")
            params.extend([like, like])
        where = " AND ".join(clauses)
        with self._conn() as conn:
            total = int(
                conn.execute(f"SELECT COUNT(*) AS c FROM test_suites WHERE {where}", params).fetchone()["c"]
            )
            rows = conn.execute(
                f"SELECT * FROM test_suites WHERE {where} ORDER BY {order_sql} LIMIT ? OFFSET ?",
                [*params, size, (current - 1) * size],
            ).fetchall()
        return {
            "items": [self._row_to_suite(r) for r in rows],
            "total": total,
            "page": current,
            "pageSize": size,
        }

    def get_suite(self, tenant: str, project: str, suite_id: str) -> dict[str, Any]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM test_suites WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (suite_id, tenant, project),
            ).fetchone()
            if row is None:
                raise StoreError("not_found", "测试套件不存在。")
            case_ids = [str(c) for c in _loads(row["case_ids_json"], [])]
            cases_by_id: dict[str, dict[str, Any]] = {}
            if case_ids:
                placeholders = ",".join("?" for _ in case_ids)
                crows = conn.execute(
                    f"SELECT * FROM ui_cases WHERE tenant_id = ? AND project_id = ? AND id IN ({placeholders})",
                    [tenant, project, *case_ids],
                ).fetchall()
                for crow in crows:
                    cases_by_id[str(crow["id"])] = self._row_to_case(crow, include_full=False)
        return self._row_to_suite(row, cases_by_id=cases_by_id)

    def _validate_suite_cases(self, conn: sqlite3.Connection, tenant: str, project: str, raw_ids: Any) -> list[str]:
        if raw_ids is None:
            return []
        if not isinstance(raw_ids, list):
            raise StoreError("invalid_input", "caseIds 必须是数组。")
        cids = [str(c).strip() for c in raw_ids if str(c).strip()]
        if len(cids) > MAX_CASES_PER_SUITE:
            raise StoreError("invalid_input", f"单个套件最多编排 {MAX_CASES_PER_SUITE} 条用例。")
        if not cids:
            return []
        unique = list(dict.fromkeys(cids))
        placeholders = ",".join("?" for _ in unique)
        rows = conn.execute(
            f"SELECT id FROM ui_cases WHERE tenant_id = ? AND project_id = ? AND id IN ({placeholders})",
            [tenant, project, *unique],
        ).fetchall()
        found = {str(r["id"]) for r in rows}
        missing = [c for c in unique if c not in found]
        if missing:
            raise StoreError("not_found", f"包含不存在的用例：{missing[0]}。")
        return cids

    def create_suite(
        self, tenant: str, project: str, project_version_id: str, payload: dict[str, Any], *, actor: str
    ) -> dict[str, Any]:
        name = _require_text(payload.get("name"), "套件名称", max_len=160)
        description = _opt_text(payload.get("description"), max_len=2000)
        stop_on_fail = _to_bool(payload.get("stopOnFail"), default=False)
        now = _utc_now()
        suite_id = _new_id("sut")
        with self._conn() as conn:
            case_ids = self._validate_suite_cases(conn, tenant, project, payload.get("caseIds"))
            code = self._next_code(conn, tenant, project, "suite", "SUT")
            conn.execute(
                "INSERT INTO test_suites (id, tenant_id, project_id, project_version_id, code, name, "
                "description, case_ids_json, stop_on_fail, created_by, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    suite_id,
                    tenant,
                    project,
                    project_version_id,
                    code,
                    name,
                    description,
                    _dumps(case_ids),
                    1 if stop_on_fail else 0,
                    actor,
                    now,
                    now,
                ),
            )
        return self.get_suite(tenant, project, suite_id)

    def update_suite(
        self, tenant: str, project: str, suite_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        current = self.get_suite(tenant, project, suite_id)
        name = _require_text(payload.get("name", current["name"]), "套件名称", max_len=160)
        description = _opt_text(payload.get("description", current["description"]), max_len=2000)
        stop_on_fail = _to_bool(payload.get("stopOnFail"), default=current["stopOnFail"])
        with self._conn() as conn:
            case_ids = (
                self._validate_suite_cases(conn, tenant, project, payload["caseIds"])
                if "caseIds" in payload
                else current["caseIds"]
            )
            conn.execute(
                "UPDATE test_suites SET name = ?, description = ?, case_ids_json = ?, stop_on_fail = ?, "
                "updated_at = ? WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (
                    name,
                    description,
                    _dumps(case_ids),
                    1 if stop_on_fail else 0,
                    _utc_now(),
                    suite_id,
                    tenant,
                    project,
                ),
            )
        return self.get_suite(tenant, project, suite_id)

    def delete_suite(self, tenant: str, project: str, suite_id: str) -> None:
        self.get_suite(tenant, project, suite_id)
        with self._conn() as conn:
            conn.execute(
                "DELETE FROM test_suites WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (suite_id, tenant, project),
            )

    # ---------- runs ----------

    def _row_to_run(self, row: sqlite3.Row, *, include_results: bool = True) -> dict[str, Any]:
        total = int(row["total"] or 0)
        passed = int(row["passed"] or 0)
        failed = int(row["failed"] or 0)
        error = int(row["error"] or 0)
        skipped = int(row["skipped"] or 0)
        pass_rate = round(passed * 100 / total) if total > 0 else None
        status = str(row["status"])
        data: dict[str, Any] = {
            "id": str(row["id"]),
            "versionId": str(row["project_version_id"]),
            "code": str(row["code"]),
            "name": str(row["name"]),
            "status": status,
            "environmentId": str(row["environment_id"]),
            "environmentName": str(row["environment_name"]),
            "nodeId": str(row["node_id"]),
            "nodeName": str(row["node_name"]),
            "browser": str(row["browser"] or "chromium"),
            "headless": bool(row["headless"]),
            # 旧记录的 engine 列为空串（迁移默认 playwright），一律按 Playwright 步骤引擎读。
            "engine": str(row["engine"] or "playwright"),
            "caseIds": _loads(row["case_ids_json"], []),
            "suiteIds": _loads(row["suite_ids_json"], []),
            "total": total,
            "passed": passed,
            "failed": failed,
            "error": error,
            "skipped": skipped,
            "passRate": pass_rate,
            "durationMs": _elapsed_ms(row["started_at"], row["finished_at"], status) or 0,
            "errorMessage": str(row["error_message"] or ""),
            "createdBy": str(row["created_by"]),
            "createdAt": str(row["created_at"]),
            "startedAt": row["started_at"],
            "finishedAt": row["finished_at"],
        }
        if include_results:
            data["results"] = _loads(row["results_json"], [])
        return data

    def list_runs(
        self,
        tenant: str,
        project: str,
        *,
        project_version_id: str | None = None,
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
        sort_by: str = "",
        sort_dir: str = "",
    ) -> dict[str, Any]:
        current, size = _paging(page, page_size)
        sort_key, sort_direction = _resolve_sort(
            sort_by, sort_dir, _RUN_SORT_EXPRESSIONS, _RUN_DEFAULT_SORT, _RUN_DEFAULT_SORT_DIR
        )
        order_sql = _sort_order_sql(
            _RUN_SORT_EXPRESSIONS[sort_key], sort_direction, _LIST_SORT_TIEBREAK
        )
        clauses = ["tenant_id = ?", "project_id = ?"]
        params: list[Any] = [tenant, project]
        if project_version_id:
            clauses.append("project_version_id = ?")
            params.append(project_version_id)
        where = " AND ".join(clauses)
        with self._conn() as conn:
            total = int(conn.execute(f"SELECT COUNT(*) AS c FROM runs WHERE {where}", params).fetchone()["c"])
            rows = conn.execute(
                f"SELECT * FROM runs WHERE {where} ORDER BY {order_sql} LIMIT ? OFFSET ?",
                [*params, size, (current - 1) * size],
            ).fetchall()
        return {
            "items": [self._row_to_run(r, include_results=False) for r in rows],
            "total": total,
            "page": current,
            "pageSize": size,
        }

    def get_run(self, tenant: str, project: str, run_id: str) -> dict[str, Any]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM runs WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (run_id, tenant, project),
            ).fetchone()
        if row is None:
            raise StoreError("not_found", "执行记录不存在。")
        return self._row_to_run(row, include_results=True)

    def has_active_run(self, tenant: str, project: str) -> str | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT id FROM runs WHERE tenant_id = ? AND project_id = ? "
                "AND status IN ('queued', 'running') LIMIT 1",
                (tenant, project),
            ).fetchone()
        return str(row["id"]) if row else None

    def create_run(
        self,
        tenant: str,
        project: str,
        project_version_id: str,
        *,
        name: str,
        environment: dict[str, Any] | None,
        node: dict[str, Any] | None,
        case_ids: list[str],
        suite_ids: list[str],
        total: int,
        headless: bool,
        actor: str,
        engine: str = "playwright",
    ) -> dict[str, Any]:
        now = _utc_now()
        run_id = _new_id("run")
        env_id = str(environment["id"]) if environment else ""
        env_name = str(environment["name"]) if environment else ""
        node_id = str(node["nodeId"]) if node else ""
        node_name = str(node["name"]) if node else ""
        browser = str(environment.get("browser") or "chromium") if environment else "chromium"
        with self._conn() as conn:
            # WHTEST-2404：同项目已有执行时不再直接拒绝——新记录以 queued 状态排队等待
            # （激活顺序由 worker 侧编排注册表保证 FIFO）；只按 RUN_QUEUE_LIMIT 防无界堆积。
            in_flight = conn.execute(
                "SELECT COUNT(*) AS c FROM runs WHERE tenant_id = ? AND project_id = ? "
                "AND status IN ('queued', 'running')",
                (tenant, project),
            ).fetchone()
            if int(in_flight["c"]) >= RUN_QUEUE_LIMIT:
                raise StoreError(
                    "run_queue_full",
                    f"项目执行排队已达上限（{RUN_QUEUE_LIMIT} 个），请等待完成或先取消排队中的任务。",
                )
            code = self._next_code(conn, tenant, project, "run", "UIR")
            conn.execute(
                # Named parameters: the column list and the value list must never drift apart again.
                "INSERT INTO runs (id, tenant_id, project_id, project_version_id, code, name, status, "
                "environment_id, environment_name, node_id, node_name, browser, headless, engine, "
                "case_ids_json, suite_ids_json, total, passed, failed, error, skipped, results_json, "
                "error_message, created_by, created_at, started_at, finished_at) "
                "VALUES (:id, :tenant, :project, :version, :code, :name, 'queued', :env_id, :env_name, "
                ":node_id, :node_name, :browser, :headless, :engine, :case_ids, :suite_ids, :total, "
                "0, 0, 0, 0, '[]', '', :actor, :now, NULL, NULL)",
                {
                    "id": run_id,
                    "tenant": tenant,
                    "project": project,
                    "version": project_version_id,
                    "code": code,
                    "name": name,
                    "env_id": env_id,
                    "env_name": env_name,
                    "node_id": node_id,
                    "node_name": node_name,
                    "browser": browser,
                    "headless": 1 if headless else 0,
                    "engine": engine,
                    "case_ids": _dumps(case_ids),
                    "suite_ids": _dumps(suite_ids),
                    "total": total,
                    "actor": actor,
                    "now": now,
                },
            )
        return self.get_run(tenant, project, run_id)

    def mark_run_running(self, tenant: str, project: str, run_id: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE runs SET status = 'running', started_at = ? WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (_utc_now_ms(), run_id, tenant, project),
            )

    def update_run_progress(
        self,
        tenant: str,
        project: str,
        run_id: str,
        *,
        results: list[dict[str, Any]],
        passed: int,
        failed: int,
        error: int,
        skipped: int,
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE runs SET results_json = ?, passed = ?, failed = ?, error = ?, skipped = ? "
                "WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (_dumps(results), passed, failed, error, skipped, run_id, tenant, project),
            )

    def finish_run(
        self,
        tenant: str,
        project: str,
        run_id: str,
        *,
        status: str,
        results: list[dict[str, Any]] | None = None,
        passed: int | None = None,
        failed: int | None = None,
        error: int | None = None,
        skipped: int | None = None,
        error_message: str = "",
    ) -> None:
        safe_status = status if status in RUN_FINAL_STATUSES else "failed"
        now = _utc_now_ms()
        with self._conn() as conn:
            if results is not None:
                conn.execute(
                    "UPDATE runs SET status = ?, results_json = ?, passed = ?, failed = ?, "
                    "error = ?, skipped = ?, error_message = ?, finished_at = ? "
                    "WHERE id = ? AND tenant_id = ? AND project_id = ?",
                    (
                        safe_status,
                        _dumps(results),
                        passed or 0,
                        failed or 0,
                        error or 0,
                        skipped or 0,
                        error_message[:1000],
                        now,
                        run_id,
                        tenant,
                        project,
                    ),
                )
            else:
                conn.execute(
                    "UPDATE runs SET status = ?, error_message = ?, finished_at = ? "
                    "WHERE id = ? AND tenant_id = ? AND project_id = ?",
                    (safe_status, error_message[:1000], now, run_id, tenant, project),
                )

    def fail_orphan_active_runs(
        self,
        tenant: str,
        project: str,
        exclude_ids: set[str] | frozenset[str],
        *,
        min_age_seconds: float,
    ) -> int:
        """按失败收尾没有任何编排状态可接管、且创建已超过最小时龄的在途执行记录（孤儿）。

        WHTEST-2404 排队化后，「queued/running 但 worker 内存里既无激活状态也无排队项」的
        记录永远不会被编排循环或启动超时兜底接管（兜底只扫内存注册表），会永久占住项目
        排队名额。本方法由 worker 的兜底清扫周期性调用：exclude_ids 携带当前内存里真实
        存在的 runId（激活态 + 排队项），其余在途行一律视为孤儿。min_age_seconds 覆盖
        「runs/create 落库与内存注册之间」的正常微秒级窗口，绝不误杀刚创建的记录。
        """
        cutoff = datetime.now(UTC) - timedelta(seconds=min_age_seconds)
        # tenant / project 传空串 = 不按租户 / 项目过滤：仅供 worker 兜底清扫全库扫描，
        # 与启动清扫（初始化把遗留 active 一律置败）同一敏感级别，不经任何用户读路径。
        clauses = ["status IN ('queued', 'running')"]
        params: list[Any] = []
        if tenant:
            clauses.append("tenant_id = ?")
            params.append(tenant)
        if project:
            clauses.append("project_id = ?")
            params.append(project)
        swept = 0
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT id, created_at FROM runs WHERE {' AND '.join(clauses)}",
                params,
            ).fetchall()
            for row in rows:
                run_id = str(row["id"])
                if run_id in exclude_ids:
                    continue
                created = _parse_ts(str(row["created_at"] or ""))
                if created is None or created >= cutoff:
                    continue
                conn.execute(
                    "UPDATE runs SET status = 'failed', error_message = ?, finished_at = ? "
                    "WHERE id = ? AND status IN ('queued', 'running')",
                    ("执行编排状态丢失，已自动按失败收尾。", _utc_now_ms(), run_id),
                )
                swept += 1
        return swept

    def delete_run(self, tenant: str, project: str, run_id: str) -> None:
        run = self.get_run(tenant, project, run_id)
        if run["status"] in RUN_ACTIVE_STATUSES:
            raise StoreError("invalid_state", "执行中的记录不能删除，请先取消。")
        with self._conn() as conn:
            self._cleanup_run_artifacts(conn, tenant, project, run_id)
            conn.execute(
                "DELETE FROM runs WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (run_id, tenant, project),
            )

    # ---------- status / overview / clone ----------

    def status_summary(
        self, tenant: str, project: str, *, project_version_id: str | None = None
    ) -> dict[str, Any]:
        ver_clause = " AND project_version_id = ?" if project_version_id else ""
        ver_params = [tenant, project, project_version_id] if project_version_id else [tenant, project]
        with self._conn() as conn:
            cases = int(
                conn.execute(
                    f"SELECT COUNT(*) AS c FROM ui_cases WHERE tenant_id = ? AND project_id = ?{ver_clause}",
                    ver_params,
                ).fetchone()["c"]
            )
            suites = int(
                conn.execute(
                    f"SELECT COUNT(*) AS c FROM test_suites WHERE tenant_id = ? AND project_id = ?{ver_clause}",
                    ver_params,
                ).fetchone()["c"]
            )
            runs = int(
                conn.execute(
                    f"SELECT COUNT(*) AS c FROM runs WHERE tenant_id = ? AND project_id = ?{ver_clause}",
                    ver_params,
                ).fetchone()["c"]
            )
            last_row = conn.execute(
                f"SELECT * FROM runs WHERE tenant_id = ? AND project_id = ?{ver_clause} ORDER BY created_at DESC LIMIT 1",
                ver_params,
            ).fetchone()
            active_run = conn.execute(
                "SELECT id FROM runs WHERE tenant_id = ? AND project_id = ? "
                "AND status IN ('queued', 'running') LIMIT 1",
                (tenant, project),
            ).fetchone()

        return {
            "hasVersion": bool(project_version_id),
            "versionScope": "current" if project_version_id else "all",
            "counts": {
                "cases": cases,
                "suites": suites,
                "runs": runs,
            },
            "lastRun": self._row_to_run(last_row, include_results=False) if last_row else None,
            "activeRunId": str(active_run["id"]) if active_run else None,
        }

    def quality_metrics(
        self, tenant: str, project: str, *, project_version_id: str | None = None
    ) -> dict[str, Any]:
        """Raw counts behind the project-overview metrics (worker action ``overview/metric``).

        - ``total``: UI cases in scope.
        - ``runResults`` / ``runExecuted``: passed / failed / error / skipped summed over every finished
          run in scope (queued and running ones have no verdict yet), and the executed total. Skipped
          cases never ran (stop-on-fail, a disabled step), so the pass rate is "passed / executed": a
          run with one failure and seventeen skips is not counted as eighteen failures.
        """
        clauses = ["tenant_id = ?", "project_id = ?"]
        params: list[Any] = [tenant, project]
        if project_version_id:
            clauses.append("project_version_id = ?")
            params.append(project_version_id)
        scope = " AND ".join(clauses)
        run_scope = f"{scope} AND status NOT IN ('queued', 'running')"
        with self._conn() as conn:
            cases = int(
                conn.execute(f"SELECT COUNT(*) AS c FROM ui_cases WHERE {scope}", params).fetchone()["c"]
            )
            totals = conn.execute(
                "SELECT COALESCE(SUM(passed), 0) AS passed, COALESCE(SUM(failed), 0) AS failed, "
                "COALESCE(SUM(error), 0) AS error "
                f"FROM runs WHERE {run_scope}",
                params,
            ).fetchone()
        results = {key: int(totals[key] or 0) for key in ("passed", "failed", "error")}
        return {
            "total": cases,
            "runResults": results,
            "runExecuted": results["passed"] + results["failed"] + results["error"],
        }

    def clone_from_version(
        self,
        tenant: str,
        project: str,
        *,
        from_version_id: str,
        to_version_id: str,
        actor: str,
        from_version_name: str | None = None,
    ) -> dict[str, Any]:
        if from_version_id == to_version_id:
            raise StoreError("invalid_input", "源版本与目标版本不能相同。")
        now = _utc_now()
        with self._conn() as conn:
            for tbl in ("ui_cases", "test_suites"):
                cnt = int(
                    conn.execute(
                        f"SELECT COUNT(*) AS c FROM {tbl} WHERE tenant_id = ? AND project_id = ? AND project_version_id = ?",
                        (tenant, project, to_version_id),
                    ).fetchone()["c"]
                )
                if cnt > 0:
                    raise StoreError("version_not_empty", "当前版本已有用例或套件数据，不能直接覆盖复制。")
            src_cases = conn.execute(
                "SELECT * FROM ui_cases WHERE tenant_id = ? AND project_id = ? AND project_version_id = ?",
                (tenant, project, from_version_id),
            ).fetchall()
            src_suites = conn.execute(
                "SELECT * FROM test_suites WHERE tenant_id = ? AND project_id = ? AND project_version_id = ?",
                (tenant, project, from_version_id),
            ).fetchall()

            # 元素库已下线（t-1094）：克隆只复制用例与套件，页面（POM）不再复制。
            case_id_map: dict[str, str] = {}
            label = from_version_name or from_version_id
            for row in src_cases:
                new_cid = _new_id("uic")
                case_id_map[str(row["id"])] = new_cid
                code = self._next_code(conn, tenant, project, "case", "UIC")
                steps = _loads(row["steps_json"], [])
                remapped_steps = []
                for step in steps:
                    if isinstance(step, dict):
                        remapped_steps.append(dict(step))
                history = [{"at": now, "by": actor, "action": "clone", "note": f"从版本 {label} 复制"}]
                conn.execute(
                    "INSERT INTO ui_cases (id, tenant_id, project_id, project_version_id, code, name, "
                    "module, module_id, priority, origin, description, preconditions, tags_json, steps_json, "
                    "requirement_ids_json, source_ref_json, history_json, created_by, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        new_cid,
                        tenant,
                        project,
                        to_version_id,
                        code,
                        row["name"],
                        row["module"],
                        # 目录是项目级的（不分版本），副本沿用源用例的目录归属。
                        row["module_id"],
                        row["priority"],
                        row["origin"],
                        row["description"],
                        row["preconditions"],
                        row["tags_json"],
                        _dumps(remapped_steps),
                        # 版本克隆保留需求关联（追溯跨版本延续，与 test-cases 的版本副本同语义）。
                        row["requirement_ids_json"],
                        row["source_ref_json"],
                        _dumps(history),
                        actor,
                        now,
                        now,
                    ),
                )

            cloned_suites = 0
            for row in src_suites:
                new_sid = _new_id("sut")
                code = self._next_code(conn, tenant, project, "suite", "SUT")
                old_cids = [str(c) for c in _loads(row["case_ids_json"], [])]
                new_cids = [case_id_map[c] for c in old_cids if c in case_id_map]
                conn.execute(
                    "INSERT INTO test_suites (id, tenant_id, project_id, project_version_id, code, name, "
                    "description, case_ids_json, stop_on_fail, created_by, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        new_sid,
                        tenant,
                        project,
                        to_version_id,
                        code,
                        row["name"],
                        row["description"],
                        _dumps(new_cids),
                        row["stop_on_fail"],
                        actor,
                        now,
                        now,
                    ),
                )
                cloned_suites += 1

        return {
            "clonedCases": len(case_id_map),
            "clonedSuites": cloned_suites,
        }

    # ---------- page runs（页面 AI 任务「进行中」占位，与需求插件同语义） ----------

    @staticmethod
    def _page_run_view(row: sqlite3.Row) -> dict[str, Any]:
        progress: Any = None
        raw = str(row["progress_json"] or "")
        if raw:
            progress = _loads(raw, None)
        return {
            "id": str(row["id"]),
            "kind": str(row["kind"]),
            "runKey": str(row["run_key"]),
            "status": str(row["status"]),
            "progress": progress,
            "startedAt": str(row["started_at"]),
            "updatedAt": str(row["updated_at"]),
        }

    @staticmethod
    def _page_run_row_is_live(row: sqlite3.Row, now: str) -> bool:
        """判活：running 且 updatedAt 在租期内（与需求插件同口径，页面只比服务端时钟）。"""
        try:
            updated = datetime.strptime(str(row["updated_at"]), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
            now_dt = datetime.strptime(now, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        except ValueError:
            return False
        return timedelta(0) <= (now_dt - updated) <= timedelta(seconds=PAGE_RUN_LEASE_SECONDS)

    @staticmethod
    def _page_run_progress_str(progress: dict[str, Any] | None) -> str:
        if progress is None:
            return ""
        raw = json.dumps(progress, ensure_ascii=False)
        # 超大进度不落库（恢复预算有限）：保留行做状态记账，progress 读回为空。
        return "" if len(raw.encode("utf-8")) > PAGE_RUN_MAX_PROGRESS_BYTES else raw

    @staticmethod
    def _merge_page_run_progress(
        existing: sqlite3.Row | None, incoming: dict[str, Any] | None, incoming_str: str
    ) -> str:
        """UPDATE 分支合并 progress（整列覆盖会冲掉上一次普通 save 回写的 handoffId）。"""
        if existing is None:
            return incoming_str
        raw = str(existing["progress_json"] or "")
        if not raw:
            return incoming_str
        merged = _loads(raw, None)
        if not isinstance(merged, dict) or not isinstance(incoming, dict):
            return incoming_str
        merged = {**merged, **incoming}
        merged_str = json.dumps(merged, ensure_ascii=False)
        if len(merged_str.encode("utf-8")) <= PAGE_RUN_MAX_PROGRESS_BYTES:
            return merged_str
        # 合并后超预算：退回仅 incoming（incoming_str 已按预算封顶），再超才是空。
        return incoming_str

    def now_iso(self) -> str:
        """与 ui_page_runs.updated_at 同一时钟同一格式：页面判活只比两者之差。"""
        return _utc_now()

    def save_page_run(
        self,
        tenant_id: str,
        project_id: str,
        owner_id: str,
        *,
        kind: str,
        run_key: str,
        progress: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Upsert 一条本发起人的页面 AI 任务占位（只存 running 一态，收尾删行）。"""
        clean_kind = str(kind or "").strip()
        if clean_kind not in PAGE_RUN_KINDS:
            raise StoreError("invalid_request", "无效的运行类型。")
        clean_key = str(run_key or "").strip()
        if not clean_key:
            raise StoreError("invalid_request", "缺少运行标识。")
        clean_owner = str(owner_id or "").strip() or "admin"
        progress_str = self._page_run_progress_str(progress)
        now = _utc_now()
        with self._conn() as conn:
            existing = conn.execute(
                """
                SELECT * FROM ui_page_runs
                WHERE tenant_id = ? AND project_id = ? AND owner_id = ? AND kind = ? AND run_key = ?
                """,
                (tenant_id, project_id, clean_owner, clean_kind, clean_key),
            ).fetchone()
            final_progress_str = self._merge_page_run_progress(existing, progress, progress_str)
            conn.execute(
                """
                INSERT INTO ui_page_runs (
                    id, tenant_id, project_id, owner_id, kind, run_key,
                    status, progress_json, started_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'running', ?, ?, ?)
                ON CONFLICT (tenant_id, project_id, owner_id, kind, run_key) DO UPDATE SET
                    status = 'running',
                    progress_json = ?,
                    updated_at = excluded.updated_at
                """,
                (
                    _new_id("pagerun"),
                    tenant_id,
                    project_id,
                    clean_owner,
                    clean_kind,
                    clean_key,
                    progress_str,
                    now,
                    now,
                    final_progress_str,
                ),
            )
            self._bound_page_runs(conn, tenant_id, project_id, clean_owner, clean_kind)
            row = conn.execute(
                """
                SELECT * FROM ui_page_runs
                WHERE tenant_id = ? AND project_id = ? AND owner_id = ? AND kind = ? AND run_key = ?
                """,
                (tenant_id, project_id, clean_owner, clean_kind, clean_key),
            ).fetchone()
        assert row is not None
        return self._page_run_view(row)

    def acquire_page_run(
        self,
        tenant_id: str,
        project_id: str,
        owner_id: str,
        *,
        kind: str,
        run_key: str,
        progress: dict[str, Any] | None = None,
        adopt_handoff: bool = False,
    ) -> dict[str, Any]:
        """原子占位：判活、认领与占位收进同一把锁区间（模块级 RLock，经 _conn）。

        - 同范围已有存活行（running 且租期内）：busy=True 返回该行原貌，不续租不覆盖不删；
        - 无行：新建占位（created=True）；孤儿行（超租期）视同可接管，重置 started_at；
        - adopt_handoff=True（对话工具首触）：存活行 progress 带 handoffPending 时原子认领——
          刷新租期、合并 progress 并清标记，返回 created=True；认领与判活在同一锁区间，
          并发的第二个 acquire 因标记已清自然 busy，双开保护不降级。
        """
        clean_kind = str(kind or "").strip()
        if clean_kind not in PAGE_RUN_KINDS:
            raise StoreError("invalid_request", "无效的运行类型。")
        clean_key = str(run_key or "").strip()
        if not clean_key:
            raise StoreError("invalid_request", "缺少运行标识。")
        clean_owner = str(owner_id or "").strip() or "admin"
        progress_str = self._page_run_progress_str(progress)
        now = _utc_now()
        with self._conn() as conn:
            existing = conn.execute(
                """
                SELECT * FROM ui_page_runs
                WHERE tenant_id = ? AND project_id = ? AND owner_id = ? AND kind = ? AND run_key = ?
                """,
                (tenant_id, project_id, clean_owner, clean_kind, clean_key),
            ).fetchone()
            if existing is not None and self._page_run_row_is_live(existing, now):
                existing_progress = _loads(str(existing["progress_json"] or ""), None)
                if adopt_handoff and isinstance(existing_progress, dict) and existing_progress.get("handoffPending"):
                    merged_progress = {**existing_progress, **(progress or {})}
                    merged_progress.pop("handoffPending", None)
                    merged_str = self._page_run_progress_str(merged_progress)
                    conn.execute(
                        """
                        UPDATE ui_page_runs
                        SET status = 'running', progress_json = ?, started_at = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (merged_str, now, now, str(existing["id"])),
                    )
                    claimed = conn.execute(
                        """
                        SELECT * FROM ui_page_runs
                        WHERE tenant_id = ? AND project_id = ? AND owner_id = ? AND kind = ? AND run_key = ?
                        """,
                        (tenant_id, project_id, clean_owner, clean_kind, clean_key),
                    ).fetchone()
                    assert claimed is not None
                    return {"created": True, "busy": False, "run": self._page_run_view(claimed)}
                return {"created": False, "busy": True, "run": self._page_run_view(existing)}
            final_progress_str = self._merge_page_run_progress(existing, progress, progress_str)
            conn.execute(
                """
                INSERT INTO ui_page_runs (
                    id, tenant_id, project_id, owner_id, kind, run_key,
                    status, progress_json, started_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'running', ?, ?, ?)
                ON CONFLICT (tenant_id, project_id, owner_id, kind, run_key) DO UPDATE SET
                    status = 'running',
                    progress_json = ?,
                    started_at = excluded.started_at,
                    updated_at = excluded.updated_at
                """,
                (
                    _new_id("pagerun"),
                    tenant_id,
                    project_id,
                    clean_owner,
                    clean_kind,
                    clean_key,
                    progress_str,
                    now,
                    now,
                    final_progress_str,
                ),
            )
            self._bound_page_runs(conn, tenant_id, project_id, clean_owner, clean_kind)
            row = conn.execute(
                """
                SELECT * FROM ui_page_runs
                WHERE tenant_id = ? AND project_id = ? AND owner_id = ? AND kind = ? AND run_key = ?
                """,
                (tenant_id, project_id, clean_owner, clean_kind, clean_key),
            ).fetchone()
        assert row is not None
        return {"created": True, "busy": False, "run": self._page_run_view(row)}

    def list_page_runs(
        self,
        tenant_id: str,
        project_id: str,
        owner_id: str,
        *,
        kind: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clean_owner = str(owner_id or "").strip() or "admin"
        clean_kind = str(kind or "").strip()
        if clean_kind and clean_kind not in PAGE_RUN_KINDS:
            raise StoreError("invalid_request", "无效的运行类型。")
        where = "tenant_id = ? AND project_id = ? AND owner_id = ?"
        params: list[Any] = [tenant_id, project_id, clean_owner]
        if clean_kind:
            where += " AND kind = ?"
            params.append(clean_kind)
        with self._conn() as conn:
            # 孤儿自愈先于读取：判不出存活的残行在读取方（徽标 / 转交预检）直接消失并解锁。
            rows = conn.execute(
                "SELECT * FROM ui_page_runs WHERE " + where + " ORDER BY updated_at DESC, rowid DESC",
                params,
            ).fetchall()
            now = _utc_now()
            stale_ids = [str(row["id"]) for row in rows if not self._page_run_row_is_live(row, now)]
            for row_id in stale_ids:
                conn.execute("DELETE FROM ui_page_runs WHERE id = ?", (row_id,))
            kept = [row for row in rows if str(row["id"]) not in set(stale_ids)]
        return [self._page_run_view(row) for row in kept[: max(1, min(int(limit or 50), 200))]]

    def delete_page_run(
        self,
        tenant_id: str,
        project_id: str,
        owner_id: str,
        *,
        kind: str,
        run_key: str,
    ) -> bool:
        """Delete the caller's run row; a missing key counts as gone."""
        clean_kind = str(kind or "").strip()
        if clean_kind not in PAGE_RUN_KINDS:
            raise StoreError("invalid_request", "无效的运行类型。")
        clean_key = str(run_key or "").strip()
        if not clean_key:
            raise StoreError("invalid_request", "缺少运行标识。")
        clean_owner = str(owner_id or "").strip() or "admin"
        with self._conn() as conn:
            return (
                conn.execute(
                    """
                    DELETE FROM ui_page_runs
                    WHERE tenant_id = ? AND project_id = ? AND owner_id = ? AND kind = ? AND run_key = ?
                    """,
                    (tenant_id, project_id, clean_owner, clean_kind, clean_key),
                ).rowcount
                > 0
            )

    def settle_page_runs_by_handoff(
        self,
        tenant_id: str,
        project_id: str,
        owner_id: str,
        *,
        handoff_id: str,
        status: str,
        error: str = "",
        unadopted_only: bool = False,
    ) -> int:
        """转交回合结束时按转交 id 收口占位行（平台 ``ai/page-run-settle``，见 apps/server chat_handoff_settle）。

        页面转交 AI 生成 / 修复 / 目标建议 / 定位推荐前登记的占位行带 ``progress.handoffId``；
        对话工具认领、回填结果。会话在工具认领之前就结束（AI 对话面板里停止、模型出错、没调用
        工具）时没有谁会碰那一行：目标 / 定位生成转圈、同范围再次发起被拒，只能等 150 秒租期。
        这里在同一个锁区间内收口本发起人 ``progress.handoffId`` 等于 ``handoff_id`` 且仍在
        running 的行，返回收口的行数：
        - 已被任务工具认领的行（认领时清掉 handoffPending）：``unadopted_only`` 时不动，归工具收口；
        - 工具已回填结果（``progress.status`` 为 done / error）的行：留给页面消费，不覆盖；
        - 结果消费类（``PAGE_RUN_RESULT_KINDS``）→ 回填可读失败（``progress.status=error``），行保持
          可读，页面轮询取到后展示并删行；
        - 其余 → 删行。
        """
        clean_ref = str(handoff_id or "").strip()
        if not clean_ref:
            raise StoreError("invalid_request", "缺少转交标识。")
        if str(status or "").strip() not in ("cancelled", "failed"):
            raise StoreError("invalid_request", "占位收口状态只能是 cancelled 或 failed。")
        message = str(error or "")[:500]
        now = _utc_now()
        settled = 0
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM ui_page_runs
                WHERE tenant_id = ? AND project_id = ? AND owner_id = ? AND status = 'running'
                """,
                (tenant_id, project_id, str(owner_id or "").strip() or "admin"),
            ).fetchall()
            for row in rows:
                progress = _loads(str(row["progress_json"] or ""), None)
                if not isinstance(progress, dict) or str(progress.get("handoffId") or "") != clean_ref:
                    continue
                if unadopted_only and not progress.get("handoffPending"):
                    continue
                if str(progress.get("status") or "") in ("done", "error"):
                    continue
                row_id = str(row["id"])
                if str(row["kind"]) not in PAGE_RUN_RESULT_KINDS:
                    conn.execute("DELETE FROM ui_page_runs WHERE id = ?", (row_id,))
                else:
                    merged = {**progress, "handoffPending": False, "status": "error", "error": message}
                    conn.execute(
                        "UPDATE ui_page_runs SET progress_json = ?, updated_at = ? WHERE id = ?",
                        (self._page_run_progress_str(merged), now, row_id),
                    )
                settled += 1
        return settled

    def _bound_page_runs(
        self, conn: sqlite3.Connection, tenant_id: str, project_id: str, owner_id: str, kind: str
    ) -> None:
        """每个发起人每类只保留最新 N 条：孤儿行由读取方按租期清，这里兜底有界。"""
        conn.execute(
            """
            DELETE FROM ui_page_runs
            WHERE tenant_id = ? AND project_id = ? AND owner_id = ? AND kind = ?
              AND id NOT IN (
                  SELECT id FROM ui_page_runs
                  WHERE tenant_id = ? AND project_id = ? AND owner_id = ? AND kind = ?
                  ORDER BY updated_at DESC, rowid DESC
                  LIMIT ?
              )
            """,
            (tenant_id, project_id, owner_id, kind, tenant_id, project_id, owner_id, kind, PAGE_RUN_MAX_PER_OWNER),
        )

    # NOTE: ai_case_gen_drafts 表保留（历史数据不动、不迁移不 drop）：AI 生成已改为解析成功
    # 直接建用例（cases/apply-ai），弹窗草稿链路（ai/draft-* 动作与 store 读写方法）已下线。
    # ui_cases.status 列同样按历史数据口径保留（评审流转已整体移除，见建表处注释）。
