"""T1 JSON-RPC 2.0 stdio worker for WHartTest Requirements Management plugin.

The SDK owns the protocol loop (PluginWorker), host-context parsing (HostContext) and
frame-budget guard; this module keeps the plugin's action handlers, prompt helpers,
document parsers and SQLite store.
"""

from __future__ import annotations

import base64
import binascii
import json
import math
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from wharttest_plugin_sdk import ActionContext, PluginWorker

import commit_impact
from ai_prompts import (
    MAX_GENERATE_REQUIREMENTS,
    PREPARE_REPORT_MARKERS,
    AiResponseParseError,
    apply_doc_dedupe_view,
    baseline_prompt_limit,
    build_detect_summary_prompt,
    build_doc_dedupe_prompt,
    build_doc_diff_analysis_prompt,
    build_doc_review_prompt,
    build_generate_cases_prompt,
    build_incremental_split_prompt,
    build_req_code_compare_prompt,
    build_req_code_full_compare_prompt,
    build_single_dim_review_prompt,
    build_split_prompt,
    is_changeset_truncated,
    merge_dimension_review_results,
    parse_doc_dedupe_ai_response,
    parse_doc_review_ai_response,
    parse_generate_cases_ai_response,
    parse_incremental_split_ai_response,
    parse_req_code_compare_ai_response,
    parse_single_dim_review_ai_response,
    parse_split_ai_response,
)
from diff_engine import compute_text_diff
from exporter import export_document_review
from parser import MAX_FILE_BYTES, DocumentParseError, parse_document_bytes
from store import PAGE_RUN_KINDS, SOURCE_TEXT_DEFAULT_CHARS, RequirementsStore, StoreError

