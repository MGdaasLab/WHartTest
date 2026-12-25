"""WHTEST-752：插件市场批量授权弹窗不得整包覆盖项目策略。

增量 opt-in 接口（PUT /api/v1/projects/{id}/policy/plugins/{plugin_id}）只按库里
现值合并单条插件规则：他人对模型/节点/MCP/Skills 与其他插件规则的并发修改不被
旧快照覆盖；access 保留服务端现值；权限与可见性口径同 PUT /policy；写操作照常
留痕并映射到「更新项目策略」通知事件。
"""

from __future__ import annotations

import copy
from typing import Any

from wharttest_contracts import (
    ProjectMcpPolicy,
    ProjectMcpServerRule,
    ProjectModelPolicy,
    ProjectNodePolicy,
    ProjectPluginPolicy,
    ProjectPluginRule,
    ProjectPolicy,
    ProjectSkillPolicy,
    RoleRecord,
)
from wharttest_server.app import create_app
from wharttest_server.asgi_client import AsgiTestClient
from wharttest_server.runtime import PlatformRuntime
from wharttest_services.notifications.catalog import match_route

PLUGIN = "com.acme.optin-probe"
OTHER = "com.acme.other-plugin"


def _rich_policy() -> ProjectPolicy:
    return ProjectPolicy(
        mcp=ProjectMcpPolicy(
            mode="custom",
            server_rules={
                "srv-1": ProjectMcpServerRule(
                    enabled=True, tool_mode="allowlist", allowed_tools=["tool-a"]
                )
            },
            platform_tool_mode="allowlist",
            allowed_platform_tools=["plat-tool"],
        ),
        skills=ProjectSkillPolicy(mode="custom", allowed_skill_ids=["skill-a"]),
        plugins=ProjectPluginPolicy(
            mode="custom",
            plugin_rules={
                PLUGIN: ProjectPluginRule(enabled=False, access="readonly"),
                OTHER: ProjectPluginRule(enabled=True, access="full"),
            },
        ),
        models=ProjectModelPolicy(
            mode="custom", allowed_model_ids=["m-1", "m-2"], default_model_id="m-1"
        ),
        nodes=ProjectNodePolicy(allowed_node_ids=[]),
    )


def _rule_url(project_id: str, plugin_id: str = PLUGIN) -> str:
    return f"/api/v1/projects/{project_id}/policy/plugins/{plugin_id}"


def test_incremental_optin_preserves_concurrent_policy_edits() -> None:
    """复现路径：甲打开弹窗拿快照 → 乙改默认模型/MCP/Skills、丙绑节点 → 甲应用勾选。

    乙与丙的并发修改必须全部保留，甲只改目标插件这一条规则。
    """
    rt = PlatformRuntime()
    app = create_app(rt)
    identity = rt.core.identity
    with AsgiTestClient(app) as client:
        r = client.post("/api/v1/projects", json={"name": "OptIn P", "key": "optin-p"})
        assert r.status_code == 200, r.text
        seed = client.put(
            "/api/v1/projects/optin-p/policy", json=_rich_policy().model_dump(by_alias=True)
        )
        assert seed.status_code == 200, seed.text

        # 管理员甲打开弹窗：持有此刻的项目快照（目标插件尚未开启）。
        snapshot = client.get("/api/v1/projects").json()
        snap_p = next(p for p in snapshot["items"] if p["id"] == "optin-p")
        assert snap_p["policy"]["plugins"]["pluginRules"][PLUGIN]["enabled"] is False

        # 管理员乙并发修改默认模型与 MCP/Skills（读现值后整份写回）。
        b_policy: dict[str, Any] = copy.deepcopy(
            client.get("/api/v1/projects/optin-p").json()["policy"]
        )
        b_policy["models"]["defaultModelId"] = "m-2"
        b_policy["mcp"]["allowedPlatformTools"] = ["plat-tool", "plat-tool-b"]
        b_policy["skills"]["allowedSkillIds"] = ["skill-a", "skill-b"]
        rb = client.put("/api/v1/projects/optin-p/policy", json=b_policy)
        assert rb.status_code == 200, rb.text
        # 管理员丙并发绑定执行节点（节点治理写路径的落点同样是策略库）。
        identity._policy_store()["optin-p"].nodes.allowed_node_ids = ["node-c"]

        # 甲勾选 P 应用：只提交增量开关，不携带旧快照里的整份策略。
        ra = client.put(_rule_url("optin-p"), json={"enabled": True})
        assert ra.status_code == 200, ra.text
        got = ra.json()["policy"]
        assert got["models"]["defaultModelId"] == "m-2"
        assert got["models"]["allowedModelIds"] == ["m-1", "m-2"]
        assert got["mcp"]["allowedPlatformTools"] == ["plat-tool", "plat-tool-b"]
        assert got["mcp"]["serverRules"]["srv-1"]["allowedTools"] == ["tool-a"]
        assert got["skills"]["allowedSkillIds"] == ["skill-a", "skill-b"]
        assert got["nodes"]["allowedNodeIds"] == ["node-c"]
        # 只动目标规则：enabled 翻转、access 保留服务端现值，其他插件规则与 mode 不动。
        assert got["plugins"]["pluginRules"][PLUGIN] == {"enabled": True, "access": "readonly"}
        assert got["plugins"]["pluginRules"][OTHER] == {"enabled": True, "access": "full"}
        assert got["plugins"]["mode"] == "custom"

        # 取消勾选（关闭）同样走增量：并发修改依旧不被覆盖。
        rd = client.put(_rule_url("optin-p"), json={"enabled": False})
        assert rd.status_code == 200, rd.text
        got_d = rd.json()["policy"]
        assert got_d["plugins"]["pluginRules"][PLUGIN] == {"enabled": False, "access": "readonly"}
        assert got_d["models"]["defaultModelId"] == "m-2"
        assert got_d["nodes"]["allowedNodeIds"] == ["node-c"]


