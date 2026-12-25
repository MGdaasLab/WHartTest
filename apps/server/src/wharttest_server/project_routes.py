"""Dedicated FastAPI routers for core project governance (`/api/v1/projects*`) and current-project pointer."""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Callable
from datetime import date
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Query
from wharttest_contracts import (
    ProjectCreateRequest,
    ProjectFilter,
    ProjectMemberAddRequest,
    ProjectMembersReplaceRequest,
    ProjectPluginRuleUpdateRequest,
    ProjectPolicy,
    ProjectUpdateRequest,
    ServiceError,
)

from .project_stats import (
    apply_project_stats,
    collect_project_stats,
    effective_project_count,
)

if TYPE_CHECKING:
    from .runtime import PlatformRuntime

#: 该用户服务端「当前项目」指针的轻量读：路径是两段（me/current），不会被单段的 /api/v1/projects/{project_id} 抢走，
#: 也不新增项目标识保留字（overview / options 之外的静态路径段都要登记进 identity.RESERVED_PROJECT_KEYS）。
MY_CURRENT_PROJECT_PATH = "/api/v1/projects/me/current"

# 出网白名单的主机名条目（WHTEST-826）：点分标签、标签内允许字母数字连字符与下划线（内网主机现实），
# 单标签（如 localhost、内网短名）与尾部一个根点都接受；主体长不超过 253。IP 与 CIDR 由 ipaddress 判定。
_OUTBOUND_HOSTNAME_LABEL = r"[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?"
_OUTBOUND_HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}(?:\.|$))" + _OUTBOUND_HOSTNAME_LABEL + r"(?:\." + _OUTBOUND_HOSTNAME_LABEL + r")*\.?$"
)


def _is_valid_outbound_target(raw: str) -> bool:
    """True when ``raw`` is an IP literal, a CIDR network, or a hostname entry."""
    text = str(raw or "").strip()
    if not text or any(ch.isspace() for ch in text):
        return False
    try:
        ipaddress.ip_address(text)
        return True
    except ValueError:
        pass
    try:
        # strict=False：10.0.0.1/24 这类带主机位的写法按其所指网段接受（10.0.0.0/24）。
        ipaddress.ip_network(text, strict=False)
        return True
    except ValueError:
        pass
    return bool(_OUTBOUND_HOSTNAME_RE.match(text))


