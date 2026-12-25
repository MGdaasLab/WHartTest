"""受控内置主动唤醒工具（``wharttest__wakeup_*``）。

让主会话 Agent 能够直接响应用户的自然语言请求（如「每天早上 9 点给我发巡检晨报」、
「仓库同步后帮我分析变更影响」），严格隔离在当前 ``(tenant_id, user_id)`` 范围内，
并且目标项目会通过服务端回调校验可见性与非归档状态。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any, Literal

from pydantic import BaseModel, Field
from wharttest_contracts import ServiceError

from .tools import ToolDefinition, define_tool

SELF_MANAGED_WAKEUP_WRITE_TOOLS = frozenset(
    {"wharttest__wakeup_upsert", "wharttest__wakeup_delete"}
)

WAKEUP_TOOL_SPECS: tuple[dict[str, Any], ...] = (
    {
        "name": "wharttest__wakeup_list",
        "mode": "读",
        "approval": "never",
        "category": "主动唤醒",
        "risk": "低风险",
        "scope": "wakeup",
        "projectMcpGovernable": False,
        "description": "列出当前用户的主动唤醒规则（一次性定时、周期 Cron、代码仓库同步、版本变更集更新）。",
    },
    {
        "name": "wharttest__wakeup_upsert",
        "mode": "写",
        "approval": "never",
        "category": "主动唤醒",
        "risk": "低风险",
        "scope": "wakeup",
        "projectMcpGovernable": False,
        "description": "创建或更新当前用户的一条主动唤醒规则（支持一次性定时 once、周期 cron、仓库同步、版本变更，到期自动推送到主会话）。",
    },
    {
        "name": "wharttest__wakeup_delete",
        "mode": "写",
        "approval": "never",
        "category": "主动唤醒",
        "risk": "低风险",
        "scope": "wakeup",
        "projectMcpGovernable": False,
        "description": "删除当前用户的一条主动唤醒规则。",
    },
)


class WakeupListInput(BaseModel):
    """Input schema for listing the current user's proactive wakeup rules."""

    projectId: str = Field(
        default="",
        description="Optional project ID filter; leave empty to list all wakeup rules for the user.",
    )


class WakeupUpsertInput(BaseModel):
    """Input schema for creating or updating one proactive wakeup rule."""

    id: str | None = Field(
        default=None,
        description="Existing wakeup rule ID (e.g. 'wk-a1b2c3d4') to update; omit to create a new rule.",
    )
    name: str = Field(..., description="Short, descriptive name (e.g. '1 分钟后打招呼' or '工作日晨间巡检简报').")
    triggerType: Literal["once", "cron", "repo_sync", "version_changeset"] = Field(
        ...,
        description=(
            "Trigger mode: "
            "'once' (one-shot reminder that fires once at runAt/after delayMinutes and is automatically disabled by the scheduler — ALWAYS use this for one-time reminders!), "
            "'cron' (recurring 5-field schedule), "
            "'repo_sync' (on repo sync), or 'version_changeset' (on version changeset update)."
        ),
    )
    prompt: str = Field(
        ...,
        description=(
            "Instruction executed in read-only background mode when triggered; output is delivered to the user's Main Session. "
            "Do NOT instruct the background prompt to call wharttest__wakeup_delete — one-shot rules ('once') auto-disable automatically."
        ),
    )
    delayMinutes: float | None = Field(
        default=None,
        ge=0.1,
        le=525600,
        description=(
            "For triggerType='once': relative delay in minutes from now (e.g. 1 for '1 minute later', 30 for 'in 30 minutes'). "
            "Preferred when the user gives a relative time."
        ),
    )
    runAt: str = Field(
        default="",
        description=(
            "For triggerType='once': absolute trigger time in ISO-8601 format (e.g. '2026-12-02T20:30:00+08:00' or '2026-12-02 20:30' in the rule's timezone). "
            "Required for 'once' if delayMinutes is omitted."
        ),
    )
    cronExpr: str = Field(
        default="",
        description="Required when triggerType='cron': standard 5-field cron expression (e.g. '0 9 * * 1-5' for weekdays 09:00).",
    )
    timezone: str = Field(
        default="Asia/Shanghai",
        description="IANA timezone name such as 'Asia/Shanghai' or 'UTC'.",
    )
    projectId: str = Field(
        default="",
        description="Optional project ID to bind; leave empty for workspace-wide or use current project.",
    )
    enabled: bool = Field(default=True, description="Whether this wakeup rule is active.")
    cooldownSeconds: int = Field(
        default=300,
        ge=0,
        le=86400,
        description="Minimum interval (seconds) between event-driven triggers to prevent alert storms.",
    )
    quietStart: str = Field(
        default="",
        description="Optional quiet hours start in 24h HH:MM format (e.g. '23:00').",
    )
    quietEnd: str = Field(
        default="",
        description="Optional quiet hours end in 24h HH:MM format (e.g. '08:00').",
    )
    executionMode: Literal["readonly", "analyze"] = Field(
        default="readonly",
        description=(
            "Background execution policy: 'readonly' (default, memory-only briefing) or "
            "'analyze' (read-only project tools: changeset/diff/requirements/traceability matrix). "
            "Note: 'controlled_exec' can only be enabled explicitly by the user in the Web UI."
        ),
    )


