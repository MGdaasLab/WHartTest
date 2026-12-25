from __future__ import annotations

import asyncio
import copy
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from wharttest_contracts import (
    DEFAULT_ADMIN_DISPLAY_NAME,
    ApprovalItem,
    AuditEventRecord,
    ServiceError,
)
from wharttest_kernel import DataStorePort

logger = logging.getLogger("wharttest.governance")

APPROVAL_TYPES: dict[str, dict[str, str]] = {
    "plan": {"label": "测试计划", "icon": "calendar", "cls": "tag--accent"},
    "security": {"label": "安全工具", "icon": "shield", "cls": "tag--purple"},
    "deploy": {"label": "部署", "icon": "git-merge", "cls": "tag--cyan"},
    "env": {"label": "环境变更", "icon": "server", "cls": "tag--success"},
}

APPROVAL_QUICK_REASONS: list[str] = [
    "材料齐全，同意",
    "已确认风险可控",
    "缺少回滚 / 脱敏说明",
    "风险过高，暂缓",
]

APPROVAL_SLA_RULES: list[dict[str, str]] = [
    {"risk": "高", "sla": "2 小时", "escalation": "升级至部门负责人并通知值班", "review": "发布经理 + 安全负责人双人复核"},
    {"risk": "中", "sla": "4 小时", "escalation": "升级至审批人上级", "review": "单人复核"},
    {"risk": "低", "sla": "1 个工作日", "escalation": "消息提醒", "review": "单人复核"},
]

# 分类规则属于业务域内容（部署 / 安全工具 / 测试计划 / 环境变更），基座已移除这些业务域，
# 因此默认清单为空；业务插件在自己的插件包里注册分类规则后才会出现。
# 风险等级 SLA 矩阵（APPROVAL_SLA_RULES）是平台级能力，始终保留。
APPROVAL_CATEGORY_RULES: list[dict[str, str]] = []

APPROVAL_CATEGORY_RULES_EMPTY_HINT = (
    "当前基座未启用业务分类规则：部署 / 安全工具 / 测试计划 / 环境变更等业务域已从基座移除，"
    "审批按风险等级 SLA 矩阵执行；安装对应业务插件后由插件注册分类规则。"
)