PLUGIN_ID = "com.wharttest.requirements"
PLUGIN_VERSION = "0.1.0"
MAX_FILE_BASE64_CHARS = ((MAX_FILE_BYTES + 2) // 3) * 4 + 128

# Baseline requirement inventory is loaded by total (full pagination) so impacted-requirement
# lookups never silently drop items past an arbitrary page cap (WHTEST-1039). The page bound is a
# runaway guard (200 x 100 = 20000 items), far above any realistic document; if it is ever hit the
# handler surfaces baselineTruncated instead of silently shortening the persisted report.
_BASELINE_PAGE_SIZE = 100
_BASELINE_MAX_PAGES = 200

# 一次批量模块数（overview/counts）最多统计的项目数：清单进 SQL 的 IN 列表；宿主按同一上限分批
# （控制面 project_stats.BATCH_PROJECTS）。
MAX_COUNT_PROJECTS = 200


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


# `requirements/list` 的 `ids` 批量筛选上限：与 pageSize 上限对齐，一次取完不必翻页。
MAX_REQUIREMENT_ID_BATCH = 100


def _to_id_batch(value: Any) -> list[str]:
    """`ids` 缺省或为空即不筛选；否则必须是 1–MAX_REQUIREMENT_ID_BATCH 个非空字符串的数组（去空白、去重）。"""
    if value is None or value == [] or value == "":
        return []
    if not isinstance(value, list):
        raise StoreError("invalid_ids", "ids 必须是需求 ID 数组。")
    ids = list(dict.fromkeys(str(item).strip() for item in value if str(item).strip()))
    if not ids or len(ids) > MAX_REQUIREMENT_ID_BATCH:
        raise StoreError(
            "invalid_ids",
            f"ids 需为 1–{MAX_REQUIREMENT_ID_BATCH} 个非空需求 ID。",
        )
    return ids


def _split_module_key(name: str, *, strip_numbering: bool = False) -> str:
    """模块名的比对键（WHTEST-1567）：去空白、去 (#N) 后缀、大小写折叠。

    strip_numbering=True 时再去掉「4.4 」这类章节号前缀——模型回显候选名时可能丢编号，
    与目标模块逐字比对会把正确候选整个丢掉（新增模块拆解 0 产出的主因之一）。
    收口口径不变：只放行与目标模块同键的候选；编号只从目标模块一侧剥离，候选仍带编号时
    必须逐字同键（带别的模块编号的同名候选不会被借壳放进本批次，WHTEST-1347 不回退）。
    """
    cleaned = re.sub(r"\s*\(#\d+\)\s*$", "", str(name or "").strip())
    if strip_numbering:
        cleaned = re.sub(r"^[\d.]+\s*", "", cleaned)
    return re.sub(r"\s+", "", cleaned).casefold()


def _candidate_in_split_scope(candidate_name: str, scoped_module_name: str) -> bool:
    """模块批次 parse 范围校验的单一口径：候选名与目标模块逐字同键，或候选不带编号时
    与目标模块的去编号键相同。其余（含带其它模块编号的）一律算范围外。"""
    wanted_exact = _split_module_key(scoped_module_name)
    wanted_loose = _split_module_key(scoped_module_name, strip_numbering=True)
    candidate_exact = _split_module_key(candidate_name)
    return candidate_exact == wanted_exact or (
        bool(wanted_loose) and candidate_exact == wanted_loose
    )


def _decode_file_payload(payload: dict[str, Any]) -> tuple[str, bytes]:
    filename = str(payload.get("filename") or "").strip()
    raw_b64 = payload.get("fileBase64")
    if not filename:
        raise DocumentParseError("invalid_filename", "缺少文件名 filename。")
    if not isinstance(raw_b64, str) or not raw_b64.strip():
        raise DocumentParseError("empty_file", "缺少文件内容 fileBase64。")
    cleaned = raw_b64.strip()
    if "," in cleaned and cleaned.startswith("data:"):
        cleaned = cleaned.split(",", 1)[1]
    if len(cleaned) > MAX_FILE_BASE64_CHARS:
        raise DocumentParseError("file_too_large", "单个需求文档不能超过 20 MB。")
    try:
        raw = base64.b64decode(cleaned, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise DocumentParseError("invalid_base64", "上传文件编码无效。") from exc
    return filename, raw


def _parse_module_level(raw: Any) -> int | None:
    if raw is None or raw == "":
        return None
    try:
        lvl = int(raw)
    except (TypeError, ValueError):
        return None
    return lvl if 1 <= lvl <= 6 else None


def _filter_selected_modules(
    parsed_modules: list[dict[str, Any]],
    raw_selection: Any,
) -> list[dict[str, Any]] | None:
    """Filter parsed modules & requirements by explicit user selection, or None to keep all."""
    if raw_selection is None:
        return None
    if not isinstance(raw_selection, list):
        return None
    filtered: list[dict[str, Any]] = []
    seen_mod_indices: set[int] = set()
    for item in raw_selection:
        if not isinstance(item, dict):
            continue
        raw_idx = item.get("moduleIndex")
        if raw_idx is None:
            continue
        try:
            m_idx = int(raw_idx)
        except (TypeError, ValueError):
            continue
        if m_idx < 0 or m_idx >= len(parsed_modules) or m_idx in seen_mod_indices:
            continue
        seen_mod_indices.add(m_idx)
        src_mod = parsed_modules[m_idx]
        src_reqs = list(src_mod.get("requirements") or [])
        raw_req_indices = item.get("reqIndices")
        if isinstance(raw_req_indices, list):
            kept_reqs: list[dict[str, Any]] = []
            seen_r: set[int] = set()
            for r_raw in raw_req_indices:
                try:
                    r_idx = int(r_raw)
                except (TypeError, ValueError):
                    continue
                if 0 <= r_idx < len(src_reqs) and r_idx not in seen_r:
                    seen_r.add(r_idx)
                    kept_reqs.append(src_reqs[r_idx])
        else:
            kept_reqs = src_reqs
        filtered.append({**src_mod, "requirements": kept_reqs})
    return filtered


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

    ``_host.projectVersions`` (docs/前端插件契约.md §9.2) decides order and labels; requirement points
    sitting on versions outside that list (deleted versions, or beyond the injected cap) are summed
    into a trailing bucket so the points still add up to the requirement total. Without an injected
    list (unit tests, direct AI invocation) the raw version ids label the points instead.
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
#: against each other by a drift test. 目录按《质量指标》清单收口为 3 条（需求 §3 / §4 / §6）：变更率是
#: 每版本口径——分子为范围内仍带变更标记（新增 / 修改 / 已删除）的需求点，分母恒为全部版本的活跃
#: 需求点总数（``totalAllVersions``）。
_OVERVIEW_METRICS: dict[
    str,
    Callable[[dict[str, Any], dict[str, int], dict[str, Any]], dict[str, Any]],
] = {
    "requirements-total": lambda m, _v, _p: {
        "format": "number",
        "value": int(m["total"]),
        "total": None,
    },
    "requirements-by-version": lambda _m, v, p: {"format": "series", "points": _version_series(v, p)},
    "requirement-change-rate": lambda m, _v, _p: {
        "format": "number",
        **_ratio(
            int(m["changeTags"]["new"])
            + int(m["changeTags"]["modified"])
            + int(m["changeTags"]["deleted"]),
            int(m["totalAllVersions"]),
        ),
    },
}


class RequirementsRuntime:
    """Action dispatcher binding parsers, diff engine, AI prompt helpers, and SQLite store."""

    def __init__(self, store: RequirementsStore | None = None) -> None:
        self.store = store or RequirementsStore()

    @staticmethod
    def _extract_scope(payload: dict[str, Any], default_tenant: str) -> tuple[str, str, str]:
        host = payload.get("_host")
        if isinstance(host, dict):
            tenant_id = str(host.get("tenantId") or default_tenant or "t-1").strip() or "t-1"
            project_id = str(host.get("projectId") or "").strip()
            actor = str(host.get("userDisplayName") or host.get("userId") or "admin").strip() or "admin"
            return tenant_id, project_id, actor
        # Direct invocation (e.g., AgentScope aiTools or unit test)
        tenant_id = str(default_tenant or "t-1").strip() or "t-1"
        project_id = str(payload.get("projectId") or "").strip()
        actor = str(payload.get("actor") or "agent").strip() or "agent"
        return tenant_id, project_id, actor

    @staticmethod
    def _host_project_ids(payload: dict[str, Any]) -> list[str] | None:
        """宿主经 ``_host.projectIds`` 注入的项目清单（去空白、去重）；没有这一项时为 ``None``。

        清单是宿主鉴权后的结果（每个项目都过过项目级插件授权），空清单就是「没有项目」，不回落到
        当前项目——那个项目可能正是没被授权的那个。
        """
        host = payload.get("_host")
        raw = host.get("projectIds") if isinstance(host, dict) else None
        if not isinstance(raw, list):
            return None
        project_ids: list[str] = []
        for item in raw:
            text = str(item or "").strip()
            if text and text not in project_ids:
                project_ids.append(text)
        return project_ids

    @staticmethod
    def _resolve_doc_char_budget(payload: dict[str, Any]) -> int:
        """Derive safe document char budget from host-injected model context limits (fallback 20,000).

        Capped at 900,000 chars (~2.7 MiB worst-case UTF-8) to stay safely under the 4 MiB T1 stdio RPC frame limit.
        """
        host = payload.get("_host")
        limits = host.get("aiLimits") if isinstance(host, dict) else None
        raw = limits.get("maxPromptChars") if isinstance(limits, dict) else None
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and int(raw) > 0:
            return max(6000, min(900_000, int(int(raw) * 0.72)))
        return 20_000

    @staticmethod
    def _resolve_prompt_char_budget(payload: dict[str, Any]) -> int | None:
        """Read host-injected model maxPromptChars so commit-impact batching follows the model's window."""
        host = payload.get("_host")
        limits = host.get("aiLimits") if isinstance(host, dict) else None
        raw = limits.get("maxPromptChars") if isinstance(limits, dict) else None
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and int(raw) > 0:
            return int(raw)
        return None

    @staticmethod
    def _resolve_output_token_budget(payload: dict[str, Any]) -> int | None:
        """Read host-injected model maxOutputTokens so plugin prompts follow model configuration."""
        host = payload.get("_host")
        limits = host.get("aiLimits") if isinstance(host, dict) else None
        raw = limits.get("maxOutputTokens") if isinstance(limits, dict) else None
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and int(raw) > 0:
            return int(raw)
        return None

    @staticmethod
    def _apply_model_output_limit(prompt_pack: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        out_budget = RequirementsRuntime._resolve_output_token_budget(payload)
        if out_budget is not None:
            prompt_pack = {**prompt_pack, "maxTokens": out_budget}
        return prompt_pack

    def _load_baseline_requirements(
        self,
        tenant_id: str,
        project_id: str,
        *,
        document_id: str | None = None,
        module_id: str | None = None,
        active_only: bool = False,
    ) -> tuple[list[dict[str, Any]], int, bool]:
        """Load the FULL active requirement baseline by total (WHTEST-1039).

        Returns (items, total, truncated). truncated is True only when the runaway page guard is
        hit while more items remain, so callers can flag an incomplete baseline rather than silently
        dropping impacted-requirement entries past a fixed page cap.
        """
        items: list[dict[str, Any]] = []
        total = 0
        page = 1
        while page <= _BASELINE_MAX_PAGES:
            res = self.store.list_requirements(
                tenant_id,
                project_id,
                document_id=document_id,
                module_id=module_id,
                page=page,
                page_size=_BASELINE_PAGE_SIZE,
                active_only=active_only,
            )
            batch = list(res.get("items") or [])
            total = int(res.get("total") or 0)
            items.extend(batch)
            if len(items) >= total or len(batch) < _BASELINE_PAGE_SIZE:
                return items, total, False
            page += 1
        return items, total, len(items) < total

    @staticmethod
    def _format_outline_map(outline_sections: list[dict[str, Any]], lang: str) -> str:
        lines: list[str] = []
        unit = "chars" if lang == "en" else "字"
        for sec in outline_sections[:80]:
            lvl = max(1, min(6, int(sec.get("level") or 1)))
            indent = "  " * (lvl - 1)
            sec_id = str(sec.get("id") or "")
            sec_title = str(sec.get("title") or "").strip()
            l0 = int(sec.get("lineStart") or 1)
            l1 = int(sec.get("lineEnd") or l0)
            chars = int(sec.get("charCount") or 0)
            lines.append(f"{indent}- [{sec_id}] {sec_title} (L{l0}-L{l1}, {chars}{unit})")
        return "\n".join(lines)

    def _load_generate_targets(
        self, tenant_id: str, project_id: str, payload: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """Load the requirement points the page selected for case generation.

        The page sends `requirementIds` (ids of the rows it has on screen). Every id must resolve
        inside the caller tenant/project — an unknown or cross-project id fails closed instead of
        silently generating cases for the requirements that happen to exist.
        """
        raw_ids = payload.get("requirementIds")
        if isinstance(raw_ids, str):
            raw_ids = [raw_ids]
        if not isinstance(raw_ids, list):
            raise StoreError("invalid_request", "请选择需要生成用例的需求点。")
        ids: list[str] = []
        for item in raw_ids:
            text = str(item or "").strip()
            if text and text not in ids:
                ids.append(text)
        if not ids:
            raise StoreError("invalid_request", "请选择需要生成用例的需求点。")
        if len(ids) > MAX_GENERATE_REQUIREMENTS:
            raise StoreError(
                "too_many_requirements",
                f"一次最多为 {MAX_GENERATE_REQUIREMENTS} 条需求点生成用例，请减少选择。",
            )
        requirements: list[dict[str, Any]] = []
        for req_id in ids:
            requirement = self.store.get_requirement(tenant_id, project_id, req_id=req_id)
            if requirement.get("archived"):
                raise StoreError(
                    "requirement_archived",
                    f"需求点 {requirement.get('code') or req_id} 已归档，无法生成用例。",
                )
            requirements.append(requirement)
        return requirements

    def handle_invoke(self, action: str, payload: dict[str, Any], *, tenant: str = "t-1") -> dict[str, Any]:
        norm = action.strip().strip("/").lower()
        tenant_id, project_id, actor = self._extract_scope(payload, tenant)

        try:
            if norm in ("", "index", "status"):
                return {
                    "ok": True,
                    "pluginId": PLUGIN_ID,
                    "version": PLUGIN_VERSION,
                    "projectId": project_id,
                    "supportedFormats": [".docx", ".pdf", ".md", ".txt"],
                    "maxFileBytes": MAX_FILE_BYTES,
                }

            if not project_id:
                return {"ok": False, "code": "project_required", "message": "缺少有效的项目上下文。"}

            if norm == "overview/counts":
                # 项目列表的批量模块数（WHTEST-2504）：项目清单只认宿主经 _host 注入的 projectIds——
                # 宿主已逐个项目过过项目级插件授权；页面直调没有这一项时按当前项目作答。
                project_ids = RequirementsRuntime._host_project_ids(payload)
                if project_ids is None:
                    project_ids = [project_id]
                if len(project_ids) > MAX_COUNT_PROJECTS:
                    raise StoreError(
                        "too_many_projects",
                        f"一次最多统计 {MAX_COUNT_PROJECTS} 个项目。",
                    )
                return {"ok": True, "counts": self.store.module_counts(tenant_id, project_ids)}

            if norm == "overview":
                pv_id = str(payload.get("projectVersionId") or "").strip() or None
                return {
                    "ok": True,
                    **self.store.get_overview(tenant_id, project_id, project_version_id=pv_id),
                }

            if norm == "overview/metric":
                # 项目概览的指标数据（docs/前端插件契约.md §9）：基座统一绘制概览图表卡，worker 按清单声明的指标供数。
                # 未声明的 id 一律 metric_not_found——宿主按 404 呈现，不会把错误形状透传给图表卡。
                pv_id = str(payload.get("projectVersionId") or "").strip() or None
                metric = str(payload.get("metric") or "")
                builder = _OVERVIEW_METRICS.get(metric)
                if builder is None:
                    return {"ok": False, "code": "metric_not_found", "message": f"Unknown overview metric: {metric}"}
                counts = self.store.quality_metrics(tenant_id, project_id, project_version_id=pv_id)
                version_counts = self.store.requirement_version_counts(tenant_id, project_id)
                return {"ok": True, **builder(counts, version_counts, payload)}

            # ---------- Documents ----------
            if norm == "documents/list":
                pv_id = str(payload.get("projectVersionId") or "").strip() or None
                # 模块树版本联动（t-1120）：不带 docVersionId 返回「全部文档版本」并集
                # （含已删除模块与标记）；带 docVersionId 返回该修订版当时可见集合。
                dv_id = str(payload.get("docVersionId") or "").strip() or None
                # withRequirements：模块下附带活跃需求点（id / code / title / changeTag）——
                # 测试用例页的树要按需求侧的真实需求点整棵展示，默认关闭保持目录精简。
                with_reqs = _to_bool(payload.get("withRequirements"))
                docs = self.store.list_documents(
                    tenant_id, project_id, project_version_id=pv_id, doc_version_id=dv_id
                )
                if with_reqs:
                    for doc in docs:
                        mod_ids = [str(m.get("id") or "") for m in doc.get("modules") or []]
                        mod_ids = [mid for mid in mod_ids if mid]
                        reqs_by_mod = self.store.module_requirements(
                            tenant_id, project_id, str(doc.get("id") or ""), mod_ids
                        )
                        for mod in doc.get("modules") or []:
                            mod["requirements"] = reqs_by_mod.get(str(mod.get("id") or ""), [])
                return {"ok": True, "items": docs, "total": len(docs)}

            if norm == "documents/get":
                doc_id = str(payload.get("id") or payload.get("documentId") or "").strip()
                ver_id = str(payload.get("versionId") or "").strip() or None
                include_text = _to_bool(payload.get("includeText"), default=True)
                doc = self.store.get_document(
                    tenant_id, project_id, doc_id, version_id=ver_id, include_text=include_text
                )
                return {"ok": True, "document": doc}

            if norm == "documents/outline":
                doc_id = str(payload.get("documentId") or payload.get("id") or "").strip()
                ver_id = str(payload.get("versionId") or "").strip() or None
                doc = self.store.get_document(
                    tenant_id, project_id, doc_id, version_id=ver_id, include_text=True
                )
                active = doc.get("activeVersion") or {}
                text = str(active.get("text") or "")
                outline = active.get("outline") or {}
                sections = outline.get("sections") or []
                return {
                    "ok": True,
                    "documentId": doc["id"],
                    "documentName": doc["name"],
                    "docType": doc["docType"],
                    "currentVersion": doc["currentVersion"],
                    "totalChars": len(text),
                    "totalLines": len(text.splitlines()),
                    "modules": [
                        {
                            "id": m["id"],
                            "name": m["name"],
                            "description": str(m.get("description") or "")[:160],
                            "requirementCount": int(m.get("requirementCount") or 0),
                            # 模块版本化标记（t-1120）：所在修订版 / 项目版本 / 首次出现修订版 / 软删除状态。
                            "docVersionId": str(m.get("docVersionId") or ""),
                            "projectVersionId": str(m.get("projectVersionId") or ""),
                            "firstDocVersionId": str(m.get("firstDocVersionId") or ""),
                            "deleted": bool(m.get("deleted")),
                            "deletedAtDocVersionId": str(m.get("deletedAtDocVersionId") or ""),
                        }
                        for m in (doc.get("modules") or [])
                    ],
                    "sections": [
                        {
                            "id": str(s.get("id") or ""),
                            "level": int(s.get("level") or 1),
                            "title": str(s.get("title") or ""),
                            "lineStart": int(s.get("lineStart") or 1),
                            "lineEnd": int(s.get("lineEnd") or 1),
                            "charCount": int(s.get("charCount") or 0),
                            "preview": str(s.get("preview") or "")[:120],
                        }
                        for s in sections[:200]
                    ],
                }

            if norm == "documents/search":
                doc_id = str(payload.get("documentId") or payload.get("id") or "").strip()
                query = str(payload.get("query") or payload.get("keyword") or "").strip()
                if not query:
                    raise StoreError("empty_query", "检索关键词不能为空。")
                ver_id = str(payload.get("versionId") or "").strip() or None
                max_matches = max(1, min(20, int(payload.get("maxMatches") or 8)))
                ctx_lines = max(0, min(8, int(payload.get("contextLines") or 3)))
                doc = self.store.get_document(
                    tenant_id, project_id, doc_id, version_id=ver_id, include_text=True
                )
                active = doc.get("activeVersion") or {}
                lines = str(active.get("text") or "").splitlines()
                sections = (active.get("outline") or {}).get("sections") or []
                terms = [tok.lower() for tok in query.split() if tok.strip()]

                def _section_for_line(line_no_1: int) -> tuple[str, str]:
                    best_id, best_title, best_span = "", "", 10**9
                    for sec in sections:
                        s0 = int(sec.get("lineStart") or 1)
                        s1 = int(sec.get("lineEnd") or len(lines))
                        if s0 <= line_no_1 <= s1 and (s1 - s0) <= best_span:
                            best_span = s1 - s0
                            best_id = str(sec.get("id") or "")
                            best_title = str(sec.get("title") or "")
                    return best_id, best_title

                hit_lines: list[int] = []
                for idx, line in enumerate(lines):
                    low = line.lower()
                    if any(term in low for term in terms):
                        hit_lines.append(idx)

                # Merge overlapping context windows so adjacent hits form coherent snippets
                windows: list[tuple[int, int]] = []
                for hit in hit_lines:
                    w_start = max(0, hit - ctx_lines)
                    w_end = min(len(lines), hit + ctx_lines + 1)
                    if windows and w_start <= windows[-1][1]:
                        windows[-1] = (windows[-1][0], max(windows[-1][1], w_end))
                    else:
                        windows.append((w_start, w_end))

                matches: list[dict[str, Any]] = []
                total_chars = 0
                for w_start, w_end in windows[:max_matches]:
                    snippet = "\n".join(lines[w_start:w_end]).strip()
                    if not snippet:
                        continue
                    if len(snippet) > 1600:
                        snippet = snippet[:1600] + "\n..."
                    if total_chars + len(snippet) > 12000 and matches:
                        break
                    total_chars += len(snippet)
                    sec_id, sec_title = _section_for_line(w_start + 1)
                    matches.append(
                        {
                            "sectionId": sec_id,
                            "sectionTitle": sec_title,
                            "lineStart": w_start + 1,
                            "lineEnd": w_end,
                            "snippet": snippet,
                        }
                    )
                return {
                    "ok": True,
                    "documentId": doc["id"],
                    "documentName": doc["name"],
                    "query": query,
                    "totalMatchingLines": len(hit_lines),
                    "matchCount": len(matches),
                    "matches": matches,
                }

            if norm == "documents/read-section":
                doc_id = str(payload.get("documentId") or payload.get("id") or "").strip()
                ver_id = str(payload.get("versionId") or "").strip() or None
                sec_id_req = str(payload.get("sectionId") or "").strip()
                sec_title_req = str(payload.get("sectionTitle") or "").strip()
                max_chars = max(500, min(14000, int(payload.get("maxChars") or 8000)))
                doc = self.store.get_document(
                    tenant_id, project_id, doc_id, version_id=ver_id, include_text=True
                )
                active = doc.get("activeVersion") or {}
                lines = str(active.get("text") or "").splitlines()
                total_lines = len(lines)
                sections = (active.get("outline") or {}).get("sections") or []

                matched_sec: dict[str, Any] | None = None
                if sec_id_req:
                    matched_sec = next(
                        (s for s in sections if str(s.get("id") or "").strip() == sec_id_req),
                        None,
                    )
                elif sec_title_req:
                    needle = sec_title_req.lower()
                    matched_sec = next(
                        (s for s in sections if str(s.get("title") or "").strip().lower() == needle),
                        None,
                    ) or next(
                        (s for s in sections if needle in str(s.get("title") or "").strip().lower()),
                        None,
                    )

                if matched_sec is not None:
                    l_start = max(1, int(matched_sec.get("lineStart") or 1))
                    l_end = min(total_lines, int(matched_sec.get("lineEnd") or total_lines))
                    resolved_id = str(matched_sec.get("id") or "")
                    resolved_title = str(matched_sec.get("title") or "")
                elif payload.get("lineStart") is not None or payload.get("lineEnd") is not None:
                    l_start = max(1, int(payload.get("lineStart") or 1))
                    l_end = min(total_lines, int(payload.get("lineEnd") or min(total_lines, l_start + 120)))
                    resolved_id = ""
                    resolved_title = f"L{l_start}-L{l_end}"
                elif sec_id_req or sec_title_req:
                    raise StoreError(
                        "section_not_found",
                        f"未找到匹配的文档章节：{sec_id_req or sec_title_req}",
                    )
                else:
                    l_start = 1
                    l_end = total_lines
                    resolved_id = ""
                    resolved_title = doc["name"]

                if total_lines == 0 or l_start > total_lines:
                    content = ""
                    truncated = False
                    actual_end = l_start
                else:
                    raw_slice = "\n".join(lines[l_start - 1 : max(l_start, l_end)])
                    if len(raw_slice) > max_chars:
                        content = raw_slice[:max_chars]
                        truncated = True
                        actual_end = l_start + content.count("\n")
                    else:
                        content = raw_slice
                        truncated = False
                        actual_end = max(l_start, l_end)

                return {
                    "ok": True,
                    "documentId": doc["id"],
                    "documentName": doc["name"],
                    "sectionId": resolved_id,
                    "sectionTitle": resolved_title,
                    "lineStart": l_start,
                    "lineEnd": actual_end,
                    "totalLines": total_lines,
                    "truncated": truncated,
                    "nextLineStart": (actual_end + 1) if (truncated and actual_end < total_lines) else None,
                    "content": content,
                }

            if norm == "documents/versions":
                doc_id = str(payload.get("id") or payload.get("documentId") or "").strip()
                doc = self.store.get_document(tenant_id, project_id, doc_id, include_text=False)
                return {
                    "ok": True,
                    "documentId": doc["id"],
                    "documentName": doc["name"],
                    "currentVersion": doc["currentVersion"],
                    "versions": doc["versions"],
                }

            if norm == "documents/download":
                doc_id = str(payload.get("id") or payload.get("documentId") or "").strip()
                ver_id = str(payload.get("versionId") or "").strip() or None
                offset = int(payload.get("offset") or 0)
                chunk_bytes = int(payload.get("chunkBytes") or 384 * 1024)
                ver = self.store.get_document_version_raw(tenant_id, project_id, doc_id, ver_id)
                chunk = self.store.read_blob_chunk(
                    str(ver["blob_sha256"]), offset=offset, chunk_bytes=chunk_bytes
                )
                return {
                    "ok": True,
                    "filename": str(ver["filename"]),
                    "fileExt": str(ver["file_ext"]),
                    "versionLabel": str(ver["version_label"]),
                    **chunk,
                }

            if norm == "documents/media":
                sha = str(payload.get("sha256") or payload.get("id") or "").strip()
                offset = max(0, int(payload.get("offset") or 0))
                chunk_bytes = max(4096, min(384 * 1024, int(payload.get("chunkBytes") or 384 * 1024)))
                media_chunk = self.store.read_media_chunk(
                    tenant_id, project_id, sha, offset=offset, chunk_bytes=chunk_bytes
                )
                return {"ok": True, **media_chunk}

            if norm == "documents/detect-preview":
                filename, raw = _decode_file_payload(payload)
                mod_level = _parse_module_level(payload.get("moduleLevel"))
                parsed = parse_document_bytes(filename, raw, module_level=mod_level)
                target_doc_id = str(payload.get("documentId") or "").strip()
                diff_info: dict[str, Any] | None = None
                suggested_version = "V1"
                base_version_label = ""
                if target_doc_id:
                    prev = self.store.get_document_version_raw(tenant_id, project_id, target_doc_id)
                    base_version_label = str(prev["version_label"])
                    diff_info = compute_text_diff(
                        str(prev["extracted_text"]), parsed.text, max_rows=200
                    )
                    suggested_version = self.store.suggest_document_version_label(
                        tenant_id, project_id, target_doc_id
                    )
                return {
                    "ok": True,
                    "filename": parsed.filename,
                    "fileExt": parsed.ext,
                    "fileSize": parsed.file_size,
                    "suggestedName": Path(parsed.filename).stem,
                    "suggestedVersion": suggested_version,
                    "baseVersionLabel": base_version_label,
                    "stats": parsed.stats,
                    "headingLevels": parsed.stats.get("headingLevels", []),
                    "activeModuleLevel": parsed.stats.get("activeModuleLevel"),
                    "warnings": parsed.warnings,
                    "detectedModules": [
                        {
                            "moduleIndex": m_idx,
                            "name": m["name"],
                            "description": str(m.get("description") or "")[:120],
                            "headingLevel": m.get("headingLevel"),
                            "lineStart": m.get("lineStart"),
                            "lineEnd": m.get("lineEnd"),
                            "boilerplate": bool(m.get("boilerplate", False)),
                            "requirementCount": len(m.get("requirements") or []),
                            "confidence": m.get("confidence", 90),
                            # Per-module requirement preview is clipped to keep the T1 frame small;
                            # the import selection only needs moduleIndex, so this never drops modules.
                            "requirements": [
                                {
                                    "reqIndex": r_idx,
                                    "title": str(r.get("title") or "")[:100],
                                    "priority": str(r.get("priority") or "P1"),
                                    "acceptanceCount": len(r.get("acceptanceCriteria") or []),
                                    "sourceRef": str(r.get("sourceRef") or "")[:60],
                                }
                                for r_idx, r in enumerate((m.get("requirements") or [])[:20])
                            ],
                        }
                        # Return EVERY parsed module: capping this list (formerly [:80]) silently hid
                        # modules past the cap from the preview, and since the UI builds selectedModules
                        # from detectedModules, those modules were dropped on import (WHTEST-1100).
                        for m_idx, m in enumerate(parsed.modules)
                    ],
                    "diff": (
                        {
                            "addedLines": diff_info["addedLines"],
                            "removedLines": diff_info["removedLines"],
                            "unchangedLines": diff_info["unchangedLines"],
                            "changeRatio": diff_info["changeRatio"],
                            "changeKind": diff_info["changeKind"],
                            "suggestedVersionBump": diff_info["suggestedVersionBump"],
                            "sectionChanges": diff_info["sectionChanges"],
                            "sampleChangesText": diff_info["sampleChangesText"],
                        }
                        if diff_info
                        else None
                    ),
                }

            if norm == "documents/import":
                filename, raw = _decode_file_payload(payload)
                mod_level = _parse_module_level(payload.get("moduleLevel"))
                parsed = parse_document_bytes(filename, raw, module_level=mod_level)
                selected_mods = _filter_selected_modules(parsed.modules, payload.get("selectedModules"))
                sha = self.store.save_blob(raw)
                self.store.save_media_items(tenant_id, project_id, parsed.media)
                name = str(payload.get("name") or Path(parsed.filename).stem).strip()
                doc_type = str(payload.get("docType") or "PRD").strip()
                version_label = str(payload.get("versionLabel") or "V1").strip()
                pv_id = str(payload.get("projectVersionId") or "").strip()
                pv_name = str(payload.get("projectVersionName") or "").strip()
                auto_mods = bool(payload.get("autoSplitModules", True))
                auto_reqs = bool(payload.get("autoSplitRequirements", True))
                change_note = str(payload.get("changeNote") or "").strip()
                res = self.store.import_document(
                    tenant_id=tenant_id,
                    project_id=project_id,
                    project_version_id=pv_id,
                    project_version_name=pv_name,
                    name=name,
                    doc_type=doc_type,
                    version_label=version_label,
                    filename=parsed.filename,
                    file_ext=parsed.ext,
                    file_size=parsed.file_size,
                    blob_sha256=sha,
                    extracted_text=parsed.text,
                    outline=parsed.to_outline_dict(),
                    uploader=actor,
                    auto_split_modules=auto_mods,
                    auto_split_requirements=auto_reqs,
                    selected_modules=selected_mods,
                    change_note=change_note,
                )
                return {"ok": True, "warnings": parsed.warnings, **res}

            if norm == "documents/upload-version":
                doc_id = str(payload.get("documentId") or payload.get("id") or "").strip()
                filename, raw = _decode_file_payload(payload)
                mod_level = _parse_module_level(payload.get("moduleLevel"))
                parsed = parse_document_bytes(filename, raw, module_level=mod_level)
                selected_mods = _filter_selected_modules(parsed.modules, payload.get("selectedModules"))
                prev = self.store.get_document_version_raw(tenant_id, project_id, doc_id)
                diff = compute_text_diff(str(prev["extracted_text"]), parsed.text, max_rows=200)
                sha = self.store.save_blob(raw)
                self.store.save_media_items(tenant_id, project_id, parsed.media)
                version_label = str(payload.get("versionLabel") or "").strip()
                pv_id = payload.get("projectVersionId")
                pv_name = payload.get("projectVersionName")
                change_note = str(payload.get("changeNote") or "").strip()
                ai_change_summary = str(payload.get("aiChangeSummary") or "").strip()
                auto_split_new = bool(payload.get("autoSplitNewModules", False))
                auto_split_reqs = bool(payload.get("autoSplitRequirements", True))
                res = self.store.upload_document_version(
                    tenant_id=tenant_id,
                    project_id=project_id,
                    document_id=doc_id,
                    version_label=version_label,
                    project_version_id=str(pv_id) if pv_id is not None else None,
                    project_version_name=str(pv_name) if pv_name is not None else None,
                    filename=parsed.filename,
                    file_ext=parsed.ext,
                    file_size=parsed.file_size,
                    blob_sha256=sha,
                    extracted_text=parsed.text,
                    outline=parsed.to_outline_dict(),
                    change_note=change_note,
                    change_ratio=diff["changeRatio"],
                    change_kind=diff["changeKind"],
                    ai_change_summary=ai_change_summary,
                    uploader=actor,
                    auto_split_new_modules=auto_split_new,
                    auto_split_requirements=auto_split_reqs,
                    selected_modules=selected_mods,
                )
                return {"ok": True, "warnings": parsed.warnings, "diffSummary": {
                    "addedLines": diff["addedLines"],
                    "removedLines": diff["removedLines"],
                    "changeRatio": diff["changeRatio"],
                    "changeKind": diff["changeKind"],
                    "sectionChanges": diff["sectionChanges"],
                }, **res}

            if norm == "documents/update":
                doc_id = str(payload.get("id") or payload.get("documentId") or "").strip()
                doc = self.store.update_document(
                    tenant_id,
                    project_id,
                    doc_id,
                    name=payload.get("name") if "name" in payload else None,
                    doc_type=payload.get("docType") if "docType" in payload else None,
                    version_label=payload.get("versionLabel") if "versionLabel" in payload else None,
                    project_version_id=(
                        str(payload["projectVersionId"])
                        if "projectVersionId" in payload and payload["projectVersionId"] is not None
                        else None
                    ),
                    project_version_name=(
                        str(payload.get("projectVersionName") or "")
                        if "projectVersionId" in payload and payload["projectVersionId"] is not None
                        else None
                    ),
                )
                return {"ok": True, "document": doc}

            if norm == "documents/delete":
                doc_id = str(payload.get("id") or payload.get("documentId") or "").strip()
                res = self.store.delete_document(tenant_id, project_id, doc_id)
                return {"ok": True, **res}

            if norm == "documents/version-delete":
                # 删除文档的一个历史版本（WHTEST-1259）：至少保留一个版本；删最新版时把文档上的
                # 最新版镜像字段对齐到剩余的最新版本。需求点与模块不随版本删除。
                doc_id = str(payload.get("id") or payload.get("documentId") or "").strip()
                ver_id = str(payload.get("versionId") or "").strip()
                if not doc_id:
                    raise StoreError("invalid_request", "缺少待操作的文档。")
                if not ver_id:
                    raise StoreError("invalid_request", "缺少要删除的文档版本。")
                res = self.store.delete_document_version(tenant_id, project_id, doc_id, ver_id)
                document = self.store.get_document(tenant_id, project_id, doc_id, include_text=False)
                return {"ok": True, **res, "document": document}

            if norm == "documents/diff":
                doc_id = str(payload.get("documentId") or payload.get("id") or "").strip()
                from_ver_id = str(payload.get("fromVersionId") or "").strip()
                to_ver_id = str(payload.get("toVersionId") or "").strip()
                doc = self.store.get_document(tenant_id, project_id, doc_id, include_text=False)
                versions = doc["versions"]
                if len(versions) < 2:
                    raise StoreError("diff_requires_two_versions", "该文档仅有 1 个版本，暂无法进行版本对比。")
                if not to_ver_id:
                    to_ver_id = versions[0]["id"]
                if not from_ver_id:
                    from_ver_id = next((v["id"] for v in versions if v["id"] != to_ver_id), versions[1]["id"])
                v_from = self.store.get_document_version_raw(tenant_id, project_id, doc_id, from_ver_id)
                v_to = self.store.get_document_version_raw(tenant_id, project_id, doc_id, to_ver_id)
                diff = compute_text_diff(str(v_from["extracted_text"]), str(v_to["extracted_text"]))
                return {
                    "ok": True,
                    "documentId": doc_id,
                    "documentName": doc["name"],
                    "fromVersion": {
                        "id": str(v_from["id"]),
                        "versionLabel": str(v_from["version_label"]),
                        "createdAt": str(v_from["created_at"]),
                    },
                    "toVersion": {
                        "id": str(v_to["id"]),
                        "versionLabel": str(v_to["version_label"]),
                        "createdAt": str(v_to["created_at"]),
                    },
                    "diff": diff,
                }

            # ---------- Modules ----------
            if norm == "modules/create":
                doc_id = str(payload.get("documentId") or "").strip()
                name = str(payload.get("name") or "").strip()
                desc = str(payload.get("description") or "").strip()
                mod = self.store.create_module(tenant_id, project_id, doc_id, name=name, description=desc)
                return {"ok": True, "module": mod}

            # WHTEST-1345：模块行编辑 / 删除——此前只有 create，页面没有改名与删除能力。
            if norm == "modules/update":
                mod_id = str(payload.get("id") or "").strip()
                if not mod_id:
                    raise StoreError("invalid_request", "缺少模块 ID。")
                name_arg = payload.get("name")
                desc_arg = payload.get("description")
                mod = self.store.update_module(
                    tenant_id,
                    project_id,
                    mod_id,
                    name=None if name_arg is None else str(name_arg),
                    description=None if desc_arg is None else str(desc_arg),
                )
                return {"ok": True, "module": mod}

            if norm == "modules/delete":
                mod_id = str(payload.get("id") or "").strip()
                if not mod_id:
                    raise StoreError("invalid_request", "缺少模块 ID。")
                deleted = self.store.delete_module(tenant_id, project_id, mod_id)
                return {"ok": True, "deleted": deleted}

            if norm == "modules/apply-ai-split":
                doc_id = str(payload.get("documentId") or "").strip()
                ver_id = str(payload.get("versionId") or "").strip()
                modules_spec = payload.get("modules")
                removed_ids = (
                    [str(x).strip() for x in payload.get("removedReqIds") if str(x).strip()]
                    if isinstance(payload.get("removedReqIds"), list)
                    else []
                )
                if not isinstance(modules_spec, list):
                    modules_spec = []
                if not modules_spec and not removed_ids:
                    raise StoreError("empty_modules", "请至少选择一个要写入或归档的模块/需求。")
                create_reqs = bool(payload.get("createRequirements", True))
                res = self.store.apply_ai_split(
                    tenant_id,
                    project_id,
                    doc_id,
                    modules_spec=modules_spec,
                    actor=actor,
                    create_requirements=create_reqs,
                    version_id=ver_id,
                    removed_req_ids=removed_ids,
                    # t-1345：整份文档范围的拆解运行（对话工具 moduleIds 为空自动切批）随批
                    # 带 documentScope=True——store 侧把旧修订版变更标记的清除范围放开到
                    # 全文档；指定模块的部分拆分不带该字段，维持只清本批写入模块的口径。
                    whole_document=bool(payload.get("documentScope") or False),
                )
                return {"ok": True, **res}

            # ---------- Requirements ----------
            if norm == "requirements/source-text":
                raw_ids = payload.get("requirementIds")
                if isinstance(raw_ids, str):
                    raw_ids = [raw_ids]
                if not isinstance(raw_ids, list):
                    raise StoreError("invalid_request", "请提供需求 ID 列表。")
                try:
                    max_chars = int(payload.get("maxCharsPerRequirement") or SOURCE_TEXT_DEFAULT_CHARS)
                except (TypeError, ValueError):
                    max_chars = SOURCE_TEXT_DEFAULT_CHARS
                res = self.store.requirement_source_texts(
                    tenant_id,
                    project_id,
                    [str(item or "").strip() for item in raw_ids],
                    max_chars_per_requirement=max_chars,
                )
                return {"ok": True, **res}

            if norm == "requirements/coords":
                raw_ids = payload.get("requirementIds")
                if isinstance(raw_ids, str):
                    raw_ids = [raw_ids]
                if not isinstance(raw_ids, list):
                    raise StoreError("invalid_request", "请提供需求 ID 列表。")
                res = self.store.requirement_coords(
                    tenant_id,
                    project_id,
                    [str(item or "").strip() for item in raw_ids],
                )
                return {"ok": True, **res}

            if norm == "requirements/ack-changes":
                # 消费方（测试用例插件）为其（重新）生成过用例的需求清除 new / modified 修订
                # 标记：变更标记是「待处理」提示，已处理就停。deleted 与归档行不动。
                raw_ids = payload.get("requirementIds")
                if isinstance(raw_ids, str):
                    raw_ids = [raw_ids]
                if not isinstance(raw_ids, list):
                    raise StoreError("invalid_request", "请提供需求 ID 列表。")
                res = self.store.acknowledge_changes(
                    tenant_id,
                    project_id,
                    [str(item or "").strip() for item in raw_ids],
                )
                return {"ok": True, **res}

            if norm == "requirements/list":
                res = self.store.list_requirements(
                    tenant_id,
                    project_id,
                    project_version_id=str(payload.get("projectVersionId") or "").strip() or None,
                    document_id=str(payload.get("documentId") or "").strip() or None,
                    doc_version_id=str(payload.get("docVersionId") or "").strip() or None,
                    module_id=str(payload.get("moduleId") or "").strip() or None,
                    priority=str(payload.get("priority") or "").strip().upper() or None,
                    review_status=str(payload.get("reviewStatus") or "").strip() or None,
                    change_tag=str(payload.get("changeTag") or "").strip() or None,
                    keyword=str(payload.get("keyword") or "").strip() or None,
                    archived=_to_bool(payload.get("archived"), default=False),
                    ids=_to_id_batch(payload.get("ids")),
                    page=int(payload.get("page") or 1),
                    page_size=int(payload.get("pageSize") or 10),
                    sort_by=str(payload.get("sortBy") or "").strip(),
                    sort_dir=str(payload.get("sortDir") or "").strip(),
                )
                return {"ok": True, **res}

            if norm == "requirements/get":
                req_id = str(payload.get("id") or payload.get("requirementId") or "").strip() or None
                code = str(payload.get("code") or "").strip() or None
                req = self.store.get_requirement(tenant_id, project_id, req_id=req_id, code=code)
                return {"ok": True, "requirement": req}

            if norm == "requirements/create":
                raw_ac = payload.get("acceptanceCriteria")
                if isinstance(raw_ac, str):
                    ac_list = [ln.strip() for ln in raw_ac.splitlines() if ln.strip()]
                elif isinstance(raw_ac, list):
                    ac_list = [str(x).strip() for x in raw_ac if str(x).strip()]
                else:
                    ac_list = []
                raw_tags = payload.get("tags")
                if isinstance(raw_tags, str):
                    tag_list = [t.strip() for t in raw_tags.replace("，", ",").split(",") if t.strip()]
                elif isinstance(raw_tags, list):
                    tag_list = [str(t).strip() for t in raw_tags if str(t).strip()]
                else:
                    tag_list = []
                req = self.store.create_requirement(
                    tenant_id=tenant_id,
                    project_id=project_id,
                    title=str(payload.get("title") or ""),
                    description=str(payload.get("description") or ""),
                    acceptance_criteria=ac_list,
                    priority=str(payload.get("priority") or "P1"),
                    owner=str(payload.get("owner") or actor),
                    document_id=str(payload.get("documentId") or "").strip() or None,
                    doc_version_id=str(payload.get("docVersionId") or "").strip(),
                    module_id=str(payload.get("moduleId") or "").strip() or None,
                    project_version_id=str(payload.get("projectVersionId") or ""),
                    project_version_name=str(payload.get("projectVersionName") or ""),
                    source_ref=str(payload.get("sourceRef") or ""),
                    tags=tag_list,
                    actor=actor,
                    idempotent=_to_bool(payload.get("idempotent"), default=False),
                    # t-1119：创建可显式声明变更标记（new / modified）；不带该字段仍按 new，页面兼容不变。
                    change_tag=str(payload.get("changeTag") or "").strip(),
                )
                return {"ok": True, "requirement": req}

            if norm == "requirements/update":
                req_id = str(payload.get("id") or payload.get("requirementId") or "").strip()
                req = self.store.update_requirement(
                    tenant_id, project_id, req_id, changes=payload, actor=actor
                )
                return {"ok": True, "requirement": req}

            if norm == "requirements/archive":
                req_id = str(payload.get("id") or payload.get("requirementId") or "").strip()
                req = self.store.set_requirement_archived(
                    tenant_id, project_id, req_id, archived=True, actor=actor
                )
                return {"ok": True, "requirement": req}

            if norm == "requirements/restore":
                req_id = str(payload.get("id") or payload.get("requirementId") or "").strip()
                req = self.store.set_requirement_archived(
                    tenant_id, project_id, req_id, archived=False, actor=actor
                )
                return {"ok": True, "requirement": req}

            if norm == "requirements/delete":
                req_id = str(payload.get("id") or payload.get("requirementId") or "").strip()
                res = self.store.delete_requirement(tenant_id, project_id, req_id)
                return {"ok": True, **res}

            if norm == "requirements/batch":
                ids = payload.get("ids") if isinstance(payload.get("ids"), list) else []
                batch_action = str(payload.get("batchAction") or payload.get("op") or "").strip()
                if batch_action == "assign_version":
                    val = str(payload.get("projectVersionId") or payload.get("value") or "").strip()
                    extra_name = str(payload.get("projectVersionName") or "").strip()
                else:
                    val = str(payload.get("value") or "").strip()
                    extra_name = ""
                note = str(payload.get("note") or "").strip()
                res = self.store.batch_update_requirements(
                    tenant_id,
                    project_id,
                    ids=ids,
                    action=batch_action,
                    value=val,
                    extra_name=extra_name,
                    note=note,
                    actor=actor,
                )
                return {"ok": True, **res}

            # ---------- Document & Requirement Reviews ----------
            if norm == "documents/review/get":
                doc_id = str(payload.get("documentId") or payload.get("id") or "").strip()
                return {"ok": True, **self.store.get_document_review(tenant_id, project_id, doc_id)}

            if norm == "documents/review/export":
                doc_id = str(payload.get("documentId") or payload.get("id") or "").strip()
                fmt = str(payload.get("format") or "html").strip().lower()
                lang = str(payload.get("language") or "zh").strip()
                report = self.store.get_document_review(tenant_id, project_id, doc_id)
                if not report.get("review"):
                    raise StoreError("review_not_found", "该文档尚未生成评审报告，无法导出。")
                try:
                    exported = export_document_review(report, fmt=fmt, language=lang)
                except ValueError as exc:
                    code = str(exc) or "invalid_export_format"
                    msg = (
                        "不支持的导出格式，仅支持 html / md / csv。"
                        if code == "invalid_export_format"
                        else "该文档尚未生成评审报告，无法导出。"
                    )
                    raise StoreError(code, msg) from exc
                return {"ok": True, **exported}

            if norm == "documents/review/apply-ai":
                doc_id = str(payload.get("documentId") or payload.get("id") or "").strip()
                model_name = str(payload.get("model") or "").strip()
                lang = str(payload.get("language") or "zh")
                merge_existing = bool(payload.get("mergeExisting"))
                raw_dim_results = payload.get("dimensionResults")
                failed_dims: list[dict[str, str]] = []
                replaced_names: list[str] = []
                replaced_ids: list[str] = []
                if isinstance(raw_dim_results, list) and raw_dim_results:
                    parsed_items: list[dict[str, Any]] = []
                    for entry in raw_dim_results:
                        if not isinstance(entry, dict):
                            continue
                        dim_id = str(entry.get("dimensionId") or entry.get("id") or "").strip()[:80]
                        dim_name = str(entry.get("dimensionName") or entry.get("name") or "").strip()[:80]
                        if dim_name:
                            replaced_names.append(dim_name)
                        if dim_id:
                            replaced_ids.append(dim_id)
                        entry_err = str(entry.get("error") or "").strip()
                        raw_entry_text = str(entry.get("rawText") or "").strip()
                        if entry_err and not raw_entry_text:
                            failed_dims.append(
                                {"id": dim_id, "name": dim_name or "未命名维度", "error": entry_err}
                            )
                            continue
                        try:
                            parsed_items.append(
                                parse_single_dim_review_ai_response(
                                    raw_entry_text,
                                    dimension_name=dim_name,
                                    dimension_id=dim_id,
                                )
                            )
                        except AiResponseParseError as exc:
                            failed_dims.append(
                                {"id": dim_id, "name": dim_name or "未命名维度", "error": exc.message}
                            )
                    if not parsed_items:
                        first_err = failed_dims[0]["error"] if failed_dims else "所有维度的模型输出均无法解析。"
                        raise AiResponseParseError(first_err)
                    parsed = merge_dimension_review_results(
                        parsed_items,
                        failed_dimensions=failed_dims,
                        language=lang,
                    )
                else:
                    raw_text = str(payload.get("rawText") or "")
                    parsed = parse_doc_review_ai_response(raw_text, language=lang)

                truncated_repaired = bool(parsed.get("truncatedRepaired"))
                if merge_existing and isinstance(raw_dim_results, list) and raw_dim_results:
                    res = self.store.merge_document_ai_review_dimensions(
                        tenant_id,
                        project_id,
                        doc_id,
                        updated_checklist=parsed["checklist"],
                        updated_issues=parsed["issues"],
                        replaced_dimension_names=replaced_names,
                        replaced_dimension_ids=replaced_ids,
                        model_name=model_name,
                        actor=actor,
                        language=lang,
                    )
                    return {
                        "ok": True,
                        **res,
                        "failedDimensions": failed_dims,
                        "merged": True,
                        "truncatedRepaired": truncated_repaired,
                    }

                res = self.store.save_document_ai_review(
                    tenant_id,
                    project_id,
                    doc_id,
                    conclusion=parsed["conclusion"],
                    summary=parsed["summary"],
                    model_name=model_name,
                    checklist=parsed["checklist"],
                    issues=parsed["issues"],
                    actor=actor,
                    score=parsed.get("score"),
                )
                return {
                    "ok": True,
                    **res,
                    "failedDimensions": failed_dims,
                    "truncatedRepaired": truncated_repaired,
                }

            if norm == "ai/parse-doc-dedupe":
                # 去重末位收口：确定性校验（编号存在 / 无合并环 / 结构合法）+ 落库到本次评审行。
                # 模型只产「合并分组」文本，展示清单由 apply_doc_dedupe_view 按编号派生，不经手内容。
                doc_id = str(payload.get("documentId") or "").strip()
                raw_text = str(payload.get("rawText") or "")
                model_name = str(payload.get("model") or "").strip()
                report = self.store.get_document_review(tenant_id, project_id, doc_id)
                review = report.get("review")
                if not review:
                    raise StoreError("review_not_found", "该文档尚未生成评审报告，无法去重。")
                issues = report.get("issues") or []
                parsed = parse_doc_dedupe_ai_response(raw_text, issues=issues)
                saved = self.store.save_document_review_dedupe(
                    tenant_id,
                    project_id,
                    doc_id,
                    groups=parsed["groups"],
                    model_name=model_name,
                )
                view_issues, merged_total = apply_doc_dedupe_view(
                    saved["issues"], saved["review"].get("dedupe")
                )
                return {
                    "ok": True,
                    "documentId": doc_id,
                    "document": saved["document"],
                    "review": saved["review"],
                    "issues": saved["issues"],
                    "issuesView": view_issues,
                    "mergedCount": merged_total,
                    "history": saved["history"],
                }

            if norm in (
                "documents/review/issue-update",
                "reviews/issues/update",
            ):
                issue_id = str(payload.get("issueId") or payload.get("id") or "").strip()
                state = str(payload.get("state") or "resolved").strip()
                resolution_note = str(payload.get("resolutionNote") or payload.get("note") or "").strip()
                issue = self.store.update_issue_state(
                    tenant_id,
                    project_id,
                    issue_id,
                    state=state,
                    resolution_note=resolution_note,
                    actor=actor,
                )
                return {"ok": True, "issue": issue}

            if norm == "reviews/issues/list":
                raw_page = payload.get("page")
                raw_page_size = payload.get("pageSize")
                res = self.store.list_review_issues(
                    tenant_id,
                    project_id,
                    project_version_id=payload.get("projectVersionId"),
                    document_id=payload.get("documentId"),
                    module_id=payload.get("moduleId"),
                    requirement_id=payload.get("requirementId"),
                    scope=payload.get("scope"),
                    severity=payload.get("severity"),
                    state=payload.get("state"),
                    keyword=payload.get("keyword"),
                    page=int(raw_page) if raw_page not in (None, "") else None,
                    page_size=int(raw_page_size) if raw_page_size not in (None, "") else None,
                    limit=int(payload.get("limit") or 200),
                )
                return {"ok": True, **res}

            if norm == "documents/review/issue-to-req":
                issue_id = str(payload.get("issueId") or payload.get("id") or "").strip()
                mod_id = str(payload.get("moduleId") or "").strip() or None
                res = self.store.convert_issue_to_requirement(
                    tenant_id, project_id, issue_id, module_id=mod_id, actor=actor
                )
                return {"ok": True, **res}

            # ---------- Project Review Dimensions ----------
            if norm == "review-dimensions/list":
                lang = str(payload.get("language") or "zh")
                items = self.store.list_review_dimensions(tenant_id, project_id, language=lang)
                concurrency = self.store.get_review_concurrency(tenant_id, project_id)
                return {"ok": True, "items": items, "concurrency": concurrency}

            if norm == "review-dimensions/set-config":
                concurrency = self.store.set_review_concurrency(
                    tenant_id, project_id, payload.get("concurrency")
                )
                return {"ok": True, "concurrency": concurrency}

            if norm == "review-dimensions/create":
                res = self.store.create_review_dimension(
                    tenant_id,
                    project_id,
                    name=str(payload.get("name") or ""),
                    description=str(payload.get("description") or ""),
                    enabled=_to_bool(payload.get("enabled"), default=True),
                    language=str(payload.get("language") or "zh"),
                )
                return {"ok": True, **res}

            if norm == "review-dimensions/update":
                dim_id = str(payload.get("id") or payload.get("dimensionId") or "").strip()
                res = self.store.update_review_dimension(
                    tenant_id,
                    project_id,
                    dim_id,
                    name=str(payload["name"]) if "name" in payload and payload["name"] is not None else None,
                    description=(
                        str(payload["description"])
                        if "description" in payload and payload["description"] is not None
                        else None
                    ),
                    enabled=_to_bool(payload["enabled"]) if "enabled" in payload and payload["enabled"] is not None else None,
                    sort_order=(
                        int(payload["sortOrder"])
                        if "sortOrder" in payload and payload["sortOrder"] is not None
                        else None
                    ),
                )
                return {"ok": True, **res}

            if norm == "review-dimensions/delete":
                dim_id = str(payload.get("id") or payload.get("dimensionId") or "").strip()
                res = self.store.delete_review_dimension(tenant_id, project_id, dim_id)
                return {"ok": True, **res}

            if norm == "review-dimensions/reset":
                lang = str(payload.get("language") or "zh")
                res = self.store.reset_review_dimensions(tenant_id, project_id, language=lang)
                concurrency = self.store.get_review_concurrency(tenant_id, project_id)
                return {"ok": True, **res, "concurrency": concurrency}

            # ---------- AI Prompt Preparation & Parsing Helpers ----------
            if norm == "ai/prepare-split":
                doc_id = str(payload.get("documentId") or "").strip()
                ver_id_req = str(payload.get("versionId") or "").strip()
                base_ver_id_req = str(payload.get("baseVersionId") or "").strip()
                mod_id = str(payload.get("moduleId") or "").strip()
                mode_req = str(payload.get("mode") or "full").strip().lower()
                if mode_req not in ("full", "incremental", "auto"):
                    mode_req = "full"
                lang = str(payload.get("language") or "zh")

                ver_raw = self.store.get_document_version_raw(
                    tenant_id, project_id, doc_id, ver_id_req or None
                )
                target_ver_id = str(ver_raw["id"])
                target_ver_label = str(ver_raw["version_label"] or "")
                target_pv_name = str(ver_raw["project_version_name"] or "") or "-"
                doc = self.store.get_document(
                    tenant_id, project_id, doc_id, version_id=target_ver_id, include_text=False
                )
                active = doc.get("activeVersion") or {}
                versions = list(doc.get("versions") or [])

                prev_ver: dict[str, Any] | None = None
                if base_ver_id_req and base_ver_id_req != target_ver_id:
                    prev_ver = next((v for v in versions if v["id"] == base_ver_id_req), None)
                if prev_ver is None and len(versions) >= 2:
                    idx_cur = next(
                        (i for i, v in enumerate(versions) if v["id"] == target_ver_id), -1
                    )
                    if idx_cur >= 0 and idx_cur + 1 < len(versions):
                        prev_ver = versions[idx_cur + 1]

                effective_mode = (
                    "incremental"
                    if prev_ver is not None and mode_req in ("incremental", "auto")
                    else "full"
                )

                full_text = str(ver_raw["extracted_text"] or "")
                if not full_text.strip():
                    raise StoreError("empty_document_text", "文档正文为空，无法进行 AI 需求拆分。")
                doc_modules = list(doc.get("modules") or [])
                existing_names = [str(m["name"]) for m in doc_modules]
                # WHTEST-1347：模块批次（带 moduleId）的目标模块名——prepare 提示词范围与
                # parse 侧候选范围校验都按它收口（parse-only 步骤也会用到，需先于它定义）。
                scoped_module_name = ""
                if mod_id:
                    _scoped_mod = next((m for m in doc_modules if str(m["id"]) == mod_id), None)
                    if _scoped_mod is not None:
                        scoped_module_name = str(_scoped_mod["name"])

                # Load the FULL existing active requirement baseline (optionally narrowed by module)
                # so impacted-requirement lookups never drop items past a fixed page cap (WHTEST-1039).
                existing_reqs: list[dict[str, Any]] = []
                baseline_total = 0
                baseline_truncated = False
                if effective_mode == "incremental" or payload.get("parseRawText") is not None:
                    # t-1025：拆解基线只含活跃需求——「已删除」存档行不进提示词清单、也不参与
                    # 编号匹配（对已删除行再次软删 / 原地更新都没有意义，宁漏勿错）。
                    existing_reqs, baseline_total, baseline_truncated = self._load_baseline_requirements(
                        tenant_id, project_id, document_id=doc_id, module_id=mod_id or None,
                        active_only=True,
                    )
                existing_reqs_by_code = {
                    str(r.get("code") or "").strip().upper(): r
                    for r in existing_reqs
                    if str(r.get("code") or "").strip()
                }

                # Parse-only step
                if payload.get("parseRawText") is not None:
                    existing_low = {n.lower() for n in existing_names}
                    if effective_mode == "incremental" and prev_ver is not None:
                        parsed_inc = parse_incremental_split_ai_response(
                            str(payload.get("parseRawText") or ""),
                            existing_reqs_by_code=existing_reqs_by_code,
                            language=lang,
                        )
                        # WHTEST-1347：增量解析同样按模块批次收口——候选带模块名，
                        # 模块批次里混进其它模块名的候选一律丢弃，绝不借壳入库。
                        if scoped_module_name:
                            parsed_inc["candidates"] = [
                                c
                                for c in parsed_inc["candidates"]
                                if _candidate_in_split_scope(str(c.get("name") or ""), scoped_module_name)
                            ]
                        for cand in parsed_inc["candidates"]:
                            cand["alreadyExists"] = cand["name"].lower() in existing_low
                        return {
                            "ok": True,
                            "mode": "incremental",
                            "documentId": doc_id,
                            "documentName": doc["name"],
                            "versionId": target_ver_id,
                            "versionLabel": target_ver_label,
                            "baseVersionId": str(prev_ver["id"]),
                            "baseVersionLabel": str(prev_ver["versionLabel"]),
                            "impactSummary": parsed_inc["impactSummary"],
                            "existingModuleCount": len(existing_names),
                            "candidates": parsed_inc["candidates"],
                            "removedRequirements": parsed_inc["removedRequirements"],
                            # t-1025：deleted 编号未命中活跃基线的条目——跳过但如实上报给调用方
                            "unmatchedDeleted": parsed_inc.get("unmatchedDeleted", []),
                            "truncatedRepaired": bool(parsed_inc.get("truncatedRepaired")),
                            "truncatedLists": bool(parsed_inc.get("truncatedLists")),
                            "baselineTruncated": baseline_truncated,
                            "existingReqTotal": baseline_total,
                        }

                    candidates = parse_split_ai_response(str(payload.get("parseRawText") or ""))
                    # WHTEST-1347：模块批次的 parse 范围校验——模型输出不可信，模块批次里
                    # 混进其它模块名的候选一律丢弃（那些模块由各自的批次负责），绝不借壳入库。
                    if scoped_module_name:
                        candidates = [
                            c
                            for c in candidates
                            if _candidate_in_split_scope(str(c.get("name") or ""), scoped_module_name)
                        ]
                    for cand in candidates:
                        cand["alreadyExists"] = cand["name"].lower() in existing_low
                    return {
                        "ok": True,
                        "mode": "full",
                        "documentId": doc_id,
                        "documentName": doc["name"],
                        "versionId": target_ver_id,
                        "versionLabel": target_ver_label,
                        "existingModuleCount": len(existing_names),
                        "candidates": candidates,
                        "removedRequirements": [],
                        "baselineTruncated": baseline_truncated,
                        "existingReqTotal": baseline_total,
                    }

                # Focus prompt on chosen split module (or all split modules)
                # WHTEST-1634：整份拆分范围与对话侧 _active_outline_modules 同口径——升版对账
                # 打「已删除」的模块不进 targetModules / 分批计划（已移除模块在当前修订版没有
                # 章节正文，整批只会拆出空候选并白白占用批次）；模块批次（带 moduleId）不受影响。
                active_doc_modules = [m for m in doc_modules if not bool(m.get("deleted"))]
                target_modules = [str(m["name"]) for m in active_doc_modules]
                # 与 targetModules 逐项对齐的模块 id：页面「全部模块」按模块分批拆解时据此逐个模块取提示词
                target_module_ids = [str(m["id"]) for m in active_doc_modules]
                scoped_text = full_text
                outline = active.get("outline") or {}
                outline_sections = outline.get("sections") or []
                outline_modules = outline.get("modules") or []
                full_lines = full_text.splitlines()

                def _module_line_range(mod_name_str: str) -> tuple[int, int] | None:
                    """Chapter line range of a split module: by heading title, else by the parsed outline module.
                    Same-named headings are split under a "parent / heading" name that no section title
                    carries, so the outline module (which keeps the parser's line range) is the fallback.
                    """
                    sec = next(
                        (
                            s
                            for s in outline_sections
                            if _candidate_in_split_scope(str(s.get("title") or ""), mod_name_str)
                        ),
                        None,
                    )
                    if sec is None:
                        sec = next(
                            (m for m in outline_modules if _candidate_in_split_scope(str(m.get("name") or ""), mod_name_str)),
                            None,
                        )
                    if sec is None:
                        return None
                    return (
                        max(1, int(sec.get("lineStart") or 1)),
                        min(len(full_lines), int(sec.get("lineEnd") or len(full_lines))),
                    )

                def _match_section_text(mod_name_str: str) -> str:
                    line_range = _module_line_range(mod_name_str)
                    if line_range is None:
                        return ""
                    return "\n".join(full_lines[line_range[0] - 1 : line_range[1]]).strip()

                is_partial_scope = False
                if mod_id:
                    target_mod = next((m for m in doc_modules if str(m["id"]) == mod_id), None)
                    if target_mod is not None:
                        mod_name = str(target_mod["name"])
                        target_modules = [mod_name]
                        target_module_ids = [str(target_mod["id"])]
                        sliced = _match_section_text(mod_name)
                        # WHTEST-1347：只有标题没有正文的章节等同无内容——剥掉标题行后为空
                        # 也按「无可拆解正文」处理（裸标题不是可拆解的功能点来源）。
                        sliced_body = "\n".join(
                            line for line in sliced.splitlines() if not line.lstrip().startswith("#")
                        ).strip()
                        if sliced and sliced_body:
                            scoped_text = sliced
                            is_partial_scope = True
                        else:
                            # WHTEST-1347：章节定位失败 / 章节正文为空时不再回退整份文档——
                            # 整份正文配上单模块目标会让模型把别的模块内容拆进本模块
                            # （实际该模块无需求点却拆出了需求点）。交给提示词如实声明
                            # 「该模块没有可拆解的章节正文」，按约束输出空 requirements。
                            scoped_text = ""
                            is_partial_scope = True
                elif existing_names and outline_sections:
                    slices = [s for name in existing_names if (s := _match_section_text(name))]
                    if slices:
                        scoped_text = "\n\n".join(slices)
                        is_partial_scope = len(scoped_text) < len(full_text)

                outline_map = self._format_outline_map(outline_sections, lang)
                doc_budget = self._resolve_doc_char_budget(payload)

                if effective_mode == "incremental" and prev_ver is not None:
                    prev_raw = self.store.get_document_version_raw(
                        tenant_id, project_id, doc_id, str(prev_ver["id"])
                    )
                    base_pv_name = str(prev_raw.get("project_version_name") or "") or "-"
                    doc_diff = compute_text_diff(str(prev_raw["extracted_text"] or ""), full_text)
                    sc = doc_diff.get("sectionChanges") or {}
                    changed_titles_raw = list(sc.get("added") or []) + list(sc.get("modified") or [])
                    changed_titles_norm = {
                        re.sub(r"\s*\(#\d+\)\s*$", "", str(t or "")).strip().lower()
                        for t in changed_titles_raw
                        if str(t or "").strip()
                    }
                    changed_slices: list[str] = []
                    lines_all = full_text.splitlines()
                    target_range = (
                        _module_line_range(target_modules[0]) if mod_id and target_modules else None
                    )
                    if outline_sections and changed_titles_norm:
                        for sec in outline_sections:
                            sec_t = str(sec.get("title") or "").strip().lower()
                            if not sec_t or sec_t not in changed_titles_norm:
                                continue
                            if target_range is not None:
                                # Module-scoped: only changed sections inside this module's chapter count
                                if not target_range[0] <= int(sec.get("lineStart") or 0) <= target_range[1]:
                                    continue
                            elif mod_id and target_modules and sec_t != target_modules[0].strip()[:48].lower():
                                # Module without a resolvable chapter: also check substring/prefix match in
                                # case module title vs heading title differs
                                if target_modules[0].strip().lower() not in sec_t:
                                    continue
                            l0 = max(1, int(sec.get("lineStart") or 1))
                            l1 = min(len(lines_all), int(sec.get("lineEnd") or len(lines_all)))
                            chunk = "\n".join(lines_all[l0 - 1 : l1]).strip()
                            if chunk:
                                changed_slices.append(chunk)
                    changed_sections_text = "\n\n".join(changed_slices) or (
                        scoped_text if mod_id else str(doc_diff.get("sampleChangesText") or "")
                    )
                    prompt_pack = self._apply_model_output_limit(
                        build_incremental_split_prompt(
                            doc_name=doc["name"],
                            doc_type=doc["docType"],
                            from_version=str(prev_ver["versionLabel"]),
                            to_version=target_ver_label,
                            base_pv_name=base_pv_name,
                            target_pv_name=target_pv_name,
                            doc_diff=doc_diff,
                            changed_sections_text=changed_sections_text,
                            existing_modules=existing_names,
                            target_modules=target_modules,
                            existing_requirements=existing_reqs,
                            doc_id=doc_id,
                            outline_map=outline_map,
                            doc_char_limit=doc_budget,
                            language=lang,
                        ),
                        payload,
                    )
                    return {
                        "ok": True,
                        "mode": "incremental",
                        "documentId": doc_id,
                        "documentName": doc["name"],
                        "docType": doc["docType"],
                        "versionId": target_ver_id,
                        "versionLabel": target_ver_label,
                        "baseVersionId": str(prev_ver["id"]),
                        "baseVersionLabel": str(prev_ver["versionLabel"]),
                        "changedSectionCount": len(changed_titles_norm),
                        "existingModuleCount": len(existing_names),
                        "existingReqCount": len(existing_reqs),
                        "existingReqTotal": baseline_total,
                        "baselineTruncated": baseline_truncated,
                        "targetModules": target_modules,
                        # 与 targetModules 逐项对齐的模块 id：页面按模块分批拆解时据此逐个模块取提示词
                        "targetModuleIds": target_module_ids,
                        **prompt_pack,
                    }

                prompt_pack = self._apply_model_output_limit(
                    build_split_prompt(
                        doc_name=doc["name"],
                        doc_type=doc["docType"],
                        text=scoped_text,
                        existing_modules=existing_names,
                        target_modules=target_modules,
                        doc_id=doc_id,
                        outline_map=outline_map,
                        is_partial_scope=is_partial_scope,
                        doc_char_limit=doc_budget,
                        language=lang,
                    ),
                    payload,
                )
                return {
                    "ok": True,
                    "mode": "full",
                    "documentId": doc_id,
                    "documentName": doc["name"],
                    "docType": doc["docType"],
                    "versionId": target_ver_id,
                    "versionLabel": target_ver_label,
                    "existingModuleCount": len(existing_names),
                    "targetModules": target_modules,
                    "targetModuleIds": target_module_ids,
                    **prompt_pack,
                }

            # ---------- 评审 / 对照进行中状态落库（WHTEST-1256 / 1260 / 1274） ----------
            # 与拆分任务同一套按发起人隔离的语义：owner 取宿主注入的 userId，请求里给不出别人的。
            # running 是唯一落库状态，收尾由页面删行；租期判定在页面侧（与拆分共用 150 秒口径）。
            if norm in ("ai/page-runs", "ai/page-run-save", "ai/page-run-delete", "ai/page-run-settle"):
                host = payload.get("_host")
                host = host if isinstance(host, dict) else {}
                owner_id = str(host.get("userId") or actor).strip() or "admin"
                if norm == "ai/page-run-settle":
                    # 转交回合结束时平台调用（apps/server chat_handoff_settle）：按转交 id 收口这次
                    # 转交登记的占位行——会话在任务工具认领之前就结束时，那一行不再等 150 秒租期。
                    settled = self.store.settle_page_runs_by_handoff(
                        tenant_id,
                        project_id,
                        owner_id,
                        handoff_id=str(payload.get("handoffId") or ""),
                        status=str(payload.get("status") or ""),
                        error=str(payload.get("error") or ""),
                        unadopted_only=payload.get("unadoptedOnly") is True,
                    )
                    return {"ok": True, "settled": len(settled)}
                run_kind = str(payload.get("kind") or "").strip()
                run_key = str(payload.get("runKey") or "").strip()
                if norm == "ai/page-runs":
                    kind_filter = run_kind if run_kind in PAGE_RUN_KINDS else None
                    runs = self.store.list_page_runs(tenant_id, project_id, owner_id, kind=kind_filter)
                    # serverNow 与 updatedAt 同一时钟同一格式：页面只比两者之差判 live / 过期
                    return {"ok": True, "runs": runs, "serverNow": self.store.now_iso()}
                if run_kind not in PAGE_RUN_KINDS:
                    raise StoreError("invalid_request", "无效的运行类型。")
                if not run_key:
                    raise StoreError("invalid_request", "缺少运行标识。")
                if norm == "ai/page-run-delete":
                    deleted = self.store.delete_page_run(
                        tenant_id, project_id, owner_id, kind=run_kind, run_key=run_key
                    )
                    return {"ok": True, "deleted": deleted}
                raw_progress = payload.get("progress")
                progress = raw_progress if isinstance(raw_progress, dict) else None
                # WHTEST-1402：acquire=true 走服务端原子占位——同一把锁里查存活并占位，
                # 同范围并发只允许一方 created=True，另一方 busy=True（存活行原样保留）。
                # 不带 acquire 的调用（页面评审 / 对照与既有续租路径）保持 save 语义不变。
                # adoptHandoff=true（拆解工具首触）：存活行是页面转交占位时原子认领
                # （清 handoffPending 标记 + 刷新租期），否则维持 busy；缺省 False 不改语义。
                if payload.get("acquire") is True:
                    acquired = self.store.acquire_page_run(
                        tenant_id,
                        project_id,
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
                # t-1135 终态回写：对话侧评审工具收尾把转交占位（review_job）置终态
                # （done / failed / cancelled + 结果引用或可读错误），页面轮询读到终态即收敛。
                # 带 status 的写与心跳同通道同归属校验；终态行不被后续 running 心跳复活（store 层收口）。
                raw_status = str(payload.get("status") or "").strip() or "running"
                saved_run = self.store.save_page_run(
                    tenant_id,
                    project_id,
                    owner_id,
                    kind=run_kind,
                    run_key=run_key,
                    progress=progress,
                    status=raw_status,
                )
                return {"ok": True, "run": saved_run}

            if norm == "ai/prepare-doc-review":
                doc_id = str(payload.get("documentId") or "").strip()
                lang = str(payload.get("language") or "zh")
                doc = self.store.get_document(tenant_id, project_id, doc_id, include_text=False)
                active = doc.get("activeVersion") or {}
                ver_raw = self.store.get_document_version_raw(tenant_id, project_id, doc_id)
                text = str(ver_raw["extracted_text"] or "")
                if not text.strip():
                    raise StoreError("empty_document_text", "文档正文为空，无法进行 AI 文档评审。")
                req_list = self.store.list_requirements(
                    tenant_id, project_id, document_id=doc_id, page=1, page_size=1
                )
                outline_sections = (active.get("outline") or {}).get("sections") or []
                outline_map = self._format_outline_map(outline_sections, lang)
                doc_budget = self._resolve_doc_char_budget(payload)
                all_dims = self.store.list_review_dimensions(tenant_id, project_id, language=lang)
                single_dim_id = str(payload.get("dimensionId") or "").strip()
                if single_dim_id:
                    target_dim = next((d for d in all_dims if d["id"] == single_dim_id), None)
                    if target_dim is None:
                        raise StoreError("dimension_not_found", "未找到对应的评审维度。")
                    prompt_pack = self._apply_model_output_limit(
                        build_single_dim_review_prompt(
                            doc_name=doc["name"],
                            doc_type=doc["docType"],
                            version_label=doc["currentVersion"],
                            text=text,
                            module_count=len(doc.get("modules") or []),
                            req_count=int(req_list["total"]),
                            dimension=target_dim,
                            doc_id=doc_id,
                            outline_map=outline_map,
                            doc_char_limit=doc_budget,
                            language=lang,
                        ),
                        payload,
                    )
                    return {
                        "ok": True,
                        "documentId": doc_id,
                        "documentName": doc["name"],
                        "dimension": target_dim,
                        "dimensions": [target_dim],
                        **prompt_pack,
                    }
                raw_dim_ids = payload.get("dimensionIds")
                if isinstance(raw_dim_ids, list) and raw_dim_ids:
                    picked_ids = {str(x).strip() for x in raw_dim_ids if str(x).strip()}
                    active_dims = [d for d in all_dims if d["id"] in picked_ids]
                else:
                    active_dims = [d for d in all_dims if d.get("enabled")]
                if not active_dims:
                    raise StoreError(
                        "no_enabled_dimensions",
                        "请至少启用 1 个评审维度后再发起 AI 审核。",
                    )
                prompt_pack = self._apply_model_output_limit(
                    build_doc_review_prompt(
                        doc_name=doc["name"],
                        doc_type=doc["docType"],
                        version_label=doc["currentVersion"],
                        text=text,
                        module_count=len(doc.get("modules") or []),
                        req_count=int(req_list["total"]),
                        dimensions=active_dims,
                        doc_id=doc_id,
                        outline_map=outline_map,
                        doc_char_limit=doc_budget,
                        language=lang,
                    ),
                    payload,
                )
                return {
                    "ok": True,
                    "documentId": doc_id,
                    "documentName": doc["name"],
                    "dimensions": active_dims,
                    **prompt_pack,
                }

            if norm == "ai/prepare-doc-dedupe":
                # 末位去重：全部维度批次 + apply 完成后单独一次调用。输入只取本 run 已入库问题
                # 的 编号|标题|位置|严重度|维度|摘要 压缩聚合，防止超长；输出仅合并分组。
                doc_id = str(payload.get("documentId") or "").strip()
                lang = str(payload.get("language") or "zh")
                report = self.store.get_document_review(tenant_id, project_id, doc_id)
                review = report.get("review")
                if not review:
                    raise StoreError("review_not_found", "该文档尚未生成评审报告，无法去重。")
                issues = report.get("issues") or []
                if len(issues) < 2:
                    raise StoreError(
                        "not_enough_issues",
                        "问题清单不足 2 条，无需去重。",
                    )
                prompt_pack = build_doc_dedupe_prompt(
                    doc_name=str(report.get("document", {}).get("name") or ""),
                    issues=issues,
                    language=lang,
                )
                return {
                    "ok": True,
                    "documentId": doc_id,
                    "documentName": str(report.get("document", {}).get("name") or ""),
                    "reviewId": str(review.get("id") or ""),
                    "issueCount": len(issues),
                    **prompt_pack,
                }

            if norm == "ai/prepare-detect":
                doc_id = str(payload.get("documentId") or "").strip()
                lang = str(payload.get("language") or "zh")
                diff_data = payload.get("diff") if isinstance(payload.get("diff"), dict) else {}
                new_ver = str(payload.get("newVersion") or "").strip() or "新版本"
                doc = self.store.get_document(tenant_id, project_id, doc_id, include_text=False)
                prompt_pack = build_detect_summary_prompt(
                    doc_name=doc["name"],
                    old_version=doc["currentVersion"],
                    new_version=new_ver,
                    change_ratio=float(diff_data.get("changeRatio") or 0),
                    change_kind=str(diff_data.get("changeKind") or "bug_fix"),
                    section_changes=diff_data.get("sectionChanges") or {},
                    sample_changes=str(diff_data.get("sampleChangesText") or ""),
                    language=lang,
                )
                return {"ok": True, "documentId": doc_id, **prompt_pack}

            if norm == "ai/prepare-doc-diff-analysis":
                # 需求变更页签的 AI 差异分析：只用两个修订之间的差异（章节 + 变更行）解释功能点变化，
                # 不把全文喂给模型；结果由页面在生成完成后经 compare/doc-diff/save 落库（WHTEST-1199），
                # 同一文档 × 修订对保留最新一份，回看时经 compare/doc-diff/get 回读。
                doc_id = str(payload.get("documentId") or "").strip()
                if not doc_id:
                    raise StoreError("missing_document", "请选择需要分析的需求文档。")
                lang = str(payload.get("language") or "zh")
                doc = self.store.get_document(tenant_id, project_id, doc_id, include_text=False)
                versions = doc["versions"]
                if len(versions) < 2:
                    raise StoreError("need_two_versions", "该文档暂无可对比的两个修订版。")
                to_ver_id = str(payload.get("toVersionId") or "").strip()
                from_ver_id = str(payload.get("fromVersionId") or "").strip()
                if not to_ver_id:
                    to_ver_id = str(versions[0]["id"])
                if not from_ver_id:
                    from_ver_id = next(
                        (str(v["id"]) for v in versions if str(v["id"]) != to_ver_id),
                        str(versions[1]["id"]),
                    )
                if from_ver_id == to_ver_id:
                    raise StoreError("same_version", "起始稿与目标稿不能是同一版。")
                v_from = self.store.get_document_version_raw(
                    tenant_id, project_id, doc_id, from_ver_id
                )
                v_to = self.store.get_document_version_raw(tenant_id, project_id, doc_id, to_ver_id)
                diff = compute_text_diff(
                    str(v_from["extracted_text"] or ""), str(v_to["extracted_text"] or "")
                )
                prompt_pack = self._apply_model_output_limit(
                    build_doc_diff_analysis_prompt(
                        doc_name=doc["name"],
                        from_version=str(v_from["version_label"]),
                        to_version=str(v_to["version_label"]),
                        doc_diff=diff,
                        language=lang,
                    ),
                    payload,
                )
                return {
                    "ok": True,
                    "documentId": doc_id,
                    "documentName": doc["name"],
                    "fromVersionId": from_ver_id,
                    "toVersionId": to_ver_id,
                    "fromVersionLabel": str(v_from["version_label"]),
                    "toVersionLabel": str(v_to["version_label"]),
                    **prompt_pack,
                }

            if norm == "ai/prepare-req-code-compare":
                doc_id = str(payload.get("documentId") or "").strip()
                lang = str(payload.get("language") or "zh")
                # 增量：只核对两个文档/代码版本之间的差异；全量：文档全文 + 全部存量需求 vs 项目基线以来的累计代码变更。
                compare_mode = (
                    "full" if str(payload.get("mode") or "").strip().lower() == "full" else "incremental"
                )

                def _load_existing_reqs(
                    filter_doc_id: str,
                ) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], int, bool]:
                    items, total, truncated = self._load_baseline_requirements(
                        tenant_id, project_id, document_id=filter_doc_id or None,
                    )
                    by_code = {
                        str(r.get("code") or "").strip().upper(): r
                        for r in items
                        if str(r.get("code") or "").strip()
                    }
                    return items, by_code, total, truncated

                existing_reqs, existing_reqs_by_code, baseline_total, baseline_truncated = (
                    _load_existing_reqs(doc_id)
                )
                # 清单超出当前模式的提示词渲染容量：尾部需求进不了本次核对，按基线不完整对外明示，
                # 与加载护栏共用 baselineTruncated 标记（报告横幅 + 持久化回读同一条链路）。
                # 增量与全量走同一条判定——增量提示词过去只渲染前 160 条却没有任何标记（WHTEST-1148）。
                if len(existing_reqs) > baseline_prompt_limit(compare_mode):
                    baseline_truncated = True

                if payload.get("parseRawText") is not None:
                    report = parse_req_code_compare_ai_response(
                        str(payload.get("parseRawText") or ""),
                        existing_reqs_by_code=existing_reqs_by_code,
                        language=lang,
                        mode=compare_mode,
                    )
                    if baseline_truncated:
                        report["baselineTruncated"] = True
                    return {
                        "ok": True,
                        "mode": compare_mode,
                        "documentId": doc_id,
                        "report": report,
                        "baselineTruncated": baseline_truncated,
                        "existingReqTotal": baseline_total,
                    }

                if compare_mode == "full":
                    target_pv_name = (
                        str(payload.get("targetProjectVersionName") or "").strip() or "-"
                    )
                    baseline_pv_name = (
                        str(
                            payload.get("baselineProjectVersionName")
                            or payload.get("baseProjectVersionName")
                            or ""
                        ).strip()
                        or "-"
                    )
                    full_changeset = (
                        payload.get("codeChangeset")
                        if isinstance(payload.get("codeChangeset"), dict)
                        else {}
                    )
                    full_commits = (
                        full_changeset.get("commits")
                        if isinstance(full_changeset.get("commits"), list)
                        else []
                    )
                    full_files = (
                        full_changeset.get("files")
                        if isinstance(full_changeset.get("files"), list)
                        else []
                    )
                    full_change_doc = str(payload.get("codeChangeDoc") or "").strip()
                    if not full_commits and not full_files and not full_change_doc:
                        raise StoreError(
                            "empty_code_changes",
                            "全量对照需要先读取代码变更：请确认项目已有基线版本并完成锚点同步。",
                        )

                    full_doc_name = ""
                    full_version_label = ""
                    full_doc_text = ""
                    full_to_ver_id = str(payload.get("toVersionId") or "").strip()
                    if doc_id:
                        doc = self.store.get_document(
                            tenant_id, project_id, doc_id, include_text=False
                        )
                        full_doc_name = doc["name"]
                        versions = doc["versions"]
                        if not full_to_ver_id and versions:
                            full_to_ver_id = str(versions[0]["id"])
                        raw_ver = self.store.get_document_version_raw(
                            tenant_id, project_id, doc_id, full_to_ver_id or None
                        )
                        full_version_label = str(raw_ver["version_label"])
                        full_doc_text = str(raw_ver["extracted_text"] or "")

                    # 提交 / 文件装不下提示词时在提示词内明示，并随响应标记，保存时写进报告（WHTEST-1154）。
                    changeset_truncated = is_changeset_truncated(full_commits, full_files, mode="full")
                    full_prompt_pack = self._apply_model_output_limit(
                        build_req_code_full_compare_prompt(
                            doc_name=full_doc_name,
                            version_label=full_version_label,
                            baseline_pv_name=baseline_pv_name,
                            target_pv_name=target_pv_name,
                            doc_text=full_doc_text,
                            code_commits=full_commits,
                            code_files=full_files,
                            code_change_doc=full_change_doc,
                            existing_requirements=existing_reqs,
                            doc_char_limit=self._resolve_doc_char_budget(payload),
                            language=lang,
                        ),
                        payload,
                    )
                    return {
                        "ok": True,
                        "mode": "full",
                        "documentId": doc_id,
                        "documentName": full_doc_name,
                        "toVersionId": full_to_ver_id,
                        "versionLabel": full_version_label,
                        "targetProjectVersionId": str(
                            payload.get("targetProjectVersionId") or ""
                        ).strip(),
                        "targetProjectVersionName": target_pv_name,
                        "existingReqCount": len(existing_reqs),
                        "existingReqTotal": baseline_total,
                        "baselineTruncated": baseline_truncated,
                        "analysisScope": "doc_and_code" if doc_id else "code_only",
                        "changesetTruncated": changeset_truncated,
                        **full_prompt_pack,
                    }

                from_ver_id = str(payload.get("fromVersionId") or "").strip()
                to_ver_id = str(payload.get("toVersionId") or "").strip()
                base_pv_name = str(payload.get("baseProjectVersionName") or "").strip() or "-"
                target_pv_name = str(payload.get("targetProjectVersionName") or "").strip() or "-"

                doc_name = ""
                from_ver_label = ""
                to_ver_label = ""
                doc_diff: dict[str, Any] | None = None
                base_pv_from_rev = ""
                target_pv_from_rev = ""

                if doc_id:
                    doc = self.store.get_document(tenant_id, project_id, doc_id, include_text=False)
                    doc_name = doc["name"]
                    versions = doc["versions"]
                    if len(versions) >= 2:
                        if not to_ver_id:
                            to_ver_id = versions[0]["id"]
                        if not from_ver_id:
                            from_ver_id = next(
                                (v["id"] for v in versions if v["id"] != to_ver_id), versions[1]["id"]
                            )
                        if from_ver_id != to_ver_id:
                            v_from = self.store.get_document_version_raw(
                                tenant_id, project_id, doc_id, from_ver_id
                            )
                            v_to = self.store.get_document_version_raw(
                                tenant_id, project_id, doc_id, to_ver_id
                            )
                            from_ver_label = str(v_from["version_label"])
                            to_ver_label = str(v_to["version_label"])
                            doc_diff = compute_text_diff(
                                str(v_from["extracted_text"]), str(v_to["extracted_text"])
                            )
                    # 从修订版归属的项目版本派生版本对（未绑定或修订 id 不在清单里时为空串）：
                    # 对话直发不带版本对时，这是 save 落库能拿到版本对的唯一来源。
                    base_pv_from_rev = next(
                        (
                            str(v["projectVersionId"] or "")
                            for v in versions
                            if str(v["id"]) == str(from_ver_id)
                        ),
                        "",
                    )
                    target_pv_from_rev = next(
                        (
                            str(v["projectVersionId"] or "")
                            for v in versions
                            if str(v["id"]) == str(to_ver_id)
                        ),
                        "",
                    )

                changeset = payload.get("codeChangeset") if isinstance(payload.get("codeChangeset"), dict) else {}
                code_commits = changeset.get("commits") if isinstance(changeset.get("commits"), list) else []
                code_files = changeset.get("files") if isinstance(changeset.get("files"), list) else []
                code_change_doc = str(payload.get("codeChangeDoc") or "").strip()

                if doc_diff is None and not code_commits and not code_files and not code_change_doc:
                    raise StoreError(
                        "empty_code_changes",
                        "请先选择包含代码变更的项目版本（或上传 2 个版本的 PRD 文档）。",
                    )

                # 增量同样可能装不下全部提交 / 文件：标记随响应给到页面，保存时写进报告（WHTEST-1154）。
                changeset_truncated = is_changeset_truncated(
                    code_commits, code_files, mode="incremental"
                )
                prompt_pack = self._apply_model_output_limit(
                    build_req_code_compare_prompt(
                        doc_name=doc_name,
                        from_version=from_ver_label,
                        to_version=to_ver_label,
                        base_pv_name=base_pv_name,
                        target_pv_name=target_pv_name,
                        doc_diff=doc_diff,
                        code_commits=code_commits,
                        code_files=code_files,
                        code_change_doc=code_change_doc,
                        existing_requirements=existing_reqs,
                        language=lang,
                    ),
                    payload,
                )
                return {
                    "ok": True,
                    "documentId": doc_id,
                    "documentName": doc_name,
                    # 回显解析后的修订对：对话侧 save 落库按文档 × 修订对成键，
                    # 响应缺 id 会导致落库判定 has_doc_pair=False → missing_compare_target。
                    "fromVersionId": from_ver_id,
                    "toVersionId": to_ver_id,
                    "fromVersionLabel": from_ver_label,
                    "toVersionLabel": to_ver_label,
                    # 回显修订版归属的项目版本对：对话侧 save 把它带进落库键，页面按选中的
                    # 版本对全等回读（记录缺对则「切换版本范围后」永远查不中）。修订版未绑定
                    # 项目版本时为空串，落库侧两侧齐全才落对。
                    "baseProjectVersionId": base_pv_from_rev,
                    "targetProjectVersionId": target_pv_from_rev,
                    "analysisScope": "prd_and_code" if doc_diff is not None else "code_only",
                    "existingReqCount": len(existing_reqs),
                    "existingReqTotal": baseline_total,
                    "baselineTruncated": baseline_truncated,
                    "changesetTruncated": changeset_truncated,
                    **prompt_pack,
                }

            if norm == "ai/prepare-generate-cases":
                requirements = self._load_generate_targets(tenant_id, project_id, payload)
                if payload.get("parseRawText") is not None:
                    parsed = parse_generate_cases_ai_response(
                        str(payload.get("parseRawText") or ""),
                        requirements,
                    )
                    return {
                        "ok": True,
                        "requirements": [
                            {
                                "id": r["id"],
                                "code": r["code"],
                                "title": r["title"],
                            }
                            for r in requirements
                        ],
                        **parsed,
                    }
                prompt_pack = self._apply_model_output_limit(
                    build_generate_cases_prompt(
                        requirements=requirements,
                        language=str(payload.get("language") or "zh"),
                    ),
                    payload,
                )
                return {
                    "ok": True,
                    "requirements": [
                        {"id": r["id"], "code": r["code"], "title": r["title"]}
                        for r in requirements
                    ],
                    **prompt_pack,
                }

            if norm == "compare/align/get":
                rec = self.store.get_req_code_comparison(
                    tenant_id,
                    project_id,
                    document_id=str(payload.get("documentId") or "").strip(),
                    from_version_id=str(payload.get("fromVersionId") or "").strip(),
                    to_version_id=str(payload.get("toVersionId") or "").strip(),
                    base_project_version_id=str(payload.get("baseProjectVersionId") or "").strip(),
                    target_project_version_id=str(payload.get("targetProjectVersionId") or "").strip(),
                    latest=_to_bool(payload.get("latest"), default=False),
                    mode=str(payload.get("mode") or "incremental"),
                )
                return {"ok": True, "comparison": rec}

            if norm == "compare/align/save":
                doc_id = str(payload.get("documentId") or "").strip()
                from_ver_id = str(payload.get("fromVersionId") or "").strip()
                to_ver_id = str(payload.get("toVersionId") or "").strip()
                save_reqs, _save_total, save_baseline_truncated = self._load_baseline_requirements(
                    tenant_id, project_id, document_id=doc_id or None,
                )
                save_reqs_by_code = {
                    str(r.get("code") or "").strip().upper(): r
                    for r in save_reqs
                    if str(r.get("code") or "").strip()
                }
                save_lang = str(payload.get("language") or "zh").strip()
                save_mode = (
                    "full" if str(payload.get("mode") or "").strip().lower() == "full" else "incremental"
                )
                if len(save_reqs) > baseline_prompt_limit(save_mode):
                    # 与 prepare 同一判定：保存时重算基线，超出当前模式对照容量的报告（增量 / 全量）
                    # 必须带上不完整标记。
                    save_baseline_truncated = True
                raw_text = payload.get("rawText")
                carried_markers: dict[str, bool] = {}
                if raw_text is not None:
                    parsed_report = parse_req_code_compare_ai_response(
                        str(raw_text or ""),
                        existing_reqs_by_code=save_reqs_by_code,
                        language=save_lang,
                        mode=save_mode,
                    )
                elif isinstance(payload.get("report"), dict):
                    raw_report = payload.get("report") or {}
                    parsed_report = parse_req_code_compare_ai_response(
                        json.dumps(raw_report, ensure_ascii=False),
                        existing_reqs_by_code=save_reqs_by_code,
                        language=save_lang,
                        mode=save_mode,
                    )
                    # 回存一份已归一化的报告（采纳 / 归档后的同步）：prepare 侧的截断标记随报告带过来，
                    # 不能在重新解析时丢掉，否则回读后横幅消失。
                    carried_markers = {
                        key: True for key in PREPARE_REPORT_MARKERS if raw_report.get(key)
                    }
                else:
                    raise StoreError("missing_report", "缺少有效的需码对照报告内容。")
                # changesetTruncated / docTruncated 由 prepare 判定（保存时不重读变更集与文档正文），
                # 经保存载荷透传进报告；原始模型输出无权设置这些标记。
                for marker in PREPARE_REPORT_MARKERS:
                    if carried_markers.get(marker) or _to_bool(payload.get(marker)):
                        parsed_report[marker] = True
                if save_baseline_truncated:
                    parsed_report["baselineTruncated"] = True
                saved = self.store.save_req_code_comparison(
                    tenant_id,
                    project_id,
                    document_id=doc_id,
                    from_version_id=from_ver_id,
                    to_version_id=to_ver_id,
                    base_project_version_id=str(payload.get("baseProjectVersionId") or "").strip(),
                    target_project_version_id=str(payload.get("targetProjectVersionId") or "").strip(),
                    base_project_version_name=str(payload.get("baseProjectVersionName") or "").strip(),
                    target_project_version_name=str(payload.get("targetProjectVersionName") or "").strip(),
                    language=str(payload.get("language") or "zh").strip(),
                    model_name=str(payload.get("model") or "").strip(),
                    actor=actor,
                    report=parsed_report,
                    mode=save_mode,
                )
                return {"ok": True, "comparison": saved, "report": saved["report"]}

            if norm == "compare/doc-diff/get":
                # 需求变更页签 AI 差异分析的落库回读（WHTEST-1199）：按文档 × 修订对取最新一份。
                rec = self.store.get_doc_diff_analysis(
                    tenant_id,
                    project_id,
                    document_id=str(payload.get("documentId") or "").strip(),
                    from_version_id=str(payload.get("fromVersionId") or "").strip(),
                    to_version_id=str(payload.get("toVersionId") or "").strip(),
                )
                return {"ok": True, "analysis": rec}

            if norm == "compare/doc-diff/save":
                # AI 差异分析完成后由页面自动保存：同一文档 × 修订对只保留最新一份（团队共享）。
                saved = self.store.save_doc_diff_analysis(
                    tenant_id,
                    project_id,
                    document_id=str(payload.get("documentId") or "").strip(),
                    from_version_id=str(payload.get("fromVersionId") or "").strip(),
                    to_version_id=str(payload.get("toVersionId") or "").strip(),
                    language=str(payload.get("language") or "zh").strip(),
                    model_name=str(payload.get("model") or "").strip(),
                    actor=actor,
                    analysis_text=str(payload.get("text") or ""),
                )
                return {"ok": True, "analysis": saved}

            if norm in commit_impact.ACTIONS:
                # 单次提交的影响分析（提交记录行内「影响分析」）：取分析计划与提示词（命中缓存直接回结果）/
                # 按计划核对每一步并收口落库。入参投影、分批分段、候选匹配、提示词与缓存口径都在
                # commit_impact.py；StoreError 由下方统一回给页面。
                return commit_impact.handle(
                    self.store,
                    norm,
                    payload,
                    tenant_id=tenant_id,
                    project_id=project_id,
                    actor=actor,
                    max_output_tokens=self._resolve_output_token_budget(payload),
                    # 每一步提示词的预算：基座按当前模型的上下文窗口算出的提示词字符上限（aiLimits 只是
                    # 拼提示词的预算提示，真正的边界仍是 host.ai.complete 的 prompt_too_long）。
                    max_prompt_chars=self._resolve_prompt_char_budget(payload),
                )

        except (DocumentParseError, StoreError, AiResponseParseError) as exc:
            return {"ok": False, "code": exc.code, "message": exc.message}

        raise ValueError(f"Unknown action: {action}")


REGISTERED_ACTIONS = (
    "ai/page-run-delete",
    "ai/page-run-save",
    "ai/page-run-settle",
    "ai/page-runs",
    "ai/parse-doc-dedupe",
    "ai/prepare-commit-impact",
    "ai/prepare-detect",
    "ai/prepare-doc-dedupe",
    "ai/prepare-doc-diff-analysis",
    "ai/prepare-doc-review",
    "ai/prepare-generate-cases",
    "ai/prepare-req-code-compare",
    "ai/prepare-split",
    "code/commit-impact/save",
    "compare/align/get",
    "compare/align/save",
    "compare/doc-diff/get",
    "compare/doc-diff/save",
    "documents/delete",
    "documents/detect-preview",
    "documents/diff",
    "documents/download",
    "documents/get",
    "documents/import",
    "documents/list",
    "documents/media",
    "documents/outline",
    "documents/read-section",
    "documents/review/apply-ai",
    "documents/review/export",
    "documents/review/get",
    "documents/review/issue-to-req",
    "documents/review/issue-update",
    "documents/search",
    "documents/update",
    "documents/upload-version",
    "documents/version-delete",
    "documents/versions",
    "index",
    "modules/apply-ai-split",
    "modules/create",
    "modules/delete",
    "modules/update",
    "overview",
    "overview/counts",
    "overview/metric",
    "requirements/archive",
    "requirements/ack-changes",
    "requirements/batch",
    "requirements/coords",
    "requirements/create",
    "requirements/delete",
    "requirements/get",
    "requirements/list",
    "requirements/restore",
    "requirements/source-text",
    "requirements/update",
    "review-dimensions/create",
    "review-dimensions/delete",
    "review-dimensions/list",
    "review-dimensions/reset",
    "review-dimensions/set-config",
    "review-dimensions/update",
    "reviews/issues/list",
    "reviews/issues/update",
    "status",
)


def build_worker(runtime: RequirementsRuntime | None = None) -> PluginWorker:
    """Build the T1 worker on the SDK protocol loop for this plugin's actions."""
    active = runtime or RequirementsRuntime()
    worker = PluginWorker(PLUGIN_ID, PLUGIN_VERSION)

    def handle_action(ctx: ActionContext) -> dict[str, Any]:
        payload = dict(ctx.payload)
        # The SDK strips the authoritative `_host` from the business payload; restore it for
        # the runtime so scope and AI budget lookups keep one code path for bridge, tools and tests.
        if ctx.host.has_host:
            payload["_host"] = dict(ctx.host.raw)
        return active.handle_invoke(ctx.action, payload, tenant=ctx.tenant)

    for action_name in REGISTERED_ACTIONS:
        worker.register_action(action_name, handle_action)
    return worker


def main() -> None:
    build_worker().run()


if __name__ == "__main__":
    main()
