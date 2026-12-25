"""SQLite (WAL) data layer for the WHartTest Test Cases plugin."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple
from uuid import uuid4

from wharttest_plugin_sdk import plugin_data_dir

VALID_PRIORITIES = ("P0", "P1", "P2")
# Draft was removed: manually written cases start approved and AI output starts pending.
VALID_CASE_STATUSES = frozenset({"pending", "approved", "rejected"})
VALID_CASE_ORIGINS = frozenset({"manual", "ai"})
REVIEW_ACTIONS = frozenset({"submit", "approve", "reject"})
# The only legal review transitions: an approved / rejected case can be (re)submitted for review,
# a pending one can be approved or rejected. Editing an approved case also sends it back to pending.
REVIEW_TRANSITIONS = {
    ("approved", "submit"): "pending",
    ("rejected", "submit"): "pending",
    ("pending", "approve"): "approved",
    ("pending", "reject"): "rejected",
}
EDITABLE_CASE_FIELDS = (
    "title",
    "module",
    "priority",
    "requirements",
    "preconditions",
    "steps",
    "tags",
    "remark",
)
IMPROVABLE_CASE_FIELDS = ("title", "priority", "preconditions", "steps", "remark")

# Field limits. Oversized input is rejected with invalid_input instead of being silently truncated:
# losing part of a step or a description without telling the user is worse than a validation error.
MAX_TITLE = 200
MAX_MODULE = 100
MAX_TEXT = 5000
# Matches the page's step textareas (maxlength 2000), so what the form allows is what the store takes.
MAX_STEP_TEXT = 2000
MAX_TAG = 32
MAX_STEPS = 50
MAX_TAGS = 20
MAX_REQUIREMENT_LINKS = 50
# Case-change notices a job view carries back to the page: the same limit the API Testing
# plugin's notify export accepts per call.
MAX_CASE_CHANGES = 200
# Linked-requirement reference snapshots ({id, code, title}) point at requirements owned by the
# Requirements Management plugin; the store keeps no requirements of its own.
MAX_REF_ID = 128
MAX_REF_CODE = 64
MAX_REF_TITLE = 300
# The source document behind a linked requirement (the page's tree groups requirements by it).
# Snapshot-style like code / title: oversized text is truncated instead of failing the save.
MAX_REF_DOC_NAME = 200
# The requirement's module inside that document: together with the document it gives the page's
# document -> module -> requirement tree. Same snapshot-style limits as the document fields.
MAX_REF_MODULE_NAME = 200
# A change mark the Requirements plugin left on a linked requirement (its notify export): the
# requirement was deleted or its content changed after the case linked it.
REQUIREMENT_CHANGE_STATES = ("deleted", "changed")
MAX_REQUIREMENT_CHANGE_NOTIFY = 200
# Why the requirement changed (shown in the page's tree tooltip and carried into a sync prompt).
MAX_REF_CHANGE_REASON = 300
# cases/ack-requirement-changes clears changed marks of a selection (the page's one-click sync).
MAX_ACK_REQUIREMENT_CHANGES = 300
# modules/delete also tells the linked plugins (API Testing) about the removed cases; one call
# carries at most the same 200 notices as MAX_CASE_CHANGES.
MAX_DELETED_CASE_NOTICES = 200
# The page's document → module → requirement tree rides along on a list call when asked
# (`withTree`): one node per linked requirement (counts merged across the cases that link it),
# bounded so the response stays far below the frame limit; titles are clipped because the node only
# has to be recognised, not read in full.
MAX_TREE_REQUIREMENT_NODES = 1500
_TREE_TITLE_CHARS = 40
# cases/list-by-requirements: one call answers for a whole page of requirements, so the page never
# fires one call per row (the interop gateway allows a caller 60 reads a minute).
MAX_LOOKUP_REQUIREMENTS = 100
DEFAULT_LINKED_CASES_PER_REQUIREMENT = 20
MAX_LINKED_CASES_PER_REQUIREMENT = 100
MAX_HISTORY = 100
# A batch review covers a page of the list at most (page size 200); one response stays small
# because it returns only the new statuses.
MAX_BATCH_REVIEW = 200
# One batch delete covers the same page of selected rows at most.
MAX_BATCH_DELETE = 200
# One Excel / CSV import creates at most this many cases; the preview shows the rows first.
MAX_IMPORT_ROWS = 500
# Byte budget of the history of one case inside a response (the host caps a T1 stdout frame at
# 1 MiB and kills the worker above it).
MAX_HISTORY_BYTES = 64_000

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200
MAX_PAGE = 100000

# 用例列表排序白名单：前端列 key → 固定 SQL 表达式；白名单外的 sortBy / 非法 sortDir
# 一律回落默认排序（用例编号自然序）。排序表达式绝不拼接用户输入。
_CASE_SORT_EXPRESSIONS: dict[str, str] = {
    "code": "CAST(substr(c.code, 4) AS INTEGER)",
    "title": "LOWER(c.title)",
    "module": "LOWER(c.module)",
    "priority": "c.priority",
    "status": "LOWER(c.status)",
    "creator": "LOWER(c.created_by)",
    "updatedAt": "c.updated_at",
    "version": "c.project_version_id",
}
_CASE_DEFAULT_SORT = "code"
_CASE_DEFAULT_SORT_DIR = "asc"
_CASE_DEFAULT_ORDER = "CAST(substr(c.code, 4) AS INTEGER), c.id"


def _case_order_sql(sort_by: str, sort_dir: str) -> str:
    """用例列表 ORDER BY：白名单外的字段整体回落默认排序，非法方向回落默认方向。"""
    key = str(sort_by or "").strip()
    if key not in _CASE_SORT_EXPRESSIONS:
        return _CASE_DEFAULT_ORDER
    raw_dir = str(sort_dir or "").strip().lower()
    direction = raw_dir if raw_dir in ("asc", "desc") else _CASE_DEFAULT_SORT_DIR
    sql_dir = "ASC" if direction == "asc" else "DESC"
    if key == _CASE_DEFAULT_SORT:
        return f"CAST(substr(c.code, 4) AS INTEGER) {sql_dir}, c.code {sql_dir}, c.id {sql_dir}"
    return f"{_CASE_SORT_EXPRESSIONS[key]} {sql_dir}, c.id {sql_dir}"


# One writer at a time inside this worker; BEGIN IMMEDIATE additionally serializes at the SQLite level.
_LOCK = threading.RLock()

_LIKE_ESCAPE_RE = re.compile(r"[\\%_]")
_ESCAPE = " ESCAPE '\\'"


class StoreError(Exception):
    """Domain validation or not-found error surfaced cleanly to the T1 JSON-RPC caller.

    `details` carries structured context for in-process callers only (the AI update tool reads
    the refused duplicate out of it); the JSON-RPC envelope keeps code and message.
    """

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


class _CaseWhere(NamedTuple):
    """The case filter clause (alias `c`) at three widths; see `TestCasesStore._case_where`."""

    where: str
    params: list[Any]
    base: str
    base_params: list[Any]
    tree: str
    tree_params: list[Any]


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _seconds_since_iso(value: str) -> float | None:
    """Seconds since a stored UTC timestamp; None when the value is not parseable."""
    try:
        stamp = datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except (TypeError, ValueError):
        return None
    return (datetime.now(UTC) - stamp).total_seconds()


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex[:12]}"


def _json_loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _like_escape(text: str) -> str:
    return _LIKE_ESCAPE_RE.sub(lambda m: "\\" + m.group(0), text)


def norm_title(title: str) -> str:
    """Title identity used for duplicate checks (whitespace-insensitive, case-insensitive)."""
    return " ".join(str(title or "").split()).casefold()


def _module_filter(raw: str) -> tuple[str, list[str]]:
    """SQL placeholders and params of an exact module filter.

    Module names are full paths ("订单管理 / 订单列表"); several may be given comma-separated and
    match any of them. The unsplit value is matched as well, so a name that itself contains a
    comma still works when it is sent whole.
    """
    names = [part.strip() for part in raw.split(",") if part.strip()]
    whole = raw.strip()
    if whole and whole not in names:
        names.append(whole)
    return ", ".join("?" * len(names)) or "NULL", names


def canonical_module_path(raw: Any) -> str:
    """Canonical module directory path: segments split on `/`, each whitespace-collapsed, joined
    with `` / `` (the convention existing modules already use, e.g. ``订单管理 / 订单列表``).

    Non-throwing: callers enforce type / length limits themselves (``normalize_module_path`` for
    case writes and directory actions, ``imports`` for row validation).
    """
    text = str(raw or "").strip()
    if not text:
        return ""
    parts: list[str] = []
    for part in text.replace("\\", "/").split("/"):
        cleaned = " ".join(part.split())
        if cleaned:
            parts.append(cleaned)
    return " / ".join(parts)


def normalize_module_path(raw: Any) -> str:
    """Validate and canonicalize a case / directory module path (single validation point)."""
    if raw is not None and not isinstance(raw, str):
        raise StoreError("invalid_input", "模块 必须是字符串。")
    path = canonical_module_path(raw)
    if len(path) > MAX_MODULE:
        raise StoreError("invalid_input", f"模块 不能超过 {MAX_MODULE} 个字符。")
    return path


def _module_child_prefix(path: str) -> str:
    """Exact descendant prefix of a module directory path."""
    return f"{path} / "


def _fit_head(items: list[Any], budget: int) -> tuple[list[Any], bool]:
    """Longest prefix of `items` whose serialized size stays within `budget`; (kept, truncated)."""
    kept: list[Any] = []
    used = 0
    for item in items:
        size = len(_dumps(item).encode("utf-8")) + 1
        if kept and used + size > budget:
            return kept, True
        kept.append(item)
        used += size
    return kept, False


# Editable case fields: internal name -> storage column, and -> name used in the API.
CASE_FIELD_COLUMNS: dict[str, str] = {
    "title": "title",
    "module": "module",
    "priority": "priority",
    "requirement_ids": "requirement_ids_json",
    "preconditions": "preconditions",
    "steps": "steps_json",
    "tags": "tags_json",
    "remark": "remark",
}
CASE_FIELD_PUBLIC: dict[str, str] = {
    "title": "title",
    "module": "module",
    "priority": "priority",
    "requirement_ids": "requirementIds",
    "preconditions": "preconditions",
    "steps": "steps",
    "tags": "tags",
    "remark": "remark",
}


def _step_signature(steps: list[Any]) -> list[tuple[str, str]]:
    """What makes a step list the same: the (action, expected) pairs in order — `no` is derived."""
    return [
        (str(step.get("action") or ""), str(step.get("expected") or ""))
        for step in steps
        if isinstance(step, dict)
    ]


def _json_id_probe(value: str) -> str:
    """The `"id":"<id>"` member of a linked-requirement snapshot exactly as `_dumps` writes it,
    for an exact INSTR probe. The escaping is `json.dumps`'s too, so an id holding quotes or
    backslashes still matches its own probe; a snapshot's `code` (another member key) never
    can, because unescaped double quotes occur only structurally in the column text.
    """
    return json.dumps({"id": value}, ensure_ascii=False, separators=(",", ":"))[1:-1]


def _stored_case_values(row: sqlite3.Row) -> dict[str, Any]:
    """The editable fields as stored, shaped like the validated input of `_case_fields`."""
    return {
        "title": str(row["title"]),
        "module": str(row["module"]),
        "priority": str(row["priority"]),
        "requirement_ids": load_requirement_refs(row["requirement_ids_json"]),
        "preconditions": str(row["preconditions"]),
        "steps": [s for s in _json_loads(row["steps_json"], []) if isinstance(s, dict)],
        "tags": [t for t in _json_loads(row["tags_json"], []) if isinstance(t, str)],
        "remark": str(row["remark"]),
    }


def _same_case_value(key: str, new: Any, stored: Any) -> bool:
    if key == "steps":
        return _step_signature(new) == _step_signature(stored)
    return new == stored


def _norm_priority(value: Any) -> str | None:
    """Return the canonical priority or None when the value is not a valid one."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return "P1"
    prio = str(value).strip().upper()
    return prio if prio in VALID_PRIORITIES else None


def _clean_text(value: Any, field: str, limit: int, *, required: bool = False) -> str:
    if value is None:
        text = ""
    elif isinstance(value, str):
        text = value.strip()
    else:
        raise StoreError("invalid_input", f"{field} 必须是字符串。")
    if required and not text:
        raise StoreError("invalid_input", f"{field} 不能为空。")
    if len(text) > limit:
        raise StoreError("invalid_input", f"{field} 不能超过 {limit} 个字符。")
    return text


def _clean_id(value: Any, field: str) -> str:
    text = value.strip() if isinstance(value, str) else ""
    if not text or len(text) > 64:
        raise StoreError("invalid_input", f"缺少有效的 {field}。")
    return text


def _clean_ref_id(value: Any, field: str) -> str:
    """Requirement reference id: 1-128 chars, no control characters (ids come from another plugin)."""
    text = value.strip() if isinstance(value, str) else ""
    if (
        not text
        or len(text) > MAX_REF_ID
        or any(ord(char) < 32 or char == "\x7f" for char in text)
    ):
        raise StoreError("invalid_input", f"缺少有效的 {field}。")
    return text


def ref_snapshot_text(value: Any, limit: int) -> str:
    """A reference snapshot's code / title: any scalar is accepted, oversized text is truncated."""
    if isinstance(value, (dict, list)):
        return ""
    return str(value or "").strip()[:limit]


def ref_snapshot_id(value: Any) -> str:
    """A reference snapshot's documentId: optional, so empty / malformed input becomes "" rather
    than an error (the id is display metadata here, not an address the store dereferences)."""
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text or len(text) > MAX_REF_ID or any(ord(char) < 32 or char == "\x7f" for char in text):
        return ""
    return text


def _normalize_ref(entry: Any) -> dict[str, str] | None:
    """One linked-requirement entry as submitted by the page.

    An object carries the snapshot {id, code, title} plus the optional coordinates
    {documentId, documentName, moduleId, moduleName} (stored only when non-empty, like the change
    mark); a bare string is the legacy shape (only the id was known) and becomes a snapshot with
    empty code / title. Anything else is a shape error.
    """
    ref: dict[str, str]
    if isinstance(entry, str):
        ref = {"id": _clean_ref_id(entry, "关联需求"), "code": "", "title": ""}
    elif isinstance(entry, dict):
        ref = {
            "id": _clean_ref_id(entry.get("id"), "关联需求"),
            "code": ref_snapshot_text(entry.get("code"), MAX_REF_CODE),
            "title": ref_snapshot_text(entry.get("title"), MAX_REF_TITLE),
        }
        document_id = ref_snapshot_id(entry.get("documentId"))
        document_name = ref_snapshot_text(entry.get("documentName"), MAX_REF_DOC_NAME)
        if document_id:
            ref["documentId"] = document_id
        if document_name:
            ref["documentName"] = document_name
        module_id = ref_snapshot_id(entry.get("moduleId"))
        module_name = ref_snapshot_text(entry.get("moduleName"), MAX_REF_MODULE_NAME)
        if module_id:
            ref["moduleId"] = module_id
        if module_name:
            ref["moduleName"] = module_name
    else:
        return None
    return ref


def requirement_refs_input(value: Any) -> list[dict[str, str]]:
    """The linked requirements of cases/create|update as snapshot refs.

    Accepts `requirements` (objects) and the legacy `requirementIds` (id strings) in one array;
    duplicates collapse onto their first occurrence, order is kept. A malformed shape raises
    invalid_input; oversized code / title is truncated instead of failing.
    """
    if value is None:
        return []
    if not isinstance(value, list):
        raise StoreError("invalid_input", "关联需求必须是数组。")
    if len(value) > MAX_REQUIREMENT_LINKS:
        raise StoreError("invalid_input", f"关联需求不能超过 {MAX_REQUIREMENT_LINKS} 条。")
    refs: list[dict[str, str]] = []
    seen: set[str] = set()
    for entry in value:
        ref = _normalize_ref(entry)
        if ref is None:
            raise StoreError("invalid_input", "关联需求条目必须是对象。")
        if ref["id"] in seen:
            continue
        seen.add(ref["id"])
        refs.append(ref)
    return refs


def load_ref_change(value: Any) -> dict[str, str] | None:
    """The change mark stored on one linked requirement, or None when there is none.

    The column is written by this store only, but rows written before the mark existed carry no
    `change` member at all and a corrupt member must not make the case unreadable.
    """
    if not isinstance(value, dict) or value.get("state") not in REQUIREMENT_CHANGE_STATES:
        return None
    mark: dict[str, str] = {"state": str(value["state"]), "at": str(value.get("at") or "")}
    reason = value.get("reason")
    if isinstance(reason, str) and reason.strip():
        mark["reason"] = reason.strip()[:MAX_REF_CHANGE_REASON]
    return mark


def load_requirement_refs(raw: Any) -> list[dict[str, Any]]:
    """cases.requirement_ids_json -> [{id, code, title[, documentId, documentName][, moduleId,
    moduleName][, change]}].

    `change` ({state: deleted | changed, at}) is present only while the Requirements plugin's
    notification marks the requirement as deleted or changed; the coordinates (the requirement's
    source document and its module, for the page's document → module tree grouping) are present
    only when the page sent them, so rows written before that read exactly as before. A string
    element is a link to a requirement of the removed local library: it stays unread (invisible
    in output) and is dropped by the next save of the field.
    """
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
        document_id = str(entry.get("documentId") or "")
        if document_id:
            ref["documentId"] = document_id
        document_name = str(entry.get("documentName") or "")
        if document_name:
            ref["documentName"] = document_name
        module_id = str(entry.get("moduleId") or "")
        if module_id:
            ref["moduleId"] = module_id
        module_name = str(entry.get("moduleName") or "")
        if module_name:
            ref["moduleName"] = module_name
        change = load_ref_change(entry.get("change"))
        if change is not None:
            ref["change"] = change
        refs.append(ref)
    return refs


