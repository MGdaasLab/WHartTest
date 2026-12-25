"""Dedicated FastAPI router for global command-palette search (`GET /api/v1/search`).

安全边界与单一事实源：
- 仅面向已认证会话；按服务端实时 RBAC 逐类裁剪（无权限的类别直接返回空数组，不报 403、不外泄存在性）；
- 严禁返回任何密钥、API Key、凭据、自定义请求头值、Webhook URL/Token 或节点主机敏感路径；
- 全部同步磁盘/PG 读取走 `*_async` 或 `asyncio.to_thread`，不发任何出站网络请求。
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Query
from wharttest_contracts import ServiceError
from wharttest_services.item_scope import filter_visible_items

from .nodes_routes import NODE_LIST_READ
from .project_repos_routes import REPO_READ

if TYPE_CHECKING:
    from .runtime import PlatformRuntime


def _tokenize(raw: str) -> list[str]:
    return [tok for tok in raw.strip().lower().split() if tok]


def _match_score(tokens: list[str], primary: str, *secondary: str) -> int:
    """对多词检索打分：空词保留默认顺序，全部命中才返回正分。"""
    if not tokens:
        return 1
    p_low = primary.lower()
    haystack = " ".join([p_low, *(s.lower() for s in secondary if s)])
    for tok in tokens:
        if tok not in haystack:
            return 0
    full = " ".join(tokens)
    if p_low == full:
        return 100
    if p_low.startswith(full):
        return 80
    if full in p_low:
        return 60
    if all(tok in p_low for tok in tokens):
        return 45
    return 20


# WHTEST-1613：空词浏览是导航场景——命令面板的「项目」节要展示全部可见非归档项目，
# 不再与其它节的 ≤4 条预览共用同一个截断；带词检索仍按 limit 截断（搜索是收窄场景）。
PROJECT_BROWSE_CAP = 50


def _rank_and_cap(
    scored: list[tuple[int, int, dict[str, Any]]],
    *,
    cap: int,
    has_query: bool,
) -> list[dict[str, Any]]:
    if has_query:
        scored.sort(key=lambda row: (-row[0], row[1]))
    return [row[2] for row in scored[:cap]]


def build_search_router(rt: PlatformRuntime) -> APIRouter:
    """Create unified RBAC-filtered read-only global search endpoint (`GET /api/v1/search`)."""
    router = APIRouter()

    @router.get("/api/v1/search")
    async def global_search(
        q: str = Query(default="", max_length=120),
        projectId: str | None = Query(default=None, max_length=80),
        limit: int = Query(default=6, ge=1, le=12),
        tzOffsetMinutes: int | None = Query(default=None),
    ) -> dict[str, Any]:
        tokens = _tokenize(q)
        has_query = bool(tokens)
        cap = limit if has_query else min(limit, 4)
        # 项目节独立截断：空词浏览放宽（WHTEST-1613），带词检索与其它节一致。
        project_cap = cap if has_query else PROJECT_BROWSE_CAP

        can_view_projects = rt.allowed("project.view")
        # 仓库条目与仓库列表读同口径（REPO_READ，WHTEST-728）：不再随 project.view 下发，
        # 避免把只读用户引向不可进的仓库页。
        can_view_repos = any(rt.allowed(point) for point in REPO_READ)
        # 节点条目与 GET /api/v1/nodes 同口径：node.view ∪ 管理类动作 ∪ node.exec。
        can_view_nodes = any(rt.allowed(point) for point in NODE_LIST_READ)
        # 已安装插件 / 授权条目按只读点放行（旧的 plugin.manage、license.manage 持有者已换算出这两个点）。
        can_view_plugins = rt.allowed("plugin.view") or rt.allowed("license.view")
        tenant_id = rt.core.identity.current_tenant_id
        current_user_id = str(rt.core.identity.current_user_id or "").strip()

        projects_out: list[dict[str, Any]] = []
        sessions_out: list[dict[str, Any]] = []
        models_out: list[dict[str, Any]] = []
        mcp_out: list[dict[str, Any]] = []
        skills_out: list[dict[str, Any]] = []
        sops_out: list[dict[str, Any]] = []
        nodes_out: list[dict[str, Any]] = []
        plugins_out: list[dict[str, Any]] = []
        versions_out: list[dict[str, Any]] = []
        repos_out: list[dict[str, Any]] = []

        # 1. Projects
        if can_view_projects:
            current_pid = rt.effective_project_id()
            raw_projects = rt.core.identity.list_projects()
            scored_projects: list[tuple[int, int, dict[str, Any]]] = []
            for idx, proj in enumerate(raw_projects):
                name = str(getattr(proj, "name", "") or "")
                pid = str(getattr(proj, "id", "") or "")
                desc = str(getattr(proj, "description", "") or "")
                status = str(getattr(proj, "status", "active") or "active")
                if not has_query and status == "archived":
                    continue
                score = _match_score(tokens, name, pid, desc)
                if score <= 0:
                    continue
                # 进行中项目与当前项目轻微加权
                if status == "active":
                    score += 5
                if pid == current_pid:
                    score += 3
                scored_projects.append(
                    (
                        score,
                        idx,
                        {
                            "id": pid,
                            "name": name,
                            "description": desc,
                            "status": status,
                            "isCurrent": pid == current_pid,
                        },
                    )
                )
            projects_out = _rank_and_cap(scored_projects, cap=project_cap, has_query=has_query)

        # 2. Chat sessions (scoped strictly to current user / tenant / admin visibility)
        if can_view_projects:
            scope = {
                "owner_user_id": rt.core.identity.current_user_id,
                "tenant_id": tenant_id,
                "is_admin": "*" in rt.core.identity.permissions_set(),
            }
            sess_res = await rt.core.chat.list_sessions_async(
                keyword="",
                runner=rt.agent_runner,
                include_image_data=False,
                tz_offset_minutes=tzOffsetMinutes,
                **scope,
            )
            scored_sessions: list[tuple[int, int, dict[str, Any]]] = []
            for idx, sess in enumerate(sess_res.get("items") or []):
                if not isinstance(sess, dict):
                    continue
                sid = str(sess.get("id") or "")
                title = str(sess.get("title") or "").strip()
                if not sid or not title:
                    continue
                proj_name = str(sess.get("projectName") or "")
                score = _match_score(tokens, title, proj_name)
                if score <= 0:
                    continue
                scored_sessions.append(
                    (
                        score,
                        idx,
                        {
                            "id": sid,
                            "title": title,
                            "updatedAt": str(sess.get("updatedAt") or ""),
                            "updatedAtTs": sess.get("updatedAtTs"),
                            "projectId": str(sess.get("projectId") or "") or None,
                            "projectName": proj_name or None,
                            "layer": str(sess.get("layer") or "platform"),
                            "sopMode": bool(sess.get("sopMode", False)),
                        },
                    )
                )
            sessions_out = _rank_and_cap(scored_sessions, cap=cap, has_query=has_query)

        # 3. AI Models (strictly safe display metadata — zero apiKey/headers)
        if can_view_projects:
            model_res = rt.core.ai_gateway.list_models()
            scored_models: list[tuple[int, int, dict[str, Any]]] = []
            for idx, item in enumerate(model_res.get("items") or []):
                if not isinstance(item, dict):
                    continue
                mid = str(item.get("id") or "")
                name = str(item.get("name") or "")
                provider = str(item.get("provider") or "")
                model_id = str(item.get("modelId") or "")
                model_type = str(item.get("modelType") or "chat")
                score = _match_score(tokens, name, provider, model_id, model_type)
                if score <= 0:
                    continue
                scored_models.append(
                    (
                        score,
                        idx,
                        {
                            "id": mid,
                            "name": name,
                            "provider": provider,
                            "modelId": model_id,
                            "modelType": model_type,
                            "enabled": bool(item.get("enabled", True)),
                            "isDefault": bool(item.get("isDefault", False)),
                        },
                    )
                )
            models_out = _rank_and_cap(scored_models, cap=cap, has_query=has_query)

        # 4. External MCP servers (strictly safe display metadata — zero authToken/headers)
        if can_view_projects:
            # 只搜当前用户可见的 MCP / Skill（公共 + 本人私有），他人私有不出现在全局搜索里。
            mcp_res = rt.core.ai_gateway.list_external_mcp(user_id=current_user_id)
            scored_mcp: list[tuple[int, int, dict[str, Any]]] = []
            for idx, item in enumerate(mcp_res.get("items") or []):
                if not isinstance(item, dict):
                    continue
                sid = str(item.get("id") or "")
                name = str(item.get("name") or "")
                transport = str(item.get("transport") or "")
                status = str(item.get("status") or "")
                score = _match_score(tokens, name, transport, status, "mcp")
                if score <= 0:
                    continue
                scored_mcp.append(
                    (
                        score,
                        idx,
                        {
                            "id": sid,
                            "name": name,
                            "transport": transport,
                            "status": status,
                            "enabled": bool(item.get("enabled", True)),
                            "toolsCount": int(item.get("toolsCount") or 0),
                        },
                    )
                )
            mcp_out = _rank_and_cap(scored_mcp, cap=cap, has_query=has_query)

        # 5. Installed Skills (sync disk read offloaded via asyncio.to_thread)
        if can_view_projects:
            skills_res = await asyncio.to_thread(
                rt.core.ai_gateway.list_skills, user_id=current_user_id
            )
            scored_skills: list[tuple[int, int, dict[str, Any]]] = []
            for idx, item in enumerate(skills_res.get("items") or []):
                if not isinstance(item, dict):
                    continue
                sk_id = str(item.get("id") or "")
                name = str(item.get("name") or sk_id)
                desc = str(item.get("description") or "")
                cat = str(item.get("categoryLabel") or item.get("category") or "")
                score = _match_score(tokens, name, sk_id, desc, cat, "skill")
                if score <= 0:
                    continue
                scored_skills.append(
                    (
                        score,
                        idx,
                        {
                            "id": sk_id,
                            "name": name,
                            "description": desc,
                            "category": cat,
                            "enabled": bool(item.get("enabled", True)),
                        },
                    )
                )
            skills_out = _rank_and_cap(scored_skills, cap=cap, has_query=has_query)

        # 6. Workflow SOPs（只搜本租户、当前用户可见的流程，口径同 sop_routes.py）
        if can_view_projects:
            sops_res = await rt.core.sops.list_sops_async(
                tenant_id=tenant_id, user_id=rt.core.identity.current_user_id
            )
            scored_sops: list[tuple[int, int, dict[str, Any]]] = []
            for idx, item in enumerate(sops_res.get("items") or []):
                if not isinstance(item, dict):
                    continue
                sid = str(item.get("id") or "")
                name = str(item.get("name") or "")
                name_en = str(item.get("nameEn") or "")
                desc = str(item.get("description") or "")
                desc_en = str(item.get("descriptionEn") or "")
                steps = item.get("steps")
                step_count = len(steps) if isinstance(steps, list) else 0
                score = _match_score(tokens, name, name_en, desc, desc_en, "sop", "workflow", "流程")
                if score <= 0:
                    continue
                scored_sops.append(
                    (
                        score,
                        idx,
                        {
                            "id": sid,
                            "name": name,
                            "nameEn": name_en,
                            "description": desc,
                            "descriptionEn": desc_en,
                            "stepCount": step_count,
                            "isDefault": bool(item.get("isDefault", False)),
                        },
                    )
                )
            sops_out = _rank_and_cap(scored_sops, cap=cap, has_query=has_query)

        # 7. Execution Nodes (strictly same RBAC + item_scope public/own-private visibility as nodes_routes.py)
        if can_view_nodes:
            raw_nodes = await rt.node_gateway.list_nodes_async(tenant_id=tenant_id)
            raw_nodes = filter_visible_items(raw_nodes, user_id=rt.core.identity.current_user_id)
            scored_nodes: list[tuple[int, int, dict[str, Any]]] = []
            for idx, item in enumerate(raw_nodes):
                nid = str(item.get("nodeId") or "")
                name = str(item.get("name") or nid)
                status = str(item.get("status") or "offline")
                os_name = str(item.get("osName") or "")
                arch = str(item.get("arch") or "")
                platform = "/".join(p for p in (os_name, arch) if p)
                score = _match_score(tokens, name, nid, status, platform, "node")
                if score <= 0:
                    continue
                scored_nodes.append(
                    (
                        score,
                        idx,
                        {
                            "id": nid,
                            "name": name,
                            "status": status,
                            "platform": platform,
                        },
                    )
                )
            nodes_out = _rank_and_cap(scored_nodes, cap=cap, has_query=has_query)

        # 8. Installed Plugins (requires plugin.view or license.view)
        if can_view_plugins:
            snap = rt.snapshot()
            scored_plugins: list[tuple[int, int, dict[str, Any]]] = []
            for idx, item in enumerate(snap.get("entries") or []):
                if not isinstance(item, dict):
                    continue
                pid = str(item.get("id") or "")
                name = str(item.get("name") or pid)
                version = str(item.get("version") or "")
                state = str(item.get("state") or "")
                kind = str(item.get("kind") or "")
                score = _match_score(tokens, name, pid, version, kind, state, "plugin")
                if score <= 0:
                    continue
                scored_plugins.append(
                    (
                        score,
                        idx,
                        {
                            "id": pid,
                            "name": name,
                            "version": version,
                            "state": state,
                            "kind": kind,
                        },
                    )
                )
            plugins_out = _rank_and_cap(scored_plugins, cap=cap, has_query=has_query)

        # 9. Active Project Versions & Repositories (strict project visibility check)
        clean_pid = (projectId or "").strip()
        if clean_pid and can_view_projects:
            project_visible = False
            try:
                rt.core.identity.get_project(clean_pid)
                project_visible = True
            except ServiceError:
                project_visible = False

            if project_visible:
                # 版本条目留在详情口径（顶栏版本切换 / 概览版本卡同源）；仓库条目按仓库读口径裁剪。
                raw_versions = await rt.core.project_config.list_versions(tenant_id, clean_pid)
                raw_repos = (
                    await rt.core.project_config.list_repos(tenant_id, clean_pid)
                    if can_view_repos
                    else []
                )
                scored_versions: list[tuple[int, int, dict[str, Any]]] = []
                for idx, item in enumerate(raw_versions):
                    if not isinstance(item, dict):
                        continue
                    vid = str(item.get("id") or "")
                    name = str(item.get("name") or "")
                    note = str(item.get("note") or "")
                    status = str(item.get("status") or "active")
                    if not has_query and status == "archived":
                        continue
                    score = _match_score(tokens, name, note, status, "version")
                    if score <= 0:
                        continue
                    scored_versions.append(
                        (
                            score,
                            idx,
                            {
                                "id": vid,
                                "name": name,
                                "note": note,
                                "status": status,
                            },
                        )
                    )
                versions_out = _rank_and_cap(scored_versions, cap=cap, has_query=has_query)

                scored_repos: list[tuple[int, int, dict[str, Any]]] = []
                for idx, item in enumerate(raw_repos):
                    if not isinstance(item, dict):
                        continue
                    rid = str(item.get("id") or "")
                    name = str(item.get("name") or "")
                    desc = str(item.get("description") or "")
                    sync_status = str(item.get("syncStatus") or "")
                    score = _match_score(tokens, name, desc, "repo git")
                    if score <= 0:
                        continue
                    scored_repos.append(
                        (
                            score,
                            idx,
                            {
                                "id": rid,
                                "name": name,
                                "syncStatus": sync_status,
                                "description": desc,
                            },
                        )
                    )
                repos_out = _rank_and_cap(scored_repos, cap=cap, has_query=has_query)

        return {
            "query": q.strip(),
            "projects": projects_out,
            "sessions": sessions_out,
            "models": models_out,
            "mcpServers": mcp_out,
            "skills": skills_out,
            "sops": sops_out,
            "nodes": nodes_out,
            "plugins": plugins_out,
            "versions": versions_out,
            "repos": repos_out,
        }

    return router
