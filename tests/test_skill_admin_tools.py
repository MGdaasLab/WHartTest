"""技能管理内置工具：技能商店查找 / 安装 / 卸载（AI 自己装 / 卸 Skill，写操作默认人工审批）。

覆盖：
1. 三个工具注册进平台工具集、spec 的 approval / category / risk 正确，并出现在工具审批清单里可按名配规则；
2. wharttest__skill_store_search：网关返回 2 条 → 精简输出；超过 20 条截断；未配置 → 可读错误且不泄露令牌与堆栈；
3. wharttest__skill_install：以当前用户与 can_manage 调 install_from_skill_store，新装缺省 private；
   重装已存在技能未显式传 scope → 传 None 沿用既有范围（WHTEST-1089：公共技能不被静默降为私有）；
   public 被拒 → 原样回传 code / message；非法 skillId 不触达网关；
4. wharttest__skill_uninstall：调用 delete_skill，404 / 403 映射成可读结果；
5. 审批：默认策略「写操作需审批」下两个写工具的决策为 ASK，子智能体非交互上下文 fail-closed 为 DENY；
6. 端到端：对话里触发安装 → 挂起审批 → 放行后以服务端判定的 can_manage 执行。
"""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest
from agentscope.permission import PermissionBehavior
from httpx import ASGITransport, AsyncClient
from wharttest_ai import (
    SKILL_ADMIN_TOOL_NAMES,
    SKILL_ADMIN_WRITE_TOOL_NAMES,
    SKILL_INSTALL_TOOL_NAME,
    SKILL_STORE_SEARCH_TOOL_NAME,
    SKILL_UNINSTALL_TOOL_NAME,
    DefaultAgentScopeRunner,
    build_agent_toolkit,
    list_builtin_tool_metadata,
)
from wharttest_ai.skill_admin_tools import build_skill_admin_tools
from wharttest_ai.toolkit_bridge import BuiltToolkit, resolve_tool_permission
from wharttest_contracts import ServiceError
from wharttest_server import create_app
from wharttest_services import ai_gateway as ai_gateway_module
from wharttest_services.ai_gateway import CoreAiGatewayService

# 模拟 SkillHub 令牌：任何工具返回里都不允许出现它，也不允许出现 Bearer / Authorization / Traceback。
SECRET_TOKEN = "shub-secret-7f3a9c1e"

STORE_ITEMS: list[dict[str, Any]] = [
    {
        "id": "test--api-automation",
        "name": "API 自动化",
        "description": "按 OpenAPI 文档生成接口自动化用例并执行",
        "version": "1.4.2",
        "author": "test",
        "category": "test",
        "categoryLabel": "测试",
        "tags": ["api", "automation"],
        "downloads": 321,
        "installed": False,
    },
    {
        "id": "dev--code-review",
        "name": "代码评审",
        "description": "合并前自动评审变更",
        "version": "0.9.0",
        "author": "dev",
        "category": "dev",
        "categoryLabel": "研发",
        "tags": ["review"],
        "downloads": 12,
        "installed": True,
    },
]

INSTALLED_RECORD: dict[str, Any] = {
    "id": "test--api-automation",
    "name": "API 自动化",
    "version": "1.4.2",
    "enabled": True,
    "scope": "private",
    "ownerUserId": "u-alice",
    "path": "/tmp/skills/test--api-automation",
    "fileCount": 3,
    "scriptCount": 1,
}

PUBLIC_FORBIDDEN_MESSAGE = "仅管理权限持有者可创建或修改公共条目"
NOT_CONFIGURED_MESSAGE = (
    "尚未配置 SkillHub 访问令牌：请在 Skills 市场的 SkillHub 配置里填写访问令牌"
    "（SkillHub 账号设置中生成）。环境变量 WHARTTEST_SKILLHUB_TOKEN 仅作备用。"
)


