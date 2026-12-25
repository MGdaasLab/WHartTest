"""Dedicated FastAPI router for the project overview (`/api/v1/projects/{project_id}/overview`).

七条接口：汇总、指标目录与指标取数、布局读取是项目可见即可读（``project.view``）；布局是用户自己的视图偏好、
不改项目数据，所以保存它也只要 ``project.view``；卡片集合（``/overview/cards``）是项目级共享文档——读随
``project.view``，写要求「RBAC 点 ``project.overview.manage`` ∪ 项目内身份授予（负责人 / 成员系统角色「管理员」）」，
服务端在 PUT 路由上强校验。判定顺序逐级短路：权限 403 → 项目可见 404 → 归档 400（仅 PUT）→
400 校验 → 409（卡片集合乐观锁）→ 503。请求体不建 pydantic 模型（``body: Any = Body(...)``）：形状由服务层的
``_object()`` / ``_layout_input()`` / ``_cards_input()`` 判。指标接口的系统部分由 ``service_metrics`` 现算；
 插件部分按启用插件的清单顶层 ``overview.metrics`` 装配 / 经 ``dispatch_plugin_http`` 转发 worker 动作
 ``overview/metric``（``docs/前端插件契约.md`` §9），``_host`` 增量注入 ``projectVersions`` 版本清单
 （从旧到新，跨版本 series 指标用它出点）。清单里声明了 ``denominator`` 的比率指标，分母取自另一个
插件的计数指标（同一个 ``versionId``），由这里的 ``_plugin_metric_data`` 取两边的数后合成——worker 之间不互通，
跨插件的数只在宿主合成；分母插件在本项目不可用时该指标不列出、取数 404。挂在 SPA 兜底之前（``app.py``）。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Body, Query
from wharttest_contracts import ServiceError
from wharttest_services.project_config.service_metrics import (
    compose_ratio_metric,
    normalize_metric_data,
    parse_metric_key,
    system_metrics_meta,
    validate_version_id_param,
)

from .project_config_routes import _config_actor, _config_project, _config_recheck

if TYPE_CHECKING:
    from wharttest_contracts.manifest import OverviewDenominatorRef

    from .runtime import PlatformRuntime


def build_project_overview_router(
    rt: PlatformRuntime,
    *,
    require_permission: Callable[[str], None],
) -> APIRouter:
    """Create the project overview routes (read: ``project.view``; layout write: ``project.view``; cards write: ``project.overview.manage`` ∪ project-scoped identity)."""
    router = APIRouter()

    @router.get("/api/v1/projects/{project_id}/overview")
    async def project_overview(project_id: str) -> dict[str, Any]:
        require_permission("project.view")
        tenant_id = _config_project(rt, project_id, writable=False)
        return await rt.core.project_config.overview_summary(tenant_id, project_id)

    @router.get("/api/v1/projects/{project_id}/overview/metrics")
    async def project_overview_metrics(project_id: str) -> dict[str, Any]:
        require_permission("project.view")
        # 项目可见性由 _config_project 把关（404）；插件部分按启用清单装配，本项目不可用的插件不列出。
        _config_project(rt, project_id, writable=False)
        return {"system": system_metrics_meta(), "plugins": await _plugin_metric_groups(rt, project_id)}

    @router.get("/api/v1/projects/{project_id}/overview/metrics/data")
    async def project_overview_metric_data(
        project_id: str,
        metric: str = Query(...),
        versionId: str | None = Query(default=None),
    ) -> dict[str, Any]:
        require_permission("project.view")
        tenant_id = _config_project(rt, project_id, writable=False)
        source, metric_id, plugin_id = parse_metric_key(metric)
        version_id = validate_version_id_param(versionId)
        if source == "system":
            data = await rt.core.project_config.overview_metric_data(tenant_id, project_id, metric_id)
        else:
            # 版本清单只随插件指标注入（跨版本 series 的出点标签）；读取失败随整条请求 503，不静默降级。
            host_extra = await rt.core.project_config.overview_metric_host_context(tenant_id, project_id)
            data = await _plugin_metric_data(rt, project_id, plugin_id or "", metric_id, version_id, host_extra)
        return {**data, "metric": metric}

    @router.get("/api/v1/projects/{project_id}/overview/layout")
    async def get_project_overview_layout(project_id: str) -> dict[str, Any]:
        require_permission("project.view")
        tenant_id = _config_project(rt, project_id, writable=False)
        user_id, _ = _config_actor(rt)
        return await rt.core.project_config.get_overview_layout(tenant_id, project_id, user_id)

    @router.put("/api/v1/projects/{project_id}/overview/layout")
    async def put_project_overview_layout(
        project_id: str, body: Any = Body(...)
    ) -> dict[str, Any]:
        require_permission("project.view")
        tenant_id = _config_project(rt, project_id, writable=True)
        return await rt.core.project_config.save_overview_layout(
            tenant_id, project_id, _config_actor(rt), body, recheck=_config_recheck(rt, project_id)
        )

    @router.get("/api/v1/projects/{project_id}/overview/cards")
    async def get_project_overview_cards(project_id: str) -> dict[str, Any]:
        # 卡片集合是项目级共享文档：读与项目概览同口径（project.view + 项目可见）。
        require_permission("project.view")
        tenant_id = _config_project(rt, project_id, writable=False)
        return await rt.core.project_config.get_overview_cards(tenant_id, project_id)

    @router.put("/api/v1/projects/{project_id}/overview/cards")
    async def put_project_overview_cards(
        project_id: str, body: Any = Body(...)
    ) -> dict[str, Any]:
        # 卡片集合的写权限是「RBAC 点 project.overview.manage ∪ 项目内身份授予（负责人 / 成员系统角色「管理员」）」，
        # 服务端在这里强校验（C1：composition 只下发展示位，写与敏感读必须在服务端强校验）。
        # 判定顺序：项目可见 404 → 归档 400 → 管理权 403 → 校验 400 → 409 → 503——先可见后管理权，
        # 看不见这个项目的人拿 404，不泄露存在性。
        tenant_id = _config_project(rt, project_id, writable=True)
        if not rt.core.identity.holds_project_overview_manage(project_id):
            raise ServiceError("permission_denied", "permission denied: project.overview.manage", http_status=403)
        return await rt.core.project_config.save_overview_cards(
            tenant_id, project_id, _config_actor(rt), body, recheck=_config_recheck(rt, project_id)
        )

    return router


def _iter_active_plugin_manifests(rt: PlatformRuntime):
    """启用插件的 (pluginId, manifest) 清单（``rt.host`` 未就绪时为空——fail-closed，只少列不报错）。"""
    host = getattr(rt, "host", None)
    for entry in list(getattr(host, "entries", None) or []):
        manifest = getattr(entry, "manifest", None)
        if getattr(entry, "state", None) == "active" and manifest is not None:
            yield str(entry.id), manifest


async def _plugin_available_in_project(rt: PlatformRuntime, plugin_id: str, project_id: str) -> bool:
    """插件已启用且在本项目可用（未 opt-in / 被策略拒绝都算不可用）。

    目录与分母解析共用这一条判定。错误细节属于插件管理面，不属于概览：这里只回答「在不在」。
    """
    try:
        await rt.check_project_plugin_access_async(plugin_id, method="GET", project_id=project_id)
    except ServiceError:
        return False
    return True


async def _plugin_metric_groups(rt: PlatformRuntime, project_id: str) -> list[dict[str, Any]]:
    """清单顶层 ``overview.metrics`` 的插件分组：本项目不可用的插件静默跳过（目录不泄露存在性）。"""
    groups: list[dict[str, Any]] = []
    for plugin_id, manifest in _iter_active_plugin_manifests(rt):
        overview = getattr(manifest, "overview", None)
        metrics = list(getattr(overview, "metrics", None) or [])
        if not metrics:
            continue
        if not await _plugin_available_in_project(rt, plugin_id, project_id):
            continue
        listed: list[dict[str, Any]] = []
        for metric in metrics:
            # 分母插件在本项目不可用时这条比率指标无从计算：不列出，取数接口同样 404。
            if metric.denominator is not None and not await _denominator_available(
                rt, project_id, plugin_id, metric.denominator
            ):
                continue
            entry = {
                "key": f"plugin:{plugin_id}:{metric.id}",
                "format": metric.format,
                "name": metric.name,
                "nameEn": metric.name_en,
            }
            if metric.charts:
                # 该指标适配的图表（清单声明，契约 §9.1）：前端按它收窄类型选项，缺省回落格式默认集合。
                entry["charts"] = list(metric.charts)
            listed.append(entry)
        if listed:
            groups.append(
                {
                    "pluginId": plugin_id,
                    # 分组显示名：清单 overview.name（概览弹窗「数据来源」里的名字，内置插件对齐
                    # 《质量指标》的类型列），缺省回落插件本名。
                    "name": str(getattr(overview, "name", "") or getattr(manifest, "name", "") or plugin_id),
                    "nameEn": str(getattr(overview, "name_en", "") or ""),
                    "metrics": listed,
                }
            )
    return groups


def _find_metric_declaration(
    rt: PlatformRuntime, plugin_id: str, metric_id: str
) -> dict[str, Any] | None:
    """启用插件清单里的一条指标声明；插件不存在 / 未启用 / 没声明这条指标 → ``None``。"""
    try:
        resolved = rt.resolve_plugin_id(plugin_id)
    except ServiceError:
        return None
    for candidate, manifest in _iter_active_plugin_manifests(rt):
        if candidate != resolved:
            continue
        for metric in getattr(getattr(manifest, "overview", None), "metrics", None) or []:
            if metric.id == metric_id:
                return {"format": metric.format, "denominator": metric.denominator}
    return None


def _plugin_metric_declaration(rt: PlatformRuntime, plugin_id: str, metric_id: str) -> dict[str, Any]:
    """插件指标声明（数据转发前的形状依据）；插件不存在或没声明这条指标 → 404 ``metric_not_found``。"""
    declaration = _find_metric_declaration(rt, plugin_id, metric_id)
    if declaration is None:
        raise ServiceError("metric_not_found", "Metric not found", http_status=404)
    return declaration


async def _denominator_available(
    rt: PlatformRuntime, project_id: str, plugin_id: str, ref: OverviewDenominatorRef
) -> bool:
    """比率指标的分母能否取到：另一个插件已启用、在本项目可用，且那条指标是不带分母的计数指标。"""
    base_plugin = ref.plugin_id
    if base_plugin == plugin_id:
        return False
    declaration = _find_metric_declaration(rt, base_plugin, ref.metric)
    if declaration is None or declaration["format"] != "number" or declaration["denominator"] is not None:
        return False
    return await _plugin_available_in_project(rt, base_plugin, project_id)


async def _plugin_metric_data(
    rt: PlatformRuntime,
    project_id: str,
    plugin_id: str,
    metric_id: str,
    version_id: str | None,
    host_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """一条插件指标的当前值：转发 worker 动作 ``overview/metric`` 并按声明校验形状。

    声明了分母的比率指标先取分母（同一个 ``versionId``，两边口径一致），worker 只回分子，宿主合成百分比。
    """
    declaration = _plugin_metric_declaration(rt, plugin_id, metric_id)
    denominator: dict[str, Any] | None = None
    if declaration["denominator"] is not None:
        if not await _denominator_available(rt, project_id, plugin_id, declaration["denominator"]):
            # 与目录同一口径：分母取不到就当这条指标不存在，不泄露对方插件的存在性。
            raise ServiceError("metric_not_found", "Metric not found", http_status=404)
        denominator = await _plugin_metric_data(
            rt,
            project_id,
            declaration["denominator"].plugin_id,
            declaration["denominator"].metric,
            version_id,
            host_extra,
        )
    raw = await rt.dispatch_plugin_http(
        plugin_id,
        "GET",
        "overview/metric",
        # projectVersionId 是插件 T1 worker 的版本键（host.context 同名）；系统指标不转发。
        query={"metric": metric_id, **({"projectVersionId": version_id} if version_id else {})},
        body=None,
        headers={},
        project_id=project_id,
        host_extra=host_extra,
    )
    data = normalize_metric_data(f"plugin:{plugin_id}:{metric_id}", declaration["format"], raw)
    if denominator is not None:
        data = compose_ratio_metric(data, denominator)
    return data