def test_incremental_optin_new_rule_defaults_full_and_repeat_is_idempotent() -> None:
    rt = PlatformRuntime()
    app = create_app(rt)
    with AsgiTestClient(app) as client:
        r = client.post("/api/v1/projects", json={"name": "OptIn Q", "key": "optin-q"})
        assert r.status_code == 200, r.text
        r1 = client.put(_rule_url("optin-q"), json={"enabled": True})
        assert r1.status_code == 200, r1.text
        assert r1.json()["policy"]["plugins"]["pluginRules"][PLUGIN] == {
            "enabled": True,
            "access": "full",
        }
        # 重复应用同一开关：结果幂等，不产生第二条规则。
        r2 = client.put(_rule_url("optin-q"), json={"enabled": True})
        assert r2.status_code == 200, r2.text
        assert r2.json()["policy"] == r1.json()["policy"]


def test_incremental_optin_requires_policy_manage_permission() -> None:
    rt = PlatformRuntime()
    app = create_app(rt)
    identity = rt.core.identity
    identity._roles["writer_only"] = RoleRecord(
        id="writer_only",
        code="writer_only",
        name="Writer Only",
        role_type="自定义",
        permissions=["project.view", "project.write"],
    )
    identity._roles["policy_only"] = RoleRecord(
        id="policy_only",
        code="policy_only",
        name="Policy Only",
        role_type="自定义",
        permissions=["project.view", "project.policy.manage"],
    )
    with AsgiTestClient(app) as client:
        # WHTEST-726：项目成员必须是平台在用用户，先把两个成员对应的平台用户邀请出来。
        invited_ids: dict[str, str] = {}
        for display_name, email in (
            ("Writer User", "writer-user@example.com"),
            ("Policy User", "policy-user@example.com"),
        ):
            invited = client.post(
                "/api/v1/users/invite",
                json={
                    "email": email,
                    "displayName": display_name,
                    "role": "admin",
                    "initialPassword": "RbacGuard#2026",
                },
            )
            assert invited.status_code == 200, invited.text
            invited_ids[display_name] = str(invited.json()["id"])

        r = client.post(
            "/api/v1/projects",
            json={
                "name": "OptIn Guard",
                "key": "optin-guard",
                "members": [
                    {"name": "段先生", "systemRole": "管理员", "owner": True},
                    {"name": "Writer User", "systemRole": "成员", "owner": False},
                    {"name": "Policy User", "systemRole": "成员", "owner": False},
                ],
                "policy": {
                    "plugins": {
                        "mode": "custom",
                        "pluginRules": {PLUGIN: {"enabled": False, "access": "readonly"}},
                    }
                },
            },
        )
        assert r.status_code == 200, r.text

        # 只有 project.write 的角色不能走增量 opt-in（与 PUT /policy 同口径）。
        identity.set_role("writer_only")
        identity.current_display_name = "Writer User"
        denied = client.put(_rule_url("optin-guard"), json={"enabled": True})
        assert denied.status_code == 403
        assert denied.json()["code"] == "permission_denied"

        # policy_only 可以；拒绝与放行后策略都按预期。
        identity.set_role("policy_only")
        identity.current_display_name = "Policy User"
        # WHTEST-726 后成员行带真实 user_id，可见性按 user_id 匹配：会话指到刚邀请的用户。
        identity.current_user_id = invited_ids["Policy User"]
        allowed = client.put(_rule_url("optin-guard"), json={"enabled": True})
        assert allowed.status_code == 200, allowed.text
        assert allowed.json()["policy"]["plugins"]["pluginRules"][PLUGIN] == {
            "enabled": True,
            "access": "readonly",
        }
        identity.set_role("admin")
        after = client.get("/api/v1/projects/optin-guard").json()
        assert after["policy"]["plugins"]["pluginRules"][PLUGIN]["enabled"] is True