class _GatewayProbe:
    """替换网关的三个技能服务方法：记录调用参数、按预设返回或抛 ServiceError，不联网。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.store_result: Any = {"items": STORE_ITEMS, "total": len(STORE_ITEMS), "categories": []}
        self.store_error: ServiceError | Exception | None = None
        self.install_result: Any = dict(INSTALLED_RECORD)
        self.install_error: ServiceError | None = None
        self.delete_error: ServiceError | None = None
        # 令牌只存在于网关对象上，工具层不得把它带进返回。
        self._skillhub_token = SECRET_TOKEN

    def list_skill_store(self, **kwargs: Any) -> Any:
        self.calls.append(("list_skill_store", kwargs))
        if self.store_error is not None:
            raise self.store_error
        return self.store_result

    async def install_from_skill_store(self, skill_id: str, **kwargs: Any) -> Any:
        self.calls.append(("install_from_skill_store", {"skill_id": skill_id, **kwargs}))
        if self.install_error is not None:
            raise self.install_error
        return self.install_result

    def delete_skill(self, skill_id: str, **kwargs: Any) -> Any:
        self.calls.append(("delete_skill", {"skill_id": skill_id, **kwargs}))
        if self.delete_error is not None:
            raise self.delete_error
        return {"deleted": skill_id, "removed": True}


def _chunk_text(chunk: Any) -> str:
    first = chunk.content[0]
    if isinstance(first, dict):
        return str(first.get("text") or "")
    return str(getattr(first, "text", ""))


def _tool(built: BuiltToolkit, name: str):
    return next(t for t in built.toolkit.tool_groups[0].tools if t.name == name)


async def _call(built: BuiltToolkit, name: str, **kwargs: Any) -> tuple[dict[str, Any], str]:
    raw = _chunk_text(await _tool(built, name).call(**kwargs))
    return json.loads(raw), raw


def _names(built: BuiltToolkit) -> set[str]:
    return set(built.tool_meta)


@pytest.fixture
def gateway_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """内存模式应用的 AI 网关，三个技能服务方法已替换为探针。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.delenv("WHARTTEST_SKILLHUB_TOKEN", raising=False)
    app = create_app()
    gateway = app.state.runtime.core.ai_gateway
    probe = _GatewayProbe()
    monkeypatch.setattr(gateway, "list_skill_store", probe.list_skill_store)
    monkeypatch.setattr(gateway, "install_from_skill_store", probe.install_from_skill_store)
    monkeypatch.setattr(gateway, "delete_skill", probe.delete_skill)
    gateway._skill_admin_probe = probe  # type: ignore[attr-defined]
    return gateway


def _probe(gateway: Any) -> _GatewayProbe:
    return gateway._skill_admin_probe  # type: ignore[attr-defined]


def _decision(name: str, action: str, mode: str, approval: str, config: dict[str, Any]) -> Any:
    return resolve_tool_permission(
        tool_name=name,
        candidate_rule_keys=(name, action),
        source="platform",
        mode=mode,  # type: ignore[arg-type]
        tool_approval_flag=approval,  # type: ignore[arg-type]
        approval_config=config,
    )


def test_skill_admin_specs_are_registered_and_listed_in_tool_approval_catalog(
    gateway_env: Any,
) -> None:
    """三个工具进入平台工具集与工具审批清单，spec 正确，且可按名配置规则并被判定链采用。"""
    expected = {
        SKILL_STORE_SEARCH_TOOL_NAME: ("读", "never", "Skills", "低风险"),
        SKILL_INSTALL_TOOL_NAME: ("写", "always", "Skills", "高风险"),
        SKILL_UNINSTALL_TOOL_NAME: ("写", "always", "Skills", "高风险"),
    }
    assert SKILL_ADMIN_WRITE_TOOL_NAMES == {SKILL_INSTALL_TOOL_NAME, SKILL_UNINSTALL_TOOL_NAME}
    assert SKILL_ADMIN_TOOL_NAMES == set(expected)

    by_name = {item["name"]: item for item in list_builtin_tool_metadata()}
    for name, (mode, approval, category, risk) in expected.items():
        spec = by_name[name]
        assert (spec["mode"], spec["approval"], spec["category"], spec["risk"]) == (mode, approval, category, risk)
        assert spec["projectMcpGovernable"] is False
    # 不受项目 MCP 策略治理：不出现在项目级 allowedPlatformTools 候选里
    project_only = {item["name"] for item in list_builtin_tool_metadata(project_mcp_only=True)}
    assert not SKILL_ADMIN_TOOL_NAMES & project_only

    # 工具审批清单：builtinTools 列出三个工具，可按名配置规则
    catalog = gateway_env.get_tool_approval_rules()
    listed = {item["name"]: item for item in catalog["builtinTools"]}
    assert SKILL_ADMIN_TOOL_NAMES <= set(listed)
    assert listed[SKILL_INSTALL_TOOL_NAME]["approval"] == "always"
    assert listed[SKILL_STORE_SEARCH_TOOL_NAME]["approval"] == "never"

    gateway_env.update_tool_approval_rules(
        {
            "defaultPolicy": "写操作需审批",
            "rules": [
                {"tool": SKILL_INSTALL_TOOL_NAME, "policy": "需审批", "category": "Skills", "risk": "高风险"},
                {"tool": SKILL_UNINSTALL_TOOL_NAME, "policy": "禁止", "category": "Skills", "risk": "高风险"},
            ],
        }
    )
    configured = gateway_env.get_tool_approval_rules()
    rules = {str(r.get("tool")): str(r.get("policy")) for r in configured["rules"] if isinstance(r, dict)}
    assert rules[SKILL_INSTALL_TOOL_NAME] == "需审批"
    assert rules[SKILL_UNINSTALL_TOOL_NAME] == "禁止"
    assert _decision(SKILL_INSTALL_TOOL_NAME, "install", "写", "always", configured).behavior == PermissionBehavior.ASK
    assert _decision(SKILL_UNINSTALL_TOOL_NAME, "uninstall", "写", "always", configured).behavior == PermissionBehavior.DENY
    # 清空显式规则 → 回到沿用全局默认策略
    gateway_env.update_tool_approval_rules({"rules": [{"tool": SKILL_UNINSTALL_TOOL_NAME, "policy": ""}]})
    assert SKILL_UNINSTALL_TOOL_NAME not in {
        str(r.get("tool")) for r in gateway_env.get_tool_approval_rules()["rules"] if isinstance(r, dict)
    }


