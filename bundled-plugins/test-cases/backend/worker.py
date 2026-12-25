"""T1 JSON-RPC 2.0 stdio worker for the WHartTest Test Cases plugin, built on the backend SDK.

The SDK owns the protocol loop (`PluginWorker`), host-context parsing (`HostContext`) and the
notification queue; this module keeps the plugin's action handlers, prompt helpers, exports and
SQLite store. Business failures are returned in the result as {ok: false, code, message}; an
unknown action raises so the protocol loop answers -32601.
"""

from __future__ import annotations

import json
import math
import sys
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, ClassVar

from wharttest_plugin_sdk import (
    DEFAULT_AI_CONCURRENCY,
    ActionContext,
    HostContext,
    NotificationQueue,
    PluginWorker,
)

from ai_prompts import (
    GENERATION_BATCH_SIZE,
    build_generate_prompt,
    build_improve_prompt,
    norm_case_type,
    normalize_improve_value,
    validate_improve_value,
)
from exports import build_cases_xlsx
from imports import build_import_template, parse_import_file, preview_of
from store import (
    DEFAULT_LINKED_CASES_PER_REQUIREMENT,
    DEFAULT_PAGE_SIZE,
    IMPROVABLE_CASE_FIELDS,
    MAX_ACK_REQUIREMENT_CHANGES,
    MAX_LINKED_CASES_PER_REQUIREMENT,
    MAX_MODULE,
    MAX_PAGE_SIZE,
    MAX_REF_CHANGE_REASON,
    MAX_REF_CODE,
    MAX_REF_DOC_NAME,
    MAX_REF_TITLE,
    MAX_REQUIREMENT_CHANGE_NOTIFY,
    StoreError,
    TestCasesStore,
    _clean_steps,
    canonical_module_path,
    norm_title,
    ref_snapshot_text,
)

PLUGIN_ID = "com.wharttest.test-cases"
PLUGIN_VERSION = "0.1.0"
# The host reads a stdout line of at most 1 MiB and kills the worker on anything larger.
MAX_RESULT_BYTES = 900_000
_VERSION_REQUIRED_MESSAGE = "请先在顶栏选择或创建项目版本"
_JOB_NOT_FOUND_MESSAGE = "生成任务不存在或已失效。"
# Directories are created by people in the page's sidebar tree; a model only binds cases to the
# ones that are already there, so a case tool never writes a module that is not there yet.
_MODULE_NOT_FOUND_MESSAGE = (
    "module 指向的目录不存在，用例工具不能新建目录。留空则取需求所属模块；"
    "要放进别的目录，请先在测试用例页面左侧树里新建。"
)
# Prompt inputs are reference snapshots, so oversized values are clipped, not rejected.
_MAX_REQUIREMENT_DESCRIPTION = 4000
_MAX_REQUIREMENT_MODULE = 100
_MAX_REQUIREMENT_PRIORITY = 8
# Original document excerpt resolved by the Requirements plugin (requirements.source_text@1);
# the prompt builder sanitizes it and shares the prompt budget, this is only the storage clip.
_MAX_REQUIREMENT_SOURCE = 3000
_MAX_REQUIREMENT_SOURCE_TITLE = 200
# Why a requirement changed (sync of changed requirements): clipped reference text, the prompt
# builder strips controls and budgets it.
_MAX_REQUIREMENT_CHANGE_REASON = 300
# One tool listing answers at most this many cases; the model pages like a person would.
TOOL_PAGE_SIZE = 50
# Requirement-usage hints for the AI picker: bounded ids per call and a short, clipped title list
# (the picker asks once per loaded page; the response must stay far below the 1 MiB frame limit).
_MAX_USAGE_IDS = 200
_USAGE_TITLES_PER_REQUIREMENT = 10
_USAGE_TITLE_CHARS = 80
# The header requirement filter is multi-select over the loaded picker rows (the picker itself caps
# at 300 loaded requirements); bound the OR clause of the list query to the same order of magnitude.
_MAX_FILTER_REQUIREMENT_IDS = 300
# One batch case count (`status/counts`) covers at most this many projects: the list goes into a
# SQL IN clause, and the host chunks its requests at the same bound (project_stats.BATCH_PROJECTS).
MAX_COUNT_PROJECTS = 200

READ_ACTIONS = frozenset(
    {
        "status",
        "status/counts",
        "overview/metric",
        "cases/list",
        "cases/list-by-requirements",
        "cases/get",
        "cases/requirement-usage",
        "cases/tool-list",
        "cases/tool-get",
        "ai/prepare-generate",
        "ai/prepare-improve",
        "ai/improve-begin",
        "ai/improve-suggest",
        "ai/improve-finish",
        "ai/improve-get",
        "ai/improve-save",
        "ai/job-create",
        "ai/job-get",
        "ai/job-resume",
        "ai/job-interrupt",
        "ai/job-heartbeat",
        "ai/job-cancel",
        "ai/job-batch",
        "ai/job-discard",
        "exports/cases",
        "imports/template",
        "imports/preview",
    }
)
WRITE_ACTIONS = frozenset(
    {
        "cases/create",
        "cases/update",
        "cases/delete",
        "cases/delete-batch",
        "cases/review",
        "cases/review-batch",
        "cases/apply-improve",
        "modules/create",
        "modules/rename",
        "modules/delete",
        "library/clone-from-version",
        "imports/apply",
        "cases/notify-requirement-change",
        "cases/ack-requirement-changes",
        "cases/tool-create",
        "cases/tool-update",
        "cases/tool-delete",
    }
)
# Writes that address their target by id instead of landing in a project version: the change
# notification marks the cases that link a requirement, in every version that links it; the tool
# writes take their version from the generation job pinned in `_host.aiJob` (or the payload).
_VERSIONLESS_WRITES = frozenset(
    {
        "cases/notify-requirement-change",
        "cases/tool-create",
        "cases/tool-update",
        "cases/tool-delete",
        # 模块目录：重命名作用于项目全部版本、删除按 allVersions 声明范围（或带 projectVersionId）。
        "modules/rename",
        "modules/delete",
    }
)


def _str(value: Any) -> str:
    if value is None:
        return ""
    return value.strip() if isinstance(value, str) else str(value).strip()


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


def _host_project_ids(host: HostContext) -> list[str] | None:
    """The host-injected ``_host.projectIds`` (trimmed, de-duplicated); ``None`` when the key is absent.

    The list is the host's authorized answer (every project in it passed the project-level plugin
    access check there), so an empty list means "no project" and never falls back to the context
    project — that one may be exactly the project that was not authorized.
    """
    if not host.has_host:
        return None
    raw = host.raw.get("projectIds")
    if not isinstance(raw, list):
        return None
    project_ids: list[str] = []
    for item in raw:
        text = _str(item)
        if text and text not in project_ids:
            project_ids.append(text)
    return project_ids


def _to_int(value: Any, default: int, *, low: int, high: int) -> int:
    try:
        number = int(value) if value is not None and value != "" else default
    except (TypeError, ValueError):
        number = default
    return max(low, min(high, number))


def _encoded_size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def _chat_metadata(
    language: str, codes: list[str], prompt_pack: dict[str, Any]
) -> dict[str, str]:
    """Chat title / recorded user message for one generation call (zh / en, same as the page)."""
    if language == "en":
        title = "Test case generation"
        user_label, system_label = "[User prompt]", "[System prompt]"
    else:
        title = "用例生成"
        user_label, system_label = "【用户提示词】", "【系统提示词】"
    shown = [code for code in codes if code]
    head = "、".join(shown[:3]) if language != "en" else ", ".join(shown[:3])
    if len(shown) > 3:
        head = f"{head} +{len(shown) - 3}"
    chat_title = f"{title} · {head}" if head else title
    parts: list[str] = []
    prompt = str(prompt_pack.get("prompt") or "")
    system_prompt = str(prompt_pack.get("systemPrompt") or "")
    if prompt:
        parts.append(f"{user_label}\n{prompt}")
    if system_prompt:
        parts.append(f"{system_label}\n{system_prompt}")
    return {"chatTitle": chat_title[:80], "userMessage": "\n\n".join(parts)}


# Keys of a full case item that carry bulk; a thinned ("slim") row keeps the identity and counts.
_HEAVY_CASE_KEYS = frozenset(
    {"history", "preconditions", "steps", "remark", "requirements", "requirementIds"}
)


def _slim_case(row: Any) -> Any:
    if not isinstance(row, dict):
        return row
    slim = {key: value for key, value in row.items() if key not in _HEAVY_CASE_KEYS}
    slim.setdefault("requirementCount", len(row.get("requirementIds") or []))
    return slim