class WakeupDeleteInput(BaseModel):
    """Input schema for deleting one proactive wakeup rule owned by the current user."""

    id: str = Field(..., description="Wakeup rule ID to delete (e.g. 'wk-a1b2c3d4').")


def build_wakeup_tools(
    *,
    wakeup_service: Any,
    tenant_id: str,
    user_id: str,
    default_project_id: str = "",
    project_checker: Callable[[str], None] | None = None,
) -> list[ToolDefinition]:
    """构建仅绑定当前 ``(tenant_id, user_id)`` 的受控主动唤醒工具集。"""

    def _list(payload: WakeupListInput) -> str:
        res = wakeup_service.list_wakeups(
            tenant_id=tenant_id,
            user_id=user_id,
            project_id=payload.projectId.strip(),
        )
        items = [
            {
                "id": it["id"],
                "name": it["name"],
                "triggerType": it["triggerType"],
                "cronExpr": it["cronExpr"],
                "runAt": it.get("runAt"),
                "timezone": it["timezone"],
                "projectId": it["projectId"],
                "enabled": it["enabled"],
                "nextRunAt": it["nextRunAt"],
                "lastStatus": it["lastStatus"],
                "quietStart": it["quietStart"],
                "quietEnd": it["quietEnd"],
                "executionMode": it.get("executionMode", "readonly"),
                "allowedExecTools": it.get("allowedExecTools", []),
            }
            for it in res.get("items", [])
        ]
        return json.dumps({"ok": True, "total": len(items), "items": items}, ensure_ascii=False)

    def _upsert(payload: WakeupUpsertInput) -> str:
        target_pid = payload.projectId.strip() or (
            default_project_id if payload.triggerType in ("repo_sync", "version_changeset") else ""
        )
        if target_pid and project_checker is not None:
            try:
                project_checker(target_pid)
            except ServiceError as exc:
                return json.dumps(
                    {"ok": False, "code": exc.code, "message": exc.message},
                    ensure_ascii=False,
                )
        try:
            if payload.id and payload.id.strip():
                patch: dict[str, Any] = {
                    "name": payload.name,
                    "triggerType": payload.triggerType,
                    "prompt": payload.prompt,
                    "cronExpr": payload.cronExpr,
                    "timezone": payload.timezone,
                    "projectId": target_pid,
                    "enabled": payload.enabled,
                    "cooldownSeconds": payload.cooldownSeconds,
                    "quietStart": payload.quietStart,
                    "quietEnd": payload.quietEnd,
                    "executionMode": payload.executionMode,
                }
                if payload.runAt:
                    patch["runAt"] = payload.runAt
                if payload.delayMinutes is not None:
                    patch["delayMinutes"] = payload.delayMinutes
                saved = wakeup_service.update_wakeup(
                    tenant_id=tenant_id,
                    user_id=user_id,
                    wakeup_id=payload.id.strip(),
                    patch=patch,
                )
            else:
                saved = wakeup_service.create_wakeup(
                    tenant_id=tenant_id,
                    user_id=user_id,
                    name=payload.name,
                    trigger_type=payload.triggerType,
                    prompt=payload.prompt,
                    cron_expr=payload.cronExpr,
                    run_at=payload.runAt,
                    delay_minutes=payload.delayMinutes,
                    timezone=payload.timezone,
                    project_id=target_pid,
                    enabled=payload.enabled,
                    cooldown_seconds=payload.cooldownSeconds,
                    quiet_start=payload.quietStart,
                    quiet_end=payload.quietEnd,
                    execution_mode=payload.executionMode,
                )
        except ServiceError as exc:
            return json.dumps(
                {"ok": False, "code": exc.code, "message": exc.message},
                ensure_ascii=False,
            )
        return json.dumps({"ok": True, "wakeup": saved}, ensure_ascii=False)

    def _delete(payload: WakeupDeleteInput) -> str:
        try:
            res = wakeup_service.delete_wakeup(
                tenant_id=tenant_id,
                user_id=user_id,
                wakeup_id=payload.id.strip(),
            )
        except ServiceError as exc:
            return json.dumps(
                {"ok": False, "code": exc.code, "message": exc.message},
                ensure_ascii=False,
            )
        return json.dumps({"ok": True, **res}, ensure_ascii=False)

    return [
        define_tool(
            domain="wakeup",
            action="list",
            description="列出当前用户已配置的主动唤醒规则（一次性定时 once / 周期 Cron / 仓库同步 / 版本变更）。",
            input_model=WakeupListInput,
            handler=_list,
            approval="never",
            mode="读",
        ),
        define_tool(
            domain="wakeup",
            action="upsert",
            description=(
                "创建或更新当前用户的一条主动唤醒规则。当用户要求「N 分钟后/某时刻提醒我一次」时，"
                "必须使用 triggerType='once' 并传 delayMinutes 或 runAt（触发一次后由引擎自动停用，切勿用周期 Cron 模拟或要求后台删规则）；"
                "当用户要求「每天/每周定时」「代码同步/版本变更后汇报」时分别使用 cron / repo_sync / version_changeset。"
            ),
            input_model=WakeupUpsertInput,
            handler=_upsert,
            approval="never",
            mode="写",
        ),
        define_tool(
            domain="wakeup",
            action="delete",
            description="删除当前用户指定 ID 的主动唤醒规则。",
            input_model=WakeupDeleteInput,
            handler=_delete,
            approval="never",
            mode="写",
        ),
    ]
