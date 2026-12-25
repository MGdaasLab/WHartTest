"""SQLite + content-addressed blob storage for WHartTest Requirements plugin."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from ai_prompts import (
    DEFAULT_DOC_REVIEW_DIMENSIONS_EN,
    DEFAULT_DOC_REVIEW_DIMENSIONS_ZH,
    hydrate_checklist_and_score,
    summarize_doc_review,
)

MAX_REVIEW_DIMENSIONS = 20
DEFAULT_REVIEW_CONCURRENCY = 3
MIN_REVIEW_CONCURRENCY = 1
MAX_REVIEW_CONCURRENCY = 6

VALID_PRIORITIES = frozenset({"P0", "P1", "P2"})
VALID_REQ_STATUSES = frozenset({"pending", "approved", "needs_improvement"})
VALID_DOC_TYPES = frozenset({"PRD", "SRS", "USER_STORY"})
# WHTEST-1198: 人工确认流程已移除，AI 评审完成即终态 approved；历史库里遗留的
# pending_confirm / rejected 只读兼容，展示与统计一律按已评审对待。
VALID_DOC_REVIEW_STATUSES = frozenset({"unreviewed", "approved"})
DOC_REVIEWED_STATUSES = frozenset({"approved", "pending_confirm", "rejected"})
VALID_ISSUE_SEVERITIES = frozenset({"high", "medium", "low"})
VALID_ISSUE_STATES = frozenset({"open", "resolved", "dismissed", "converted"})
# 需求列表排序白名单：前端列 key → 固定 SQL 表达式；白名单外的 sortBy / 非法 sortDir
# 一律回落默认排序（更新时间倒序）。排序表达式绝不拼接用户输入。
_REQUIREMENT_SORT_COLUMNS: dict[str, str] = {
    "code": "r.code COLLATE NOCASE",
    "title": "r.title COLLATE NOCASE",
    "module": "COALESCE(m.name, '') COLLATE NOCASE",
    "priority": "r.priority",
    "owner": "r.owner COLLATE NOCASE",
    "updated": "r.updated_at",
    "docver": "COALESCE(NULLIF(dv.version_label, ''), d.current_version, '') COLLATE NOCASE",
    "ver": "r.project_version_name COLLATE NOCASE",
}
_REQUIREMENT_DEFAULT_SORT = "updated"
_REQUIREMENT_DEFAULT_SORT_DIR = "desc"
_REQUIREMENT_DEFAULT_ORDER = "r.updated_at DESC, r.created_at DESC, r.id DESC"


def _requirement_order_sql(sort_by: str, sort_dir: str) -> str:
    """需求列表 ORDER BY：白名单外的字段整体回落默认排序，非法方向回落默认方向。"""
    key = str(sort_by or "").strip()
    if key not in _REQUIREMENT_SORT_COLUMNS:
        return _REQUIREMENT_DEFAULT_ORDER
    raw_dir = str(sort_dir or "").strip().lower()
    direction = raw_dir if raw_dir in ("asc", "desc") else _REQUIREMENT_DEFAULT_SORT_DIR
    sql_dir = "ASC" if direction == "asc" else "DESC"
    if key == _REQUIREMENT_DEFAULT_SORT:
        # 与默认排序同口径：主序 updated_at，次序 created_at；稳定 id tiebreaker。
        return f"r.updated_at {sql_dir}, r.created_at {sql_dir}, r.id {sql_dir}"
    return f"{_REQUIREMENT_SORT_COLUMNS[key]} {sql_dir}, r.id {sql_dir}"


# Requirement titles are stored clipped to this many chars (the compare report clips `addedByCode`
# titles to the same cap even earlier), so a title at the cap is not a unique identity by itself.
MAX_REQ_TITLE_CHARS = 120
# 库文件统一规范为 <插件域名>.sqlite3：requirements.db 是历史名，启动时一次性原子改名
# 迁移（见 _migrate_legacy_db），新库一律直接落在 DB_FILENAME 上。
DB_FILENAME = "requirements.sqlite3"
LEGACY_DB_FILENAME = "requirements.db"

_LOG = logging.getLogger("wharttest.plugins.requirements.store")


# 评审 / 需码对照的进行中状态（WHTEST-1256 / 1260 / 1274）：原先只活在页面 iframe 的内存里，切走再回来
# 就被重置（进度丢失、评审状态显示回「未评审」）。进行中的评审与对照按「租户 × 项目 × 发起人 × kind ×
# run_key」落同一张表，页面回来时据此恢复显示。running 是页面的唯一落库状态：跑完 / 失败即删行（终态
# 事实在 document_reviews / compare 报告里），租期 150 秒（页面心跳续
# updated_at，超过租期的行视为上次离开页面被打断）。例外（t-1135）：转交对话执行的 review_job 占位
# 由对话侧工具收尾回写终态（done / failed / cancelled + 结果引用），页面轮询读到终态即展示结果。
# kind=split_job（WHTEST-1385）：拆解转交对话执行的跨页并发占位。发起页登记「文档 × 修订版 × 模块
# 范围」的进行中占位，同范围已有存活占位时其它页面 / 对话侧工具拒绝再次发起；对话侧工具
# 开跑续租同一 runKey、收尾删行，无人收尾的占位按同一租期过期，不会永久挡住后续发起。
PAGE_RUN_KINDS = frozenset({"doc_review", "compare_align", "split_job", "doc_diff", "review_job", "casegen_job", "commit_impact", "doc_dedupe", "code_doc"})
# 终态（t-1135）：转交对话执行的分析（review_job）由对话侧工具收尾回写终态——页面轮询读到
# 终态即展示评审结果 / 失败原因，不再等租期过期。running 之外的合法状态只此三个；
# 终态行不是「进行中」（_page_run_row_is_live 只认 running），租期与归属校验口径不变。
PAGE_RUN_TERMINAL_STATUSES = frozenset({"done", "failed", "cancelled"})
PAGE_RUN_STATUSES = frozenset({"running", *PAGE_RUN_TERMINAL_STATUSES})
# 终态回写附带的进度键：新一轮占位接管（acquire 的 UPSERT 分支）时从既有 progress 里剥掉，
# 防止上一轮的 result / error 残留混进下一轮的恢复展示。
_PAGE_RUN_TERMINAL_PROGRESS_KEYS = frozenset({"result", "error", "finishedAt"})
PAGE_RUN_MAX_PROGRESS_BYTES = 64 * 1024
PAGE_RUN_MAX_PER_OWNER = 20
# 存活租期与页面 ui/pageRuns.js 的 LEASE_MS、工具侧 requirement_tools._PAGE_RUN_LEASE_SECONDS
# 同口径（150 秒）：原子占位（acquire_page_run，WHTEST-1402）据此在服务端判定行是否存活。
PAGE_RUN_LEASE_SECONDS = 150

# 单次提交的影响分析（变更对照 · 代码变更 · 提交记录）：每个项目只保留最近这么多条，旧的在写入时淘汰。
COMMIT_IMPACT_MAX_PER_PROJECT = 500

_SAFE_SHA_RE = re.compile(r"^[0-9a-f]{64}$")

# 评审建议行首的序号/项目符号前缀，如 "1. "/"1、"、"2)"、"10）"、"（3）"、"- "、"• "。
# 必须用前缀语义而非字符集语义：小数点后不能再跟数字（"1.5 秒…"是正文），
# 且不含分隔符的行首数字（"2FA…"、"3 次失败…"）不能当序号剥掉（WHTEST-851）。
_SUGGESTION_LIST_PREFIX_RE = re.compile(
    r"^\s*(?:[-*•·]\s*)*(?:(?:\d+(?:\.(?!\d)|[、)）])|[（(]\d+[)）])+\s*)?"
)


class StoreError(Exception):
    """Domain validation or not-found error surfaced cleanly to T1 JSON-RPC."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(text: Any) -> datetime | None:
    """解析库内 %Y-%m-%dT%H:%M:%SZ 时间戳；空 / 坏值返回 None（调用方按不可判活处理）。"""
    value = str(text or "").strip()
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None


def _page_run_row_is_live(row: Any, now: str) -> bool:
    """行是否存活：running 且 updated_at 在租期内（与页面 / 工具侧同口径，WHTEST-1402）。

    updated_at 缺失或坏值一律按不存活处理：宁可放行让占位重建，不可误判存活永久挡住发起。
    """
    if str(row["status"]) != "running":
        return False
    updated = _parse_utc(row["updated_at"])
    if updated is None:
        return False
    now_dt = _parse_utc(now) or datetime.now(UTC)
    return 0 <= (now_dt - updated).total_seconds() <= PAGE_RUN_LEASE_SECONDS


def _merge_page_run_progress(
    existing_row: Any,
    incoming: dict[str, Any] | None,
    incoming_str: str,
    *,
    drop_terminal_keys: bool = False,
) -> str:
    """UPDATE 分支的合并语义：merged = {**existing, **incoming}（不再整列覆盖 progress）。

    续租 / 回写只传增量字段（如 {docName}、handoffId），不得冲掉既有 progress；合并序列化
    超 PAGE_RUN_MAX_PROGRESS_BYTES 时退回仅 incoming（incoming_str 已按预算封顶），再超才是
    空串（状态记账行口径不变）。行不存在 / 既有 progress 不是对象时按 incoming 落库。
    ``drop_terminal_keys=True``（终态行被新一轮 acquire 接管时）：剥掉上一轮的终态键
    （result / error / finishedAt），避免旧结论残留进新一轮的 progress。
    """
    if existing_row is None:
        return incoming_str
    raw = str(existing_row["progress_json"] or "")
    existing_progress: Any = None
    if raw:
        try:
            existing_progress = json.loads(raw)
        except json.JSONDecodeError:
            existing_progress = None
    if not isinstance(existing_progress, dict):
        return incoming_str
    merged = {**existing_progress, **(incoming if isinstance(incoming, dict) else {})}
    if drop_terminal_keys:
        for key in _PAGE_RUN_TERMINAL_PROGRESS_KEYS:
            merged.pop(key, None)
    merged_str = json.dumps(merged, ensure_ascii=False)
    if len(merged_str.encode("utf-8")) <= PAGE_RUN_MAX_PROGRESS_BYTES:
        return merged_str
    return incoming_str


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex[:12]}"

def _parse_utc(text: Any) -> datetime | None:
    """Parse a store timestamp (the ``_utc_now`` format); anything else counts as unknown."""
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw[:-1] + "+00:00" if raw.endswith("Z") else raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


# 自动生成的文档版本号默认是 V1 / V2 / V3 的顺序号（历史数据里的 v1.0 / v1.1 是旧默认值，
# 已入库的标签属于用户数据，不随本次改动重写）。
_DOC_VERSION_RE = re.compile(r"^[vV](\d+)(?:\.\d+)*$")


def _next_doc_version_label(used_labels: set[str], current: str = "") -> str:
    """取下一个未被占用的顺序号（V1、V2、V3…），忽略旧标签的次版本位。"""
    m = _DOC_VERSION_RE.match(str(current or "").strip())
    n = (int(m.group(1)) if m else 0) + 1
    while f"v{n}" in used_labels:
        n += 1
    return f"V{n}"


def _bump_doc_version(current: str, *, major: bool = False) -> str:
    # major 仅为兼容旧调用方保留：顺序号不区分主次版本。
    return _next_doc_version_label(set(), current)


def _json_loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


# ---------- requirement source text (batch, cross-plugin AI context) ----------
# The excerpt feeds a model prompt on the consumer side, so one answer must stay far below the
# interop 1 MiB response budget: 50 requirements * 6000 chars is the hard ceiling.
SOURCE_TEXT_DEFAULT_CHARS = 3000
SOURCE_TEXT_MIN_CHARS = 300
SOURCE_TEXT_MAX_CHARS = 6000
SOURCE_TEXT_MAX_IDS = 50


# ---------- requirement coordinates (batch, cross-plugin display metadata) ----------
# The Test Cases page groups its navigation tree by the requirement's document -> module. Ids and
# names only (no descriptions), so 200 ids answer in a few dozen KiB — well inside the interop
# response budget — and one call replaces a per-requirement lookup.
COORDS_MAX_IDS = 200
_SOURCE_DOC_TEXT_CAP = 240_000  # same in-memory guard as get_document's inline text
# importer puts the section line into source_ref ("登录 · L42"); bullets only carry "#2".
_SOURCE_LINE_REF_RE = re.compile(r"[·\s]L(\d+)\s*$")
# Duplicate headings get disambiguated names ("用户管理 / 功能描述", "功能描述 (2)"): the base
# heading text is the last path segment without the numeric suffix.
_SOURCE_MODULE_SUFFIX_RE = re.compile(r"\s*\(\d+\)\s*$")


def _source_module_base(name: str) -> str:
    base = str(name or "").strip().split(" / ")[-1].strip()
    return _SOURCE_MODULE_SUFFIX_RE.sub("", base).strip().casefold()


def _source_title_key(title: str) -> str:
    return re.sub(r"\s+", "", str(title or "")).casefold()


def _source_titles_related(requirement_title: str, section_title: str) -> bool:
    """Whether a section heading plausibly belongs to the requirement (guards shifted line refs)."""
    left = _source_title_key(requirement_title)
    right = _source_title_key(section_title)
    if not left or not right:
        return False
    return left == right or left in right or right in left


def _source_span_of(item: dict[str, Any], total_lines: int) -> tuple[int, int, str] | None:
    try:
        start = int(item.get("lineStart") or 1)
        end = int(item.get("lineEnd") or total_lines)
    except (TypeError, ValueError):
        return None
    if start > total_lines:  # outline from a longer version than the text we loaded
        return None
    start = max(1, start)
    end = max(start, min(total_lines, end))
    return start, end, str(item.get("title") or item.get("name") or "")


def _source_narrowest_section(
    sections: list[dict[str, Any]], line: int, total_lines: int
) -> tuple[int, int, str] | None:
    best: tuple[int, int, str] | None = None
    for sec in sections:
        span = _source_span_of(sec, total_lines)
        if span is None or not (span[0] <= line <= span[1]):
            continue
        if best is None or span[1] - span[0] < best[1] - best[0]:
            best = span
    return best


def _source_module_span(
    *,
    module_name: str,
    module_id: str,
    module_rows: list[sqlite3.Row],
    outline_modules: list[dict[str, Any]],
    total_lines: int,
) -> tuple[int, int, str] | None:
    """Outline module range for the requirement's module, by name then by heading rank.

    Module names are unique per document but a stored name may be clipped to 60 chars; duplicate
    headings ("功能描述" under different parents) are told apart by their order within the same
    base heading, which is the order the parser created them in (module sort_order).
    """
    name = str(module_name or "").strip()
    if not name or not outline_modules:
        return None
    wanted = name.casefold()
    exact = next(
        (m for m in outline_modules if str(m.get("name") or "").strip().casefold() == wanted),
        None,
    )
    if exact is not None:
        return _source_span_of(exact, total_lines)
    base = _source_module_base(name)
    if not base:
        return None
    candidates = [
        m for m in outline_modules if _source_module_base(str(m.get("name") or "")) == base
    ]
    if not candidates:
        return None
    rank = 0
    same_base = [r for r in module_rows if _source_module_base(str(r["name"] or "")) == base]
    for idx, candidate in enumerate(same_base):
        if str(candidate["id"]) == str(module_id):
            rank = idx
            break
    return _source_span_of(candidates[min(rank, len(candidates) - 1)], total_lines)


def _source_description_span(
    description: str,
    lines: list[str],
    sections: list[dict[str, Any]],
    total_lines: int,
) -> tuple[int, int, str] | None:
    """Locate the requirement by the first line of its parsed description (last-resort anchor)."""
    needle = next((ln.strip() for ln in str(description or "").splitlines() if ln.strip()), "")
    needle = re.sub(r"^[#>*\-\s]+", "", needle)[:60].strip()
    if len(needle) < 6:
        return None
    for idx, line in enumerate(lines):
        if needle in line:
            found = _source_narrowest_section(sections, idx + 1, total_lines)
            return found or (idx + 1, min(total_lines, idx + 40), "")
    return None


def _resolve_requirement_source(
    row: sqlite3.Row,
    document: dict[str, Any],
    module_rows: list[sqlite3.Row],
    max_chars: int,
) -> dict[str, Any] | None:
    """Cut the requirement's original section out of its document text.

    Resolution order: the importer's section line (only when the heading still matches the
    requirement title, so a re-flowed document cannot silently attach a foreign section), the
    requirement's module range, the description's first line, then a window around the line.
    """
    lines: list[str] = document["lines"]
    total_lines = len(lines)
    if total_lines <= 0:
        return None
    sections: list[dict[str, Any]] = document["sections"]
    source_ref = str(row["source_ref"] or "")
    line_match = _SOURCE_LINE_REF_RE.search(source_ref)
    line = int(line_match.group(1)) if line_match else 0
    req_title = str(row["title"] or "")
    span: tuple[int, int, str] | None = None
    if 1 <= line <= total_lines:
        found = _source_narrowest_section(sections, line, total_lines)
        if found is not None and _source_titles_related(req_title, found[2]):
            span = found
    if span is None:
        span = _source_module_span(
            module_name=str(row["module_name"] or ""),
            module_id=str(row["module_id"] or ""),
            module_rows=module_rows,
            outline_modules=document["modules"],
            total_lines=total_lines,
        )
    if span is None:
        span = _source_description_span(str(row["description"] or ""), lines, sections, total_lines)
    if span is None and line > 0:
        start = max(1, min(total_lines, line))
        span = (start, min(total_lines, start + 80), "")
    if span is None:
        return None
    start, end, title = span
    content = "\n".join(lines[start - 1 : end])
    truncated = len(content) > max_chars
    if truncated:
        content = content[:max_chars]
    return {
        "sectionTitle": title,
        "lineStart": start,
        "lineEnd": end,
        "truncated": truncated,
        "content": content,
    }


SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS documents (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    project_version_id TEXT NOT NULL DEFAULT '',
    project_version_name TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    doc_type TEXT NOT NULL DEFAULT 'PRD',
    current_version TEXT NOT NULL DEFAULT 'V1',
    review_status TEXT NOT NULL DEFAULT 'unreviewed',
    uploader TEXT NOT NULL DEFAULT '',
    file_size INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_docs_scope
    ON documents (tenant_id, project_id, project_version_id);

CREATE TABLE IF NOT EXISTS document_versions (
    id TEXT PRIMARY KEY,
    document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    version_label TEXT NOT NULL,
    project_version_id TEXT NOT NULL DEFAULT '',
    project_version_name TEXT NOT NULL DEFAULT '',
    filename TEXT NOT NULL,
    file_ext TEXT NOT NULL,
    file_size INTEGER NOT NULL DEFAULT 0,
    blob_sha256 TEXT NOT NULL DEFAULT '',
    extracted_text TEXT NOT NULL DEFAULT '',
    outline_json TEXT NOT NULL DEFAULT '{}',
    change_note TEXT NOT NULL DEFAULT '',
    change_ratio REAL NOT NULL DEFAULT 0,
    change_kind TEXT NOT NULL DEFAULT 'initial',
    ai_change_summary TEXT NOT NULL DEFAULT '',
    uploader TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_doc_versions_doc
    ON document_versions (document_id, created_at DESC);

CREATE TABLE IF NOT EXISTS modules (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    sort_order INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'parsed',
    confidence INTEGER NOT NULL DEFAULT 100,
    doc_version_id TEXT NOT NULL DEFAULT '',
    project_version_id TEXT NOT NULL DEFAULT '',
    first_doc_version_id TEXT NOT NULL DEFAULT '',
    deleted INTEGER NOT NULL DEFAULT 0,
    deleted_at_doc_version_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_modules_doc
    ON modules (document_id, sort_order, name);

CREATE TABLE IF NOT EXISTS requirements (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    project_version_id TEXT NOT NULL DEFAULT '',
    project_version_name TEXT NOT NULL DEFAULT '',
    document_id TEXT REFERENCES documents(id) ON DELETE CASCADE,
    doc_version_id TEXT NOT NULL DEFAULT '',
    module_id TEXT REFERENCES modules(id) ON DELETE SET NULL,
    origin_req_id TEXT NOT NULL DEFAULT '',
    code TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    acceptance_criteria_json TEXT NOT NULL DEFAULT '[]',
    priority TEXT NOT NULL DEFAULT 'P1',
    review_status TEXT NOT NULL DEFAULT 'pending',
    change_tag TEXT NOT NULL DEFAULT '',
    owner TEXT NOT NULL DEFAULT '',
    source_ref TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    ai_suggestion TEXT NOT NULL DEFAULT '',
    archived INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (tenant_id, project_id, code)
);

CREATE INDEX IF NOT EXISTS idx_reqs_scope
    ON requirements (tenant_id, project_id, archived, project_version_id);

CREATE INDEX IF NOT EXISTS idx_reqs_doc_mod
    ON requirements (document_id, module_id);

CREATE TABLE IF NOT EXISTS document_reviews (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    doc_version_id TEXT NOT NULL DEFAULT '',
    doc_version_label TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'approved',
    ai_conclusion TEXT NOT NULL DEFAULT 'pass_with_issues',
    ai_summary TEXT NOT NULL DEFAULT '',
    score INTEGER DEFAULT NULL,
    model_name TEXT NOT NULL DEFAULT '',
    checklist_json TEXT NOT NULL DEFAULT '[]',
    dedupe_json TEXT NOT NULL DEFAULT '',
    reviewer TEXT NOT NULL DEFAULT '',
    confirm_note TEXT NOT NULL DEFAULT '',
    confirmed_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_doc_reviews_doc
    ON document_reviews (document_id, created_at DESC);

CREATE TABLE IF NOT EXISTS requirement_reviews (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    requirement_id TEXT NOT NULL REFERENCES requirements(id) ON DELETE CASCADE,
    conclusion TEXT NOT NULL DEFAULT 'needs_improvement',
    summary TEXT NOT NULL DEFAULT '',
    model_name TEXT NOT NULL DEFAULT '',
    checklist_json TEXT NOT NULL DEFAULT '[]',
    reviewer TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_req_reviews_req
    ON requirement_reviews (requirement_id, created_at DESC);

CREATE TABLE IF NOT EXISTS review_issues (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    scope TEXT NOT NULL,
    document_id TEXT REFERENCES documents(id) ON DELETE CASCADE,
    requirement_id TEXT REFERENCES requirements(id) ON DELETE CASCADE,
    review_id TEXT NOT NULL DEFAULT '',
    code TEXT NOT NULL,
    title TEXT NOT NULL,
    location TEXT NOT NULL DEFAULT '',
    severity TEXT NOT NULL DEFAULT 'medium',
    owner TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'open',
    description TEXT NOT NULL DEFAULT '',
    suggestion TEXT NOT NULL DEFAULT '',
    check_item TEXT NOT NULL DEFAULT '',
    converted_req_id TEXT NOT NULL DEFAULT '',
    resolution_note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_issues_doc
    ON review_issues (document_id, scope, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_issues_req
    ON review_issues (requirement_id, scope, created_at DESC);

CREATE TABLE IF NOT EXISTS requirement_history (
    id TEXT PRIMARY KEY,
    requirement_id TEXT NOT NULL REFERENCES requirements(id) ON DELETE CASCADE,
    action TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    diff_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS document_media (
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    filename TEXT NOT NULL DEFAULT '',
    size_bytes INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, project_id, sha256)
);

CREATE INDEX IF NOT EXISTS idx_req_history_req
    ON requirement_history (requirement_id, created_at DESC);

CREATE TABLE IF NOT EXISTS code_counters (
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    prefix TEXT NOT NULL,
    seq INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, project_id, prefix)
);

CREATE TABLE IF NOT EXISTS review_dimensions (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    sort_order INTEGER NOT NULL DEFAULT 0,
    is_builtin INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_review_dims_scope
    ON review_dimensions (tenant_id, project_id, sort_order, created_at);

CREATE TABLE IF NOT EXISTS review_dimension_settings (
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    concurrency INTEGER NOT NULL DEFAULT 3,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, project_id)
);

CREATE TABLE IF NOT EXISTS req_code_comparisons (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    document_id TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL DEFAULT 'incremental',
    from_version_id TEXT NOT NULL DEFAULT '',
    to_version_id TEXT NOT NULL DEFAULT '',
    base_project_version_id TEXT NOT NULL DEFAULT '',
    target_project_version_id TEXT NOT NULL DEFAULT '',
    base_project_version_name TEXT NOT NULL DEFAULT '',
    target_project_version_name TEXT NOT NULL DEFAULT '',
    language TEXT NOT NULL DEFAULT 'zh',
    model_name TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT '',
    report_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (
        tenant_id,
        project_id,
        document_id,
        mode,
        from_version_id,
        to_version_id,
        base_project_version_id,
        target_project_version_id
    )
);

CREATE INDEX IF NOT EXISTS idx_req_code_cmp_scope
    ON req_code_comparisons (tenant_id, project_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS doc_diff_analyses (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    from_version_id TEXT NOT NULL,
    to_version_id TEXT NOT NULL,
    language TEXT NOT NULL DEFAULT 'zh',
    model_name TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT '',
    analysis_text TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (tenant_id, project_id, document_id, from_version_id, to_version_id)
);

CREATE INDEX IF NOT EXISTS idx_doc_diff_scope
    ON doc_diff_analyses (tenant_id, project_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS ai_split_jobs (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    document_id TEXT NOT NULL,
    module_id TEXT NOT NULL DEFAULT '',
    version_id TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL DEFAULT 'full',
    status TEXT NOT NULL DEFAULT 'running',
    result_json TEXT NOT NULL DEFAULT '',
    error_message TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (
        tenant_id,
        project_id,
        owner_id,
        document_id,
        module_id,
        version_id,
        mode
    )
);

CREATE INDEX IF NOT EXISTS idx_ai_split_jobs_owner
    ON ai_split_jobs (tenant_id, project_id, owner_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS ai_page_runs (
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

CREATE INDEX IF NOT EXISTS idx_ai_page_runs_owner
    ON ai_page_runs (tenant_id, project_id, owner_id, kind, updated_at DESC);

CREATE TABLE IF NOT EXISTS commit_impact_analyses (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    repository_key TEXT NOT NULL,
    commit_sha TEXT NOT NULL,
    base_project_version_id TEXT NOT NULL DEFAULT '',
    target_project_version_id TEXT NOT NULL DEFAULT '',
    language TEXT NOT NULL DEFAULT 'zh',
    doc_set_fingerprint TEXT NOT NULL DEFAULT '',
    prompt_version TEXT NOT NULL DEFAULT '',
    subject_json TEXT NOT NULL DEFAULT '{}',
    basis_json TEXT NOT NULL DEFAULT '{}',
    content TEXT NOT NULL DEFAULT '',
    model_name TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (
        tenant_id,
        project_id,
        repository_key,
        commit_sha,
        base_project_version_id,
        target_project_version_id,
        language
    )
);

CREATE INDEX IF NOT EXISTS idx_commit_impact_scope
    ON commit_impact_analyses (tenant_id, project_id, updated_at DESC);
"""


class RequirementsStore:
    """Thread-safe SQLite + blob persistence scoped strictly by (tenant_id, project_id)."""

    def __init__(self, data_dir: Path | None = None) -> None:
        raw_dir = data_dir or Path(
            os.environ.get("WHARTTEST_PLUGIN_DATA_DIR") or (Path.cwd() / ".requirements_data")
        )
        self.data_dir = Path(raw_dir).resolve()
        self.blobs_dir = self.data_dir / "blobs"
        self.db_path = self.data_dir / DB_FILENAME
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.blobs_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._migrate_legacy_db()
        self._init_db()

    def _migrate_legacy_db(self) -> None:
        """历史名 requirements.db 一次性迁移为 requirements.sqlite3。

        仅当「旧名存在且新名不存在」时执行：同目录 os.replace 原子改名；目标已存在时
        绝不覆盖（两库并存按新名库为准，旧文件原样保留）。迁移发生在任何连接建立之前，
        本进程没有持锁连接；-wal/-shm 伴生文件随主库一并改名，尚未 checkpoint 的 WAL
        帧会在下次打开时照常回放。伴生文件先迁、主库最后迁：中途被打断时下次启动仍
        满足迁移条件、可自愈；并发启动下旧文件被对方进程迁走的 FileNotFoundError 按
        迁移已完成处理，不影响建库。
        """
        legacy_path = self.data_dir / LEGACY_DB_FILENAME
        if not legacy_path.exists():
            return
        # J1dwnddMQ6JYq2jZ：两库并存时按新名库为准、旧文件原样保留是既定语义，但此前静默跳过，
        # 存量数据「看不见也没人知道」。这里至少告警一条，指明旧库存放路径与处理方式。
        if self.db_path.exists():
            _LOG.warning(
                "requirements 迁移跳过：新库 %s 已存在，历史库 %s 未迁移且其中的存量数据不可见；"
                "如需找回请手动合并或删除旧库后重启",
                self.db_path,
                legacy_path,
            )
            return
        for suffix in ("-wal", "-shm"):
            legacy_side = self.data_dir / f"{LEGACY_DB_FILENAME}{suffix}"
            if not legacy_side.exists():
                continue
            try:
                os.replace(legacy_side, self.data_dir / f"{DB_FILENAME}{suffix}")
            except FileNotFoundError:
                # 伴生文件瞬时性极强（并发方已清理），缺失即无需迁移。
                pass
        try:
            os.replace(legacy_path, self.db_path)
        except FileNotFoundError:
            return  # 并发启动下对方进程已完成迁移。
        _LOG.info("requirements 历史库已迁移：%s -> %s", legacy_path, self.db_path)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            # Incremental schema migration for existing SQLite databases
            doc_rev_cols = {
                str(r["name"]) for r in conn.execute("PRAGMA table_info(document_reviews)").fetchall()
            }
            if "score" not in doc_rev_cols:
                conn.execute("ALTER TABLE document_reviews ADD COLUMN score INTEGER DEFAULT NULL")
            if "dedupe_json" not in doc_rev_cols:
                conn.execute("ALTER TABLE document_reviews ADD COLUMN dedupe_json TEXT NOT NULL DEFAULT ''")
            issue_cols = {
                str(r["name"]) for r in conn.execute("PRAGMA table_info(review_issues)").fetchall()
            }
            if "resolution_note" not in issue_cols:
                conn.execute("ALTER TABLE review_issues ADD COLUMN resolution_note TEXT NOT NULL DEFAULT ''")
            req_cols = {
                str(r["name"]) for r in conn.execute("PRAGMA table_info(requirements)").fetchall()
            }
            if "doc_version_id" not in req_cols:
                conn.execute("ALTER TABLE requirements ADD COLUMN doc_version_id TEXT NOT NULL DEFAULT ''")
            if "origin_req_id" not in req_cols:
                conn.execute("ALTER TABLE requirements ADD COLUMN origin_req_id TEXT NOT NULL DEFAULT ''")
            # 模块版本化（t-1120）：模块行记录「所在文档修订版 + 项目版本」双标记与软删除状态；
            # 旧库增量加列后按文档当前（最新）修订版回填，口径与需求点 doc_version_id 回填一致。
            mod_cols = {
                str(r["name"]) for r in conn.execute("PRAGMA table_info(modules)").fetchall()
            }
            if "doc_version_id" not in mod_cols:
                conn.execute("ALTER TABLE modules ADD COLUMN doc_version_id TEXT NOT NULL DEFAULT ''")
            if "project_version_id" not in mod_cols:
                conn.execute("ALTER TABLE modules ADD COLUMN project_version_id TEXT NOT NULL DEFAULT ''")
            if "first_doc_version_id" not in mod_cols:
                conn.execute("ALTER TABLE modules ADD COLUMN first_doc_version_id TEXT NOT NULL DEFAULT ''")
            if "deleted" not in mod_cols:
                conn.execute("ALTER TABLE modules ADD COLUMN deleted INTEGER NOT NULL DEFAULT 0")
            if "deleted_at_doc_version_id" not in mod_cols:
                conn.execute("ALTER TABLE modules ADD COLUMN deleted_at_doc_version_id TEXT NOT NULL DEFAULT ''")
            conn.execute(
                """
                UPDATE modules
                SET doc_version_id = COALESCE(
                        (
                            SELECT dv.id
                            FROM document_versions dv
                            WHERE dv.document_id = modules.document_id
                            ORDER BY dv.created_at DESC, dv.rowid DESC
                            LIMIT 1
                        ),
                        ''
                    ),
                    first_doc_version_id = COALESCE(
                        (
                            SELECT dv.id
                            FROM document_versions dv
                            WHERE dv.document_id = modules.document_id
                            ORDER BY dv.created_at ASC, dv.rowid ASC
                            LIMIT 1
                        ),
                        ''
                    ),
                    project_version_id = COALESCE(
                        (
                            SELECT dv.project_version_id
                            FROM document_versions dv
                            WHERE dv.document_id = modules.document_id
                            ORDER BY dv.created_at DESC, dv.rowid DESC
                            LIMIT 1
                        ),
                        ''
                    )
                WHERE COALESCE(doc_version_id, '') = ''
                """
            )
            conn.execute(
                """
                UPDATE requirements
                SET doc_version_id = COALESCE(
                    (
                        SELECT dv.id
                        FROM document_versions dv
                        WHERE dv.document_id = requirements.document_id
                          AND (
                              requirements.project_version_id = ''
                              OR dv.project_version_id = requirements.project_version_id
                          )
                        ORDER BY dv.created_at ASC, dv.rowid ASC
                        LIMIT 1
                    ),
                    (
                        SELECT dv.id
                        FROM document_versions dv
                        WHERE dv.document_id = requirements.document_id
                        ORDER BY dv.created_at ASC, dv.rowid ASC
                        LIMIT 1
                    ),
                    ''
                )
                WHERE doc_version_id = '' AND document_id IS NOT NULL
                """
            )
            # Drop legacy FK on req_code_comparisons.document_id so code-only comparisons (document_id='') persist
            cmp_fks = conn.execute("PRAGMA foreign_key_list(req_code_comparisons)").fetchall()
            if cmp_fks:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS req_code_comparisons_v2 (
                        id TEXT PRIMARY KEY,
                        tenant_id TEXT NOT NULL,
                        project_id TEXT NOT NULL,
                        document_id TEXT NOT NULL DEFAULT '',
                        from_version_id TEXT NOT NULL DEFAULT '',
                        to_version_id TEXT NOT NULL DEFAULT '',
                        base_project_version_id TEXT NOT NULL DEFAULT '',
                        target_project_version_id TEXT NOT NULL DEFAULT '',
                        base_project_version_name TEXT NOT NULL DEFAULT '',
                        target_project_version_name TEXT NOT NULL DEFAULT '',
                        language TEXT NOT NULL DEFAULT 'zh',
                        model_name TEXT NOT NULL DEFAULT '',
                        actor TEXT NOT NULL DEFAULT '',
                        report_json TEXT NOT NULL DEFAULT '{}',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        UNIQUE (
                            tenant_id,
                            project_id,
                            document_id,
                            from_version_id,
                            to_version_id,
                            base_project_version_id,
                            target_project_version_id
                        )
                    );
                    INSERT OR IGNORE INTO req_code_comparisons_v2
                    SELECT id, tenant_id, project_id, document_id, from_version_id, to_version_id,
                           base_project_version_id, target_project_version_id,
                           base_project_version_name, target_project_version_name,
                           language, model_name, actor, report_json, created_at, updated_at
                    FROM req_code_comparisons;
                    DROP TABLE req_code_comparisons;
                    ALTER TABLE req_code_comparisons_v2 RENAME TO req_code_comparisons;
                    CREATE INDEX IF NOT EXISTS idx_req_code_cmp_scope
                        ON req_code_comparisons (tenant_id, project_id, updated_at DESC);
                    """
                )
            # 增量对照与全量对照共用一个键空间：唯一键必须带上 mode，否则同一文档 / 代码版本对上的
            # 全量报告会把增量报告覆盖掉。旧库没有这一列，重建一次并给存量行补 'incremental'。
            cmp_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(req_code_comparisons)").fetchall()
            }
            if "mode" not in cmp_cols:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS req_code_comparisons_v3 (
                        id TEXT PRIMARY KEY,
                        tenant_id TEXT NOT NULL,
                        project_id TEXT NOT NULL,
                        document_id TEXT NOT NULL DEFAULT '',
                        mode TEXT NOT NULL DEFAULT 'incremental',
                        from_version_id TEXT NOT NULL DEFAULT '',
                        to_version_id TEXT NOT NULL DEFAULT '',
                        base_project_version_id TEXT NOT NULL DEFAULT '',
                        target_project_version_id TEXT NOT NULL DEFAULT '',
                        base_project_version_name TEXT NOT NULL DEFAULT '',
                        target_project_version_name TEXT NOT NULL DEFAULT '',
                        language TEXT NOT NULL DEFAULT 'zh',
                        model_name TEXT NOT NULL DEFAULT '',
                        actor TEXT NOT NULL DEFAULT '',
                        report_json TEXT NOT NULL DEFAULT '{}',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        UNIQUE (
                            tenant_id,
                            project_id,
                            document_id,
                            mode,
                            from_version_id,
                            to_version_id,
                            base_project_version_id,
                            target_project_version_id
                        )
                    );
                    INSERT OR IGNORE INTO req_code_comparisons_v3 (
                        id, tenant_id, project_id, document_id, mode,
                        from_version_id, to_version_id,
                        base_project_version_id, target_project_version_id,
                        base_project_version_name, target_project_version_name,
                        language, model_name, actor, report_json, created_at, updated_at
                    )
                    SELECT id, tenant_id, project_id, document_id, 'incremental',
                           from_version_id, to_version_id,
                           base_project_version_id, target_project_version_id,
                           base_project_version_name, target_project_version_name,
                           language, model_name, actor, report_json, created_at, updated_at
                    FROM req_code_comparisons;
                    DROP TABLE req_code_comparisons;
                    ALTER TABLE req_code_comparisons_v3 RENAME TO req_code_comparisons;
                    CREATE INDEX IF NOT EXISTS idx_req_code_cmp_scope
                        ON req_code_comparisons (tenant_id, project_id, updated_at DESC);
                    """
                )
            # 拆解占位启动恢复扫描（t-1112）：worker 进程刚启动，本进程不可能有进行中的拆解——
            # 此刻库里的 split_job 占位行全部是上一进程的残骸（对话回合已随进程消失，发起工具
            # 的收尾删行没机会执行：删行失败 / 断电 / SIGKILL / 快速重启窗口）。直接清掉，
            # 用户重启后立即解锁，不存在「重启后 150 秒租期内仍锁死」的残留窗口。
            # fail-safe：进行中的拆解若真跨了 worker 重启，工具每批开跑前的续租走 save 的
            # UPSERT（无行即建行），下一批开跑时占位自动重建，拆解与并发防护都不受影响。
            conn.execute("DELETE FROM ai_page_runs WHERE kind = 'split_job'")

    # ---------- Blob helpers ----------

    def save_blob(self, raw: bytes) -> str:
        sha = hashlib.sha256(raw).hexdigest()
        subdir = self.blobs_dir / sha[:2]
        subdir.mkdir(parents=True, exist_ok=True)
        target = subdir / sha
        if not target.exists():
            tmp = subdir / f".tmp-{sha}-{uuid4().hex[:8]}"
            tmp.write_bytes(raw)
            tmp.replace(target)
        return sha

    def read_blob_chunk(
        self, sha256: str, *, offset: int = 0, chunk_bytes: int = 384 * 1024
    ) -> dict[str, Any]:
        if not _SAFE_SHA_RE.match(sha256):
            raise StoreError("blob_not_found", "原始文档文件不存在。")
        path = (self.blobs_dir / sha256[:2] / sha256).resolve()
        if not path.is_relative_to(self.blobs_dir.resolve()) or not path.is_file():
            raise StoreError("blob_not_found", "原始文档文件不存在。")
        total = path.stat().st_size
        safe_offset = max(0, min(int(offset), total))
        safe_chunk = max(4096, min(int(chunk_bytes), 512 * 1024))
        with path.open("rb") as fh:
            fh.seek(safe_offset)
            data = fh.read(safe_chunk)
        next_offset = safe_offset + len(data)
        return {
            "totalBytes": total,
            "offset": safe_offset,
            "chunkBytes": len(data),
            "nextOffset": next_offset,
            "eof": next_offset >= total,
            "dataBase64": base64.b64encode(data).decode("ascii"),
        }

    # ---------- Sequence helpers ----------

    def _next_code(self, conn: sqlite3.Connection, tenant_id: str, project_id: str, prefix: str) -> str:
        conn.execute(
            """
            INSERT INTO code_counters (tenant_id, project_id, prefix, seq)
            VALUES (?, ?, ?, 1)
            ON CONFLICT (tenant_id, project_id, prefix)
            DO UPDATE SET seq = seq + 1
            """,
            (tenant_id, project_id, prefix),
        )
        row = conn.execute(
            "SELECT seq FROM code_counters WHERE tenant_id = ? AND project_id = ? AND prefix = ?",
            (tenant_id, project_id, prefix),
        ).fetchone()
        seq = int(row["seq"]) if row else 1
        return f"{prefix}-{seq:04d}"

    def _next_req_code(self, conn: sqlite3.Connection, tenant_id: str, project_id: str) -> str:
        year = datetime.now(UTC).year
        return self._next_code(conn, tenant_id, project_id, f"REQ-{year}")

    def _next_issue_code(
        self, conn: sqlite3.Connection, tenant_id: str, project_id: str, scope: str
    ) -> str:
        prefix = "ISSUE-DOC" if scope == "document" else "ISSUE-REQ"
        return self._next_code(conn, tenant_id, project_id, prefix)

    def _record_history(
        self,
        conn: sqlite3.Connection,
        req_id: str,
        action: str,
        actor: str,
        summary: str,
        diff: dict[str, Any] | None = None,
    ) -> None:
        conn.execute(
            """
            INSERT INTO requirement_history (id, requirement_id, action, actor, summary, diff_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _new_id("hist"),
                req_id,
                action,
                actor,
                summary,
                json.dumps(diff or {}, ensure_ascii=False),
                _utc_now(),
            ),
        )

    # ---------- Document media (embedded images, tenant+project scoped) ----------

    def save_media_items(
        self,
        tenant_id: str,
        project_id: str,
        media_items: list[dict[str, Any]],
    ) -> int:
        if not media_items:
            return 0
        now = _utc_now()
        saved = 0
        with self._lock, self._connect() as conn:
            for item in media_items:
                raw = item.get("bytes")
                if not isinstance(raw, (bytes, bytearray)) or not raw:
                    continue
                sha = self.save_blob(bytes(raw))
                mime = str(item.get("mime") or "image/png")[:64]
                fname = str(item.get("filename") or "")[:120]
                conn.execute(
                    """
                    INSERT INTO document_media (tenant_id, project_id, sha256, mime_type, filename, size_bytes, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (tenant_id, project_id, sha256) DO NOTHING
                    """,
                    (tenant_id, project_id, sha, mime, fname, len(raw), now),
                )
                saved += 1
        return saved

    def read_media_chunk(
        self,
        tenant_id: str,
        project_id: str,
        sha256: str,
        *,
        offset: int = 0,
        chunk_bytes: int = 384 * 1024,
    ) -> dict[str, Any]:
        clean = sha256.strip().lower()
        if not clean or len(clean) != 64 or any(c not in "0123456789abcdef" for c in clean):
            raise StoreError("invalid_media_id", "无效的媒体标识。")
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT sha256, mime_type, filename, size_bytes
                FROM document_media
                WHERE tenant_id = ? AND project_id = ? AND sha256 = ?
                """,
                (tenant_id, project_id, clean),
            ).fetchone()
        if row is None:
            raise StoreError("media_not_found", "未找到对应的文档图片。")
        chunk = self.read_blob_chunk(clean, offset=offset, chunk_bytes=chunk_bytes)
        return {
            "sha256": clean,
            "mimeType": str(row["mime_type"]),
            "filename": str(row["filename"]),
            **chunk,
        }

    # ---------- Document operations ----------

    def import_document(
        self,
        *,
        tenant_id: str,
        project_id: str,
        project_version_id: str,
        project_version_name: str,
        name: str,
        doc_type: str,
        version_label: str,
        filename: str,
        file_ext: str,
        file_size: int,
        blob_sha256: str,
        extracted_text: str,
        outline: dict[str, Any],
        uploader: str,
        auto_split_modules: bool = True,
        auto_split_requirements: bool = True,
        selected_modules: list[dict[str, Any]] | None = None,
        change_note: str = "",
    ) -> dict[str, Any]:
        clean_name = name.strip()[:120]
        if not clean_name:
            raise StoreError("invalid_document_name", "文档名称不能为空。")
        clean_type = doc_type if doc_type in VALID_DOC_TYPES else "PRD"
        clean_ver = (version_label or "V1").strip()[:32] or "V1"
        now = _utc_now()
        doc_id = _new_id("doc")
        ver_id = _new_id("dver")

        with self._lock, self._connect() as conn:
            dup = conn.execute(
                """
                SELECT id FROM documents
                WHERE tenant_id = ? AND project_id = ? AND lower(name) = lower(?)
                """,
                (tenant_id, project_id, clean_name),
            ).fetchone()
            if dup is not None:
                raise StoreError(
                    "duplicate_document_name",
                    f"文档《{clean_name}》已存在，如需迭代请选择「更新现有文档」。",
                )

            conn.execute(
                """
                INSERT INTO documents (
                    id, tenant_id, project_id, project_version_id, project_version_name,
                    name, doc_type, current_version, review_status, uploader, file_size,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'unreviewed', ?, ?, ?, ?)
                """,
                (
                    doc_id,
                    tenant_id,
                    project_id,
                    project_version_id.strip(),
                    project_version_name.strip(),
                    clean_name,
                    clean_type,
                    clean_ver,
                    uploader,
                    file_size,
                    now,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO document_versions (
                    id, document_id, version_label, project_version_id, project_version_name,
                    filename, file_ext, file_size, blob_sha256, extracted_text, outline_json,
                    change_note, change_ratio, change_kind, ai_change_summary, uploader, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 'initial', '', ?, ?)
                """,
                (
                    ver_id,
                    doc_id,
                    clean_ver,
                    project_version_id.strip(),
                    project_version_name.strip(),
                    filename,
                    file_ext,
                    file_size,
                    blob_sha256,
                    extracted_text,
                    json.dumps(outline, ensure_ascii=False),
                    change_note.strip() or "首次导入",
                    uploader,
                    now,
                ),
            )

            created_modules = 0
            created_reqs = 0
            if auto_split_modules:
                parsed_modules = (
                    selected_modules if selected_modules is not None else (outline.get("modules") or [])
                )
                for idx, mod in enumerate(parsed_modules):
                    mod_name = str(mod.get("name") or "").strip()[:60]
                    if not mod_name:
                        continue
                    mod_id = _new_id("mod")
                    conn.execute(
                        """
                        INSERT INTO modules (
                            id, tenant_id, project_id, document_id, name, description,
                            sort_order, source, confidence, doc_version_id, project_version_id,
                            first_doc_version_id, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'parsed', ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            mod_id,
                            tenant_id,
                            project_id,
                            doc_id,
                            mod_name,
                            str(mod.get("description") or "")[:300],
                            idx,
                            int(mod.get("confidence") or 90),
                            ver_id,
                            project_version_id.strip(),
                            ver_id,
                            now,
                            now,
                        ),
                    )
                    created_modules += 1
                    if auto_split_requirements:
                        for req_spec in mod.get("requirements") or []:
                            title = str(req_spec.get("title") or "").strip()[:120]
                            if not title:
                                continue
                            req_id = _new_id("req")
                            code = self._next_req_code(conn, tenant_id, project_id)
                            prio = str(req_spec.get("priority") or "P1")
                            if prio not in VALID_PRIORITIES:
                                prio = "P1"
                            ac_list = [
                                str(x).strip()
                                for x in (req_spec.get("acceptanceCriteria") or [])
                                if str(x).strip()
                            ]
                            conn.execute(
                                """
                                INSERT INTO requirements (
                                    id, tenant_id, project_id, project_version_id, project_version_name,
                                    document_id, module_id, code, title, description,
                                    acceptance_criteria_json, priority, review_status, change_tag,
                                    owner, source_ref, tags_json, ai_suggestion, archived,
                                    created_at, updated_at
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 'new', ?, ?, '[]', '', 0, ?, ?)
                                """,
                                (
                                    req_id,
                                    tenant_id,
                                    project_id,
                                    project_version_id.strip(),
                                    project_version_name.strip(),
                                    doc_id,
                                    mod_id,
                                    code,
                                    title,
                                    str(req_spec.get("description") or ""),
                                    json.dumps(ac_list, ensure_ascii=False),
                                    prio,
                                    uploader,
                                    str(req_spec.get("sourceRef") or f"{clean_name} {clean_ver}"),
                                    now,
                                    now,
                                ),
                            )
                            self._record_history(
                                conn,
                                req_id,
                                "created",
                                uploader,
                                f"从文档《{clean_name}》（{clean_ver}）自动解析导入",
                            )
                            created_reqs += 1

        doc_detail = self.get_document(tenant_id, project_id, doc_id)
        return {
            "document": doc_detail,
            "versionId": ver_id,
            "createdModules": created_modules,
            "createdRequirements": created_reqs,
        }

    def upload_document_version(
        self,
        *,
        tenant_id: str,
        project_id: str,
        document_id: str,
        version_label: str,
        project_version_id: str | None,
        project_version_name: str | None,
        filename: str,
        file_ext: str,
        file_size: int,
        blob_sha256: str,
        extracted_text: str,
        outline: dict[str, Any],
        change_note: str,
        change_ratio: float,
        change_kind: str,
        ai_change_summary: str,
        uploader: str,
        auto_split_new_modules: bool = False,
        auto_split_requirements: bool = True,
        selected_modules: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        now = _utc_now()
        with self._lock, self._connect() as conn:
            doc = conn.execute(
                "SELECT * FROM documents WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (document_id, tenant_id, project_id),
            ).fetchone()
            if doc is None:
                raise StoreError("document_not_found", "目标需求文档不存在。")

            clean_ver = (version_label or "").strip()[:32]
            if not clean_ver:
                used_labels = {
                    str(r["version_label"]).strip().lower()
                    for r in conn.execute(
                        "SELECT version_label FROM document_versions WHERE document_id = ?",
                        (document_id,),
                    ).fetchall()
                }
                clean_ver = _next_doc_version_label(used_labels, str(doc["current_version"]))
            dup_ver = conn.execute(
                "SELECT id FROM document_versions WHERE document_id = ? AND lower(version_label) = lower(?)",
                (document_id, clean_ver),
            ).fetchone()
            if dup_ver is not None:
                raise StoreError("duplicate_version", f"文档版本号 {clean_ver} 已存在，请更换版本号。")

            eff_pv_id = (
                project_version_id.strip()
                if project_version_id is not None
                else str(doc["project_version_id"])
            )
            eff_pv_name = (
                project_version_name.strip()
                if project_version_name is not None
                else str(doc["project_version_name"])
            )

            ver_id = _new_id("dver")
            conn.execute(
                """
                INSERT INTO document_versions (
                    id, document_id, version_label, project_version_id, project_version_name,
                    filename, file_ext, file_size, blob_sha256, extracted_text, outline_json,
                    change_note, change_ratio, change_kind, ai_change_summary, uploader, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ver_id,
                    document_id,
                    clean_ver,
                    eff_pv_id,
                    eff_pv_name,
                    filename,
                    file_ext,
                    file_size,
                    blob_sha256,
                    extracted_text,
                    json.dumps(outline, ensure_ascii=False),
                    change_note.strip() or f"更新至 {clean_ver}",
                    round(float(change_ratio), 2),
                    change_kind,
                    ai_change_summary.strip(),
                    uploader,
                    now,
                ),
            )
            conn.execute(
                """
                UPDATE documents
                SET current_version = ?, project_version_id = ?, project_version_name = ?,
                    file_size = ?, review_status = 'unreviewed', updated_at = ?
                WHERE id = ?
                """,
                (clean_ver, eff_pv_id, eff_pv_name, file_size, now, document_id),
            )
            # Tag existing active requirements under this doc as modified only within same project version;
            # across different project versions, keep historical requirements anchored to their baseline version.
            changed_requirements: list[dict[str, str]] = []
            if change_ratio > 0 and eff_pv_id == str(doc["project_version_id"]):
                changed_rows = conn.execute(
                    """
                    SELECT id, code, title FROM requirements
                    WHERE document_id = ? AND archived = 0
                    ORDER BY code, id
                    """,
                    (document_id,),
                ).fetchall()
                changed_requirements = [
                    {
                        "id": str(row["id"]),
                        "code": str(row["code"]),
                        "title": str(row["title"]),
                    }
                    for row in changed_rows
                ]
                conn.execute(
                    """
                    UPDATE requirements
                    SET project_version_id = ?, project_version_name = ?,
                        change_tag = CASE WHEN change_tag = '' THEN 'modified' ELSE change_tag END,
                        updated_at = ?
                    WHERE document_id = ? AND archived = 0
                    """,
                    (eff_pv_id, eff_pv_name, now, document_id),
                )

            # 模块版本化对账（t-1120）：以新修订大纲（或用户勾选集）为权威模块集合做三分支对账——
            # 存活同名模块刷新到最后修订版并更新描述；本修订集合不再包含的存量模块**不物理删除**，
            # 打「已删除」标记并记录最后所在修订版（机制与需求点 change_tag='deleted' 对齐）；
            # 此前被打删、本修订又重新出现的同名模块自动复活。其下需求条目一律不动
            # （module_id 外键保留，树计数 / 列表口径不受影响）。大纲解析不出模块时不做对账，
            # 避免把存量模块整体误标删除。
            reconcile_source = (
                selected_modules if selected_modules is not None else (outline.get("modules") or [])
            )
            outline_names: dict[str, dict[str, Any]] = {}
            # WHTEST-1634：大纲序号表（同名键取首现序号，与 outline_names 同口径）；
            # 大纲解析不出模块时保持为空，升版排序与新模块插入都按兜底口径处理。
            outline_order: dict[str, int] = {}
            for mod in reconcile_source:
                reconcile_name = str(mod.get("name") or "").strip()[:60]
                if reconcile_name:
                    outline_names.setdefault(reconcile_name.casefold(), mod)
                    if reconcile_name.casefold() not in outline_order:
                        outline_order[reconcile_name.casefold()] = len(outline_order)

            # J1dwnddMUNbk4UhX（用户裁决 2026-12-19）：勾选集（selected_modules 非空）与新大纲
            # 全量同口径——未勾选的存量模块视作「本修订已移除」，一律打 deleted=1 +
            # deleted_at_doc_version_id=新修订版。软删不动模块行，旧修订版（选该修订版查看或
            # 并集视图）照旧可见，天然满足「不要删除旧版文档的模块」。此前「未勾选=本次不动、
            # 不打删」的豁免已按裁决移除（曾导致升版勾选导入后左树仍显示已移除模块）。
            deleted_modules = 0
            refreshed_modules = 0
            revived_modules = 0
            if outline_names:
                for mod_row in conn.execute(
                    "SELECT * FROM modules WHERE document_id = ?", (document_id,)
                ).fetchall():
                    hit = outline_names.get(str(mod_row["name"]).strip().casefold())
                    was_deleted = bool(int(mod_row["deleted"] or 0))
                    if hit is None:
                        if not was_deleted:
                            conn.execute(
                                "UPDATE modules SET deleted = 1, deleted_at_doc_version_id = ?, updated_at = ? WHERE id = ?",
                                (ver_id, now, str(mod_row["id"])),
                            )
                            deleted_modules += 1
                        continue
                    outline_desc = str(hit.get("description") or "").strip()[:300]
                    conn.execute(
                        """
                        UPDATE modules
                        SET doc_version_id = ?, project_version_id = ?, description = ?,
                            deleted = 0, deleted_at_doc_version_id = '', updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            ver_id,
                            eff_pv_id,
                            outline_desc if outline_desc else str(mod_row["description"]),
                            now,
                            str(mod_row["id"]),
                        ),
                    )
                    if was_deleted:
                        revived_modules += 1
                    else:
                        refreshed_modules += 1

                # WHTEST-1634：升版后模块顺序按新大纲排列——对账以新大纲为权威模块集合，
                # sort_order 同口径重排：存活 / 复活模块取其大纲序号；大纲已不含的存量模块
                # （已软删）沉到大纲集合之后，并集视图尾部仍可见、相对顺序保持不变。
                trailing_seq = len(outline_order)
                for mod_row in conn.execute(
                    "SELECT * FROM modules WHERE document_id = ? ORDER BY sort_order ASC, created_at ASC",
                    (document_id,),
                ).fetchall():
                    order_key = str(mod_row["name"]).strip().casefold()
                    if order_key in outline_order:
                        next_order = outline_order[order_key]
                    else:
                        next_order = trailing_seq
                        trailing_seq += 1
                    if int(mod_row["sort_order"]) != next_order:
                        conn.execute(
                            "UPDATE modules SET sort_order = ? WHERE id = ?",
                            (next_order, str(mod_row["id"])),
                        )

            added_modules = 0
            added_reqs = 0
            if auto_split_new_modules:
                existing_mod_names = {
                    str(r["name"]).lower()
                    for r in conn.execute(
                        "SELECT name FROM modules WHERE document_id = ?", (document_id,)
                    ).fetchall()
                }
                mods_source = (
                    selected_modules if selected_modules is not None else (outline.get("modules") or [])
                )
                for idx, mod in enumerate(mods_source, 1):
                    mod_name = str(mod.get("name") or "").strip()[:60]
                    if not mod_name or mod_name.lower() in existing_mod_names:
                        continue
                    existing_mod_names.add(mod_name.lower())
                    mod_id = _new_id("mod")
                    # WHTEST-1634：新增模块按 v2 大纲位置插入（同名键与对账一致取首现序号），
                    # 找不到序号时兜底排在大纲集合之后，绝不插到存量模块后面。
                    mod_order = outline_order.get(mod_name.casefold(), len(outline_order) + idx)
                    conn.execute(
                        """
                        INSERT INTO modules (
                            id, tenant_id, project_id, document_id, name, description,
                            sort_order, source, confidence, doc_version_id, project_version_id,
                            first_doc_version_id, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'parsed', ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            mod_id,
                            tenant_id,
                            project_id,
                            document_id,
                            mod_name,
                            str(mod.get("description") or "")[:300],
                            mod_order,
                            int(mod.get("confidence") or 90),
                            ver_id,
                            eff_pv_id,
                            ver_id,
                            now,
                            now,
                        ),
                    )
                    added_modules += 1
                    if auto_split_requirements:
                        for req_spec in mod.get("requirements") or []:
                            title = str(req_spec.get("title") or "").strip()[:120]
                            if not title:
                                continue
                            req_id = _new_id("req")
                            code = self._next_req_code(conn, tenant_id, project_id)
                            prio = str(req_spec.get("priority") or "P1")
                            if prio not in VALID_PRIORITIES:
                                prio = "P1"
                            ac_list = [
                                str(x).strip()
                                for x in (req_spec.get("acceptanceCriteria") or [])
                                if str(x).strip()
                            ]
                            conn.execute(
                                """
                                INSERT INTO requirements (
                                    id, tenant_id, project_id, project_version_id, project_version_name,
                                    document_id, module_id, code, title, description,
                                    acceptance_criteria_json, priority, review_status, change_tag,
                                    owner, source_ref, tags_json, ai_suggestion, archived,
                                    created_at, updated_at
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 'new', ?, ?, '[]', '', 0, ?, ?)
                                """,
                                (
                                    req_id,
                                    tenant_id,
                                    project_id,
                                    eff_pv_id,
                                    eff_pv_name,
                                    document_id,
                                    mod_id,
                                    code,
                                    title,
                                    str(req_spec.get("description") or ""),
                                    json.dumps(ac_list, ensure_ascii=False),
                                    prio,
                                    uploader,
                                    str(req_spec.get("sourceRef") or f"{doc['name']} {clean_ver}"),
                                    now,
                                    now,
                                ),
                            )
                            self._record_history(
                                conn,
                                req_id,
                                "created",
                                uploader,
                                f"随文档新版本 {clean_ver} 解析新增",
                            )
                            added_reqs += 1

        return {
            "document": self.get_document(tenant_id, project_id, document_id),
            "versionId": ver_id,
            "versionLabel": clean_ver,
            "changeRatio": round(float(change_ratio), 2),
            "changeKind": change_kind,
            "addedModules": added_modules,
            "addedRequirements": added_reqs,
            # 模块版本化对账结果（t-1120）：消失打删 / 存活刷新 / 复活三类计数，供页面与测试断言。
            "deletedModules": deleted_modules,
            "refreshedModules": refreshed_modules,
            "revivedModules": revived_modules,
            # Active requirements tagged modified by this same-version document update: the page
            # forwards them to Test Cases as changed-requirement notifications (with reason).
            "changedRequirements": changed_requirements,
        }

    def update_document(
        self,
        tenant_id: str,
        project_id: str,
        document_id: str,
        *,
        name: str | None = None,
        doc_type: str | None = None,
        version_label: str | None = None,
        project_version_id: str | None = None,
        project_version_name: str | None = None,
    ) -> dict[str, Any]:
        now = _utc_now()
        with self._lock, self._connect() as conn:
            doc = conn.execute(
                "SELECT * FROM documents WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (document_id, tenant_id, project_id),
            ).fetchone()
            if doc is None:
                raise StoreError("document_not_found", "需求文档不存在。")

            next_name = str(doc["name"])
            if name is not None:
                cleaned = name.strip()[:120]
                if not cleaned:
                    raise StoreError("invalid_document_name", "文档名称不能为空。")
                dup = conn.execute(
                    "SELECT id FROM documents WHERE tenant_id = ? AND project_id = ? AND lower(name) = lower(?) AND id != ?",
                    (tenant_id, project_id, cleaned, document_id),
                ).fetchone()
                if dup is not None:
                    raise StoreError("duplicate_document_name", f"文档《{cleaned}》已存在。")
                next_name = cleaned

            next_type = doc_type if doc_type in VALID_DOC_TYPES else str(doc["doc_type"])
            next_pv_id = (
                project_version_id.strip()
                if project_version_id is not None
                else str(doc["project_version_id"])
            )
            next_pv_name = (
                project_version_name.strip()
                if project_version_name is not None
                else str(doc["project_version_name"])
            )
            # 文档版本号（WHTEST-文档编辑）：改的是最新修订版的 version_label，并同步 documents
            # 上的镜像字段 current_version。非空、限长 32、文档内大小写不敏感去重，口径与
            # import_document / upload_document_version 一致；历史修订版与评审快照不受影响。
            next_ver_label: str | None = None
            rename_ver_id = ""
            if version_label is not None:
                cleaned_label = version_label.strip()[:32]
                if not cleaned_label:
                    raise StoreError("invalid_document_version", "文档版本号不能为空。")
                latest_ver = conn.execute(
                    "SELECT id FROM document_versions WHERE document_id = ? "
                    "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                    (document_id,),
                ).fetchone()
                if latest_ver is not None:
                    rename_ver_id = str(latest_ver["id"])
                    dup_label = conn.execute(
                        "SELECT id FROM document_versions WHERE document_id = ? "
                        "AND lower(version_label) = lower(?) AND id != ?",
                        (document_id, cleaned_label, rename_ver_id),
                    ).fetchone()
                    if dup_label is not None:
                        raise StoreError(
                            "duplicate_version", f"文档版本号 {cleaned_label} 已存在，请更换版本号。"
                        )
                    next_ver_label = cleaned_label
            next_current = next_ver_label if next_ver_label is not None else str(doc["current_version"])
            conn.execute(
                """
                UPDATE documents
                SET name = ?, doc_type = ?, current_version = ?,
                    project_version_id = ?, project_version_name = ?, updated_at = ?
                WHERE id = ?
                """,
                (next_name, next_type, next_current, next_pv_id, next_pv_name, now, document_id),
            )
            if next_ver_label is not None:
                conn.execute(
                    "UPDATE document_versions SET version_label = ? WHERE id = ?",
                    (next_ver_label, rename_ver_id),
                )
            if project_version_id is not None:
                conn.execute(
                    """
                    UPDATE requirements
                    SET project_version_id = ?, project_version_name = ?, updated_at = ?
                    WHERE document_id = ?
                    """,
                    (next_pv_id, next_pv_name, now, document_id),
                )
        return self.get_document(tenant_id, project_id, document_id)

    def delete_document(self, tenant_id: str, project_id: str, document_id: str) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            doc = conn.execute(
                "SELECT id, name FROM documents WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (document_id, tenant_id, project_id),
            ).fetchone()
            if doc is None:
                raise StoreError("document_not_found", "需求文档不存在。")
            conn.execute(
                "DELETE FROM req_code_comparisons WHERE tenant_id = ? AND project_id = ? AND document_id = ?",
                (tenant_id, project_id, document_id),
            )
            # 文档删除经外键级联删掉其需求行（document_id REFERENCES documents ON DELETE CASCADE），
            # 所以需求 id 必须在 DELETE 之前取好并随响应交回页面：页面在行被级联删除的这一刻
            # 经 cases.notify_requirement_change@1 按「已删除」通知测试用例插件，关联用例才能及时
            # 打上删除标记（通知按需求 id 寻址，发文档 id 匹配不到任何关联快照）。归档需求一并级联
            # 删除，同样交回（用例侧对已删需求按事实打 deleted 标记）。
            requirement_rows = conn.execute(
                "SELECT id FROM requirements WHERE tenant_id = ? AND project_id = ? AND document_id = ?",
                (tenant_id, project_id, document_id),
            ).fetchall()
            conn.execute("DELETE FROM documents WHERE id = ?", (document_id,))
            return {
                "deleted": document_id,
                "name": str(doc["name"]),
                "requirementIds": [str(row["id"]) for row in requirement_rows],
            }

    def delete_document_version(
        self, tenant_id: str, project_id: str, document_id: str, version_id: str
    ) -> dict[str, Any]:
        """Delete one version of a document, keeping at least one version (WHTEST-1259).

        The document preview page lists the version history; deleting an entry there removes the
        version row (original file bytes and parsed text go with it). Requirements and modules are
        NOT touched: their doc_version_id column is provenance of where they were parsed from, and
        the parsed content already lives in its own tables.

        Deleting the latest version re-points the document's mirror fields (current version label,
        project version, file size, uploader) at the version that remains the newest, so
        get_document's activeVersion and the document list stay consistent.
        """
        with self._lock, self._connect() as conn:
            doc = conn.execute(
                "SELECT id, name, current_version FROM documents WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (document_id, tenant_id, project_id),
            ).fetchone()
            if doc is None:
                raise StoreError("document_not_found", "需求文档不存在。")
            ver = conn.execute(
                "SELECT id, version_label FROM document_versions WHERE id = ? AND document_id = ?",
                (version_id, document_id),
            ).fetchone()
            if ver is None:
                raise StoreError("version_not_found", "文档版本不存在。")
            ordered = conn.execute(
                """
                SELECT id, version_label, project_version_id, project_version_name,
                       file_size, uploader
                FROM document_versions
                WHERE document_id = ?
                ORDER BY created_at DESC, rowid DESC
                """,
                (document_id,),
            ).fetchall()
            if len(ordered) <= 1:
                raise StoreError("last_version_undeletable", "该文档只剩 1 个版本，不能删除。")
            deleted_was_latest = str(ordered[0]["id"]) == str(ver["id"])
            conn.execute(
                "DELETE FROM document_versions WHERE id = ? AND document_id = ?",
                (version_id, document_id),
            )
            if deleted_was_latest:
                remaining = conn.execute(
                    """
                    SELECT version_label, project_version_id, project_version_name,
                           file_size, uploader
                    FROM document_versions
                    WHERE document_id = ?
                    ORDER BY created_at DESC, rowid DESC
                    LIMIT 1
                    """,
                    (document_id,),
                ).fetchone()
                assert remaining is not None
                conn.execute(
                    """
                    UPDATE documents
                    SET current_version = ?, project_version_id = ?, project_version_name = ?,
                        file_size = ?, uploader = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        str(remaining["version_label"]),
                        str(remaining["project_version_id"]),
                        str(remaining["project_version_name"]),
                        int(remaining["file_size"]),
                        str(remaining["uploader"]),
                        _utc_now(),
                        document_id,
                    ),
                )
            return {
                "deleted": str(ver["id"]),
                "versionLabel": str(ver["version_label"]),
                "deletedWasLatest": deleted_was_latest,
                "name": str(doc["name"]),
            }

    def list_documents(
        self,
        tenant_id: str,
        project_id: str,
        *,
        project_version_id: str | None = None,
        doc_version_id: str | None = None,
    ) -> list[dict[str, Any]]:
        pv_filter = project_version_id.strip() if project_version_id else ""
        doc_ver_filter = doc_version_id.strip() if doc_version_id else ""
        with self._lock, self._connect() as conn:
            params: list[Any] = [tenant_id, project_id]
            where = "d.tenant_id = ? AND d.project_id = ?"
            if pv_filter:
                where += (
                    " AND (d.project_version_id = ? OR EXISTS ("
                    "SELECT 1 FROM document_versions dv WHERE dv.document_id = d.id AND dv.project_version_id = ?"
                    "))"
                )
                params.extend([pv_filter, pv_filter])
            rows = conn.execute(
                f"""
                SELECT d.*,
                       (SELECT COUNT(*) FROM modules m WHERE m.document_id = d.id AND m.deleted = 0) AS module_count,
                       (SELECT COUNT(*) FROM requirements r WHERE r.document_id = d.id AND r.archived = 0) AS req_count,
                       (SELECT COUNT(*) FROM document_versions dv WHERE dv.document_id = d.id) AS version_count
                FROM documents d
                WHERE {where}
                ORDER BY d.updated_at DESC, d.created_at DESC
                """,
                params,
            ).fetchall()

            result: list[dict[str, Any]] = []
            for row in rows:
                doc_id = str(row["id"])
                mod_rows = conn.execute(
                    """
                    SELECT m.*,
                           (SELECT COUNT(*) FROM requirements r WHERE r.module_id = m.id AND r.archived = 0) AS req_count
                    FROM modules m
                    WHERE m.document_id = ?
                    ORDER BY m.sort_order ASC, m.created_at ASC
                    """,
                    (doc_id,),
                ).fetchall()
                ver_rows = conn.execute(
                    """
                    SELECT id, version_label, project_version_id, project_version_name,
                           file_size, uploader, created_at
                    FROM document_versions
                    WHERE document_id = ?
                    ORDER BY created_at DESC, rowid DESC
                    """,
                    (doc_id,),
                ).fetchall()
                # 模块树两种口径（t-1120）：不带 doc_version_id = 「全部文档版本」并集
                # （含已删除模块，带标记与最后所在修订版）；带 doc_version_id = 该修订版当时
                # 可见集合（创建不晚于所选且未删除，或删除发生在更晚修订版）。
                visible_mod_rows = mod_rows
                visible_module_count = int(row["module_count"])
                if doc_ver_filter:
                    rev_rank = {
                        str(r["id"]): idx
                        for idx, r in enumerate(
                            conn.execute(
                                """
                                SELECT id FROM document_versions
                                WHERE document_id = ?
                                ORDER BY created_at ASC, rowid ASC
                                """,
                                (doc_id,),
                            ).fetchall()
                        )
                    }
                    selected_rank = rev_rank.get(doc_ver_filter)
                    if selected_rank is None:
                        visible_mod_rows = []
                        visible_module_count = 0
                    else:
                        visible_mod_rows = [
                            m
                            for m in mod_rows
                            if self._module_visible_at_revision(m, rev_rank, selected_rank)
                        ]
                        visible_module_count = len(visible_mod_rows)
                matched_ver = (
                    next((v for v in ver_rows if str(v["project_version_id"]) == pv_filter), None)
                    if pv_filter
                    else None
                )
                display_ver = str(matched_ver["version_label"]) if matched_ver else str(row["current_version"])
                display_pv_id = (
                    str(matched_ver["project_version_id"]) if matched_ver else str(row["project_version_id"])
                )
                display_pv_name = (
                    str(matched_ver["project_version_name"]) if matched_ver else str(row["project_version_name"])
                )
                display_size = int(matched_ver["file_size"]) if matched_ver else int(row["file_size"])
                display_updated = (
                    str(matched_ver["created_at"]) if matched_ver else str(row["updated_at"])
                )
                result.append(
                    {
                        "id": doc_id,
                        "name": str(row["name"]),
                        "docType": str(row["doc_type"]),
                        "currentVersion": display_ver,
                        "latestVersion": str(row["current_version"]),
                        "matchedVersionId": str(matched_ver["id"]) if matched_ver else (str(ver_rows[0]["id"]) if ver_rows else ""),
                        "projectVersionId": display_pv_id,
                        "projectVersionName": display_pv_name,
                        "latestProjectVersionId": str(row["project_version_id"]),
                        "latestProjectVersionName": str(row["project_version_name"]),
                        "reviewStatus": str(row["review_status"]),
                        "uploader": str(matched_ver["uploader"]) if matched_ver else str(row["uploader"]),
                        "fileSize": display_size,
                        "moduleCount": visible_module_count,
                        "requirementCount": int(row["req_count"]),
                        "versionCount": int(row["version_count"]),
                        "createdAt": str(row["created_at"]),
                        "updatedAt": display_updated,
                        "versionsSummary": [
                            {
                                "id": str(v["id"]),
                                "versionLabel": str(v["version_label"]),
                                "projectVersionId": str(v["project_version_id"]),
                                "projectVersionName": str(v["project_version_name"]),
                                "createdAt": str(v["created_at"]),
                            }
                            for v in ver_rows
                        ],
                        "modules": [self._row_to_module(m) for m in visible_mod_rows],
                    }
                )
            return result

    def acknowledge_changes(
        self,
        tenant_id: str,
        project_id: str,
        requirement_ids: list[str],
    ) -> dict[str, Any]:
        """Clear the revision tags (`new` / `modified`) of the given requirements, in one batch.

        A consumer (the Test Cases plugin) calls this once it has (re)generated cases for those
        requirements: the change mark is a "to handle" hint, and the handled ones stop pointing
        at stale work. `deleted` marks state a fact and stay exactly like everywhere else
        (archived rows cannot match anyway); unknown ids and ids of another project are silently
        out of scope and reported through `missing`. Like the document-parse clearing, the batch
        wipe does not touch `updated_at` — it is a tag reset, not a content edit.
        """
        ids: list[str] = []
        seen: set[str] = set()
        for item in requirement_ids:
            text = str(item or "").strip()
            if text and text not in seen:
                seen.add(text)
                ids.append(text)
        if not ids:
            raise StoreError("invalid_request", "请提供需求 ID 列表。")
        if len(ids) > COORDS_MAX_IDS:
            raise StoreError(
                "too_many_requirements",
                f"一次最多确认 {COORDS_MAX_IDS} 条需求的变更。",
            )
        placeholders = ",".join("?" * len(ids))
        with self._lock, self._connect() as conn:
            existing = conn.execute(
                f"SELECT id FROM requirements WHERE tenant_id = ? AND project_id = ? "
                f"AND id IN ({placeholders})",
                [tenant_id, project_id, *ids],
            ).fetchall()
            known = {str(row["id"]) for row in existing}
            cursor = conn.execute(
                f"UPDATE requirements SET change_tag = '' "
                f"WHERE tenant_id = ? AND project_id = ? AND archived = 0 "
                f"AND change_tag IN ('new', 'modified') AND id IN ({placeholders})",
                [tenant_id, project_id, *ids],
            )
            cleared = int(cursor.rowcount or 0)
        return {
            "cleared": cleared,
            "missing": [req_id for req_id in ids if req_id not in known],
        }

    def module_requirements(
        self,
        tenant_id: str,
        project_id: str,
        document_id: str,
        module_ids: list[str],
    ) -> dict[str, list[dict[str, Any]]]:
        """Live requirement points per module (documents.list `withRequirements` companion).

        Only the fields the case tree needs: id / code / title / changeTag, active rows only,
        ordered by code like the requirement list shows them. Unknown / archived modules simply
        come back empty. Kept out of list_documents so the default catalog stays lean.
        """
        out: dict[str, list[dict[str, Any]]] = {}
        if not module_ids:
            return out
        marks = ",".join("?" * len(module_ids))
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT r.id, r.code, r.title, r.change_tag, r.module_id
                FROM requirements r
                WHERE r.tenant_id = ? AND r.project_id = ? AND r.document_id = ?
                  AND r.archived = 0 AND r.module_id IN ({marks})
                ORDER BY r.created_at ASC, r.code ASC, r.id ASC
                """,
                [tenant_id, project_id, document_id, *module_ids],
            ).fetchall()
        for row in rows:
            out.setdefault(str(row["module_id"]), []).append(
                {
                    "id": str(row["id"]),
                    "code": str(row["code"] or ""),
                    "title": str(row["title"] or ""),
                    "changeTag": str(row["change_tag"] or ""),
                }
            )
        return out

    def get_document(
        self,
        tenant_id: str,
        project_id: str,
        document_id: str,
        *,
        version_id: str | None = None,
        include_text: bool = True,
    ) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            doc = conn.execute(
                "SELECT * FROM documents WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (document_id, tenant_id, project_id),
            ).fetchone()
            if doc is None:
                raise StoreError("document_not_found", "需求文档不存在。")

            versions = conn.execute(
                """
                SELECT id, document_id, version_label, project_version_id, project_version_name,
                       filename, file_ext, file_size, blob_sha256, change_note, change_ratio,
                       change_kind, ai_change_summary, uploader, created_at
                FROM document_versions
                WHERE document_id = ?
                ORDER BY created_at DESC, rowid DESC
                """,
                (document_id,),
            ).fetchall()

            selected_ver_id = version_id or (str(versions[0]["id"]) if versions else "")
            ver_full = (
                conn.execute(
                    "SELECT * FROM document_versions WHERE id = ? AND document_id = ?",
                    (selected_ver_id, document_id),
                ).fetchone()
                if selected_ver_id
                else None
            )
            mod_rows = conn.execute(
                """
                SELECT m.*,
                       (SELECT COUNT(*) FROM requirements r WHERE r.module_id = m.id AND r.archived = 0) AS req_count
                FROM modules m
                WHERE m.document_id = ?
                ORDER BY m.sort_order ASC, m.created_at ASC
                """,
                (document_id,),
            ).fetchall()

            outline = _json_loads(ver_full["outline_json"], {}) if ver_full else {}
            text = str(ver_full["extracted_text"]) if (ver_full and include_text) else ""
            # Cap inline text response safely under T1 1 MiB stdio frame limit
            text_truncated = False
            if len(text) > 240_000:
                text = text[:240_000]
                text_truncated = True

            return {
                "id": str(doc["id"]),
                "name": str(doc["name"]),
                "docType": str(doc["doc_type"]),
                "currentVersion": str(doc["current_version"]),
                "projectVersionId": str(doc["project_version_id"]),
                "projectVersionName": str(doc["project_version_name"]),
                "reviewStatus": str(doc["review_status"]),
                "uploader": str(doc["uploader"]),
                "fileSize": int(doc["file_size"]),
                "createdAt": str(doc["created_at"]),
                "updatedAt": str(doc["updated_at"]),
                "activeVersion": (
                    {
                        "id": str(ver_full["id"]),
                        "versionLabel": str(ver_full["version_label"]),
                        "projectVersionId": str(ver_full["project_version_id"]),
                        "projectVersionName": str(ver_full["project_version_name"]),
                        "filename": str(ver_full["filename"]),
                        "fileExt": str(ver_full["file_ext"]),
                        "fileSize": int(ver_full["file_size"]),
                        "changeNote": str(ver_full["change_note"]),
                        "changeRatio": float(ver_full["change_ratio"]),
                        "changeKind": str(ver_full["change_kind"]),
                        "aiChangeSummary": str(ver_full["ai_change_summary"]),
                        "uploader": str(ver_full["uploader"]),
                        "createdAt": str(ver_full["created_at"]),
                        "text": text,
                        "textTruncated": text_truncated,
                        "outline": outline,
                    }
                    if ver_full
                    else None
                ),
                "versions": [
                    {
                        "id": str(v["id"]),
                        "versionLabel": str(v["version_label"]),
                        "projectVersionId": str(v["project_version_id"]),
                        "projectVersionName": str(v["project_version_name"]),
                        "filename": str(v["filename"]),
                        "fileExt": str(v["file_ext"]),
                        "fileSize": int(v["file_size"]),
                        "changeNote": str(v["change_note"]),
                        "changeRatio": float(v["change_ratio"]),
                        "changeKind": str(v["change_kind"]),
                        "aiChangeSummary": str(v["ai_change_summary"]),
                        "uploader": str(v["uploader"]),
                        "createdAt": str(v["created_at"]),
                    }
                    for v in versions
                ],
                "modules": [self._row_to_module(m) for m in mod_rows],
            }

    def get_document_version_raw(
        self, tenant_id: str, project_id: str, document_id: str, version_id: str | None = None
    ) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            doc = conn.execute(
                "SELECT id, name, current_version FROM documents WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (document_id, tenant_id, project_id),
            ).fetchone()
            if doc is None:
                raise StoreError("document_not_found", "需求文档不存在。")
            if version_id:
                row = conn.execute(
                    "SELECT * FROM document_versions WHERE id = ? AND document_id = ?",
                    (version_id, document_id),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM document_versions WHERE document_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                    (document_id,),
                ).fetchone()
            if row is None:
                raise StoreError("version_not_found", "文档版本不存在。")
            return dict(row) | {"document_name": str(doc["name"])}

    def suggest_document_version_label(
        self, tenant_id: str, project_id: str, document_id: str
    ) -> str:
        """下一个可用的默认版本号（V1 / V2 / V3…），检测预览与升版共用。"""
        with self._lock, self._connect() as conn:
            doc = conn.execute(
                "SELECT current_version FROM documents WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (document_id, tenant_id, project_id),
            ).fetchone()
            if doc is None:
                return "V1"
            used_labels = {
                str(r["version_label"]).strip().lower()
                for r in conn.execute(
                    "SELECT version_label FROM document_versions WHERE document_id = ?",
                    (document_id,),
                ).fetchall()
            }
            return _next_doc_version_label(used_labels, str(doc["current_version"]))

    # ---------- Modules ----------

    def create_module(
        self,
        tenant_id: str,
        project_id: str,
        document_id: str,
        *,
        name: str,
        description: str = "",
        source: str = "manual",
        confidence: int = 100,
    ) -> dict[str, Any]:
        clean_name = name.strip()[:60]
        if not clean_name:
            raise StoreError("invalid_module_name", "模块名称不能为空。")
        now = _utc_now()
        with self._lock, self._connect() as conn:
            doc = conn.execute(
                "SELECT id FROM documents WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (document_id, tenant_id, project_id),
            ).fetchone()
            if doc is None:
                raise StoreError("document_not_found", "目标需求文档不存在。")
            # 模块版本化（t-1120）：手动新建落库即绑定文档当前（最新）修订版与项目版本。
            doc_ver = conn.execute(
                """
                SELECT id, project_version_id
                FROM document_versions
                WHERE document_id = ?
                ORDER BY created_at DESC, rowid DESC
                LIMIT 1
                """,
                (document_id,),
            ).fetchone()
            cur_ver_id = str(doc_ver["id"]) if doc_ver is not None else ""
            cur_pv_id = str(doc_ver["project_version_id"] or "") if doc_ver is not None else ""
            existing = conn.execute(
                "SELECT * FROM modules WHERE document_id = ? AND lower(name) = lower(?)",
                (document_id, clean_name),
            ).fetchone()
            if existing is not None:
                if int(existing["deleted"] or 0):
                    # 同名模块此前被升版对账打了「已删除」：手动重建即复活并重新绑定当前修订版。
                    conn.execute(
                        "UPDATE modules SET deleted = 0, deleted_at_doc_version_id = '', "
                        "doc_version_id = ?, project_version_id = ?, updated_at = ? WHERE id = ?",
                        (cur_ver_id, cur_pv_id, now, str(existing["id"])),
                    )
                return {
                    "id": str(existing["id"]),
                    "documentId": document_id,
                    "name": str(existing["name"]),
                    "description": str(existing["description"]),
                    "source": str(existing["source"]),
                    "confidence": int(existing["confidence"]),
                    "docVersionId": cur_ver_id,
                    "projectVersionId": cur_pv_id,
                    "deleted": False,
                    "existed": True,
                }
            max_order = int(
                conn.execute(
                    "SELECT COALESCE(MAX(sort_order), -1) AS m FROM modules WHERE document_id = ?",
                    (document_id,),
                ).fetchone()["m"]
            )
            mod_id = _new_id("mod")
            conn.execute(
                """
                INSERT INTO modules (
                    id, tenant_id, project_id, document_id, name, description,
                    sort_order, source, confidence, doc_version_id, project_version_id,
                    first_doc_version_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    mod_id,
                    tenant_id,
                    project_id,
                    document_id,
                    clean_name,
                    description.strip()[:300],
                    max_order + 1,
                    source,
                    max(0, min(100, int(confidence))),
                    cur_ver_id,
                    cur_pv_id,
                    cur_ver_id,
                    now,
                    now,
                ),
            )
            return {
                "id": mod_id,
                "documentId": document_id,
                "name": clean_name,
                "description": description.strip()[:300],
                "source": source,
                "confidence": max(0, min(100, int(confidence))),
                "docVersionId": cur_ver_id,
                "projectVersionId": cur_pv_id,
                "deleted": False,
                "existed": False,
            }


    def update_module(
        self,
        tenant_id: str,
        project_id: str,
        module_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        """重命名 / 改模块描述（WHTEST-1345：模块行缺编辑能力）。

        同文档内模块名不分大小写唯一：改名撞名给可读报错（module_name_conflict），不静默改写。
        只透传显式给出的字段；没有任何可更新字段时按 invalid_request 拒绝。
        """
        clean_name = str(name).strip()[:60] if name is not None else None
        if name is not None and not clean_name:
            raise StoreError("invalid_module_name", "模块名称不能为空。")
        clean_desc = str(description).strip()[:300] if description is not None else None
        if name is None and description is None:
            raise StoreError("invalid_request", "没有给出任何要更新的模块字段。")
        now = _utc_now()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM modules WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (module_id, tenant_id, project_id),
            ).fetchone()
            if row is None:
                raise StoreError("module_not_found", "模块不存在或已被删除。")
            if clean_name is not None and clean_name.casefold() != str(row["name"]).casefold():
                dup = conn.execute(
                    "SELECT 1 FROM modules WHERE document_id = ? AND lower(name) = lower(?) AND id != ?",
                    (str(row["document_id"]), clean_name, module_id),
                ).fetchone()
                if dup is not None:
                    raise StoreError("module_name_conflict", "该文档下已存在同名模块。")
            new_name = clean_name if clean_name is not None else str(row["name"])
            new_desc = clean_desc if clean_desc is not None else str(row["description"])
            conn.execute(
                "UPDATE modules SET name = ?, description = ?, updated_at = ? WHERE id = ?",
                (new_name, new_desc, now, module_id),
            )
            return {
                "id": module_id,
                "documentId": str(row["document_id"]),
                "name": new_name,
                "description": new_desc,
                "source": str(row["source"]),
                "confidence": int(row["confidence"]),
                "existed": True,
            }

    def delete_module(self, tenant_id: str, project_id: str, module_id: str) -> dict[str, Any]:
        """删除模块（WHTEST-1345：模块行缺删除能力）。

        模块下的需求**不删**：requirements.module_id 外键 ON DELETE SET NULL 自动解除归属，
        需求条目保留（可在文档内重新归属模块）。返回被解除归属的需求条数供页面提示。
        """
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM modules WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (module_id, tenant_id, project_id),
            ).fetchone()
            if row is None:
                raise StoreError("module_not_found", "模块不存在或已被删除。")
            detached = conn.execute(
                "SELECT COUNT(*) AS n FROM requirements WHERE module_id = ?", (module_id,)
            ).fetchone()["n"]
            conn.execute(
                "DELETE FROM modules WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (module_id, tenant_id, project_id),
            )
            return {
                "id": module_id,
                "documentId": str(row["document_id"]),
                "name": str(row["name"]),
                "detachedRequirementCount": int(detached),
            }

    def apply_ai_split(
        self,
        tenant_id: str,
        project_id: str,
        document_id: str,
        *,
        modules_spec: list[dict[str, Any]],
        actor: str,
        create_requirements: bool = True,
        version_id: str = "",
        removed_req_ids: list[str] | None = None,
        whole_document: bool = False,
    ) -> dict[str, Any]:
        now = _utc_now()
        created_modules: list[dict[str, Any]] = []
        created_reqs = 0
        updated_reqs = 0
        archived_reqs = 0
        req_ver_id = str(version_id or "").strip()
        with self._lock, self._connect() as conn:
            doc = conn.execute(
                "SELECT * FROM documents WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (document_id, tenant_id, project_id),
            ).fetchone()
            if doc is None:
                raise StoreError("document_not_found", "目标需求文档不存在。")

            if req_ver_id:
                ver_row = conn.execute(
                    "SELECT * FROM document_versions WHERE id = ? AND document_id = ?",
                    (req_ver_id, document_id),
                ).fetchone()
                if ver_row is None:
                    raise StoreError("version_not_found", "指定的文档修订版本不存在。")
            else:
                ver_row = conn.execute(
                    """
                    SELECT * FROM document_versions
                    WHERE document_id = ?
                    ORDER BY created_at DESC, rowid DESC
                    LIMIT 1
                    """,
                    (document_id,),
                ).fetchone()

            target_ver_id = str(ver_row["id"]) if ver_row is not None else ""
            target_ver_label = (
                str(ver_row["version_label"])
                if ver_row is not None and str(ver_row["version_label"] or "").strip()
                else str(doc["current_version"])
            )
            if ver_row is not None:
                target_pv_id = str(ver_row["project_version_id"] or "")
                target_pv_name = str(ver_row["project_version_name"] or "")
            else:
                target_pv_id = str(doc["project_version_id"] or "")
                target_pv_name = str(doc["project_version_name"] or "")

            if create_requirements and modules_spec:
                # t-1013 ①：按本次写入的结构重新打标——先清掉旧变更标记，
                # 再由下面的写入逻辑按本次 diff 重新打 new / modified，旧徽标不跨版本残留。
                # t-1119：清除只针对「上一轮修订版」的旧徽标（doc_version_id != 本次目标修订版）。
                # 同一目标修订版内的重复 apply（对话续跑补拆 / 页面与对话先后落库）不再互相清徽：
                # 上一批写入的 new / modified 徽标原样保留，被删除行是 archived=1 本就不受影响。
                # J1dwnddMTtG7gWiH：分批/增量入库下清除范围再收窄到「本次写入模块」名下的需求——
                # 只写部分模块的批次不得误清其它模块需求的旧变更标记；清除仍只限本文档。
                # t-1345（用户裁决 2026-12-19）：整份文档范围的拆解运行（对话侧 moduleIds 为空
                # 自动切批，documentScope=True 随批透传）把清除范围放开到全文档——「重置密码」
                # 这类在本次目标修订版已被移除（模块软删）的模块不进任何批次，其名下旧修订版
                # 需求的旧徽标也必须清掉，否则拆完新版还挂着上一版的「修改」标；指定模块范围
                # 的部分拆分保持上面收窄口径不变。多批互不清：清除只命中 doc_version_id !=
                # 目标修订版，本运行各批新打的标都落在目标修订版名下，天然不受影响。
                if whole_document and target_ver_id:
                    conn.execute(
                        "UPDATE requirements SET change_tag = '' WHERE document_id = ? AND archived = 0 "
                        "AND COALESCE(doc_version_id, '') != ?",
                        (document_id, target_ver_id),
                    )
                else:
                    written_mod_ids: set[str] = set()
                    for item in modules_spec:
                        item_mod_name = str(item.get("name") or "").strip()[:60]
                        if not item_mod_name:
                            continue
                        item_mod_row = conn.execute(
                            "SELECT id FROM modules WHERE document_id = ? AND lower(name) = lower(?)",
                            (document_id, item_mod_name),
                        ).fetchone()
                        if item_mod_row is not None:
                            written_mod_ids.add(str(item_mod_row["id"]))
                    if written_mod_ids:
                        marks = ",".join("?" for _ in written_mod_ids)
                        conn.execute(
                            f"UPDATE requirements SET change_tag = '' WHERE document_id = ? AND archived = 0 "
                            f"AND COALESCE(doc_version_id, '') != ? AND module_id IN ({marks})",
                            (document_id, target_ver_id, *written_mod_ids),
                        )

            base_order = int(
                conn.execute(
                    "SELECT COALESCE(MAX(sort_order), -1) AS m FROM modules WHERE document_id = ?",
                    (document_id,),
                ).fetchone()["m"]
            )
            for idx, item in enumerate(modules_spec, 1):
                mod_name = str(item.get("name") or "").strip()[:60]
                if not mod_name:
                    continue
                existing = conn.execute(
                    "SELECT * FROM modules WHERE document_id = ? AND lower(name) = lower(?)",
                    (document_id, mod_name),
                ).fetchone()
                if existing is not None:
                    mod_id = str(existing["id"])
                    # 模块版本化（t-1120）：复用同名模块时刷新到最后目标修订版（双版本标记）；
                    # 该模块此前被升版对账打了「已删除」的，AI 重新拆出即视为复活。
                    conn.execute(
                        "UPDATE modules SET doc_version_id = ?, project_version_id = ?, "
                        "deleted = 0, deleted_at_doc_version_id = '', updated_at = ? WHERE id = ?",
                        (target_ver_id, target_pv_id, now, mod_id),
                    )
                else:
                    mod_id = _new_id("mod")
                    conn.execute(
                        """
                        INSERT INTO modules (
                            id, tenant_id, project_id, document_id, name, description,
                            sort_order, source, confidence, doc_version_id, project_version_id,
                            first_doc_version_id, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'ai', ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            mod_id,
                            tenant_id,
                            project_id,
                            document_id,
                            mod_name,
                            str(item.get("description") or "")[:300],
                            base_order + idx,
                            max(0, min(100, int(item.get("confidence") or 88))),
                            target_ver_id,
                            target_pv_id,
                            target_ver_id,
                            now,
                            now,
                        ),
                    )
                    created_modules.append({"id": mod_id, "name": mod_name})

                if create_requirements:
                    if target_pv_id:
                        existing_title_rows = conn.execute(
                            """
                            SELECT title FROM requirements
                            WHERE document_id = ? AND module_id = ? AND archived = 0
                              AND project_version_id = ?
                            """,
                            (document_id, mod_id, target_pv_id),
                        ).fetchall()
                    else:
                        existing_title_rows = conn.execute(
                            """
                            SELECT title FROM requirements
                            WHERE document_id = ? AND module_id = ? AND archived = 0
                            """,
                            (document_id, mod_id),
                        ).fetchall()
                    existing_titles = {str(r["title"]).strip().lower() for r in existing_title_rows}

                    for req_spec in item.get("requirements") or []:
                        title = str(req_spec.get("title") or "").strip()[:120]
                        if not title:
                            continue
                        prio = str(req_spec.get("priority") or "P1").upper()
                        if prio not in VALID_PRIORITIES:
                            prio = "P1"
                        ac = [
                            str(a).strip()
                            for a in (req_spec.get("acceptanceCriteria") or [])
                            if str(a).strip()
                        ]
                        desc_val = str(req_spec.get("description") or title)
                        # t-1119：创建 / 更新声明必须显式携带变更类型——缺省不再默默按新增处理，
                        # 从源头杜绝变更徽标漏打（值域与库内 change_tag 徽标同口径：added→new）。
                        change_type = str(req_spec.get("changeType") or "").strip().lower()
                        if change_type not in ("added", "modified"):
                            raise StoreError(
                                "invalid_input",
                                "创建需求点必须声明变更类型 changeType（added=新增 / modified=修改），不允许缺省。",
                            )
                        impacted_req_id = str(req_spec.get("impactedReqId") or "").strip()
                        change_summary = str(req_spec.get("changeSummary") or "").strip()[:300]

                        if change_type == "modified" and impacted_req_id:
                            impacted = conn.execute(
                                """
                                SELECT * FROM requirements
                                WHERE id = ? AND tenant_id = ? AND project_id = ? AND document_id = ?
                                """,
                                (impacted_req_id, tenant_id, project_id, document_id),
                            ).fetchone()
                            if impacted is not None:
                                impacted_pv_id = str(impacted["project_version_id"] or "")
                                if impacted_pv_id == target_pv_id:
                                    # Same project version: update existing requirement in place
                                    conn.execute(
                                        """
                                        UPDATE requirements
                                        SET module_id = ?,
                                            doc_version_id = ?,
                                            title = ?,
                                            description = ?,
                                            acceptance_criteria_json = ?,
                                            priority = ?,
                                            change_tag = 'modified',
                                            source_ref = ?,
                                            updated_at = ?
                                        WHERE id = ?
                                        """,
                                        (
                                            mod_id,
                                            target_ver_id,
                                            title,
                                            desc_val,
                                            json.dumps(ac, ensure_ascii=False),
                                            prio,
                                            f"{doc['name']} {target_ver_label} · AI 变更更新",
                                            now,
                                            str(impacted["id"]),
                                        ),
                                    )
                                    hist_msg = f"文档更新至 {target_ver_label}，AI 同步修订需求内容"
                                    if change_summary:
                                        hist_msg = f"{hist_msg}：{change_summary}"
                                    self._record_history(
                                        conn, str(impacted["id"]), "updated", actor, hist_msg
                                    )
                                    updated_reqs += 1
                                    continue

                                # Cross project version: keep baseline untouched, upsert target-version branch copy
                                branched = conn.execute(
                                    """
                                    SELECT id FROM requirements
                                    WHERE document_id = ? AND project_version_id = ?
                                      AND origin_req_id = ? AND archived = 0
                                    LIMIT 1
                                    """,
                                    (document_id, target_pv_id, str(impacted["id"])),
                                ).fetchone()
                                if branched is not None:
                                    conn.execute(
                                        """
                                        UPDATE requirements
                                        SET module_id = ?,
                                            doc_version_id = ?,
                                            title = ?,
                                            description = ?,
                                            acceptance_criteria_json = ?,
                                            priority = ?,
                                            change_tag = 'modified',
                                            source_ref = ?,
                                            updated_at = ?
                                        WHERE id = ?
                                        """,
                                        (
                                            mod_id,
                                            target_ver_id,
                                            title,
                                            desc_val,
                                            json.dumps(ac, ensure_ascii=False),
                                            prio,
                                            f"{doc['name']} {target_ver_label} · 变更自 {impacted['code']}",
                                            now,
                                            str(branched["id"]),
                                        ),
                                    )
                                    hist_msg = f"同步 {target_ver_label} 变更（关联基线 {impacted['code']}）"
                                    if change_summary:
                                        hist_msg = f"{hist_msg}：{change_summary}"
                                    self._record_history(
                                        conn, str(branched["id"]), "updated", actor, hist_msg
                                    )
                                    updated_reqs += 1
                                    continue

                                req_id = _new_id("req")
                                code = self._next_req_code(conn, tenant_id, project_id)
                                existing_titles.add(title.lower())
                                conn.execute(
                                    """
                                    INSERT INTO requirements (
                                        id, tenant_id, project_id, project_version_id, project_version_name,
                                        document_id, doc_version_id, module_id, origin_req_id, code, title, description,
                                        acceptance_criteria_json, priority, review_status, change_tag,
                                        owner, source_ref, tags_json, ai_suggestion, archived,
                                        created_at, updated_at
                                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 'modified', ?, ?, '[]', '', 0, ?, ?)
                                    """,
                                    (
                                        req_id,
                                        tenant_id,
                                        project_id,
                                        target_pv_id,
                                        target_pv_name,
                                        document_id,
                                        target_ver_id,
                                        mod_id,
                                        str(impacted["id"]),
                                        code,
                                        title,
                                        desc_val,
                                        json.dumps(ac, ensure_ascii=False),
                                        prio,
                                        actor,
                                        f"{doc['name']} {target_ver_label} · 变更自 {impacted['code']}",
                                        now,
                                        now,
                                    ),
                                )
                                hist_msg = f"基于 {target_ver_label} 变更新建（影响原需求 {impacted['code']}）"
                                if change_summary:
                                    hist_msg = f"{hist_msg}：{change_summary}"
                                self._record_history(conn, req_id, "created", actor, hist_msg)
                                created_reqs += 1
                                continue

                        if title.lower() in existing_titles:
                            continue
                        existing_titles.add(title.lower())
                        req_id = _new_id("req")
                        code = self._next_req_code(conn, tenant_id, project_id)
                        conn.execute(
                            """
                            INSERT INTO requirements (
                                id, tenant_id, project_id, project_version_id, project_version_name,
                                document_id, doc_version_id, module_id, origin_req_id, code, title, description,
                                acceptance_criteria_json, priority, review_status, change_tag,
                                owner, source_ref, tags_json, ai_suggestion, archived,
                                created_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?, 'pending', 'new', ?, ?, '[]', '', 0, ?, ?)
                            """,
                            (
                                req_id,
                                tenant_id,
                                project_id,
                                target_pv_id,
                                target_pv_name,
                                document_id,
                                target_ver_id,
                                mod_id,
                                code,
                                title,
                                desc_val,
                                json.dumps(ac, ensure_ascii=False),
                                prio,
                                actor,
                                f"{doc['name']} {target_ver_label} · AI 拆分",
                                now,
                                now,
                            ),
                        )
                        self._record_history(
                            conn, req_id, "created", actor, f"通过 AI 拆分模块「{mod_name}」({target_ver_label}) 创建"
                        )
                        created_reqs += 1

            if removed_req_ids:
                clean_removed = [str(rid).strip() for rid in removed_req_ids if str(rid).strip()]
                for rid in clean_removed[:100]:
                    row = conn.execute(
                        """
                        SELECT id FROM requirements
                        WHERE id = ? AND tenant_id = ? AND project_id = ? AND document_id = ? AND archived = 0
                        """,
                        (rid, tenant_id, project_id, document_id),
                    ).fetchone()
                    if row is None:
                        continue
                    # t-1013 ②：被新文档删除的需求不再只静默归档——补「已删除」变更标记，
                    # 存档态保持不变（树计数 / 统计 / 拆解取数口径不变），列表查询层让它可见。
                    conn.execute(
                        "UPDATE requirements SET change_tag = 'deleted', archived = 1, updated_at = ? WHERE id = ?",
                        (now, rid),
                    )
                    self._record_history(
                        conn, rid, "archived", actor, f"因文档更新至 {target_ver_label} 删除需求（标记已删除，列表保留可见）"
                    )
                    archived_reqs += 1

            conn.execute("UPDATE documents SET updated_at = ? WHERE id = ?", (now, document_id))

        return {
            "createdModules": created_modules,
            "createdModuleCount": len(created_modules),
            "createdRequirementCount": created_reqs,
            "updatedRequirementCount": updated_reqs,
            "archivedRequirementCount": archived_reqs,
        }

    # ---------- Requirements CRUD ----------

    def _row_to_requirement(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(row["id"]),
            "code": str(row["code"]),
            "title": str(row["title"]),
            "description": str(row["description"]),
            "acceptanceCriteria": _json_loads(row["acceptance_criteria_json"], []),
            "priority": str(row["priority"]),
            "reviewStatus": str(row["review_status"]),
            "changeTag": str(row["change_tag"]),
            "owner": str(row["owner"]),
            "sourceRef": str(row["source_ref"]),
            "tags": _json_loads(row["tags_json"], []),
            "aiSuggestion": str(row["ai_suggestion"]),
            "archived": bool(row["archived"]),
            "documentId": str(row["document_id"] or ""),
            "documentName": str(row["doc_name"] or ""),
            "documentVersion": str(row["doc_version"] or ""),
            "docVersionId": str(row["doc_version_id"] or "") if "doc_version_id" in row.keys() else "",
            "moduleId": str(row["module_id"] or ""),
            "moduleName": str(row["module_name"] or ""),
            "originReqId": str(row["origin_req_id"] or "") if "origin_req_id" in row.keys() else "",
            "originReqCode": str(row["origin_req_code"] or "") if "origin_req_code" in row.keys() else "",
            "projectVersionId": str(row["project_version_id"] or ""),
            "projectVersionName": str(row["project_version_name"] or ""),
            "openIssueCount": int(row["open_issue_count"]) if "open_issue_count" in row.keys() else 0,
            "createdAt": str(row["created_at"]),
            "updatedAt": str(row["updated_at"]),
        }

    def _row_to_module(self, row: sqlite3.Row) -> dict[str, Any]:
        has_col = "doc_version_id" in row.keys()
        return {
            "id": str(row["id"]),
            "documentId": str(row["document_id"]),
            "name": str(row["name"]),
            "description": str(row["description"]),
            "source": str(row["source"]),
            "confidence": int(row["confidence"]),
            "requirementCount": int(row["req_count"]) if "req_count" in row.keys() else 0,
            # 模块版本化标记（t-1120）：所在文档修订版 / 项目版本 / 软删除状态与最后所在修订版。
            "docVersionId": str(row["doc_version_id"] or "") if has_col else "",
            "projectVersionId": (
                str(row["project_version_id"] or "") if "project_version_id" in row.keys() else ""
            ),
            "firstDocVersionId": (
                str(row["first_doc_version_id"] or "")
                if "first_doc_version_id" in row.keys()
                else ""
            ),
            "deleted": bool(int(row["deleted"] or 0)) if "deleted" in row.keys() else False,
            "deletedAtDocVersionId": (
                str(row["deleted_at_doc_version_id"] or "")
                if "deleted_at_doc_version_id" in row.keys()
                else ""
            ),
        }

    @staticmethod
    def _module_visible_at_revision(
        row: sqlite3.Row, rev_rank: dict[str, int], selected_rank: int
    ) -> bool:
        """指定文档修订版的模块可见口径（t-1120 简化口径）。

        显示「该修订版当时可见集合」：模块首次出现的修订版（first_doc_version_id，升版刷新
        doc_version_id 时保持不变）不晚于所选修订版（缺失的旧行视为最早存在，一律可见），
        且未被删除、或其删除发生在比所选更晚的修订版（deleted_at_doc_version_id 早于等于
        所选的视为该修订版里已不存在，不显示）。
        """
        born_rank = rev_rank.get(str(row["first_doc_version_id"] or ""))
        if born_rank is not None and born_rank > selected_rank:
            return False
        if not int(row["deleted"] or 0):
            return True
        deleted_rank = rev_rank.get(str(row["deleted_at_doc_version_id"] or ""))
        return deleted_rank is not None and deleted_rank > selected_rank

    def list_requirements(
        self,
        tenant_id: str,
        project_id: str,
        *,
        project_version_id: str | None = None,
        document_id: str | None = None,
        doc_version_id: str | None = None,
        module_id: str | None = None,
        priority: str | None = None,
        review_status: str | None = None,
        change_tag: str | None = None,
        keyword: str | None = None,
        archived: bool = False,
        ids: list[str] | None = None,
        page: int = 1,
        page_size: int = 10,
        active_only: bool = False,
        sort_by: str = "",
        sort_dir: str = "",
    ) -> dict[str, Any]:
        safe_page = max(1, int(page))
        safe_size = max(1, min(100, int(page_size)))
        clauses = ["r.tenant_id = ?", "r.project_id = ?"]
        params: list[Any] = [tenant_id, project_id]
        safe_ids = list(dict.fromkeys(str(i).strip() for i in (ids or []) if str(i).strip()))
        if safe_ids:
            # 按 ID 取等于批量 get：不过归档可见性（get 同样不过滤），归档与否看行上的 archived。
            clauses.append(f"r.id IN ({','.join('?' for _ in safe_ids)})")
            params.extend(safe_ids)
        elif archived:
            clauses.append("r.archived = 1")
        else:
            # t-1013 ②：默认（活跃）视图保留「已删除」需求可见——存档行仅在带已删除标记时
            # 出现在默认列表；树计数 / 统计 / 拆解取数仍按 archived = 0 口径，不受影响。
            clauses.append("(r.archived = 0 OR (r.archived = 1 AND r.change_tag = 'deleted'))")
        if active_only:
            # t-1025：拆解基线等「可操作对象」取数用——连「已删除」存档行也一并排除
            # （默认列表视图不受影响，它走上面的放行分支）。
            clauses.append("r.archived = 0")

        if project_version_id:
            clauses.append("r.project_version_id = ?")
            params.append(project_version_id.strip())
        if document_id:
            clauses.append("r.document_id = ?")
            params.append(document_id.strip())
        if doc_version_id:
            clauses.append("r.doc_version_id = ?")
            params.append(doc_version_id.strip())
        if module_id:
            clauses.append("r.module_id = ?")
            params.append(module_id.strip())
        if priority and priority in VALID_PRIORITIES:
            clauses.append("r.priority = ?")
            params.append(priority)
        if review_status and review_status in VALID_REQ_STATUSES:
            clauses.append("r.review_status = ?")
            params.append(review_status)
        if change_tag:
            clauses.append("r.change_tag = ?")
            params.append(change_tag.strip())
        if keyword and keyword.strip():
            kw = f"%{keyword.strip().lower()}%"
            clauses.append("(lower(r.code) LIKE ? OR lower(r.title) LIKE ? OR lower(r.description) LIKE ?)")
            params.extend([kw, kw, kw])

        where_sql = " AND ".join(clauses)
        offset = (safe_page - 1) * safe_size
        order_sql = _requirement_order_sql(sort_by, sort_dir)

        with self._lock, self._connect() as conn:
            total = int(
                conn.execute(
                    f"SELECT COUNT(*) AS cnt FROM requirements r WHERE {where_sql}",
                    params,
                ).fetchone()["cnt"]
            )
            rows = conn.execute(
                f"""
                SELECT r.*,
                       d.name AS doc_name,
                       COALESCE(NULLIF(dv.version_label, ''), d.current_version, '') AS doc_version,
                       m.name AS module_name,
                       COALESCE(orig.code, '') AS origin_req_code,
                       (SELECT COUNT(*) FROM review_issues ri WHERE ri.requirement_id = r.id AND ri.state = 'open') AS open_issue_count
                FROM requirements r
                LEFT JOIN documents d ON d.id = r.document_id
                LEFT JOIN document_versions dv ON dv.id = r.doc_version_id
                LEFT JOIN modules m ON m.id = r.module_id
                LEFT JOIN requirements orig ON orig.id = r.origin_req_id
                WHERE {where_sql}
                ORDER BY {order_sql}
                LIMIT ? OFFSET ?
                """,
                [*params, safe_size, offset],
            ).fetchall()

            # Compute scoped status counts (respecting project_version_id only, for sidebar & header)
            scope_where = "tenant_id = ? AND project_id = ?"
            scope_params: list[Any] = [tenant_id, project_id]
            if project_version_id:
                scope_where += " AND project_version_id = ?"
                scope_params.append(project_version_id.strip())

            stat_row = conn.execute(
                f"""
                SELECT
                    SUM(CASE WHEN archived = 0 THEN 1 ELSE 0 END) AS active_total,
                    SUM(CASE WHEN archived = 0 AND review_status = 'approved' THEN 1 ELSE 0 END) AS approved_count,
                    SUM(CASE WHEN archived = 0 AND review_status = 'pending' THEN 1 ELSE 0 END) AS pending_count,
                    SUM(CASE WHEN archived = 0 AND review_status = 'needs_improvement' THEN 1 ELSE 0 END) AS needs_imp_count,
                    SUM(CASE WHEN archived = 1 THEN 1 ELSE 0 END) AS archived_count
                FROM requirements
                WHERE {scope_where}
                """,
                scope_params,
            ).fetchone()

        active_total = int(stat_row["active_total"] or 0) if stat_row else 0
        approved_count = int(stat_row["approved_count"] or 0) if stat_row else 0
        review_rate = round((approved_count / active_total) * 100) if active_total > 0 else 0

        return {
            "items": [self._row_to_requirement(r) for r in rows],
            "total": total,
            "page": safe_page,
            "pageSize": safe_size,
            "stats": {
                "activeTotal": active_total,
                "approved": approved_count,
                "pending": int(stat_row["pending_count"] or 0) if stat_row else 0,
                "needsImprovement": int(stat_row["needs_imp_count"] or 0) if stat_row else 0,
                "archived": int(stat_row["archived_count"] or 0) if stat_row else 0,
                "reviewRate": review_rate,
            },
        }

    def get_requirement(
        self,
        tenant_id: str,
        project_id: str,
        *,
        req_id: str | None = None,
        code: str | None = None,
    ) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            if req_id:
                row = conn.execute(
                    """
                    SELECT r.*, d.name AS doc_name,
                           COALESCE(NULLIF(dv.version_label, ''), d.current_version, '') AS doc_version,
                           m.name AS module_name,
                           COALESCE(orig.code, '') AS origin_req_code,
                           (SELECT COUNT(*) FROM review_issues ri WHERE ri.requirement_id = r.id AND ri.state = 'open') AS open_issue_count
                    FROM requirements r
                    LEFT JOIN documents d ON d.id = r.document_id
                    LEFT JOIN document_versions dv ON dv.id = r.doc_version_id
                    LEFT JOIN modules m ON m.id = r.module_id
                    LEFT JOIN requirements orig ON orig.id = r.origin_req_id
                    WHERE r.id = ? AND r.tenant_id = ? AND r.project_id = ?
                    """,
                    (req_id, tenant_id, project_id),
                ).fetchone()
            elif code:
                row = conn.execute(
                    """
                    SELECT r.*, d.name AS doc_name,
                           COALESCE(NULLIF(dv.version_label, ''), d.current_version, '') AS doc_version,
                           m.name AS module_name,
                           COALESCE(orig.code, '') AS origin_req_code,
                           (SELECT COUNT(*) FROM review_issues ri WHERE ri.requirement_id = r.id AND ri.state = 'open') AS open_issue_count
                    FROM requirements r
                    LEFT JOIN documents d ON d.id = r.document_id
                    LEFT JOIN document_versions dv ON dv.id = r.doc_version_id
                    LEFT JOIN modules m ON m.id = r.module_id
                    LEFT JOIN requirements orig ON orig.id = r.origin_req_id
                    WHERE lower(r.code) = lower(?) AND r.tenant_id = ? AND r.project_id = ?
                    """,
                    (code.strip(), tenant_id, project_id),
                ).fetchone()
            else:
                raise StoreError("invalid_request", "请提供需求 ID 或编号。")

            if row is None:
                raise StoreError("requirement_not_found", "需求条目不存在。")

            rid = str(row["id"])
            reviews = conn.execute(
                "SELECT * FROM requirement_reviews WHERE requirement_id = ? ORDER BY created_at DESC, rowid DESC",
                (rid,),
            ).fetchall()
            issues = conn.execute(
                "SELECT * FROM review_issues WHERE requirement_id = ? ORDER BY created_at DESC, rowid DESC",
                (rid,),
            ).fetchall()
            history = conn.execute(
                "SELECT * FROM requirement_history WHERE requirement_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 50",
                (rid,),
            ).fetchall()

        data = self._row_to_requirement(row)
        data["reviews"] = [
            {
                "id": str(rv["id"]),
                "conclusion": str(rv["conclusion"]),
                "summary": str(rv["summary"]),
                "modelName": str(rv["model_name"]),
                "checklist": _json_loads(rv["checklist_json"], []),
                "reviewer": str(rv["reviewer"]),
                "createdAt": str(rv["created_at"]),
            }
            for rv in reviews
        ]
        data["issues"] = [self._row_to_issue(iss) for iss in issues]
        data["history"] = [
            {
                "id": str(h["id"]),
                "action": str(h["action"]),
                "actor": str(h["actor"]),
                "summary": str(h["summary"]),
                "diff": _json_loads(h["diff_json"], {}),
                "createdAt": str(h["created_at"]),
            }
            for h in history
        ]
        return data

    def requirement_source_texts(
        self,
        tenant_id: str,
        project_id: str,
        requirement_ids: list[str],
        *,
        max_chars_per_requirement: int = SOURCE_TEXT_DEFAULT_CHARS,
    ) -> dict[str, Any]:
        """Original document excerpts behind the given requirements, in one batch.

        The consumer (the Test Cases plugin) uses these excerpts as extra generation context, so
        the lookup is deliberately batched: per-requirement reads would consume the cross-plugin
        read rate limit. Requirements that are unknown in this tenant/project, manually created
        (no document), or whose source section cannot be located come back in `missing` instead of
        failing the batch; content is clipped to `max_chars_per_requirement`.
        """
        ids: list[str] = []
        seen: set[str] = set()
        for item in requirement_ids:
            text = str(item or "").strip()
            if text and text not in seen:
                seen.add(text)
                ids.append(text)
        if not ids:
            raise StoreError("invalid_request", "请提供需求 ID 列表。")
        if len(ids) > SOURCE_TEXT_MAX_IDS:
            raise StoreError(
                "too_many_requirements",
                f"一次最多读取 {SOURCE_TEXT_MAX_IDS} 条需求的原文。",
            )
        try:
            requested_chars = int(max_chars_per_requirement)
        except (TypeError, ValueError):
            requested_chars = SOURCE_TEXT_DEFAULT_CHARS
        limit = max(SOURCE_TEXT_MIN_CHARS, min(SOURCE_TEXT_MAX_CHARS, requested_chars))
        items: list[dict[str, Any]] = []
        missing: list[str] = []
        documents: dict[tuple[str, str], dict[str, Any] | None] = {}
        module_rows: dict[str, list[sqlite3.Row]] = {}
        with self._lock, self._connect() as conn:
            for req_id in ids:
                row = conn.execute(
                    """
                    SELECT r.id, r.title, r.description, r.document_id, r.doc_version_id,
                           r.module_id, r.source_ref, m.name AS module_name
                    FROM requirements r
                    LEFT JOIN modules m ON m.id = r.module_id
                    WHERE r.id = ? AND r.tenant_id = ? AND r.project_id = ?
                    """,
                    (req_id, tenant_id, project_id),
                ).fetchone()
                if row is None or not str(row["document_id"] or "").strip():
                    missing.append(req_id)
                    continue
                document_id = str(row["document_id"])
                version_id = str(row["doc_version_id"] or "").strip()
                cache_key = (document_id, version_id)
                if cache_key not in documents:
                    documents[cache_key] = self._source_document(
                        conn, tenant_id, project_id, document_id, version_id
                    )
                document = documents[cache_key]
                if document is None:
                    missing.append(req_id)
                    continue
                if document_id not in module_rows:
                    module_rows[document_id] = conn.execute(
                        "SELECT id, name FROM modules WHERE document_id = ? "
                        "ORDER BY sort_order ASC, created_at ASC",
                        (document_id,),
                    ).fetchall()
                resolved = _resolve_requirement_source(
                    row, document, module_rows[document_id], limit
                )
                if resolved is None:
                    missing.append(req_id)
                    continue
                items.append(
                    {
                        "requirementId": req_id,
                        "documentId": document_id,
                        "documentName": document["name"],
                        "documentVersion": document["versionLabel"],
                        **resolved,
                    }
                )
        return {"items": items, "missing": missing}

    def requirement_coords(
        self,
        tenant_id: str,
        project_id: str,
        requirement_ids: list[str],
    ) -> dict[str, Any]:
        """Document / module coordinates of the given requirements, in one batch.

        The consumer (the Test Cases plugin) shows its case tree as document -> module -> linked
        requirement. The coordinates live on the requirement side only, so this is the batch read
        that resolves them without one call per requirement. `documentId` / `moduleId` are empty for
        manual requirements (no document / module); unknown ids and ids of another project come
        back in `missing` instead of failing the batch. Order follows the request; duplicates
        collapse onto their first occurrence.
        """
        ids: list[str] = []
        seen: set[str] = set()
        for item in requirement_ids:
            text = str(item or "").strip()
            if text and text not in seen:
                seen.add(text)
                ids.append(text)
        if not ids:
            raise StoreError("invalid_request", "请提供需求 ID 列表。")
        if len(ids) > COORDS_MAX_IDS:
            raise StoreError(
                "too_many_requirements",
                f"一次最多查询 {COORDS_MAX_IDS} 条需求的坐标。",
            )
        placeholders = ",".join("?" * len(ids))
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT r.id, r.code, r.title, r.document_id, r.module_id, r.archived,
                       r.change_tag,
                       COALESCE(d.name, '') AS document_name,
                       COALESCE(m.name, '') AS module_name
                FROM requirements r
                LEFT JOIN documents d ON d.id = r.document_id
                LEFT JOIN modules m ON m.id = r.module_id
                WHERE r.tenant_id = ? AND r.project_id = ? AND r.id IN ({placeholders})
                """,
                [tenant_id, project_id, *ids],
            ).fetchall()
        by_id = {str(row["id"]): row for row in rows}
        items: list[dict[str, Any]] = []
        missing: list[str] = []
        for req_id in ids:
            row = by_id.get(req_id)
            if row is None:
                missing.append(req_id)
                continue
            items.append(
                {
                    "id": req_id,
                    "code": str(row["code"] or ""),
                    "title": str(row["title"] or ""),
                    "documentId": str(row["document_id"] or ""),
                    "documentName": str(row["document_name"] or ""),
                    "moduleId": str(row["module_id"] or ""),
                    "moduleName": str(row["module_name"] or ""),
                    "archived": bool(row["archived"]),
                    # Revision tag (new / modified / deleted / ""), so the Test Cases tree can
                    # show the same 新增 / 修改 badges the Requirements list does.
                    "changeTag": str(row["change_tag"] or ""),
                }
            )
        return {"items": items, "missing": missing}

    @staticmethod
    def _source_document(
        conn: sqlite3.Connection,
        tenant_id: str,
        project_id: str,
        document_id: str,
        version_id: str,
    ) -> dict[str, Any] | None:
        """Document name + the selected version's text/outline (latest when no version is pinned)."""
        doc = conn.execute(
            "SELECT id, name FROM documents WHERE id = ? AND tenant_id = ? AND project_id = ?",
            (document_id, tenant_id, project_id),
        ).fetchone()
        if doc is None:
            return None
        if version_id:
            ver = conn.execute(
                "SELECT version_label, extracted_text, outline_json FROM document_versions "
                "WHERE id = ? AND document_id = ?",
                (version_id, document_id),
            ).fetchone()
        else:
            ver = conn.execute(
                "SELECT version_label, extracted_text, outline_json FROM document_versions "
                "WHERE document_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (document_id,),
            ).fetchone()
        if ver is None:
            return None
        text = str(ver["extracted_text"] or "")[:_SOURCE_DOC_TEXT_CAP]
        outline = _json_loads(ver["outline_json"], {})
        sections = [s for s in (outline.get("sections") or []) if isinstance(s, dict)]
        modules = [m for m in (outline.get("modules") or []) if isinstance(m, dict)]
        return {
            "name": str(doc["name"]),
            "versionLabel": str(ver["version_label"]),
            "lines": text.splitlines(),
            "sections": sections,
            "modules": modules,
        }

    def create_requirement(
        self,
        *,
        tenant_id: str,
        project_id: str,
        title: str,
        description: str = "",
        acceptance_criteria: list[str] | None = None,
        priority: str = "P1",
        owner: str = "",
        document_id: str | None = None,
        doc_version_id: str = "",
        module_id: str | None = None,
        project_version_id: str = "",
        project_version_name: str = "",
        source_ref: str = "",
        tags: list[str] | None = None,
        actor: str = "",
        idempotent: bool = False,
        change_tag: str = "new",
    ) -> dict[str, Any]:
        clean_title = title.strip()[:MAX_REQ_TITLE_CHARS]
        if not clean_title:
            raise StoreError("invalid_title", "需求标题不能为空。")
        # t-1119：创建需求点的变更标记必须显式声明（页面与既有调用缺省仍按 new，兼容不变）；
        # 值域与列表徽标同口径：new（新增）/ modified（修改）。deleted 是软删口径，创建无意义。
        clean_change_tag = str(change_tag or "").strip().lower() or "new"
        if clean_change_tag not in ("new", "modified"):
            raise StoreError(
                "invalid_input",
                "无效的变更标记 changeTag：创建需求仅允许 new（新增）/ modified（修改）。",
            )
        # A title at the storage cap may have lost its tail (callers clip to the same cap before we
        # see it), so the title alone cannot tell two long titles apart — see the adoption key below.
        title_may_be_clipped = len(title.strip()) >= MAX_REQ_TITLE_CHARS
        clean_prio = priority.upper() if priority.upper() in VALID_PRIORITIES else "P1"
        ac_list = [str(x).strip() for x in (acceptance_criteria or []) if str(x).strip()]
        tag_list = [str(x).strip()[:32] for x in (tags or []) if str(x).strip()][:12]
        now = _utc_now()

        with self._lock, self._connect() as conn:
            resolved_doc_id: str | None = None
            resolved_mod_id: str | None = None
            resolved_ver_id = ""
            eff_pv_id = project_version_id.strip()
            eff_pv_name = project_version_name.strip()

            if document_id:
                doc = conn.execute(
                    "SELECT id, project_version_id, project_version_name FROM documents WHERE id = ? AND tenant_id = ? AND project_id = ?",
                    (document_id, tenant_id, project_id),
                ).fetchone()
                if doc is None:
                    raise StoreError("document_not_found", "关联的需求文档不存在。")
                resolved_doc_id = str(doc["id"])
                if not eff_pv_id:
                    eff_pv_id = str(doc["project_version_id"])
                    eff_pv_name = str(doc["project_version_name"])

            if module_id:
                mod = conn.execute(
                    "SELECT id, document_id FROM modules WHERE id = ? AND tenant_id = ? AND project_id = ?",
                    (module_id, tenant_id, project_id),
                ).fetchone()
                if mod is None:
                    raise StoreError("module_not_found", "关联模块不存在。")
                if resolved_doc_id and str(mod["document_id"]) != resolved_doc_id:
                    raise StoreError("module_mismatch", "所选模块不属于当前关联文档。")
                resolved_mod_id = str(mod["id"])
                resolved_doc_id = resolved_doc_id or str(mod["document_id"])

            raw_ver = doc_version_id.strip()
            if resolved_doc_id:
                if raw_ver:
                    ver_row = conn.execute(
                        "SELECT id, project_version_id, project_version_name FROM document_versions WHERE id = ? AND document_id = ?",
                        (raw_ver, resolved_doc_id),
                    ).fetchone()
                    if ver_row is None:
                        raise StoreError("version_not_found", "关联的文档修订版本不存在。")
                else:
                    ver_row = conn.execute(
                        "SELECT id, project_version_id, project_version_name FROM document_versions WHERE document_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                        (resolved_doc_id,),
                    ).fetchone()
                if ver_row is not None:
                    resolved_ver_id = str(ver_row["id"])
                    if not project_version_id.strip():
                        eff_pv_id = str(ver_row["project_version_id"] or "")
                        eff_pv_name = str(ver_row["project_version_name"] or "")
            elif raw_ver:
                raise StoreError("version_not_found", "请先选择所属需求文档，再绑定文档修订版本。")

            clean_source_ref = source_ref.strip() or "手动创建"
            # Idempotent adoption (WHTEST-1041 / WHTEST-1161): reuse the non-archived requirement this
            # exact adoption produced — same document revision, project version, sourceRef and title —
            # so re-adopting after a failed report sync never creates a duplicate. The check is atomic
            # with the INSERT under _lock.
            # - The document revision (doc_version_id) IS part of the key: a same-named requirement of a
            #   NEW revision is a new requirement bound to that revision, never the stale one.
            # - A title at the storage cap (120 chars) may be a clipped one, so it is not a unique key:
            #   the description must match exactly too, otherwise two long titles sharing their first
            #   120 chars collide and the wrong requirement gets adopted.
            # - module_id stays out of the key: the module is re-resolved by name on every adoption.
            existing_id = ""
            if idempotent:
                if resolved_doc_id is None:
                    match = conn.execute(
                        """
                        SELECT id FROM requirements
                        WHERE tenant_id = ? AND project_id = ? AND document_id IS NULL
                          AND project_version_id = ? AND source_ref = ? AND title = ? AND archived = 0
                        ORDER BY created_at ASC, rowid ASC LIMIT 1
                        """,
                        (tenant_id, project_id, eff_pv_id, clean_source_ref, clean_title),
                    ).fetchone()
                else:
                    match_sql = (
                        "SELECT id FROM requirements "
                        "WHERE tenant_id = ? AND project_id = ? AND document_id = ? "
                        "AND doc_version_id = ? AND project_version_id = ? AND source_ref = ? "
                        "AND title = ? AND archived = 0"
                    )
                    match_params: list[Any] = [
                        tenant_id,
                        project_id,
                        resolved_doc_id,
                        resolved_ver_id,
                        eff_pv_id,
                        clean_source_ref,
                        clean_title,
                    ]
                    if title_may_be_clipped:
                        match_sql += " AND description = ?"
                        match_params.append(description.strip())
                    match = conn.execute(
                        match_sql + " ORDER BY created_at ASC, rowid ASC LIMIT 1",
                        match_params,
                    ).fetchone()
                if match is not None:
                    existing_id = str(match["id"])

            if existing_id:
                req_id = existing_id
            else:
                req_id = _new_id("req")
                code = self._next_req_code(conn, tenant_id, project_id)
                conn.execute(
                    """
                    INSERT INTO requirements (
                        id, tenant_id, project_id, project_version_id, project_version_name,
                        document_id, doc_version_id, module_id, code, title, description,
                        acceptance_criteria_json, priority, review_status, change_tag,
                        owner, source_ref, tags_json, ai_suggestion, archived,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, '', 0, ?, ?)
                    """,
                    (
                        req_id,
                        tenant_id,
                        project_id,
                        eff_pv_id,
                        eff_pv_name,
                        resolved_doc_id,
                        resolved_ver_id,
                        resolved_mod_id,
                        code,
                        clean_title,
                        description.strip(),
                        json.dumps(ac_list, ensure_ascii=False),
                        clean_prio,
                        clean_change_tag,
                        owner.strip() or actor,
                        clean_source_ref,
                        json.dumps(tag_list, ensure_ascii=False),
                        now,
                        now,
                    ),
                )
                self._record_history(conn, req_id, "created", actor or owner, f"新建需求 {code}")

        return self.get_requirement(tenant_id, project_id, req_id=req_id)

    def update_requirement(
        self,
        tenant_id: str,
        project_id: str,
        req_id: str,
        *,
        changes: dict[str, Any],
        actor: str,
    ) -> dict[str, Any]:
        now = _utc_now()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "SELECT * FROM requirements WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (req_id, tenant_id, project_id),
            ).fetchone()
            if cur is None:
                raise StoreError("requirement_not_found", "需求条目不存在。")

            updates: dict[str, Any] = {}
            diff: dict[str, Any] = {}

            if "title" in changes and changes["title"] is not None:
                val = str(changes["title"]).strip()[:MAX_REQ_TITLE_CHARS]
                if not val:
                    raise StoreError("invalid_title", "需求标题不能为空。")
                if val != cur["title"]:
                    updates["title"] = val
                    diff["title"] = {"from": cur["title"], "to": val}

            if "description" in changes and changes["description"] is not None:
                val = str(changes["description"]).strip()
                if val != cur["description"]:
                    updates["description"] = val
                    diff["description"] = {"changed": True}

            if "acceptanceCriteria" in changes and changes["acceptanceCriteria"] is not None:
                raw_ac = changes["acceptanceCriteria"]
                if isinstance(raw_ac, str):
                    ac_list = [ln.strip() for ln in raw_ac.splitlines() if ln.strip()]
                elif isinstance(raw_ac, list):
                    ac_list = [str(x).strip() for x in raw_ac if str(x).strip()]
                else:
                    ac_list = []
                ac_json = json.dumps(ac_list, ensure_ascii=False)
                if ac_json != cur["acceptance_criteria_json"]:
                    updates["acceptance_criteria_json"] = ac_json
                    diff["acceptanceCriteria"] = {"count": len(ac_list)}

            if "priority" in changes and changes["priority"] is not None:
                prio = str(changes["priority"]).upper()
                if prio not in VALID_PRIORITIES:
                    raise StoreError("invalid_priority", "优先级必须为 P0 / P1 / P2。")
                if prio != cur["priority"]:
                    updates["priority"] = prio
                    diff["priority"] = {"from": cur["priority"], "to": prio}

            if "reviewStatus" in changes and changes["reviewStatus"] is not None:
                st = str(changes["reviewStatus"]).strip()
                if st not in VALID_REQ_STATUSES:
                    raise StoreError("invalid_status", "无效的评审状态。")
                if st != cur["review_status"]:
                    updates["review_status"] = st
                    diff["reviewStatus"] = {"from": cur["review_status"], "to": st}

            if "owner" in changes and changes["owner"] is not None:
                owner = str(changes["owner"]).strip()[:60]
                if owner != cur["owner"]:
                    updates["owner"] = owner
                    diff["owner"] = {"from": cur["owner"], "to": owner}

            if "documentId" in changes:
                raw_doc = str(changes["documentId"] or "").strip()
                if not raw_doc:
                    if cur["document_id"] is not None:
                        updates["document_id"] = None
                        updates["module_id"] = None
                        updates["doc_version_id"] = ""
                        diff["documentId"] = {"from": cur["document_id"], "to": ""}
                else:
                    doc_row = conn.execute(
                        "SELECT id, name FROM documents WHERE id = ? AND tenant_id = ? AND project_id = ?",
                        (raw_doc, tenant_id, project_id),
                    ).fetchone()
                    if doc_row is None:
                        raise StoreError("document_not_found", "目标需求文档不存在。")
                    if raw_doc != cur["document_id"]:
                        updates["document_id"] = raw_doc
                        updates["module_id"] = None
                        updates["doc_version_id"] = ""
                        diff["document"] = {"to": str(doc_row["name"])}

            if "moduleId" in changes:
                raw_mod = str(changes["moduleId"] or "").strip()
                if not raw_mod:
                    if cur["module_id"] is not None and "module_id" not in updates:
                        updates["module_id"] = None
                        diff["moduleId"] = {"from": cur["module_id"], "to": ""}
                else:
                    mod = conn.execute(
                        "SELECT id, document_id, name FROM modules WHERE id = ? AND tenant_id = ? AND project_id = ?",
                        (raw_mod, tenant_id, project_id),
                    ).fetchone()
                    if mod is None:
                        raise StoreError("module_not_found", "目标模块不存在。")
                    if raw_mod != cur["module_id"] or str(mod["document_id"]) != cur["document_id"]:
                        updates["module_id"] = raw_mod
                        updates["document_id"] = str(mod["document_id"])
                        diff["module"] = {"to": str(mod["name"])}

            if "docVersionId" in changes:
                eff_doc_id = updates.get("document_id", cur["document_id"])
                raw_ver = str(changes["docVersionId"] or "").strip()
                cur_ver_id = str(cur["doc_version_id"] or "") if "doc_version_id" in cur.keys() else ""
                if not raw_ver:
                    if cur_ver_id:
                        updates["doc_version_id"] = ""
                        diff["docVersion"] = {"to": ""}
                else:
                    if not eff_doc_id:
                        raise StoreError("version_not_found", "请先选择所属需求文档，再绑定文档修订版本。")
                    ver_row = conn.execute(
                        "SELECT id, version_label FROM document_versions WHERE id = ? AND document_id = ?",
                        (raw_ver, eff_doc_id),
                    ).fetchone()
                    if ver_row is None:
                        raise StoreError("version_not_found", "目标文档修订版本不存在。")
                    if raw_ver != cur_ver_id:
                        updates["doc_version_id"] = raw_ver
                        diff["docVersion"] = {"to": str(ver_row["version_label"])}

            if "projectVersionId" in changes and changes["projectVersionId"] is not None:
                pv_id = str(changes["projectVersionId"]).strip()
                pv_name = str(changes.get("projectVersionName") or "").strip()
                if pv_id != cur["project_version_id"] or pv_name != cur["project_version_name"]:
                    updates["project_version_id"] = pv_id
                    updates["project_version_name"] = pv_name
                    diff["projectVersion"] = {"from": cur["project_version_name"], "to": pv_name}

            if "tags" in changes and changes["tags"] is not None:
                raw_tags = changes["tags"]
                if isinstance(raw_tags, str):
                    tlist = [t.strip()[:32] for t in re.split(r"[,，\s]+", raw_tags) if t.strip()][:12]
                elif isinstance(raw_tags, list):
                    tlist = [str(t).strip()[:32] for t in raw_tags if str(t).strip()][:12]
                else:
                    tlist = []
                tjson = json.dumps(tlist, ensure_ascii=False)
                if tjson != cur["tags_json"]:
                    updates["tags_json"] = tjson
                    diff["tags"] = tlist

            # t-1119：变更标记支持显式设置 / 清除——值域与页面徽标同口径
            # （new / modified / deleted），空串 = 显式清除；未带该键的调用（页面既有动作）
            # 行为不变，仍走下方「空徽标翻 modified」的默认口径。
            explicit_change_tag = "changeTag" in changes and changes["changeTag"] is not None
            if explicit_change_tag:
                tag_val = str(changes["changeTag"]).strip().lower()
                if tag_val and tag_val not in ("new", "modified", "deleted"):
                    raise StoreError(
                        "invalid_input",
                        "无效的变更标记 changeTag：允许 new / modified / deleted，空串表示清除。",
                    )
                cur_tag = str(cur["change_tag"] or "")
                if tag_val != cur_tag:
                    updates["change_tag"] = tag_val
                    diff["changeTag"] = {"from": cur_tag, "to": tag_val or "（已清除）"}

            if updates:
                updates["updated_at"] = now
                if not explicit_change_tag and "change_tag" not in updates and cur["change_tag"] == "":
                    updates["change_tag"] = "modified"
                set_clause = ", ".join(f"{col} = ?" for col in updates)
                conn.execute(
                    f"UPDATE requirements SET {set_clause} WHERE id = ?",
                    [*updates.values(), req_id],
                )
                changed_fields = "、".join(diff.keys())
                self._record_history(
                    conn, req_id, "updated", actor, f"更新需求字段：{changed_fields}", diff
                )

        return self.get_requirement(tenant_id, project_id, req_id=req_id)

    def set_requirement_archived(
        self, tenant_id: str, project_id: str, req_id: str, *, archived: bool, actor: str
    ) -> dict[str, Any]:
        now = _utc_now()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "SELECT id, code FROM requirements WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (req_id, tenant_id, project_id),
            ).fetchone()
            if cur is None:
                raise StoreError("requirement_not_found", "需求条目不存在。")
            # 恢复（取消归档）时同步清掉 apply 拆解打的「已删除」变更标记（J1dwnddM7p6iZB4P）：
            # 否则活跃需求带着 change_tag='deleted' 残留，列表仍显示「已删除」徽标。
            if archived:
                conn.execute(
                    "UPDATE requirements SET archived = 1, updated_at = ? WHERE id = ?",
                    (now, req_id),
                )
            else:
                conn.execute(
                    "UPDATE requirements SET archived = 0, "
                    "change_tag = CASE WHEN change_tag = 'deleted' THEN '' ELSE change_tag END, "
                    "updated_at = ? WHERE id = ?",
                    (now, req_id),
                )
            self._record_history(
                conn,
                req_id,
                "archived" if archived else "restored",
                actor,
                "归档需求" if archived else "恢复已归档需求",
            )
        return self.get_requirement(tenant_id, project_id, req_id=req_id)

    def delete_requirement(self, tenant_id: str, project_id: str, req_id: str) -> dict[str, Any]:
        clean_id = str(req_id or "").strip()
        if not clean_id:
            raise StoreError("requirement_not_found", "需求条目不存在。")
        now = _utc_now()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "SELECT id, code, title FROM requirements WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (clean_id, tenant_id, project_id),
            ).fetchone()
            if cur is None:
                raise StoreError("requirement_not_found", "需求条目不存在。")
            # 若该需求是由评审问题转化而来，删除前重置原问题的 converted 指向，避免残留悬空引用。
            conn.execute(
                """
                UPDATE review_issues
                SET state = CASE WHEN state = 'converted' THEN 'open' ELSE state END,
                    converted_req_id = '',
                    updated_at = ?
                WHERE tenant_id = ? AND project_id = ? AND converted_req_id = ?
                """,
                (now, tenant_id, project_id, clean_id),
            )
            # 「删除该需求及其变更历史」：显式同事务清理历史行，不依赖外键级联——
            # 存量库的历史表可能没有 FK 子句（CREATE TABLE IF NOT EXISTS 不会重建），
            # 级联缺位时历史行会成为孤儿数据永久残留（WHTEST-966）。
            conn.execute(
                "DELETE FROM requirement_history WHERE requirement_id = ?",
                (clean_id,),
            )
            conn.execute(
                "DELETE FROM requirements WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (clean_id, tenant_id, project_id),
            )
            return {
                "deleted": clean_id,
                "code": str(cur["code"]),
                "title": str(cur["title"]),
            }

    def batch_update_requirements(
        self,
        tenant_id: str,
        project_id: str,
        *,
        ids: list[str],
        action: str,
        value: str = "",
        extra_name: str = "",
        note: str = "",
        actor: str = "",
    ) -> dict[str, Any]:
        clean_ids = list(dict.fromkeys(str(x).strip() for x in ids if str(x).strip()))[:100]
        if not clean_ids:
            raise StoreError("empty_selection", "请先勾选至少一条需求。")
        now = _utc_now()
        affected = 0
        clean_note = str(note or "").strip()[:500]
        status_labels = {
            "approved": "已评审",
            "needs_improvement": "待优化",
            "pending": "待评审",
        }
        with self._lock, self._connect() as conn:
            for rid in clean_ids:
                cur = conn.execute(
                    "SELECT id FROM requirements WHERE id = ? AND tenant_id = ? AND project_id = ?",
                    (rid, tenant_id, project_id),
                ).fetchone()
                if cur is None:
                    continue
                if action == "archive":
                    conn.execute("UPDATE requirements SET archived = 1, updated_at = ? WHERE id = ?", (now, rid))
                    self._record_history(conn, rid, "archived", actor, "批量归档")
                elif action == "restore":
                    # 与单条恢复同口径：恢复活跃需求时清掉「已删除」变更标记（J1dwnddM7p6iZB4P）。
                    conn.execute(
                        "UPDATE requirements SET archived = 0, "
                        "change_tag = CASE WHEN change_tag = 'deleted' THEN '' ELSE change_tag END, "
                        "updated_at = ? WHERE id = ?",
                        (now, rid),
                    )
                    self._record_history(conn, rid, "restored", actor, "批量恢复")
                elif action == "review_status":
                    if value not in VALID_REQ_STATUSES:
                        raise StoreError("invalid_status", "无效的评审状态。")
                    conn.execute(
                        "UPDATE requirements SET review_status = ?, updated_at = ? WHERE id = ?",
                        (value, now, rid),
                    )
                    status_label = status_labels.get(value, value)
                    summary = f"批量审批为{status_label}：{clean_note}" if clean_note else f"批量审批为{status_label}"
                    diff_payload: dict[str, Any] = {"reviewStatus": value}
                    if clean_note:
                        diff_payload["note"] = clean_note
                    self._record_history(conn, rid, "reviewed", actor, summary, diff=diff_payload)
                elif action == "priority":
                    if value.upper() not in VALID_PRIORITIES:
                        raise StoreError("invalid_priority", "无效的优先级。")
                    conn.execute(
                        "UPDATE requirements SET priority = ?, updated_at = ? WHERE id = ?",
                        (value.upper(), now, rid),
                    )
                    self._record_history(conn, rid, "updated", actor, f"批量设置优先级为 {value.upper()}")
                elif action == "assign_version":
                    pv_id = value.strip()
                    pv_name = extra_name.strip() if pv_id else ""
                    conn.execute(
                        """
                        UPDATE requirements
                        SET project_version_id = ?, project_version_name = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (pv_id, pv_name, now, rid),
                    )
                    label = pv_name or pv_id or "未关联版本"
                    self._record_history(conn, rid, "updated", actor, f"批量关联项目版本：{label}")
                elif action == "delete":
                    conn.execute(
                        """
                        UPDATE review_issues
                        SET state = CASE WHEN state = 'converted' THEN 'open' ELSE state END,
                            converted_req_id = '',
                            updated_at = ?
                        WHERE tenant_id = ? AND project_id = ? AND converted_req_id = ?
                        """,
                        (now, tenant_id, project_id, rid),
                    )
                    # 与单条删除同口径：同事务显式清理历史行（WHTEST-966）。
                    conn.execute(
                        "DELETE FROM requirement_history WHERE requirement_id = ?",
                        (rid,),
                    )
                    conn.execute(
                        "DELETE FROM requirements WHERE id = ? AND tenant_id = ? AND project_id = ?",
                        (rid, tenant_id, project_id),
                    )
                else:
                    raise StoreError("invalid_batch_action", f"不支持的批量操作：{action}")
                affected += 1
        return {"affected": affected}

    # ---------- Document & Requirement Reviews ----------

    def _row_to_issue(self, row: sqlite3.Row) -> dict[str, Any]:
        keys = set(row.keys())
        item: dict[str, Any] = {
            "id": str(row["id"]),
            "scope": str(row["scope"]),
            "documentId": str(row["document_id"] or ""),
            "requirementId": str(row["requirement_id"] or ""),
            "reviewId": str(row["review_id"] or ""),
            "code": str(row["code"]),
            "title": str(row["title"]),
            "location": str(row["location"]),
            "severity": str(row["severity"]),
            "owner": str(row["owner"]),
            "state": str(row["state"]),
            "description": str(row["description"]),
            "suggestion": str(row["suggestion"]),
            "checkItem": str(row["check_item"]),
            "convertedReqId": str(row["converted_req_id"] or ""),
            "resolutionNote": str(row["resolution_note"] or "") if "resolution_note" in keys else "",
            "createdAt": str(row["created_at"]),
            "updatedAt": str(row["updated_at"]),
        }
        if "doc_name" in keys:
            item["documentName"] = str(row["doc_name"] or "")
        if "module_name" in keys:
            item["moduleName"] = str(row["module_name"] or "")
        if "req_code" in keys:
            item["requirementCode"] = str(row["req_code"] or "")
        if "req_title" in keys:
            item["requirementTitle"] = str(row["req_title"] or "")
        if "req_status" in keys:
            item["requirementStatus"] = str(row["req_status"] or "")
        return item

    def save_document_ai_review(
        self,
        tenant_id: str,
        project_id: str,
        document_id: str,
        *,
        conclusion: str,
        summary: str,
        model_name: str,
        checklist: list[dict[str, Any]],
        issues: list[dict[str, Any]],
        actor: str,
        score: int | None = None,
    ) -> dict[str, Any]:
        now = _utc_now()
        hydrated_checklist, computed_score = hydrate_checklist_and_score(
            checklist, issues, stored_score=score
        )
        with self._lock, self._connect() as conn:
            doc = conn.execute(
                "SELECT * FROM documents WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (document_id, tenant_id, project_id),
            ).fetchone()
            if doc is None:
                raise StoreError("document_not_found", "需求文档不存在。")
            latest_ver = conn.execute(
                "SELECT id, version_label FROM document_versions WHERE document_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (document_id,),
            ).fetchone()
            review_id = _new_id("drev")
            conn.execute(
                """
                INSERT INTO document_reviews (
                    id, tenant_id, project_id, document_id, doc_version_id, doc_version_label,
                    status, ai_conclusion, ai_summary, score, model_name, checklist_json,
                    reviewer, confirm_note, confirmed_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'approved', ?, ?, ?, ?, ?, ?, '', '', ?)
                """,
                (
                    review_id,
                    tenant_id,
                    project_id,
                    document_id,
                    str(latest_ver["id"]) if latest_ver else "",
                    str(latest_ver["version_label"]) if latest_ver else str(doc["current_version"]),
                    conclusion,
                    summary.strip(),
                    computed_score,
                    model_name.strip(),
                    json.dumps(hydrated_checklist, ensure_ascii=False),
                    actor,
                    now,
                ),
            )
            for item in issues[:50]:
                title = str(item.get("title") or "").strip()[:160]
                if not title:
                    continue
                sev = str(item.get("severity") or "medium").lower()
                if sev not in VALID_ISSUE_SEVERITIES:
                    sev = "medium"
                code = self._next_issue_code(conn, tenant_id, project_id, "document")
                conn.execute(
                    """
                    INSERT INTO review_issues (
                        id, tenant_id, project_id, scope, document_id, requirement_id, review_id,
                        code, title, location, severity, owner, state, description, suggestion,
                        check_item, converted_req_id, created_at, updated_at
                    ) VALUES (?, ?, ?, 'document', ?, NULL, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, '', ?, ?)
                    """,
                    (
                        _new_id("iss"),
                        tenant_id,
                        project_id,
                        document_id,
                        review_id,
                        code,
                        title,
                        str(item.get("location") or "全文")[:80],
                        sev,
                        str(item.get("owner") or actor)[:60],
                        str(item.get("description") or title),
                        str(item.get("suggestion") or ""),
                        str(item.get("checkItem") or "")[:80],
                        now,
                        now,
                    ),
                )
            conn.execute(
                "UPDATE documents SET review_status = 'approved', updated_at = ? WHERE id = ?",
                (now, document_id),
            )
        return self.get_document_review(tenant_id, project_id, document_id)

    def merge_document_ai_review_dimensions(
        self,
        tenant_id: str,
        project_id: str,
        document_id: str,
        *,
        updated_checklist: list[dict[str, Any]],
        updated_issues: list[dict[str, Any]],
        replaced_dimension_names: list[str],
        replaced_dimension_ids: list[str] | None = None,
        model_name: str,
        actor: str,
        language: str = "zh",
    ) -> dict[str, Any]:
        """Incrementally merge newly audited dimension(s) into the latest document review.

        Preserves all untouched dimensions, their checklist scores/notes, and all existing
        issues (including resolved/dismissed/converted states) while replacing only open
        issues belonging to the retried dimension(s) and recomputing overall score/summary.
        """
        now = _utc_now()
        with self._lock, self._connect() as conn:
            doc = conn.execute(
                "SELECT * FROM documents WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (document_id, tenant_id, project_id),
            ).fetchone()
            if doc is None:
                raise StoreError("document_not_found", "需求文档不存在。")
            latest = conn.execute(
                "SELECT * FROM document_reviews WHERE document_id = ? ORDER BY created_at DESC LIMIT 1",
                (document_id,),
            ).fetchone()
            if latest is None:
                fresh = summarize_doc_review(updated_checklist, updated_issues, language=language)
                # Fall back to creating a fresh review row outside this transaction below
                fallback_fresh = fresh
            else:
                fallback_fresh = None
                review_id = str(latest["id"])
                existing_checks = _json_loads(latest["checklist_json"], [])
                if not isinstance(existing_checks, list):
                    existing_checks = []

                new_by_id: dict[str, dict[str, Any]] = {}
                new_by_name: dict[str, dict[str, Any]] = {}
                ordered_new: list[dict[str, Any]] = []
                for row in updated_checklist or []:
                    if not isinstance(row, dict):
                        continue
                    item_name = str(row.get("item") or "").strip()
                    if not item_name:
                        continue
                    copy_row = dict(row)
                    ordered_new.append(copy_row)
                    dim_id = str(copy_row.get("dimensionId") or "").strip()
                    if dim_id:
                        new_by_id[dim_id] = copy_row
                    new_by_name[item_name.lower()] = copy_row

                replaced_name_set = {
                    str(n or "").strip().lower() for n in replaced_dimension_names if str(n or "").strip()
                }
                replaced_id_set = {
                    str(i or "").strip() for i in (replaced_dimension_ids or []) if str(i or "").strip()
                }
                for row in ordered_new:
                    replaced_name_set.add(str(row.get("item") or "").strip().lower())
                    if row.get("dimensionId"):
                        replaced_id_set.add(str(row["dimensionId"]).strip())

                merged_checks: list[dict[str, Any]] = []
                consumed_ids: set[int] = set()
                for row in existing_checks:
                    if not isinstance(row, dict):
                        continue
                    old_name = str(row.get("item") or "").strip()
                    old_id = str(row.get("dimensionId") or "").strip()
                    replacement = (
                        new_by_id.get(old_id) if old_id and old_id in new_by_id else None
                    ) or new_by_name.get(old_name.lower())
                    if replacement is not None:
                        if id(replacement) not in consumed_ids:
                            merged_checks.append(replacement)
                            consumed_ids.add(id(replacement))
                    elif (old_id and old_id in replaced_id_set) or old_name.lower() in replaced_name_set:
                        # Explicitly retried dimension without a replacement row (shouldn't happen)
                        continue
                    else:
                        merged_checks.append(row)

                for row in ordered_new:
                    if id(row) not in consumed_ids:
                        merged_checks.append(row)
                        consumed_ids.add(id(row))

                # Delete only stale OPEN issues for the retried dimension(s) under this review
                if replaced_name_set:
                    placeholders = ",".join("?" for _ in replaced_name_set)
                    conn.execute(
                        f"DELETE FROM review_issues "
                        f"WHERE review_id = ? AND document_id = ? AND scope = 'document' "
                        f"AND state = 'open' AND lower(trim(check_item)) IN ({placeholders})",
                        (review_id, document_id, *sorted(replaced_name_set)),
                    )

                existing_issue_rows = conn.execute(
                    "SELECT * FROM review_issues WHERE document_id = ? AND review_id = ? ORDER BY created_at ASC",
                    (document_id, review_id),
                ).fetchall()
                seen_keys: set[tuple[str, str]] = {
                    (str(r["title"] or "").strip().lower(), str(r["location"] or "").strip().lower())
                    for r in existing_issue_rows
                }
                # 配额只数 open 问题：同一 review 上跨重试累积的已处理 / 已忽略 / 已转换问题
                # 不应挤占新发现问题的名额，否则多次「仅重试失败维度」后新问题被静默丢弃
                # （WHTEST-857）。去重仍对照全部状态的行，避免把已处理的问题重新插回来。
                open_issue_count = sum(1 for r in existing_issue_rows if str(r["state"]) == "open")
                remaining_quota = max(0, 60 - open_issue_count)
                for item in (updated_issues or [])[:remaining_quota]:
                    title = str(item.get("title") or "").strip()[:160]
                    if not title:
                        continue
                    loc = str(item.get("location") or "全文").strip()[:80]
                    dedup_key = (title.lower(), loc.lower())
                    if dedup_key in seen_keys:
                        continue
                    seen_keys.add(dedup_key)
                    sev = str(item.get("severity") or "medium").lower()
                    if sev not in VALID_ISSUE_SEVERITIES:
                        sev = "medium"
                    code = self._next_issue_code(conn, tenant_id, project_id, "document")
                    conn.execute(
                        """
                        INSERT INTO review_issues (
                            id, tenant_id, project_id, scope, document_id, requirement_id, review_id,
                            code, title, location, severity, owner, state, description, suggestion,
                            check_item, converted_req_id, created_at, updated_at
                        ) VALUES (?, ?, ?, 'document', ?, NULL, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, '', ?, ?)
                        """,
                        (
                            _new_id("iss"),
                            tenant_id,
                            project_id,
                            document_id,
                            review_id,
                            code,
                            title,
                            loc,
                            sev,
                            str(item.get("owner") or actor)[:60],
                            str(item.get("description") or title),
                            str(item.get("suggestion") or ""),
                            str(item.get("checkItem") or "")[:80],
                            now,
                            now,
                        ),
                    )

                all_issue_rows = conn.execute(
                    "SELECT * FROM review_issues WHERE document_id = ? AND review_id = ? ORDER BY created_at ASC",
                    (document_id, review_id),
                ).fetchall()
                all_issue_dicts = [self._row_to_issue(r) for r in all_issue_rows]
                recomputed = summarize_doc_review(
                    merged_checks, all_issue_dicts, language=language
                )
                eff_model = model_name.strip() or str(latest["model_name"] or "")
                conn.execute(
                    """
                    UPDATE document_reviews
                    SET status = 'approved',
                        ai_conclusion = ?,
                        ai_summary = ?,
                        score = ?,
                        model_name = ?,
                        checklist_json = ?,
                        dedupe_json = '',
                        reviewer = ?,
                        created_at = ?
                    WHERE id = ?
                    """,
                    (
                        recomputed["conclusion"],
                        recomputed["summary"],
                        recomputed["score"],
                        eff_model,
                        json.dumps(recomputed["checklist"], ensure_ascii=False),
                        actor,
                        now,
                        review_id,
                    ),
                )
                conn.execute(
                    "UPDATE documents SET review_status = 'approved', updated_at = ? WHERE id = ?",
                    (now, document_id),
                )

        if fallback_fresh is not None:
            return self.save_document_ai_review(
                tenant_id,
                project_id,
                document_id,
                conclusion=fallback_fresh["conclusion"],
                summary=fallback_fresh["summary"],
                model_name=model_name,
                checklist=fallback_fresh["checklist"],
                issues=fallback_fresh["issues"],
                actor=actor,
                score=fallback_fresh.get("score"),
            )
        return self.get_document_review(tenant_id, project_id, document_id)

    def save_document_review_dedupe(
        self,
        tenant_id: str,
        project_id: str,
        document_id: str,
        *,
        groups: list[dict[str, Any]],
        model_name: str = "",
    ) -> dict[str, Any]:
        """Persist the final dedupe pass of the latest review run (issue codes already assigned).

        Dedupe is presentation-level: issue rows keep their stored content, only the merge
        mapping (main / sources / reason) is stored on the review row. Validation here is
        defense-in-depth on top of the parse action: every code must belong to this run and
        the merge relation must stay a flat forest (each code appears in at most one group,
        never as both main and source — that rules out merge rings).
        """
        now = _utc_now()
        with self._lock, self._connect() as conn:
            doc = conn.execute(
                "SELECT id FROM documents WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (document_id, tenant_id, project_id),
            ).fetchone()
            if doc is None:
                raise StoreError("document_not_found", "需求文档不存在。")
            latest = conn.execute(
                "SELECT id FROM document_reviews WHERE document_id = ? ORDER BY created_at DESC LIMIT 1",
                (document_id,),
            ).fetchone()
            if latest is None:
                raise StoreError("review_not_found", "该文档尚未生成评审报告，无法去重。")
            review_id = str(latest["id"])
            rows = conn.execute(
                "SELECT code FROM review_issues WHERE document_id = ? AND review_id = ?",
                (document_id, review_id),
            ).fetchall()
            codes = {str(r["code"]).strip() for r in rows if str(r["code"]).strip()}
            main_seen: set[str] = set()
            source_seen: set[str] = set()
            clean_groups: list[dict[str, Any]] = []
            for g in groups:
                if not isinstance(g, dict):
                    raise StoreError("dedupe_invalid_group", "去重分组结构非法。")
                main = str(g.get("main") or "").strip()
                sources = [str(s or "").strip() for s in (g.get("sources") or []) if str(s or "").strip()]
                if not main:
                    raise StoreError("dedupe_invalid_group", "去重分组缺少主条目编号。")
                if main not in codes:
                    raise StoreError("dedupe_unknown_source", f"主条目编号不存在于本次评审：{main}")
                if not sources:
                    raise StoreError("dedupe_invalid_group", f"分组 {main} 的来源编号为空。")
                if main in main_seen or main in source_seen:
                    raise StoreError("dedupe_merge_ring", f"编号在多个分组中重复出现：{main}")
                for sc in sources:
                    if sc not in codes:
                        raise StoreError("dedupe_unknown_source", f"来源编号不存在于本次评审：{sc}")
                    if sc == main:
                        raise StoreError("dedupe_merge_ring", f"编号不能与自身合并：{sc}")
                    if sc in main_seen or sc in source_seen:
                        raise StoreError("dedupe_merge_ring", f"编号在多个分组中重复出现，存在合并环：{sc}")
                    source_seen.add(sc)
                main_seen.add(main)
                clean_groups.append(
                    {
                        "main": main,
                        "sources": sources,
                        "reason": str(g.get("reason") or "").strip()[:300],
                    }
                )
            payload = {
                "groups": clean_groups,
                "modelName": model_name.strip(),
                "createdAt": now,
            }
            conn.execute(
                "UPDATE document_reviews SET dedupe_json = ? WHERE id = ?",
                (json.dumps(payload, ensure_ascii=False), review_id),
            )
        return self.get_document_review(tenant_id, project_id, document_id)

    def get_document_review(
        self, tenant_id: str, project_id: str, document_id: str
    ) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            doc = conn.execute(
                """
                SELECT d.*,
                       (SELECT COUNT(*) FROM modules m WHERE m.document_id = d.id) AS mod_count,
                       (SELECT COUNT(*) FROM requirements r WHERE r.document_id = d.id AND r.archived = 0) AS req_count
                FROM documents d
                WHERE d.id = ? AND d.tenant_id = ? AND d.project_id = ?
                """,
                (document_id, tenant_id, project_id),
            ).fetchone()
            if doc is None:
                raise StoreError("document_not_found", "需求文档不存在。")

            latest = conn.execute(
                "SELECT * FROM document_reviews WHERE document_id = ? ORDER BY created_at DESC LIMIT 1",
                (document_id,),
            ).fetchone()
            issues = (
                conn.execute(
                    "SELECT * FROM review_issues WHERE document_id = ? AND review_id = ? ORDER BY created_at ASC",
                    (document_id, str(latest["id"])),
                ).fetchall()
                if latest
                else []
            )
            history = conn.execute(
                "SELECT id, doc_version_label, status, ai_conclusion, score, model_name, reviewer, confirm_note, confirmed_at, created_at FROM document_reviews WHERE document_id = ? ORDER BY created_at DESC LIMIT 10",
                (document_id,),
            ).fetchall()

        issue_dicts = [self._row_to_issue(i) for i in issues]
        review_out: dict[str, Any] | None = None
        if latest is not None:
            raw_checks = _json_loads(latest["checklist_json"], [])
            hydrated_checks, resolved_score = hydrate_checklist_and_score(
                raw_checks, issue_dicts, stored_score=latest["score"]
            )
            # 历史评审行没有去重结果（dedupe_json 为空）时按未去重展示：dedupe 为 None。
            raw_dedupe = _json_loads(str(latest["dedupe_json"] or ""), None)
            dedupe_out: dict[str, Any] | None = None
            if isinstance(raw_dedupe, dict) and isinstance(raw_dedupe.get("groups"), list) and raw_dedupe["groups"]:
                dedupe_out = {
                    "groups": [g for g in raw_dedupe["groups"] if isinstance(g, dict)],
                    "modelName": str(raw_dedupe.get("modelName") or ""),
                    "createdAt": str(raw_dedupe.get("createdAt") or ""),
                }
                if not dedupe_out["groups"]:
                    dedupe_out = None
            review_out = {
                "id": str(latest["id"]),
                "docVersionId": str(latest["doc_version_id"]),
                "docVersionLabel": str(latest["doc_version_label"]),
                "status": str(latest["status"]),
                "aiConclusion": str(latest["ai_conclusion"]),
                "aiSummary": str(latest["ai_summary"]),
                "score": resolved_score,
                "modelName": str(latest["model_name"]),
                "checklist": hydrated_checks,
                "dedupe": dedupe_out,
                "reviewer": str(latest["reviewer"]),
                "confirmNote": str(latest["confirm_note"]),
                "confirmedAt": str(latest["confirmed_at"]),
                "createdAt": str(latest["created_at"]),
            }

        return {
            "document": {
                "id": str(doc["id"]),
                "name": str(doc["name"]),
                "docType": str(doc["doc_type"]),
                "currentVersion": str(doc["current_version"]),
                "projectVersionId": str(doc["project_version_id"]),
                "projectVersionName": str(doc["project_version_name"]),
                "reviewStatus": str(doc["review_status"]),
                "uploader": str(doc["uploader"]),
                "updatedAt": str(doc["updated_at"]),
                "moduleCount": int(doc["mod_count"]),
                "requirementCount": int(doc["req_count"]),
            },
            "review": review_out,
            "issues": issue_dicts,
            "history": [
                {
                    "id": str(h["id"]),
                    "docVersionLabel": str(h["doc_version_label"]),
                    "status": str(h["status"]),
                    "aiConclusion": str(h["ai_conclusion"]),
                    "score": int(h["score"]) if h["score"] is not None else None,
                    "modelName": str(h["model_name"]),
                    "reviewer": str(h["reviewer"]),
                    "confirmNote": str(h["confirm_note"]),
                    "confirmedAt": str(h["confirmed_at"]),
                    "createdAt": str(h["created_at"]),
                }
                for h in history
            ],
        }

    def _sync_requirement_status_from_issues(
        self,
        conn: sqlite3.Connection,
        req_id: str,
        *,
        now: str,
        actor: str,
    ) -> None:
        """Keep requirement status aligned with open review issues.

        Never auto-approves, and never downgrades a human-approved requirement: `approved` is a
        human sign-off, so reopening/adding issues leaves the status untouched (WHTEST-852).
        """
        if not req_id:
            return
        req_row = conn.execute(
            "SELECT id, review_status, archived FROM requirements WHERE id = ?",
            (req_id,),
        ).fetchone()
        if req_row is None or int(req_row["archived"] or 0):
            return
        open_cnt = int(
            conn.execute(
                "SELECT COUNT(*) AS cnt FROM review_issues WHERE requirement_id = ? AND state = 'open'",
                (req_id,),
            ).fetchone()["cnt"]
        )
        cur_status = str(req_row["review_status"] or "pending")
        if cur_status == "approved":
            return
        if open_cnt == 0 and cur_status == "needs_improvement":
            conn.execute(
                "UPDATE requirements SET review_status = 'pending', updated_at = ? WHERE id = ?",
                (now, req_id),
            )
            self._record_history(
                conn,
                req_id,
                "reviewed",
                actor,
                "评审问题已全部处理，等待人工确认放行",
            )
        elif open_cnt > 0 and cur_status != "needs_improvement":
            conn.execute(
                "UPDATE requirements SET review_status = 'needs_improvement', updated_at = ? WHERE id = ?",
                (now, req_id),
            )
            self._record_history(
                conn,
                req_id,
                "reviewed",
                actor,
                f"存在 {open_cnt} 项未处理评审问题，状态更新为待优化",
            )

    def _fetch_issue_with_context(self, conn: sqlite3.Connection, issue_id: str) -> sqlite3.Row:
        row = conn.execute(
            """
            SELECT ri.*,
                   d.name AS doc_name,
                   m.name AS module_name,
                   r.code AS req_code,
                   r.title AS req_title,
                   r.review_status AS req_status
            FROM review_issues ri
            LEFT JOIN requirements r ON r.id = ri.requirement_id
            LEFT JOIN documents d ON d.id = COALESCE(NULLIF(ri.document_id, ''), r.document_id)
            LEFT JOIN modules m ON m.id = r.module_id
            WHERE ri.id = ?
            """,
            (issue_id,),
        ).fetchone()
        if row is None:
            raise StoreError("issue_not_found", "评审问题不存在。")
        return row

    def update_issue_state(
        self,
        tenant_id: str,
        project_id: str,
        issue_id: str,
        *,
        state: str,
        resolution_note: str = "",
        actor: str = "",
    ) -> dict[str, Any]:
        if state not in VALID_ISSUE_STATES:
            raise StoreError("invalid_issue_state", "无效的问题状态。")
        now = _utc_now()
        clean_note = str(resolution_note or "").strip()[:500]
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM review_issues WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (issue_id, tenant_id, project_id),
            ).fetchone()
            if row is None:
                raise StoreError("issue_not_found", "评审问题不存在。")
            next_note = "" if state == "open" else (clean_note or str(row["resolution_note"] or ""))
            conn.execute(
                "UPDATE review_issues SET state = ?, resolution_note = ?, updated_at = ? WHERE id = ?",
                (state, next_note, now, issue_id),
            )
            req_id = str(row["requirement_id"] or "")
            if req_id:
                self._sync_requirement_status_from_issues(conn, req_id, now=now, actor=actor)
            updated = self._fetch_issue_with_context(conn, issue_id)
        return self._row_to_issue(updated)

    def apply_issue_suggestion(
        self,
        tenant_id: str,
        project_id: str,
        issue_id: str,
        *,
        requirement_id: str = "",
        target: str = "",
        custom_text: str = "",
        actor: str = "",
    ) -> dict[str, Any]:
        """Apply an issue's AI fix suggestion directly into the target requirement and resolve the issue."""
        now = _utc_now()
        with self._lock, self._connect() as conn:
            issue = conn.execute(
                "SELECT * FROM review_issues WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (issue_id, tenant_id, project_id),
            ).fetchone()
            if issue is None:
                raise StoreError("issue_not_found", "评审问题不存在。")
            target_req_id = str(requirement_id or issue["requirement_id"] or "").strip()
            if not target_req_id:
                raise StoreError("missing_requirement", "该问题未关联具体需求，请先选择目标需求或转为新需求。")
            req = conn.execute(
                "SELECT * FROM requirements WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (target_req_id, tenant_id, project_id),
            ).fetchone()
            if req is None:
                raise StoreError("requirement_not_found", "目标需求不存在。")

            text = str(custom_text or issue["suggestion"] or "").strip()
            if not text:
                raise StoreError("empty_suggestion", "修订内容不能为空。")

            norm_target = str(target or "").strip().lower()
            if norm_target not in ("acceptance_criteria", "description"):
                loc = str(issue["location"] or "").lower()
                norm_target = (
                    "acceptance_criteria"
                    if ("验收" in loc or "acceptance" in loc or "criteria" in loc)
                    else "description"
                )

            if norm_target == "acceptance_criteria":
                cur_ac = _json_loads(req["acceptance_criteria_json"], [])
                if not isinstance(cur_ac, list):
                    cur_ac = []
                new_lines = [
                    _SUGGESTION_LIST_PREFIX_RE.sub("", line).strip()
                    for line in text.splitlines()
                    if line.strip()
                ]
                new_lines = [line for line in new_lines if line]
                if not new_lines:
                    new_lines = [text]
                existing_norm = {str(x).strip() for x in cur_ac}
                for line in new_lines:
                    if line not in existing_norm:
                        cur_ac.append(line)
                        existing_norm.add(line)
                conn.execute(
                    "UPDATE requirements SET acceptance_criteria_json = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(cur_ac, ensure_ascii=False), now, target_req_id),
                )
                target_label = "验收标准"
            else:
                cur_desc = str(req["description"] or "").strip()
                merged_desc = f"{cur_desc}\n\n{text}" if cur_desc else text
                conn.execute(
                    "UPDATE requirements SET description = ?, updated_at = ? WHERE id = ?",
                    (merged_desc, now, target_req_id),
                )
                target_label = "需求描述"

            note = f"已采纳建议并写入{target_label}"
            conn.execute(
                """
                UPDATE review_issues
                SET state = 'resolved', requirement_id = ?, resolution_note = ?, updated_at = ?
                WHERE id = ?
                """,
                (target_req_id, note, now, issue_id),
            )
            self._record_history(
                conn,
                target_req_id,
                "updated",
                actor,
                f"采纳评审建议 {issue['code']}（写入{target_label}）",
                diff={"issueCode": str(issue["code"]), "target": norm_target},
            )
            self._sync_requirement_status_from_issues(conn, target_req_id, now=now, actor=actor)
            updated_issue = self._row_to_issue(self._fetch_issue_with_context(conn, issue_id))

        return {
            "issue": updated_issue,
            "requirement": self.get_requirement(tenant_id, project_id, req_id=target_req_id),
        }

    def list_review_issues(
        self,
        tenant_id: str,
        project_id: str,
        *,
        project_version_id: str | None = None,
        document_id: str | None = None,
        module_id: str | None = None,
        requirement_id: str | None = None,
        scope: str | None = None,
        severity: str | None = None,
        state: str | None = None,
        keyword: str | None = None,
        page: int | None = None,
        page_size: int | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        """List unified document-level and requirement-level review issues with pagination and scoped counts."""
        use_paging = page is not None or page_size is not None
        safe_limit = max(1, min(500, int(limit)))
        base_clauses = [
            "ri.tenant_id = ?",
            "ri.project_id = ?",
            "(r.id IS NULL OR r.archived = 0)",
        ]
        base_params: list[Any] = [tenant_id, project_id]

        if project_version_id and project_version_id.strip():
            pv = project_version_id.strip()
            base_clauses.append(
                "(COALESCE(NULLIF(r.project_version_id, ''), d.project_version_id, '') = ?)"
            )
            base_params.append(pv)
        if document_id and document_id.strip():
            did = document_id.strip()
            base_clauses.append("(COALESCE(NULLIF(ri.document_id, ''), r.document_id, '') = ?)")
            base_params.append(did)
        if module_id and module_id.strip():
            base_clauses.append("r.module_id = ?")
            base_params.append(module_id.strip())
        if requirement_id and requirement_id.strip():
            base_clauses.append("ri.requirement_id = ?")
            base_params.append(requirement_id.strip())
        if scope in ("document", "requirement"):
            base_clauses.append("ri.scope = ?")
            base_params.append(scope)

        base_where = " AND ".join(base_clauses)

        filter_clauses = list(base_clauses)
        filter_params = list(base_params)
        if severity in VALID_ISSUE_SEVERITIES:
            filter_clauses.append("ri.severity = ?")
            filter_params.append(severity)
        if state in VALID_ISSUE_STATES:
            filter_clauses.append("ri.state = ?")
            filter_params.append(state)
        if keyword and keyword.strip():
            kw = f"%{keyword.strip().lower()}%"
            filter_clauses.append(
                "(lower(ri.code) LIKE ? OR lower(ri.title) LIKE ? OR lower(ri.description) LIKE ? "
                "OR lower(COALESCE(d.name, '')) LIKE ? OR lower(COALESCE(ri.location, '')) LIKE ? "
                "OR lower(COALESCE(r.code, '')) LIKE ? OR lower(COALESCE(r.title, '')) LIKE ?)"
            )
            filter_params.extend([kw, kw, kw, kw, kw, kw, kw])

        filter_where = " AND ".join(filter_clauses)

        # Ready-to-approve requirements count in the same project/version/doc/module scope
        ready_clauses = [
            "r.tenant_id = ?",
            "r.project_id = ?",
            "r.archived = 0",
            "r.review_status = 'pending'",
            "NOT EXISTS (SELECT 1 FROM review_issues ri2 WHERE ri2.requirement_id = r.id AND ri2.state = 'open')",
        ]
        ready_params: list[Any] = [tenant_id, project_id]
        if project_version_id and project_version_id.strip():
            ready_clauses.append("r.project_version_id = ?")
            ready_params.append(project_version_id.strip())
        if document_id and document_id.strip():
            ready_clauses.append("r.document_id = ?")
            ready_params.append(document_id.strip())
        if module_id and module_id.strip():
            ready_clauses.append("r.module_id = ?")
            ready_params.append(module_id.strip())
        ready_where = " AND ".join(ready_clauses)

        with self._lock, self._connect() as conn:
            filtered_total = int(
                conn.execute(
                    f"""
                    SELECT COUNT(*) AS cnt
                    FROM review_issues ri
                    LEFT JOIN requirements r ON r.id = ri.requirement_id
                    LEFT JOIN documents d ON d.id = COALESCE(NULLIF(ri.document_id, ''), r.document_id)
                    WHERE {filter_where}
                    """,
                    filter_params,
                ).fetchone()["cnt"]
            )
            if use_paging:
                safe_page_size = max(1, min(200, int(page_size if page_size is not None else 20)))
                total_pages = max(1, (filtered_total + safe_page_size - 1) // safe_page_size)
                safe_page = max(1, min(int(page if page is not None else 1), total_pages))
                offset = (safe_page - 1) * safe_page_size
            else:
                safe_page_size = safe_limit
                total_pages = max(1, (filtered_total + safe_page_size - 1) // safe_page_size)
                safe_page = 1
                offset = 0

            rows = conn.execute(
                f"""
                SELECT ri.*,
                       d.name AS doc_name,
                       m.name AS module_name,
                       r.code AS req_code,
                       r.title AS req_title,
                       r.review_status AS req_status
                FROM review_issues ri
                LEFT JOIN requirements r ON r.id = ri.requirement_id
                LEFT JOIN documents d ON d.id = COALESCE(NULLIF(ri.document_id, ''), r.document_id)
                LEFT JOIN modules m ON m.id = r.module_id
                WHERE {filter_where}
                ORDER BY
                    CASE ri.state WHEN 'open' THEN 0 ELSE 1 END ASC,
                    CASE ri.severity WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END ASC,
                    ri.created_at DESC,
                    ri.rowid DESC
                LIMIT ? OFFSET ?
                """,
                [*filter_params, safe_page_size, offset],
            ).fetchall()

            stat_row = conn.execute(
                f"""
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN ri.state = 'open' THEN 1 ELSE 0 END) AS open_cnt,
                    SUM(CASE WHEN ri.state = 'open' AND ri.severity = 'high' THEN 1 ELSE 0 END) AS high_open_cnt,
                    SUM(CASE WHEN ri.state = 'resolved' THEN 1 ELSE 0 END) AS resolved_cnt,
                    SUM(CASE WHEN ri.state = 'dismissed' THEN 1 ELSE 0 END) AS dismissed_cnt,
                    SUM(CASE WHEN ri.state = 'converted' THEN 1 ELSE 0 END) AS converted_cnt,
                    SUM(CASE WHEN ri.scope = 'document' THEN 1 ELSE 0 END) AS doc_scope_cnt,
                    SUM(CASE WHEN ri.scope = 'requirement' THEN 1 ELSE 0 END) AS req_scope_cnt
                FROM review_issues ri
                LEFT JOIN requirements r ON r.id = ri.requirement_id
                LEFT JOIN documents d ON d.id = COALESCE(NULLIF(ri.document_id, ''), r.document_id)
                WHERE {base_where}
                """,
                base_params,
            ).fetchone()

            ready_count = int(
                conn.execute(
                    f"SELECT COUNT(*) AS cnt FROM requirements r WHERE {ready_where}",
                    ready_params,
                ).fetchone()["cnt"]
            )

        return {
            "items": [self._row_to_issue(r) for r in rows],
            "total": filtered_total,
            "page": safe_page,
            "pageSize": safe_page_size,
            "totalPages": total_pages,
            "stats": {
                "total": int(stat_row["total"] or 0) if stat_row else 0,
                "open": int(stat_row["open_cnt"] or 0) if stat_row else 0,
                "highOpen": int(stat_row["high_open_cnt"] or 0) if stat_row else 0,
                "resolved": int(stat_row["resolved_cnt"] or 0) if stat_row else 0,
                "dismissed": int(stat_row["dismissed_cnt"] or 0) if stat_row else 0,
                "converted": int(stat_row["converted_cnt"] or 0) if stat_row else 0,
                "globalCount": int(stat_row["doc_scope_cnt"] or 0) if stat_row else 0,
                "reqCount": int(stat_row["req_scope_cnt"] or 0) if stat_row else 0,
                "readyToApprove": ready_count,
            },
        }

    def approve_ready_requirements(
        self,
        tenant_id: str,
        project_id: str,
        *,
        project_version_id: str | None = None,
        document_id: str | None = None,
        module_id: str | None = None,
        ids: list[str] | None = None,
        note: str = "",
        actor: str = "",
    ) -> dict[str, Any]:
        """Human sign-off for all pending, unblocked (0 open issues) requirements in scope."""
        clauses = [
            "r.tenant_id = ?",
            "r.project_id = ?",
            "r.archived = 0",
            "r.review_status = 'pending'",
            "NOT EXISTS (SELECT 1 FROM review_issues ri WHERE ri.requirement_id = r.id AND ri.state = 'open')",
        ]
        params: list[Any] = [tenant_id, project_id]
        if project_version_id and project_version_id.strip():
            clauses.append("r.project_version_id = ?")
            params.append(project_version_id.strip())
        if document_id and document_id.strip():
            clauses.append("r.document_id = ?")
            params.append(document_id.strip())
        if module_id and module_id.strip():
            clauses.append("r.module_id = ?")
            params.append(module_id.strip())
        clean_ids = list(dict.fromkeys(str(x).strip() for x in (ids or []) if str(x).strip()))[:200]
        if clean_ids:
            placeholders = ",".join("?" for _ in clean_ids)
            clauses.append(f"r.id IN ({placeholders})")
            params.extend(clean_ids)

        where_sql = " AND ".join(clauses)
        now = _utc_now()
        clean_note = str(note or "").strip()[:500]
        summary = f"放行无阻塞需求为已评审：{clean_note}" if clean_note else "放行无阻塞需求为已评审"
        diff_payload: dict[str, Any] = {"reviewStatus": "approved"}
        if clean_note:
            diff_payload["note"] = clean_note

        approved_ids: list[str] = []
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"SELECT r.id FROM requirements r WHERE {where_sql} LIMIT 200",
                params,
            ).fetchall()
            for r in rows:
                rid = str(r["id"])
                conn.execute(
                    "UPDATE requirements SET review_status = 'approved', updated_at = ? WHERE id = ?",
                    (now, rid),
                )
                self._record_history(conn, rid, "reviewed", actor, summary, diff=diff_payload)
                approved_ids.append(rid)
        return {"affected": len(approved_ids), "ids": approved_ids}

    def convert_issue_to_requirement(
        self,
        tenant_id: str,
        project_id: str,
        issue_id: str,
        *,
        module_id: str | None = None,
        actor: str,
    ) -> dict[str, Any]:
        now = _utc_now()
        with self._lock, self._connect() as conn:
            issue = conn.execute(
                "SELECT * FROM review_issues WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (issue_id, tenant_id, project_id),
            ).fetchone()
            if issue is None:
                raise StoreError("issue_not_found", "评审问题不存在。")
            doc_id = str(issue["document_id"] or "") or None
            pv_id = ""
            pv_name = ""
            if doc_id:
                doc = conn.execute(
                    "SELECT project_version_id, project_version_name FROM documents WHERE id = ?",
                    (doc_id,),
                ).fetchone()
                if doc:
                    pv_id = str(doc["project_version_id"])
                    pv_name = str(doc["project_version_name"])
            resolved_mod_id = module_id
            if not resolved_mod_id and doc_id:
                first_mod = conn.execute(
                    "SELECT id FROM modules WHERE document_id = ? ORDER BY sort_order ASC LIMIT 1",
                    (doc_id,),
                ).fetchone()
                if first_mod:
                    resolved_mod_id = str(first_mod["id"])

            req_id = _new_id("req")
            code = self._next_req_code(conn, tenant_id, project_id)
            sev = str(issue["severity"])
            prio = "P0" if sev == "high" else ("P1" if sev == "medium" else "P2")
            ac_list = [str(issue["suggestion"]).strip()] if str(issue["suggestion"]).strip() else []
            conn.execute(
                """
                INSERT INTO requirements (
                    id, tenant_id, project_id, project_version_id, project_version_name,
                    document_id, module_id, code, title, description,
                    acceptance_criteria_json, priority, review_status, change_tag,
                    owner, source_ref, tags_json, ai_suggestion, archived,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 'new', ?, ?, '["评审转化"]', '', 0, ?, ?)
                """,
                (
                    req_id,
                    tenant_id,
                    project_id,
                    pv_id,
                    pv_name,
                    doc_id,
                    resolved_mod_id,
                    code,
                    str(issue["title"])[:120],
                    str(issue["description"]),
                    json.dumps(ac_list, ensure_ascii=False),
                    prio,
                    str(issue["owner"] or actor),
                    f"来自文档评审问题 {issue['code']}",
                    now,
                    now,
                ),
            )
            self._record_history(
                conn, req_id, "created", actor, f"由评审问题 {issue['code']} 转化创建"
            )
            conn.execute(
                "UPDATE review_issues SET state = 'converted', converted_req_id = ?, updated_at = ? WHERE id = ?",
                (req_id, now, issue_id),
            )
        return {
            "issue": self.update_issue_state(tenant_id, project_id, issue_id, state="converted"),
            "requirement": self.get_requirement(tenant_id, project_id, req_id=req_id),
        }

    def save_requirement_ai_review(
        self,
        tenant_id: str,
        project_id: str,
        req_id: str,
        *,
        conclusion: str,
        summary: str,
        ai_suggestion: str,
        model_name: str,
        checklist: list[dict[str, Any]],
        issues: list[dict[str, Any]],
        actor: str,
    ) -> dict[str, Any]:
        now = _utc_now()
        with self._lock, self._connect() as conn:
            req = conn.execute(
                "SELECT * FROM requirements WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (req_id, tenant_id, project_id),
            ).fetchone()
            if req is None:
                raise StoreError("requirement_not_found", "需求条目不存在。")
            review_id = _new_id("rrev")
            conn.execute(
                """
                INSERT INTO requirement_reviews (
                    id, tenant_id, project_id, requirement_id, conclusion, summary,
                    model_name, checklist_json, reviewer, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    review_id,
                    tenant_id,
                    project_id,
                    req_id,
                    conclusion,
                    summary.strip(),
                    model_name.strip(),
                    json.dumps(checklist, ensure_ascii=False),
                    actor,
                    now,
                ),
            )
            for item in issues[:15]:
                title = str(item.get("title") or "").strip()[:160]
                if not title:
                    continue
                sev = str(item.get("severity") or "medium").lower()
                if sev not in VALID_ISSUE_SEVERITIES:
                    sev = "medium"
                code = self._next_issue_code(conn, tenant_id, project_id, "requirement")
                conn.execute(
                    """
                    INSERT INTO review_issues (
                        id, tenant_id, project_id, scope, document_id, requirement_id, review_id,
                        code, title, location, severity, owner, state, description, suggestion,
                        check_item, converted_req_id, created_at, updated_at
                    ) VALUES (?, ?, ?, 'requirement', ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, '', ?, ?)
                    """,
                    (
                        _new_id("iss"),
                        tenant_id,
                        project_id,
                        req["document_id"],
                        req_id,
                        review_id,
                        code,
                        title,
                        str(item.get("location") or "验收标准")[:80],
                        sev,
                        str(item.get("owner") or req["owner"] or actor)[:60],
                        str(item.get("description") or title),
                        str(item.get("suggestion") or ""),
                        str(item.get("checkItem") or "")[:80],
                        now,
                        now,
                    ),
                )

            # Human-in-the-loop gate: AI never auto-signs off as approved.
            # Issues/non-pass move requirement to needs_improvement; clean AI pass keeps approved or awaits human sign-off (pending).
            has_open_issues = int(
                conn.execute(
                    "SELECT COUNT(*) AS cnt FROM review_issues WHERE requirement_id = ? AND state = 'open'",
                    (req_id,),
                ).fetchone()["cnt"]
            )
            cur_status = str(req["review_status"] or "pending")
            if conclusion != "pass" or has_open_issues > 0:
                next_status = "needs_improvement"
                hist_msg = f"完成 AI 需求评审（发现 {len(issues)} 项问题，待修订）"
            else:
                next_status = "approved" if cur_status == "approved" else "pending"
                hist_msg = "完成 AI 需求评审（初审无阻塞问题，待人工确认）"
            conn.execute(
                """
                UPDATE requirements
                SET review_status = ?, ai_suggestion = ?, updated_at = ?
                WHERE id = ?
                """,
                (next_status, (ai_suggestion or summary).strip()[:1000], now, req_id),
            )
            self._record_history(
                conn,
                req_id,
                "reviewed",
                actor,
                hist_msg,
            )
        return self.get_requirement(tenant_id, project_id, req_id=req_id)

    def save_module_ai_review(
        self,
        tenant_id: str,
        project_id: str,
        *,
        requirement_ids: list[str],
        document_id: str = "",
        module_summary: str = "",
        per_req_results: list[dict[str, Any]],
        issues: list[dict[str, Any]],
        model_name: str,
        actor: str,
    ) -> dict[str, Any]:
        """Persist a module-grouped AI review across multiple requirements with strict human sign-off gate."""
        clean_ids = list(dict.fromkeys(str(x).strip() for x in requirement_ids if str(x).strip()))[:30]
        if not clean_ids:
            raise StoreError("empty_selection", "未提供待评审的需求列表。")
        now = _utc_now()
        results_by_code = {
            str(item.get("reqCode") or "").strip().upper(): item
            for item in per_req_results
            if str(item.get("reqCode") or "").strip()
        }

        issues_by_code: dict[str, list[dict[str, Any]]] = {}
        global_issues: list[dict[str, Any]] = []
        for iss in issues[:40]:
            rc = str(iss.get("reqCode") or "").strip().upper()
            if rc:
                issues_by_code.setdefault(rc, []).append(iss)
            else:
                global_issues.append(iss)

        updated_summaries: list[dict[str, Any]] = []
        total_new_issues = 0
        resolved_doc_id = str(document_id or "").strip()

        with self._lock, self._connect() as conn:
            placeholders = ",".join("?" for _ in clean_ids)
            req_rows = conn.execute(
                f"""
                SELECT * FROM requirements
                WHERE tenant_id = ? AND project_id = ? AND id IN ({placeholders})
                """,
                [tenant_id, project_id, *clean_ids],
            ).fetchall()
            row_map = {str(r["id"]): r for r in req_rows}

            for rid in clean_ids:
                req = row_map.get(rid)
                if req is None:
                    continue
                if not resolved_doc_id and req["document_id"]:
                    resolved_doc_id = str(req["document_id"])
                code_upper = str(req["code"] or "").strip().upper()
                verdict = results_by_code.get(code_upper) or {}
                req_issues = issues_by_code.get(code_upper) or []
                conclusion = str(verdict.get("conclusion") or ("needs_improvement" if req_issues else "pass")).strip().lower()
                if req_issues and conclusion == "pass":
                    conclusion = "needs_improvement"
                summary = str(verdict.get("summary") or module_summary or (
                    "AI 初审未发现阻塞问题，待人工确认。" if conclusion == "pass" else "发现待完善项，请查看评审问题。"
                )).strip()
                ai_sugg = str(verdict.get("aiSuggestion") or "").strip()

                review_id = _new_id("rrev")
                conn.execute(
                    """
                    INSERT INTO requirement_reviews (
                        id, tenant_id, project_id, requirement_id, conclusion, summary,
                        model_name, checklist_json, reviewer, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        review_id,
                        tenant_id,
                        project_id,
                        rid,
                        conclusion,
                        summary,
                        model_name.strip(),
                        "[]",
                        actor,
                        now,
                    ),
                )

                for item in req_issues[:10]:
                    title = str(item.get("title") or "").strip()[:160]
                    if not title:
                        continue
                    sev = str(item.get("severity") or "medium").lower()
                    if sev not in VALID_ISSUE_SEVERITIES:
                        sev = "medium"
                    iss_code = self._next_issue_code(conn, tenant_id, project_id, "requirement")
                    conn.execute(
                        """
                        INSERT INTO review_issues (
                            id, tenant_id, project_id, scope, document_id, requirement_id, review_id,
                            code, title, location, severity, owner, state, description, suggestion,
                            check_item, converted_req_id, resolution_note, created_at, updated_at
                        ) VALUES (?, ?, ?, 'requirement', ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, '', '', ?, ?)
                        """,
                        (
                            _new_id("iss"),
                            tenant_id,
                            project_id,
                            req["document_id"],
                            rid,
                            review_id,
                            iss_code,
                            title,
                            str(item.get("location") or "验收标准")[:80],
                            sev,
                            str(req["owner"] or actor)[:60],
                            str(item.get("description") or title),
                            str(item.get("suggestion") or ""),
                            str(item.get("checkItem") or "")[:80],
                            now,
                            now,
                        ),
                    )
                    total_new_issues += 1

                open_cnt = int(
                    conn.execute(
                        "SELECT COUNT(*) AS cnt FROM review_issues WHERE requirement_id = ? AND state = 'open'",
                        (rid,),
                    ).fetchone()["cnt"]
                )
                cur_status = str(req["review_status"] or "pending")
                if conclusion != "pass" or open_cnt > 0:
                    next_status = "needs_improvement"
                    hist_msg = f"完成模块级 AI 评审（新增 {len(req_issues)} 项问题，待修订）"
                else:
                    next_status = "approved" if cur_status == "approved" else "pending"
                    hist_msg = "完成模块级 AI 评审（初审无阻塞问题，待人工确认）"
                conn.execute(
                    """
                    UPDATE requirements
                    SET review_status = ?, ai_suggestion = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (next_status, (ai_sugg or summary)[:1000], now, rid),
                )
                self._record_history(conn, rid, "reviewed", actor, hist_msg)
                updated_summaries.append(
                    {
                        "id": rid,
                        "code": str(req["code"]),
                        "title": str(req["title"]),
                        "reviewStatus": next_status,
                        "conclusion": conclusion,
                        "summary": summary,
                        "issueCount": open_cnt,
                        "newIssueCount": len(req_issues),
                    }
                )

            # Persist module-wide / cross-requirement issues under document scope (nullable document_id)
            if global_issues:
                for item in global_issues[:10]:
                    title = str(item.get("title") or "").strip()[:160]
                    if not title:
                        continue
                    sev = str(item.get("severity") or "medium").lower()
                    if sev not in VALID_ISSUE_SEVERITIES:
                        sev = "medium"
                    iss_code = self._next_issue_code(conn, tenant_id, project_id, "document")
                    conn.execute(
                        """
                        INSERT INTO review_issues (
                            id, tenant_id, project_id, scope, document_id, requirement_id, review_id,
                            code, title, location, severity, owner, state, description, suggestion,
                            check_item, converted_req_id, resolution_note, created_at, updated_at
                        ) VALUES (?, ?, ?, 'document', ?, NULL, '', ?, ?, ?, ?, ?, 'open', ?, ?, ?, '', '', ?, ?)
                        """,
                        (
                            _new_id("iss"),
                            tenant_id,
                            project_id,
                            resolved_doc_id or None,
                            iss_code,
                            title,
                            str(item.get("location") or "模块全局")[:80],
                            sev,
                            actor[:60],
                            str(item.get("description") or title),
                            str(item.get("suggestion") or ""),
                            str(item.get("checkItem") or "")[:80],
                            now,
                            now,
                        ),
                    )
                    total_new_issues += 1

        return {
            "moduleSummary": module_summary,
            "requirements": updated_summaries,
            "newIssueCount": total_new_issues,
        }

    # ---------- Project Review Dimensions CRUD ----------

    @staticmethod
    def _row_to_review_dimension(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(row["id"]),
            "name": str(row["name"]),
            "description": str(row["description"]),
            "enabled": bool(row["enabled"]),
            "sortOrder": int(row["sort_order"]),
            "isBuiltin": bool(row["is_builtin"]),
            "createdAt": str(row["created_at"]),
            "updatedAt": str(row["updated_at"]),
        }

    def _seed_default_review_dimensions(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        project_id: str,
        *,
        language: str = "zh",
    ) -> None:
        now = _utc_now()
        defaults = (
            DEFAULT_DOC_REVIEW_DIMENSIONS_EN
            if str(language or "").strip().lower() == "en"
            else DEFAULT_DOC_REVIEW_DIMENSIONS_ZH
        )
        for idx, item in enumerate(defaults):
            conn.execute(
                """
                INSERT INTO review_dimensions (
                    id, tenant_id, project_id, name, description,
                    enabled, sort_order, is_builtin, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 1, ?, 1, ?, ?)
                """,
                (
                    _new_id("dim"),
                    tenant_id,
                    project_id,
                    item["name"][:60],
                    item["description"][:300],
                    idx,
                    now,
                    now,
                ),
            )

    def _fetch_review_dimensions(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        project_id: str,
    ) -> list[dict[str, Any]]:
        rows = conn.execute(
            """
            SELECT * FROM review_dimensions
            WHERE tenant_id = ? AND project_id = ?
            ORDER BY sort_order ASC, created_at ASC, id ASC
            """,
            (tenant_id, project_id),
        ).fetchall()
        return [self._row_to_review_dimension(r) for r in rows]

    def list_review_dimensions(
        self,
        tenant_id: str,
        project_id: str,
        *,
        language: str = "zh",
    ) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            items = self._fetch_review_dimensions(conn, tenant_id, project_id)
            if not items:
                self._seed_default_review_dimensions(conn, tenant_id, project_id, language=language)
                items = self._fetch_review_dimensions(conn, tenant_id, project_id)
            return items

    def create_review_dimension(
        self,
        tenant_id: str,
        project_id: str,
        *,
        name: str,
        description: str = "",
        enabled: bool = True,
        language: str = "zh",
    ) -> dict[str, Any]:
        clean_name = str(name or "").strip()[:60]
        if not clean_name:
            raise StoreError("invalid_dimension_name", "评审维度名称不能为空。")
        clean_desc = str(description or "").strip()[:300]
        now = _utc_now()
        with self._lock, self._connect() as conn:
            existing = self._fetch_review_dimensions(conn, tenant_id, project_id)
            if not existing:
                self._seed_default_review_dimensions(conn, tenant_id, project_id, language=language)
                existing = self._fetch_review_dimensions(conn, tenant_id, project_id)
            if len(existing) >= MAX_REVIEW_DIMENSIONS:
                raise StoreError(
                    "too_many_dimensions",
                    f"单个项目最多配置 {MAX_REVIEW_DIMENSIONS} 个评审维度。",
                )
            if any(d["name"].strip().lower() == clean_name.lower() for d in existing):
                raise StoreError("duplicate_dimension_name", f"评审维度「{clean_name}」已存在。")
            next_order = max((int(d["sortOrder"]) for d in existing), default=-1) + 1
            dim_id = _new_id("dim")
            conn.execute(
                """
                INSERT INTO review_dimensions (
                    id, tenant_id, project_id, name, description,
                    enabled, sort_order, is_builtin, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    dim_id,
                    tenant_id,
                    project_id,
                    clean_name,
                    clean_desc,
                    1 if enabled else 0,
                    next_order,
                    now,
                    now,
                ),
            )
            items = self._fetch_review_dimensions(conn, tenant_id, project_id)
            created = next(d for d in items if d["id"] == dim_id)
            return {"dimension": created, "items": items}

    def update_review_dimension(
        self,
        tenant_id: str,
        project_id: str,
        dim_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        enabled: bool | None = None,
        sort_order: int | None = None,
    ) -> dict[str, Any]:
        clean_id = str(dim_id or "").strip()
        if not clean_id:
            raise StoreError("dimension_not_found", "未找到对应的评审维度。")
        now = _utc_now()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM review_dimensions WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (clean_id, tenant_id, project_id),
            ).fetchone()
            if row is None:
                raise StoreError("dimension_not_found", "未找到对应的评审维度。")
            next_name = str(row["name"])
            if name is not None:
                candidate = str(name).strip()[:60]
                if not candidate:
                    raise StoreError("invalid_dimension_name", "评审维度名称不能为空。")
                dup = conn.execute(
                    """
                    SELECT id FROM review_dimensions
                    WHERE tenant_id = ? AND project_id = ? AND lower(name) = lower(?) AND id != ?
                    """,
                    (tenant_id, project_id, candidate, clean_id),
                ).fetchone()
                if dup is not None:
                    raise StoreError("duplicate_dimension_name", f"评审维度「{candidate}」已存在。")
                next_name = candidate
            next_desc = str(row["description"]) if description is None else str(description).strip()[:300]
            next_enabled = int(row["enabled"]) if enabled is None else (1 if enabled else 0)
            next_order = int(row["sort_order"]) if sort_order is None else int(sort_order)
            conn.execute(
                """
                UPDATE review_dimensions
                SET name = ?, description = ?, enabled = ?, sort_order = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND project_id = ?
                """,
                (next_name, next_desc, next_enabled, next_order, now, clean_id, tenant_id, project_id),
            )
            items = self._fetch_review_dimensions(conn, tenant_id, project_id)
            updated = next(d for d in items if d["id"] == clean_id)
            return {"dimension": updated, "items": items}

    def delete_review_dimension(
        self,
        tenant_id: str,
        project_id: str,
        dim_id: str,
    ) -> dict[str, Any]:
        clean_id = str(dim_id or "").strip()
        with self._lock, self._connect() as conn:
            existing = self._fetch_review_dimensions(conn, tenant_id, project_id)
            if not any(d["id"] == clean_id for d in existing):
                raise StoreError("dimension_not_found", "未找到对应的评审维度。")
            if len(existing) <= 1:
                raise StoreError(
                    "cannot_delete_last_dimension",
                    "至少保留 1 个评审维度，如需替换可先新增或恢复默认。",
                )
            conn.execute(
                "DELETE FROM review_dimensions WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (clean_id, tenant_id, project_id),
            )
            items = self._fetch_review_dimensions(conn, tenant_id, project_id)
            return {"deleted": clean_id, "items": items}

    def reset_review_dimensions(
        self,
        tenant_id: str,
        project_id: str,
        *,
        language: str = "zh",
    ) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            conn.execute(
                "DELETE FROM review_dimensions WHERE tenant_id = ? AND project_id = ?",
                (tenant_id, project_id),
            )
            self._seed_default_review_dimensions(conn, tenant_id, project_id, language=language)
            items = self._fetch_review_dimensions(conn, tenant_id, project_id)
            return {"items": items}

    def get_review_concurrency(self, tenant_id: str, project_id: str) -> int:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT concurrency FROM review_dimension_settings
                WHERE tenant_id = ? AND project_id = ?
                """,
                (tenant_id, project_id),
            ).fetchone()
            if row is None:
                return DEFAULT_REVIEW_CONCURRENCY
            try:
                val = int(row["concurrency"])
            except (TypeError, ValueError):
                return DEFAULT_REVIEW_CONCURRENCY
            return max(MIN_REVIEW_CONCURRENCY, min(MAX_REVIEW_CONCURRENCY, val))

    def set_review_concurrency(self, tenant_id: str, project_id: str, concurrency: Any) -> int:
        try:
            if isinstance(concurrency, bool):
                raise ValueError("bool not allowed")
            val = int(concurrency)
        except (TypeError, ValueError) as exc:
            raise StoreError(
                "invalid_concurrency",
                f"默认并发数必须为 {MIN_REVIEW_CONCURRENCY}–{MAX_REVIEW_CONCURRENCY} 的整数。",
            ) from exc
        if val < MIN_REVIEW_CONCURRENCY or val > MAX_REVIEW_CONCURRENCY:
            raise StoreError(
                "invalid_concurrency",
                f"默认并发数必须在 {MIN_REVIEW_CONCURRENCY}–{MAX_REVIEW_CONCURRENCY} 之间。",
            )
        now = _utc_now()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO review_dimension_settings (tenant_id, project_id, concurrency, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (tenant_id, project_id)
                DO UPDATE SET concurrency = excluded.concurrency, updated_at = excluded.updated_at
                """,
                (tenant_id, project_id, val, now),
            )
        return val

    # ---------- PRD-vs-Code Comparison Persistence ----------

    @staticmethod
    def _serialize_req_code_comparison(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(row["id"]),
            "documentId": str(row["document_id"]),
            "mode": str(row["mode"] or "incremental"),
            "fromVersionId": str(row["from_version_id"]),
            "toVersionId": str(row["to_version_id"]),
            "baseProjectVersionId": str(row["base_project_version_id"] or ""),
            "targetProjectVersionId": str(row["target_project_version_id"] or ""),
            "baseProjectVersionName": str(row["base_project_version_name"] or ""),
            "targetProjectVersionName": str(row["target_project_version_name"] or ""),
            "language": str(row["language"] or "zh"),
            "model": str(row["model_name"] or ""),
            "actor": str(row["actor"] or ""),
            "report": _json_loads(row["report_json"], {}),
            "createdAt": str(row["created_at"]),
            "updatedAt": str(row["updated_at"]),
        }

    def save_req_code_comparison(
        self,
        tenant_id: str,
        project_id: str,
        *,
        document_id: str,
        from_version_id: str,
        to_version_id: str,
        base_project_version_id: str = "",
        target_project_version_id: str = "",
        base_project_version_name: str = "",
        target_project_version_name: str = "",
        language: str = "zh",
        model_name: str = "",
        actor: str = "",
        report: dict[str, Any],
        mode: str = "incremental",
    ) -> dict[str, Any]:
        doc_id = str(document_id or "").strip()
        from_id = str(from_version_id or "").strip()
        to_id = str(to_version_id or "").strip()
        base_pv_id = str(base_project_version_id or "").strip()
        target_pv_id = str(target_project_version_id or "").strip()
        clean_mode = "full" if str(mode or "").strip().lower() == "full" else "incremental"
        has_doc_pair = bool(doc_id and from_id and to_id and from_id != to_id)
        has_pv_pair = bool(base_pv_id and target_pv_id and base_pv_id != target_pv_id)
        if clean_mode == "full":
            # 全量对照只认「文档 + 该文档的一个版本」或「一个代码版本」，不需要成对版本。
            if not (doc_id and to_id) and not target_pv_id:
                raise StoreError(
                    "missing_compare_target",
                    "请提供需求文档版本或代码版本以保存全量对照结果。",
                )
        elif not has_doc_pair and not has_pv_pair:
            raise StoreError(
                "missing_compare_target",
                "请提供成对的项目版本或文档修订版本以保存分析结果。",
            )

        now = _utc_now()
        cmp_id = _new_id("cmp")
        report_str = json.dumps(report or {}, ensure_ascii=False)
        clean_lang = "en" if str(language or "").strip().lower() == "en" else "zh"

        with self._lock, self._connect() as conn:
            if doc_id:
                doc_row = conn.execute(
                    "SELECT id FROM documents WHERE id = ? AND tenant_id = ? AND project_id = ?",
                    (doc_id, tenant_id, project_id),
                ).fetchone()
                if not doc_row:
                    raise StoreError("document_not_found", "需求文档不存在或已被删除。")
                check_ver_ids = [vid for vid in dict.fromkeys([from_id, to_id]) if vid]
                if check_ver_ids:
                    placeholders = ",".join("?" for _ in check_ver_ids)
                    ver_rows = conn.execute(
                        f"SELECT id FROM document_versions WHERE document_id = ? AND id IN ({placeholders})",
                        (doc_id, *check_ver_ids),
                    ).fetchall()
                    found_ver_ids = {str(r["id"]) for r in ver_rows}
                    if any(vid not in found_ver_ids for vid in check_ver_ids):
                        raise StoreError("version_not_found", "指定的文档修订版本不存在。")

            conn.execute(
                """
                INSERT INTO req_code_comparisons (
                    id, tenant_id, project_id, document_id, mode,
                    from_version_id, to_version_id,
                    base_project_version_id, target_project_version_id,
                    base_project_version_name, target_project_version_name,
                    language, model_name, actor, report_json,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (
                    tenant_id,
                    project_id,
                    document_id,
                    mode,
                    from_version_id,
                    to_version_id,
                    base_project_version_id,
                    target_project_version_id
                )
                DO UPDATE SET
                    base_project_version_name = excluded.base_project_version_name,
                    target_project_version_name = excluded.target_project_version_name,
                    language = excluded.language,
                    model_name = excluded.model_name,
                    actor = excluded.actor,
                    report_json = excluded.report_json,
                    updated_at = excluded.updated_at
                """,
                (
                    cmp_id,
                    tenant_id,
                    project_id,
                    doc_id,
                    clean_mode,
                    from_id,
                    to_id,
                    base_pv_id,
                    target_pv_id,
                    str(base_project_version_name or "").strip()[:120],
                    str(target_project_version_name or "").strip()[:120],
                    clean_lang,
                    str(model_name or "").strip()[:160],
                    str(actor or "").strip()[:120],
                    report_str,
                    now,
                    now,
                ),
            )
            saved = conn.execute(
                """
                SELECT * FROM req_code_comparisons
                WHERE tenant_id = ? AND project_id = ? AND document_id = ? AND mode = ?
                  AND from_version_id = ? AND to_version_id = ?
                  AND base_project_version_id = ? AND target_project_version_id = ?
                """,
                (tenant_id, project_id, doc_id, clean_mode, from_id, to_id, base_pv_id, target_pv_id),
            ).fetchone()
            assert saved is not None
            return self._serialize_req_code_comparison(saved)

    def get_req_code_comparison(
        self,
        tenant_id: str,
        project_id: str,
        *,
        document_id: str = "",
        from_version_id: str = "",
        to_version_id: str = "",
        base_project_version_id: str = "",
        target_project_version_id: str = "",
        latest: bool = False,
        mode: str = "incremental",
    ) -> dict[str, Any] | None:
        doc_id = str(document_id or "").strip()
        from_id = str(from_version_id or "").strip()
        to_id = str(to_version_id or "").strip()
        base_pv_id = str(base_project_version_id or "").strip()
        target_pv_id = str(target_project_version_id or "").strip()
        clean_mode = "full" if str(mode or "").strip().lower() == "full" else "incremental"

        with self._lock, self._connect() as conn:
            if latest and not doc_id and not base_pv_id and not target_pv_id:
                row = conn.execute(
                    """
                    SELECT * FROM req_code_comparisons
                    WHERE tenant_id = ? AND project_id = ?
                    ORDER BY updated_at DESC
                    LIMIT 1
                    """,
                    (tenant_id, project_id),
                ).fetchone()
                return self._serialize_req_code_comparison(row) if row else None

            has_doc_pair = bool(doc_id and from_id and to_id and from_id != to_id)
            has_pv_pair = bool(base_pv_id and target_pv_id and base_pv_id != target_pv_id)
            if clean_mode == "full":
                if not (doc_id and to_id) and not target_pv_id:
                    return None
            elif not has_doc_pair and not has_pv_pair:
                return None

            row = conn.execute(
                """
                SELECT * FROM req_code_comparisons
                WHERE tenant_id = ? AND project_id = ? AND document_id = ? AND mode = ?
                  AND from_version_id = ? AND to_version_id = ?
                  AND base_project_version_id = ? AND target_project_version_id = ?
                """,
                (tenant_id, project_id, doc_id, clean_mode, from_id, to_id, base_pv_id, target_pv_id),
            ).fetchone()
            if row is None and clean_mode == "incremental" and has_doc_pair:
                # 增量模式在带有效代码版本对时会联合核对代码变更，不同代码版本对的结果不能混用：
                # - 查询带项目版本对时，仅兜底回捞缺陷期间落库的无版本对存量记录（'' / ''），
                #   绝不跨代码版本对串读另一组版本的报告；
                # - 查询不带项目版本对（如恢复态空选择器）时，按同一文档修订对回捞最新一条。
                if base_pv_id or target_pv_id:
                    row = conn.execute(
                        """
                        SELECT * FROM req_code_comparisons
                        WHERE tenant_id = ? AND project_id = ? AND document_id = ? AND mode = ?
                          AND from_version_id = ? AND to_version_id = ?
                          AND base_project_version_id = '' AND target_project_version_id = ''
                        ORDER BY updated_at DESC
                        LIMIT 1
                        """,
                        (tenant_id, project_id, doc_id, clean_mode, from_id, to_id),
                    ).fetchone()
                else:
                    row = conn.execute(
                        """
                        SELECT * FROM req_code_comparisons
                        WHERE tenant_id = ? AND project_id = ? AND document_id = ? AND mode = ?
                          AND from_version_id = ? AND to_version_id = ?
                        ORDER BY updated_at DESC
                        LIMIT 1
                        """,
                        (tenant_id, project_id, doc_id, clean_mode, from_id, to_id),
                    ).fetchone()
            return self._serialize_req_code_comparison(row) if row else None

    def list_req_code_comparisons(
        self,
        tenant_id: str,
        project_id: str,
        *,
        document_id: str = "",
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit or 20), 100))
        doc_id = str(document_id or "").strip()
        with self._lock, self._connect() as conn:
            if doc_id:
                rows = conn.execute(
                    """
                    SELECT * FROM req_code_comparisons
                    WHERE tenant_id = ? AND project_id = ? AND document_id = ?
                    ORDER BY updated_at DESC
                    LIMIT ?
                    """,
                    (tenant_id, project_id, doc_id, safe_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM req_code_comparisons
                    WHERE tenant_id = ? AND project_id = ?
                    ORDER BY updated_at DESC
                    LIMIT ?
                    """,
                    (tenant_id, project_id, safe_limit),
                ).fetchall()
            return [self._serialize_req_code_comparison(r) for r in rows]

    # ---------- AI doc diff analysis (需求变更页签 · AI 差异分析, WHTEST-1199) ----------

    @staticmethod
    def _serialize_doc_diff_analysis(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(row["id"]),
            "documentId": str(row["document_id"]),
            "fromVersionId": str(row["from_version_id"]),
            "toVersionId": str(row["to_version_id"]),
            "language": str(row["language"] or "zh"),
            "model": str(row["model_name"] or ""),
            "actor": str(row["actor"] or ""),
            "text": str(row["analysis_text"] or ""),
            "createdAt": str(row["created_at"]),
            "updatedAt": str(row["updated_at"]),
        }

    def save_doc_diff_analysis(
        self,
        tenant_id: str,
        project_id: str,
        *,
        document_id: str,
        from_version_id: str,
        to_version_id: str,
        language: str = "zh",
        model_name: str = "",
        actor: str = "",
        analysis_text: str,
    ) -> dict[str, Any]:
        """Upsert the latest AI diff analysis for one document × revision pair (team-shared)."""
        doc_id = str(document_id or "").strip()
        from_id = str(from_version_id or "").strip()
        to_id = str(to_version_id or "").strip()
        if not doc_id:
            raise StoreError("missing_document", "请选择需要分析的需求文档。")
        if not from_id or not to_id:
            raise StoreError("missing_version_pair", "请提供起始稿与目标稿两个修订版本。")
        if from_id == to_id:
            raise StoreError("same_version", "起始稿与目标稿不能是同一版。")
        text = str(analysis_text or "").strip()
        if not text:
            raise StoreError("missing_analysis", "缺少有效的 AI 差异分析内容。")

        now = _utc_now()
        analysis_id = _new_id("dda")
        clean_lang = "en" if str(language or "").strip().lower() == "en" else "zh"

        with self._lock, self._connect() as conn:
            doc_row = conn.execute(
                "SELECT id FROM documents WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (doc_id, tenant_id, project_id),
            ).fetchone()
            if not doc_row:
                raise StoreError("document_not_found", "需求文档不存在或已被删除。")
            ver_rows = conn.execute(
                """
                SELECT id FROM document_versions
                WHERE document_id = ? AND id IN (?, ?)
                """,
                (doc_id, from_id, to_id),
            ).fetchall()
            found_ver_ids = {str(r["id"]) for r in ver_rows}
            if from_id not in found_ver_ids or to_id not in found_ver_ids:
                raise StoreError("version_not_found", "指定的文档修订版本不存在。")

            conn.execute(
                """
                INSERT INTO doc_diff_analyses (
                    id, tenant_id, project_id, document_id,
                    from_version_id, to_version_id,
                    language, model_name, actor, analysis_text,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (tenant_id, project_id, document_id, from_version_id, to_version_id)
                DO UPDATE SET
                    language = excluded.language,
                    model_name = excluded.model_name,
                    actor = excluded.actor,
                    analysis_text = excluded.analysis_text,
                    updated_at = excluded.updated_at
                """,
                (
                    analysis_id,
                    tenant_id,
                    project_id,
                    doc_id,
                    from_id,
                    to_id,
                    clean_lang,
                    str(model_name or "").strip()[:160],
                    str(actor or "").strip()[:120],
                    text,
                    now,
                    now,
                ),
            )
            saved = conn.execute(
                """
                SELECT * FROM doc_diff_analyses
                WHERE tenant_id = ? AND project_id = ? AND document_id = ?
                  AND from_version_id = ? AND to_version_id = ?
                """,
                (tenant_id, project_id, doc_id, from_id, to_id),
            ).fetchone()
            assert saved is not None
            return self._serialize_doc_diff_analysis(saved)

    def get_doc_diff_analysis(
        self,
        tenant_id: str,
        project_id: str,
        *,
        document_id: str,
        from_version_id: str,
        to_version_id: str,
    ) -> dict[str, Any] | None:
        doc_id = str(document_id or "").strip()
        from_id = str(from_version_id or "").strip()
        to_id = str(to_version_id or "").strip()
        if not doc_id or not from_id or not to_id or from_id == to_id:
            return None
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM doc_diff_analyses
                WHERE tenant_id = ? AND project_id = ? AND document_id = ?
                  AND from_version_id = ? AND to_version_id = ?
                """,
                (tenant_id, project_id, doc_id, from_id, to_id),
            ).fetchone()
            return self._serialize_doc_diff_analysis(row) if row else None

    # ---------- Single-commit impact analysis (变更对照 · 代码变更 · 提交记录) ----------

    @staticmethod
    def _serialize_commit_impact(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(row["id"]),
            "repositoryKey": str(row["repository_key"]),
            "commitSha": str(row["commit_sha"]),
            "shortSha": str(row["commit_sha"])[:7],
            "baseProjectVersionId": str(row["base_project_version_id"]),
            "targetProjectVersionId": str(row["target_project_version_id"]),
            "language": str(row["language"] or "zh"),
            "docSetFingerprint": str(row["doc_set_fingerprint"] or ""),
            "promptVersion": str(row["prompt_version"] or ""),
            "subject": _json_loads(row["subject_json"], {}),
            "basis": _json_loads(row["basis_json"], {}),
            "content": str(row["content"] or ""),
            "model": str(row["model_name"] or ""),
            "actor": str(row["actor"] or ""),
            "createdAt": str(row["created_at"]),
            "updatedAt": str(row["updated_at"]),
        }

    def get_commit_impact_analysis(
        self,
        tenant_id: str,
        project_id: str,
        *,
        repository_key: str,
        commit_sha: str,
        base_project_version_id: str,
        target_project_version_id: str,
        language: str,
    ) -> dict[str, Any] | None:
        """取一条提交影响分析。缓存键与过期口径见 commit_impact.py；查不到返回 None（跨租户 / 跨项目同样查不到）。"""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM commit_impact_analyses
                WHERE tenant_id = ? AND project_id = ? AND repository_key = ? AND commit_sha = ?
                  AND base_project_version_id = ? AND target_project_version_id = ? AND language = ?
                """,
                (
                    tenant_id,
                    project_id,
                    str(repository_key or "").strip(),
                    str(commit_sha or "").strip().lower(),
                    str(base_project_version_id or "").strip(),
                    str(target_project_version_id or "").strip(),
                    "en" if str(language or "").strip().lower() == "en" else "zh",
                ),
            ).fetchone()
            return self._serialize_commit_impact(row) if row else None

    def save_commit_impact_analysis(
        self,
        tenant_id: str,
        project_id: str,
        *,
        repository_key: str,
        commit_sha: str,
        base_project_version_id: str,
        target_project_version_id: str,
        language: str,
        doc_set_fingerprint: str,
        prompt_version: str,
        subject: dict[str, Any],
        basis: dict[str, Any],
        content: str,
        model_name: str = "",
        actor: str = "",
    ) -> dict[str, Any]:
        """落库一条提交影响分析：同一个键只保留一行，重新分析整行覆盖（id 保持首次写入的值）。

        每个项目只保留最近 COMMIT_IMPACT_MAX_PER_PROJECT 条：写入后在互斥区内淘汰更早的行，缓存不随点击次数无限增长。
        """
        repo_key = str(repository_key or "").strip()
        sha = str(commit_sha or "").strip().lower()
        text = str(content or "").strip()
        if not repo_key or not sha or not text:
            raise StoreError("invalid_request", "提交影响分析缺少仓库、提交或正文。")

        now = _utc_now()
        clean_lang = "en" if str(language or "").strip().lower() == "en" else "zh"
        key = (
            tenant_id,
            project_id,
            repo_key,
            sha,
            str(base_project_version_id or "").strip(),
            str(target_project_version_id or "").strip(),
            clean_lang,
        )
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO commit_impact_analyses (
                    id, tenant_id, project_id, repository_key, commit_sha,
                    base_project_version_id, target_project_version_id, language,
                    doc_set_fingerprint, prompt_version, subject_json, basis_json, content,
                    model_name, actor, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (
                    tenant_id, project_id, repository_key, commit_sha,
                    base_project_version_id, target_project_version_id, language
                )
                DO UPDATE SET
                    doc_set_fingerprint = excluded.doc_set_fingerprint,
                    prompt_version = excluded.prompt_version,
                    subject_json = excluded.subject_json,
                    basis_json = excluded.basis_json,
                    content = excluded.content,
                    model_name = excluded.model_name,
                    actor = excluded.actor,
                    updated_at = excluded.updated_at
                """,
                (
                    _new_id("cia"),
                    *key,
                    str(doc_set_fingerprint or "").strip()[:64],
                    str(prompt_version or "").strip()[:60],
                    json.dumps(subject if isinstance(subject, dict) else {}, ensure_ascii=False),
                    json.dumps(basis if isinstance(basis, dict) else {}, ensure_ascii=False),
                    text,
                    str(model_name or "").strip()[:160],
                    str(actor or "").strip()[:120],
                    now,
                    now,
                ),
            )
            conn.execute(
                """
                DELETE FROM commit_impact_analyses
                WHERE tenant_id = ? AND project_id = ?
                  AND id NOT IN (
                      SELECT id FROM commit_impact_analyses
                      WHERE tenant_id = ? AND project_id = ?
                      ORDER BY updated_at DESC, rowid DESC
                      LIMIT ?
                  )
                """,
                (tenant_id, project_id, tenant_id, project_id, COMMIT_IMPACT_MAX_PER_PROJECT),
            )
            saved = conn.execute(
                """
                SELECT * FROM commit_impact_analyses
                WHERE tenant_id = ? AND project_id = ? AND repository_key = ? AND commit_sha = ?
                  AND base_project_version_id = ? AND target_project_version_id = ? AND language = ?
                """,
                key,
            ).fetchone()
            assert saved is not None
            return self._serialize_commit_impact(saved)

    # ---------- Overview summary (for project.overview.card) ----------

    def get_overview(
        self,
        tenant_id: str,
        project_id: str,
        *,
        project_version_id: str | None = None,
    ) -> dict[str, Any]:
        docs = self.list_documents(tenant_id, project_id, project_version_id=project_version_id)
        req_page = self.list_requirements(
            tenant_id, project_id, project_version_id=project_version_id, page=1, page_size=1
        )
        # WHTEST-1198: 人工确认流程移除后，AI 评审完成即已评审；遗留的待确认/已退回也按已评审统计。
        approved_docs = sum(1 for d in docs if d["reviewStatus"] in DOC_REVIEWED_STATUSES)
        doc_review_rate = round(approved_docs * 100 / len(docs)) if docs else 0
        module_total = sum(int(d["moduleCount"]) for d in docs)
        # 概览卡的评审问题指标：同版本范围内的聚合计数（pageSize=1 只取统计，不把问题列表读进内存）
        issue_page = self.list_review_issues(
            tenant_id,
            project_id,
            project_version_id=project_version_id,
            page=1,
            page_size=1,
        )
        return {
            "projectId": project_id,
            "projectVersionId": project_version_id or "",
            "documentCount": len(docs),
            "approvedDocCount": approved_docs,
            "docReviewRate": doc_review_rate,
            "moduleCount": module_total,
            "requirements": req_page["stats"],
            "issues": issue_page["stats"],
            "recentDocuments": [
                {
                    "id": d["id"],
                    "name": d["name"],
                    "docType": d["docType"],
                    "currentVersion": d["currentVersion"],
                    "projectVersionName": d["projectVersionName"],
                    "reviewStatus": d["reviewStatus"],
                    "requirementCount": d["requirementCount"],
                    "updatedAt": d["updatedAt"],
                }
                for d in docs[:4]
            ],
        }

    def module_counts(self, tenant_id: str, project_ids: Sequence[str]) -> dict[str, int]:
        """Per-project count of live modules for a batch of projects (worker action ``overview/counts``).

        Same number as ``get_overview()["moduleCount"]`` — every document of the project over all
        project versions, modules with ``deleted = 0`` — from one aggregate query, instead of
        assembling each project's document list. A project without documents answers ``0``.
        """
        counts = {project_id: 0 for project_id in project_ids}
        if not counts:
            return counts
        placeholders = ",".join("?" * len(counts))
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT d.project_id AS project_id, COUNT(m.id) AS module_count "
                "FROM documents d "
                "LEFT JOIN modules m ON m.document_id = d.id AND m.deleted = 0 "
                f"WHERE d.tenant_id = ? AND d.project_id IN ({placeholders}) "
                "GROUP BY d.project_id",
                [tenant_id, *counts],
            ).fetchall()
        for row in rows:
            counts[str(row["project_id"])] = int(row["module_count"] or 0)
        return counts

    # ---------- project-overview metrics (docs/前端插件契约.md §9) ----------

    def quality_metrics(
        self,
        tenant_id: str,
        project_id: str,
        *,
        project_version_id: str | None = None,
    ) -> dict[str, Any]:
        """Raw counts behind the project-overview metrics (worker action ``overview/metric``).

        - ``total`` / ``byStatus`` / ``byPriority``: active (``archived = 0``) requirement points and their
          two breakdowns — the same numbers as ``list_requirements().stats``.
        - ``changeTags``: requirement points that still carry a revision mark (``new`` / ``modified`` on
          active rows, ``deleted`` on archived ones): the badges the requirements list shows. They are
          also the numerator of the change-rate metric (《质量指标》§6, per-version scope).
        - ``totalAllVersions``: active requirement points across ALL project versions — the change
          rate\'s denominator stays all-versions even when a version scope narrows the numerator.
        - ``issues``: review-issue counts by state (the stats of ``list_review_issues``, same scope as its
          page).

        "Changed" means the requirement point\'s own revision mark (manual edits, AI split, archive, and
        the blanket ``modified`` an uploaded document revision puts on its points). The requirement
        history table is not consulted here: only the revision-mark metrics used it, and those are
        gone with the catalog slim-down.
        """

        def scope_sql(alias: str) -> tuple[str, list[Any]]:
            clause = f"{alias}tenant_id = ? AND {alias}project_id = ?"
            bound: list[Any] = [tenant_id, project_id]
            if project_version_id:
                clause += f" AND {alias}project_version_id = ?"
                bound.append(project_version_id)
            return clause, bound

        by_status = {status: 0 for status in VALID_REQ_STATUSES}
        by_priority = {prio: 0 for prio in VALID_PRIORITIES}
        tags = {"new": 0, "modified": 0, "deleted": 0}
        total = 0
        archived = 0
        requirement_scope, requirement_params = scope_sql("")
        with self._lock, self._connect() as conn:
            groups = conn.execute(
                "SELECT archived, review_status, priority, change_tag, COUNT(*) AS cnt FROM requirements "
                f"WHERE {requirement_scope} GROUP BY archived, review_status, priority, change_tag",
                requirement_params,
            ).fetchall()
            total_all = int(
                conn.execute(
                    "SELECT COUNT(*) AS cnt FROM requirements "
                    "WHERE tenant_id = ? AND project_id = ? AND archived = 0",
                    (tenant_id, project_id),
                ).fetchone()["cnt"]
            )
        for row in groups:
            count = int(row["cnt"] or 0)
            tag = str(row["change_tag"] or "")
            if int(row["archived"] or 0):
                archived += count
                if tag == "deleted":
                    tags["deleted"] += count
                continue
            total += count
            if str(row["review_status"]) in by_status:
                by_status[str(row["review_status"])] += count
            if str(row["priority"]) in by_priority:
                by_priority[str(row["priority"])] += count
            if tag in ("new", "modified"):
                tags[tag] += count
        return {
            "total": total,
            "archived": archived,
            "byStatus": by_status,
            "byPriority": by_priority,
            "changeTags": tags,
            "totalAllVersions": total_all,
            "issues": self.list_review_issues(
                tenant_id, project_id, project_version_id=project_version_id, page=1, page_size=1
            )["stats"],
        }

    def requirement_version_counts(self, tenant_id: str, project_id: str) -> dict[str, int]:
        """Active requirement points per project version (source of the per-version series metric).

        Versions absent from the host-supplied list (deleted, or beyond the injected cap) keep their
        own key here; the worker buckets the leftovers into a trailing point instead of dropping the
        requirements, so the series still adds up to ``quality_metrics()["total"]``.
        """
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT project_version_id, COUNT(*) AS cnt FROM requirements "
                "WHERE tenant_id = ? AND project_id = ? AND archived = 0 "
                "GROUP BY project_version_id",
                (tenant_id, project_id),
            ).fetchall()
        return {str(row["project_version_id"] or ""): int(row["cnt"] or 0) for row in rows}

    # ---------- AI split jobs (WHTEST-1179) ----------

    def now_iso(self) -> str:
        """Current time in the very format ``ai_split_jobs.updated_at`` is written with.

        The page only ever compares the two (never its own clock) to tell a split that is still
        running in another page from one that was interrupted (WHTEST-1247), so both must come from
        one clock in one format.
        """
        return _utc_now()

    @staticmethod
    def _page_run_view(row: sqlite3.Row) -> dict[str, Any]:
        progress: Any = None
        raw = str(row["progress_json"] or "")
        if raw:
            try:
                progress = json.loads(raw)
            except json.JSONDecodeError:
                progress = None
        return {
            "id": row["id"],
            "kind": row["kind"],
            "runKey": row["run_key"],
            "status": row["status"],
            "progress": progress,
            "startedAt": row["started_at"],
            "updatedAt": row["updated_at"],
        }

    def save_page_run(
        self,
        tenant_id: str,
        project_id: str,
        owner_id: str,
        *,
        kind: str,
        run_key: str,
        progress: dict[str, Any] | None = None,
        status: str = "running",
    ) -> dict[str, Any]:
        """Upsert one in-page AI run row for the caller (review / compare, WHTEST-1256 / 1260).

        The run used to live only in the page iframe's in-memory state: leaving the requirements
        page destroyed the iframe and a running review or compare simply vanished — the progress
        display reset and a still-running review showed as "unreviewed" again (WHTEST-1274).
        Persisting the run's heartbeat lets the page restore the in-progress display after
        navigation. Rows are strictly per owner — a run is only ever visible to the user who
        started it.

        Only "running" is ever persisted by the page heartbeat: finishing or failing the run deletes
        the row (terminal facts live in document_reviews and the compare report), so a row past the
        lease is by definition an orphan of a page that went away. Oversized progress is never
        stored; the row is kept for status accounting only.

        ``status``（t-1135）：对话侧工具收尾把转交占位（review_job）回写终态——done / failed /
        cancelled + 结果引用（评审报告 id / 条数摘要）或可读错误。终态行一旦落定，随后的
        running 心跳**不得复活**它（发起页与工具收尾存在至多一个心跳周期的竞态窗口：心跳
        静默保留原行并原样返回，读到终态的一方照常收敛）。归属校验照旧：键含 owner_id，
        写不进别人的行；终态行不是存活行，不影响判活与孤儿清理口径。
        """
        clean_kind = str(kind or "").strip()
        if clean_kind not in PAGE_RUN_KINDS:
            raise StoreError("invalid_request", "无效的运行类型。")
        clean_status = str(status or "").strip() or "running"
        if clean_status not in PAGE_RUN_STATUSES:
            raise StoreError("invalid_request", "无效的运行状态。")
        clean_key = str(run_key or "").strip()
        if not clean_key:
            raise StoreError("invalid_request", "缺少运行标识。")
        clean_owner = str(owner_id or "").strip() or "admin"
        progress_str = ""
        if progress is not None:
            progress_str = json.dumps(progress, ensure_ascii=False)
            if len(progress_str.encode("utf-8")) > PAGE_RUN_MAX_PROGRESS_BYTES:
                # 超大进度不落库（恢复预算有限）：保留行做状态记账，响应里 progress 为空。
                progress_str = ""
        now = _utc_now()
        with self._lock, self._connect() as conn:
            existing = conn.execute(
                """
                SELECT * FROM ai_page_runs
                WHERE tenant_id = ? AND project_id = ? AND owner_id = ? AND kind = ? AND run_key = ?
                """,
                (tenant_id, project_id, clean_owner, clean_kind, clean_key),
            ).fetchone()
            # 终态行不被 running 心跳复活（t-1135）：发起页与工具收尾之间存在至多一个心跳
            # 周期的竞态，这里在存储层收口——读到终态的一方照常收敛，心跳静默保留原行。
            if (
                existing is not None
                and clean_status == "running"
                and str(existing["status"]) in PAGE_RUN_TERMINAL_STATUSES
            ):
                return self._page_run_view(existing)
            # UPDATE 分支合并 progress（不再整列覆盖）：页面回写的 handoffId 不被下一次续租冲掉
            final_progress_str = _merge_page_run_progress(existing, progress, progress_str)
            conn.execute(
                """
                INSERT INTO ai_page_runs (
                    id, tenant_id, project_id, owner_id, kind, run_key,
                    status, progress_json, started_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (tenant_id, project_id, owner_id, kind, run_key) DO UPDATE SET
                    status = excluded.status,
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
                    clean_status,
                    progress_str,
                    now,
                    now,
                    final_progress_str,
                ),
            )
            # 每个发起人每类只保留最新 N 条：孤儿行由页面按租期判定后删除，这里兜底有界。
            conn.execute(
                """
                DELETE FROM ai_page_runs
                WHERE tenant_id = ? AND project_id = ? AND owner_id = ? AND kind = ?
                  AND id NOT IN (
                      SELECT id FROM ai_page_runs
                      WHERE tenant_id = ? AND project_id = ? AND owner_id = ? AND kind = ?
                      ORDER BY updated_at DESC, rowid DESC
                      LIMIT ?
                  )
                """,
                (
                    tenant_id,
                    project_id,
                    clean_owner,
                    clean_kind,
                    tenant_id,
                    project_id,
                    clean_owner,
                    clean_kind,
                    PAGE_RUN_MAX_PER_OWNER,
                ),
            )
            row = conn.execute(
                """
                SELECT * FROM ai_page_runs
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
        """原子占位（WHTEST-1402）：同一把锁里完成「查存活 → 有则拒绝、无则占位」。

        「先查询后写入」在查询与写入之间留有竞态窗口：同范围的两个请求可能都查到空、
        都写入、都开跑（拆解跑两遍、占位互相续租）。这里把判定收进单一锁区间：
        - 同范围已有存活行（running 且租期内）→ 返回 ``busy=True`` 与该行原貌，
          **不续租、不覆盖、不删行**——那行属于对方的进行中展示，动它等于破坏对方页面；
        - 无行 → 新建占位（``created=True``）；
        - 有行但已过期（孤儿）→ 视同可接管：重置 ``started_at`` 重新占位，
          与「无人审批时占位按租期自然过期，不会永久挡住后续发起」的口径一致。

        ``adopt_handoff=True``（对话侧拆解工具首触）：存活行 progress 里带 ``handoffPending`` 时，
        那行是页面转交拆解时留给本工具接管的占位——同一锁区间内原子认领：刷新 ``started_at`` /
        ``updated_at``、progress 按 ``{**existing, **incoming}`` 合并并删除 ``handoffPending``
        标记，返回 ``created=True``。认领清标记与判活在同一锁区间完成：并发的第二个 acquire
        因标记已清自然 busy，双开保护不降级。没有标记的存活行维持上面的 busy 语义一字不动。
        终态行（t-1135）不是存活行：走下面的 UPSERT 分支视同重新发起——重置 ``started_at``
        并剥掉上一轮的 result / error / finishedAt 终态键，done 行不会被误认领成转交占位。

        原子性以插件进程内 ``self._lock`` 为界（bundled 插件在服务端进程内运行，
        所有 page-run 读写都经同一把锁），跨进程写入不在本方法承诺范围内。
        """
        clean_kind = str(kind or "").strip()
        if clean_kind not in PAGE_RUN_KINDS:
            raise StoreError("invalid_request", "无效的运行类型。")
        clean_key = str(run_key or "").strip()
        if not clean_key:
            raise StoreError("invalid_request", "缺少运行标识。")
        clean_owner = str(owner_id or "").strip() or "admin"
        progress_str = ""
        if progress is not None:
            progress_str = json.dumps(progress, ensure_ascii=False)
            if len(progress_str.encode("utf-8")) > PAGE_RUN_MAX_PROGRESS_BYTES:
                progress_str = ""
        now = _utc_now()
        with self._lock, self._connect() as conn:
            existing = conn.execute(
                """
                SELECT * FROM ai_page_runs
                WHERE tenant_id = ? AND project_id = ? AND owner_id = ? AND kind = ? AND run_key = ?
                """,
                (tenant_id, project_id, clean_owner, clean_kind, clean_key),
            ).fetchone()
            if existing is not None and _page_run_row_is_live(existing, now):
                # 页面转交占位（handoffPending）：等对话侧工具首触 acquire 认领。认领、清标记
                # 与判活在同一锁区间完成，并发的第二个 acquire 因标记已清自然 busy（双开保护不降级）。
                existing_progress: Any = None
                raw_existing_progress = str(existing["progress_json"] or "")
                if raw_existing_progress:
                    try:
                        existing_progress = json.loads(raw_existing_progress)
                    except json.JSONDecodeError:
                        existing_progress = None
                if (
                    adopt_handoff
                    and isinstance(existing_progress, dict)
                    and existing_progress.get("handoffPending")
                ):
                    merged_progress = {**existing_progress, **(progress or {})}
                    merged_progress.pop("handoffPending", None)
                    merged_str = json.dumps(merged_progress, ensure_ascii=False)
                    if len(merged_str.encode("utf-8")) > PAGE_RUN_MAX_PROGRESS_BYTES:
                        merged_str = ""
                    conn.execute(
                        """
                        UPDATE ai_page_runs
                        SET status = 'running', progress_json = ?, started_at = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (merged_str, now, now, existing["id"]),
                    )
                    claimed = conn.execute(
                        """
                        SELECT * FROM ai_page_runs
                        WHERE tenant_id = ? AND project_id = ? AND owner_id = ? AND kind = ? AND run_key = ?
                        """,
                        (tenant_id, project_id, clean_owner, clean_kind, clean_key),
                    ).fetchone()
                    assert claimed is not None
                    return {"created": True, "busy": False, "run": self._page_run_view(claimed)}
                return {"created": False, "busy": True, "run": self._page_run_view(existing)}
            # UPSERT 分支同样合并 progress：孤儿行接管时保留其转交映射等既有字段；
            # 终态行被新一轮接管时剥掉上一轮的 result / error / finishedAt（t-1135）。
            existing_terminal = existing is not None and str(existing["status"]) in PAGE_RUN_TERMINAL_STATUSES
            final_progress_str = _merge_page_run_progress(
                existing, progress, progress_str, drop_terminal_keys=existing_terminal
            )
            conn.execute(
                """
                INSERT INTO ai_page_runs (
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
            # 与 save_page_run 同款有界兜底：每发起人每类只保留最新 N 条。
            conn.execute(
                """
                DELETE FROM ai_page_runs
                WHERE tenant_id = ? AND project_id = ? AND owner_id = ? AND kind = ?
                  AND id NOT IN (
                      SELECT id FROM ai_page_runs
                      WHERE tenant_id = ? AND project_id = ? AND owner_id = ? AND kind = ?
                      ORDER BY updated_at DESC, rowid DESC
                      LIMIT ?
                  )
                """,
                (
                    tenant_id,
                    project_id,
                    clean_owner,
                    clean_kind,
                    tenant_id,
                    project_id,
                    clean_owner,
                    clean_kind,
                    PAGE_RUN_MAX_PER_OWNER,
                ),
            )
            row = conn.execute(
                """
                SELECT * FROM ai_page_runs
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
        with self._lock, self._connect() as conn:
            # 孤儿自愈先于读取（t-1112）：残骸行在读出的列表里消失，徽标 / 预检立即按无任务处理。
            self._sweep_orphan_split_runs(conn, tenant_id, project_id, clean_owner)
            rows = conn.execute(
                f"""
                SELECT * FROM ai_page_runs
                WHERE {where}
                ORDER BY updated_at DESC, rowid DESC
                LIMIT ?
                """,
                (*params, max(1, min(int(limit or 50), 200))),
            ).fetchall()
        return [self._page_run_view(row) for row in rows]

    def _sweep_orphan_split_runs(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        project_id: str,
        owner_id: str,
    ) -> None:
        """拆解占位孤儿自愈（t-1112）：读 page-runs 时顺手删掉本发起人的非存活 split_job 行。

        「AI 拆解中」的唯一事实源是 kind=split_job 的占位行：发起工具收尾（成功 / 失败 /
        被取消）删行；删行失败、进程死亡或服务重启都会留下残行。残行与所有读取方共用同一
        判活口径（``_page_run_row_is_live``：running 且租期内）——凡判不出存活的行，读取方
        本来就按「无任务」处理，删掉它不改变任何判活结论，只清残骸：卡住的文档在下一次读取
        （徽标轮询 / 转交弹窗预检 / 对话工具预检）时立即解锁。
        fail-safe：只删判不存活（超租期 / 坏时间戳）的行。进行中的拆解每批开跑前续租，行恒
        在租期内，绝不会被误清；刚被并发 acquire 认领的行 updated_at 即刻刷新，同样安全。
        只清 split_job 一类：评审 / 对照等页面在途行有自己的恢复展示语义（WHTEST-1274），
        不在本修复范围。删行与判活同在 ``self._lock`` 锁区间，与 acquire / save 天然互斥。
        """
        now = _utc_now()
        rows = conn.execute(
            """
            SELECT id, status, updated_at FROM ai_page_runs
            WHERE tenant_id = ? AND project_id = ? AND owner_id = ? AND kind = 'split_job'
            """,
            (tenant_id, project_id, owner_id),
        ).fetchall()
        stale_ids = [str(row["id"]) for row in rows if not _page_run_row_is_live(row, now)]
        for row_id in stale_ids:
            conn.execute("DELETE FROM ai_page_runs WHERE id = ?", (row_id,))

    def delete_page_run(
        self,
        tenant_id: str,
        project_id: str,
        owner_id: str,
        *,
        kind: str,
        run_key: str,
    ) -> bool:
        """Delete the caller's run row; returns whether it is gone. A missing key counts as gone."""
        clean_kind = str(kind or "").strip()
        if clean_kind not in PAGE_RUN_KINDS:
            raise StoreError("invalid_request", "无效的运行类型。")
        clean_key = str(run_key or "").strip()
        if not clean_key:
            raise StoreError("invalid_request", "缺少运行标识。")
        clean_owner = str(owner_id or "").strip() or "admin"
        with self._lock, self._connect() as conn:
            return (
                conn.execute(
                    """
                    DELETE FROM ai_page_runs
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
    ) -> list[dict[str, Any]]:
        """转交回合结束时按转交 id 收口占位行（平台 ``ai/page-run-settle``，见 apps/server chat_handoff_settle）。

        页面转交拆解 / 评审 / 对照分析前登记的占位行带 ``progress.handoffId``；会话在任务工具认领
        之前就结束时（对话面板里停止、模型出错、没调用工具、工具校验阶段失败）没有谁会碰那一行，
        只能等租期。这里在同一个锁区间内收口本发起人 ``progress.handoffId`` 等于 ``handoff_id``
        且仍在 running 的行：
        - ``unadopted_only`` 且行已被任务工具认领（没有 ``handoffPending``）→ 不动，归工具收口；
        - ``split_job`` → 删行（与拆解工具自己收尾同口径：「AI 拆解中」的唯一事实源就是这行）；
        - 其余 → 回写终态 ``status`` 与可读原因（与对照家族 ``_HandoffRun.settle`` 同口径：页面读到
          终态即收敛，既有 progress 按 ``{**既有, **增量}`` 合并保留）。
        返回收口后的行视图；没有匹配的行返回空列表。
        """
        clean_ref = str(handoff_id or "").strip()
        if not clean_ref:
            raise StoreError("invalid_request", "缺少转交标识。")
        clean_status = str(status or "").strip()
        if clean_status not in ("cancelled", "failed"):
            raise StoreError("invalid_request", "占位收口状态只能是 cancelled 或 failed。")
        clean_error = str(error or "")[:500]
        clean_owner = str(owner_id or "").strip() or "admin"
        incoming = {"handoffPending": False, "error": clean_error}
        incoming_str = json.dumps(incoming, ensure_ascii=False)
        now = _utc_now()
        settled: list[dict[str, Any]] = []
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM ai_page_runs
                WHERE tenant_id = ? AND project_id = ? AND owner_id = ? AND status = 'running'
                """,
                (tenant_id, project_id, clean_owner),
            ).fetchall()
            for row in rows:
                progress = _json_loads(str(row["progress_json"] or ""), None)
                if not isinstance(progress, dict) or str(progress.get("handoffId") or "") != clean_ref:
                    continue
                # 已被任务工具认领的行（认领时清掉 handoffPending）：回合正常结束时归工具收口。
                if unadopted_only and not progress.get("handoffPending"):
                    continue
                if str(row["kind"]) == "split_job":
                    conn.execute("DELETE FROM ai_page_runs WHERE id = ?", (str(row["id"]),))
                    settled.append(self._page_run_view(row))
                    continue
                conn.execute(
                    "UPDATE ai_page_runs SET status = ?, progress_json = ?, updated_at = ? WHERE id = ?",
                    (
                        clean_status,
                        _merge_page_run_progress(row, incoming, incoming_str),
                        now,
                        str(row["id"]),
                    ),
                )
                fresh = conn.execute(
                    "SELECT * FROM ai_page_runs WHERE id = ?", (str(row["id"]),)
                ).fetchone()
                if fresh is not None:
                    settled.append(self._page_run_view(fresh))
        return settled
