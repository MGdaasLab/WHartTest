"""SQLite (WAL) data layer for the WHartTest API Testing plugin.

Every row carries ``tenant_id`` / ``project_id`` and every statement filters on both. A new
connection is opened per call; the module-level lock serializes writes between the request thread
and the background run thread (which persists progress after every executed item).
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from wharttest_plugin_sdk import SealUnavailable, plugin_data_dir, seal_secret, unseal_secret

from dataset import DatasetError, normalize_dataset
from executor import (
    MASK,
    PRIORITIES,
    InvalidInput,
    LoadedFile,
    _body_to_text,
    _flag,
    clean_content_type,
    clean_filename,
    is_valid_variable_name,
    merge_unified_post,
    normalize_assertions,
    normalize_extracts,
    normalize_method,
    normalize_request,
    post_rule_views,
)

DB_FILENAME = "api_testing.sqlite3"
DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200
# 树的全量取数上限：接口页的树一次拿整棵（Apifox 形态，翻页没有意义），超出按这个上限截断。
MAX_LIST_ALL = 2000
# Ids per ``IN (…)`` of a batched id lookup. SQLite's host-parameter ceiling is 999 before
# 3.32 and 32766 since; 400 clears the lower one with room for the scope parameters.
MAX_ID_LOOKUP = 400
# The statuses a linked test case can be in (its plugin's review states); unknown ones fall back
# to draft in the snapshot.
TEST_CASE_STATUSES = ("draft", "pending", "approved", "rejected")
# A change mark the Test Cases plugin left on a linked case (its notify export): the case was
# deleted, or content the test item / scenario was built from changed, after the link was made.
CASE_CHANGE_STATES = ("deleted", "changed")
# Case fields a `changed` notification may name. These are the Test Cases plugin's PUBLIC field
# names (the ones its API and history use), so the two plugins must agree on the spelling:
# tests/test_test_cases_bundled_plugin.py pins them against what its worker really sends.
CASE_CHANGE_FIELDS = (
    "title",
    "module",
    "priority",
    "preconditions",
    "steps",
    "requirementIds",
    "tags",
    "remark",
)
# …and the ones a linked test item / scenario is designed from. A change to only the other
# fields refreshes the stored snapshot; a change to one of these is what the mark is about.
CASE_CONTENT_FIELDS = ("title", "preconditions", "steps")
# A notification batch addresses cases by id; a page delete never removes more than a page.
MAX_CASE_CHANGE_NOTIFY = 200
# One mark stays small: it is repeated in every list row of the linked item.
MAX_CASE_CHANGE_FIELDS = 8
MAX_CASE_CHANGE_BY_CHARS = 80
RUN_ACTIVE_STATUSES = ("queued", "running")
RUN_FINAL_STATUSES = ("done", "cancelled", "failed")
API_SOURCES = ("manual", "openapi", "curl", "postman")
# ``plugin_meta`` key of the one-time legacy ``cases`` → ``test_items`` copy (see ``_migrate``).
_LEGACY_CASES_MARKER = "legacy_cases_migrated"
# ---- agent tools (manifest `aiTools`) and the generation that writes through them ----
DEFAULT_TOOL_PAGE_SIZE = 20
MAX_TOOL_PAGE_SIZE = 50
# De-duplication compares what the version already holds; these bound that scan. Beyond them the
# newest rows are compared and the oldest are not (a duplicate slips through, the save never fails).
MAX_DUPLICATE_ROWS = 2000
# The job view repeats what one generation produced; the counts stay exact past these caps.
MAX_JOB_VIEW_UNITS = 100
MAX_JOB_VIEW_REJECTIONS = 100
MAX_JOB_SUMMARY_CHARS = 2000
# A run only lives in the thread that executes it, so anything still "active" in the database
# when a worker starts belongs to a previous process that died mid-run.
_INTERRUPTED_MESSAGE = "插件进程重启，执行被中断"
# Summary columns only: the results live in the run_results table (one row per item), so no
# read path loads the old monolithic results_json column anymore — polling used to read
# hundreds of MB of JSON per page just to sort a list (WHTEST-832). scope_json rides along on
# list rows too: it is a tiny {itemIds, scenarioIds} and the list shows the composition.
_RUN_SUMMARY_COLUMNS = (
    "r.id, r.code, r.name, r.status, r.environment_id, r.environment_name, r.total, r.passed, "
    "r.failed, r.error, r.project_version_id, r.scope_json, r.created_at, r.started_at, r.finished_at"
)
_RUN_SELECT = f"SELECT {_RUN_SUMMARY_COLUMNS} FROM runs r"
# Single-run reads add the context the detail view and the export need (scope, error message,
# creator) but never results_json: the results come from get_run_results_page only — reading and
# parsing the monolithic column a second time just to discard it was the WHTEST-860 waste (and
# the legacy fallback there is the one read path that still touches results_json).
_RUN_CONTEXT_SELECT = (
    f"SELECT {_RUN_SUMMARY_COLUMNS}, r.scope_json, r.error_message, r.created_by FROM runs r"
)

# Shared by the request thread and the run thread; re-entrant so nested store calls stay safe.
_LOCK = threading.RLock()
# Shown on a job the pre-tool-mode JSON pipeline had parsed but never applied (WHTEST-1437).
_LEGACY_JSON_JOB_NOTE = "升级前生成的解析结果没有落库（旧版任务未保存）；请重新开始一次生成。"
# 接口用例必须挂接口（一次性迁移标记）：存量 api_id 为 NULL 的「独立用例」按同版本内
# method+path 唯一命中自动补绑，其余保留 NULL（不再展示，也不阻塞升级）。
_UNBOUND_BIND_MARKER = "unbound_items_bound_v1"


def _has_legacy_parsed_items(batches: list[dict[str, Any]]) -> bool:
    """Whether a batch still carries parsed rows of the pre-tool-mode JSON pipeline that no
    tool-mode re-run has replaced (WHTEST-1457: once a re-run wrote units, the job can settle)."""
    has_items = False
    has_units = False
    for batch in batches:
        if not isinstance(batch, dict):
            continue
        result = batch.get("result")
        if not isinstance(result, dict):
            continue
        items = result.get("items")
        if isinstance(items, list) and items:
            has_items = True
        if isinstance(result.get("units"), dict) and result["units"]:
            has_units = True
    return has_items and not has_units


def _recomputed_legacy_note(batches: list[dict[str, Any]]) -> str:
    """The legacy note a job should carry after its units changed.

    Any tool-mode unit supersedes the never-applied drafts of the old JSON pipeline, so the note
    is dropped as soon as one exists — not only when the next resume happens to recompute it:
    the runner's settle skips a job carrying the note, which made a retried batch show 「保存失败」
    once more even though its re-run had already written units (WHTEST-1472).
    """
    return _LEGACY_JSON_JOB_NOTE if _has_legacy_parsed_items(batches) else ""


class StoreError(Exception):
    """Domain validation / not-found / state error surfaced cleanly to the JSON-RPC layer.

    ``details`` rides along on the ``ok: false`` answer, which an agent reads: the write tools use
    it to name the row that made them refuse a save, so the model can fix its call.
    """

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details: dict[str, Any] = dict(details or {})


# ---------- small helpers ----------


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc_now_ms() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex[:12]}"


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _json_size(value: Any) -> int:
    """Serialized UTF-8 size, the same unit the worker's frame guard uses."""
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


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


def _require_text(raw: Any, label: str) -> str:
    text = str(raw or "").strip()
    if not text:
        raise StoreError("invalid_input", f"缺少{label}。")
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


def _order_by(
    sort_by: Any,
    sort_dir: Any,
    columns: dict[str, str],
    *,
    default: str,
    tiebreak: str,
) -> str:
    """Resolve a whitelisted server-side sort into an ORDER BY clause.

    Unknown (or absent) sort keys fall back to the endpoint's default order; a missing or
    unrecognised direction on a known key sorts ascending. The rowid tiebreaker keeps pages
    stable when the primary key has duplicates (no row may repeat or disappear across pages).
    """
    expr = columns.get(str(sort_by or "").strip())
    if not expr:
        return default
    direction = "DESC" if str(sort_dir or "").strip().lower() == "desc" else "ASC"
    return f"{expr} {direction}, {tiebreak} {direction}"


_MODEL_SORT_COLUMNS = {
    "name": "name COLLATE NOCASE",
    "fieldCount": "json_array_length(CASE WHEN json_valid(fields_json) THEN fields_json ELSE '[]' END)",
    "description": "description COLLATE NOCASE",
    "updatedAt": "updated_at",
}

_SCENARIO_SORT_COLUMNS = {
    "code": "s.code COLLATE NOCASE",
    "name": "s.name COLLATE NOCASE",
    "stepCount": (
        "(CASE WHEN json_valid(s.steps_json) AND json_array_length(s.steps_json) > 0 "
        "THEN json_array_length(s.steps_json) "
        "WHEN json_valid(s.item_ids_json) THEN json_array_length(s.item_ids_json) ELSE 0 END)"
    ),
    "description": "s.description COLLATE NOCASE",
    "updatedAt": "s.updated_at",
}

_RUN_SORT_COLUMNS = {
    "code": "r.code COLLATE NOCASE",
    "name": "r.name COLLATE NOCASE",
    "environmentName": "r.environment_name COLLATE NOCASE",
    "total": "r.total",
    "status": "r.status COLLATE NOCASE",
    # Mirrors _elapsed_ms: finished runs use the finished/started delta, active runs are still
    # counting from now; rows without a usable start time stay NULL.
    "durationMs": (
        "(CASE WHEN r.started_at IS NULL OR r.started_at = '' THEN NULL "
        "WHEN r.finished_at IS NOT NULL AND r.finished_at != '' THEN "
        "MAX(0, (julianday(r.finished_at) - julianday(r.started_at)) * 86400000.0) "
        "WHEN r.status IN ('queued', 'running') THEN "
        "MAX(0, (julianday('now') - julianday(r.started_at)) * 86400000.0) "
        "ELSE NULL END)"
    ),
    "createdAt": "r.created_at",
}

_SUITE_SORT_COLUMNS = {
    "code": "code COLLATE NOCASE",
    "name": "name COLLATE NOCASE",
    # The page renders the environment name, not its id, so sort by the same display value.
    "environment": (
        "COALESCE((SELECT e.name FROM environments e "
        "WHERE e.id = suites.environment_id AND e.tenant_id = suites.tenant_id "
        "AND e.project_id = suites.project_id), '') COLLATE NOCASE"
    ),
    "itemCount": "json_array_length(CASE WHEN json_valid(item_ids_json) THEN item_ids_json ELSE '[]' END)",
    "scenarioCount": "json_array_length(CASE WHEN json_valid(scenario_ids_json) THEN scenario_ids_json ELSE '[]' END)",
    "updatedAt": "updated_at",
}


MAX_DIRECTORY_CHARS = 200
# 数据模型（Swagger definitions / OpenAPI components.schemas 的导入产物）：字段表展平预算。
# 字段行与请求体字段说明同一形状（{name, type, required, description}），但模型是给「浏览」用的，
# 深度与条数都比请求体预览放宽（importers 侧共用这两个上限做 schema 展平）。
MAX_MODEL_FIELDS = 200
MAX_MODEL_FIELD_DEPTH = 4
MAX_IMPORT_MODELS = 200
# models/expand 一次展开的引用上限：文档 / 示例生成按接口行引用取模型，一个接口装不下这么多引用。
MAX_EXPAND_IDS = 100


def normalize_directory_path(raw: Any) -> str:
    """Normalize an API directory path (``A/B/C``); empty means the ungrouped bucket."""
    text = str(raw or "").strip()
    if not text:
        return ""
    parts = [part.strip() for part in text.replace("\\", "/").split("/")]
    parts = [part for part in parts if part]
    if not parts:
        return ""
    return "/".join(parts)[:MAX_DIRECTORY_CHARS]


def _child_prefix(path: str) -> str:
    """Exact case-sensitive descendant prefix of a directory path (``path/``)."""
    return f"{path}/"


def _parse_ts(text: str | None) -> datetime | None:
    if not text:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    return None


def _seconds_since_iso(text: str | None) -> float | None:
    parsed = _parse_ts(text)
    if parsed is None:
        return None
    return max(0.0, (datetime.now(UTC) - parsed).total_seconds())


def _elapsed_ms(started_at: str | None, finished_at: str | None, status: str) -> int | None:
    start = _parse_ts(started_at)
    if start is None:
        return None
    end = _parse_ts(finished_at)
    if end is None:
        end = datetime.now(UTC) if status in RUN_ACTIVE_STATUSES else None
    return max(0, int((end - start).total_seconds() * 1000)) if end else None


def _pass_rate(passed: int, total: int) -> int:
    return round(passed * 100 / total) if total else 0


def _validate_base_url(url: str) -> None:
    if any(ch.isspace() or ord(ch) < 0x20 for ch in url):
        raise StoreError("invalid_url", "Base URL 不能包含空白或控制字符。")
    try:
        parts = urlsplit(url)
        _ = parts.port
    except ValueError as exc:
        raise StoreError("invalid_url", "Base URL 格式不正确。") from exc
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise StoreError("invalid_url", "Base URL 必须是 http / https 开头的合法地址。")
    if parts.username is not None or parts.password is not None:
        raise StoreError("invalid_url", "Base URL 中不允许包含用户名或密码。")


# ---------- payload normalizers ----------


def _normalize_test_case(raw: Any) -> dict[str, str]:
    """Validate the read-only snapshot of the test case a test item is linked to.

    The page hands it over when the user picks a case in the Test Cases plugin (the same trust
    model as that plugin's own requirement snapshots); only the shape is checked here — the
    worker never asks the provider whether the case still exists.
    """
    if not isinstance(raw, dict):
        raise StoreError("invalid_input", "测试用例快照 testCase 必须是对象。")
    case_id = str(raw.get("id") or "").strip()
    if (
        not case_id
        or len(case_id) > 128
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in case_id)
    ):
        raise StoreError("invalid_input", "测试用例 ID 不合法。")
    priority = str(raw.get("priority") or "").strip().upper()
    status = str(raw.get("status") or "").strip().lower()
    return {
        "id": case_id,
        "code": str(raw.get("code") or "").strip()[:64],
        "title": _require_text(raw.get("title"), "测试用例标题")[:200],
        "module": str(raw.get("module") or "").strip()[:100],
        "priority": priority if priority in PRIORITIES else "P1",
        "status": status if status in TEST_CASE_STATUSES else "draft",
    }


def _load_case_mark(test_case: dict[str, Any] | None) -> dict[str, Any] | None:
    """The change mark stored on a linked-case snapshot, or None while the link is in sync.

    Only this store writes the mark, but snapshots written before it existed carry no ``change``
    member and a corrupt member must not make the row unreadable.
    """
    raw = test_case.get("change") if isinstance(test_case, dict) else None
    if not isinstance(raw, dict) or raw.get("state") not in CASE_CHANGE_STATES:
        return None
    fields = [str(field)[:32] for field in raw.get("fields") or [] if isinstance(field, str)]
    return {
        "state": str(raw["state"]),
        "at": str(raw.get("at") or ""),
        "fields": fields[:MAX_CASE_CHANGE_FIELDS],
        "by": str(raw.get("by") or "")[:MAX_CASE_CHANGE_BY_CHARS],
    }


def _linked_case_view(test_case: dict[str, Any] | None) -> dict[str, Any] | None:
    """A stored snapshot as the API shows it: the case fields plus its change mark, if any.

    The mark lives inside the snapshot column so it follows the link everywhere (one column, no
    migration); it is re-normalized here so a damaged mark never reaches the page.
    """
    if not isinstance(test_case, dict):
        return None
    view = dict(test_case)
    mark = _load_case_mark(test_case)
    if mark is None:
        view.pop("change", None)
    else:
        view["change"] = mark
    return view


def _norm_name(name: Any) -> str:
    """Name identity for duplicate checks: every kind of whitespace is ignored, so is case.

    Whitespace carries no meaning in a test title (least of all in Chinese, where it is often
    only a stray space): "登录 成功" and "登录成功" are the same name.
    """
    return "".join(str(name or "").split()).casefold()


def _pairs_signature(rows: Any) -> tuple[tuple[str, str], ...]:
    return tuple(
        sorted(
            (str(row.get("key") or "").lower(), str(row.get("value") or ""))
            for row in (rows if isinstance(rows, list) else [])
            if isinstance(row, dict) and row.get("enabled", True) is not False
        )
    )


def _auth_signature(auth: Any) -> tuple[Any, ...]:
    if not isinstance(auth, dict):
        return ("none",)
    kind = str(auth.get("type") or "none").strip().lower()
    if kind == "bearer":
        return ("bearer", str(auth.get("token") or ""))
    if kind == "basic":
        return ("basic", str(auth.get("username") or ""), str(auth.get("password") or ""))
    if kind == "apikey":
        return (
            "apikey",
            str(auth.get("key") or ""),
            str(auth.get("value") or ""),
            str(auth.get("in") or "header"),
        )
    return ("none",)


def _hooks_signature(rows: Any) -> tuple[tuple[Any, ...], ...]:
    """Enabled pre / post hooks in order: they change what the request does (waits, variables
    that later scenario steps read, scripts), so two items differing only here are different
    tests. SQL hooks contribute their statement text and result mapping (the script-text rule
    applies to them too)."""
    return tuple(
        (
            str(row.get("type") or ""),
            str(row.get("name") or ""),
            str(row.get("value") or ""),
            int(row.get("ms") or 0),
            str(row.get("code") or ""),
            str(row.get("sql") or ""),
            int(row.get("timeoutMs") or 0),
            str(row.get("resultVariable") or ""),
            tuple(
                (str(pair.get("column") or ""), str(pair.get("name") or ""))
                for pair in (row.get("columnVariables") or [])
                if isinstance(pair, dict)
            ),
            tuple(str(value) for value in (row.get("params") or [])),
        )
        for row in (rows if isinstance(rows, list) else [])
        if isinstance(row, dict) and row.get("enabled", True) is not False
    )


