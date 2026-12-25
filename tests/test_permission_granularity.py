from __future__ import annotations

import io
import zipfile
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_contracts import RoleRecord
from wharttest_server import create_app
from wharttest_services import ai_gateway as ai_gateway_module
from wharttest_services.identity import GRANULAR_WRITE_CAPABILITIES, CoreIdentityService

from tests.permission_counts import registry_permission_total

PWD = "Granular#2026"
MODEL_BODY: dict[str, Any] = {
    "id": "granular-model",
    "name": "Granular Model",
    "provider": "DeepSeek",
    "modelId": "deepseek-chat",
    "baseUrl": "https://api.deepseek.com/v1",
}
MCP_BODY: dict[str, Any] = {
    "id": "granular-mcp",
    "name": "granular-mcp",
    "transport": "HTTP",
    "command": "https://mcp.example.com/http",
}
RULES_BODY: dict[str, Any] = {
    "defaultPolicy": "全部需审批",
    "rules": [{"tool": "run_command", "policy": "需审批"}],
}
NEW_POINTS: dict[str, str] = {
    "ai.model.manage": "ai",
    "ai.mcp.manage": "ai",
    "ai.skill.manage": "ai",
    # ai.approval.manage 已于 2026-12-23 退役（审批偏好登录即可），不再列进细分管理位。
    "system.config.manage": "system-management",
}
SKILL_SLUG = "probe--granular-skill"
SKILL_PACKAGE = (
    "---\n"
    "name: granular-skill\n"
    "description: 权限粒度探针技能\n"
    "version: 20260101.000000\n"
    "---\n"
    "\n"
    "# granular-skill\n"
)


class _FakeSkillHubClient:
    """假的 SkillHub 客户端：只覆盖网关用到的读接口，测试全程不联网。"""

    def __init__(self, *, base_url: str | None = None, token: str | None = None, **_: object) -> None:
        self.base_url = base_url or "https://skillhub.test"
        self.token = token

    def list_skills(self, keyword: str | None = None) -> list[dict[str, object]]:
        return [{"slug": SKILL_SLUG, "displayName": "granular-skill", "summary": "", "tags": {}}]

    def get_current_user(self) -> dict[str, str]:
        return {"displayName": "granular", "email": "granular@example.com", "userId": "u-granular"}

    def list_namespaces(self) -> list[dict[str, str]]:
        return [{"slug": "probe", "label": "探针", "description": ""}]

    def get_skill(self, slug: str) -> dict[str, object]:
        return {
            "skill": {"slug": slug, "displayName": "granular-skill", "summary": "", "tags": {}},
            "latestVersion": {"version": "20260101.000000"},
        }

    def download_version(self, slug: str, version: str) -> bytes:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("granular-skill/SKILL.md", SKILL_PACKAGE)
        return buffer.getvalue()


def _new_client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _login(client: AsyncClient, email: str, password: str = "123456") -> None:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


async def _provision(
    admin: AsyncClient,
    role_code: str,
    permissions: list[str],
    email: str,
) -> None:
    created = await admin.post(
        "/api/v1/roles",
        json={"name": role_code, "code": role_code, "permissions": permissions, "assignable": True},
    )
    assert created.status_code == 200, created.text
    invited = await admin.post(
        "/api/v1/users/invite",
        json={
            "email": email,
            "displayName": email.split("@")[0],
            "role": role_code,
            "initialPassword": PWD,
        },
    )
    assert invited.status_code == 200, invited.text


