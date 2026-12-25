"""WHTEST-1166 回归：`wharttest__skill_install` 的存在性探针不再为无管理权限的调用付 IO。

根因：重装未显式传 scope 时，工具层一律先调 `get_skill_detail` 探「技能是否已存在（对当前用户可见）」，
而它会跑 `summarize_skill_files` 的技能目录文件清单扫描。对**无管理权限**的调用者，探针的结论不改变
任何结果（服务层是真实边界）：
- 新装：服务层对无管理权限者的缺省本就是 private，探针「不存在 → private」等价于直接传 private；
- 本人私有重装：显式 private 等于沿用当前范围与归属；
- 公共技能重装 / 他人私有：无论传什么都先被服务层 403 / 404。
所以无管理权限时直接传 private、不探针。有管理权限时仍需探针：新装必须保守落 private，而已存在的
公共技能要传 None 沿用（WHTEST-1089），两者只能靠存在性区分。
"""

from __future__ import annotations

import io
import json
import zipfile
from typing import Any

import pytest
from wharttest_ai import SKILL_INSTALL_TOOL_NAME, build_agent_toolkit
from wharttest_ai.skill_admin_tools import build_skill_admin_tools
from wharttest_contracts import ServiceError
from wharttest_services import ai_gateway as ai_gateway_module
from wharttest_services.ai_gateway import CoreAiGatewayService

_SKILL_MD = """---
name: api-automation
description: 接口自动化管理工具
version: 1.5.0
---

# API Automation
"""

_SKILL = "test--api-automation"


def _skill_zip() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("api-automation/SKILL.md", _SKILL_MD)
    return buffer.getvalue()


class _FakeStoreClient:
    """网关层 fake SkillHub 客户端：详情 + 包下载，不出网。"""

    def __init__(self, *, base_url: str | None = None, token: str | None = None, **_: Any) -> None:
        pass

    def list_namespaces(self) -> list[dict[str, str]]:
        return [{"slug": "test", "label": "测试与自动化", "description": ""}]

    def get_skill(self, slug: str) -> dict[str, Any]:
        return {
            "skill": {
                "slug": slug,
                "displayName": "api-automation",
                "summary": "接口自动化管理工具",
            },
            "latestVersion": {"version": "1.5.0"},
            "owner": None,
            "moderation": {},
        }

    def download_version(self, slug: str, version: str) -> bytes:
        return _skill_zip()


