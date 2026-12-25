"""Chat session lifecycle, token accounting, and AgentScope title summarization."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from pydantic import ValidationError
from wharttest_contracts import (
    AgentScopeRunner,
    CreateSessionInput,
    ExecutionTarget,
    ServiceError,
    TurnInput,
)

from .approvals import stamp_session_server_now
from .common import (
    _AUTO_TITLE_PLACEHOLDERS,
    _LEGACY_REPLY_TAG_RE,
    HANDOFF_MAX_TOOLS,
    HANDOFF_PLUGIN_ID_RE,
    HANDOFF_REF_RE,
    HANDOFF_TITLE_MAX_CHARS,
    HANDOFF_TOOL_NAME_RE,
    STOP_REASON_ERROR,
    TITLE_SUMMARY_SYSTEM_PROMPT,
    _clean_summarized_title,
    _is_keyless_url,
    _normalize_chat_layer,
    call_gateway_model_resolver,
    format_token_count,
    parse_token_count,
    promote_session,
    resolve_session_origin,
    safe_nonneg_int,
    sort_sessions_by_updated,
    summarize_stop_detail,
    touch_session_updated,
    touch_session_user_activity,
)
from .image_store import (
    apply_legacy_image_migrations_on_loop,
    collect_legacy_image_migration_jobs,
    hydrate_session_images_in_place,
    hydrate_sessions_list_in_place,
    migrate_legacy_message_images,
    prepare_legacy_image_migrations,
    purge_session_images,
    read_session_image,
)
from .turn_index import MAX_JUMP_SPAN, attach_session_turn_index, extract_latest_turn_title

logger = logging.getLogger(__name__)


_ALLOWED_APPROVAL_POLICIES = frozenset(
    {"全部需审批", "写操作需审批", "自动审批", "全部自动通过"}
)


def _parse_approval_policy(raw: Any) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if text == "只读自动通过":
        return "写操作需审批"
    if text not in _ALLOWED_APPROVAL_POLICIES:
        raise ServiceError(
            "invalid_approval_policy",
            "无效的会话工具权限策略",
            http_status=422,
        )
    return text


class ChatSessionsMixin:
    """Session bootstrap, visibility, stats/token normalization, CRUD, and LLM title summarization."""

    if TYPE_CHECKING:
        _prompts: list[dict[str, Any]]

        @classmethod
        def _reconcile_session_approvals(
            cls,
            sess: dict[str, Any],
            *,
            runner: Any | None = None,
            force_expire_all: bool = False,
            force_expire_id: str | None = None,
        ) -> bool: ...

        def _get_active_prompt_obj(self) -> dict[str, Any] | None: ...

    def __init__(self) -> None:
        self._sessions: list[dict[str, Any]] = []
        self._context_groups: list[dict[str, Any]] = []
        self._context_state: dict[str, bool] = {}
        self._history_compressed = False
        self._auto_trim = True
        self._auto_memory = True
        self._memories: list[dict[str, Any]] = []
        self._prompts: list[dict[str, Any]] = []
        self._active_prompt_id = ""
        self._prompt_seq = 0
        self._mem_seq = 0
        self._session_seq = 1

    @staticmethod
    def _session_visible(
        sess: dict[str, Any],
        *,
        owner_user_id: str | None = None,
        tenant_id: str | None = None,
        is_admin: bool = False,
    ) -> bool:
        if tenant_id and sess.get("tenantId") and sess.get("tenantId") != tenant_id:
            return False
        if not owner_user_id:
            return True
        sess_owner = sess.get("ownerUserId")
        if not sess_owner:
            return is_admin or owner_user_id == "u-admin"
        return sess_owner == owner_user_id

    def _build_usage_summary(self, visible_sessions: list[dict[str, Any]]) -> dict[str, Any]:
        if self._context_groups:
            return {
                "used": "0.0K" if not visible_sessions else "486.2K",
                "limit": "1.28M",
                "input": "0.0K" if not visible_sessions else "312.0K",
                "output": "0.0K" if not visible_sessions else "174.2K",
                "remaining": "1.28M" if not visible_sessions else "793.8K",
                "percent": 0 if not visible_sessions else 38,
            }
        limit_tokens = 1_280_000
        used_tokens = sum(self._session_token_total(s) for s in visible_sessions)
        output_tokens = 0
        for s in visible_sessions:
            for m in s.get("messages", []):
                if isinstance(m, dict) and m.get("role") == "assistant":
                    output_tokens += parse_token_count(m.get("tokens"))
        output_tokens = min(used_tokens, output_tokens)
        input_tokens = max(0, used_tokens - output_tokens)
        remaining_tokens = max(0, limit_tokens - used_tokens)
        pct = min(100, round((used_tokens / limit_tokens) * 100)) if used_tokens > 0 else 0
        return {
            "used": format_token_count(used_tokens),
            "limit": "1.28M",
            "input": format_token_count(input_tokens),
            "output": format_token_count(output_tokens),
            "remaining": format_token_count(remaining_tokens),
            "percent": pct,
        }

    @staticmethod
    def _is_main_session(sess: dict[str, Any]) -> bool:
        return sess.get("kind") == "main" or sess.get("deletable") is False

    @staticmethod
    def _pins_own_prompt(sess: dict[str, Any]) -> bool:
        """该会话是否自己记住所选的专题提示词（WHTEST-1241）。

        只有用户专题会话各自保存；主会话用专属的主会话提示词，系统执行会话（主动唤醒、插件 AI
        调用）沿用全局生效的那一个——这两类的既有口径不变。
        """
        if ChatSessionsMixin._is_main_session(sess):
            return False
        return resolve_session_origin(sess) == "user"

    def _default_topic_prompt_id(self) -> str:
        """全局生效的专题提示词 id（此前所有会话共用的那一个）；没有可用提示词时为空串。"""
        active = self._get_active_prompt_obj()
        return str((active or {}).get("id") or "")

    def _ensure_session_prompt_choice(self, sess: dict[str, Any]) -> None:
        """把「自己选过的提示词」补到还没记过的用户专题会话上（与读路径上的其它归一化同一做法）。

        升级前的旧会话没有这个字段：第一次读到时把当时生效的提示词记成它自己的，此后别的会话
        切换不再带动它；缺字段的那一刻沿用的仍是现有默认。
        """
        if not self._pins_own_prompt(sess):
            return
        pinned = str(sess.get("promptId") or "").strip()
        if self._usable_prompt(pinned) is not None:
            return
        # 所选提示词被停用 / 删除后与全局生效项同一口径：回落到缺省，不引用一个用不了的提示词。
        default_id = self._default_topic_prompt_id()
        if default_id and default_id != pinned:
            sess["promptId"] = default_id

    def _usable_prompt(self, prompt_id: Any) -> dict[str, Any] | None:
        """按 id 取一条仍可用的专题提示词（存在且未停用）；没有则为 None。"""
        pid = str(prompt_id or "").strip()
        if not pid:
            return None
        return next(
            (p for p in self._prompts if p.get("id") == pid and p.get("enabled", True)), None
        )

    def resolve_session_prompt(self, sess: dict[str, Any] | None) -> dict[str, Any] | None:
        """该会话此刻生效的专题提示词（WHTEST-1241）；没有可用提示词时为 None。

        用户专题会话用它自己记住的那一条（会话上的 promptId）；会话没有选择（旧会话 / 未设置）、
        主会话、系统执行会话，以及所选提示词已被停用 / 删除时，沿用全局生效的那一条（既有口径，
        与前端「使用中」的判定一致）。模型回合与上下文面板都只从这里取：按会话解析、不写任何共享
        状态，所以各会话的提示词互不影响，并发回合也不串。
        """
        if sess is not None and self._pins_own_prompt(sess):
            chosen = self._usable_prompt(sess.get("promptId"))
            if chosen is not None:
                return chosen
        return self._get_active_prompt_obj()

    @staticmethod
    def _main_session_id(user_id: str) -> str:
        safe_uid = re.sub(r"[^A-Za-z0-9_-]+", "-", str(user_id or "u-admin").strip()).strip("-")
        return f"main-{safe_uid or 'u-admin'}"

    def ensure_main_session(
        self,
        *,
        owner_user_id: str,
        tenant_id: str = "t-1",
        project_id: str = "",
        tz_offset_minutes: int | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """幂等获取或创建当前用户的不可删除主会话（每租户×用户唯一）。"""
        uid = str(owner_user_id or "").strip() or "u-admin"
        tid = str(tenant_id or "t-1").strip() or "t-1"
        existing = next(
            (
                s
                for s in self._sessions
                if isinstance(s, dict)
                and s.get("kind") == "main"
                and str(s.get("ownerUserId") or "") == uid
                and str(s.get("tenantId") or "t-1") == tid
            ),
            None,
        )
        created = False
        if existing is None:
            now_iso = datetime.now(UTC).isoformat()
            existing = {
                "id": self._main_session_id(uid),
                "kind": "main",
                "origin": "user",
                "deletable": False,
                "title": "主会话",
                "group": "今天",
                "updatedAt": "刚刚",
                "updatedAtTs": now_iso,
                "messageCount": 0,
                "status": "in_progress",
                "requirement": "长期主会话",
                "referencedFilesCount": 0,
                "unreadCount": 0,
                "layer": "platform",
                "ownerUserId": uid,
                "tenantId": tid,
                "stats": {
                    "tokens": "0",
                    "tokenTotal": 0,
                    "toolCalls": 0,
                    "generatedCases": 0,
                    "pendingReview": 0,
                },
                "messages": [],
            }
            if project_id:
                existing["projectId"] = project_id
            self._sessions.insert(0, existing)
            created = True
        else:
            existing["kind"] = "main"
            existing.setdefault("origin", "user")
            existing["deletable"] = False
            existing.pop("autoTitle", None)
            existing.setdefault("unreadCount", 0)
            self._normalize_session_stats(existing)

        out = self._copy_session_page(existing)
        stamp_session_server_now(out, tz_offset_minutes=tz_offset_minutes)
        return out, created

    def _find_main_session_live(
        self,
        *,
        owner_user_id: str,
        tenant_id: str = "t-1",
    ) -> dict[str, Any] | None:
        uid = str(owner_user_id or "").strip() or "u-admin"
        tid = str(tenant_id or "t-1").strip() or "t-1"
        return next(
            (
                s
                for s in self._sessions
                if isinstance(s, dict)
                and s.get("kind") == "main"
                and str(s.get("ownerUserId") or "") == uid
                and str(s.get("tenantId") or "t-1") == tid
            ),
            None,
        )

    def get_main_session_unread(
        self,
        *,
        owner_user_id: str,
        tenant_id: str = "t-1",
    ) -> dict[str, Any]:
        sess = self._find_main_session_live(owner_user_id=owner_user_id, tenant_id=tenant_id)
        if sess is None:
            return {"sessionId": "", "unreadCount": 0}
        return {
            "sessionId": str(sess.get("id") or ""),
            "unreadCount": max(0, int(sess.get("unreadCount") or 0)),
        }

    @staticmethod
    def _clear_session_unread(sess: dict[str, Any]) -> bool:
        """清零会话未读（幂等），返回是否真的发生了变化。"""
        prev = max(0, int(sess.get("unreadCount") or 0))
        sess["unreadCount"] = 0
        return prev > 0

    def mark_main_session_read(
        self,
        *,
        owner_user_id: str,
        tenant_id: str = "t-1",
    ) -> dict[str, Any]:
        """将当前用户主会话的未读计数清零（幂等）。"""
        sess = self._find_main_session_live(owner_user_id=owner_user_id, tenant_id=tenant_id)
        if sess is None:
            return {"sessionId": "", "unreadCount": 0, "changed": False}
        return {
            "sessionId": str(sess.get("id") or ""),
            "unreadCount": 0,
            "changed": self._clear_session_unread(sess),
        }

    def mark_session_read(
        self,
        session_id: str,
        *,
        owner_user_id: str | None = None,
        tenant_id: str | None = None,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        """把当前用户可见的任意会话（含 kind=system 的系统执行会话）未读清零并刷新更新时间。

        他人 / 不存在的会话沿用 ``_find_session`` 的 404 ``session_not_found``，不泄露存在性；
        返回 ``changed`` 供路由决定是否落盘与广播。``session`` 为仅含摘要的出站副本
        （WHTEST-970：messages 为空、不带 turnIndex，只保留 totalMessages / hasMore /
        latestTurnTitle 等列表口径字段），已读载荷不再随长期会话历史线性增长；
        消息正文仍由详情接口 ``get_session`` 分页按需加载。
        """
        sess = self._find_session(
            session_id,
            owner_user_id=owner_user_id,
            tenant_id=tenant_id,
            is_admin=is_admin,
        )
        changed = self._clear_session_unread(sess)
        if changed:
            touch_session_updated(sess)
        raw_msgs = sess.get("messages") if isinstance(sess.get("messages"), list) else []
        out = {k: copy.deepcopy(v) for k, v in sess.items() if k not in ("messages", "turnIndex")}
        out["messages"] = []
        out["totalMessages"] = len(raw_msgs)
        out["hasMore"] = len(raw_msgs) > 0
        out["messageCount"] = max(int(out.get("messageCount") or 0), len(raw_msgs))
        out["latestTurnTitle"] = extract_latest_turn_title(raw_msgs)
        stamp_session_server_now(out)
        return {
            "sessionId": str(sess.get("id") or ""),
            "unreadCount": 0,
            "changed": changed,
            "session": out,
        }

    def _find_system_session_live(
        self,
        *,
        owner_user_id: str,
        tenant_id: str = "t-1",
        wakeup_id: str,
    ) -> dict[str, Any] | None:
        """按 (ownerUserId, tenantId, wakeupId) 定位该唤醒唯一的「系统执行」会话。"""
        uid = str(owner_user_id or "").strip() or "u-admin"
        tid = str(tenant_id or "t-1").strip() or "t-1"
        return next(
            (
                s
                for s in self._sessions
                if isinstance(s, dict)
                and s.get("kind") == "system"
                and str(s.get("ownerUserId") or "") == uid
                and str(s.get("tenantId") or "t-1") == tid
                and str(s.get("wakeupId") or "") == wakeup_id
            ),
            None,
        )

    def refresh_system_session_wakeup_name(
        self,
        *,
        owner_user_id: str,
        tenant_id: str = "t-1",
        wakeup_id: str,
        wakeup_name: str,
    ) -> bool:
        """WHTEST-967：唤醒规则改名后立即同步系统执行会话标题，不必等下次运行。

        只刷新 ``wakeupName`` 与未被用户定制的 ``title``；用户手动改过名的会话
        （``titleCustomized``）保留用户标题。不触碰未读计数与更新时间，避免改名
        把会话顶到列表前排。返回是否有变化，供路由决定是否落盘。
        """
        clean_wid = str(wakeup_id or "").strip()
        clean_name = str(wakeup_name or "").strip() or "系统执行"
        sess = self._find_system_session_live(
            owner_user_id=owner_user_id, tenant_id=tenant_id, wakeup_id=clean_wid
        )
        if sess is None:
            return False
        changed = False
        if sess.get("wakeupName") != clean_name:
            sess["wakeupName"] = clean_name
            changed = True
        if not sess.get("titleCustomized") and sess.get("title") != clean_name:
            sess["title"] = clean_name
            changed = True
        return changed

    def append_system_run_message(
        self,
        *,
        owner_user_id: str,
        tenant_id: str = "t-1",
        project_id: str = "",
        wakeup_id: str,
        wakeup_name: str = "",
        trigger_type: str = "",
        trigger_summary: str = "",
        content: str,
        sender: str = "主动助手",
        model_id: str = "",
        tokens: int = 0,
        input_tokens: int = 0,
        output_tokens: int = 0,
        real_llm: bool = True,
        tool_calls: list[dict[str, Any]] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """把一次唤醒运行结果写进该用户 × 该唤醒唯一的「系统执行」会话（kind=system）并递增其未读。

        主会话只承载用户对话：后台主动消息一律归并到这里，不再触碰主会话与它的未读计数。
        """
        uid = str(owner_user_id or "").strip() or "u-admin"
        tid = str(tenant_id or "t-1").strip() or "t-1"
        clean_wid = str(wakeup_id or "").strip()
        clean_name = str(wakeup_name or "").strip() or "系统执行"
        clean_trigger_type = str(trigger_type or "").strip()
        clean_trigger_summary = str(trigger_summary or "").strip()
        now_dt = datetime.now(UTC)

        sess = self._find_system_session_live(owner_user_id=uid, tenant_id=tid, wakeup_id=clean_wid)
        if sess is None:
            sess = {
                "id": f"sys-{uuid4().hex[:10]}",
                "kind": "system",
                "origin": "system",
                "deletable": True,
                "title": clean_name,
                "group": "今天",
                "updatedAt": "刚刚",
                "updatedAtTs": now_dt.isoformat(),
                "messageCount": 0,
                "status": "in_progress",
                "requirement": "",
                "referencedFilesCount": 0,
                "unreadCount": 0,
                "layer": "project" if project_id else "platform",
                "ownerUserId": uid,
                "tenantId": tid,
                "wakeupId": clean_wid,
                "wakeupName": clean_name,
                "triggerType": clean_trigger_type,
                "triggerSummary": clean_trigger_summary,
                "stats": {
                    "tokens": "0",
                    "tokenTotal": 0,
                    "toolCalls": 0,
                    "generatedCases": 0,
                    "pendingReview": 0,
                },
                "messages": [],
            }
            if project_id:
                sess["projectId"] = project_id
            self._sessions.insert(0, sess)
        else:
            sess["wakeupName"] = clean_name
            sess["triggerType"] = clean_trigger_type
            sess["triggerSummary"] = clean_trigger_summary
            # WHTEST-967：唤醒规则改名后标题跟随刷新，列表与关键字搜索不再滞留旧名；
            # 用户手动改过名的会话（titleCustomized）保留用户标题，不被规则覆盖。
            if not sess.get("titleCustomized"):
                sess["title"] = clean_name
            # WHTEST-968：会话归属随最近一次运行刷新（含项目→平台回迁），
            # 避免规则跨项目迁移后列表按项目分组/筛选与消息实际归属错位。
            sess["layer"] = "project" if project_id else "platform"
            if project_id:
                sess["projectId"] = project_id
            else:
                sess.pop("projectId", None)

        msg_tokens = max(0, int(tokens or 0))
        if msg_tokens == 0 and (input_tokens or output_tokens):
            msg_tokens = max(0, int(input_tokens or 0)) + max(0, int(output_tokens or 0))

        msg: dict[str, Any] = {
            "id": f"pro-{uuid4().hex[:10]}",
            "role": "assistant",
            "sender": str(sender or "主动助手").strip(),
            "modelId": str(model_id or "").strip(),
            "time": now_dt.astimezone().strftime("%H:%M"),
            "timestamp": now_dt.isoformat(),
            "tokens": msg_tokens,
            "content": str(content or "").strip(),
            "realLlm": bool(real_llm),
            "proactive": True,
            "wakeupId": clean_wid,
            "wakeupName": clean_name,
            "triggerType": clean_trigger_type,
            "triggerSummary": clean_trigger_summary,
        }
        if tool_calls:
            msg["toolCalls"] = copy.deepcopy(tool_calls)

        msgs = sess.setdefault("messages", [])
        msgs.append(msg)
        sess["messageCount"] = len(msgs)
        sess["unreadCount"] = max(0, int(sess.get("unreadCount") or 0)) + 1
        if msg_tokens > 0:
            self._accumulate_session_tokens(
                sess,
                msg_tokens,
                input_tokens=max(0, int(input_tokens or 0)),
                output_tokens=max(0, int(output_tokens or 0)),
            )
        touch_session_updated(sess, now_dt=now_dt)
        promote_session(self._sessions, sess)

        sess_out = copy.deepcopy(sess)
        attach_session_turn_index(sess_out, msgs)
        stamp_session_server_now(sess_out)
        return sess_out, copy.deepcopy(msg)

    def list_sessions(
        self,
        *,
        keyword: str = "",
        owner_user_id: str | None = None,
        tenant_id: str | None = None,
        is_admin: bool = False,
        runner: Any | None = None,
        include_image_data: bool = False,
        tz_offset_minutes: int | None = None,
        ensure_main: bool = False,
        summary_only: bool = False,
    ) -> dict[str, Any]:
        if ensure_main and owner_user_id:
            self.ensure_main_session(
                owner_user_id=owner_user_id,
                tenant_id=tenant_id or "t-1",
                tz_offset_minutes=tz_offset_minutes,
            )
        visible_sessions: list[dict[str, Any]] = []
        for sess in self._sessions:
            if not self._session_visible(
                sess,
                owner_user_id=owner_user_id,
                tenant_id=tenant_id,
                is_admin=is_admin,
            ):
                continue
            self._normalize_session_stats(sess)
            self._ensure_session_prompt_choice(sess)
            self._normalize_session_messages(
                sess,
                fallback_tenant_id=tenant_id,
                caller_user_id=owner_user_id,
            )
            if runner is not None:
                self._reconcile_session_approvals(sess, runner=runner)
            visible_sessions.append(sess)
        if summary_only:
            items = []
            for sess in visible_sessions:
                slim = {k: copy.deepcopy(v) for k, v in sess.items() if k != "messages"}
                raw_msgs = sess.get("messages") if isinstance(sess.get("messages"), list) else []
                slim["messages"] = []
                slim["totalMessages"] = len(raw_msgs)
                slim["hasMore"] = len(raw_msgs) > 0
                slim["messageCount"] = max(int(slim.get("messageCount") or 0), len(raw_msgs))
                slim["latestTurnTitle"] = extract_latest_turn_title(raw_msgs)
                items.append(slim)
        else:
            items = copy.deepcopy(visible_sessions)
            for item in items:
                raw_msgs = item.get("messages") if isinstance(item.get("messages"), list) else []
                item["latestTurnTitle"] = extract_latest_turn_title(raw_msgs)
        if include_image_data and not summary_only:
            hydrate_sessions_list_in_place(self, items, fallback_tenant_id=tenant_id)
        if keyword and keyword.strip():
            kw = keyword.strip().lower()
            items = [
                s
                for s in items
                if kw in s["title"].lower()
                or kw in s.get("requirement", "").lower()
                or kw in str(s.get("latestTurnTitle") or "").lower()
            ]
        sort_sessions_by_updated(items)
        # 主会话始终置顶，普通会话保持原有按更新时间降序。
        items.sort(key=lambda s: 0 if self._is_main_session(s) else 1)
        now_dt = datetime.now(UTC)
        now_iso = now_dt.isoformat()
        for item in items:
            stamp_session_server_now(
                item, server_now_dt=now_dt, tz_offset_minutes=tz_offset_minutes
            )
        return {
            "items": items,
            "total": len(items),
            "usage": self._build_usage_summary(visible_sessions),
            "serverNow": now_iso,
        }

    async def list_sessions_async(
        self,
        *,
        keyword: str = "",
        owner_user_id: str | None = None,
        tenant_id: str | None = None,
        is_admin: bool = False,
        runner: Any | None = None,
        include_image_data: bool = False,
        tz_offset_minutes: int | None = None,
        ensure_main: bool = False,
        summary_only: bool = False,
    ) -> dict[str, Any]:
        """Event-loop-safe session listing: only disk image IO hops to worker threads (WHTEST-615)."""
        if ensure_main and owner_user_id:
            self.ensure_main_session(
                owner_user_id=owner_user_id,
                tenant_id=tenant_id or "t-1",
                tz_offset_minutes=tz_offset_minutes,
            )
        pre_visible = [
            s
            for s in self._sessions
            if self._session_visible(
                s,
                owner_user_id=owner_user_id,
                tenant_id=tenant_id,
                is_admin=is_admin,
            )
        ]
        jobs = collect_legacy_image_migration_jobs(
            pre_visible,
            fallback_tenant_id=tenant_id,
            caller_user_id=owner_user_id,
        )
        migrated = (
            await asyncio.to_thread(prepare_legacy_image_migrations, self, jobs) if jobs else {}
        )

        visible_sessions: list[dict[str, Any]] = []
        for sess in self._sessions:
            if not self._session_visible(
                sess,
                owner_user_id=owner_user_id,
                tenant_id=tenant_id,
                is_admin=is_admin,
            ):
                continue
            self._normalize_session_stats(sess)
            self._ensure_session_prompt_choice(sess)
            apply_legacy_image_migrations_on_loop(
                sess,
                migrated,
                fallback_tenant_id=tenant_id,
                caller_user_id=owner_user_id,
            )
            self._normalize_assistant_messages_only(sess)
            if runner is not None:
                self._reconcile_session_approvals(sess, runner=runner)
            visible_sessions.append(sess)

        if summary_only:
            items = []
            for sess in visible_sessions:
                slim = {k: copy.deepcopy(v) for k, v in sess.items() if k != "messages"}
                raw_msgs = sess.get("messages") if isinstance(sess.get("messages"), list) else []
                slim["messages"] = []
                slim["totalMessages"] = len(raw_msgs)
                slim["hasMore"] = len(raw_msgs) > 0
                slim["messageCount"] = max(int(slim.get("messageCount") or 0), len(raw_msgs))
                slim["latestTurnTitle"] = extract_latest_turn_title(raw_msgs)
                items.append(slim)
        else:
            items = copy.deepcopy(visible_sessions)
            for item in items:
                raw_msgs = item.get("messages") if isinstance(item.get("messages"), list) else []
                item["latestTurnTitle"] = extract_latest_turn_title(raw_msgs)
        usage = self._build_usage_summary(visible_sessions)
        if keyword and keyword.strip():
            kw = keyword.strip().lower()
            items = [
                s
                for s in items
                if kw in s["title"].lower()
                or kw in s.get("requirement", "").lower()
                or kw in str(s.get("latestTurnTitle") or "").lower()
            ]
        sort_sessions_by_updated(items)
        items.sort(key=lambda s: 0 if self._is_main_session(s) else 1)
        if include_image_data and items and not summary_only:
            await asyncio.to_thread(
                hydrate_sessions_list_in_place, self, items, fallback_tenant_id=tenant_id
            )
        now_dt = datetime.now(UTC)
        now_iso = now_dt.isoformat()
        for item in items:
            stamp_session_server_now(
                item, server_now_dt=now_dt, tz_offset_minutes=tz_offset_minutes
            )
        return {
            "items": items,
            "total": len(items),
            "usage": usage,
            "serverNow": now_iso,
        }

    @staticmethod
    def _session_token_total(sess: dict[str, Any]) -> int:
        """会话已累计的真实 token 数：优先读数值字段，兼容旧的字符串 stats.tokens。"""
        stats = sess.get("stats")
        if not isinstance(stats, dict):
            return 0
        raw_total = stats.get("tokenTotal")
        if isinstance(raw_total, (int, float)) and not isinstance(raw_total, bool):
            return max(0, int(raw_total))
        return parse_token_count(stats.get("tokens"))

    @staticmethod
    def _normalize_session_stats(sess: dict[str, Any]) -> None:
        """读写会话时把旧数据（如 "0.0K"、只有字符串 tokens）统一成当前口径。"""
        stats = sess.get("stats")
        if not isinstance(stats, dict):
            stats = {}
            sess["stats"] = stats
        total = ChatSessionsMixin._session_token_total(sess)
        stats["tokenTotal"] = total
        stats["tokens"] = format_token_count(total)

    @staticmethod
    def _normalize_message_meta(msg: dict[str, Any]) -> None:
        """把旧消息 tag 里的「模型名 · N tokens」拆成独立 tokens 字段，tag 只留语义状态。"""
        tag = msg.get("tag")
        if not isinstance(tag, str):
            return
        matched = _LEGACY_REPLY_TAG_RE.match(tag.strip())
        if not matched:
            return
        if matched.group("tokens"):
            token_total = int(matched.group("tokens"))
            if token_total > 0:
                msg["tokens"] = token_total
            msg.pop("tag", None)
        else:
            msg["tag"] = "实时响应"

    def _accumulate_session_tokens(
        self,
        sess: dict[str, Any],
        total_tokens: Any,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
    ) -> str:
        """把本次 LLM 返回的 token 明细累加到会话，保持总量与输入/输出/缓存口径一致。"""
        in_delta = safe_nonneg_int(input_tokens)
        out_delta = safe_nonneg_int(output_tokens)
        cr_delta = safe_nonneg_int(cache_read_tokens)
        cw_delta = safe_nonneg_int(cache_write_tokens)
        delta = max(parse_token_count(total_tokens), in_delta + out_delta)
        stats = sess.get("stats")
        if not isinstance(stats, dict):
            stats = {}
            sess["stats"] = stats
        stats["tokenTotal"] = self._session_token_total(sess) + delta
        stats["tokens"] = format_token_count(stats["tokenTotal"])
        stats["inputTokens"] = safe_nonneg_int(stats.get("inputTokens")) + in_delta
        stats["outputTokens"] = safe_nonneg_int(stats.get("outputTokens")) + out_delta
        stats["cacheReadTokens"] = safe_nonneg_int(stats.get("cacheReadTokens")) + cr_delta
        stats["cacheWriteTokens"] = safe_nonneg_int(stats.get("cacheWriteTokens")) + cw_delta
        return str(stats["tokens"])

    def _normalize_assistant_messages_only(self, sess: dict[str, Any]) -> None:
        messages = sess.get("messages")
        if not isinstance(messages, list):
            return
        for msg in messages:
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                self._normalize_message_meta(msg)

    def _normalize_session_messages(
        self,
        sess: dict[str, Any],
        *,
        fallback_tenant_id: str | None = None,
        caller_user_id: str | None = None,
    ) -> None:
        """读会话时归一化 assistant 底栏口径，并将历史内联 base64 图片外置为轻量 URL 引用。"""
        migrate_legacy_message_images(
            self,
            sess,
            fallback_tenant_id=fallback_tenant_id,
            caller_user_id=caller_user_id,
        )
        self._normalize_assistant_messages_only(sess)

    def _find_session_in_memory(
        self,
        session_id: str,
        *,
        owner_user_id: str | None = None,
        tenant_id: str | None = None,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        for s in self._sessions:
            if s["id"] == session_id:
                if not self._session_visible(
                    s,
                    owner_user_id=owner_user_id,
                    tenant_id=tenant_id,
                    is_admin=is_admin,
                ):
                    break
                return s
        raise ServiceError(
            "session_not_found", f"Chat session {session_id!r} not found", http_status=404
        )

    def _find_session(
        self,
        session_id: str,
        *,
        owner_user_id: str | None = None,
        tenant_id: str | None = None,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        s = self._find_session_in_memory(
            session_id,
            owner_user_id=owner_user_id,
            tenant_id=tenant_id,
            is_admin=is_admin,
        )
        self._normalize_session_stats(s)
        self._normalize_session_messages(
            s,
            fallback_tenant_id=tenant_id,
            caller_user_id=owner_user_id,
        )
        return s

    @staticmethod
    def _slice_messages_page(
        all_messages: list[dict[str, Any]],
        *,
        limit: int | None = None,
        before_id: str | None = None,
        until_id: str | None = None,
    ) -> tuple[list[dict[str, Any]], bool, str | None, int]:
        """按可选游标 ``before_id``、跳转目标 ``until_id`` 与条数 ``limit`` 截取历史消息页；均省略时全量返回。"""
        total = len(all_messages)
        clean_before = str(before_id or "").strip()
        clean_until = str(until_id or "").strip()
        if limit is None and not clean_before and not clean_until:
            oldest = str(all_messages[0].get("id") or "") if all_messages else None
            return all_messages, False, oldest or None, total

        page_size = max(1, min(200, int(limit) if limit is not None else 40))
        if clean_before:
            anchor_idx = next(
                (
                    i
                    for i, m in enumerate(all_messages)
                    if isinstance(m, dict) and str(m.get("id") or "") == clean_before
                ),
                None,
            )
            if anchor_idx is None:
                return [], False, None, total
            start = max(0, anchor_idx - page_size)
            if clean_until:
                target_idx = next(
                    (
                        i
                        for i in range(anchor_idx)
                        if isinstance(all_messages[i], dict)
                        and str(all_messages[i].get("id") or "") == clean_until
                    ),
                    None,
                )
                if target_idx is not None:
                    # 跨页跳转：拉到目标消息前 4 条作上下文缓冲，单次跨度上限 MAX_JUMP_SPAN 防爆内存。
                    desired = max(0, target_idx - 4)
                    start = max(0, max(anchor_idx - MAX_JUMP_SPAN, min(start, desired)))
            sliced = all_messages[start:anchor_idx]
            has_more = start > 0
        else:
            start = max(0, total - page_size)
            if clean_until:
                target_idx = next(
                    (
                        i
                        for i, m in enumerate(all_messages)
                        if isinstance(m, dict) and str(m.get("id") or "") == clean_until
                    ),
                    None,
                )
                if target_idx is not None:
                    desired = max(0, target_idx - 4)
                    start = max(0, max(total - MAX_JUMP_SPAN, min(start, desired)))
            sliced = all_messages[start:]
            has_more = start > 0
        oldest = str(sliced[0].get("id") or "") if sliced else None
        return sliced, has_more, oldest or None, total

    @classmethod
    def _copy_session_page(
        cls,
        sess: dict[str, Any],
        *,
        limit: int | None = None,
        before_id: str | None = None,
        until_id: str | None = None,
    ) -> dict[str, Any]:
        raw_msgs = sess.get("messages") if isinstance(sess.get("messages"), list) else []
        sliced, has_more, oldest_id, total = cls._slice_messages_page(
            raw_msgs, limit=limit, before_id=before_id, until_id=until_id
        )
        out = {k: copy.deepcopy(v) for k, v in sess.items() if k != "messages"}
        out["messages"] = copy.deepcopy(sliced)
        out["totalMessages"] = total
        out["hasMore"] = has_more
        out["oldestMessageId"] = oldest_id
        attach_session_turn_index(out, raw_msgs)
        return out

    def get_session(
        self,
        session_id: str,
        *,
        owner_user_id: str | None = None,
        tenant_id: str | None = None,
        is_admin: bool = False,
        runner: Any | None = None,
        include_image_data: bool = False,
        tz_offset_minutes: int | None = None,
        limit: int | None = None,
        before_id: str | None = None,
        until_id: str | None = None,
    ) -> dict[str, Any]:
        sess = self._find_session(
            session_id,
            owner_user_id=owner_user_id,
            tenant_id=tenant_id,
            is_admin=is_admin,
        )
        if runner is not None:
            self._reconcile_session_approvals(sess, runner=runner)
        self._ensure_session_prompt_choice(sess)
        out = self._copy_session_page(sess, limit=limit, before_id=before_id, until_id=until_id)
        if include_image_data:
            hydrate_session_images_in_place(self, out, fallback_tenant_id=tenant_id)
        stamp_session_server_now(out, tz_offset_minutes=tz_offset_minutes)
        return out

    async def get_session_async(
        self,
        session_id: str,
        *,
        owner_user_id: str | None = None,
        tenant_id: str | None = None,
        is_admin: bool = False,
        runner: Any | None = None,
        include_image_data: bool = False,
        tz_offset_minutes: int | None = None,
        limit: int | None = None,
        before_id: str | None = None,
        until_id: str | None = None,
    ) -> dict[str, Any]:
        """Event-loop-safe session read: keeps session & approval reconciliation on the loop."""
        sess = self._find_session_in_memory(
            session_id,
            owner_user_id=owner_user_id,
            tenant_id=tenant_id,
            is_admin=is_admin,
        )
        jobs = collect_legacy_image_migration_jobs(
            [sess],
            fallback_tenant_id=tenant_id,
            caller_user_id=owner_user_id,
        )
        migrated = (
            await asyncio.to_thread(prepare_legacy_image_migrations, self, jobs) if jobs else {}
        )
        sess = self._find_session_in_memory(
            session_id,
            owner_user_id=owner_user_id,
            tenant_id=tenant_id,
            is_admin=is_admin,
        )
        self._normalize_session_stats(sess)
        apply_legacy_image_migrations_on_loop(
            sess,
            migrated,
            fallback_tenant_id=tenant_id,
            caller_user_id=owner_user_id,
        )
        self._normalize_assistant_messages_only(sess)
        if runner is not None:
            self._reconcile_session_approvals(sess, runner=runner)
        self._ensure_session_prompt_choice(sess)
        out = self._copy_session_page(sess, limit=limit, before_id=before_id, until_id=until_id)
        if include_image_data:
            await asyncio.to_thread(
                hydrate_session_images_in_place, self, out, fallback_tenant_id=tenant_id
            )
        stamp_session_server_now(out, tz_offset_minutes=tz_offset_minutes)
        return out

    def rename_session(
        self,
        session_id: str,
        payload: dict[str, Any],
        *,
        owner_user_id: str | None = None,
        tenant_id: str | None = None,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        """重命名会话，或（WHTEST-707）显式写入所选对话模型，或（WHTEST-1241）记住本会话所选提示词。

        `model` 键存在即更新：非空写入、空串清除；与发送消息的持久化同一键
        （turns 里 sess["model"]），刷新/切换会话时前端据此恢复选择。
        `promptId` 同理：非空写入、空串清除，只落在用户专题会话上（主会话与系统执行会话
        沿用既有口径，不保存自选）。
        """
        title = str(payload.get("title") or "").strip()
        model_given = "model" in payload
        model_value = str(payload.get("model") or "").strip()
        prompt_given = "promptId" in payload or "prompt_id" in payload
        prompt_value = str(
            payload.get("promptId") if "promptId" in payload else payload.get("prompt_id") or ""
        ).strip()
        approval_given = "approvalPolicy" in payload or "approval_policy" in payload
        approval_value = (
            _parse_approval_policy(
                payload["approvalPolicy"]
                if "approvalPolicy" in payload
                else payload.get("approval_policy")
            )
            if approval_given
            else None
        )
        if prompt_given and prompt_value:
            target_prompt = next((p for p in self._prompts if p.get("id") == prompt_value), None)
            if target_prompt is None:
                raise ServiceError(
                    "prompt_not_found", f"Prompt {prompt_value!r} not found", http_status=404
                )
            if not target_prompt.get("enabled", True):
                raise ServiceError(
                    "prompt_disabled",
                    f"提示词「{target_prompt.get('name')}」已停用，无法选为当前提示词",
                    http_status=400,
                )
        if not title and not model_given and not prompt_given and not approval_given:
            raise ServiceError("invalid_session_title", "会话标题不能为空", http_status=422)
        sess = self._find_session(
            session_id,
            owner_user_id=owner_user_id,
            tenant_id=tenant_id,
            is_admin=is_admin,
        )
        if title:
            sess["title"] = title
            sess.pop("autoTitle", None)
            # WHTEST-967：显式标记用户手动改名，系统执行会话此后不再随规则改名覆盖标题。
            sess["titleCustomized"] = True
        if model_given:
            if model_value:
                sess["model"] = model_value
            else:
                sess.pop("model", None)
        if prompt_given and self._pins_own_prompt(sess):
            if prompt_value:
                sess["promptId"] = prompt_value
            else:
                sess.pop("promptId", None)
                # 清除自选后回到缺省：当场记下此刻生效的那一个，之后不再跟着别的会话漂移。
                self._ensure_session_prompt_choice(sess)
        if approval_given:
            if approval_value:
                sess["approvalPolicy"] = approval_value
            else:
                sess.pop("approvalPolicy", None)
        touch_session_updated(sess)
        promote_session(self._sessions, sess)
        out = self._copy_session_page(sess)
        stamp_session_server_now(out)
        return out

    def get_session_image(
        self,
        session_id: str,
        image_id: str,
        *,
        owner_user_id: str | None = None,
        tenant_id: str | None = None,
        is_admin: bool = False,
    ) -> tuple[str, bytes]:
        sess = self._find_session(
            session_id,
            owner_user_id=owner_user_id,
            tenant_id=tenant_id,
            is_admin=is_admin,
        )
        eff_tenant = str(sess.get("tenantId") or tenant_id or "t-1")
        return read_session_image(
            self,
            tenant_id=eff_tenant,
            session_id=session_id,
            image_id=image_id,
            messages=sess.get("messages") if isinstance(sess.get("messages"), list) else [],
        )

    async def get_session_image_async(
        self,
        session_id: str,
        image_id: str,
        *,
        owner_user_id: str | None = None,
        tenant_id: str | None = None,
        is_admin: bool = False,
    ) -> tuple[str, bytes]:
        sess = self._find_session_in_memory(
            session_id,
            owner_user_id=owner_user_id,
            tenant_id=tenant_id,
            is_admin=is_admin,
        )
        eff_tenant = str(sess.get("tenantId") or tenant_id or "t-1")
        msgs_snapshot = copy.deepcopy(
            sess.get("messages") if isinstance(sess.get("messages"), list) else []
        )
        return await asyncio.to_thread(
            read_session_image,
            self,
            tenant_id=eff_tenant,
            session_id=session_id,
            image_id=image_id,
            messages=msgs_snapshot,
        )

    def delete_session(
        self,
        session_id: str,
        *,
        owner_user_id: str | None = None,
        tenant_id: str | None = None,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        sess = self._find_session_in_memory(
            session_id,
            owner_user_id=owner_user_id,
            tenant_id=tenant_id,
            is_admin=is_admin,
        )
        if self._is_main_session(sess):
            raise ServiceError(
                "main_session_protected",
                "主会话为常驻会话，不可删除",
                http_status=400,
            )
        eff_tenant = str(sess.get("tenantId") or tenant_id or "t-1")
        self._sessions.remove(sess)
        purge_session_images(self, tenant_id=eff_tenant, session_id=session_id)
        remaining = sum(
            1
            for s in self._sessions
            if self._session_visible(
                s,
                owner_user_id=owner_user_id,
                tenant_id=tenant_id,
                is_admin=is_admin,
            )
        )
        return {"deleted": session_id, "remainingTotal": remaining}

    async def delete_session_async(
        self,
        session_id: str,
        *,
        owner_user_id: str | None = None,
        tenant_id: str | None = None,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        sess = self._find_session_in_memory(
            session_id,
            owner_user_id=owner_user_id,
            tenant_id=tenant_id,
            is_admin=is_admin,
        )
        if self._is_main_session(sess):
            raise ServiceError(
                "main_session_protected",
                "主会话为常驻会话，不可删除",
                http_status=400,
            )
        eff_tenant = str(sess.get("tenantId") or tenant_id or "t-1")
        self._sessions.remove(sess)
        remaining = sum(
            1
            for s in self._sessions
            if self._session_visible(
                s,
                owner_user_id=owner_user_id,
                tenant_id=tenant_id,
                is_admin=is_admin,
            )
        )
        await asyncio.to_thread(
            purge_session_images, self, tenant_id=eff_tenant, session_id=session_id
        )
        return {"deleted": session_id, "remainingTotal": remaining}

    @staticmethod
    def _normalize_handoff_payload(payload: dict[str, Any]) -> dict[str, Any] | None:
        """Normalize the plugin handoff descriptor that turns a new session into a scoped system run.

        Fail-closed: an invalid / missing pluginId ignores the descriptor (an ordinary user session);
        unknown tool names are simply dropped here and filtered again by the runtime policy.
        """
        raw = payload.get("handoff")
        if not isinstance(raw, dict):
            return None
        plugin_id = str(raw.get("pluginId") or raw.get("plugin_id") or "").strip()
        if not plugin_id or not HANDOFF_PLUGIN_ID_RE.match(plugin_id):
            return None
        raw_tools = raw.get("tools")
        tools: list[str] = []
        if isinstance(raw_tools, list):
            for item in raw_tools:
                if len(tools) >= HANDOFF_MAX_TOOLS:
                    break
                if not isinstance(item, str):
                    continue
                name = item.strip()
                if not name or not HANDOFF_TOOL_NAME_RE.match(name) or name in tools:
                    continue
                tools.append(name)
        raw_title = str(raw.get("title") or "")
        clean_title = "".join(
            ch
            for ch in raw_title
            if ord(ch) >= 32 and ord(ch) != 127 and not (128 <= ord(ch) <= 159)
        )
        title = " ".join(clean_title.split())[:HANDOFF_TITLE_MAX_CHARS]
        # 占位引用（可选）：发起页为这次转交登记的占位行 id，只在形状合法时保留。
        raw_ref = raw.get("ref")
        ref = raw_ref.strip() if isinstance(raw_ref, str) else ""
        return {
            "pluginId": plugin_id,
            "title": title,
            "tools": tools,
            "ref": ref if ref and HANDOFF_REF_RE.match(ref) else "",
        }

    def create_session(
        self,
        payload: dict[str, Any],
        *,
        owner_user_id: str | None = None,
        tenant_id: str | None = None,
        project_id: str | None = None,
        origin: str = "user",
    ) -> dict[str, Any]:
        raw_title = str(payload.get("title") or "").strip()
        handoff = self._normalize_handoff_payload(payload)
        if handoff is not None:
            title = handoff["title"] or raw_title or "插件任务"
            auto_title = False
            norm_origin = "system"
        else:
            title = raw_title or "新建对话"
            auto_title = (
                bool(payload["autoTitle"])
                if "autoTitle" in payload
                else raw_title in _AUTO_TITLE_PLACEHOLDERS
            )
            norm_origin = "system" if str(origin or "").strip() == "system" else "user"
        req_name = str(payload.get("requirement") or "")
        sess_id = f"sess-{self._session_seq:03d}"
        self._session_seq += 1
        new_sess: dict[str, Any] = {
            "id": sess_id,
            "origin": norm_origin,
            "title": title,
            "group": "今天",
            "updatedAt": "刚刚",
            "updatedAtTs": datetime.now(UTC).isoformat(),
            "messageCount": 0,
            "status": "in_progress",
            "requirement": req_name,
            "referencedFilesCount": 0,
            "stats": {
                "tokens": "0",
                "tokenTotal": 0,
                "toolCalls": 0,
                "generatedCases": 0,
                "pendingReview": 0,
            },
            "messages": [],
        }
        if not handoff and (payload.get("pluginBuilderMode") or payload.get("plugin_builder_mode")):
            new_sess["pluginBuilderMode"] = True
        if handoff is not None:
            # 插件转交的系统执行会话：带来源插件（列表按系统会话展示）与任务级工具白名单，
            # 回合侧据此使用最小系统提示词并关闭 SOP / 记忆 / 技能 / 子智能体 / 任务板。
            new_sess["sourcePlugin"] = handoff["pluginId"]
            new_sess["handoff"] = True
            new_sess["handoffTools"] = list(handoff["tools"])
            if handoff.get("ref"):
                # 对应发起插件里的那一行「进行中」占位（progress.handoffId）：回合结束时平台据此收口。
                new_sess["handoffRef"] = str(handoff["ref"])
        if auto_title:
            new_sess["autoTitle"] = True
        if owner_user_id:
            new_sess["ownerUserId"] = owner_user_id
        if tenant_id:
            new_sess["tenantId"] = tenant_id
        if project_id:
            new_sess["projectId"] = project_id
        raw_exec_target = (
            payload.get("executionTarget")
            if "executionTarget" in payload
            else payload.get("execution_target")
        )
        parsed_exec_target = self._parse_execution_target(raw_exec_target)
        if parsed_exec_target is not None:
            new_sess["executionTarget"] = parsed_exec_target
        raw_approval_policy = (
            payload.get("approvalPolicy")
            if "approvalPolicy" in payload
            else payload.get("approval_policy")
        )
        parsed_approval_policy = _parse_approval_policy(raw_approval_policy)
        if parsed_approval_policy:
            new_sess["approvalPolicy"] = parsed_approval_policy
        new_sess["layer"] = _normalize_chat_layer(payload.get("layer"), default="platform")
        # WHTEST-707：新建会话可以带着当前所选模型一起落库（与「选择即落库」同一键 turns 里的 sess["model"]），
        # 新建未发消息就刷新也恢复得出选择；不带 model 的旧客户端照旧没有这个键。
        requested_model = str(payload.get("model") or "").strip()
        if requested_model:
            new_sess["model"] = requested_model
        # WHTEST-1241：用户新建的专题会话从创建起就记住自己所用的提示词（此刻全局生效的那一个），
        # 此后别的会话切换不带动它；系统执行会话不落这个字段，继续沿用全局缺省。
        self._ensure_session_prompt_choice(new_sess)
        self._sessions.insert(0, new_sess)
        out = copy.deepcopy(new_sess)
        out.pop("updatedAtTs", None)
        return out

    @staticmethod
    def _parse_execution_target(raw: Any) -> dict[str, Any] | None:
        if raw is None:
            return None
        try:
            target = ExecutionTarget.model_validate(raw)
        except ValidationError as exc:
            raise ServiceError(
                "invalid_execution_target",
                "执行目标配置无效：mode='node' 必须显式指定 nodeId。",
                http_status=400,
            ) from exc
        if target.mode == "none":
            return None
        return target.model_dump(by_alias=True)

    @staticmethod
    def _needs_auto_title(sess: dict[str, Any]) -> bool:
        if sess.get("kind") == "main" or sess.get("deletable") is False:
            return False
        if sess.get("autoTitle") is True:
            return True
        return str(sess.get("title") or "").strip() in _AUTO_TITLE_PLACEHOLDERS

    @staticmethod
    def _resolve_title_summary_model(
        ai_gateway: Any | None,
        fallback_model_cfg: dict[str, Any] | None = None,
        *,
        project_policy: Any | None = None,
        project_models: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        cfg: dict[str, Any] | None = None
        if ai_gateway is not None:
            if hasattr(ai_gateway, "resolve_module_model"):
                cfg = call_gateway_model_resolver(
                    ai_gateway.resolve_module_model,
                    "chat_title_summary",
                    project_policy=project_policy,
                    project_models=project_models,
                )
            elif hasattr(ai_gateway, "resolve_chat_model"):
                cfg = call_gateway_model_resolver(
                    ai_gateway.resolve_chat_model,
                    None,
                    project_policy=project_policy,
                    project_models=project_models,
                )
        if not cfg and isinstance(fallback_model_cfg, dict):
            cfg = dict(fallback_model_cfg)
        if not isinstance(cfg, dict):
            return None
        base_url = str(cfg.get("baseUrl") or "").strip()
        api_key = str(cfg.get("apiKey") or "").strip()
        if base_url and (api_key or _is_keyless_url(base_url)):
            return dict(cfg)
        return None

    async def _generate_title_via_agentscope(
        self,
        *,
        user_text: str,
        assistant_text: str,
        model_cfg: dict[str, Any],
        runner: AgentScopeRunner,
        ai_gateway: Any | None,
        tenant_id: str | None,
        project_id: str | None,
    ) -> str:
        summary_cfg = dict(model_cfg)
        summary_cfg["maxOutput"] = min(128, int(summary_cfg.get("maxOutput") or 128))
        summary_cfg["timeout"] = min(20, int(summary_cfg.get("timeout") or 20))
        model_display = str(
            summary_cfg.get("name") or summary_cfg.get("modelId") or "TitleSummary"
        )
        session_input = CreateSessionInput(
            tenant_id=tenant_id or "t-1",
            project_id=project_id or "",
            preset_id="platform-assistant",
            model_profile=str(summary_cfg.get("modelId") or "default"),
            metadata={
                "modelConfig": summary_cfg,
                "systemPrompt": TITLE_SUMMARY_SYSTEM_PROMPT,
                "stream": False,
                "disableTools": True,
                "thinkingLevel": "off",
                "maxIters": 2,
                "senderName": model_display or "TitleSummary",
                "callSource": "title_summary",
            },
        )
        prompt_text = f"用户消息：\n{user_text.strip()[:400]}"
        if assistant_text.strip():
            prompt_text += f"\n\n助手回复：\n{assistant_text.strip()[:400]}"

        parts: list[str] = []
        in_tok_sum = 0
        out_tok_sum = 0
        cache_read_sum = 0
        cache_write_sum = 0
        total_tok_sum = 0
        error_msg = ""
        ag_session = await runner.create_session(session_input)
        try:
            async for evt in ag_session.run_turn(TurnInput(prompt=prompt_text)):
                if evt.type == "text.delta":
                    delta = str(evt.data.get("delta") or evt.data.get("text") or "")
                    if delta:
                        parts.append(delta)
                elif evt.type == "usage":
                    in_t = safe_nonneg_int(evt.data.get("inputTokens"))
                    out_t = safe_nonneg_int(evt.data.get("outputTokens"))
                    cr_t = safe_nonneg_int(evt.data.get("cacheReadTokens"))
                    cw_t = safe_nonneg_int(evt.data.get("cacheWriteTokens"))
                    tot_t = evt.data.get("totalTokens")
                    step_t = safe_nonneg_int(tot_t) if tot_t is not None else (in_t + out_t)
                    in_tok_sum += in_t
                    out_tok_sum += out_t
                    cache_read_sum += cr_t
                    cache_write_sum += cw_t
                    total_tok_sum += step_t
                elif evt.type == "error":
                    error_msg = str(evt.data.get("message") or evt.data.get("code") or "执行异常")
        finally:
            close_fn = getattr(ag_session, "close", None)
            if callable(close_fn):
                try:
                    await close_fn()
                except Exception as close_exc:  # noqa: BLE001 - 会话关闭异常不得污染已完成的对话响应
                    logger.warning(
                        "关闭标题总结会话异常，已忽略（tenant_id=%s, err=%s）",
                        tenant_id or "t-1",
                        type(close_exc).__name__,
                    )

        if error_msg and not parts:
            raise RuntimeError(error_msg)
        cleaned = _clean_summarized_title("".join(parts))
        if cleaned and ai_gateway is not None and hasattr(ai_gateway, "record_module_call"):
            ai_gateway.record_module_call(
                "chat_title_summary",
                input_tokens=in_tok_sum,
                output_tokens=out_tok_sum,
                cache_read_tokens=cache_read_sum,
                cache_write_tokens=cache_write_sum,
                total_tokens=total_tok_sum,
                model_name=model_display,
            )
        return cleaned

    def _prepare_pending_title_summary(
        self,
        sess: dict[str, Any],
        *,
        user_text: str,
        assistant_text: str,
        runner: AgentScopeRunner | None,
        ai_gateway: Any | None,
        project_policy: Any | None = None,
        project_models: list[dict[str, Any]] | None = None,
    ) -> bool:
        """主对话结束时快速落定兜底标题，并在可异步总结时保留 autoTitle 标记供独立接口总结。"""
        if not self._needs_auto_title(sess):
            return False
        if not user_text.strip() or not assistant_text.strip():
            return False
        if str(sess.get("title") or "").strip() in _AUTO_TITLE_PLACEHOLDERS:
            sess["title"] = user_text.strip()[:20]
        if (
            runner is not None
            and self._resolve_title_summary_model(
                ai_gateway,
                None,
                project_policy=project_policy,
                project_models=project_models,
            )
            is not None
        ):
            sess["autoTitle"] = True
            return True
        sess.pop("autoTitle", None)
        return False

    async def summarize_session_title(
        self,
        session_id: str,
        *,
        runner: AgentScopeRunner | None,
        ai_gateway: Any | None = None,
        owner_user_id: str | None = None,
        tenant_id: str | None = None,
        project_id: str | None = None,
        project_policy: Any | None = None,
        project_models: list[dict[str, Any]] | None = None,
        is_admin: bool = False,
        only_if_pending: bool = False,
    ) -> dict[str, Any]:
        sess = self._find_session(
            session_id,
            owner_user_id=owner_user_id,
            tenant_id=tenant_id,
            is_admin=is_admin,
        )
        if only_if_pending and not self._needs_auto_title(sess):
            # 早退副本与成功路径同口径出站：弹出内部 updatedAtTs、按真实时间派生文案（WHTEST-745）。
            out = copy.deepcopy(sess)
            stamp_session_server_now(out)
            return out

        msgs = sess.get("messages") if isinstance(sess.get("messages"), list) else []
        user_msg = next(
            (
                str(m.get("content") or "").strip()
                for m in msgs
                if isinstance(m, dict)
                and m.get("role") == "user"
                and str(m.get("content") or "").strip()
            ),
            "",
        )
        if not user_msg:
            if only_if_pending:
                sess.pop("autoTitle", None)
                out = copy.deepcopy(sess)
                stamp_session_server_now(out)
                return out
            raise ServiceError("empty_session", "当前会话暂无可总结的消息", http_status=400)
        assistant_msg = next(
            (
                str(m.get("content") or "").strip()
                for m in reversed(msgs)
                if isinstance(m, dict)
                and m.get("role") == "assistant"
                and m.get("realLlm") is True
                and str(m.get("content") or "").strip()
            ),
            "",
        )
        if runner is None:
            if only_if_pending:
                if str(sess.get("title") or "").strip() in _AUTO_TITLE_PLACEHOLDERS:
                    sess["title"] = user_msg[:20]
                sess.pop("autoTitle", None)
                out = copy.deepcopy(sess)
                stamp_session_server_now(out)
                return out
            raise ServiceError(
                "agent_runner_unavailable", "AgentScope 执行运行时未就绪", http_status=503
            )
        summary_cfg = self._resolve_title_summary_model(
            ai_gateway,
            None,
            project_policy=project_policy,
            project_models=project_models,
        )
        if summary_cfg is None:
            if only_if_pending:
                if str(sess.get("title") or "").strip() in _AUTO_TITLE_PLACEHOLDERS:
                    sess["title"] = user_msg[:20]
                sess.pop("autoTitle", None)
                out = copy.deepcopy(sess)
                stamp_session_server_now(out)
                return out
            raise ServiceError(
                "summary_model_unavailable", "请先配置可用的对话模型或 API Key", http_status=400
            )

        try:
            title = await self._generate_title_via_agentscope(
                user_text=user_msg,
                assistant_text=assistant_msg,
                model_cfg=summary_cfg,
                runner=runner,
                ai_gateway=ai_gateway,
                tenant_id=tenant_id,
                project_id=project_id,
            )
        except Exception as exc:  # noqa: BLE001
            if only_if_pending:
                if self._needs_auto_title(sess):
                    if str(sess.get("title") or "").strip() in _AUTO_TITLE_PLACEHOLDERS:
                        sess["title"] = user_msg[:20]
                    sess.pop("autoTitle", None)
                out = copy.deepcopy(sess)
                stamp_session_server_now(out)
                return out
            raise ServiceError(
                "title_summary_failed", f"对话标题总结失败：{exc}", http_status=502
            ) from exc

        if not title:
            if only_if_pending:
                if self._needs_auto_title(sess):
                    if str(sess.get("title") or "").strip() in _AUTO_TITLE_PLACEHOLDERS:
                        sess["title"] = user_msg[:20]
                    sess.pop("autoTitle", None)
                out = copy.deepcopy(sess)
                stamp_session_server_now(out)
                return out
            raise ServiceError("title_summary_failed", "对话标题总结未返回有效结果", http_status=502)

        if only_if_pending and not self._needs_auto_title(sess):
            out = copy.deepcopy(sess)
            stamp_session_server_now(out)
            return out

        sess["title"] = title
        sess.pop("autoTitle", None)
        touch_session_updated(sess)
        promote_session(self._sessions, sess)
        out = self._copy_session_page(sess)
        stamp_session_server_now(out)
        return out

    def accept_generated_cases(
        self,
        session_id: str,
        count: int = 3,
        *,
        owner_user_id: str | None = None,
        tenant_id: str | None = None,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        sess = self._find_session(
            session_id,
            owner_user_id=owner_user_id,
            tenant_id=tenant_id,
            is_admin=is_admin,
        )
        sess["stats"]["pendingReview"] = int(sess["stats"].get("pendingReview", 0)) + count
        return {
            "sessionId": session_id,
            "acceptedCount": count,
            "pendingReview": sess["stats"]["pendingReview"],
            "message": f"已写入待评审列表，共 {count} 条用例",
        }

    @staticmethod
    def _format_plugin_assistant_content(raw_text: str) -> str:
        """Pretty-format bare JSON responses as fenced Markdown code blocks for readable chat history."""
        stripped = str(raw_text or "").strip()
        if not stripped:
            return ""
        if stripped[0] in ("{", "["):
            try:
                parsed = json.loads(stripped)
            except ValueError:
                return stripped
            if isinstance(parsed, (dict, list)):
                return "```json\n" + json.dumps(parsed, ensure_ascii=False, indent=2) + "\n```"
        return stripped

    def begin_plugin_ai_turn(
        self,
        *,
        title: str,
        user_content: str,
        plugin_id: str = "",
        owner_user_id: str | None = None,
        owner_display_name: str | None = None,
        tenant_id: str | None = None,
        project_id: str | None = None,
        layer: str = "project",
        model_name: str = "",
        model_id: str = "",
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Create/promote a plugin AI chat session immediately with the user message before streaming starts."""
        clean_title = str(title or "").strip()[:80] or "插件 AI 分析"
        clean_user = str(user_content or "").strip()
        norm_layer = _normalize_chat_layer(layer, default="project" if project_id else "platform")

        sess: dict[str, Any] | None = None
        req_sid = str(session_id or "").strip()
        # WHTEST-751: 会话查找必须同时匹配项目，平台层（无 project_id）只认无 projectId 的会话，
        # 否则项目 A 的插件可凭 sessionId 把问答串写进同用户项目 B / 平台层会话并置顶。
        req_project_id = str(project_id or "").strip()
        if req_sid:
            for item in self._sessions:
                if (
                    item.get("id") == req_sid
                    and str(item.get("projectId") or "").strip() == req_project_id
                    and self._session_visible(
                        item,
                        owner_user_id=owner_user_id,
                        tenant_id=tenant_id,
                    )
                ):
                    sess = item
                    break

        if sess is None:
            created = self.create_session(
                {
                    "title": clean_title,
                    "autoTitle": False,
                    "layer": norm_layer,
                    "requirement": str(plugin_id or "").strip(),
                },
                owner_user_id=owner_user_id,
                tenant_id=tenant_id,
                project_id=project_id,
                origin="system",
            )
            # WHTEST-751: 新建后必须命中刚创建的 id；严禁回退 self._sessions[0]。
            sess = next((s for s in self._sessions if s.get("id") == created["id"]), None)
            if sess is None:
                raise ServiceError(
                    "session_not_found",
                    f"Chat session {created['id']!r} not found",
                    http_status=404,
                )
            if plugin_id:
                sess["sourcePlugin"] = str(plugin_id).strip()
        else:
            if sess in self._sessions:
                self._sessions.remove(sess)
                self._sessions.insert(0, sess)
            if clean_title and not sess.get("title"):
                sess["title"] = clean_title
            if not self._is_main_session(sess):
                if plugin_id and not sess.get("sourcePlugin"):
                    sess["sourcePlugin"] = str(plugin_id).strip()
                if sess.get("sourcePlugin"):
                    sess["origin"] = "system"

        messages = sess.setdefault("messages", [])
        now_str = datetime.now().strftime("%H:%M")
        now_dt = datetime.now(UTC)
        now_iso = now_dt.isoformat()
        max_num = 0
        for m in messages:
            mid = str(m.get("id") or "")
            if mid.startswith("msg-") and mid[4:].isdigit():
                max_num = max(max_num, int(mid[4:]))
        max_num = max(max_num, len(messages))

        user_msg: dict[str, Any] = {
            "id": f"msg-{max_num + 1:03d}",
            "role": "user",
            "sender": str(owner_display_name or owner_user_id or "用户").strip(),
            "time": now_str,
            "timestamp": now_iso,
            "content": clean_user,
        }
        messages.append(user_msg)
        sess["messageCount"] = len(messages)
        touch_session_updated(sess, now_dt=now_dt)
        touch_session_user_activity(sess, now_dt=now_dt)  # WHTEST-1263

        assistant_placeholder: dict[str, Any] = {
            "id": f"msg-{max_num + 2:03d}",
            "role": "assistant",
            "sender": str(model_name or model_id or "系统助手").strip(),
            "modelId": str(model_id or "").strip(),
            "time": now_str,
            "timestamp": now_iso,
            "tokens": 0,
            "thinking": None,
            "content": "",
            "realLlm": True,
        }
        sess_out = copy.deepcopy(sess)
        stamp_session_server_now(sess_out)
        return {
            "session": sess_out,
            "userMessage": copy.deepcopy(user_msg),
            "assistantMessage": copy.deepcopy(assistant_placeholder),
        }

    def finish_plugin_ai_turn(
        self,
        session_id: str,
        *,
        assistant_msg_id: str,
        assistant_content: str,
        thinking: str | None = None,
        owner_user_id: str | None = None,
        tenant_id: str | None = None,
        project_id: str | None = None,
        model_name: str = "",
        model_id: str = "",
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        total_tokens: int = 0,
        tool_calls: list[dict[str, Any]] | None = None,
        status: str = "done",
        error_message: str | None = None,
        stop_reason: str | None = None,
        stop_detail: str | None = None,
    ) -> dict[str, Any] | None:
        """Append the finalized assistant reply to a plugin AI session opened via `begin_plugin_ai_turn`."""
        sess: dict[str, Any] | None = None
        req_project_id = str(project_id or "").strip() if project_id is not None else None
        for item in self._sessions:
            if (
                item.get("id") == session_id
                and (
                    req_project_id is None
                    or str(item.get("projectId") or "").strip() == req_project_id
                )
                and self._session_visible(
                    item,
                    owner_user_id=owner_user_id,
                    tenant_id=tenant_id,
                )
            ):
                sess = item
                break
        if sess is None:
            return None

        if sess in self._sessions:
            self._sessions.remove(sess)
            self._sessions.insert(0, sess)

        messages = sess.setdefault("messages", [])
        now_str = datetime.now().strftime("%H:%M")
        now_dt = datetime.now(UTC)
        now_iso = now_dt.isoformat()
        in_t = safe_nonneg_int(input_tokens)
        out_t = safe_nonneg_int(output_tokens)
        cr_t = safe_nonneg_int(cache_read_tokens)
        cw_t = safe_nonneg_int(cache_write_tokens)
        reply_tokens = max(safe_nonneg_int(total_tokens), in_t + out_t)

        resolved_status = str(status or "done").strip().lower()
        raw_assistant = str(assistant_content or "")
        clean_thinking = str(thinking or "").strip() or None
        clean_tool_calls = [copy.deepcopy(c) for c in (tool_calls or []) if isinstance(c, dict)]
        has_output = bool(raw_assistant.strip() or clean_thinking or clean_tool_calls)
        clean_stop_reason = str(stop_reason or "").strip()
        clean_stop_detail = (
            summarize_stop_detail(stop_detail) if str(stop_detail or "").strip() else ""
        )
        reply_tag = ""
        if resolved_status == "error":
            if has_output:
                # 与主对话自动停止同一口径：模型中途出错但已有输出时按 stopped 落盘并带
                # stopReason=error，界面显示「因模型调用出错而中断」而不是把半截正文当完整回复。
                resolved_status = "stopped"
                clean_stop_reason = clean_stop_reason or STOP_REASON_ERROR
                clean_stop_detail = clean_stop_detail or summarize_stop_detail(
                    error_message or "模型调用失败"
                )
                reply_tag = "已停止"
                formatted_assistant = self._format_plugin_assistant_content(raw_assistant)
            else:
                formatted_assistant = f"调用失败：{str(error_message or '大模型调用失败').strip()}"
                reply_tag = "调用异常"
        else:
            formatted_assistant = self._format_plugin_assistant_content(raw_assistant)
            if resolved_status == "stopped":
                # WHTEST-805: 插件 AI 流被客户端断连收尾时，与主对话 `_persist_stopped_reply`
                # 一致地标 status=stopped / tag「已停止」，前端才能区分"没回答"和"停止"。
                reply_tag = "已停止"
            elif resolved_status == "done" and not formatted_assistant.strip():
                # 工具回合可能只有工具调用 / 思考而没有收尾文字：不留空回复记录。
                formatted_assistant = (
                    "已完成本轮操作。" if clean_tool_calls else "模型未返回文字内容。"
                )

        reply_msg: dict[str, Any] = {
            "id": str(assistant_msg_id or "").strip() or f"msg-{len(messages) + 1:03d}",
            "role": "assistant",
            "sender": str(model_name or model_id or "系统助手").strip(),
            "modelId": str(model_id or "").strip(),
            "time": now_str,
            "timestamp": now_iso,
            "tokens": reply_tokens,
            "thinking": clean_thinking,
            "content": formatted_assistant,
            "realLlm": True,
        }
        if resolved_status in ("error", "stopped"):
            reply_msg["status"] = resolved_status
        if reply_tag:
            reply_msg["tag"] = reply_tag
        if resolved_status == "stopped" and clean_stop_reason:
            reply_msg["stopReason"] = clean_stop_reason
            reply_msg["stopDetail"] = clean_stop_detail
        if clean_tool_calls:
            reply_msg["toolCalls"] = clean_tool_calls
        messages.append(reply_msg)
        sess["messageCount"] = len(messages)
        touch_session_updated(sess, now_dt=now_dt)
        self._accumulate_session_tokens(
            sess,
            reply_tokens,
            input_tokens=in_t,
            output_tokens=out_t,
            cache_read_tokens=cr_t,
            cache_write_tokens=cw_t,
        )
        if clean_tool_calls:
            sess["stats"]["toolCalls"] = int(sess["stats"].get("toolCalls", 0) or 0) + len(
                clean_tool_calls
            )
        if not self._is_main_session(sess) and sess.get("sourcePlugin"):
            sess["origin"] = "system"
        sess_out = copy.deepcopy(sess)
        stamp_session_server_now(sess_out)
        return {
            "session": sess_out,
            "assistantMessage": copy.deepcopy(reply_msg),
        }

    def finalize_interrupted_plugin_ai_turns(self) -> int:
        """把上一进程遗留的「只有提问、没有回复」的插件系统会话收成「已停止」（启动期对账）。

        后台任务回合（``begin_plugin_ai_turn``）先只落用户提问占位、回复在回合终态才落库；进程被
        换 pod / 崩溃打断时，重启后登记表是空的、回复永远不会来——这些会话在对话面板里就剩一条
        孤零零的提问，连「已暂停 / 失败」标记都没有。这里在启动期（登记表必然为空，不存在误伤在跑
        回合的窗口）按「``sourcePlugin`` 会话且最后一条消息是提问」把这类孤儿补一条空的已停止回复
        （与 ``_persist_stopped_reply`` 的「首个输出之前被停止」同形状）：面板立即显示「对话已暂停」，
        用户可以重新发起，而不是对着一根提问干等。返回修复的会话数。
        """
        repaired = 0
        now_dt = datetime.now(UTC)
        now_str = now_dt.astimezone().strftime("%H:%M")
        for sess in self._sessions:
            if not str(sess.get("sourcePlugin") or "").strip():
                continue
            messages = sess.get("messages") or []
            if not messages or str(messages[-1].get("role") or "") != "user":
                continue
            reply_msg: dict[str, Any] = {
                "id": f"msg-{len(messages) + 1:03d}",
                "role": "assistant",
                "sender": "系统助手",
                "modelId": "",
                "time": now_str,
                "timestamp": now_dt.isoformat(),
                "tokens": 0,
                "thinking": None,
                "content": "",
                "realLlm": True,
                "status": "stopped",
                "tag": "已停止",
            }
            messages.append(reply_msg)
            sess["messages"] = messages
            sess["messageCount"] = len(messages)
            touch_session_updated(sess, now_dt=now_dt)
            repaired += 1
        return repaired

    def record_plugin_ai_turn(
        self,
        *,
        title: str,
        user_content: str,
        assistant_content: str,
        thinking: str | None = None,
        plugin_id: str = "",
        owner_user_id: str | None = None,
        owner_display_name: str | None = None,
        tenant_id: str | None = None,
        project_id: str | None = None,
        layer: str = "project",
        model_name: str = "",
        model_id: str = "",
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        total_tokens: int = 0,
        tool_calls: list[dict[str, Any]] | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Record a completed plugin `host.ai.complete` turn into platform chat history."""
        clean_title = str(title or "").strip()[:80] or "插件 AI 分析"
        clean_user = str(user_content or "").strip()
        formatted_assistant = self._format_plugin_assistant_content(assistant_content)
        clean_thinking = str(thinking or "").strip() or None
        norm_layer = _normalize_chat_layer(layer, default="project" if project_id else "platform")

        sess: dict[str, Any] | None = None
        req_sid = str(session_id or "").strip()
        # WHTEST-751: 会话查找必须同时匹配项目，平台层（无 project_id）只认无 projectId 的会话，
        # 否则项目 A 的插件可凭 sessionId 把问答串写进同用户项目 B / 平台层会话并置顶。
        req_project_id = str(project_id or "").strip()
        if req_sid:
            for item in self._sessions:
                if (
                    item.get("id") == req_sid
                    and str(item.get("projectId") or "").strip() == req_project_id
                    and self._session_visible(
                        item,
                        owner_user_id=owner_user_id,
                        tenant_id=tenant_id,
                    )
                ):
                    sess = item
                    break

        if sess is None:
            created = self.create_session(
                {
                    "title": clean_title,
                    "autoTitle": False,
                    "layer": norm_layer,
                    "requirement": str(plugin_id or "").strip(),
                },
                owner_user_id=owner_user_id,
                tenant_id=tenant_id,
                project_id=project_id,
                origin="system",
            )
            # WHTEST-751: 新建后必须命中刚创建的 id；严禁回退 self._sessions[0]，
            # 否则一旦未命中会把问答写进列表首个无关会话（潜在跨用户写入）。
            sess = next((s for s in self._sessions if s.get("id") == created["id"]), None)
            if sess is None:
                raise ServiceError(
                    "session_not_found",
                    f"Chat session {created['id']!r} not found",
                    http_status=404,
                )
            if plugin_id:
                sess["sourcePlugin"] = str(plugin_id).strip()
        else:
            # Promote updated session to the top of the user's conversation list
            if sess in self._sessions:
                self._sessions.remove(sess)
                self._sessions.insert(0, sess)
            if not self._is_main_session(sess):
                if plugin_id and not sess.get("sourcePlugin"):
                    sess["sourcePlugin"] = str(plugin_id).strip()
                if sess.get("sourcePlugin"):
                    sess["origin"] = "system"

        messages = sess.setdefault("messages", [])
        max_num = len(messages)
        for m in messages:
            if isinstance(m, dict):
                matched = re.match(r"^msg-(\d+)$", str(m.get("id") or ""))
                if matched:
                    max_num = max(max_num, int(matched.group(1)))

        now_str = datetime.now().strftime("%H:%M")
        in_t = safe_nonneg_int(input_tokens)
        out_t = safe_nonneg_int(output_tokens)
        cr_t = safe_nonneg_int(cache_read_tokens)
        cw_t = safe_nonneg_int(cache_write_tokens)
        reply_tokens = max(safe_nonneg_int(total_tokens), in_t + out_t)

        user_msg: dict[str, Any] = {
            "id": f"msg-{max_num + 1:03d}",
            "role": "user",
            "sender": str(owner_display_name or owner_user_id or "用户").strip(),
            "time": now_str,
            "content": clean_user,
        }
        reply_msg: dict[str, Any] = {
            "id": f"msg-{max_num + 2:03d}",
            "role": "assistant",
            "sender": str(model_name or model_id or "系统助手").strip(),
            "modelId": str(model_id or "").strip(),
            "time": now_str,
            "tokens": reply_tokens,
            "thinking": clean_thinking,
            "content": formatted_assistant,
            "realLlm": True,
        }
        clean_tool_calls = [copy.deepcopy(c) for c in (tool_calls or []) if isinstance(c, dict)]
        if clean_tool_calls:
            reply_msg["toolCalls"] = clean_tool_calls
        messages.append(user_msg)
        messages.append(reply_msg)
        sess["messageCount"] = len(messages)
        now_dt = datetime.now(UTC)
        touch_session_updated(sess, now_dt=now_dt)
        touch_session_user_activity(sess, now_dt=now_dt)  # WHTEST-1263
        now_iso = now_dt.isoformat()
        user_msg["timestamp"] = now_iso
        reply_msg["timestamp"] = now_iso
        self._accumulate_session_tokens(
            sess,
            reply_tokens,
            input_tokens=in_t,
            output_tokens=out_t,
            cache_read_tokens=cr_t,
            cache_write_tokens=cw_t,
        )
        if clean_tool_calls:
            sess["stats"]["toolCalls"] = int(sess["stats"].get("toolCalls", 0) or 0) + len(
                clean_tool_calls
            )
        out = copy.deepcopy(sess)
        stamp_session_server_now(out)
        return out
