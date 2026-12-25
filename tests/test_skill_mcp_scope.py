"""Skill 与外部 MCP 的「公共 / 私有」可见性与归属（严格私有：管理员也看不到他人私有项）。

覆盖：
1. 网关层：普通用户建私有 Skill / MCP 成功且仅本人可见；他人（含管理员）列表 / 详情 / 文件 / 工具 404；
   普通用户建公共 403；管理员建公共成功且所有人可见；无管理权限用户可改 / 删 / 开关自己的私有项；
   list_active_* 按 user_id 过滤且不传 user_id 时只回 public；scope=private 过滤；改 scope 需管理权限；
   行内切换（set_skill_scope / POST …/skills/{id}/scope）管理员双向可切且列表随之变化。
2. 路由层：登录用户经 HTTP 走同一套口径；全局搜索只搜当前用户可见项。
3. 运行期桥接：SkillLoader / MCP 客户端按当前用户装配，使用点二次校验。
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from agentscope.message import ToolResultState
from httpx import ASGITransport, AsyncClient
from wharttest_ai import build_agent_toolkit
from wharttest_ai.mcp_bridge import MCPUsageMiddleware, build_external_mcp_clients
from wharttest_ai.project_tool_scope import ChatToolScopes
from wharttest_ai.skill_bridge import WHartTestSkillLoader
from wharttest_contracts import ServiceError
from wharttest_server import create_app
from wharttest_services.ai_gateway import CoreAiGatewayService

ADMIN = "u-admin"
ALICE = "u-alice"
BOB = "u-bob"

SKILL_MD_TEMPLATE = """---
name: {name}
description: Sample skill with a companion file.
version: 1.0.0
tags: [demo]
---
Run the companion script.
"""


def skill_md(name: str) -> str:
    """SkillLoader 按前端 name 去重，所以每个技能的 SKILL.md 用各自的 name。"""
    return SKILL_MD_TEMPLATE.format(name=name)


SKILL_MD = skill_md("sample")


def _new_client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _expect_error(fn: Callable[[], Any], *, code: str, status: int) -> ServiceError:
    with pytest.raises(ServiceError) as exc_info:
        fn()
    assert exc_info.value.code == code
    assert exc_info.value.http_status == status
    return exc_info.value


def _ids(items: list[dict[str, Any]]) -> set[str]:
    return {str(item.get("id") or "") for item in items}


def _gateway(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> CoreAiGatewayService:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    return CoreAiGatewayService()


def _connected(gw: CoreAiGatewayService, server_id: str) -> None:
    """绕过远端握手直接把记录标成「已连接」：本文件只验证可见性，不测传输。"""
    srv = gw._external_mcp[server_id]
    srv["status"] = "已连接"
    srv["tools"] = [{"name": "tool_read", "description": "Read"}]
    srv["toolsCount"] = 1


# ---------------------------------------------------------------------------
# 1. 网关层 · Skill
# ---------------------------------------------------------------------------


def test_skill_private_is_strictly_private_even_for_admin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gw = _gateway(tmp_path, monkeypatch)

    # 普通用户（无管理权限）建私有：显式 private 与「未传 scope」都落为本人私有
    explicit = gw.create_skill(
        {"id": "alice-explicit", "name": "Alice Explicit", "markdown": SKILL_MD, "scope": "private"},
        user_id=ALICE,
    )
    implicit = gw.create_skill(
        {"id": "alice-implicit", "name": "Alice Implicit", "markdown": SKILL_MD},
        user_id=ALICE,
    )
    for rec in (explicit, implicit):
        assert rec["scope"] == "private"
        assert rec["ownerUserId"] == ALICE

    # 仅本人可见：他人、管理员、匿名调用方都看不到
    assert {"alice-explicit", "alice-implicit"} <= _ids(gw.list_skills(user_id=ALICE)["items"])
    assert "alice-explicit" not in _ids(gw.list_skills(user_id=BOB)["items"])
    assert "alice-explicit" not in _ids(gw.list_skills(user_id=ADMIN)["items"])
    assert "alice-explicit" not in _ids(gw.list_skills()["items"])
    # 分类计数也只按可见集合统计，不能借计数推断他人私有项
    assert all(cat["count"] == 0 for cat in gw.list_skills(user_id=BOB)["categories"])

    # 详情 / 文件 / 删除 / 开关对他人（含管理员）一律 404，不泄露存在性
    def _deny_intruder(intruder: str) -> None:
        _expect_error(
            lambda: gw.get_skill_detail("alice-explicit", user_id=intruder),
            code="skill_not_found",
            status=404,
        )
        _expect_error(
            lambda: gw.read_skill_file("alice-explicit", "SKILL.md", user_id=intruder),
            code="skill_not_found",
            status=404,
        )
        _expect_error(
            lambda: gw.delete_skill("alice-explicit", user_id=intruder, can_manage=True),
            code="skill_not_found",
            status=404,
        )
        _expect_error(
            lambda: gw.toggle_skill("alice-explicit", False, user_id=intruder, can_manage=True),
            code="skill_not_found",
            status=404,
        )

    for intruder in (BOB, ADMIN):
        _deny_intruder(intruder)
    assert "alice-explicit" in gw._skills
    assert gw._skills["alice-explicit"]["enabled"] is True

    # 本人可见可读
    detail = gw.get_skill_detail("alice-explicit", user_id=ALICE)
    assert detail["scope"] == "private"
    assert detail["ownerUserId"] == ALICE
    assert gw.read_skill_file("alice-explicit", "SKILL.md", user_id=ALICE)


def test_skill_public_requires_manage_permission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gw = _gateway(tmp_path, monkeypatch)

    # 普通用户建公共 → 403 public_item_forbidden（显式 public）
    _expect_error(
        lambda: gw.create_skill(
            {"id": "pub-skill", "name": "Pub Skill", "markdown": SKILL_MD, "scope": "public"},
            user_id=ALICE,
        ),
        code="public_item_forbidden",
        status=403,
    )
    assert "pub-skill" not in gw._skills

    # 管理员建公共成功且所有人可见；未传 scope 时管理员默认 public、owner 为空
    rec = gw.create_skill(
        {"id": "pub-skill", "name": "Pub Skill", "markdown": SKILL_MD},
        user_id=ADMIN,
        can_manage=True,
    )
    assert rec["scope"] == "public"
    assert rec["ownerUserId"] is None
    for viewer in (ALICE, BOB, ADMIN, ""):
        assert "pub-skill" in _ids(gw.list_skills(user_id=viewer)["items"])

    # 公共项：无管理权限者不可改 / 删 / 开关（403），管理员可以
    _expect_error(
        lambda: gw.toggle_skill("pub-skill", False, user_id=ALICE),
        code="public_item_forbidden",
        status=403,
    )
    _expect_error(
        lambda: gw.delete_skill("pub-skill", user_id=ALICE),
        code="public_item_forbidden",
        status=403,
    )
    _expect_error(
        lambda: gw.create_skill({"id": "pub-skill", "name": "Hijack", "markdown": SKILL_MD}, user_id=ALICE),
        code="public_item_forbidden",
        status=403,
    )
    assert gw.toggle_skill("pub-skill", False, user_id=ADMIN, can_manage=True)["enabled"] is False
    assert gw.toggle_skill("pub-skill", True, user_id=ADMIN, can_manage=True)["enabled"] is True

    # 非法 scope 值 → 400
    _expect_error(
        lambda: gw.create_skill(
            {"id": "bad", "name": "Bad", "markdown": SKILL_MD, "scope": "team"}, user_id=ALICE
        ),
        code="invalid_item_scope",
        status=400,
    )


def test_skill_owner_can_manage_own_private_and_scope_change_needs_manage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw = _gateway(tmp_path, monkeypatch)
    gw.create_skill({"id": "alice-skill", "name": "Alice Skill", "markdown": SKILL_MD}, user_id=ALICE)

    # 无管理权限的 owner 可以开关 / 覆盖更新 / 删除自己的私有项
    assert gw.toggle_skill("alice-skill", False, user_id=ALICE)["enabled"] is False
    assert gw.toggle_skill("alice-skill", True, user_id=ALICE)["enabled"] is True
    updated = gw.create_skill(
        {"id": "alice-skill", "name": "Alice Skill v2", "markdown": SKILL_MD}, user_id=ALICE
    )
    assert updated["name"] == "Alice Skill v2"
    assert updated["scope"] == "private"
    assert updated["ownerUserId"] == ALICE

    # 改 scope 需要管理权限：owner 把自己的私有项改成公共 → 403
    _expect_error(
        lambda: gw.create_skill(
            {"id": "alice-skill", "name": "Alice Skill", "markdown": SKILL_MD, "scope": "public"},
            user_id=ALICE,
        ),
        code="public_item_forbidden",
        status=403,
    )
    # 管理员也改不了：按 ID 新建 / 覆盖导入命中当前用户看不到的技能时回 409 skill_id_taken——
    # ID 是全局唯一的，说「已被占用」才准确，不能报「技能不存在」（WHTEST-1216）；
    # 按条目寻址的详情 / 开关 / 删除对管理员仍是一律 404（见上）。
    _expect_error(
        lambda: gw.create_skill(
            {"id": "alice-skill", "name": "Alice Skill", "markdown": SKILL_MD, "scope": "public"},
            user_id=ADMIN,
            can_manage=True,
        ),
        code="skill_id_taken",
        status=409,
    )
    assert gw._skills["alice-skill"]["scope"] == "private"

    # 管理员把自己的公共项改成私有：owner 变为管理员本人，从此只对管理员可见
    gw.create_skill(
        {"id": "pub-skill", "name": "Pub Skill", "markdown": SKILL_MD}, user_id=ADMIN, can_manage=True
    )
    converted = gw.create_skill(
        {"id": "pub-skill", "name": "Pub Skill", "markdown": SKILL_MD, "scope": "private"},
        user_id=ADMIN,
        can_manage=True,
    )
    assert converted["scope"] == "private"
    assert converted["ownerUserId"] == ADMIN
    assert "pub-skill" not in _ids(gw.list_skills(user_id=ALICE)["items"])
    assert "pub-skill" in _ids(gw.list_skills(user_id=ADMIN)["items"])

    assert gw.delete_skill("alice-skill", user_id=ALICE)["removed"] is True
    assert "alice-skill" not in gw._skills


def test_skill_scope_filter_and_runtime_entries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gw = _gateway(tmp_path, monkeypatch)
    gw.create_skill({"id": "pub-skill", "name": "Pub Skill", "markdown": SKILL_MD}, user_id=ADMIN, can_manage=True)
    gw.create_skill({"id": "alice-skill", "name": "Alice Skill", "markdown": SKILL_MD}, user_id=ALICE)
    gw.create_skill({"id": "bob-skill", "name": "Bob Skill", "markdown": SKILL_MD}, user_id=BOB)
    # 历史记录缺 scope / owner 字段：按 public 处理，不迁移旧数据
    legacy_dir = tmp_path / "storage" / "skills" / "legacy-skill"
    legacy_dir.mkdir(parents=True)
    (legacy_dir / "SKILL.md").write_text(SKILL_MD, encoding="utf-8")
    gw._skills["legacy-skill"] = {
        "id": "legacy-skill",
        "name": "Legacy Skill",
        "enabled": True,
        "path": str(legacy_dir / "SKILL.md"),
    }

    # scope 过滤只在可见集合内生效
    assert _ids(gw.list_skills(user_id=ALICE, scope_filter="private")["items"]) == {"alice-skill"}
    assert _ids(gw.list_skills(user_id=ALICE, scope_filter="public")["items"]) == {"pub-skill", "legacy-skill"}
    assert _ids(gw.list_skills(user_id=ALICE)["items"]) == {"pub-skill", "legacy-skill", "alice-skill"}
    assert _ids(gw.list_skills(scope_filter="private")["items"]) == set()

    # 运行期：按 user_id 过滤；不传 user_id 只回 public（fail-closed）
    assert _ids(gw.list_active_skills_for_runtime(ALICE)) == {"pub-skill", "legacy-skill", "alice-skill"}
    assert _ids(gw.list_active_skills_for_runtime(BOB)) == {"pub-skill", "legacy-skill", "bob-skill"}
    assert _ids(gw.list_active_skills_for_runtime(ADMIN)) == {"pub-skill", "legacy-skill"}
    assert _ids(gw.list_active_skills_for_runtime()) == {"pub-skill", "legacy-skill"}
    # 他人私有的 Skill 不因管理员身份进入运行期；停用后本人也不再装配
    gw.toggle_skill("alice-skill", False, user_id=ALICE)
    assert "alice-skill" not in _ids(gw.list_active_skills_for_runtime(ALICE))

    # 私有且没有 owner 的脏记录：对任何人不可见、不可用
    gw._skills["orphan-skill"] = {
        "id": "orphan-skill",
        "name": "Orphan",
        "enabled": True,
        "scope": "private",
        "path": str(legacy_dir / "SKILL.md"),
    }
    assert "orphan-skill" not in _ids(gw.list_skills(user_id=ADMIN)["items"])
    assert "orphan-skill" not in _ids(gw.list_active_skills_for_runtime(ADMIN))


def test_skill_set_scope_switches_visibility_and_lists_follow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """行内切换可见范围：管理员公共 ↔ 私有双向可切，列表 / 运行期装配随之变化；目标值必须显式且合法。"""
    gw = _gateway(tmp_path, monkeypatch)
    gw.create_skill(
        {"id": "pub-skill", "name": "Pub Skill", "markdown": SKILL_MD}, user_id=ADMIN, can_manage=True
    )
    gw.create_skill(
        {"id": "admin-skill", "name": "Admin Skill", "markdown": SKILL_MD, "scope": "private"},
        user_id=ADMIN,
        can_manage=True,
    )
    assert _ids(gw.list_skills(user_id=ALICE)["items"]) == {"pub-skill"}
    assert _ids(gw.list_skills(user_id=ADMIN, scope_filter="private")["items"]) == {"admin-skill"}

    # 公共 → 私有：owner 记为操作的管理员本人；他人列表 / 详情 / 运行期装配立即看不到，管理员照旧可用
    to_private = gw.set_skill_scope("pub-skill", "private", user_id=ADMIN, can_manage=True)
    assert to_private["id"] == "pub-skill"
    assert to_private["scope"] == "private" and to_private["ownerUserId"] == ADMIN
    assert _ids(gw.list_skills(user_id=ALICE)["items"]) == set()
    assert _ids(gw.list_skills(user_id=ALICE, scope_filter="public")["items"]) == set()
    assert _ids(gw.list_skills(user_id=ADMIN, scope_filter="private")["items"]) == {"pub-skill", "admin-skill"}
    assert _ids(gw.list_active_skills_for_runtime(ALICE)) == set()
    assert _ids(gw.list_active_skills_for_runtime(ADMIN)) == {"pub-skill", "admin-skill"}
    _expect_error(
        lambda: gw.get_skill_detail("pub-skill", user_id=ALICE),
        code="skill_not_found",
        status=404,
    )
    assert gw.get_skill_detail("pub-skill", user_id=ADMIN)["ownerUserId"] == ADMIN

    # 私有 → 公共：owner 清空，所有人可见可用
    to_public = gw.set_skill_scope("admin-skill", "public", user_id=ADMIN, can_manage=True)
    assert to_public["scope"] == "public" and to_public["ownerUserId"] is None
    assert _ids(gw.list_skills(user_id=BOB)["items"]) == {"admin-skill"}
    assert _ids(gw.list_skills(user_id=ADMIN, scope_filter="private")["items"]) == {"pub-skill"}
    assert _ids(gw.list_active_skills_for_runtime(BOB)) == {"admin-skill"}
    assert gw._skills["admin-skill"]["ownerUserId"] is None

    # 归属与权限同 toggle / delete：owner 把私有改成公共 → 403；他人（含管理员）看不到 → 404，记录不变
    gw.create_skill({"id": "alice-skill", "name": "Alice Skill", "markdown": SKILL_MD}, user_id=ALICE)
    _expect_error(
        lambda: gw.set_skill_scope("alice-skill", "public", user_id=ALICE),
        code="public_item_forbidden",
        status=403,
    )
    _expect_error(
        lambda: gw.set_skill_scope("alice-skill", "public", user_id=ADMIN, can_manage=True),
        code="skill_not_found",
        status=404,
    )
    assert gw._skills["alice-skill"]["scope"] == "private"

    # 同值切换是幂等 no-op；非法值 / 空值 → 400 且不落库（置为 public 必须显式）；不存在的 id → 404
    assert gw.set_skill_scope("admin-skill", "public", user_id=ADMIN, can_manage=True)["scope"] == "public"

    def _invalid_scope(value: str) -> None:
        _expect_error(
            lambda: gw.set_skill_scope("admin-skill", value, user_id=ADMIN, can_manage=True),
            code="invalid_item_scope",
            status=400,
        )

    _invalid_scope("team")
    _invalid_scope("")
    assert gw._skills["admin-skill"]["scope"] == "public"
    _expect_error(
        lambda: gw.set_skill_scope("no-such-skill", "private", user_id=ADMIN, can_manage=True),
        code="skill_not_found",
        status=404,
    )


# ---------------------------------------------------------------------------
# 1. 网关层 · 外部 MCP
# ---------------------------------------------------------------------------

MCP_PAYLOAD = {"transport": "HTTP", "command": "https://mcp.example.com/mcp"}


def test_mcp_private_is_strictly_private_even_for_admin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gw = _gateway(tmp_path, monkeypatch)

    explicit = gw.add_external_mcp(
        {"id": "alice-mcp", "name": "Alice MCP", "scope": "private", **MCP_PAYLOAD}, user_id=ALICE
    )
    implicit = gw.add_external_mcp({"id": "alice-mcp-2", "name": "Alice MCP 2", **MCP_PAYLOAD}, user_id=ALICE)
    for rec in (explicit, implicit):
        assert rec["scope"] == "private"
        assert rec["ownerUserId"] == ALICE
        assert "authToken" not in rec

    # 列表与汇总都只按可见集合：他人 / 管理员 / 匿名既看不到条目也看不到计数
    assert {"alice-mcp", "alice-mcp-2"} <= _ids(gw.list_external_mcp(user_id=ALICE)["items"])
    for intruder in (BOB, ADMIN, ""):
        listed = gw.list_external_mcp(user_id=intruder)
        assert not {"alice-mcp", "alice-mcp-2"} & _ids(listed["items"])
        assert listed["summary"]["totalCount"] == 0

    # 全套读 / 写 / OAuth 入口对他人（含管理员）一律 404 mcp_not_found
    _connected(gw, "alice-mcp")

    def _deny_intruder(intruder: str) -> None:
        kwargs = {"user_id": intruder, "can_manage": True}
        _expect_error(
            lambda: gw.list_external_mcp_tools("alice-mcp", user_id=intruder),
            code="mcp_not_found",
            status=404,
        )
        _expect_error(
            lambda: gw.list_external_mcp_tools("alice-mcp", refresh=True, **kwargs),
            code="mcp_not_found",
            status=404,
        )
        _expect_error(
            lambda: gw.test_external_mcp("alice-mcp", user_id=intruder),
            code="mcp_not_found",
            status=404,
        )
        _expect_error(
            lambda: gw.update_external_mcp("alice-mcp", {"name": "X"}, **kwargs),
            code="mcp_not_found",
            status=404,
        )
        _expect_error(
            lambda: gw.toggle_external_mcp("alice-mcp", False, **kwargs),
            code="mcp_not_found",
            status=404,
        )
        _expect_error(
            lambda: gw.delete_external_mcp("alice-mcp", **kwargs),
            code="mcp_not_found",
            status=404,
        )
        _expect_error(
            lambda: gw.oauth_status("alice-mcp", user_id=intruder),
            code="mcp_not_found",
            status=404,
        )
        _expect_error(
            lambda: gw.start_external_mcp_oauth("alice-mcp", **kwargs),
            code="mcp_not_found",
            status=404,
        )
        _expect_error(
            lambda: gw.exchange_oauth_code("alice-mcp", {"code": "c"}, **kwargs),
            code="mcp_not_found",
            status=404,
        )
        _expect_error(
            lambda: gw.save_oauth_token("alice-mcp", {"accessToken": "t"}, **kwargs),
            code="mcp_not_found",
            status=404,
        )
        _expect_error(
            lambda: gw.disconnect_external_mcp_oauth("alice-mcp", **kwargs),
            code="mcp_not_found",
            status=404,
        )
        _expect_error(
            lambda: gw.invoke_external_mcp_tool("alice-mcp", "tool_read", user_id=intruder),
            code="mcp_not_found",
            status=404,
        )
        _expect_error(
            lambda: gw.ensure_external_mcp_callable("alice-mcp", user_id=intruder),
            code="mcp_not_found",
            status=404,
        )
        _expect_error(
            lambda: gw.ensure_external_mcp_visible("alice-mcp", user_id=intruder),
            code="mcp_not_found",
            status=404,
        )

    for intruder in (BOB, ADMIN):
        _deny_intruder(intruder)
    assert "alice-mcp" in gw._external_mcp
    assert gw._external_mcp["alice-mcp"]["enabled"] is True
    assert gw._external_mcp["alice-mcp"]["name"] == "Alice MCP"

    # 本人：可见、可读工具、可改、可存令牌、可开关
    assert [t["name"] for t in gw.list_external_mcp_tools("alice-mcp", user_id=ALICE)["tools"]] == ["tool_read"]
    renamed = gw.update_external_mcp("alice-mcp", {"name": "Alice MCP Renamed"}, user_id=ALICE)
    assert renamed["name"] == "Alice MCP Renamed"
    assert renamed["scope"] == "private"
    saved = gw.save_oauth_token("alice-mcp", {"accessToken": "tok-1", "expiresIn": 3600}, user_id=ALICE)
    assert saved["oauth"]["authorized"] is True
    assert gw.toggle_external_mcp("alice-mcp", False, user_id=ALICE)["enabled"] is False
    assert gw.disconnect_external_mcp_oauth("alice-mcp", user_id=ALICE)["oauth"]["authorized"] is False
    assert gw.delete_external_mcp("alice-mcp", user_id=ALICE)["removed"] is True


def test_mcp_public_requires_manage_permission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gw = _gateway(tmp_path, monkeypatch)

    _expect_error(
        lambda: gw.add_external_mcp({"id": "pub-mcp", "name": "Pub MCP", "scope": "public", **MCP_PAYLOAD}, user_id=ALICE),
        code="public_item_forbidden",
        status=403,
    )
    assert "pub-mcp" not in gw._external_mcp

    rec = gw.add_external_mcp({"id": "pub-mcp", "name": "Pub MCP", **MCP_PAYLOAD}, user_id=ADMIN, can_manage=True)
    assert rec["scope"] == "public"
    assert rec["ownerUserId"] is None
    for viewer in (ALICE, BOB, ADMIN, ""):
        assert "pub-mcp" in _ids(gw.list_external_mcp(user_id=viewer)["items"])

    # 公共项：无管理权限者可读（列表 / 工具 / 状态 / 测试入口），不可改 / 删 / 开关 / 存令牌 / 刷新
    _connected(gw, "pub-mcp")
    assert gw.list_external_mcp_tools("pub-mcp", user_id=ALICE)["total"] == 1
    assert gw.oauth_status("pub-mcp", user_id=ALICE)["oauth"]["authorized"] is False
    for fn in (
        lambda: gw.update_external_mcp("pub-mcp", {"name": "X"}, user_id=ALICE),
        lambda: gw.toggle_external_mcp("pub-mcp", False, user_id=ALICE),
        lambda: gw.delete_external_mcp("pub-mcp", user_id=ALICE),
        lambda: gw.save_oauth_token("pub-mcp", {"accessToken": "t"}, user_id=ALICE),
        lambda: gw.disconnect_external_mcp_oauth("pub-mcp", user_id=ALICE),
        lambda: gw.start_external_mcp_oauth("pub-mcp", user_id=ALICE),
        lambda: gw.list_external_mcp_tools("pub-mcp", refresh=True, user_id=ALICE),
        lambda: gw.add_external_mcp({"id": "pub-mcp", "name": "Hijack", **MCP_PAYLOAD}, user_id=ALICE),
    ):
        _expect_error(fn, code="public_item_forbidden", status=403)
    assert gw._external_mcp["pub-mcp"]["name"] == "Pub MCP"

    # 改 scope 需要管理权限：管理员把公共改成私有时 owner 记为管理员本人，从此他人不可见
    converted = gw.update_external_mcp(
        "pub-mcp", {"scope": "private"}, user_id=ADMIN, can_manage=True
    )
    assert converted["scope"] == "private"
    assert converted["ownerUserId"] == ADMIN
    assert "pub-mcp" not in _ids(gw.list_external_mcp(user_id=ALICE)["items"])
    assert "pub-mcp" in _ids(gw.list_external_mcp(user_id=ADMIN)["items"])
    # 管理员对公共项的常规开关照旧可用
    assert gw.toggle_external_mcp("pub-mcp", False, user_id=ADMIN, can_manage=True)["enabled"] is False


def test_mcp_scope_filter_and_runtime_entries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gw = _gateway(tmp_path, monkeypatch)
    gw.add_external_mcp({"id": "pub-mcp", "name": "Pub MCP", **MCP_PAYLOAD}, user_id=ADMIN, can_manage=True)
    gw.add_external_mcp({"id": "alice-mcp", "name": "Alice MCP", **MCP_PAYLOAD}, user_id=ALICE)
    gw.add_external_mcp({"id": "bob-mcp", "name": "Bob MCP", **MCP_PAYLOAD}, user_id=BOB)
    gw._external_mcp["legacy-mcp"] = {
        "id": "legacy-mcp",
        "name": "Legacy MCP",
        "enabled": True,
        "status": "已连接",
        "transport": "HTTP",
        "command": "https://mcp.example.com/legacy",
        "tools": [{"name": "tool_read"}],
    }
    for sid in ("pub-mcp", "alice-mcp", "bob-mcp"):
        _connected(gw, sid)

    # scope 过滤只过滤条目、不影响汇总；scopeFilter 原样回显
    alice_private = gw.list_external_mcp(user_id=ALICE, scope_filter="private")
    assert _ids(alice_private["items"]) == {"alice-mcp"}
    assert alice_private["scopeFilter"] == "private"
    # 汇总按整个可见集合统计（公共 2 个 + 本人私有 1 个），不随 scope 过滤变化
    assert alice_private["summary"]["totalCount"] == 3
    assert _ids(gw.list_external_mcp(user_id=ALICE, scope_filter="public")["items"]) == {"pub-mcp", "legacy-mcp"}
    assert _ids(gw.list_external_mcp(scope_filter="private")["items"]) == set()

    # 运行期装配：按 user_id 过滤；不传只回 public；配置里带 scope / ownerUserId
    def _cfg_ids(**kwargs: Any) -> set[str]:
        return _ids(gw.list_active_external_mcp_configs(**kwargs))

    assert _cfg_ids(user_id=ALICE) == {"pub-mcp", "legacy-mcp", "alice-mcp"}
    assert _cfg_ids(user_id=BOB) == {"pub-mcp", "legacy-mcp", "bob-mcp"}
    assert _cfg_ids(user_id=ADMIN) == {"pub-mcp", "legacy-mcp"}
    assert _cfg_ids() == {"pub-mcp", "legacy-mcp"}
    cfg = next(c for c in gw.list_active_external_mcp_configs(user_id=ALICE) if c["id"] == "alice-mcp")
    assert cfg["scope"] == "private"
    assert cfg["ownerUserId"] == ALICE

    tools, dispatch = gw.collect_active_mcp_tools(ALICE)
    assert {v["serverId"] for v in dispatch.values()} == {"pub-mcp", "legacy-mcp", "alice-mcp"}
    _, dispatch_anon = gw.collect_active_mcp_tools()
    assert {v["serverId"] for v in dispatch_anon.values()} == {"pub-mcp", "legacy-mcp"}

    # 使用点二次校验：装配后记录被改成他人私有 → 404；被停用 → mcp_disabled
    assert gw.ensure_external_mcp_callable("alice-mcp", user_id=ALICE) is None
    gw.toggle_external_mcp("alice-mcp", False, user_id=ALICE)
    _expect_error(
        lambda: gw.ensure_external_mcp_callable("alice-mcp", user_id=ALICE),
        code="mcp_disabled",
        status=400,
    )
    gw.toggle_external_mcp("alice-mcp", True, user_id=ALICE)
    gw._external_mcp["alice-mcp"]["ownerUserId"] = BOB
    _expect_error(
        lambda: gw.ensure_external_mcp_callable("alice-mcp", user_id=ALICE),
        code="mcp_not_found",
        status=404,
    )


# ---------------------------------------------------------------------------
# 2. 路由层（HTTP，真实登录态）
# ---------------------------------------------------------------------------


async def _login_member(
    admin: AsyncClient,
    client: AsyncClient,
    email: str,
    password: str,
    permissions: list[str] | None = None,
) -> str:
    """建一个成员角色并邀请登录，返回该用户的 user id。

    默认授予 project.view + ai.skill.manage + ai.mcp.manage：WHTEST-1076 后 Skill / MCP 清单读收口管理点，
    成员需持管理点才能读列表验证公共 / 私有可见性；仅 project.view 的读拒绝用显式 permissions 覆盖验证。
    """
    orgs = (await admin.get("/api/v1/organizations")).json()["items"]
    root_name = next((o["name"] for o in orgs if o.get("isRoot")), orgs[0]["name"])
    role_code = f"scope-member-{email.split('@')[0]}"
    role_resp = await admin.post(
        "/api/v1/roles",
        json={
            "code": role_code,
            "name": role_code,
            "permissions": permissions or ["project.view", "ai.skill.manage", "ai.mcp.manage"],
            "assignable": True,
        },
    )
    assert role_resp.status_code in (200, 201), role_resp.text
    invited = await admin.post(
        "/api/v1/users/invite",
        json={
            "email": email,
            "displayName": email.split("@")[0],
            "role": role_code,
            "orgName": root_name,
            "initialPassword": password,
        },
    )
    assert invited.status_code == 200, invited.text
    login = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert login.status_code == 200, login.text
    me = await client.get("/api/v1/auth/me")
    assert me.status_code == 200, me.text
    return str(me.json()["userId"])


@pytest.mark.asyncio
async def test_routes_enforce_scope_with_real_sessions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=True)

    async with (
        _new_client(app) as admin,
        _new_client(app) as alice,
        _new_client(app) as bob,
        _new_client(app) as carol,
    ):
        login_admin = await admin.post(
            "/api/v1/auth/login",
            json={"email": "admin@admin.com", "password": "123456"},
        )
        assert login_admin.status_code == 200, login_admin.text
        alice_uid = await _login_member(admin, alice, "scope-alice@example.com", "AlicePass#2026")
        await _login_member(admin, bob, "scope-bob@example.com", "BobPass#2026")
        await _login_member(
            admin, carol, "scope-carol@example.com", "CarolPass#2026", permissions=["project.view"]
        )

        # WHTEST-1076：仅 project.view 的成员读 Skill / MCP 清单被拒（读收口管理点）；持管理点的 alice/bob 放行。
        for path in ("/api/v1/ai/skills", "/api/v1/ai/mcp/external"):
            denied_read = await carol.get(path)
            assert denied_read.status_code == 403, denied_read.text
            assert denied_read.json()["code"] == "permission_denied"
            assert (await alice.get(path)).status_code == 200

        # ---- Skill ----
        created = await alice.post(
            "/api/v1/ai/skills",
            json={"id": "alice-skill", "name": "Alice Secret Skill", "markdown": SKILL_MD, "scope": "private"},
        )
        assert created.status_code == 200, created.text
        assert created.json()["scope"] == "private"
        assert created.json()["ownerUserId"] == alice_uid

        alice_list = (await alice.get("/api/v1/ai/skills")).json()
        assert "alice-skill" in _ids(alice_list["items"])
        bob_list = (await bob.get("/api/v1/ai/skills")).json()
        assert "alice-skill" not in _ids(bob_list["items"])
        admin_list = (await admin.get("/api/v1/ai/skills")).json()
        assert "alice-skill" not in _ids(admin_list["items"])

        for intruder in (bob, admin):
            detail = await intruder.get("/api/v1/ai/skills/alice-skill/detail")
            assert detail.status_code == 404
            assert detail.json()["code"] == "skill_not_found"
            files = await intruder.get("/api/v1/ai/skills/alice-skill/files", params={"path": "SKILL.md"})
            assert files.status_code == 404
            toggle = await intruder.post("/api/v1/ai/skills/alice-skill/toggle", json={"enabled": False})
            assert toggle.status_code == 404
            delete = await intruder.delete("/api/v1/ai/skills/alice-skill")
            assert delete.status_code == 404

        assert (await alice.get("/api/v1/ai/skills/alice-skill/detail")).status_code == 200
        assert (await alice.get("/api/v1/ai/skills/alice-skill/files", params={"path": "SKILL.md"})).status_code == 200
        toggled = await alice.post("/api/v1/ai/skills/alice-skill/toggle", json={"enabled": False})
        assert toggled.status_code == 200
        assert toggled.json()["enabled"] is False

        # 普通用户建公共 → 403 public_item_forbidden；管理员建公共 → 所有人可见
        forbidden = await carol.post(
            "/api/v1/ai/skills",
            json={"id": "pub-skill", "name": "Pub Skill", "markdown": SKILL_MD, "scope": "public"},
        )
        assert forbidden.status_code == 403
        assert forbidden.json()["code"] == "public_item_forbidden"
        pub = await admin.post(
            "/api/v1/ai/skills",
            json={"id": "pub-skill", "name": "Pub Skill", "markdown": SKILL_MD, "scope": "public"},
        )
        assert pub.status_code == 200, pub.text
        assert pub.json()["scope"] == "public"
        assert "pub-skill" in _ids((await bob.get("/api/v1/ai/skills")).json()["items"])
        assert (await bob.get("/api/v1/ai/skills/pub-skill/detail")).status_code == 200
        denied = await carol.delete("/api/v1/ai/skills/pub-skill")
        assert denied.status_code == 403
        assert denied.json()["code"] == "public_item_forbidden"

        # scope=private 过滤只回本人的私有项
        only_private = (await alice.get("/api/v1/ai/skills", params={"scope": "private"})).json()
        assert _ids(only_private["items"]) == {"alice-skill"}
        deleted = await alice.delete("/api/v1/ai/skills/alice-skill")
        assert deleted.status_code == 200

        # ---- 外部 MCP ----
        # 平台自带的历史 MCP 记录（缺 scope 字段 → public）对所有人可见，作为基线总数
        base_total = (await bob.get("/api/v1/ai/mcp/external")).json()["summary"]["totalCount"]
        assert base_total == (await admin.get("/api/v1/ai/mcp/external")).json()["summary"]["totalCount"]

        created_mcp = await alice.post(
            "/api/v1/ai/mcp/external",
            json={"id": "alice-mcp", "name": "Alice Secret MCP", "scope": "private", **MCP_PAYLOAD},
        )
        assert created_mcp.status_code == 200, created_mcp.text
        assert created_mcp.json()["scope"] == "private"
        assert created_mcp.json()["ownerUserId"] == alice_uid
        assert "authToken" not in created_mcp.json()

        assert "alice-mcp" in _ids((await alice.get("/api/v1/ai/mcp/external")).json()["items"])
        assert (await alice.get("/api/v1/ai/mcp/external")).json()["summary"]["totalCount"] == base_total + 1
        for intruder in (bob, admin):
            listed = (await intruder.get("/api/v1/ai/mcp/external")).json()
            assert "alice-mcp" not in _ids(listed["items"])
            assert listed["summary"]["totalCount"] == base_total
            tools = await intruder.get("/api/v1/ai/mcp/external/alice-mcp/tools")
            assert tools.status_code == 404
            assert tools.json()["code"] == "mcp_not_found"
            status = await intruder.get("/api/v1/ai/mcp/external/alice-mcp/oauth/status")
            assert status.status_code == 404
            toggle = await intruder.post("/api/v1/ai/mcp/external/alice-mcp/toggle", json={"enabled": False})
            assert toggle.status_code == 404
            delete = await intruder.delete("/api/v1/ai/mcp/external/alice-mcp")
            assert delete.status_code == 404
        assert (await alice.get("/api/v1/ai/mcp/external/alice-mcp/tools")).status_code == 200
        assert (await alice.post("/api/v1/ai/mcp/external/alice-mcp/toggle", json={"enabled": False})).status_code == 200

        forbidden_mcp = await carol.post(
            "/api/v1/ai/mcp/external",
            json={"id": "pub-mcp", "name": "Pub MCP", "scope": "public", **MCP_PAYLOAD},
        )
        assert forbidden_mcp.status_code == 403
        assert forbidden_mcp.json()["code"] == "public_item_forbidden"
        pub_mcp = await admin.post(
            "/api/v1/ai/mcp/external",
            json={"id": "pub-mcp", "name": "Pub MCP", **MCP_PAYLOAD},
        )
        assert pub_mcp.status_code == 200, pub_mcp.text
        assert pub_mcp.json()["scope"] == "public"
        assert "pub-mcp" in _ids((await bob.get("/api/v1/ai/mcp/external")).json()["items"])
        only_private_mcp = (await alice.get("/api/v1/ai/mcp/external", params={"scope": "private"})).json()
        assert _ids(only_private_mcp["items"]) == {"alice-mcp"}

        # ---- 全局搜索只搜可见项 ----
        alice_search = (await alice.get("/api/v1/search", params={"q": "alice secret"})).json()
        assert "alice-mcp" in _ids(alice_search["mcpServers"])
        bob_search = (await bob.get("/api/v1/search", params={"q": "alice secret"})).json()
        assert "alice-mcp" not in _ids(bob_search["mcpServers"])
        admin_search = (await admin.get("/api/v1/search", params={"q": "alice secret"})).json()
        assert "alice-mcp" not in _ids(admin_search["mcpServers"])
        # 公共项所有人都能搜到
        assert "pub-mcp" in _ids((await bob.get("/api/v1/search", params={"q": "pub mcp"})).json()["mcpServers"])
        assert "alice-skill" not in _ids((await bob.get("/api/v1/search", params={"q": "alice"})).json()["skills"])


@pytest.mark.asyncio
async def test_skill_scope_route_switches_visibility_with_real_sessions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """POST /api/v1/ai/skills/{id}/scope：owner 改成公共 403、他人私有 404、管理员双向可切且列表随之变化。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=True)

    async with (
        _new_client(app) as admin,
        _new_client(app) as alice,
        _new_client(app) as bob,
        _new_client(app) as carol,
    ):
        login_admin = await admin.post(
            "/api/v1/auth/login", json={"email": "admin@admin.com", "password": "123456"}
        )
        assert login_admin.status_code == 200, login_admin.text
        alice_uid = await _login_member(admin, alice, "scope-alice@example.com", "AlicePass#2026")
        await _login_member(admin, bob, "scope-bob@example.com", "BobPass#2026")
        await _login_member(
            admin, carol, "scope-carol@example.com", "CarolPass#2026", permissions=["project.view"]
        )

        # WHTEST-1076：仅 project.view 读 Skill 清单被拒；持 ai.skill.manage 的成员放行。
        denied_read = await carol.get("/api/v1/ai/skills")
        assert denied_read.status_code == 403 and denied_read.json()["code"] == "permission_denied"
        assert (await alice.get("/api/v1/ai/skills")).status_code == 200

        created = await alice.post(
            "/api/v1/ai/skills",
            json={"id": "alice-skill", "name": "Alice Secret Skill", "markdown": SKILL_MD, "scope": "private"},
        )
        assert created.status_code == 200, created.text
        assert created.json()["ownerUserId"] == alice_uid

        # 普通用户（仅 project.view、非管理）把自己的私有改成公共 → 403 public_item_forbidden，记录不变；
        # 同值切换是本人可用的 no-op（写响应回记录；读详情已收口管理点，故不再由非管理本人读）。
        carol_created = await carol.post(
            "/api/v1/ai/skills",
            json={"id": "carol-skill", "name": "Carol Secret Skill", "markdown": SKILL_MD},
        )
        assert carol_created.status_code == 200, carol_created.text
        carol_uid = carol_created.json()["ownerUserId"]
        denied = await carol.post("/api/v1/ai/skills/carol-skill/scope", json={"scope": "public"})
        assert denied.status_code == 403 and denied.json()["code"] == "public_item_forbidden"
        kept = await carol.post("/api/v1/ai/skills/carol-skill/scope", json={"scope": "private"})
        assert kept.status_code == 200, kept.text
        assert kept.json()["scope"] == "private" and kept.json()["ownerUserId"] == carol_uid

        # 他人私有（含管理员）→ 404 skill_not_found；不存在的 id 同口径
        for intruder in (bob, admin):
            resp = await intruder.post("/api/v1/ai/skills/alice-skill/scope", json={"scope": "public"})
            assert resp.status_code == 404 and resp.json()["code"] == "skill_not_found"
        missing = await admin.post("/api/v1/ai/skills/no-such-skill/scope", json={"scope": "private"})
        assert missing.status_code == 404 and missing.json()["code"] == "skill_not_found"

        # 公共项：普通用户切换 → 403；管理员公共 → 私有后他人列表立即消失，改回公共后恢复
        pub = await admin.post(
            "/api/v1/ai/skills",
            json={"id": "pub-skill", "name": "Pub Skill", "markdown": SKILL_MD, "scope": "public"},
        )
        assert pub.status_code == 200, pub.text
        assert "pub-skill" in _ids((await bob.get("/api/v1/ai/skills")).json()["items"])
        forbidden = await carol.post("/api/v1/ai/skills/pub-skill/scope", json={"scope": "private"})
        assert forbidden.status_code == 403 and forbidden.json()["code"] == "public_item_forbidden"
        switched = await admin.post("/api/v1/ai/skills/pub-skill/scope", json={"scope": "private"})
        assert switched.status_code == 200, switched.text
        assert switched.json()["scope"] == "private" and switched.json()["ownerUserId"]
        assert "pub-skill" not in _ids((await bob.get("/api/v1/ai/skills")).json()["items"])
        admin_private = (await admin.get("/api/v1/ai/skills", params={"scope": "private"})).json()
        assert "pub-skill" in _ids(admin_private["items"])
        restored = await admin.post("/api/v1/ai/skills/pub-skill/scope", json={"scope": "public"})
        assert restored.status_code == 200, restored.text
        assert restored.json()["ownerUserId"] is None
        assert "pub-skill" in _ids((await bob.get("/api/v1/ai/skills")).json()["items"])

        # 非法值 → 400 invalid_item_scope，记录保持 public
        invalid = await admin.post("/api/v1/ai/skills/pub-skill/scope", json={"scope": "team"})
        assert invalid.status_code == 400 and invalid.json()["code"] == "invalid_item_scope"
        bob_public = (await bob.get("/api/v1/ai/skills", params={"scope": "public"})).json()
        assert "pub-skill" in _ids(bob_public["items"])


