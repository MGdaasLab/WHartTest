"""转交占位行的终态必达（对话回合结束侧）。

插件页把 AI 任务转交给对话执行（需求拆分 / 评审 / 对照分析、UI 自动化的生成 / 修复等）时，先在
自己的后端登记一行「进行中」占位（page-run，``progress.handoffPending``），再 ``host.openChat``；
对话回合里的任务工具认领它、续租、收尾回写终态。会话在工具认领之前就结束（用户在 AI 对话面板
里停止、模型出错、模型没有调用任务工具、工具在校验阶段就失败）时，此前没有任何一方会碰那一行：
页面的「AI 拆解中 / AI 审核中 / 生成中」只能等 150 秒租期过期，期间同一范围的再次发起被拒
「已在另一页面或对话进行中」。

这里把收口补在回合结束的那一刻：宿主建转交会话时带上占位引用（``handoff.ref`` → 会话
``handoffRef``），回合一结束就以会话发起人的身份让来源插件按引用收口占位行
（``ai/page-run-settle``），再经实时通道唤醒发起人的插件页重读。

全程尽力而为：来源插件停用、worker 不可用、发起人已失去项目访问时收口失败只告警——那一行仍按
租期过期，对话回合自身的收尾不受影响。回合停在工具审批上不算结束（对话流这时同样以 done 收尾，
但任务工具还没执行）：不收口，等批准后工具认领、或驳回后工具不执行时由续跑的那一段收口。
"""

from __future__ import annotations

import logging
from typing import Any

from wharttest_services.identity import (
    RequestIdentityContext,
    bind_request_context,
    reset_request_context,
)

logger = logging.getLogger("wharttest_server.chat")

#: 来源插件登记占位行的收口动作（需求 / UI 自动化的 worker 同名）。
SETTLE_ACTION = "ai/page-run-settle"
#: 收口后经实时通道投给发起人的事件形状（与任务回合写工具落库通知同一通道）。
SETTLE_EVENT = "plugin_data_changed"
SETTLE_EVENT_TOOL = "page_run_settle"

# 回合终态 → 占位行的结局与可读原因。
_OUTCOME_BY_TERMINAL: dict[str, tuple[str, str]] = {
    "stopped": ("cancelled", "对话已停止，本次任务未完成，可重新发起。"),
    "failed": ("failed", "对话执行出错，本次任务未完成，可重新发起。"),
    # 回合正常结束却还有没人认领的占位：模型没有调用任务工具，或工具在认领之前就失败了。
    "done": ("failed", "对话已结束，但没有执行本次任务，可重新发起。"),
}


def handoff_settle_request(session: dict[str, Any], terminal: str) -> dict[str, Any] | None:
    """这条会话的回合以 ``terminal`` 结束时要不要收口占位、收成什么；不需要时返回 None。"""
    outcome = _OUTCOME_BY_TERMINAL.get(str(terminal or ""))
    if outcome is None or not session.get("handoff"):
        return None
    plugin_id = str(session.get("sourcePlugin") or "").strip()
    ref = str(session.get("handoffRef") or "").strip()
    if not plugin_id or not ref:
        # 旧宿主建的转交会话没有占位引用：服务端不知道它对应哪一行，仍按租期过期。
        return None
    status, error = outcome
    return {
        "pluginId": plugin_id,
        "handoffId": ref,
        "status": status,
        "error": error,
        # 回合正常结束：被工具认领过的行归工具收口，这里只收没人认领的。停止 / 出错时工具已经
        # 不在跑了（回合的事件源先收尾、本钩子后触发），这一回合的占位一律收口。
        "unadoptedOnly": str(terminal) == "done",
    }


def identity_context_for(rt: Any, *, user_id: str, tenant_id: str) -> RequestIdentityContext:
    """某个用户此刻的请求身份：后台任务（任务执行器、回合收尾钩子）以发起人身份派发时用。"""
    try:
        record = rt.core.identity._users.get(user_id)
    except Exception:  # noqa: BLE001 - 身份记录只用于角色与展示名，读不到按最小身份处理
        record = None
    record = record if isinstance(record, dict) else {}
    return RequestIdentityContext(
        user_id=user_id,
        tenant_id=tenant_id,
        role=str(record.get("role") or "member"),
        display_name=str(record.get("displayName") or "").strip() or user_id,
        email=str(record.get("email") or ""),
        org_id=str(record.get("orgId") or ""),
    )


