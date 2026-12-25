"""项目列表卡片上的「模块 / 用例」统计（``GET /api/v1/projects``）。

项目行上的 ``modules_count`` / ``cases_count`` 是身份域建项目时落下的静态字段，身份域不再维护；
真实数据归插件所有：

- 需求管理插件（``com.wharttest.requirements``）的 ``overview`` 动作按项目汇总未删除的功能模块数；
- 测试用例插件（``com.wharttest.test-cases``）的 ``status`` 动作返回项目下的用例总数。

统计一律是项目级全量：不传 ``projectVersionId`` / ``docVersionId``，按「全部版本」口径统计
（例如项目的用例全在旧项目版本里、需求文档分布在多个项目版本时也要计入），不按单个项目版本
或文档修订版收窄。插件未安装 / 未启用 / 未对项目授权 / 调用失败时该字段回落项目行上的存储值，
统计失败不影响项目列表返回。

取数走插件的批量动作（``overview/counts`` / ``status/counts``）：同一插件的 worker 调用是串行的，
逐项目各问一次时列表耗时随可见项目数线性增长（WHTEST-2504：59 个项目 4 秒多），批量后每个插件
一次调用、一条聚合查询。批量动作是后加的能力，插件清单没声明时（旧版本的插件包）沿用逐项目取数。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from wharttest_contracts import ServiceError

if TYPE_CHECKING:
    from .runtime import PlatformRuntime

logger = logging.getLogger("wharttest.project_stats")

REQUIREMENTS_PLUGIN_ID = "com.wharttest.requirements"
TEST_CASES_PLUGIN_ID = "com.wharttest.test-cases"


@dataclass(frozen=True)
class _StatProvider:
    key: str
    plugin_id: str
    action: str
    extract: Callable[[Any], int | None]
    #: 批量动作：一次调用回一批项目的同一统计，形状 ``{"ok": true, "counts": {项目 id: 计数}}``。
    batch_action: str


def _count(value: Any) -> int | None:
    """非负整数计数；布尔、负数与其它形状一律按无效处理（fail-closed，不透传坏值）。"""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _module_count(raw: Any) -> int | None:
    if not isinstance(raw, dict) or raw.get("ok") is not True:
        return None
    return _count(raw.get("moduleCount"))


def _case_count(raw: Any) -> int | None:
    if not isinstance(raw, dict) or raw.get("ok") is not True:
        return None
    counts = raw.get("counts")
    if not isinstance(counts, dict):
        return None
    return _count(counts.get("cases"))


_PROVIDERS: tuple[_StatProvider, ...] = (
    _StatProvider(
        "modules", REQUIREMENTS_PLUGIN_ID, "overview", _module_count, "overview/counts"
    ),
    _StatProvider("cases", TEST_CASES_PLUGIN_ID, "status", _case_count, "status/counts"),
)

#: 一次批量动作最多带的项目数：清单进 SQL 的 IN 列表，SQLite 的绑定变量上限旧版只有 999。
BATCH_PROJECTS = 200


def _active_plugin_ids(rt: PlatformRuntime) -> set[str]:
    host = getattr(rt, "host", None)
    entries = list(getattr(host, "entries", None) or [])
    return {
        str(getattr(entry, "id", "") or "")
        for entry in entries
        if getattr(entry, "state", None) == "active"
    }


async def _collect_provider(
    rt: PlatformRuntime, provider: _StatProvider, projects: Sequence[Any]
) -> dict[str, int]:
    project_ids = [
        project_id
        for project_id in (str(getattr(project, "id", "") or "") for project in projects)
        if project_id
    ]
    if not project_ids:
        return {}
    if rt.t1_action_declared(provider.plugin_id, provider.batch_action):
        return await _collect_batch(rt, provider, project_ids)
    return await _collect_per_project(rt, provider, project_ids)


async def _collect_batch(
    rt: PlatformRuntime, provider: _StatProvider, project_ids: Sequence[str]
) -> dict[str, int]:
    """一次批量动作取回一批项目的统计值；项目多时分批，每批一次调用。

    项目清单由 ``dispatch_plugin_http`` 逐个过项目级插件授权后注入：没授权的项目不在返回里，
    沿用存储值。批量失败时这个提供方本轮不贡献统计，不逐项目重试——批量都失败了，逐个重试
    只是把同一次故障放大成「项目数」次等待。
    """
    counts: dict[str, int] = {}
    for start in range(0, len(project_ids), BATCH_PROJECTS):
        chunk = project_ids[start : start + BATCH_PROJECTS]
        try:
            raw = await rt.dispatch_plugin_http(
                provider.plugin_id,
                "GET",
                provider.batch_action,
                query={},
                body=None,
                headers={},
                # 批量调用的上下文项目（宿主侧限额缓存键等），不参与授权。
                project_id=chunk[0],
                host_project_ids=chunk,
            )
        except ServiceError:
            # 插件未启用 / 权限不足：沿用项目行上的存储值，不阻断列表。
            continue
        except Exception as exc:  # noqa: BLE001 - 统计只是附加展示，插件故障不能拖垮项目列表
            logger.warning(
                "project stats %s batch failed: %s", provider.plugin_id, type(exc).__name__
            )
            continue
        if not isinstance(raw, dict) or raw.get("ok") is not True:
            continue
        returned = raw.get("counts")
        if not isinstance(returned, dict):
            continue
        # 只认这次问过的项目：插件多回的键不进结果。
        for project_id in chunk:
            value = _count(returned.get(project_id))
            if value is not None:
                counts[project_id] = value
    return counts


async def _collect_per_project(
    rt: PlatformRuntime, provider: _StatProvider, project_ids: Sequence[str]
) -> dict[str, int]:
    """逐项目取数：插件没有批量动作时（旧版本的插件包）的路径。"""
    counts: dict[str, int] = {}
    for project_id in project_ids:
        try:
            raw = await rt.dispatch_plugin_http(
                provider.plugin_id,
                "GET",
                provider.action,
                query={},
                body=None,
                headers={},
                project_id=project_id,
            )
        except ServiceError:
            # 插件未启用 / 项目未授权 / 权限不足：沿用项目行上的存储值，不阻断列表。
            continue
        except Exception as exc:  # noqa: BLE001 - 统计只是附加展示，插件故障不能拖垮项目列表
            logger.warning(
                "project stats %s failed for project %s: %s",
                provider.plugin_id,
                project_id,
                type(exc).__name__,
            )
            continue
        value = provider.extract(raw)
        if value is not None:
            counts[project_id] = value
    return counts


async def collect_project_stats(
    rt: PlatformRuntime, projects: Sequence[Any]
) -> dict[str, dict[str, int]]:
    """按项目收集可用插件给出的统计值：``{project_id: {"modules"?: int, "cases"?: int}}``。"""
    if not projects:
        return {}
    active_ids = _active_plugin_ids(rt)
    providers = [provider for provider in _PROVIDERS if provider.plugin_id in active_ids]
    if not providers:
        return {}
    per_provider = await asyncio.gather(
        *(_collect_provider(rt, provider, projects) for provider in providers)
    )
    merged: dict[str, dict[str, int]] = {}
    for provider, counts in zip(providers, per_provider, strict=True):
        for project_id, value in counts.items():
            merged.setdefault(project_id, {})[provider.key] = value
    return merged


def apply_project_stats(
    payload: dict[str, Any], stats: dict[str, int] | None
) -> dict[str, Any]:
    """把可用的统计值写回项目的 camelCase 响应体（未取到的字段保持原值）。"""
    if not stats:
        return payload
    if "modules" in stats:
        payload["modulesCount"] = stats["modules"]
    if "cases" in stats:
        payload["casesCount"] = stats["cases"]
    return payload


def effective_project_count(
    project: Any, stats: dict[str, int] | None, key: str, attr: str
) -> int:
    """单项目某一统计的展示值：插件答了用插件值，否则用项目行上存储的字段。"""
    if stats and key in stats:
        return int(stats[key])
    raw = getattr(project, attr, 0)
    return int(raw) if isinstance(raw, int) and not isinstance(raw, bool) else 0
