"""Dedicated FastAPI router for the AI change doc of a version pair (版本差异说明)：
``GET|POST /api/v1/projects/{project_id}/versions/{version_id}/changeset/doc``
（``docs/PROJECT-CONFIG.md`` §13）。

- 两个接口都只要 ``project.view``（与对比详情同一口径），归档项目照常可用；判定顺序逐级短路：
  权限 403 → 项目可见 404 → 子资源 404 → 400 校验 → 502 / 503。
- **调模型的唯一出口在这里装配**：POST 才造 ``OneShotGenerator``（``rt.core.chat.one_shot_generator``：AgentScope 运行时、
  网关、项目的模型策略、作用域）交给服务；GET 不传，服务因此不调模型。领域服务自己不认识任何 AI 模块。
- GET 可能触发第一层的取数（这一对的变更集还没算过时）：照变更集路由的口径，真的发起了取数才记一条操作日志
  （``logged_fetch``）。POST 由中间件自动留痕：请求体只有起始版本 id、语言与是否重新生成，不涉及请求体省略规则；
  文档与周段摘要直写 PG 表、模型用量记在网关（L1 状态），所以它是普通写请求，成功后照常落 L1 快照
  （不在 ``_READ_ONLY_POST_SUFFIXES`` 里）。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Body, Query, Request
from wharttest_contracts import ServiceError

from .project_config_routes import _config_actor, _config_project
from .project_versions_routes import logged_fetch

if TYPE_CHECKING:
    from .runtime import PlatformRuntime

CHANGE_DOC_PATH = "/api/v1/projects/{project_id}/versions/{version_id}/changeset/doc"


def _doc_outcome(result: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
    """差异说明的响应不带各对的失败明细：变更集整单没取到（``unavailable``）记 failure，其余记 success。"""
    if result["status"] == "unavailable":
        return "failure", {"code": "changeset_unavailable"}
    return "success", None


def build_project_change_doc_router(
    rt: PlatformRuntime,
    *,
    require_permission: Callable[[str], None],
    log_operation: Callable[..., Any],
) -> APIRouter:
    """Create the change-doc routes (read and generate both need only ``project.view``)."""
    router = APIRouter()

    @router.get(CHANGE_DOC_PATH)
    async def read_project_version_change_doc(
        project_id: str,
        version_id: str,
        request: Request,
        base: str | None = Query(default=None),
        lang: str = Query(default="zh"),
    ) -> dict[str, Any]:
        """差异说明的状态与内容（不调模型）。真的为它取了变更集才留痕（同变更集的 GET）。"""
        require_permission("project.view")
        tenant_id = _config_project(rt, project_id, writable=False)
        return await logged_fetch(
            request,
            actor=_config_actor(rt),
            log_operation=log_operation,
            action=f"GET {CHANGE_DOC_PATH}",
            call=lambda on_fetch: rt.core.project_config.change_doc(
                tenant_id, project_id, version_id, base=base, lang=lang, on_fetch=on_fetch
            ),
            outcome=_doc_outcome,
        )

    @router.post(CHANGE_DOC_PATH)
    async def generate_project_version_change_doc(
        project_id: str, version_id: str, body: Any = Body(...)
    ) -> dict[str, Any]:
        """按需生成差异说明：``{"base": "<起始版本 id>", "lang": "zh", "regenerate": false}``，响应同 GET。"""
        require_permission("project.view")
        tenant_id = _config_project(rt, project_id, writable=False)
        # 起始版本在请求体里，路由得先把它取出来交给服务，所以「请求体必须是 JSON 对象」只能在这一层判
        # （服务层的 _object() 排在子资源 404 之后，这里够不着）；不回显请求体。起始版本与语言的校验仍在服务层。
        if not isinstance(body, dict):
            raise ServiceError("invalid_body", "请求体必须是 JSON 对象", http_status=400)
        project_models = await rt.core.project_config.list_project_models_runtime(
            tenant_id, project_id
        )
        return await rt.core.project_config.change_doc(
            tenant_id,
            project_id,
            version_id,
            base=body.get("base"),
            lang=body.get("lang", "zh"),
            regenerate=bool(body.get("regenerate")),
            generate=rt.core.chat.one_shot_generator(
                runner=rt.agent_runner,
                ai_gateway=rt.core.ai_gateway,
                project_policy=rt.core.identity.get_project_policy(project_id),
                tenant_id=tenant_id,
                project_id=project_id,
                project_models=project_models,
            ),
            actor=_config_actor(rt),
        )

    return router
