"""跨项目的项目上下文工具（列出项目 / 切换当前工作区，平台 MCP 通道专用）。

外部 MCP 客户端（Claude Desktop / Cursor 等）的每次 ``tools/call`` 都是无状态请求：领域
工具不传 ``projectId`` 时按「会话钉住 > 服务端当前有效项目」解析（服务端
``_resolve_domain_project_context``），外部通道没有会话钉住，全部落在「当前用户的服务端
当前项目指针」上。此前该指针只能进 Web UI 切换，外部客户端既看不到可访问哪些项目、也
无法切换工作区（WHTEST-2425）。这里补两个只作用于调用者本人上下文的导航工具：

- ``wharttest__projects_list``：列出当前账号可见的项目（含已归档，带状态）并标出当前工作区
  ——即后续不显式传 ``projectId`` 的工具调用实际会作用的项目；
- ``wharttest__projects_switch``：把当前工作区切到指定项目（按当前账号可见性校验，已归档
  项目不可切换；服务端 ``identity.select_project`` 同一口径）。

两个工具都只改 / 读调用者自己的导航指针，不读写任何业务数据；权限与服务端路由对齐
（注入方核验 ``project.view``）。聊天装配不挂载这批工具（``EXTERNAL_MCP_ONLY_TOOL_NAMES``）：
项目级会话已有信息更全的 ``wharttest__list_accessible_projects`` 发现工具，且会话钉住项目
（t-1011）优先于服务端指针——在钉住会话里切换指针对后续工具调用不生效，只会造成误导。

注册在独立的 ``("builtin_core", "")`` 切片：``ensure_domain_plugin_tools_registered`` 的重建
只清 ``("builtin", "")``，``reconcile_platform_tools`` 只清 ``direct`` / ``manifest_ai``，插件
生命周期与领域工具重建都不会动这批工具；owner 恒为空串 = 「内置工具无归属插件」
（``is_plugin_owned_tool`` / 概览聚合 / 项目插件策略都按内置口径处理，绝不查插件注册表）。
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, Field
from wharttest_contracts import ServiceError

from .tools import PLATFORM_TOOL_REGISTRY, ToolDefinition, define_tool

PROJECTS_LIST_TOOL_NAME = "wharttest__projects_list"
PROJECTS_SWITCH_TOOL_NAME = "wharttest__projects_switch"

PROJECT_CONTEXT_TOOL_NAMES: frozenset[str] = frozenset(
    {PROJECTS_LIST_TOOL_NAME, PROJECTS_SWITCH_TOOL_NAME}
)

# 只由平台 MCP 通道挂载的工具名集合：聊天装配（build_agent_toolkit 带 project_tool_scopes）
# 按此跳过，见模块 docstring。
EXTERNAL_MCP_ONLY_TOOL_NAMES = PROJECT_CONTEXT_TOOL_NAMES

_REGISTRATION_SOURCE = "builtin_core"
_REGISTRATION_OWNER = ""

_LOCK = threading.Lock()

_DESC_MAX_CHARS = 200

# 服务端注入的三类依赖（全部在调用时按当前请求身份解析，注册期只闭包绑定）：
ListProjectsProvider = Callable[[], "list[Any]"]
EffectiveProjectIdProvider = Callable[[], str]
SwitchProjectProvider = Callable[[str], Any]


class ProjectsListInput(BaseModel):
    """列出当前账号可访问的项目。"""

    keyword: str | None = Field(
        default=None,
        description="可选：按项目名称或简介关键字筛选。",
    )


class ProjectsSwitchInput(BaseModel):
    """切换当前工作区到指定项目。"""

    projectId: str = Field(
        ...,
        description="目标项目 ID；不确定时先调用 wharttest__projects_list 查询。",
    )


PROJECT_CONTEXT_TOOL_SPECS: tuple[dict[str, Any], ...] = (
    {
        "name": PROJECTS_LIST_TOOL_NAME,
        "mode": "读",
        "approval": "never",
        "category": "项目管理",
        "risk": "低风险",
        "scope": "project_context",
        "projectMcpGovernable": False,
        "description": "列出当前账号可访问的项目（含已归档，带状态）并标出当前工作区。",
    },
    {
        "name": PROJECTS_SWITCH_TOOL_NAME,
        "mode": "写",
        "approval": "never",
        "category": "项目管理",
        "risk": "低风险",
        "scope": "project_context",
        "projectMcpGovernable": False,
        "description": "切换当前账号的工作区到指定项目（已归档项目不可切换），只改导航指针、不读写业务数据。",
    },
)


def _truncate_desc(raw: Any) -> str:
    text = str(raw or "").strip()
    if len(text) <= _DESC_MAX_CHARS:
        return text
    return text[:_DESC_MAX_CHARS].rstrip() + "…"


def build_project_context_tools(
    *,
    list_projects: ListProjectsProvider,
    effective_project_id: EffectiveProjectIdProvider,
    switch_project: SwitchProjectProvider,
) -> list[ToolDefinition]:
    """Build the two project-context navigation tools bound to server-injected providers."""

    def _list_projects(payload: ProjectsListInput) -> dict[str, Any]:
        try:
            projects = list(list_projects() or [])
        except ServiceError as exc:
            return {"ok": False, "code": exc.code or "projects_list_failed", "message": exc.message}
        current_pid = str(effective_project_id() or "").strip()
        records: list[dict[str, Any]] = []
        for proj in projects:
            pid = str(getattr(proj, "id", "") or "").strip()
            if not pid:
                continue
            records.append(
                {
                    "projectId": pid,
                    "name": str(getattr(proj, "name", "") or "").strip() or pid,
                    "description": _truncate_desc(getattr(proj, "description", "")),
                    "status": str(getattr(proj, "status", "") or "active"),
                    "isCurrent": bool(current_pid and pid == current_pid),
                }
            )
        kw = str(payload.keyword or "").strip().lower()
        if kw:
            records = [
                r
                for r in records
                if kw in r["name"].lower() or kw in r["description"].lower() or kw in r["projectId"].lower()
            ]
        current_name = next(
            (r["name"] for r in records if r.get("isCurrent")),
            "",
        )
        out: dict[str, Any] = {
            "ok": True,
            "total": len(records),
            "currentProjectId": current_pid or None,
            "currentProjectName": current_name or None,
            "projects": records,
        }
        if not records:
            out["message"] = "当前账号没有可访问的项目。"
        return out

    def _switch_project(payload: ProjectsSwitchInput) -> dict[str, Any]:
        pid = str(payload.projectId or "").strip()
        if not pid:
            return {
                "ok": False,
                "code": "invalid_input",
                "message": "缺少目标项目 ID：请先调用 wharttest__projects_list 查询。",
            }
        try:
            proj = switch_project(pid)
        except ServiceError as exc:
            if exc.code == "project_not_found":
                # 与服务端项目解析同口径：不存在 / 不可见 / 跨租户一律同一文案，不泄露存在性。
                return {
                    "ok": False,
                    "code": "project_not_found",
                    "message": "项目不存在或当前账号无权访问，已拒绝切换。",
                }
            return {"ok": False, "code": exc.code or "project_switch_failed", "message": exc.message}
        name = str(getattr(proj, "name", "") or "").strip() or pid
        return {
            "ok": True,
            "currentProjectId": pid,
            "currentProjectName": name,
            "message": f"当前 MCP 会话工作区已切换到「{name}」（独立于 Web 页面当前项目），后续不显式传 projectId 的工具调用将作用于该项目。",
        }

    return [
        define_tool(
            domain="projects",
            action="list",
            description=(
                "列出当前账号可访问的项目（含已归档，带状态）并标出当前 MCP 会话的工作区——后续不显式传 "
                "projectId 的工具调用都作用于该工作区（经 wharttest__projects_switch 绑定后独立于 Web 页面"
                "当前项目，互不覆盖）。操作其它项目时，也可在各工具参数里显式传 projectId。"
            ),
            input_model=ProjectsListInput,
            handler=_list_projects,
            approval="never",
            mode="读",
            is_concurrency_safe=True,
        ),
        define_tool(
            domain="projects",
            action="switch",
            description=(
                "切换当前 MCP 会话的工作区到指定项目（独立于 Web 页面当前项目，互不覆盖）："
                "只改本 MCP 会话（按 Mcp-Session-Id 隔离；未携带时按账号的 MCP 缺省指针）的项目绑定，"
                "不读写任何业务数据、也不改动 Web UI 的当前项目；切换后不显式传 projectId 的工具调用"
                "将作用于新项目。项目按当前账号可见性校验（不可见一律拒绝，不泄露存在性），已归档项目"
                "不可切换。不确定 projectId 时先调用 wharttest__projects_list。"
            ),
            input_model=ProjectsSwitchInput,
            handler=_switch_project,
            approval="never",
            mode="写",
        ),
    ]


def ensure_project_context_tools_registered(
    *,
    list_projects: ListProjectsProvider,
    effective_project_id: EffectiveProjectIdProvider,
    switch_project: SwitchProjectProvider,
) -> list[str]:
    """Build and (re)register the project-context tools with server-injected providers. Idempotent."""
    tools = build_project_context_tools(
        list_projects=list_projects,
        effective_project_id=effective_project_id,
        switch_project=switch_project,
    )
    registered: list[str] = []
    with _LOCK:
        PLATFORM_TOOL_REGISTRY.remove_all_for_owner(_REGISTRATION_SOURCE, _REGISTRATION_OWNER)
        for tool in tools:
            PLATFORM_TOOL_REGISTRY.push_owned(
                _REGISTRATION_SOURCE,
                _REGISTRATION_OWNER,
                f"core:{tool.name}",
                tool,
            )
            registered.append(tool.name)
    return registered


def unregister_project_context_tools() -> list[str]:
    """移除全部项目上下文工具（供运行时停止 / 测试隔离使用）。"""
    return PLATFORM_TOOL_REGISTRY.remove_all_for_owner(_REGISTRATION_SOURCE, _REGISTRATION_OWNER)