def _canonical_rule_shape(
    request: dict[str, Any],
    assertions: list[dict[str, Any]],
    extracts: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """签名 / 等价比较用的规范形：request.post 只留钩子，断言 / 提取统一走两数组。

    统一后置操作（post 带断言 / 提取项）与旧形态（post 只有钩子 + 顶层两数组）是同一份
    逻辑测试的两种存储形态，签名必须不随形态漂移；统一行里两数组是派生副本，以 post 为准。
    """
    post = request.get("post") if isinstance(request, dict) else None
    if not isinstance(post, list):
        return request, assertions, extracts
    hook_ops: list[dict[str, Any]] = []
    typed_asserts: list[dict[str, Any]] = []
    typed_extracts: list[dict[str, Any]] = []
    for op in post:
        if not isinstance(op, dict):
            continue
        op_type = op.get("type")
        if op_type == "assert":
            # enabled 参与规范形（WHTEST-2009）：只差规则启停的两条不是同一条。
            typed_asserts.append({k: v for k, v in op.items() if k != "type"})
        elif op_type == "extract":
            typed_extracts.append({k: v for k, v in op.items() if k != "type"})
        else:
            hook_ops.append(op)
    if typed_asserts or typed_extracts:
        request = {**request, "post": hook_ops}
        assertions, extracts = typed_asserts, typed_extracts
    return request, assertions, extracts


def _item_signature(
    api_id: str | None,
    request: dict[str, Any],
    assertions: list[dict[str, Any]],
    extracts: list[dict[str, Any]] | None = None,
) -> tuple[Any, ...]:
    """What makes two test items the same test: the call they make and what they check.

    Order-independent where the order does not matter (query / header pairs, assertions) and
    exact where it does (path, body). The name is left out on purpose: another wording of the
    same call is still the same test.
    """
    request, assertions, extracts = _canonical_rule_shape(request, assertions, extracts or [])
    return (
        api_id or "",
        str(request.get("method") or "").upper(),
        str(request.get("path") or ""),
        _pairs_signature(request.get("query")),
        _pairs_signature(request.get("headers")),
        _pairs_signature(request.get("pathParams")),
        _auth_signature(request.get("auth")),
        str(request.get("contentType") or "").lower(),
        str(request.get("bodyType") or ""),
        str(request.get("body") or "").strip(),
        _hooks_signature(request.get("pre")),
        _hooks_signature(request.get("post")),
        tuple(
            sorted(
                (
                    str(row.get("source") or ""),
                    str(row.get("property") or ""),
                    str(row.get("operator") or ""),
                    str(row.get("value") or ""),
                    str(row.get("enabled", True)),
                )
                for row in assertions
                if isinstance(row, dict)
            )
        ),
        # Extracts are part of the test (WHTEST-1462): reusing an item without them would leave
        # later {{variable}} references empty.
        tuple(
            sorted(
                (
                    str(row.get("variable") or ""),
                    str(row.get("source") or ""),
                    str(row.get("property") or ""),
                    str(row.get("enabled", True)),
                )
                for row in (extracts or [])
                if isinstance(row, dict)
            )
        ),
    )


def _row_item_signature(row: sqlite3.Row) -> tuple[Any, ...]:
    return _item_signature(
        str(row["api_id"]) if row["api_id"] else None,
        _loads(row["request_json"], {}),
        [a for a in _loads(row["assertions_json"], []) if isinstance(a, dict)],
        [e for e in _loads(row["extracts_json"], []) if isinstance(e, dict)],
    )


def _has_content(values: dict[str, Any]) -> bool:
    """Whether any value actually carries something (non-empty text / collection / number)."""
    for value in values.values():
        if isinstance(value, str):
            if value.strip():
                return True
        elif isinstance(value, (list, dict)):
            if value:
                return True
        elif value:
            return True
    return False


def _infer_body_type(body: Any, content_type: Any) -> str:
    """Infer request bodyType when an update supplies a non-empty body without an explicit bodyType."""
    ct = str(content_type or "").strip().lower()
    if "multipart/form-data" in ct:
        return "multipart"
    if "x-www-form-urlencoded" in ct:
        return "form"
    if "json" in ct:
        return "json"
    if isinstance(body, (dict, list)):
        return "json"
    text = str(body or "").strip()
    if text:
        try:
            json.loads(text)
            return "json"
        except (ValueError, TypeError):
            return "raw" if ct else "json"
    return "none"


def _merge_partial_request(
    base_request: dict[str, Any] | None,
    incoming_request: dict[str, Any],
    prefill: dict[str, Any] | None = None,
    *,
    drop_none: bool = False,
) -> dict[str, Any]:
    """Merge a partial request update onto an existing stored request.

    When the stored request has ``bodyType="none"`` and the update supplies a non-empty
    ``body`` without explicitly specifying ``bodyType``, automatically promote ``bodyType``
    instead of silently storing an unsent body (preserving WHTEST-2120 when ``bodyType="none"``
    is sent explicitly).
    """
    updates = (
        {k: v for k, v in incoming_request.items() if v is not None}
        if drop_none
        else dict(incoming_request)
    )
    if not (isinstance(base_request, dict) and base_request):
        return updates
    merged = {**base_request, **updates}
    has_explicit_body_type = bool(str(updates.get("bodyType") or "").strip())
    if not has_explicit_body_type and str(base_request.get("bodyType") or "").strip().lower() == "none":
        if "body" in updates:
            new_body = updates.get("body")
            has_body = (
                bool(new_body.strip())
                if isinstance(new_body, str)
                else bool(new_body)
            )
            if has_body:
                ct = updates.get("contentType") or base_request.get("contentType") or (prefill or {}).get("contentType")
                merged["bodyType"] = _infer_body_type(new_body, ct)
    return merged


def _normalize_request_input(raw: Any, prefill: dict[str, Any] | None) -> dict[str, Any]:
    """Store a test item's request, or ``{}`` while it is not configured yet.

    A linked item may be created — and saved again — before the page has a request to send, so an
    entirely empty definition without an API to prefill from is stored as ``{}`` instead of failing
    with "请求路径 path 不能为空". An empty method / path never overrides the API prefill.

    ``method`` / ``path`` / ``bodyType`` alone do not make a request (the editor sends the default
    verb and body mode even when nothing was configured). A definition that does carry content —
    body / query / headers / contentType — but no path still goes through ``normalize_request``, so
    it is rejected loudly instead of having those fields dropped.
    """
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise InvalidInput("请求定义 request 必须是对象。")
    cleaned = {key: value for key, value in raw.items() if value is not None}
    if not str(cleaned.get("path") or "").strip():
        cleaned.pop("path", None)
    if not str(cleaned.get("method") or "").strip():
        cleaned.pop("method", None)
    content = {
        key: value
        for key, value in cleaned.items()
        if key not in ("method", "path", "bodyType")
    }
    if prefill is None and "path" not in cleaned and not _has_content(content):
        return {}
    return normalize_request(cleaned, prefill)


def _normalize_entries(raw: Any, label: str, *, kind: str) -> list[dict[str, Any]]:
    """Normalize environment variables / headers into ``[{key, value, secret}]``."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise StoreError("invalid_input", f"{label}必须是数组。")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise StoreError("invalid_input", f"{label}第 {index + 1} 项必须是对象。")
        key = str(item.get("key") or "").strip()
        if not key:
            continue  # an empty row in the editor is simply dropped
        if kind == "variable" and not is_valid_variable_name(key):
            raise StoreError("invalid_input", f"{label}第 {index + 1} 项的名称不合法：{key[:40]}")
        if key.lower() in seen:
            raise StoreError("invalid_input", f"{label}第 {index + 1} 项的名称重复：{key[:40]}")
        seen.add(key.lower())
        value = "" if item.get("value") is None else str(item.get("value"))
        if value == MASK:
            # The mask is what list/get return for a secret: it means "not edited", never a value.
            value = ""
        out.append({"key": key[:200], "value": value[:4096], "secret": _to_bool(item.get("secret"))})
    if len(out) > 100:
        raise StoreError("invalid_input", f"{label}最多 100 项。")
    if sum(len(item["value"]) for item in out) > 100_000:
        # The whole environment travels back in one response: keep it far below the frame limit.
        raise StoreError("invalid_input", f"{label}的内容总量过大。")
    return out


def _resolve_secrets(
    entries: list[dict[str, Any]], previous: list[dict[str, Any]], label: str
) -> list[dict[str, Any]]:
    """An item whose value came back empty keeps the item already stored for that key.

    "Empty" includes the mask (list/get return it for a secret, so an untouched secret has no
    value to send back) and whitespace. A stored secret therefore stays a secret — with its
    value and its flag, whatever ``secret`` the request says — until a new value is typed:
    un-flagging it with an empty value used to hand the stored secret back in clear.

    ``previous`` is the RAW stored list (values possibly still ``enc:v1:`` sealed): a kept value
    carries its stored bytes verbatim and is marked ``_kept``, so keeping a secret never needs the
    sealing primitive and legacy plaintext rows stay plaintext until their value is retyped. The
    marker is stripped again by :func:`_sealed` before the list reaches storage.
    """
    stored = {str(item.get("key") or "").lower(): item for item in previous if isinstance(item, dict)}
    out: list[dict[str, Any]] = []
    for item in entries:
        value = str(item["value"])
        secret = bool(item["secret"])
        kept = False
        before = stored.get(item["key"].lower())
        if not value.strip() and before and before.get("secret") and before.get("value"):
            value = str(before["value"])
            secret = True
            kept = True
        if secret and not value.strip():
            raise StoreError("invalid_input", f"{label} {item['key']} 标记为 secret，值不能为空。")
        out.append({**item, "value": value, "secret": secret, "_kept": kept})
    return out


def _sealed(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Seal the genuinely NEW secret values of a merged entry list before it is written.

    Values a request kept (``_kept``: empty input means "keep what is stored") are passed through
    byte-identically — no seal, no decrypt — so keeping a secret never depends on the sealing
    primitive being available, and a stored blob is never sealed a second time. The marker is
    stripped from every entry: it is store-internal and never reaches the JSON or the API.

    Fails closed: with the primitive unavailable (no ``cryptography``, no injected key) a NEW
    secret value refuses to store as plaintext — ``seal_unavailable``.
    """
    try:
        for item in entries:
            kept = bool(item.pop("_kept", False))
            if not kept and item.get("secret") and item.get("value"):
                item["value"] = seal_secret(str(item["value"]))
    except SealUnavailable as exc:
        raise StoreError("seal_unavailable", str(exc)) from exc
    return entries


def _normalize_params(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise StoreError("invalid_input", "接口参数 params 必须是数组。")
    out: list[dict[str, Any]] = []
    for item in raw[:100]:
        if not isinstance(item, dict):
            raise StoreError("invalid_input", "接口参数 params 的每一项必须是对象。")
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        example = item.get("example")
        example_text = "" if example is None else (
            example if isinstance(example, str) else _dumps(example)
        )
        location = str(item.get("in") or "query").strip().lower()
        out.append(
            {
                "name": name[:200],
                "in": location if location in ("query", "path", "header") else "query",
                "required": _to_bool(item.get("required")),
                "example": example_text[:500],
                "description": str(item.get("description") or "")[:500],
                # 导入时从接口文档带上的类型说明；手工维护的参数留空。
                "type": str(item.get("type") or "").strip()[:60],
            }
        )
    return out


def _normalize_body_fields(raw: Any) -> list[dict[str, Any]]:
    """Request-body field notes imported from an API document (name / type / required / description)."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise StoreError("invalid_input", "接口字段 bodyFields 必须是数组。")
    out: list[dict[str, Any]] = []
    for item in raw[:200]:
        if not isinstance(item, dict):
            raise StoreError("invalid_input", "接口字段 bodyFields 的每一项必须是对象。")
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        # 引用数据模型（同版本）：文档 / 示例按 modelId 读时展开，模型名不落库（改名自动联动）。
        # 空引用不落键：未引用的行与旧版字节一致（等值断言与存量 JSON 都不用动）。
        model_id = str(item.get("modelId") or "").strip()[:64]
        row: dict[str, Any] = {
            "name": name[:200],
            "type": str(item.get("type") or "")[:60],
            "required": _to_bool(item.get("required")),
            "description": str(item.get("description") or "")[:500],
        }
        if model_id:
            row["modelId"] = model_id
        out.append(row)
    return out


def _resolve_model_refs(data: dict[str, Any], id_by_name: dict[str, str]) -> dict[str, Any]:
    """Import rows carry ``ref`` (the referenced definition's name) beside the inlined ``type``;
    once the models of the same import are stored we swap the name for the model id. A name the
    model import does not answer for (unchecked in the preview, unknown) drops the reference and
    keeps the inlined type — the field row stays readable without a linked model."""
    fields = data.get("bodyFields")
    if not isinstance(fields, list) or not id_by_name:
        return data
    resolved: list[Any] = []
    for row in fields:
        if isinstance(row, dict) and str(row.get("ref") or ""):
            name = str(row["ref"])[:200]
            row = {key: value for key, value in row.items() if key != "ref"}
            row["modelId"] = str(id_by_name.get(name, ""))[:64]
        resolved.append(row)
    return {**data, "bodyFields": resolved}


def _validate_model_refs(
    conn: sqlite3.Connection, tenant_id: str, project_id: str, version_id: str, fields: Any
) -> None:
    """Every referenced model must exist in the same version as the API being saved: fail-closed
    at write time so a dangling ``modelId`` can never reach the doc view or the example builder."""
    if not isinstance(fields, list):
        return
    wanted = sorted(
        {
            str(row.get("modelId") or "").strip()
            for row in fields
            if isinstance(row, dict) and str(row.get("modelId") or "").strip()
        }
    )
    if not wanted:
        return
    placeholders = ",".join("?" * len(wanted))
    known = {
        str(row["id"])
        for row in conn.execute(
            "SELECT id FROM api_data_models "
            f"WHERE tenant_id = ? AND project_id = ? AND project_version_id = ? AND id IN ({placeholders})",
            (tenant_id, project_id, version_id, *wanted),
        ).fetchall()
    }
    missing = [model_id for model_id in wanted if model_id not in known]
    if missing:
        raise StoreError(
            "model_not_found",
            "引用的数据模型不存在（或不在同一版本）。",
            {"modelIds": missing},
        )


# ---------- row views (what the actions return) ----------


def _environment_view(row: sqlite3.Row, *, reveal: bool = False) -> dict[str, Any]:
    def _group(column: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for entry in _loads(row[column], []):
            if not isinstance(entry, dict):
                continue
            value = str(entry.get("value") or "")
            secret = bool(entry.get("secret"))
            if secret:
                # Sealed values open here; legacy plaintext (no prefix) passes through as-is.
                value = unseal_secret(value)
            item: dict[str, Any] = {
                "key": str(entry.get("key") or ""),
                "value": value,
                "secret": secret,
            }
            if secret and not reveal:
                item["value"] = MASK if value else ""
                item["hasValue"] = bool(value)
            items.append(item)
        return items

    return {
        "id": str(row["id"]),
        "name": str(row["name"]),
        "baseUrl": str(row["base_url"]),
        "variables": _group("variables_json"),
        "headers": _group("headers_json"),
        "insecureSkipVerify": bool(row["insecure_skip_verify"]),
        "isDefault": bool(row["is_default"]),
        "createdAt": str(row["created_at"]),
        "updatedAt": str(row["updated_at"]),
    }


def _row_to_api(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "code": str(row["code"]),
        "name": str(row["name"]),
        "method": str(row["method"]),
        "path": str(row["path"]),
        "module": str(row["module"]),
        "summary": str(row["summary"]),
        "description": str(row["description"]),
        "params": _loads(row["params_json"], []),
        "bodyFields": _loads(row["body_fields_json"], []),
        "bodyExample": str(row["body_example"]) if row["body_example"] is not None else None,
        "contentType": str(row["content_type"]) if row["content_type"] is not None else None,
        "source": str(row["source"]),
        "status": str(row["status"] or "pending"),
        "versionId": str(row["project_version_id"]),
        "createdAt": str(row["created_at"]),
        "updatedAt": str(row["updated_at"]),
    }


def _row_to_test_item(
    row: sqlite3.Row, api_row: sqlite3.Row | dict[str, Any] | None = None, *, brief: bool = False
) -> dict[str, Any]:
    loaded = _loads(row["request_json"], {})
    request = loaded if isinstance(loaded, dict) else {}
    loaded_assertions = _loads(row["assertions_json"], [])
    assertions = loaded_assertions if isinstance(loaded_assertions, list) else []
    test_case = _linked_case_view(_loads(row["test_case_json"], None))
    item: dict[str, Any] = {
        "id": str(row["id"]),
        # Linked items carry the test case's code; a standalone item has none.
        "code": str(test_case.get("code") or "") if test_case else "",
        "name": str(row["name"]),
        "apiId": str(row["api_id"]) if row["api_id"] else None,
        "method": str(request.get("method") or ""),
        "path": str(request.get("path") or ""),
        "testCase": test_case,
        "linked": test_case is not None,
        "assertionCount": len(assertions),
        "versionId": str(row["project_version_id"]),
        "updatedAt": str(row["updated_at"]),
    }
    if brief:
        item["apiName"] = str(row["api_name"]) if row["api_name"] is not None else ""
        item["apiCode"] = str(row["api_code"]) if row["api_code"] is not None else ""
        # The filterable module: the snapshot's module when it has one, else the API's.
        item["module"] = str(row["module"] or "") if "module" in row.keys() else ""
        return item
    stored_extracts = _loads(row["extracts_json"], [])
    if not isinstance(stored_extracts, list):
        stored_extracts = []
    # 统一后置操作：request.post 是唯一执行口径——统一行直接派生两数组；
    # 旧行（post 只有钩子、规则还在两列里）在内存里并档，执行器按统一列表跑。
    unified = merge_unified_post(request, assertions, stored_extracts)
    derived_asserts, derived_extracts, has_typed = post_rule_views(unified)
    if has_typed:
        assertions, stored_extracts = derived_asserts, derived_extracts
    item.update(
        {
            "request": unified,
            "assertions": assertions,
            "extracts": stored_extracts,
            "createdBy": str(row["created_by"]),
            "createdAt": str(row["created_at"]),
            "api": (
                {
                    "id": str(api_row["id"]),
                    "code": str(api_row["code"]),
                    "name": str(api_row["name"]),
                    "method": str(api_row["method"]),
                    "path": str(api_row["path"]),
                }
                if api_row is not None
                else None
            ),
        }
    )
    return item


SCENARIO_FAILURE_STRATEGIES = ("continue", "stop")
MAX_SCENARIO_STEPS = 500
SCENARIO_WAIT_MAX_MS = 60_000


def _normalize_failure_strategy(raw: Any) -> str:
    value = str(raw or "continue").strip().lower()
    if value not in SCENARIO_FAILURE_STRATEGIES:
        raise StoreError("invalid_input", "失败策略只能是 continue（失败继续）或 stop（失败即停）。")
    return value


def _scenario_steps_from_payload(
    conn: sqlite3.Connection,
    tenant_id: str,
    project_id: str,
    payload: dict[str, Any],
    *,
    fallback_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    """一次保存的步骤来源：优先 ``steps``，其次把 ``itemIds`` 转成 case 步骤。

    两个都没有时返回 None 表示「这次保存不携带步骤」（部分更新语义：存量步骤——含
    wait 与启停状态——保持原样，WHTEST-1725），由调用方决定沿用还是报错。
    """
    if payload.get("steps") is not None:
        return _normalize_scenario_steps(conn, tenant_id, project_id, payload["steps"])
    if payload.get("itemIds") is not None:
        if not isinstance(payload["itemIds"], list):
            raise StoreError("invalid_input", "itemIds 必须是数组。")
        ids = [str(item).strip() for item in payload["itemIds"]]
        # 同一接口用例在场景里只出现一次（itemIds 时代的既有契约，选择器也按此排除）。
        ids = list(dict.fromkeys(item for item in ids if item))
        if len(ids) > MAX_SCENARIO_STEPS:
            raise StoreError("invalid_input", f"场景用例最多 {MAX_SCENARIO_STEPS} 个步骤。")
        for item_id in ids:
            if conn.execute(
                "SELECT 1 FROM test_items WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (item_id, tenant_id, project_id),
            ).fetchone() is None:
                raise StoreError("not_found", "场景用例里包含不存在的接口用例。")
        return [
            {"id": f"st-{uuid4().hex[:10]}", "type": "case", "enabled": True, "itemId": item_id}
            for item_id in ids
        ]
    return None


def _normalize_scenario_dataset(raw: Any) -> dict[str, Any] | None:
    try:
        return normalize_dataset(raw)
    except DatasetError as exc:
        raise StoreError("invalid_input", exc.message) from exc


def _api_row_prefill(api_row: sqlite3.Row) -> dict[str, Any]:
    """Request prefill from an API definition; a multipart content type keeps its part body."""
    content_type = str(api_row["content_type"] or "")
    prefill: dict[str, Any] = {
        "method": str(api_row["method"]),
        "path": str(api_row["path"]),
        "contentType": content_type,
        "bodyExample": str(api_row["body_example"]) if api_row["body_example"] is not None else "",
    }
    if "multipart/form-data" in content_type.lower():
        prefill["bodyType"] = "multipart"
    return prefill


def _normalize_scenario_steps(
    conn: sqlite3.Connection, tenant_id: str, project_id: str, raw: Any
) -> list[dict[str, Any]]:
    """步骤表归一化：case（接口用例）/ api（接口定义）/ wait（毫秒），逐条可停用。

    case / api 步骤可携带「内嵌副本」：``request``（统一后置操作随 post 落库，规则并入）、
    ``name``（步骤显示名）。拉取过来的步骤配置是独立副本——改副本不影响源；没带副本的
    case 步骤保持引用语义（执行时实时取源，WHTEST-1876 同口径的存在性校验）。
    enabled 缺省为 True；wait 的毫秒数钳到 1–60000。旧字段 ``itemIds`` 的转换发生在
    调用方（收到 itemIds 时先转成 case 步骤再进来）。
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise StoreError("invalid_input", "steps 必须是数组。")
    if len(raw) > MAX_SCENARIO_STEPS:
        raise StoreError("invalid_input", f"场景用例最多 {MAX_SCENARIO_STEPS} 个步骤。")
    out: list[dict[str, Any]] = []
    seen_items: set[str] = set()
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise StoreError("invalid_input", f"steps 第 {index + 1} 个步骤必须是对象。")
        kind = str(item.get("type") or "").strip().lower()
        enabled = item.get("enabled") is not False
        step: dict[str, Any] = {
            "id": str(item.get("id") or "").strip() or f"st-{uuid4().hex[:10]}",
            "type": kind,
            "enabled": enabled,
        }
        if kind == "case":
            item_id = str(item.get("itemId") or "").strip()
            if not item_id:
                raise StoreError("invalid_input", f"steps 第 {index + 1} 个步骤缺少 itemId。")
            raw_request = item.get("request")
            if isinstance(raw_request, dict) and raw_request:
                # 内嵌副本：改这一步不影响源用例（Apifox 语义）；规则并入 post。源用例此时
                # 可以已不存在（删接口用例不再连带删副本步骤，WHTEST-1951）——副本是步骤
                # 自己的内容，保存与执行都不依赖源行。
                request = _normalize_request_input(raw_request, None)
                request = merge_unified_post(
                    request,
                    normalize_assertions(item.get("assertions")),
                    normalize_extracts(item.get("extracts")),
                    explicit="assertions" in item or "extracts" in item,
                    explicit_types=frozenset(
                        t for t, given in (("assert", "assertions" in item), ("extract", "extracts" in item)) if given
                    ),
                )
                step["request"] = request
                step["itemId"] = item_id
                name = str(item.get("name") or "").strip()
                if not name:
                    # 副本缺省名随源用例（页面「同步」会随源刷新）；源可已删，静默跳过。
                    source_row = conn.execute(
                        "SELECT name FROM test_items WHERE id = ? AND tenant_id = ? AND project_id = ?",
                        (item_id, tenant_id, project_id),
                    ).fetchone()
                    if source_row is not None:
                        name = str(source_row["name"])
                if name:
                    step["name"] = name[:200]
            else:
                source_row = conn.execute(
                    "SELECT * FROM test_items WHERE id = ? AND tenant_id = ? AND project_id = ?",
                    (item_id, tenant_id, project_id),
                ).fetchone()
                if source_row is None:
                    raise StoreError("not_found", f"steps 第 {index + 1} 个步骤的接口用例不存在。")
                # 纯引用步骤沿用 itemIds 时代契约：同一接口用例在场景里只出现一次。
                if item_id in seen_items:
                    continue
                seen_items.add(item_id)
                step["itemId"] = item_id
        elif kind == "api":
            api_id = str(item.get("apiId") or "").strip()
            if not api_id:
                raise StoreError("invalid_input", f"steps 第 {index + 1} 个步骤缺少 apiId。")
            # 接口按项目内存在性校验（与 case 步骤同一跨版本编排口径，WHTEST-1876）。
            api_row = conn.execute(
                "SELECT * FROM apis WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (api_id, tenant_id, project_id),
            ).fetchone()
            # api 步骤的请求就是接口定义的副本：没带 request 时按定义预填（执行永不悬空）。
            if api_row is None:
                if isinstance(item.get("request"), dict) and item.get("request"):
                    # 步骤自带请求副本：接口已删（WHTEST-1950）不再拒绝保存——副本是步骤
                    # 自己的内容，保存与执行都不依赖接口行。
                    prefill = None
                else:
                    raise StoreError("not_found", f"steps 第 {index + 1} 个步骤的接口不存在。")
            else:
                prefill = _api_row_prefill(api_row)
            request = _normalize_request_input(item.get("request"), prefill)
            request = merge_unified_post(
                request,
                normalize_assertions(item.get("assertions")),
                normalize_extracts(item.get("extracts")),
                explicit="assertions" in item or "extracts" in item,
                explicit_types=frozenset(
                    t for t, given in (("assert", "assertions" in item), ("extract", "extracts" in item)) if given
                ),
            )
            step["apiId"] = api_id
            step["request"] = request
            # api 步骤名随接口定义（副本可改名，同步随源刷新）；接口已删时保留步骤名。
            name = str(item.get("name") or "").strip() or (str(api_row["name"]) if api_row is not None else "")
            step["name"] = name[:200]
        elif kind == "wait":
            try:
                ms = int(item.get("ms"))
            except (TypeError, ValueError) as exc:
                raise StoreError("invalid_input", f"steps 第 {index + 1} 个步骤的等待毫秒数不合法。") from exc
            step["ms"] = min(max(ms, 1), SCENARIO_WAIT_MAX_MS)
            name = str(item.get("name") or "").strip()
            if name:
                step["name"] = name[:200]  # wait 步骤的名字随保存保留（WHTEST-1994）
        else:
            raise StoreError(
                "invalid_input", f"steps 第 {index + 1} 个步骤的类型不合法：{kind or '（空）'}"
            )
        out.append(step)
    return out


def _scenario_item_ids(steps: list[dict[str, Any]]) -> list[str]:
    """case 步骤的 itemId 序列（item_ids_json 兼容列的来源；wait 步骤不进）。"""
    return [str(step["itemId"]) for step in steps if step.get("type") == "case" and step.get("itemId")]


def _row_to_scenario(row: sqlite3.Row, *, full: bool = False) -> dict[str, Any]:
    loaded = _loads(row["item_ids_json"], [])
    item_ids = [str(item) for item in loaded] if isinstance(loaded, list) else []
    steps_raw = _loads(row["steps_json"], []) if "steps_json" in row.keys() else []
    steps = [step for step in steps_raw if isinstance(step, dict)] if isinstance(steps_raw, list) else []
    if not steps and item_ids:
        # 迁移前的旧行 / 兼容读：item_ids 视为 case 步骤。
        steps = [
            {"id": f"st-{index}", "type": "case", "enabled": True, "itemId": item_id}
            for index, item_id in enumerate(item_ids)
        ]
    test_case = _linked_case_view(_loads(row["test_case_json"], None))
    loaded_dataset = _loads(row["dataset_json"], None) if "dataset_json" in row.keys() else None
    dataset = (
        loaded_dataset
        if isinstance(loaded_dataset, dict)
        and isinstance(loaded_dataset.get("columns"), list)
        and isinstance(loaded_dataset.get("rows"), list)
        else None
    )
    item: dict[str, Any] = {
        "id": str(row["id"]),
        "code": str(row["code"]),
        "name": str(row["name"]),
        "description": str(row["description"]),
        "stepCount": len(steps),
        "testCase": test_case,
        "linked": test_case is not None,
        "datasetName": str(dataset.get("filename") or "") if dataset else "",
        "datasetRowCount": len(dataset.get("rows") or []) if dataset else 0,
        "versionId": str(row["project_version_id"]),
        "createdAt": str(row["created_at"]),
        "updatedAt": str(row["updated_at"]),
    }
    if full:
        item["itemIds"] = _scenario_item_ids(steps) or item_ids
        item["steps"] = steps
        item["dataset"] = dataset
        item["failureStrategy"] = (
            str(row["failure_strategy"] or "continue")
            if "failure_strategy" in row.keys()
            else "continue"
        )
    return item


def _run_view(row: sqlite3.Row, *, full: bool = False) -> dict[str, Any]:
    status = str(row["status"])
    finished_at = str(row["finished_at"]) if row["finished_at"] else None
    started_at = str(row["started_at"]) if row["started_at"] else None
    scope = _loads(row["scope_json"], {}) if isinstance(row["scope_json"], str) else {}
    if not isinstance(scope, dict):
        scope = {}
    item: dict[str, Any] = {
        "id": str(row["id"]),
        "code": str(row["code"]),
        "name": str(row["name"]),
        "status": status,
        "environmentId": str(row["environment_id"]) if row["environment_id"] else None,
        "environmentName": str(row["environment_name"] or ""),
        "total": int(row["total"]),
        "passed": int(row["passed"]),
        "failed": int(row["failed"]),
        "error": int(row["error"]),
        # 组成（列表行也带）：这次执行收了几个接口用例、几个场景用例。旧 case 时代的记录两个都是 0。
        "itemCount": len(scope.get("itemIds") or []),
        "scenarioCount": len(scope.get("scenarioIds") or []),
        # 套件执行的来源（MR-D）：普通执行两字段为空。
        "suiteId": str(scope.get("suiteId") or ""),
        "suiteName": str(scope.get("suiteName") or ""),
        "durationMs": _elapsed_ms(started_at, finished_at, status),
        "versionId": str(row["project_version_id"]),
        "createdAt": str(row["created_at"]),
        "finishedAt": finished_at,
    }
    if full:
        # ``results`` is deliberately absent: the paged reader (get_run_results_page) is the only
        # results source, so no caller gets a stale full copy nor pays a second parse (WHTEST-860).
        item.update(
            {
                "scope": scope,
                "errorMessage": str(row["error_message"]) if row["error_message"] else None,
                "createdBy": str(row["created_by"]),
                "startedAt": started_at,
            }
        )
    return item


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS environments (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    name TEXT NOT NULL,
    base_url TEXT NOT NULL,
    variables_json TEXT NOT NULL DEFAULT '[]',
    headers_json TEXT NOT NULL DEFAULT '[]',
    insecure_skip_verify INTEGER NOT NULL DEFAULT 0,
    is_default INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_at_envs_scope
    ON environments (tenant_id, project_id, is_default);

CREATE TABLE IF NOT EXISTS apis (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    project_version_id TEXT NOT NULL DEFAULT '',
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    method TEXT NOT NULL,
    path TEXT NOT NULL,
    module TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    params_json TEXT NOT NULL DEFAULT '[]',
    body_fields_json TEXT NOT NULL DEFAULT '[]',
    body_example TEXT,
    content_type TEXT,
    source TEXT NOT NULL DEFAULT 'manual',
    -- 接口状态（pending 待测试 / tested 已测试）：调试拿到 HTTP 响应即自动转已测试，
    -- 也可由页面手动标记；编辑定义不重置它（见 set_api_status 与 update_api）。
    status TEXT NOT NULL DEFAULT 'pending',
    -- 保留旧列只为回滚到旧插件版本时还能读到：当前代码不再读写它。
    requirement_code TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (tenant_id, project_id, code)
);
CREATE INDEX IF NOT EXISTS idx_at_apis_scope
    ON apis (tenant_id, project_id, project_version_id);

-- Module groups created before they hold any API. APIs carry their group name in ``apis.module``;
-- this registry only keeps an empty group visible in the tree (and rename / delete operate on both).
CREATE TABLE IF NOT EXISTS api_modules (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    project_version_id TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (tenant_id, project_id, project_version_id, name)
);
CREATE INDEX IF NOT EXISTS idx_at_modules_scope
    ON api_modules (tenant_id, project_id, project_version_id);

-- Data models imported from Swagger 2 ``definitions`` / OpenAPI 3 ``components.schemas``: a named
-- schema flattened into documented field rows the page can browse. API body-field rows may
-- reference a model by id (``modelId``): the doc view and example generation expand the model's
-- fields live at read time, so renaming / editing a model follows automatically — deleting one is
-- refused while any API still references it (``model_in_use``). Re-importing the same name
-- updates it in place; cloning a version remaps the ids of both sides.
CREATE TABLE IF NOT EXISTS api_data_models (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    project_version_id TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    fields_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (tenant_id, project_id, project_version_id, name)
);
CREATE INDEX IF NOT EXISTS idx_at_models_scope
    ON api_data_models (tenant_id, project_id, project_version_id);

-- The debug console's request draft, one row per API definition: the page reloads it when the
-- API is selected again, so parameter edits survive tab switches and reloads. Not versioned:
-- an API id already belongs to exactly one project version.
CREATE TABLE IF NOT EXISTS api_debug_drafts (
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    api_id TEXT NOT NULL,
    request_json TEXT NOT NULL DEFAULT '{}',
    assertions_json TEXT NOT NULL DEFAULT '[]',
    extracts_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, project_id, api_id)
);

-- The executable unit: a request + assertions + variable extracts, optionally bound to an API
-- definition and optionally linked to one test case of the Test Cases plugin (read-only snapshot).
-- Rows of the legacy ``cases`` table are copied here once by ``_migrate``; that table is kept
-- untouched for the old data but never read or written by this code.
CREATE TABLE IF NOT EXISTS test_items (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    project_version_id TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    api_id TEXT,
    request_json TEXT NOT NULL DEFAULT '{}',
    assertions_json TEXT NOT NULL DEFAULT '[]',
    extracts_json TEXT NOT NULL DEFAULT '[]',
    test_case_id TEXT,
    test_case_json TEXT,
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_at_items_scope
    ON test_items (tenant_id, project_id, project_version_id, updated_at);
CREATE INDEX IF NOT EXISTS idx_at_items_api ON test_items (api_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_at_items_case
    ON test_items (tenant_id, project_id, test_case_id) WHERE test_case_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS scenarios (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    project_version_id TEXT NOT NULL DEFAULT '',
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    item_ids_json TEXT NOT NULL DEFAULT '[]',
    -- 步骤表（升级模型）：[{type: case|wait, enabled, itemId?|ms?}]；旧库缺列时由
    -- _migrate 补列并从 item_ids_json 回填。item_ids_json 保留为兼容读源（AI 与旧客户端）。
    steps_json TEXT NOT NULL DEFAULT '[]',
    -- 失败策略：continue（失败继续，默认）/ stop（失败即停，剩余步骤跳过）。
    failure_strategy TEXT NOT NULL DEFAULT 'continue',
    -- 可选 CSV 数据驱动：{filename, columns, rows}；每个非空数据行按顺序把整条场景跑一遍，
    -- 表头列名作为该行的初始变量。旧库缺列时由 _migrate 补列（旧行 NULL = 无数据集）。
    dataset_json TEXT,
    -- Optional read-only snapshot of the test case this scenario represents. A case is one
    -- executable unit: it may be linked to one test item OR one scenario, never both.
    test_case_id TEXT,
    test_case_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (tenant_id, project_id, code)
);
CREATE INDEX IF NOT EXISTS idx_at_scn_scope
    ON scenarios (tenant_id, project_id, project_version_id);
-- uq_at_scenarios_case is created in _migrate: an old database's scenarios table does not have
-- the test_case_id column yet when SCHEMA_SQL runs.

CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    project_version_id TEXT NOT NULL DEFAULT '',
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    environment_id TEXT,
    environment_name TEXT NOT NULL DEFAULT '',
    scope_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'queued',
    total INTEGER NOT NULL DEFAULT 0,
    passed INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    error INTEGER NOT NULL DEFAULT 0,
    error_message TEXT NOT NULL DEFAULT '',
    results_json TEXT NOT NULL DEFAULT '[]',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_at_runs_scope
    ON runs (tenant_id, project_id, status, created_at);

-- One row per executed item: appending is O(1) per item (the old design rewrote the whole
-- results_json list per item — quadratic writes under the global lock, WHTEST-829) and reads
-- page through by seq instead of loading every result (WHTEST-832). Runs created before this
-- table existed keep their results in runs.results_json and are read from there.
-- 测试套件（MR-D）：一组接口用例 + 场景用例 + 环境的持久化批次，同批可重复执行；
-- runs 的 scope_json 记 suiteId / suiteName，报告入口复用执行记录页。
CREATE TABLE IF NOT EXISTS suites (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    project_version_id TEXT NOT NULL DEFAULT '',
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    item_ids_json TEXT NOT NULL DEFAULT '[]',
    scenario_ids_json TEXT NOT NULL DEFAULT '[]',
    -- 失败即停（与 UI 自动化套件同款）：1 = 任一用例未通过后停止后续用例，0 = 全部照跑。
    stop_on_fail INTEGER NOT NULL DEFAULT 0,
    environment_id TEXT,
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (tenant_id, project_id, code)
);
CREATE INDEX IF NOT EXISTS idx_at_suites_scope
    ON suites (tenant_id, project_id, project_version_id);

CREATE TABLE IF NOT EXISTS run_results (
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    result_json TEXT NOT NULL,
    PRIMARY KEY (tenant_id, project_id, run_id, seq)
);

CREATE TABLE IF NOT EXISTS code_counters (
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    prefix TEXT NOT NULL,
    seq INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, project_id, prefix)
);

-- Server-driven AI generation job (docs/FRONTEND-PLUGIN-CONTRACT.md §8): one row per owner per
-- project version. Batch inputs (case / API snapshots) live in their own columns so a later page
-- can restore progress; parsed results live on each batch.
CREATE TABLE IF NOT EXISTS ai_generation_jobs (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    project_version_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'apis',
    status TEXT NOT NULL DEFAULT 'running',
    driver_id TEXT NOT NULL DEFAULT '',
    cases_json TEXT NOT NULL DEFAULT '[]',
    apis_json TEXT NOT NULL DEFAULT '[]',
    batches_json TEXT NOT NULL DEFAULT '[]',
    applied INTEGER NOT NULL DEFAULT 0,
    applied_count INTEGER NOT NULL DEFAULT 0,
    apply_error TEXT NOT NULL DEFAULT '',
    language TEXT NOT NULL DEFAULT 'zh',
    environment_id TEXT NOT NULL DEFAULT '',
    environment_name TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_at_ai_jobs_scope
    ON ai_generation_jobs (tenant_id, project_id, project_version_id, owner_id);

-- Uploaded files referenced by multipart/form-data file fields (project-scoped, opaque bytes).
-- A request definition stores only the file id + display filename; the bytes are read at send
-- time (debug and batch runs alike) and never travel inside tests/get / scenarios/get.
CREATE TABLE IF NOT EXISTS api_files (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    filename TEXT NOT NULL,
    content_type TEXT NOT NULL DEFAULT 'application/octet-stream',
    size INTEGER NOT NULL,
    content BLOB NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_at_files_scope
    ON api_files (tenant_id, project_id);

-- One-time schema migrations that must never run twice (the legacy ``cases`` copy would
-- otherwise re-import every deleted test item after a restart).
CREATE TABLE IF NOT EXISTS plugin_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

_API_TEXT_FIELDS = (
    ("summary", "summary", 500),
    ("description", "description", 20000),
    ("contentType", "content_type", 200),
)
_API_DEFAULTS: dict[str, Any] = {
    "name": "",
    "method": "",
    "path": "",
    "module": "",
    "summary": "",
    "description": "",
    "params": [],
    "body_fields": [],
    "body_example": None,
    "content_type": None,
}
# 接口状态只有两档：pending 待测试（默认）/ tested 已测试。
_API_STATUS_VALUES = ("pending", "tested")
_API_LIST_KEYS = (
    "id",
    "code",
    "name",
    "method",
    "path",
    "module",
    "summary",
    "status",
    "versionId",
    "updatedAt",
)


def _generation_progress(
    cases: list[dict[str, Any]],
    apis: list[dict[str, Any]],
    batches: list[dict[str, Any]],
    units: dict[str, dict[str, Any]],
    rejected: dict[str, dict[str, Any]],
) -> dict[str, int]:
    """Exact counts of one generation, whatever the view trimmed.

    A scenario unit carries the steps the tools created for it (``newStepCount``) and the
    existing test items it reused (``reusedStepCount``): both are counted where the page shows
    them — new steps are test items, reused ones are de-duplication hits, not creations.
    """
    scenario_units = [u for u in units.values() if str(u.get("kind") or "") == "scenario"]
    item_units = [u for u in units.values() if str(u.get("kind") or "") == "item"]
    done = sum(1 for b in batches if str(b.get("status") or "pending") == "done")
    failed = sum(1 for b in batches if str(b.get("status") or "pending") == "failed")
    interrupted = sum(1 for b in batches if str(b.get("status") or "pending") == "interrupted")
    cancelled = sum(1 for b in batches if str(b.get("status") or "pending") == "cancelled")
    return {
        "caseCount": len(cases),
        "apiCount": len(apis),
        "batchCount": len(batches),
        "doneBatches": done,
        "failedBatches": failed,
        "interruptedBatches": interrupted,
        "cancelledBatches": cancelled,
        "pendingBatches": len(batches) - done - failed - interrupted - cancelled,
        "itemCount": len(units),
        "scenarioCount": len(scenario_units),
        "testItemCount": len(item_units)
        + sum(int(u.get("newStepCount") or 0) for u in scenario_units),
        "reusedCount": sum(int(u.get("reusedStepCount") or 0) for u in scenario_units),
        "rejectedCount": len(rejected),
    }


def _existing_scenario(row: sqlite3.Row, reason: str) -> dict[str, str]:
    return {"id": str(row["id"]), "code": str(row["code"]), "name": str(row["name"]), "reason": reason}


def _linked_owner_view(
    conn: sqlite3.Connection, tenant_id: str, project_id: str, owner: str, case_id: str
) -> dict[str, str]:
    """The row that already links a case: `{kind, id, code, name}` for the refusing save."""
    if owner == "test_item":
        row = conn.execute(
            "SELECT id, name FROM test_items WHERE tenant_id = ? AND project_id = ? AND test_case_id = ?",
            (tenant_id, project_id, case_id),
        ).fetchone()
        return {"kind": "test_item", "id": str(row["id"]), "code": "", "name": str(row["name"])}
    row = conn.execute(
        "SELECT id, code, name FROM scenarios WHERE tenant_id = ? AND project_id = ? AND test_case_id = ?",
        (tenant_id, project_id, case_id),
    ).fetchone()
    return {"kind": "scenario", "id": str(row["id"]), "code": str(row["code"]), "name": str(row["name"])}


class ApiTestingStore:
    """Thread-safe SQLite persistence scoped strictly by (tenant_id, project_id)."""

    def __init__(self, data_dir: Path | None = None) -> None:
        # SDK helper: the host-injected ``WHARTTEST_PLUGIN_DATA_DIR`` (resolved against path
        # escapes), falling back to the legacy ``.api_testing_data`` beside the cwd when the
        # plugin runs without a host (direct tool calls, tests).
        raw_dir = data_dir or Path(
            plugin_data_dir(default=Path.cwd() / ".api_testing_data")
        )
        self.data_dir = Path(raw_dir).resolve()
        self.db_path = self.data_dir / DB_FILENAME
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.json1 = True
        with self._session() as conn:
            conn.executescript(SCHEMA_SQL)
            self._migrate(conn)
            try:
                conn.execute("SELECT json_extract('{}', '$.a')")
            except sqlite3.Error:
                self.json1 = False

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """Bring a database first created by an older build up to the current schema.

        In-place transitions, all one-way and non-destructive:

        1. The ``cases`` table of the old case-management design is copied into ``test_items`` as
           standalone test items — ids are kept so scenarios that reference them stay valid. The
           copy runs at most ONCE per database, guarded by the ``legacy_cases_migrated`` marker in
           ``plugin_meta``: without it, rows are copied only while ``test_items`` is still empty
           (one existence probe plus one INSERT ... SELECT, never a per-row NOT EXISTS); the marker
           is then written whether rows were copied or not. A "test_items is empty" check alone
           would re-import the whole legacy table after the user deleted every test item.
        2. ``scenarios.case_ids_json`` becomes ``item_ids_json``: the column is added when an old
           database lacks it and filled from the legacy column in the same step. New databases get
           ``item_ids_json`` straight from ``SCHEMA_SQL`` and never have the legacy column.
        3. ``apis.body_fields_json`` (request-body field notes imported from API documents) is
           added when missing; the added column defaults to an empty list, so old APIs open as
           if they never had notes.

        The copy and the marker share the session's transaction (see ``__init__``), so a failure
        leaves neither a half-imported table nor a marker that would skip a retry.
        """
        if conn.execute(
            "SELECT 1 FROM plugin_meta WHERE key = ?", (_LEGACY_CASES_MARKER,)
        ).fetchone() is None:
            if conn.execute("SELECT 1 FROM test_items LIMIT 1").fetchone() is None:
                legacy = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'cases'"
                ).fetchone()
                if legacy is not None:
                    conn.execute(
                        """
                        INSERT INTO test_items (id, tenant_id, project_id, project_version_id, name,
                            api_id, request_json, assertions_json, extracts_json, test_case_id,
                            test_case_json, created_by, created_at, updated_at)
                        SELECT id, tenant_id, project_id, project_version_id, name, api_id,
                            request_json, assertions_json, extracts_json, NULL, NULL, created_by,
                            created_at, updated_at
                        FROM cases
                        """
                    )
            # Also written for a fresh database and for one that already holds test items, so the
            # legacy table can never be imported later.
            conn.execute(
                "INSERT INTO plugin_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (_LEGACY_CASES_MARKER, _utc_now()),
            )
        columns = {str(row["name"]) for row in conn.execute("PRAGMA table_info(scenarios)").fetchall()}
        if "item_ids_json" not in columns:
            conn.execute(
                "ALTER TABLE scenarios ADD COLUMN item_ids_json TEXT NOT NULL DEFAULT '[]'"
            )
            if "case_ids_json" in columns:
                conn.execute("UPDATE scenarios SET item_ids_json = case_ids_json")
        # The scenario → test-case link arrived after the table shipped; add it in place. The
        # partial unique index mirrors the one on test_items: a case is one executable unit.
        if "test_case_id" not in columns:
            conn.execute("ALTER TABLE scenarios ADD COLUMN test_case_id TEXT")
            conn.execute("ALTER TABLE scenarios ADD COLUMN test_case_json TEXT")
        # 步骤表（升级模型）：补列并把旧 item_ids_json 回填成 case 步骤，存量场景照常可跑。
        if "steps_json" not in columns:
            conn.execute("ALTER TABLE scenarios ADD COLUMN steps_json TEXT NOT NULL DEFAULT '[]'")
            conn.execute(
                """
                UPDATE scenarios SET steps_json = (
                    SELECT json_group_array(json_object(
                        'id', 'st-' || substr(lower(hex(randomblob(8))), 1, 10),
                        'type', 'case', 'enabled', 1, 'itemId', value
                    ))
                    FROM json_each(scenarios.item_ids_json)
                )
                WHERE json_valid(scenarios.item_ids_json)
                  AND json_array_length(scenarios.item_ids_json) > 0
                """
            )
        if "failure_strategy" not in columns:
            conn.execute(
                "ALTER TABLE scenarios ADD COLUMN failure_strategy TEXT NOT NULL DEFAULT 'continue'"
            )
        if "dataset_json" not in columns:
            # CSV 数据驱动（场景级数据集）；旧行没有数据集，读出来就是空。
            conn.execute("ALTER TABLE scenarios ADD COLUMN dataset_json TEXT")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_at_scenarios_case "
            "ON scenarios (tenant_id, project_id, test_case_id) WHERE test_case_id IS NOT NULL"
        )
        run_columns = {str(row["name"]) for row in conn.execute("PRAGMA table_info(runs)").fetchall()}
        if "environment_name" not in run_columns:
            # 环境改由底座提供，历史运行记录只留一个名字快照，不再 JOIN 插件的 environments 表；
            # 加列时把旧环境名回填一次，升级后历史记录照常显示当时的名字。
            conn.execute(
                "ALTER TABLE runs ADD COLUMN environment_name TEXT NOT NULL DEFAULT ''"
            )
            conn.execute(
                """
                UPDATE runs SET environment_name = COALESCE((
                    SELECT e.name FROM environments e
                    WHERE e.id = runs.environment_id
                      AND e.tenant_id = runs.tenant_id
                      AND e.project_id = runs.project_id
                ), '')
                """
            )
        suite_columns = {str(row["name"]) for row in conn.execute("PRAGMA table_info(suites)").fetchall()}
        if "stop_on_fail" not in suite_columns:
            # 套件级「失败即停」（与 UI 自动化套件同款）：旧库缺列时补上，存量套件一律照跑全部用例。
            conn.execute("ALTER TABLE suites ADD COLUMN stop_on_fail INTEGER NOT NULL DEFAULT 0")
        api_columns = {str(row["name"]) for row in conn.execute("PRAGMA table_info(apis)").fetchall()}
        if "body_fields_json" not in api_columns:
            # 请求体字段说明（导入时从接口文档采集）；旧库的接口没有这份数据，读出来就是空表。
            conn.execute(
                "ALTER TABLE apis ADD COLUMN body_fields_json TEXT NOT NULL DEFAULT '[]'"
            )
        if "status" not in api_columns:
            # 接口状态（待测试 / 已测试）；旧库的接口一律从「待测试」开始，调试过一次再自动转。
            conn.execute("ALTER TABLE apis ADD COLUMN status TEXT NOT NULL DEFAULT 'pending'")
        draft_columns = {
            str(row["name"]) for row in conn.execute("PRAGMA table_info(api_debug_drafts)").fetchall()
        }
        if "assertions_json" not in draft_columns:
            # 调试草稿的断言 / 变量提取（旧草稿只有请求，升级后从空列表开始）。
            conn.execute(
                "ALTER TABLE api_debug_drafts ADD COLUMN assertions_json TEXT NOT NULL DEFAULT '[]'"
            )
        if "extracts_json" not in draft_columns:
            conn.execute(
                "ALTER TABLE api_debug_drafts ADD COLUMN extracts_json TEXT NOT NULL DEFAULT '[]'"
            )
        job_columns = {
            str(row["name"])
            for row in conn.execute("PRAGMA table_info(ai_generation_jobs)").fetchall()
        }
        if "environment_id" not in job_columns:
            # 生成任务指定的执行环境（弹窗选择，AI 自测 run_cases 用）：旧任务没有选择，
            # 读出来为空，自测与升级前一样按「宿主注入 → 默认环境」回退。
            conn.execute(
                "ALTER TABLE ai_generation_jobs ADD COLUMN environment_id TEXT NOT NULL DEFAULT ''"
            )
            conn.execute(
                "ALTER TABLE ai_generation_jobs ADD COLUMN environment_name TEXT NOT NULL DEFAULT ''"
            )

        # WHTEST-1437: jobs left behind by the pre-tool-mode (JSON) generation. Their parsed rows
        # were never applied; the tool-mode runner would settle them through `progress.itemCount`
        # (0 in the new view) and silently zero the result. Surface it instead: a non-empty
        # applyError makes the runner's settle step skip the job, and the page tells the user to
        # start a new generation.
        legacy_jobs = conn.execute(
            "SELECT id, batches_json FROM ai_generation_jobs "
            "WHERE applied = 0 AND (apply_error IS NULL OR apply_error = '')"
        ).fetchall()
        for legacy in legacy_jobs:
            batches = [b for b in _loads(legacy["batches_json"], []) if isinstance(b, dict)]
            if not _has_legacy_parsed_items(batches):
                continue
            conn.execute(
                "UPDATE ai_generation_jobs SET apply_error = ? WHERE id = ?",
                (_LEGACY_JSON_JOB_NOTE, str(legacy["id"])),
            )

        # 接口用例必须挂接口（一次性）：把存量「独立用例」尽力补绑——请求的 method+path 在
        # 同版本内唯一命中一个接口才绑（命中多个说明接口定义有重复，绑错比不绑更糟）；
        # 绑不上的行保留 api_id NULL，页面上不再展示，场景里引用它们的步骤仍可执行。
        # marker 与迁移同事务：失败回滚后下次启动重跑。
        if conn.execute(
            "SELECT 1 FROM plugin_meta WHERE key = ?", (_UNBOUND_BIND_MARKER,)
        ).fetchone() is None:
            unbound = conn.execute(
                "SELECT id, tenant_id, project_id, project_version_id, request_json "
                "FROM test_items WHERE api_id IS NULL"
            ).fetchall()
            for row in unbound:
                request = _loads(row["request_json"], {})
                if not isinstance(request, dict):
                    continue
                method = str(request.get("method") or "").strip().upper()
                path = str(request.get("path") or "").strip()
                if not method or not path:
                    continue
                matches = conn.execute(
                    "SELECT id FROM apis WHERE tenant_id = ? AND project_id = ? "
                    "AND project_version_id = ? AND upper(method) = ? AND path = ? "
                    "ORDER BY rowid LIMIT 2",
                    (
                        str(row["tenant_id"]),
                        str(row["project_id"]),
                        str(row["project_version_id"]),
                        method,
                        path,
                    ),
                ).fetchall()
                if len(matches) == 1:
                    conn.execute(
                        "UPDATE test_items SET api_id = ? WHERE id = ?",
                        (str(matches[0]["id"]), str(row["id"])),
                    )
            conn.execute(
                "INSERT INTO plugin_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (_UNBOUND_BIND_MARKER, _utc_now()),
            )

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        return conn

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        """One connection + one transaction; rolls back on any error and always closes."""
        with _LOCK:
            conn = self._connect()
            try:
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            finally:
                conn.close()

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

    # ---------- environments (project-level, not bound to a version) ----------

    def list_environments(self, tenant_id: str, project_id: str) -> list[dict[str, Any]]:
        with self._session() as conn:
            rows = conn.execute(
                """
                SELECT * FROM environments
                WHERE tenant_id = ? AND project_id = ?
                ORDER BY is_default DESC, created_at ASC, rowid ASC
                """,
                (tenant_id, project_id),
            ).fetchall()
        return [_environment_view(row) for row in rows]

    def find_environment(
        self, tenant_id: str, project_id: str, env_id: str, *, reveal: bool = False
    ) -> dict[str, Any] | None:
        with self._session() as conn:
            row = conn.execute(
                "SELECT * FROM environments WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (env_id, tenant_id, project_id),
            ).fetchone()
        return _environment_view(row, reveal=reveal) if row is not None else None

    def get_environment(
        self, tenant_id: str, project_id: str, env_id: str, *, reveal: bool = False
    ) -> dict[str, Any]:
        found = self.find_environment(tenant_id, project_id, env_id, reveal=reveal)
        if found is None:
            raise StoreError("not_found", "环境不存在。")
        return found

    def default_environment(
        self, tenant_id: str, project_id: str, *, reveal: bool = False
    ) -> dict[str, Any] | None:
        with self._session() as conn:
            row = conn.execute(
                """
                SELECT * FROM environments
                WHERE tenant_id = ? AND project_id = ?
                ORDER BY is_default DESC, created_at DESC, rowid DESC
                LIMIT 1
                """,
                (tenant_id, project_id),
            ).fetchone()
        return _environment_view(row, reveal=reveal) if row is not None else None

    def create_environment(
        self, tenant_id: str, project_id: str, data: dict[str, Any]
    ) -> dict[str, Any]:
        name = _require_text(data.get("name"), "环境名称")[:100]
        base_url = _require_text(data.get("baseUrl"), "Base URL")[:2000]
        _validate_base_url(base_url)
        variables = _sealed(
            _resolve_secrets(
                _normalize_entries(data.get("variables"), "变量", kind="variable"), [], "变量"
            )
        )
        headers = _sealed(
            _resolve_secrets(
                _normalize_entries(data.get("headers"), "请求头", kind="header"), [], "请求头"
            )
        )
        now = _utc_now()
        env_id = _new_id("env")
        with self._session() as conn:
            count = int(
                conn.execute(
                    "SELECT COUNT(*) AS cnt FROM environments WHERE tenant_id = ? AND project_id = ?",
                    (tenant_id, project_id),
                ).fetchone()["cnt"]
            )
            conn.execute(
                """
                INSERT INTO environments (id, tenant_id, project_id, name, base_url, variables_json,
                    headers_json, insecure_skip_verify, is_default, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    env_id,
                    tenant_id,
                    project_id,
                    name,
                    base_url,
                    _dumps(variables),
                    _dumps(headers),
                    1 if _to_bool(data.get("insecureSkipVerify")) else 0,
                    1 if count == 0 else 0,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM environments WHERE id = ?", (env_id,)).fetchone()
        return _environment_view(row)

    def update_environment(
        self, tenant_id: str, project_id: str, env_id: str, changes: dict[str, Any]
    ) -> dict[str, Any]:
        now = _utc_now()
        with self._session() as conn:
            row = conn.execute(
                "SELECT * FROM environments WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (env_id, tenant_id, project_id),
            ).fetchone()
            if row is None:
                raise StoreError("not_found", "环境不存在。")
            # The merge works on the RAW stored lists: values a request leaves empty (mask /
            # whitespace) keep their stored bytes verbatim — no seal, no decrypt — so keeping a
            # secret unchanged never depends on the sealing primitive being available.
            stored_variables = _loads(row["variables_json"], [])
            stored_headers = _loads(row["headers_json"], [])
            name = str(row["name"])
            if changes.get("name") is not None:
                name = _require_text(changes["name"], "环境名称")[:100]
            base_url = str(row["base_url"])
            if changes.get("baseUrl") is not None:
                base_url = _require_text(changes["baseUrl"], "Base URL")[:2000]
                _validate_base_url(base_url)
            variables = stored_variables
            if changes.get("variables") is not None:
                variables = _sealed(
                    _resolve_secrets(
                        _normalize_entries(changes["variables"], "变量", kind="variable"),
                        stored_variables,
                        "变量",
                    )
                )
            headers = stored_headers
            if changes.get("headers") is not None:
                headers = _sealed(
                    _resolve_secrets(
                        _normalize_entries(changes["headers"], "请求头", kind="header"),
                        stored_headers,
                        "请求头",
                    )
                )
            skip_verify = bool(row["insecure_skip_verify"])
            if changes.get("insecureSkipVerify") is not None:
                skip_verify = _to_bool(changes["insecureSkipVerify"])
            conn.execute(
                """
                UPDATE environments
                SET name = ?, base_url = ?, variables_json = ?, headers_json = ?,
                    insecure_skip_verify = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    name,
                    base_url,
                    _dumps(variables),
                    _dumps(headers),
                    1 if skip_verify else 0,
                    now,
                    env_id,
                ),
            )
            updated = conn.execute("SELECT * FROM environments WHERE id = ?", (env_id,)).fetchone()
        return _environment_view(updated)

    def delete_environment(self, tenant_id: str, project_id: str, env_id: str) -> None:
        with self._session() as conn:
            row = conn.execute(
                "SELECT is_default FROM environments WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (env_id, tenant_id, project_id),
            ).fetchone()
            if row is None:
                raise StoreError("not_found", "环境不存在。")
            was_default = bool(row["is_default"])
            conn.execute(
                "DELETE FROM environments WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (env_id, tenant_id, project_id),
            )
            if was_default:
                successor = conn.execute(
                    """
                    SELECT id FROM environments
                    WHERE tenant_id = ? AND project_id = ?
                    ORDER BY created_at DESC, rowid DESC
                    LIMIT 1
                    """,
                    (tenant_id, project_id),
                ).fetchone()
                if successor is not None:
                    conn.execute(
                        "UPDATE environments SET is_default = 1, updated_at = ? WHERE id = ?",
                        (_utc_now(), str(successor["id"])),
                    )

    def set_default_environment(
        self, tenant_id: str, project_id: str, env_id: str
    ) -> dict[str, Any]:
        now = _utc_now()
        with self._session() as conn:
            row = conn.execute(
                "SELECT id FROM environments WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (env_id, tenant_id, project_id),
            ).fetchone()
            if row is None:
                raise StoreError("not_found", "环境不存在。")
            conn.execute(
                "UPDATE environments SET is_default = 0 WHERE tenant_id = ? AND project_id = ?",
                (tenant_id, project_id),
            )
            conn.execute(
                "UPDATE environments SET is_default = 1, updated_at = ? WHERE id = ?",
                (now, env_id),
            )
            updated = conn.execute("SELECT * FROM environments WHERE id = ?", (env_id,)).fetchone()
        return _environment_view(updated)

    # ---------- APIs ----------

    @staticmethod
    def _api_values(data: dict[str, Any], base: dict[str, Any]) -> dict[str, Any]:
        """Merge an API payload over ``base`` (current values) and validate every given field."""
        out = dict(base)
        if data.get("name") is not None:
            out["name"] = _require_text(data["name"], "接口名称")[:200]
        if data.get("method") is not None:
            out["method"] = normalize_method(data["method"])
        if data.get("path") is not None:
            out["path"] = _require_text(data["path"], "接口路径")[:4096]
        for key, column, limit in _API_TEXT_FIELDS:
            if data.get(key) is not None:
                out[column] = str(data[key]).strip()[:limit]
        if data.get("module") is not None:
            out["module"] = normalize_directory_path(data["module"])
        if data.get("params") is not None:
            out["params"] = _normalize_params(data["params"])
        if data.get("bodyFields") is not None:
            out["body_fields"] = _normalize_body_fields(data["bodyFields"])
        if "bodyExample" in data:
            example = data["bodyExample"]
            out["body_example"] = None if example is None else _body_to_text(example)[:65536]
        return out

    @staticmethod
    def _api_values_from_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "name": str(row["name"]),
            "method": str(row["method"]),
            "path": str(row["path"]),
            "module": str(row["module"]),
            "summary": str(row["summary"]),
            "description": str(row["description"]),
            "params": _loads(row["params_json"], []),
            "body_fields": _loads(row["body_fields_json"], []),
            "body_example": str(row["body_example"]) if row["body_example"] is not None else None,
            "content_type": str(row["content_type"]) if row["content_type"] is not None else None,
        }

    def _insert_api(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        project_id: str,
        version_id: str,
        values: dict[str, Any],
        *,
        source: str,
        now: str,
    ) -> dict[str, Any]:
        api_id = _new_id("api")
        code = self._next_code(conn, tenant_id, project_id, "API")
        name = values["name"] or f"{values['method']} {values['path']}"[:200]
        conn.execute(
            """
            INSERT INTO apis (id, tenant_id, project_id, project_version_id, code, name, method, path,
                module, summary, description, params_json, body_fields_json, body_example,
                content_type, source, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                api_id,
                tenant_id,
                project_id,
                version_id,
                code,
                name,
                values["method"],
                values["path"],
                values["module"],
                values["summary"],
                values["description"],
                _dumps(values["params"]),
                _dumps(values["body_fields"]),
                values["body_example"],
                values["content_type"],
                source,
                now,
                now,
            ),
        )
        row = conn.execute("SELECT * FROM apis WHERE id = ?", (api_id,)).fetchone()
        return _row_to_api(row)

    def create_api(
        self, tenant_id: str, project_id: str, version_id: str, data: dict[str, Any]
    ) -> dict[str, Any]:
        values = self._api_values(data, _API_DEFAULTS)
        _require_text(values["name"], "接口名称")
        _require_text(values["method"], "请求方法")
        _require_text(values["path"], "接口路径")
        with self._session() as conn:
            _validate_model_refs(conn, tenant_id, project_id, version_id, values["body_fields"])
            return self._insert_api(
                conn, tenant_id, project_id, version_id, values, source="manual", now=_utc_now()
            )

    def update_api(
        self, tenant_id: str, project_id: str, api_id: str, changes: dict[str, Any]
    ) -> dict[str, Any]:
        with self._session() as conn:
            row = conn.execute(
                "SELECT * FROM apis WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (api_id, tenant_id, project_id),
            ).fetchone()
            if row is None:
                raise StoreError("not_found", "接口不存在。")
            values = self._api_values(changes, self._api_values_from_row(row))
            # 只在本次显式给出 bodyFields 时校验：其余编辑不动字段行，不替存量引用重审。
            if changes.get("bodyFields") is not None:
                _validate_model_refs(
                    conn, tenant_id, project_id, str(row["project_version_id"]), values["body_fields"]
                )
            self._update_api_values(conn, api_id, values)
            updated = conn.execute("SELECT * FROM apis WHERE id = ?", (api_id,)).fetchone()
        return _row_to_api(updated)

    @staticmethod
    def _update_api_values(
        conn: sqlite3.Connection, api_id: str, values: dict[str, Any]
    ) -> None:
        """Overwrite one API row's definition fields from ``values`` (shared by edit + import)."""
        conn.execute(
            """
            UPDATE apis
            SET name = ?, method = ?, path = ?, module = ?, summary = ?, description = ?,
                params_json = ?, body_fields_json = ?, body_example = ?, content_type = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                values["name"],
                values["method"],
                values["path"],
                values["module"],
                values["summary"],
                values["description"],
                _dumps(values["params"]),
                _dumps(values["body_fields"]),
                values["body_example"],
                values["content_type"],
                _utc_now(),
                api_id,
            ),
        )

    def set_api_status(
        self, tenant_id: str, project_id: str, api_id: str, status: Any
    ) -> dict[str, Any]:
        """Set one API's lifecycle status (pending 待测试 / tested 已测试).

        Deliberately does not touch ``updated_at``: the tree lists APIs by it, and flipping a
        status must not jump the row to the top. Editing the definition (``update_api``) keeps
        the current status — only debugging (worker) or an explicit ``apis/set-status`` moves it.
        """
        normalized = str(status or "").strip().lower()
        if normalized not in _API_STATUS_VALUES:
            raise StoreError("invalid_input", "接口状态不合法。")
        with self._session() as conn:
            found = conn.execute(
                "SELECT id FROM apis WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (api_id, tenant_id, project_id),
            ).fetchone()
            if found is None:
                raise StoreError("not_found", "接口不存在。")
            conn.execute("UPDATE apis SET status = ? WHERE id = ?", (normalized, api_id))
            updated = conn.execute("SELECT * FROM apis WHERE id = ?", (api_id,)).fetchone()
        return _row_to_api(updated)

    def delete_api(self, tenant_id: str, project_id: str, api_id: str) -> dict[str, Any]:
        """Deletes the API together with its test items: a case is aimed at its API, so with
        the API gone the case is meaningless. Cases that were steps of scenarios leave those
        step lists; the reply names the touched scenarios.

        ``refuse_linked`` does not apply to this cascade (WHTEST-1787): that guard is the model
        delete tool's authority boundary — a generation run must not scratch a case's execution
        unit. The page's own deletions (``tests/delete`` included) may remove linked items, and
        so does this cascade; the confirm dialog discloses the link loss.

        The cascade follows the *binding*, not the item row's own version (WHTEST-1788): the
        write side locks a case to same-version APIs (``tests/create`` / ``tests/update`` both
        refuse cross-version bindings), so the sweep only meets legacy cross-version rows —
        deleting them with the API beats stranding them with a dangling ``api_id``.
        """
        now = _utc_now()
        with self._session() as conn:
            found = conn.execute(
                "SELECT id FROM apis WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (api_id, tenant_id, project_id),
            ).fetchone()
            if found is None:
                raise StoreError("not_found", "接口不存在。")
            gone = {
                str(row["id"])
                for row in conn.execute(
                    "SELECT id FROM test_items WHERE api_id = ? AND tenant_id = ? AND project_id = ?",
                    (api_id, tenant_id, project_id),
                ).fetchall()
            }
            ordered = sorted(gone)
            for start in range(0, len(ordered), 200):
                chunk = ordered[start : start + 200]
                marks = ",".join("?" for _ in chunk)
                conn.execute(
                    f"DELETE FROM test_items WHERE tenant_id = ? AND project_id = ? "
                    f"AND id IN ({marks})",
                    [tenant_id, project_id, *chunk],
                )
            affected = self._drop_items_from_scenarios(conn, tenant_id, project_id, gone, now)
            conn.execute(
                "DELETE FROM apis WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (api_id, tenant_id, project_id),
            )
            conn.execute(
                "DELETE FROM api_debug_drafts WHERE api_id = ? AND tenant_id = ? AND project_id = ?",
                (api_id, tenant_id, project_id),
            )
        return {"removedCases": len(gone), "removedFromScenarios": affected}

    # ---------- API directories (stored in apis.module / api_modules.name) ----------

    @staticmethod
    def _norm_module_name(raw: Any) -> str:
        name = normalize_directory_path(raw)
        _require_text(name, "目录名称")
        return name

    @staticmethod
    def _directory_exists(
        conn: sqlite3.Connection,
        tenant_id: str,
        project_id: str,
        path: str,
        *,
        version_id: str | None = None,
    ) -> bool:
        """Whether the directory path (or one of its descendants) exists in any version scope."""
        scope = ["tenant_id = ?", "project_id = ?"]
        params: list[Any] = [tenant_id, project_id]
        if version_id:
            scope.append("project_version_id = ?")
            params.append(version_id)
        where = " AND ".join(scope)
        prefix = _child_prefix(path)
        width = len(prefix)
        if conn.execute(
            f"SELECT 1 FROM api_modules WHERE {where} "
            "AND (name = ? OR substr(name, 1, ?) = ?) LIMIT 1",
            [*params, path, width, prefix],
        ).fetchone() is not None:
            return True
        return conn.execute(
            f"SELECT 1 FROM apis WHERE {where} "
            "AND (module = ? OR substr(module, 1, ?) = ?) LIMIT 1",
            [*params, path, width, prefix],
        ).fetchone() is not None

    def create_module(
        self, tenant_id: str, project_id: str, version_id: str, raw_name: Any
    ) -> dict[str, Any]:
        name = self._norm_module_name(raw_name)
        now = _utc_now()
        module_id = _new_id("mod")
        with self._session() as conn:
            if self._directory_exists(
                conn, tenant_id, project_id, name, version_id=version_id
            ):
                raise StoreError("duplicate_name", "目录已存在。")
            conn.execute(
                """
                INSERT INTO api_modules (id, tenant_id, project_id, project_version_id, name,
                    created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (module_id, tenant_id, project_id, version_id, name, now, now),
            )
        return {"item": {"id": module_id, "name": name, "projectVersionId": version_id}}

    def rename_module(
        self, tenant_id: str, project_id: str, old_raw: Any, new_raw: Any
    ) -> dict[str, Any]:
        """Rename a directory (and its subtree) across every version."""
        old_name = normalize_directory_path(old_raw)
        if not old_name:
            raise StoreError("invalid_input", "无目录不能重命名。")
        new_name = self._norm_module_name(new_raw)
        now = _utc_now()
        with self._session() as conn:
            if not self._directory_exists(conn, tenant_id, project_id, old_name):
                raise StoreError("not_found", "目录不存在。")
            if old_name == new_name:
                return {"name": new_name, "renamed": 0}
            if new_name.startswith(f"{old_name}/"):
                raise StoreError("invalid_input", "不能把目录移动到它自己的子目录下。")
            if self._directory_exists(conn, tenant_id, project_id, new_name):
                raise StoreError("duplicate_name", "目标目录已存在。")
            old_prefix = _child_prefix(old_name)
            width = len(old_prefix)
            # substr(module, len(old)+1) keeps the "/child..." tail, so descendants follow the rename.
            cursor = conn.execute(
                """
                UPDATE apis
                SET module = CASE WHEN module = ? THEN ? ELSE ? || substr(module, ?) END,
                    updated_at = ?
                WHERE tenant_id = ? AND project_id = ?
                  AND (module = ? OR substr(module, 1, ?) = ?)
                """,
                (
                    old_name, new_name, new_name, len(old_name) + 1, now,
                    tenant_id, project_id, old_name, width, old_prefix,
                ),
            )
            conn.execute(
                """
                UPDATE api_modules
                SET name = CASE WHEN name = ? THEN ? ELSE ? || substr(name, ?) END,
                    updated_at = ?
                WHERE tenant_id = ? AND project_id = ?
                  AND (name = ? OR substr(name, 1, ?) = ?)
                """,
                (
                    old_name, new_name, new_name, len(old_name) + 1, now,
                    tenant_id, project_id, old_name, width, old_prefix,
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
        """Deletes a directory subtree together with the APIs inside and their test items.

        The same cascade as ``delete_api`` — a case is aimed at its API, and a folder delete is
        that folder's APIs going away — applied to every API whose module sits at or under the
        deleted path. ``version_id`` scopes the cascade to that version's subtree (its registry
        rows included), so same-named directories of other versions survive; ``None`` deletes
        across every version of the project. The item cascade still follows the *binding*, not
        the item row's own version (WHTEST-1788): an item bound from another version dies with
        the API too (write-side bindings are same-version-locked, so this only fires for legacy
        rows); standalone test items (``api_id IS NULL``) are untouched.
        """
        name = normalize_directory_path(raw_name)
        if not name:
            raise StoreError("invalid_input", "无目录不能删除。")
        now = _utc_now()
        with self._session() as conn:
            if not self._directory_exists(conn, tenant_id, project_id, name, version_id=version_id):
                raise StoreError("not_found", "目录不存在。")
            prefix = _child_prefix(name)
            width = len(prefix)
            version_clause = " AND project_version_id = ?" if version_id else ""
            version_params: list[Any] = [version_id] if version_id else []
            api_ids = [
                str(row["id"])
                for row in conn.execute(
                    "SELECT id FROM apis WHERE tenant_id = ? AND project_id = ?"
                    f"{version_clause} AND (module = ? OR substr(module, 1, ?) = ?)",
                    [tenant_id, project_id, *version_params, name, width, prefix],
                ).fetchall()
            ]
            gone: set[str] = set()
            for start in range(0, len(api_ids), 200):
                chunk = api_ids[start : start + 200]
                marks = ",".join("?" for _ in chunk)
                gone |= {
                    str(row["id"])
                    for row in conn.execute(
                        f"SELECT id FROM test_items WHERE tenant_id = ? AND project_id = ? "
                        f"AND api_id IN ({marks})",
                        [tenant_id, project_id, *chunk],
                    ).fetchall()
                }
            ordered = sorted(gone)
            for start in range(0, len(ordered), 200):
                chunk = ordered[start : start + 200]
                marks = ",".join("?" for _ in chunk)
                conn.execute(
                    f"DELETE FROM test_items WHERE tenant_id = ? AND project_id = ? "
                    f"AND id IN ({marks})",
                    [tenant_id, project_id, *chunk],
                )
            affected = self._drop_items_from_scenarios(conn, tenant_id, project_id, gone, now)
            for start in range(0, len(api_ids), 200):
                chunk = api_ids[start : start + 200]
                marks = ",".join("?" for _ in chunk)
                conn.execute(
                    f"DELETE FROM api_debug_drafts WHERE tenant_id = ? AND project_id = ? "
                    f"AND api_id IN ({marks})",
                    [tenant_id, project_id, *chunk],
                )
                conn.execute(
                    f"DELETE FROM apis WHERE tenant_id = ? AND project_id = ? AND id IN ({marks})",
                    [tenant_id, project_id, *chunk],
                )
            conn.execute(
                "DELETE FROM api_modules WHERE tenant_id = ? AND project_id = ?"
                f"{version_clause} AND (name = ? OR substr(name, 1, ?) = ?)",
                [tenant_id, project_id, *version_params, name, width, prefix],
            )
        return {
            "removedApis": len(api_ids),
            "removedCases": len(gone),
            "removedFromScenarios": affected,
        }

    def delete_apis(
        self, tenant_id: str, project_id: str, api_ids: list[str]
    ) -> dict[str, Any]:
        """Delete several API definitions at once; their test items are deleted with them and
        leave the scenarios that used them as steps. Like the single delete, the cascade follows
        the binding across versions (WHTEST-1788; write-side bindings are same-version-locked,
        so cross-version rows here are legacy data) — version-scoping would strand them with a
        dangling ``api_id``."""
        ids = list(dict.fromkeys(str(item).strip() for item in api_ids if str(item).strip()))
        if not ids:
            raise StoreError("invalid_input", "请选择要删除的接口。")
        if len(ids) > 500:
            raise StoreError("invalid_input", "一次最多删除 500 个接口。")
        now = _utc_now()
        deleted: list[str] = []
        gone_items: set[str] = set()
        affected: list[dict[str, str]] = []
        with self._session() as conn:
            found: list[str] = []
            for start in range(0, len(ids), 200):
                chunk = ids[start : start + 200]
                placeholders = ",".join("?" for _ in chunk)
                found.extend(
                    str(row["id"])
                    for row in conn.execute(
                        f"SELECT id FROM apis WHERE tenant_id = ? AND project_id = ? "
                        f"AND id IN ({placeholders})",
                        [tenant_id, project_id, *chunk],
                    ).fetchall()
                )
            if not found:
                return {"deleted": 0, "ids": [], "removedCases": 0, "removedFromScenarios": []}
            for start in range(0, len(found), 200):
                chunk = found[start : start + 200]
                placeholders = ",".join("?" for _ in chunk)
                gone_items.update(
                    str(row["id"])
                    for row in conn.execute(
                        f"SELECT id FROM test_items WHERE tenant_id = ? AND project_id = ? "
                        f"AND api_id IN ({placeholders})",
                        [tenant_id, project_id, *chunk],
                    ).fetchall()
                )
            ordered_items = sorted(gone_items)
            for start in range(0, len(ordered_items), 200):
                chunk = ordered_items[start : start + 200]
                marks = ",".join("?" for _ in chunk)
                conn.execute(
                    f"DELETE FROM test_items WHERE tenant_id = ? AND project_id = ? "
                    f"AND id IN ({marks})",
                    [tenant_id, project_id, *chunk],
                )
            affected = self._drop_items_from_scenarios(conn, tenant_id, project_id, gone_items, now)
            for start in range(0, len(found), 200):
                chunk = found[start : start + 200]
                marks = ",".join("?" for _ in chunk)
                conn.execute(
                    f"DELETE FROM api_debug_drafts WHERE tenant_id = ? AND project_id = ? "
                    f"AND api_id IN ({marks})",
                    [tenant_id, project_id, *chunk],
                )
                conn.execute(
                    f"DELETE FROM apis WHERE tenant_id = ? AND project_id = ? "
                    f"AND id IN ({marks})",
                    [tenant_id, project_id, *chunk],
                )
            deleted.extend(found)
        return {
            "deleted": len(deleted),
            "ids": deleted,
            "removedCases": len(gone_items),
            "removedFromScenarios": affected,
        }

    def list_apis_for_export(
        self,
        tenant_id: str,
        project_id: str,
        *,
        project_version_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """All API definitions in scope (no paging) for the export action."""
        clauses = ["tenant_id = ?", "project_id = ?"]
        params: list[Any] = [tenant_id, project_id]
        if project_version_id:
            clauses.append("project_version_id = ?")
            params.append(project_version_id)
        with self._session() as conn:
            rows = conn.execute(
                f"SELECT * FROM apis WHERE {' AND '.join(clauses)} "
                "ORDER BY module COLLATE NOCASE, code COLLATE NOCASE, rowid",
                params,
            ).fetchall()
        return [_row_to_api(row) for row in rows]

    def find_api(self, tenant_id: str, project_id: str, api_id: str) -> dict[str, Any] | None:
        with self._session() as conn:
            row = conn.execute(
                "SELECT * FROM apis WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (api_id, tenant_id, project_id),
            ).fetchone()
        return _row_to_api(row) if row is not None else None

    def get_apis(
        self, tenant_id: str, project_id: str, api_ids: list[str]
    ) -> dict[str, dict[str, Any]]:
        """Full API views for the given ids in one transaction (read tools list pages)."""
        wanted = [str(item) for item in dict.fromkeys(api_ids) if str(item).strip()]
        found: dict[str, dict[str, Any]] = {}
        if not wanted:
            return found
        with self._session() as conn:
            for start in range(0, len(wanted), 500):
                chunk = wanted[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT * FROM apis WHERE tenant_id = ? AND project_id = ? "
                    f"AND id IN ({placeholders})",
                    (tenant_id, project_id, *chunk),
                ).fetchall()
                for row in rows:
                    item = _row_to_api(row)
                    found[str(item["id"])] = item
        return found

    def get_api(self, tenant_id: str, project_id: str, api_id: str) -> dict[str, Any]:
        found = self.find_api(tenant_id, project_id, api_id)
        if found is None:
            raise StoreError("not_found", "接口不存在。")
        return found

    def get_api_debug_draft(
        self, tenant_id: str, project_id: str, api_id: str
    ) -> dict[str, Any] | None:
        """The saved debug request of one API, or ``None`` when it was never saved."""
        with self._session() as conn:
            if self._api_row(conn, tenant_id, project_id, api_id) is None:
                raise StoreError("not_found", "接口不存在。")
            row = conn.execute(
                """
                SELECT request_json FROM api_debug_drafts
                WHERE api_id = ? AND tenant_id = ? AND project_id = ?
                """,
                (api_id, tenant_id, project_id),
            ).fetchone()
        if row is None:
            return None
        loaded = _loads(row["request_json"], {})
        return loaded if isinstance(loaded, dict) else {}

    def get_api_debug_draft_state(
        self, tenant_id: str, project_id: str, api_id: str
    ) -> dict[str, Any]:
        """The saved debug request plus its assertions / extracts (``item`` is None without a draft)."""
        with self._session() as conn:
            if self._api_row(conn, tenant_id, project_id, api_id) is None:
                raise StoreError("not_found", "接口不存在。")
            row = conn.execute(
                """
                SELECT request_json, assertions_json, extracts_json FROM api_debug_drafts
                WHERE api_id = ? AND tenant_id = ? AND project_id = ?
                """,
                (api_id, tenant_id, project_id),
            ).fetchone()
        if row is None:
            return {"item": None, "assertions": [], "extracts": []}
        loaded = _loads(row["request_json"], {})
        request = loaded if isinstance(loaded, dict) else {}
        stored_asserts = [item for item in _loads(row["assertions_json"], []) if isinstance(item, dict)]
        stored_extracts = [item for item in _loads(row["extracts_json"], []) if isinstance(item, dict)]
        # 统一后置操作：草稿的 request.post 是唯一口径——统一行派生两数组；旧行在内存里并档。
        unified = merge_unified_post(request, stored_asserts, stored_extracts)
        derived_asserts, derived_extracts, has_typed = post_rule_views(unified)
        if has_typed:
            stored_asserts, stored_extracts = derived_asserts, derived_extracts
        return {
            "item": unified,
            "assertions": stored_asserts,
            "extracts": stored_extracts,
        }

    def save_api_debug_draft(
        self,
        tenant_id: str,
        project_id: str,
        api_id: str,
        request: dict[str, Any],
        *,
        assertions: list[dict[str, Any]] | None = None,
        extracts: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        now = _utc_now()
        # 统一后置操作：顶层数组并入 request.post 再落库（两数组原样照存，兼容旧读源）。
        request = merge_unified_post(request, assertions or [], extracts or [])
        with self._session() as conn:
            if self._api_row(conn, tenant_id, project_id, api_id) is None:
                raise StoreError("not_found", "接口不存在。")
            conn.execute(
                """
                INSERT INTO api_debug_drafts
                    (tenant_id, project_id, api_id, request_json, assertions_json, extracts_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (tenant_id, project_id, api_id)
                DO UPDATE SET request_json = excluded.request_json,
                    assertions_json = excluded.assertions_json,
                    extracts_json = excluded.extracts_json,
                    updated_at = excluded.updated_at
                """,
                (
                    tenant_id,
                    project_id,
                    api_id,
                    _dumps(request),
                    _dumps(assertions or []),
                    _dumps(extracts or []),
                    now,
                ),
            )
        return {"apiId": api_id, "updatedAt": now}

    @staticmethod
    def _api_row(
        conn: sqlite3.Connection, tenant_id: str, project_id: str, api_id: str
    ) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT id FROM apis WHERE id = ? AND tenant_id = ? AND project_id = ?",
            (api_id, tenant_id, project_id),
        ).fetchone()

    def list_apis(
        self,
        tenant_id: str,
        project_id: str,
        *,
        project_version_id: str | None = None,
        keyword: str | None = None,
        match_cases: bool = False,
        method: str | None = None,
        module: str | None = None,
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
        list_all: bool = False,
    ) -> dict[str, Any]:
        if list_all:
            # 树一次取整棵：忽略分页参数，按全量上限截断（total 仍如实返回，超出即说明触顶）。
            page, page_size = 1, MAX_LIST_ALL
        else:
            page, page_size = _paging(page, page_size)
        clauses = ["a.tenant_id = ?", "a.project_id = ?"]
        params: list[Any] = [tenant_id, project_id]
        if project_version_id:
            clauses.append("a.project_version_id = ?")
            params.append(project_version_id)
        # 接口页的树在搜索时同时命中接口本身或它名下的接口用例名称（关联项的 name 存的就是
        # 用例快照标题），让只记得用例名的人也能找到接口；下面的计数徽标同样只数命中的用例。
        keyword_cases: list[Any] = []
        if keyword:
            like = _like(keyword)
            if match_cases:
                keyword_cases = [like]
                clauses.append(
                    "(lower(a.code) LIKE ? ESCAPE '\\' OR lower(a.name) LIKE ? ESCAPE '\\' "
                    "OR lower(a.path) LIKE ? ESCAPE '\\' OR EXISTS ("
                    "SELECT 1 FROM test_items t WHERE t.api_id = a.id "
                    "AND t.tenant_id = a.tenant_id AND t.project_id = a.project_id "
                    "AND lower(t.name) LIKE ? ESCAPE '\\'))"
                )
                params.extend([like, like, like, like])
            else:
                clauses.append(
                    "(lower(a.code) LIKE ? ESCAPE '\\' OR lower(a.name) LIKE ? ESCAPE '\\' "
                    "OR lower(a.path) LIKE ? ESCAPE '\\')"
                )
                params.extend([like, like, like])
        where = " AND ".join(clauses)
        item_where = where
        item_params = list(params)
        if method:
            item_where += " AND a.method = ?"
            item_params.append(str(method).strip().upper())
        if module:
            item_where += " AND a.module = ?"
            item_params.append(str(module).strip())
        # itemCount 是接口树上目录行 / 接口行尾的用例数徽标（WHTEST-2510），必须与展开接口时的行
        # （tests/list 按用例行自身版本过滤）同一口径：存量里用例行版本与接口不同的行在
        # 「当前版本」下展开看不到，也不计入；不带版本（全部版本）照数。
        count_params: list[Any] = list(keyword_cases)
        count_version = ""
        if project_version_id:
            count_version = " AND t.project_version_id = ?"
            count_params.append(project_version_id)
        if keyword and match_cases:
            count_expr = (
                "(SELECT COUNT(*) FROM test_items t WHERE t.api_id = a.id "
                "AND t.tenant_id = a.tenant_id AND t.project_id = a.project_id "
                f"AND lower(t.name) LIKE ? ESCAPE '\\'{count_version})"
            )
        else:
            count_expr = (
                "(SELECT COUNT(*) FROM test_items t WHERE t.api_id = a.id "
                f"AND t.tenant_id = a.tenant_id AND t.project_id = a.project_id{count_version})"
            )
        with self._session() as conn:
            total = int(
                conn.execute(
                    f"SELECT COUNT(*) AS cnt FROM apis a WHERE {item_where}", item_params
                ).fetchone()["cnt"]
            )
            # count_expr 在 SELECT 列表里：它的占位符按 SQL 文本顺序排最前，count_params 要先给
            rows = conn.execute(
                f"""
                SELECT a.*, {count_expr} AS item_count
                FROM apis a
                WHERE {item_where}
                ORDER BY a.updated_at DESC, a.rowid DESC
                LIMIT ? OFFSET ?
                """,
                [*count_params, *item_params, page_size, (page - 1) * page_size],
            ).fetchall()
            modules = [
                str(item["module"])
                for item in conn.execute(
                    f"SELECT DISTINCT module FROM apis a WHERE {where} AND module != '' ORDER BY module",
                    params,
                ).fetchall()
            ]
            module_scope = ["tenant_id = ?", "project_id = ?"]
            module_params: list[Any] = [tenant_id, project_id]
            if project_version_id:
                module_scope.append("project_version_id = ?")
                module_params.append(project_version_id)
            modules.extend(
                str(row["name"])
                for row in conn.execute(
                    f"SELECT DISTINCT name FROM api_modules WHERE {' AND '.join(module_scope)}",
                    module_params,
                ).fetchall()
            )
            modules = sorted(set(modules))
        items = []
        for row in rows:
            item = _row_to_api(row)
            items.append({key: item[key] for key in _API_LIST_KEYS} | {"itemCount": int(row["item_count"])})
        return {
            "items": items,
            "total": total,
            "page": page,
            "pageSize": page_size,
            "modules": modules,
        }

    def apply_import(
        self,
        tenant_id: str,
        project_id: str,
        version_id: str,
        *,
        source_name: str,
        items: Any,
        source_ref: str | None = None,
        update_existing: bool = False,
        model_id_by_name: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(items, list):
            raise StoreError("invalid_input", "items 必须是数组。")
        if source_ref is not None and len(str(source_ref)) > 200:
            raise StoreError("invalid_input", "sourceRef 过长。")
        selected = [
            item
            for item in items
            if isinstance(item, dict) and _to_bool(item.get("selected"), default=True)
        ]
        if not selected:
            raise StoreError("invalid_input", "没有选中任何接口。")
        lowered = str(source_name or "").strip().lower()
        fallback_source = "curl" if lowered.endswith((".txt", ".sh")) else "openapi"
        created: list[dict[str, Any]] = []
        updated = 0
        skipped = 0
        now = _utc_now()
        with self._session() as conn:
            existing = {
                (str(row["method"]).upper(), str(row["path"]))
                for row in conn.execute(
                    """
                    SELECT method, path FROM apis
                    WHERE tenant_id = ? AND project_id = ? AND project_version_id = ?
                    """,
                    (tenant_id, project_id, version_id),
                ).fetchall()
            }
            # Keys created by this very import: a second occurrence of the same request inside
            # one file must count as skipped, never as an update of the row it just made.
            fresh: set[tuple[str, str]] = set()
            for item in selected[:500]:
                if model_id_by_name:
                    item = _resolve_model_refs(item, model_id_by_name)
                values = self._api_values(item, _API_DEFAULTS)
                _require_text(values["method"], "请求方法")
                _require_text(values["path"], "接口路径")
                _validate_model_refs(conn, tenant_id, project_id, version_id, values["body_fields"])
                source = str(item.get("source") or fallback_source)
                if source not in API_SOURCES:
                    source = fallback_source
                key = (values["method"], values["path"])
                if key in existing or key in fresh:
                    if update_existing and key not in fresh:
                        # Rewrite every row holding this key (hand-created duplicates exist):
                        # leaving stale copies behind silently diverges them (WHTEST-1690).
                        rows = conn.execute(
                            """
                            SELECT id FROM apis
                            WHERE tenant_id = ? AND project_id = ? AND project_version_id = ?
                                AND method = ? AND path = ?
                            """,
                            (tenant_id, project_id, version_id, values["method"], values["path"]),
                        ).fetchall()
                        if rows:
                            for row in rows:
                                self._update_api_values(conn, str(row["id"]), values)
                            updated += 1
                            continue
                    skipped += 1
                    continue
                fresh.add(key)
                created.append(
                    self._insert_api(
                        conn, tenant_id, project_id, version_id, values, source=source, now=now
                    )
                )
        return {"created": len(created), "updated": updated, "items": created, "skipped": skipped}

    # ---------- data models ----------

    @staticmethod
    def _row_to_model(row: sqlite3.Row, *, brief: bool = False) -> dict[str, Any]:
        item: dict[str, Any] = {
            "id": str(row["id"]),
            "name": str(row["name"]),
            "description": str(row["description"] or ""),
            "versionId": str(row["project_version_id"] or ""),
            "createdAt": str(row["created_at"]),
            "updatedAt": str(row["updated_at"]),
        }
        if brief:
            # 列表页不带字段表（一页 50 个模型 × 最多 200 行字段会顶破 1 MiB RPC 帧）；
            # 字段表由 models/get 按需取。
            item["fieldCount"] = len(_loads(row["fields_json"], []))
            return item
        item["fields"] = _loads(row["fields_json"], [])
        return item

    def existing_model_names(self, tenant_id: str, project_id: str, version_id: str) -> set[str]:
        """Names the target version already holds: the import preview marks those ``duplicate``."""
        with self._session() as conn:
            rows = conn.execute(
                "SELECT name FROM api_data_models "
                "WHERE tenant_id = ? AND project_id = ? AND project_version_id = ?",
                (tenant_id, project_id, version_id),
            ).fetchall()
        return {str(row["name"]) for row in rows}

    @staticmethod
    def _model_values(data: dict[str, Any]) -> dict[str, Any]:
        fields: list[dict[str, Any]] = []
        raw_fields = data.get("fields")
        for field in raw_fields if isinstance(raw_fields, list) else []:
            if not isinstance(field, dict):
                continue
            name = str(field.get("name") or "").strip()[:200]
            if not name:
                continue
            fields.append(
                {
                    "name": name,
                    "type": str(field.get("type") or "")[:60],
                    "required": bool(field.get("required")),
                    "description": str(field.get("description") or "")[:500],
                }
            )
            if len(fields) >= MAX_MODEL_FIELDS:
                break
        return {
            "name": str(data.get("name") or "").strip()[:200],
            "description": str(data.get("description") or "")[:2000],
            "fields": fields,
        }

    def _insert_model(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        project_id: str,
        version_id: str,
        values: dict[str, Any],
        now: str,
    ) -> dict[str, Any]:
        model_id = _new_id("mdl")
        conn.execute(
            """
            INSERT INTO api_data_models (id, tenant_id, project_id, project_version_id, name,
                description, fields_json, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                model_id,
                tenant_id,
                project_id,
                version_id,
                values["name"],
                values["description"],
                _dumps(values["fields"]),
                now,
                now,
            ),
        )
        return {
            "id": model_id,
            "name": values["name"],
            "description": values["description"],
            "fields": values["fields"],
            "versionId": version_id,
        }

    def apply_import_models(
        self,
        tenant_id: str,
        project_id: str,
        version_id: str,
        *,
        models: Any,
        update_existing: bool = False,
    ) -> dict[str, Any]:
        """Store the selected models of one import: a same-name model of the target version is
        rewritten when ``update_existing`` is set, skipped otherwise (the contract of
        ``apply_import``, keyed by name instead of method + path)."""
        if not isinstance(models, list):
            raise StoreError("invalid_input", "models 必须是数组。")
        selected = [
            item
            for item in models
            if isinstance(item, dict) and _to_bool(item.get("selected"), default=True)
        ]
        if not selected:
            raise StoreError("invalid_input", "没有选中任何数据模型。")
        if len(selected) > MAX_IMPORT_MODELS:
            raise StoreError("invalid_input", f"一次最多导入 {MAX_IMPORT_MODELS} 个数据模型。")
        created: list[dict[str, Any]] = []
        updated = 0
        skipped = 0
        # 名字 → id（created / updated / 已存在的 skipped 都算）：接口落库要把字段行的 ``ref``
        # 换成 modelId，模型没被勾选导入的名字不进这张表，引用就地丢弃、保留内联类型。
        id_by_name: dict[str, str] = {}
        now = _utc_now()
        with self._session() as conn:
            existing = {
                str(row["name"]): str(row["id"])
                for row in conn.execute(
                    "SELECT id, name FROM api_data_models "
                    "WHERE tenant_id = ? AND project_id = ? AND project_version_id = ?",
                    (tenant_id, project_id, version_id),
                ).fetchall()
            }
            # 同名模型在一次导入里出现两次：第二条按重复跳过，不写成第一次刚插出的那行。
            fresh: set[str] = set()
            for item in selected:
                values = self._model_values(item)
                _require_text(values["name"], "数据模型名称")
                name = values["name"]
                if name in fresh:
                    skipped += 1
                    continue
                if name in existing:
                    id_by_name[name] = existing[name]
                    if update_existing:
                        conn.execute(
                            """
                            UPDATE api_data_models SET description = ?, fields_json = ?, updated_at = ?
                            WHERE id = ? AND tenant_id = ? AND project_id = ?
                            """,
                            (
                                values["description"],
                                _dumps(values["fields"]),
                                now,
                                existing[name],
                                tenant_id,
                                project_id,
                            ),
                        )
                        updated += 1
                    else:
                        skipped += 1
                    continue
                fresh.add(name)
                created_item = self._insert_model(conn, tenant_id, project_id, version_id, values, now)
                id_by_name[name] = str(created_item["id"])
                created.append(created_item)
        return {
            "created": len(created),
            "updated": updated,
            "items": created,
            "skipped": skipped,
            "idByName": id_by_name,
        }

    def list_data_models(
        self,
        tenant_id: str,
        project_id: str,
        *,
        project_version_id: str | None = None,
        keyword: str | None = None,
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
        sort_by: str | None = None,
        sort_dir: str | None = None,
    ) -> dict[str, Any]:
        """Brief model rows of one page (no field tables); the browser loads fields via models/get."""
        page, page_size = _paging(page, page_size)
        clauses = ["tenant_id = ?", "project_id = ?"]
        params: list[Any] = [tenant_id, project_id]
        if project_version_id:
            clauses.append("project_version_id = ?")
            params.append(project_version_id)
        if keyword:
            like = _like(keyword)
            clauses.append("(lower(name) LIKE ? ESCAPE '\\' OR lower(description) LIKE ? ESCAPE '\\')")
            params.extend([like, like])
        where = " AND ".join(clauses)
        order = _order_by(
            sort_by,
            sort_dir,
            _MODEL_SORT_COLUMNS,
            default="name COLLATE NOCASE, rowid",
            tiebreak="rowid",
        )
        with self._session() as conn:
            total = int(
                conn.execute(f"SELECT COUNT(*) AS cnt FROM api_data_models WHERE {where}", params)
                .fetchone()["cnt"]
            )
            rows = conn.execute(
                f"SELECT * FROM api_data_models WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?",
                [*params, page_size, (page - 1) * page_size],
            ).fetchall()
        return {
            "items": [self._row_to_model(row, brief=True) for row in rows],
            "total": total,
            "page": page,
            "pageSize": page_size,
        }

    def get_data_model(self, tenant_id: str, project_id: str, model_id: str) -> dict[str, Any]:
        with self._session() as conn:
            row = conn.execute(
                "SELECT * FROM api_data_models WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (model_id, tenant_id, project_id),
            ).fetchone()
        if row is None:
            raise StoreError("not_found", "数据模型不存在。")
        return self._row_to_model(row)

    def update_data_model(
        self, tenant_id: str, project_id: str, model_id: str, changes: dict[str, Any]
    ) -> dict[str, Any]:
        """Edit one model's identity (name / description) or replace its field table. Fields are
        normalized by ``_model_values`` like an import; references are by id, so a rename keeps
        every API's ``modelId`` pointing here and the doc view picks up the edits live."""
        with self._session() as conn:
            row = conn.execute(
                "SELECT * FROM api_data_models WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (model_id, tenant_id, project_id),
            ).fetchone()
            if row is None:
                raise StoreError("not_found", "数据模型不存在。")
            name = str(row["name"])
            if changes.get("name") is not None:
                name = _require_text(changes["name"], "数据模型名称")[:200]
            description = str(row["description"] or "")
            if changes.get("description") is not None:
                description = str(changes["description"]).strip()[:2000]
            fields = _loads(row["fields_json"], [])
            if changes.get("fields") is not None:
                fields = self._model_values({"fields": changes["fields"]})["fields"]
            if name != str(row["name"]):
                # 只有改名会撞版本内同名唯一；先查再写，把 UNIQUE 报错换成可读的 duplicate_name。
                dup = conn.execute(
                    "SELECT 1 FROM api_data_models WHERE tenant_id = ? AND project_id = ? "
                    "AND project_version_id = ? AND name = ? AND id != ?",
                    (tenant_id, project_id, str(row["project_version_id"] or ""), name, model_id),
                ).fetchone()
                if dup is not None:
                    raise StoreError("duplicate_name", f"该版本已有同名数据模型：{name[:64]}。")
            conn.execute(
                """
                UPDATE api_data_models
                SET name = ?, description = ?, fields_json = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND project_id = ?
                """,
                (name, description, _dumps(fields), _utc_now(), model_id, tenant_id, project_id),
            )
        return self.get_data_model(tenant_id, project_id, model_id)

    def delete_data_model(self, tenant_id: str, project_id: str, model_id: str) -> None:
        with self._session() as conn:
            found = conn.execute(
                "SELECT 1 FROM api_data_models WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (model_id, tenant_id, project_id),
            ).fetchone()
            if found is None:
                raise StoreError("not_found", "数据模型不存在。")
            # 引用保护：还有接口字段行引用（任何版本——modelId 全项目唯一，跨版本命中即脏数据）时
            # 拒删，让页面先解除引用；硬删会静默打断文档展开与示例生成。
            used = conn.execute(
                "SELECT COUNT(*) AS cnt FROM apis "
                "WHERE tenant_id = ? AND project_id = ? AND body_fields_json LIKE ?",
                (tenant_id, project_id, f'%"modelId":"{model_id}"%'),
            ).fetchone()
            if used is not None and int(used["cnt"]):
                raise StoreError(
                    "model_in_use",
                    f"数据模型仍被 {int(used['cnt'])} 个接口引用，请先移除接口里的模型引用再删除。",
                    {"apiCount": int(used["cnt"])},
                )
            conn.execute(
                "DELETE FROM api_data_models WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (model_id, tenant_id, project_id),
            )

    def get_models_by_ids(
        self, tenant_id: str, project_id: str, version_id: str, ids: Any
    ) -> list[dict[str, Any]]:
        """Batch fetch for the doc view / example builder: full rows (fields included) of the
        referenced models, scoped to the API's version. Missing ids just stay absent — callers
        degrade to the inlined type text instead of failing the whole read."""
        if not isinstance(ids, list):
            raise StoreError("invalid_input", "ids 必须是数组。")
        wanted = sorted({str(mid).strip() for mid in ids if str(mid or "").strip()})[:MAX_EXPAND_IDS]
        if not wanted:
            return []
        placeholders = ",".join("?" * len(wanted))
        with self._session() as conn:
            rows = conn.execute(
                "SELECT * FROM api_data_models "
                f"WHERE tenant_id = ? AND project_id = ? AND project_version_id = ? AND id IN ({placeholders})",
                (tenant_id, project_id, version_id, *wanted),
            ).fetchall()
        return [self._row_to_model(row) for row in rows]

    # ---------- test items ----------

    @staticmethod
    def _api_prefill(
        conn: sqlite3.Connection, tenant_id: str, project_id: str, api_id: str | None
    ) -> dict[str, Any] | None:
        """Values a test item inherits from its linked API (raises when the API is missing)."""
        if not api_id:
            return None
        row = conn.execute(
            "SELECT * FROM apis WHERE id = ? AND tenant_id = ? AND project_id = ?",
            (api_id, tenant_id, project_id),
        ).fetchone()
        if row is None:
            raise StoreError("not_found", "关联的接口不存在。")
        return _api_row_prefill(row)

    def _insert_test_item(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        project_id: str,
        version_id: str,
        *,
        name: str,
        api_id: str | None,
        request: dict[str, Any],
        assertions: list[dict[str, Any]],
        extracts: list[dict[str, Any]],
        test_case: dict[str, str] | None,
        created_by: str,
        now: str,
    ) -> dict[str, Any]:
        # 统一后置操作：顶层断言 / 提取并入 request.post（post 已带规则项时原样保留），
        # 两数组照原样落列（旧客户端的兼容读源）。
        request = merge_unified_post(request, assertions, extracts)
        item_id = _new_id("test")
        conn.execute(
            """
            INSERT INTO test_items (id, tenant_id, project_id, project_version_id, name, api_id,
                request_json, assertions_json, extracts_json, test_case_id, test_case_json,
                created_by, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                item_id,
                tenant_id,
                project_id,
                version_id,
                name,
                api_id,
                _dumps(request),
                _dumps(assertions),
                _dumps(extracts),
                test_case["id"] if test_case else None,
                _dumps(test_case) if test_case else None,
                created_by,
                now,
                now,
            ),
        )
        api_row = None
        if api_id:
            api_row = conn.execute(
                "SELECT id, code, name, method, path FROM apis WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (api_id, tenant_id, project_id),
            ).fetchone()
        row = conn.execute("SELECT * FROM test_items WHERE id = ?", (item_id,)).fetchone()
        return _row_to_test_item(row, api_row)

    def create_test_item(
        self,
        tenant_id: str,
        project_id: str,
        version_id: str,
        data: dict[str, Any],
        *,
        actor: str,
    ) -> dict[str, Any]:
        # A linked item takes its name from the snapshot title; a standalone one is named by hand.
        test_case = (
            _normalize_test_case(data["testCase"]) if data.get("testCase") is not None else None
        )
        name = (
            test_case["title"]
            if test_case is not None
            else _require_text(data.get("name"), "接口用例名称")[:200]
        )
        if data.get("request") is not None and not isinstance(data["request"], dict):
            raise StoreError("invalid_input", "请求定义 request 必须是对象。")
        api_id = str(data.get("apiId") or "").strip() or None
        if not api_id:
            # 接口用例必须挂在接口下（树上不再有「独立用例」分组）：缺 apiId 直接拒绝。
            raise StoreError("invalid_input", "接口用例必须挂在接口下：请提供 apiId。")
        now = _utc_now()
        try:
            with self._session() as conn:
                if test_case is not None:
                    # A case is one executable unit: it may already be represented by a scenario.
                    self._assert_case_link_free(conn, tenant_id, project_id, test_case)
                # 用例的生命周期跟随接口（WHTEST-1788 的写入侧收口）：绑定的接口必须与用例同一
                # 版本，跨版本绑定从写入处禁掉，删接口的级联才自然只删本版本用例。缺失接口仍按
                # _api_prefill 的 not_found 报。
                prefill = self._api_prefill(conn, tenant_id, project_id, api_id)
                if api_id and conn.execute(
                    "SELECT 1 FROM apis WHERE id = ? AND tenant_id = ? AND project_id = ? "
                    "AND project_version_id = ?",
                    (api_id, tenant_id, project_id, version_id),
                ).fetchone() is None:
                    # 提示带接口名即可，内部 id 不回显（WHTEST-2359 同口径）；缺失接口在
                    # _api_prefill 已按 not_found 报，这里的兜底分支只防同事务竞态空窗。
                    named = conn.execute(
                        "SELECT name FROM apis WHERE id = ? AND tenant_id = ? AND project_id = ?",
                        (api_id, tenant_id, project_id),
                    ).fetchone()
                    api_label = f"接口「{named['name']}」" if named is not None else "接口"
                    raise StoreError(
                        "invalid_input",
                        f"{api_label}不属于目标项目版本，接口用例只能绑定同一版本的接口。",
                    )
                item = self._insert_test_item(
                    conn,
                    tenant_id,
                    project_id,
                    version_id,
                    name=name,
                    api_id=api_id,
                    request=_normalize_request_input(
                        data.get("request"),
                        prefill,
                    ),
                    assertions=normalize_assertions(data.get("assertions")),
                    extracts=normalize_extracts(data.get("extracts")),
                    test_case=test_case,
                    created_by=actor,
                    now=now,
                )
        except sqlite3.IntegrityError as exc:
            # Only the partial unique index on the link is a business conflict; any other
            # integrity failure is a real error and must not be disguised as "already linked".
            detail = str(exc)
            if test_case is not None and (
                "uq_at_items_case" in detail or "test_case_id" in detail
            ):
                raise StoreError("test_case_already_linked", "该测试用例已关联接口用例") from exc
            raise
        return item

    @staticmethod
    def _load_test_item(
        conn: sqlite3.Connection, tenant_id: str, project_id: str, item_id: str
    ) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT * FROM test_items WHERE id = ? AND tenant_id = ? AND project_id = ?",
            (item_id, tenant_id, project_id),
        ).fetchone()
        if row is None:
            return None
        api_row = None
        if row["api_id"]:
            api_row = conn.execute(
                "SELECT id, code, name, method, path FROM apis WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (str(row["api_id"]), tenant_id, project_id),
            ).fetchone()
        return _row_to_test_item(row, api_row)

    def find_test_item(
        self, tenant_id: str, project_id: str, item_id: str
    ) -> dict[str, Any] | None:
        with self._session() as conn:
            return self._load_test_item(conn, tenant_id, project_id, item_id)

    def find_test_items(
        self, tenant_id: str, project_id: str, item_ids: Sequence[str]
    ) -> dict[str, dict[str, Any]]:
        """``{id: item}`` for many test items, read in ONE session; an id that does not exist —
        or belongs to another tenant or project — is simply absent.

        ``find_test_item`` opens and closes a connection per id. On the network volume a
        deployment keeps its plugin data on that is tens of milliseconds each, which is how
        launching a 94-item suite came to answer after eleven seconds (WHTEST-2555).
        """
        ids = list(dict.fromkeys(item_ids))
        found: dict[str, dict[str, Any]] = {}
        if not ids:
            return found

        with self._session() as conn:

            def rows_in(table: str, columns: str, keys: list[str]) -> list[sqlite3.Row]:
                rows: list[sqlite3.Row] = []
                for start in range(0, len(keys), MAX_ID_LOOKUP):
                    part = keys[start : start + MAX_ID_LOOKUP]
                    rows.extend(
                        conn.execute(
                            f"SELECT {columns} FROM {table} WHERE tenant_id = ? AND project_id = ? "
                            f"AND id IN ({', '.join('?' * len(part))})",
                            (tenant_id, project_id, *part),
                        ).fetchall()
                    )
                return rows

            rows = rows_in("test_items", "*", ids)
            # The API rows are scoped exactly like the single lookup: an API of another tenant
            # or project reads as "no API" rather than leaking in.
            api_ids = list(dict.fromkeys(str(row["api_id"]) for row in rows if row["api_id"]))
            api_rows = rows_in("apis", "id, code, name, method, path", api_ids)
            apis = {str(row["id"]): row for row in api_rows}
            for row in rows:
                found[str(row["id"])] = _row_to_test_item(
                    row, apis.get(str(row["api_id"])) if row["api_id"] else None
                )
        return found

    def existing_api_keys(
        self, tenant_id: str, project_id: str, version_id: str
    ) -> set[tuple[str, str]]:
        """``(METHOD, path)`` of the APIs a version already holds."""
        with self._session() as conn:
            rows = conn.execute(
                "SELECT method, path FROM apis WHERE tenant_id = ? AND project_id = ? AND project_version_id = ?",
                (tenant_id, project_id, version_id),
            ).fetchall()
        return {(str(row["method"]).upper(), str(row["path"])) for row in rows}

    def get_test_item(self, tenant_id: str, project_id: str, item_id: str) -> dict[str, Any]:
        found = self.find_test_item(tenant_id, project_id, item_id)
        if found is None:
            raise StoreError("not_found", "接口用例不存在。")
        return found

    def update_test_item(
        self,
        tenant_id: str,
        project_id: str,
        item_id: str,
        changes: dict[str, Any],
    ) -> dict[str, Any]:
        with self._session() as conn:
            row = conn.execute(
                "SELECT * FROM test_items WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (item_id, tenant_id, project_id),
            ).fetchone()
            if row is None:
                raise StoreError("not_found", "接口用例不存在。")
            sets: dict[str, Any] = {}
            if changes.get("name") is not None:
                if row["test_case_id"] is not None:
                    # The name mirrors the snapshot title; unlinking is what frees it.
                    raise StoreError(
                        "invalid_input", "关联用例的接口用例名称随用例快照，不能单独修改。"
                    )
                sets["name"] = _require_text(changes["name"], "接口用例名称")[:200]
            api_id = str(row["api_id"]) if row["api_id"] else None
            if "apiId" in changes:
                api_id = str(changes["apiId"] or "").strip() or None
                if not api_id:
                    # 接口用例必须挂在接口下：树上不再有「独立用例」分组，编辑不能把绑定清空。
                    raise StoreError("invalid_input", "接口用例必须挂在接口下：不能解除接口绑定。")
                # Same check as create: the item must not point at a missing API.
                self._api_prefill(conn, tenant_id, project_id, api_id)
                # 用例的生命周期跟随接口（WHTEST-1788 的写入侧收口）：换绑的接口必须与用例
                # 所在版本一致；按用例行自己的版本判，全版本视图按 id 编辑不受所选版本影响。
                if conn.execute(
                    "SELECT 1 FROM apis WHERE id = ? AND tenant_id = ? AND project_id = ? "
                    "AND project_version_id = ?",
                    (api_id, tenant_id, project_id, str(row["project_version_id"])),
                ).fetchone() is None:
                    # 同 create：提示带接口名，内部 id 不回显（WHTEST-2359 同口径）。
                    named = conn.execute(
                        "SELECT name FROM apis WHERE id = ? AND tenant_id = ? AND project_id = ?",
                        (api_id, tenant_id, project_id),
                    ).fetchone()
                    api_label = f"接口「{named['name']}」" if named is not None else "接口"
                    raise StoreError(
                        "invalid_input",
                        f"{api_label}不属于该用例所在的项目版本，接口用例只能绑定同一版本的接口。",
                    )
                sets["api_id"] = api_id
            if changes.get("request") is not None:
                if not isinstance(changes["request"], dict):
                    raise StoreError("invalid_input", "请求定义 request 必须是对象。")
                partial_request = changes["request"]
                # 部分更新带 request：字段级叠加到行里已有的请求上（WHTEST-2028，1918
                # 的推广）——未提及的 pre / post / query / headers 等保持不变，「只改路径」
                # 的部分更新不再顺手丢前置或后置。载荷里的 None 由 normalize 清掉。
                if row["request_json"]:
                    row_request = _loads(row["request_json"], {})
                    if isinstance(row_request, dict) and row_request:
                        partial_request = {**row_request, **partial_request}
                sets["request_json"] = _dumps(
                    _normalize_request_input(
                        partial_request, self._api_prefill(conn, tenant_id, project_id, api_id)
                    )
                )
            if changes.get("assertions") is not None:
                sets["assertions_json"] = _dumps(normalize_assertions(changes["assertions"]))
            if changes.get("extracts") is not None:
                sets["extracts_json"] = _dumps(normalize_extracts(changes["extracts"]))
            if any(key in sets for key in ("request_json", "assertions_json", "extracts_json")):
                # 统一后置操作：请求与两数组一起落（顶层数组并入 request.post），保持两种
                # 形态不再分叉。本次请求显式送了断言 / 提取（WHTEST-1918）→ 替换口径：
                # 两数组是权威值，post 里已带的规则项被替换，绝不静默丢弃调用方的更新。
                merged_request = merge_unified_post(
                    _loads(sets.get("request_json") or row["request_json"], {}),
                    _loads(sets.get("assertions_json") or row["assertions_json"], []),
                    _loads(sets.get("extracts_json") or row["extracts_json"], []),
                    explicit="assertions_json" in sets or "extracts_json" in sets,
                    explicit_types=frozenset(
                        t
                        for t, given in (
                            ("assert", "assertions_json" in sets),
                            ("extract", "extracts_json" in sets),
                        )
                        if given
                    ),
                )
                sets["request_json"] = _dumps(merged_request)
                derived_a, derived_e, _typed = post_rule_views(merged_request)
                sets.setdefault("assertions_json", _dumps(derived_a))
                sets.setdefault("extracts_json", _dumps(derived_e))
            if sets:
                sets["updated_at"] = _utc_now()
                assignments = ", ".join(f"{column} = ?" for column in sets)
                conn.execute(
                    f"UPDATE test_items SET {assignments} "
                    "WHERE id = ? AND tenant_id = ? AND project_id = ?",
                    [*sets.values(), item_id, tenant_id, project_id],
                )
            self._acknowledge_case_mark(conn, "test_items", item_id)
            updated = self._load_test_item(conn, tenant_id, project_id, item_id)
        assert updated is not None
        return updated

    @staticmethod
    def _acknowledge_case_mark(conn: sqlite3.Connection, table: str, row_id: str) -> None:
        """Drop a ``changed`` mark from the linked-case snapshot of one row: saving confirms it.

        A ``deleted`` mark states a fact that saving does not alter, so it travels with the link
        until the link is removed. Only the mark moves here, so no timestamp is bumped.
        ``table`` is one of the two fixed names below, never caller input.
        """
        if table not in ("test_items", "scenarios"):
            raise ValueError(f"unsupported table: {table}")
        row = conn.execute(f"SELECT test_case_json FROM {table} WHERE id = ?", (row_id,)).fetchone()
        if row is None:
            return
        test_case = _loads(row["test_case_json"], None)
        mark = _load_case_mark(test_case)
        if mark is None or mark["state"] != "changed":
            return
        stored = dict(test_case)
        stored.pop("change", None)
        conn.execute(
            f"UPDATE {table} SET test_case_json = ? WHERE id = ?", (_dumps(stored), row_id)
        )

    @staticmethod
    def _drop_items_from_scenarios(
        conn: sqlite3.Connection,
        tenant_id: str,
        project_id: str,
        gone_ids: set[str],
        now: str,
    ) -> list[dict[str, str]]:
        """Remove deleted test items from every scenario's steps; return the touched scenarios.

        Scenarios keep their step order; the deleted items are dropped from both the legacy
        item_ids column and the step table.
        """
        affected: list[dict[str, str]] = []
        if not gone_ids:
            return affected
        for scenario in conn.execute(
            """
            SELECT id, code, name, item_ids_json, steps_json FROM scenarios
            WHERE tenant_id = ? AND project_id = ?
            ORDER BY created_at ASC, rowid ASC
            """,
            (tenant_id, project_id),
        ).fetchall():
            ids = [str(item) for item in _loads(scenario["item_ids_json"], [])]
            remaining = [item for item in ids if item not in gone_ids]
            if len(remaining) == len(ids):
                continue
            steps = [step for step in _loads(scenario["steps_json"], []) if isinstance(step, dict)]
            # 纯引用步骤随删（跟随源用例）；带请求副本的步骤是场景自己的内容，保留
            # （itemId 成为失效引用，执行与保存都以副本为准，WHTEST-1951）。
            kept_steps = [
                step for step in steps
                if not (str(step.get("itemId") or "") in gone_ids and not step.get("request"))
            ]
            conn.execute(
                "UPDATE scenarios SET item_ids_json = ?, steps_json = ?, updated_at = ? WHERE id = ?",
                (_dumps(remaining), _dumps(kept_steps), now, str(scenario["id"])),
            )
            affected.append(
                {"id": str(scenario["id"]), "code": str(scenario["code"]), "name": str(scenario["name"])}
            )
        return affected

    def delete_test_item(
        self,
        tenant_id: str,
        project_id: str,
        item_id: str,
        *,
        refuse_linked: bool = False,
    ) -> list[dict[str, str]]:
        """Deletes the test item; returns the scenarios it was a step of (their step lists shrink).

        ``refuse_linked`` is for the model's delete tool: an item linked to a test case is that
        case's execution unit, never scratch data of a generation run (WHTEST-1447's class).
        """
        now = _utc_now()
        with self._session() as conn:
            found = conn.execute(
                "SELECT id, test_case_id FROM test_items "
                "WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (item_id, tenant_id, project_id),
            ).fetchone()
            if found is None:
                raise StoreError("not_found", "接口用例不存在。")
            if refuse_linked and found["test_case_id"]:
                raise StoreError(
                    "invalid_input",
                    "该接口用例关联着测试用例，生成工具不能删除；要解除关联请到页面上操作。",
                )
            conn.execute(
                "DELETE FROM test_items WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (item_id, tenant_id, project_id),
            )
            return self._drop_items_from_scenarios(conn, tenant_id, project_id, {item_id}, now)

    def unlink_test_item(self, tenant_id: str, project_id: str, item_id: str) -> dict[str, Any]:
        """Drop the test-case link; the item keeps its name (the snapshot title) as a standalone."""
        with self._session() as conn:
            row = conn.execute(
                "SELECT test_case_id FROM test_items "
                "WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (item_id, tenant_id, project_id),
            ).fetchone()
            if row is None:
                raise StoreError("not_found", "接口用例不存在。")
            if row["test_case_id"] is None:
                raise StoreError("invalid_input", "该接口用例未关联测试用例。")
            conn.execute(
                """
                UPDATE test_items SET test_case_id = NULL, test_case_json = NULL, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND project_id = ?
                """,
                (_utc_now(), item_id, tenant_id, project_id),
            )
            updated = self._load_test_item(conn, tenant_id, project_id, item_id)
        assert updated is not None
        return updated

    def delete_test_items(
        self, tenant_id: str, project_id: str, item_ids: list[str]
    ) -> dict[str, Any]:
        """Delete several test items at once and drop them from every scenario's steps."""
        ids = list(dict.fromkeys(str(item).strip() for item in item_ids if str(item).strip()))
        if not ids:
            raise StoreError("invalid_input", "请选择要删除的接口用例。")
        if len(ids) > 500:
            raise StoreError("invalid_input", "一次最多删除 500 个接口用例。")
        now = _utc_now()
        deleted: list[str] = []
        affected: list[dict[str, str]] = []
        with self._session() as conn:
            for start in range(0, len(ids), 200):
                chunk = ids[start : start + 200]
                placeholders = ",".join("?" for _ in chunk)
                found = [
                    str(row["id"])
                    for row in conn.execute(
                        f"SELECT id FROM test_items WHERE tenant_id = ? AND project_id = ? "
                        f"AND id IN ({placeholders})",
                        [tenant_id, project_id, *chunk],
                    ).fetchall()
                ]
                if not found:
                    continue
                gone = set(found)
                deleted.extend(found)
                affected.extend(
                    self._drop_items_from_scenarios(conn, tenant_id, project_id, gone, now)
                )
            for start in range(0, len(ids), 200):
                chunk = ids[start : start + 200]
                placeholders = ",".join("?" for _ in chunk)
                conn.execute(
                    f"DELETE FROM test_items WHERE tenant_id = ? AND project_id = ? "
                    f"AND id IN ({placeholders})",
                    [tenant_id, project_id, *chunk],
                )
        return {"deleted": len(deleted), "ids": deleted, "removedFromScenarios": affected}

    def linked_case_ids(self, tenant_id: str, project_id: str) -> list[str]:
        """Test case ids already linked to a test item or a scenario of this project.

        A case is one executable unit: the pickers disable every id in this set, regardless of
        which of the two carriers holds it.
        """
        with self._session() as conn:
            rows = conn.execute(
                """
                SELECT test_case_id FROM test_items
                WHERE tenant_id = ? AND project_id = ? AND test_case_id IS NOT NULL
                UNION
                SELECT test_case_id FROM scenarios
                WHERE tenant_id = ? AND project_id = ? AND test_case_id IS NOT NULL
                LIMIT 5000
                """,
                (tenant_id, project_id, tenant_id, project_id),
            ).fetchall()
        return [str(row["test_case_id"]) for row in rows]

    def list_test_items(
        self,
        tenant_id: str,
        project_id: str,
        *,
        project_version_id: str | None = None,
        keyword: str | None = None,
        module: str | None = None,
        linked: str | None = None,
        api_id: str | None = None,
        unbound: bool = False,
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
        list_all: bool = False,
    ) -> dict[str, Any]:
        if list_all:
            # 树的全量取数：一个接口名下的用例一次拿完（上限 MAX_LIST_ALL）。
            page, page_size = 1, MAX_LIST_ALL
        else:
            page, page_size = _paging(page, page_size)
        # The snapshot's module wins over the API's; reading the snapshot needs the json1
        # extension, so without it only the API module is available (same guard as the keyword).
        module_expr = "a.module"
        if self.json1:
            module_expr = (
                "(CASE WHEN json_extract(t.test_case_json, '$.module') IS NOT NULL "
                "AND json_extract(t.test_case_json, '$.module') != '' "
                "THEN json_extract(t.test_case_json, '$.module') ELSE a.module END)"
            )
        join = (
            "LEFT JOIN apis a ON a.id = t.api_id AND a.tenant_id = t.tenant_id "
            "AND a.project_id = t.project_id"
        )
        clauses = ["t.tenant_id = ?", "t.project_id = ?"]
        params: list[Any] = [tenant_id, project_id]
        if project_version_id:
            clauses.append("t.project_version_id = ?")
            params.append(project_version_id)
        if keyword:
            like = _like(keyword)
            terms = ["lower(t.name) LIKE ? ESCAPE '\\'"]
            likes = [like]
            if self.json1:
                terms.append("lower(json_extract(t.test_case_json, '$.code')) LIKE ? ESCAPE '\\'")
                likes.append(like)
                terms.append("lower(json_extract(t.request_json, '$.path')) LIKE ? ESCAPE '\\'")
                likes.append(like)
            clauses.append("(" + " OR ".join(terms) + ")")
            params.extend(likes)
        where = " AND ".join(clauses)
        item_where = where
        item_params = list(params)
        if module:
            item_where += f" AND {module_expr} = ?"
            item_params.append(str(module).strip())
        if linked:
            state = str(linked).strip().lower()
            if state == "linked":
                item_where += " AND t.test_case_id IS NOT NULL"
            elif state == "local":
                item_where += " AND t.test_case_id IS NULL"
        if api_id:
            item_where += " AND t.api_id = ?"
            item_params.append(str(api_id).strip())
        elif unbound:
            # 只看没有绑定接口定义的接口用例（补绑迁移兜不到的存量行）。页面已不再使用，
            # 参数按互通契约保留（只增不改），供已接入 tests.list@1 的旧消费方继续过滤。
            item_where += " AND t.api_id IS NULL"
        with self._session() as conn:
            total = int(
                conn.execute(
                    f"SELECT COUNT(*) AS cnt FROM test_items t {join} WHERE {item_where}",
                    item_params,
                ).fetchone()["cnt"]
            )
            rows = conn.execute(
                f"""
                SELECT t.*, a.code AS api_code, a.name AS api_name, {module_expr} AS module
                FROM test_items t
                {join}
                WHERE {item_where}
                ORDER BY t.updated_at DESC, t.rowid DESC
                LIMIT ? OFFSET ?
                """,
                [*item_params, page_size, (page - 1) * page_size],
            ).fetchall()
            modules = [
                str(item["module"])
                for item in conn.execute(
                    f"""
                    SELECT DISTINCT {module_expr} AS module
                    FROM test_items t
                    {join}
                    WHERE {where} AND {module_expr} != ''
                    ORDER BY module
                    """,
                    params,
                ).fetchall()
            ]
        return {
            "items": [_row_to_test_item(row, brief=True) for row in rows],
            "total": total,
            "page": page,
            "pageSize": page_size,
            "modules": modules,
        }

    # ---------- scenarios ----------

    def _insert_scenario(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        project_id: str,
        version_id: str,
        *,
        name: str,
        description: str,
        item_ids: list[str],
        steps: list[dict[str, Any]],
        failure_strategy: str,
        test_case: dict[str, str] | None,
        now: str,
        dataset: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        scenario_id = _new_id("scn")
        code = self._next_code(conn, tenant_id, project_id, "SC")
        conn.execute(
            """
            INSERT INTO scenarios (id, tenant_id, project_id, project_version_id, code, name, description,
                item_ids_json, steps_json, failure_strategy, dataset_json, test_case_id, test_case_json,
                created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                scenario_id,
                tenant_id,
                project_id,
                version_id,
                code,
                name,
                description,
                _dumps(item_ids),
                _dumps(steps),
                failure_strategy,
                _dumps(dataset) if dataset is not None else None,
                test_case["id"] if test_case else None,
                _dumps(test_case) if test_case else None,
                now,
                now,
            ),
        )
        row = conn.execute("SELECT * FROM scenarios WHERE id = ?", (scenario_id,)).fetchone()
        return _row_to_scenario(row, full=True)

    @staticmethod
    def _case_link_owner(
        conn: sqlite3.Connection,
        tenant_id: str,
        project_id: str,
        case_id: str,
        *,
        exclude_scenario_id: str | None = None,
    ) -> str:
        """Where the case is already linked: ``test_item`` / ``scenario`` / ``""``.

        A case represents one executable unit, so the two links are mutually exclusive. The DB
        unique indexes only guard each table on its own; this cross-table check runs inside the
        write transaction (connections are serialized by ``_LOCK``).
        """
        if conn.execute(
            "SELECT 1 FROM test_items WHERE tenant_id = ? AND project_id = ? AND test_case_id = ?",
            (tenant_id, project_id, case_id),
        ).fetchone() is not None:
            return "test_item"
        sql = (
            "SELECT 1 FROM scenarios WHERE tenant_id = ? AND project_id = ? AND test_case_id = ?"
        )
        params: list[Any] = [tenant_id, project_id, case_id]
        if exclude_scenario_id:
            sql += " AND id != ?"
            params.append(exclude_scenario_id)
        if conn.execute(sql, params).fetchone() is not None:
            return "scenario"
        return ""

    def _assert_case_link_free(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        project_id: str,
        test_case: dict[str, str],
        *,
        exclude_scenario_id: str | None = None,
    ) -> None:
        if self._case_link_owner(
            conn,
            tenant_id,
            project_id,
            test_case["id"],
            exclude_scenario_id=exclude_scenario_id,
        ):
            raise StoreError("test_case_already_linked", "该测试用例已关联其他接口用例或场景用例。")

    @staticmethod
    def _normalize_item_ids(
        conn: sqlite3.Connection, tenant_id: str, project_id: str, raw: Any
    ) -> list[str]:
        if raw is None:
            return []
        if not isinstance(raw, list):
            raise StoreError("invalid_input", "itemIds 必须是数组。")
        ids = list(dict.fromkeys(str(item).strip() for item in raw if str(item).strip()))
        if len(ids) > 500:
            raise StoreError("invalid_input", "场景用例最多 500 个步骤。")
        for item_id in ids:
            if conn.execute(
                "SELECT 1 FROM test_items WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (item_id, tenant_id, project_id),
            ).fetchone() is None:
                raise StoreError("not_found", "场景用例里包含不存在的接口用例。")
        return ids

    def create_scenario(
        self, tenant_id: str, project_id: str, version_id: str, data: dict[str, Any]
    ) -> dict[str, Any]:
        # A linked scenario takes its name from the case snapshot, like a linked test item.
        test_case = (
            _normalize_test_case(data["testCase"]) if data.get("testCase") is not None else None
        )
        name = (
            test_case["title"]
            if test_case is not None
            else _require_text(data.get("name"), "场景用例名称")[:200]
        )
        dataset = (
            _normalize_scenario_dataset(data.get("dataset"))
            if data.get("dataset") is not None
            else None
        )
        with self._session() as conn:
            if test_case is not None:
                self._assert_case_link_free(conn, tenant_id, project_id, test_case)
            try:
                steps = _scenario_steps_from_payload(conn, tenant_id, project_id, data) or []
                return self._insert_scenario(
                    conn,
                    tenant_id,
                    project_id,
                    version_id,
                    name=name,
                    description=str(data.get("description") or "").strip()[:20000],
                    item_ids=_scenario_item_ids(steps),
                    steps=steps,
                    failure_strategy=_normalize_failure_strategy(data.get("failureStrategy")),
                    test_case=test_case,
                    now=_utc_now(),
                    dataset=dataset,
                )
            except sqlite3.IntegrityError as exc:
                detail = str(exc)
                if test_case is not None and (
                    "uq_at_scenarios_case" in detail or "test_case_id" in detail
                ):
                    raise StoreError(
                        "test_case_already_linked", "该测试用例已关联其他接口用例或场景用例。"
                    ) from exc
                raise

    def update_scenario(
        self, tenant_id: str, project_id: str, scenario_id: str, changes: dict[str, Any]
    ) -> dict[str, Any]:
        with self._session() as conn:
            row = conn.execute(
                "SELECT * FROM scenarios WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (scenario_id, tenant_id, project_id),
            ).fetchone()
            if row is None:
                raise StoreError("not_found", "场景用例不存在。")
            test_case = (
                _normalize_test_case(changes["testCase"])
                if changes.get("testCase") is not None
                else None
            )
            if test_case is not None:
                self._assert_case_link_free(
                    conn,
                    tenant_id,
                    project_id,
                    test_case,
                    exclude_scenario_id=scenario_id,
                )
            if test_case is not None:
                name = test_case["title"]
            elif changes.get("name") is not None:
                if row["test_case_id"] is not None:
                    # The name mirrors the snapshot title; unlinking is what frees it.
                    raise StoreError(
                        "invalid_input", "关联用例的场景用例名称随用例快照，不能单独修改。"
                    )
                name = _require_text(changes["name"], "场景用例名称")[:200]
            else:
                name = str(row["name"])
            description = (
                str(changes["description"]).strip()[:20000]
                if changes.get("description") is not None
                else str(row["description"])
            )
            steps = _scenario_steps_from_payload(conn, tenant_id, project_id, changes)
            if steps is None:
                # 不携带步骤的部分更新（改名 / 换描述 / 改失败策略）：存量步骤原样保留
                # ——含 wait 步骤与启停状态，绝不按 itemIds 回退重建（WHTEST-1725）。
                steps = [step for step in _loads(row["steps_json"], []) if isinstance(step, dict)]
                if not steps:
                    legacy_ids = [str(item) for item in _loads(row["item_ids_json"], [])]
                    steps = [
                        {"id": f"st-{index}", "type": "case", "enabled": True, "itemId": item_id}
                        for index, item_id in enumerate(legacy_ids)
                    ]
            failure_strategy = (
                _normalize_failure_strategy(changes["failureStrategy"])
                if changes.get("failureStrategy") is not None
                else _normalize_failure_strategy(row["failure_strategy"] if "failure_strategy" in row.keys() else "continue")
            )
            if test_case is not None:
                # Submitting the same linked case confirms it (see `_acknowledge_case_mark`); a
                # different case is a fresh link and starts without any mark.
                stored_case = _loads(row["test_case_json"], None)
                stored_mark = (
                    _load_case_mark(stored_case)
                    if test_case["id"] == str(row["test_case_id"] or "")
                    else None
                )
                snapshot = dict(test_case)
                if stored_mark is not None and stored_mark["state"] == "deleted":
                    snapshot["change"] = stored_mark
                case_id, case_json = test_case["id"], _dumps(snapshot)
            else:
                case_id = row["test_case_id"]
                case_json = row["test_case_json"]
            if "dataset" in changes:
                dataset = _normalize_scenario_dataset(changes.get("dataset"))
            else:
                stored_dataset = row["dataset_json"] if "dataset_json" in row.keys() else None
                dataset = _loads(stored_dataset, None)
            try:
                conn.execute(
                    """
                    UPDATE scenarios
                    SET name = ?, description = ?, item_ids_json = ?, steps_json = ?,
                        failure_strategy = ?, dataset_json = ?, test_case_id = ?, test_case_json = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        name,
                        description,
                        _dumps(_scenario_item_ids(steps)),
                        _dumps(steps),
                        failure_strategy,
                        _dumps(dataset) if dataset is not None else None,
                        case_id,
                        case_json,
                        _utc_now(),
                        scenario_id,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                detail = str(exc)
                if test_case is not None and (
                    "uq_at_scenarios_case" in detail or "test_case_id" in detail
                ):
                    raise StoreError(
                        "test_case_already_linked", "该测试用例已关联其他接口用例或场景用例。"
                    ) from exc
                raise
            self._acknowledge_case_mark(conn, "scenarios", scenario_id)
            updated = conn.execute("SELECT * FROM scenarios WHERE id = ?", (scenario_id,)).fetchone()
        return _row_to_scenario(updated, full=True)

    def notify_case_changes(
        self,
        tenant_id: str,
        project_id: str,
        changes: list[dict[str, Any]],
        *,
        actor: str,
    ) -> list[dict[str, Any]]:
        """Mark the test item or scenario of the project that links each changed case.

        A case is one executable unit: at most one test item OR one scenario of the project links
        it (in any version), so a notification lands on at most one row. `changes` are validated
        ``{id, change, fields?, code?, title?, module?, priority?, status?}`` entries addressed by
        case id. ``deleted``
        keeps the last known snapshot. ``changed`` may refresh the snapshot with the case's
        current fields — the linked name follows the title, exactly as it does on a link — and
        raises the mark when a field the rows were designed from moved (or when the notification
        names no field: unknown is treated as a change); a new module or priority alone only
        refreshes the snapshot. ``deleted`` wins over a later ``changed``: a deleted case does not
        come back, so such a notification is stale. Only a snapshot that really moves bumps
        ``updated_at`` — a mark alone must not reorder the lists.

        Returns one ``{id, change, linked}`` per change: whether a row of this project links the
        case and carries the mark now. A case nobody links is not an error (the provider calls on
        a best-effort basis).
        """
        now = _utc_now()
        by = str(actor or "").strip()[:MAX_CASE_CHANGE_BY_CHARS]
        by_id = {str(change["id"]): change for change in changes}
        if not by_id:
            return []
        ids = list(by_id)
        counts = {case_id: 0 for case_id in ids}
        placeholders = ",".join("?" for _ in ids)
        with self._session() as conn:
            for table in ("test_items", "scenarios"):
                rows = conn.execute(
                    f"SELECT id, name, test_case_id, test_case_json FROM {table} "
                    f"WHERE tenant_id = ? AND project_id = ? AND test_case_id IN ({placeholders})",
                    [tenant_id, project_id, *ids],
                ).fetchall()
                for row in rows:
                    case_id = str(row["test_case_id"])
                    snapshot = _loads(row["test_case_json"], None)
                    # A snapshot that does not describe its own link is left alone: repairing rows
                    # is not this call's job, and guessing a title could overwrite a real one.
                    if not isinstance(snapshot, dict) or str(snapshot.get("id") or "") != case_id:
                        continue
                    change = by_id[case_id]
                    current = _load_case_mark(snapshot)
                    if (
                        change["change"] == "changed"
                        and current is not None
                        and current["state"] == "deleted"
                    ):
                        # A deleted case does not come back: such a notification is stale.
                        continue
                    fields = list(change.get("fields") or [])
                    merged = dict(snapshot)
                    name = str(row["name"])
                    moved = False
                    if change["change"] == "deleted":
                        merged["change"] = {
                            "state": "deleted",
                            "at": now,
                            "fields": [],
                            "by": by,
                        }
                    else:
                        for field in ("code", "title", "module", "priority", "status"):
                            if change.get(field):
                                merged[field] = change[field]
                        try:
                            # The normalizer keeps the six snapshot fields only; the mark is
                            # put back below.
                            refreshed = _normalize_test_case(merged)
                        except StoreError:
                            refreshed = None
                        if refreshed is not None:
                            moved = any(
                                refreshed[field] != str(snapshot.get(field) or "")
                                for field in refreshed
                            )
                            if moved:
                                merged = refreshed
                                name = refreshed["title"]
                        # Only a change to what the linked row was built from is worth a mark: a
                        # new module or priority just refreshes the snapshot and leaves the mark
                        # stored before exactly as it was. No named field means unknown.
                        if not fields or any(field in CASE_CONTENT_FIELDS for field in fields):
                            merged["change"] = {
                                "state": "changed",
                                "at": now,
                                "fields": fields,
                                "by": by,
                            }
                        elif current is not None:
                            merged["change"] = current
                    if moved:
                        conn.execute(
                            f"UPDATE {table} SET name = ?, test_case_json = ?, updated_at = ? "
                            "WHERE id = ?",
                            (name, _dumps(merged), now, str(row["id"])),
                        )
                    elif merged != snapshot:
                        conn.execute(
                            f"UPDATE {table} SET test_case_json = ? WHERE id = ?",
                            (_dumps(merged), str(row["id"])),
                        )
                    if _load_case_mark(merged) is not None:
                        counts[case_id] += 1
        return [
            {"id": case_id, "change": by_id[case_id]["change"], "linked": bool(counts[case_id])}
            for case_id in ids
        ]

    def unlink_scenario(
        self, tenant_id: str, project_id: str, scenario_id: str
    ) -> dict[str, Any]:
        """Drop the test-case link; the scenario keeps its name as a standalone scenario."""
        with self._session() as conn:
            row = conn.execute(
                "SELECT test_case_id FROM scenarios "
                "WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (scenario_id, tenant_id, project_id),
            ).fetchone()
            if row is None:
                raise StoreError("not_found", "场景用例不存在。")
            if row["test_case_id"] is None:
                raise StoreError("invalid_input", "该场景用例未关联测试用例。")
            conn.execute(
                """
                UPDATE scenarios SET test_case_id = NULL, test_case_json = NULL, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND project_id = ?
                """,
                (_utc_now(), scenario_id, tenant_id, project_id),
            )
            updated = conn.execute("SELECT * FROM scenarios WHERE id = ?", (scenario_id,)).fetchone()
        return _row_to_scenario(updated, full=True)

    def delete_scenario(
        self,
        tenant_id: str,
        project_id: str,
        scenario_id: str,
        *,
        drop_unused_steps: bool = False,
        drop_only_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        """Deletes the scenario; its step items stay, exactly as when the page deletes one.

        An agent removing a scenario it generated itself asks for ``drop_unused_steps``: the
        steps no other scenario references go with it. Returns what went away.
        """
        with self._session() as conn:
            row = conn.execute(
                "SELECT id, code, name, item_ids_json, steps_json FROM scenarios "
                "WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (scenario_id, tenant_id, project_id),
            ).fetchone()
            if row is None:
                raise StoreError("not_found", "场景用例不存在。")
            conn.execute(
                "DELETE FROM scenarios WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (scenario_id, tenant_id, project_id),
            )
            # 只统计纯引用步骤（WHTEST-2022）：带请求副本的步骤是场景自己的内容，
            # 删场景不连带删它们的源接口用例。
            steps_raw = [s for s in _loads(row["steps_json"], []) if isinstance(s, dict)]
            if steps_raw:
                drop_candidates = [
                    str(s.get("itemId"))
                    for s in steps_raw
                    if s.get("type") == "case" and not s.get("request") and s.get("itemId")
                ]
            else:
                drop_candidates = [str(i) for i in _loads(row["item_ids_json"], [])]
            if drop_only_ids is not None:
                # A job turn only removes the steps the job itself created (WHTEST-1461).
                drop_candidates = [item for item in drop_candidates if item in drop_only_ids]
            dropped = (
                self._delete_unreferenced_items(conn, tenant_id, project_id, drop_candidates)
                if drop_unused_steps
                else []
            )
            return {
                "id": str(row["id"]),
                "code": str(row["code"]),
                "name": str(row["name"]),
                "droppedStepIds": dropped,
            }

    def delete_scenarios(
        self, tenant_id: str, project_id: str, scenario_ids: list[str]
    ) -> dict[str, Any]:
        """Delete several scenarios at once; step items stay, exactly as a page delete does."""
        ids = list(dict.fromkeys(str(item).strip() for item in scenario_ids if str(item).strip()))
        if not ids:
            raise StoreError("invalid_input", "请选择要删除的场景用例。")
        if len(ids) > 500:
            raise StoreError("invalid_input", "一次最多删除 500 个场景用例。")
        deleted: list[str] = []
        with self._session() as conn:
            for start in range(0, len(ids), 200):
                chunk = ids[start : start + 200]
                placeholders = ",".join("?" for _ in chunk)
                found = [
                    str(row["id"])
                    for row in conn.execute(
                        f"SELECT id FROM scenarios WHERE tenant_id = ? AND project_id = ? "
                        f"AND id IN ({placeholders})",
                        [tenant_id, project_id, *chunk],
                    ).fetchall()
                ]
                if not found:
                    continue
                deleted.extend(found)
                # 按 chunk 整块删：不存在的 id 是 no-op，绑定数与 placeholders 保持一致。
                conn.execute(
                    f"DELETE FROM scenarios WHERE tenant_id = ? AND project_id = ? "
                    f"AND id IN ({placeholders})",
                    [tenant_id, project_id, *chunk],
                )
        return {"deleted": len(deleted), "ids": deleted}

    @staticmethod
    def _reference_counts(
        conn: sqlite3.Connection, tenant_id: str, project_id: str
    ) -> dict[str, int]:
        """How many scenarios of the project list each test item as a step."""
        counts: dict[str, int] = {}
        for row in conn.execute(
            "SELECT item_ids_json FROM scenarios WHERE tenant_id = ? AND project_id = ?",
            (tenant_id, project_id),
        ).fetchall():
            for item in dict.fromkeys(str(i) for i in _loads(row["item_ids_json"], [])):
                counts[item] = counts.get(item, 0) + 1
        return counts

    @classmethod
    def _delete_unreferenced_items(
        cls, conn: sqlite3.Connection, tenant_id: str, project_id: str, item_ids: list[str]
    ) -> list[str]:
        """Delete the given test items that no scenario references any more.

        A test item linked to a test case is never deleted here (WHTEST-1447): the link is the
        case's execution unit, not a scratch step of the scenario being removed — it stays as a
        standalone item.
        """
        wanted = [item for item in dict.fromkeys(item_ids) if item]
        if not wanted:
            return []
        referenced = cls._reference_counts(conn, tenant_id, project_id)
        dropped: list[str] = []
        for item_id in wanted:
            if item_id in referenced:
                continue
            found = conn.execute(
                "DELETE FROM test_items WHERE id = ? AND tenant_id = ? AND project_id = ? "
                "AND test_case_id IS NULL",
                (item_id, tenant_id, project_id),
            ).rowcount
            if found:
                dropped.append(item_id)
        return dropped

    def list_scenarios(
        self,
        tenant_id: str,
        project_id: str,
        *,
        project_version_id: str | None = None,
        keyword: str | None = None,
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
        sort_by: str | None = None,
        sort_dir: str | None = None,
    ) -> dict[str, Any]:
        page, page_size = _paging(page, page_size)
        clauses = ["s.tenant_id = ?", "s.project_id = ?"]
        params: list[Any] = [tenant_id, project_id]
        if project_version_id:
            clauses.append("s.project_version_id = ?")
            params.append(project_version_id)
        if keyword:
            like = _like(keyword)
            clauses.append("(lower(s.code) LIKE ? ESCAPE '\\' OR lower(s.name) LIKE ? ESCAPE '\\')")
            params.extend([like, like])
        where = " AND ".join(clauses)
        order = _order_by(
            sort_by,
            sort_dir,
            _SCENARIO_SORT_COLUMNS,
            default="s.updated_at DESC, s.rowid DESC",
            tiebreak="s.rowid",
        )
        with self._session() as conn:
            total = int(
                conn.execute(
                    f"SELECT COUNT(*) AS cnt FROM scenarios s WHERE {where}", params
                ).fetchone()["cnt"]
            )
            rows = conn.execute(
                f"""
                SELECT * FROM scenarios s WHERE {where}
                ORDER BY {order}
                LIMIT ? OFFSET ?
                """,
                [*params, page_size, (page - 1) * page_size],
            ).fetchall()
        return {
            "items": [_row_to_scenario(row) for row in rows],
            "total": total,
            "page": page,
            "pageSize": page_size,
        }

    def scenarios_tool_page(
        self,
        tenant_id: str,
        project_id: str,
        *,
        project_version_id: str | None = None,
        keyword: str | None = None,
        test_case_id: str | None = None,
        page: int = 1,
        page_size: int = DEFAULT_TOOL_PAGE_SIZE,
    ) -> dict[str, Any]:
        """Scenarios for the read tool `list_scenarios`.

        The page's own order, plus what an agent needs on top: the step ids (to address one
        step) and a filter by the linked case (to find the scenario a case already has).
        """
        page, page_size = _paging(page, page_size)
        clauses = ["s.tenant_id = ?", "s.project_id = ?"]
        params: list[Any] = [tenant_id, project_id]
        if project_version_id:
            clauses.append("s.project_version_id = ?")
            params.append(project_version_id)
        if test_case_id:
            clauses.append("s.test_case_id = ?")
            params.append(test_case_id)
        if keyword:
            like = _like(keyword)
            clauses.append("(lower(s.code) LIKE ? ESCAPE '\\' OR lower(s.name) LIKE ? ESCAPE '\\')")
            params.extend([like, like])
        where = " AND ".join(clauses)
        with self._session() as conn:
            total = int(
                conn.execute(
                    f"SELECT COUNT(*) AS cnt FROM scenarios s WHERE {where}", params
                ).fetchone()["cnt"]
            )
            rows = conn.execute(
                f"""
                SELECT * FROM scenarios s WHERE {where}
                ORDER BY s.updated_at DESC, s.rowid DESC
                LIMIT ? OFFSET ?
                """,
                [*params, page_size, (page - 1) * page_size],
            ).fetchall()
        return {
            "items": [_row_to_scenario(row, full=True) for row in rows],
            "total": total,
            "page": page,
            "pageSize": page_size,
        }

    @staticmethod
    def _scenario_steps(
        conn: sqlite3.Connection, tenant_id: str, project_id: str, item_ids: list[str]
    ) -> list[dict[str, Any]]:
        """The scenario's test items in step order (ids that no longer resolve are left out)."""
        steps: list[dict[str, Any]] = []
        for item_id in item_ids:
            test_item = ApiTestingStore._load_test_item(conn, tenant_id, project_id, item_id)
            if test_item is not None:
                steps.append(
                    {
                        "id": test_item["id"],
                        "code": test_item["code"],
                        "name": test_item["name"],
                        "method": test_item["method"],
                        "path": test_item["path"],
                    }
                )
        return steps

    @staticmethod
    def _load_scenario(
        conn: sqlite3.Connection, tenant_id: str, project_id: str, scenario_id: str
    ) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT * FROM scenarios WHERE id = ? AND tenant_id = ? AND project_id = ?",
            (scenario_id, tenant_id, project_id),
        ).fetchone()
        if row is None:
            return None
        item = _row_to_scenario(row, full=True)
        # The engine only needs the identity and the ordered step ids.
        item["items"] = ApiTestingStore._scenario_steps(
            conn, tenant_id, project_id, item["itemIds"]
        )
        return item

    def find_scenario(
        self, tenant_id: str, project_id: str, scenario_id: str
    ) -> dict[str, Any] | None:
        with self._session() as conn:
            return self._load_scenario(conn, tenant_id, project_id, scenario_id)

    def find_scenarios(
        self, tenant_id: str, project_id: str, scenario_ids: Sequence[str]
    ) -> dict[str, dict[str, Any]]:
        """``{id: scenario}`` for ``find_scenario`` over many ids, read in ONE session
        (why that matters: see ``find_test_items``). Missing ids are simply absent."""
        found: dict[str, dict[str, Any]] = {}
        if not any(scenario_ids):
            return found
        with self._session() as conn:
            for scenario_id in dict.fromkeys(scenario_ids):
                scenario = self._load_scenario(conn, tenant_id, project_id, scenario_id)
                if scenario is not None:
                    found[str(scenario["id"])] = scenario
        return found

    def get_scenario(self, tenant_id: str, project_id: str, scenario_id: str) -> dict[str, Any]:
        found = self.find_scenario(tenant_id, project_id, scenario_id)
        if found is None:
            raise StoreError("not_found", "场景用例不存在。")
        return found

    # ---------- AI generation jobs ----------
    #
    # Server-driven job storage (docs/FRONTEND-PLUGIN-CONTRACT.md §8): the control-plane runner
    # slices the inputs into batches, asks the model through prepare/parse, then applies the
    # settled units. One owner keeps one job per project version, like the Test Cases plugin.

    @staticmethod
    def _job_status(batches: list[dict[str, Any]]) -> str:
        statuses = [str(batch.get("status") or "pending") for batch in batches]
        if "pending" in statuses or "running" in statuses:
            return "running"
        if "cancelled" in statuses:
            return "cancelled"
        if "interrupted" in statuses:
            return "interrupted"
        return "partial" if "failed" in statuses else "done"

    @staticmethod
    def _generation_job_view(
        row: sqlite3.Row, *, include_items: bool = True
    ) -> dict[str, Any]:
        """The one place a job row becomes the API view.

        The model writes through the plugin's tools DURING the turn, so a batch holds nothing to
        apply: it holds what the tools filed under it (``units``), what the store refused
        (``rejected``) and the model's closing summary. Units are keyed by what they created, so
        a retried batch that saves the same row again counts it once. `include_items=False`
        serves the progress polls and drops the lists; the counts are always exact.
        """
        cases = [c for c in _loads(row["cases_json"], []) if isinstance(c, dict)]
        apis = [a for a in _loads(row["apis_json"], []) if isinstance(a, dict)]
        batches = [b for b in _loads(row["batches_json"], []) if isinstance(b, dict)]
        case_codes = {str(c.get("id")): str(c.get("code") or "") for c in cases}
        api_codes = {str(a.get("id")): str(a.get("code") or "") for a in apis}
        units: dict[str, dict[str, Any]] = {}
        rejected: dict[str, dict[str, Any]] = {}
        summaries: list[str] = []
        batch_views: list[dict[str, Any]] = []
        done = failed = interrupted = cancelled = 0
        for batch in batches:
            status = str(batch.get("status") or "pending")
            result = batch.get("result") if isinstance(batch.get("result"), dict) else {}
            batch_units = result.get("units") if isinstance(result.get("units"), dict) else {}
            batch_rejected = (
                result.get("rejected") if isinstance(result.get("rejected"), dict) else {}
            )
            for key, unit in batch_units.items():
                if isinstance(unit, dict):
                    units.setdefault(str(key), unit)
            for key, rej in batch_rejected.items():
                if isinstance(rej, dict):
                    rejected.setdefault(str(key), rej)
            summary = str(result.get("summary") or "").strip()
            if summary:
                summaries.append(summary)
            if status == "done":
                done += 1
            elif status == "failed":
                failed += 1
            elif status == "interrupted":
                interrupted += 1
            elif status == "cancelled":
                cancelled += 1
            raw_index = batch.get("index")
            index = (
                raw_index
                if isinstance(raw_index, int) and not isinstance(raw_index, bool)
                else len(batch_views)
            )
            case_ids = [str(x) for x in batch.get("caseIds") or []]
            api_ids = [str(x) for x in batch.get("apiIds") or []]
            batch_views.append(
                {
                    "index": index,
                    "status": status,
                    "caseIds": case_ids,
                    "apiIds": api_ids,
                    "codes": [
                        case_codes.get(x) or api_codes.get(x, "") for x in (*case_ids, *api_ids)
                    ],
                    "error": str(batch.get("error") or ""),
                    "itemCount": len(batch_units),
                    "rejectedCount": len(batch_rejected),
                    "summary": summary[:600],
                }
            )
        applied = bool(row["applied"])
        view: dict[str, Any] = {
            "id": str(row["id"]),
            "mode": str(row["mode"] or "apis"),
            "status": ApiTestingStore._job_status(batches),
            "driverId": str(row["driver_id"]),
            "language": str(row["language"] or "zh"),
            "environmentId": str(row["environment_id"] or ""),
            "environmentName": str(row["environment_name"] or ""),
            "applied": applied,
            # What the tools wrote is in the library already: the count of created rows. A job
            # settled before the tool-mode view (JSON pipeline) has no units — its stored
            # applied_count is the real number (WHTEST-1448).
            "appliedCount": (
                max(len(units), int(row["applied_count"] or 0)) if applied else 0
            ),
            "applyError": str(row["apply_error"] or ""),
            "createdAt": str(row["created_at"]),
            "updatedAt": str(row["updated_at"]),
            "progress": _generation_progress(cases, apis, batches, units, rejected),
            "batches": batch_views,
            "cases": [
                {"id": str(c.get("id") or ""), "code": str(c.get("code") or ""), "title": str(c.get("title") or "")}
                for c in cases
            ],
            "apis": [
                {
                    "id": str(a.get("id") or ""),
                    "code": str(a.get("code") or ""),
                    "name": str(a.get("name") or ""),
                    "method": str(a.get("method") or ""),
                    "path": str(a.get("path") or ""),
                }
                for a in apis
            ],
            "summary": "\n\n".join(summaries)[:MAX_JOB_SUMMARY_CHARS],
        }
        if include_items:
            # The page contract keeps the names; there is never a settled unit left to apply.
            view["created"] = [
                {key: unit[key] for key in ("kind", "id", "code", "name", "stepCount") if key in unit}
                for unit in list(units.values())[:MAX_JOB_VIEW_UNITS]
            ]
            view["rejected"] = [
                {key: rej[key] for key in ("name", "reason", "existingId") if key in rej}
                for rej in list(rejected.values())[:MAX_JOB_VIEW_REJECTIONS]
            ]
            if len(units) > MAX_JOB_VIEW_UNITS or len(rejected) > MAX_JOB_VIEW_REJECTIONS:
                view["listsTruncated"] = True
            view["items"] = []
        else:
            view["rejected"] = []
        return view

    def _generation_job_row(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        project_id: str,
        project_version_id: str,
        owner_id: str,
    ) -> sqlite3.Row | None:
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
        # A newer runner may have taken the job over; results from the old one must not mix in.
        if driver_id and str(row["driver_id"]) != driver_id:
            raise StoreError("job_superseded", "生成任务已被新的执行器接管，本次结果不再写入。")

    @staticmethod
    def _find_batch(
        batches: list[dict[str, Any]], batch_index: int
    ) -> dict[str, Any] | None:
        for batch in batches:
            index = batch.get("index")
            if isinstance(index, int) and not isinstance(index, bool) and index == batch_index:
                return batch
        if 0 <= batch_index < len(batches):
            return batches[batch_index]
        return None

    def create_generation_job(
        self,
        *,
        tenant_id: str,
        project_id: str,
        project_version_id: str,
        owner_id: str,
        driver_id: str,
        mode: str,
        cases: list[dict[str, Any]],
        apis: list[dict[str, Any]],
        batch_size: int,
        language: str = "zh",
        environment_id: str = "",
        environment_name: str = "",
    ) -> dict[str, Any]:
        """Start a generation job for its initiator, replacing that owner's previous job."""
        job_mode = "cases" if str(mode).lower() == "cases" else "apis"
        size = max(1, int(batch_size))
        if job_mode == "cases":
            inputs = [str(case["id"]) for case in cases]
            batches = [
                {
                    "index": index,
                    "caseIds": inputs[start : start + size],
                    "status": "pending",
                    "error": "",
                    "result": {"units": {}, "rejected": {}, "summary": ""},
                }
                for index, start in enumerate(range(0, len(inputs), size))
            ]
        else:
            inputs = [str(api["id"]) for api in apis]
            batches = [
                {
                    "index": index,
                    "apiIds": inputs[start : start + size],
                    "status": "pending",
                    "error": "",
                    "result": {"units": {}, "rejected": {}, "summary": ""},
                }
                for index, start in enumerate(range(0, len(inputs), size))
            ]
        now = _utc_now()
        with self._session() as conn:
            conn.execute(
                "DELETE FROM ai_generation_jobs WHERE tenant_id = ? AND project_id = ? "
                "AND project_version_id = ? AND owner_id = ?",
                (tenant_id, project_id, project_version_id, owner_id),
            )
            conn.execute(
                """
                INSERT INTO ai_generation_jobs (
                    id, tenant_id, project_id, project_version_id, owner_id, mode, status,
                    driver_id, cases_json, apis_json, batches_json, language,
                    environment_id, environment_name, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _new_id("j"),
                    tenant_id,
                    project_id,
                    project_version_id,
                    owner_id,
                    job_mode,
                    self._job_status(batches),
                    driver_id,
                    _dumps(cases if job_mode == "cases" else []),
                    _dumps(apis),
                    _dumps(batches),
                    "en" if str(language).lower() == "en" else "zh",
                    str(environment_id or "").strip()[:128],
                    str(environment_name or "").strip()[:100],
                    now,
                    now,
                ),
            )
            row = self._generation_job_row(
                conn, tenant_id, project_id, project_version_id, owner_id
            )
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
        with self._session() as conn:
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
        """One stored batch for prompt building / parsing (full snapshots, no live reads)."""
        with self._session() as conn:
            row = self._generation_job_row_by_id(
                conn, job_id, tenant_id, project_id, project_version_id, owner_id
            )
        if row is None:
            return None
        batches = [b for b in _loads(row["batches_json"], []) if isinstance(b, dict)]
        batch = self._find_batch(batches, batch_index)
        if batch is None:
            raise StoreError("invalid_input", "生成任务的批次序号无效。")
        mode = str(row["mode"] or "apis")
        cases_by_id = {
            str(case.get("id")): case
            for case in _loads(row["cases_json"], [])
            if isinstance(case, dict)
        }
        apis_by_id = {
            str(api.get("id")): api
            for api in _loads(row["apis_json"], [])
            if isinstance(api, dict)
        }
        if mode == "cases":
            chosen_cases = [
                dict(cases_by_id[case_id])
                for case_id in (str(x) for x in batch.get("caseIds") or [])
                if case_id in cases_by_id
            ]
            # Every batch sees the full API catalog the user picked.
            chosen_apis = [dict(api) for api in apis_by_id.values()]
        else:
            chosen_cases = []
            chosen_apis = [
                dict(apis_by_id[api_id])
                for api_id in (str(x) for x in batch.get("apiIds") or [])
                if api_id in apis_by_id
            ]
        return {
            "driverId": str(row["driver_id"]),
            "batchStatus": str(batch.get("status") or "pending"),
            "mode": mode,
            "language": str(row["language"] or "zh"),
            "environmentId": str(row["environment_id"] or ""),
            "environmentName": str(row["environment_name"] or ""),
            "cases": chosen_cases,
            "apis": chosen_apis,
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
        """Hand the job to the current runner: interrupted batches go back to pending.

        An empty `driver_id` never rewrites an existing lease (WHTEST-1287): the runner keeps
        passing the driver check on its parses while the page only observes.
        """
        now = _utc_now()
        with self._session() as conn:
            row = self._generation_job_row_by_id(
                conn, job_id, tenant_id, project_id, project_version_id, owner_id
            )
            if row is None:
                return None
            batches = [b for b in _loads(row["batches_json"], []) if isinstance(b, dict)]
            if self._job_status(batches) == "cancelled":
                raise StoreError("job_cancelled", "生成任务已取消，请重新开始。")
            for batch in batches:
                status = str(batch.get("status") or "pending")
                if status in ("running", "interrupted"):
                    batch["status"] = "pending"
                elif retry_failed and status == "failed":
                    batch["status"] = "pending"
                    batch["error"] = ""
            claimed_driver = driver_id or str(row["driver_id"])
            # A legacy JSON job keeps its "never saved" note: resuming it must not let the
            # tool-mode settle zero the parsed rows silently (WHTEST-1455).
            apply_error = (
                _LEGACY_JSON_JOB_NOTE if _has_legacy_parsed_items(batches) else ""
            )
            conn.execute(
                "UPDATE ai_generation_jobs SET driver_id = ?, batches_json = ?, status = ?, "
                "applied = 0, applied_count = 0, apply_error = ?, updated_at = ? "
                "WHERE id = ? AND tenant_id = ? AND project_id = ? "
                "AND project_version_id = ? AND owner_id = ?",
                (
                    claimed_driver,
                    _dumps(batches),
                    self._job_status(batches),
                    apply_error,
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
    ) -> dict[str, Any] | None:
        """Mark a queued job as interrupted after its driver is gone (stale heartbeat)."""
        now = _utc_now()
        with self._session() as conn:
            row = self._generation_job_row_by_id(
                conn, job_id, tenant_id, project_id, project_version_id, owner_id
            )
            if row is None:
                return None
            batches = [b for b in _loads(row["batches_json"], []) if isinstance(b, dict)]
            if self._job_status(batches) != "running":
                return self._generation_job_view(row)
            if stale_seconds > 0:
                age = _seconds_since_iso(str(row["updated_at"]))
                if age is not None and age < stale_seconds:
                    # The driver is still heartbeating: another page's live task, not interrupted.
                    return self._generation_job_view(row)
            for batch in batches:
                if str(batch.get("status") or "pending") in ("pending", "running"):
                    batch["status"] = "interrupted"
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
        now = _utc_now()
        with self._session() as conn:
            row = self._generation_job_row_by_id(
                conn, job_id, tenant_id, project_id, project_version_id, owner_id
            )
            if row is None:
                return None
            batches = [b for b in _loads(row["batches_json"], []) if isinstance(b, dict)]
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
        """Stop every unfinished batch and keep the completed results."""
        now = _utc_now()
        with self._session() as conn:
            row = self._generation_job_row_by_id(
                conn, job_id, tenant_id, project_id, project_version_id, owner_id
            )
            if row is None:
                return None
            batches = [b for b in _loads(row["batches_json"], []) if isinstance(b, dict)]
            status = self._job_status(batches)
            if status not in ("running", "interrupted"):
                return self._generation_job_view(row)
            if status == "running" and driver_id and str(row["driver_id"]) != driver_id:
                raise StoreError("job_superseded", "生成任务正由其他执行器运行，本次未取消。")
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
        if ApiTestingStore._job_status(batches) == "cancelled":
            raise StoreError("job_cancelled", "生成任务已取消，本次结果不再写入。")

    def store_generation_batch_result(
        self,
        *,
        tenant_id: str,
        project_id: str,
        project_version_id: str,
        owner_id: str,
        job_id: str,
        batch_index: int,
        summary: str = "",
        driver_id: str = "",
    ) -> dict[str, Any] | None:
        """Close one batch as done, keeping the model's closing summary.

        The batch does not receive results to apply: the units it created were filed by the
        write tools while the turn ran, so closing only records that the turn ended.
        """
        now = _utc_now()
        with self._session() as conn:
            row = self._generation_job_row_by_id(
                conn, job_id, tenant_id, project_id, project_version_id, owner_id
            )
            if row is None:
                return None
            self._check_job_driver(row, driver_id)
            batches = [b for b in _loads(row["batches_json"], []) if isinstance(b, dict)]
            self._reject_cancelled_job(batches)
            batch = self._find_batch(batches, batch_index)
            if batch is None:
                raise StoreError("invalid_input", "生成任务的批次序号无效。")
            batch["status"] = "done"
            batch["error"] = ""
            result = batch.get("result") if isinstance(batch.get("result"), dict) else {}
            result["summary"] = str(summary or "").strip()[:MAX_JOB_SUMMARY_CHARS]
            batch["result"] = result
            conn.execute(
                "UPDATE ai_generation_jobs SET batches_json = ?, status = ?, updated_at = ? "
                "WHERE id = ? AND tenant_id = ? AND project_id = ? "
                "AND project_version_id = ? AND owner_id = ?",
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
        now = _utc_now()
        with self._session() as conn:
            row = self._generation_job_row_by_id(
                conn, job_id, tenant_id, project_id, project_version_id, owner_id
            )
            if row is None:
                return None
            self._check_job_driver(row, driver_id)
            batches = [b for b in _loads(row["batches_json"], []) if isinstance(b, dict)]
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
        """Delete the job; discarding an already-gone job is a success (idempotent)."""
        with self._session() as conn:
            row = self._generation_job_row_by_id(
                conn, job_id, tenant_id, project_id, project_version_id, owner_id
            )
            if row is None:
                return
            if str(row["status"]) == "running" and (
                not driver_id or str(row["driver_id"]) != driver_id
            ):
                raise StoreError("job_superseded", "生成任务正由其他执行器运行，本次未删除。")
            conn.execute(
                "DELETE FROM ai_generation_jobs WHERE id = ? AND tenant_id = ? AND project_id = ? "
                "AND project_version_id = ? AND owner_id = ?",
                (job_id, tenant_id, project_id, project_version_id, owner_id),
            )

    def list_pending_generation_jobs(
        self, *, tenant_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Unfinished jobs for the server-driven runner's startup recovery."""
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
        with self._session() as conn:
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
        now = _utc_now()
        with self._session() as conn:
            row = self._generation_job_row_by_id(
                conn, job_id, tenant_id, project_id, project_version_id, owner_id
            )
            if row is None:
                return None
            # Only a live run needs the driver lease; a settled job may be applied by a fresh
            # runner that never claimed it (e.g. the page cancelled while the job was queued).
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

    def generation_unit(
        self,
        *,
        tenant_id: str,
        project_id: str,
        job_id: str,
        owner_id: str,
        kind: str,
        entity_id: str,
    ) -> dict[str, Any] | None:
        """The unit this job filed for one row, if any (ownership check of the write tools)."""
        with self._session() as conn:
            row = conn.execute(
                "SELECT batches_json FROM ai_generation_jobs WHERE id = ? AND tenant_id = ? "
                "AND project_id = ? AND owner_id = ?",
                (job_id, tenant_id, project_id, owner_id),
            ).fetchone()
            if row is None:
                return None
            key = f"{kind}:{entity_id}"
            for batch in _loads(row["batches_json"], []):
                if not isinstance(batch, dict):
                    continue
                result = batch.get("result")
                units = result.get("units") if isinstance(result, dict) else None
                if not isinstance(units, dict):
                    continue
                unit = units.get(key)
                if isinstance(unit, dict):
                    return unit
                if kind == "item":
                    # A step this job created lives inside its scenario unit (WHTEST-1461):
                    # the item is still the job's own row.
                    for candidate in units.values():
                        if not isinstance(candidate, dict) or candidate.get("kind") != "scenario":
                            continue
                        for step in candidate.get("steps") or []:
                            if (
                                isinstance(step, dict)
                                and str(step.get("id") or "") == entity_id
                                and step.get("created")
                            ):
                                return {"kind": "item", "id": entity_id, "created": True}
        return None

    def generation_batch_active(
        self, tenant_id: str, project_id: str, job_id: str, batch_index: int, owner_id: str
    ) -> bool:
        """Whether a write tool may still file under this job / batch (see `_tool_batch`)."""
        with self._session() as conn:
            return self._tool_batch(conn, tenant_id, project_id, job_id, batch_index, owner_id) is not None

    def _tool_batch(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        project_id: str,
        job_id: str,
        batch_index: int,
        owner_id: str,
    ) -> list[dict[str, Any]] | None:
        """The batches of the job a write tool call belongs to, or None when it may not file.

        The job coordinates come from `_host.aiJob`, which only the host's job runner injects,
        for the turn it drives as the job's owner. A job that is cancelled, or a batch that is
        no longer waiting for its turn, is closed to late writes of a turn that was interrupted.
        """
        row = conn.execute(
            "SELECT status, batches_json FROM ai_generation_jobs "
            "WHERE id = ? AND tenant_id = ? AND project_id = ? AND owner_id = ?",
            (job_id, tenant_id, project_id, owner_id),
        ).fetchone()
        if row is None or str(row["status"]) in ("cancelled", "interrupted"):
            return None
        batches = [b for b in _loads(row["batches_json"], []) if isinstance(b, dict)]
        batch = self._find_batch(batches, batch_index)
        if batch is None or str(batch.get("status") or "pending") != "pending":
            return None
        return batches

    def record_generation_unit(
        self,
        *,
        tenant_id: str,
        project_id: str,
        job_id: str,
        batch_index: int,
        owner_id: str,
        kind: str,
        unit: dict[str, Any],
    ) -> bool:
        """File one row a write tool created under the job / batch that asked for it.

        Keyed by what was created, so a retried batch that saves the same row again counts it
        once. Returns False when the call does not belong to an unfinished batch.
        """
        with self._session() as conn:
            batches = self._tool_batch(conn, tenant_id, project_id, job_id, batch_index, owner_id)
            if batches is None:
                return False
            batch = self._find_batch(batches, batch_index)
            assert batch is not None
            result = batch.get("result") if isinstance(batch.get("result"), dict) else {}
            units = result.setdefault("units", {})
            units[f"{kind}:{unit['id']}"] = {**unit, "kind": kind}
            batch["result"] = result
            conn.execute(
                "UPDATE ai_generation_jobs SET batches_json = ?, "
                "apply_error = CASE WHEN apply_error = ? THEN ? ELSE apply_error END, "
                "updated_at = ? WHERE id = ? AND tenant_id = ? AND project_id = ? AND owner_id = ?",
                (
                    _dumps(batches),
                    _LEGACY_JSON_JOB_NOTE,
                    _recomputed_legacy_note(batches),
                    _utc_now(),
                    job_id,
                    tenant_id,
                    project_id,
                    owner_id,
                ),
            )
        return True

    def sync_generation_scenario_unit(
        self,
        *,
        tenant_id: str,
        project_id: str,
        job_id: str,
        batch_index: int,
        owner_id: str,
        scenario_id: str,
        created: bool,
        unit: dict[str, Any],
        steps: list[dict[str, Any]],
    ) -> bool:
        """File a scenario a write tool saved, keeping its step provenance for later count fixes.

        A create files the unit; an update refreshes the step list of the unit this job already
        holds (only a scenario this job created becomes a unit — updating an unrelated scenario
        does not make the job its author). Each step keeps whether it was created or reused when
        it first showed up here, so a step deleted later can be subtracted exactly
        (WHTEST-1425).
        """
        with self._session() as conn:
            batches = self._tool_batch(conn, tenant_id, project_id, job_id, batch_index, owner_id)
            if batches is None:
                return False
            key = f"scenario:{scenario_id}"
            target: dict[str, Any] | None = None
            target_batch: dict[str, Any] | None = None
            for row_batch in batches:
                result = row_batch.get("result") if isinstance(row_batch.get("result"), dict) else {}
                units = result.get("units") if isinstance(result.get("units"), dict) else {}
                found = units.get(key)
                if isinstance(found, dict):
                    target = found
                    target_batch = row_batch
                    break
            if target is None:
                if not created:
                    return False
                target = {"kind": "scenario", "id": scenario_id}
                batch = self._find_batch(batches, batch_index)
                assert batch is not None
                result = batch.get("result") if isinstance(batch.get("result"), dict) else {}
                result.setdefault("units", {})[key] = target
                batch["result"] = result
                target_batch = batch
            known = {
                str(step.get("id") or ""): step
                for step in target.get("steps") or []
                if isinstance(step, dict)
            }
            merged: list[dict[str, Any]] = []
            for step in steps:
                step_id = str(step.get("id") or "")
                if not step_id:
                    continue
                was = known.get(step_id) or {}
                merged.append(
                    {
                        "id": step_id,
                        "created": bool(was.get("created", step.get("created"))),
                        "reused": bool(was.get("reused", step.get("reused"))),
                    }
                )
            merged_ids = {step["id"] for step in merged}
            # A step this job created that just left the scenario is still a standalone test
            # item (updates never delete rows — WHTEST-1436): count it as one instead.
            kept_standalone = [
                step_id
                for step_id, was in known.items()
                if step_id not in merged_ids and was.get("created")
            ]
            target.update(unit)
            target["steps"] = merged
            target["stepCount"] = len(merged)
            target["newStepCount"] = sum(1 for step in merged if step["created"])
            target["reusedStepCount"] = sum(1 for step in merged if step["reused"])
            if kept_standalone and target_batch is not None:
                result = (
                    target_batch.get("result")
                    if isinstance(target_batch.get("result"), dict)
                    else {}
                )
                units = result.setdefault("units", {})
                for step_id in kept_standalone:
                    item_key = f"item:{step_id}"
                    if isinstance(units.get(item_key), dict):
                        continue
                    row = conn.execute(
                        "SELECT name FROM test_items WHERE id = ? AND tenant_id = ? "
                        "AND project_id = ?",
                        (step_id, tenant_id, project_id),
                    ).fetchone()
                    if row is not None:
                        units[item_key] = {"kind": "item", "id": step_id, "name": str(row["name"])}
                target_batch["result"] = result
            conn.execute(
                "UPDATE ai_generation_jobs SET batches_json = ?, "
                "apply_error = CASE WHEN apply_error = ? THEN ? ELSE apply_error END, "
                "updated_at = ? WHERE id = ? AND tenant_id = ? AND project_id = ? AND owner_id = ?",
                (
                    _dumps(batches),
                    _LEGACY_JSON_JOB_NOTE,
                    _recomputed_legacy_note(batches),
                    _utc_now(),
                    job_id,
                    tenant_id,
                    project_id,
                    owner_id,
                ),
            )
        return True

    def forget_generation_step_item(
        self,
        *,
        tenant_id: str,
        project_id: str,
        job_id: str,
        batch_index: int,
        owner_id: str,
        item_id: str,
    ) -> bool:
        """Subtract a deleted step item from the job's scenario counts (WHTEST-1425).

        `delete_test_item` may remove a step the job's own scenario holds (directly or through
        the scenario it belongs to): the step leaves that unit's list, and the created / reused
        counts follow what it was when it first showed up.
        """
        with self._session() as conn:
            batches = self._tool_batch(conn, tenant_id, project_id, job_id, batch_index, owner_id)
            if batches is None:
                return False
            changed = False
            for batch in batches:
                result = batch.get("result") if isinstance(batch.get("result"), dict) else {}
                units = result.get("units") if isinstance(result.get("units"), dict) else {}
                for unit in units.values():
                    if not isinstance(unit, dict) or unit.get("kind") != "scenario":
                        continue
                    steps = unit.get("steps")
                    if not isinstance(steps, list):
                        continue
                    kept = [step for step in steps if str(step.get("id") or "") != item_id]
                    if len(kept) == len(steps):
                        continue
                    unit["steps"] = kept
                    unit["stepCount"] = len(kept)
                    unit["newStepCount"] = sum(
                        1 for step in kept if isinstance(step, dict) and step.get("created")
                    )
                    unit["reusedStepCount"] = sum(
                        1 for step in kept if isinstance(step, dict) and step.get("reused")
                    )
                    changed = True
                units.pop(f"item:{item_id}", None)
            if changed:
                conn.execute(
                    "UPDATE ai_generation_jobs SET batches_json = ?, updated_at = ? "
                    "WHERE id = ? AND tenant_id = ? AND project_id = ? AND owner_id = ?",
                    (_dumps(batches), _utc_now(), job_id, tenant_id, project_id, owner_id),
                )
        return changed

    def record_generation_rejection(
        self,
        *,
        tenant_id: str,
        project_id: str,
        job_id: str,
        batch_index: int,
        owner_id: str,
        name: str,
        reason: str,
        existing_id: str = "",
    ) -> bool:
        """File a save the store refused because the row already existed.

        Not counted when that existing row is this job's own earlier output (a batch that was
        retried meets what it saved before): that is the same creation, not a second refusal.
        """
        with self._session() as conn:
            batches = self._tool_batch(conn, tenant_id, project_id, job_id, batch_index, owner_id)
            if batches is None:
                return False
            if existing_id:
                for other in batches:
                    units = (other.get("result") or {}).get("units") if isinstance(other.get("result"), dict) else None
                    if isinstance(units, dict) and any(
                        str(unit.get("id") or "") == existing_id
                        for unit in units.values()
                        if isinstance(unit, dict)
                    ):
                        return False
            batch = self._find_batch(batches, batch_index)
            assert batch is not None
            result = batch.get("result") if isinstance(batch.get("result"), dict) else {}
            rejected = result.setdefault("rejected", {})
            rejected[f"{reason}:{existing_id or _norm_name(name)}"] = {
                "name": str(name or "")[:120],
                "reason": str(reason or ""),
                "existingId": existing_id,
            }
            batch["result"] = result
            conn.execute(
                "UPDATE ai_generation_jobs SET batches_json = ?, updated_at = ? "
                "WHERE id = ? AND tenant_id = ? AND project_id = ? AND owner_id = ?",
                (_dumps(batches), _utc_now(), job_id, tenant_id, project_id, owner_id),
            )
        return True

    # ---------- agent tools (manifest `aiTools`) ----------
    #
    # The read tools answer with the rows the page sees; the write tools are the one path an
    # agent (the generation turn, a later turn of the same conversation, an external agent) uses
    # to change the library. Every write goes through the same normalizers as a manual save, is
    # atomic — a bad step refuses the whole call before anything is written — and is
    # de-duplicated against what the version already holds.

    def _item_signatures(
        self, conn: sqlite3.Connection, tenant_id: str, project_id: str, item_ids: list[str]
    ) -> dict[str, tuple[Any, ...]]:
        signatures: dict[str, tuple[Any, ...]] = {}
        ids = list(dict.fromkeys(item for item in item_ids if item))
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"SELECT id, api_id, request_json, assertions_json, extracts_json FROM test_items "
                f"WHERE tenant_id = ? AND project_id = ? AND id IN ({placeholders})",
                [tenant_id, project_id, *chunk],
            ).fetchall()
            for row in rows:
                signatures[str(row["id"])] = _row_item_signature(row)
        return signatures

    def _find_equivalent_item(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        project_id: str,
        version_id: str,
        api_id: str | None,
        signature: tuple[Any, ...],
    ) -> dict[str, str] | None:
        """A test item of this version that already is this test (same call, same assertions)."""
        clause = "api_id = ?" if api_id else "api_id IS NULL"
        params: list[Any] = [tenant_id, project_id, version_id]
        if api_id:
            params.append(api_id)
        params.append(MAX_DUPLICATE_ROWS)
        rows = conn.execute(
            "SELECT id, name, api_id, request_json, assertions_json, extracts_json "
            "FROM test_items "
            f"WHERE tenant_id = ? AND project_id = ? AND project_version_id = ? AND {clause} "
            "ORDER BY updated_at DESC, rowid DESC LIMIT ?",
            params,
        ).fetchall()
        for row in rows:
            if _row_item_signature(row) == signature:
                return {"id": str(row["id"]), "name": str(row["name"])}
        return None

    def _item_named(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        project_id: str,
        version_id: str,
        api_id: str | None,
        name: str,
    ) -> dict[str, str] | None:
        """A test item of this version with this name under this API.

        The equivalent-call check is what catches the same test under another wording; this one
        keeps the page's own rule that two items of one API do not share a name.
        """
        wanted = _norm_name(name)
        clause = "api_id = ?" if api_id else "api_id IS NULL"
        params: list[Any] = [tenant_id, project_id, version_id]
        if api_id:
            params.append(api_id)
        params.append(MAX_DUPLICATE_ROWS)
        rows = conn.execute(
            "SELECT id, name FROM test_items "
            f"WHERE tenant_id = ? AND project_id = ? AND project_version_id = ? AND {clause} "
            "ORDER BY updated_at DESC, rowid DESC LIMIT ?",
            params,
        ).fetchall()
        for row in rows:
            if _norm_name(row["name"]) == wanted:
                return {"id": str(row["id"]), "name": str(row["name"])}
        return None

    def _scenario_signature(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        project_id: str,
        steps: list[dict[str, Any]],
    ) -> tuple[Any, ...] | None:
        """步骤粒度的场景签名：启用的引用步骤取它接口用例的签名，内嵌步骤（api 或带副本）
        按步骤内容（apiId + request 含 post 里的规则）进签名；停用的带 disabled 标记，
        wait 步骤按毫秒计。某个引用步骤的接口用例已删时返回 None（此时不去重）。"""
        item_ids = [
            str(step.get("itemId"))
            for step in steps
            if step.get("type") == "case" and not step.get("request") and step.get("itemId")
        ]
        signatures = self._item_signatures(conn, tenant_id, project_id, item_ids)
        out: list[Any] = []
        for step in steps:
            enabled = step.get("enabled", True) is not False
            kind = str(step.get("type") or "")
            if kind == "case" and not step.get("request"):
                item_sig = signatures.get(str(step.get("itemId")))
                if item_sig is None:
                    return None
                out.append(item_sig if enabled else ("disabled", item_sig))
            elif kind == "wait":
                out.append(("wait", int(step.get("ms") or 0), enabled))
            else:
                content = _item_signature(str(step.get("apiId") or ""), step.get("request") or {}, [], [])
                out.append(content if enabled else ("disabled", content))
        return tuple(out) if out else None

    def _find_duplicate_scenario(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        project_id: str,
        version_id: str,
        *,
        name: str,
        signature: tuple[Any, ...],
        exclude_id: str = "",
    ) -> dict[str, str] | None:
        """A scenario of this version that already is this scenario.

        Either its name says so, or every one of its steps makes the same call with the same
        assertions in the same order — the same test under another title. The signature is
        step-granular: disabled steps and wait steps change what runs, so they participate.
        """
        wanted_name = _norm_name(name)
        rows = conn.execute(
            "SELECT id, code, name, item_ids_json, steps_json FROM scenarios "
            "WHERE tenant_id = ? AND project_id = ? AND project_version_id = ? "
            "ORDER BY updated_at DESC, rowid DESC LIMIT ?",
            (tenant_id, project_id, version_id, MAX_DUPLICATE_ROWS),
        ).fetchall()
        by_id = {str(row["id"]): row for row in rows}
        candidates: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            if exclude_id and str(row["id"]) == exclude_id:
                continue
            if wanted_name and _norm_name(row["name"]) == wanted_name:
                return _existing_scenario(row, "name")
            steps = [step for step in _loads(row["steps_json"], []) if isinstance(step, dict)]
            if not steps:
                ids = [str(item) for item in _loads(row["item_ids_json"], [])]
                steps = [
                    {"id": f"st-{index}", "type": "case", "enabled": True, "itemId": item_id}
                    for index, item_id in enumerate(ids)
                ]
            if steps and len(steps) == len(signature):
                candidates[str(row["id"])] = steps
        if not candidates or not signature:
            return None
        for scenario_id, steps in candidates.items():
            candidate_sig = self._scenario_signature(conn, tenant_id, project_id, steps)
            if candidate_sig is not None and candidate_sig == signature:
                return _existing_scenario(by_id[scenario_id], "content")
        return None

    def save_test_item(
        self,
        tenant_id: str,
        project_id: str,
        *,
        version_id: str | None = None,
        item_id: str | None = None,
        data: dict[str, Any],
        actor: str,
    ) -> dict[str, Any]:
        """Create or update one test item for an agent (tool `save_test_item`).

        Creating refuses — naming the row that already exists — what the version already holds:
        the same call with the same assertions (`duplicate_item`), or the same name under the
        same API (`duplicate_name`). Updating changes only the fields that are present and keeps
        the name of an item linked to a case. Nothing is written when the call is refused.
        """
        if not isinstance(data, dict):
            raise StoreError("invalid_input", "接口用例必须是对象。")
        with self._session() as conn:
            row = None
            if item_id:
                row = conn.execute(
                    "SELECT * FROM test_items WHERE id = ? AND tenant_id = ? AND project_id = ?",
                    (item_id, tenant_id, project_id),
                ).fetchone()
                if row is None:
                    raise StoreError("not_found", "接口用例不存在。")
                version_id = str(row["project_version_id"])
            elif not version_id:
                raise StoreError("version_required", "新建接口用例必须带 projectVersionId。")
            if "apiId" in data:
                api_id = str(data.get("apiId") or "").strip() or None
            else:
                api_id = str(row["api_id"]) if row is not None and row["api_id"] else None
            if api_id is None:
                # 接口用例必须挂在接口下：新建缺 apiId 直接拒绝；更新行缺绑定是迁移兜不到的
                # 存量（method+path 没对上），同样要求先补上接口才能再保存。
                raise StoreError(
                    "invalid_input",
                    "接口用例必须挂在接口下：请提供 apiId（接口清单里的接口 ID）。",
                )
            if api_id and conn.execute(
                "SELECT 1 FROM apis WHERE id = ? AND tenant_id = ? AND project_id = ? "
                "AND project_version_id = ?",
                (api_id, tenant_id, project_id, version_id),
            ).fetchone() is None:
                raise StoreError(
                    "invalid_input",
                    f"接口不存在或不属于目标项目版本：{api_id[:64]}。只能使用接口清单里的 apiId。",
                )
            linked = row is not None and row["test_case_id"] is not None
            if data.get("name") is not None and not linked:
                name = _require_text(data.get("name"), "接口用例名称")[:200]
            elif row is not None:
                name = str(row["name"])
            else:
                raise StoreError("invalid_input", "缺少接口用例名称 name。")
            stored = row is not None
            try:
                raw_request = (
                    data["request"]
                    if "request" in data
                    else _loads(row["request_json"], None)
                    if stored
                    else None
                )
                if stored and "request" in data and isinstance(raw_request, dict):
                    # 工具部分更新带 request（WHTEST-2029/2048）：字段级叠加到行内已有请求
                    # 上——只带 post 时前置保留、只带 pre 时后置保留；旧 bodyType=none 且新
                    # 给了非空 body 但未显式传 bodyType 时自动推导类型，避免保存成功却不发体。
                    row_request = _loads(row["request_json"], {})
                    raw_request = _merge_partial_request(
                        row_request if isinstance(row_request, dict) else None,
                        raw_request,
                        self._api_prefill(conn, tenant_id, project_id, api_id),
                    )
                request = _normalize_request_input(
                    raw_request,
                    self._api_prefill(conn, tenant_id, project_id, api_id),
                )
                assertions = (
                    normalize_assertions(data["assertions"])
                    if "assertions" in data
                    else (_loads(row["assertions_json"], []) if stored else [])
                )
                extracts = (
                    normalize_extracts(data["extracts"])
                    if "extracts" in data
                    else (_loads(row["extracts_json"], []) if stored else [])
                )
            except (StoreError, InvalidInput) as exc:
                raise StoreError("invalid_input", exc.message) from exc
            if not isinstance(assertions, list) or not assertions:
                raise StoreError("invalid_input", "接口用例至少需要一条断言（assertions）。")
            # 统一后置操作：顶层数组并入 request.post，之后的签名与落库都在统一形上进行。
            # 工具更新只改断言 / 提取（不带 request）时（WHTEST-1918）两数组是权威值：
            # 显式替换 post 里的规则项，钩子保留。
            request = merge_unified_post(
                request,
                assertions,
                extracts,
                explicit="assertions" in data or "extracts" in data,
            )
            if stored:
                assert row is not None and item_id
                equivalent = self._find_equivalent_item(
                    conn,
                    tenant_id,
                    project_id,
                    version_id,
                    api_id,
                    _item_signature(api_id, request, assertions, extracts),
                )
                if equivalent is not None and str(equivalent["id"]) != item_id:
                    raise StoreError(
                        "duplicate_item",
                        "更新后的调用、断言与提取和另一个接口用例相同，没有写入：请改回不同的内容，"
                        "或直接更新那一个。",
                        details={"existing": {**equivalent, "apiId": api_id}},
                    )
                sets: dict[str, Any] = {}
                if name != str(row["name"]):
                    sets["name"] = name
                stored_api = str(row["api_id"]) if row["api_id"] else None
                if api_id != stored_api:
                    sets["api_id"] = api_id
                if _dumps(request) != str(row["request_json"]):
                    sets["request_json"] = _dumps(request)
                if _dumps(assertions) != str(row["assertions_json"]):
                    sets["assertions_json"] = _dumps(assertions)
                if _dumps(extracts) != str(row["extracts_json"]):
                    sets["extracts_json"] = _dumps(extracts)
                if sets:
                    sets["updated_at"] = _utc_now()
                    assignments = ", ".join(f"{column} = ?" for column in sets)
                    conn.execute(
                        f"UPDATE test_items SET {assignments} "
                        "WHERE id = ? AND tenant_id = ? AND project_id = ?",
                        [*sets.values(), item_id, tenant_id, project_id],
                    )
                # Saving is the user's confirmation against the current case.
                self._acknowledge_case_mark(conn, "test_items", item_id)
                return {
                    "created": False,
                    "changed": bool(sets),
                    "item": self._load_test_item(conn, tenant_id, project_id, item_id),
                }
            signature = _item_signature(api_id, request, assertions, extracts)
            equivalent = self._find_equivalent_item(
                conn, tenant_id, project_id, version_id, api_id, signature
            )
            if equivalent is not None:
                raise StoreError(
                    "duplicate_item",
                    "这个接口下已经有一个调用、断言与提取都相同的接口用例，没有重复创建："
                    f"要修改就带上它的 id 更新，否则跳过（已有：{equivalent['name']}）。",
                    details={"existing": {**equivalent, "apiId": api_id}},
                )
            named = self._item_named(conn, tenant_id, project_id, version_id, api_id, name)
            if named is not None:
                raise StoreError(
                    "duplicate_name",
                    "这个接口下已经有同名的接口用例，没有重复创建："
                    f"要修改就带上它的 id 更新，否则换一个能说明场景用例的名称（已有：{named['name']}）。",
                    details={"existing": {**named, "apiId": api_id}},
                )
            created = self._insert_test_item(
                conn,
                tenant_id,
                project_id,
                version_id,
                name=name,
                api_id=api_id,
                request=request,
                assertions=assertions,
                extracts=extracts,
                test_case=None,
                created_by=actor,
                now=_utc_now(),
            )
            return {"created": True, "changed": True, "item": created}

    def save_scenario(
        self,
        tenant_id: str,
        project_id: str,
        *,
        version_id: str | None = None,
        scenario_id: str | None = None,
        data: dict[str, Any],
        actor: str,
    ) -> dict[str, Any]:
        """Create or replace one scenario with its steps for an agent (tool `save_scenario`).

        步骤是场景内嵌的调用配置（Apifox 语义）：每步 ``{name?, apiId, request?, assertions,
        extracts}``，请求缺省按接口定义预填，断言 / 提取并入 ``request.post``。不再物化
        test_items——场景步骤不再生成 / 改动接口用例行，树上不会多出「步骤用例」。
        The call is atomic: every step is validated first and a bad one refuses the whole save
        with its position. Creating refuses a scenario the version already holds under another
        title (`duplicate_scenario`) and a case that is already linked
        (`test_case_already_linked`). An update replaces the step list: steps carrying their
        step `id` are changed in place, missing ones are removed from the scenario (embedded
        steps are scenario-owned, so removing them deletes nothing else).
        """
        if not isinstance(data, dict):
            raise StoreError("invalid_input", "场景用例必须是对象。")
        raw_steps = data.get("steps")
        if not isinstance(raw_steps, list) or not raw_steps:
            raise StoreError(
                "invalid_input", "场景用例必须带完整的步骤列表 steps（至少一步）；只保存名称不会生成场景用例。"
            )
        if len(raw_steps) > 500:
            raise StoreError("invalid_input", "场景用例最多 500 个步骤。")
        with self._session() as conn:
            row = None
            if scenario_id:
                row = conn.execute(
                    "SELECT * FROM scenarios WHERE id = ? AND tenant_id = ? AND project_id = ?",
                    (scenario_id, tenant_id, project_id),
                ).fetchone()
                if row is None:
                    raise StoreError("not_found", "场景用例不存在。")
                version_id = str(row["project_version_id"])
                current_step_ids = [
                    str(step.get("id"))
                    for step in _loads(row["steps_json"], [])
                    if isinstance(step, dict) and step.get("id")
                ]
            else:
                if not version_id:
                    raise StoreError("version_required", "新建场景用例必须带 projectVersionId。")
                current_step_ids = []
            linked_before = row is not None and row["test_case_id"] is not None
            test_case = (
                _normalize_test_case(data["testCase"]) if data.get("testCase") is not None else None
            )
            if test_case is not None:
                name = test_case["title"]
            elif data.get("name") is not None and not linked_before:
                name = _require_text(data.get("name"), "场景用例名称")[:200]
            elif row is not None:
                name = str(row["name"])
            else:
                raise StoreError("invalid_input", "场景用例缺少名称：给出 name 或 testCase。")

            # 既有步骤（按步骤 id 索引）：更新时只带 id + 改动字段的步骤从这里沿用旧值。
            existing_steps: dict[str, dict[str, Any]] = {}
            if row is not None:
                for step in _loads(row["steps_json"], []):
                    if isinstance(step, dict) and step.get("id"):
                        existing_steps[str(step["id"])] = step

            prepared: list[dict[str, Any]] = []
            seen_ids: set[str] = set()
            seen_steps: dict[tuple[Any, ...], int] = {}

            def bad(message: str, at: int) -> None:
                raise StoreError(
                    "invalid_step", f"第 {at} 步：{message}", details={"stepIndex": at - 1}
                )

            for position, raw in enumerate(raw_steps, 1):
                if not isinstance(raw, dict):
                    bad("步骤必须是对象。", position)
                step_id = str(raw.get("id") or "").strip() or None
                base: dict[str, Any] = {}
                if step_id:
                    if step_id not in current_step_ids:
                        bad("id 不是这个场景用例现有的步骤；新增的步骤不要带 id。", position)
                    if step_id in seen_ids:
                        bad("同一个步骤出现了两次。", position)
                    seen_ids.add(step_id)
                    base = existing_steps.get(step_id) or {}
                # 启停随步走（WHTEST-1952）：载荷省略 enabled 时沿用既有步骤的值，不再强制启用。
                enabled = _flag(raw.get("enabled"), default=_flag(base.get("enabled"), default=True))
                stype = str(raw.get("type") or "").strip() or str(base.get("type") or "").strip()
                raw_api_id = str(raw.get("apiId") or "").strip()
                raw_item_id = str(raw.get("itemId") or "").strip()
                base_item_id = str(base.get("itemId") or "").strip()
                base_is_case = bool(base_item_id) and str(base.get("type") or "case") == "case"
                # 载荷带 itemId 即 case 步骤（WHTEST-2046/2047）：新建 case 步骤（无 base）
                # 与忠实回显（apiId + itemId 并存）都走 case 分支，不再误报缺 apiId 或翻转。
                is_case_step = (base_is_case or bool(raw_item_id)) and stype != "api"
                # 转换成调用步骤必须显式给 type=api（WHTEST-2017）：忠实回写（带读视图
                # 补的 apiId / request / assertions）不翻转类型，case 步骤保持源用例关联。
                wants_api = stype == "api"
                if is_case_step and not wants_api:
                    # case 步骤更新（引用或副本，WHTEST-2016/2017）：类型与 itemId 保持，
                    # 读视图回显的 apiId 只是来源信息——忠实回写不再翻转成 api 副本。
                    item_ref = raw_item_id or base_item_id
                    if (not base_is_case or (raw_item_id and raw_item_id != base_item_id)) and item_ref:
                        # 新建引用 / 改引用目标（WHTEST-2049）：编造的 itemId 拒绝——
                        # 存量副本的失效引用不受影响（删源保副本口径）。
                        source_exists = conn.execute(
                            "SELECT 1 FROM test_items WHERE id = ? AND tenant_id = ? AND project_id = ?",
                            (item_ref, tenant_id, project_id),
                        ).fetchone()
                        if source_exists is None:
                            bad(f"接口用例不存在：{item_ref[:64]}。只能引用接口用例清单里的 itemId。", position)
                    raw_request = raw.get("request") if "request" in raw else base.get("request")
                    if (
                        "request" in raw
                        and isinstance(raw.get("request"), dict)
                        and isinstance(base.get("request"), dict)
                        and base.get("request")
                    ):
                        # 部分请求更新（WHTEST-2045，与 api 分支 2027 同口径）：字段级叠加进
                        # 存量副本——未提及的前置 / 后置 / 参数保持不变；旧 bodyType=none 且补了
                        # 非空 body 时自动推导 bodyType，避免运行时静默丢请求体。
                        raw_request = _merge_partial_request(
                            base["request"],
                            raw["request"],
                            None,
                            drop_none=True,
                        )
                    if not (isinstance(raw_request, dict) and raw_request):
                        # 读视图回显的 apiId 只是来源信息（WHTEST-2025）：case 步骤载荷里
                        # 带不带它都按 case 步骤处理，不再据此拒绝；转调用步骤须显式 type=api
                        # （wants_api 已按类型路由）。
                        if "assertions" in raw or "extracts" in raw:
                            # 显式给了规则：以源用例请求为基底物化副本（源配置不丢）
                            source_row = conn.execute(
                                "SELECT request_json FROM test_items WHERE id = ? AND tenant_id = ? AND project_id = ?",
                                (item_ref, tenant_id, project_id),
                            ).fetchone()
                            raw_request = _loads(source_row["request_json"], {}) if source_row is not None else {}
                        # 只改启停 / 名称的最小更新（WHTEST-2023）：保持引用形状原样通过。
                    try:
                        request = _normalize_request_input(
                            raw_request if isinstance(raw_request, dict) else None, None
                        )
                        request = merge_unified_post(
                            request,
                            normalize_assertions(raw.get("assertions")),
                            normalize_extracts(raw.get("extracts")),
                            explicit="assertions" in raw or "extracts" in raw,
                            explicit_types=frozenset(
                                t for t, given in (("assert", "assertions" in raw), ("extract", "extracts" in raw)) if given
                            ),
                        )
                    except (StoreError, InvalidInput) as exc:
                        bad(exc.message, position)
                    if (
                        step_id is None
                        and isinstance(request, dict)
                        and request
                        and not any(isinstance(op, dict) and op.get("type") == "assert" for op in (request.get("post") or []))
                    ):
                        bad("每个新步骤至少需要一条断言（assertions），第一条断言 HTTP 状态码。", position)
                    step_name = (str(raw.get("name") or "").strip() or str(base.get("name") or ""))[:200]
                    if isinstance(request, dict) and request:
                        signature = _item_signature(None, request, [], [])
                    else:
                        # 纯引用直通（WHTEST-2023）：以 itemId 认步——空调用签名会让两个
                        # 只改启停 / 名称的最小更新互撞。
                        signature = ("case-ref", item_ref, enabled)
                    if signature in seen_steps:
                        bad(f"与第 {seen_steps[signature]} 步是同一个调用，不要重复。", position)
                    seen_steps[signature] = position
                    prepared.append(
                        {
                            "id": step_id or f"st-{uuid4().hex[:10]}",
                            "type": "case",
                            "name": step_name,
                            "api_id": None,
                            "item_id": item_ref,
                            "request": request,
                            "enabled": enabled,
                            "signature": signature,
                        }
                    )
                    continue
                if stype == "wait" or (
                    not raw_api_id
                    and not str(base.get("apiId") or "").strip()
                    and stype != "api"
                    and ("ms" in raw or "ms" in base)
                ):
                    # wait 步骤（WHTEST-1952/1932）：工具可以编排与保留等待步骤——毫值钳位、
                    # 启停随步走，更新时不再被替换口径静默删除。
                    ms_value = raw.get("ms", base.get("ms", 1000))
                    try:
                        ms = int(ms_value)
                    except (TypeError, ValueError):
                        bad("等待毫秒数 ms 不合法。", position)
                    if not 1 <= ms <= SCENARIO_WAIT_MAX_MS:
                        bad(f"等待时长须在 1-{SCENARIO_WAIT_MAX_MS} 毫秒之间。", position)
                    signature = ("wait", enabled, ms)
                    if signature in seen_steps:
                        bad(f"与第 {seen_steps[signature]} 步是同一个调用，不要重复。", position)
                    seen_steps[signature] = position
                    prepared.append(
                        {
                            "id": step_id or f"st-{uuid4().hex[:10]}",
                            "type": "wait",
                            "enabled": enabled,
                            "ms": ms,
                            "name": (str(raw.get("name") or "").strip() or str(base.get("name") or ""))[:200],
                            "api_id": None,
                            "request": None,
                            "signature": signature,
                        }
                    )
                    continue
                api_id = raw_api_id or str(base.get("apiId") or "").strip() or None
                if api_id is None:
                    bad('这一步需要 apiId（接口清单里的接口 ID）；等待步骤请给 type="wait" 与 ms。', position)
                # 接口按项目内存在性校验（与页面步骤同一跨版本编排口径，WHTEST-1876）。
                api_row = conn.execute(
                    "SELECT * FROM apis WHERE id = ? AND tenant_id = ? AND project_id = ?",
                    (api_id, tenant_id, project_id),
                ).fetchone()
                raw_request = raw.get("request") if "request" in raw else base.get("request")
                if api_row is None:
                    if raw_request:
                        # 步骤自带请求副本：接口已删（WHTEST-1950）不再拒绝保存——副本是
                        # 步骤自己的内容，保存与执行都不依赖接口行。
                        prefill = None
                    else:
                        bad(f"接口不存在：{api_id[:64]}。只能使用接口清单里的 apiId。", position)
                else:
                    prefill = _api_row_prefill(api_row)
                try:
                    # 步骤请求是接口定义的副本：path / contentType 留空沿用定义，给出了以步骤为准。
                    if (
                        "request" in raw
                        and isinstance(raw.get("request"), dict)
                        and isinstance(base.get("request"), dict)
                        and base.get("request")
                    ):
                        # 部分请求更新（WHTEST-2027）：字段级叠加进存量副本——未提及的
                        # 前置 / 后置 / 参数保持不变；旧 bodyType=none 且补了非空 body 时自动
                        # 推导 bodyType，避免运行时静默丢请求体。
                        raw_request = _merge_partial_request(
                            base["request"],
                            raw["request"],
                            prefill,
                            drop_none=True,
                        )
                    request = _normalize_request_input(raw_request, prefill)
                    request = merge_unified_post(
                        request,
                        normalize_assertions(raw.get("assertions")),
                        normalize_extracts(raw.get("extracts")),
                        explicit="assertions" in raw or "extracts" in raw,
                        explicit_types=frozenset(
                            t for t, given in (("assert", "assertions" in raw), ("extract", "extracts" in raw)) if given
                        ),
                    )
                except (StoreError, InvalidInput) as exc:
                    bad(exc.message, position)
                if step_id is None and not any(
                    isinstance(op, dict) and op.get("type") == "assert" for op in (request.get("post") or [])
                ):
                    # 断言门槛只拦新步骤（WHTEST-1957）：既有步骤带副本回存（含遗留未配置
                    # 的空请求）不再被整个场景的保存卡死。
                    bad("每个新步骤至少需要一条断言（assertions），第一条断言 HTTP 状态码。", position)
                step_name = (
                    str(raw.get("name") or "").strip()
                    or str(base.get("name") or "").strip()
                    or (str(api_row["name"]) if api_row is not None else "")
                )[:200]
                signature = _item_signature(api_id, request, [], [])
                if signature in seen_steps:
                    bad(f"与第 {seen_steps[signature]} 步是同一个调用，不要重复。", position)
                seen_steps[signature] = position
                prepared.append(
                    {
                        "id": step_id or f"st-{uuid4().hex[:10]}",
                        "type": "api",
                        "name": step_name,
                        "api_id": api_id,
                        "request": request,
                        "enabled": enabled,
                        "signature": signature,
                    }
                )

            signature = tuple(step["signature"] for step in prepared)
            stored_case = _linked_case_view(_loads(row["test_case_json"], None)) if row is not None else None
            if row is None:
                if test_case is not None:
                    owner = self._case_link_owner(conn, tenant_id, project_id, test_case["id"])
                    if owner:
                        raise StoreError(
                            "test_case_already_linked",
                            "这条用例已经关联着一个可执行单元，没有重复创建："
                            "要调整就更新它，否则跳过。",
                            details={"existing": _linked_owner_view(conn, tenant_id, project_id, owner, test_case["id"])},
                        )
                duplicate = self._find_duplicate_scenario(
                    conn, tenant_id, project_id, version_id, name=name, signature=signature
                )
                if duplicate is not None:
                    if duplicate.get("reason") == "name":
                        message = (
                            "已经有一个同名场景用例，没有重复创建：要调整就带上它的 id 更新，"
                            "否则换一个能说明场景用例的名称"
                            f"（已有：{duplicate['code']} {duplicate['name']}）。"
                        )
                    else:
                        message = (
                            "已经有一个步骤、断言与提取都相同的场景用例，没有重复创建：要调整就带上它的 id 更新，"
                            f"否则跳过（已有：{duplicate['code']} {duplicate['name']}）。"
                        )
                    raise StoreError(
                        "duplicate_scenario", message, details={"existing": duplicate}
                    )
            elif test_case is not None and test_case["id"] != str(row["test_case_id"] or ""):
                owner = self._case_link_owner(
                    conn, tenant_id, project_id, test_case["id"], exclude_scenario_id=scenario_id
                )
                if owner:
                    raise StoreError(
                        "test_case_already_linked",
                        "这条用例已经关联着别的接口用例或场景用例，没有改关联："
                        "一个项目里一条用例只对应一个可执行单元。",
                        details={"existing": _linked_owner_view(conn, tenant_id, project_id, owner, test_case["id"])},
                    )
            if row is not None:
                duplicate = self._find_duplicate_scenario(
                    conn,
                    tenant_id,
                    project_id,
                    version_id,
                    name=name,
                    signature=signature,
                    exclude_id=scenario_id,
                )
                if duplicate is not None:
                    if duplicate.get("reason") == "name":
                        message = (
                            "已经有一个同名场景用例，没有写入：要调整就改名称，或直接更新那一个"
                            f"（已有：{duplicate['code']} {duplicate['name']}）。"
                        )
                    else:
                        message = (
                            "更新后的步骤、断言与提取和另一个场景用例相同，没有写入：请改回不同的内容，"
                            f"或直接更新那一个（已有：{duplicate['code']} {duplicate['name']}）。"
                        )
                    raise StoreError(
                        "duplicate_scenario", message, details={"existing": duplicate}
                    )

            now = _utc_now()
            # 内嵌步骤：工具保存以语句序列为准，不物化也不改动任何接口用例行。
            item_ids: list[str] = []
            steps_out: list[dict[str, Any]] = []
            for step in prepared:
                steps_out.append({"id": step["id"], "name": step["name"], "reused": False, "created": False})

            snapshot = dict(test_case) if test_case is not None else None
            stored_mark = _load_case_mark(stored_case)
            if (
                test_case is not None
                and row is not None
                and test_case["id"] == str(row["test_case_id"] or "")
                and stored_mark is not None
                and stored_mark["state"] == "deleted"
            ):
                snapshot["change"] = stored_mark
            new_steps_list: list[dict[str, Any]] = []
            for step in prepared:
                entry: dict[str, Any] = {
                    "id": step["id"],
                    "type": step["type"],
                    "enabled": step["enabled"],
                    "name": step["name"],
                }
                if step["type"] == "wait":
                    entry["ms"] = step["ms"]
                elif step["type"] == "case":
                    entry["itemId"] = step["item_id"]
                    if isinstance(step["request"], dict) and step["request"]:
                        entry["request"] = step["request"]  # 纯引用步骤不带 request（WHTEST-2023）
                else:
                    entry["apiId"] = step["api_id"]
                    entry["request"] = step["request"]
                new_steps_list.append(entry)
            if row is None:
                saved = self._insert_scenario(
                    conn,
                    tenant_id,
                    project_id,
                    version_id,
                    name=name,
                    description=str(data.get("description") or "").strip()[:20000],
                    item_ids=item_ids,
                    steps=new_steps_list,
                    failure_strategy=_normalize_failure_strategy(data.get("failureStrategy")),
                    test_case=test_case,
                    now=now,
                )
                scenario_row_id = str(saved["id"])
            else:
                description = (
                    str(data["description"]).strip()[:20000]
                    if data.get("description") is not None
                    else str(row["description"])
                )
                failure_strategy = _normalize_failure_strategy(
                    data["failureStrategy"]
                    if data.get("failureStrategy") is not None
                    else (row["failure_strategy"] if "failure_strategy" in row.keys() else "continue")
                )
                try:
                    conn.execute(
                        "UPDATE scenarios SET name = ?, description = ?, item_ids_json = ?, "
                        "steps_json = ?, failure_strategy = ?, test_case_id = ?, test_case_json = ?, "
                        "updated_at = ? WHERE id = ?",
                        (
                            name,
                            description,
                            _dumps(item_ids),
                            _dumps(new_steps_list),
                            failure_strategy,
                            test_case["id"] if test_case is not None else row["test_case_id"],
                            _dumps(snapshot) if snapshot is not None else row["test_case_json"],
                            now,
                            scenario_id,
                        ),
                    )
                except sqlite3.IntegrityError as exc:
                    raise StoreError(
                        "test_case_already_linked", "这条用例已经关联着别的接口用例或场景用例，没有改关联。"
                    ) from exc
                self._acknowledge_case_mark(conn, "scenarios", str(scenario_id))
                scenario_row_id = str(scenario_id)
            saved_row = conn.execute("SELECT * FROM scenarios WHERE id = ?", (scenario_row_id,)).fetchone()
            removed = [sid for sid in current_step_ids if sid not in {step["id"] for step in prepared}]
            return {
                "created": row is None,
                "scenario": _row_to_scenario(saved_row, full=True),
                "steps": steps_out,
                "droppedStepIds": [],
                "removedStepIds": removed,
                "sharedStepIds": [],
                "newStepCount": 0,
                "reusedStepCount": 0,
            }

    def test_item_briefs(
        self, tenant_id: str, project_id: str, item_ids: list[str]
    ) -> dict[str, dict[str, str]]:
        """`{id: {name, method, path}}` of the given test items that exist in the project."""
        briefs: dict[str, dict[str, str]] = {}
        ids = list(dict.fromkeys(item for item in item_ids if item))
        with self._session() as conn:
            for start in range(0, len(ids), 500):
                chunk = ids[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT id, name, request_json FROM test_items "
                    f"WHERE tenant_id = ? AND project_id = ? AND id IN ({placeholders})",
                    [tenant_id, project_id, *chunk],
                ).fetchall()
                for row in rows:
                    request = _loads(row["request_json"], {})
                    briefs[str(row["id"])] = {
                        "name": str(row["name"]),
                        "method": str(request.get("method") or ""),
                        "path": str(request.get("path") or ""),
                    }
        return briefs

    def unrecord_generation_unit(
        self,
        *,
        tenant_id: str,
        project_id: str,
        job_id: str,
        batch_index: int,
        owner_id: str,
        kind: str,
        entity_id: str,
    ) -> bool:
        """A write tool removed a row this job had filed as created: it no longer counts."""
        with self._session() as conn:
            batches = self._tool_batch(conn, tenant_id, project_id, job_id, batch_index, owner_id)
            if batches is None:
                return False
            changed = False
            for other in batches:
                result = other.get("result") if isinstance(other.get("result"), dict) else None
                units = result.get("units") if isinstance(result, dict) else None
                if isinstance(units, dict) and units.pop(f"{kind}:{entity_id}", None) is not None:
                    changed = True
            if not changed:
                return False
            conn.execute(
                "UPDATE ai_generation_jobs SET batches_json = ?, "
                "apply_error = CASE WHEN apply_error = ? THEN ? ELSE apply_error END, "
                "updated_at = ? WHERE id = ? AND tenant_id = ? AND project_id = ? AND owner_id = ?",
                (
                    _dumps(batches),
                    _LEGACY_JSON_JOB_NOTE,
                    _recomputed_legacy_note(batches),
                    _utc_now(),
                    job_id,
                    tenant_id,
                    project_id,
                    owner_id,
                ),
            )
        return True

    # ---------- runs ----------

    def active_run_id(self, tenant_id: str, project_id: str) -> str | None:
        with self._session() as conn:
            row = conn.execute(
                """
                SELECT id FROM runs
                WHERE tenant_id = ? AND project_id = ? AND status IN ('queued', 'running')
                ORDER BY created_at DESC, rowid DESC
                LIMIT 1
                """,
                (tenant_id, project_id),
            ).fetchone()
        return str(row["id"]) if row is not None else None

    def create_run(
        self,
        tenant_id: str,
        project_id: str,
        version_id: str,
        *,
        name: str,
        environment_id: str | None,
        item_ids: list[str],
        scenario_ids: list[str],
        actor: str,
        environment_name: str = "",
        suite_id: str = "",
        suite_name: str = "",
        stop_on_fail: bool = False,
        planned_total: int | None = None,
    ) -> dict[str, Any]:
        now = _utc_now()
        with self._session() as conn:
            active = conn.execute(
                """
                SELECT id FROM runs
                WHERE tenant_id = ? AND project_id = ? AND status IN ('queued', 'running')
                LIMIT 1
                """,
                (tenant_id, project_id),
            ).fetchone()
            if active is not None:
                raise StoreError("run_in_progress", "当前项目已有一个执行正在进行，请等它结束或先取消。")
            run_id = _new_id("run")
            code = self._next_code(conn, tenant_id, project_id, "RUN")
            conn.execute(
                """
                INSERT INTO runs (id, tenant_id, project_id, project_version_id, code, name, environment_id,
                    environment_name, scope_json, status, total, passed, failed, error, error_message,
                    results_json, created_by, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, 0, 0, 0, '', '[]', ?, ?)
                """,
                (
                    run_id,
                    tenant_id,
                    project_id,
                    version_id,
                    code,
                    name or f"批量执行 {code}",
                    environment_id,
                    environment_name,
                    _dumps(
                        {
                            "itemIds": item_ids,
                            "scenarioIds": scenario_ids,
                            **({"suiteId": suite_id, "suiteName": suite_name} if suite_id else {}),
                            # 套件级「失败即停」随 scope 走：条件展开，非套件运行的 scope 结构保持原样。
                            **({"stopOnFail": True} if stop_on_fail else {}),
                        }
                    ),
                    planned_total
                    if planned_total is not None
                    else len(item_ids) + len(scenario_ids),
                    actor,
                    now,
                ),
            )
            row = conn.execute(_RUN_CONTEXT_SELECT + " WHERE r.id = ?", (run_id,)).fetchone()
        return _run_view(row, full=True)

    def find_run(self, tenant_id: str, project_id: str, run_id: str) -> dict[str, Any] | None:
        with self._session() as conn:
            row = conn.execute(
                _RUN_CONTEXT_SELECT + " WHERE r.id = ? AND r.tenant_id = ? AND r.project_id = ?",
                (run_id, tenant_id, project_id),
            ).fetchone()
        return _run_view(row, full=True) if row is not None else None

    def get_run(self, tenant_id: str, project_id: str, run_id: str) -> dict[str, Any]:
        found = self.find_run(tenant_id, project_id, run_id)
        if found is None:
            raise StoreError("not_found", "执行记录不存在。")
        return found

    def list_runs(
        self,
        tenant_id: str,
        project_id: str,
        *,
        project_version_id: str | None = None,
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
        sort_by: str | None = None,
        sort_dir: str | None = None,
    ) -> dict[str, Any]:
        page, page_size = _paging(page, page_size)
        clauses = ["r.tenant_id = ?", "r.project_id = ?"]
        params: list[Any] = [tenant_id, project_id]
        if project_version_id:
            clauses.append("r.project_version_id = ?")
            params.append(project_version_id)
        where = " AND ".join(clauses)
        order = _order_by(
            sort_by,
            sort_dir,
            _RUN_SORT_COLUMNS,
            default="r.created_at DESC, r.rowid DESC",
            tiebreak="r.rowid",
        )
        with self._session() as conn:
            total = int(
                conn.execute(
                    f"SELECT COUNT(*) AS cnt FROM runs r WHERE {where}", params
                ).fetchone()["cnt"]
            )
            rows = conn.execute(
                f"""
                {_RUN_SELECT} WHERE {where}
                ORDER BY {order}
                LIMIT ? OFFSET ?
                """,
                [*params, page_size, (page - 1) * page_size],
            ).fetchall()
        return {
            "items": [_run_view(row) for row in rows],
            "total": total,
            "page": page,
            "pageSize": page_size,
        }

    def save_file(
        self,
        tenant_id: str,
        project_id: str,
        *,
        filename: str,
        content_type: str,
        content: bytes,
    ) -> dict[str, Any]:
        """Store one uploaded file (project-scoped) and return its metadata (never the bytes)."""
        file_id = _new_id("fl")
        clean_name = clean_filename(filename) or "file"
        mime = clean_content_type(content_type)
        with self._session() as conn:
            conn.execute(
                "INSERT INTO api_files "
                "(id, tenant_id, project_id, filename, content_type, size, content, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    file_id,
                    tenant_id,
                    project_id,
                    clean_name,
                    mime,
                    len(content),
                    sqlite3.Binary(content),
                    _utc_now(),
                ),
            )
        return {"id": file_id, "filename": clean_name, "contentType": mime, "size": len(content)}

    def load_file(self, tenant_id: str, project_id: str, file_id: str) -> LoadedFile | None:
        """Read a stored file's bytes + metadata for one request render, scoped to its project."""
        if not file_id:
            return None
        with self._session() as conn:
            row = conn.execute(
                "SELECT filename, content_type, content FROM api_files "
                "WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (file_id, tenant_id, project_id),
            ).fetchone()
        if row is None:
            return None
        return LoadedFile(
            filename=str(row["filename"] or "file"),
            content_type=str(row["content_type"] or "application/octet-stream"),
            content=bytes(row["content"] or b""),
        )

    def mark_run_running(self, tenant_id: str, project_id: str, run_id: str) -> None:
        with self._session() as conn:
            conn.execute(
                """
                UPDATE runs SET status = 'running', started_at = ?
                WHERE id = ? AND tenant_id = ? AND project_id = ? AND status = 'queued'
                """,
                (_utc_now_ms(), run_id, tenant_id, project_id),
            )

    def append_run_result(
        self,
        tenant_id: str,
        project_id: str,
        run_id: str,
        seq: int,
        result: dict[str, Any],
    ) -> None:
        """Persist one executed item: a single-row insert plus counter increments, both O(1).

        Replaces the old save_run_progress that rewrote the whole result list per item under
        the global lock (quadratic write amplification, WHTEST-829).
        """
        status = str(result.get("status") or "")
        passed = 1 if status == "passed" else 0
        failed = 1 if status == "failed" else 0
        error = 1 if status == "error" else 0
        with self._session() as conn:
            conn.execute(
                """
                INSERT INTO run_results (tenant_id, project_id, run_id, seq, result_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (tenant_id, project_id, run_id, seq, _dumps(result)),
            )
            conn.execute(
                """
                UPDATE runs SET passed = passed + ?, failed = failed + ?, error = error + ?
                WHERE id = ? AND tenant_id = ? AND project_id = ?
                """,
                (passed, failed, error, run_id, tenant_id, project_id),
            )

    def get_run_results_page(
        self,
        tenant_id: str,
        project_id: str,
        run_id: str,
        *,
        offset: int,
        limit: int,
    ) -> tuple[list[dict[str, Any]], int, dict[str, int]]:
        """One page of a run's results in execution order, the total count, and the run's
        per-status counters — read in ONE transaction so the page and the counters can never
        disagree mid-run (a two-transaction read used to return passed=0 next to a page that
        already had results). New runs read from run_results; runs written before that table
        existed are sliced out of their legacy results_json (bounded by the page size).
        """
        with self._session() as conn:
            row = conn.execute(
                "SELECT results_json, passed, failed, error FROM runs WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (run_id, tenant_id, project_id),
            ).fetchone()
            if row is None:
                raise StoreError("not_found", "执行记录不存在。")
            counts = {
                "passed": int(row["passed"]),
                "failed": int(row["failed"]),
                "error": int(row["error"]),
            }
            legacy = str(row["results_json"] or "")
            if legacy and legacy != "[]":
                results = _loads(legacy, [])
                if not isinstance(results, list):
                    results = []
                total = len(results)
                page = [item for item in results[offset : offset + limit] if isinstance(item, dict)]
                return page, total, counts
            total = int(
                conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM run_results
                    WHERE tenant_id = ? AND project_id = ? AND run_id = ?
                    """,
                    (tenant_id, project_id, run_id),
                ).fetchone()["cnt"]
            )
            rows = conn.execute(
                """
                SELECT result_json FROM run_results
                WHERE tenant_id = ? AND project_id = ? AND run_id = ?
                ORDER BY seq LIMIT ? OFFSET ?
                """,
                (tenant_id, project_id, run_id, limit, offset),
            ).fetchall()
        return [_loads(r["result_json"], {}) for r in rows], total, counts

    def finish_run(
        self,
        tenant_id: str,
        project_id: str,
        run_id: str,
        *,
        status: str,
        error_message: str | None = None,
    ) -> None:
        """Land a run in a terminal state; a run that already finished is left untouched."""
        if status not in RUN_FINAL_STATUSES:
            raise ValueError(f"invalid terminal run status: {status}")
        with self._session() as conn:
            conn.execute(
                """
                UPDATE runs
                SET status = ?, error_message = ?, finished_at = COALESCE(finished_at, ?)
                WHERE id = ? AND tenant_id = ? AND project_id = ?
                  AND status IN ('queued', 'running')
                """,
                (
                    status,
                    str(error_message or "")[:500],
                    _utc_now_ms(),
                    run_id,
                    tenant_id,
                    project_id,
                ),
            )

    def delete_run(self, tenant_id: str, project_id: str, run_id: str) -> None:
        with self._session() as conn:
            row = conn.execute(
                "SELECT status FROM runs WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (run_id, tenant_id, project_id),
            ).fetchone()
            if row is None:
                raise StoreError("not_found", "执行记录不存在。")
            if str(row["status"]) in RUN_ACTIVE_STATUSES:
                raise StoreError("invalid_state", "执行中的记录不能删除，请先等待结束或取消执行。")
            # run_results carries no foreign key: the per-item rows must be dropped explicitly,
            # in the same transaction as the run row (WHTEST-858).
            conn.execute(
                "DELETE FROM run_results WHERE run_id = ? AND tenant_id = ? AND project_id = ?",
                (run_id, tenant_id, project_id),
            )
            conn.execute(
                "DELETE FROM runs WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (run_id, tenant_id, project_id),
            )

    # ---------- suites（测试套件：用例 + 场景 + 环境的持久化批次） ----------

    @staticmethod
    def _suite_view(row: sqlite3.Row) -> dict[str, Any]:
        item_ids = [str(i) for i in _loads(row["item_ids_json"], [])]
        scenario_ids = [str(i) for i in _loads(row["scenario_ids_json"], [])]
        return {
            "id": str(row["id"]),
            "code": str(row["code"]),
            "name": str(row["name"]),
            "description": str(row["description"]),
            "itemIds": item_ids,
            "scenarioIds": scenario_ids,
            "itemCount": len(item_ids),
            "scenarioCount": len(scenario_ids),
            "environmentId": str(row["environment_id"]) if row["environment_id"] else "",
            "stopOnFail": bool(row["stop_on_fail"]),
            "createdBy": str(row["created_by"]),
            "versionId": str(row["project_version_id"]),
            "createdAt": str(row["created_at"]),
            "updatedAt": str(row["updated_at"]),
        }

    @staticmethod
    def _suite_ids(data: dict[str, Any], key: str) -> list[str]:
        raw = data.get(key)
        if raw is None:
            return []
        if not isinstance(raw, list):
            raise StoreError("invalid_input", f"{key} 必须是数组。")
        return list(dict.fromkeys(str(item).strip() for item in raw if str(item).strip()))

    @staticmethod
    def _suite_ref_missing_error(
        conn: sqlite3.Connection,
        table: str,
        ref_id: str,
        kind: str,
        tenant_id: str,
        project_id: str,
    ) -> StoreError:
        """套件引用缺失的用户提示（WHTEST-2359 口径：带名字，不回显内部 id）。

        同项目里还查得到的多是其他版本的行，按名字提示；彻底查不到按已删除提示。
        ``table`` 只接受本方法调用方的字面量（test_items / scenarios），不拼外部输入。
        """
        row = conn.execute(
            f"SELECT name FROM {table} WHERE id = ? AND tenant_id = ? AND project_id = ?",
            (ref_id, tenant_id, project_id),
        ).fetchone()
        if row is not None:
            return StoreError(
                "not_found",
                f"{kind}「{row['name']}」属于其他项目版本，套件只能引用同一版本的{kind}。",
            )
        return StoreError("not_found", f"套件引用的{kind}不存在或已被删除，请重新选择。")

    def _assert_suite_targets(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        project_id: str,
        version_id: str,
        item_ids: list[str],
        scenario_ids: list[str],
    ) -> None:
        """套件引用的存在性校验：接口用例与场景用例都必须在绑定版本内。"""
        for item_id in item_ids:
            found = conn.execute(
                "SELECT 1 FROM test_items WHERE id = ? AND tenant_id = ? AND project_id = ? "
                "AND project_version_id = ?",
                (item_id, tenant_id, project_id, version_id),
            ).fetchone()
            if found is None:
                raise self._suite_ref_missing_error(
                    conn, "test_items", item_id, "接口用例", tenant_id, project_id
                )
        for scenario_id in scenario_ids:
            found = conn.execute(
                "SELECT 1 FROM scenarios WHERE id = ? AND tenant_id = ? AND project_id = ? "
                "AND project_version_id = ?",
                (scenario_id, tenant_id, project_id, version_id),
            ).fetchone()
            if found is None:
                raise self._suite_ref_missing_error(
                    conn, "scenarios", scenario_id, "场景用例", tenant_id, project_id
                )

    def list_suites(
        self,
        tenant_id: str,
        project_id: str,
        *,
        project_version_id: str | None = None,
        keyword: str | None = None,
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
        sort_by: str | None = None,
        sort_dir: str | None = None,
    ) -> dict[str, Any]:
        page, page_size = _paging(page, page_size)
        clauses = ["tenant_id = ?", "project_id = ?"]
        params: list[Any] = [tenant_id, project_id]
        if project_version_id:
            clauses.append("project_version_id = ?")
            params.append(project_version_id)
        if keyword:
            like = _like(keyword)
            clauses.append("(lower(code) LIKE ? ESCAPE '\\' OR lower(name) LIKE ? ESCAPE '\\')")
            params.extend([like, like])
        where = " AND ".join(clauses)
        order = _order_by(
            sort_by,
            sort_dir,
            _SUITE_SORT_COLUMNS,
            default="updated_at DESC, rowid DESC",
            tiebreak="rowid",
        )
        with self._session() as conn:
            total = int(
                conn.execute(f"SELECT COUNT(*) AS cnt FROM suites WHERE {where}", params).fetchone()["cnt"]
            )
            rows = conn.execute(
                f"SELECT * FROM suites WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?",
                [*params, page_size, (page - 1) * page_size],
            ).fetchall()
        return {
            "items": [self._suite_view(row) for row in rows],
            "total": total,
            "page": page,
            "pageSize": page_size,
        }

    def find_suite(self, tenant_id: str, project_id: str, suite_id: str) -> dict[str, Any] | None:
        with self._session() as conn:
            row = conn.execute(
                "SELECT * FROM suites WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (suite_id, tenant_id, project_id),
            ).fetchone()
        return self._suite_view(row) if row is not None else None

    def get_suite(self, tenant_id: str, project_id: str, suite_id: str) -> dict[str, Any]:
        found = self.find_suite(tenant_id, project_id, suite_id)
        if found is None:
            raise StoreError("not_found", "测试套件不存在。")
        return found

    def create_suite(
        self,
        tenant_id: str,
        project_id: str,
        version_id: str,
        data: dict[str, Any],
        *,
        actor: str,
    ) -> dict[str, Any]:
        name = _require_text(data.get("name"), "测试套件名称")[:200]
        description = str(data.get("description") or "").strip()[:20000]
        item_ids = self._suite_ids(data, "itemIds")
        scenario_ids = self._suite_ids(data, "scenarioIds")
        if not item_ids and not scenario_ids:
            raise StoreError("invalid_input", "测试套件至少要包含一个接口用例或场景用例。")
        if len(item_ids) + len(scenario_ids) > 500:
            raise StoreError("invalid_input", "一个测试套件最多包含 500 条接口用例 / 场景用例。")
        environment_id = str(data.get("environmentId") or "").strip() or None
        stop_on_fail = _to_bool(data.get("stopOnFail"))
        now = _utc_now()
        with self._session() as conn:
            self._assert_suite_targets(conn, tenant_id, project_id, version_id, item_ids, scenario_ids)
            suite_id = _new_id("suite")
            code = self._next_code(conn, tenant_id, project_id, "SU")
            conn.execute(
                """
                INSERT INTO suites (id, tenant_id, project_id, project_version_id, code, name,
                    description, item_ids_json, scenario_ids_json, stop_on_fail, environment_id,
                    created_by, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    suite_id,
                    tenant_id,
                    project_id,
                    version_id,
                    code,
                    name,
                    description,
                    _dumps(item_ids),
                    _dumps(scenario_ids),
                    1 if stop_on_fail else 0,
                    environment_id,
                    actor,
                    now,
                    now,
                ),
            )
        return self.get_suite(tenant_id, project_id, suite_id)

    def update_suite(
        self, tenant_id: str, project_id: str, suite_id: str, changes: dict[str, Any]
    ) -> dict[str, Any]:
        with self._session() as conn:
            row = conn.execute(
                "SELECT * FROM suites WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (suite_id, tenant_id, project_id),
            ).fetchone()
            if row is None:
                raise StoreError("not_found", "测试套件不存在。")
            sets: dict[str, Any] = {}
            if changes.get("name") is not None:
                sets["name"] = _require_text(changes["name"], "测试套件名称")[:200]
            if changes.get("description") is not None:
                sets["description"] = str(changes["description"]).strip()[:20000]
            item_ids = self._suite_ids(changes, "itemIds") if "itemIds" in changes else None
            scenario_ids = self._suite_ids(changes, "scenarioIds") if "scenarioIds" in changes else None
            if item_ids is not None and scenario_ids is not None and not item_ids and not scenario_ids:
                raise StoreError("invalid_input", "测试套件至少要包含一个接口用例或场景用例。")
            if item_ids is not None or scenario_ids is not None:
                final_items = item_ids if item_ids is not None else [
                    str(i) for i in _loads(row["item_ids_json"], [])
                ]
                final_scenarios = scenario_ids if scenario_ids is not None else [
                    str(i) for i in _loads(row["scenario_ids_json"], [])
                ]
                if not final_items and not final_scenarios:
                    raise StoreError("invalid_input", "测试套件至少要包含一个接口用例或场景用例。")
                if len(final_items) + len(final_scenarios) > 500:
                    raise StoreError("invalid_input", "一个测试套件最多包含 500 条接口用例 / 场景用例。")
                self._assert_suite_targets(
                    conn, tenant_id, project_id, str(row["project_version_id"]), final_items, final_scenarios
                )
                if item_ids is not None:
                    sets["item_ids_json"] = _dumps(item_ids)
                if scenario_ids is not None:
                    sets["scenario_ids_json"] = _dumps(scenario_ids)
            if "environmentId" in changes:
                sets["environment_id"] = str(changes.get("environmentId") or "").strip() or None
            if "stopOnFail" in changes:
                sets["stop_on_fail"] = 1 if _to_bool(changes.get("stopOnFail")) else 0
            if sets:
                sets["updated_at"] = _utc_now()
                assignments = ", ".join(f"{column} = ?" for column in sets)
                conn.execute(
                    f"UPDATE suites SET {assignments} "
                    "WHERE id = ? AND tenant_id = ? AND project_id = ?",
                    [*sets.values(), suite_id, tenant_id, project_id],
                )
        return self.get_suite(tenant_id, project_id, suite_id)

    def delete_suite(self, tenant_id: str, project_id: str, suite_id: str) -> None:
        with self._session() as conn:
            cursor = conn.execute(
                "DELETE FROM suites WHERE id = ? AND tenant_id = ? AND project_id = ?",
                (suite_id, tenant_id, project_id),
            )
            if max(0, cursor.rowcount) == 0:
                raise StoreError("not_found", "测试套件不存在。")

    def recover_interrupted_runs(self) -> int:
        """Called once when the worker starts: no run can outlive the process that owned it."""
        with self._session() as conn:
            cursor = conn.execute(
                """
                UPDATE runs
                SET status = 'failed', error_message = ?, finished_at = COALESCE(finished_at, ?)
                WHERE status IN ('queued', 'running')
                """,
                (_INTERRUPTED_MESSAGE, _utc_now_ms()),
            )
        return max(0, cursor.rowcount)

    # ---------- status & library ----------

    def get_status(
        self, tenant_id: str, project_id: str, *, project_version_id: str | None = None
    ) -> dict[str, Any]:
        def scope_where(alias: str = "", *, versioned: bool = True) -> tuple[str, list[Any]]:
            prefix = f"{alias}." if alias else ""
            where = f"{prefix}tenant_id = ? AND {prefix}project_id = ?"
            params: list[Any] = [tenant_id, project_id]
            if versioned and project_version_id:
                where += f" AND {prefix}project_version_id = ?"
                params.append(project_version_id)
            return where, params

        def count(conn: sqlite3.Connection, table: str, *, versioned: bool = True) -> int:
            where, params = scope_where(versioned=versioned)
            row = conn.execute(f"SELECT COUNT(*) AS cnt FROM {table} WHERE {where}", params).fetchone()
            return int(row["cnt"])

        with self._session() as conn:
            counts = {
                "apis": count(conn, "apis"),
                "tests": count(conn, "test_items"),
                "scenarios": count(conn, "scenarios"),
                "models": count(conn, "api_data_models"),
                # 升级兼容：升级前建的环境仍在插件库里；新环境由项目配置提供。
                "environments": count(conn, "environments", versioned=False),
                "runs": count(conn, "runs"),
                "suites": count(conn, "suites"),
            }
            last = conn.execute(
                _RUN_SELECT + f" WHERE {scope_where('r')[0]} ORDER BY r.created_at DESC, r.rowid DESC LIMIT 1",
                scope_where("r")[1],
            ).fetchone()
            default_env = conn.execute(
                f"""
                SELECT id FROM environments
                WHERE {scope_where(versioned=False)[0]} AND is_default = 1
                ORDER BY created_at DESC, rowid DESC
                LIMIT 1
                """,
                scope_where(versioned=False)[1],
            ).fetchone()
            # Runs are exclusive per project, so the active one is reported whatever version is in view.
            active = conn.execute(
                f"""
                SELECT id FROM runs
                WHERE {scope_where(versioned=False)[0]} AND status IN ('queued', 'running')
                ORDER BY created_at DESC, rowid DESC
                LIMIT 1
                """,
                scope_where(versioned=False)[1],
            ).fetchone()
        last_run = None
        if last is not None:
            view = _run_view(last)
            last_run = {
                key: view[key]
                for key in ("id", "code", "name", "status", "total", "passed", "failed", "error", "finishedAt")
            }
            last_run["passRate"] = _pass_rate(view["passed"], view["total"])
        return {
            "counts": counts,
            "lastRun": last_run,
            "defaultEnvironmentId": str(default_env["id"]) if default_env is not None else None,
            "activeRunId": str(active["id"]) if active is not None else None,
        }

    def quality_metrics(
        self, tenant_id: str, project_id: str, *, project_version_id: str | None = None
    ) -> dict[str, Any]:
        """Raw counts behind the project-overview metrics (worker action ``overview/metric``).

        - ``apis`` / ``apisCovered``: API definitions in scope and how many of them have at least one
          single-API case pointing at a live API of the same scope (the single-case coverage numerator).
        - ``testItems`` / ``scenarios``: the two carriers of an automated API case.
        - ``itemRun`` / ``scenarioRun``: per-kind verdict counters over the finished runs in scope —
          passed / failed / error summed over that kind's entries, ``executed`` being the three added
          (skipped entries never reached execution and sit in none). Entries carry their kind inside
          the JSON, so live runs aggregate via ``json_extract`` over ``run_results``; runs written
          before that table existed keep their entries in ``runs.results_json`` and are parsed here
          (a run has either the per-entry rows or the legacy list, never both).
        """
        scope = "tenant_id = ? AND project_id = ?"
        params: list[Any] = [tenant_id, project_id]
        if project_version_id:
            scope += " AND project_version_id = ?"
            params.append(project_version_id)
        # The same scope qualified for the joined runs / test_items tables (order matters:
        # "project_version_id" first — replacing "project_id" alone would not touch it, but do it
        # before the shorter name for clarity).
        run_scope = scope.replace("tenant_id", "r.tenant_id").replace(
            "project_version_id", "r.project_version_id"
        ).replace("project_id", "r.project_id")
        item_scope = scope.replace("tenant_id", "ti.tenant_id").replace(
            "project_version_id", "ti.project_version_id"
        ).replace("project_id", "ti.project_id")
        api_exists_scope = "a.tenant_id = ti.tenant_id AND a.project_id = ti.project_id"
        if project_version_id:
            api_exists_scope += " AND a.project_version_id = ti.project_version_id"
        with self._session() as conn:

            def count(table: str, extra: str = "") -> int:
                row = conn.execute(
                    f"SELECT COUNT(*) AS cnt FROM {table} WHERE {scope}{extra}", params
                ).fetchone()
                return int(row["cnt"])

            apis = count("apis")
            test_items = count("test_items")
            scenarios = count("scenarios")
            covered = int(
                conn.execute(
                    "SELECT COUNT(DISTINCT ti.api_id) AS cnt FROM test_items ti "
                    f"WHERE {item_scope} AND ti.api_id IS NOT NULL AND EXISTS ("
                    "SELECT 1 FROM apis a WHERE a.id = ti.api_id AND " + api_exists_scope + ")",
                    params,
                ).fetchone()["cnt"]
            )
            # 别名不能用 kind / status：runs.status 是输入列，GROUP BY 会优先按它分组、把同一类型的
            # 各结论并成一行并任取一行 status——分组键写完整表达式（entry_kind / entry_status 无撞名）。
            verdict_rows = conn.execute(
                "SELECT json_extract(rr.result_json, '$.kind') AS entry_kind, "
                "json_extract(rr.result_json, '$.status') AS entry_status, COUNT(*) AS cnt "
                "FROM run_results rr JOIN runs r ON r.id = rr.run_id "
                "AND r.tenant_id = rr.tenant_id AND r.project_id = rr.project_id "
                f"WHERE {run_scope} AND r.status NOT IN ('queued', 'running') "
                "GROUP BY json_extract(rr.result_json, '$.kind'), json_extract(rr.result_json, '$.status')",
                params,
            ).fetchall()
            legacy_rows = conn.execute(
                "SELECT results_json FROM runs "
                f"WHERE {scope} AND status NOT IN ('queued', 'running') "
                "AND results_json IS NOT NULL AND results_json != '[]'",
                params,
            ).fetchall()
        item_run: dict[str, int] = {"passed": 0, "failed": 0, "error": 0}
        scenario_run: dict[str, int] = {"passed": 0, "failed": 0, "error": 0}

        def _tally(kind: Any, status: Any, count: int) -> None:
            if status not in ("passed", "failed", "error"):
                return
            bucket = item_run if kind == "item" else scenario_run if kind == "scenario" else None
            if bucket is not None:
                bucket[status] += count

        for row in verdict_rows:
            _tally(row["entry_kind"], row["entry_status"], int(row["cnt"] or 0))
        for row in legacy_rows:
            raw = _loads(str(row["results_json"] or ""), [])
            if not isinstance(raw, list):
                continue
            for entry in raw:
                if isinstance(entry, dict):
                    _tally(entry.get("kind"), entry.get("status"), 1)
        for verdicts in (item_run, scenario_run):
            verdicts["executed"] = verdicts["passed"] + verdicts["failed"] + verdicts["error"]
        return {
            "apis": apis,
            "apisCovered": covered,
            "testItems": test_items,
            "scenarios": scenarios,
            "itemRun": item_run,
            "scenarioRun": scenario_run,
        }

    def clone_from_version(
        self,
        tenant_id: str,
        project_id: str,
        *,
        from_version_id: str,
        to_version_id: str,
        actor: str,
    ) -> dict[str, Any]:
        if not from_version_id:
            raise StoreError("invalid_input", "缺少源版本 fromVersionId。")
        if from_version_id == to_version_id:
            raise StoreError("invalid_input", "源版本不能是当前版本。")
        now = _utc_now()
        with self._session() as conn:
            for table in ("apis", "test_items", "scenarios", "api_data_models"):
                row = conn.execute(
                    f"""
                    SELECT COUNT(*) AS cnt FROM {table}
                    WHERE tenant_id = ? AND project_id = ? AND project_version_id = ?
                    """,
                    (tenant_id, project_id, to_version_id),
                ).fetchone()
                if int(row["cnt"]):
                    raise StoreError(
                        "version_not_empty",
                        "当前版本已有接口 / 接口用例 / 场景用例 / 数据模型，不能再从其它版本复制。",
                    )
            source = (tenant_id, project_id, from_version_id)
            api_rows = conn.execute(
                "SELECT * FROM apis WHERE tenant_id = ? AND project_id = ? AND project_version_id = ? ORDER BY rowid",
                source,
            ).fetchall()
            item_rows = conn.execute(
                "SELECT * FROM test_items WHERE tenant_id = ? AND project_id = ? AND project_version_id = ? ORDER BY rowid",
                source,
            ).fetchall()
            scenario_rows = conn.execute(
                "SELECT * FROM scenarios WHERE tenant_id = ? AND project_id = ? AND project_version_id = ? ORDER BY rowid",
                source,
            ).fetchall()
            module_rows = conn.execute(
                "SELECT name FROM api_modules WHERE tenant_id = ? AND project_id = ? "
                "AND project_version_id = ? ORDER BY rowid",
                source,
            ).fetchall()
            model_rows = conn.execute(
                "SELECT id, name, description, fields_json FROM api_data_models "
                "WHERE tenant_id = ? AND project_id = ? AND project_version_id = ? ORDER BY rowid",
                source,
            ).fetchall()
            # 模型先插并留旧 id → 新 id 映射：接口字段行的 modelId 引用要换到新版本的同名模型。
            model_id_map: dict[str, str] = {}
            for row in model_rows:
                new_model_id = _new_id("mdl")
                conn.execute(
                    """
                    INSERT INTO api_data_models (id, tenant_id, project_id, project_version_id,
                        name, description, fields_json, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        new_model_id,
                        tenant_id,
                        project_id,
                        to_version_id,
                        str(row["name"]),
                        str(row["description"] or ""),
                        str(row["fields_json"] or "[]"),
                        now,
                        now,
                    ),
                )
                model_id_map[str(row["id"])] = new_model_id
            # Content is carried over as is; ids (and the API / scenario codes) are new. A copy is
            # a standalone test item: the test-case link is dropped (the case lives in its own
            # plugin and version, and two items of the same project may not link the same case).
            api_map: dict[str, str] = {}
            for row in api_rows:
                values = self._api_values_from_row(row)
                # 字段行引用换到新版本的模型；映射里查不到（脏引用）就置空，绝不让克隆版带悬空 id。
                values["body_fields"] = [
                    {**field, "modelId": model_id_map.get(str(field.get("modelId") or ""), "")}
                    if isinstance(field, dict) and field.get("modelId")
                    else field
                    for field in values["body_fields"]
                ]
                api_map[str(row["id"])] = self._insert_api(
                    conn,
                    tenant_id,
                    project_id,
                    to_version_id,
                    values,
                    source=str(row["source"]),
                    now=now,
                )["id"]
            for row in module_rows:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO api_modules (id, tenant_id, project_id,
                        project_version_id, name, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (_new_id("mod"), tenant_id, project_id, to_version_id, str(row["name"]), now, now),
                )
            item_map: dict[str, str] = {}
            for row in item_rows:
                clone = self._insert_test_item(
                    conn,
                    tenant_id,
                    project_id,
                    to_version_id,
                    name=str(row["name"]),
                    api_id=api_map.get(str(row["api_id"])) if row["api_id"] else None,
                    request=_loads(row["request_json"], {}),
                    assertions=_loads(row["assertions_json"], []),
                    extracts=_loads(row["extracts_json"], []),
                    test_case=None,
                    created_by=actor,
                    now=now,
                )
                item_map[str(row["id"])] = str(clone["id"])
            for row in scenario_rows:
                # 克隆按步骤表复制（含 wait 步骤与启停状态），itemId 经 item_map 换到新版本；
                # 旧库没有 steps_json 时退回 item_ids 重建。
                source_steps = [step for step in _loads(row["steps_json"], []) if isinstance(step, dict)]
                if not source_steps:
                    source_steps = [
                        {"id": f"st-{index}", "type": "case", "enabled": True, "itemId": str(item)}
                        for index, item in enumerate(_loads(row["item_ids_json"], []))
                    ]
                cloned_steps = []
                for step in source_steps:
                    clone_step = dict(step)
                    if step.get("type") == "case":
                        mapped = item_map.get(str(step.get("itemId") or ""))
                        if mapped is not None:
                            clone_step["itemId"] = mapped
                        elif not step.get("request"):
                            continue  # 纯引用且源用例没能克隆：跳过
                        # 带副本的步骤原样保留（itemId 成为失效引用，执行以副本为准，WHTEST-1982）
                    elif step.get("type") == "api":
                        # api 步骤同样换绑到新版本的接口（WHTEST-1958）：apiId 留着源版本的
                        # id 会成为悬空引用，执行照旧但换版本编辑 / 同步必挂。
                        mapped = api_map.get(str(step.get("apiId") or ""))
                        if mapped is not None:
                            clone_step["apiId"] = mapped
                        # 源接口已删 / 未克隆：步骤自带请求副本，原样保留（WHTEST-1982）
                    cloned_steps.append(clone_step)
                self._insert_scenario(
                    conn,
                    tenant_id,
                    project_id,
                    to_version_id,
                    name=str(row["name"]),
                    description=str(row["description"]),
                    item_ids=_scenario_item_ids(cloned_steps),
                    steps=cloned_steps,
                    failure_strategy=str(row["failure_strategy"] or "continue")
                    if "failure_strategy" in row.keys()
                    else "continue",
                    # A copy is a standalone scenario: the case lives in its own plugin/version.
                    test_case=None,
                    now=now,
                    dataset=_loads(row["dataset_json"], None)
                    if "dataset_json" in row.keys()
                    else None,
                )
        return {
            "apis": len(api_rows),
            "tests": len(item_rows),
            "scenarios": len(scenario_rows),
            "models": len(model_rows),
        }