def test_incremental_optin_unknown_or_cross_tenant_project_404() -> None:
    rt = PlatformRuntime()
    app = create_app(rt)
    identity = rt.core.identity
    original_tenant = identity.current_tenant_id
    with AsgiTestClient(app) as client:
        r = client.post("/api/v1/projects", json={"name": "OptIn T", "key": "optin-t"})
        assert r.status_code == 200, r.text
        missing = client.put(_rule_url("no-such-project"), json={"enabled": True})
        assert missing.status_code == 404
        assert missing.json()["code"] == "project_not_found"
        # 跨租户一律 404（RLS 口径同 get_project）。
        identity.current_tenant_id = "t-other"
        cross = client.put(_rule_url("optin-t"), json={"enabled": True})
        assert cross.status_code == 404
        assert cross.json()["code"] == "project_not_found"
        identity.current_tenant_id = original_tenant
        assert (
            client.get("/api/v1/projects/optin-t").json()["policy"]["plugins"]["pluginRules"] == {}
        )


def test_incremental_optin_rejects_blank_plugin_id_and_missing_enabled() -> None:
    rt = PlatformRuntime()
    app = create_app(rt)
    with AsgiTestClient(app) as client:
        r = client.post("/api/v1/projects", json={"name": "OptIn V", "key": "optin-v"})
        assert r.status_code == 200, r.text
        blank = client.put(_rule_url("optin-v", "%20"), json={"enabled": True})
        assert blank.status_code == 400
        assert blank.json()["code"] == "invalid_plugin_id"
        # enabled 必填：缺字段由请求模型校验拒绝（422），不落任何写。
        missing = client.put(_rule_url("optin-v"), json={})
        assert missing.status_code == 422
        assert client.get("/api/v1/projects/optin-v").json()["policy"]["plugins"]["pluginRules"] == {}


def test_incremental_optin_is_audited_and_bound_to_policy_updated_event() -> None:
    # 通知目录：增量 opt-in 与整份策略更新映射同一事件，订阅策略更新的规则照常触发。
    assert (
        match_route(
            "PUT", "/api/v1/projects/{project_id}/policy/plugins/{plugin_id}", {"enabled": True}
        )
        == "project.policy_updated"
    )
    rt = PlatformRuntime()
    app = create_app(rt)
    with AsgiTestClient(app) as client:
        r = client.post("/api/v1/projects", json={"name": "OptIn A", "key": "optin-a"})
        assert r.status_code == 200, r.text
        ok = client.put(_rule_url("optin-a"), json={"enabled": True})
        assert ok.status_code == 200, ok.text
        items = rt.core.oplogs.query(page_size=50)["items"]
        assert any(
            it.get("path") == _rule_url("optin-a") and it.get("status") == "success"
            for it in items
        ), "增量 opt-in 写请求必须留操作日志"
