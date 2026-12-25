from __future__ import annotations

import logging
from typing import Any

import pytest
from pydantic import BaseModel
from wharttest_ai import PLATFORM_TOOL_REGISTRY
from wharttest_ai.tools import (
    ToolDefinition,
    bind_platform_tool_contributions,
    define_tool,
    reconcile_platform_tools,
    register_platform_tool,
)
from wharttest_kernel import Host, KernelError, PluginContext


class PingInput(BaseModel):
    msg: str = "hi"


def make_tool(domain: str = "demo", action: str = "ping") -> ToolDefinition:
    """构造一个占位平台 MCP 工具（handler 不参与注册表断言）。"""

    def handler(payload: PingInput) -> str:
        return payload.msg

    return define_tool(
        domain=domain,
        action=action,
        description=f"{domain} tool",
        input_model=PingInput,
        handler=handler,
    )


@pytest.fixture(autouse=True)
def _clean_registry() -> Any:
    PLATFORM_TOOL_REGISTRY.clear()
    yield
    PLATFORM_TOOL_REGISTRY.clear()


async def test_sink_bound_before_contribution_registers_and_dispose_unregisters() -> None:
    host = Host({})
    ctx = PluginContext(host, "com.acme.alpha")
    bind_platform_tool_contributions(host)

    tool = make_tool("alpha")
    ctx.contribute("mcp.tool", tool, id="alpha.mcp.ping")
    assert PLATFORM_TOOL_REGISTRY.get(tool.name) is tool

    await ctx.dispose()
    assert PLATFORM_TOOL_REGISTRY.get(tool.name) is None
    assert host.contributions == []


async def test_binding_replays_existing_contributions() -> None:
    host = Host({})
    ctx = PluginContext(host, "com.acme.alpha")
    tool = make_tool("alpha")
    ctx.contribute("mcp.tool", tool, id="alpha.mcp.ping")
    assert PLATFORM_TOOL_REGISTRY.get(tool.name) is None

    bind_platform_tool_contributions(host)
    assert PLATFORM_TOOL_REGISTRY.get(tool.name) is tool

    await ctx.dispose()
    assert PLATFORM_TOOL_REGISTRY.get(tool.name) is None


async def test_duplicate_tool_name_later_wins_and_earlier_dispose_keeps_it() -> None:
    host = Host({})
    bind_platform_tool_contributions(host)
    alpha = PluginContext(host, "com.acme.alpha")
    beta = PluginContext(host, "com.acme.beta")

    first = make_tool("alpha")
    second = make_tool("alpha")
    assert first is not second
    assert first.name == second.name == "wharttest__alpha_ping"

    alpha.contribute("mcp.tool", first, id="alpha.mcp.ping")
    beta.contribute("mcp.tool", second, id="beta.mcp.ping")
    assert PLATFORM_TOOL_REGISTRY.get(second.name) is second

    await alpha.dispose()
    assert PLATFORM_TOOL_REGISTRY.get(second.name) is second, "先注册者 dispose 不得删掉后注册者的工具"

    await beta.dispose()
    assert PLATFORM_TOOL_REGISTRY.get(second.name) is None


async def test_duplicate_tool_name_emits_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    host = Host({})
    bind_platform_tool_contributions(host)
    alpha = PluginContext(host, "com.acme.alpha")
    beta = PluginContext(host, "com.acme.beta")

    first = make_tool("alpha")
    second = make_tool("alpha")
    with caplog.at_level(logging.WARNING, logger="wharttest_ai.tools"):
        alpha.contribute("mcp.tool", first, id="alpha.mcp.ping")
        beta.contribute("mcp.tool", second, id="beta.mcp.ping")

    messages = [record.getMessage() for record in caplog.records]
    assert any(first.name in message for message in messages), messages
    assert any("domain=alpha" in message for message in messages), messages
    assert any("覆盖" in message for message in messages), messages
    assert PLATFORM_TOOL_REGISTRY.get(second.name) is second


