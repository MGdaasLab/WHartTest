"""平台通知策略：按事件关闭内置默认流转（服务 · 通知管理，docs/NOTIFICATIONS.md §15）。

语义（已定口径）：策略开关只管平台内置的默认流转——关掉之后当事人不再作为默认收件人，
管理员规则各有自己的启停、照常触发。没有策略行的事件恒为开启；逐租户存储，
``_policy`` 由 ``service_config`` 在 ``__init__`` / ``reset`` / ``_load_config`` 三处维护。

- ``default_flow_enabled`` 被分发路径调用：纯内存读、持 ``_lock``、零 IO；
- 读方法同步、零 IO；写方法同步、只写 ``store``（PG 模式由路由经 ``*_async`` 包装挪进工作线程），
  先写库再改内存（与规则 CRUD 同一顺序，在 ``_config_lock`` 里）。
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from wharttest_contracts import ServiceError

from .catalog import all_events, event_spec
from .store import NotificationStore, now_iso


def _policy_row(record: dict[str, Any]) -> dict[str, Any]:
    """内存记录 → 落库行（``enabled`` 存 0 / 1，与渠道 / 规则行同一约定）。"""
    return {
        "id": record["id"],
        "tenant_id": record["tenant_id"],
        "event_key": record["event_key"],
        "enabled": 1 if record["enabled"] else 0,
        "updated_by": str(record.get("updated_by") or ""),
        "created_at": record["created_at"],
        "updated_at": record["updated_at"],
    }


def _policy_from_row(row: dict[str, Any]) -> dict[str, Any]:
    """落库行 → 内存记录。库里的行可能是任意形态（手改数据）：先取值再归一。"""
    return {
        "id": str(row.get("id") or ""),
        "tenant_id": str(row.get("tenant_id") or ""),
        "event_key": str(row.get("event_key") or ""),
        "enabled": bool(row.get("enabled")),
        "updated_by": str(row.get("updated_by") or ""),
        "created_at": str(row.get("created_at") or ""),
        "updated_at": str(row.get("updated_at") or ""),
    }


def _policy_error() -> ServiceError:
    """唯一的业务错误。message 是静态文案：它会原样进操作日志，不拼用户输入。"""
    return ServiceError(
        "notification_policy_invalid",
        "通知策略不合法",
        data={"field": "events"},
        http_status=400,
    )


class NotificationPolicyMixin:
    """GET / PUT ``/api/v1/notifications/policy``：平台管理员按事件关闭默认流转。"""

    if TYPE_CHECKING:
        store: NotificationStore
        _lock: threading.RLock
        _config_lock: threading.Lock
        _policy: dict[tuple[str, str], dict[str, Any]]
        _rules: dict[str, dict[str, Any]]

        def _require_loaded(self) -> None: ...
        async def _io(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any: ...

    def default_flow_enabled(self, tenant_id: str, event_key: str) -> bool:
        """该租户的该事件默认流转是否还开着：没有策略行、或行的 ``enabled`` 为真都算开。

        分发路径（``submit_event_async``）调用它——纯内存读，绝不做任何 IO。
        """
        with self._lock:
            record = self._policy.get((tenant_id, event_key))
        return record is None or bool(record.get("enabled"))

    def policy_view(self, tenant_id: str) -> dict[str, Any]:
        """策略视图：只列带默认受众的事件，按目录顺序（静态事件在前、插件事件按分组键排序）。

        每项带目录文案与当事人、当前开关，以及本租户引用了该事件的规则摘要（停用的也列，带 ``enabled``）。
        同步：PG 模式下由 async 包装经 ``_io`` 进工作线程。
        """
        self._require_loaded()
        with self._lock:
            subscribed: dict[str, list[dict[str, Any]]] = {}
            for rule in self._rules.values():
                if rule["tenant_id"] != tenant_id:
                    continue
                for key in rule.get("events") or ():
                    subscribed.setdefault(str(key), []).append(rule)
            states = {
                key: bool(record.get("enabled"))
                for (tid, key), record in self._policy.items()
                if tid == tenant_id
            }
        items: list[dict[str, Any]] = []
        for spec in all_events():
            if not spec.has_default_audience:
                continue
            rules = sorted(
                subscribed.get(spec.key, ()),
                key=lambda rule: (str(rule.get("created_at") or ""), str(rule["id"])),
            )
            items.append(
                {
                    "key": spec.key,
                    "group": spec.group,
                    "label": {"zh": spec.label_zh, "en": spec.label_en},
                    # 没有当事人文案的事件给空串对：接口形状恒定，前端不用判键。
                    "self": {"zh": spec.self_zh, "en": spec.self_en},
                    "subject": spec.subject,
                    "enabled": states.get(spec.key, True),
                    "rules": [
                        {
                            "id": str(rule["id"]),
                            "name": str(rule.get("name") or ""),
                            "enabled": bool(rule.get("enabled")),
                        }
                        for rule in rules
                    ],
                }
            )
        return {"items": items}

    def set_policy(self, *, tenant_id: str, events: Any, actor_id: str = "") -> dict[str, Any]:
        """只改提交的部分：逐键开 / 关默认流转（``enabled`` 存 0 / 1、``created_at`` 首次写不漂移）。

        ``events`` 不是字典、键不是字符串、值不是布尔、键不在目录或没有默认受众，都回 400
        ``notification_policy_invalid``（``data.field = events``）；空字典合法（什么都不改，返回视图）。
        """
        self._require_loaded()
        if not isinstance(events, dict):
            raise _policy_error()
        for key, value in events.items():
            if not isinstance(key, str) or not isinstance(value, bool):
                raise _policy_error()
            spec = event_spec(key)
            if spec is None or not spec.has_default_audience:
                # 没有默认受众的事件（role.updated 这类）没有可关的默认流转。
                raise _policy_error()
        if not events:
            return self.policy_view(tenant_id)
        with self._config_lock:
            now = now_iso()
            rows: list[dict[str, Any]] = []
            with self._lock:
                for key, value in events.items():
                    current = self._policy.get((tenant_id, key))
                    rows.append(
                        {
                            "id": f"{tenant_id}:{key}",
                            "tenant_id": tenant_id,
                            "event_key": key,
                            "enabled": value,
                            "updated_by": actor_id,
                            # 已有行沿用旧创建时间，重复保存不漂移；首行才取 now。
                            "created_at": str(current.get("created_at") or "") if current else now,
                            "updated_at": now,
                        }
                    )
            for row in rows:
                self.store.save_policy(_policy_row(row))
            with self._lock:
                for row in rows:
                    self._policy[(tenant_id, row["event_key"])] = row
        return self.policy_view(tenant_id)

    async def policy_view_async(self, tenant_id: str) -> dict[str, Any]:
        return await self._io(self.policy_view, tenant_id)

    async def set_policy_async(
        self, *, tenant_id: str, events: Any, actor_id: str = ""
    ) -> dict[str, Any]:
        return await self._io(self.set_policy, tenant_id=tenant_id, events=events, actor_id=actor_id)