def _use_fake_skillhub(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.delenv("WHARTTEST_SKILLHUB_URL", raising=False)
    monkeypatch.delenv("WHARTTEST_SKILLHUB_TOKEN", raising=False)
    monkeypatch.setattr(ai_gateway_module, "SkillHubClient", _FakeSkillHubClient)


@pytest.mark.asyncio
async def test_model_manage_role_only_rules_models(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _use_fake_skillhub(monkeypatch, tmp_path)
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as model_only:
        await _login(admin, "admin@admin.com")
        await _provision(
            admin, "gran_model_only", ["project.view", "ai.model.manage"], "gran-model@example.com"
        )
        await _login(model_only, "gran-model@example.com", PWD)

        created = await model_only.post("/api/v1/ai/models", json=MODEL_BODY)
        assert created.status_code == 200, created.text
        updated = await model_only.put(
            "/api/v1/ai/models/granular-model", json={**MODEL_BODY, "name": "Granular Model 2"}
        )
        assert updated.status_code == 200, updated.text
        routed = await model_only.put(
            "/api/v1/ai/module-routing", json={"llm_chat": "Granular Model 2"}
        )
        assert routed.status_code == 200, routed.text
        deleted = await model_only.delete("/api/v1/ai/models/granular-model")
        assert deleted.status_code == 200, deleted.text

        # 无管理权限者可以建私有 Skill / MCP，但显式 public 由网关按条目拒绝（public_item_forbidden）
        own_private = await model_only.post("/api/v1/ai/mcp/external", json=MCP_BODY)
        assert own_private.status_code == 200, own_private.text
        assert own_private.json()["scope"] == "private"

        denied_calls = (
            ("POST", "/api/v1/ai/mcp/external", {**MCP_BODY, "scope": "public"}, "public_item_forbidden"),
            ("PUT", "/api/v1/ai/skills/store/settings", {"baseUrl": "https://hub.example"}, "permission_denied"),
            (
                "POST",
                "/api/v1/ai/skills",
                {"id": "granular-skill", "name": "Granular Skill", "scope": "public"},
                "public_item_forbidden",
            ),
            # 工具审批偏好登录即可（2026-12-23 退役 ai.approval.*），不在拒绝清单里。
            ("PUT", "/api/v1/system/config", {"theme": "dark"}, "permission_denied"),
            ("POST", "/api/v1/system/config/reset", None, "permission_denied"),
        )
        for method, path, payload, code in denied_calls:
            resp = await model_only.request(method, path, json=payload)
            assert resp.status_code == 403, f"{method} {path}: {resp.status_code} {resp.text}"
            assert resp.json()["code"] == code, f"{method} {path}"


@pytest.mark.asyncio
async def test_plugin_manage_superset_still_authorized(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _use_fake_skillhub(monkeypatch, tmp_path)
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as plugin_role:
        await _login(admin, "admin@admin.com")
        await _provision(
            admin, "gran_plugin", ["project.view", "plugin.manage"], "gran-plugin@example.com"
        )
        await _login(plugin_role, "gran-plugin@example.com", PWD)

        assert (await plugin_role.post("/api/v1/ai/models", json=MODEL_BODY)).status_code == 200
        assert (
            await plugin_role.put(
                "/api/v1/ai/models/granular-model", json={**MODEL_BODY, "name": "Granular Model 2"}
            )
        ).status_code == 200
        assert (
            await plugin_role.put(
                "/api/v1/ai/module-routing", json={"llm_chat": "Granular Model 2"}
            )
        ).status_code == 200

        added = await plugin_role.post("/api/v1/ai/mcp/external", json=MCP_BODY)
        assert added.status_code == 200, added.text
        assert (
            await plugin_role.put(
                "/api/v1/ai/mcp/external/granular-mcp", json={"name": "granular-mcp-2"}
            )
        ).status_code == 200
        assert (
            await plugin_role.post(
                "/api/v1/ai/mcp/external/granular-mcp/toggle", json={"enabled": True}
            )
        ).status_code == 200
        assert (await plugin_role.post("/api/v1/ai/mcp/platform/regenerate-token")).status_code == 200
        tool_toggle = await plugin_role.post(
            "/api/v1/ai/mcp/platform/tools/not-exist/toggle", json={"enabled": True}
        )
        assert tool_toggle.status_code != 403
        assert (await plugin_role.delete("/api/v1/ai/mcp/external/granular-mcp")).status_code == 200

        skill = await plugin_role.post(
            "/api/v1/ai/skills",
            json={"id": "granular-skill", "name": "Granular Skill", "description": "probe"},
        )
        assert skill.status_code == 200, skill.text
        assert (
            await plugin_role.post(
                "/api/v1/ai/skills/granular-skill/toggle", json={"enabled": False}
            )
        ).status_code == 200
        assert (
            await plugin_role.put(
                "/api/v1/ai/skills/store/settings",
                json={"baseUrl": "https://hub.example", "token": "sk_probe_token"},
            )
        ).status_code == 200
        assert (
            await plugin_role.post("/api/v1/ai/skills/store/settings/test", json={})
        ).status_code == 200
        installed = await plugin_role.post(f"/api/v1/ai/skills/store/{SKILL_SLUG}/install")
        assert installed.status_code == 200, installed.text
        assert (await plugin_role.delete("/api/v1/ai/skills/granular-skill")).status_code == 200
        assert (
            await plugin_role.delete(f"/api/v1/ai/skills/{SKILL_SLUG}")
        ).status_code == 200

        assert (
            await plugin_role.put("/api/v1/ai/tool-approval-rules", json=RULES_BODY)
        ).status_code == 200
        assert (
            await plugin_role.put("/api/v1/system/config", json={"theme": "dark"})
        ).status_code == 200
        assert (await plugin_role.post("/api/v1/system/config/reset")).status_code == 200
        assert (await plugin_role.delete("/api/v1/ai/models/granular-model")).status_code == 200


@pytest.mark.asyncio
async def test_system_config_role_manages_only_system_config() -> None:
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as sys_role:
        await _login(admin, "admin@admin.com")
        await _provision(
            admin,
            "gran_system",
            ["project.view", "system.config.manage"],
            "gran-system@example.com",
        )
        await _login(sys_role, "gran-system@example.com", PWD)

        assert (await sys_role.put("/api/v1/system/config", json={"theme": "dark"})).status_code == 200
        assert (await sys_role.post("/api/v1/system/config/reset")).status_code == 200
        denied = await sys_role.post("/api/v1/ai/models", json=MODEL_BODY)
        assert denied.status_code == 403
        assert denied.json()["code"] == "permission_denied"


@pytest.mark.asyncio
async def test_readonly_role_is_denied_everywhere() -> None:
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as readonly:
        await _login(admin, "admin@admin.com")
        await _provision(admin, "gran_readonly", ["project.view"], "gran-readonly@example.com")
        await _login(readonly, "gran-readonly@example.com", PWD)

        denied_calls = (
            ("POST", "/api/v1/ai/models", MODEL_BODY, "permission_denied"),
            ("PUT", "/api/v1/ai/module-routing", {"llm_chat": "x"}, "permission_denied"),
            # Skill / MCP 的写入口只拦「公共项」：私有条目任何登录用户可自建
            ("POST", "/api/v1/ai/mcp/external", {**MCP_BODY, "scope": "public"}, "public_item_forbidden"),
            (
                "POST",
                "/api/v1/ai/skills",
                {"id": "granular-skill", "name": "Granular Skill", "scope": "public"},
                "public_item_forbidden",
            ),
            # 工具审批偏好登录即可（2026-12-23 退役 ai.approval.*），不在拒绝清单里。
            ("PUT", "/api/v1/system/config", {"theme": "dark"}, "permission_denied"),
        )
        for method, path, payload, code in denied_calls:
            resp = await readonly.request(method, path, json=payload)
            assert resp.status_code == 403, f"{method} {path}: {resp.status_code} {resp.text}"
            assert resp.json()["code"] == code, f"{method} {path}"


@pytest.mark.asyncio
async def test_matrix_lists_new_points_in_menu_groups_and_grants_them() -> None:
    app = create_app(require_auth=True)
    async with _new_client(app) as admin:
        await _login(admin, "admin@admin.com")
        payload = (await admin.get("/api/v1/permissions")).json()
        rows = payload["permissions"]
        assert payload["totalPermissions"] == len(rows) == registry_permission_total()
        by_point = {row["point"]: row for row in rows}
        for point, menu in NEW_POINTS.items():
            assert by_point[point]["menu"] == menu
            assert by_point[point]["domain"] in ("ai", "platform")

        # 组内顺序沿用注册表顺序：先操作级点、后过渡别名（approval.* 之后依次是模型 / MCP / 技能 /
        # 工具审批 / 流程 SOP / 对话提示词）；系统组同理。
        ai_points = [row["point"] for row in rows if row["menu"] == "ai"]
        assert ai_points == [
            "approval.view",
            "approval.decide",
            "ai.model.view",
            "ai.model.create",
            "ai.model.edit",
            "ai.model.delete",
            "ai.model.test",
            "ai.model.manage",
            "ai.mcp.view",
            "ai.mcp.create",
            "ai.mcp.edit",
            "ai.mcp.delete",
            "ai.mcp.test",
            "ai.mcp.grant.view",
            "ai.mcp.manage",
            "ai.skill.view",
            "ai.skill.create",
            "ai.skill.edit",
            "ai.skill.delete",
            "ai.skill.test",
            "ai.skill.manage",
            # ai.approval.* 已于 2026-12-23 退役（审批偏好登录即可），矩阵不再下发。
            "sop.view",
            "sop.create",
            "sop.edit",
            "sop.delete",
            "chat.prompt.view",
            "chat.prompt.create",
            "chat.prompt.edit",
            "chat.prompt.delete",
        ]
        system_points = [row["point"] for row in rows if row["menu"] == "system-management"]
        assert system_points == [
            "audit.view",
            "oplog.read",
            "llmlog.read",
            "sso.view",
            "sso.edit",
            "sso.manage",
            "system.config.view",
            "system.config.edit",
            "system.config.manage",
        ]

        # 提交旧模块级点照常受理，但落库即换算为操作级点（保存回写新点，别名不再出现在角色数据里）。
        created = await admin.post(
            "/api/v1/roles",
            json={
                "name": "Granular All",
                "code": "granular_all",
                "permissions": ["project.view", *NEW_POINTS],
            },
        )
        assert created.status_code == 200, created.text
        role_id = created.json()["id"]
        expected_points = {
            "project.view",
            "ai.model.view",
            "ai.model.create",
            "ai.model.edit",
            "ai.model.delete",
            "ai.model.test",
            "sop.view",
            "sop.create",
            "sop.edit",
            "sop.delete",
            "ai.mcp.view",
            "ai.mcp.create",
            "ai.mcp.edit",
            "ai.mcp.delete",
            "ai.mcp.test",
            "ai.skill.view",
            "ai.skill.create",
            "ai.skill.edit",
            "ai.skill.delete",
            "ai.skill.test",
            "system.config.view",
            "system.config.edit",
        }
        assert set(created.json()["permissions"]) == expected_points

        roles = (await admin.get("/api/v1/roles")).json()["items"]
        stored = next(role for role in roles if role["id"] == role_id)
        assert set(stored["permissions"]) == expected_points

        matrix = (await admin.get("/api/v1/permissions/matrix")).json()
        grants = {row["point"]: row["grants"][role_id] for row in matrix["permissions"]}
        # 操作级点按持有回显；过渡别名对「完整持有全部新点」的角色同样回显为已授予。
        for point in expected_points:
            assert grants[point] is True, point
        for point in NEW_POINTS:
            assert grants[point] is True, point
        assert (await admin.delete(f"/api/v1/roles/{role_id}")).status_code == 200


def test_granular_capabilities_are_published_for_frontend_gating() -> None:
    identity = CoreIdentityService()
    identity._roles["gran_model_only"] = RoleRecord(
        id="gran_model_only",
        code="gran_model_only",
        name="Model Only",
        role_type="自定义",
        permissions=["project.view", "ai.model.manage"],
    )
    identity.set_role("gran_model_only")
    caps = set(identity.ui_capabilities())
    # 过渡期双发：操作级点与「完整持有」的旧别名位同时发布，老前端与新前端都能门控。
    assert "ai.model.manage" in caps
    assert {"ai.model.view", "ai.model.create", "ai.model.test", "sop.view", "sop.create"} <= caps
    # 模块里没拆给它的点不发布：技能管理不在 ai.model.manage 的换算范围内。
    assert not {"ai.skill.view", "ai.skill.create", "ai.skill.edit"} & caps
    assert "plugin.manage" not in caps

    # plugin.manage 作为超集：同时发布所有细分能力位，老角色展示入口不丢。
    identity._roles["gran_plugin"] = RoleRecord(
        id="gran_plugin",
        code="gran_plugin",
        name="Plugin Superset",
        role_type="自定义",
        permissions=["project.view", "plugin.manage"],
    )
    identity.set_role("gran_plugin")
    superset_caps = set(identity.ui_capabilities())
    assert {"plugin.manage", *GRANULAR_WRITE_CAPABILITIES}.issubset(superset_caps)

    identity.set_role("admin")
    assert set(GRANULAR_WRITE_CAPABILITIES).issubset(set(identity.ui_capabilities()))


@pytest.mark.asyncio
async def test_whtest_1076_settings_reads_require_manage_or_view(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """WHTEST-1076：智能中心 / 系统管理设置类读接口收口 manage / view 点。

    仅 project.view 的只读用户读这些接口一律 403（菜单 likewise 隐藏）；持对应 manage / view 点放行。
    对话选模型器（project_scope=true）、全局外观（system/config）与个人快捷对话配置仍按原口径放行，不回归。
    工具审批规则与平台 MCP（个人令牌 / 已授权客户端）已于 2026-12-23 改为登录即可，同样对只读用户放行。
    """
    _use_fake_skillhub(monkeypatch, tmp_path)
    app = create_app(require_auth=True)
    async with (
        _new_client(app) as admin,
        _new_client(app) as readonly,
        _new_client(app) as model_mgr,
        _new_client(app) as mcp_mgr,
        _new_client(app) as skill_mgr,
        _new_client(app) as sys_view,
    ):
        await _login(admin, "admin@admin.com")
        await _provision(admin, "r1076_view", ["project.view"], "r1076-view@example.com")
        await _provision(admin, "r1076_model", ["project.view", "ai.model.manage"], "r1076-model@example.com")
        await _provision(admin, "r1076_mcp", ["project.view", "ai.mcp.manage"], "r1076-mcp@example.com")
        await _provision(admin, "r1076_skill", ["project.view", "ai.skill.manage"], "r1076-skill@example.com")
        await _provision(admin, "r1076_sysview", ["project.view", "system.config.view"], "r1076-sys@example.com")
        await _login(readonly, "r1076-view@example.com", PWD)
        await _login(model_mgr, "r1076-model@example.com", PWD)
        await _login(mcp_mgr, "r1076-mcp@example.com", PWD)
        await _login(skill_mgr, "r1076-skill@example.com", PWD)
        await _login(sys_view, "r1076-sys@example.com", PWD)

        # 仅 project.view：设置类读接口一律 403 permission_denied。
        # （工具审批规则与平台 MCP 不在列：登录即可，见下方不回归段。）
        denied_reads = (
            ("GET", "/api/v1/ai/models", None),
            ("GET", "/api/v1/ai/module-routing", None),
            ("GET", "/api/v1/ai/models/catalog/lookup", None),
            ("GET", "/api/v1/ai/mcp/external", None),
            ("GET", "/api/v1/ai/mcp/external/any-id/tools", None),
            ("GET", "/api/v1/ai/mcp/external/any-id/oauth/status", None),
            ("GET", "/api/v1/ai/skills", None),
            ("GET", "/api/v1/ai/skills/store", None),
            ("GET", "/api/v1/ai/skills/store/settings", None),
            ("GET", "/api/v1/ai/skills/any-id/detail", None),
            ("GET", "/api/v1/ai/sops", None),
            ("GET", "/api/v1/ai/sops/any-id", None),
            ("GET", "/api/v1/system/database-status", None),
            ("GET", "/api/v1/ui/storage", None),
            ("GET", "/api/v1/system/runtime-env", None),
            ("POST", "/api/v1/system/check-update", None),
        )
        for method, path, payload in denied_reads:
            resp = await readonly.request(method, path, json=payload)
            assert resp.status_code == 403, f"{method} {path}: {resp.status_code} {resp.text}"
            assert resp.json()["code"] == "permission_denied", f"{method} {path}"

        # 不回归：对话选模型器（project_scope）、全局外观、个人快捷对话配置仍对只读用户放行；
        # 工具审批规则（个人偏好）与平台 MCP（端点 + 个人令牌）2026-12-23 起登录即可。
        assert (await readonly.get("/api/v1/ai/models", params={"project_scope": "true"})).status_code == 200
        assert (await readonly.get("/api/v1/system/config")).status_code == 200
        assert (await readonly.get("/api/v1/ai/quickchat-config")).status_code == 200
        assert (await readonly.get("/api/v1/ai/tool-approval-rules")).status_code == 200
        assert (await readonly.get("/api/v1/ai/mcp/platform")).status_code == 200

        # 持对应 manage / view 点：读接口放行。
        for path in ("/api/v1/ai/models", "/api/v1/ai/module-routing", "/api/v1/ai/sops"):
            assert (await model_mgr.get(path)).status_code == 200, path
        for path in ("/api/v1/ai/mcp/external", "/api/v1/ai/mcp/platform"):
            assert (await mcp_mgr.get(path)).status_code == 200, path
        for path in ("/api/v1/ai/skills", "/api/v1/ai/skills/store", "/api/v1/ai/skills/store/settings"):
            assert (await skill_mgr.get(path)).status_code == 200, path
        for method, path in (
            ("GET", "/api/v1/system/database-status"),
            ("GET", "/api/v1/ui/storage"),
            ("GET", "/api/v1/system/runtime-env"),
            ("POST", "/api/v1/system/check-update"),
        ):
            assert (await sys_view.request(method, path)).status_code == 200, path
