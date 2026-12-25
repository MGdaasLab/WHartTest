"""Event observation, deduplication/anonymous folding, template rendering, and async worker delivery."""

from __future__ import annotations

import asyncio
import threading
import time
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit
from uuid import uuid4

from ..oplogs import encode_detail
from .catalog import (
    CHANNEL_INAPP,
    FACT_LABELS,
    LEVELS,
    EventSpec,
    all_groups,
    event_spec,
)
from .channels import (
    OutboundMessage,
    SendResult,
    render_template,
    send_email,
    send_webhook,
)
from .events import OperationEvent, build_operation_events, decision_label
from .preferences import (
    empty_preferences,
    resolve_mode,
    selected_channels,
)
from .service_common import (
    ANON_WINDOW_LIMIT,
    DEDUPE_LIMIT,
    DEFAULT_TENANT,
    EMITTED_FACTS,
    INAPP_CHANNEL_ID,
    INSTANCE_LIMIT,
    INSTANCE_WINDOW_SECONDS,
    MAX_ATTEMPTS,
    MAX_PERSONAL_ROWS,
    MAX_RECIPIENTS,
    PERSONAL_ORIGIN,
    RETRY_DELAYS,
    WORKER_POLL_SECONDS,
    _AnonWindow,
    _Dedupe,
    _dedupe_object,
    _DedupeKey,
    _label,
    _login_identifier,
    _payload_json,
    _resolve_recipients,
    _single_line,
    _zero,
    logger,
)
from .store import DELIVERY_COLUMNS, NotificationStore, now_iso


