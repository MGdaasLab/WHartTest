"""公开的版本 Webhook 入口（``POST /api/v1/hooks/versions/{hook_id}``）：靠请求头里的令牌认证，不依赖登录态。

- 在 ``app._PUBLIC_API_PREFIXES`` 里（中间件不做登录态校验），本模块只注册这一条 POST；别的_method / 别的
  子路径没有路由，落到 SPA 兜底按 ``/api`` 回 404——不会触发任何同步。
- 认证只看请求头：``X-Webhook-Token``（给 CI/CD 流水线用）与 GitLab 原生 Webhook 会发的 ``X-Gitlab-Token``，
  任一与库里的哈希相等（常数时间比较）即通过；两种头都没带、令牌不对、hook 不存在 → 一律 401，同一个码、
  同一句静态文案，不回显任何请求内容、也不区分「不存在」与「不对」（不可枚举）。
- 不解析报文：只限体积（超过 1 MiB → 413），认证通过才读正文。校验通过立刻回 202，同步在后台执行
  （版本级 ``sync_version``，只处理这条 hook 绑定的那个仓库）。
- 每次调用都显式写一条匿名操作日志（``anonymous=True``，动作 ``version.webhook.received``），**每一种结局**都记：
  认证失败 401、报文过大 413、排队阶段抛出的任何 ``ServiceError``（如存储 / 主密钥不可用的 503）、接受 / 合并 /
  版本已离开进行中或仓库已解除的 202。详情只记版本与仓库的定位、结果（失败时只有错误码）；令牌在请求头里、
  请求体按 ``oplogs`` 的省略规则不缓存，两者都不进日志。中间件在这个前缀上只对没进处理器的请求（422 / 404 / 405）
  与未捕获崩溃补记，``ServiceError`` 走注册的处理器、不会进那条兜底——路由自己不记就零留痕。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from wharttest_contracts import ServiceError

if TYPE_CHECKING:
    from .runtime import PlatformRuntime

HOOK_BODY_LIMIT = 1024 * 1024  # 1 MiB：报文不解析，只限体积
TOO_LARGE_MESSAGE = "请求体超过 1 MiB"
TOKEN_HEADERS = ("x-webhook-token", "x-gitlab-token")
ACTION = "version.webhook.received"
MODULE = "projects"  # 与 ``oplogs._MODULE_PREFIXES`` 里 ``/api/v1/hooks`` 的归属一致


def _still_writable(rt: PlatformRuntime, tenant_id: str, project_id: str) -> Callable[[], None]:
    """后台同步开跑前的复查（事件循环线程上调用）：项目此刻仍在、未归档，否则抛 ``ServiceError``（404 / 400），
    由后台任务静默丢弃。按 hook 行里的租户定位、不看当前用户——公开入口没有请求级身份上下文。"""

    def check() -> None:
        project = rt.core.identity.get_project(project_id, tenant_id=tenant_id, apply_scope=False)
        if project.status == "archived":
            raise ServiceError("project_archived", "项目已归档，恢复后才能修改", http_status=400)

    return check


def build_project_hooks_router(rt: PlatformRuntime, *, log_operation: Callable[..., Any]) -> APIRouter:
    """Create the public version-webhook route (token-authenticated, anonymous audit trail)."""
    router = APIRouter()

    async def _within_limit(request: Request) -> bool:
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > HOOK_BODY_LIMIT:
                return False
        return True

    @router.post("/api/v1/hooks/versions/{hook_id}", status_code=202)
    async def receive_version_webhook(hook_id: str, request: Request) -> JSONResponse:
        path = request.url.path

        async def record(
            *, status: str, status_code: int, detail: dict[str, Any], tenant_id: str | None = None
        ) -> None:
            await log_operation(
                request,
                tenant_id=tenant_id,
                actor="anonymous",
                module=MODULE,
                action=ACTION,
                path=path,
                status=status,
                status_code=status_code,
                detail=detail,
                anonymous=True,
            )

        tokens = [value for header in TOKEN_HEADERS if (value := request.headers.get(header))]
        try:
            hook = await rt.core.project_config.authenticate_hook(hook_id, tokens)
        except ServiceError as exc:
            await record(status="failure", status_code=exc.http_status, detail={"error": {"code": exc.code}})
            raise
        tenant_id = hook["tenant_id"]
        project_id = hook["project_id"]
        version_id, repo_id = hook["version_id"], hook["repo_id"]
        # 公开入口没有请求级身份上下文：中间件收尾时为这次写请求记的审计事件从这里取租户（hook 行的），否则会记到回落
        # 出来的默认租户、默认管理员名下（``app.py`` 的 ``_audit_attribution``）。认证失败走不到这里——那条审计事件没有
        # 可归属的租户，由中间件按默认租户记。
        request.scope.setdefault("state", {})["audit_tenant_id"] = tenant_id
        try:
            if not await _within_limit(request):
                raise ServiceError("webhook_too_large", TOO_LARGE_MESSAGE, http_status=413)
            result = await rt.core.project_config.trigger_webhook_sync(
                tenant_id, project_id, hook, recheck=_still_writable(rt, tenant_id, project_id)
            )
        except ServiceError as exc:
            # 认证已过：此后任何结局都要带着版本 / 仓库定位留痕（含排队阶段的 503），再把错误原样交回
            await record(
                status="failure",
                status_code=exc.http_status,
                detail={"error": {"code": exc.code}, "versionId": version_id, "repoId": repo_id},
                tenant_id=tenant_id,
            )
            raise
        await record(
            status="success",
            status_code=202,
            detail={"versionId": version_id, "repoId": repo_id, "result": result["result"]},
            tenant_id=tenant_id,
        )
        return JSONResponse(status_code=202, content={"accepted": True, "coalesced": result["coalesced"]})

    return router