class CoreAuditService:
    """Forced audit service (cannot be disabled by plugins)."""

    def __init__(self) -> None:
        self._events: list[AuditEventRecord] = []

    def record(
        self,
        *,
        tenant_id: str = "t-1",
        actor: str = "u-admin",
        action: str,
        resource: str = "",
        plugin_id: str | None = None,
        decision: str = "allow",
        reason: str = "",
        trace_id: str | None = None,
    ) -> AuditEventRecord:
        evt = AuditEventRecord(
            id=f"aud-{uuid4().hex[:10]}",
            tenant_id=tenant_id,
            plugin_id=plugin_id,
            actor=actor,
            action=action,
            resource=resource,
            decision=decision,
            reason=reason,
            trace_id=trace_id or f"tr-{uuid4().hex[:8]}",
            ts=datetime.now(UTC).isoformat(),
        )
        self._events.append(evt)
        return evt

    def list_events(self, tenant_id: str | None = None, limit: int = 100) -> list[AuditEventRecord]:
        items = [e for e in self._events if tenant_id is None or e.tenant_id == tenant_id]
        return items[-limit:]

    def query_events(
        self,
        *,
        tenant_id: str | None = None,
        actor: str | None = None,
        action: str | None = None,
        plugin_id: str | None = None,
        decision: str | None = None,
        keyword: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> dict[str, Any]:
        items = [e for e in self._events if tenant_id is None or e.tenant_id == tenant_id]
        login_count = sum(1 for e in items if "login" in e.action.lower())
        config_count = sum(
            1 for e in items if any(k in e.action.lower() for k in ("config", "role", "org", "sso", "plugin"))
        )
        denied_count = sum(1 for e in items if e.decision == "deny")

        filtered = items
        if actor:
            filtered = [e for e in filtered if e.actor == actor]
        if action:
            filtered = [e for e in filtered if action.lower() in e.action.lower()]
        if plugin_id:
            filtered = [e for e in filtered if e.plugin_id == plugin_id]
        if decision:
            filtered = [e for e in filtered if e.decision == decision]
        if keyword:
            kw = keyword.strip().lower()
            filtered = [
                e
                for e in filtered
                if kw in e.actor.lower()
                or kw in e.action.lower()
                or kw in e.resource.lower()
                or kw in e.reason.lower()
                or kw in e.trace_id.lower()
            ]

        total = len(filtered)
        ordered = list(reversed(filtered))
        start = max(0, (page - 1) * page_size)
        sliced = [e.model_dump(by_alias=True) for e in ordered[start : start + page_size]]
        return {
            "items": sliced,
            "total": total,
            "page": page,
            "pageSize": page_size,
            "summary": {
                "todayOperations": len(items),
                "loginCount": login_count,
                "configChanges": config_count,
                "deniedCount": denied_count,
            },
        }

    def export_csv(self, *, tenant_id: str = "t-1", actor: str = "u-admin") -> str:
        # Exporting logs must itself be recorded in the audit log (system-management.html §2852)
        self.record(
            tenant_id=tenant_id,
            actor=actor,
            action="audit.exported",
            resource="/api/v1/audit/export",
            decision="allow",
            reason="管理员导出审计日志",
        )
        lines = ["ID,时间,租户,操作人,动作,资源,插件ID,决策,原因,TraceID"]
        for e in self._events:
            if e.tenant_id == tenant_id:
                lines.append(
                    f"{e.id},{e.ts},{e.tenant_id},{e.actor},{e.action},{e.resource},{e.plugin_id or '-'},{e.decision},{e.reason},{e.trace_id}"
                )
        return "\n".join(lines)


def _fmt_span_minutes(minutes: float) -> str:
    mins_total = max(0, round(minutes))
    hours = mins_total // 60
    mins = mins_total % 60
    if not hours:
        return f"{mins} 分钟"
    return f"{hours} 小时" + (f" {mins} 分" if mins else "")


class CoreApprovalService:
    """Core approval workflow engine (`draft -> pending -> approved/rejected/forwarded/withdrawn/expired`).

    Supports low-level agent/tool approval requests (`create_request`, `decide`, `get`, `list_requests`)
    as well as ticket workflow actions (`approve`, `reject`, `forward`, `remind`, `withdraw`).
    """

    def __init__(self, audit: CoreAuditService | None = None):
        self._items: dict[str, ApprovalItem] = {}
        self.audit = audit
        self._base_now = datetime.now(UTC)
        self._created_seq = 0
        self._tickets: list[dict[str, Any]] = []

    def _sync_ticket_to_item(self, ticket: dict[str, Any]) -> None:
        status_map = {
            "pending": "pending",
            "processing": "pending",
            "approved": "approved",
            "rejected": "rejected",
            "forwarded": "approved",
            "withdrawn": "rejected",
        }
        mapped_state = status_map.get(ticket["status"], "pending")
        self._items[ticket["id"]] = ApprovalItem(
            id=ticket["id"],
            tenant_id=ticket.get("tenant_id", "t-1"),
            approval_type=ticket["type"],
            subject=ticket["object"],
            requester=ticket["submitter"],
            state=mapped_state,  # type: ignore[arg-type]
            decision_by=ticket.get("decidedBy"),
            reason=ticket.get("decisionNote", ""),
            created_at=ticket["submittedAtIso"],
        )
        self._prune_items()

    def _compute_sla(self, item: dict[str, Any]) -> dict[str, Any]:
        now_ms = int(self._base_now.timestamp() * 1000)
        min_ms = 60_000
        status = item["status"]
        if status == "pending":
            left_min = (item["dueAt"] - now_ms) / min_ms
            if left_min <= 0:
                return {
                    "tone": "danger",
                    "sla_status": "overdue",
                    "label": f"超时 {_fmt_span_minutes(-left_min)}",
                    "sub": "超 SLA · 已升级",
                    "remaining_minutes": round(left_min, 1),
                }
            is_near = left_min <= 120
            return {
                "tone": "warning" if is_near else "ok",
                "sla_status": "near" if is_near else "ok",
                "label": _fmt_span_minutes(left_min),
                "sub": "剩余 · 临近" if is_near else "剩余",
                "remaining_minutes": round(left_min, 1),
            }
        if status == "processing":
            remain_min = (item["dueAt"] - now_ms) / min_ms
            if remain_min <= 0:
                return {
                    "tone": "danger",
                    "sla_status": "overdue",
                    "label": f"超时 {_fmt_span_minutes(-remain_min)}",
                    "sub": "等待审批人",
                    "remaining_minutes": round(remain_min, 1),
                }
            is_near = remain_min <= 120
            return {
                "tone": "warning" if is_near else "ok",
                "sla_status": "near" if is_near else "ok",
                "label": _fmt_span_minutes(remain_min),
                "sub": "剩余",
                "remaining_minutes": round(remain_min, 1),
            }
        if status in ("approved", "rejected"):
            decided_at = item.get("decidedAt")
            if not decided_at:
                return {"tone": "idle", "sla_status": "done", "label": "—", "sub": "", "remaining_minutes": 0.0}
            used_min = (decided_at - item["submittedAt"]) / min_ms
            late_min = (decided_at - item["dueAt"]) / min_ms
            if late_min > 0:
                return {
                    "tone": "danger",
                    "sla_status": "overdue",
                    "label": f"超时 {_fmt_span_minutes(late_min)}",
                    "sub": f"处理耗时 {_fmt_span_minutes(used_min)}",
                    "remaining_minutes": round(-late_min, 1),
                }
            return {
                "tone": "success",
                "sla_status": "ok",
                "label": "按时完成",
                "sub": f"耗时 {_fmt_span_minutes(used_min)}",
                "remaining_minutes": 0.0,
            }
        if status == "forwarded":
            return {"tone": "idle", "sla_status": "forwarded", "label": "已转交", "sub": "不计入待办", "remaining_minutes": 0.0}
        if status == "withdrawn":
            return {"tone": "idle", "sla_status": "withdrawn", "label": "已撤回", "sub": "审批链已关闭", "remaining_minutes": 0.0}
        return {"tone": "idle", "sla_status": "idle", "label": "—", "sub": "", "remaining_minutes": 0.0}

    def _enrich_ticket(self, item: dict[str, Any]) -> dict[str, Any]:
        out = copy.deepcopy(item)
        t_meta = APPROVAL_TYPES.get(out["type"], APPROVAL_TYPES["plan"])
        out["typeLabel"] = t_meta["label"]
        out["typeIcon"] = t_meta["icon"]
        out["sla"] = self._compute_sla(out)
        return out

    def _tab_items(self, tab: str, actor_name: str = DEFAULT_ADMIN_DISPLAY_NAME) -> list[dict[str, Any]]:
        norm_tab = tab.lower().strip()
        if norm_tab in ("pending", "pending_me"):
            items = [t for t in self._tickets if t["status"] == "pending"]
            return sorted(items, key=lambda x: x["dueAt"])
        if norm_tab in ("mine", "initiated"):
            items = [t for t in self._tickets if t.get("mine") or t.get("submitter") == actor_name]
            return sorted(items, key=lambda x: x["submittedAt"], reverse=True)
        if norm_tab in ("done", "processed"):
            items = [
                t
                for t in self._tickets
                if t.get("decidedBy") == actor_name and t["status"] in ("approved", "rejected", "forwarded")
            ]
            return sorted(items, key=lambda x: x.get("decidedAt") or 0, reverse=True)
        return list(self._tickets)

    def get_summary_stats(self, actor_name: str = DEFAULT_ADMIN_DISPLAY_NAME) -> dict[str, Any]:
        now_ms = int(self._base_now.timestamp() * 1000)
        min_ms = 60_000
        hour_ms = 3_600_000
        pending = self._tab_items("pending", actor_name=actor_name)
        mine = self._tab_items("mine", actor_name=actor_name)
        done = self._tab_items("done", actor_name=actor_name)

        overdue = [t for t in pending if t["dueAt"] < now_ms]
        near_or_overdue = [t for t in pending if (t["dueAt"] - now_ms) / min_ms <= 120]
        high_risk = [t for t in pending if t["risk"] == "高"]
        passed = [t for t in done if t["status"] == "approved"]
        rejected = [t for t in done if t["status"] == "rejected"]

        total_ms = sum(max(0, (t.get("decidedAt") or t["submittedAt"]) - t["submittedAt"]) for t in done)
        avg_hours = round(total_ms / len(done) / hour_ms, 1) if done else 0.0

        nearest_text = "—"
        if pending:
            nearest = pending[0]
            left_min = (nearest["dueAt"] - now_ms) / min_ms
            nearest_text = f"超时 {_fmt_span_minutes(-left_min)}" if left_min < 0 else _fmt_span_minutes(left_min)

        return {
            "pendingCount": len(pending),
            "mineCount": len(mine),
            "doneCount": len(done),
            "overdueCount": len(overdue),
            "nearOrOverdueCount": len(near_or_overdue),
            "highRiskPendingCount": len(high_risk),
            "passedCount": len(passed),
            "rejectedCount": len(rejected),
            "avgHours": avg_hours,
            "nearestDueLabel": nearest_text,
        }

    def list_center_items(
        self,
        *,
        tab: str = "pending",
        approval_type: str = "all",
        risk: str = "",
        sla_status: str = "",
        keyword: str = "",
        actor_name: str = DEFAULT_ADMIN_DISPLAY_NAME,
    ) -> dict[str, Any]:
        base_list = self._tab_items(tab, actor_name=actor_name)
        enriched = [self._enrich_ticket(t) for t in base_list]
        filtered = enriched
        if approval_type and approval_type != "all":
            filtered = [t for t in filtered if t["type"] == approval_type]
        if risk:
            filtered = [t for t in filtered if t["risk"] == risk]
        if sla_status:
            filtered = [t for t in filtered if t["sla"]["sla_status"] == sla_status]
        if keyword and keyword.strip():
            kw = keyword.strip().lower()
            filtered = [
                t
                for t in filtered
                if kw in t["id"].lower()
                or kw in t["object"].lower()
                or kw in t["project"].lower()
                or kw in t["submitter"].lower()
                or kw in t["typeLabel"].lower()
            ]
        return {
            "tab": tab,
            "items": filtered,
            "total": len(filtered),
            "tabTotal": len(base_list),
            "stats": self.get_summary_stats(actor_name=actor_name),
            "tabCounts": {
                "pending": len(self._tab_items("pending", actor_name=actor_name)),
                "mine": len(self._tab_items("mine", actor_name=actor_name)),
                "done": len(self._tab_items("done", actor_name=actor_name)),
            },
        }

    def _find_ticket(self, approval_id: str) -> dict[str, Any] | None:
        for t in self._tickets:
            if t["id"] == approval_id:
                return t
        return None

    def get_center_detail(self, approval_id: str) -> dict[str, Any]:
        ticket = self._find_ticket(approval_id)
        if ticket:
            detail = self._enrich_ticket(ticket)
            detail["quickReasons"] = list(APPROVAL_QUICK_REASONS)
            return detail
        # Fallback to low-level ApprovalItem if created via runner
        item = self.get(approval_id)
        return item.model_dump(by_alias=True)

    def create_center_ticket(
        self,
        payload: dict[str, Any],
        *,
        actor_name: str = DEFAULT_ADMIN_DISPLAY_NAME,
        tenant_id: str = "t-1",
    ) -> dict[str, Any]:
        obj_name = str(payload.get("object") or payload.get("name") or "").strip()
        if not obj_name:
            raise ServiceError("invalid_approval_object", "请填写审批对象名称", http_status=400)
        appr_type = str(payload.get("type") or "plan")
        if appr_type not in APPROVAL_TYPES:
            appr_type = "plan"
        project = str(payload.get("project") or "电商平台自动化测试")
        risk = str(payload.get("risk") or "中")
        approver_raw = str(payload.get("approver") or "周航 · 测试负责人")
        parts = approver_raw.split(" · ")
        approver_name = parts[0].strip()
        approver_role = parts[1].strip() if len(parts) > 1 else "审批人"
        sla_minutes = int(payload.get("slaMinutes") or payload.get("sla_minutes") or 240)
        note = str(payload.get("note") or "").strip()

        now_ms = int(self._base_now.timestamp() * 1000)
        self._created_seq += 1
        ticket_id = f"AP-2026-{self._created_seq:04d}"
        type_label = APPROVAL_TYPES[appr_type]["label"]

        new_ticket: dict[str, Any] = {
            "id": ticket_id,
            "tenant_id": tenant_id,
            "type": appr_type,
            "project": project,
            "object": obj_name,
            "sub": f"新建申请 · {type_label} · 等待审批人处理",
            "submitter": actor_name,
            "team": "测试平台组",
            "risk": risk,
            "submittedAt": now_ms,
            "dueAt": now_ms + sla_minutes * 60_000,
            "submittedAtIso": self._base_now.isoformat(),
            "dueAtIso": (self._base_now + timedelta(minutes=sla_minutes)).isoformat(),
            "status": "processing",
            "mine": True,
            "remindCount": 0,
            "chain": [
                {
                    "name": actor_name,
                    "role": "提交人 · 测试平台组",
                    "action": "提交审批",
                    "time": "刚刚",
                    "state": "done",
                    "comment": note or f"提交{type_label}审批，请评估材料与风险。",
                },
                {
                    "name": approver_name,
                    "role": approver_role,
                    "action": "待审批",
                    "time": "等待处理",
                    "state": "active",
                },
            ],
            "materials": [
                {"icon": "file-text", "name": "审批说明", "meta": note or "未填写补充说明"},
                {"icon": "clipboard-check", "name": "关联材料", "meta": "可在审批链中补充报告与截图"},
            ],
            "impact": [
                {"label": "所属项目", "value": project},
                {"label": "审批类型", "value": type_label},
                {"label": "风险等级", "value": f"{risk}风险"},
            ],
            "notice": "新建申请已进入审批链；审批人处理后结果会推送到通知中心。",
        }
        self._tickets.insert(0, new_ticket)
        self._sync_ticket_to_item(new_ticket)
        if self.audit:
            self.audit.record(
                tenant_id=tenant_id,
                actor=actor_name,
                action="approval.created",
                resource=ticket_id,
                reason=f"{appr_type}:{obj_name}",
            )
        return self._enrich_ticket(new_ticket)

    def decide_center_ticket(
        self,
        approval_id: str,
        *,
        verdict: str,
        comment: str = "",
        actor_name: str = DEFAULT_ADMIN_DISPLAY_NAME,
        require_reject_comment: bool = True,
    ) -> dict[str, Any]:
        ticket = self._find_ticket(approval_id)
        if ticket is None:
            # Delegate to low-level item decision
            item = self.decide(approval_id, decision=verdict, actor=actor_name, reason=comment)
            return item.model_dump(by_alias=True)

        if ticket["status"] != "pending":
            raise ServiceError(
                "approval_already_decided",
                f"Approval {approval_id!r} is already in state {ticket['status']!r}",
                http_status=409,
            )
        if verdict not in ("approved", "rejected", "allow", "deny", "approve", "reject"):
            raise ServiceError("invalid_decision", f"Unsupported decision: {verdict!r}", http_status=400)

        normalized = "approved" if verdict in ("approved", "allow", "approve") else "rejected"
        cleaned_comment = comment.strip()
        if normalized == "rejected" and require_reject_comment and not cleaned_comment:
            raise ServiceError(
                "comment_required_for_reject",
                "请填写驳回原因，便于提交人修改后重新提交",
                http_status=400,
            )

        now_ms = int(self._base_now.timestamp() * 1000)
        ticket["status"] = normalized
        ticket["decidedBy"] = actor_name
        ticket["decidedAt"] = now_ms
        ticket["decisionNote"] = cleaned_comment or "同意，材料齐全。"

        for step in reversed(ticket["chain"]):
            if step["state"] == "active":
                step["state"] = "done" if normalized == "approved" else "rejected"
                step["action"] = "审批通过" if normalized == "approved" else "审批驳回"
                step["time"] = "刚刚"
                step["comment"] = ticket["decisionNote"]
                break

        self._sync_ticket_to_item(ticket)
        if self.audit:
            self.audit.record(
                tenant_id=ticket.get("tenant_id", "t-1"),
                actor=actor_name,
                action=f"approval.{normalized}",
                resource=ticket["id"],
                reason=ticket["decisionNote"],
            )
        return self._enrich_ticket(ticket)

    def forward_center_ticket(
        self,
        approval_id: str,
        *,
        target: str,
        note: str = "",
        actor_name: str = DEFAULT_ADMIN_DISPLAY_NAME,
    ) -> dict[str, Any]:
        ticket = self._find_ticket(approval_id)
        if ticket is None:
            raise ServiceError("approval_not_found", f"Approval {approval_id!r} not found", http_status=404)
        if ticket["status"] != "pending":
            raise ServiceError(
                "approval_already_decided",
                f"Approval {approval_id!r} cannot be forwarded from state {ticket['status']!r}",
                http_status=409,
            )
        target_name = target.split(" · ")[0].strip() or "周航"
        now_ms = int(self._base_now.timestamp() * 1000)
        ticket["status"] = "forwarded"
        ticket["forwardedTo"] = target_name
        ticket["decidedBy"] = actor_name
        ticket["decidedAt"] = now_ms
        ticket["decisionNote"] = note.strip() or "因负责范围调整，转交审批。"

        for step in reversed(ticket["chain"]):
            if step["state"] == "active":
                step["state"] = "done"
                step["action"] = f"转交给 {target_name}"
                step["time"] = "刚刚"
                step["comment"] = ticket["decisionNote"]
                break

        self._sync_ticket_to_item(ticket)
        if self.audit:
            self.audit.record(
                tenant_id=ticket.get("tenant_id", "t-1"),
                actor=actor_name,
                action="approval.forwarded",
                resource=ticket["id"],
                reason=f"转交给 {target_name}: {ticket['decisionNote']}",
            )
        return self._enrich_ticket(ticket)

    def remind_center_ticket(self, approval_id: str, *, actor_name: str = DEFAULT_ADMIN_DISPLAY_NAME) -> dict[str, Any]:
        ticket = self._find_ticket(approval_id)
        if ticket is None:
            raise ServiceError("approval_not_found", f"Approval {approval_id!r} not found", http_status=404)
        ticket["remindCount"] = int(ticket.get("remindCount", 0)) + 1
        if self.audit:
            self.audit.record(
                tenant_id=ticket.get("tenant_id", "t-1"),
                actor=actor_name,
                action="approval.reminded",
                resource=ticket["id"],
                reason="催办已发送给当前审批人",
            )
        return {
            "item": self._enrich_ticket(ticket),
            "message": f"已催办「{ticket['id']}」，审批人将收到站内与邮件提醒",
        }

    def withdraw_center_ticket(self, approval_id: str, *, actor_name: str = DEFAULT_ADMIN_DISPLAY_NAME) -> dict[str, Any]:
        ticket = self._find_ticket(approval_id)
        if ticket is None:
            raise ServiceError("approval_not_found", f"Approval {approval_id!r} not found", http_status=404)
        if ticket["status"] not in ("processing", "pending"):
            raise ServiceError(
                "approval_cannot_withdraw",
                f"Approval {approval_id!r} in state {ticket['status']!r} cannot be withdrawn",
                http_status=409,
            )
        now_ms = int(self._base_now.timestamp() * 1000)
        ticket["status"] = "withdrawn"
        ticket["decidedAt"] = now_ms
        self._sync_ticket_to_item(ticket)
        if self.audit:
            self.audit.record(
                tenant_id=ticket.get("tenant_id", "t-1"),
                actor=actor_name,
                action="approval.withdrawn",
                resource=ticket["id"],
                reason="提交人撤回申请",
            )
        return self._enrich_ticket(ticket)

    @staticmethod
    def get_rules() -> dict[str, Any]:
        category_rules = copy.deepcopy(APPROVAL_CATEGORY_RULES)
        return {
            "slaMatrix": copy.deepcopy(APPROVAL_SLA_RULES),
            "categoryRules": category_rules,
            # 空数组时给出可读说明，页面与调用方不必猜"为什么没有分类规则"。
            "categoryRulesHint": "" if category_rules else APPROVAL_CATEGORY_RULES_EMPTY_HINT,
            "quickReasons": list(APPROVAL_QUICK_REASONS),
        }

    # ------------------------------------------------------------------
    # Low-level Runner / AgentScope Approval Bridge compatibility methods
    # ------------------------------------------------------------------
    MAX_APPROVAL_ITEMS = 1000

    def _prune_items(self) -> None:
        overflow = len(self._items) - self.MAX_APPROVAL_ITEMS
        if overflow <= 0:
            return
        ticket_ids = {str(t.get("id") or "") for t in self._tickets if isinstance(t, dict)}
        terminal_keys = [
            aid
            for aid, item in self._items.items()
            if aid not in ticket_ids and item.state != "pending"
        ]
        for aid in terminal_keys[:overflow]:
            self._items.pop(aid, None)
        overflow = len(self._items) - self.MAX_APPROVAL_ITEMS
        if overflow > 0:
            logger.warning(
                "审批池超过容量上限但剩余均为待处理或工单关联审批，保留全部 pending 审批单"
                "（total=%d, max=%d, overflow=%d）",
                len(self._items),
                self.MAX_APPROVAL_ITEMS,
                overflow,
            )

    def create_request(
        self,
        *,
        tenant_id: str = "t-1",
        approval_type: str,
        subject: str,
        requester: str = "u-admin",
    ) -> ApprovalItem:
        item = ApprovalItem(
            id=f"apr-{uuid4().hex[:10]}",
            tenant_id=tenant_id,
            approval_type=approval_type,
            subject=subject,
            requester=requester,
            state="pending",
            created_at=datetime.now(UTC).isoformat(),
        )
        self._items[item.id] = item
        self._prune_items()
        if self.audit:
            self.audit.record(
                tenant_id=tenant_id,
                actor=requester,
                action="approval.requested",
                resource=item.id,
                reason=f"{approval_type}:{subject}",
            )
        return item

    def expire_request(
        self,
        approval_id: str,
        *,
        reason: str = "审批已超时或被重新签发替代",
    ) -> bool:
        """Transition a pending low-level tool approval item to `expired` so it never stays pending."""
        item = self._items.get(approval_id)
        if item is None or item.state != "pending":
            return False
        item.state = "expired"
        item.decision_by = "system"
        item.reason = reason
        self._prune_items()
        return True

    def decide(
        self,
        approval_id: str,
        *,
        decision: str,
        actor: str = "u-admin",
        reason: str = "",
    ) -> ApprovalItem:
        item = self._items.get(approval_id)
        if not item:
            raise ServiceError("approval_not_found", f"Approval {approval_id!r} not found", http_status=404)
        if item.state != "pending":
            raise ServiceError(
                "approval_already_decided",
                f"Approval {approval_id!r} is already in state {item.state!r}",
                http_status=409,
            )
        if decision not in ("approved", "rejected", "allow", "deny"):
            raise ServiceError("invalid_decision", f"Unsupported decision: {decision!r}")
        normalized = "approved" if decision in ("approved", "allow") else "rejected"
        item.state = normalized
        item.decision_by = actor
        item.reason = reason
        ticket = self._find_ticket(approval_id)
        if ticket and ticket["status"] == "pending":
            ticket["status"] = normalized
            ticket["decidedBy"] = actor
            ticket["decidedAt"] = int(self._base_now.timestamp() * 1000)
            ticket["decisionNote"] = reason or "同意，材料齐全。"
        if self.audit:
            self.audit.record(
                tenant_id=item.tenant_id,
                actor=actor,
                action=f"approval.{normalized}",
                resource=item.id,
                reason=reason,
            )
        return item

    def get(self, approval_id: str) -> ApprovalItem:
        item = self._items.get(approval_id)
        if not item:
            raise ServiceError("approval_not_found", f"Approval {approval_id!r} not found", http_status=404)
        return item

    def list_requests(self, tenant_id: str = "t-1") -> list[ApprovalItem]:
        return [item for item in self._items.values() if item.tenant_id == tenant_id]


class InMemoryDataStore(DataStorePort):
    """Host-proxied KV store (`data:store`) for T1/T2 plugins.
    Strictly isolated by `(tenant_id, plugin_id, namespace)`.
    """

    def __init__(self) -> None:
        self._store: dict[tuple[str, str, str, str], dict[str, Any]] = {}

    def put(self, tenant_id: str, plugin_id: str, namespace: str, key: str, value: dict[str, Any]) -> None:
        if not tenant_id or not plugin_id:
            raise ValueError("tenant_id and plugin_id are required for data:store isolation")
        self._store[(tenant_id, plugin_id, namespace, key)] = dict(value)

    def get(self, tenant_id: str, plugin_id: str, namespace: str, key: str) -> dict[str, Any] | None:
        val = self._store.get((tenant_id, plugin_id, namespace, key))
        return dict(val) if val is not None else None

    def list_keys(self, tenant_id: str, plugin_id: str, namespace: str) -> list[str]:
        return sorted(
            k
            for (t_id, p_id, ns, k) in self._store
            if t_id == tenant_id and p_id == plugin_id and ns == namespace
        )

    def list_items(self, tenant_id: str, plugin_id: str, namespace: str) -> dict[str, dict[str, Any]]:
        return {
            k: dict(val)
            for k, val in sorted(
                (k, v)
                for (t_id, p_id, ns, k), v in self._store.items()
                if t_id == tenant_id and p_id == plugin_id and ns == namespace
            )
        }

    async def list_items_async(
        self,
        tenant_id: str,
        plugin_id: str,
        namespace: str,
    ) -> dict[str, dict[str, Any]]:
        return await asyncio.to_thread(self.list_items, tenant_id, plugin_id, namespace)

    def delete(self, tenant_id: str, plugin_id: str, namespace: str, key: str) -> bool:
        return self._store.pop((tenant_id, plugin_id, namespace, key), None) is not None

    def purge_plugin(self, plugin_id: str, tenant_id: str | None = None) -> int:
        to_delete = [
            full_key
            for full_key in self._store
            if full_key[1] == plugin_id and (tenant_id is None or full_key[0] == tenant_id)
        ]
        for k in to_delete:
            del self._store[k]
        return len(to_delete)
