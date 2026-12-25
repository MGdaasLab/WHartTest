"""CoreAgentWakeupService：主动唤醒规则管理、定时计算、静默/冷却判定与执行历史。

设计约束：
- 直写 PostgreSQL 16 ``core_agent_wakeups`` / ``core_agent_wakeup_runs``，不进 L1 pickle 快照；
- PG 不可用时显式 fail-closed 返回 503，绝不静默回退到内存；
- 每条规则严格归属 ``(tenant_id, user_id)``，按用户隔离。
"""

from __future__ import annotations

import asyncio
import json
import math
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from wharttest_contracts import ServiceError

from .cron import (
    DEFAULT_TIMEZONE,
    is_in_quiet_hours,
    next_cron_run,
    parse_cron,
    validate_hhmm,
    validate_timezone,
)
from .store import (
    AgentWakeupStore,
    InMemoryAgentWakeupStore,
    PgAgentWakeupStore,
    WakeupStoreUnavailable,
)

VALID_TRIGGER_TYPES: tuple[str, ...] = ("once", "cron", "repo_sync", "version_changeset")
VALID_EXECUTION_MODES: tuple[str, ...] = ("readonly", "analyze", "controlled_exec")
VALID_EXEC_CAPABILITIES: tuple[str, ...] = ("api_run", "ui_run", "impact_analyze")
MAX_WAKEUPS_PER_USER = 50
MAX_NAME_LEN = 64
MAX_PROMPT_LEN = 4000
MAX_COOLDOWN_SECONDS = 86_400
MAX_ONCE_DELAY_MINUTES = 525_600  # 365 天

WAKEUP_TEMPLATES: tuple[dict[str, Any], ...] = (
    {
        "id": "tpl-one-shot-reminder",
        "triggerType": "once",
        "cronExpr": "",
        "delayMinutes": 10,
        "timezone": DEFAULT_TIMEZONE,
        "cooldownSeconds": 0,
        "quietStart": "",
        "quietEnd": "",
        "nameZh": "一次性定时提醒",
        "nameEn": "One-time Reminder",
        "promptZh": (
            "预约时间到了。请用简洁自然的一两句话提醒我按约定跟进事项，触发后规则会自动结束。"
        ),
        "promptEn": (
            "The scheduled time has arrived. Send a concise reminder for my planned task."
        ),
    },
    {
        "id": "tpl-daily-briefing",
        "triggerType": "cron",
        "cronExpr": "0 9 * * 1-5",
        "timezone": DEFAULT_TIMEZONE,
        "cooldownSeconds": 300,
        "quietStart": "22:30",
        "quietEnd": "08:00",
        "nameZh": "工作日晨间巡检简报",
        "nameEn": "Weekday Morning Briefing",
        "promptZh": (
            "结合我的长期记忆和当前项目状态，输出一份简洁的工作日晨报："
            "1）优先关注的风险与未闭环事项；2）近期版本或仓库重要动态；3）今天建议先处理的 2-3 项动作。"
        ),
        "promptEn": (
            "Using my long-term memory and current project context, produce a concise weekday briefing: "
            "1) top risks & open items; 2) recent repo/version updates; 3) top 2-3 suggested actions for today."
        ),
    },
    {
        "id": "tpl-repo-sync-watch",
        "triggerType": "repo_sync",
        "cronExpr": "",
        "timezone": DEFAULT_TIMEZONE,
        "cooldownSeconds": 600,
        "quietStart": "23:00",
        "quietEnd": "08:00",
        "nameZh": "代码仓库同步变更速报",
        "nameEn": "Repo Sync Digest",
        "promptZh": (
            "代码仓库刚完成一次同步。请基于触发事件信息与我的项目长期记忆，简明总结可能影响的功能模块、"
            "建议重点回归的测试边界，以及是否需要关注配置或兼容性风险。"
        ),
        "promptEn": (
            "A project repository just synced. Based on the event context and my project memory, briefly summarize "
            "affected modules, suggested regression test boundaries, and potential configuration or compatibility risks."
        ),
    },
    {
        "id": "tpl-version-changeset-review",
        "triggerType": "version_changeset",
        "cronExpr": "",
        "timezone": DEFAULT_TIMEZONE,
        "cooldownSeconds": 600,
        "quietStart": "23:00",
        "quietEnd": "08:00",
        "nameZh": "版本变更集影响面评估",
        "nameEn": "Version Changeset Impact Assessment",
        "promptZh": (
            "版本变更集刚发生更新。请按「核心变动模块 → 高风险改动点 → 建议补充的验证场景」三段结构，"
            "给我发一份简洁可执行的质量评估结论。"
        ),
        "promptEn": (
            "A version changeset was just updated. Send a concise, actionable quality assessment in 3 parts: "
            "1) Core changed modules; 2) High-risk areas; 3) Recommended verification scenarios."
        ),
    },
    {
        "id": "tpl-ci-change-impact",
        "triggerType": "repo_sync",
        "cronExpr": "",
        "timezone": DEFAULT_TIMEZONE,
        "cooldownSeconds": 180,
        "quietStart": "",
        "quietEnd": "",
        "executionMode": "analyze",
        "allowedExecTools": [],
        "nameZh": "代码变更影响分析与精准回归清单",
        "nameEn": "Code Change Impact & Regression Scope",
        "promptZh": (
            "代码仓库刚通过同步或流水线 Webhook 更新。请先读取本次版本变更集与相关提交的代码 diff，"
            "识别受影响的业务需求与公共底层模块，再查询项目测试追溯矩阵，输出："
            "1）本次改动影响的需求编号与公共模块范围；2）建议立即回归的接口/场景用例与 UI 用例清单；"
            "3）未关联需求或缺少自动化覆盖的回归盲区提示。"
            "（若本规则已开启受控回归执行且绑定了环境/节点，请按允许清单自动执行受影响的回归用例并汇总通过率。）"
        ),
        "promptEn": (
            "A project repository just synced (e.g., via CI webhook). Read the version changeset and commit diffs, "
            "map affected requirements and shared infrastructure modules, then query the traceability matrix to output: "
            "1) Impacted requirement codes and shared modules; 2) Exact API/scenario and UI cases to run; "
            "3) Unlinked or uncovered regression gaps. (If controlled execution is enabled with a bound environment/node, "
            "execute only the allowlisted impacted test cases and summarize results.)"
        ),
    },
)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _parse_iso(value: str | None) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except ValueError:
        return None


