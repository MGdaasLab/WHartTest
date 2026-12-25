from __future__ import annotations

import pytest
from agentscope.permission import PermissionBehavior

from tests.test_tool_approval_policies import _resolve


@pytest.mark.parametrize("default_policy", ["写操作需审批", "只读自动通过"])
def test_readonly_auto_pass_still_asks_for_writes(default_policy: str) -> None:
    """WHTEST-1348：恢复「只读自动通过」的运行时语义——读工具放行、写工具需审批。

    旧实现只认「写操作需审批」，选「只读自动通过」时写工具（approval='never'）被静默放行，
    策略名与行为不一致；恢复后两个默认策略对写的口径一致。
    """
    ask = _resolve(approval_config={"defaultPolicy": default_policy}, mode="写")
    assert ask.behavior == PermissionBehavior.ASK
    assert ask.decision_reason == "Global policy: 写操作需审批"

    allow = _resolve(approval_config={"defaultPolicy": default_policy}, mode="读")
    assert allow.behavior == PermissionBehavior.ALLOW


def test_readonly_auto_pass_keeps_explicit_rules_strictest() -> None:
    """显式规则仍优先：默认「只读自动通过」下显式「禁止」照旧拒绝、显式「自动通过」照旧放行。"""
    deny = _resolve(
        approval_config={
            "defaultPolicy": "只读自动通过",
            "rules": [{"tool": "demo_tool", "policy": "禁止"}],
        },
        mode="读",
    )
    assert deny.behavior == PermissionBehavior.DENY

    allow = _resolve(
        approval_config={
            "defaultPolicy": "只读自动通过",
            "rules": [{"tool": "demo_tool", "policy": "自动通过"}],
        },
        mode="写",
    )
    assert allow.behavior == PermissionBehavior.ALLOW
