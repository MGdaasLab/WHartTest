#!/usr/bin/env python3
"""SkillViewer 加载技能时接入工具审批清单 skill:<id> 行策略的回归。

用户报告：把技能行（skill:<id>）策略改成「需审批」后，模型仍直接调用该技能——技能内容由
AgentScope 原生 SkillViewer 加载、不经 _wrap_platform_tool 审批包装，行策略只在
SkillUsageMiddleware 里计数、不产生任何管控。

本切片把行策略接入权限裁决（PolicyAwareSkillViewer.check_permissions +
resolve_skill_load_permission）：禁止 → 拒载；需审批 → 安全 ASK（bypass_immune）走
AgentScope 既有的 RequireUserConfirmEvent → 对话内人工审批卡链路（与 wrapped 平台工具
同一交互与数据结构）；自动通过 / 未配置 → ALLOW，行为与现状完全一致。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from agentscope.permission import PermissionBehavior
from agentscope.tool._builtin import SkillViewer
from wharttest_ai import PolicyAwareSkillViewer, resolve_skill_load_permission
from wharttest_services.ai_gateway import CoreAiGatewayService


class _FakeLoader:
    """resolve_skill_id 可控的最小 loader 桩。"""

    def __init__(self, mapping: dict[str, str]) -> None:
        self._mapping = mapping

    def resolve_skill_id(self, skill_name: str) -> str | None:
        return self._mapping.get(skill_name.strip())


class _FakeGateway:
    """只暴露审批规则读取的最小网关桩（校验调用期实时重读口径）。"""

    def __init__(self, rules: list[dict[str, Any]] | None = None) -> None:
        self.rules: list[dict[str, Any]] = rules if rules is not None else []
        self.reads = 0

    def get_tool_approval_rules(self) -> dict[str, Any]:
        self.reads += 1
        return {"defaultPolicy": "写操作需审批", "rules": self.rules}


def _viewer(
    *,
    rules: list[dict[str, Any]] | None = None,
    mapping: dict[str, str] | None = None,
    non_interactive: bool = False,
    gateway: Any | None = None,
) -> PolicyAwareSkillViewer:
    return PolicyAwareSkillViewer(
        get_skills_method=lambda groups: {},
        loader=_FakeLoader(mapping or {"humanizer": "humanizer"}),
        ai_gateway=gateway if gateway is not None else _FakeGateway(rules),
        approval_config={"defaultPolicy": "写操作需审批", "rules": rules or []},
        non_interactive=non_interactive,
    )


def _decide(viewer: PolicyAwareSkillViewer, skill: str = "humanizer") -> Any:
    return asyncio.run(viewer.check_permissions({"skill": skill}))


def test_denied_skill_row_rejects_loading() -> None:
    viewer = _viewer(rules=[{"tool": "skill:humanizer", "policy": "禁止"}])
    decision = _decide(viewer)
    assert decision.behavior is PermissionBehavior.DENY, decision
    assert "禁止加载" in decision.message, decision


def test_ask_skill_row_surfaces_safety_ask_for_inchat_approval_card() -> None:
    viewer = _viewer(rules=[{"tool": "skill:humanizer", "policy": "需审批"}])
    decision = _decide(viewer)
    # 安全 ASK（bypass_immune）与 wrapped 平台工具同一结构：AgentScope 据此走
    # RequireUserConfirmEvent → 对话内人工审批卡，批准后才加载。
    assert decision.behavior is PermissionBehavior.ASK, decision
    assert decision.bypass_immune is True, decision
    assert "人工审批" in decision.message, decision
    # 非交互子代理 fail-closed 降级为 DENY（与 evaluate_tool_permission 同一口径）。
    downgraded = _decide(
        _viewer(rules=[{"tool": "skill:humanizer", "policy": "需审批"}], non_interactive=True),
    )
    assert downgraded.behavior is PermissionBehavior.DENY, downgraded
    assert "非交互" in downgraded.message, downgraded


def test_unconfigured_skill_keeps_current_allow_behaviour() -> None:
    # 无任何规则 → 与现状完全一致（ALLOW）；全局默认策略（全部需审批）不给技能查看新增打扰。
    viewer = _viewer(rules=[])
    assert _decide(viewer).behavior is PermissionBehavior.ALLOW
    fallback = PolicyAwareSkillViewer(
        get_skills_method=lambda groups: {},
        loader=_FakeLoader({"humanizer": "humanizer"}),
        ai_gateway=None,
        approval_config={"defaultPolicy": "全部需审批", "rules": []},
    )
    assert _decide(fallback).behavior is PermissionBehavior.ALLOW
    # 未知技能名（loader 解析不出 id）：同样维持现状放行。
    assert _decide(viewer, skill="nope").behavior is PermissionBehavior.ALLOW
    # 装配快照兜底（无网关）也与实时路径同口径。
    assert (
        _decide(
            PolicyAwareSkillViewer(
                get_skills_method=lambda groups: {},
                loader=_FakeLoader({"humanizer": "humanizer"}),
                ai_gateway=None,
                approval_config={"rules": [{"tool": "skill:humanizer", "policy": "需审批"}]},
            ),
        ).behavior
        is PermissionBehavior.ASK
    )


def test_removing_the_rule_falls_back_to_current_allow_behaviour() -> None:
    gw = _FakeGateway(rules=[{"tool": "skill:humanizer", "policy": "需审批"}])
    viewer = _viewer(gateway=gw)
    assert _decide(viewer).behavior is PermissionBehavior.ASK
    # 会话存续期间删掉规则（实时重读）：下一次加载不再弹审批，回落现状放行。
    gw.rules = []
    assert _decide(viewer).behavior is PermissionBehavior.ALLOW
    assert gw.reads >= 2, "行策略必须在调用时实时重读，而不是吃装配快照"


def test_allow_row_keeps_allow_semantics() -> None:
    # 行「自动通过」与现状一致放行。
    assert (
        _decide(_viewer(rules=[{"tool": "skill:humanizer", "policy": "自动通过"}])).behavior
        is PermissionBehavior.ALLOW
    )


def test_gateway_policy_fact_source_drives_the_viewer(tmp_path: Path) -> None:
    """网关暴露 resolve_skill_approval_policies（WHTEST-1300 事实源）时裁决以它为准。"""
    gw = CoreAiGatewayService()
    skill_dir = tmp_path / "humanizer"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: humanizer\ndescription: x\n---\n\n# humanizer\n", encoding="utf-8"
    )
    gw._skills["humanizer"] = {
        "id": "humanizer",
        "name": "humanizer",
        "description": "x",
        "enabled": True,
        "scope": "public",
        "ownerUserId": "u-admin",
        "path": str(skill_dir),
    }
    viewer = _viewer(mapping={"humanizer": "humanizer"}, gateway=gw)
    assert _decide(viewer).behavior is PermissionBehavior.ALLOW
    gw._tool_approval_config["rules"] = [{"tool": "skill:humanizer", "policy": "需审批"}]
    decision = _decide(viewer)
    assert decision.behavior is PermissionBehavior.ASK, decision
    assert decision.bypass_immune is True
    gw._tool_approval_config["rules"] = [{"tool": "skill:humanizer", "policy": "禁止"}]
    assert _decide(viewer).behavior is PermissionBehavior.DENY


def test_helper_direct_and_read_only_gate() -> None:
    # helper 直调：未知 skill_id / 空串维持放行；命中行策略时按行为给出。
    empty = resolve_skill_load_permission(
        skill_name="humanizer",
        skill_id="",
        approval_config={"rules": [{"tool": "skill:humanizer", "policy": "禁止"}]},
    )
    assert empty.behavior is PermissionBehavior.ALLOW
    denied = resolve_skill_load_permission(
        skill_name="humanizer",
        skill_id="humanizer",
        approval_config={"rules": [{"tool": "skill:humanizer", "policy": "禁止"}]},
    )
    assert denied.behavior is PermissionBehavior.DENY
    # 只读快速通道必须关掉：原生 SkillViewer check_read_only=True 会在引擎 Step 3 直接放行、
    # 走不到 check_permissions；策略感知版必须返回 False。
    assert asyncio.run(SkillViewer(get_skills_method=lambda groups: {}).check_read_only({})) is True
    assert asyncio.run(_viewer().check_read_only({"skill": "humanizer"})) is False


def test_mount_point_swaps_native_viewer_for_policy_aware_viewer() -> None:
    """装配口必须把原生 SkillViewer 换成策略感知版，且 Usage 中间件照旧挂载。"""
    import wharttest_ai.toolkit_bridge as tb

    source = Path(tb.__file__).read_text(encoding="utf-8")
    swap_at = source.index("toolkit.builtin_skill_viewer.tool = skill_viewer")
    assert "PolicyAwareSkillViewer(" in source
    # 策略感知版仍要挂 SkillUsageMiddleware（调用量统计口径不变）：换完实例后紧接挂载。
    mount = source[max(swap_at - 600, 0) : swap_at + 400]
    assert "SkillUsageMiddleware(loader=skill_loader, ai_gateway=ai_gateway)" in mount
    # 原生 viewer 的只读快速通道不再生效：子类必须关掉 check_read_only。
    assert "check_read_only" in source