@pytest.mark.asyncio
async def test_store_search_returns_compact_entries_for_current_user(gateway_env: Any) -> None:
    built = build_agent_toolkit(ai_gateway=gateway_env, current_user_resolver=lambda: "u-alice")
    assert SKILL_ADMIN_TOOL_NAMES <= _names(built)
    assert built.tool_meta[SKILL_STORE_SEARCH_TOOL_NAME].mode == "读"
    assert built.tool_meta[SKILL_INSTALL_TOOL_NAME].mode == "写"

    data, raw = await _call(built, SKILL_STORE_SEARCH_TOOL_NAME, keyword="接口")
    assert data["ok"] is True
    assert data["keyword"] == "接口"
    assert data["total"] == 2
    assert data["truncated"] is False
    assert [item["skillId"] for item in data["items"]] == ["test--api-automation", "dev--code-review"]
    first = data["items"][0]
    assert set(first) == {"skillId", "name", "description", "version", "author", "installed"}
    assert (first["name"], first["version"], first["author"], first["installed"]) == ("API 自动化", "1.4.2", "test", False)
    # tags / category / downloads 等目录字段不进入精简条目
    assert "downloads" not in raw and "categoryLabel" not in raw
    assert "wharttest__skill_install" in data["hint"]
    assert _probe(gateway_env).calls == [("list_skill_store", {"keyword": "接口", "user_id": "u-alice"})]

    # 留空关键词 → 传 None 列出全部；网关超过 20 条时截断并标注
    _probe(gateway_env).calls.clear()
    _probe(gateway_env).store_result = {
        "items": [
            {**STORE_ITEMS[0], "id": f"ns--skill-{idx:02d}", "name": f"skill-{idx:02d}"} for idx in range(25)
        ],
        "total": 25,
        "categories": [],
    }
    data, _ = await _call(built, SKILL_STORE_SEARCH_TOOL_NAME)
    assert len(data["items"]) == 20
    assert (data["total"], data["returned"], data["truncated"]) == (25, 20, True)
    assert _probe(gateway_env).calls[-1][1]["keyword"] is None


@pytest.mark.asyncio
async def test_store_search_reports_readable_errors_without_leaking_token_or_traceback(
    gateway_env: Any,
) -> None:
    built = build_agent_toolkit(ai_gateway=gateway_env, current_user_resolver=lambda: "u-alice")
    search = _tool(built, SKILL_STORE_SEARCH_TOOL_NAME)

    # SkillHub 未配置：可读错误，code / message 来自服务层，令牌与堆栈不出现
    _probe(gateway_env).store_error = ServiceError("skillhub_not_configured", NOT_CONFIGURED_MESSAGE, http_status=503)
    data, raw = await _call(built, SKILL_STORE_SEARCH_TOOL_NAME)
    assert data["ok"] is False
    assert data["code"] == "skillhub_not_configured"
    assert data["message"] == NOT_CONFIGURED_MESSAGE
    assert "SkillHub" in data["hint"]
    for forbidden in (SECRET_TOKEN, "Bearer", "Authorization", "Traceback", "SkillHubClient"):
        assert forbidden not in raw

    # 非业务异常：只回通用失败，不把异常文本带进返回
    _probe(gateway_env).store_error = RuntimeError(f"boom {SECRET_TOKEN}")
    data, raw = await _call(built, SKILL_STORE_SEARCH_TOOL_NAME)
    assert data == {
        "ok": False,
        "code": "skill_store_search_failed",
        "message": "搜索技能商店失败，请稍后重试。",
        "hint": "请把 code 与 message 原样告知用户；必要时请管理员检查技能与 SkillHub 配置。",
    }
    assert SECRET_TOKEN not in raw and "boom" not in raw
    assert search.name == SKILL_STORE_SEARCH_TOOL_NAME


@pytest.mark.asyncio
async def test_skill_install_defaults_to_private_and_passes_current_user_and_can_manage(
    gateway_env: Any,
) -> None:
    built = build_agent_toolkit(
        ai_gateway=gateway_env,
        current_user_resolver=lambda: "u-alice",
        can_manage_skills_resolver=lambda: False,
    )
    data, raw = await _call(built, SKILL_INSTALL_TOOL_NAME, skillId="test--api-automation")
    assert data["ok"] is True
    assert (data["skillId"], data["name"], data["version"], data["scope"]) == (
        "test--api-automation",
        "API 自动化",
        "1.4.2",
        "private",
    )
    assert data["effectiveFrom"] == "next_turn"
    assert "下一轮对话生效" in data["message"]
    assert SECRET_TOKEN not in raw
    # 以当前用户身份、scope 缺省 private、can_manage 取自服务端判定器
    assert _probe(gateway_env).calls == [
        (
            "install_from_skill_store",
            {"skill_id": "test--api-automation", "user_id": "u-alice", "can_manage": False, "scope": "private"},
        )
    ]

    # 没有用户解析器也没有聊天作用域 → user_id 为空串交给服务层按匿名 fail-closed
    _probe(gateway_env).calls.clear()
    anonymous = build_agent_toolkit(ai_gateway=gateway_env)
    await _call(anonymous, SKILL_INSTALL_TOOL_NAME, skillId="dev--code-review", scope="private")
    assert _probe(gateway_env).calls[-1][1]["user_id"] == ""
    assert _probe(gateway_env).calls[-1][1]["can_manage"] is False


