#!/usr/bin/env python3
"""平台 MCP 对外通道写工具审批强制的回归（WHTEST-1309）。

缺陷：tools/list 对外暴露了平台写工具，但 tools/call 侧只在「全部需审批 / 高危 approval=always」
时拦截；默认策略「写操作需审批（/ 只读自动通过）」下，approval='never' 的写工具在外部 MCP 通道
被静默放行执行——外部通道没有交互式审批入口，写操作必须 fail-closed。
修复口径：默认策略要求写审批时，未配置「自动通过」工具级规则的写工具一律拒绝；
显式规则与「全部自动通过」默认策略仍可放行（管理员显式选择的结果）。
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel
from wharttest_server import PlatformRuntime, create_app


class _Payload(BaseModel):
    value: str = "x"


@pytest.mark.asyncio
async def test_external_channel_denies_write_tools_under_write_ask_default() -> None:
    """默认「写操作需审批」：外部通道调用读工具放行、写工具被拒；显式自动通过规则可放行。"""
    from wharttest_ai import PLATFORM_TOOL_REGISTRY, define_tool, register_platform_tool

    rt = PlatformRuntime()
    app = create_app(rt)

    register_platform_tool(
        define_tool(
            domain="demo1309",
            action="read_info",
            description="只读查询工具",
            input_model=_Payload,
            handler=lambda payload: {"read": payload.value},
            approval="never",
            mode="读",
        )
    )
    executed: list[str] = []

    def _write_handler(payload: Any) -> dict[str, Any]:
        executed.append(payload.value)
        return {"written": payload.value}

    register_platform_tool(
        define_tool(
            domain="demo1309",
            action="mutate_info",
            description="写入变更工具",
            input_model=_Payload,
            handler=_write_handler,
            approval="never",
            mode="写",
        )
    )

    write_tool = "wharttest__demo1309_mutate_info"
    read_tool = "wharttest__demo1309_read_info"

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            regen = await client.post("/api/v1/ai/mcp/platform/regenerate-token")
            assert regen.status_code == 200, regen.text
            token = regen.json()["rawToken"]
            headers = {"Authorization": f"Bearer {token}"}

            async def call_tool(name: str) -> dict[str, Any]:
                resp = await client.post(
                    "/mcp",
                    headers=headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": 42,
                        "method": "tools/call",
                        "params": {"name": name, "arguments": {"value": "v1"}},
                    },
                )
                assert resp.status_code == 200, resp.text
                return resp.json()

            # 默认策略（写操作需审批）：读工具照常执行，写工具被 fail-closed 拒绝。
            read_result = await call_tool(read_tool)
            assert read_result["result"]["isError"] is False

            write_result = await call_tool(write_tool)
            assert write_result["result"]["isError"] is True
            assert "写操作" in write_result["result"]["content"][0]["text"]
            assert executed == []

            # 「只读自动通过」默认策略同样拦截写工具（旧实现只认「写操作需审批」）。
            await client.put(
                "/api/v1/ai/tool-approval-rules",
                json={"defaultPolicy": "只读自动通过", "rules": []},
            )
            write_result = await call_tool(write_tool)
            assert write_result["result"]["isError"] is True
            assert executed == []

            # 「自动审批」默认策略在外部 MCP 通道同样 fail-closed 拦截写工具（无交互式/自动审批入口）。
            await client.put(
                "/api/v1/ai/tool-approval-rules",
                json={"defaultPolicy": "自动审批", "rules": []},
            )
            write_result = await call_tool(write_tool)
            assert write_result["result"]["isError"] is True
            assert executed == []

            # 显式「自动通过」工具级规则是管理员的选择：放行执行。
            await client.put(
                "/api/v1/ai/tool-approval-rules",
                json={
                    "defaultPolicy": "写操作需审批",
                    "rules": [{"tool": write_tool, "policy": "自动通过"}],
                },
            )
            write_result = await call_tool(write_tool)
            assert write_result["result"]["isError"] is False
            assert executed == ["v1"]

            # 「全部自动通过」默认策略：未配置规则的写工具同样放行（最宽松档语义不变）。
            await client.put(
                "/api/v1/ai/tool-approval-rules",
                json={"defaultPolicy": "全部自动通过", "rules": []},
            )
            write_result = await call_tool(write_tool)
            assert write_result["result"]["isError"] is False
            assert executed == ["v1", "v1"]
    finally:
        PLATFORM_TOOL_REGISTRY.clear()


@pytest.mark.asyncio
async def test_external_channel_write_deny_message_is_static_and_fails_closed() -> None:
    """拒绝文案静态可读、且执行器未被触达（fail-closed，不带副作用）。"""
    from wharttest_ai import PLATFORM_TOOL_REGISTRY, define_tool, register_platform_tool

    rt = PlatformRuntime()
    app = create_app(rt)
    calls: list[str] = []

    def _handler(payload: Any) -> dict[str, Any]:
        calls.append(payload.value)
        return {"ok": True}

    register_platform_tool(
        define_tool(
            domain="demo1309b",
            action="wipe",
            description="高危写工具",
            input_model=_Payload,
            handler=_handler,
            approval="never",
            mode="写",
        )
    )
    tool_name = "wharttest__demo1309b_wipe"
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            token = (await client.post("/api/v1/ai/mcp/platform/regenerate-token")).json()["rawToken"]
            resp = await client.post(
                "/mcp",
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": {"value": "boom"}},
                },
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["result"]["isError"] is True
            assert "外部 MCP 通道" in body["result"]["content"][0]["text"]
            assert calls == []
    finally:
        PLATFORM_TOOL_REGISTRY.clear()
