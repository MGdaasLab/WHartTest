from __future__ import annotations

import pytest
from agentscope.permission import PermissionBehavior
from wharttest_ai.toolkit_bridge import resolve_tool_permission

ALLOW_ALL = "全部自动通过"


def _resolve(
    *,
    approval_config: dict | None,
    mode: str = "写",
    tool_approval_flag: str = "never",
    tool_name: str = "demo_tool",
):
    return resolve_tool_permission(
        tool_name=tool_name,
        candidate_rule_keys=(tool_name,),
        source="platform",
        mode=mode,  # type: ignore[arg-type]
        tool_approval_flag=tool_approval_flag,  # type: ignore[arg-type]
        approval_config=approval_config,
    )


def test_allow_all_bypasses_always_approval_flag() -> None:
    decision = _resolve(
        approval_config={"defaultPolicy": ALLOW_ALL},
        mode="写",
        tool_approval_flag="always",
    )
    assert decision.behavior == PermissionBehavior.ALLOW


def test_allow_all_keeps_explicit_ask_rule() -> None:
    decision = _resolve(
        approval_config={
            "defaultPolicy": ALLOW_ALL,
            "rules": [{"tool": "demo_tool", "policy": "需审批"}],
        }
    )
    assert decision.behavior == PermissionBehavior.ASK


def test_allow_all_keeps_explicit_deny_rule() -> None:
    decision = _resolve(
        approval_config={
            "defaultPolicy": ALLOW_ALL,
            "rules": [{"tool": "demo_tool", "policy": "禁止"}],
        }
    )
    assert decision.behavior == PermissionBehavior.DENY


def test_ask_all_requires_approval() -> None:
    decision = _resolve(approval_config={"defaultPolicy": "全部需审批"}, mode="写")
    assert decision.behavior == PermissionBehavior.ASK


def test_write_policy_asks_for_write_and_allows_read() -> None:
    write_decision = _resolve(approval_config={"defaultPolicy": "写操作需审批"}, mode="写")
    read_decision = _resolve(approval_config={"defaultPolicy": "写操作需审批"}, mode="读")
    assert write_decision.behavior == PermissionBehavior.ASK
    assert read_decision.behavior == PermissionBehavior.ALLOW


def test_auto_approval_policy_asks_for_write_and_allows_read() -> None:
    """默认策略「自动审批」底层仍是写操作需审批，待审批调用再由对话链路交给 AI 评审。"""
    write_decision = _resolve(approval_config={"defaultPolicy": "自动审批"}, mode="写")
    read_decision = _resolve(approval_config={"defaultPolicy": "自动审批"}, mode="读")
    assert write_decision.behavior == PermissionBehavior.ASK
    assert read_decision.behavior == PermissionBehavior.ALLOW


@pytest.mark.parametrize(
    ("approval_config", "mode", "expected"),
    [
        ({}, "写", PermissionBehavior.ASK),
        ({}, "读", PermissionBehavior.ALLOW),
    ],
)
def test_missing_default_policy_keeps_legacy_behaviour(
    approval_config: dict, mode: str, expected: PermissionBehavior
) -> None:
    decision = _resolve(approval_config=approval_config, mode=mode)
    assert decision.behavior == expected


def test_always_flag_still_asks_under_other_policies() -> None:
    decision = _resolve(
        approval_config={"defaultPolicy": "写操作需审批"},
        mode="读",
        tool_approval_flag="always",
    )
    assert decision.behavior == PermissionBehavior.ASK


def test_legacy_prefix_and_cmd_rule_rows_are_ignored() -> None:
    """WHTEST-1348 下线前缀规则：存量 prefix:* / prefix-off:* / cmd:* 行不参与判定（WHTEST-1774 同口径）。"""
    decision = _resolve(
        approval_config={
            "defaultPolicy": ALLOW_ALL,
            "rules": [
                {"tool": "prefix:1:demo_tool", "pattern": "demo_tool", "policy": "禁止"},
                {"tool": "prefix-off:2:demo_tool", "pattern": "demo_tool", "policy": "禁止"},
                {"tool": "cmd:3:demo_tool", "policy": "禁止"},
            ],
        },
        mode="读",
    )
    assert decision.behavior == PermissionBehavior.ALLOW
