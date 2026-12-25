"""领域插件 AI 工具的平台级注册（UI 自动化 / 需求管理域）。

服务端在运行时装配完成后调用 ``ensure_domain_plugin_tools_registered``：把两个域的工具定义
一次性注册进平台 MCP 工具注册表（PLATFORM_TOOL_REGISTRY）， thereby 同时打通三条使用链路——

1. 主会话 / 快捷对话：``build_agent_toolkit`` 每轮从工具总线装配（统一工具审批、项目 MCP
   白名单、曝光开关都照走）；
2. 平台 MCP（/api/v1/mcp）：``platform_tools()`` / ``get_platform_tool`` 实时读同一注册表；
3. 审批清单：specs 经 ``list_builtin_tool_metadata`` 进入 ``get_tool_approval_rules().builtinTools``。

注册使用独立的 `"builtin"` source 切片 + 空归属（owner=""）：``reconcile_platform_tools``
只清扫 `"direct"` / `"manifest_ai"` 两个切片，所以插件停用 / 卸载不会误删这批内置工具；
空归属让 ``get_platform_tool_owner`` 回空串——跨项目作用域、概览聚合与审批 pinning
都把它们按「内置工具」口径处理（绝不把 owner 当插件 id 去查插件注册表）。
重复调用（reload / 测试重复建运行时）以最新 providers 重建覆盖（push_owned 后注册者生效）。
"""

from __future__ import annotations

import threading

from .api_testing_tools import build_api_testing_tools
from .domain_plugin_common import (
    DomainDeps,
    ListProjectFiles,
    OneShotFactory,
    PluginActionInvoker,
    ProjectContextResolver,
    ReadProjectFile,
    ResolveExecutionNode,
    ResolveOutputCharBudget,
    ResolveProjectEnvironment,
)
from .requirement_tools import build_requirement_tools
from .test_case_tools import build_test_case_tools
from .tools import PLATFORM_TOOL_REGISTRY
from .traceability_tools import build_traceability_tools
from .ui_automation_tools import build_ui_automation_tools
from .ui_browser_tools import build_ui_browser_tools

# 独立 source 切片：reconcile_platform_tools 只清 direct / manifest_ai，内置域工具不受插件生命周期影响。
# owner 恒为空串：平台语义里「内置工具无归属插件」（get_platform_tool_owner 返回空串），
# 概览聚合 / 项目插件策略 / 审批 pinning 都据此把它们按内置口径处理，绝不查插件注册表。
DOMAIN_TOOL_REGISTRY_SOURCE = "builtin"
DOMAIN_TOOL_REGISTRY_OWNER = ""

_LOCK = threading.Lock()


def ensure_domain_plugin_tools_registered(
    *,
    invoke_plugin_action: PluginActionInvoker,
    one_shot_factory: OneShotFactory,
    resolve_project_context: ProjectContextResolver,
    default_project_version: object | None = None,
    notify_plugin_action: object | None = None,
    current_user_id: object | None = None,
    fetch_project_changeset: object | None = None,
    fetch_project_change_doc: object | None = None,
    generate_project_change_doc: object | None = None,
    fetch_commit_changes: object | None = None,
    list_project_versions: object | None = None,
    resolve_output_char_budget: ResolveOutputCharBudget | None = None,
    node_gateway: object | None = None,
    resolve_execution_node: ResolveExecutionNode | None = None,
    resolve_project_environment: ResolveProjectEnvironment | None = None,
    list_project_files: ListProjectFiles | None = None,
    read_project_file: ReadProjectFile | None = None,
) -> list[str]:
    """Build and (re)register the domain plugin tools with server-injected providers. Idempotent."""

    deps = DomainDeps(
        resolve_project_context=resolve_project_context,
        invoke_plugin_action=invoke_plugin_action,
        one_shot_factory=one_shot_factory,
        notify_plugin_action=notify_plugin_action,
        current_user_id=current_user_id,
        fetch_project_changeset=fetch_project_changeset,  # type: ignore[arg-type]
        fetch_project_change_doc=fetch_project_change_doc,  # type: ignore[arg-type]
        generate_project_change_doc=generate_project_change_doc,  # type: ignore[arg-type]
        fetch_commit_changes=fetch_commit_changes,  # type: ignore[arg-type]
        list_project_versions=list_project_versions,  # type: ignore[arg-type]
        resolve_output_char_budget=resolve_output_char_budget,
        node_gateway=node_gateway,
        resolve_execution_node=resolve_execution_node,
        resolve_project_environment=resolve_project_environment,
        list_project_files=list_project_files,
        read_project_file=read_project_file,
    )
    tools = [
        *build_ui_automation_tools(deps=deps, default_project_version=default_project_version),
        *build_ui_browser_tools(deps=deps, default_project_version=default_project_version),
        *build_requirement_tools(deps=deps, default_project_version=default_project_version),
        *build_test_case_tools(deps=deps, default_project_version=default_project_version),
        *build_api_testing_tools(deps=deps, default_project_version=default_project_version),
        *build_traceability_tools(deps=deps, default_project_version=default_project_version),
    ]
    registered: list[str] = []
    with _LOCK:
        PLATFORM_TOOL_REGISTRY.remove_all_for_owner(DOMAIN_TOOL_REGISTRY_SOURCE, DOMAIN_TOOL_REGISTRY_OWNER)
        for tool in tools:
            PLATFORM_TOOL_REGISTRY.push_owned(
                DOMAIN_TOOL_REGISTRY_SOURCE,
                DOMAIN_TOOL_REGISTRY_OWNER,
                f"domain:{tool.name}",
                tool,
            )
            registered.append(tool.name)
    return registered


def unregister_domain_plugin_tools() -> list[str]:
    """移除全部领域插件内置工具（供运行时停止 / 测试隔离使用）。"""
    with _LOCK:
        return PLATFORM_TOOL_REGISTRY.remove_all_for_owner(
            DOMAIN_TOOL_REGISTRY_SOURCE, DOMAIN_TOOL_REGISTRY_OWNER
        )
