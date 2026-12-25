"""执行节点只读发现工具（``wharttest__nodes_list``，同时服务对话与外部平台 MCP）。

设计边界（AGENTS.md §3.7 & §3.10）：
- 执行节点不绑定项目，可见性统一走 ``wharttest_services.item_scope.filter_visible_items``
  （公共节点 ∪ 当前用户自己的私有节点），不可见节点绝不返回；
- 权限与 ``GET /api/v1/nodes`` 对齐（调用方须拥有 ``node.view / node.create / node.edit /
  node.delete / node.exec`` 任一权限点）；
- 仅返回公开档案字段（``nodeId`` / ``name`` / ``status`` / ``osName`` / ``arch`` / ``scope`` /
  ``capabilities``），严禁返回任何节点密钥、令牌或内部凭据；
- 注册在独立切片 ``("builtin_nodes", "")``，不受插件生命周期重载与领域工具重建波及。
"""

from __future__ import annotations

import inspect
import threading
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from pydantic import BaseModel, Field
from wharttest_contracts import ServiceError

from .tools import PLATFORM_TOOL_REGISTRY, ToolDefinition, define_tool

NODES_LIST_TOOL_NAME = "wharttest__nodes_list"
NODE_DISCOVERY_TOOL_NAMES: frozenset[str] = frozenset({NODES_LIST_TOOL_NAME})

_REGISTRATION_SOURCE = "builtin_nodes"
_REGISTRATION_OWNER = ""
_LOCK = threading.Lock()

ListNodesProvider = Callable[[], Awaitable[list[dict[str, Any]]] | list[dict[str, Any]]]

NODE_DISCOVERY_TOOL_SPECS: tuple[dict[str, Any], ...] = (
    {
        "name": NODES_LIST_TOOL_NAME,
        "mode": "读",
        "approval": "never",
        "category": "执行节点",
        "risk": "低风险",
        "scope": "nodes",
        "projectMcpGovernable": False,
        "description": (
            "只读查询当前账号可见的执行节点列表（公共节点 + 本人私有节点），返回 nodeId、名称、"
            "在线状态（online/offline）、操作系统、架构、范围与支持能力（如 http/shell/fs）。"
            "在接口测试经节点发包（run_cases 传 nodeId）或 UI 自动化指定节点（ui_case_generate / "
            "ui_run_start / ui_browser_open 等）前先调用本工具获取真实在线 nodeId，禁止编造。"
        ),
    },
)


class NodesListInput(BaseModel):
    """查询当前账号可见的执行节点列表。"""

    status: Literal["all", "online", "offline"] = Field(
        default="all",
        description="可选：按在线状态筛选（all=全部、online=仅在线、offline=仅离线），默认 all。",
    )
    keyword: str | None = Field(
        default=None,
        max_length=100,
        description="可选：按节点名称或 nodeId 关键字筛选。",
    )


def _sanitize_node_item(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    node_id = str(raw.get("nodeId") or raw.get("id") or "").strip()
    if not node_id:
        return None
    status = str(raw.get("status") or "offline").strip().lower() or "offline"
    raw_caps = raw.get("capabilities")
    caps = (
        [str(c).strip() for c in raw_caps if str(c).strip()][:16]
        if isinstance(raw_caps, (list, tuple))
        else []
    )
    return {
        "nodeId": node_id,
        "name": str(raw.get("name") or node_id).strip()[:120],
        "status": status,
        "osName": str(raw.get("osName") or "").strip()[:40],
        "arch": str(raw.get("arch") or "").strip()[:32],
        "scope": str(raw.get("scope") or "public").strip()[:16],
        "capabilities": caps,
    }


def build_node_discovery_tools(
    *,
    list_nodes: ListNodesProvider,
) -> list[ToolDefinition]:
    """Construct ``wharttest__nodes_list`` bound to a server-injected node provider."""

    async def _list_nodes(payload: NodesListInput) -> dict[str, Any]:
        try:
            raw_items = list_nodes()
            if inspect.isawaitable(raw_items):
                raw_items = await raw_items
        except ServiceError as exc:
            return {"ok": False, "code": exc.code, "message": exc.message}
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "code": "nodes_list_failed",
                "message": f"查询执行节点列表失败：{exc}",
            }

        kw = str(payload.keyword or "").strip().lower()
        status_filter = str(payload.status or "all").strip().lower()
        items: list[dict[str, Any]] = []
        for entry in raw_items if isinstance(raw_items, list) else []:
            item = _sanitize_node_item(entry)
            if item is None:
                continue
            if status_filter in ("online", "offline") and item["status"] != status_filter:
                continue
            if kw and kw not in item["name"].lower() and kw not in item["nodeId"].lower():
                continue
            items.append(item)

        # 在线节点排在前面，同状态按名称与 nodeId 稳定排序
        items.sort(key=lambda r: (0 if r["status"] == "online" else 1, r["name"].lower(), r["nodeId"]))
        online_ids = [r["nodeId"] for r in items if r["status"] == "online"]
        return {
            "ok": True,
            "total": len(items),
            "onlineCount": len(online_ids),
            "onlineNodeIds": online_ids,
            "items": items,
            "message": (
                f"共找到 {len(items)} 个可见执行节点，其中 {len(online_ids)} 个在线。"
                if items
                else "当前没有可见的执行节点（请确认已在本地启动 wharttest-node 并连接平台）。"
            ),
        }

    return [
        define_tool(
            domain="nodes",
            action="list",
            description=(
                "只读查询当前账号可见的执行节点列表（公共节点 + 本人私有节点），返回 nodeId、名称、"
                "在线状态（online/offline）、操作系统、架构、范围与支持能力（如 http/shell/fs）。"
                "在接口测试经节点发包（run_cases 传 nodeId）或 UI 自动化指定节点（ui_case_generate / "
                "ui_run_start / ui_browser_open 等）前先调用本工具获取真实在线 nodeId，禁止编造。"
            ),
            input_model=NodesListInput,
            handler=_list_nodes,
            approval="never",
            mode="读",
            is_concurrency_safe=True,
        )
    ]


def ensure_node_discovery_tools_registered(*, list_nodes: ListNodesProvider) -> list[str]:
    """Build and (re)register ``wharttest__nodes_list`` with server-injected provider. Idempotent."""
    tools = build_node_discovery_tools(list_nodes=list_nodes)
    registered: list[str] = []
    with _LOCK:
        PLATFORM_TOOL_REGISTRY.remove_all_for_owner(_REGISTRATION_SOURCE, _REGISTRATION_OWNER)
        for tool in tools:
            PLATFORM_TOOL_REGISTRY.push_owned(
                _REGISTRATION_SOURCE,
                _REGISTRATION_OWNER,
                f"nodes:{tool.name}",
                tool,
            )
            registered.append(tool.name)
    return registered


def unregister_node_discovery_tools() -> list[str]:
    """移除执行节点发现工具（供运行时停止 / 测试隔离使用）。"""
    with _LOCK:
        return PLATFORM_TOOL_REGISTRY.remove_all_for_owner(_REGISTRATION_SOURCE, _REGISTRATION_OWNER)
