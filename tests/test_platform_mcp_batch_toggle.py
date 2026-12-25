from __future__ import annotations

import pytest
from wharttest_contracts import ServiceError
from wharttest_services.ai_gateway.platform_mcp_approvals import AiGatewayPlatformMcpApprovalsMixin


class _FakePlatformMcp(AiGatewayPlatformMcpApprovalsMixin):
    def __init__(self) -> None:
        self._platform_mcp = {
            "enabled": True,
            "endpoint": "http://demo.local/mcp",
            "transport": "streamable-http",
            "authType": "OAuth 2.1 / Bearer Token",
            "rateLimitPerMin": 60,
            "scope": "当前工作区",
        }
        self._platform_tool_exposure: dict[str, bool] = {}
        self._platform_mcp_user_tokens: dict[str, str] = {}

    @staticmethod
    def _registered_platform_tools() -> list[dict[str, object]]:
        return [
            {"name": "wharttest__api_testing_generate", "mcpName": "wharttest__api_testing_generate", "mode": "写", "approval": "always", "description": "", "inputSchema": {}, "exposed": True},
            {"name": "wharttest__api_testing_job_get", "mcpName": "wharttest__api_testing_job_get", "mode": "读", "approval": "never", "description": "", "inputSchema": {}, "exposed": True},
            {"name": "wharttest__requirement_view", "mcpName": "wharttest__requirement_view", "mode": "读", "approval": "never", "description": "", "inputSchema": {}, "exposed": True},
        ]


def test_toggle_platform_mcp_tools_batches_and_validates_atomically() -> None:
    gateway = _FakePlatformMcp()
    result = gateway.toggle_platform_mcp_tools(
        ["wharttest__api_testing_generate", "wharttest__api_testing_job_get"], False
    )
    by_name = {tool["name"]: tool for tool in result["tools"]}
    assert by_name["wharttest__api_testing_generate"]["exposed"] is False
    assert by_name["wharttest__api_testing_job_get"]["exposed"] is False
    assert by_name["wharttest__requirement_view"]["exposed"] is True
    assert result["exposedCount"] == 1

    with pytest.raises(ServiceError) as excinfo:
        gateway.toggle_platform_mcp_tools(
            ["wharttest__requirement_view", "wharttest__missing"], False
        )
    assert excinfo.value.code == "mcp_tool_not_found"
    # 整批校验失败时，前面合法的工具也不能被部分关闭。
    assert gateway.get_platform_mcp()["tools"][2]["exposed"] is True

    with pytest.raises(ServiceError) as empty:
        gateway.toggle_platform_mcp_tools([], False)
    assert empty.value.code == "mcp_tool_names_required"

    enabled = gateway.toggle_platform_mcp_tools(["wharttest__api_testing_job_get"], True)
    assert enabled["exposedCount"] == 2
