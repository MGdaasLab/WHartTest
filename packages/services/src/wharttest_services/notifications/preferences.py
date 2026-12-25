"""个人通知偏好的规范形态与求值（服务 · 通知管理，docs/NOTIFICATIONS.md §12.3）。

为什么是纯函数：分发求值在工作线程里只读这份归一结果，不能再做校验与清洗；
校验统一收口在 ``apply_update``（PUT 入口调用），store / service / 路由各自引入本模块。
零 IO：库里 ``prefs_json`` 可能是任意形态（旧数据、手改数据），读进来先过
``normalize_preferences`` 归一成规范形态再进服务状态。

模式只有 ``own``（收）/ ``off``（不收），默认全收；存量 ``all``（收项目内全部，已下线）
读入时按 ``own`` 处理（含它下面的项目覆盖，一并保留）。

规范形态：

.. code-block:: json

    {
      "channels": ["inapp"],
      "events": {
        "com.wharttest.api-testing/run.finished": {"default": "own", "projects": {"p-2": "off"}}
      }
    }

与默认值等价的条目不存（``default == "own"`` 且没有项目覆盖的整条删；与该条 ``default``
相同的项目覆盖删掉），这样「恢复默认」就是删键，读路径也不用区分「没存」与「存了默认」。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from .catalog import SCOPES

MODES: tuple[str, ...] = ("own", "off")
DEFAULT_MODE = "own"
INAPP_CHANNEL = "inapp"
MAX_EVENT_ENTRIES = 200
MAX_PROJECT_OVERRIDES = 500


class PreferenceError(ValueError):
    """偏好不合法。``field`` 是出错的字段（channels / events），``reason`` 是给前端的原因码。"""

    def __init__(self, field: str, reason: str) -> None:
        super().__init__(f"{field}: {reason}")
        self.field = field
        self.reason = reason


def empty_preferences() -> dict[str, Any]:
    """默认偏好：只勾站内信，事件逐条不设（等价于全部 ``own``）。"""
    return {"channels": [INAPP_CHANNEL], "events": {}}


def _normalize_channels(raw: Any) -> list[str]:
    """渠道列表归一：去重、丢非字符串；``inapp`` 恒在且排第一（站内信是兜底，个人不可取消）。"""
    if not isinstance(raw, list):
        return [INAPP_CHANNEL]
    ordered: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, str) and item and item not in seen:
            seen.add(item)
            ordered.append(item)
    return [INAPP_CHANNEL, *(key for key in ordered if key != INAPP_CHANNEL)]


def _normalize_entry(value: Any) -> dict[str, Any] | None:
    """单条事件偏好 -> 规范形态；形态不对或与默认值等价时返回 ``None``（整条丢弃）。"""
    if not isinstance(value, dict):
        return None
    default = value.get("default")
    if default is None:
        default = DEFAULT_MODE
    if default == "all":
        # 存量「收项目内全部」读入即按默认收处理：项目覆盖一起保留，否则
        # 「全部项目都收 + 某项目不收」里的那条覆盖会被一并丢掉。
        default = DEFAULT_MODE
    if default not in MODES:
        return None
    projects_raw = value.get("projects")
    projects: dict[str, str] = {}
    if isinstance(projects_raw, dict):
        for pid, mode in projects_raw.items():
            # 项目覆盖只有「与该条 default 不同」才有信息量，等价的直接删；all 已下线，一并丢。
            if isinstance(pid, str) and pid and mode in MODES and mode != default:
                projects[pid] = str(mode)
    if default == DEFAULT_MODE and not projects:
        return None
    return {"default": str(default), "projects": projects}


def normalize_preferences(raw: Any) -> dict[str, Any]:
    """把库里读到的 JSON（可能是任意形态）归一成规范形态：脏数据静默丢弃，不抛错。"""
    channels_raw = raw.get("channels") if isinstance(raw, dict) else None
    events_raw = raw.get("events") if isinstance(raw, dict) else None
    events: dict[str, dict[str, Any]] = {}
    if isinstance(events_raw, dict):
        for key, value in events_raw.items():
            entry = _normalize_entry(value)
            if entry is not None and isinstance(key, str) and key:
                events[key] = entry
    return {"channels": _normalize_channels(channels_raw), "events": events}


def selected_channels(prefs: dict[str, Any]) -> list[str]:
    """这个人勾选的提醒方式（``inapp`` 恒在且排第一）。"""
    channels_raw = prefs.get("channels") if isinstance(prefs, dict) else None
    return _normalize_channels(channels_raw)


def _entry_for(prefs: dict[str, Any], event_key: str) -> dict[str, Any] | None:
    events = prefs.get("events") if isinstance(prefs, dict) else None
    entry = events.get(event_key) if isinstance(events, dict) else None
    return entry if isinstance(entry, dict) else None


def resolve_mode(prefs: dict[str, Any], event_key: str, project_id: str) -> str:
    """求这个人对该事件的接收模式：``projects[project_id]`` -> ``default`` -> ``own``。

    ``project_id`` 为空（平台级事件）只看 ``default``。
    """
    entry = _entry_for(prefs, event_key)
    if entry is None:
        return DEFAULT_MODE
    projects = entry.get("projects")
    if project_id and isinstance(projects, dict):
        mode = projects.get(project_id)
        if mode in MODES:
            return str(mode)
    default = entry.get("default")
    return str(default) if default in MODES else DEFAULT_MODE


def apply_update(
    prefs: dict[str, Any],
    *,
    channels: Any = None,
    events: Any = None,
    event_scope: Callable[[str], str],
    known_project: Callable[[str], bool],
    available_channels: Iterable[str],
) -> dict[str, Any]:
    """在 ``prefs`` 上应用一次 PUT，返回新的规范形态（不修改入参）。

    ``channels`` / ``events`` 为 ``None`` 表示这次提交不改该字段；``events`` 按键合并：
    出现的键整条替换、值为 ``None`` 删除（恢复默认），没出现的键保持不变。
    ``None`` 删除先于 ``event_scope`` 校验（WHTEST-928）：已下线（从目录注销）的插件事件键
    提交 null 同样是合法的「恢复默认」——订阅项在 GET 里已经看不见，再删不掉的话插件
    重新启用后旧订阅会静默复活；非 null 值给不在目录里的键仍然拒绝。
    ``event_scope(event_key)`` 返回事件所属栏位（``platform`` / ``project``），不在目录里返回
    空串——校验靠它判定「未知事件」与「平台事件不接受项目覆盖」。
    校验失败抛 ``PreferenceError``，错误码经 ``data.field`` / ``data.reason`` 回给前端。
    """
    base = normalize_preferences(prefs)
    if channels is not None:
        if not isinstance(channels, list):
            raise PreferenceError("channels", "invalid")
        available = set(available_channels)
        if INAPP_CHANNEL not in channels or any(
            not isinstance(item, str) or item not in available for item in channels
        ):
            raise PreferenceError("channels", "channel_unavailable")
        base = {"channels": _normalize_channels(channels), "events": base["events"]}
    if events is not None:
        if not isinstance(events, dict):
            raise PreferenceError("events", "invalid")
        if len(events) > MAX_EVENT_ENTRIES:
            raise PreferenceError("events", "too_many_events")
        merged: dict[str, dict[str, Any]] = dict(base["events"])
        for key, value in events.items():
            if not isinstance(key, str):
                raise PreferenceError("events", "unknown_event")
            if value is None:
                # null = 恢复默认：不论该键还在不在目录里都删掉（先于 event_scope，见 docstring）。
                merged.pop(key, None)
                continue
            entry = _validated_entry(key, value, known_project, event_scope)
            if entry is None:
                merged.pop(key, None)
            else:
                merged[key] = entry
        overrides = sum(len(entry["projects"]) for entry in merged.values())
        if overrides > MAX_PROJECT_OVERRIDES:
            raise PreferenceError("events", "too_many_projects")
        base = {"channels": base["channels"], "events": merged}
    return base


def _validated_entry(
    key: str,
    value: Any,
    known_project: Callable[[str], bool],
    event_scope: Callable[[str], str],
) -> dict[str, Any] | None:
    """校验并归一 PUT 里的单条事件偏好；与默认值等价时返回 ``None``（整条删除）。"""
    scope = event_scope(key)
    if scope not in SCOPES:
        raise PreferenceError("events", "unknown_event")
    if not isinstance(value, dict):
        raise PreferenceError("events", "invalid")
    if not ({"default", "projects"} >= set(value)):
        raise PreferenceError("events", "invalid")
    default = value.get("default")
    if default is None:
        default = DEFAULT_MODE
    if default not in MODES:
        raise PreferenceError("events", "invalid")
    projects_raw = value.get("projects")
    projects: dict[str, str] = {}
    if projects_raw is not None:
        if not isinstance(projects_raw, dict):
            raise PreferenceError("events", "invalid")
        if projects_raw and scope != "project":
            # 项目覆盖只对项目级事件有意义：平台级事件不按项目区分，直接拒绝。
            raise PreferenceError("events", "not_project_scoped")
        for pid, mode in projects_raw.items():
            if not isinstance(pid, str) or not pid or mode not in MODES:
                raise PreferenceError("events", "invalid")
            if not known_project(pid):
                raise PreferenceError("events", "unknown_project")
            if mode != default:
                projects[pid] = str(mode)
    if default == DEFAULT_MODE and not projects:
        return None
    return {"default": str(default), "projects": projects}