def _fit_response(result: dict[str, Any]) -> dict[str, Any]:
    """Hard budget for one response: the host kills the worker on a frame above 1 MiB.

    Producers budget their own payload (exports); whatever still overflows is degraded here
    instead of failing. Detail is dropped from the end and the response says so with a flag, so
    the page can tell the user to narrow the request.
    """
    if _encoded_size(result) <= MAX_RESULT_BYTES:
        return result

    tree = result.get("tree")
    if isinstance(tree, dict):
        # The navigation tree is an index, the rows are the payload: thin the tree first so a
        # big page never loses rows (and with them the cases they stand for) to its bulk.
        result = _fit_tree(result)
        if _encoded_size(result) <= MAX_RESULT_BYTES:
            return result

    def fits(candidate: dict[str, Any]) -> bool:
        return _encoded_size(candidate) <= MAX_RESULT_BYTES

    item = result.get("item")
    if isinstance(item, dict):
        history = item.get("history")
        if isinstance(history, list) and history:
            # Case detail: the newest history entries are the useful ones, drop the oldest half.
            kept = list(history)
            while kept:
                trimmed = {**result, "item": {**item, "history": kept, "historyTruncated": True}}
                if fits(trimmed):
                    return trimmed
                del kept[: max(1, len(kept) // 2)]
            result = {**result, "item": {**item, "history": [], "historyTruncated": True}}
            if fits(result):
                return result

    job = result.get("job")
    if isinstance(job, dict):

        def job_candidate(updated: dict[str, Any]) -> dict[str, Any]:
            return {**result, "job": {**updated, "truncated": True}}

        # Job view: generated drafts are the bulk, then the requirement list and the batch list.
        # Progress counters still describe the whole job (they come from the stored batches).
        rows = job.get("items")
        if isinstance(rows, list) and rows:
            kept = list(rows)
            while kept:
                candidate = job_candidate({**job, "items": kept})
                if fits(candidate):
                    return candidate
                del kept[len(kept) // 2 :]
            job = {**job, "items": []}
            result = job_candidate(job)
            if fits(result):
                return result
        if job.get("requirements"):
            job = {**job, "requirements": []}
            result = job_candidate(job)
            if fits(result):
                return result
        batches = job.get("batches")
        if isinstance(batches, list) and batches:
            kept = list(batches)
            while kept:
                candidate = job_candidate({**job, "batches": kept})
                if fits(candidate):
                    return candidate
                del kept[len(kept) // 2 :]
            result = job_candidate({**job, "batches": []})
            if fits(result):
                return result

    for key in ("items", "created"):
        rows = result.get(key)
        if not isinstance(rows, list) or not rows:
            continue
        base = result
        if key == "created":
            # Every created row has to stay reported (it is already persisted): thin them first.
            base = {**result, key: [_slim_case(row) for row in rows], "slim": True}
            if fits(base):
                return base
        kept = list(base[key])
        while kept:
            trimmed = {**base, key: kept, "truncated": True, "returned": len(kept)}
            if key == "created":
                trimmed["createdCount"] = len(rows)
            if fits(trimmed):
                return trimmed
            del kept[len(kept) // 2 :]  # a single leftover row is dropped too (kept[0:])

    return {
        "ok": False,
        "code": "response_too_large",
        "message": "结果数据量过大，请缩小筛选范围或分页后再试。",
    }


def _fit_tree(result: dict[str, Any]) -> dict[str, Any]:
    """Halve the requirement index until the response fits the frame budget.

    The requirement nodes always stay in their original order; the tree reports
    `truncated: true` once a node was actually dropped this way.
    """
    tree = result["tree"]
    requirements = [dict(node) for node in tree.get("requirements") or []]
    thinned = False
    while True:
        candidate = {
            **result,
            "tree": {
                **tree,
                "requirements": requirements,
                "truncated": bool(tree.get("truncated")) or thinned,
            },
        }
        if _encoded_size(candidate) <= MAX_RESULT_BYTES:
            return candidate
        if not requirements:
            return candidate
        requirements = requirements[: len(requirements) // 2]
        thinned = True


@dataclass(frozen=True)
class _Scope:
    tenant_id: str
    project_id: str
    actor: str
    # Current project version chosen in the page; mandatory for writes.
    version_id: str
    # Version the read is narrowed to (None = all versions of the project).
    read_version_id: str | None
    lang: str
    # 操作人 userId（_host.userId）：只进通知事件的 actorId，展示名仍在 actor。
    host: HostContext
    actor_id: str = ""


@dataclass(frozen=True)
class _CaseFilters:
    keyword: str
    module: str
    priority: str
    status: str
    requirement_id: str
    origin: str
    requirement_ids: tuple[str, ...] = ()
    # 页面优先级 / 状态筛选是多选：任一命中（IN）。单值字段保留给旧调用方，两者取并集。
    priorities: tuple[str, ...] = ()
    statuses: tuple[str, ...] = ()
    # 模块目录树选中：目录子树（含自己）或「未分类」（module 为空）的用例。
    module_subtree: str = ""
    unclassified: bool = False
    # 需求树选中的功能模块名：与 requirementIds 同给时按「关联该模块需求 OR module 字段等于
    # 该名」过滤（WHTEST-2254），让只选了模块没关联需求的用例也归到需求模块节点下。
    requirement_module: str = ""
    # 只看未关联任何需求的用例（WHTEST-2398）：互操作消费方的「未关联需求」兜底组走专项查询，
    # 不能靠编号顺序翻页兜底。与 requirementId / requirementIds 语义互斥，解析即拒绝。
    requirement_unlinked: bool = False


def _filter_requirement_ids(raw: Any) -> tuple[str, ...]:
    """`requirementIds` of the list / export filters: array or comma-separated, deduped, bounded.

    The GET query string carries it as one comma-separated value (the bridge only serializes
    scalars); kept as a tuple so the frozen filters dataclass stays hashable.
    """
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
    if len(req_ids) > _MAX_FILTER_REQUIREMENT_IDS:
        raise StoreError(
            "invalid_input", f"一次最多按 {_MAX_FILTER_REQUIREMENT_IDS} 条需求筛选。"
        )
    return tuple(req_ids)


def _filter_enum_multi(raw: Any, field: str) -> tuple[str, ...]:
    """`priorities` / `statuses`: array or comma-separated, trimmed and deduped.

    Values are checked against the enum in the store (single validation point), so an unknown
    value fails with the same `filter.*` message as the single-value form. Kept as a tuple so the
    frozen filters dataclass stays hashable.
    """
    values = raw if isinstance(raw, list) else str(raw or "").split(",")
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            raise StoreError("invalid_input", f"{field} 的取值必须是字符串。")
        text = value.strip()
        if not text or text in seen:
            continue
        seen.add(text)
        out.append(text)
    return tuple(out)


def _case_filters(payload: dict[str, Any]) -> _CaseFilters:
    filters = _CaseFilters(
        keyword=_str(payload.get("keyword")),
        module=_str(payload.get("module")),
        priority=_str(payload.get("priority")),
        status=_str(payload.get("status")),
        requirement_id=_str(payload.get("requirementId")),
        origin=_str(payload.get("origin")),
        requirement_ids=_filter_requirement_ids(payload.get("requirementIds")),
        priorities=_filter_enum_multi(payload.get("priorities"), "priorities"),
        statuses=_filter_enum_multi(payload.get("statuses"), "statuses"),
        module_subtree=_str(payload.get("moduleSubtree")),
        unclassified=_to_bool(payload.get("unclassified")),
        requirement_module=_str(payload.get("requirementModule")),
        requirement_unlinked=_to_bool(payload.get("requirementUnlinked")),
    )
    if filters.requirement_unlinked and (filters.requirement_id or filters.requirement_ids):
        # 「未关联需求」与「按需求 ID 筛选」的组合恒为空集，按输入错误拒绝而不是静默回空。
        raise StoreError("invalid_input", "「未关联需求」筛选不能与按需求 ID 筛选同时使用。")
    return filters


_Handler = Callable[[Any, dict[str, Any], _Scope], dict[str, Any]]


class TestCasesRuntime:
    """Action dispatcher binding parsers, AI prompt helpers, exports and the SQLite store."""

    def __init__(
        self,
        store: TestCasesStore | None = None,
        *,
        notifications: NotificationQueue | None = None,
    ) -> None:
        self.store = store or TestCasesStore()
        self._notifications = (
            notifications if notifications is not None else NotificationQueue()
        )

    @property
    def notifications(self) -> NotificationQueue:
        return self._notifications

    @staticmethod
    def _scope_identity(payload: dict[str, Any], host: HostContext) -> tuple[str, str, str, str]:
        actor_id = host.user_id
        if host.has_host:
            actor = host.actor_name or "admin"
        else:
            # Direct invocation (e.g., AgentScope aiTools or unit test)
            actor = str(payload.get("actor") or "agent").strip() or "agent"
            actor_id = ""
        return host.tenant_id, host.project_id, actor, actor_id

    @staticmethod
    def _extract_scope(payload: dict[str, Any], default_tenant: str) -> tuple[str, str, str, str]:
        host = HostContext.from_payload(payload, default_tenant=default_tenant)
        return TestCasesRuntime._scope_identity(payload, host)

    def handle_invoke(
        self,
        action: str,
        payload: dict[str, Any],
        *,
        tenant: str = "t-1",
        host: HostContext | None = None,
    ) -> dict[str, Any]:
        norm = action.strip().strip("/").lower()
        host_context = (
            host if host is not None else HostContext.from_payload(payload, default_tenant=tenant)
        )
        try:
            result = self._dispatch(norm, payload, host_context)
        except StoreError as exc:
            return {"ok": False, "code": exc.code, "message": exc.message}
        # Last line of defence for the host's 1 MiB frame limit: degrade rather than die.
        return _fit_response(result)

    def _dispatch(self, norm: str, payload: dict[str, Any], host: HostContext) -> dict[str, Any]:
        tenant_id, project_id, actor, actor_id = self._scope_identity(payload, host)
        all_versions = _to_bool(payload.get("allVersions"))
        version_id = _str(payload.get("projectVersionId"))

        def scope(read_version_id: str | None) -> _Scope:
            return _Scope(
                tenant_id=tenant_id,
                project_id=project_id,
                actor=actor,
                version_id=version_id,
                read_version_id=read_version_id,
                lang="en" if _str(payload.get("language")).lower() == "en" else "zh",
                host=host,
                actor_id=actor_id,
            )

        # `status` doubles as the liveness probe: without a project it reports empty counts.
        if norm == "status":
            read_version_id = None if all_versions else (version_id or None)
            counts = (
                self.store.get_status(tenant_id, project_id, project_version_id=read_version_id)
                if project_id
                else {
                    "hasVersion": False,
                    "versionScope": "all",
                    "counts": {"cases": 0},
                    "casesByStatus": {"pending": 0, "approved": 0, "rejected": 0},
                    "casesByPriority": {"P0": 0, "P1": 0, "P2": 0},
                }
            )
            return {
                "ok": True,
                "pluginId": PLUGIN_ID,
                "version": PLUGIN_VERSION,
                "projectId": project_id,
                **counts,
            }
        # Server-driven runner recovery: unfinished jobs of one tenant (or all tenants when the
        # control plane asks for the startup sweep). Internal action: not in the manifest's
        # actionPermissions, so an HTTP caller needs plugin.manage.
        if norm == "ai/job-list-pending":
            return {
                "ok": True,
                "jobs": self.store.list_pending_generation_jobs(
                    tenant_id=None if _to_bool(payload.get("allTenants")) else tenant_id
                ),
            }

        if not project_id:
            return {"ok": False, "code": "project_required", "message": "缺少有效的项目上下文。"}
        # Batch companion of `status` for the host project list (WHTEST-2504): all project versions,
        # one aggregate query. The project list is the host-injected `_host.projectIds` — every
        # project in it already passed the project-level plugin access check on the host side. A
        # direct page call has no list and answers for the context project only.
        if norm == "status/counts":
            project_ids = _host_project_ids(host)
            if project_ids is None:
                project_ids = [project_id]
            if len(project_ids) > MAX_COUNT_PROJECTS:
                raise StoreError("too_many_projects", f"一次最多统计 {MAX_COUNT_PROJECTS} 个项目。")
            return {
                "ok": True,
                "pluginId": PLUGIN_ID,
                "version": PLUGIN_VERSION,
                "counts": self.store.case_counts(tenant_id, project_ids),
            }
        if norm == "ai/job-state":
            if not version_id:
                return {"ok": False, "code": "version_required", "message": _VERSION_REQUIRED_MESSAGE}
            return self._ai_job_state(payload, scope(None))
        if norm == "ai/job-mark-applied":
            if not version_id:
                return {"ok": False, "code": "version_required", "message": _VERSION_REQUIRED_MESSAGE}
            return self._ai_job_mark_applied(payload, scope(None))
        handler = self._HANDLERS.get(norm)
        if handler is None:
            raise ValueError(f"Unknown action: {norm}")
        if norm in WRITE_ACTIONS and norm not in _VERSIONLESS_WRITES and not version_id:
            return {"ok": False, "code": "version_required", "message": _VERSION_REQUIRED_MESSAGE}
        # Reads: a projectVersionId narrows to that version unless allVersions=true is explicit.
        return handler(self, payload, scope(None if all_versions else (version_id or None)))

    # ---------- reads ----------

    def _overview_metric(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        """项目概览的指标数据（manifest ``overview.metrics`` 声明的每条指标一个分支）。

        未声明的 id 一律 ``metric_not_found``——宿主按 404 呈现，不会把错误形状透传给图表卡。
        """
        metric = str(payload.get("metric") or "")
        builder = _OVERVIEW_METRICS.get(metric)
        if builder is None:
            return {"ok": False, "code": "metric_not_found", "message": f"Unknown overview metric: {metric}"}
        counts = self.store.quality_metrics(
            scope.tenant_id, scope.project_id, project_version_id=scope.read_version_id
        )
        version_counts = self.store.case_version_counts(scope.tenant_id, scope.project_id)
        return {"ok": True, **builder(counts, version_counts, payload)}

    def _cases_list(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        page, page_size = _page_args(payload)
        filters = _case_filters(payload)
        return {
            "ok": True,
            **self.store.list_cases(
                scope.tenant_id,
                scope.project_id,
                project_version_id=scope.read_version_id,
                keyword=filters.keyword,
                module=filters.module,
                priority=filters.priority,
                status=filters.status,
                requirement_id=filters.requirement_id,
                requirement_ids=list(filters.requirement_ids),
                priorities=list(filters.priorities),
                statuses=list(filters.statuses),
                origin=filters.origin,
                page=page,
                page_size=page_size,
                sort_by=_str(payload.get("sortBy")),
                sort_dir=_str(payload.get("sortDir")),
                # The page's document → module → requirement index; other consumers keep the
                # lean response.
                with_tree=_to_bool(payload.get("withTree")),
                # The page's stat chips (scope-wide review counts); same lean-response rule.
                with_stats=_to_bool(payload.get("withStats")),
                # The page's module directory tree (per-path counts + unclassified bucket).
                with_module_tree=_to_bool(payload.get("withModuleTree")),
                module_subtree=filters.module_subtree,
                unclassified=filters.unclassified,
                requirement_module=filters.requirement_module,
                requirement_unlinked=filters.requirement_unlinked,
                lang=scope.lang,
            ),
        }

    def _cases_list_by_requirements(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        # Batch lookup for another plugin's requirement list ("which cases link to this
        # requirement?"): one call per page instead of one per row. The store validates the ids
        # and clamps the limit (single validation point); the version scope follows the caller's
        # optional projectVersionId like every other read.
        return {
            "ok": True,
            **self.store.list_cases_by_requirements(
                scope.tenant_id,
                scope.project_id,
                payload.get("requirementIds"),
                project_version_id=scope.read_version_id,
                limit_per_requirement=_to_int(
                    payload.get("limitPerRequirement"),
                    DEFAULT_LINKED_CASES_PER_REQUIREMENT,
                    low=1,
                    high=MAX_LINKED_CASES_PER_REQUIREMENT,
                ),
                lang=scope.lang,
            ),
        }

    def _cases_get(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        case_id = _str(payload.get("id") or payload.get("caseId"))
        if not case_id:
            raise StoreError("invalid_input", "缺少用例 ID。")
        return {"ok": True, "item": self.store.get_case(scope.tenant_id, scope.project_id, case_id)}

    def _cases_requirement_usage(
        self, payload: dict[str, Any], scope: _Scope
    ) -> dict[str, Any]:
        """Existing case count per linked requirement of one version (AI picker hint).

        Always the explicit project version: the hint answers "what will this generation collide
        with", so the all-versions view must not widen the counts.
        """
        if not scope.version_id:
            raise StoreError("version_required", _VERSION_REQUIRED_MESSAGE)
        return {
            "ok": True,
            "items": self.store.case_usage_for_requirements(
                scope.tenant_id,
                scope.project_id,
                _usage_req_ids(payload),
                project_version_id=scope.version_id,
                titles_per_requirement=_USAGE_TITLES_PER_REQUIREMENT,
                title_max_chars=_USAGE_TITLE_CHARS,
            ),
        }

    def _requirements_snapshot(
        self, payload: dict[str, Any], field: str, *, max_items: int | None = None
    ) -> list[dict[str, Any]]:
        """The requirements the page picked from the Requirements Management plugin.

        Entries are snapshots ({id, code, title, description, priority, moduleName}) plus the
        optional source-document fields ({documentId, documentName, docVersionId, moduleId}) and
        its document excerpt ({sourceText, sourceTitle}): the page fetches the excerpt once per
        selection through `requirements.source_text@1`, so a job keeps its context across
        refreshes and page takeovers. The coordinates let the model browse related document
        sections through the declared read-only `aiTools`; documentName / moduleName also group the
        picker candidates as document -> module and land in the linked-requirement snapshot of
        every case written from the batch (the page's case tree groups by them). Only the id is
        validated here (1-128 chars, no control characters). `code` is clipped to the snapshot
        limit (MAX_REF_CODE): it goes into the prompt verbatim and the user message has no byte
        budget of its own; `description` / `sourceText` are clipped by the prompt builder's budget.
        Duplicates collapse onto their first occurrence. The selection count is not limited on the
        job path: it splits the selection into batches, each carrying one prompt's budget.
        """
        raw = payload.get("requirements")
        if not isinstance(raw, list) or not raw:
            raise StoreError("invalid_input", f"请先选择{field}。")
        if max_items is not None and len(raw) > max_items:
            raise StoreError(
                "too_many_requirements", f"一次最多选择 {max_items} 条需求。"
            )
        picked: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in raw:
            if not isinstance(item, dict):
                raise StoreError("invalid_input", "需求条目必须是对象。")
            req_id = _ref_id(item.get("id"))
            if req_id in seen:
                continue
            seen.add(req_id)
            picked.append(
                {
                    "id": req_id,
                    "code": str(item.get("code") or "").strip()[:MAX_REF_CODE],
                    "title": str(item.get("title") or "").strip()[:MAX_REF_TITLE],
                    "description": str(item.get("description") or "")[:_MAX_REQUIREMENT_DESCRIPTION],
                    "priority": str(item.get("priority") or "")[:_MAX_REQUIREMENT_PRIORITY],
                    "moduleName": str(item.get("moduleName") or "").strip()[
                        :_MAX_REQUIREMENT_MODULE
                    ],
                    # The source document behind the requirement: the AI picker groups candidates
                    # by it, and cases written from this batch carry it in their link snapshot.
                    "documentName": ref_snapshot_text(item.get("documentName"), MAX_REF_DOC_NAME),
                    "moduleId": _optional_ref_id(item.get("moduleId")),
                    "documentId": _optional_ref_id(item.get("documentId")),
                    "docVersionId": _optional_ref_id(item.get("docVersionId")),
                    "sourceText": str(item.get("sourceText") or "")[:_MAX_REQUIREMENT_SOURCE],
                    "sourceTitle": str(item.get("sourceTitle") or "").strip()[
                        :_MAX_REQUIREMENT_SOURCE_TITLE
                    ],
                    # Present when the user synced a requirement after the Requirements plugin
                    # reported it changed; the prompt quotes it as the change note.
                    "changeReason": str(item.get("changeReason") or "").strip()[
                        :_MAX_REQUIREMENT_CHANGE_REASON
                    ],
                }
            )
        return picked


    def _batch_requirements(
        self, payload: dict[str, Any], scope: _Scope
    ) -> list[dict[str, Any]]:
        """The requirements of the requested job batch (pages only send jobId/batchIndex)."""
        if not scope.version_id:
            raise StoreError("version_required", _VERSION_REQUIRED_MESSAGE)
        batch = self.store.generation_batch(
            tenant_id=scope.tenant_id,
            project_id=scope.project_id,
            project_version_id=scope.version_id,
            owner_id=scope.actor_id,
            job_id=_job_id(payload),
            batch_index=_batch_index(payload),
        )
        if batch is None:
            raise StoreError("job_not_found", _JOB_NOT_FOUND_MESSAGE)
        return batch["requirements"]

    def _ai_prepare_generate(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        """Prompt of one job batch; the model then creates the cases with its tools.

        Tool mode (docs/FRONTEND-PLUGIN-CONTRACT.md §8.4) has no text answer to parse: the stored
        requirement snapshots and their existing cases go into the prompt, and every case the
        model wants is written through `create_test_case`, which files it on this batch.
        """
        if not _str(payload.get("jobId")):
            raise StoreError("invalid_input", "生成任务缺少任务 ID。")
        requirements = self._batch_requirements(payload, scope)
        existing = self.store.case_summaries_for_requirements(
            scope.tenant_id,
            scope.project_id,
            [str(r["id"]) for r in requirements],
            project_version_id=scope.version_id,
        )
        # The prompt must fit the host's prompt budget for the active model; the builder falls
        # back to its design budget only without one.
        prompt_pack = build_generate_prompt(
            requirements=requirements,
            existing_cases=existing,
            language=scope.lang,
            max_chars=_ai_max_prompt_chars(scope),
            test_accounts=_ai_test_accounts(scope),
        )
        return {
            "ok": True,
            "requirements": [{"id": r["id"], "code": r["code"]} for r in requirements],
            **prompt_pack,
            # The host records every generation call in the AI conversation. Both the job turn
            # and any later chat turn use these labels, so the audit trail stays identical.
            **_chat_metadata(scope.lang, [str(r.get("code") or "") for r in requirements], prompt_pack),
        }

    def _notify_cases_generated(self, scope: _Scope, accepted: int, rejected: int) -> None:
        """「生成完毕」事件：一个生成任务落定时只报一条，旧直传路径每次解析报一条。"""
        try:
            self._notifications.emit(
                "cases.generated",
                # 每次生成都是一个新实例，instanceKey 用随机值而不是内容哈希，避免 24h
                # 幂等窗口把用户重试生成的同一份结果当成重复事件压掉。
                f"gen:{uuid.uuid4().hex[:12]}",
                project_id=scope.project_id,
                actor_id=scope.actor_id,
                target_name=f"{accepted} 条用例",
                facts={
                    "accepted": str(accepted),
                    "rejected": str(rejected),
                },
            )
        except Exception as exc:  # noqa: BLE001 - 通知只是旁路，失败不能影响动作返回
            print(
                f"[test-cases] notify cases.generated failed ({type(exc).__name__}): {exc}",
                file=sys.stderr,
                flush=True,
            )

    def _notify_job_settled(
        self, before: dict[str, Any] | None, after: dict[str, Any], scope: _Scope
    ) -> None:
        """One event per job: only when this write moved the job out of running."""
        if before is None or before.get("status") != "running":
            return
        if after.get("status") not in ("done", "partial"):
            return
        progress = after.get("progress") or {}
        accepted = int(progress.get("itemCount") or 0)
        # Nothing generated (every batch failed) is not a 「generation finished」 event, matching
        # the legacy path where a failed parse sends nothing.
        if accepted <= 0:
            return
        self._notify_cases_generated(scope, accepted, int(progress.get("rejectedCount") or 0))

    def _ai_prepare_improve(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        case = self.store.get_case(scope.tenant_id, scope.project_id, _case_id(payload))
        # The page enriches the case's linked requirement refs with the original-document excerpt
        # and document coordinates (`requirements.source_text@1`); without that payload (old page /
        # no linked requirements) fall back to the stored {id, code, title} snapshots.
        raw_requirements = payload.get("requirements")
        if isinstance(raw_requirements, list) and raw_requirements:
            requirements = self._requirements_snapshot(payload, field="关联需求")
        else:
            requirements = case["requirements"]
        return {
            "ok": True,
            "caseId": case["id"],
            **build_improve_prompt(
                case=case,
                requirements=requirements,
                language=scope.lang,
                max_chars=_ai_max_prompt_chars(scope),
            ),
        }

    def _ai_improve_begin(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        """Drop any leftover draft before a new improvement turn starts for this case."""
        case_id = _case_id(payload)
        self.store.get_case(scope.tenant_id, scope.project_id, case_id)
        self.store.clear_improve_draft(
            tenant_id=scope.tenant_id,
            project_id=scope.project_id,
            owner_id=scope.actor_id,
            case_id=case_id,
        )
        return {"ok": True, "caseId": case_id}

    def _ai_improve_suggest(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        """Record one field suggestion from the model's `suggest_case_improvement` tool call.

        The action is read-tier (`project.view`, like `ai/improve-save`): it only writes the
        caller's in-progress suggestion draft, never case data. Validation errors are returned
        as readable messages so the model can fix the arguments and retry in the same turn.
        """
        case_id = _case_id(payload)
        case = self.store.get_case(scope.tenant_id, scope.project_id, case_id)
        field = _str(payload.get("field")).lower()
        if field not in IMPROVABLE_CASE_FIELDS:
            raise StoreError(
                "invalid_input",
                f"不支持的优化字段：{field or '（空）'}；可选字段：{', '.join(IMPROVABLE_CASE_FIELDS)}。",
            )
        value, error = validate_improve_value(field, payload.get("value"))
        if error:
            raise StoreError("invalid_input", f"{field} 的 value 不合法：{error}。请修正后重试。")
        suggestions = self.store.upsert_improve_draft_suggestion(
            tenant_id=scope.tenant_id,
            project_id=scope.project_id,
            owner_id=scope.actor_id,
            case_id=case_id,
            project_version_id=_str(case.get("versionId")) or scope.version_id,
            field=field,
            reason=_str(payload.get("reason"))[:500],
            value=value,
        )
        return {
            "ok": True,
            "caseId": case_id,
            "field": field,
            "saved": True,
            "fields": [str(item.get("field")) for item in suggestions],
            "message": f"已记录 {field} 的优化建议；同一字段再次提交会覆盖上一条。",
        }

    def _ai_improve_finish(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        """Promote the recorded draft suggestions into the saved advice for this owner × case."""
        case_id = _case_id(payload)
        case = self.store.get_case(scope.tenant_id, scope.project_id, case_id)
        view = self.store.finish_improve_suggestions(
            tenant_id=scope.tenant_id,
            project_id=scope.project_id,
            owner_id=scope.actor_id,
            case_id=case_id,
            project_version_id=_str(case.get("versionId")) or scope.version_id,
            summary=_str(payload.get("summary"))[:1000],
        )
        return {
            "ok": True,
            "caseId": case_id,
            "suggestions": view["suggestions"],
            "summary": view["summary"],
            "warnings": view["warnings"],
        }

    def _ai_improve_get(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        # Suggestions are page-side state of one case, not case content: each owner reads only
        # their own row (a refresh restores the advice they were just looking at).
        item = self.store.get_improve_suggestions(
            scope.tenant_id, scope.project_id, scope.actor_id, _case_id(payload)
        )
        return {"ok": True, "item": item}

    def _ai_improve_save(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        # Same permission tier as ai/job-*: it writes the plugin's own SQLite, never case fields.
        case_id = _case_id(payload)
        case = self.store.get_case(scope.tenant_id, scope.project_id, case_id)
        suggestions = _improve_suggestions_input(payload.get("suggestions"))
        if not suggestions:
            # Nothing to remember; an empty save clears whatever was stored before.
            self.store.clear_improve_suggestions(
                tenant_id=scope.tenant_id,
                project_id=scope.project_id,
                owner_id=scope.actor_id,
                case_id=case_id,
            )
            return {"ok": True, "item": None}
        item = self.store.save_improve_suggestions(
            tenant_id=scope.tenant_id,
            project_id=scope.project_id,
            owner_id=scope.actor_id,
            case_id=case_id,
            project_version_id=_str(case.get("versionId")) or scope.version_id,
            suggestions=suggestions,
            summary=_str(payload.get("summary"))[:1000],
            warnings=_improve_warnings_input(payload.get("warnings")),
        )
        return {"ok": True, "item": item}

    # ---------- AI case tools (tool-driven generation / MCP-style callers) ----------

    def _ai_tool_job(self, scope: _Scope) -> dict[str, Any] | None:
        """The server-pinned `_host.aiJob` context of a tool call, or None outside a job.

        The model never supplies this member: the host injects the verified scope it pinned for
        the turn. A present but malformed `aiJob` fails closed instead of reading as "outside a
        job". The job must belong to the calling user, or it reads as "no such job".
        """
        if scope.host.ai_job_invalid:
            raise StoreError("invalid_input", "生成任务上下文无效。")
        ai_job = scope.host.ai_job
        if ai_job is None:
            return None
        batch = self.store.tool_job_batch(
            tenant_id=scope.tenant_id,
            project_id=scope.project_id,
            owner_id=scope.actor_id,
            job_id=ai_job.job_id,
            batch_index=ai_job.batch_index,
        )
        if batch is None:
            raise StoreError("job_not_found", _JOB_NOT_FOUND_MESSAGE)
        return {
            "owner_id": scope.actor_id,
            "job_id": ai_job.job_id,
            "batch_index": ai_job.batch_index,
            "driver_id": ai_job.driver_id or batch["driverId"],
            "version_id": batch["versionId"],
            "requirements": batch["requirements"],
        }

    @staticmethod
    def _tool_requirement(
        job: dict[str, Any] | None, payload: dict[str, Any]
    ) -> dict[str, Any] | None:
        """The requirement of one tool call: resolved inside the job's batch, fail-closed."""
        wanted_id = _str(payload.get("requirementId"))
        wanted_code = _str(payload.get("requirementCode"))
        if job is None:
            # Outside a job there is no batch snapshot to resolve a code against; the caller may
            # attach the requirement it resolved elsewhere (`requirementRef`) alongside the id,
            # so a new link does not have to store a bare id-only ref (WHTEST-1768).
            if wanted_code and not wanted_id:
                raise StoreError("invalid_input", "任务外请用 requirementId 指定需求。")
            if not wanted_id:
                return None
            ref = payload.get("requirementRef")
            if isinstance(ref, dict) and str(ref.get("id") or "").strip() == wanted_id:
                snapshot = {
                    key: str(value).strip()
                    for key, value in ref.items()
                    if key != "id" and isinstance(value, str) and value.strip()
                }
                snapshot["id"] = wanted_id
                return snapshot
            return {"id": wanted_id, "code": wanted_code, "title": ""}
        requirements = job["requirements"]
        for req in requirements:
            if wanted_id and str(req.get("id")) == wanted_id:
                return dict(req)
            if wanted_code and str(req.get("code")) == wanted_code:
                return dict(req)
        if wanted_id or wanted_code:
            raise StoreError("unknown_requirement", "该需求不在本次生成任务的批次里。")
        if len(requirements) == 1:
            return dict(requirements[0])
        raise StoreError("requirement_required", "请用 requirementCode 指定该用例对应的需求。")

    def _existing_module(
        self,
        raw: Any,
        scope: _Scope,
        version_id: str,
        requirement: dict[str, Any] | None,
        *,
        current: str = "",
    ) -> str:
        """The `module` of a case tool call outside a job.

        Empty answers the requirement's module (nothing when the case links none). A value is
        accepted only when it is the requirement's module, the case's own current module, or a
        directory that already exists: a model binds cases to directories, it never creates them.
        """
        module = _str(raw)
        if not module:
            return str((requirement or {}).get("moduleName") or "")[:MAX_MODULE]
        wanted = canonical_module_path(module)
        kept = {
            canonical_module_path((requirement or {}).get("moduleName")),
            canonical_module_path(current),
        }
        if wanted not in kept and not self.store.module_directory_exists(
            scope.tenant_id, scope.project_id, wanted, version_id=version_id
        ):
            raise StoreError("invalid_input", _MODULE_NOT_FOUND_MESSAGE)
        return module

    def _cases_tool_list(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        """Search the project's cases (scoped to the job's version inside a generation turn)."""
        job = self._ai_tool_job(scope)
        filters = _case_filters(payload)
        page, page_size = _page_args(payload)
        # Inside a generation turn the job's version always wins: an argument cannot widen the
        # model's view beyond the batch it is writing, even if the page/model passes one.
        version_id = (
            job["version_id"]
            if job is not None
            else (_str(payload.get("projectVersionId")) or scope.read_version_id)
        )
        result = self.store.list_cases(
            scope.tenant_id,
            scope.project_id,
            project_version_id=version_id,
            keyword=filters.keyword,
            module=filters.module,
            priority=filters.priority,
            status=filters.status,
            requirement_id=filters.requirement_id,
            requirement_ids=list(filters.requirement_ids),
            priorities=list(filters.priorities),
            statuses=list(filters.statuses),
            origin=filters.origin,
            page=page,
            page_size=min(page_size, TOOL_PAGE_SIZE),
            lang=scope.lang,
        )
        items = [
            {
                "id": row["id"],
                "code": row["code"],
                "title": row["title"],
                "module": row["module"],
                "priority": row["priority"],
                "status": row["status"],
                "stepsCount": row["stepsCount"],
                "requirements": [ref.get("code") for ref in row.get("requirements") or []],
            }
            for row in result["items"]
            if isinstance(row, dict)
        ]
        return {
            "ok": True,
            "items": items,
            "total": result["total"],
            "page": result["page"],
            "pageSize": result["pageSize"],
            "modules": result.get("modules") or [],
        }

    def _cases_tool_get(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        """One case by id or code, with its full steps (inside a job: only that job's version)."""
        job = self._ai_tool_job(scope)
        ref = _str(payload.get("caseId")) or _str(payload.get("caseCode"))
        if not ref:
            raise StoreError("invalid_input", "请提供 caseId 或 caseCode。")
        case = self.store.find_case(scope.tenant_id, scope.project_id, ref)
        if case is None or (job is not None and case.get("versionId") != job["version_id"]):
            raise StoreError("not_found", "用例不存在。")
        return {"ok": True, "case": case}

    def _cases_tool_create(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        """Create one case the model wrote (recorded on the job's batch when inside a job)."""
        job = self._ai_tool_job(scope)
        requirement = self._tool_requirement(job, payload)
        version_id = job["version_id"] if job else _str(payload.get("projectVersionId"))
        if not version_id:
            raise StoreError("version_required", _VERSION_REQUIRED_MESSAGE)
        # 用例的严格步骤校验（>50 步 / 超长步骤即报错），不是提示词预算用的宽容解析——
        # 后者会把 16 步以上静默截到 15 步还报成功（WHTEST-1771）。
        steps = _clean_steps(payload.get("steps"))
        if not steps:
            raise StoreError("invalid_input", "用例步骤不能为空。")
        tags: list[str] = []
        case_type = norm_case_type(payload.get("caseType"))
        if case_type:
            tags.append(case_type)
        # A model never creates directories (people do, in the page's sidebar tree). Inside a
        # job the case takes its requirement's module whatever `module` says; outside one,
        # `module` has to name a directory that is already there.
        module = (
            str(requirement.get("moduleName") or "")[:MAX_MODULE]
            if job is not None and requirement is not None
            else self._existing_module(payload.get("module"), scope, version_id, requirement)
        )
        data = {
            "title": payload.get("title"),
            "module": module,
            "priority": payload.get("priority"),
            "requirements": [requirement] if requirement else [],
            "preconditions": payload.get("preconditions") or "",
            "steps": steps,
            "tags": tags,
            "remark": payload.get("remark") or "",
        }
        return {
            "ok": True,
            **self.store.create_ai_case(
                tenant_id=scope.tenant_id,
                project_id=scope.project_id,
                project_version_id=version_id,
                data=data,
                actor=scope.actor,
                lang=scope.lang,
                job=job,
            ),
        }

    def _cases_tool_update(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        """Edit one case (inside a job: only cases of that job's version)."""
        job = self._ai_tool_job(scope)
        ref = _str(payload.get("caseId")) or _str(payload.get("caseCode"))
        if not ref:
            raise StoreError("invalid_input", "请提供 caseId 或 caseCode。")
        case = self.store.find_case(scope.tenant_id, scope.project_id, ref)
        if case is None or (job is not None and case.get("versionId") != job["version_id"]):
            raise StoreError("not_found", "用例不存在。")
        patch: dict[str, Any] = {}
        for key in ("title", "priority", "preconditions", "remark"):
            if key in payload and payload[key] is not None:
                patch[key] = payload[key]
        # The module follows the case's requirement: inside a job it stays what it is, and a
        # model never files a case into a directory that does not exist yet.
        if job is None and payload.get("module") is not None:
            patch["module"] = self._existing_module(
                payload["module"],
                scope,
                str(case.get("versionId") or ""),
                None,
                current=str(case.get("module") or ""),
            )
        if isinstance(payload.get("steps"), list):
            # 与 create 同一严格校验：超限报错而不是静默截断（WHTEST-1771）。
            steps = _clean_steps(payload["steps"])
            if not steps:
                # Same guard as the create tool: a case without steps is not a test case.
                raise StoreError("invalid_input", "用例步骤不能为空。")
            patch["steps"] = steps
        if _str(payload.get("requirementId")) or _str(payload.get("requirementCode")):
            requirement = self._tool_requirement(job, payload)
            if requirement is not None:
                wanted_id = str(requirement.get("id") or "")
                # Re-linking fills only what the stored snapshot lacks: the caller's snapshot can
                # be a bare id (out-of-job calls have no batch to resolve from), and replacing the
                # stored ref wholesale would silently wipe its code / title / change mark /
                # document coordinates (WHTEST-1768). A brand-new link takes the caller's
                # snapshot, minus the empty placeholders.
                stored: dict[str, Any] | None = None
                for ref in case.get("requirements") or []:
                    if str(ref.get("id") or "") == wanted_id:
                        stored = dict(ref)
                        break
                if stored is not None:
                    for key, value in requirement.items():
                        if key != "id" and str(value or "") and not str(stored.get(key) or ""):
                            stored[key] = str(value)
                    target = stored
                else:
                    target = {
                        key: str(value)
                        for key, value in requirement.items()
                        if key == "id" or str(value or "")
                    }
                merged: list[dict[str, Any]] = []
                for ref in case.get("requirements") or []:
                    ref_id = str(ref.get("id") or "")
                    if ref_id == wanted_id:
                        merged.append(target)
                    else:
                        merged.append(dict(ref))
                if not any(str(ref.get("id") or "") == wanted_id for ref in merged):
                    merged.append(target)
                patch["requirements"] = merged
        if not patch:
            raise StoreError("invalid_input", "没有可修改的字段。")
        # The tool shares the generation dedupe rule: an edit that turns this case into another
        # existing one is reported instead of written. The check runs inside update_case's own
        # write transaction (WHTEST-1445) against every requirement group the case stays
        # linked to (WHTEST-1446), so a concurrent tool write can no longer slip past it.
        try:
            item = self.store.update_case(
                scope.tenant_id,
                scope.project_id,
                case["id"],
                patch=patch,
                actor=scope.actor,
                lang=scope.lang,
                ai_dedup_exclude=str(case.get("id") or ""),
            )
        except StoreError as exc:
            if exc.code != "ai_duplicate" or not isinstance(exc.details, dict):
                raise
            existing = exc.details.get("existing")
            if not isinstance(existing, dict):
                raise
            return {"ok": True, "updated": False, "duplicate": True, "case": dict(existing)}
        if job is not None:
            # The page forwards a manual save's caseChange to the plugins that linked the case
            # (the best-effort bypass in ui/caselinks.js); a tool update never reaches that
            # page, so the notice rides the job view back and the page forwards it once the
            # job settles (WHTEST-1444). Bookkeeping only: a replaced job / closed batch just
            # skips it, the change itself already stands.
            change = _case_change_notice(case, item).get("caseChange")
            if isinstance(change, dict) and change.get("id"):
                try:
                    self.store.record_generation_case_changes(
                        tenant_id=scope.tenant_id,
                        project_id=scope.project_id,
                        project_version_id=str(job["version_id"]),
                        owner_id=str(job["owner_id"]),
                        job_id=str(job["job_id"]),
                        batch_index=int(job["batch_index"]),
                        changes=[change],
                    )
                except StoreError:
                    pass
        return {"ok": True, "updated": True, "duplicate": False, "item": item}

    def _cases_tool_delete(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        """Drop one case from the current project (or from the job's pinned version).

        Inside an update job only cases of the job's own version are reachable and the deletion
        files a `deleted` notice on the batch. Direct MCP calls have no job scope and may delete
        any case of the current project by id or code.
        """
        job = self._ai_tool_job(scope)
        ref = _str(payload.get("caseId")) or _str(payload.get("caseCode"))
        if not ref:
            raise StoreError("invalid_input", "请提供 caseId 或 caseCode。")
        if job is None:
            case = self.store.find_case(scope.tenant_id, scope.project_id, ref)
            if case is None:
                raise StoreError("not_found", "用例不存在。")
            self.store.delete_case(scope.tenant_id, scope.project_id, str(case.get("id")))
            return {
                "ok": True,
                "deleted": True,
                "case": {
                    "id": str(case.get("id") or ""),
                    "code": str(case.get("code") or ""),
                    "title": str(case.get("title") or ""),
                },
            }
        case = self.store.find_case(scope.tenant_id, scope.project_id, ref)
        if case is None or case.get("versionId") != job["version_id"]:
            raise StoreError("not_found", "用例不存在。")
        result = self.store.delete_ai_case(
            scope.tenant_id,
            scope.project_id,
            str(case.get("id")),
            job=job,
        )
        return {"ok": True, **result}

    # ---------- AI generation jobs ----------

    def _ai_job_create(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        # The page may pick any number of requirements; the job stores them and slices batches.
        requirements = self._requirements_snapshot(payload, field="需求")
        job = self.store.create_generation_job(
            tenant_id=scope.tenant_id,
            project_id=scope.project_id,
            project_version_id=_required_version(scope),
            owner_id=scope.actor_id,
            driver_id=_optional_driver_id(payload),
            requirements=requirements,
            batch_size=_ai_batch_size(scope),
            language=scope.lang,
        )
        return {"ok": True, "job": _job_view_with_concurrency(job, scope)}

    def _ai_job_get(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        # Progress polling asks for the compact view (`summary: true`): every poll would otherwise
        # serialize all generated items only to have the 900 KB egress guard trim them again
        # (WHTEST-1288). The page fetches one full view when it moves to the result step.
        requested_job_id = _str(payload.get("jobId"))[:64]
        job = self.store.get_generation_job(
            scope.tenant_id,
            scope.project_id,
            _required_version(scope),
            scope.actor_id,
            include_items=not _to_bool(payload.get("summary")),
        )
        if requested_job_id:
            # WHTEST-1368：带 jobId 的读取只认这一个任务。一个 owner 在同一版本至多保留一个任务
            # （新建即替换旧行），当最新行已不是请求的那个任务时按不存在处理，绝不把别的任务顶给
            # 调用方；不带 jobId 的页面轮询保持现行为。
            if job is None or str(job.get("id")) != requested_job_id:
                job = None
        return {"ok": True, "job": None if job is None else _job_view_with_concurrency(job, scope)}

    def _ai_job_resume(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        job = self.store.resume_generation_job(
            tenant_id=scope.tenant_id,
            project_id=scope.project_id,
            project_version_id=_required_version(scope),
            owner_id=scope.actor_id,
            job_id=_job_id(payload),
            driver_id=_optional_driver_id(payload),
            retry_failed=_to_bool(payload.get("retryFailed")),
        )
        if job is None:
            raise StoreError("job_not_found", _JOB_NOT_FOUND_MESSAGE)
        return {"ok": True, "job": _job_view_with_concurrency(job, scope)}

    def _ai_job_interrupt(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        """A page found this running job without a live driver: persist the paused state.

        No driver check: recovery is exactly the case where the old driver id no longer owns a
        running page. A live old page may still finish in-flight batches; those writes are allowed.
        The runner passes a human-readable `reason` (WHTEST-2348) which is written onto each
        interrupted batch's error so the page can show why the job paused.
        """
        job = self.store.interrupt_generation_job(
            tenant_id=scope.tenant_id,
            project_id=scope.project_id,
            project_version_id=_required_version(scope),
            owner_id=scope.actor_id,
            job_id=_job_id(payload),
            stale_seconds=_to_int(payload.get("staleSeconds"), 90, low=0, high=86_400),
            reason=_str(payload.get("reason")),
        )
        if job is None:
            raise StoreError("job_not_found", _JOB_NOT_FOUND_MESSAGE)
        return {"ok": True, "job": _job_view_with_concurrency(job, scope)}

    def _ai_job_heartbeat(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        """The driving page keeps its job fresh so other pages don't mistake it for interrupted.

        The heartbeat only refreshes `updated_at`; it deliberately returns no job view: progress
        comes from parse responses, and a large/truncated heartbeat summary must not shrink the
        page's local batch view.
        """
        job = self.store.heartbeat_generation_job(
            tenant_id=scope.tenant_id,
            project_id=scope.project_id,
            project_version_id=_required_version(scope),
            owner_id=scope.actor_id,
            job_id=_job_id(payload),
            driver_id=_driver_id(payload),
        )
        if job is None:
            raise StoreError("job_not_found", _JOB_NOT_FOUND_MESSAGE)
        return {"ok": True}

    def _ai_job_cancel(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        job = self.store.cancel_generation_job(
            tenant_id=scope.tenant_id,
            project_id=scope.project_id,
            project_version_id=_required_version(scope),
            owner_id=scope.actor_id,
            job_id=_job_id(payload),
            driver_id=_optional_driver_id(payload),
        )
        if job is None:
            raise StoreError("job_not_found", _JOB_NOT_FOUND_MESSAGE)
        return {"ok": True, "job": _job_view_with_concurrency(job, scope)}

    def _ai_job_batch(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        """Report one batch's turn outcome (the server runner's only batch write).

        Tool mode: the model already wrote through the plugin's tools, so `status: "done"` only
        closes the batch with what its tools filed. `status: "failed"` reports a failed turn.
        """
        status = _str(payload.get("status")).lower()
        if status not in ("done", "failed"):
            raise StoreError("invalid_input", "批次状态只能是 done 或 failed。")
        version_id = _required_version(scope)
        before = self.store.get_generation_job(
            scope.tenant_id, scope.project_id, version_id, scope.actor_id
        )
        if status == "done":
            job = self.store.close_generation_batch(
                tenant_id=scope.tenant_id,
                project_id=scope.project_id,
                project_version_id=version_id,
                owner_id=scope.actor_id,
                job_id=_job_id(payload),
                batch_index=_batch_index(payload),
                driver_id=_driver_id(payload),
            )
        else:
            job = self.store.set_generation_batch_failed(
                tenant_id=scope.tenant_id,
                project_id=scope.project_id,
                project_version_id=version_id,
                owner_id=scope.actor_id,
                job_id=_job_id(payload),
                batch_index=_batch_index(payload),
                error=_str(payload.get("error")),
                driver_id=_driver_id(payload),
            )
        if job is None:
            raise StoreError("job_not_found", _JOB_NOT_FOUND_MESSAGE)
        # A finished / failed batch may settle the job; it is still one generation result event.
        self._notify_job_settled(before, job, scope)
        return {"ok": True, "job": _job_summary(job, scope)}

    def _ai_job_state(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        """Compact job view for the runner: every batch index/status, no result payloads.

        The full view can be trimmed by the 900 KB output budget on extreme jobs, which would hide
        pending batches from the runner and leave the job running forever. This view cannot carry
        items, so it stays small even when thousands of batches are queued. `savedCount` is
        computed in-process over the stored batches, so it stays right for jobs whose items
        would never survive trimming.
        """
        job = self.store.get_generation_job(
            scope.tenant_id,
            scope.project_id,
            _required_version(scope),
            scope.actor_id,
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
                # How many of the drafts are real tool records (`saved`): the runner settles a
                # tool-mode job only by this count. Anything above it in `progress.itemCount`
                # is a JSON draft of a job created before this plugin declared tools, and only
                # the removed apply step could have saved those (WHTEST-1443).
                "savedCount": sum(
                    1
                    for item in job.get("items") or []
                    if isinstance(item, dict) and item.get("saved") is True
                ),
                "concurrency": _ai_concurrency(scope),
                "progress": job["progress"],
                "batches": [
                    {"index": int(batch.get("index") or 0), "status": str(batch.get("status") or "")}
                    for batch in job.get("batches") or []
                ],
            },
        }

    def _ai_job_mark_applied(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        # Runner bookkeeping only: whether the settled results reached the case list, how many
        # cases were created, and (on failure) the reason the page should show.
        job = self.store.mark_generation_job_applied(
            tenant_id=scope.tenant_id,
            project_id=scope.project_id,
            project_version_id=_required_version(scope),
            owner_id=scope.actor_id,
            job_id=_job_id(payload),
            driver_id=_driver_id(payload),
            applied=_to_bool(payload.get("applied"), default=True),
            count=_to_int(payload.get("count"), 0, low=0, high=100_000),
            error=_str(payload.get("error")),
        )
        if job is None:
            raise StoreError("job_not_found", _JOB_NOT_FOUND_MESSAGE)
        return {"ok": True, "job": _job_summary(job, scope)}

    def _ai_job_discard(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        version_id = _required_version(scope)
        self.store.discard_generation_job(
            tenant_id=scope.tenant_id,
            project_id=scope.project_id,
            project_version_id=version_id,
            owner_id=scope.actor_id,
            job_id=_job_id(payload),
            driver_id=_optional_driver_id(payload),
        )
        return {"ok": True}

    def _exports_cases(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        filters = _case_filters(payload)
        rows = self.store.iter_cases(
            scope.tenant_id,
            scope.project_id,
            project_version_id=scope.read_version_id,
            keyword=filters.keyword,
            module=filters.module,
            priority=filters.priority,
            status=filters.status,
            requirement_id=filters.requirement_id,
            requirement_ids=list(filters.requirement_ids),
            priorities=list(filters.priorities),
            statuses=list(filters.statuses),
            module_subtree=filters.module_subtree,
            unclassified=filters.unclassified,
            requirement_module=filters.requirement_module,
            requirement_unlinked=filters.requirement_unlinked,
            origin=filters.origin,
            lang=scope.lang,
        )
        return {
            "ok": True,
            **build_cases_xlsx(
                rows, language=scope.lang, version_name=_str(payload.get("versionName"))
            ),
        }

    def _imports_template(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        # The dropdown candidates are the modules already saved in the reader's own scope, so a
        # filled template reuses the names the page's filter dropdown shows.
        modules = self.store.list_modules(
            scope.tenant_id,
            scope.project_id,
            project_version_id=scope.read_version_id,
        )
        return {"ok": True, **build_import_template(language=scope.lang, modules=modules)}

    def _parse_import_payload(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        return parse_import_file(
            filename=payload.get("filename"),
            content_base64=payload.get("contentBase64"),
            language=scope.lang,
        )

    def _imports_preview(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        """Validate the workbook and return a bounded preview; nothing is written."""
        parsed = self._parse_import_payload(payload, scope)
        # Mark rows that duplicate an existing case of the version before the preview caps its
        # error list, so the user sees the collision before importing (WHTEST-1346). Best effort:
        # the marking needs a pinned version (the page always has one); without it the apply
        # pass still skips the duplicates.
        if scope.version_id and parsed["rows"]:
            duplicates = self.store.import_title_duplicates(
                scope.tenant_id,
                scope.project_id,
                scope.version_id,
                [row["title"] for row in parsed["rows"] if isinstance(row, dict)],
            )
            if duplicates:
                for row in parsed["rows"]:
                    if not isinstance(row, dict):
                        continue
                    hit = duplicates.get(norm_title(str(row.get("title") or "")))
                    if hit is not None:
                        parsed["errors"].append(
                            {"row": row["row"], "code": "title_duplicate", "detail": hit["code"]}
                        )
        return {"ok": True, **preview_of(parsed)}

    def _imports_apply(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        """Parse the workbook again and create every valid row (invalid rows are reported)."""
        parsed = self._parse_import_payload(payload, scope)
        if not parsed["rows"] and not parsed["errors"]:
            raise StoreError("nothing_to_import", "没有可导入的用例。")
        result = self.store.apply_import(
            tenant_id=scope.tenant_id,
            project_id=scope.project_id,
            project_version_id=_required_version(scope),
            rows=parsed["rows"],
            actor=scope.actor,
            lang=scope.lang,
        )
        duplicates = sum(
            1 for entry in result["skipped"] if isinstance(entry, dict) and entry.get("code") == "title_duplicate"
        )
        return {
            "ok": True,
            "created": result["created"],
            # One skipped row per invalid worksheet row (a row can carry several field errors).
            "skipped": parsed["invalid"] + len(result["skipped"]),
            # Rows refused as duplicates of existing cases (the page shows this count).
            "duplicates": duplicates,
            "errors": parsed["errors"][:100],
            "total": parsed["total"],
        }

    # ---------- writes ----------

    def _cases_create(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        item = self.store.create_case(
            tenant_id=scope.tenant_id,
            project_id=scope.project_id,
            project_version_id=scope.version_id,
            data=payload,
            actor=scope.actor,
            lang=scope.lang,
        )
        return {"ok": True, "item": item}

    def _cases_update(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        case_id = _case_id(payload)
        # Read before writing: the worker handles one call at a time, so this is exactly what the
        # save replaced (a page-side comparison would miss a concurrent edit from another tab).
        before = self.store.get_case(scope.tenant_id, scope.project_id, case_id)
        item = self.store.update_case(
            scope.tenant_id,
            scope.project_id,
            case_id,
            patch=payload,
            actor=scope.actor,
            lang=scope.lang,
        )
        return {"ok": True, "item": item, **_case_change_notice(before, item)}

    def _cases_delete(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        self.store.delete_case(scope.tenant_id, scope.project_id, _case_id(payload))
        return {"ok": True}

    def _cases_delete_batch(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        """Delete a page of selected cases; rows already gone are reported, not fatal."""
        return {
            "ok": True,
            **self.store.delete_cases_batch(
                scope.tenant_id,
                scope.project_id,
                ids=payload.get("ids"),
            ),
        }

    def _cases_review(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        item = self.store.review_case(
            scope.tenant_id,
            scope.project_id,
            _case_id(payload),
            action=_str(payload.get("action")).lower(),
            actor=scope.actor,
            lang=scope.lang,
        )
        return {"ok": True, "item": item}

    def _cases_review_batch(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        """One action over a page of selected cases; rows that cannot take it are reported, not fatal."""
        return {
            "ok": True,
            **self.store.review_cases_batch(
                scope.tenant_id,
                scope.project_id,
                ids=payload.get("ids"),
                action=_str(payload.get("action")).lower(),
                actor=scope.actor,
                lang=scope.lang,
            ),
        }

    def _cases_apply_improve(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        case_id = _case_id(payload)
        before = self.store.get_case(scope.tenant_id, scope.project_id, case_id)
        item = self.store.apply_improve(
            scope.tenant_id,
            scope.project_id,
            case_id,
            fields=payload.get("fields"),
            summary=_str(payload.get("summary"))[:500],
            actor=scope.actor,
            lang=scope.lang,
        )
        return {"ok": True, "item": item, **_case_change_notice(before, item)}

    def _library_clone(self, payload: dict[str, Any], scope: _Scope) -> dict[str, Any]:
        from_version_id = _str(payload.get("fromVersionId"))
        if not from_version_id:
            raise StoreError("invalid_input", "请选择要复制的来源版本。")
        label = _str(payload.get("fromVersionName")) or from_version_id
        return {
            "ok": True,
            **self.store.clone_from_version(
                tenant_id=scope.tenant_id,
                project_id=scope.project_id,
                to_version_id=scope.version_id,
                from_version_id=from_version_id,
                from_version_label=label[:100],
                actor=scope.actor,
                lang=scope.lang,
            ),
        }

    def _cases_notify_requirement_change(
        self, payload: dict[str, Any], scope: _Scope
    ) -> dict[str, Any]:
        """The Requirements plugin reports deleted / changed requirements (export
        `cases.notify_requirement_change@1`): every case linking them is marked.

        Best-effort by nature — the provider calls it from its page — so an id nobody links is
        not an error (it comes back with `cases: 0`).
        """
        return {
            "ok": True,
            "changes": self.store.notify_requirement_changes(
                scope.tenant_id,
                scope.project_id,
                _requirement_changes_input(payload),
            ),
        }

    def _cases_ack_requirement_changes(
        self, payload: dict[str, Any], scope: _Scope
    ) -> dict[str, Any]:
        """Clear `changed` marks of the synced requirements in the current project version.

        Called by the page after a one-click sync job finished its batches; `deleted` marks stay
        until the link is removed. Not an export — internal page action, like every other case
        write, so the dispatcher requires a projectVersionId.
        """
        cleared = self.store.acknowledge_requirement_changes(
            scope.tenant_id,
            scope.project_id,
            scope.version_id,
            _ack_req_ids(payload),
        )
        return {"ok": True, "cases": cleared}

    # ---------- module directories ----------

    def _modules_create(
        self, payload: dict[str, Any], scope: _Scope
    ) -> dict[str, Any]:
        return {
            "ok": True,
            **self.store.create_module(
                scope.tenant_id,
                scope.project_id,
                _required_version(scope),
                payload.get("name"),
            ),
        }

    def _modules_rename(
        self, payload: dict[str, Any], scope: _Scope
    ) -> dict[str, Any]:
        return {
            "ok": True,
            **self.store.rename_module(
                scope.tenant_id,
                scope.project_id,
                payload.get("from"),
                payload.get("to"),
            ),
        }

    def _modules_delete(
        self, payload: dict[str, Any], scope: _Scope
    ) -> dict[str, Any]:
        # allVersions=true deletes the subtree in every version; otherwise only the current
        # version's subtree is removed (other versions keep their same-named directory). The
        # scope must be declared explicitly: neither scope given is refused.
        all_versions = _to_bool(payload.get("allVersions"))
        if not all_versions and not scope.version_id:
            raise StoreError("version_required", _VERSION_REQUIRED_MESSAGE)
        return {
            "ok": True,
            **self.store.delete_module(
                scope.tenant_id,
                scope.project_id,
                payload.get("name"),
                version_id=None if all_versions else scope.version_id,
            ),
        }

    _HANDLERS: ClassVar[dict[str, _Handler]] = {
        "overview/metric": _overview_metric,
        "cases/list": _cases_list,
        "cases/list-by-requirements": _cases_list_by_requirements,
        "cases/get": _cases_get,
        "cases/requirement-usage": _cases_requirement_usage,
        "cases/tool-list": _cases_tool_list,
        "cases/tool-get": _cases_tool_get,
        "ai/prepare-generate": _ai_prepare_generate,
        "ai/prepare-improve": _ai_prepare_improve,
        "ai/improve-begin": _ai_improve_begin,
        "ai/improve-suggest": _ai_improve_suggest,
        "ai/improve-finish": _ai_improve_finish,
        "ai/improve-get": _ai_improve_get,
        "ai/improve-save": _ai_improve_save,
        "ai/job-create": _ai_job_create,
        "ai/job-get": _ai_job_get,
        "ai/job-resume": _ai_job_resume,
        "ai/job-interrupt": _ai_job_interrupt,
        "ai/job-heartbeat": _ai_job_heartbeat,
        "ai/job-cancel": _ai_job_cancel,
        "ai/job-batch": _ai_job_batch,
        "ai/job-discard": _ai_job_discard,
        "exports/cases": _exports_cases,
        "imports/template": _imports_template,
        "imports/preview": _imports_preview,
        "cases/create": _cases_create,
        "cases/update": _cases_update,
        "cases/delete": _cases_delete,
        "cases/delete-batch": _cases_delete_batch,
        "cases/review": _cases_review,
        "cases/review-batch": _cases_review_batch,
        "cases/apply-improve": _cases_apply_improve,
        "library/clone-from-version": _library_clone,
        "imports/apply": _imports_apply,
        "cases/notify-requirement-change": _cases_notify_requirement_change,
        "cases/ack-requirement-changes": _cases_ack_requirement_changes,
        "modules/create": _modules_create,
        "modules/rename": _modules_rename,
        "modules/delete": _modules_delete,
        "cases/tool-create": _cases_tool_create,
        "cases/tool-update": _cases_tool_update,
        "cases/tool-delete": _cases_tool_delete,
    }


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


def _version_series(version_counts: dict[str, int], payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Per-version series points: the host-injected version list gives order and display names.

    ``_host.projectVersions`` (docs/前端插件契约.md §9.2) decides order and labels; cases sitting on
    versions outside that list (deleted versions, or beyond the injected cap) are summed into a
    trailing bucket so the points still add up to the case total. Without an injected list (unit
    tests, direct AI invocation) the raw version ids label the points instead.
    """
    host = payload.get("_host")
    versions = host.get("projectVersions") if isinstance(host, dict) else None
    points: list[dict[str, Any]] = []
    if isinstance(versions, list) and versions:
        seen: set[str] = set()
        for item in versions:
            if not isinstance(item, dict):
                continue
            vid = str(item.get("id") or "").strip()
            if not vid or vid in seen:
                continue
            seen.add(vid)
            name = str(item.get("name") or "").strip() or vid
            points.append({"label": name, "value": int(version_counts.get(vid, 0))})
        other = sum(int(count) for vid, count in version_counts.items() if vid and vid not in seen)
        if other:
            points.append({"label": "其它版本", "labelEn": "Other versions", "value": other})
        return points
    for vid, count in version_counts.items():
        if vid:
            points.append({"label": vid, "value": int(count)})
    return points


#: Every metric declared under ``overview.metrics`` in the manifest, id → payload builder over
#: ``(quality_metrics counts, per-version counts, payload)``. The manifest and this table are pinned
#: against each other by a drift test. 目录按《质量指标》清单收口为 6 条（用例 §7-§11 与需求 §5）。
_OVERVIEW_METRICS: dict[
    str,
    Callable[[dict[str, Any], dict[str, int], dict[str, Any]], dict[str, Any]],
] = {
    "cases-total": lambda m, _v, _p: {"format": "number", "value": int(m["total"]), "total": None},
    "cases-by-version": lambda _m, v, p: {"format": "series", "points": _version_series(v, p)},
    "cases-by-priority": lambda m, _v, _p: {
        "format": "distribution",
        # VALID_PRIORITIES is a set (unordered): the chart legend follows this fixed order instead.
        "items": [
            {"label": prio, "labelEn": prio, "value": int(m["byPriority"][prio])}
            for prio in ("P0", "P1", "P2")
        ],
    },
    "case-review-coverage": lambda m, _v, _p: {
        "format": "number",
        **_ratio(int(m["reviewed"]), int(m["total"])),
    },
    "case-adoption-rate": lambda m, _v, _p: {
        "format": "number",
        **_ratio(int(m["aiByStatus"]["approved"]), int(m["aiTotal"])),
    },
    # The denominator (the requirement-point total) belongs to the Requirements plugin: only the numerator
    # (requirement points that have a case) is answered here, the host divides (manifest ``denominator``).
    "requirement-coverage": lambda m, _v, _p: {
        "format": "number",
        "value": int(m["coveredRequirements"]),
        "total": None,
    },
}


def _page_args(payload: dict[str, Any]) -> tuple[int, int]:
    page = _to_int(payload.get("page"), 1, low=1, high=10**6)
    page_size = _to_int(payload.get("pageSize"), DEFAULT_PAGE_SIZE, low=1, high=MAX_PAGE_SIZE)
    return page, page_size


def _required_version(scope: _Scope) -> str:
    """Job actions are reads, so the dispatcher does not enforce a version for them."""
    if not scope.version_id:
        raise StoreError("version_required", _VERSION_REQUIRED_MESSAGE)
    return scope.version_id


def _driver_id(payload: dict[str, Any]) -> str:
    """The page's per-tab id (1-64 chars); resume stores it so stale pages cannot write results."""
    driver = _str(payload.get("driverId"))[:64]
    if not driver:
        raise StoreError("invalid_input", "缺少页面标识。")
    return driver


def _optional_driver_id(payload: dict[str, Any]) -> str:
    """Like `_driver_id` but an empty value is allowed.

    `ai/job-create` / `ai/job-resume` / `ai/job-cancel` / `ai/job-discard` are page actions in the
    server-driven contract: the page only creates / observes / cancels, and the background runner
    claims the job with its own driver id right after. Requiring a page driver here would reject
    every server-driven action (and make cancel take the runner's driver into a supersede check).
    """
    return _str(payload.get("driverId"))[:64]


def _job_id(payload: dict[str, Any]) -> str:
    job_id = _str(payload.get("jobId"))
    if not job_id or len(job_id) > 64:
        raise StoreError("invalid_input", "缺少有效的生成任务 ID。")
    return job_id


def _batch_index(payload: dict[str, Any]) -> int:
    index = _to_int(payload.get("batchIndex"), -1, low=-1, high=10**6)
    if index < 0:
        raise StoreError("invalid_input", "缺少有效的批次序号。")
    return index


def _ai_concurrency(scope: _Scope) -> int:
    """Model concurrency hint for the page's batch pool (platform default 8, clamp 1-1024)."""
    limits = scope.host.ai_limits
    if limits is None:
        return DEFAULT_AI_CONCURRENCY
    return limits.concurrency_or(DEFAULT_AI_CONCURRENCY)


def _ai_max_prompt_chars(scope: _Scope) -> int | None:
    """The host's prompt budget for one call; absent / invalid means "use the design budget"."""
    limits = scope.host.ai_limits
    return limits.max_prompt_chars if limits is not None else None


def _ai_test_accounts(scope: _Scope) -> list[dict[str, Any]]:
    """Host-injected environment test accounts for the generation prompt (PROJECT-CONFIG §15).

    服务端 AI 任务 runner 只对声明了 ``environment:read`` 的项目级插件注入
    ``_host.environmentTestAccounts``（各环境测试账号，登录 / 权限类用例的测试数据）；
    直调（单测 / AgentScope 工具）与旧 worker 都没有这个键，这里只做形状收窄。
    """
    raw = scope.host.raw.get("environmentTestAccounts")
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


def _ai_batch_size(scope: _Scope) -> int:
    """One requirement per batch: each requirement gets its own model turn / AI chat session."""
    return GENERATION_BATCH_SIZE


def _job_view_with_concurrency(job: dict[str, Any], scope: _Scope) -> dict[str, Any]:
    return {**job, "concurrency": _ai_concurrency(scope)}


def _job_summary(job: dict[str, Any], scope: _Scope) -> dict[str, Any]:
    """Summary returned by parse / batch-failure responses: no items or requirement list again."""
    return {
        **{
            key: value
            for key, value in job.items()
            if key not in ("items", "requirements")
        },
        "concurrency": _ai_concurrency(scope),
    }


def _ref_id(value: Any) -> str:
    """A requirement reference id picked by the page: 1-128 chars, no control characters."""
    text = value.strip() if isinstance(value, str) else ""
    if not text or len(text) > 128 or any(ord(char) < 32 or char == "\x7f" for char in text):
        raise StoreError("invalid_input", "缺少有效的需求 ID。")
    return text


def _optional_ref_id(value: Any) -> str:
    """An optional reference (document / module id) from a requirement snapshot; may be empty."""
    text = value.strip() if isinstance(value, str) else ""
    if not text:
        return ""
    cleaned = "".join(char for char in text if ord(char) >= 32 and char != "\x7f")
    return cleaned[:128]


def _requirement_changes_input(payload: dict[str, Any]) -> list[dict[str, str]]:
    """`deleted` / `changed` of cases/notify-requirement-change -> `[{id, change, code, title}]`.

    The whole call is validated before anything is marked, so a malformed entry never leaves half
    of a batch applied. Both lists may come together (1–200 ids in total); an id that is listed as
    both deleted and changed counts as changed — the requirement exists again.
    """
    deleted = payload.get("deleted")
    changed = payload.get("changed")
    for name, value in (("deleted", deleted), ("changed", changed)):
        if value is not None and not isinstance(value, list):
            raise StoreError("invalid_input", f"{name} 必须是数组。")
    if not deleted and not changed:
        raise StoreError("invalid_input", "缺少需求变更列表。")
    if len(deleted or []) + len(changed or []) > MAX_REQUIREMENT_CHANGE_NOTIFY:
        raise StoreError(
            "invalid_input", f"一次最多通知 {MAX_REQUIREMENT_CHANGE_NOTIFY} 条需求的变更。"
        )
    changes: dict[str, dict[str, str]] = {}
    for value in deleted or []:
        req_id = _ref_id(value)
        changes[req_id] = {"id": req_id, "change": "deleted", "code": "", "title": ""}
    for item in changed or []:
        if not isinstance(item, dict):
            raise StoreError("invalid_input", "需求变更条目必须是对象。")
        req_id = _ref_id(item.get("id"))
        # The current code / title only refresh the stored snapshot, so they follow the snapshot's
        # own rules: oversized values are clipped (not rejected) and a container is blank.
        raw_reason = item.get("reason")
        if isinstance(raw_reason, (dict, list)):
            raw_reason = ""
        reason = "".join(
            char for char in str(raw_reason or "") if ord(char) >= 32 and char != "\x7f"
        ).strip()[:MAX_REF_CHANGE_REASON]
        changes[req_id] = {
            "id": req_id,
            "change": "changed",
            "code": ref_snapshot_text(item.get("code"), MAX_REF_CODE),
            "title": ref_snapshot_text(item.get("title"), MAX_REF_TITLE),
            "reason": reason,
        }
    return list(changes.values())


def _ack_req_ids(payload: dict[str, Any]) -> list[str]:
    """Requirement ids of cases/ack-requirement-changes: 1-300 valid ids, deduped."""
    raw = payload.get("requirementIds")
    if raw is None:
        raw = payload.get("ids")
    if isinstance(raw, str):
        raw = raw.split(",")
    if not isinstance(raw, list) or not raw:
        raise StoreError("invalid_input", "请提供需求 ID 列表。")
    ids: list[str] = []
    seen: set[str] = set()
    for value in raw:
        req_id = _ref_id(value)
        if req_id in seen:
            continue
        seen.add(req_id)
        ids.append(req_id)
    if len(ids) > MAX_ACK_REQUIREMENT_CHANGES:
        raise StoreError(
            "invalid_input", f"一次最多确认 {MAX_ACK_REQUIREMENT_CHANGES} 条需求的变更。"
        )
    return ids


def _usage_req_ids(payload: dict[str, Any]) -> list[str]:
    """Requirement ids of one picker page: list or comma-separated, deduped, bounded."""
    raw = payload.get("ids")
    values = raw if isinstance(raw, list) else str(raw or "").split(",")
    req_ids: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            raise StoreError("invalid_input", "缺少有效的需求 ID。")
        text = value.strip()
        if not text:
            continue
        req_id = _ref_id(text)
        if req_id in seen:
            continue
        seen.add(req_id)
        req_ids.append(req_id)
    if not req_ids:
        raise StoreError("invalid_input", "缺少有效的需求 ID。")
    if len(req_ids) > _MAX_USAGE_IDS:
        raise StoreError("too_many_requirements", f"一次最多查询 {_MAX_USAGE_IDS} 条需求的用例数。")
    return req_ids


# What a save may change, in the order the page lists it. API Testing decides per field name
# whether the change touches what it built from the case (see its CASE_CONTENT_FIELDS).
_CASE_DIFF_FIELDS = ("title", "preconditions", "priority", "module", "requirementIds", "tags", "remark")


def _steps_signature(steps: Any) -> list[tuple[str, str]]:
    """What makes a step list the same: the (action, expected) pairs in order (as the store compares)."""
    return [
        (_str(step.get("action")), _str(step.get("expected")))
        for step in (steps if isinstance(steps, list) else [])
        if isinstance(step, dict)
    ]


def _case_change_notice(
    before: dict[str, Any] | None, after: dict[str, Any] | None
) -> dict[str, Any]:
    """``caseChange`` of cases/update and cases/apply-improve: what this save really changed.

    The page forwards it to the plugins that linked the case, so the fields and the refreshed
    snapshot travel in the save's own response. A save that changed nothing reports no notice:
    a no-op must not put a change mark anywhere.
    """
    if not before or not after or str(before.get("id")) != str(after.get("id")):
        return {}
    fields = [field for field in _CASE_DIFF_FIELDS if before.get(field) != after.get(field)]
    steps_at = fields.index("priority") if "priority" in fields else len(fields)
    if _steps_signature(before.get("steps")) != _steps_signature(after.get("steps")):
        fields.insert(steps_at, "steps")
    if not fields:
        return {}
    return {
        "caseChange": {
            "id": _str(after.get("id")),
            "change": "changed",
            "fields": fields,
            "code": _str(after.get("code")),
            "title": _str(after.get("title")),
            "module": _str(after.get("module")),
            "priority": _str(after.get("priority")),
            "status": _str(after.get("status")),
        }
    }


def _case_id(payload: dict[str, Any]) -> str:
    case_id = _str(payload.get("caseId") or payload.get("id"))
    if not case_id:
        raise StoreError("invalid_input", "缺少用例 ID。")
    return case_id


# Parsed improvements hold at most one suggestion per improvable field (five); the caps below
# only bound a hand-crafted payload (the action is callable on its own).
_MAX_IMPROVE_SUGGESTIONS = 10
_MAX_IMPROVE_WARNINGS = 10


def _improve_warnings_input(raw: Any) -> list[str]:
    values = raw if isinstance(raw, list) else []
    out: list[str] = []
    for value in values[:_MAX_IMPROVE_WARNINGS]:
        text = _str(value)[:64]
        if text:
            out.append(text)
    return out


def _improve_suggestions_input(raw: Any) -> list[dict[str, Any]]:
    """Suggestions to remember: only the five improvable fields, one row per field.

    The model records suggestions through the suggest_case_improvement tool and ai/improve-finish
    promotes the draft; the save action stays reachable on its own (and for clearing), where
    unknown fields, duplicates and unusable values are dropped instead of stored.
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise StoreError("invalid_input", "优化建议必须是数组。")
    picked: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw[:_MAX_IMPROVE_SUGGESTIONS]:
        if not isinstance(item, dict):
            continue
        field = _str(item.get("field")).lower()
        if field not in IMPROVABLE_CASE_FIELDS or field in seen:
            continue
        value = normalize_improve_value(field, item.get("value"))
        if value is None:
            continue
        seen.add(field)
        picked.append({"field": field, "reason": _str(item.get("reason"))[:500], "value": value})
    return picked


# Internal runner actions are not manifest actionPermissions (an HTTP caller needs plugin.manage).
_INTERNAL_ACTIONS = frozenset({"ai/job-list-pending", "ai/job-state", "ai/job-mark-applied"})
REGISTERED_ACTIONS = tuple(sorted(set(READ_ACTIONS) | set(WRITE_ACTIONS) | _INTERNAL_ACTIONS))


def build_worker(runtime: TestCasesRuntime | None = None) -> PluginWorker:
    """Build the T1 worker on the SDK protocol loop for this plugin's actions."""
    active = runtime or TestCasesRuntime()
    worker = PluginWorker(
        PLUGIN_ID,
        PLUGIN_VERSION,
        # The runtime trims every result with domain-aware degradation (`_fit_response`) to the
        # same 900 KB result budget; keep that path instead of the SDK's opaque frame guard.
        frame_budget_bytes=None,
        notifications=active.notifications,
    )

    def handle_action(ctx: ActionContext) -> dict[str, Any]:
        return active.handle_invoke(ctx.action, ctx.payload, tenant=ctx.tenant, host=ctx.host)

    for action_name in REGISTERED_ACTIONS:
        worker.register_action(action_name, handle_action)
    return worker


def main() -> None:
    build_worker().run()


if __name__ == "__main__":
    main()