def _resolve_once_run_at(
    *,
    run_at: Any,
    delay_minutes: Any,
    tz_str: str,
    now: datetime,
) -> str:
    """解析一次性定时唤醒的绝对执行时间（UTC ISO-8601）。"""
    raw_run_at = str(run_at or "").strip()
    if raw_run_at:
        normalized = raw_run_at.replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(normalized)
        except ValueError as exc:
            raise ServiceError(
                "invalid_run_at",
                "一次性触发时间格式无效，请使用 ISO-8601（例如 2026-12-02T20:30 或 2026-12-02T20:30:00+08:00）",
                http_status=400,
            ) from exc
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=validate_timezone(tz_str))
        target_utc = dt.astimezone(UTC)
        if target_utc < now - timedelta(seconds=60):
            raise ServiceError(
                "invalid_run_at",
                "一次性触发时间必须晚于当前时间",
                http_status=400,
            )
        if target_utc > now + timedelta(days=366):
            raise ServiceError(
                "invalid_run_at",
                "一次性触发时间不能超过未来 365 天",
                http_status=400,
            )
        return target_utc.isoformat()

    if delay_minutes is not None and delay_minutes != "":
        if isinstance(delay_minutes, bool):
            raise ServiceError("invalid_run_at", "相对延迟分钟数必须为正数", http_status=400)
        try:
            mins = float(delay_minutes)
        except (TypeError, ValueError) as exc:
            raise ServiceError("invalid_run_at", "相对延迟分钟数必须为正数", http_status=400) from exc
        if not math.isfinite(mins) or mins < 0.1 or mins > MAX_ONCE_DELAY_MINUTES:
            raise ServiceError(
                "invalid_run_at",
                f"相对延迟分钟数需在 0.1–{MAX_ONCE_DELAY_MINUTES} 分钟之间",
                http_status=400,
            )
        return (now + timedelta(minutes=mins)).isoformat()

    raise ServiceError(
        "invalid_run_at",
        "一次性定时唤醒需提供触发时间（runAt）或相对延迟分钟数（delayMinutes）",
        http_status=400,
    )


def _parse_exec_tools(raw: Any) -> list[str]:
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
        except ValueError:
            return []
        items = parsed if isinstance(parsed, list) else []
    elif isinstance(raw, (list, tuple, set)):
        items = list(raw)
    else:
        return []
    out: list[str] = []
    for entry in items:
        val = str(entry or "").strip().lower()
        if val in VALID_EXEC_CAPABILITIES and val not in out:
            out.append(val)
    return out