def _plain_refs(refs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Linked requirements without their change marks: what a submitter sends and sees as content."""
    return [{key: value for key, value in ref.items() if key != "change"} for ref in refs]


def _carry_deleted_marks(
    submitted: list[dict[str, Any]], stored: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The refs to store when a case is saved with `submitted` linked requirements.

    Saving is the user's confirmation of the links against the current requirements, so a
    `changed` mark is acknowledged (dropped). A `deleted` mark states a fact that saving does not
    alter — the requirement is still gone — so it travels with the link until the link is removed.
    """
    deleted = {
        ref["id"]: ref["change"]
        for ref in stored
        if (ref.get("change") or {}).get("state") == "deleted"
    }
    return [
        {**ref, "change": deleted[ref["id"]]} if ref["id"] in deleted else ref
        for ref in submitted
    ]


def _lookup_requirement_ids(raw: Any, lang: str) -> list[str]:
    """`requirementIds` of cases/list-by-requirements: 1–MAX_LOOKUP_REQUIREMENTS valid ids.

    Duplicates collapse onto their first occurrence and the order is kept, so the answer lists the
    requirements in the order the page asked for.
    """
    invalid = StoreError("invalid_input", _msg(lang, "lookup.requirementIds"))
    if not isinstance(raw, list) or not raw or len(raw) > MAX_LOOKUP_REQUIREMENTS:
        raise invalid
    ids: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise invalid
        try:
            req_id = _clean_ref_id(item, "requirementIds")
        except StoreError as exc:
            raise invalid from exc
        if req_id not in ids:
            ids.append(req_id)
    return ids


def _linked_cases_limit(raw: Any, lang: str) -> int:
    """`limitPerRequirement` of cases/list-by-requirements, clamped to its documented range."""
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise StoreError("invalid_input", _msg(lang, "lookup.limitPerRequirement"))
    return min(max(raw, 1), MAX_LINKED_CASES_PER_REQUIREMENT)


def _linked_case_summary(row: sqlite3.Row) -> dict[str, Any]:
    """What another plugin's requirement list shows per linked case: identity, classification, status."""
    return {
        "id": str(row["id"]),
        "code": str(row["code"]),
        "title": str(row["title"]),
        "module": str(row["module"]),
        "priority": str(row["priority"]),
        "status": str(row["status"]),
        "origin": str(row["origin"]),
        "stepsCount": len([s for s in _json_loads(row["steps_json"], []) if isinstance(s, dict)]),
        "versionId": str(row["project_version_id"]),
        "updatedAt": str(row["updated_at"]),
    }


def _clean_steps(raw: Any) -> list[dict[str, Any]]:
    """Normalize steps to [{no, action, expected}]; `no` from the caller is ignored and renumbered."""
    if raw is None or raw == "":
        return []
    if not isinstance(raw, list):
        raise StoreError("invalid_input", "steps 必须是数组。")
    steps: list[dict[str, Any]] = []
    for index, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            raise StoreError("invalid_input", f"第 {index} 步必须是对象。")
        action = _clean_text(item.get("action"), f"第 {index} 步的操作", MAX_STEP_TEXT)
        expected = _clean_text(item.get("expected"), f"第 {index} 步的预期", MAX_STEP_TEXT)
        if not action and not expected:
            continue
        steps.append({"no": len(steps) + 1, "action": action, "expected": expected})
    if not steps:
        return []
    if len(steps) > MAX_STEPS:
        raise StoreError("invalid_input", f"步骤不能超过 {MAX_STEPS} 步。")
    if any(not step["action"] for step in steps):
        raise StoreError("invalid_input", "每一步的操作不能为空。")
    return steps


def _clean_tags(raw: Any) -> list[str]:
    if raw is None:
        return []
    items: list[Any]
    if isinstance(raw, str):
        items = re.split(r"[,，\n]", raw)
    elif isinstance(raw, list):
        items = raw
    else:
        raise StoreError("invalid_input", "tags 必须是数组。")
    tags: list[str] = []
    for item in items:
        if not isinstance(item, str):
            raise StoreError("invalid_input", "标签必须是字符串。")
        tag = item.strip()
        if not tag:
            continue
        if len(tag) > MAX_TAG:
            raise StoreError("invalid_input", f"单个标签不能超过 {MAX_TAG} 个字符。")
        if tag not in tags:
            tags.append(tag)
    if len(tags) > MAX_TAGS:
        raise StoreError("invalid_input", f"标签不能超过 {MAX_TAGS} 个。")
    return tags


def _clean_string_list(raw: Any, field: str, *, limit: int, required: bool) -> list[str]:
    if not isinstance(raw, list):
        raise StoreError("invalid_input", f"{field} 必须是数组。")
    values: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise StoreError("invalid_input", f"{field} 含有无效的 ID。")
        value = item.strip()
        if value not in values:
            values.append(value)
    if required and not values:
        raise StoreError("invalid_input", f"{field} 不能为空。")
    if len(values) > limit:
        raise StoreError("invalid_input", f"{field} 不能超过 {limit} 项。")
    return values


def _page_args(page: Any, page_size: Any) -> tuple[int, int]:
    try:
        safe_page = max(1, min(MAX_PAGE, int(page or 1)))
        safe_size = max(1, min(MAX_PAGE_SIZE, int(page_size or DEFAULT_PAGE_SIZE)))
    except (TypeError, ValueError) as exc:
        raise StoreError("invalid_input", "分页参数必须是整数。") from exc
    return safe_page, safe_size


def _msg(lang: str, key: str, **kwargs: Any) -> str:
    """History and transition-error text in the page language (defaults to zh)."""
    table = _MESSAGES.get(lang, _MESSAGES["zh"])
    template = table.get(key, _MESSAGES["zh"].get(key, key))
    return template.format(**kwargs)


def _join_labels(labels: list[str], lang: str) -> str:
    """Field-list separator follows the language: 「、」 in Chinese, ", " in English."""
    return (", " if lang == "en" else "、").join(labels)


# Text written into history / raised for state errors; zh and en are kept in lockstep.
_MESSAGES: dict[str, dict[str, str]] = {
    "zh": {
        "created": "新建用例",
        "ai_created": "AI 生成用例",
        "imported": "导入用例",
        "skip_duplicate_title": "标题与已有用例 {code}《{title}》重复，已跳过。",
        "updated": "更新：{fields}",
        "improved": "采纳 AI 优化建议：{fields}",
        "improved_with_summary": "采纳 AI 优化建议（{summary}）：{fields}",
        "reset_to_review": "；内容已变更，状态回到待评审",
        "review.submit": "提交评审",
        "review.approve": "评审通过",
        "review.reject": "评审驳回",
        "filter.priority": "优先级必须为 P0 / P1 / P2。",
        "filter.status": "用例状态必须是 pending / approved / rejected。",
        "filter.origin": "用例来源必须是 manual / ai。",
        "lookup.requirementIds": "需求 ID 列表需包含 1–100 个有效的需求 ID。",
        "lookup.limitPerRequirement": "每条需求返回的用例数必须在 1–100 之间。",
        "invalid_transition": "当前状态 {status} 不允许执行 {action}。",
        "clone_same_version": "源版本与当前版本相同，无需复制。",
        "version_not_empty": "当前版本已有用例，不能从其它版本复制。",
        "cloned": "从版本 {version} 复制",
        "field.title": "标题",
        "field.module": "模块",
        "field.priority": "优先级",
        "field.requirementIds": "关联需求",
        "field.preconditions": "前置条件",
        "field.steps": "步骤",
        "field.tags": "标签",
        "field.remark": "备注",
    },
    "en": {
        "created": "Created",
        "ai_created": "Generated by AI",
        "imported": "Imported",
        "skip_duplicate_title": "Title duplicates existing case {code} ({title}); skipped.",
        "updated": "Updated: {fields}",
        "improved": "AI suggestions applied: {fields}",
        "improved_with_summary": "AI suggestions applied ({summary}): {fields}",
        "reset_to_review": "; content changed, status is now awaiting review",
        "review.submit": "Submitted for review",
        "review.approve": "Approved",
        "review.reject": "Rejected",
        "filter.priority": "Priority must be P0 / P1 / P2.",
        "filter.status": "Case status must be pending / approved / rejected.",
        "filter.origin": "Case origin must be manual / ai.",
        "lookup.requirementIds": "requirementIds must hold 1–100 valid requirement ids.",
        "lookup.limitPerRequirement": "limitPerRequirement must be between 1 and 100.",
        "invalid_transition": "Status {status} does not allow action {action}.",
        "clone_same_version": "Source version and current version are the same.",
        "version_not_empty": "The current version already has cases.",
        "cloned": "Copied from version {version}",
        "field.title": "title",
        "field.module": "module",
        "field.priority": "priority",
        "field.requirementIds": "linked requirements",
        "field.preconditions": "preconditions",
        "field.steps": "steps",
        "field.tags": "tags",
        "field.remark": "remark",
    },
}


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS cases (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    project_version_id TEXT NOT NULL,
    code TEXT NOT NULL,
    title TEXT NOT NULL,
    module TEXT NOT NULL DEFAULT '',
    priority TEXT NOT NULL DEFAULT 'P1',
    requirement_ids_json TEXT NOT NULL DEFAULT '[]',
    preconditions TEXT NOT NULL DEFAULT '',
    steps_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'pending',
    tags_json TEXT NOT NULL DEFAULT '[]',
    remark TEXT NOT NULL DEFAULT '',
    origin TEXT NOT NULL DEFAULT 'manual',
    history_json TEXT NOT NULL DEFAULT '[]',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (tenant_id, project_id, code)
);

CREATE INDEX IF NOT EXISTS idx_tc_cases_scope
    ON cases (tenant_id, project_id, project_version_id, status);

-- 用例模块目录注册表：存空目录 / 纯组织结构，模块名本身仍以 cases.module 为唯一事实源。
CREATE TABLE IF NOT EXISTS case_modules (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    project_version_id TEXT NOT NULL,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (tenant_id, project_id, project_version_id, name)
);

CREATE INDEX IF NOT EXISTS idx_tc_case_modules_scope
    ON case_modules (tenant_id, project_id, project_version_id);

CREATE TABLE IF NOT EXISTS code_counters (
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    prefix TEXT NOT NULL,
    seq INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, project_id, prefix)
);

CREATE TABLE IF NOT EXISTS ai_generation_jobs (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    project_version_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'running',
    driver_id TEXT NOT NULL DEFAULT '',
    requirements_json TEXT NOT NULL DEFAULT '[]',
    batches_json TEXT NOT NULL DEFAULT '[]',
    -- Server-driven runner bookkeeping: results are applied to cases by the control plane, and the
    -- page only reports what happened (applied / appliedCount / applyError).
    applied INTEGER NOT NULL DEFAULT 0,
    applied_count INTEGER NOT NULL DEFAULT 0,
    apply_error TEXT NOT NULL DEFAULT '',
    language TEXT NOT NULL DEFAULT 'zh',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tc_ai_jobs_scope
    ON ai_generation_jobs (tenant_id, project_id, project_version_id, owner_id);

CREATE TABLE IF NOT EXISTS ai_improve_suggestions (
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    project_version_id TEXT NOT NULL DEFAULT '',
    case_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    suggestions_json TEXT NOT NULL DEFAULT '[]',
    summary TEXT NOT NULL DEFAULT '',
    warnings_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, project_id, case_id, owner_id)
);