@pytest.mark.asyncio
async def test_skill_install_public_scope_rejected_for_non_manager_echoes_service_error(
    gateway_env: Any,
) -> None:
    probe = _probe(gateway_env)

    # 服务层口径：非管理员请求 public → 403 public_item_forbidden（code / message 必须原样回传给模型）
    async def _install_guarded(skill_id: str, **kwargs: Any) -> dict[str, Any]:
        probe.calls.append(("install_from_skill_store", {"skill_id": skill_id, **kwargs}))
        if kwargs.get("scope") == "public" and not kwargs.get("can_manage"):
            raise ServiceError("public_item_forbidden", PUBLIC_FORBIDDEN_MESSAGE, http_status=403)
        return {**INSTALLED_RECORD, "id": skill_id, "scope": kwargs.get("scope")}

    gateway_env.install_from_skill_store = _install_guarded

    member = build_agent_toolkit(
        ai_gateway=gateway_env,
        current_user_resolver=lambda: "u-alice",
        can_manage_skills_resolver=lambda: False,
    )
    data, _ = await _call(member, SKILL_INSTALL_TOOL_NAME, skillId="test--api-automation", scope="public")
    assert (data["ok"], data["code"], data["message"]) == (False, "public_item_forbidden", PUBLIC_FORBIDDEN_MESSAGE)
    assert "管理权限" in data["hint"]
    assert probe.calls == [
        (
            "install_from_skill_store",
            {"skill_id": "test--api-automation", "user_id": "u-alice", "can_manage": False, "scope": "public"},
        )
    ]

    # 管理员（服务端判定 can_manage=True）请求 public：原样传给服务层并装成公共
    manager = build_agent_toolkit(
        ai_gateway=gateway_env,
        current_user_resolver=lambda: "u-admin",
        can_manage_skills_resolver=lambda: True,
    )
    data, _ = await _call(manager, SKILL_INSTALL_TOOL_NAME, skillId="test--api-automation", scope="public")
    assert data["ok"] is True and data["scope"] == "public" and "全员可用" in data["message"]
    assert probe.calls[-1][1] == {
        "skill_id": "test--api-automation",
        "user_id": "u-admin",
        "can_manage": True,
        "scope": "public",
    }

    # 权限判定器抛异常 → 按无管理权限处理（fail-closed），public 被服务层拒绝
    def _broken_resolver() -> bool:
        raise RuntimeError("identity unavailable")

    fallback = build_agent_toolkit(
        ai_gateway=gateway_env,
        current_user_resolver=lambda: "u-alice",
        can_manage_skills_resolver=_broken_resolver,
    )
    data, _ = await _call(fallback, SKILL_INSTALL_TOOL_NAME, skillId="test--api-automation", scope="public")
    assert data["code"] == "public_item_forbidden"
    assert _probe(gateway_env).calls[-1][1]["can_manage"] is False


@pytest.mark.asyncio
async def test_skill_install_rejects_unsafe_skill_id_without_touching_gateway(gateway_env: Any) -> None:
    built = build_agent_toolkit(ai_gateway=gateway_env, current_user_resolver=lambda: "u-alice")
    for bad_id in ("../etc/passwd", "a b", "x;y", "skill--name/../../secret", ".", ".."):
        data, _ = await _call(built, SKILL_INSTALL_TOOL_NAME, skillId=bad_id)
        assert data["ok"] is False and data["code"] == "invalid_skill_id", bad_id
    assert _probe(gateway_env).calls == []


