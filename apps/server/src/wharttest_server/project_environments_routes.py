"""项目环境（``/api/v1/projects/{project_id}/environments``）的 FastAPI 路由。

判定顺序与其它项目配置模块一致：权限 403 → 项目可见 404 → 归档 400 → 子资源 404 → 400 校验 →
409 冲突。请求体不建 pydantic 模型（``body: Any = Body(...)``），形状由服务层的 ``_object()`` 判。
数据库账号密码只以密钥 ID + 键名出现，任何接口都不回显明文或掩码值。

``/options`` 是给插件页面选择环境用的最小视图（只回 ID / 名称 / Base URL / 是否默认 / 是否跳过 TLS 证书校验），按
``project.view`` 放行；完整环境列表按 ``project.environment.view`` 放行（含 ``project.environment.manage``），
写操作只认 ``project.environment.manage``——旧的模块级 ``project.write`` 持有者加载时已换算出这两个点。

环境完整视图（列表 / 创建 / 更新）按项目策略附带 ``outboundWarnings``（见 ``_attach_outbound_warnings``）：
Base URL 未列入出网白名单时在配置时提示，运行时守卫仍以 ``wharttest_plugin_sdk.outbound`` 为准。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Body
from wharttest_plugin_sdk.outbound import preflight_url

from .project_config_routes import _config_actor, _config_project, _config_recheck

if TYPE_CHECKING:
    from .runtime import PlatformRuntime


# 按钮级权限（docs/PERMISSION-ACTIONS.md §4）：环境写只认 project.environment.manage（旧的模块级
# project.write 持有者加载时已换算出本点）。环境列表按 environment.view 放行；manage 本是 view 的超集，
# 仍显式列出是因为 API Key 范围属于收窄层、不补蕴含的 view。
ENVIRONMENT_READ = ("project.environment.view", "project.environment.manage")


def _attach_outbound_warnings(
    rt: PlatformRuntime, project_id: str, items: list[dict[str, Any]]
) -> None:
    """把运行时出网守卫的 ``target_not_allowed`` 提前到环境保存 / 列表时提示。

    api-testing 等插件真正发送请求时才过出网守卫（先解析 DNS 再按地址判定），用户往往到
    第一次调用才看见拒绝。这里在环境保存 / 列表的响应里附带 ``outboundWarnings``：判定
    复用 SDK 守卫同一模块的 ``preflight_url``（静态、不联网、不替代运行时守卫）——主机名
    精确命中白名单才放行；主机名不在白名单时，白名单含 IP / 网段条目回 ``target_not_listed``
    （能否放行取决于实际解析地址），否则确定性拒绝 ``target_not_allowed``；受限网段回
    ``target_blocked``。白名单读自 identity 的项目策略（与宿主注入 ``_host.outboundTargets``
    同一来源），任何持有环境查看权限的用户都能拿到这一提示。
    """
    targets = rt.core.identity.get_project_policy(project_id).outbound.allowed_targets
    for item in items:
        base_url = str(item.get("baseUrl") or "").strip()
        if not base_url:
            continue
        verdict = preflight_url(base_url, allowed=targets)
        if verdict is not None:
            item["outboundWarnings"] = [verdict]


def build_project_environments_router(
    rt: PlatformRuntime,
    *,
    require_permission: Callable[[str], None],
    require_any_permission: Callable[..., None],
) -> APIRouter:
    router = APIRouter()

    @router.get("/api/v1/projects/{project_id}/environments/options")
    async def list_environment_options(project_id: str) -> dict[str, Any]:
        require_permission("project.view")
        tenant_id = _config_project(rt, project_id, writable=False)
        return await rt.core.project_config.list_environment_options(tenant_id, project_id)

    @router.get("/api/v1/projects/{project_id}/environments")
    async def list_environments(project_id: str) -> dict[str, Any]:
        require_any_permission(*ENVIRONMENT_READ)
        tenant_id = _config_project(rt, project_id, writable=False)
        result = await rt.core.project_config.list_environments(tenant_id, project_id)
        _attach_outbound_warnings(rt, project_id, result.get("items") or [])
        return result

    @router.put("/api/v1/projects/{project_id}/environments/global")
    async def update_environment_global(project_id: str, body: Any = Body(...)) -> dict[str, Any]:
        require_permission("project.environment.manage")
        tenant_id = _config_project(rt, project_id, writable=True)
        return await rt.core.project_config.update_environment_global(
            tenant_id,
            project_id,
            _config_actor(rt),
            body,
            recheck=_config_recheck(rt, project_id),
        )

    @router.post("/api/v1/projects/{project_id}/environments", status_code=201)
    async def create_environment(project_id: str, body: Any = Body(...)) -> dict[str, Any]:
        require_permission("project.environment.manage")
        tenant_id = _config_project(rt, project_id, writable=True)
        saved = await rt.core.project_config.create_environment(
            tenant_id,
            project_id,
            _config_actor(rt),
            body,
            recheck=_config_recheck(rt, project_id),
        )
        _attach_outbound_warnings(rt, project_id, [saved])
        return saved

    @router.put("/api/v1/projects/{project_id}/environments/{environment_id}")
    async def update_environment(
        project_id: str, environment_id: str, body: Any = Body(...)
    ) -> dict[str, Any]:
        require_permission("project.environment.manage")
        tenant_id = _config_project(rt, project_id, writable=True)
        saved = await rt.core.project_config.update_environment(
            tenant_id,
            project_id,
            _config_actor(rt),
            environment_id,
            body,
            recheck=_config_recheck(rt, project_id),
        )
        _attach_outbound_warnings(rt, project_id, [saved])
        return saved

    @router.delete("/api/v1/projects/{project_id}/environments/{environment_id}")
    async def delete_environment(project_id: str, environment_id: str) -> dict[str, Any]:
        require_permission("project.environment.manage")
        tenant_id = _config_project(rt, project_id, writable=True)
        return await rt.core.project_config.delete_environment(
            tenant_id,
            project_id,
            environment_id,
            recheck=_config_recheck(rt, project_id),
        )

    @router.post("/api/v1/projects/{project_id}/environments/{environment_id}/default")
    async def set_default_environment(project_id: str, environment_id: str) -> dict[str, Any]:
        require_permission("project.environment.manage")
        tenant_id = _config_project(rt, project_id, writable=True)
        return await rt.core.project_config.set_default_environment(
            tenant_id,
            project_id,
            environment_id,
            recheck=_config_recheck(rt, project_id),
        )

    @router.post("/api/v1/projects/{project_id}/environments/database/test")
    async def test_environment_database(project_id: str, body: Any = Body(...)) -> dict[str, Any]:
        """「测试连接」：按请求体数据库配置出网真实连接一次。只读探测（不改任何 L1 服务状态，
        以 ``/database/test`` 后缀进 ``app._READ_ONLY_POST_SUFFIXES`` 免落 L1 快照）；解密用了
        凭据材料，与其它环境写操作同门：只认 ``project.environment.manage``，不随 view 放开。"""
        require_permission("project.environment.manage")
        tenant_id = _config_project(rt, project_id, writable=True)
        return await rt.core.project_config.test_environment_database(tenant_id, project_id, body)

    return router