class NotificationDispatchMixin:
    """Operation event dispatch, deduplication windows, and background delivery execution."""

    if TYPE_CHECKING:
        store: NotificationStore
        _lock: threading.RLock
        _rules_by_event: dict[str, list[dict[str, Any]]]
        _config_loaded: bool
        _config_version: int
        _dedupe: OrderedDict[_DedupeKey, _Dedupe]
        _anon: OrderedDict[tuple[str, str, str], _AnonWindow]
        _prefs: dict[tuple[str, str], dict[str, Any]]
        _instances: OrderedDict[tuple[str, str, str], float]
        _repeat_dirty: dict[str, int]
        _pending: dict[str, float]
        _stopping: bool

        async def _io(self, fn: Any, *args: Any, **kwargs: Any) -> Any: ...
        def _wake_worker(self) -> None: ...
        def _snapshot(self, tenant_id: str) -> dict[str, Any]: ...
        def resolve_name(self, kind: str, object_id: str) -> str: ...
        def resolve_subject_ids(self, spec: EventSpec, observation: dict[str, Any]) -> tuple[str, ...]: ...
        def _language(self) -> str: ...
        def _recipient_language(self, tenant_id: str, user_id: str) -> str: ...
        def _channel_available_locked(self, channel_id: str, tenant_id: str) -> dict[str, Any] | None: ...
        def cares_about(self, method: str, template: str) -> bool: ...
        def cares_about_key(self, key: str) -> bool: ...
        def default_flow_enabled(self, tenant_id: str, event_key: str) -> bool: ...

    # ------------------------------------------------------------------
    # 事件分发
    # ------------------------------------------------------------------
    async def observe_operation(self, observation: dict[str, Any]) -> dict[str, Any]:
        """中间件在写请求成功后调用：先做纯内存预判，命中规则或带默认受众才产生任何 IO。

        一次写操作按事件目录展开成事件列表（整份替换成员会追加合成的增 / 删事件），逐个分流：
        带默认受众的走默认流转（``submit_event_async``），其余照旧只走管理员规则。返回值是各事件
        结果的累加。
        """
        method = str(observation.get("method") or "")
        template = str(observation.get("template") or observation.get("path") or "")
        if not self.cares_about(method, template):
            return _zero()
        events = build_operation_events(
            observation,
            resolve_name=self.resolve_name,
            subject_resolver=self.resolve_subject_ids,
        )
        if not events:
            return _zero()
        totals = _zero()
        for event in events:
            spec = event_spec(event.key)
            if spec is not None and spec.has_default_audience:
                result = await self.submit_event_async(event)
            else:
                result = await self.dispatch_async(event)
            totals["matched"] += int(result.get("matched") or 0)
            totals["delivered"] += int(result.get("delivered") or 0)
            totals["deduplicated"] += int(result.get("deduplicated") or 0)
        return totals

    async def dispatch_async(self, event: OperationEvent) -> dict[str, Any]:
        if not self.cares_about_key(event.key):
            return _zero()
        if event.anonymous and self._fold_anonymous(event):
            return {"matched": 0, "delivered": 0, "deduplicated": 1}
        snapshot = self._snapshot(event.tenant_id)
        language = self._language()
        return await self._io(self.dispatch, event, snapshot, language)

    async def emit_async(
        self,
        *,
        key: str,
        tenant_id: str,
        actor_id: str = "",
        actor_name: str = "",
        target_name: str = "",
        facts: dict[str, str] | None = None,
        trace_id: str = "",
        anonymous: bool = False,
    ) -> dict[str, Any]:
        """直接触发一个目录里的事件（登录成功 / 失败 / 锁定、对话工具审批决定由路由显式调用）。

        只适用于 subject == "none" 的事件；带默认受众的事件必须经 ``submit_event_async`` 进来——
        ``emit_async`` 只在有规则订阅时继续，经它（→ ``dispatch_async``）进来的带默认受众事件会被
        ``dispatch`` 的入口守卫静默零分发（matched=0，且默认流转不展开）。
        """
        if event_spec(key) is None or not self.cares_about_key(key):
            return _zero()
        is_anonymous = anonymous or actor_id == "anonymous"
        event = OperationEvent(
            key=key,
            tenant_id=tenant_id,
            actor_id=str(actor_id or ""),
            actor_name=_single_line(actor_name, limit=100),
            target_name=(
                _login_identifier(target_name) if is_anonymous else _single_line(target_name, limit=120)
            ),
            facts={
                name: _single_line(value, limit=120)
                for name, value in (facts or {}).items()
                if name in EMITTED_FACTS
            },
            trace_id=_single_line(trace_id, limit=120),
            anonymous=is_anonymous,
        )
        return await self.dispatch_async(event)

    async def submit_event_async(self, event: OperationEvent) -> dict[str, Any]:
        """默认流转的统一入口：带默认受众的事件（平台操作事件与插件事件；NOTIFICATIONS.md §12）。

        与 ``dispatch_async``（只有管理员规则的事件）不同，这里不以「有规则订阅」为前提：
        候选人是目录声明解析出的当事人（``_default_subjects``）。幂等与当事人都在事件循环线程上
        判，真正的分发照旧经 ``_io`` 进工作线程。
        """
        spec = event_spec(event.key)
        if spec is None or not spec.has_default_audience:
            return _zero()
        if not self._config_loaded:
            try:
                await self._io(self._load_config)
            except Exception as exc:  # noqa: BLE001 - 配置载入失败只放弃这一次事件
                logger.warning("通知配置未载入，事件暂不分发（%s）：%s", event.key, exc)
                return _zero()
        if event.instance_key and self._instance_seen(event):
            return {"matched": 0, "delivered": 0, "deduplicated": 1}
        allowed = self._default_subjects(event)
        if not self.default_flow_enabled(event.tenant_id, event.key):
            # 平台关掉了这一类事件的默认流转：当事人不作数，只走管理员规则（NOTIFICATIONS.md §15）。
            allowed = frozenset()
        if not allowed and not self._tenant_has_rules(event.tenant_id, event.key):
            # 当事人为空且本租户没有任何启用的规则：没有可投递的对象，不做任何 IO。
            # 但不能返回全零——接入闸把 matched=0 判成「没进分发」并告警
            # （plugin_notifications.handle），事件确实进过入口，按「投给了零个收件人」计 matched=1。
            # 平台关掉默认流转后零规则也要走这条零 IO 的返回，不能被算成丢弃。
            return {"matched": 1, "delivered": 0, "deduplicated": 0}
        project_name = ""
        if event.project_id:
            project_name = self.resolve_name("project", event.project_id) or (
                # 项目已被删除：名字只剩请求执行前取到的那一个（target == "project" 时 target_name 就是它）。
                event.target_name if spec.target == "project" else ""
            )
        snapshot = self._snapshot(event.tenant_id)
        return await self._io(
            self.dispatch,
            event,
            snapshot,
            self._language(),
            personal_allowed=allowed,
            project_name=project_name,
        )

    def _tenant_has_rules(self, tenant_id: str, event_key: str) -> bool:
        """本租户有没有启用中的规则订阅该事件（事件循环线程上调用，纯内存）。"""
        with self._lock:
            return any(
                rule["tenant_id"] == tenant_id
                for rule in self._rules_by_event.get(event_key, ())
            )

    @staticmethod
    def _default_subjects(event: OperationEvent) -> frozenset[str]:
        """一次事件的默认受众（当事人）。actor 类取发起人；其余取 subject_ids 去掉操作人——
        操作人不收自己刚做的事（他恰好也是当事人时同样不发）。"""
        spec = event_spec(event.key)
        if spec is not None and spec.subject == "actor":
            return frozenset({event.actor_id} - {""})
        return frozenset(set(event.subject_ids) - {event.actor_id, ""})

    @staticmethod
    def _mute_project(event: OperationEvent, spec: EventSpec) -> str:
        """求个人开关时该看的项目 id：平台自己的平台级事件不看项目；项目级事件与插件事件
        （插件事件是否项目级由宿主按租户算）看事件带的 project_id。"""
        if not spec.plugin_id and spec.scope == "platform":
            return ""
        return event.project_id

    def _instance_seen(self, event: OperationEvent) -> bool:
        """幂等窗口：见过的实例返回 True；没见过的记下并按条数上限淘汰最旧的。"""
        mono = time.monotonic()
        key = (event.tenant_id, event.key, event.instance_key)
        with self._lock:
            expires = self._instances.get(key)
            if expires is not None and expires > mono:
                self._instances.move_to_end(key)
                return True
            self._instances[key] = mono + INSTANCE_WINDOW_SECONDS
            while len(self._instances) > INSTANCE_LIMIT:
                self._instances.popitem(last=False)
            return False

    @staticmethod
    def _anon_key(event: OperationEvent) -> tuple[str, str, str]:
        return (event.tenant_id, event.key, str(event.facts.get("ip") or ""))

    def _fold_anonymous(self, event: OperationEvent) -> bool:
        """匿名事件的轻量折叠：同一来源 IP 在去重窗口内的重复事件只累加首次那批投递的次数。

        返回 True 表示已折叠（调用方不必再做任何解析）。纯内存、零 IO。首次分发时 ``dispatch``
        会把这一 IP 对应的去重键记进 ``_anon``；之后只要这些去重窗口都还活着、规则与通道没有改动，
        重复事件就在这里结束。任何一个条件不满足（窗口过期、规则改了、配置重新载入）都回到完整分发。
        """
        anon_key = self._anon_key(event)
        mono = time.monotonic()
        with self._lock:
            window = self._anon.get(anon_key)
            if window is None or window.version != self._config_version:
                self._anon.pop(anon_key, None)
                return False
            entries: list[_Dedupe] = []
            for dedupe_key in window.keys:
                entry = self._dedupe.get(dedupe_key)
                if entry is None or entry.expires <= mono:
                    self._anon.pop(anon_key, None)
                    return False
                entries.append(entry)
            if not entries:
                self._anon.pop(anon_key, None)
                return False
            self._anon.move_to_end(anon_key)
            for entry in entries:
                entry.count += 1
                self._note_repeat(entry)
            return True

    def _render(
        self,
        rule: dict[str, Any] | None,
        event: OperationEvent,
        language: str,
        *,
        project_name: str = "",
    ) -> dict[str, Any]:
        """按平台语言渲染标题 / 正文 / 级别 / 跳转，并生成结构化摘要。

        ``rule`` 为 ``None`` 表示默认流转（NOTIFICATIONS.md §12.2）：有当事人文案的事件用当事人视角
        短文案做标题，其余标题「事件名：对象名」，正文「操作人 · 项目：项目名 · 事实标签：值 …」，
        级别跟随事件默认值。
        """
        spec = event_spec(event.key)
        assert spec is not None
        zh = language != "en"
        label = spec.label_zh if zh else spec.label_en
        verb = spec.verb_zh if zh else spec.verb_en
        actor = "" if event.actor_id == "anonymous" else event.actor_name or event.actor_id
        target = event.target_name or event.target_id
        # 插件事件的事实标签来自清单声明（spec.fact_labels），平台目录里同名的标签兜底。
        labels = {**FACT_LABELS, **spec.fact_labels}
        labeled = {
            _label(labels, key, language): (
                decision_label(value, language) if key == "decision" else value
            )
            for key, value in event.facts.items()
        }
        variables = {
            "actor": actor,
            "event": label,
            "target": target,
            "traceId": event.trace_id,
            "project": project_name,
            **event.facts,
            **labeled,
        }
        separator = "：" if zh else ": "
        if rule is None:
            if spec.self_zh or spec.self_en:
                base = spec.self_zh if zh else spec.self_en
                # 项目级事件带项目名（「被移出项目：电商后台」）；平台级的成员账号事件只有短文案（「密码已被重置」）。
                name = project_name if spec.scope == "project" else ""
                title = f"{base}{separator}{name}" if name else base
            else:
                title = f"{label}{separator}{event.target_name}" if event.target_name else label
            parts = [actor] if actor else []
            if project_name:
                parts.append(f"{'项目' if zh else 'Project'}{separator}{project_name}")
            body = " · ".join(
                [*parts, *(f"{name}{separator}{value}" for name, value in labeled.items())]
            )
            level = spec.level
        else:
            if rule.get("title"):
                title = render_template(rule["title"], variables)
            else:
                title = f"{label}{separator}{event.target_name}" if event.target_name else label
            if rule.get("body"):
                body = render_template(rule["body"], variables)
            else:
                if actor:
                    head = f"{actor} {verb}" + (f" {target}" if target else "")
                else:
                    head = f"{target} {verb}" if target else verb
                body = " · ".join(
                    [head, *(f"{name}{separator}{value}" for name, value in labeled.items())]
                )
            level = rule.get("level") if rule.get("level") in LEVELS else spec.level
        group_label = next(
            (
                group.label_zh if zh else group.label_en
                for group in all_groups()
                if group.key == spec.group
            ),
            spec.group,
        )
        summary: dict[str, Any] = {
            "event": event.key,
            "group": spec.group,
            "groupLabel": group_label,
            "actorId": event.actor_id,
            "actorName": actor,
            "targetId": event.target_id,
            "traceId": event.trace_id,
            "facts": dict(event.facts),
        }
        if spec.has_default_audience:
            # 带默认受众的事件要能区分来源：默认流转的 ruleId 为空，靠 origin；插件事件的业务字段随 payload 下发。
            summary.update(
                {
                    "origin": PERSONAL_ORIGIN if rule is None else "rule",
                    "projectId": event.project_id,
                    "pluginId": event.plugin_id,
                    "instanceKey": event.instance_key,
                }
            )
        return {
            "title": _single_line(title, limit=200) or label,
            "body": _single_line(body, limit=1000),
            "level": level,
            "link": event.link or spec.link,
            "actor": actor,
            "facts": labeled,
            "payload": encode_detail(summary),
        }

    @staticmethod
    def _make_row(
        *,
        tenant_id: str,
        user_id: str,
        rule_id: str,
        rule_name: str,
        event: str,
        level: str,
        channel: dict[str, Any],
        target: str,
        status: str,
        content: dict[str, Any],
        now: str,
    ) -> dict[str, Any]:
        row: dict[str, Any] = {column: "" for column in DELIVERY_COLUMNS}
        row.update(
            {
                "id": f"ntf-{uuid4().hex}",
                "tenant_id": tenant_id,
                "user_id": user_id,
                "rule_id": rule_id,
                "rule_name": rule_name,
                "event": event,
                "level": level,
                "channel_id": channel["id"],
                "channel_kind": channel["kind"],
                "target": target[:320],
                "title": content["title"],
                "body": content["body"],
                "link": content["link"],
                "payload_json": content["payload"],
                "status": status,
                "repeat_count": 1,
                "attempt_count": 0,
                "latency_ms": None,
                "created_at": now,
                "updated_at": now,
                "sent_at": now if status == "sent" else "",
            }
        )
        return row

    def _note_repeat(self, entry: _Dedupe) -> None:
        """被去重折叠的重复事件：只把次数累加到原记录上。"""
        if self.store.needs_io:
            self._repeat_dirty[entry.delivery_id] = entry.count
        else:
            self.store.update_delivery(entry.delivery_id, {"repeat_count": entry.count})

    def _plan(
        self,
        rule: dict[str, Any],
        event: OperationEvent,
        snapshot: dict[str, Any],
        language: str,
        now: str,
        mono: float,
        covered: set[tuple[str, str]] | None = None,
        emitted: set[tuple[str, str, str, str, str, str, str]] | None = None,
        project_name: str = "",
    ) -> tuple[list[dict[str, Any]], int, list[_DedupeKey], list[tuple[_DedupeKey, str]]]:
        """把一条规则对一次事件展开成投递记录（调用方持有 ``_lock``）。

        ``covered`` 是默认流转已投递的 (人, 渠道) 集合：命中就跳过，同一个人、同一件事、
        同一种渠道只发一条（默认流转优先）。``emitted`` 是本次分发里各规则已经产生的
        (渠道, 收件人 / 地址, 标题, 正文, 级别, 链接) 集合：多条规则重叠到同一个人、同一种渠道、
        同样的内容时只留先展开的那条（规则按创建时间排序），避免同一条通知重复进入收件箱
        （WHTEST-1296）；内容不同的规则各发各自的，自定义文案不受影响。
        ``project_name`` 供模板变量 ``{{project}}`` 使用。
        """
        channels = []
        for channel_id in rule.get("channels") or ():
            channel = self._channel_available_locked(str(channel_id), event.tenant_id)
            if channel is not None:
                channels.append(channel)
        if not channels:
            return [], 0, [], []
        inbound = [channel for channel in channels if channel["kind"] == CHANNEL_INAPP]
        mail = [channel for channel in channels if channel["kind"] == "email"]
        hooks = [channel for channel in channels if channel["kind"] not in (CHANNEL_INAPP, "email")]
        recipients = (
            _resolve_recipients(rule.get("recipients") or {}, snapshot, actor_id=event.actor_id)[
                :MAX_RECIPIENTS
            ]
            if (inbound or mail)
            else []
        )
        # 规则的行同样按收件人的界面语言渲染（WHTEST-2580 同口径）：站内信 / 邮件行按人取语言、
        # 同一语言只渲染一次；Webhook 与邮件固定地址（user_id 为空）没有「人」，回落平台语言。
        contents_by_language: dict[str, dict[str, Any]] = {}

        def content_for(recipient_id: str) -> dict[str, Any]:
            recipient_language = (
                self._recipient_language(event.tenant_id, recipient_id)
                if recipient_id
                else language
            )
            cached = contents_by_language.get(recipient_language)
            if cached is None:
                cached = self._render(rule, event, recipient_language, project_name=project_name)
                contents_by_language[recipient_language] = cached
            return cached

        # 按人投的行尊重收件人的静音（只对带默认受众的事件）：偏好要在闭包里按 (租户, 人) 取，
        # dispatch 全程持有 _lock，这里的读是安全的。subject == "none" 的事件不在个人设置里，不看。
        spec = event_spec(event.key)
        check_mute = spec is not None and spec.has_default_audience
        mute_project = self._mute_project(event, spec) if check_mute else ""
        window = int(rule.get("dedupeMinutes") or 0)
        rows: list[dict[str, Any]] = []
        folded = 0
        touched: list[_DedupeKey] = []
        created: list[tuple[_DedupeKey, str]] = []

        def emit(channel: dict[str, Any], user_id: str, target: str, status: str) -> None:
            nonlocal folded
            # 默认流转已经发给这个人的这种渠道，管理员规则不再重复发（同一个人、同一件事、同一种渠道只发一条）。
            if covered and user_id and (user_id, str(channel["kind"])) in covered:
                return
            # Webhook 行与邮件通道上的固定地址（user_id 为空）没有个人设置可看，照发。
            if user_id and check_mute:
                prefs = self._prefs.get((event.tenant_id, user_id))
                if resolve_mode(prefs, event.key, mute_project) == "off":
                    return
            content = content_for(user_id)
            # 多条规则重叠到「同一个人 / 地址、同一种渠道、同样的可见内容」：只保留先展开的那条。
            # 渠道 id 参与键：不同通道各有收件配置（发件人 / 地址），不算重复；同一条通道才折叠。
            content_key = (
                str(channel["id"]),
                user_id,
                target,
                str(content["title"]),
                str(content["body"]),
                str(content["level"]),
                str(content["link"]),
            )
            if emitted is not None and content_key in emitted:
                folded += 1
                return
            if emitted is not None:
                emitted.add(content_key)
            dedupe_key = (
                str(rule["id"]),
                event.key,
                str(channel["id"]),
                user_id,
                target,
                _dedupe_object(event),
            )
            if window > 0:
                entry = self._dedupe.get(dedupe_key)
                if entry is not None and entry.expires > mono:
                    entry.count += 1
                    folded += 1
                    self._note_repeat(entry)
                    self._dedupe.move_to_end(dedupe_key)
                    touched.append(dedupe_key)
                    return
            row = self._make_row(
                tenant_id=event.tenant_id,
                user_id=user_id,
                rule_id=str(rule["id"]),
                rule_name=str(rule.get("name") or ""),
                event=event.key,
                level=str(content["level"]),
                channel=channel,
                target=target,
                status=status,
                content=content,
                now=now,
            )
            rows.append(row)
            if window > 0:
                self._dedupe[dedupe_key] = _Dedupe(row["id"], mono + window * 60)
                touched.append(dedupe_key)
                created.append((dedupe_key, row["id"]))

        for channel in inbound:
            for user in recipients:
                emit(channel, str(user.get("id") or ""), str(user.get("displayName") or ""), "sent")
        for channel in mail:
            seen: set[str] = set()
            for user in recipients:
                address = str(user.get("email") or "").strip()
                if address and address.lower() not in seen:
                    seen.add(address.lower())
                    emit(channel, str(user.get("id") or ""), address, "pending")
            for address in channel.get("config", {}).get("recipients") or ():
                candidate = str(address).strip()
                if candidate.lower() not in seen:
                    seen.add(candidate.lower())
                    emit(channel, "", candidate, "pending")
        for channel in hooks:
            url = str(channel.get("config", {}).get("url") or "")
            emit(channel, "", (urlsplit(url).hostname or url)[:120] if url else "", "pending")
        return rows, folded, touched, created

    def _personal_channels_locked(self, tenant_id: str) -> dict[str, dict[str, Any]]:
        """默认流转能用的渠道（按 kind 索引）：站内信（内置单例）与该租户第一个启用的邮件通道。"""
        out: dict[str, dict[str, Any]] = {}
        inapp = self._channel_available_locked(INAPP_CHANNEL_ID, tenant_id)
        if inapp is not None:
            out[CHANNEL_INAPP] = inapp
        mail = sorted(
            (
                channel
                for channel in self._channels.values()
                if channel["kind"] == "email"
                and channel["enabled"]
                and not channel["builtin"]
                and channel["tenant_id"] == tenant_id
            ),
            key=lambda channel: (channel["created_at"], channel["id"]),
        )
        if mail:
            out["email"] = mail[0]
        return out

    def _plan_personal(
        self,
        event: OperationEvent,
        snapshot: dict[str, Any],
        language: str,
        now: str,
        mono: float,
        allowed: frozenset[str],
        project_name: str,
        covered: set[tuple[str, str]],
    ) -> list[dict[str, Any]]:
        """把一次默认流转按当事人的个人开关展开成投递记录（NOTIFICATIONS.md §12.2）。

        候选人就是当事人（``submit_event_async`` 已解析），这里只看他的开关：off（不收）就跳过，
        否则按他勾选的渠道发（own 是默认全收）。项目上的设置优先。默认流转的投递 ruleId / ruleName
        留空，靠 payload.origin 区分。不做时间窗去重——幂等已在入口按 instance_key 判过。
        ``mono`` 形参保持与 ``_plan`` 相同的展开签名，默认流转目前用不到它。
        """
        channels = self._personal_channels_locked(event.tenant_id)
        if not channels:
            return []
        spec = event_spec(event.key)
        assert spec is not None
        users = {
            str(user.get("id") or ""): user
            for user in snapshot.get("users", ())
            if user.get("status") == "active"
        }
        rows: list[dict[str, Any]] = []
        covered_langs: dict[str, dict[str, Any]] = {}
        for user_id in sorted(allowed):
            user = users.get(user_id)
            if user is None:
                continue
            # 默认流转按收件人的界面语言渲染（WHTEST-2580）：标题 / 正文 / 事实标签都跟他的语言走；
            # 同语言只渲染一次。管理员规则行同样按人渲染（_plan 的 content_for）。
            language = self._recipient_language(event.tenant_id, user_id)
            content = covered_langs.get(language)
            if content is None:
                content = self._render(None, event, language, project_name=project_name)
                covered_langs[language] = content
            prefs = self._prefs.get((event.tenant_id, user_id)) or empty_preferences()
            if resolve_mode(prefs, event.key, self._mute_project(event, spec)) == "off":
                continue
            for kind in selected_channels(prefs):
                channel = channels.get(kind)
                if channel is None:
                    continue
                if kind == CHANNEL_INAPP:
                    row = self._make_row(
                        tenant_id=event.tenant_id, user_id=user_id, rule_id="", rule_name="",
                        event=event.key, level=str(content["level"]), channel=channel,
                        target=str(user.get("displayName") or ""), status="sent", content=content, now=now,
                    )
                elif kind == "email":
                    address = str(user.get("email") or "").strip()
                    if not address:
                        continue
                    row = self._make_row(
                        tenant_id=event.tenant_id, user_id=user_id, rule_id="", rule_name="",
                        event=event.key, level=str(content["level"]), channel=channel,
                        target=address, status="pending", content=content, now=now,
                    )
                else:
                    continue
                rows.append(row)
                covered.add((user_id, kind))
                if len(rows) >= MAX_PERSONAL_ROWS:
                    return rows
        return rows

    def _sweep_dedupe(self, mono: float) -> None:
        """清理过期的去重窗口；窗口数量有硬上限，防止长期运行后无限增长。"""
        expired = [key for key, entry in self._dedupe.items() if entry.expires <= mono]
        for key in expired:
            del self._dedupe[key]
        overflow = len(self._dedupe) - DEDUPE_LIMIT
        if overflow > 0:
            for key in list(self._dedupe)[:overflow]:
                del self._dedupe[key]
        overflow = len(self._anon) - ANON_WINDOW_LIMIT
        if overflow > 0:
            for key in list(self._anon)[:overflow]:
                del self._anon[key]

    def dispatch(
        self,
        event: OperationEvent,
        snapshot: dict[str, Any],
        language: str,
        *,
        personal_allowed: frozenset[str] | None = None,
        project_name: str = "",
    ) -> dict[str, Any]:
        """把一次事件展开成投递记录并写库（同步；PG 模式下由 ``_io`` 放到工作线程）。绝不抛错。

        没有默认受众的事件只走管理员规则（``dispatch_async`` 进来）；带默认受众的事件必须经
        ``submit_event_async`` 进来并带 ``personal_allowed``（当事人）——先按默认流转展开，
        再展开管理员规则，重复的 (人, 渠道) 由 ``covered`` 去重。
        """
        try:
            mono = time.monotonic()
            created: list[tuple[_DedupeKey, str]] = []
            touched: list[_DedupeKey] = []
            rules: list[dict[str, Any]] = []
            with self._lock:
                if not self._config_loaded:
                    return _zero()
                spec = event_spec(event.key)
                if spec is None or spec.has_default_audience != (personal_allowed is not None):
                    # 受众与入口不匹配：带默认受众的事件必须经 submit_event_async 进来，其余事件不能带个人路由参数进来。
                    return _zero()
                rules = [
                    rule
                    for rule in self._rules_by_event.get(event.key, ())
                    if rule["tenant_id"] == event.tenant_id
                ]
                # 规则顺序决定重叠时谁先展开（内容相同的只留第一条）：按创建时间 + id 排，
                # 不依赖库里的返回顺序。
                rules.sort(key=lambda rule: (str(rule.get("created_at") or ""), str(rule["id"])))
                if not rules and personal_allowed is None:
                    return _zero()
                now = now_iso()
                rows: list[dict[str, Any]] = []
                folded = 0
                covered: set[tuple[str, str]] = set()
                emitted: set[tuple[str, str, str, str, str, str, str]] = set()
                if personal_allowed is not None:
                    rows.extend(
                        self._plan_personal(
                            event,
                            snapshot,
                            language,
                            now,
                            mono,
                            personal_allowed,
                            project_name,
                            covered,
                        )
                    )
                for rule in rules:
                    planned, duplicates, keys, fresh = self._plan(
                        rule,
                        event,
                        snapshot,
                        language,
                        now,
                        mono,
                        covered=covered,
                        emitted=emitted,
                        project_name=project_name,
                    )
                    rows.extend(planned)
                    folded += duplicates
                    touched.extend(keys)
                    created.extend(fresh)
                self._sweep_dedupe(mono)
            accepted = self.store.insert_deliveries(rows)
            queued = [row for row in rows if row["status"] == "pending" and row["id"] in accepted]
            with self._lock:
                if len(accepted) != len(rows):
                    for dedupe_key, row_id in created:
                        if row_id not in accepted:
                            self._dedupe.pop(dedupe_key, None)
                dedupable = all(int(rule.get("dedupeMinutes") or 0) > 0 for rule in rules)
                if event.anonymous and touched and dedupable and len(accepted) == len(rows):
                    self._anon[self._anon_key(event)] = _AnonWindow(
                        keys=list(dict.fromkeys(touched)), version=self._config_version
                    )
                for row in queued:
                    self._pending[row["id"]] = time.monotonic()
            if queued:
                self._wake_worker()
            return {
                "matched": len(rules) + (1 if personal_allowed is not None else 0),
                "delivered": len(accepted),
                "deduplicated": folded,
            }
        except Exception as exc:  # noqa: BLE001 - 通知是旁路能力，任何失败都不能影响业务请求
            logger.warning("通知分发失败，已放弃这一次事件（%s）：%s", event.key, exc)
            return _zero()

    # ------------------------------------------------------------------
    # 后台投递
    # ------------------------------------------------------------------
    def _recover_queue(self) -> None:
        try:
            due = self.store.due_delivery_ids(now=now_iso())
        except Exception as exc:  # noqa: BLE001 - 待发队列恢复失败只告警，下一轮巡检继续重试
            logger.warning("通知待发送队列恢复失败：%s", exc)
            return
        if not due:
            return
        with self._lock:
            for delivery_id in due:
                self._pending.setdefault(delivery_id, time.monotonic())
        self._wake_worker()

    def _take_due(self, limit: int) -> list[str]:
        now = time.monotonic()
        with self._lock:
            due = [delivery_id for delivery_id, at in self._pending.items() if at <= now]
            for delivery_id in due[:limit]:
                self._pending.pop(delivery_id, None)
            return due[:limit]

    def _schedule(self, delivery_id: str, delay: float) -> None:
        with self._lock:
            self._pending[delivery_id] = time.monotonic() + delay

    def _flush_repeats(self) -> None:
        with self._lock:
            dirty, self._repeat_dirty = self._repeat_dirty, {}
        for delivery_id, count in dirty.items():
            self.store.update_delivery(delivery_id, {"repeat_count": count})

    @staticmethod
    def _delay_text(seconds: int, language: str) -> str:
        if seconds % 60 == 0:
            return f"{seconds // 60} 分钟" if language != "en" else f"{seconds // 60} min"
        return f"{seconds} 秒" if language != "en" else f"{seconds} s"

    def _settle(
        self, row: dict[str, Any], result: SendResult, language: str
    ) -> tuple[dict[str, Any], float | None]:
        """根据发送结果决定终态或下一次重试时间。"""
        attempts = int(row.get("attempt_count") or 0)
        zh = language != "en"
        if result.ok:
            return (
                {
                    "status": "sent",
                    "sent_at": now_iso(),
                    "last_error": "",
                    "next_attempt_at": "",
                    "latency_ms": result.latency_ms,
                },
                None,
            )
        if result.retryable and 1 <= attempts < MAX_ATTEMPTS:
            delay = RETRY_DELAYS[attempts - 1]
            note = (
                f"；{self._delay_text(delay, language)}后自动重试"
                if zh
                else f"; retrying in {self._delay_text(delay, language)}"
            )
            due = (datetime.now(UTC) + timedelta(seconds=delay)).isoformat()
            return (
                {
                    "status": "pending",
                    "next_attempt_at": due,
                    "last_error": _single_line(result.error + note, limit=500),
                    "latency_ms": result.latency_ms,
                },
                float(delay),
            )
        suffix = (
            (f"（已重试 {attempts - 1} 次）" if zh else f" (retried {attempts - 1} times)")
            if attempts > 1
            else ""
        )
        return (
            {
                "status": "failed",
                "last_error": _single_line(result.error + suffix, limit=500),
                "latency_ms": result.latency_ms,
            },
            None,
        )

    async def _send(
        self, channel: dict[str, Any], row: dict[str, Any], language: str
    ) -> SendResult:
        payload = _payload_json(row.get("payload_json"))
        facts = payload.get("facts") if isinstance(payload.get("facts"), dict) else {}
        # 事实标签与 _render 用同一张表：插件事件按清单声明，事件已注销（spec 查不到）时回落静态表，
        # 否则插件事件发往邮件 / Webhook 时事实键会回落成原始键名。
        outbound_spec = event_spec(str(row.get("event") or ""))
        labels = {**FACT_LABELS, **(outbound_spec.fact_labels if outbound_spec is not None else {})}
        try:
            occurred = datetime.fromisoformat(str(row.get("created_at") or "")).astimezone()
            occurred_text = occurred.strftime("%Y-%m-%d %H:%M")
        except ValueError:
            occurred_text = str(row.get("created_at") or "")
        message = OutboundMessage(
            title=str(row.get("title") or ""),
            body=str(row.get("body") or ""),
            event=str(row.get("event") or ""),
            level=str(row.get("level") or "info"),
            delivery_id=str(row.get("id") or ""),
            occurred_at=occurred_text,
            occurred_iso=str(row.get("created_at") or ""),
            actor_name=str(payload.get("actorName") or ""),
            target=str(row.get("target") or ""),
            link=str(row.get("link") or ""),
            rule_name=str(row.get("rule_name") or ""),
            trace_id=str(payload.get("traceId") or ""),
            data={
                _label(labels, str(key), language): (
                    decision_label(str(value), language) if key == "decision" else str(value)
                )
                for key, value in facts.items()
            },
        )
        try:
            if channel["kind"] == "email":
                return await send_email(
                    channel["config"], message, str(row.get("target") or ""), language=language
                )
            if channel["kind"] == "webhook":
                return await send_webhook(channel["config"], message, language=language)
        except Exception as exc:  # noqa: BLE001 - 通道实现的任何异常都归一成一次失败的尝试
            logger.warning("通知通道 %s 发送异常：%s", channel["id"], exc)
            return SendResult(False, 0, f"{type(exc).__name__}", retryable=True)
        unsupported = "未实现的通道类型" if language != "en" else "Unsupported channel type"
        return SendResult(False, 0, f"{unsupported}：{channel['kind']}")

    async def _deliver_one(self, delivery_id: str) -> int:
        """处理一条到期的投递记录，返回是否实际尝试了发送。"""
        language = self._language()
        row = await self._io(self.store.get_delivery, delivery_id)
        if row is None or row.get("status") != "pending":
            return 0
        with self._lock:
            channel = None
            if self._config_loaded:
                channel = self._channel_available_locked(
                    str(row.get("channel_id") or ""), str(row.get("tenant_id") or DEFAULT_TENANT)
                )
                loaded = True
            else:
                loaded = False
        if not loaded:
            self._schedule(delivery_id, WORKER_POLL_SECONDS)
            return 0
        if channel is None:
            reason = "通道已删除或已停用" if language != "en" else "Channel was deleted or disabled"
            await self._io(
                self.store.update_delivery, delivery_id, {"status": "failed", "last_error": reason}
            )
            return 1
        claimed = await self._io(self.store.claim_delivery, delivery_id, now=now_iso())
        if not claimed:
            return 0
        try:
            result = await self._send(channel, claimed, language)
            fields, delay = self._settle(claimed, result, language)
            if delay is not None:
                self._schedule(delivery_id, delay)
            await self._io(self.store.update_delivery, delivery_id, fields)
        except asyncio.CancelledError:
            await asyncio.shield(
                self._io(
                    self.store.update_delivery,
                    delivery_id,
                    {"status": "pending", "next_attempt_at": "", "updated_at": now_iso()},
                )
            )
            raise
        return 1

    async def process_due(self, *, limit: int = 50) -> int:
        """处理一批到期的投递记录，返回实际尝试发送的条数。"""
        handled = 0
        while handled < limit and not self._stopping:
            batch = self._take_due(limit - handled)
            if not batch:
                break
            for delivery_id in batch:
                if self._stopping:
                    self._schedule(delivery_id, 0.0)
                    continue
                handled += await self._deliver_one(delivery_id)
        return handled
