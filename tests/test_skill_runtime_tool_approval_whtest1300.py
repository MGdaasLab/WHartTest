#!/usr/bin/env python3
"""skill 类运行时工具接入 skill:<id> 行策略的回归（WHTEST-1300 补口）。

831abaee 已把 SkillViewer 的技能加载接入 skill:<id> 行策略（禁止拒载 / 需审批 ASK），
但带 skill 参数的运行时工具（wharttest__skill_read_file / wharttest__skill_sync_to_node）
此前只吃工具名级规则——把某技能行设为「需审批」后，模型仍能用运行时工具无审批读取该技能的
companion 文件与同步到节点，行策略被绕过（权限设置无效）。

修复口径：装配 skill 运行时工具时注入 skill_guard——按调用参数里的 skill 解析技能 id，
复用 resolve_skill_load_permission 同一条裁决，与工具级行策略取最严格者；
非交互子代理维持 fail-closed 降级 DENY。
"""

from __future__ import annotations

from typing import Any

import pytest
from agentscope.permission import PermissionBehavior
from pydantic import BaseModel
from wharttest_ai import resolve_skill_load_permission
from wharttest_ai.toolkit_bridge import _wrap_platform_tool
from wharttest_ai.tools import ToolDefinition, define_tool


class _SkillInput(BaseModel):
    skill: str
    path: str = "README.md"


class _FakeLoader:
    def resolve_skill_id(self, skill_name: str) -> str | None:
        return {"demo": "skill-demo"}.get(skill_name.strip())


class _FakeGateway:
    """只暴露 resolve_skill_approval_policies 的最小网关桩（调用期实时重读口径）。"""

    def __init__(self, policies: dict[str, str]) -> None:
        self._policies = policies
        self.reads = 0

    def resolve_skill_approval_policies(self) -> dict[str, str]:
        self.reads += 1
        return dict(self._policies)


def _tool_def() -> ToolDefinition:
    async def _handler(payload: Any) -> dict[str, Any]:
        return {"ok": True, "skill": payload.skill}

    return define_tool(
        domain="skill_demo",
        action="read_file",
        description="读取技能包内文件（回归桩）",
        input_model=_SkillInput,
        handler=_handler,
        approval="never",
        mode="读",
    )


def _guard(
    policies: dict[str, str],
    *,
    non_interactive: bool = False,
    gateway: Any | None = None,
) -> Any:
    gw = gateway if gateway is not None else _FakeGateway(policies)
    return lambda skill_ref: resolve_skill_load_permission(
        skill_name=skill_ref,
        skill_id=str(_FakeLoader().resolve_skill_id(skill_ref) or ""),
        approval_config={},
        ai_gateway=gw,
        non_interactive=non_interactive,
        action_label="执行相关操作",
    )


def _wrapped(
    *,
    guard: Any | None,
    approval_config: dict[str, Any] | None = None,
):
    wrapped, _meta = _wrap_platform_tool(
        _tool_def(),
        approval_config=approval_config or {},
        ai_gateway=None,
        skill_guard=guard,
    )
    return wrapped


@pytest.mark.asyncio
async def test_skill_read_file_requires_approval_per_skill_row() -> None:
    """skill:<id> 行「需审批」：运行时工具调用参数命中该技能时必须 ASK（bypass_immune）。"""
    wrapped = _wrapped(guard=_guard({"skill-demo": "ask"}))
    decision = await wrapped.check_permissions({"skill": "demo", "path": "a.md"})
    assert decision.behavior is PermissionBehavior.ASK
    assert decision.bypass_immune is True
    assert "需要人工审批后方可执行相关操作" in decision.message


@pytest.mark.asyncio
async def test_skill_read_file_denied_per_skill_row() -> None:
    """skill:<id> 行「禁止」：运行时工具直接 DENY，工具级放行不能放宽。"""
    wrapped = _wrapped(guard=_guard({"skill-demo": "deny"}))
    decision = await wrapped.check_permissions({"skill": "demo"})
    assert decision.behavior is PermissionBehavior.DENY


@pytest.mark.asyncio
async def test_skill_read_file_non_interactive_ask_downgrades_to_deny() -> None:
    """非交互子代理：ASK fail-closed 降级为 DENY（与 SkillViewer 加载同一口径）。"""
    wrapped = _wrapped(guard=_guard({"skill-demo": "ask"}, non_interactive=True))
    decision = await wrapped.check_permissions({"skill": "demo"})
    assert decision.behavior is PermissionBehavior.DENY
    assert "Non-interactive" in (decision.decision_reason or "")


@pytest.mark.asyncio
async def test_skill_read_file_unconfigured_row_keeps_tool_level_decision() -> None:
    """技能行未配置：行为与现状一致（工具级裁决兜底，未被规则覆盖则 ALLOW）。"""
    wrapped = _wrapped(guard=_guard({}))
    decision = await wrapped.check_permissions({"skill": "demo"})
    assert decision.behavior is PermissionBehavior.ALLOW


@pytest.mark.asyncio
async def test_skill_guard_does_not_loosen_tool_level_ask() -> None:
    """行「自动通过」不放宽工具级「需审批」：严格者生效（禁止 > 需审批 > 自动通过）。"""
    approval_config = {
        "defaultPolicy": "写操作需审批",
        "rules": [{"tool": "wharttest__skill_demo_read_file", "policy": "需审批"}],
    }
    wrapped = _wrapped(guard=_guard({"skill-demo": "allow"}), approval_config=approval_config)
    decision = await wrapped.check_permissions({"skill": "demo"})
    assert decision.behavior is PermissionBehavior.ASK


@pytest.mark.asyncio
async def test_unknown_skill_ref_falls_back_to_tool_level_decision() -> None:
    """参数里的技能名解析不到 id：不发明策略，按工具级裁决走（ALLOW 兜底）。"""
    wrapped = _wrapped(guard=_guard({"skill-demo": "deny"}))
    decision = await wrapped.check_permissions({"skill": "no-such-skill"})
    assert decision.behavior is PermissionBehavior.ALLOW
