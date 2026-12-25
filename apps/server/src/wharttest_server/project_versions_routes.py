"""Dedicated FastAPI router for project versions (`/api/v1/projects/{project_id}/versions`).

判定顺序逐级短路：权限 403 → 项目可见 404 → 归档 400 → 子资源 404 → 400 校验 → 409 冲突 → 502 / 503。
请求体不建 pydantic 模型（``body: Any = Body(...)``）：形状由服务层的 ``_object()`` 判（排在子资源 404 之后）。
``POST /versions/{id}/anchors`` 是用 POST 表达的只读出网解析（自动留痕、归档项目拒绝）：不落库，成功后不落
L1 快照（``app._READ_ONLY_POST_SUFFIXES``）；``POST /versions/{id}/sync``（版本级同步）是普通的写路由，
成功后照常落 L1 快照。
``POST|DELETE /versions/{id}/hooks/{repo_id}`` 管「版本 × 仓库」的 Webhook 主动同步开关（只对进行中的版本开放，
仓库必须是这个版本的锚点；明文令牌只在开 / 重新生成的响应里出现一次）。公开的通知入口
``POST /api/v1/hooks/versions/{hook_id}`` 在 ``project_hooks_routes.py``。

``GET /versions/{id}/changeset``（版本变更集）会带着存储的 Git 凭据出站取数并写缓存：只要 ``project.view``、归档项目
照常可读，同样不落 L1 快照。GET 不经中间件留痕，而它取数时用了存储的凭据——**真的发起了取数**才由路由显式记一条
操作日志（``logged_fetch``，差异说明的 GET 共用）：服务在发起出站的那一刻经 ``on_fetch`` 交出来，以「发起」为准、
不以成功为准；命中缓存、已固化、无基线，以及没进服务的 401 / 403 / 404 都不记（``docs/PROJECT-CONFIG.md`` §8）。
``?refresh=true`` 对带失败的记录重算。
带 ``?base=<起始版本 id>`` 是对比详情（目标版本相对显式的起始版本，记录另缓存一份）；权限与留痕口径相同，
``detail.query`` 里会带 ``base``。
``GET /repos/{repo_id}/commits/{sha}/changes``（单条提交相对首父的文件改动，提交影响分析用）同一套口径：只要
``project.view``、GET 不落 L1 快照、真的发起了取数才由路由显式记操作日志（命中进程内缓存不记）；diff 正文只进
响应，操作日志的 ``detail`` 只有路径参数与查询串，绝不含补丁正文（2026-12-10 用户裁决见 ``docs/PROJECT-CONFIG.md`` §12）。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Body, Query, Request
from wharttest_contracts import ServiceError
from wharttest_services import derive_module
from wharttest_services.oplogs import query_params

from .project_config_routes import _config_actor, _config_project, _config_recheck

if TYPE_CHECKING:
    from .runtime import PlatformRuntime

CHANGESET_PATH = "/api/v1/projects/{project_id}/versions/{version_id}/changeset"
COMMIT_CHANGES_PATH = "/api/v1/projects/{project_id}/repos/{repo_id}/commits/{sha}/changes"

FetchOutcome = Callable[[dict[str, Any]], tuple[str, dict[str, Any] | None]]
"""一次取过数的读的结局：响应 → (操作日志的 ``status``, ``error``)；``error`` 为 ``None`` 即成功。"""


async def logged_fetch(
    request: Request,
    *,
    actor: tuple[str, str],
    log_operation: Callable[..., Any],
    action: str,
    call: Callable[[Callable[[], None]], Awaitable[dict[str, Any]]],
    outcome: FetchOutcome,
) -> dict[str, Any]:
    """一个会带着存储的 Git 凭据出站取数的 GET（不经中间件留痕）：**真的发起了取数**才记一条操作日志。

    ``call`` 收到 ``on_fetch`` 并交给服务；服务在向 ``Outbound`` 发起取数的那一刻调用它（在等结果之前），以「发起」为准、
    不以成功为准——没有出站的读（命中缓存、已固化……）不记。出站之后的结局：正常返回按 ``outcome(item)`` 记；
    抛 ``ServiceError``（如主密钥 / 存储不可用的 503）记 failure 与错误码后原样交回；其它异常同样留痕后原样上抛。
    详情只放定位与结局：路径参数、查询串、错误码。GET 没有请求体；令牌只在出站层使用，不进日志。
    """
    fetched = False

    def _on_fetch() -> None:
        nonlocal fetched
        fetched = True

    detail: dict[str, Any] = {"params": dict(request.path_params)}
    query = query_params(request.scope.get("query_string") or b"")
    if query:
        detail["query"] = query
    actor_id, actor_name = actor

    async def record(status: str, status_code: int, error: dict[str, Any] | None = None) -> None:
        await log_operation(
            request=request,
            actor=actor_id,
            actor_name=actor_name,
            module=derive_module(request.url.path),
            action=action,
            path=request.url.path,
            status=status,
            status_code=status_code,
            detail={**detail, "error": error} if error else detail,
        )

    try:
        item = await call(_on_fetch)
    except ServiceError as exc:
        if fetched:
            await record("failure", exc.http_status, {"code": exc.code})
        raise
    except Exception as exc:  # noqa: BLE001 - 出站之后的崩溃同样要留痕；异常原样上抛
        if fetched:
            await record("failure", 500, {"type": type(exc).__name__})
        raise
    if fetched:
        status, error = outcome(item)
        await record(status, 200, error)
    return item


def _commit_changes_outcome(_item: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
    """单提交改动只有单个仓库：拿到响应就是成功（失败在服务层已是 ``ServiceError``，由 ``logged_fetch`` 记）。"""
    return "success", None


def _changeset_outcome(item: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
    """取过数但有对没取到（含全部失败的 unavailable）：结局按实际的记，错误码只列没取到的那几对。"""
    codes = sorted({entry["error"]["code"] for entry in item["failed"]})
    if not codes:
        return "success", None
    return "failure", {"code": codes[0]} if len(codes) == 1 else {"codes": codes}


def build_project_versions_router(
    rt: PlatformRuntime,
    *,
    require_permission: Callable[[str], None],
    log_operation: Callable[..., Any],
) -> APIRouter:
    """Create the project version routes (read: ``project.view``; write: ``project.version.manage``)."""
    router = APIRouter()

    @router.get("/api/v1/projects/{project_id}/versions")
    async def list_project_versions(project_id: str) -> dict[str, Any]:
        # 保持 project.view（WHTEST-728）：版本列表是「详情」口径——项目概览的版本卡、顶栏版本切换器与
        # 变更集都吃这份数据，只读用户进项目即用；版本控制页的侧栏入口由前端按 version.manage 能力位显隐。
        require_permission("project.view")
        tenant_id = _config_project(rt, project_id, writable=False)
        items = await rt.core.project_config.list_versions(tenant_id, project_id)
        return {"items": items, "total": len(items)}

    @router.post("/api/v1/projects/{project_id}/versions", status_code=201)
    async def create_project_version(project_id: str, body: Any = Body(...)) -> dict[str, Any]:
        require_permission("project.version.manage")
        tenant_id = _config_project(rt, project_id, writable=True)
        return await rt.core.project_config.create_version(
            tenant_id, project_id, _config_actor(rt), body, recheck=_config_recheck(rt, project_id)
        )

    @router.put("/api/v1/projects/{project_id}/versions/{version_id}")
    async def update_project_version(
        project_id: str, version_id: str, body: Any = Body(...)
    ) -> dict[str, Any]:
        require_permission("project.version.manage")
        tenant_id = _config_project(rt, project_id, writable=True)
        return await rt.core.project_config.update_version(
            tenant_id, project_id, _config_actor(rt), version_id, body, recheck=_config_recheck(rt, project_id)
        )

    @router.post("/api/v1/projects/{project_id}/versions/{version_id}/anchors")
    async def project_version_anchors(project_id: str, version_id: str) -> dict[str, Any]:
        """出网读：锚点实时解析，不落库（POST 自动留痕）。"""
        require_permission("project.version.manage")
        tenant_id = _config_project(rt, project_id, writable=True)
        return {"items": await rt.core.project_config.version_anchors(tenant_id, project_id, version_id)}

    @router.post("/api/v1/projects/{project_id}/versions/{version_id}/sync")
    async def sync_project_version(project_id: str, version_id: str) -> dict[str, Any]:
        """同步一个版本：对它锚点涉及的仓库各解析一次，把这一版里这些锚点的 sha 推到引用当前顶端。

        解析失败（含排队超时的 ``remote_busy``）不算请求失败：200 + 逐行 ``error``；版本不存在 404、
        不在进行中或同步期间离开进行中 409 ``version_state_conflict``、同一版本在途 409 ``sync_in_progress``、
        CAS 撞满 409 ``version_stale`` 由服务层给出。
        """
        require_permission("project.version.manage")
        tenant_id = _config_project(rt, project_id, writable=True)
        return await rt.core.project_config.sync_version(tenant_id, project_id, version_id)

    @router.post("/api/v1/projects/{project_id}/versions/{version_id}/hooks/{repo_id}")
    async def enable_project_version_hook(project_id: str, version_id: str, repo_id: str) -> dict[str, Any]:
        """开启「版本 × 仓库」的 Webhook 主动同步（没开过则创建；开过则重新生成令牌，旧地址立即失效）。
        只对进行中的版本开放（否则 409），仓库必须是这个版本的锚点（否则 400）。明文令牌只在这个响应里出现一次。"""
        require_permission("project.version.manage")
        tenant_id = _config_project(rt, project_id, writable=True)
        return await rt.core.project_config.enable_version_hook(
            tenant_id, project_id, _config_actor(rt), version_id, repo_id, recheck=_config_recheck(rt, project_id)
        )

    @router.delete("/api/v1/projects/{project_id}/versions/{version_id}/hooks/{repo_id}")
    async def disable_project_version_hook(project_id: str, version_id: str, repo_id: str) -> dict[str, Any]:
        """关闭「版本 × 仓库」的 Webhook 主动同步：重复关闭按幂等成功。"""
        require_permission("project.version.manage")
        tenant_id = _config_project(rt, project_id, writable=True)
        return await rt.core.project_config.disable_version_hook(tenant_id, project_id, version_id, repo_id)

    @router.get(CHANGESET_PATH)
    async def project_version_changeset(
        project_id: str,
        version_id: str,
        request: Request,
        refresh: bool = Query(default=False),
        base: str | None = Query(default=None),
    ) -> dict[str, Any]:
        """版本变更集：相对上一版的提交 / 文件 / 参与人（docs/PROJECT-CONFIG.md §12）；带 ``base`` 是相对显式的起始版本
        （对比详情）。真的发起了取数才留痕（§8）。"""
        require_permission("project.view")
        tenant_id = _config_project(rt, project_id, writable=False)
        return await logged_fetch(
            request,
            actor=_config_actor(rt),
            log_operation=log_operation,
            action=f"GET {CHANGESET_PATH}",
            call=lambda on_fetch: rt.core.project_config.version_changeset(
                tenant_id, project_id, version_id, base=base, refresh=refresh, on_fetch=on_fetch
            ),
            outcome=_changeset_outcome,
        )

    @router.get(COMMIT_CHANGES_PATH)
    async def project_repo_commit_changes(
        project_id: str,
        repo_id: str,
        sha: str,
        request: Request,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=50, ge=1),
        refresh: bool = Query(default=False),
    ) -> dict[str, Any]:
        """单条提交相对首父的文件改动（docs/PROJECT-CONFIG.md §12「按单条提交取改动」）：只要 ``project.view``。

        文本 diff 原样给出、不掩码与截断（2026-12-10 用户裁决）；``limit`` 没有产品级上限——单页唯一的上限依据
        是服务层的传输预算（超预算切下一页并带 ``truncationReason``），分页只为传输不丢内容。命中进程内缓存
        不出站、不留痕；``?refresh=true`` 穿透一次取数路径的组合冷却。"""
        require_permission("project.view")
        tenant_id = _config_project(rt, project_id, writable=False)
        return await logged_fetch(
            request,
            actor=_config_actor(rt),
            log_operation=log_operation,
            action=f"GET {COMMIT_CHANGES_PATH}",
            call=lambda on_fetch: rt.core.project_config.repo_commit_changes(
                tenant_id, project_id, repo_id, sha, offset=offset, limit=limit, refresh=refresh, on_fetch=on_fetch
            ),
            outcome=_commit_changes_outcome,
        )

    @router.post("/api/v1/projects/{project_id}/versions/{version_id}/lock")
    async def lock_project_version(project_id: str, version_id: str) -> dict[str, Any]:
        require_permission("project.version.manage")
        tenant_id = _config_project(rt, project_id, writable=True)
        return await rt.core.project_config.lock_version(tenant_id, project_id, _config_actor(rt), version_id)

    @router.post("/api/v1/projects/{project_id}/versions/{version_id}/unlock")
    async def unlock_project_version(project_id: str, version_id: str) -> dict[str, Any]:
        require_permission("project.version.manage")
        tenant_id = _config_project(rt, project_id, writable=True)
        return await rt.core.project_config.unlock_version(tenant_id, project_id, version_id)

    @router.post("/api/v1/projects/{project_id}/versions/{version_id}/release")
    async def release_project_version(project_id: str, version_id: str) -> dict[str, Any]:
        require_permission("project.version.manage")
        tenant_id = _config_project(rt, project_id, writable=True)
        return await rt.core.project_config.release_version(tenant_id, project_id, version_id)

    @router.post("/api/v1/projects/{project_id}/versions/{version_id}/archive")
    async def archive_project_version(project_id: str, version_id: str) -> dict[str, Any]:
        require_permission("project.version.manage")
        tenant_id = _config_project(rt, project_id, writable=True)
        return await rt.core.project_config.archive_version(tenant_id, project_id, version_id)

    @router.delete("/api/v1/projects/{project_id}/versions/{version_id}")
    async def delete_project_version(project_id: str, version_id: str) -> dict[str, Any]:
        require_permission("project.version.manage")
        tenant_id = _config_project(rt, project_id, writable=True)
        return await rt.core.project_config.delete_version(tenant_id, project_id, version_id)

    return router
