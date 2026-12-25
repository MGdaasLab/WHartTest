"""WHTEST-1083 回归：未绑定项目的 MCP/Skill fail-closed，绑定项目仅成员可调（含越权拒绝）。"""

from __future__ import annotations

from typing import Any

from wharttest_ai.mcp_bridge import build_external_mcp_clients
from wharttest_ai.project_tool_scope import (
    ChatToolScopes,
    ProjectScopeEntry,
    filter_runtime_skills_in_scopes,
    resolve_mcp_server_policy_in_scopes,
)


def _proj(pid: str, mcp_policy: dict[str, Any] | None = None, skill_policy: dict[str, Any] | None = None) -> ProjectScopeEntry:
    policy: dict[str, Any] = {}
    if mcp_policy is not None:
        policy["mcp"] = mcp_policy
    if skill_policy is not None:
        policy["skills"] = skill_policy
    return ProjectScopeEntry(id=pid, name=pid, description="", policy=policy)


# ----------------------------------------------------------------------
# 1. 无可见项目 → fail-closed（未加入任何项目的用户越权调用被拒绝）
# ----------------------------------------------------------------------
def test_mcp_no_visible_projects_fail_closed() -> None:
    scopes = ChatToolScopes(projects=(), user_id="outsider")
    allowed, tools, projs = resolve_mcp_server_policy_in_scopes("pub-mcp", scopes)
    assert allowed is False
    assert tools is None
    assert projs == []


def test_skill_no_visible_projects_fail_closed() -> None:
    entries = [{"id": "pub-skill", "name": "Pub Skill"}, {"id": "own-skill", "name": "Own Skill"}]
    scopes = ChatToolScopes(projects=(), user_id="outsider")
    assert filter_runtime_skills_in_scopes(entries, scopes) == []


# ----------------------------------------------------------------------
# 2. 绑定项目的项目成员 → 允许；项目策略排除 → 拒绝
# ----------------------------------------------------------------------
def test_mcp_project_member_bound_allowed() -> None:
    scopes = ChatToolScopes(projects=(_proj("p1", {"mode": "all"}),), user_id="member")
    allowed, tools, projs = resolve_mcp_server_policy_in_scopes("pub-mcp", scopes)
    assert allowed is True
    assert tools is None
    assert [p.id for p in projs] == ["p1"]


def test_mcp_project_custom_excluding_denied() -> None:
    scopes = ChatToolScopes(
        projects=(_proj("p1", {"mode": "custom", "serverRules": {"other": {"enabled": True}}}),),
        user_id="member",
    )
    allowed, _, _ = resolve_mcp_server_policy_in_scopes("pub-mcp", scopes)
    assert allowed is False


def test_skill_project_member_bound_allowed() -> None:
    entries = [{"id": "pub-skill", "name": "Pub Skill"}]
    scopes = ChatToolScopes(projects=(_proj("p1", skill_policy={"mode": "all"}),), user_id="member")
    assert [e["id"] for e in filter_runtime_skills_in_scopes(entries, scopes)] == ["pub-skill"]


def test_skill_project_custom_excluding_denied() -> None:
    entries = [{"id": "pub-skill", "name": "Pub Skill"}]
    scopes = ChatToolScopes(
        projects=(_proj("p1", skill_policy={"mode": "custom", "allowedSkillIds": ["other"]}),),
        user_id="member",
    )
    assert filter_runtime_skills_in_scopes(entries, scopes) == []


# ----------------------------------------------------------------------
# 3. 装配链路端到端：无项目用户拿不到公共 MCP；项目成员可以
# ----------------------------------------------------------------------
class _FakeGateway:
    def __init__(self) -> None:
        self.seen: list[str] = []

    def list_active_external_mcp_configs(self, user_id: str = "") -> list[dict[str, Any]]:
        self.seen.append(user_id)
        return [
            {"id": "pub-mcp", "name": "Pub", "transport": "HTTP", "url": "https://mcp.example.com/pub"}
        ]


def _client_ids(gw: _FakeGateway, scopes: ChatToolScopes) -> set[str]:
    return {
        c.server_id
        for c in build_external_mcp_clients(
            ai_gateway=gw, approval_config={}, tool_meta={}, project_tool_scopes=scopes
        )
    }


def test_bridge_no_project_user_denied_public_mcp() -> None:
    gw = _FakeGateway()
    scopes = ChatToolScopes(projects=(), user_id="outsider")
    assert _client_ids(gw, scopes) == set()


def test_bridge_project_member_gets_bound_mcp() -> None:
    gw = _FakeGateway()
    scopes = ChatToolScopes(projects=(_proj("p1", {"mode": "all"}),), user_id="member")
    assert _client_ids(gw, scopes) == {"pub-mcp"}
