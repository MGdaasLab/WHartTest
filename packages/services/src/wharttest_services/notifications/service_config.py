"""Notification worker lifecycle, directory snapshot access, and channel/rule configuration CRUD."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections import OrderedDict
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from wharttest_contracts import ServiceError

from .catalog import (
    LEVELS,
    EventSpec,
    catalog_payload,
    event_spec,
    events_for_route,
    route_has_default_audience,
)
from .channels import (
    CHANNEL_KINDS,
    ChannelValidationError,
    creatable_kinds,
    normalize_config,
    public_config,
)
from .preferences import normalize_preferences
from .service_common import (
    _LEVEL_LABELS,
    _MODE_LABELS,
    DEDUPE_MAX_MINUTES,
    DEFAULT_TENANT,
    INAPP_CHANNEL_ID,
    MAX_ATTEMPTS,
    MAX_CHANNELS,
    MAX_RECIPIENTS,
    MAX_RULES,
    PURGE_INTERVAL_SECONDS,
    RECIPIENT_MODES,
    RECIPIENT_OPTION_LIMIT,
    RECOVERY_POLL_SECONDS,
    REPEAT_FLUSH_SECONDS,
    RETRY_DELAYS,
    WORKER_POLL_SECONDS,
    _AnonWindow,
    _builtin_channel,
    _channel_from_row,
    _channel_row,
    _clean_name,
    _Dedupe,
    _DedupeKey,
    _payload_json,
    _retention_days,
    _rule_error,
    _rule_from_row,
    _rule_row,
    _single_line,
    logger,
)
from .service_policy import _policy_from_row
from .store import NotificationStore, now_iso
from .subjects import needs_members_after


class NotificationConfigMixin:
    """Lifecycle, background worker loop, metadata, channels CRUD, and rules CRUD."""

    if TYPE_CHECKING:
        def _recover_queue(self) -> None: ...
        def _flush_repeats(self) -> None: ...
        async def process_due(self, *, limit: int = 50) -> int: ...
        def purge_expired(self) -> int: ...

    def __init__(self, *, identity: Any = None, user_prefs: Any = None) -> None:
        self._identity = identity
        # 用户 UI 偏好服务（core_user_ui_prefs）：默认流转按收件人的界面语言渲染（WHTEST-2580）。
        # 不在 SERVICE_NAMES，持有引用不进 L1 快照；为 None（旧装配 / 测试）时回平台语言。
        self._user_prefs = user_prefs
        # 收件人语言的进程内短缓存：(tenant_id, user_id) -> (到期单调钟, "zh" | "en")。
        # 事件分发本身在工作线程里同步执行，缺缓存时同一次事件内每个收件人至多读一次偏好表。
        self._recipient_lang_cache: OrderedDict[tuple[str, str], tuple[float, str]] = OrderedDict()
        self.store = NotificationStore()
        self._lock = threading.RLock()
        self._config_lock = threading.Lock()
        self._channels: dict[str, dict[str, Any]] = {}
        self._rules: dict[str, dict[str, Any]] = {}
        self._rules_by_event: dict[str, list[dict[str, Any]]] = {}
        # 个人通知偏好：(tenant_id, user_id) -> 规范形态（notifications/preferences.py）。随配置一起载入。
        self._prefs: dict[tuple[str, str], dict[str, Any]] = {}
        # 已落库偏好行的创建时间：(tenant_id, user_id) -> created_at。重复保存沿用旧值，created_at 不漂移。
        self._prefs_created: dict[tuple[str, str], str] = {}
        # 平台策略：(tenant_id, event_key) -> 行记录（service_policy）。随配置一起载入；没有行 = 默认流转开着。
        self._policy: dict[tuple[str, str], dict[str, Any]] = {}
        # 业务事件的幂等窗口：(tenant_id, event_key, instance_key) -> 过期时刻（单调钟）；见 service_dispatch。
        self._instances: OrderedDict[tuple[str, str, str], float] = OrderedDict()
        self._config_loaded = False
        self._config_version = 0
        self._dedupe: OrderedDict[_DedupeKey, _Dedupe] = OrderedDict()
        self._anon: OrderedDict[tuple[str, str, str], _AnonWindow] = OrderedDict()
        self._repeat_dirty: dict[str, int] = {}
        self._pending: dict[str, float] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake: asyncio.Event | None = None
        self._worker: asyncio.Task[None] | None = None
        self._stopping = False
        self._last_purge = 0.0

    # ------------------------------------------------------------------
    # 装配 / 生命周期
    # ------------------------------------------------------------------
    @property
    def needs_io(self) -> bool:
        return self.store.needs_io

    def bind_persistence(self, manager: Any) -> None:
        """绑定 PG 并载入渠道 / 规则。启动期载入失败不阻塞启动。"""
        self.reset()
        self.store.bind_persistence(manager)
        self._try_load_config()

    def _try_load_config(self) -> None:
        try:
            self._load_config()
        except Exception as exc:  # noqa: BLE001 - 通知只是旁路能力，载入失败不能拖垮启动
            logger.warning("通知配置暂未载入（稍后自动重试）：%s", exc)

    def reset(self) -> None:
        """清空内存状态（未载入配置、空队列）；PG 表数据不受影响。"""
        with self._lock:
            self._channels.clear()
            self._rules.clear()
            self._rules_by_event.clear()
            self._prefs.clear()
            self._prefs_created.clear()
            self._policy.clear()
            self._instances.clear()
            self._config_loaded = False
            self._dedupe.clear()
            self._anon.clear()
            self._repeat_dirty.clear()
            self._pending.clear()
            self._stopping = False
        self._recipient_lang_cache.clear()
        self.store.reset()

    def close(self) -> None:
        """运行时停止时调用（在 stop() 之后）：补写缓冲并释放连接。绝不抛错。"""
        self.store.close()

    def status(self) -> dict[str, Any]:
        state = self.store.status()
        with self._lock:
            state["queued"] = len(self._pending)
            state["configLoaded"] = self._config_loaded
        return state

    async def start(self) -> None:
        """lifespan 启动：恢复待发送队列并拉起后台投递 worker。重复调用无副作用。"""
        if self._worker is not None:
            return
        loop = asyncio.get_running_loop()
        self._loop = loop
        self._wake = asyncio.Event()
        self._stopping = False
        self._last_purge = time.monotonic()
        if self._config_loaded:
            await self._io(self._recover_queue)
            await self._io(self.purge_expired)
        self._worker = loop.create_task(self._run_worker())

    async def stop(self) -> None:
        """停机：先停止领取新的投递，给进行中的那一条最多 ``STOP_DRAIN_SECONDS`` 秒发完。

        直接取消会让已认领的记录卡在 sending，并在重启后的僵尸巡检里被重复发送；
        真超时才取消（被取消的那一条由 ``_deliver_one`` 放回队列）。重复调用无副作用。
        """
        from . import service as _service_mod

        task, self._worker = self._worker, None
        if task is not None and task.get_loop() is asyncio.get_running_loop():
            self._stopping = True
            self._wake_worker()
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=_service_mod.STOP_DRAIN_SECONDS)
            except TimeoutError:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            except asyncio.CancelledError:
                task.cancel()
                raise
            except Exception as exc:  # noqa: BLE001 - 停机路径上的任务异常只告警
                logger.warning("通知后台投递任务异常退出：%s", exc)
        self._stopping = False
        try:
            await self._io(self._flush_repeats)
        except Exception as exc:  # noqa: BLE001 - 停机时刷新失败只告警
            logger.warning("通知去重计数停机刷新失败：%s", exc)
        self._loop = None
        self._wake = None

    async def _run_worker(self) -> None:
        last_recovery = time.monotonic()
        last_repeat = last_recovery
        while not self._stopping:
            wake = self._wake
            if wake is None:
                return
            try:
                await asyncio.wait_for(wake.wait(), timeout=WORKER_POLL_SECONDS)
            except TimeoutError:
                pass
            if self._stopping:
                break
            wake.clear()
            now = time.monotonic()
            try:
                if not self._config_loaded:
                    try:
                        await self._io(self._load_config)
                        last_recovery = 0.0
                    except Exception as exc:  # noqa: BLE001 - 数据库仍不可用：稍后自动重试
                        logger.debug("通知配置尚未载入：%s", exc)
                if self._config_loaded and now - last_recovery >= RECOVERY_POLL_SECONDS:
                    last_recovery = now
                    await self._io(self._recover_queue)
                await self.process_due()
                if now - last_repeat >= REPEAT_FLUSH_SECONDS:
                    last_repeat = now
                    await self._io(self._flush_repeats)
                if now - self._last_purge >= PURGE_INTERVAL_SECONDS:
                    self._last_purge = now
                    await self._io(self.purge_expired)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 后台循环里的任何异常都不能让 worker 退出
                logger.warning("通知后台投递异常（已跳过本轮）：%s", exc)

    async def _io(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        """PG 模式下把同步 IO 挪到工作线程；内存模式直接执行。"""
        if self.store.needs_io:
            return await asyncio.to_thread(fn, *args, **kwargs)
        return fn(*args, **kwargs)

    def _wake_worker(self) -> None:
        loop, wake = self._loop, self._wake
        if loop is None or wake is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(wake.set)
        except RuntimeError:
            pass

    # ------------------------------------------------------------------
    # 身份服务访问（只能在事件循环线程上调用）
    # ------------------------------------------------------------------
    def _snapshot(self, tenant_id: str) -> dict[str, Any]:
        """通讯录快照。在事件循环线程上一次性拷贝，之后在工作线程里只读。"""
        if self._identity is None:
            return {"users": [], "orgs": {}, "roles": {}}
        try:
            return self._identity.notification_snapshot(tenant_id=tenant_id)
        except Exception:  # noqa: BLE001 - 通讯录读不到时按「没有接收人」处理，不影响业务请求
            return {"users": [], "orgs": {}, "roles": {}}

    def resolve_name(self, kind: str, object_id: str) -> str:
        """把对象 ID 换成显示名称（成员 / 角色 / 组织 / 项目）；找不到返回空串。"""
        if self._identity is None or not object_id:
            return ""
        try:
            return str(self._identity.display_name_of(kind, object_id) or "")
        except Exception:  # noqa: BLE001 - 显示名解析失败仅回退空串，不阻断通知分发
            return ""

    def project_members(self, project_id: str) -> dict[str, str]:
        """项目当前的成员名单 ``{成员名: user_id}``。

        中间件在请求执行前取名单（整份替换成员与取名单的路由在成功后再取一次），供当事人解析用：
        移除成员、换负责人、删 / 归档项目执行完名单就变了，只能用请求前的那份。身份服务只在事件
        循环线程上读（内部字典非线程安全）；取不到（未注入 / 没有能力 / 异常）按「没有成员」处理，
        默认流转只少发，不影响业务请求。
        """
        if self._identity is None or not project_id:
            return {}
        getter = getattr(self._identity, "notification_project_members", None)
        if not callable(getter):
            return {}
        try:
            roster = getter(project_id)
        except Exception:  # noqa: BLE001 - 名单取不到按「没有成员」处理，绝不把异常抛给业务请求
            return {}
        if not isinstance(roster, dict):
            return {}
        return {
            str(name): str(uid or "") for name, uid in roster.items() if isinstance(name, str) and name
        }

    def project_member_roles(self, project_id: str) -> dict[str, str]:
        """项目当前的成员角色 ``{成员名: 项目角色}``。

        与 ``project_members`` 同一口径：整份替换成员时请求前后各取一次，按差集给角色被改的成员
        合成「项目角色已变更」。取不到按「没有角色信息」处理，默认流转只少发，不影响业务请求。
        """
        if self._identity is None or not project_id:
            return {}
        getter = getattr(self._identity, "notification_project_member_roles", None)
        if not callable(getter):
            return {}
        try:
            roles = getter(project_id)
        except Exception:  # noqa: BLE001 - 角色取不到按「没有角色信息」处理，绝不把异常抛给业务请求
            return {}
        if not isinstance(roles, dict):
            return {}
        return {
            str(name): str(role or "")
            for name, role in roles.items()
            if isinstance(name, str) and name
        }

    def project_owner(self, project_id: str) -> str:
        """项目当前负责人的显示名（请求前后各取一次，判断整份替换成员是否换了负责人）。

        与 ``project_members`` 同一口径：只在事件循环线程上读身份服务，取不到（未注入 /
        没有能力 / 异常）按空串处理，默认流转只少发，不影响业务请求。
        """
        if self._identity is None or not project_id:
            return ""
        getter = getattr(self._identity, "notification_project_owner", None)
        if not callable(getter):
            return ""
        try:
            return str(getter(project_id) or "")
        except Exception:  # noqa: BLE001 - 负责人取不到按「没变」处理，绝不把异常抛给业务请求
            return ""

    def resolve_subject_ids(self, spec: EventSpec, observation: dict[str, Any]) -> tuple[str, ...]:
        """``build_operation_events`` 的解析器回调：只处理 project.member_added。

        加成员的请求体里只有成员标识，要等请求执行完才能查身份服务；其余事件的当事人来自
        路径参数或请求前名单，回调不会被调到。调身份服务的
        ``notification_member_user_id(*, user_id="", name="", project_id="")``；任何失败都按
        「查不到」返回空元组，绝不把异常抛给业务请求。
        """
        if self._identity is None:
            return ()
        lookup = getattr(self._identity, "notification_member_user_id", None)
        if not callable(lookup):
            return ()
        body = observation.get("body")
        body = body if isinstance(body, dict) else {}
        params = observation.get("params")
        params = params if isinstance(params, dict) else {}
        try:
            if spec.key == "project.member_added":
                uid = str(
                    lookup(
                        user_id=str(body.get("userId") or body.get("user_id") or ""),
                        name=str(body.get("name") or ""),
                        project_id=str(params.get("project_id") or ""),
                    )
                    or ""
                )
                return (uid,) if uid else ()
        except Exception:  # noqa: BLE001 - 当事人查不到只少发这一条默认流转，不影响业务请求
            return ()
        return ()

    def _language(self) -> str:
        if self._identity is None:
            return "zh"
        try:
            return "en" if self._identity.get_system_config().language == "English" else "zh"
        except Exception:  # noqa: BLE001 - 读取系统语言异常时按默认中文渲染
            return "zh"

    #: 收件人语言缓存的条数上限与 TTL：通知分发是旁路能力，缓存只做省 IO 的优化。
    _RECIPIENT_LANG_CACHE_LIMIT = 512
    _RECIPIENT_LANG_TTL_SECONDS = 300.0

    def _recipient_language(self, tenant_id: str, user_id: str) -> str:
        """收件人的界面语言（个人外观偏好 `appearance`，WHTEST-2580）；读不到时回平台语言。

        只在分发工作线程里调用（同步 PG IO 允许）；偏好读取与解析失败一律回落平台语言，
        绝不让通知分发因取语言而失败。缓存命中返回；写入端保持与个人设置同一取值
        （'en' | 其它一律 zh，与 ThemeProvider 的规范化口径一致）。
        """
        platform = self._language()
        key = (str(tenant_id or ""), str(user_id or ""))
        if not key[1]:
            return platform
        now = time.monotonic()
        cached = self._recipient_lang_cache.get(key)
        if cached is not None and cached[0] > now:
            self._recipient_lang_cache.move_to_end(key)
            return cached[1]
        language = platform
        prefs = getattr(self, "_user_prefs", None)
        if prefs is not None:
            try:
                raw = prefs.get_pref_sync(key[0], key[1], "appearance")
                if isinstance(raw, str) and raw.strip():
                    body = json.loads(raw)
                    if isinstance(body, dict) and body.get("language") == "en":
                        language = "en"
            except Exception:  # noqa: BLE001 - 取不到语言就按平台语言，不打断分发
                language = platform
        self._recipient_lang_cache[key] = (now + self._RECIPIENT_LANG_TTL_SECONDS, language)
        while len(self._recipient_lang_cache) > self._RECIPIENT_LANG_CACHE_LIMIT:
            self._recipient_lang_cache.popitem(last=False)
        return language

    # ------------------------------------------------------------------
    # 配置载入
    # ------------------------------------------------------------------
    def _require_loaded(self) -> None:
        if not self._config_loaded:
            self._load_config()

    def _load_config(self) -> None:
        """从 PG 载入渠道 / 规则并重建索引（同步 IO）。PG 不可用时抛 StoreUnavailable。"""
        with self._config_lock:
            with self._lock:
                if self._config_loaded:
                    return
            channel_rows = self.store.load_channels()
            rule_rows = self.store.load_rules()
            pref_rows = self.store.load_preferences()
            policy_rows = self.store.load_policies()
            channels = {str(row["id"]): _channel_from_row(row) for row in channel_rows}
            if INAPP_CHANNEL_ID not in channels:
                builtin = _builtin_channel(DEFAULT_TENANT, now_iso())
                self.store.save_channel(_channel_row(builtin))
                channels[INAPP_CHANNEL_ID] = builtin
            rules = {str(row["id"]): _rule_from_row(row) for row in rule_rows}
            # 库里的 prefs_json 可能是任意形态（旧数据、手改数据）：先解码再归一成规范形态（preferences.py）。
            prefs = {
                (str(row["tenant_id"]), str(row["user_id"])): normalize_preferences(
                    _payload_json(row.get("prefs_json"))
                )
                for row in pref_rows
            }
            prefs_created = {
                (str(row["tenant_id"]), str(row["user_id"])): str(row.get("created_at") or "")
                for row in pref_rows
            }
            policies = {
                (str(row["tenant_id"]), str(row["event_key"])): _policy_from_row(row)
                for row in policy_rows
            }
            with self._lock:
                self._channels = channels
                self._rules = rules
                self._prefs = prefs
                self._prefs_created = prefs_created
                self._policy = policies
                self._reindex_locked()
                self._config_loaded = True

    def _reindex_locked(self) -> None:
        index: dict[str, list[dict[str, Any]]] = {}
        for rule in self._rules.values():
            if not rule["enabled"]:
                continue
            for key in rule.get("events") or ():
                index.setdefault(str(key), []).append(rule)
        self._rules_by_event = index
        self._touch_config_locked()

    def _touch_config_locked(self) -> None:
        """渠道 / 规则 / 启用状态发生了变化：作废匿名事件的折叠窗口。"""
        self._config_version += 1
        self._anon.clear()

    def _channel_available_locked(self, channel_id: str, tenant_id: str) -> dict[str, Any] | None:
        """可投递的渠道：存在、已启用、对本租户可用。"""
        channel = self._channels.get(channel_id)
        if channel is None or not channel["enabled"]:
            return None
        if not channel["builtin"] and channel["tenant_id"] != tenant_id:
            return None
        return channel

    def _channel_owned_locked(self, channel_id: str, tenant_id: str) -> bool:
        channel = self._channels.get(channel_id)
        return channel is not None and (
            bool(channel["builtin"]) or channel["tenant_id"] == tenant_id
        )

    # ------------------------------------------------------------------
    # 元数据与规则预判
    # ------------------------------------------------------------------
    def meta(self) -> dict[str, Any]:
        """规则编辑器所需的全部静态信息：通道类型、接收人方式、级别、事件目录（中英双语）。"""
        return {
            "channelKinds": [
                {
                    "key": kind.key,
                    "label": {"zh": kind.label_zh, "en": kind.label_en},
                    "builtin": kind.builtin,
                }
                for kind in creatable_kinds()
            ],
            "inappChannelId": INAPP_CHANNEL_ID,
            "recipientModes": [
                {"key": mode, "label": {"zh": _MODE_LABELS[mode][0], "en": _MODE_LABELS[mode][1]}}
                for mode in RECIPIENT_MODES
            ],
            "levels": [
                {"key": "default", "label": {"zh": "跟随事件", "en": "Event default"}},
                *(
                    {
                        "key": level,
                        "label": {"zh": _LEVEL_LABELS[level][0], "en": _LEVEL_LABELS[level][1]},
                    }
                    for level in LEVELS
                ),
            ],
            "events": catalog_payload(),
            "limits": {
                "maxAttempts": MAX_ATTEMPTS,
                "retryDelaysSeconds": list(RETRY_DELAYS),
                "maxRecipients": MAX_RECIPIENTS,
                "retentionDays": _retention_days(),
            },
        }

    def cares_about(self, method: str, template: str) -> bool:
        """中间件热路径：没有启用的规则订阅、也没有带默认受众的事件时立即返回（纯内存，零 IO）。

        带默认受众的事件零规则也要走通知链路（默认流转），所以先看目录；配置未载入时交给
        ``submit_event_async`` 去重试载入。整份写入成员的路由（新建项目、PUT …/members、
        PUT …/projects/{id}）绑定的主事件没有当事人，但成功后要按请求前后的名单 / 负责人合成
        带当事人的增删与换负责人事件——零规则也必须放行，中间件才会预读名单、合成事件才产生
        （否则被加入 / 移出 / 升为负责人的人收不到通知）。
        """
        if route_has_default_audience(method, template) or needs_members_after(template):
            return True
        with self._lock:
            if not self._config_loaded:
                return False
            return any(self._rules_by_event.get(key) for key in events_for_route(method, template))

    def cares_about_key(self, key: str) -> bool:
        with self._lock:
            return self._config_loaded and bool(self._rules_by_event.get(key))

    # ------------------------------------------------------------------
    # 渠道
    # ------------------------------------------------------------------
    def _channel_view(
        self, record: dict[str, Any], *, usage: dict[str, int], stats: dict[str, Any]
    ) -> dict[str, Any]:
        return {
            "id": record["id"],
            "kind": record["kind"],
            "name": record["name"],
            "enabled": record["enabled"],
            "builtin": record["builtin"],
            "config": public_config(record["kind"], record["config"]),
            "ruleCount": usage.get(record["id"], 0),
            "lastTriggeredAt": stats.get("lastAt", ""),
            "triggerCount": stats.get("total", 0),
            "createdAt": record["created_at"],
            "updatedAt": record["updated_at"],
        }

    def list_channels(self, *, tenant_id: str) -> dict[str, Any]:
        self._require_loaded()
        activity = self.store.last_activity(tenant_id=tenant_id).get("channels", {})
        with self._lock:
            channels = [
                dict(record)
                for record in self._channels.values()
                if record["builtin"] or record["tenant_id"] == tenant_id
            ]
            usage: dict[str, int] = {}
            for rule in self._rules.values():
                for channel_id in rule.get("channels") or ():
                    usage[str(channel_id)] = usage.get(str(channel_id), 0) + 1
        channels.sort(key=lambda item: (not item["builtin"], item["created_at"], item["id"]))
        return {
            "items": [
                self._channel_view(record, usage=usage, stats=activity.get(record["id"], {}))
                for record in channels
            ],
            "total": len(channels),
        }

    def create_channel(
        self, *, tenant_id: str, kind: str, name: str, config: Any, enabled: bool = True
    ) -> dict[str, Any]:
        """新建邮件 / Webhook 通道。"""
        kind_spec = CHANNEL_KINDS.get(kind)
        if kind_spec is None:
            raise ServiceError(
                "notification_channel_kind_unknown", f"未知的通道类型：{kind}", http_status=400
            )
        if kind_spec.builtin:
            raise ServiceError(
                "notification_channel_builtin_protected",
                "站内信是内置通道，不需要也不能新建",
                http_status=400,
            )
        clean = _clean_name(name, limit=60)
        if not clean:
            raise ChannelValidationError("name", "请填写通道名称")
        normalized = normalize_config(kind, config)
        self._require_loaded()
        with self._config_lock:
            with self._lock:
                mine = sum(
                    1
                    for item in self._channels.values()
                    if not item["builtin"] and item["tenant_id"] == tenant_id
                )
                if mine >= MAX_CHANNELS:
                    raise ServiceError(
                        "notification_channel_limit_reached",
                        f"每个租户最多配置 {MAX_CHANNELS} 个通道",
                        http_status=400,
                    )
            now = now_iso()
            record = {
                "id": f"ch-{uuid4().hex[:10]}",
                "tenant_id": tenant_id,
                "kind": kind,
                "name": clean,
                "enabled": bool(enabled),
                "builtin": False,
                "config": normalized,
                "created_at": now,
                "updated_at": now,
            }
            self.store.save_channel(_channel_row(record))
            with self._lock:
                self._channels[record["id"]] = record
                self._touch_config_locked()
        return self._channel_view(record, usage={}, stats={})

    def update_channel(
        self,
        *,
        channel_id: str,
        tenant_id: str,
        name: Any = None,
        config: Any = None,
        enabled: bool | None = None,
    ) -> dict[str, Any]:
        """更新通道。密钥留空保留原值；``enabled`` 缺省时保持原开关状态。

        必须带上调用方租户：只读路径会按租户过滤，写路径若只认 id，别的租户拿到 id 就能
        改名 / 改地址 / 停用本租户的通道（跨租户改配置）。
        """
        self._require_loaded()
        with self._config_lock:
            with self._lock:
                current = self._channels.get(channel_id)
            if current is None or not self._channel_owned_locked(channel_id, tenant_id):
                raise ServiceError("notification_channel_not_found", "通道不存在", http_status=404)
            if current["builtin"]:
                raise ServiceError(
                    "notification_channel_builtin_protected",
                    "站内信是内置通道，不可修改",
                    http_status=400,
                )
            clean = _clean_name(name if name is not None else current["name"], limit=60)
            if not clean:
                raise ChannelValidationError("name", "请填写通道名称")
            normalized = normalize_config(current["kind"], config, current["config"])
            updated = {
                **current,
                "name": clean,
                "config": normalized,
                "enabled": current["enabled"] if enabled is None else bool(enabled),
                "updated_at": now_iso(),
            }
            self.store.save_channel(_channel_row(updated))
            with self._lock:
                self._channels[channel_id] = updated
                self._touch_config_locked()
        return self._channel_view(updated, usage={}, stats={})

    def delete_channel(self, *, channel_id: str, tenant_id: str) -> dict[str, Any]:
        """删除通道。引用它的规则保持不变。"""
        self._require_loaded()
        with self._config_lock:
            with self._lock:
                current = self._channels.get(channel_id)
                affected = sum(
                    1 for rule in self._rules.values() if channel_id in (rule.get("channels") or ())
                )
            if current is None or not self._channel_owned_locked(channel_id, tenant_id):
                raise ServiceError("notification_channel_not_found", "通道不存在", http_status=404)
            if current["builtin"]:
                raise ServiceError(
                    "notification_channel_builtin_protected",
                    "站内信是内置通道，不可删除",
                    http_status=400,
                )
            self.store.delete_channel(channel_id)
            with self._lock:
                self._channels.pop(channel_id, None)
                self._touch_config_locked()
        return {"ok": True, "deletedChannelId": channel_id, "affectedRules": affected}

    async def list_channels_async(self, *, tenant_id: str) -> dict[str, Any]:
        return await self._io(self.list_channels, tenant_id=tenant_id)

    async def create_channel_async(
        self, *, tenant_id: str, kind: str, name: str, config: Any, enabled: bool = True
    ) -> dict[str, Any]:
        return await self._io(
            self.create_channel,
            tenant_id=tenant_id,
            kind=kind,
            name=name,
            config=config,
            enabled=enabled,
        )

    async def update_channel_async(
        self,
        *,
        channel_id: str,
        tenant_id: str,
        name: Any = None,
        config: Any = None,
        enabled: bool | None = None,
    ) -> dict[str, Any]:
        return await self._io(
            self.update_channel,
            channel_id=channel_id,
            tenant_id=tenant_id,
            name=name,
            config=config,
            enabled=enabled,
        )

    async def delete_channel_async(self, *, channel_id: str, tenant_id: str) -> dict[str, Any]:
        return await self._io(self.delete_channel, channel_id=channel_id, tenant_id=tenant_id)

    # ------------------------------------------------------------------
    # 规则
    # ------------------------------------------------------------------
    def _validate_rule(
        self,
        payload: dict[str, Any],
        *,
        tenant_id: str,
        snapshot: dict[str, Any],
        existing: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """校验并归一化规则。调用方需持有 ``_lock``（要读渠道表）。"""
        base = existing or {
            "title": "",
            "body": "",
            "dedupeMinutes": 10,
            "level": "default",
            "recipients": {"mode": "all", "users": [], "roles": [], "orgs": []},
        }
        name = _clean_name(payload.get("name", base.get("name")), limit=80)
        if not name:
            raise _rule_error("name", "请填写规则名称")
        if "enabled" in payload and not isinstance(payload["enabled"], bool):
            raise _rule_error("enabled", "enabled 需要是布尔值")

        events = payload.get("events", base.get("events") or [])
        if not isinstance(events, list) or not events:
            raise _rule_error("events", "请至少选择一个操作事件")
        # 目录里已注销的事件（路由摘掉、事件下线）会留在旧规则里。它们不是这次提交新加的：静默丢弃，否则只改个
        # 名字也会因「未登记的事件」被拒，规则再也编辑不了。校验只拦这次提交里新出现的未登记键。
        stored_events = {str(item) for item in (existing or {}).get("events") or ()}
        event_keys = [
            key
            for key in dict.fromkeys(str(item) for item in events)
            if event_spec(key) is not None or key not in stored_events
        ]
        if not event_keys:
            raise _rule_error("events", "请至少选择一个操作事件")
        if any(event_spec(key) is None for key in event_keys):
            raise _rule_error("events", "包含未登记的操作事件")

        channels = payload.get("channels", base.get("channels") or [])
        if not isinstance(channels, list) or not channels:
            raise _rule_error("channels", "请至少选择一个通知通道")
        channel_ids = list(dict.fromkeys(str(item) for item in channels))
        if any(not self._channel_owned_locked(channel_id, tenant_id) for channel_id in channel_ids):
            raise _rule_error("channels", "包含不存在的通道")

        recipients = payload.get("recipients", base.get("recipients") or {})
        if not isinstance(recipients, dict):
            raise _rule_error("recipients", "接收人格式不正确")
        mode = str(recipients.get("mode") or "all")
        if mode not in RECIPIENT_MODES:
            raise _rule_error("recipients", "接收人方式不正确")
        spec: dict[str, Any] = {"mode": mode, "users": [], "roles": [], "orgs": []}
        if mode in ("users", "roles", "orgs"):
            values = recipients.get(mode)
            if not isinstance(values, list) or not values:
                raise _rule_error("recipients", "请选择具体的接收人")
            wanted = list(dict.fromkeys(str(item) for item in values))
            if mode == "users":
                known = {str(user.get("id")) for user in snapshot.get("users", ())}
            else:
                known = set(snapshot.get(mode, {}))
            if any(item not in known for item in wanted):
                raise _rule_error("recipients_unknown", "包含已被删除的成员 / 角色 / 组织")
            spec[mode] = wanted

        level = str(payload.get("level", base.get("level") or "default"))
        if level != "default" and level not in LEVELS:
            raise _rule_error("level", "级别不正确")
        title = _single_line(payload.get("title", base.get("title")), limit=200)
        body = _single_line(payload.get("body", base.get("body")), limit=1000)
        try:
            dedupe = int(payload.get("dedupeMinutes", base.get("dedupeMinutes", 10)))
        except (TypeError, ValueError):
            raise _rule_error("dedupeMinutes", "去重窗口需要是整数分钟") from None
        if not 0 <= dedupe <= DEDUPE_MAX_MINUTES:
            raise _rule_error("dedupeMinutes", "去重窗口需要在 0 到 1440 分钟之间")
        return {
            "name": name,
            "events": event_keys,
            "channels": channel_ids,
            "recipients": spec,
            "level": level,
            "title": title,
            "body": body,
            "dedupeMinutes": dedupe,
        }

    def _rule_view(self, record: dict[str, Any], *, stats: dict[str, Any]) -> dict[str, Any]:
        recipients = record.get("recipients") or {}
        return {
            "id": record["id"],
            "name": record["name"],
            "enabled": record["enabled"],
            # 已注销的事件不下发：编辑器据此刻画表单，存量里的那个键带不回去，在下一次保存时自然清掉。
            "events": [
                str(key) for key in record.get("events") or () if event_spec(str(key)) is not None
            ],
            "channels": list(record.get("channels") or ()),
            "recipients": {
                "mode": str(recipients.get("mode") or "all"),
                "users": list(recipients.get("users") or ()),
                "roles": list(recipients.get("roles") or ()),
                "orgs": list(recipients.get("orgs") or ()),
            },
            "level": record.get("level") or "default",
            "title": record.get("title") or "",
            "body": record.get("body") or "",
            "dedupeMinutes": int(record.get("dedupeMinutes") or 0),
            "lastTriggeredAt": stats.get("lastAt", ""),
            "triggerCount": stats.get("total", 0),
            "createdAt": record["created_at"],
            "updatedAt": record["updated_at"],
        }

    def list_rules(self, *, tenant_id: str) -> dict[str, Any]:
        self._require_loaded()
        activity = self.store.last_activity(tenant_id=tenant_id).get("rules", {})
        with self._lock:
            rules = [
                dict(record) for record in self._rules.values() if record["tenant_id"] == tenant_id
            ]
        rules.sort(key=lambda item: (item["created_at"], item["id"]))
        return {
            "items": [
                self._rule_view(record, stats=activity.get(record["id"], {})) for record in rules
            ],
            "total": len(rules),
        }

    def create_rule(
        self, *, tenant_id: str, payload: dict[str, Any], snapshot: dict[str, Any]
    ) -> dict[str, Any]:
        self._require_loaded()
        with self._config_lock:
            with self._lock:
                mine = sum(1 for rule in self._rules.values() if rule["tenant_id"] == tenant_id)
                if mine >= MAX_RULES:
                    raise ServiceError(
                        "notification_rule_limit_reached",
                        f"每个租户最多配置 {MAX_RULES} 条规则",
                        http_status=400,
                    )
                spec = self._validate_rule(
                    payload, tenant_id=tenant_id, snapshot=snapshot, existing=None
                )
            now = now_iso()
            record = {
                "id": f"rl-{uuid4().hex[:10]}",
                "tenant_id": tenant_id,
                "enabled": payload.get("enabled", True),
                "created_at": now,
                "updated_at": now,
                **spec,
            }
            self.store.save_rule(_rule_row(record))
            with self._lock:
                self._rules[record["id"]] = record
                self._reindex_locked()
        return self._rule_view(record, stats={})

    def update_rule(
        self, *, rule_id: str, tenant_id: str, payload: dict[str, Any], snapshot: dict[str, Any]
    ) -> dict[str, Any]:
        self._require_loaded()
        with self._config_lock:
            with self._lock:
                current = self._rules.get(rule_id)
                if current is None or current["tenant_id"] != tenant_id:
                    raise ServiceError("notification_rule_not_found", "规则不存在", http_status=404)
                spec = self._validate_rule(
                    payload, tenant_id=current["tenant_id"], snapshot=snapshot, existing=current
                )
            updated = {
                **current,
                **spec,
                "enabled": current["enabled"]
                if payload.get("enabled") is None
                else payload["enabled"],
                "updated_at": now_iso(),
            }
            self.store.save_rule(_rule_row(updated))
            with self._lock:
                self._rules[rule_id] = updated
                self._reindex_locked()
        return self._rule_view(updated, stats={})

    def set_rule_enabled(self, *, rule_id: str, tenant_id: str, enabled: bool) -> dict[str, Any]:
        self._require_loaded()
        with self._config_lock:
            with self._lock:
                current = self._rules.get(rule_id)
            if current is None or current["tenant_id"] != tenant_id:
                raise ServiceError("notification_rule_not_found", "规则不存在", http_status=404)
            updated = {**current, "enabled": bool(enabled), "updated_at": now_iso()}
            self.store.save_rule(_rule_row(updated))
            with self._lock:
                self._rules[rule_id] = updated
                self._reindex_locked()
        return self._rule_view(updated, stats={})

    def delete_rule(self, *, rule_id: str, tenant_id: str) -> dict[str, Any]:
        self._require_loaded()
        with self._config_lock:
            with self._lock:
                current = self._rules.get(rule_id)
                if current is None or current["tenant_id"] != tenant_id:
                    raise ServiceError("notification_rule_not_found", "规则不存在", http_status=404)
            self.store.delete_rule(rule_id)
            with self._lock:
                self._rules.pop(rule_id, None)
                self._reindex_locked()
        return {"ok": True, "deletedRuleId": rule_id}

    def recipient_options(
        self, *, tenant_id: str, kind: str, keyword: str = "", include_contact: bool = True
    ) -> dict[str, Any]:
        """规则编辑器的接收人候选：成员 / 角色 / 组织（只读通讯录快照，不需要用户管理权限）。

        ``include_contact=False`` 面向只读调用方：成员候选只返回 id/name，不含邮箱与状态，
        关键词也只按名称匹配（按邮箱匹配会让只读调用方逐个探测成员邮箱，WHTEST-731）。
        """
        snapshot = self._snapshot(tenant_id)
        needle = _single_line(keyword, limit=60).lower()
        if kind == "roles":
            counts: dict[str, int] = {}
            for user in snapshot.get("users", ()):
                role_id = str(user.get("role") or "")
                counts[role_id] = counts.get(role_id, 0) + 1
            items = [
                {"id": role_id, "name": name, "memberCount": counts.get(role_id, 0)}
                for role_id, name in sorted(
                    snapshot.get("roles", {}).items(), key=lambda item: str(item[1])
                )
                if not needle or needle in str(name).lower()
            ]
        elif kind == "orgs":
            counts = {}
            for user in snapshot.get("users", ()):
                org_id = str(user.get("orgId") or "")
                counts[org_id] = counts.get(org_id, 0) + 1
            items = [
                {
                    "id": org_id,
                    "name": str(org.get("name") or ""),
                    "parent": str(org.get("parent") or ""),
                    "memberCount": counts.get(org_id, 0),
                }
                for org_id, org in sorted(
                    snapshot.get("orgs", {}).items(), key=lambda item: str(item[1].get("name"))
                )
                if not needle or needle in str(org.get("name") or "").lower()
            ]
        elif kind == "users":
            contact_fields = ("email", "status") if include_contact else ()
            items = [
                {
                    "id": str(user.get("id") or ""),
                    "name": str(user.get("displayName") or ""),
                    **{field: str(user.get(field) or "") for field in contact_fields},
                }
                for user in snapshot.get("users", ())
                if not needle
                or needle in str(user.get("displayName") or "").lower()
                or (include_contact and needle in str(user.get("email") or "").lower())
            ]
            if include_contact:
                items.sort(
                    key=lambda item: (item["status"] != "active", item["name"], item["email"])
                )
            else:
                items.sort(key=lambda item: item["name"])
        else:
            raise ServiceError(
                "notification_recipient_kind_unknown", "接收人类型不正确", http_status=400
            )
        return {
            "items": items[:RECIPIENT_OPTION_LIMIT],
            "total": len(items),
            "truncated": len(items) > RECIPIENT_OPTION_LIMIT,
        }

    async def list_rules_async(self, *, tenant_id: str) -> dict[str, Any]:
        return await self._io(self.list_rules, tenant_id=tenant_id)

    async def create_rule_async(self, *, tenant_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        snapshot = self._snapshot(tenant_id)
        return await self._io(
            self.create_rule, tenant_id=tenant_id, payload=payload, snapshot=snapshot
        )

    async def update_rule_async(
        self, *, rule_id: str, payload: dict[str, Any], tenant_id: str
    ) -> dict[str, Any]:
        snapshot = self._snapshot(tenant_id)
        return await self._io(
            self.update_rule,
            rule_id=rule_id,
            tenant_id=tenant_id,
            payload=payload,
            snapshot=snapshot,
        )

    async def set_rule_enabled_async(
        self, *, rule_id: str, tenant_id: str, enabled: bool
    ) -> dict[str, Any]:
        return await self._io(
            self.set_rule_enabled, rule_id=rule_id, tenant_id=tenant_id, enabled=enabled
        )

    async def delete_rule_async(self, *, rule_id: str, tenant_id: str) -> dict[str, Any]:
        return await self._io(self.delete_rule, rule_id=rule_id, tenant_id=tenant_id)