@pytest.fixture
def gateway(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Any:
    """真实 AiGateway（内存模式，不落盘、不联网）+ fake SkillHub；记录每次 get_skill_detail 探针。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.delenv("WHARTTEST_SKILLHUB_TOKEN", raising=False)
    monkeypatch.setattr(ai_gateway_module, "SkillHubClient", _FakeStoreClient)
    gw = CoreAiGatewayService()
    probes: list[str] = []
    real_detail = gw.get_skill_detail

    def _detail(skill_id: str, **kwargs: Any) -> Any:
        probes.append(skill_id)
        return real_detail(skill_id, **kwargs)

    monkeypatch.setattr(gw, "get_skill_detail", _detail, raising=False)
    gw.probes = probes  # type: ignore[attr-defined]
    gw.real_detail = real_detail  # type: ignore[attr-defined]
    return gw


def _toolkit(gateway: Any, user: str, *, can_manage: bool) -> Any:
    return build_agent_toolkit(
        ai_gateway=gateway,
        current_user_resolver=lambda: user,
        can_manage_skills_resolver=lambda: can_manage,
    )


async def _call(built_or_tools: Any, **kwargs: Any) -> dict[str, Any]:
    if isinstance(built_or_tools, list):
        # build_skill_admin_tools 返回的是 ToolDefinition：直接以 Pydantic 入参调 handler。
        definition = next(t for t in built_or_tools if t.name == SKILL_INSTALL_TOOL_NAME)
        return json.loads(str(await definition.handler(definition.input_model(**kwargs))))
    tool = next(
        t for t in built_or_tools.toolkit.tool_groups[0].tools if t.name == SKILL_INSTALL_TOOL_NAME
    )
    chunk = await tool.call(**kwargs)
    first = chunk.content[0]
    return json.loads(
        str(first.get("text") if isinstance(first, dict) else getattr(first, "text", ""))
    )


@pytest.mark.asyncio
async def test_non_manager_new_install_skips_the_existence_probe(gateway: Any) -> None:
    """普通成员装一个不存在的技能：结果仍是保守的 private，但不再跑文件清单扫描探针。"""
    seen: list[dict[str, Any]] = []
    real = gateway.install_from_skill_store

    def _spy(skill_id: str, **kwargs: Any) -> Any:
        seen.append({"skill_id": skill_id, **kwargs})
        return real(skill_id, **kwargs)

    gateway.install_from_skill_store = _spy
    data = await _call(_toolkit(gateway, "u-alice", can_manage=False), skillId=_SKILL)
    assert data["ok"] is True and data["scope"] == "private"
    assert seen[-1]["scope"] == "private" and seen[-1]["can_manage"] is False
    assert gateway.probes == [], "无管理权限时存在性探针不改变结论，不应再调用 get_skill_detail"
    record = gateway.real_detail(_SKILL, user_id="u-alice")
    assert record["scope"] == "private" and record["ownerUserId"] == "u-alice"


@pytest.mark.asyncio
async def test_non_manager_outcomes_are_unchanged_without_the_probe(gateway: Any) -> None:
    """权限正反例（走真实服务层）：本人私有沿用、公共 403、他人私有 404，全程不探针。"""
    gateway.install_from_skill_store(_SKILL, user_id="u-admin", can_manage=True, scope="public")
    gateway.install_from_skill_store(
        "test--secret", user_id="u-carol", can_manage=False, scope="private"
    )
    gateway.install_from_skill_store(
        "dev--mine", user_id="u-bob", can_manage=False, scope="private"
    )
    member = _toolkit(gateway, "u-bob", can_manage=False)

    mine = await _call(member, skillId="dev--mine")
    assert mine["ok"] is True and mine["scope"] == "private"
    assert gateway.real_detail("dev--mine", user_id="u-bob")["ownerUserId"] == "u-bob"

    public = await _call(member, skillId=_SKILL)
    assert public["ok"] is False and public["code"] == "public_item_forbidden"
    rec = gateway.real_detail(_SKILL, user_id="u-admin")
    assert rec["scope"] == "public" and rec["ownerUserId"] is None

    invisible = await _call(member, skillId="test--secret")
    assert invisible["ok"] is False and invisible["code"] == "skill_not_found"
    assert gateway.real_detail("test--secret", user_id="u-carol")["ownerUserId"] == "u-carol"
    assert gateway.probes == []


@pytest.mark.asyncio
async def test_manager_still_probes_because_new_and_existing_differ(gateway: Any) -> None:
    """有管理权限时探针不可省：新装要保守落 private，已存在的公共技能要传 None 沿用（WHTEST-1089）。"""
    seen: list[dict[str, Any]] = []
    real = gateway.install_from_skill_store

    def _spy(skill_id: str, **kwargs: Any) -> Any:
        seen.append({"skill_id": skill_id, **kwargs})
        return real(skill_id, **kwargs)

    gateway.install_from_skill_store = _spy
    admin = _toolkit(gateway, "u-admin", can_manage=True)

    fresh = await _call(admin, skillId=_SKILL)
    assert fresh["ok"] is True and fresh["scope"] == "private"
    assert seen[-1]["scope"] == "private"
    assert gateway.probes == [_SKILL]

    gateway.set_skill_scope(_SKILL, "public", user_id="u-admin", can_manage=True)
    gateway.probes.clear()
    reinstall = await _call(admin, skillId=_SKILL)
    assert reinstall["ok"] is True and reinstall["scope"] == "public"
    assert seen[-1]["scope"] is None
    assert gateway.probes == [_SKILL], "管理员重装仍需一次存在性探针"


class _RecordingGateway:
    """最小网关替身：只记录调用顺序，钉住「谁会触发探针」的工具层契约。"""

    def __init__(self, *, existing: bool) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.existing = existing

    def list_skill_store(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("list_skill_store", kwargs))
        return {"items": [], "total": 0, "categories": []}

    def get_skill_detail(self, skill_id: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("get_skill_detail", {"skill_id": skill_id, **kwargs}))
        if not self.existing:
            raise ServiceError("skill_not_found", "技能不存在或已卸载。", http_status=404)
        return {"id": skill_id, "scope": "public", "ownerUserId": None}

    async def install_from_skill_store(self, skill_id: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("install_from_skill_store", {"skill_id": skill_id, **kwargs}))
        return {
            "id": skill_id,
            "name": skill_id,
            "version": "1.0.0",
            "scope": kwargs.get("scope") or "public",
            "ownerUserId": None,
        }

    def delete_skill(self, skill_id: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("delete_skill", {"skill_id": skill_id, **kwargs}))
        return {}


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [True, False])
async def test_tool_call_sequence_per_permission(existing: bool) -> None:
    """工具层契约：成员 = 只调安装（显式 private）；管理员 = 探针一次 + 安装（按存在性决定 scope）。"""
    member_gw = _RecordingGateway(existing=existing)
    member_tools = build_skill_admin_tools(
        ai_gateway=member_gw,
        current_user_resolver=lambda: "u-alice",
        can_manage_resolver=lambda: False,
    )
    admin_gw = _RecordingGateway(existing=existing)
    admin_tools = build_skill_admin_tools(
        ai_gateway=admin_gw,
        current_user_resolver=lambda: "u-admin",
        can_manage_resolver=lambda: True,
    )
    assert [t.name for t in member_tools] == [t.name for t in admin_tools]

    member_data = await _call(member_tools, skillId=_SKILL)
    assert member_data["ok"] is True
    assert [name for name, _ in member_gw.calls] == ["install_from_skill_store"]
    assert member_gw.calls[0][1]["scope"] == "private"
    assert member_gw.calls[0][1]["can_manage"] is False

    admin_data = await _call(admin_tools, skillId=_SKILL)
    assert admin_data["ok"] is True
    assert [name for name, _ in admin_gw.calls] == ["get_skill_detail", "install_from_skill_store"]
    assert admin_gw.calls[0][1]["user_id"] == "u-admin", "探针必须以当前用户身份判可见性"
    assert admin_gw.calls[1][1]["scope"] is (None if existing else "private")
    assert admin_gw.calls[1][1]["can_manage"] is True