async def test_binding_is_idempotent() -> None:
    host = Host({})
    bind_platform_tool_contributions(host)
    bind_platform_tool_contributions(host)

    ctx = PluginContext(host, "com.acme.alpha")
    tool = make_tool("alpha")
    ctx.contribute("mcp.tool", tool, id="alpha.mcp.ping")
    assert PLATFORM_TOOL_REGISTRY.get(tool.name) is tool

    await ctx.dispose()
    assert PLATFORM_TOOL_REGISTRY.get(tool.name) is None


async def test_host_stop_broadcasts_removals() -> None:
    host = Host({})
    ctx = PluginContext(host, "com.acme.alpha")
    tool = make_tool("alpha")
    ctx.contribute("mcp.tool", tool, id="alpha.mcp.ping")
    bind_platform_tool_contributions(host)
    assert PLATFORM_TOOL_REGISTRY.get(tool.name) is tool

    # 模拟插件未走 dispose 就被 host 强制停机的兜底路径
    await host.stop()
    assert PLATFORM_TOOL_REGISTRY.get(tool.name) is None


async def test_duplicate_tool_name_restores_surviving_contributor_on_later_dispose() -> None:
    host = Host({})
    bind_platform_tool_contributions(host)
    alpha = PluginContext(host, "com.acme.alpha")
    beta = PluginContext(host, "com.acme.beta")

    first = make_tool("alpha")
    second = make_tool("alpha")
    alpha.contribute("mcp.tool", first, id="alpha.mcp.ping")
    beta.contribute("mcp.tool", second, id="beta.mcp.ping")
    assert PLATFORM_TOOL_REGISTRY.get(first.name) is second

    await beta.dispose()
    assert PLATFORM_TOOL_REGISTRY.get(first.name) is first, "后注册者卸载后应恢复前序存活贡献者的工具"

    await alpha.dispose()
    assert PLATFORM_TOOL_REGISTRY.get(first.name) is None


async def test_disposed_or_stopped_context_rejects_late_registrations() -> None:
    host = Host({})
    bind_platform_tool_contributions(host)
    ctx = PluginContext(host, "com.acme.late")
    await ctx.dispose()

    tool = make_tool("late")
    with pytest.raises(KernelError) as exc_info:
        ctx.contribute("mcp.tool", tool, id="late.mcp.ping")
    assert exc_info.value.code == "plugin_context_disposed"
    with pytest.raises(KernelError):
        ctx.provide("late.svc", object())
    with pytest.raises(KernelError):
        ctx.effect(lambda: None)
    with pytest.raises(KernelError):
        ctx.on("host.load", lambda _ev: None)
    with pytest.raises(RuntimeError):
        register_platform_tool(tool, ctx=ctx)

    assert host.contributions == []
    assert PLATFORM_TOOL_REGISTRY.get(tool.name) is None

    # Empty-owner direct tool cleanup via reconcile_platform_tools(drop_unowned=True)
    unowned = make_tool("stray")
    register_platform_tool(unowned)
    assert PLATFORM_TOOL_REGISTRY.get(unowned.name) is unowned
    reconcile_platform_tools(set(), drop_unowned=True)
    assert PLATFORM_TOOL_REGISTRY.get(unowned.name) is None


async def test_duplicate_bind_contribution_sink_does_not_replay_existing_items() -> None:
    host = Host({})
    ctx = PluginContext(host, "com.acme.replay")
    tool = make_tool("replay")
    ctx.contribute("mcp.tool", tool, id="replay.mcp.ping")

    seen_adds: list[str] = []

    def _on_add(item: Any) -> None:
        seen_adds.append(item.id)

    def _on_remove(_item: Any) -> None:
        return None

    host.bind_contribution_sink("mcp.tool", _on_add, _on_remove)
    host.bind_contribution_sink("mcp.tool", _on_add, _on_remove)
    assert seen_adds == ["replay.mcp.ping"], "重复绑定同一对回调不应重复回放存量贡献"
    await ctx.dispose()
