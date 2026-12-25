"""WHTEST-1469：审批放行后的策略复核不得拦下跨项目发现工具。

现象：平台层对话调用 ``wharttest__list_accessible_projects``（网关工具审批 = 需审批），
人工点「允许执行」后报 403 ``tool_not_allowed_in_project``「已被当前可访问项目策略禁用」，
并连带触发项目策略禁用提示。

根因：该工具按设计**不受项目策略治理**——``projectMcpGovernable=False``（项目策略页不提供它的
开关，``list_builtin_tool_metadata(project_mcp_only=True)`` 会把它排除），装配时在
``build_agent_toolkit`` 里也无条件挂载（它是「查询各项目分别授权了什么」的引导工具）。但审批
放行后的 ``_validate_resume_policy`` 复核漏了这条例外，仍按「任一可见项目策略允许」判定：
用户所有可见项目都把它挡在白名单外时，审批一放行就被 403，自相矛盾。

修复：发现工具在策略复核处直接放行（网关级工具审批的 需审批/禁止 仍在上游把关）；
治理内的内置工具照旧 fail-closed。
"""

from __future__ import annotations

import pytest
from wharttest_ai.project_tool_scope import (
    ACCESSIBLE_PROJECTS_TOOL_NAME,
    is_builtin_platform_tool_allowed_in_scopes,
    normalize_chat_tool_scopes,
)
from wharttest_contracts import ServiceError
from wharttest_services.chat.approvals import ChatApprovalsMixin

_BLOCKING_MCP_POLICY = {"mode": "custom", "platformToolMode": "none"}


def _scopes() -> dict:
    return {
        "tenantId": "t-1",
        "userId": "u-1",
        "currentProjectId": "",
        "projects": [
            {"id": "p-1", "name": "受限项目", "policy": {"mcp": dict(_BLOCKING_MCP_POLICY)}},
        ],
    }


class _FakeAgSession:
    def __init__(self, tool_name: str) -> None:
        self._tool_name = tool_name

    def get_pending_approval_tool_info(self, request_id: str) -> dict:
        return {"toolName": self._tool_name, "source": "", "mode": "读", "arguments": {}}


def _validate(tool_name: str) -> None:
    ChatApprovalsMixin()._validate_resume_policy(
        _FakeAgSession(tool_name),
        {"toolCalls": []},
        "apr-1",
        None,
        project_tool_scopes=_scopes(),
    )


def test_discovery_tool_passes_policy_recheck_after_approval() -> None:
    """所有可见项目的策略都禁用该工具时，审批放行后的复核仍放行发现工具（修复前 403）。"""
    scopes = normalize_chat_tool_scopes(_scopes())
    assert scopes is not None
    # 前置：这套 scopes 里发现工具确实不被任何项目策略允许（修复前正是在这里被拦）。
    assert not is_builtin_platform_tool_allowed_in_scopes(ACCESSIBLE_PROJECTS_TOOL_NAME, scopes)
    _validate(ACCESSIBLE_PROJECTS_TOOL_NAME)


def test_governed_builtin_tool_stays_fail_closed() -> None:
    """复核豁免只给发现工具：治理内的内置工具照旧按项目策略拒绝（权限不降级）。"""
    with pytest.raises(ServiceError) as err:
        _validate("wharttest__quickchat_get_config")
    assert err.value.code == "tool_not_allowed_in_project"