def _row_to_item(row: dict[str, Any]) -> dict[str, Any]:
    tt = str(row.get("trigger_type") or "cron")
    next_run = row.get("next_run_at") or None
    raw_mode = str(row.get("execution_mode") or "readonly").strip().lower()
    exec_mode = raw_mode if raw_mode in VALID_EXECUTION_MODES else "readonly"
    exec_tools = _parse_exec_tools(row.get("allowed_exec_tools")) if exec_mode == "controlled_exec" else []
    return {
        "id": str(row.get("id") or ""),
        "tenantId": str(row.get("tenant_id") or "t-1"),
        "userId": str(row.get("user_id") or ""),
        "projectId": str(row.get("project_id") or ""),
        "name": str(row.get("name") or ""),
        "triggerType": tt,
        "cronExpr": str(row.get("cron_expr") or ""),
        "runAt": next_run if tt == "once" else None,
        "timezone": str(row.get("timezone") or DEFAULT_TIMEZONE),
        "prompt": str(row.get("prompt") or ""),
        "enabled": bool(int(row.get("enabled") or 0)),
        "cooldownSeconds": max(0, int(row.get("cooldown_seconds") or 0)),
        "quietStart": str(row.get("quiet_start") or ""),
        "quietEnd": str(row.get("quiet_end") or ""),
        "executionMode": exec_mode,
        "allowedExecTools": exec_tools,
        "targetEnvironmentId": str(row.get("target_environment_id") or "") if exec_mode == "controlled_exec" else "",
        "targetNodeId": str(row.get("target_node_id") or "") if exec_mode == "controlled_exec" else "",
        "nextRunAt": next_run,
        "lastRunAt": row.get("last_run_at") or None,
        "lastStatus": str(row.get("last_status") or ""),
        "lastSummary": str(row.get("last_summary") or ""),
        "lastError": str(row.get("last_error") or ""),
        "createdAt": str(row.get("created_at") or ""),
        "updatedAt": str(row.get("updated_at") or ""),
    }


def _run_to_item(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row.get("id") or ""),
        "wakeupId": str(row.get("wakeup_id") or ""),
        "userId": str(row.get("user_id") or ""),
        "projectId": str(row.get("project_id") or ""),
        "triggerType": str(row.get("trigger_type") or ""),
        "triggerSource": str(row.get("trigger_source") or ""),
        "status": str(row.get("status") or ""),
        "messageId": str(row.get("message_id") or ""),
        "summary": str(row.get("summary") or ""),
        "errorMessage": str(row.get("error_message") or ""),
        "startedAt": str(row.get("started_at") or ""),
        "finishedAt": row.get("finished_at") or None,
    }