async def settle_handoff_placeholders(rt: Any, *, session: dict[str, Any], terminal: str) -> bool:
    """让来源插件收口这次转交登记的占位行，并唤醒发起人的插件页；返回是否已发出收口。"""
    request = handoff_settle_request(session, terminal)
    if request is None:
        return False
    owner = str(session.get("ownerUserId") or "").strip()
    tenant = str(session.get("tenantId") or "").strip() or "t-1"
    project = str(session.get("projectId") or "").strip()
    if not owner or not project:
        # 占位行按「租户 × 项目 × 发起人」隔离，缺项目就定位不到那一行。
        return False
    # 占位行按发起人隔离（worker 的 owner 取宿主注入的 userId）：以会话发起人身份派发，
    # 不依赖回合收尾时碰巧残留的请求上下文。
    token = bind_request_context(identity_context_for(rt, user_id=owner, tenant_id=tenant))
    try:
        await rt.dispatch_plugin_http(
            request["pluginId"],
            "POST",
            SETTLE_ACTION,
            query={},
            body={
                "handoffId": request["handoffId"],
                "status": request["status"],
                "error": request["error"],
                "unadoptedOnly": request["unadoptedOnly"],
            },
            headers={},
            project_id=project,
        )
    except Exception as exc:  # noqa: BLE001 - 收口是尽力而为：失败只告警，行仍按租期过期
        logger.warning(
            "转交回合结束后收口占位行失败（plugin=%s, err=%s）",
            request["pluginId"],
            getattr(exc, "code", None) or type(exc).__name__,
        )
        return False
    finally:
        reset_request_context(token)
    publish = getattr(getattr(rt, "chat_events", None), "publish", None)
    if callable(publish):
        try:
            publish(
                tenant,
                owner,
                SETTLE_EVENT,
                {"pluginId": request["pluginId"], "tool": SETTLE_EVENT_TOOL},
            )
        except Exception as exc:  # noqa: BLE001 - 唤醒是弱通知，投递失败不影响已完成的收口
            logger.warning("转交占位收口后唤醒插件页失败：%s", type(exc).__name__)
    return True


async def settle_handoff_for_session(
    rt: Any, *, session_id: str, scope: dict[str, Any], turn: Any
) -> None:
    """对话回合收尾钩子入口：普通会话（非转交）、停在审批上的回合、还没结束的回合什么也不做。"""
    # 若用户显式点过「停止」，即便底层流吞掉了 CancelledError 并以 done 收尾（常见于停止发生在
    # 首个输出前或模型客户端吸收取消），也必须按 stopped 强制收口占位行，绝不能误判成正常完成。
    stop_requested = bool(getattr(turn, "stop_requested", False))
    if not stop_requested and turn_parked_on_approval(turn):
        return
    terminal = "stopped" if stop_requested else str(getattr(turn, "terminal", "") or "")
    if terminal not in _OUTCOME_BY_TERMINAL:
        return
    try:
        session = rt.core.chat.get_session(session_id, **scope)
    except Exception:  # noqa: BLE001 - 回合还没收尾会话已被删除：没有可收口的占位
        return
    if not isinstance(session, dict) or not session.get("handoff"):
        return
    try:
        await settle_handoff_placeholders(rt, session=session, terminal=terminal)
    except Exception as exc:  # noqa: BLE001 - 回合收尾钩子里的兜底：收口出任何错都不能盖住回合终态
        logger.warning("转交回合结束后收口占位行异常：%s", type(exc).__name__)


def turn_parked_on_approval(turn: Any) -> bool:
    """回合是否停在工具审批上（这一段事件流以 done 结束且发过审批请求）。

    转交会话里的写工具默认需要审批：回合停在审批上时对话流同样以 done 收尾，回合登记表看到的
    终态就是 done——但任务工具还没执行、占位行还没被认领。这时收口会在用户批准之前把它判成
    「没执行」。批准后回合续跑、由工具认领并收口；驳回后工具不执行，续跑的那一段没有审批请求、
    照常触发收口。如果回合以 stopped / failed 终态结束，说明用户已显式停止或执行已出错，不再是
    等待审批态，必须照常收口占位行，否则只能干等 90–150 秒租期过期。
    """
    if str(getattr(turn, "terminal", "") or "") != "done":
        return False
    events = getattr(turn, "events", None) or []
    return any(
        isinstance(evt, dict) and evt.get("type") == "approval_requested" for evt in events
    )