@pytest.mark.asyncio
async def test_skill_uninstall_calls_delete_skill_and_maps_errors(gateway_env: Any) -> None:
    built = build_agent_toolkit(
        ai_gateway=gateway_env,
        current_user_resolver=lambda: "u-alice",
        can_manage_skills_resolver=lambda: False,
    )
    data, _ = await _call(built, SKILL_UNINSTALL_TOOL_NAME, skillId="test--api-automation")
    assert data["ok"] is True
    assert (data["skillId"], data["removed"], data["effectiveFrom"]) == ("test--api-automation", True, "next_turn")
    assert "下一轮对话起不再加载" in data["message"]
    assert _probe(gateway_env).calls == [
        ("delete_skill", {"skill_id": "test--api-automation", "user_id": "u-alice", "can_manage": False})
    ]

    # 不存在 / 不可见一律 404：code 原样回传，hint 说明「不可见按不存在」
    _probe(gateway_env).delete_error = ServiceError("skill_not_found", "Skill 'ghost' not found", http_status=404)
    data, _ = await _call(built, SKILL_UNINSTALL_TOOL_NAME, skillId="ghost")
    assert (data["ok"], data["code"], data["message"]) == (False, "skill_not_found", "Skill 'ghost' not found")
    assert "不存在" in data["hint"] and "不可见" in data["hint"]

    # 公共技能且无管理权限 → 403：code / message 原样，hint 指向管理权限
    _probe(gateway_env).delete_error = ServiceError("public_item_forbidden", PUBLIC_FORBIDDEN_MESSAGE, http_status=403)
    data, _ = await _call(built, SKILL_UNINSTALL_TOOL_NAME, skillId="shared--skill")
    assert (data["ok"], data["code"], data["message"]) == (False, "public_item_forbidden", PUBLIC_FORBIDDEN_MESSAGE)
    assert "管理权限" in data["hint"]

    # 管理员：can_manage=True 交给服务层放行公共技能卸载
    _probe(gateway_env).delete_error = None
    admin = build_agent_toolkit(
        ai_gateway=gateway_env,
        current_user_resolver=lambda: "u-admin",
        can_manage_skills_resolver=lambda: True,
    )
    data, _ = await _call(admin, SKILL_UNINSTALL_TOOL_NAME, skillId="shared--skill")
    assert data["ok"] is True
    assert _probe(gateway_env).calls[-1][1] == {"skill_id": "shared--skill", "user_id": "u-admin", "can_manage": True}

    # 非业务异常：通用失败、不带异常文本；非法 id 不触达网关
    _probe(gateway_env).delete_error = RuntimeError(f"boom {SECRET_TOKEN}")
    data, raw = await _call(built, SKILL_UNINSTALL_TOOL_NAME, skillId="test--api-automation")
    assert data["code"] == "skill_uninstall_failed" and data["ok"] is False
    assert SECRET_TOKEN not in raw and "boom" not in raw
    _probe(gateway_env).calls.clear()
    data, _ = await _call(built, SKILL_UNINSTALL_TOOL_NAME, skillId="../x")
    assert data["code"] == "invalid_skill_id" and _probe(gateway_env).calls == []


@pytest.mark.asyncio
async def test_write_tools_ask_for_approval_by_default_and_fail_closed_in_subagents(
    gateway_env: Any,
) -> None:
    """默认策略「写操作需审批」：approval=always 的两个写工具决策为 ASK，搜索工具 ALLOW；子智能体 ASK → DENY。"""
    write_policy = {"defaultPolicy": "写操作需审批", "rules": []}
    for name, action in ((SKILL_INSTALL_TOOL_NAME, "install"), (SKILL_UNINSTALL_TOOL_NAME, "uninstall")):
        decision = _decision(name, action, "写", "always", write_policy)
        assert decision.behavior == PermissionBehavior.ASK
        assert decision.bypass_immune is True
        assert decision.decision_reason == "Tool declares approval='always'"
    assert _decision(SKILL_STORE_SEARCH_TOOL_NAME, "store_search", "读", "never", write_policy).behavior == PermissionBehavior.ALLOW

    built = build_agent_toolkit(ai_gateway=gateway_env, current_user_resolver=lambda: "u-alice")
    for name in SKILL_ADMIN_WRITE_TOOL_NAMES:
        live = await _tool(built, name).check_permissions({"skillId": "test--api-automation"})
        assert live.behavior == PermissionBehavior.ASK, name
    assert (await _tool(built, SKILL_STORE_SEARCH_TOOL_NAME).check_permissions({})).behavior == PermissionBehavior.ALLOW

    # 管理员把全局策略设为「全部自动通过」才放行；显式「禁止」规则仍然优先
    allow_all = {"defaultPolicy": "全部自动通过", "rules": []}
    assert _decision(SKILL_INSTALL_TOOL_NAME, "install", "写", "always", allow_all).behavior == PermissionBehavior.ALLOW
    deny_all = {"defaultPolicy": "全部自动通过", "rules": [{"tool": SKILL_INSTALL_TOOL_NAME, "policy": "禁止"}]}
    assert _decision(SKILL_INSTALL_TOOL_NAME, "install", "写", "always", deny_all).behavior == PermissionBehavior.DENY

    # 子智能体非交互：无法发起人工审批 → 写工具 fail-closed 为 DENY，只读搜索不受影响
    sub = build_agent_toolkit(
        ai_gateway=gateway_env,
        current_user_resolver=lambda: "u-alice",
        non_interactive=True,
    )
    for name in SKILL_ADMIN_WRITE_TOOL_NAMES:
        decision = await _tool(sub, name).check_permissions({"skillId": "test--api-automation"})
        assert decision.behavior == PermissionBehavior.DENY, name
    assert (await _tool(sub, SKILL_STORE_SEARCH_TOOL_NAME).check_permissions({})).behavior == PermissionBehavior.ALLOW