class CoreAgentWakeupService:
    """主动唤醒规则与执行记录领域服务。"""

    def __init__(self, store: AgentWakeupStore | None = None) -> None:
        self._store: AgentWakeupStore = store or InMemoryAgentWakeupStore()
        self._pg_unavailable_error: str | None = None

    def bind_persistence(self, persistence: Any) -> None:
        self._pg_unavailable_error = None
        if getattr(persistence, "memory_only", False):
            self._store = InMemoryAgentWakeupStore()
            return
        dsn = getattr(persistence, "dsn", None)
        if dsn:
            self._store = PgAgentWakeupStore(dsn)
            return
        self._pg_unavailable_error = str(
            getattr(persistence, "error", None) or "PostgreSQL 持久化未就绪"
        )

    def _require_store(self) -> AgentWakeupStore:
        if self._pg_unavailable_error:
            raise ServiceError(
                "wakeup_store_unavailable",
                f"主动唤醒存储不可用：{self._pg_unavailable_error}",
                http_status=503,
            )
        return self._store

    @staticmethod
    def _wrap_error(exc: Exception) -> ServiceError:
        if isinstance(exc, ServiceError):
            return exc
        if isinstance(exc, WakeupStoreUnavailable):
            return ServiceError("wakeup_store_unavailable", str(exc), http_status=503)
        return ServiceError("wakeup_store_error", str(exc), http_status=500)

    def reset(self) -> None:
        self._store.reset()

    @staticmethod
    def list_templates() -> list[dict[str, Any]]:
        return [dict(t) for t in WAKEUP_TEMPLATES]

    @staticmethod
    def _normalize_trigger_type(raw: Any) -> str:
        val = str(raw or "").strip().lower()
        if val not in VALID_TRIGGER_TYPES:
            raise ServiceError(
                "invalid_trigger_type",
                f"触发类型必须为 {', '.join(VALID_TRIGGER_TYPES)} 之一",
                http_status=400,
            )
        return val

    @staticmethod
    def _normalize_execution_policy(
        *,
        execution_mode: Any,
        allowed_exec_tools: Any,
        target_environment_id: Any,
        target_node_id: Any,
        project_id: str,
    ) -> tuple[str, list[str], str, str]:
        mode = str(execution_mode or "readonly").strip().lower() or "readonly"
        if mode not in VALID_EXECUTION_MODES:
            raise ServiceError(
                "invalid_execution_mode",
                f"执行模式必须为 {', '.join(VALID_EXECUTION_MODES)} 之一",
                http_status=400,
            )
        if mode != "controlled_exec":
            return mode, [], "", ""
        if not project_id:
            raise ServiceError(
                "wakeup_project_required",
                "受控回归执行模式必须绑定具体项目，不能全工作区通配",
                http_status=400,
            )
        raw_list = allowed_exec_tools if isinstance(allowed_exec_tools, (list, tuple, set)) else []
        cleaned_tools: list[str] = []
        for entry in raw_list:
            cap = str(entry or "").strip().lower()
            if not cap:
                continue
            if cap not in VALID_EXEC_CAPABILITIES:
                raise ServiceError(
                    "invalid_exec_capability",
                    f"受控执行能力项仅支持：{', '.join(VALID_EXEC_CAPABILITIES)}",
                    http_status=400,
                )
            if cap not in cleaned_tools:
                cleaned_tools.append(cap)
        if not cleaned_tools:
            raise ServiceError(
                "wakeup_exec_tools_required",
                "受控回归执行模式须至少勾选一项允许执行的能力（api_run / ui_run / impact_analyze）",
                http_status=400,
            )
        env_id = str(target_environment_id or "").strip()[:80]
        node_id = str(target_node_id or "").strip()[:80]
        return mode, cleaned_tools, env_id, node_id

    @staticmethod
    def _normalize_cooldown(raw: Any, default: int = 300) -> int:
        if raw is None or raw == "":
            return default
        if isinstance(raw, bool):
            raise ServiceError("invalid_cooldown", "冷却时间必须为非负整数（秒）", http_status=400)
        try:
            val = int(raw)
        except (TypeError, ValueError) as exc:
            raise ServiceError("invalid_cooldown", "冷却时间必须为非负整数（秒）", http_status=400) from exc
        if val < 0 or val > MAX_COOLDOWN_SECONDS:
            raise ServiceError(
                "invalid_cooldown",
                f"冷却时间需在 0–{MAX_COOLDOWN_SECONDS} 秒之间",
                http_status=400,
            )
        return val

    def list_wakeups(
        self,
        *,
        tenant_id: str,
        user_id: str,
        project_id: str = "",
    ) -> dict[str, Any]:
        store = self._require_store()
        try:
            rows = store.list_user_wakeups(tenant_id, user_id, project_id=project_id)
        except Exception as exc:
            raise self._wrap_error(exc) from exc
        items = [_row_to_item(r) for r in rows]
        return {
            "items": items,
            "total": len(items),
            "enabledCount": sum(1 for item in items if item["enabled"]),
            "templates": self.list_templates(),
        }

    def get_wakeup(
        self,
        *,
        tenant_id: str,
        user_id: str,
        wakeup_id: str,
    ) -> dict[str, Any]:
        store = self._require_store()
        try:
            row = store.get_wakeup(tenant_id, user_id, wakeup_id)
        except Exception as exc:
            raise self._wrap_error(exc) from exc
        if row is None:
            raise ServiceError("wakeup_not_found", f"主动唤醒规则 {wakeup_id!r} 不存在", http_status=404)
        return _row_to_item(row)

    def create_wakeup(
        self,
        *,
        tenant_id: str,
        user_id: str,
        name: str,
        trigger_type: str,
        prompt: str,
        project_id: str = "",
        cron_expr: str = "",
        run_at: str = "",
        delay_minutes: float | int | None = None,
        timezone: str = DEFAULT_TIMEZONE,
        enabled: bool = True,
        cooldown_seconds: int = 300,
        quiet_start: str = "",
        quiet_end: str = "",
        deliver_to_main: bool = True,
        execution_mode: str = "readonly",
        allowed_exec_tools: list[str] | None = None,
        target_environment_id: str = "",
        target_node_id: str = "",
    ) -> dict[str, Any]:
        """创建规则；``deliver_to_main`` 已退役（主动消息一律进系统执行会话），入参仅为兼容旧调用方而忽略。"""
        store = self._require_store()
        clean_name = str(name or "").strip()
        if not clean_name or len(clean_name) > MAX_NAME_LEN:
            raise ServiceError(
                "invalid_wakeup_name",
                f"规则名称不能为空且不超过 {MAX_NAME_LEN} 字符",
                http_status=400,
            )
        clean_prompt = str(prompt or "").strip()
        if not clean_prompt or len(clean_prompt) > MAX_PROMPT_LEN:
            raise ServiceError(
                "invalid_wakeup_prompt",
                f"唤醒指令不能为空且不超过 {MAX_PROMPT_LEN} 字符",
                http_status=400,
            )
        tt = self._normalize_trigger_type(trigger_type)
        tz_str = str(timezone or "").strip() or DEFAULT_TIMEZONE
        validate_timezone(tz_str)
        cd = self._normalize_cooldown(cooldown_seconds, default=300)
        q_start = validate_hhmm(quiet_start, field="静默开始时间")
        q_end = validate_hhmm(quiet_end, field="静默结束时间")
        if bool(q_start) != bool(q_end):
            raise ServiceError(
                "invalid_quiet_hours",
                "静默开始时间与结束时间须同时填写或同时留空",
                http_status=400,
            )
        clean_pid = str(project_id or "").strip()
        exec_mode, exec_tools, env_id, node_id = self._normalize_execution_policy(
            execution_mode=execution_mode,
            allowed_exec_tools=allowed_exec_tools,
            target_environment_id=target_environment_id,
            target_node_id=target_node_id,
            project_id=clean_pid,
        )

        clean_cron = ""
        next_run_iso: str | None = None
        now = datetime.now(UTC)
        if tt == "cron":
            spec = parse_cron(cron_expr)
            clean_cron = spec.expr
            if enabled:
                next_run_iso = next_cron_run(clean_cron, tz_str, after=now).isoformat()
        elif tt == "once":
            next_run_iso = _resolve_once_run_at(
                run_at=run_at,
                delay_minutes=delay_minutes,
                tz_str=tz_str,
                now=now,
            )

        try:
            existing = store.list_user_wakeups(tenant_id, user_id)
            if len(existing) >= MAX_WAKEUPS_PER_USER:
                raise ServiceError(
                    "wakeup_limit_reached",
                    f"单个用户最多创建 {MAX_WAKEUPS_PER_USER} 条主动唤醒规则",
                    http_status=400,
                )
            stamp = now.isoformat()
            row = {
                "id": f"wk-{uuid4().hex[:10]}",
                "tenant_id": tenant_id,
                "user_id": user_id,
                "project_id": clean_pid,
                "name": clean_name,
                "trigger_type": tt,
                "cron_expr": clean_cron,
                "timezone": tz_str,
                "prompt": clean_prompt,
                "enabled": 1 if enabled else 0,
                "cooldown_seconds": cd,
                "quiet_start": q_start,
                "quiet_end": q_end,
                # 列已退役：恒写默认值 1，仅为兼容既有表结构（NOT NULL DEFAULT 1）。
                "deliver_to_main": 1,
                "execution_mode": exec_mode,
                "allowed_exec_tools": json.dumps(exec_tools, ensure_ascii=False),
                "target_environment_id": env_id,
                "target_node_id": node_id,
                "next_run_at": next_run_iso,
                "last_run_at": None,
                "last_status": "",
                "last_summary": "",
                "last_error": "",
                "created_at": stamp,
                "updated_at": stamp,
            }
            saved = store.upsert_wakeup(row)
        except Exception as exc:
            raise self._wrap_error(exc) from exc
        return _row_to_item(saved)

    def update_wakeup(
        self,
        *,
        tenant_id: str,
        user_id: str,
        wakeup_id: str,
        patch: dict[str, Any],
    ) -> dict[str, Any]:
        """更新规则；patch 里的 ``deliverToMain`` 已退役，兼容旧请求体静默丢弃、不报错。"""
        store = self._require_store()
        try:
            existing = store.get_wakeup(tenant_id, user_id, wakeup_id)
        except Exception as exc:
            raise self._wrap_error(exc) from exc
        if existing is None:
            raise ServiceError("wakeup_not_found", f"主动唤醒规则 {wakeup_id!r} 不存在", http_status=404)

        name = str(patch.get("name", existing["name"]) or "").strip()
        if not name or len(name) > MAX_NAME_LEN:
            raise ServiceError(
                "invalid_wakeup_name",
                f"规则名称不能为空且不超过 {MAX_NAME_LEN} 字符",
                http_status=400,
            )
        prompt = str(patch.get("prompt", existing["prompt"]) or "").strip()
        if not prompt or len(prompt) > MAX_PROMPT_LEN:
            raise ServiceError(
                "invalid_wakeup_prompt",
                f"唤醒指令不能为空且不超过 {MAX_PROMPT_LEN} 字符",
                http_status=400,
            )
        tt = self._normalize_trigger_type(
            patch.get("triggerType", patch.get("trigger_type", existing["trigger_type"]))
        )
        tz_str = str(patch.get("timezone", existing["timezone"]) or "").strip() or DEFAULT_TIMEZONE
        validate_timezone(tz_str)
        enabled = (
            bool(patch["enabled"])
            if "enabled" in patch
            else bool(int(existing.get("enabled") or 0))
        )
        cd = self._normalize_cooldown(
            patch.get("cooldownSeconds", patch.get("cooldown_seconds", existing["cooldown_seconds"])),
            default=int(existing.get("cooldown_seconds") or 300),
        )
        q_start = validate_hhmm(
            patch.get("quietStart", patch.get("quiet_start", existing["quiet_start"])),
            field="静默开始时间",
        )
        q_end = validate_hhmm(
            patch.get("quietEnd", patch.get("quiet_end", existing["quiet_end"])),
            field="静默结束时间",
        )
        if bool(q_start) != bool(q_end):
            raise ServiceError(
                "invalid_quiet_hours",
                "静默开始时间与结束时间须同时填写或同时留空",
                http_status=400,
            )
        project_id = str(
            patch.get("projectId", patch.get("project_id", existing["project_id"])) or ""
        ).strip()
        raw_exec_mode = patch.get(
            "executionMode",
            patch.get("execution_mode", existing.get("execution_mode", "readonly")),
        )
        raw_exec_tools = patch.get(
            "allowedExecTools",
            patch.get("allowed_exec_tools", _parse_exec_tools(existing.get("allowed_exec_tools"))),
        )
        raw_env_id = patch.get(
            "targetEnvironmentId",
            patch.get("target_environment_id", existing.get("target_environment_id", "")),
        )
        raw_node_id = patch.get(
            "targetNodeId",
            patch.get("target_node_id", existing.get("target_node_id", "")),
        )
        exec_mode, exec_tools, env_id, node_id = self._normalize_execution_policy(
            execution_mode=raw_exec_mode,
            allowed_exec_tools=raw_exec_tools,
            target_environment_id=raw_env_id,
            target_node_id=raw_node_id,
            project_id=project_id,
        )

        raw_cron = patch.get("cronExpr", patch.get("cron_expr", existing["cron_expr"]))
        clean_cron = ""
        next_run_iso: str | None = None
        now = datetime.now(UTC)
        if tt == "cron":
            spec = parse_cron(str(raw_cron or ""))
            clean_cron = spec.expr
            if enabled:
                schedule_changed = (
                    clean_cron != existing.get("cron_expr")
                    or tz_str != existing.get("timezone")
                    or not int(existing.get("enabled") or 0)
                    or not existing.get("next_run_at")
                )
                next_run_iso = (
                    next_cron_run(clean_cron, tz_str, after=now).isoformat()
                    if schedule_changed
                    else str(existing.get("next_run_at"))
                )
        elif tt == "once":
            has_new_run_at = bool(str(patch.get("runAt") or patch.get("run_at") or "").strip())
            has_new_delay = (
                patch.get("delayMinutes") not in (None, "")
                or patch.get("delay_minutes") not in (None, "")
            )
            if has_new_run_at or has_new_delay:
                next_run_iso = _resolve_once_run_at(
                    run_at=patch.get("runAt", patch.get("run_at", "")),
                    delay_minutes=patch.get("delayMinutes", patch.get("delay_minutes")),
                    tz_str=tz_str,
                    now=now,
                )
            elif existing.get("trigger_type") == "once" and existing.get("next_run_at"):
                next_run_iso = str(existing.get("next_run_at"))
            elif enabled:
                raise ServiceError(
                    "invalid_run_at",
                    "一次性定时规则已执行完毕或未设置时间，重新启用请先设置新的触发时间",
                    http_status=400,
                )

        updated_row = {
            **existing,
            "project_id": project_id,
            "name": name,
            "trigger_type": tt,
            "cron_expr": clean_cron,
            "timezone": tz_str,
            "prompt": prompt,
            "enabled": 1 if enabled else 0,
            "cooldown_seconds": cd,
            "quiet_start": q_start,
            "quiet_end": q_end,
            "execution_mode": exec_mode,
            "allowed_exec_tools": json.dumps(exec_tools, ensure_ascii=False),
            "target_environment_id": env_id,
            "target_node_id": node_id,
            "next_run_at": next_run_iso,
            "updated_at": now.isoformat(),
        }
        try:
            saved = store.upsert_wakeup(updated_row)
        except Exception as exc:
            raise self._wrap_error(exc) from exc
        return _row_to_item(saved)

    def delete_wakeup(
        self,
        *,
        tenant_id: str,
        user_id: str,
        wakeup_id: str,
    ) -> dict[str, Any]:
        store = self._require_store()
        try:
            ok = store.delete_wakeup(tenant_id, user_id, wakeup_id)
        except Exception as exc:
            raise self._wrap_error(exc) from exc
        if not ok:
            raise ServiceError("wakeup_not_found", f"主动唤醒规则 {wakeup_id!r} 不存在", http_status=404)
        return {"deleted": wakeup_id}

    def list_due_cron_wakeups(
        self, *, now: datetime | None = None, limit: int = 32
    ) -> list[dict[str, Any]]:
        store = self._require_store()
        now_iso = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        try:
            rows = store.list_due_cron_wakeups(now_iso, limit=limit)
        except Exception as exc:
            raise self._wrap_error(exc) from exc
        return [_row_to_item(r) for r in rows]

    def list_event_wakeups(
        self,
        *,
        tenant_id: str,
        trigger_type: str,
        project_id: str = "",
    ) -> list[dict[str, Any]]:
        store = self._require_store()
        try:
            rows = store.list_event_wakeups(tenant_id, trigger_type, project_id=project_id)
        except Exception as exc:
            raise self._wrap_error(exc) from exc
        return [_row_to_item(r) for r in rows]

    @staticmethod
    def should_skip_for_policy(
        wakeup: dict[str, Any],
        *,
        now: datetime | None = None,
        respect_quiet: bool = True,
        respect_cooldown: bool = True,
    ) -> str | None:
        """若命中静默时段或冷却期返回跳过原因，否则返回 ``None``。"""
        ref = (now or datetime.now(UTC)).astimezone(UTC)
        if respect_quiet and is_in_quiet_hours(
            ref,
            str(wakeup.get("timezone") or DEFAULT_TIMEZONE),
            str(wakeup.get("quietStart") or ""),
            str(wakeup.get("quietEnd") or ""),
        ):
            return "quiet_hours"
        if respect_cooldown:
            cd = max(0, int(wakeup.get("cooldownSeconds") or 0))
            last_dt = _parse_iso(wakeup.get("lastRunAt"))
            if cd > 0 and last_dt is not None:
                elapsed = (ref - last_dt).total_seconds()
                if elapsed < cd:
                    return "cooldown"
        return None

    def advance_cron_next_run(
        self,
        *,
        tenant_id: str,
        wakeup_id: str,
        cron_expr: str,
        timezone: str,
        after: datetime | None = None,
    ) -> str:
        store = self._require_store()
        ref = (after or datetime.now(UTC)).astimezone(UTC)
        next_iso = next_cron_run(cron_expr, timezone, after=ref).isoformat()
        try:
            store.update_wakeup_schedule_state(
                tenant_id,
                wakeup_id,
                next_run_at=next_iso,
                update_next_run=True,
                updated_at=ref.isoformat(),
            )
        except Exception as exc:
            raise self._wrap_error(exc) from exc
        return next_iso

    def consume_once_wakeup(
        self,
        *,
        tenant_id: str,
        wakeup_id: str,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        """一次性定时规则触发前原子消费：清空 next_run_at 并自动停用（enabled=0），保证至多触发一次。"""
        store = self._require_store()
        ref = (now or datetime.now(UTC)).astimezone(UTC)
        try:
            row = store.update_wakeup_schedule_state(
                tenant_id,
                wakeup_id,
                next_run_at=None,
                update_next_run=True,
                enabled=0,
                updated_at=ref.isoformat(),
            )
        except Exception as exc:
            raise self._wrap_error(exc) from exc
        return _row_to_item(row) if row else None

    def start_run(
        self,
        *,
        wakeup: dict[str, Any],
        trigger_source: str,
        started_at: datetime | None = None,
    ) -> dict[str, Any]:
        store = self._require_store()
        stamp = (started_at or datetime.now(UTC)).astimezone(UTC).isoformat()
        row = {
            "id": f"wkr-{uuid4().hex[:10]}",
            "tenant_id": wakeup["tenantId"],
            "wakeup_id": wakeup["id"],
            "user_id": wakeup["userId"],
            "project_id": wakeup.get("projectId") or "",
            "trigger_type": wakeup["triggerType"],
            "trigger_source": str(trigger_source or wakeup["triggerType"])[:64],
            "status": "running",
            "message_id": "",
            "summary": "",
            "error_message": "",
            "started_at": stamp,
            "finished_at": None,
        }
        try:
            saved = store.insert_run(row)
        except Exception as exc:
            raise self._wrap_error(exc) from exc
        return _run_to_item(saved)

    def finish_run(
        self,
        *,
        tenant_id: str,
        wakeup_id: str,
        run_id: str,
        status: str,
        message_id: str = "",
        summary: str = "",
        error_message: str = "",
        update_last_run: bool = True,
        finished_at: datetime | None = None,
    ) -> dict[str, Any]:
        store = self._require_store()
        stamp = (finished_at or datetime.now(UTC)).astimezone(UTC).isoformat()
        # WHTEST-1176：summary 列为 TEXT，执行记录存全文（此前截 300 导致记录未展示全），前端折叠、悬停看全文。
        clean_summary = str(summary or "").strip()
        clean_err = str(error_message or "").strip()[:400]
        try:
            finished = store.finish_run(
                tenant_id,
                run_id,
                status=status,
                message_id=message_id,
                summary=clean_summary,
                error_message=clean_err,
                finished_at=stamp,
            )
            store.update_wakeup_schedule_state(
                tenant_id,
                wakeup_id,
                last_run_at=stamp if update_last_run else None,
                last_status=status,
                last_summary=clean_summary if status == "succeeded" else None,
                last_error=clean_err if status == "failed" else ("" if status == "succeeded" else None),
                updated_at=stamp,
            )
        except Exception as exc:
            raise self._wrap_error(exc) from exc
        return _run_to_item(finished) if finished else {
            "id": run_id,
            "wakeupId": wakeup_id,
            "status": status,
            "messageId": message_id,
            "summary": clean_summary,
            "errorMessage": clean_err,
            "finishedAt": stamp,
        }

    def list_runs(
        self,
        *,
        tenant_id: str,
        user_id: str,
        wakeup_id: str,
        limit: int = 20,
    ) -> dict[str, Any]:
        # 先确认规则归属人
        self.get_wakeup(tenant_id=tenant_id, user_id=user_id, wakeup_id=wakeup_id)
        store = self._require_store()
        try:
            rows = store.list_runs(tenant_id, user_id, wakeup_id, limit=limit)
        except Exception as exc:
            raise self._wrap_error(exc) from exc
        items = [_run_to_item(r) for r in rows]
        return {"items": items, "total": len(items)}

    def purge_project(self, tenant_id: str, project_id: str) -> int:
        store = self._require_store()
        try:
            return store.purge_project(tenant_id, project_id)
        except Exception as exc:
            raise self._wrap_error(exc) from exc

    # ------------------------------------------------------------------
    # Async wrappers（同步 PG IO 一律卸载到工作线程，不阻塞事件循环）
    # ------------------------------------------------------------------
    async def list_wakeups_async(self, **kwargs: Any) -> dict[str, Any]:
        return await asyncio.to_thread(self.list_wakeups, **kwargs)

    async def get_wakeup_async(self, **kwargs: Any) -> dict[str, Any]:
        return await asyncio.to_thread(self.get_wakeup, **kwargs)

    async def create_wakeup_async(self, **kwargs: Any) -> dict[str, Any]:
        return await asyncio.to_thread(self.create_wakeup, **kwargs)

    async def update_wakeup_async(self, **kwargs: Any) -> dict[str, Any]:
        return await asyncio.to_thread(self.update_wakeup, **kwargs)

    async def delete_wakeup_async(self, **kwargs: Any) -> dict[str, Any]:
        return await asyncio.to_thread(self.delete_wakeup, **kwargs)

    async def list_due_cron_wakeups_async(self, **kwargs: Any) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self.list_due_cron_wakeups, **kwargs)

    async def list_event_wakeups_async(self, **kwargs: Any) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self.list_event_wakeups, **kwargs)

    async def advance_cron_next_run_async(self, **kwargs: Any) -> str:
        return await asyncio.to_thread(self.advance_cron_next_run, **kwargs)

    async def consume_once_wakeup_async(self, **kwargs: Any) -> dict[str, Any] | None:
        return await asyncio.to_thread(self.consume_once_wakeup, **kwargs)

    async def start_run_async(self, **kwargs: Any) -> dict[str, Any]:
        return await asyncio.to_thread(self.start_run, **kwargs)

    async def finish_run_async(self, **kwargs: Any) -> dict[str, Any]:
        return await asyncio.to_thread(self.finish_run, **kwargs)

    async def list_runs_async(self, **kwargs: Any) -> dict[str, Any]:
        return await asyncio.to_thread(self.list_runs, **kwargs)

    async def purge_project_async(self, tenant_id: str, project_id: str) -> int:
        return await asyncio.to_thread(self.purge_project, tenant_id, project_id)