# ---------------------------------------------------------------------------
# 3. 运行期桥接：按当前用户装配 + 使用点二次校验
# ---------------------------------------------------------------------------


def _seed_runtime_items(gw: CoreAiGatewayService) -> None:
    gw.create_skill(
        {"id": "pub-skill", "name": "Pub Skill", "markdown": skill_md("Pub Skill")},
        user_id=ADMIN,
        can_manage=True,
    )
    gw.create_skill(
        {"id": "alice-skill", "name": "Alice Skill", "markdown": skill_md("Alice Skill")},
        user_id=ALICE,
    )
    gw.add_external_mcp({"id": "pub-mcp", "name": "Pub MCP", **MCP_PAYLOAD}, user_id=ADMIN, can_manage=True)
    gw.add_external_mcp({"id": "alice-mcp", "name": "Alice MCP", **MCP_PAYLOAD}, user_id=ALICE)
    for sid in ("pub-mcp", "alice-mcp"):
        _connected(gw, sid)


@pytest.mark.asyncio
async def test_runtime_bridges_assemble_only_visible_items(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gw = _gateway(tmp_path, monkeypatch)
    _seed_runtime_items(gw)

    # SkillLoader：带当前用户 → 公共 + 本人私有；不带 → 只回公共
    alice_loader = WHartTestSkillLoader(ai_gateway=gw, current_user_resolver=lambda: ALICE)
    assert {s.name for s in await alice_loader.list_skills()} == {"Pub Skill", "Alice Skill"}
    anon_loader = WHartTestSkillLoader(ai_gateway=gw)
    assert {s.name for s in await anon_loader.list_skills()} == {"Pub Skill"}

    # MCP 客户端：带当前用户 → 公共 + 本人私有；不带 → 只回公共；client 记住用户供调用时复核
    def _client_ids(**kwargs: Any) -> set[str]:
        return {c.server_id for c in build_external_mcp_clients(
            ai_gateway=gw, approval_config={}, tool_meta={}, **kwargs
        )}

    assert _client_ids(current_user_resolver=lambda: ALICE) == {"pub-mcp", "alice-mcp"}
    assert _client_ids(current_user_resolver=lambda: BOB) == {"pub-mcp"}
    assert _client_ids() == {"pub-mcp"}
    # WHTEST-1083：当前用户没有任何可见项目时 fail-closed——未绑定项目的 MCP/Skill 对所有用户
    # 不可调用（此前空项目会放行公共项，造成未加入任何项目的用户越权调用）。
    scopes = ChatToolScopes(projects=(), user_id=ALICE)
    assert _client_ids(project_tool_scopes=scopes) == set()
    scope_loader = WHartTestSkillLoader(ai_gateway=gw, project_tool_scopes=scopes)
    assert {s.name for s in await scope_loader.list_skills()} == set()

    # 经 toolkit 装配：空项目作用域下技能与外部 MCP 均不装配（fail-closed）
    built = build_agent_toolkit(tool_bus=None, ai_gateway=gw, project_tool_scopes=scopes)
    assert built.skill_loader is None
    assert {c.server_id for c in built.toolkit.tool_groups[0].mcps} == set()

    clients = build_external_mcp_clients(
        ai_gateway=gw,
        approval_config={},
        tool_meta={},
        current_user_resolver=lambda: ALICE,
    )
    alice_client = next(c for c in clients if c.server_id == "alice-mcp")
    assert alice_client._user_id == ALICE


class _ScopeFakeGateway:
    """只认 user_id 的假网关：私有项只对 owner 返回，并记下每次装配拿到的 user_id（证明接线生效）。"""

    def __init__(self, skill_dirs: dict[str, Path]) -> None:
        self._skill_dirs = skill_dirs
        self.seen_user_ids: list[str] = []

    def _entries(self, user_id: str) -> list[dict[str, str]]:
        self.seen_user_ids.append(user_id)
        ids = ["pub-skill"] + (["alice-skill"] if user_id == ALICE else [])
        return [
            {
                "id": sid,
                "name": sid,
                "description": "",
                "dir": str(self._skill_dirs[sid]),
                "skillMdPath": str(self._skill_dirs[sid] / "SKILL.md"),
            }
            for sid in ids
        ]

    def _configs(self, user_id: str) -> list[dict[str, Any]]:
        self.seen_user_ids.append(user_id)
        ids = ["pub-mcp"] + (["alice-mcp"] if user_id == ALICE else [])
        return [
            {"id": sid, "name": sid, "transport": "HTTP", "url": f"https://mcp.example.com/{sid}"}
            for sid in ids
        ]

    def list_active_skills_for_runtime(self, user_id: str = "") -> list[dict[str, str]]:
        return self._entries(user_id)

    def list_active_external_mcp_configs(self, user_id: str = "") -> list[dict[str, Any]]:
        return self._configs(user_id)


@pytest.mark.asyncio
async def test_toolkit_wires_current_user_into_skill_and_mcp_assembly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """build_agent_toolkit 必须把 current_user_resolver 透传给 SkillLoader 与 MCP 装配（两处接线）。"""
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    skill_dirs: dict[str, Path] = {}
    for sid, name in (("pub-skill", "Pub Skill"), ("alice-skill", "Alice Skill")):
        skill_dirs[sid] = tmp_path / "skills" / sid
        skill_dirs[sid].mkdir(parents=True)
        (skill_dirs[sid] / "SKILL.md").write_text(skill_md(name), encoding="utf-8")

    # owner：装配结果包含自己的私有 Skill / MCP
    owner_gw = _ScopeFakeGateway(skill_dirs)
    built_owner = build_agent_toolkit(
        tool_bus=None, ai_gateway=owner_gw, current_user_resolver=lambda: ALICE
    )
    assert built_owner.skill_loader is not None
    assert {s.name for s in await built_owner.skill_loader.list_skills()} == {"Pub Skill", "Alice Skill"}
    assert {c.server_id for c in built_owner.toolkit.tool_groups[0].mcps} == {"pub-mcp", "alice-mcp"}
    assert owner_gw.seen_user_ids and set(owner_gw.seen_user_ids) == {ALICE}

    # 另一个用户：同样只拿到公共项（fail-closed 正向验证）
    other_gw = _ScopeFakeGateway(skill_dirs)
    built_other = build_agent_toolkit(
        tool_bus=None, ai_gateway=other_gw, current_user_resolver=lambda: BOB
    )
    assert built_other.skill_loader is not None
    assert {s.name for s in await built_other.skill_loader.list_skills()} == {"Pub Skill"}
    assert {c.server_id for c in built_other.toolkit.tool_groups[0].mcps} == {"pub-mcp"}
    assert other_gw.seen_user_ids and set(other_gw.seen_user_ids) == {BOB}

    # 不传 resolver：网关收到空 user_id → 只回公共项
    anon_gw = _ScopeFakeGateway(skill_dirs)
    built_anon = build_agent_toolkit(tool_bus=None, ai_gateway=anon_gw)
    assert built_anon.skill_loader is not None
    assert {s.name for s in await built_anon.skill_loader.list_skills()} == {"Pub Skill"}
    assert {c.server_id for c in built_anon.toolkit.tool_groups[0].mcps} == {"pub-mcp"}


@pytest.mark.asyncio
async def test_mcp_tool_call_rechecks_visibility_at_use_site(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw = _gateway(tmp_path, monkeypatch)
    _seed_runtime_items(gw)
    called: list[str] = []

    async def _next_handler(**_kwargs: Any) -> AsyncGenerator[Any, None]:
        called.append("called")
        yield None  # pragma: no cover - 被拒路径不应到达这里

    fake_tool = SimpleNamespace(name="mcp__alice-mcp__tool_read")

    async def _collect(middleware: MCPUsageMiddleware) -> list[Any]:
        chunks: list[Any] = []
        async for chunk in middleware.on_tool_call(fake_tool, {}, _next_handler):
            chunks.append(chunk)
        return chunks

    ok_mw = MCPUsageMiddleware(
        ai_gateway=gw, server_id="alice-mcp", raw_tool_name="tool_read", rule_keys=("k",), user_id=ALICE
    )
    await _collect(ok_mw)
    assert called == ["called"]

    # 装配后记录被改成他人私有：调用前二次校验 → ERROR 块，绝不外发
    gw._external_mcp["alice-mcp"]["ownerUserId"] = BOB
    hijacked = MCPUsageMiddleware(
        ai_gateway=gw, server_id="alice-mcp", raw_tool_name="tool_read", rule_keys=("k",), user_id=ALICE
    )
    chunks = await _collect(hijacked)
    assert called == ["called"]
    assert len(chunks) == 1
    assert chunks[0].state == ToolResultState.ERROR
    assert "mcp_not_found" in str(chunks[0].content[0].text)

    # 匿名装配（user_id 为空）只能用公共项：私有项即使 owner 是自己也调不了
    gw._external_mcp["alice-mcp"]["ownerUserId"] = ALICE
    anon_mw = MCPUsageMiddleware(
        ai_gateway=gw, server_id="alice-mcp", raw_tool_name="tool_read", rule_keys=("k",), user_id=""
    )
    anon_chunks = await _collect(anon_mw)
    assert called == ["called"]
    assert anon_chunks[0].state == ToolResultState.ERROR