@pytest.mark.asyncio
async def test_toolkit_gating_readonly_allowlist_and_missing_gateway(gateway_env: Any) -> None:
    readonly = build_agent_toolkit(ai_gateway=gateway_env, read_only_only=True)
    assert _names(readonly) & SKILL_ADMIN_TOOL_NAMES == {SKILL_STORE_SEARCH_TOOL_NAME}

    filtered = build_agent_toolkit(ai_gateway=gateway_env, allowed_tools=[SKILL_STORE_SEARCH_TOOL_NAME])
    assert _names(filtered) & SKILL_ADMIN_TOOL_NAMES == {SKILL_STORE_SEARCH_TOOL_NAME}

    # 网关缺少技能服务方法（或缺席）时不挂载，避免挂上必然失败的工具
    assert build_skill_admin_tools(ai_gateway=None) == []
    assert build_skill_admin_tools(ai_gateway=object()) == []
    assert not _names(build_agent_toolkit(ai_gateway=None)) & SKILL_ADMIN_TOOL_NAMES


def _completion_response(*, streaming: bool, content: str = "", tool_calls: list[dict[str, Any]] | None = None) -> httpx.Response:
    message: dict[str, Any] = {"role": "assistant", "content": content or None}
    if tool_calls:
        message["tool_calls"] = [{"id": tc["id"], "type": "function", "function": dict(tc["function"])} for tc in tool_calls]
    if not streaming:
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-skill-admin",
                "object": "chat.completion",
                "created": 1710000000,
                "model": "gpt-skill-admin-test",
                "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if tool_calls else "stop"}],
            },
        )
    lines: list[str] = []
    if tool_calls:
        for idx, tc in enumerate(tool_calls):
            lines.append(
                "data: "
                + json.dumps(
                    {
                        "id": "chatcmpl-skill-admin",
                        "object": "chat.completion.chunk",
                        "created": 1710000000,
                        "model": "gpt-skill-admin-test",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"role": "assistant", "tool_calls": [{"index": idx, "id": tc["id"], "type": "function", "function": dict(tc["function"])}]},
                                "finish_reason": None,
                            }
                        ],
                    },
                    ensure_ascii=False,
                )
                + "\n\n"
            )
    else:
        lines.append(
            "data: "
            + json.dumps(
                {
                    "id": "chatcmpl-skill-admin",
                    "object": "chat.completion.chunk",
                    "created": 1710000000,
                    "model": "gpt-skill-admin-test",
                    "choices": [{"index": 0, "delta": {"role": "assistant", "content": content}, "finish_reason": None}],
                },
                ensure_ascii=False,
            )
            + "\n\n"
        )
    lines.append("data: [DONE]\n\n")
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content="".join(lines).encode("utf-8"))


@pytest.mark.asyncio
async def test_chat_install_parks_for_approval_then_runs_with_server_side_can_manage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """对话里调用 wharttest__skill_install：先挂起审批（不触达网关），放行后以服务端判定的 can_manage 执行并提示下一轮生效。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.delenv("WHARTTEST_SKILLHUB_TOKEN", raising=False)
    app = create_app(require_auth=False)
    rt = app.state.runtime
    gateway = rt.core.ai_gateway
    probe = _GatewayProbe()
    monkeypatch.setattr(gateway, "list_skill_store", probe.list_skill_store)
    monkeypatch.setattr(gateway, "install_from_skill_store", probe.install_from_skill_store)
    monkeypatch.setattr(gateway, "delete_skill", probe.delete_skill)

    seen_tools: list[set[str]] = []

    async def _llm_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_tools.append({fn["name"] for t in body.get("tools") or [] if isinstance(t, dict) for fn in [t.get("function") or {}] if fn.get("name")})
        streaming = bool(body.get("stream"))
        msgs = body.get("messages") or []
        last_role = str((msgs[-1] if msgs else {}).get("role") or "")
        if last_role == "tool" or not body.get("tools"):
            return _completion_response(streaming=streaming, content="已为你安装技能。")
        return _completion_response(
            streaming=streaming,
            tool_calls=[
                {
                    "id": "tc-skill-install",
                    "function": {"name": SKILL_INSTALL_TOOL_NAME, "arguments": json.dumps({"skillId": "test--api-automation"})},
                }
            ],
        )

    rt.agent_runner = DefaultAgentScopeRunner(
        ai_gateway=gateway,
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(_llm_handler)),
        current_user_resolver=lambda: "u-admin",
        can_manage_skills_resolver=lambda: True,
    )
    gateway.save_model(
        {
            "name": "Skill Admin Model",
            "provider": "OpenAI",
            "modelId": "gpt-skill-admin",
            "baseUrl": "https://mock-llm.local/v1",
            "apiKey": "sk-mock-skill-admin",
            "enabled": True,
            "isDefault": True,
        }
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        sid = (await client.post("/api/v1/chat/sessions", json={"title": "装个技能"})).json()["id"]
        first = await client.post(
            f"/api/v1/chat/sessions/{sid}/messages",
            json={"content": "帮我安装 API 自动化技能", "model": "gpt-skill-admin"},
        )
        assert first.status_code == 200, first.text
        assert SKILL_ADMIN_TOOL_NAMES <= seen_tools[0]
        card = next(tc for tc in first.json()["assistantMessage"]["toolCalls"] if tc["tool"] == SKILL_INSTALL_TOOL_NAME)
        assert card["status"] == "pending_approval"
        assert probe.calls == []  # 审批前不触达网关

        resumed = await client.post(
            f"/api/v1/chat/sessions/{sid}/approvals/{card['approvalId']}",
            json={"decision": "allow"},
        )
        assert resumed.status_code == 200, resumed.text
        done_card = next(
            tc for tc in resumed.json()["assistantMessage"]["toolCalls"] if tc["tool"] == SKILL_INSTALL_TOOL_NAME
        )
        assert done_card["status"] == "done"
        output = json.loads(done_card["output"])
        assert output["ok"] is True and output["skillId"] == "test--api-automation"
        assert "下一轮对话生效" in output["message"]
        assert probe.calls == [
            (
                "install_from_skill_store",
                {"skill_id": "test--api-automation", "user_id": "u-admin", "can_manage": True, "scope": "private"},
            )
        ]


# ----------------------------------------------------------------------
# WHTEST-1089 回归：重装已存在技能不得静默变更可见范围
# （真实服务层 scope 决策 + fake SkillHub，全程不联网）
# ----------------------------------------------------------------------

_SKILL_MD = """---
name: api-automation
description: 接口自动化管理工具
version: 1.5.0
tags: [api, automation]
---