-- In-progress AI improvement drafts (one row per owner × case): the suggest_case_improvement tool
-- upserts a suggestion per field while the model turn runs; ai/improve-finish moves the draft into
-- ai_improve_suggestions (or clears it) once the turn is over, so an interrupted turn never shows
-- up as saved advice after a refresh.
CREATE TABLE IF NOT EXISTS ai_improve_drafts (
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    project_version_id TEXT NOT NULL DEFAULT '',
    case_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    suggestions_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, project_id, case_id, owner_id)
);
"""


class TestCasesStore:
    """Persistence for cases, scoped strictly by (tenant_id, project_id).

    Linked requirements are reference snapshots ({id, code, title}) of requirements owned by the
    Requirements Management plugin; this store holds no requirements of its own.

    The rounds feature was removed; databases created by older versions keep their `rounds` table
    but nothing reads or writes it any more.
    """

    def __init__(self, data_dir: Path | None = None) -> None:
        raw_dir = (
            data_dir
            if data_dir is not None
            else plugin_data_dir(default=Path.cwd() / ".test_cases_data")
        )
        self.data_dir = Path(raw_dir).resolve()
        self.db_path = self.data_dir / "test_cases.sqlite3"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        with _LOCK, self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            self._ensure_job_columns(conn)
            self._normalize_existing_module_paths(conn)
            # Drafts were removed from the status model. A draft had not been approved yet, so
            # existing rows enter the new flow at pending (the review queue) instead of approved.
            conn.execute("UPDATE cases SET status = 'pending' WHERE status = 'draft'")

    @staticmethod
    def _normalize_existing_module_paths(conn: sqlite3.Connection) -> None:
        """Bring legacy module strings onto the canonical multi-level path form once.

        Older rows only collapsed whitespace (`A/B` or `A  /  B` stayed as typed); directory
        filters and the tree compare canonical paths, so equivalent legacy spellings are rewritten
        in place (no timestamp / history change). Values whose canonical form would exceed the
        module length limit stay as they are.
        """
        rows = conn.execute(
            "SELECT DISTINCT tenant_id, project_id, module FROM cases WHERE module != ''"
        ).fetchall()
        for row in rows:
            raw = str(row["module"])
            path = canonical_module_path(raw)
            if not path or path == raw or len(path) > MAX_MODULE:
                continue
            conn.execute(
                "UPDATE cases SET module = ? WHERE tenant_id = ? AND project_id = ? AND module = ?",
                (path, row["tenant_id"], row["project_id"], raw),
            )

    @staticmethod
    def _ensure_job_columns(conn: sqlite3.Connection) -> None:
        """Additive columns for databases created before server-driven AI jobs.

        The plugin ships for long-lived project data, so a missing column is added in place
        instead of asking for a rebuild (SQLite supports ADD COLUMN with a constant default).
        """
        existing = {str(row[1]) for row in conn.execute("PRAGMA table_info(ai_generation_jobs)")}
        additions = {
            "applied": "INTEGER NOT NULL DEFAULT 0",
            "applied_count": "INTEGER NOT NULL DEFAULT 0",
            "apply_error": "TEXT NOT NULL DEFAULT ''",
            "language": "TEXT NOT NULL DEFAULT 'zh'",
        }
        for column, ddl in additions.items():
            if column not in existing:
                conn.execute(f"ALTER TABLE ai_generation_jobs ADD COLUMN {column} {ddl}")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        return conn

    @contextmanager
    def _read_conn(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _write_conn(self) -> Iterator[sqlite3.Connection]:
        """Serialize a read-modify-write unit: BEGIN IMMEDIATE takes the write lock up front."""
        with _LOCK:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            finally:
                conn.close()

    # ---------- shared helpers ----------

    # Columns behind one linked-case summary of list_cases_by_requirements; bulk (preconditions,
    # steps, history) stays out of a lookup that only feeds a list.
    _LINKED_CASE_COLUMNS = (
        "id, code, title, module, priority, status, origin, steps_json, "
        "requirement_ids_json, project_version_id, updated_at"
    )

    @staticmethod
    def _scope(
        tenant_id: str, project_id: str, project_version_id: str | None
    ) -> tuple[str, list[Any]]:
        """WHERE clause bound to tenant + project, optionally narrowed to one project version."""
        clauses = ["tenant_id = ?", "project_id = ?"]
        params: list[Any] = [tenant_id, project_id]
        if project_version_id:
            clauses.append("project_version_id = ?")
            params.append(project_version_id)
        return " AND ".join(clauses), params

    def _next_code(
        self, conn: sqlite3.Connection, tenant_id: str, project_id: str, prefix: str
    ) -> str:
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
        return f"{prefix}-{int(row['seq']) if row else 1:04d}"

    # ---------- aggregates ----------

    def get_status(
        self, tenant_id: str, project_id: str, *, project_version_id: str | None = None
    ) -> dict[str, Any]:
        # The page header and the overview cards count from the same rows: one counting method, no drift.
        metrics = self.quality_metrics(tenant_id, project_id, project_version_id=project_version_id)
        return {
            "hasVersion": bool(project_version_id),
            "versionScope": "version" if project_version_id else "all",
            "counts": {"cases": metrics["total"]},
            "casesByStatus": metrics["byStatus"],
            "casesByPriority": metrics["byPriority"],
        }

    def case_counts(self, tenant_id: str, project_ids: Sequence[str]) -> dict[str, int]:
        """Per-project case count for a batch of projects (worker action ``status/counts``).

        Same number as ``get_status()["counts"]["cases"]`` over all project versions, from one
        aggregate query instead of loading every case row of every project. A project without
        cases answers ``0``.
        """
        counts = {project_id: 0 for project_id in project_ids}
        if not counts:
            return counts
        placeholders = ",".join("?" * len(counts))
        with self._read_conn() as conn:
            rows = conn.execute(
                "SELECT project_id, COUNT(*) AS case_count FROM cases "
                f"WHERE tenant_id = ? AND project_id IN ({placeholders}) "
                "GROUP BY project_id",
                [tenant_id, *counts],
            ).fetchall()
        for row in rows:
            counts[str(row["project_id"])] = int(row["case_count"] or 0)
        return counts

    def quality_metrics(
        self, tenant_id: str, project_id: str, *, project_version_id: str | None = None
    ) -> dict[str, Any]:
        """Raw counts behind the project-overview metrics (worker action ``overview/metric``).

        One pass over the cases of the scope, so every metric of the same request reads the same rows:

        - ``total`` / ``byStatus`` / ``byPriority``: the case count and its two breakdowns (``byStatus``
          feeds the review-coverage numerator; the by-status chart itself was retired with the catalog
          slim-down).
        - ``reviewed``: cases whose review reached a verdict (approved + rejected) — the numerator of the
          review-coverage rate; a pending case has not been reviewed yet.
        - ``aiByStatus`` / ``aiTotal``: AI-generated cases (``origin = ai``) by review status. The adoption
          rate is "approved ÷ all AI-generated": a generated case nobody has reviewed yet counts against
          adoption, exactly like the rejected ones.
        - ``coveredRequirements``: distinct live requirements linked by any case (the numerator of the
          requirement-coverage rate; the denominator lives in the Requirements plugin). Deleted marks are
          skipped for the same reason — the requirement is no longer part of the requirement base.
        """
        where, params = self._scope(tenant_id, project_id, project_version_id)
        with self._read_conn() as conn:
            rows = conn.execute(
                f"SELECT status, priority, origin, requirement_ids_json FROM cases WHERE {where}", params
            ).fetchall()
        by_status = {status: 0 for status in ("pending", "approved", "rejected")}
        by_priority = {prio: 0 for prio in VALID_PRIORITIES}
        ai_by_status = {status: 0 for status in ("pending", "approved", "rejected")}
        covered: set[str] = set()
        for row in rows:
            status = str(row["status"])
            if status in by_status:
                by_status[status] += 1
            if str(row["priority"]) in by_priority:
                by_priority[str(row["priority"])] += 1
            if str(row["origin"]) == "ai" and status in ai_by_status:
                ai_by_status[status] += 1
            live = [
                str(ref["id"])
                for ref in load_requirement_refs(row["requirement_ids_json"])
                if (ref.get("change") or {}).get("state") != "deleted"
            ]
            covered.update(live)
        return {
            "total": len(rows),
            "byStatus": by_status,
            "byPriority": by_priority,
            "reviewed": by_status["approved"] + by_status["rejected"],
            "aiByStatus": ai_by_status,
            "aiTotal": sum(ai_by_status.values()),
            "coveredRequirements": len(covered),
        }

    def case_version_counts(self, tenant_id: str, project_id: str) -> dict[str, int]:
        """Case count per project version (source of the per-version series metric).

        Versions absent from the host-supplied list keep their own key; the worker buckets the
        leftovers into a trailing point so the series still adds up to ``quality_metrics()["total"]``.
        """
        with self._read_conn() as conn:
            rows = conn.execute(
                "SELECT project_version_id, COUNT(*) AS cnt FROM cases "
                "WHERE tenant_id = ? AND project_id = ? GROUP BY project_version_id",
                (tenant_id, project_id),
            ).fetchall()
        return {str(row["project_version_id"] or ""): int(row["cnt"] or 0) for row in rows}

    # ---------- cases ----------

    def _load_case_row(
        self, conn: sqlite3.Connection, tenant_id: str, project_id: str, case_id: str
    ) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM cases WHERE id = ? AND tenant_id = ? AND project_id = ?",
            (case_id, tenant_id, project_id),
        ).fetchone()
        if row is None:
            raise StoreError("not_found", "用例不存在。")
        return row

    def _case_fields(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        project_id: str,
        data: dict[str, Any],
        *,
        creating: bool,
    ) -> dict[str, Any]:
        """Validate the editable fields present in `data` into column values (single validation point)."""
        values: dict[str, Any] = {}
        has = {key: (key in data and data[key] is not None) for key in EDITABLE_CASE_FIELDS}
        if has["title"] or creating:
            values["title"] = _clean_text(data.get("title"), "用例标题", MAX_TITLE, required=True)
        if has["module"] or creating:
            # Multi-level path normalization (segments split on "/", whitespace collapsed, joined
            # with " / "): hand-typed variants like "会员　中心" and "会员 中心" are the same
            # module, and only the canonical form is filterable by exact match / subtree and
            # visible as one option in the page's dropdown and directory tree.
            values["module"] = normalize_module_path(data.get("module"))
        if has["priority"] or creating:
            prio = _norm_priority(data.get("priority"))
            if prio is None:
                raise StoreError("invalid_input", "优先级必须为 P0 / P1 / P2。")
            values["priority"] = prio
        req_field: Any = None
        if data.get("requirements") is not None:
            req_field = data["requirements"]
        elif data.get("requirementIds") is not None:
            req_field = data["requirementIds"]
        if req_field is not None or creating:
            # `requirements` (snapshot objects) wins over the legacy `requirementIds` (id strings);
            # ids are not checked against any table: the provider plugin is not reachable from here.
            values["requirement_ids"] = requirement_refs_input(req_field)
        if has["preconditions"] or creating:
            values["preconditions"] = _clean_text(data.get("preconditions"), "前置条件", MAX_TEXT)
        if has["steps"] or creating:
            values["steps"] = _clean_steps(data.get("steps"))
        if has["tags"] or creating:
            values["tags"] = _clean_tags(data.get("tags"))
        if has["remark"] or creating:
            values["remark"] = _clean_text(data.get("remark"), "备注", MAX_TEXT)
        return values

    def _insert_case(
        self,
        conn: sqlite3.Connection,
        *,
        tenant_id: str,
        project_id: str,
        project_version_id: str,
        values: dict[str, Any],
        origin: str,
        status: str,
        history: list[dict[str, Any]],
        actor: str,
        now: str,
    ) -> str:
        case_id = _new_id("tc")
        conn.execute(
            """
            INSERT INTO cases (
                id, tenant_id, project_id, project_version_id, code, title, module, priority,
                requirement_ids_json, preconditions, steps_json, status, tags_json, remark, origin,
                history_json, created_by, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                case_id,
                tenant_id,
                project_id,
                project_version_id,
                self._next_code(conn, tenant_id, project_id, "TC"),
                values["title"],
                values["module"],
                values["priority"],
                _dumps(values["requirement_ids"]),
                values["preconditions"],
                _dumps(values["steps"]),
                status,
                _dumps(values["tags"]),
                values["remark"],
                origin,
                _dumps(history[-MAX_HISTORY:]),
                actor,
                now,
                now,
            ),
        )
        return case_id

    def _read_case(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        project_id: str,
        case_id: str,
        *,
        brief: bool = False,
    ) -> dict[str, Any]:
        row = conn.execute(
            "SELECT * FROM cases WHERE id = ? AND tenant_id = ? AND project_id = ?",
            (case_id, tenant_id, project_id),
        ).fetchone()
        if row is None:
            raise StoreError("not_found", "用例不存在。")
        return self._case_item(row, brief=brief)

    def _case_item(self, row: sqlite3.Row, *, brief: bool = False) -> dict[str, Any]:
        links = load_requirement_refs(row["requirement_ids_json"])
        if brief:
            # List rows cap the linked-requirement previews (requirementCount keeps the real
            # number). A change mark must stay visible wherever it sits, so marked refs go first.
            refs: list[dict[str, Any]] = sorted(links, key=lambda ref: "change" not in ref)[:5]
        else:
            refs = links
        steps = [s for s in _json_loads(row["steps_json"], []) if isinstance(s, dict)]
        item: dict[str, Any] = {
            "id": str(row["id"]),
            "code": str(row["code"]),
            "title": str(row["title"]),
            "module": str(row["module"]),
            "priority": str(row["priority"]),
            "status": str(row["status"]),
            "origin": str(row["origin"]),
            "stepsCount": len(steps),
            "requirements": refs,
            "tags": [t for t in _json_loads(row["tags_json"], []) if isinstance(t, str)],
            "versionId": str(row["project_version_id"]),
            "createdBy": str(row["created_by"]),
            "updatedAt": str(row["updated_at"]),
        }
        if brief:
            item["requirementCount"] = len(links)
            return item
        history = [h for h in _json_loads(row["history_json"], []) if isinstance(h, dict)]
        # Only the newest entries that fit the response budget; older ones are dropped and said so.
        recent, history_truncated = _fit_head(history[::-1], MAX_HISTORY_BYTES)
        item.update(
            {
                "requirementIds": [ref["id"] for ref in refs],
                "preconditions": str(row["preconditions"]),
                "steps": steps,
                "remark": str(row["remark"]),
                "history": recent[::-1],
                "createdAt": str(row["created_at"]),
            }
        )
        if history_truncated:
            item["historyTruncated"] = True
        return item

    def get_case(self, tenant_id: str, project_id: str, case_id: str) -> dict[str, Any]:
        with self._read_conn() as conn:
            return self._read_case(conn, tenant_id, project_id, case_id)

    def create_case(
        self,
        *,
        tenant_id: str,
        project_id: str,
        project_version_id: str,
        data: dict[str, Any],
        actor: str,
        origin: str = "manual",
        lang: str = "zh",
        note_key: str = "created",
    ) -> dict[str, Any]:
        """Create a manually written case; it starts approved (draft status was removed)."""
        now = _utc_now()
        history = [{"at": now, "by": actor, "action": "create", "note": _msg(lang, note_key)}]
        with self._write_conn() as conn:
            values = self._case_fields(conn, tenant_id, project_id, data, creating=True)
            case_id = self._insert_case(
                conn,
                tenant_id=tenant_id,
                project_id=project_id,
                project_version_id=project_version_id,
                values=values,
                origin=origin,
                status="approved",
                history=history,
                actor=actor,
                now=now,
            )
            return self._read_case(conn, tenant_id, project_id, case_id)

    def update_case(
        self,
        tenant_id: str,
        project_id: str,
        case_id: str,
        *,
        patch: dict[str, Any],
        actor: str,
        kind: str = "updated",
        summary: str = "",
        lang: str = "zh",
        ai_dedup_exclude: str = "",
    ) -> dict[str, Any]:
        """Apply the editable fields present in `patch`; `kind` names the history text to write
        (`updated` or `improved`) when at least one value really changes.

        `ai_dedup_exclude` opts a tool-driven save into the generation dedupe, checked inside
        this same write transaction so a concurrent tool write cannot slip past it (the old
        pre-check ran on a separate read connection, WHTEST-1445): the case named here is
        excluded, and the resulting content is compared against the cases of every requirement
        group it stays linked to (WHTEST-1446), not just the first one.
        """
        now = _utc_now()
        with self._write_conn() as conn:
            row = self._load_case_row(conn, tenant_id, project_id, case_id)
            submitted = self._case_fields(conn, tenant_id, project_id, patch, creating=False)
            # The page posts the whole form on every save. Only fields whose value really differs
            # from what is stored count as edited: an unchanged save writes nothing at all (no
            # history entry, no timestamp bump, and the review status is kept). Change marks on
            # linked requirements are metadata, not content, so they are left out of the comparison.
            stored = _stored_case_values(row)
            content = {**stored, "requirement_ids": _plain_refs(stored["requirement_ids"])}
            values = {
                key: value
                for key, value in submitted.items()
                if not _same_case_value(key, value, content[key])
            }
            # A save that submits the linked requirements confirms them (see `_carry_deleted_marks`).
            confirmed: list[dict[str, Any]] | None = None
            if "requirement_ids" in submitted:
                confirmed = _carry_deleted_marks(
                    values.get("requirement_ids", submitted["requirement_ids"]),
                    stored["requirement_ids"],
                )
            marks_changed = confirmed is not None and confirmed != stored["requirement_ids"]
            # The tool-mode dedupe compares the content this save would leave behind: a save
            # that changes nothing is checked against the stored content, exactly like the
            # pre-check it replaces. Same title or the very same steps under any linked
            # requirement group (or among the unlinked cases) is refused without writing.
            if ai_dedup_exclude:
                final_refs = confirmed if confirmed is not None else stored["requirement_ids"]
                groups = list(
                    dict.fromkeys(
                        str(ref.get("id") or "")
                        for ref in final_refs
                        if isinstance(ref, dict) and ref.get("id")
                    )
                )
                final_title = str(values.get("title", stored["title"]))
                final_steps = values.get("steps", stored["steps"])
                for req_id in groups or [""]:
                    duplicate = self._find_ai_duplicate(
                        conn,
                        tenant_id,
                        project_id,
                        str(row["project_version_id"]),
                        req_id,
                        final_title,
                        final_steps,
                        exclude_case_id=ai_dedup_exclude,
                    )
                    if duplicate is not None:
                        raise StoreError(
                            "ai_duplicate",
                            "修改后的用例与已有用例（{} {}）标题相同或步骤完全相同，没有写入。".format(
                                duplicate["code"], duplicate["title"]
                            ),
                            details={"existing": duplicate},
                        )
            if values:
                # JSON columns (requirement ids, steps, tags) are stored as serialized lists.
                updates = {
                    CASE_FIELD_COLUMNS[key]: _dumps(value) if isinstance(value, list) else value
                    for key, value in values.items()
                }
                # Saving also confirms the links: the confirmed list is what gets stored, but the
                # field is reported as edited only when the links really changed (a mark that
                # went away is not an edit).
                if confirmed is not None and ("requirement_ids" in values or marks_changed):
                    updates[CASE_FIELD_COLUMNS["requirement_ids"]] = _dumps(confirmed)
                # Editing an approved case sends it back to pending: approved content must stay
                # the reviewed content. A pending case already is in the review queue and a
                # rejected one stays rejected until it is resubmitted.
                reset = str(row["status"]) == "approved"
                if reset:
                    updates["status"] = "pending"
                history = [h for h in _json_loads(row["history_json"], []) if isinstance(h, dict)]
                history = history[-(MAX_HISTORY - 1) :]
                labels = _join_labels(
                    [_msg(lang, "field." + CASE_FIELD_PUBLIC[key]) for key in values], lang
                )
                if summary and kind == "improved":
                    text = _msg(lang, "improved_with_summary", fields=labels, summary=summary)
                else:
                    text = _msg(lang, kind, fields=labels)
                history.append(
                    {
                        "at": now,
                        "by": actor,
                        "action": "update",
                        "note": text + (_msg(lang, "reset_to_review") if reset else ""),
                        "fields": [CASE_FIELD_PUBLIC[key] for key in values],
                    }
                )
                updates["history_json"] = _dumps(history)
                updates["updated_at"] = now
                set_sql = ", ".join(f"{col} = ?" for col in updates)
                conn.execute(
                    f"UPDATE cases SET {set_sql} WHERE id = ?", [*updates.values(), case_id]
                )
                # The stored AI suggestions were written against the old content; a real change
                # (from any page) drops them in the same transaction, so a later restore can
                # never show advice that no longer matches the case.
                self._clear_improve_suggestions(conn, tenant_id, project_id, case_id)
            elif marks_changed:
                # Only change marks moved (a `changed` mark acknowledged by this save): write the
                # column alone — no history entry, no timestamp bump, the review status is kept.
                conn.execute(
                    "UPDATE cases SET requirement_ids_json = ? WHERE id = ?",
                    (_dumps(confirmed), case_id),
                )
            return self._read_case(conn, tenant_id, project_id, case_id)

    def notify_requirement_changes(
        self,
        tenant_id: str,
        project_id: str,
        changes: list[dict[str, str]],
    ) -> list[dict[str, Any]]:
        """Mark every case of the project that links one of the changed requirements.

        `changes` are validated `{id, change, code?, title?, reason?}` entries (`deleted` /
        `changed`). The mark lands on the linked-requirement snapshot, so it follows the case into
        every version that links the requirement (a version copy keeps the links). The latest
        notification wins: a requirement reported changed after it was reported deleted is shown
        as changed again. A `changed` notification may refresh the snapshot's code / title with
        the requirement's current values and carries the optional change reason; `deleted` keeps
        the last known ones. Returns one `{id, change, cases}` per change, `cases` being how many
        linked cases carry the mark now.
        """
        now = _utc_now()
        by_id: dict[str, dict[str, str]] = {}
        for change in changes:
            by_id[str(change["id"])] = change
        if not by_id:
            return []
        ids = list(by_id)
        probes = " OR ".join(["INSTR(requirement_ids_json, ?) > 0"] * len(ids))
        where, params = self._scope(tenant_id, project_id, None)
        marked = {req_id: 0 for req_id in ids}
        with self._write_conn() as conn:
            rows = conn.execute(
                f"SELECT id, requirement_ids_json FROM cases WHERE {where} AND ({probes})",
                [*params, *[_json_id_probe(req_id) for req_id in ids]],
            ).fetchall()
            for row in rows:
                refs = load_requirement_refs(row["requirement_ids_json"])
                touched = False
                for ref in refs:
                    change = by_id.get(str(ref["id"]))
                    if change is None:
                        continue
                    touched = True
                    marked[str(ref["id"])] += 1
                    mark: dict[str, str] = {"state": change["change"], "at": now}
                    reason = str(change.get("reason") or "").strip()[:MAX_REF_CHANGE_REASON]
                    if reason:
                        mark["reason"] = reason
                    ref["change"] = mark
                    if change["change"] == "changed":
                        # The requirement still exists: its snapshot follows the rename.
                        ref["code"] = change.get("code") or ref["code"]
                        ref["title"] = change.get("title") or ref["title"]
                if touched:
                    conn.execute(
                        "UPDATE cases SET requirement_ids_json = ? WHERE id = ?",
                        (_dumps(refs), str(row["id"])),
                    )
        return [
            {"id": req_id, "change": by_id[req_id]["change"], "cases": marked[req_id]}
            for req_id in ids
        ]

    def acknowledge_requirement_changes(
        self,
        tenant_id: str,
        project_id: str,
        project_version_id: str,
        requirement_ids: list[str],
    ) -> int:
        """Clear `changed` marks of the selected requirements in one project version.

        Called after a one-click sync finishes: the regenerated cases confirm the requirements,
        so the yellow mark has done its job. `deleted` marks state a fact and stay until the link
        is removed, exactly like saving a case. Returns how many cases were updated.
        """
        ids = [str(req_id).strip() for req_id in requirement_ids if str(req_id).strip()]
        if not ids:
            return 0
        probes = " OR ".join(["INSTR(requirement_ids_json, ?) > 0"] * len(ids))
        where, params = self._scope(tenant_id, project_id, project_version_id or None)
        target = set(ids)
        changed_cases = 0
        with self._write_conn() as conn:
            rows = conn.execute(
                f"SELECT id, requirement_ids_json FROM cases WHERE {where} AND ({probes})",
                [*params, *[_json_id_probe(req_id) for req_id in ids]],
            ).fetchall()
            for row in rows:
                refs = load_requirement_refs(row["requirement_ids_json"])
                touched = False
                for ref in refs:
                    if str(ref.get("id")) not in target:
                        continue
                    mark = ref.get("change") or {}
                    if mark.get("state") != "changed":
                        continue
                    ref.pop("change", None)
                    touched = True
                if touched:
                    changed_cases += 1
                    conn.execute(
                        "UPDATE cases SET requirement_ids_json = ? WHERE id = ?",
                        (_dumps(refs), str(row["id"])),
                    )
        return changed_cases

    def delete_case(self, tenant_id: str, project_id: str, case_id: str) -> None:
        with self._write_conn() as conn:
            self._load_case_row(conn, tenant_id, project_id, case_id)
            conn.execute("DELETE FROM cases WHERE id = ?", (case_id,))
            self._clear_improve_suggestions(conn, tenant_id, project_id, case_id)

    def delete_ai_case(
        self,
        tenant_id: str,
        project_id: str,
        case_id: str,
        *,
        job: dict[str, Any],
    ) -> dict[str, Any]:
        """Delete one case a model dropped through its `delete_test_case` tool.

        Only a job turn may delete (`job` = the tool call's `_host.aiJob` context): the model's
        delete authority is the update scope the user confirmed, not the whole project. The
        deletion and the notice to the linked plugins (api-testing marks the case deleted) are
        one transaction; when the batch is already closed the notice is skipped exactly like
        `record_generation_case_changes` — the deletion itself stands either way.
        """
        version_id = str(job["version_id"])
        notice: dict[str, Any] | None = None
        with self._write_conn() as conn:
            row = conn.execute(
                "SELECT id FROM cases WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (case_id, tenant_id, project_id),
            ).fetchone()
            if row is None:
                raise StoreError("not_found", "用例不存在。")
            case = self._read_case(conn, tenant_id, project_id, case_id, brief=True)
            if str(case.get("versionId") or "") != version_id:
                raise StoreError("not_found", "用例不存在。")
            conn.execute("DELETE FROM cases WHERE id = ?", (case_id,))
            self._clear_improve_suggestions(conn, tenant_id, project_id, case_id)
            notice = {
                "id": str(case.get("id")),
                "change": "deleted",
                "code": str(case.get("code") or ""),
                "title": str(case.get("title") or ""),
                "module": str(case.get("module") or ""),
                "priority": str(case.get("priority") or ""),
                "status": str(case.get("status") or ""),
            }
            job_row = self._generation_job_row_by_id(
                conn,
                str(job["job_id"]),
                tenant_id,
                project_id,
                version_id,
                str(job["owner_id"]),
            )
            batches = (
                [b for b in _json_loads(job_row["batches_json"], []) if isinstance(b, dict)]
                if job_row is not None
                else []
            )
            batch = self._find_batch(batches, int(job["batch_index"]))
            if job_row is not None and batch is not None and str(batch.get("status") or "pending") == "pending":
                result = dict(batch.get("result") or {})
                recorded: dict[str, dict[str, Any]] = {
                    str(item.get("id")): item
                    for item in (result.get("caseChanges") or [])
                    if isinstance(item, dict) and item.get("id")
                }
                recorded[str(notice["id"])] = notice
                result["caseChanges"] = list(recorded.values())
                batch["result"] = result
                conn.execute(
                    "UPDATE ai_generation_jobs SET batches_json = ?, updated_at = ? WHERE id = ?",
                    (_dumps(batches), _utc_now(), str(job["job_id"])),
                )
        return {"deleted": True, "case": notice}


    def delete_cases_batch(
        self, tenant_id: str, project_id: str, *, ids: Any
    ) -> dict[str, Any]:
        """Delete many selected cases in one transaction.

        Ids that are no longer in this project (already deleted from another page) are reported
        in `skipped` instead of failing the whole batch, so a stale selection still clears the
        rows it can. Stored AI suggestions die with their case, exactly like the single path.
        """
        clean_ids = _clean_string_list(ids, "ids", limit=MAX_BATCH_DELETE, required=True)
        deleted: list[dict[str, str]] = []
        skipped: list[dict[str, str]] = []
        with self._write_conn() as conn:
            for case_id in clean_ids:
                row = conn.execute(
                    "SELECT code FROM cases WHERE id = ? AND tenant_id = ? AND project_id = ?",
                    (case_id, tenant_id, project_id),
                ).fetchone()
                if row is None:
                    skipped.append({"id": case_id, "reason": "not_found"})
                    continue
                conn.execute("DELETE FROM cases WHERE id = ?", (case_id,))
                self._clear_improve_suggestions(conn, tenant_id, project_id, case_id)
                deleted.append({"id": case_id, "code": str(row["code"])})
        return {"deleted": deleted, "skipped": skipped}

    @staticmethod
    def _review_target(row: sqlite3.Row, action: str, lang: str) -> str:
        """The status an action moves the case to; the single transition table for both paths."""
        if action not in REVIEW_ACTIONS:
            raise StoreError("invalid_input", "评审动作必须是 submit / approve / reject。")
        current = str(row["status"])
        target = REVIEW_TRANSITIONS.get((current, action))
        if target is None:
            raise StoreError(
                "invalid_transition",
                _msg(lang, "invalid_transition", status=current, action=action),
            )
        return target

    def review_case(
        self,
        tenant_id: str,
        project_id: str,
        case_id: str,
        *,
        action: str,
        actor: str,
        lang: str = "zh",
    ) -> dict[str, Any]:
        now = _utc_now()
        with self._write_conn() as conn:
            row = self._load_case_row(conn, tenant_id, project_id, case_id)
            target = self._review_target(row, action, lang)
            history = [h for h in _json_loads(row["history_json"], []) if isinstance(h, dict)]
            history = history[-(MAX_HISTORY - 1) :]
            history.append(
                {"at": now, "by": actor, "action": action, "note": _msg(lang, "review." + action)}
            )
            conn.execute(
                "UPDATE cases SET status = ?, history_json = ?, updated_at = ? WHERE id = ?",
                (target, _dumps(history), now, case_id),
            )
            return self._read_case(conn, tenant_id, project_id, case_id)

    def review_cases_batch(
        self,
        tenant_id: str,
        project_id: str,
        *,
        ids: Any,
        action: str,
        actor: str,
        lang: str = "zh",
    ) -> dict[str, Any]:
        """Apply one review action to many cases in a single transaction.

        Cases that are not in the project or whose current status does not allow the action are
        reported in `skipped` (not_found / invalid_transition) instead of failing the whole batch;
        the page shows the counts and refreshes those rows. Only the new statuses go back: the
        page already holds the rest of the row.
        """
        clean_ids = _clean_string_list(ids, "ids", limit=MAX_BATCH_REVIEW, required=True)
        if action not in REVIEW_ACTIONS:
            raise StoreError("invalid_input", "评审动作必须是 submit / approve / reject。")
        now = _utc_now()
        note = _msg(lang, "review." + action)
        updated: list[dict[str, str]] = []
        skipped: list[dict[str, str]] = []
        with self._write_conn() as conn:
            for case_id in clean_ids:
                row = conn.execute(
                    "SELECT * FROM cases WHERE id = ? AND tenant_id = ? AND project_id = ?",
                    (case_id, tenant_id, project_id),
                ).fetchone()
                if row is None:
                    skipped.append({"id": case_id, "code": "", "reason": "not_found"})
                    continue
                target = REVIEW_TRANSITIONS.get((str(row["status"]), action))
                if target is None:
                    skipped.append(
                        {"id": case_id, "code": str(row["code"]), "reason": "invalid_transition"}
                    )
                    continue
                history = [h for h in _json_loads(row["history_json"], []) if isinstance(h, dict)]
                history = history[-(MAX_HISTORY - 1) :]
                history.append({"at": now, "by": actor, "action": action, "note": note})
                conn.execute(
                    "UPDATE cases SET status = ?, history_json = ?, updated_at = ? WHERE id = ?",
                    (target, _dumps(history), now, case_id),
                )
                updated.append({"id": case_id, "code": str(row["code"]), "status": target})
        return {"updated": updated, "skipped": skipped}

    # ---------- AI case tools (tool-driven generation) ----------

    def _find_ai_duplicate(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        project_id: str,
        project_version_id: str,
        req_id: str,
        title: str,
        steps: list[Any],
        exclude_case_id: str = "",
    ) -> dict[str, Any] | None:
        """The existing case that already IS the one about to be created, or None.

        `exclude_case_id` lets `update_case` (AI tool saves) ask the same question about the
        case it is about to change: a case never duplicates itself.

        Scoped to the cases linking the same requirement (to the unlinked cases when the new
        case links none): the same title, or the very same steps — a rewritten title must not
        turn one scenario into two cases. Title / step text is compared ignoring case and
        whitespace, the same identity `norm_title` gives every other duplicate check.
        """
        signature = [
            (
                norm_title(str(step.get("action") or "")),
                norm_title(str(step.get("expected") or "")),
            )
            for step in steps
            if isinstance(step, dict)
        ]
        title_key = norm_title(title)
        where, params = self._scope(tenant_id, project_id, project_version_id)
        columns = "id, code, title, steps_json"
        if req_id:
            rows = conn.execute(
                f"SELECT {columns} FROM cases WHERE {where} "
                f"AND INSTR(requirement_ids_json, ?) > 0",
                [*params, _json_id_probe(req_id)],
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT {columns} FROM cases WHERE {where} AND requirement_ids_json = '[]'",
                params,
            ).fetchall()
        for row in rows:
            if exclude_case_id and str(row["id"]) == exclude_case_id:
                continue
            if norm_title(str(row["title"])) == title_key:
                return {"id": str(row["id"]), "code": str(row["code"]), "title": str(row["title"])}
            if signature:
                stored = [
                    (
                        norm_title(str(step.get("action") or "")),
                        norm_title(str(step.get("expected") or "")),
                    )
                    for step in _json_loads(row["steps_json"], [])
                    if isinstance(step, dict)
                ]
                if stored == signature:
                    return {
                        "id": str(row["id"]),
                        "code": str(row["code"]),
                        "title": str(row["title"]),
                    }
        return None

    def create_ai_case(
        self,
        *,
        tenant_id: str,
        project_id: str,
        project_version_id: str,
        data: dict[str, Any],
        actor: str,
        lang: str = "zh",
        job: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create one case a model wrote through its `create_test_case` tool.

        The case goes straight to `pending` with origin `ai`. The write is idempotent: a case of
        the same version that links the same requirement (or is unlinked, when this one is) and
        carries the same title, or the very same steps, is not created twice — a retried batch
        must not duplicate what its earlier attempt already saved. Inside a job (`job` = the tool
        call's `_host.aiJob` context) the case and its record on the batch are written in one
        transaction; a cancelled job or a closed batch refuses the write.

        Returns `{"created", "duplicate", "case"}`: `case` is the new case, or the existing one
        that made the call a duplicate.
        """
        now = _utc_now()
        with self._write_conn() as conn:
            values = self._case_fields(conn, tenant_id, project_id, data, creating=True)
            refs = values["requirement_ids"]
            duplicate = self._find_ai_duplicate(
                conn,
                tenant_id,
                project_id,
                project_version_id,
                refs[0]["id"] if refs else "",
                values["title"],
                values["steps"],
            )
            record: dict[str, Any] = {}
            if job is not None:
                record = {
                    "tenant_id": tenant_id,
                    "project_id": project_id,
                    "project_version_id": project_version_id,
                    "owner_id": str(job["owner_id"]),
                    "job_id": str(job["job_id"]),
                    "batch_index": int(job["batch_index"]),
                    "driver_id": str(job.get("driver_id") or ""),
                }
            if duplicate is not None:
                if record:
                    self._record_tool_write(
                        conn,
                        **record,
                        rejected={
                            "title": values["title"],
                            "reason": "duplicate",
                            "code": duplicate["code"],
                        },
                    )
                return {"created": False, "duplicate": True, "case": dict(duplicate)}
            case_id = self._insert_case(
                conn,
                tenant_id=tenant_id,
                project_id=project_id,
                project_version_id=project_version_id,
                values=values,
                origin="ai",
                status="pending",
                history=[
                    {"at": now, "by": actor, "action": "create", "note": _msg(lang, "ai_created")}
                ],
                actor=actor,
                now=now,
            )
            case = self._read_case(conn, tenant_id, project_id, case_id, brief=True)
            if record:
                # `saved` tells the job view to count this case even if its batch later fails or
                # is cancelled: the case exists whatever becomes of the batch.
                self._record_tool_write(
                    conn,
                    **record,
                    item={
                        "id": case["id"],
                        "code": case["code"],
                        "title": case["title"],
                        "module": case["module"],
                        "priority": case["priority"],
                        "requirement": refs[0] if refs else None,
                        "stepsCount": len(values["steps"]),
                        "saved": True,
                    },
                )
            return {"created": True, "duplicate": False, "case": case}

    def find_case(self, tenant_id: str, project_id: str, ref: str) -> dict[str, Any] | None:
        """A case of the project by id or by code — models refer to cases by code (`TC-0012`)."""
        text = str(ref or "").strip()
        if not text:
            return None
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT id FROM cases WHERE (id = ? OR code = ?) AND tenant_id = ? AND project_id = ?",
                (text, text, tenant_id, project_id),
            ).fetchone()
            if row is None:
                return None
            return self._read_case(conn, tenant_id, project_id, str(row["id"]))

    def apply_import(
        self,
        *,
        tenant_id: str,
        project_id: str,
        project_version_id: str,
        rows: Any,
        actor: str,
        lang: str = "zh",
    ) -> dict[str, Any]:
        """Create cases from the rows the page previewed; every row is validated again here.

        Imported cases are manually entered content, so they start approved. A row that fails
        validation is reported in `skipped` (with its sheet row number) instead of failing the
        whole import; the page already showed the same errors in the preview. A row whose title
        duplicates an existing case of the version (or an earlier row of this import) is skipped
        as `title_duplicate` instead of being created twice (WHTEST-1346); the preview marks the
        same rows with the same identity (`import_title_duplicates`).
        """
        if not isinstance(rows, list) or not rows:
            raise StoreError("nothing_to_import", "没有可导入的用例。")
        if len(rows) > MAX_IMPORT_ROWS:
            raise StoreError("too_many_rows", f"单次最多导入 {MAX_IMPORT_ROWS} 条用例。")
        now = _utc_now()
        note = _msg(lang, "imported")
        imported = 0
        skipped: list[dict[str, Any]] = []
        with self._write_conn() as conn:
            where, params = self._scope(tenant_id, project_id, project_version_id)
            known: dict[str, dict[str, str]] = {}
            for row in conn.execute(
                f"SELECT id, code, title FROM cases WHERE {where}", params
            ).fetchall():
                key = norm_title(str(row["title"]))
                if key and key not in known:
                    known[key] = {"id": str(row["id"]), "code": str(row["code"]), "title": str(row["title"])}
            for raw in rows:
                if not isinstance(raw, dict):
                    skipped.append({"row": None, "code": "invalid_input", "message": "导入行必须是对象。"})
                    continue
                row_no = raw.get("row")
                data = {key: raw.get(key) for key in EDITABLE_CASE_FIELDS}
                try:
                    values = self._case_fields(conn, tenant_id, project_id, data, creating=True)
                except StoreError as exc:
                    skipped.append({"row": row_no, "code": exc.code, "message": exc.message})
                    continue
                title_key = norm_title(str(values.get("title") or ""))
                hit = known.get(title_key)
                if hit is not None:
                    skipped.append(
                        {
                            "row": row_no,
                            "code": "title_duplicate",
                            "detail": hit["code"],
                            "message": _msg(lang, "skip_duplicate_title", code=hit["code"], title=hit["title"]),
                        }
                    )
                    continue
                case_id = self._insert_case(
                    conn,
                    tenant_id=tenant_id,
                    project_id=project_id,
                    project_version_id=project_version_id,
                    values=values,
                    origin="manual",
                    status="approved",
                    history=[{"at": now, "by": actor, "action": "create", "note": note}],
                    actor=actor,
                    now=now,
                )
                # File-internal duplicates: a later row with the same title is skipped against
                # the case this row just created.
                code_row = conn.execute("SELECT code FROM cases WHERE id = ?", (case_id,)).fetchone()
                known[title_key] = {
                    "id": case_id,
                    "code": str(code_row["code"]) if code_row is not None else "",
                    "title": str(values.get("title") or ""),
                }
                imported += 1
        return {"created": imported, "skipped": skipped}

    def import_title_duplicates(
        self,
        tenant_id: str,
        project_id: str,
        project_version_id: str,
        titles: Any,
    ) -> dict[str, dict[str, str]]:
        """Existing cases of the version whose title matches one of the import rows (WHTEST-1346).

        Keyed by the same `norm_title` identity every other duplicate check uses, so the preview
        marks exactly the rows `apply_import` will skip. Values carry id / code / title of the
        first matching existing case for the row-level hint.
        """
        if not isinstance(titles, list):
            return {}
        wanted: dict[str, dict[str, str]] = {}
        for title in titles:
            key = norm_title(str(title or ""))
            if key:
                wanted.setdefault(key, {})
        if not wanted:
            return {}
        where, params = self._scope(tenant_id, project_id, project_version_id)
        with self._read_conn() as conn:
            rows = conn.execute(
                f"SELECT id, code, title FROM cases WHERE {where}", params
            ).fetchall()
        for row in rows:
            key = norm_title(str(row["title"]))
            hit = wanted.get(key)
            if hit is not None and not hit:
                hit.update({"id": str(row["id"]), "code": str(row["code"]), "title": str(row["title"])})
        return {key: hit for key, hit in wanted.items() if hit}

    def apply_improve(
        self,
        tenant_id: str,
        project_id: str,
        case_id: str,
        *,
        fields: Any,
        summary: str = "",
        actor: str,
        lang: str = "zh",
    ) -> dict[str, Any]:
        if not isinstance(fields, dict):
            raise StoreError("invalid_input", "fields 必须是对象。")
        patch = {key: fields[key] for key in IMPROVABLE_CASE_FIELDS if fields.get(key) is not None}
        if not patch:
            raise StoreError("invalid_input", "没有可采纳的优化建议。")
        # update_case lists only the suggestions that really change something.
        return self.update_case(
            tenant_id,
            project_id,
            case_id,
            patch=patch,
            actor=actor,
            kind="improved",
            summary=_clean_text(summary, "优化说明", 500),
            lang=lang,
        )

    def _case_where(
        self,
        *,
        tenant_id: str,
        project_id: str,
        project_version_id: str | None,
        keyword: str,
        module: str,
        priority: str,
        status: str,
        requirement_id: str,
        origin: str,
        requirement_ids: list[str] | None = None,
        priorities: list[str] | None = None,
        statuses: list[str] | None = None,
        module_subtree: str = "",
        unclassified: bool = False,
        requirement_module: str = "",
        requirement_unlinked: bool = False,
        lang: str = "zh",
    ) -> _CaseWhere:
        """Filter clause shared by the case list and the CSV export (alias `c`), at three widths.

        `where` applies every filter; `base` leaves the module filters out (it is what `modules` /
        the module tree are computed from, so choosing a module never narrows its own options);
        `tree` leaves the module and requirement filters out (see `_case_tree`).

        `module_subtree` matches a directory and its descendants (the directory tree's selection);
        `unclassified` matches cases with no module. The single-value `module` stays exact-match
        for older callers.

        `requirement_module` is the requirement functional module the page's requirement tree
        selected: cases count as belonging to it either through a linked requirement of that
        module (`requirement_ids`, sent together with it) or through their own `module` field
        equal to the module name — a case saved with that module without linking any requirement
        must still show under the module node instead of sprouting a duplicate directory in the
        unlinked group (WHTEST-2254). Given without ids it narrows to the module field alone.

        `requirement_unlinked` keeps only cases with no linked requirement at all: the interop
        consumers' "unlinked" bucket is a dedicated query (WHTEST-2398), so it cannot starve
        behind the paged window. The worker rejects combining it with `requirement_id(s)`.
        """
        clauses = ["c.tenant_id = ?", "c.project_id = ?"]
        params: list[Any] = [tenant_id, project_id]
        if project_version_id:
            clauses.append("c.project_version_id = ?")
            params.append(project_version_id)
        if keyword:
            kw = f"%{_like_escape(keyword.lower())}%"
            # The module joins code / title: a case saved under a module must be findable by
            # searching that module's name (the page's search box is the quick "query" path).
            clauses.append(
                "(lower(c.code) LIKE ?" + _ESCAPE + " OR lower(c.title) LIKE ?" + _ESCAPE
                + " OR lower(c.module) LIKE ?" + _ESCAPE + ")"
            )
            params.extend([kw, kw, kw])
        # Enum filters take any letter case and are compared in the stored form: priorities are
        # stored upper-case (P0 / P1 / P2), status and origin lower-case. `priorities` / `statuses`
        # are the page's multi-select forms (any of the values matches); the single-value fields
        # stay for older callers and are unioned in.
        enum_filters = (
            ("priority", priority, priorities or (), VALID_PRIORITIES, str.upper),
            ("status", status, statuses or (), VALID_CASE_STATUSES, str.lower),
            ("origin", origin, (), VALID_CASE_ORIGINS, str.lower),
        )
        for column, raw, raw_many, valid, normalize in enum_filters:
            values: list[str] = []
            for candidate in ([raw] if raw else []) + list(raw_many):
                value = normalize(str(candidate).strip())
                if not value or value in values:
                    continue
                if value not in valid:
                    raise StoreError("invalid_input", _msg(lang, "filter." + column))
                values.append(value)
            if not values:
                continue
            clauses.append(f"c.{column} IN ({','.join('?' * len(values))})")
            params.extend(values)
        # Everything but the module and requirement filters: what the page's navigation tree is
        # computed from, so choosing a module / requirement never narrows the tree it chose from.
        tree_sql = " AND ".join(clauses)
        tree_params = list(params)
        req_module_name = canonical_module_path(requirement_module)
        if requirement_id or requirement_ids:
            # `requirementId` is the single-value form kept for older pages / external callers;
            # `requirementIds` filters by any of the selected requirements (the picker is
            # multi-select). Same rule as the write side (_clean_ref_id): ids match exactly.
            # requirement_ids_json is written by this store only, as a JSON array of snapshot
            # objects, so `$.id` is an exact key (a snapshot's `code` cannot match, nor can a
            # dropped legacy id string). One membership test over the array keeps the SQL flat
            # for a whole-document selection (hundreds of ids) instead of an INSTR OR chain.
            # Malformed legacy JSON reads as an empty array.
            req_ids: list[str] = []
            if requirement_id:
                req_ids.append(_clean_ref_id(requirement_id, "requirementId"))
            for raw_id in requirement_ids or []:
                text = str(raw_id or "").strip()
                if text:
                    req_ids.append(_clean_ref_id(text, "requirementIds"))
            ids = list(dict.fromkeys(req_ids))
            if ids:
                placeholders = ",".join("?" * len(ids))
                req_clause = (
                    "EXISTS (SELECT 1 FROM json_each("
                    "CASE WHEN json_valid(c.requirement_ids_json) "
                    "THEN c.requirement_ids_json ELSE '[]' END) je "
                    # Legacy string elements are not JSON objects: only their `$.id` can match,
                    # and json_extract on a scalar would raise (the CASE keeps it lazy).
                    "WHERE (CASE WHEN je.type = 'object' "
                    "THEN json_extract(je.value, '$.id') ELSE NULL END) "
                    f"IN ({placeholders}))"
                )
                if req_module_name:
                    # The requirement-module selection is satisfied by a linked requirement of
                    # that module OR by the case's own module field (WHTEST-2254).
                    req_clause = f"({req_clause} OR c.module = ?)"
                clauses.append(req_clause)
                params.extend(ids)
                if req_module_name:
                    params.append(req_module_name)
        elif req_module_name:
            clauses.append("c.module = ?")
            params.append(req_module_name)
        if requirement_unlinked:
            # Zero linked requirements = the unlinked bucket: requirement_ids_json is written by
            # this store only, and malformed legacy JSON reads as an empty array, so the length
            # test over the guarded array is exact. Same requirement-filter width as above: the
            # page's nav tree (captured earlier) is not narrowed by it.
            clauses.append(
                "json_array_length(CASE WHEN json_valid(c.requirement_ids_json) "
                "THEN c.requirement_ids_json ELSE '[]' END) = 0"
            )
        base_sql = " AND ".join(clauses)
        base_params = list(params)
        if module_subtree:
            subtree = normalize_module_path(module_subtree)
            if subtree:
                prefix = _module_child_prefix(subtree)
                clauses.append("(c.module = ? OR substr(c.module, 1, ?) = ?)")
                params.extend([subtree, len(prefix), prefix])
        if unclassified:
            clauses.append("c.module = ''")
        if module:
            placeholders, module_params = _module_filter(module)
            clauses.append(f"c.module IN ({placeholders})")
            params.extend(module_params)
        where_sql = " AND ".join(clauses)
        return _CaseWhere(where_sql, params, base_sql, base_params, tree_sql, tree_params)

    def _case_modules(
        self, conn: sqlite3.Connection, where_sql: str, params: list[Any]
    ) -> list[str]:
        return [
            str(m["module"])
            for m in conn.execute(
                f"SELECT DISTINCT c.module FROM cases c WHERE {where_sql} AND c.module != '' "
                "ORDER BY c.module",
                params,
            ).fetchall()
        ]

    @staticmethod
    def _registered_modules(
        conn: sqlite3.Connection,
        tenant_id: str,
        project_id: str,
        project_version_id: str | None = None,
    ) -> set[str]:
        """Directory names explicitly registered for the scope (empty directories included)."""
        clauses = ["tenant_id = ?", "project_id = ?"]
        params: list[Any] = [tenant_id, project_id]
        if project_version_id:
            clauses.append("project_version_id = ?")
            params.append(project_version_id)
        rows = conn.execute(
            f"SELECT DISTINCT name FROM case_modules WHERE {' AND '.join(clauses)}", params
        ).fetchall()
        return {str(row["name"] or "") for row in rows if str(row["name"] or "")}

    def list_modules(
        self,
        tenant_id: str,
        project_id: str,
        *,
        project_version_id: str | None = None,
    ) -> list[str]:
        """Module paths of the scope, sorted — the import template's dropdown candidates."""
        clauses = ["c.tenant_id = ?", "c.project_id = ?"]
        params: list[Any] = [tenant_id, project_id]
        if project_version_id:
            clauses.append("c.project_version_id = ?")
            params.append(project_version_id)
        with self._read_conn() as conn:
            names = set(self._case_modules(conn, " AND ".join(clauses), params))
            names |= self._registered_modules(conn, tenant_id, project_id, project_version_id)
        return sorted(names)

    # ---------- module directories (case_modules registry + cases.module paths) ----------

    @staticmethod
    def _module_directory_exists(
        conn: sqlite3.Connection,
        tenant_id: str,
        project_id: str,
        path: str,
        *,
        version_id: str | None = None,
    ) -> bool:
        """Whether the directory path (or one of its descendants) exists in the version scope."""
        scope = ["tenant_id = ?", "project_id = ?"]
        params: list[Any] = [tenant_id, project_id]
        if version_id:
            scope.append("project_version_id = ?")
            params.append(version_id)
        where = " AND ".join(scope)
        prefix = _module_child_prefix(path)
        width = len(prefix)
        if conn.execute(
            f"SELECT 1 FROM case_modules WHERE {where} "
            "AND (name = ? OR substr(name, 1, ?) = ?) LIMIT 1",
            [*params, path, width, prefix],
        ).fetchone() is not None:
            return True
        return conn.execute(
            f"SELECT 1 FROM cases WHERE {where} "
            "AND (module = ? OR substr(module, 1, ?) = ?) LIMIT 1",
            [*params, path, width, prefix],
        ).fetchone() is not None

    def module_directory_exists(
        self,
        tenant_id: str,
        project_id: str,
        path: str,
        *,
        version_id: str | None = None,
    ) -> bool:
        """Whether the directory path (or one below it) already exists in the scope.

        The case tools ask this before writing a `module` outside a generation job: a model
        binds cases to directories that are there, it never creates them.
        """
        with self._read_conn() as conn:
            return self._module_directory_exists(
                conn, tenant_id, project_id, path, version_id=version_id
            )

    def create_module(
        self, tenant_id: str, project_id: str, project_version_id: str, raw_name: Any
    ) -> dict[str, Any]:
        name = normalize_module_path(raw_name)
        if not name:
            raise StoreError("invalid_input", "模块名称不能为空。")
        now = _utc_now()
        module_id = _new_id("cm")
        with self._write_conn() as conn:
            if self._module_directory_exists(
                conn, tenant_id, project_id, name, version_id=project_version_id
            ):
                raise StoreError("duplicate_name", "模块已存在。")
            conn.execute(
                """
                INSERT INTO case_modules (
                    id, tenant_id, project_id, project_version_id, name, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (module_id, tenant_id, project_id, project_version_id, name, now, now),
            )
        return {"item": {"id": module_id, "name": name, "projectVersionId": project_version_id}}

    def rename_module(
        self, tenant_id: str, project_id: str, old_raw: Any, new_raw: Any
    ) -> dict[str, Any]:
        """Rename a module directory (and its subtree) across every version of the project.

        Module paths are organizational names shared by all versions (new versions clone cases
        with the same paths), so the rename follows the subtree in every version; cases keep
        their updated_at / history untouched (directory rename is not a case content edit).
        """
        old_name = normalize_module_path(old_raw)
        if not old_name:
            raise StoreError("invalid_input", "无目录不能重命名。")
        new_name = normalize_module_path(new_raw)
        if not new_name:
            raise StoreError("invalid_input", "模块名称不能为空。")
        now = _utc_now()
        with self._write_conn() as conn:
            if not self._module_directory_exists(conn, tenant_id, project_id, old_name):
                raise StoreError("not_found", "模块不存在。")
            if old_name == new_name:
                return {"name": new_name, "renamed": 0}
            if new_name.startswith(_module_child_prefix(old_name)):
                raise StoreError("invalid_input", "不能把模块移动到它自己的子模块下。")
            if self._module_directory_exists(conn, tenant_id, project_id, new_name):
                raise StoreError("duplicate_name", "目标模块已存在。")
            prefix = _module_child_prefix(old_name)
            width = len(prefix)
            cursor = conn.execute(
                """
                UPDATE cases
                SET module = CASE WHEN module = ? THEN ? ELSE ? || substr(module, ?) END
                WHERE tenant_id = ? AND project_id = ?
                  AND (module = ? OR substr(module, 1, ?) = ?)
                """,
                (
                    old_name,
                    new_name,
                    new_name,
                    len(old_name) + 1,
                    tenant_id,
                    project_id,
                    old_name,
                    width,
                    prefix,
                ),
            )
            conn.execute(
                """
                UPDATE case_modules
                SET name = CASE WHEN name = ? THEN ? ELSE ? || substr(name, ?) END,
                    updated_at = ?
                WHERE tenant_id = ? AND project_id = ?
                  AND (name = ? OR substr(name, 1, ?) = ?)
                """,
                (
                    old_name,
                    new_name,
                    new_name,
                    len(old_name) + 1,
                    now,
                    tenant_id,
                    project_id,
                    old_name,
                    width,
                    prefix,
                ),
            )
            renamed = int(cursor.rowcount or 0)
        return {"name": new_name, "renamed": renamed}

    def delete_module(
        self,
        tenant_id: str,
        project_id: str,
        raw_name: Any,
        *,
        version_id: str | None = None,
    ) -> dict[str, Any]:
        """Delete a module directory subtree together with the cases inside it.

        ``version_id`` scopes the cascade to that project version (same-named directories and
        cases of other versions survive); ``None`` deletes across every version of the project.
        ``removedCaseIds`` is bounded to MAX_DELETED_CASE_NOTICES (the linked-plugin notify cap);
        ``removedCases`` is the true count.
        """
        name = normalize_module_path(raw_name)
        if not name:
            raise StoreError("invalid_input", "无目录不能删除。")
        prefix = _module_child_prefix(name)
        width = len(prefix)
        version_clause = " AND project_version_id = ?" if version_id else ""
        version_params: list[Any] = [version_id] if version_id else []
        with self._write_conn() as conn:
            if not self._module_directory_exists(
                conn, tenant_id, project_id, name, version_id=version_id
            ):
                raise StoreError("not_found", "模块不存在。")
            ids = [
                str(row["id"])
                for row in conn.execute(
                    f"SELECT id FROM cases WHERE tenant_id = ? AND project_id = ?"
                    f"{version_clause} AND (module = ? OR substr(module, 1, ?) = ?)",
                    [tenant_id, project_id, *version_params, name, width, prefix],
                ).fetchall()
            ]
            for start in range(0, len(ids), MAX_DELETED_CASE_NOTICES):
                chunk = ids[start : start + MAX_DELETED_CASE_NOTICES]
                marks = ",".join("?" * len(chunk))
                conn.execute(f"DELETE FROM cases WHERE id IN ({marks})", chunk)
                conn.execute(
                    f"DELETE FROM ai_improve_suggestions WHERE tenant_id = ? AND project_id = ? "
                    f"AND case_id IN ({marks})",
                    [tenant_id, project_id, *chunk],
                )
                conn.execute(
                    f"DELETE FROM ai_improve_drafts WHERE tenant_id = ? AND project_id = ? "
                    f"AND case_id IN ({marks})",
                    [tenant_id, project_id, *chunk],
                )
            conn.execute(
                f"DELETE FROM case_modules WHERE tenant_id = ? AND project_id = ?"
                f"{version_clause} AND (name = ? OR substr(name, 1, ?) = ?)",
                [tenant_id, project_id, *version_params, name, width, prefix],
            )
        return {
            "removedCases": len(ids),
            "removedCaseIds": ids[:MAX_DELETED_CASE_NOTICES],
        }

    @staticmethod
    def _case_module_tree(
        conn: sqlite3.Connection,
        *,
        tenant_id: str,
        project_id: str,
        project_version_id: str | None,
    ) -> dict[str, Any]:
        """Per-module case counts (plus the unclassified bucket) for the directory tree.

        Scope-wide (tenant / project / version scope only): the directory tree is a navigation
        structure independent of the list's keyword / status / requirement filters, so it stays
        stable while filtering, and its counts are the true number of cases a directory delete
        would cascade. Registered empty directories ride along with count 0.
        """
        clauses = ["c.tenant_id = ?", "c.project_id = ?"]
        params: list[Any] = [tenant_id, project_id]
        if project_version_id:
            clauses.append("c.project_version_id = ?")
            params.append(project_version_id)
        counts: dict[str, int] = {}
        unclassified = 0
        for row in conn.execute(
            f"SELECT c.module AS module, COUNT(*) AS cnt FROM cases c WHERE {' AND '.join(clauses)} "
            "GROUP BY c.module",
            params,
        ).fetchall():
            name = str(row["module"] or "")
            count = int(row["cnt"] or 0)
            if name:
                counts[name] = count
            else:
                unclassified = count
        registered = TestCasesStore._registered_modules(
            conn, tenant_id, project_id, project_version_id
        )
        names = sorted(set(counts) | registered)
        return {
            "modules": [{"name": name, "count": counts.get(name, 0)} for name in names],
            "unclassified": unclassified,
        }

    @staticmethod
    def _case_tree(conn: sqlite3.Connection, where_sql: str, params: list[Any]) -> dict[str, Any]:
        """The linked requirements behind the filtered cases: the page's navigation index.

        One node per requirement (not per case): `count` is how many cases in the current scope
        link it, and the requirement's own coordinates (source document and module) ride along so
        the page can render its document → module → requirement tree without a second query per
        node. A change mark shows on the node when any of those cases carries it (deleted
        outweighs changed). Cases that link no requirement are not navigable by requirement and
        stay out. The node count is bounded so one response stays small: once the bound is reached
        no further node is added (rows are scanned in no particular order) and the tree says so
        through `truncated`.
        """
        nodes_by_id: dict[str, dict[str, Any]] = {}
        nodes = 0
        truncated = False
        rows = conn.execute(
            f"SELECT c.requirement_ids_json FROM cases c WHERE {where_sql}",
            params,
        )
        for row in rows:
            for ref in load_requirement_refs(row["requirement_ids_json"]):
                node = nodes_by_id.get(ref["id"])
                if node is None:
                    if nodes >= MAX_TREE_REQUIREMENT_NODES:
                        truncated = True
                        continue
                    nodes += 1
                    node = nodes_by_id[ref["id"]] = {
                        "id": ref["id"],
                        "code": ref["code"],
                        "title": ref["title"][:_TREE_TITLE_CHARS],
                        # The requirement's coordinates: the page groups its tree by them; "" for
                        # links saved before the page sent them (the page resolves those live).
                        "documentId": ref.get("documentId") or "",
                        "documentName": ref.get("documentName") or "",
                        "moduleId": ref.get("moduleId") or "",
                        "moduleName": ref.get("moduleName") or "",
                        "count": 0,
                        "change": "",
                    }
                node["count"] += 1
                mark = ref.get("change") or {}
                state = str(mark.get("state") or "")
                reason = str(mark.get("reason") or "")[:MAX_REF_CHANGE_REASON]
                if state == "deleted":
                    node["change"] = state
                    if reason:
                        node["changeReason"] = reason
                    else:
                        node.pop("changeReason", None)
                elif state == "changed" and node["change"] != "deleted":
                    if node["change"] != "changed":
                        node["change"] = state
                        if reason:
                            node["changeReason"] = reason
                        else:
                            node.pop("changeReason", None)
                    elif reason and not node.get("changeReason"):
                        node["changeReason"] = reason
        return {
            "requirements": sorted(
                nodes_by_id.values(), key=lambda item: (item["code"], item["id"])
            ),
            "truncated": truncated,
        }

    @staticmethod
    def _case_stats(
        conn: sqlite3.Connection, where_sql: str, params: list[Any]
    ) -> dict[str, int]:
        """Scope-wide counts behind the page's stat chips (`withStats` on cases/list).

        The three statuses are the stored values (write-side validated), so they always sum to
        `total`.
        """
        counts = {"pending": 0, "approved": 0, "rejected": 0}
        for row in conn.execute(
            f"SELECT c.status, COUNT(*) AS cnt FROM cases c WHERE {where_sql} GROUP BY c.status",
            params,
        ):
            key = str(row["status"] or "")
            if key in counts:
                counts[key] = int(row["cnt"])
        return {"total": sum(counts.values()), **counts}

    def list_cases(
        self,
        tenant_id: str,
        project_id: str,
        *,
        project_version_id: str | None = None,
        keyword: str = "",
        module: str = "",
        priority: str = "",
        status: str = "",
        requirement_id: str = "",
        origin: str = "",
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
        requirement_ids: list[str] | None = None,
        priorities: list[str] | None = None,
        statuses: list[str] | None = None,
        with_tree: bool = False,
        with_stats: bool = False,
        with_module_tree: bool = False,
        module_subtree: str = "",
        unclassified: bool = False,
        requirement_module: str = "",
        requirement_unlinked: bool = False,
        lang: str = "zh",
        sort_by: str = "",
        sort_dir: str = "",
    ) -> dict[str, Any]:
        where = self._case_where(
            tenant_id=tenant_id,
            project_id=project_id,
            project_version_id=project_version_id,
            keyword=keyword,
            module=module,
            priority=priority,
            status=status,
            requirement_id=requirement_id,
            origin=origin,
            requirement_ids=requirement_ids,
            priorities=priorities,
            statuses=statuses,
            module_subtree=module_subtree,
            unclassified=unclassified,
            requirement_module=requirement_module,
            requirement_unlinked=requirement_unlinked,
            lang=lang,
        )
        # Dashboard counts answer the whole scope (tenant / project / version), not the current
        # keyword / module / status filters: the page's stat chips set those filters on click,
        # so the counts must stay stable while a filter they set is on.
        scope_where = (
            self._case_where(
                tenant_id=tenant_id,
                project_id=project_id,
                project_version_id=project_version_id,
                keyword="",
                module="",
                priority="",
                status="",
                requirement_id="",
                origin="",
                lang=lang,
            )
            if with_stats
            else None
        )
        safe_page, safe_size = _page_args(page, page_size)
        order_sql = _case_order_sql(sort_by, sort_dir)
        with self._read_conn() as conn:
            total = int(
                conn.execute(
                    f"SELECT COUNT(*) AS cnt FROM cases c WHERE {where.where}", where.params
                ).fetchone()["cnt"]
            )
            rows = conn.execute(
                f"""
                SELECT c.* FROM cases c WHERE {where.where}
                ORDER BY {order_sql}
                LIMIT ? OFFSET ?
                """,
                [*where.params, safe_size, (safe_page - 1) * safe_size],
            ).fetchall()
            module_names = set(self._case_modules(conn, where.base, where.base_params))
            module_names |= self._registered_modules(
                conn, tenant_id, project_id, project_version_id
            )
            modules = sorted(module_names)
            tree = (
                self._case_tree(conn, where.tree, where.tree_params) if with_tree else None
            )
            module_tree = (
                self._case_module_tree(
                    conn,
                    tenant_id=tenant_id,
                    project_id=project_id,
                    project_version_id=project_version_id,
                )
                if with_module_tree
                else None
            )
            stats = (
                self._case_stats(conn, scope_where.where, scope_where.params)
                if scope_where is not None
                else None
            )
        items: list[dict[str, Any]] = []
        for r in rows:
            items.append(self._case_item(r, brief=True))
        result: dict[str, Any] = {
            "items": items,
            "total": total,
            "page": safe_page,
            "pageSize": safe_size,
            "modules": modules,
        }
        if tree is not None:
            # Only the page asks for the tree (`withTree`); other consumers of cases/list keep
            # the lean response.
            result["tree"] = tree
        if stats is not None:
            # Same lean-response rule as the tree: only the page asks for the chips (`withStats`).
            result["stats"] = stats
        if module_tree is not None:
            # Directory tree index (`withModuleTree`): per-path counts + the unclassified bucket.
            result["moduleTree"] = module_tree
        return result

    def iter_cases(
        self,
        tenant_id: str,
        project_id: str,
        *,
        project_version_id: str | None = None,
        keyword: str = "",
        module: str = "",
        priority: str = "",
        status: str = "",
        requirement_id: str = "",
        origin: str = "",
        max_rows: int = 5000,
        requirement_ids: list[str] | None = None,
        priorities: list[str] | None = None,
        statuses: list[str] | None = None,
        module_subtree: str = "",
        unclassified: bool = False,
        requirement_module: str = "",
        requirement_unlinked: bool = False,
        lang: str = "zh",
    ) -> list[dict[str, Any]]:
        """Unpaginated full rows for the CSV export (same filters as list_cases)."""
        where = self._case_where(
            tenant_id=tenant_id,
            project_id=project_id,
            project_version_id=project_version_id,
            keyword=keyword,
            module=module,
            priority=priority,
            status=status,
            requirement_id=requirement_id,
            origin=origin,
            requirement_ids=requirement_ids,
            priorities=priorities,
            statuses=statuses,
            module_subtree=module_subtree,
            unclassified=unclassified,
            requirement_module=requirement_module,
            requirement_unlinked=requirement_unlinked,
            lang=lang,
        )
        with self._read_conn() as conn:
            rows = conn.execute(
                f"""
                SELECT c.* FROM cases c WHERE {where.where}
                ORDER BY CAST(substr(c.code, 4) AS INTEGER), c.id
                LIMIT ?
                """,
                [*where.params, max_rows],
            ).fetchall()
        return [self._case_item(r) for r in rows]

    def case_summaries_for_requirements(
        self,
        tenant_id: str,
        project_id: str,
        req_ids: list[str],
        *,
        project_version_id: str | None = None,
        limit_per_requirement: int = 12,
    ) -> dict[str, list[dict[str, Any]]]:
        """Existing cases per linked requirement: title, preconditions and steps.

        Fed into the generation prompt so the model can tell which scenarios are already covered
        (a handwritten case with a different title still shares its steps) and only add the rest.
        """
        result: dict[str, list[dict[str, Any]]] = {req_id: [] for req_id in req_ids}
        where, params = self._scope(tenant_id, project_id, project_version_id)
        rows = self._select_cases_by_requirements(
            where,
            params,
            req_ids,
            columns="requirement_ids_json, code, title, preconditions, steps_json",
        )
        for row in rows:
            summary = {
                "code": str(row["code"]),
                "title": str(row["title"]),
                "preconditions": str(row["preconditions"] or ""),
                "steps": [
                    {
                        "action": str(step.get("action") or ""),
                        "expected": str(step.get("expected") or ""),
                    }
                    for step in _json_loads(row["steps_json"], [])
                    if isinstance(step, dict)
                ],
            }
            for ref in load_requirement_refs(row["requirement_ids_json"]):
                bucket = result.get(ref["id"])
                if bucket is not None and len(bucket) < limit_per_requirement:
                    bucket.append(summary)
        return result

    def case_usage_for_requirements(
        self,
        tenant_id: str,
        project_id: str,
        req_ids: list[str],
        *,
        project_version_id: str,
        titles_per_requirement: int = 10,
        title_max_chars: int = 80,
    ) -> dict[str, dict[str, Any]]:
        """Existing case count (and a few titles) per linked requirement, for the AI picker.

        One scoped pass over the cases linked to any of `req_ids`: counts are exact; titles are
        the first `titles_per_requirement` in case-code order and clipped for the tooltip.
        """
        result: dict[str, dict[str, Any]] = {
            req_id: {"count": 0, "titles": []} for req_id in req_ids
        }
        if not req_ids:
            return result
        where, params = self._scope(tenant_id, project_id, project_version_id)
        rows = self._select_cases_by_requirements(
            where, params, req_ids, columns="requirement_ids_json, title"
        )
        for row in rows:
            title = str(row["title"])
            clipped = title[:title_max_chars] + ("…" if len(title) > title_max_chars else "")
            for ref_id in {ref["id"] for ref in load_requirement_refs(row["requirement_ids_json"])}:
                bucket = result.get(ref_id)
                if bucket is None:
                    continue
                bucket["count"] += 1
                if len(bucket["titles"]) < titles_per_requirement:
                    bucket["titles"].append(clipped)
        return result

    def _select_cases_by_requirements(
        self,
        where: str,
        params: list[Any],
        req_ids: list[str],
        *,
        columns: str,
        order_by: str = "code",
    ) -> list[sqlite3.Row]:
        if not req_ids:
            return []
        probes = " OR ".join(["INSTR(requirement_ids_json, ?) > 0"] * len(req_ids))
        with self._read_conn() as conn:
            return conn.execute(
                f"SELECT {columns} FROM cases WHERE {where} AND ({probes}) ORDER BY {order_by}",
                [*params, *[_json_id_probe(r) for r in req_ids]],
            ).fetchall()

    def list_cases_by_requirements(
        self,
        tenant_id: str,
        project_id: str,
        req_ids: Any,
        *,
        project_version_id: str | None = None,
        limit_per_requirement: Any = DEFAULT_LINKED_CASES_PER_REQUIREMENT,
        lang: str = "zh",
    ) -> dict[str, Any]:
        """The cases linked to each of several requirements (the requirement list of another plugin).

        One call answers for a whole page of requirements. Every requested id gets an entry, empty
        when nothing links to it; `total` counts every linked case in the version scope while
        `cases` keeps at most `limit_per_requirement` of them (lowest case codes first) and the ids
        whose list was cut are reported in `truncated`. A case linking several requested
        requirements is listed under each of them.
        """
        ids = _lookup_requirement_ids(req_ids, lang)
        limit = _linked_cases_limit(limit_per_requirement, lang)
        where, params = self._scope(tenant_id, project_id, project_version_id)
        rows = self._select_cases_by_requirements(
            where,
            params,
            ids,
            columns=self._LINKED_CASE_COLUMNS,
            order_by="CAST(substr(code, 4) AS INTEGER), id",
        )
        by_requirement: dict[str, dict[str, Any]] = {
            req_id: {"total": 0, "cases": []} for req_id in ids
        }
        for row in rows:
            summary: dict[str, Any] | None = None
            for ref in load_requirement_refs(row["requirement_ids_json"]):
                entry = by_requirement.get(ref["id"])
                if entry is None:
                    continue
                entry["total"] += 1
                if len(entry["cases"]) < limit:
                    if summary is None:
                        summary = _linked_case_summary(row)
                    entry["cases"].append(summary)
        return {
            "byRequirement": by_requirement,
            "truncated": [
                req_id
                for req_id, entry in by_requirement.items()
                if entry["total"] > len(entry["cases"])
            ],
        }

    # ---------- library ----------

    def clone_from_version(
        self,
        *,
        tenant_id: str,
        project_id: str,
        to_version_id: str,
        from_version_id: str,
        from_version_label: str,
        actor: str,
        lang: str = "zh",
    ) -> dict[str, Any]:
        """Copy the cases of another version into the current (empty) one.

        Copies get fresh ids and fresh project-wide codes; a case's linked-requirement snapshot
        travels along unchanged (the reference points at the requirement in the provider plugin,
        not at a local row).
        """
        if to_version_id == from_version_id:
            raise StoreError("invalid_input", _msg(lang, "clone_same_version"))
        now = _utc_now()
        note = _msg(lang, "cloned", version=from_version_label)
        with self._write_conn() as conn:
            where, params = self._scope(tenant_id, project_id, to_version_id)
            occupied = int(
                conn.execute(
                    f"SELECT COUNT(*) AS cnt FROM cases WHERE {where}", params
                ).fetchone()["cnt"]
            )
            if occupied:
                raise StoreError("version_not_empty", _msg(lang, "version_not_empty"))
            src_where, src_params = self._scope(tenant_id, project_id, from_version_id)
            case_rows = conn.execute(
                f"SELECT * FROM cases WHERE {src_where} ORDER BY code", src_params
            ).fetchall()
            for src in case_rows:
                history = [h for h in _json_loads(src["history_json"], []) if isinstance(h, dict)]
                history.append({"at": now, "by": actor, "action": "clone", "note": note})
                conn.execute(
                    """
                    INSERT INTO cases (
                        id, tenant_id, project_id, project_version_id, code, title, module, priority,
                        requirement_ids_json, preconditions, steps_json, status, tags_json, remark,
                        origin, history_json, created_by, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        _new_id("tc"),
                        tenant_id,
                        project_id,
                        to_version_id,
                        self._next_code(conn, tenant_id, project_id, "TC"),
                        str(src["title"]),
                        str(src["module"]),
                        str(src["priority"]),
                        # The linked-requirement snapshot is copied verbatim, legacy strings included.
                        str(src["requirement_ids_json"]),
                        str(src["preconditions"]),
                        str(src["steps_json"]),
                        str(src["status"]),
                        str(src["tags_json"]),
                        str(src["remark"]),
                        str(src["origin"]),
                        _dumps(history[-MAX_HISTORY:]),
                        actor,
                        now,
                        now,
                    ),
                )
            # Empty directories registered in the source version travel along, like cases do.
            module_rows = conn.execute(
                f"SELECT name FROM case_modules WHERE {src_where}", src_params
            ).fetchall()
            for row in module_rows:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO case_modules (
                        id, tenant_id, project_id, project_version_id, name, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (_new_id("cm"), tenant_id, project_id, to_version_id, str(row["name"]), now, now),
                )
        return {"cases": len(case_rows)}

    # ---------- AI generation jobs ----------

    @staticmethod
    def _job_status(batches: list[dict[str, Any]]) -> str:
        """Derived job status: anything still queued keeps it running; otherwise the strongest
        terminal marker wins (cancelled > interrupted > failed > done)."""
        statuses = [str(batch.get("status") or "pending") for batch in batches]
        if any(status not in ("done", "failed", "interrupted", "cancelled") for status in statuses):
            return "running"
        if "cancelled" in statuses:
            return "cancelled"
        if "interrupted" in statuses:
            return "interrupted"
        return "partial" if "failed" in statuses else "done"

    @staticmethod
    def _generation_job_view(row: sqlite3.Row, *, include_items: bool = True) -> dict[str, Any]:
        """The one place a job row becomes the API view (progress, batches, flattened results).

        Items / rejected / warnings of done batches are concatenated in batch order; warnings are
        deduplicated while keeping their first-seen order. `include_items=False` serves the
        summary sent by parse / batch-failure responses (which carry their own items) and the
        compact progress polls (`ai/job-get` with `summary`), where the generated drafts are the
        bulk and the page renders only batch status (WHTEST-1288).
        """
        requirements = [
            r for r in _json_loads(row["requirements_json"], []) if isinstance(r, dict)
        ]
        batches = [b for b in _json_loads(row["batches_json"], []) if isinstance(b, dict)]
        codes = {str(r.get("id")): str(r.get("code") or "") for r in requirements}
        items: list[Any] = []
        rejected: list[Any] = []
        warnings: list[str] = []
        seen_warnings: set[str] = set()
        case_changes: dict[str, dict[str, Any]] = {}
        batch_views: list[dict[str, Any]] = []
        done = failed = interrupted = cancelled = 0
        for batch in batches:
            status = str(batch.get("status") or "pending")
            result = batch.get("result") if isinstance(batch.get("result"), dict) else {}
            batch_items = [i for i in result.get("items") or [] if isinstance(i, dict)]
            requirement_ids = [str(x) for x in batch.get("requirementIds") or []]
            if status == "done":
                done += 1
                items.extend(batch_items)
                rejected.extend(r for r in result.get("rejected") or [] if isinstance(r, dict))
                for warning in result.get("warnings") or []:
                    text = str(warning)
                    if text not in seen_warnings:
                        seen_warnings.add(text)
                        warnings.append(text)
            elif status == "failed":
                failed += 1
            elif status == "interrupted":
                interrupted += 1
            elif status == "cancelled":
                cancelled += 1
            if status != "done":
                # Tool-mode records (`saved`) are real cases whatever became of their batch:
                # a failed / cancelled / interrupted turn keeps what its earlier tool calls wrote.
                items.extend(i for i in batch_items if i.get("saved") is True)
            # Tool updates file what they changed under their batch whatever its outcome (the
            # change itself already stands); a repeated case keeps its last notice.
            for change in result.get("caseChanges") or []:
                if isinstance(change, dict) and change.get("id"):
                    case_changes[str(change["id"])] = change
            raw_index = batch.get("index")
            # index 0 is falsy: accept it explicitly, and fall back to the position on bad data.
            index = (
                raw_index
                if isinstance(raw_index, int) and not isinstance(raw_index, bool)
                else len(batch_views)
            )
            batch_views.append(
                {
                    "index": index,
                    "status": status,
                    "requirementIds": requirement_ids,
                    "codes": [codes.get(req_id, "") for req_id in requirement_ids],
                    "error": str(batch.get("error") or ""),
                    "itemCount": len(batch_items),
                }
            )
        view: dict[str, Any] = {
            "id": str(row["id"]),
            "status": TestCasesStore._job_status(batches),
            "driverId": str(row["driver_id"]),
            "language": str(row["language"] or "zh"),
            # Server-driven runner bookkeeping: the page shows whether results already landed in
            # the case list, and surfaces applyError instead of pretending nothing happened.
            "applied": bool(row["applied"]),
            "appliedCount": int(row["applied_count"] or 0),
            "applyError": str(row["apply_error"] or ""),
            "createdAt": str(row["created_at"]),
            "updatedAt": str(row["updated_at"]),
            "progress": {
                "requirementCount": len(requirements),
                "batchCount": len(batches),
                "doneBatches": done,
                "failedBatches": failed,
                "interruptedBatches": interrupted,
                "cancelledBatches": cancelled,
                "pendingBatches": len(batches) - done - failed - interrupted - cancelled,
                "itemCount": len(items),
                "rejectedCount": len(rejected),
            },
            "batches": batch_views,
            "requirements": [
                {
                    "id": str(req.get("id") or ""),
                    "code": str(req.get("code") or ""),
                    "title": str(req.get("title") or ""),
                }
                for req in requirements
            ],
            "rejected": rejected,
            "warnings": warnings,
            # What the job's tool updates changed, for the page to forward once the job
            # settles (WHTEST-1444); capped at the provider's own notify limit.
            "caseChanges": list(case_changes.values())[-MAX_CASE_CHANGES :],
        }
        if include_items:
            view["items"] = items
        return view

    def _generation_job_row(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        project_id: str,
        project_version_id: str,
        owner_id: str,
    ) -> sqlite3.Row | None:
        """The owner's single job for one project version (the newest row, defensively)."""
        return conn.execute(
            "SELECT * FROM ai_generation_jobs WHERE tenant_id = ? AND project_id = ? "
            "AND project_version_id = ? AND owner_id = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (tenant_id, project_id, project_version_id, owner_id),
        ).fetchone()

    def _generation_job_row_by_id(
        self,
        conn: sqlite3.Connection,
        job_id: str,
        tenant_id: str,
        project_id: str,
        project_version_id: str,
        owner_id: str,
    ) -> sqlite3.Row | None:
        # Every lookup pins the full four-tuple: a job id from another user / version must 404.
        return conn.execute(
            "SELECT * FROM ai_generation_jobs WHERE id = ? AND tenant_id = ? AND project_id = ? "
            "AND project_version_id = ? AND owner_id = ?",
            (job_id, tenant_id, project_id, project_version_id, owner_id),
        ).fetchone()

    @staticmethod
    def _check_job_driver(row: sqlite3.Row, driver_id: str) -> None:
        # A newer page may have taken the job over (job-resume). Results from the old page must not
        # mix into the job, so a non-empty driver that no longer matches is refused.
        if driver_id and str(row["driver_id"]) != driver_id:
            raise StoreError(
                "job_superseded", "生成任务已被新的页面接管，本次结果不再写入。"
            )

    @staticmethod
    def _find_batch(
        batches: list[dict[str, Any]], batch_index: int
    ) -> dict[str, Any] | None:
        """Locate a batch by its stored index; rows written before an index existed fall back to
        the list position so older jobs stay usable."""
        for batch in batches:
            index = batch.get("index")
            if isinstance(index, int) and not isinstance(index, bool) and index == batch_index:
                return batch
        if 0 <= batch_index < len(batches):
            return batches[batch_index]
        return None

    def tool_job_batch(
        self,
        *,
        tenant_id: str,
        project_id: str,
        owner_id: str,
        job_id: str,
        batch_index: int,
    ) -> dict[str, Any] | None:
        """The batch a tool call belongs to (`_host.aiJob`): its version and requirement snapshots.

        The job owner is the user the host scoped the call to, so another user's job id reads as
        "no such job". The version is what lets a tool write without the page passing one.
        """
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT id, project_version_id, driver_id, batches_json, requirements_json "
                "FROM ai_generation_jobs WHERE id = ? AND tenant_id = ? AND project_id = ? "
                "AND owner_id = ?",
                (job_id, tenant_id, project_id, owner_id),
            ).fetchone()
        if row is None:
            return None
        batches = [b for b in _json_loads(row["batches_json"], []) if isinstance(b, dict)]
        batch = self._find_batch(batches, batch_index)
        if batch is None:
            raise StoreError("invalid_input", "生成任务的批次序号无效。")
        requirement_ids = [str(x) for x in batch.get("requirementIds") or []]
        by_id = {
            str(req.get("id")): req
            for req in _json_loads(row["requirements_json"], [])
            if isinstance(req, dict)
        }
        return {
            "jobId": str(row["id"]),
            "versionId": str(row["project_version_id"]),
            "driverId": str(row["driver_id"]),
            "batchStatus": str(batch.get("status") or "pending"),
            "jobStatus": self._job_status(batches),
            "requirements": [dict(by_id[req_id]) for req_id in requirement_ids if req_id in by_id],
        }

    def _record_tool_write(
        self,
        conn: sqlite3.Connection,
        *,
        tenant_id: str,
        project_id: str,
        project_version_id: str,
        owner_id: str,
        job_id: str,
        batch_index: int,
        driver_id: str,
        item: dict[str, Any] | None = None,
        rejected: dict[str, Any] | None = None,
    ) -> None:
        """File what a job's tool wrote under its batch, in the same transaction as the write.

        The record is what the job view counts (`progress.itemCount`), so it must never disagree
        with the cases that exist. A cancelled job or a closed batch refuses the write: the case
        and its record stand or fall together.
        """
        row = self._generation_job_row_by_id(
            conn, job_id, tenant_id, project_id, project_version_id, owner_id
        )
        if row is None:
            raise StoreError("job_not_found", "生成任务不存在或已失效。")
        self._check_job_driver(row, driver_id)
        batches = [b for b in _json_loads(row["batches_json"], []) if isinstance(b, dict)]
        self._reject_cancelled_job(batches)
        batch = self._find_batch(batches, batch_index)
        if batch is None or str(batch.get("status") or "pending") != "pending":
            raise StoreError("job_batch_closed", "该批次已经结束，不再写入用例。")
        result = dict(batch.get("result") or {})
        result["items"] = [*(result.get("items") or []), *([item] if item else [])]
        result["rejected"] = [*(result.get("rejected") or []), *([rejected] if rejected else [])]
        batch["result"] = result
        conn.execute(
            "UPDATE ai_generation_jobs SET batches_json = ?, updated_at = ? WHERE id = ?",
            (_dumps(batches), _utc_now(), job_id),
        )

    def close_generation_batch(
        self,
        *,
        tenant_id: str,
        project_id: str,
        project_version_id: str,
        owner_id: str,
        job_id: str,
        batch_index: int,
        driver_id: str,
    ) -> dict[str, Any] | None:
        """Tool mode: the batch's model turn is over — mark it done with what its tools wrote.

        The cases exist already; this only closes the batch so the job can settle, and turns the
        duplicates its tools reported into one `duplicates:N` warning for the page.
        """
        now = _utc_now()
        with self._write_conn() as conn:
            row = self._generation_job_row_by_id(
                conn, job_id, tenant_id, project_id, project_version_id, owner_id
            )
            if row is None:
                return None
            batches = [b for b in _json_loads(row["batches_json"], []) if isinstance(b, dict)]
            if self._job_status(batches) == "cancelled":
                # The user stopped the job while this turn was still running: a late report must
                # not reopen the batch. What its tools saved until then stays on the batch.
                return self._generation_job_view(row)
            self._check_job_driver(row, driver_id)
            batch = self._find_batch(batches, batch_index)
            if batch is None:
                raise StoreError("invalid_input", "生成任务的批次序号无效。")
            if str(batch.get("status") or "pending") == "pending":
                result = dict(batch.get("result") or {})
                rejected = [r for r in result.get("rejected") or [] if isinstance(r, dict)]
                duplicates = sum(1 for r in rejected if r.get("reason") == "duplicate")
                if duplicates:
                    result["warnings"] = [
                        *(result.get("warnings") or []),
                        f"duplicates:{duplicates}",
                    ]
                if not result.get("items") and not rejected:
                    # 批次回合正常结束但一条用例都没写（也没有重复拒绝记录）：多半是模型没调
                    # 写入工具（输出被上游截断、自行跳过）。留一条可翻译的警告，页面与工具
                    # 结果不再对「成功了 0 条」静默（WHTEST-2348）。
                    result["warnings"] = [*(result.get("warnings") or []), "no_writes"]
                batch["result"] = result
                batch["status"] = "done"
                batch["error"] = ""
                conn.execute(
                    "UPDATE ai_generation_jobs SET batches_json = ?, status = ?, updated_at = ? "
                    "WHERE id = ? AND tenant_id = ? AND project_id = ? AND project_version_id = ? "
                    "AND owner_id = ?",
                    (
                        _dumps(batches),
                        self._job_status(batches),
                        now,
                        job_id,
                        tenant_id,
                        project_id,
                        project_version_id,
                        owner_id,
                    ),
                )
                fresh = self._generation_job_row_by_id(
                    conn, job_id, tenant_id, project_id, project_version_id, owner_id
                )
                assert fresh is not None
                row = fresh
            # Anything else (already done, or failed through a late failure report) is left as is.
            return self._generation_job_view(row)

    def record_generation_case_changes(
        self,
        *,
        tenant_id: str,
        project_id: str,
        project_version_id: str,
        owner_id: str,
        job_id: str,
        batch_index: int,
        changes: list[dict[str, Any]],
    ) -> None:
        """File what a job's tool updates changed under their batch (WHTEST-1444).

        Pure notification bookkeeping: the case change itself already stands by the time this
        runs, so a job that is gone or a batch that is no longer open is skipped instead of
        failing the tool call. A repeated case keeps its last notice (the latest save wins);
        the job view merges the batches' notices for the page to forward once it settles.
        """
        notices = [change for change in changes if isinstance(change, dict) and change.get("id")]
        if not notices:
            return
        with self._write_conn() as conn:
            row = self._generation_job_row_by_id(
                conn, job_id, tenant_id, project_id, project_version_id, owner_id
            )
            if row is None:
                return
            batches = [b for b in _json_loads(row["batches_json"], []) if isinstance(b, dict)]
            batch = self._find_batch(batches, batch_index)
            if batch is None or str(batch.get("status") or "pending") != "pending":
                return
            result = dict(batch.get("result") or {})
            recorded: dict[str, dict[str, Any]] = {
                str(item.get("id")): item
                for item in (result.get("caseChanges") or [])
                if isinstance(item, dict) and item.get("id")
            }
            for change in notices:
                recorded[str(change["id"])] = change
            result["caseChanges"] = list(recorded.values())
            batch["result"] = result
            conn.execute(
                "UPDATE ai_generation_jobs SET batches_json = ?, updated_at = ? WHERE id = ?",
                (_dumps(batches), _utc_now(), job_id),
            )

    def create_generation_job(
        self,
        *,
        tenant_id: str,
        project_id: str,
        project_version_id: str,
        owner_id: str,
        driver_id: str,
        requirements: list[dict[str, Any]],
        batch_size: int,
        language: str = "zh",
    ) -> dict[str, Any]:
        """Start a generation job for its initiator, replacing that owner's previous job.

        One owner keeps at most one job per project version (old row and new row change in the
        same transaction), so re-opening the dialog always sees the current task.
        """
        size = max(1, int(batch_size))
        requirement_ids = [str(req["id"]) for req in requirements]
        batches = [
            {
                "index": index,
                "requirementIds": requirement_ids[start : start + size],
                "status": "pending",
                "error": "",
                "result": {"items": [], "rejected": [], "warnings": []},
            }
            for index, start in enumerate(range(0, len(requirement_ids), size))
        ]
        now = _utc_now()
        with self._write_conn() as conn:
            conn.execute(
                "DELETE FROM ai_generation_jobs WHERE tenant_id = ? AND project_id = ? "
                "AND project_version_id = ? AND owner_id = ?",
                (tenant_id, project_id, project_version_id, owner_id),
            )
            conn.execute(
                """
                INSERT INTO ai_generation_jobs (
                    id, tenant_id, project_id, project_version_id, owner_id, status, driver_id,
                    requirements_json, batches_json, language, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _new_id("j"),
                    tenant_id,
                    project_id,
                    project_version_id,
                    owner_id,
                    self._job_status(batches),
                    driver_id,
                    _dumps(requirements),
                    _dumps(batches),
                    "en" if str(language).lower() == "en" else "zh",
                    now,
                    now,
                ),
            )
            row = self._generation_job_row(
                conn, tenant_id, project_id, project_version_id, owner_id
            )
            # A row was just inserted inside this transaction.
            assert row is not None
            return self._generation_job_view(row)

    def get_generation_job(
        self,
        tenant_id: str,
        project_id: str,
        project_version_id: str,
        owner_id: str,
        *,
        include_items: bool = True,
    ) -> dict[str, Any] | None:
        with self._read_conn() as conn:
            row = self._generation_job_row(
                conn, tenant_id, project_id, project_version_id, owner_id
            )
        return self._generation_job_view(row, include_items=include_items) if row is not None else None

    def generation_batch(
        self,
        *,
        tenant_id: str,
        project_id: str,
        project_version_id: str,
        owner_id: str,
        job_id: str,
        batch_index: int,
    ) -> dict[str, Any] | None:
        """One stored batch for prompt building / parsing: page driver + full requirement snapshots."""
        with self._read_conn() as conn:
            row = self._generation_job_row_by_id(
                conn, job_id, tenant_id, project_id, project_version_id, owner_id
            )
        if row is None:
            return None
        batches = [b for b in _json_loads(row["batches_json"], []) if isinstance(b, dict)]
        batch = self._find_batch(batches, batch_index)
        if batch is None:
            raise StoreError("invalid_input", "生成任务的批次序号无效。")
        requirement_ids = [str(x) for x in batch.get("requirementIds") or []]
        by_id = {
            str(req.get("id")): req
            for req in _json_loads(row["requirements_json"], [])
            if isinstance(req, dict)
        }
        return {
            "driverId": str(row["driver_id"]),
            "batchStatus": str(batch.get("status") or "pending"),
            "requirements": [dict(by_id[req_id]) for req_id in requirement_ids if req_id in by_id],
        }

    def resume_generation_job(
        self,
        *,
        tenant_id: str,
        project_id: str,
        project_version_id: str,
        owner_id: str,
        job_id: str,
        driver_id: str,
        retry_failed: bool = False,
    ) -> dict[str, Any] | None:
        """Hand the job to the current page: interrupted batches go back to pending.

        An empty `driver_id` (the server-driven page's 「继续生成 / 重试保存」 action) never
        rewrites an existing lease: the server runner driving the job must keep passing the
        driver check on its parses, otherwise its in-flight batch would be abandoned and
        re-generated for nothing (WHTEST-1287). Only an explicit claim takes the job over.
        """
        now = _utc_now()
        with self._write_conn() as conn:
            row = self._generation_job_row_by_id(
                conn, job_id, tenant_id, project_id, project_version_id, owner_id
            )
            if row is None:
                return None
            batches = [b for b in _json_loads(row["batches_json"], []) if isinstance(b, dict)]
            if self._job_status(batches) == "cancelled":
                # Cancellation is terminal: a late page must not revive a job the user stopped.
                raise StoreError("job_cancelled", "生成任务已取消，请重新开始。")
            for batch in batches:
                status = str(batch.get("status") or "pending")
                if status in ("running", "interrupted"):
                    batch["status"] = "pending"
                    # 中断原因（WHTEST-2348）只属于那一次暂停；批次重新排队后不能带着旧
                    # 原因出现在新一次运行的视图里。
                    batch["error"] = ""
                elif retry_failed and status == "failed":
                    batch["status"] = "pending"
                    batch["error"] = ""
            # A resumed job will produce (or re-apply) results again: any previous apply
            # bookkeeping is stale, so the runner must apply the settled view once more.
            claimed_driver = driver_id or str(row["driver_id"])
            conn.execute(
                "UPDATE ai_generation_jobs SET driver_id = ?, batches_json = ?, status = ?, "
                "applied = 0, applied_count = 0, apply_error = '', "
                "updated_at = ? WHERE id = ? AND tenant_id = ? AND project_id = ? "
                "AND project_version_id = ? AND owner_id = ?",
                (
                    claimed_driver,
                    _dumps(batches),
                    self._job_status(batches),
                    now,
                    job_id,
                    tenant_id,
                    project_id,
                    project_version_id,
                    owner_id,
                ),
            )
            fresh = self._generation_job_row_by_id(
                conn, job_id, tenant_id, project_id, project_version_id, owner_id
            )
            assert fresh is not None
            return self._generation_job_view(fresh)

    def interrupt_generation_job(
        self,
        *,
        tenant_id: str,
        project_id: str,
        project_version_id: str,
        owner_id: str,
        job_id: str,
        stale_seconds: float = 90.0,
        reason: str = "",
    ) -> dict[str, Any] | None:
        """Mark a queued job as interrupted after its driving page is gone.

        A page that loads a running job calls this before showing the paused state: the job is no
        longer being driven by a live page (page closed / system restart / AI stream stopped), and
        leaving it "running" would keep every later page in a fake generating state. The driver
        heartbeats the job; a job touched within `stale_seconds` is still alive and is left alone
        (WHTEST-1238). A live old page may still finish in-flight batches; interruption never
        blocks later result writes. A non-empty `reason` (WHTEST-2348) is written onto each
        interrupted batch's error so the page can show why the job paused.
        """
        now = _utc_now()
        with self._write_conn() as conn:
            row = self._generation_job_row_by_id(
                conn, job_id, tenant_id, project_id, project_version_id, owner_id
            )
            if row is None:
                return None
            batches = [b for b in _json_loads(row["batches_json"], []) if isinstance(b, dict)]
            if self._job_status(batches) != "running":
                return self._generation_job_view(row)
            if stale_seconds > 0:
                age = _seconds_since_iso(str(row["updated_at"]))
                if age is not None and age < stale_seconds:
                    # 驱动页还在心跳：这是另一页的活跃任务，不能误标中断。
                    return self._generation_job_view(row)
            interrupt_reason = str(reason or "")[:500]
            for batch in batches:
                if str(batch.get("status") or "pending") in ("pending", "running"):
                    batch["status"] = "interrupted"
                    batch["error"] = interrupt_reason
            conn.execute(
                "UPDATE ai_generation_jobs SET batches_json = ?, status = ?, updated_at = ? "
                "WHERE id = ? AND tenant_id = ? AND project_id = ? AND project_version_id = ? "
                "AND owner_id = ?",
                (
                    _dumps(batches),
                    self._job_status(batches),
                    now,
                    job_id,
                    tenant_id,
                    project_id,
                    project_version_id,
                    owner_id,
                ),
            )
            fresh = self._generation_job_row_by_id(
                conn, job_id, tenant_id, project_id, project_version_id, owner_id
            )
            assert fresh is not None
            return self._generation_job_view(fresh)

    def heartbeat_generation_job(
        self,
        *,
        tenant_id: str,
        project_id: str,
        project_version_id: str,
        owner_id: str,
        job_id: str,
        driver_id: str,
    ) -> dict[str, Any] | None:
        """Refresh a running job's `updated_at` so other pages know its driver is alive.

        Only the current driver may heartbeat; a stale page after a takeover gets `job_superseded`
        and stops. Settled jobs are returned unchanged (the timer may race the final result).
        """
        now = _utc_now()
        with self._write_conn() as conn:
            row = self._generation_job_row_by_id(
                conn, job_id, tenant_id, project_id, project_version_id, owner_id
            )
            if row is None:
                return None
            batches = [b for b in _json_loads(row["batches_json"], []) if isinstance(b, dict)]
            if self._job_status(batches) != "running":
                return self._generation_job_view(row)
            self._check_job_driver(row, driver_id)
            conn.execute(
                "UPDATE ai_generation_jobs SET updated_at = ? "
                "WHERE id = ? AND tenant_id = ? AND project_id = ? AND project_version_id = ? "
                "AND owner_id = ?",
                (
                    now,
                    job_id,
                    tenant_id,
                    project_id,
                    project_version_id,
                    owner_id,
                ),
            )
            fresh = self._generation_job_row_by_id(
                conn, job_id, tenant_id, project_id, project_version_id, owner_id
            )
            assert fresh is not None
            return self._generation_job_view(fresh)

    def cancel_generation_job(
        self,
        *,
        tenant_id: str,
        project_id: str,
        project_version_id: str,
        owner_id: str,
        job_id: str,
        driver_id: str,
    ) -> dict[str, Any] | None:
        """Stop every unfinished batch and keep the completed results.

        A running job belongs to the page driving it, so a stale page cannot cancel a job another
        page has taken over (job_superseded). Cancellation is terminal for `resume`: late parse /
        failure writes are refused with `job_cancelled`, so an aborted model call cannot sneak its
        result into a job the user already stopped.
        """
        now = _utc_now()
        with self._write_conn() as conn:
            row = self._generation_job_row_by_id(
                conn, job_id, tenant_id, project_id, project_version_id, owner_id
            )
            if row is None:
                return None
            batches = [b for b in _json_loads(row["batches_json"], []) if isinstance(b, dict)]
            status = self._job_status(batches)
            if status not in ("running", "interrupted"):
                return self._generation_job_view(row)
            if status == "running" and driver_id and str(row["driver_id"]) != driver_id:
                raise StoreError(
                    "job_superseded", "生成任务正由其他页面执行，本次未取消。"
                )
            for batch in batches:
                if str(batch.get("status") or "pending") != "done":
                    batch["status"] = "cancelled"
                    batch["error"] = ""
            conn.execute(
                "UPDATE ai_generation_jobs SET batches_json = ?, status = ?, updated_at = ? "
                "WHERE id = ? AND tenant_id = ? AND project_id = ? AND project_version_id = ? "
                "AND owner_id = ?",
                (
                    _dumps(batches),
                    self._job_status(batches),
                    now,
                    job_id,
                    tenant_id,
                    project_id,
                    project_version_id,
                    owner_id,
                ),
            )
            fresh = self._generation_job_row_by_id(
                conn, job_id, tenant_id, project_id, project_version_id, owner_id
            )
            assert fresh is not None
            return self._generation_job_view(fresh)

    @staticmethod
    def _reject_cancelled_job(batches: list[dict[str, Any]]) -> None:
        if TestCasesStore._job_status(batches) == "cancelled":
            raise StoreError("job_cancelled", "生成任务已取消，本次结果不再写入。")

    def set_generation_batch_failed(
        self,
        *,
        tenant_id: str,
        project_id: str,
        project_version_id: str,
        owner_id: str,
        job_id: str,
        batch_index: int,
        error: str,
        driver_id: str = "",
    ) -> dict[str, Any] | None:
        """Record a page-side batch failure (model error / retries exhausted)."""
        now = _utc_now()
        with self._write_conn() as conn:
            row = self._generation_job_row_by_id(
                conn, job_id, tenant_id, project_id, project_version_id, owner_id
            )
            if row is None:
                return None
            self._check_job_driver(row, driver_id)
            batches = [b for b in _json_loads(row["batches_json"], []) if isinstance(b, dict)]
            self._reject_cancelled_job(batches)
            batch = self._find_batch(batches, batch_index)
            if batch is None:
                raise StoreError("invalid_input", "生成任务的批次序号无效。")
            batch["status"] = "failed"
            batch["error"] = str(error or "")[:500]
            conn.execute(
                "UPDATE ai_generation_jobs SET batches_json = ?, status = ?, updated_at = ? "
                "WHERE id = ? AND tenant_id = ? AND project_id = ? AND project_version_id = ? "
                "AND owner_id = ?",
                (
                    _dumps(batches),
                    self._job_status(batches),
                    now,
                    job_id,
                    tenant_id,
                    project_id,
                    project_version_id,
                    owner_id,
                ),
            )
            fresh = self._generation_job_row_by_id(
                conn, job_id, tenant_id, project_id, project_version_id, owner_id
            )
            assert fresh is not None
            return self._generation_job_view(fresh)

    def discard_generation_job(
        self,
        *,
        tenant_id: str,
        project_id: str,
        project_version_id: str,
        owner_id: str,
        job_id: str,
        driver_id: str,
    ) -> None:
        """Delete the job; discarding a job that is already gone is a success (idempotent).

        A running job belongs to the page driving it: another tab's discard must not delete it
        (job_superseded). A settled job (done / partial) may be discarded from any page of its
        owner, so refresh / reopen after the page id changed still works.
        """
        with self._write_conn() as conn:
            row = self._generation_job_row_by_id(
                conn, job_id, tenant_id, project_id, project_version_id, owner_id
            )
            if row is None:
                return
            # A running job belongs to the driver that claimed it. An empty driver is not a
            # claim (server-driven pages create with an empty driver before the runner claims),
            # so it must never be accepted as the owner.
            if str(row["status"]) == "running" and (
                not driver_id or str(row["driver_id"]) != driver_id
            ):
                raise StoreError(
                    "job_superseded", "生成任务正由其他页面执行，本次未删除。"
                )
            conn.execute(
                "DELETE FROM ai_generation_jobs WHERE id = ? AND tenant_id = ? AND project_id = ? "
                "AND project_version_id = ? AND owner_id = ?",
                (job_id, tenant_id, project_id, project_version_id, owner_id),
            )

    def list_pending_generation_jobs(
        self, *, tenant_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Unfinished jobs for the server-driven runner's startup recovery.

        Returns running jobs (drive the remaining batches) and settled jobs whose results never
        reached the case list (apply + discard). Interrupted jobs are deliberately excluded: that
        state asks the user to decide, and a runner must not revive it on its own.
        """
        sql = (
            "SELECT id, tenant_id, project_id, project_version_id, owner_id, driver_id, status, "
            "language, applied, created_at, updated_at FROM ai_generation_jobs "
            "WHERE (status = 'running' "
            "OR (status IN ('done', 'partial', 'cancelled') AND applied = 0))"
        )
        params: list[Any] = []
        if tenant_id:
            sql += " AND tenant_id = ?"
            params.append(tenant_id)
        sql += " ORDER BY created_at ASC"
        with self._read_conn() as conn:
            rows = list(conn.execute(sql, params))
        return [
            {
                "id": str(row["id"]),
                "tenantId": str(row["tenant_id"]),
                "projectId": str(row["project_id"]),
                "projectVersionId": str(row["project_version_id"]),
                "ownerId": str(row["owner_id"]),
                "driverId": str(row["driver_id"]),
                "status": str(row["status"]),
                "language": str(row["language"] or "zh"),
                "applied": bool(row["applied"]),
                "createdAt": str(row["created_at"]),
                "updatedAt": str(row["updated_at"]),
            }
            for row in rows
        ]

    def mark_generation_job_applied(
        self,
        *,
        tenant_id: str,
        project_id: str,
        project_version_id: str,
        owner_id: str,
        job_id: str,
        driver_id: str,
        applied: bool,
        count: int = 0,
        error: str = "",
    ) -> dict[str, Any] | None:
        """Record whether the runner got the settled results into the case list."""
        now = _utc_now()
        with self._write_conn() as conn:
            row = self._generation_job_row_by_id(
                conn, job_id, tenant_id, project_id, project_version_id, owner_id
            )
            if row is None:
                return None
            # Only a live run needs the driver lease. A settled job (done / partial / cancelled)
            # may be applied by a fresh runner that never claimed it -- e.g. the page cancelled
            # while the job was queued, so `resume` answered `job_cancelled` and the runner went
            # straight to apply. Requiring the old driver here would loop forever.
            if str(row["status"]) == "running":
                self._check_job_driver(row, driver_id)
            conn.execute(
                "UPDATE ai_generation_jobs SET applied = ?, applied_count = ?, apply_error = ?, "
                "updated_at = ? WHERE id = ? AND tenant_id = ? AND project_id = ? "
                "AND project_version_id = ? AND owner_id = ?",
                (
                    1 if applied else 0,
                    max(0, int(count)),
                    "" if applied else str(error or "")[:500],
                    now,
                    job_id,
                    tenant_id,
                    project_id,
                    project_version_id,
                    owner_id,
                ),
            )
            fresh = self._generation_job_row_by_id(
                conn, job_id, tenant_id, project_id, project_version_id, owner_id
            )
            assert fresh is not None
            return self._generation_job_view(fresh)

    # ---------- AI improve suggestions ----------

    @staticmethod
    def _improve_view(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "caseId": str(row["case_id"]),
            "suggestions": [
                s for s in _json_loads(row["suggestions_json"], []) if isinstance(s, dict)
            ],
            "summary": str(row["summary"]),
            "warnings": [str(w) for w in _json_loads(row["warnings_json"], []) if str(w)],
            "updatedAt": str(row["updated_at"]),
        }

    @staticmethod
    def _clear_improve_suggestions(
        conn: sqlite3.Connection, tenant_id: str, project_id: str, case_id: str
    ) -> None:
        """A case's suggestions live only while its content is unchanged (all owners)."""
        conn.execute(
            "DELETE FROM ai_improve_suggestions WHERE tenant_id = ? AND project_id = ? "
            "AND case_id = ?",
            (tenant_id, project_id, case_id),
        )
        conn.execute(
            "DELETE FROM ai_improve_drafts WHERE tenant_id = ? AND project_id = ? "
            "AND case_id = ?",
            (tenant_id, project_id, case_id),
        )

    @staticmethod
    def _draft_suggestions(
        conn: sqlite3.Connection,
        tenant_id: str,
        project_id: str,
        case_id: str,
        owner_id: str,
    ) -> list[dict[str, Any]]:
        row = conn.execute(
            "SELECT suggestions_json FROM ai_improve_drafts WHERE tenant_id = ? AND project_id = ? "
            "AND case_id = ? AND owner_id = ?",
            (tenant_id, project_id, case_id, owner_id),
        ).fetchone()
        if row is None:
            return []
        return [s for s in _json_loads(row["suggestions_json"], []) if isinstance(s, dict)]

    def clear_improve_draft(
        self, *, tenant_id: str, project_id: str, owner_id: str, case_id: str
    ) -> None:
        """Drop the caller's in-progress suggestions before a new model turn starts."""
        with self._write_conn() as conn:
            conn.execute(
                "DELETE FROM ai_improve_drafts WHERE tenant_id = ? AND project_id = ? "
                "AND case_id = ? AND owner_id = ?",
                (tenant_id, project_id, case_id, owner_id),
            )

    def upsert_improve_draft_suggestion(
        self,
        *,
        tenant_id: str,
        project_id: str,
        owner_id: str,
        case_id: str,
        project_version_id: str = "",
        field: str,
        reason: str = "",
        value: Any,
    ) -> list[dict[str, Any]]:
        """Record one validated field suggestion in the caller's in-progress draft.

        Repeating the same field replaces the previous suggestion (the model may correct itself);
        suggestions are kept in the canonical field order so the result is deterministic.
        """
        now = _utc_now()
        with self._write_conn() as conn:
            items = [
                item
                for item in self._draft_suggestions(conn, tenant_id, project_id, case_id, owner_id)
                if str(item.get("field") or "") != field
            ]
            items.append({"field": field, "reason": reason, "value": value})
            order = {name: index for index, name in enumerate(IMPROVABLE_CASE_FIELDS)}
            items.sort(key=lambda item: order.get(str(item.get("field")), len(order)))
            conn.execute(
                """
                INSERT INTO ai_improve_drafts (
                    tenant_id, project_id, project_version_id, case_id, owner_id,
                    suggestions_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tenant_id, project_id, case_id, owner_id) DO UPDATE SET
                    project_version_id = excluded.project_version_id,
                    suggestions_json = excluded.suggestions_json,
                    updated_at = excluded.updated_at
                """,
                (
                    tenant_id,
                    project_id,
                    str(project_version_id or ""),
                    case_id,
                    owner_id,
                    _dumps(items),
                    now,
                ),
            )
            return items

    def finish_improve_suggestions(
        self,
        *,
        tenant_id: str,
        project_id: str,
        owner_id: str,
        case_id: str,
        project_version_id: str = "",
        summary: str = "",
    ) -> dict[str, Any]:
        """Promote the finished draft into the caller's saved suggestions in one transaction.

        The draft is cleared and the saved row is replaced even when the draft is empty, so a
        review that found no problems still remembers its summary and a later refresh does not
        replay an old run's advice.
        """
        now = _utc_now()
        with self._write_conn() as conn:
            suggestions = self._draft_suggestions(conn, tenant_id, project_id, case_id, owner_id)
            conn.execute(
                "DELETE FROM ai_improve_drafts WHERE tenant_id = ? AND project_id = ? "
                "AND case_id = ? AND owner_id = ?",
                (tenant_id, project_id, case_id, owner_id),
            )
            conn.execute(
                "DELETE FROM ai_improve_suggestions WHERE tenant_id = ? AND project_id = ? "
                "AND case_id = ? AND owner_id = ?",
                (tenant_id, project_id, case_id, owner_id),
            )
            conn.execute(
                """
                INSERT INTO ai_improve_suggestions (
                    tenant_id, project_id, project_version_id, case_id, owner_id,
                    suggestions_json, summary, warnings_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tenant_id,
                    project_id,
                    str(project_version_id or ""),
                    case_id,
                    owner_id,
                    _dumps(suggestions),
                    str(summary or ""),
                    _dumps([]),
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM ai_improve_suggestions WHERE tenant_id = ? AND project_id = ? "
                "AND case_id = ? AND owner_id = ?",
                (tenant_id, project_id, case_id, owner_id),
            ).fetchone()
            # The row was just written inside this transaction.
            assert row is not None
            return self._improve_view(row)

    def save_improve_suggestions(
        self,
        *,
        tenant_id: str,
        project_id: str,
        owner_id: str,
        case_id: str,
        project_version_id: str = "",
        suggestions: list[dict[str, Any]],
        summary: str = "",
        warnings: list[str] | None = None,
    ) -> dict[str, Any]:
        """Replace the caller's saved suggestions for one case (one row per owner × case).

        The case id already pins the version (ids are unique per case); the version column is
        kept like every other table of this store, not part of the lookup.
        """
        now = _utc_now()
        with self._write_conn() as conn:
            conn.execute(
                "DELETE FROM ai_improve_drafts WHERE tenant_id = ? AND project_id = ? "
                "AND case_id = ? AND owner_id = ?",
                (tenant_id, project_id, case_id, owner_id),
            )
            conn.execute(
                "DELETE FROM ai_improve_suggestions WHERE tenant_id = ? AND project_id = ? "
                "AND case_id = ? AND owner_id = ?",
                (tenant_id, project_id, case_id, owner_id),
            )
            conn.execute(
                """
                INSERT INTO ai_improve_suggestions (
                    tenant_id, project_id, project_version_id, case_id, owner_id,
                    suggestions_json, summary, warnings_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tenant_id,
                    project_id,
                    str(project_version_id or ""),
                    case_id,
                    owner_id,
                    _dumps(suggestions),
                    str(summary or ""),
                    _dumps(list(warnings or [])),
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM ai_improve_suggestions WHERE tenant_id = ? AND project_id = ? "
                "AND case_id = ? AND owner_id = ?",
                (tenant_id, project_id, case_id, owner_id),
            ).fetchone()
            # The row was just written inside this transaction.
            assert row is not None
            return self._improve_view(row)

    def get_improve_suggestions(
        self, tenant_id: str, project_id: str, owner_id: str, case_id: str
    ) -> dict[str, Any] | None:
        """The owner's saved suggestions for one case; a restore after refresh reads this."""
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM ai_improve_suggestions WHERE tenant_id = ? AND project_id = ? "
                "AND case_id = ? AND owner_id = ?",
                (tenant_id, project_id, case_id, owner_id),
            ).fetchone()
        return self._improve_view(row) if row is not None else None

    def clear_improve_suggestions(
        self, *, tenant_id: str, project_id: str, owner_id: str, case_id: str
    ) -> None:
        """Drop the caller's suggestions (idempotent; an empty save means nothing to remember)."""
        with self._write_conn() as conn:
            conn.execute(
                "DELETE FROM ai_improve_drafts WHERE tenant_id = ? AND project_id = ? "
                "AND case_id = ? AND owner_id = ?",
                (tenant_id, project_id, case_id, owner_id),
            )
            conn.execute(
                "DELETE FROM ai_improve_suggestions WHERE tenant_id = ? AND project_id = ? "
                "AND case_id = ? AND owner_id = ?",
                (tenant_id, project_id, case_id, owner_id),
            )
