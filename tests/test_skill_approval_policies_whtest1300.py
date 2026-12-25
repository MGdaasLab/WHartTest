#!/usr/bin/env python3
"""Skills / Skill 工具权限设置生效性的回归（WHTEST-1300）。

缺陷：工具审批页对 Skill 行（skill:<id>）与 Skills 分组设置的 自动通过 / 需审批 / 禁止 不生效。
本切片在 ai_gateway 侧收口「每个 Skill 的审批策略解析」（resolve_skill_approval_policies）并在
对话运行时装配口（list_active_skills_for_runtime）执行：显式「禁止」的技能不进对话运行时，
<agent-skills> 目录与 SkillViewer 都看不到它（fail-closed）。Skills 分组（wharttest__skill_* 工具行）
的既有生效链路用 resolve_tool_permission 正反例钉住。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from wharttest_ai.toolkit_bridge import resolve_tool_permission
from wharttest_services.ai_gateway import CoreAiGatewayService


def _gw() -> CoreAiGatewayService:
    return CoreAiGatewayService()


def _set_rules(gw: CoreAiGatewayService, rules: list[dict[str, Any]]) -> None:
    gw._tool_approval_config["rules"] = rules


def _seed_skill(gw: CoreAiGatewayService, tmp_path: Path, sid: str, name: str) -> None:
    """登记一条真实可加载的公共技能记录（SKILL.md 落在 tmp_path）。"""
    skill_dir = tmp_path / sid
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {name} 技能\n---\n\n# {name}\n", encoding="utf-8"
    )
    gw._skills[sid] = {
        "id": sid,
        "name": name,
        "description": f"{name} 技能",
        "enabled": True,
        "scope": "public",
        "ownerUserId": "u-admin",
        "path": str(skill_dir),
    }


def test_resolve_skill_row_policy_per_skill_id() -> None:
    gw = _gw()
    _set_rules(
        gw,
        [
            {"tool": "skill:humanizer", "policy": "禁止"},
            {"tool": "skill:work_report", "policy": "自动通过"},
            {"tool": "wharttest__skill_read_file", "policy": "需审批"},
            {"tool": "__meta__:seq", "policy": ""},
        ],
    )
    policies = gw.resolve_skill_approval_policies()
    assert policies == {"humanizer": "deny", "work_report": "allow"}


def test_resolve_prefix_rule_rows_are_ignored_after_removal(tmp_path: Path) -> None:
    """前缀规则（WHTEST-1348 下线）：存量 prefix:* 规则行不再解析成任何技能策略。"""
    gw = _gw()
    _seed_skill(gw, tmp_path, "work_report", "工作汇报")
    _set_rules(
        gw,
        [
            {"tool": "prefix:1:工作汇报", "pattern": "工作汇报", "policy": "禁止"},
            {"tool": "prefix:2:skill:work_report", "pattern": "skill:work_report", "policy": "禁止"},
            {"tool": "prefix-off:3:工作汇报", "pattern": "工作汇报", "policy": ""},
        ],
    )
    assert gw.resolve_skill_approval_policies() == {}


def test_denied_skill_never_reaches_chat_runtime(tmp_path: Path) -> None:
    """显式「禁止」的技能从对话运行时装配口消失（目录与 SkillViewer 都看不到）。"""
    gw = _gw()
    _seed_skill(gw, tmp_path, "humanizer", "humanizer")
    _seed_skill(gw, tmp_path, "work_report", "work-report")

    visible = gw.list_active_skills_for_runtime(user_id="u-admin")
    assert [item["id"] for item in visible] == ["humanizer", "work_report"]

    _set_rules(gw, [{"tool": "skill:humanizer", "policy": "禁止"}])
    visible = gw.list_active_skills_for_runtime(user_id="u-admin")
    assert [item["id"] for item in visible] == ["work_report"]

    # 非禁止策略不裁剪运行时目录：需审批 / 自动通过的技能保持可见。
    _set_rules(gw, [{"tool": "skill:humanizer", "policy": "需审批"}])
    assert [item["id"] for item in gw.list_active_skills_for_runtime(user_id="u-admin")] == [
        "humanizer",
        "work_report",
    ]


def test_skills_tool_row_policies_are_honored_by_runtime_resolution() -> None:
    """Skills 分组（wharttest__skill_* 工具行）的策略经统一判定链生效：正反例钉住。"""
    approval_config = {
        "defaultPolicy": "全部需审批",
        "rules": [
            {"tool": "wharttest__skill_read_file", "policy": "自动通过"},
            {"tool": "wharttest__skill_sync_to_node", "policy": "禁止"},
        ],
    }
    allowed = resolve_tool_permission(
        tool_name="wharttest__skill_read_file",
        candidate_rule_keys=("wharttest__skill_read_file", "read_file"),
        source="platform",
        mode="读",
        tool_approval_flag="never",
        approval_config=approval_config,
    )
    assert allowed.behavior.name == "ALLOW", allowed

    denied = resolve_tool_permission(
        tool_name="wharttest__skill_sync_to_node",
        candidate_rule_keys=("wharttest__skill_sync_to_node", "sync_to_node"),
        source="platform",
        mode="写",
        tool_approval_flag="never",
        approval_config=approval_config,
    )
    assert denied.behavior.name == "DENY", denied

    # 沿用默认（无显式规则）：全局「全部需审批」对没有规则的 Skills 工具生效。
    fallback = resolve_tool_permission(
        tool_name="wharttest__skill_store_search",
        candidate_rule_keys=("wharttest__skill_store_search", "store_search"),
        source="platform",
        mode="读",
        tool_approval_flag="never",
        approval_config={"defaultPolicy": "全部需审批", "rules": []},
    )
    assert fallback.behavior.name == "ASK", fallback