def build_projects_core_router(
    rt: PlatformRuntime,
    *,
    require_permission: Callable[[str], None],
    require_any_permission: Callable[..., None],
) -> APIRouter:
    """Create C3 core platform project CRUD, policy, overview, archive/restore, select, and membership routes."""
    router = APIRouter()

    @router.get("/api/v1/projects")
    async def list_projects(status: str | None = None, keyword: str | None = None) -> dict[str, Any]:
        require_permission("project.view")
        flt = ProjectFilter(status=status, keyword=keyword) if (status or keyword) else None
        projects = rt.core.identity.list_projects(flt)
        # 模块 / 用例数从项目下的插件数据汇总（模块来自需求插件、用例来自测试用例插件），
        # 按全部版本口径统计；统计覆盖全部可见项目，使列表项与 summary 总数同口径。
        all_projects = projects if flt is None else rt.core.identity.list_projects()
        stats = await collect_project_stats(rt, all_projects)
        items = [
            apply_project_stats(
                {**p.model_dump(by_alias=True), **rt.core.identity.resolve_project_owner_avatar(p)},
                stats.get(p.id),
            )
            for p in projects
        ]
        # membersByProject 随 project.member.manage 下发（WHTEST-728）：它供编辑抽屉改成员，仅查看详情的用户
        # 不随列表拿到成员名单（前端成员数 / 成员入口同样按该能力位显隐）；只读的成员名单走
        # GET …/members（project.member.view ∪ project.member.manage）。
        members_by_project: dict[str, list[dict[str, Any]]] = {}
        if rt.allowed("project.member.manage"):
            # 一次批量读取：逐个项目调 get_project_members 会把每个项目重新装配一遍（策略归一化 + 深拷贝）。
            members_by_project = rt.core.identity.project_members_by_project(projects)
        summary = rt.core.identity.projects_summary(all_projects)
        if stats:
            summary = {
                **summary,
                "totalModules": sum(
                    effective_project_count(
                        p, stats.get(p.id), "modules", "modules_count"
                    )
                    for p in all_projects
                ),
                "totalCases": sum(
                    effective_project_count(p, stats.get(p.id), "cases", "cases_count")
                    for p in all_projects
                ),
            }
        return {
            "items": items,
            "total": len(items),
            "currentProjectId": rt.effective_project_id(all_projects),
            "summary": summary,
            "membersByProject": members_by_project,
        }

    def _validate_project_outbound_policy(policy: ProjectPolicy | None) -> None:
        """出网目标白名单（WHTEST-826）的写入校验：每条都必须是 IP / CIDR / 主机名。

        校验只在写路由做（读路径的 _normalize_policy 会按条清洗、永不抛出）；这里的规则
        必须至少与 worker 守卫的解析一样宽——守卫侧解析不了的条目按「永不命中」处理。
        """
        if policy is None or not policy.outbound.allowed_targets:
            return
        # 空白条目不报错（存取层会按条清洗掉它们），只揪出真正不合形的非空条目。
        invalid = [
            target
            for target in policy.outbound.allowed_targets
            if str(target).strip() and not _is_valid_outbound_target(target)
        ]
        if invalid:
            # 回显的条目本身可能就含换行/控制字符（非法形态之一），拼进 message 前压缩空白并截断，
            # 保证审计日志里的错误单行可读；错误码保持静态，回显只做规范化，不引入新的动态信息。
            shown = ", ".join(re.sub(r"\s+", " ", str(entry)).strip()[:60] for entry in invalid[:10])
            raise ServiceError(
                "outbound_target_invalid",
                (
                    "出网白名单条目不合法："
                    f"{shown}。"
                    "条目必须是 IP 地址（如 10.0.0.5）、CIDR 网段（如 10.0.0.0/8）或主机名（如 api.example.com）。"
                ),
                http_status=400,
            )

    @router.get("/api/v1/projects/options")
    async def get_project_policy_options() -> dict[str, Any]:
        # 该接口返回全租户用户 id / displayName / email / roleName / orgName / status，
        # 属成员与策略配置数据，只对能改成员或改策略的角色开放（project.view 太宽）。
        require_any_permission("project.member.manage", "project.policy.manage")
        nodes: list[dict[str, Any]] | None = None
        overrides: dict[str, dict[str, Any]] | None = None
        if rt.allowed("project.policy.manage"):
            tenant_id = rt.core.identity.current_tenant_id or "t-1"
            nodes = []
            overrides = await rt.plugin_nav_store.list_for_tenant_or_fallback_async(tenant_id)
        return rt.list_project_policy_options(nodes=nodes, nav_overrides=overrides)

    @router.get("/api/v1/dashboard/overview")
    @router.get("/api/v1/projects/overview")
    async def get_projects_overview(
        tz_offset_minutes: int | None = Query(default=None, ge=-840, le=840),
        tz_offset_minutes_camel: int | None = Query(
            default=None, alias="tzOffsetMinutes", ge=-840, le=840
        ),
        start_date_snake: str | None = Query(default=None, alias="start_date"),
        start_date_camel: str | None = Query(default=None, alias="startDate"),
        end_date_snake: str | None = Query(default=None, alias="end_date"),
        end_date_camel: str | None = Query(default=None, alias="endDate"),
    ) -> dict[str, Any]:
        require_permission("project.view")
        resolved_tz = (
            tz_offset_minutes_camel
            if tz_offset_minutes_camel is not None
            else tz_offset_minutes
        )
        raw_start = (
            start_date_camel if start_date_camel is not None else start_date_snake
        )
        raw_end = end_date_camel if end_date_camel is not None else end_date_snake

        def _parse_iso_day(raw: str | None) -> date | None:
            if raw is None:
                return None
            text = raw.strip()
            if not text:
                return None
            if len(text) != 10:
                raise ServiceError(
                    "invalid_date_range",
                    "日期格式需为 YYYY-MM-DD",
                    http_status=422,
                )
            try:
                return date.fromisoformat(text)
            except ValueError as exc:
                raise ServiceError(
                    "invalid_date_range",
                    "日期格式需为 YYYY-MM-DD",
                    http_status=422,
                ) from exc

        parsed_start = _parse_iso_day(raw_start)
        parsed_end = _parse_iso_day(raw_end)
        if parsed_start is not None and parsed_end is not None:
            if parsed_start > parsed_end:
                raise ServiceError(
                    "invalid_date_range",
                    "起始日期不能晚于结束日期",
                    http_status=422,
                )
            if (parsed_end - parsed_start).days + 1 > 366:
                raise ServiceError(
                    "invalid_date_range",
                    "日期范围跨度不能超过 366 天",
                    http_status=422,
                )

        return await rt.get_projects_overview_async(
            tz_offset_minutes=resolved_tz,
            start_date=parsed_start,
            end_date=parsed_end,
        )

    @router.post("/api/v1/projects")
    async def create_project(body: ProjectCreateRequest) -> dict[str, Any]:
        # 按钮级（PERMISSION-ACTIONS.md §4）：新建 / 编辑 / 归档恢复 / 删除各自独立成点。
        require_permission("project.create")
        if body.members is not None:
            require_permission("project.member.manage")
        if body.policy is not None:
            require_permission("project.policy.manage")
            _validate_project_outbound_policy(body.policy)
        proj = rt.core.identity.create_project(body)
        return proj.model_dump(by_alias=True)

    @router.get("/api/v1/projects/{project_id}")
    async def get_project_detail(project_id: str) -> dict[str, Any]:
        require_permission("project.view")
        proj = rt.core.identity.get_project(project_id)
        return proj.model_dump(by_alias=True)

    @router.put("/api/v1/projects/{project_id}")
    async def update_project_detail(project_id: str, body: ProjectUpdateRequest) -> dict[str, Any]:
        require_permission("project.edit")
        if body.members is not None:
            require_permission("project.member.manage")
        if body.policy is not None:
            require_permission("project.policy.manage")
            _validate_project_outbound_policy(body.policy)
        proj = rt.core.identity.update_project(project_id, body)
        return proj.model_dump(by_alias=True)

    @router.put("/api/v1/projects/{project_id}/policy")
    async def update_project_policy(project_id: str, body: ProjectPolicy) -> dict[str, Any]:
        require_permission("project.policy.manage")
        _validate_project_outbound_policy(body)
        proj = rt.core.identity.update_project_policy(project_id, body)
        return proj.model_dump(by_alias=True)

    @router.put("/api/v1/projects/{project_id}/policy/plugins/{plugin_id}")
    async def update_project_plugin_rule(
        project_id: str, plugin_id: str, body: ProjectPluginRuleUpdateRequest
    ) -> dict[str, Any]:
        # 增量 opt-in（WHTEST-752）：只改这一条插件规则，服务端按现值合并，
        # 客户端旧快照不携带整份策略，他人对模型/节点/MCP 的并发修改不被覆盖。
        require_permission("project.policy.manage")
        proj = rt.core.identity.update_project_plugin_rule(project_id, plugin_id, enabled=body.enabled)
        return proj.model_dump(by_alias=True)

    @router.delete("/api/v1/projects/{project_id}")
    async def delete_project(project_id: str) -> dict[str, Any]:
        # 删除不可恢复：只认 project.delete（旧 project.write 持有者加载时已换算出本点）。
        require_permission("project.delete")
        identity = rt.core.identity
        identity.get_project(project_id)  # 可见性与租户校验：不可见一律 404
        # 清项目的版本 / 仓库 / 密钥再删项目；两步在同一互斥区内完成，且是不该半途失败的一步：
        # ensure（与 forget 同一套判定）在清表之前再确认一次项目仍在，删除身份项目万一失败就把刚清掉的行原样写回。
        # 并发的创建请求要么先于清表落库（一并清掉），要么写库前复查到项目已删（404）：不留指向已删项目的行。
        # 清表失败 → 503、项目保持不变；只有持久化已停用的降级状态才放行删除，并在响应里标注 configPurged: false。
        result = await rt.core.project_config.purge_project(
            identity.current_tenant_id,
            project_id,
            ensure=lambda: identity.get_project(project_id),
            forget=lambda: identity.delete_project(project_id),
        )
        try:
            await rt.core.agent_memory.purge_project_async(identity.current_tenant_id, project_id)
        except Exception:  # noqa: BLE001 - 项目已删除，记忆清理失败不回滚项目删除
            pass
        try:
            await rt.core.agent_wakeups.purge_project_async(identity.current_tenant_id, project_id)
        except Exception:  # noqa: BLE001 - 项目已删除，主动唤醒清理失败不回滚项目删除
            pass
        return result

    @router.post("/api/v1/projects/{project_id}/archive")
    async def archive_project(project_id: str) -> dict[str, Any]:
        require_permission("project.archive")
        proj = rt.core.identity.archive_project(project_id)
        return proj.model_dump(by_alias=True)

    @router.post("/api/v1/projects/{project_id}/restore")
    async def restore_project(project_id: str) -> dict[str, Any]:
        require_permission("project.archive")
        proj = rt.core.identity.restore_project(project_id)
        return proj.model_dump(by_alias=True)

    @router.post("/api/v1/projects/{project_id}/select")
    async def select_current_project(project_id: str) -> dict[str, Any]:
        require_permission("project.view")
        proj = rt.core.identity.select_project(project_id)
        return {"ok": True, "currentProject": proj.model_dump(by_alias=True)}

    @router.get("/api/v1/projects/{project_id}/members")
    async def list_project_members(project_id: str) -> dict[str, Any]:
        # 成员名单的读口径 = project.member.view（docs/PERMISSION-ACTIONS.md §2）；manage 是 view 的超集，这里仍
        # 显式并列——API Key 范围属于收窄层、不补蕴含的 view。WHTEST-728 的口径不变：project.view 不含本点，
        # 只查看详情的用户照旧拿不到成员名单；增删改见下方路由，仍只认 project.member.manage。
        require_any_permission("project.member.view", "project.member.manage")
        return rt.core.identity.get_project_members(project_id)

    @router.put("/api/v1/projects/{project_id}/members")
    async def replace_project_members(
        project_id: str, body: ProjectMembersReplaceRequest
    ) -> dict[str, Any]:
        require_permission("project.member.manage")
        return rt.core.identity.replace_project_members(project_id, body.items)

    @router.post("/api/v1/projects/{project_id}/members")
    async def add_project_member(project_id: str, body: ProjectMemberAddRequest) -> dict[str, Any]:
        require_permission("project.member.manage")
        return rt.core.identity.add_project_member(project_id, body)

    @router.put("/api/v1/projects/{project_id}/members/{member_name}/owner")
    async def set_project_owner(project_id: str, member_name: str) -> dict[str, Any]:
        require_permission("project.member.manage")
        return rt.core.identity.set_project_owner(project_id, member_name)

    @router.delete("/api/v1/projects/{project_id}/members/{member_name}")
    async def remove_project_member(project_id: str, member_name: str) -> dict[str, Any]:
        require_permission("project.member.manage")
        return rt.core.identity.remove_project_member(project_id, member_name)

    return router


def build_project_router(rt: PlatformRuntime) -> APIRouter:
    """Create routes that read the caller's own project context without touching project data."""
    router = APIRouter()

    @router.get(MY_CURRENT_PROJECT_PATH)
    async def get_my_current_project() -> dict[str, Any]:
        # 只要登录（认证由中间件统一做），不要求权限点：返回的是该用户自己的原始指针，不是项目数据。
        # 指针为空回 null——不回落到「第一个可见项目」（那是列表接口 currentProjectId 的口径）。
        return {"projectId": rt.core.identity.current_project_id or None}

    return router
