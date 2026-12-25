from __future__ import annotations

from typing import Any

from wharttest_services.ai_gateway.platform_mcp_approvals import AiGatewayPlatformMcpApprovalsMixin
from wharttest_services.identity import (
    RequestIdentityContext,
    bind_request_context,
    reset_request_context,
)


class _FakeGateway(AiGatewayPlatformMcpApprovalsMixin):
    def __init__(self) -> None:
        self._tool_approval_config: dict[str, Any] = {
            "defaultPolicy": "写操作需审批",
            "scope": "当前工作区",
            "notification": "站内 + 邮件",
            "timeoutMinutes": 30,
"aiJudgeEnabled": True,
            "rules": [],
        }
        self._tool_approval_configs: dict[str, dict[str, Any]] = {}
        self._tool_last_called: dict[str, str] = {}
        self._tool_call_counts: dict[str, int] = {}


def test_tool_approval_rules_are_isolated_per_user() -> None:
    gateway = _FakeGateway()
    gateway.update_tool_approval_rules(
        {
            "defaultPolicy": "全部需审批",
            "rules": [{"tool": "wharttest__api_testing_generate", "policy": "禁止"}],
        },
        user_id="u-a",
    )
    a = gateway.get_tool_approval_rules(user_id="u-a")
    b = gateway.get_tool_approval_rules(user_id="u-b")
    assert a["defaultPolicy"] == "全部需审批"
    assert a["rules"][0]["tool"] == "wharttest__api_testing_generate"
    assert a["rules"][0]["policy"] == "禁止"
    assert b["defaultPolicy"] == "写操作需审批"
    assert b["rules"] == []

    gateway.update_tool_approval_rules({"defaultPolicy": "全部自动通过"}, user_id="u-b")
    assert gateway.get_tool_approval_rules(user_id="u-a")["defaultPolicy"] == "全部需审批"
    assert gateway.get_tool_approval_rules(user_id="u-b")["defaultPolicy"] == "全部自动通过"
    # 未指定用户且无请求上下文时仍使用平台默认模板，不污染默认配置。
    assert gateway.get_tool_approval_rules()["defaultPolicy"] == "写操作需审批"


def test_tool_approval_rules_resolve_request_user_context() -> None:
    gateway = _FakeGateway()
    gateway.update_tool_approval_rules({"defaultPolicy": "全部自动通过"}, user_id="u-context")
    ctx = RequestIdentityContext(
        user_id="u-context",
        tenant_id="t-1",
        role="admin",
        display_name="Context User",
        email="ctx@example.com",
    )
    token = bind_request_context(ctx)
    try:
        assert gateway.get_tool_approval_rules()["defaultPolicy"] == "全部自动通过"
        assert gateway.tool_approval_config_for()["defaultPolicy"] == "全部自动通过"
    finally:
        reset_request_context(token)