# api-automation

管理接口模块与用例。
"""


def _skill_zip(version: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("api-automation/SKILL.md", _SKILL_MD.replace("1.5.0", version))
    return buffer.getvalue()


class _FakeStoreClient:
    """网关层 fake SkillHub 客户端（与 test_skillhub_client 同模式）：详情 + 包下载，不出网。"""

    state: dict[str, Any] = {}

    def __init__(self, *, base_url: str | None = None, token: str | None = None, **_: Any) -> None:
        pass

    def list_namespaces(self) -> list[dict[str, str]]:
        return [{"slug": "test", "label": "测试与自动化", "description": ""}]

    def get_skill(self, slug: str) -> dict[str, Any]:
        return {
            "skill": {"slug": slug, "displayName": "api-automation", "summary": "接口自动化管理工具"},
            "latestVersion": {"version": self.state.get("version", "1.5.0")},
            "owner": None,
            "moderation": {},
        }

    def download_version(self, slug: str, version: str) -> bytes:
        return _skill_zip(version)


@pytest.fixture
def real_install_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """真实 AiGateway（内存模式）+ fake SkillHub：安装 / 重装走真实服务层归属与 scope 决策。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.delenv("WHARTTEST_SKILLHUB_TOKEN", raising=False)
    _FakeStoreClient.state = {"version": "1.5.0"}
    monkeypatch.setattr(ai_gateway_module, "SkillHubClient", _FakeStoreClient)
    return CoreAiGatewayService()


def _spy_install(gateway: Any) -> list[dict[str, Any]]:
    """记录工具层传给服务层的 kwargs，同时仍走真实安装逻辑。"""
    seen: list[dict[str, Any]] = []
    real = gateway.install_from_skill_store

    def _spy(skill_id: str, **kwargs: Any) -> Any:
        seen.append({"skill_id": skill_id, **kwargs})
        return real(skill_id, **kwargs)

    gateway.install_from_skill_store = _spy
    return seen


@pytest.mark.asyncio
async def test_skill_install_reinstall_public_without_scope_keeps_public(real_install_env: Any) -> None:
    """WHTEST-1089 核心回归：管理员重装已存在公共技能不传 scope → 仍 public、ownerUserId 仍 None、成员仍可见。"""
    gateway = real_install_env
    first = gateway.install_from_skill_store(
        "test--api-automation", user_id="u-admin", can_manage=True, scope="public"
    )
    assert first["scope"] == "public" and first["ownerUserId"] is None
    seen = _spy_install(gateway)
    _FakeStoreClient.state["version"] = "1.6.0"

    admin = build_agent_toolkit(
        ai_gateway=gateway,
        current_user_resolver=lambda: "u-admin",
        can_manage_skills_resolver=lambda: True,
    )
    data, raw = await _call(admin, SKILL_INSTALL_TOOL_NAME, skillId="test--api-automation")
    assert data["ok"] is True
    # 未显式传 scope 的重装 → 服务层收到 None（沿用当前范围），而不是字段缺省 private
    assert seen[-1]["scope"] is None
    assert data["scope"] == "public"
    assert "全员可用" in data["message"]
    assert data["version"] == "1.6.0"
    assert SECRET_TOKEN not in raw
    rec = gateway.get_skill_detail("test--api-automation", user_id="u-admin")
    assert rec["scope"] == "public"
    assert rec["ownerUserId"] is None
    # 普通成员从下一轮起仍能看到并使用该技能（原缺陷：列表立刻为空）
    member_items = gateway.list_skills(user_id="u-member")["items"]
    assert [s["id"] for s in member_items] == ["test--api-automation"]


