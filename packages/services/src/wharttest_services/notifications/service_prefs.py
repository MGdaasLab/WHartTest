"""个人通知偏好的视图与合并写入（服务 · 通知管理，docs/NOTIFICATIONS.md §12.3）。

数据形态与校验都在 ``preferences.py``（纯函数）；本 mixin 只做装配：

- ``_prefs`` / ``_prefs_created`` 由 ``service_config`` 在 ``__init__`` / ``reset`` / ``_load_config``
  三处维护，分发（``service_dispatch``）在工作线程里只读这份归一结果；
- 读方法同步、零 IO；写方法同步、只写 ``store``（PG 模式由路由经 ``*_async`` 包装挪进工作线程）。
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from wharttest_contracts import ServiceError

from .catalog import all_events, all_groups, event_spec
from .channels import CHANNEL_KINDS
from .preferences import (
    INAPP_CHANNEL,
    PreferenceError,
    apply_update,
    empty_preferences,
    selected_channels,
)
from .store import NotificationStore, now_iso


class NotificationPreferencesMixin:
    """GET / PUT ``/me/preferences``：个人提醒方式与按事件的开 / 关（默认流转的静音）。"""

    if TYPE_CHECKING:
        store: NotificationStore
        _lock: threading.RLock
        _config_lock: threading.Lock
        _channels: dict[str, dict[str, Any]]
        _prefs: dict[tuple[str, str], dict[str, Any]]
        _prefs_created: dict[tuple[str, str], str]

        def _require_loaded(self) -> None: ...
        def default_flow_enabled(self, tenant_id: str, event_key: str) -> bool: ...
        async def _io(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any: ...

    # 个人「提醒方式」可选的渠道类型（能按人找到地址的：站内信恒可用，邮件要邮箱）。
    PERSONAL_CHANNEL_KINDS: tuple[str, ...] = ("inapp", "email")

    def _personal_channel_options(self, *, tenant_id: str, user_email: str) -> list[dict[str, Any]]:
        """（调用方持有 ``_lock``）站内信恒可用；邮件要有本租户启用中的邮件通道、且成员有邮箱。

        每项 ``{"key", "label": {"zh","en"}, "available": bool, "reason": "" | "channel_disabled" | "no_email"}``。
        平台级原因（没有启用中的通道）优先于个人原因（没有邮箱）：先修平台配置才轮到补邮箱。
        """
        options: list[dict[str, Any]] = []
        for kind in self.PERSONAL_CHANNEL_KINDS:
            kind_spec = CHANNEL_KINDS.get(kind)
            label = {
                "zh": kind_spec.label_zh if kind_spec else kind,
                "en": kind_spec.label_en if kind_spec else kind,
            }
            available = True
            reason = ""
            if kind != INAPP_CHANNEL:
                has_enabled = any(
                    channel["kind"] == kind
                    and channel["enabled"]
                    and (channel["builtin"] or channel["tenant_id"] == tenant_id)
                    for channel in self._channels.values()
                )
                if not has_enabled:
                    available, reason = False, "channel_disabled"
                elif not str(user_email or "").strip():
                    available, reason = False, "no_email"
            options.append({"key": kind, "label": label, "available": available, "reason": reason})
        return options

    def _event_scope(
        self, key: str, project_scoped_plugins: frozenset[str], *, tenant_id: str
    ) -> str:
        """个人设置里的栏目：平台事件看目录里的 scope；插件事件看它在当前租户是不是项目级。

        平台关掉了默认流转的事件返回空串（不出现在个人设置里，提交非 null 值也按未知事件拒绝）。
        没有默认受众或不在目录里同样返回空串。"""
        spec = event_spec(key)
        if spec is None or not spec.has_default_audience:
            return ""
        if not self.default_flow_enabled(tenant_id, key):
            return ""
        if spec.plugin_id:
            return "project" if spec.plugin_id in project_scoped_plugins else "platform"
        return spec.scope

    def preference_view(
        self,
        *,
        tenant_id: str,
        user_id: str,
        user_email: str,
        projects: list[dict[str, str]],
        project_scoped_plugins: frozenset[str] = frozenset(),
    ) -> dict[str, Any]:
        """GET /me/preferences 的应答（NOTIFICATIONS.md §12.3）。同步：PG 模式下由 async 包装经 ``_io`` 进工作线程。

        ``project_scoped_plugins`` 由路由层算好传进来：当前租户里按项目级放置的插件 id，
        插件事件据此落「平台 / 项目」栏。
        """
        self._require_loaded()
        with self._lock:
            prefs = self._prefs.get((tenant_id, user_id)) or empty_preferences()
            options = self._personal_channel_options(tenant_id=tenant_id, user_email=user_email)
            selected = selected_channels(prefs)
        channels = [{**option, "selected": option["key"] in selected} for option in options]
        events = []
        for spec in all_events():
            scope = self._event_scope(spec.key, project_scoped_plugins, tenant_id=tenant_id)
            if not scope:
                continue
            entry = prefs.get("events", {}).get(spec.key) or {}
            group = next((g for g in all_groups() if g.key == spec.group), None)
            item: dict[str, Any] = {
                "key": spec.key,
                "label": {"zh": spec.label_zh, "en": spec.label_en},
                "group": {
                    "key": spec.group,
                    "label": {
                        "zh": group.label_zh if group else spec.group,
                        "en": group.label_en if group else spec.group,
                    },
                },
                "scope": scope,
                "default": str(entry.get("default") or "own"),
                # 项目覆盖只对项目级事件有意义：平台级事件恒给空字典。
                "projects": dict(entry.get("projects") or {}) if scope == "project" else {},
            }
            if spec.self_zh or spec.self_en:
                # 有当事人文案的事件：行名用当事人视角短文案（前端不再显示「事件名」标签）。
                item["self"] = {"zh": spec.self_zh, "en": spec.self_en}
            events.append(item)
        return {"channels": channels, "events": events, "projects": list(projects)}

    def update_preferences(
        self,
        *,
        tenant_id: str,
        user_id: str,
        user_email: str,
        payload: dict[str, Any],
        projects_visible: Callable[[str], bool],
        project_scoped_plugins: frozenset[str] = frozenset(),
    ) -> dict[str, Any]:
        """PUT /me/preferences：只改提交的部分（``apply_update`` 的合并语义）。同步。

        ``project_scoped_plugins`` 与 ``preference_view`` 同口径：插件事件据此判定所在栏位，
        平台级事件不接受项目覆盖（``not_project_scoped``）。
        """
        self._require_loaded()
        payload = payload if isinstance(payload, dict) else {}
        with self._config_lock:
            with self._lock:
                current = self._prefs.get((tenant_id, user_id)) or empty_preferences()
                options = self._personal_channel_options(tenant_id=tenant_id, user_email=user_email)
                created_at = self._prefs_created.get((tenant_id, user_id)) or ""

            def _event_scope(key: str) -> str:
                return self._event_scope(key, project_scoped_plugins, tenant_id=tenant_id)

            try:
                prefs = apply_update(
                    current,
                    channels=payload.get("channels"),
                    events=payload.get("events"),
                    event_scope=_event_scope,
                    known_project=projects_visible,
                    available_channels={
                        option["key"] for option in options if option["available"]
                    },
                )
            except PreferenceError as exc:
                raise ServiceError(
                    "notification_preference_invalid",
                    "个人通知设置不合法",
                    data={"field": exc.field, "reason": exc.reason},
                    http_status=400,
                ) from exc
            now = now_iso()
            row = {
                "id": f"{tenant_id}:{user_id}",
                "tenant_id": tenant_id,
                "user_id": user_id,
                "prefs_json": json.dumps(prefs, ensure_ascii=False),
                # 已有行沿用旧创建时间，重复保存不漂移；首行才取 now。
                "created_at": created_at or now,
                "updated_at": now,
            }
            self.store.save_preference(row)
            with self._lock:
                self._prefs_created[(tenant_id, user_id)] = row["created_at"]
                if prefs == empty_preferences():
                    # 与默认等价就不留内存态：读路径不用区分「没存」与「存了默认」。
                    self._prefs.pop((tenant_id, user_id), None)
                else:
                    self._prefs[(tenant_id, user_id)] = prefs
        return self.preference_view(
            tenant_id=tenant_id,
            user_id=user_id,
            user_email=user_email,
            projects=[],
            project_scoped_plugins=project_scoped_plugins,
        )

    async def preference_view_async(
        self,
        *,
        tenant_id: str,
        user_id: str,
        user_email: str,
        projects: list[dict[str, str]],
        project_scoped_plugins: frozenset[str] = frozenset(),
    ) -> dict[str, Any]:
        return await self._io(
            self.preference_view,
            tenant_id=tenant_id,
            user_id=user_id,
            user_email=user_email,
            projects=projects,
            project_scoped_plugins=project_scoped_plugins,
        )

    async def update_preferences_async(
        self,
        *,
        tenant_id: str,
        user_id: str,
        user_email: str,
        payload: dict[str, Any],
        projects_visible: Callable[[str], bool],
        project_scoped_plugins: frozenset[str] = frozenset(),
    ) -> dict[str, Any]:
        return await self._io(
            self.update_preferences,
            tenant_id=tenant_id,
            user_id=user_id,
            user_email=user_email,
            payload=payload,
            projects_visible=projects_visible,
            project_scoped_plugins=project_scoped_plugins,
        )