@pytest.mark.asyncio
async def test_skill_install_new_defaults_private_even_for_admin(real_install_env: Any) -> None:
    """新装未显式传 scope → 保守缺省 private（管理员也不静默装成公共）。"""
    gateway = real_install_env
    seen = _spy_install(gateway)
    admin = build_agent_toolkit(
        ai_gateway=gateway,
        current_user_resolver=lambda: "u-admin",
        can_manage_skills_resolver=lambda: True,
    )
    data, _ = await _call(admin, SKILL_INSTALL_TOOL_NAME, skillId="test--api-automation")
    assert data["ok"] is True and data["scope"] == "private"
    assert seen[-1]["scope"] == "private"
    rec = gateway.get_skill_detail("test--api-automation", user_id="u-admin")
    assert rec["scope"] == "private" and rec["ownerUserId"] == "u-admin"
    # 其他成员看不到他人私有技能
    assert gateway.list_skills(user_id="u-member")["items"] == []


@pytest.mark.asyncio
async def test_skill_install_reinstall_own_private_keeps_owner(real_install_env: Any) -> None:
    """重装本人私有技能不传 scope → 仍 private、归属不变。"""
    gateway = real_install_env
    gateway.install_from_skill_store(
        "test--api-automation", user_id="u-alice", can_manage=False, scope="private"
    )
    seen = _spy_install(gateway)
    alice = build_agent_toolkit(
        ai_gateway=gateway,
        current_user_resolver=lambda: "u-alice",
        can_manage_skills_resolver=lambda: False,
    )
    data, _ = await _call(alice, SKILL_INSTALL_TOOL_NAME, skillId="test--api-automation")
    assert data["ok"] is True and data["scope"] == "private"
    # WHTEST-1166：无管理权限不再做存在性探针，直接传显式 private——对本人私有技能与「沿用」等价
    # （服务层 resolve_scope_change：目标值等于当前值即原样保留范围与归属）。
    assert seen[-1]["scope"] == "private"
    rec = gateway.get_skill_detail("test--api-automation", user_id="u-alice")
    assert rec["ownerUserId"] == "u-alice"


@pytest.mark.asyncio
async def test_skill_install_explicit_scope_change_still_honored(real_install_env: Any) -> None:
    """显式传 scope 是有意行为（经人工审批）：管理员显式降级仍按服务层语义放行。"""
    gateway = real_install_env
    gateway.install_from_skill_store(
        "test--api-automation", user_id="u-admin", can_manage=True, scope="public"
    )
    seen = _spy_install(gateway)
    admin = build_agent_toolkit(
        ai_gateway=gateway,
        current_user_resolver=lambda: "u-admin",
        can_manage_skills_resolver=lambda: True,
    )
    data, _ = await _call(admin, SKILL_INSTALL_TOOL_NAME, skillId="test--api-automation", scope="private")
    assert data["ok"] is True and data["scope"] == "private"
    assert seen[-1]["scope"] == "private"
    rec = gateway.get_skill_detail("test--api-automation", user_id="u-admin")
    assert rec["scope"] == "private" and rec["ownerUserId"] == "u-admin"


@pytest.mark.asyncio
async def test_skill_install_member_reinstall_public_forbidden_and_invisible_private_404(
    real_install_env: Any,
) -> None:
    """权限反例：成员重装公共技能 → 403 且记录不变；他人私有技能 → 404 不泄露存在性。"""
    gateway = real_install_env
    gateway.install_from_skill_store(
        "test--api-automation", user_id="u-admin", can_manage=True, scope="public"
    )
    gateway.install_from_skill_store("test--secret", user_id="u-alice", can_manage=False, scope="private")
    member = build_agent_toolkit(
        ai_gateway=gateway,
        current_user_resolver=lambda: "u-bob",
        can_manage_skills_resolver=lambda: False,
    )
    data, _ = await _call(member, SKILL_INSTALL_TOOL_NAME, skillId="test--api-automation")
    assert data["ok"] is False and data["code"] == "public_item_forbidden"
    rec = gateway.get_skill_detail("test--api-automation", user_id="u-admin")
    assert rec["scope"] == "public" and rec["ownerUserId"] is None
    data, _ = await _call(member, SKILL_INSTALL_TOOL_NAME, skillId="test--secret")
    assert data["ok"] is False and data["code"] == "skill_not_found"
    rec2 = gateway.get_skill_detail("test--secret", user_id="u-alice")
    assert rec2["scope"] == "private" and rec2["ownerUserId"] == "u-alice"

