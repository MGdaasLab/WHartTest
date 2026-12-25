"""AI 只读环境工具（wharttest__project_environments）的权限矩阵与脱敏回归。

覆盖：
1. 持 project.environment.view 的成员：工具经 build_agent_toolkit 装配（真实 runner 注入链），
   返回脱敏内容——变量键值明文；请求头 / 函数只列名称；数据库只列引用名与取值键名。
2. 未持有点：403 语义（project_environment_permission_denied），任何敏感原文都不出现。
3. 平台层会话（无项目上下文）：明确提示先进入项目。
4. 显式 projectId 不存在 / 不可见 / 跨租户：404 语义 project_not_found，不泄露存在性。
5. 脱敏只遮值不遮键名：请求头 / 函数 / 密钥的名称照常出现。
6. 服务层 describe_environments_for_ai 单独回归：AI 数据面不回传敏感原文，REST 列表行为不变。
7. 「插件工具权限」汇报工具（wharttest__list_accessible_projects）输出结构保持兼容。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from wharttest_ai import (
    ACCESSIBLE_PROJECTS_TOOL_NAME,
    PROJECT_ENVIRONMENTS_TOOL_NAME,
    build_agent_toolkit,
    normalize_chat_tool_scopes,
)
from wharttest_server.app import create_app
from wharttest_server.chat_scope import build_chat_project_tool_scopes
from wharttest_services.identity.common import (
    RequestIdentityContext,
    bind_request_context,
    reset_request_context,
)

ADMIN_EMAIL = "admin@admin.com"
ADMIN_PWD = "123456"
MEMBER_PWD = "UserPass@12345"
# 故意刺眼的敏感原文：断言它们绝不出现在 AI 工具返回里。
HEADER_VALUE = "Bearer sk-live- Abracadabra-token"
HEADER_VALUE_2 = "trace-secret-value-42"
FUNCTION_CODE = "return TOP_SECRET_FUNCTION_BODY_9527"
SECRET_PASSWORD_VALUE = "db-pass-secret-9527"
SECRET_USERNAME_VALUE = "db-user-9527"
ENV_VIEW_ROLE = "env_view_member"
# 测试账号是有意明文的测试凭据（2026-12-16 裁决）：AI 摘要要带出它们，所以不进 sensitive 清单。
TEST_ACCOUNT_NAME = "case-admin-9527"
TEST_ACCOUNT_PASSWORD = "case-login-pass-9527"
TEST_ACCOUNT_ROLE = "管理员"


@contextmanager
def _as_user(rt: Any, user_id: str, tenant_id: str = "t-1") -> Iterator[None]:
    user = rt.core.identity._users[user_id]
    tok = bind_request_context(
        RequestIdentityContext(
            user_id=str(user.get("id") or user_id),
            tenant_id=tenant_id,
            role=str(user.get("role") or ""),
            display_name=str(user.get("displayName") or user_id),
            email=str(user.get("email") or ""),
        )
    )
    try:
        yield
    finally:
        reset_request_context(tok)


def _login(client: TestClient, email: str, password: str) -> None:
    resp = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


def _build_env_project(rt: Any, admin: TestClient) -> dict[str, Any]:
    """建角色 / 用户 / 两个项目与完整环境数据；返回 ids 与敏感原文清单。"""
    view_role = admin.post(
        "/api/v1/roles",
        json={
            "name": "环境查看成员",
            "code": ENV_VIEW_ROLE,
            "dataScope": "本项目",
            "permissions": ["project.view", "project.environment.view"],
            "assignable": True,
        },
    )
    assert view_role.status_code == 200, view_role.text
    view_role_id = view_role.json()["id"]

    plain_role = admin.post(
        "/api/v1/roles",
        json={
            "name": "普通成员",
            "code": "env_plain_member",
            "dataScope": "本项目",
            "permissions": ["project.view"],
            "assignable": True,
        },
    )
    assert plain_role.status_code == 200, plain_role.text
    plain_role_id = plain_role.json()["id"]

    def _invite(email: str, name: str, role_id: str) -> str:
        resp = admin.post(
            "/api/v1/users/invite",
            json={
                "email": email,
                "displayName": name,
                "role": role_id,
                "initialPassword": MEMBER_PWD,
            },
        )
        assert resp.status_code == 200, resp.text
        return resp.json()["id"]

    alice_id = _invite("alice.envtool@example.com", "Alice Env", view_role_id)
    bob_id = _invite("bob.envtool@example.com", "Bob Plain", plain_role_id)

    proj_a = admin.post(
        "/api/v1/projects",
        json={
            "name": "环境项目甲",
            "key": "env-tool-a",
            "description": "desc-a",
            "members": [{"userId": alice_id, "name": "Alice Env", "role": "member"}],
        },
    )
    assert proj_a.status_code == 200, proj_a.text
    pid_a = proj_a.json()["id"]

    proj_b = admin.post(
        "/api/v1/projects",
        json={
            "name": "绝密项目乙",
            "key": "env-tool-b",
            "description": "desc-b",
            "members": [{"userId": bob_id, "name": "Bob Plain", "role": "member"}],
        },
    )
    assert proj_b.status_code == 200, proj_b.text
    pid_b = proj_b.json()["id"]

    secret = admin.post(
        f"/api/v1/projects/{pid_a}/secrets",
        json={
            "name": "pg-main-credentials",
            "kind": "kv",
            "items": [
                {"key": "username", "value": SECRET_USERNAME_VALUE},
                {"key": "password", "value": SECRET_PASSWORD_VALUE},
            ],
        },
    )
    assert secret.status_code == 201, secret.text
    secret_id = secret.json()["id"]

    base = f"/api/v1/projects/{pid_a}/environments"
    glob = admin.put(
        f"{base}/global",
        json={
            "variables": [{"key": "GLOBAL_VAR", "value": "global-value-ok"}],
            "headers": [{"key": "X-Global-Trace", "value": HEADER_VALUE_2}],
        },
    )
    assert glob.status_code == 200, glob.text

    created = admin.post(
        base,
        json={
            "name": "生产环境",
            "baseUrl": "https://prod.example.com",
            "variables": [{"key": "BASE_PATH", "value": "/api/v1"}],
            "headers": [{"key": "Authorization", "value": HEADER_VALUE}],
            "functions": [{"name": "signRequest", "description": "签名", "code": FUNCTION_CODE}],
            "database": {
                "type": "postgresql",
                "host": "db.internal",
                "port": 5432,
                "database": "app",
                "schema": "public",
                "secretId": secret_id,
                "usernameKey": "username",
                "passwordKey": "password",
            },
            "testAccounts": [
                {"account": TEST_ACCOUNT_NAME, "password": TEST_ACCOUNT_PASSWORD, "role": TEST_ACCOUNT_ROLE}
            ],
        },
    )
    assert created.status_code == 201, created.text

    return {
        "alice_id": alice_id,
        "bob_id": bob_id,
        "pid_a": pid_a,
        "pid_b": pid_b,
        "secret_id": secret_id,
        "sensitive": [HEADER_VALUE, HEADER_VALUE_2, FUNCTION_CODE, SECRET_PASSWORD_VALUE, SECRET_USERNAME_VALUE],
    }


def _scopes_for(rt: Any, user_id: str, *, current_project_id: str) -> Any:
    with _as_user(rt, user_id):
        raw = build_chat_project_tool_scopes(rt, payload={"currentProjectId": current_project_id})
    return normalize_chat_tool_scopes(raw)


async def _call_tool(tool: Any, **kwargs: Any) -> dict[str, Any]:
    result = tool.call(**kwargs)
    if hasattr(result, "__await__"):
        result = await result
    texts = []
    for blk in getattr(result, "content", None) or ():
        txt = getattr(blk, "text", None)
        if txt:
            texts.append(str(txt))
    return json.loads("".join(texts))


def test_project_environments_ai_tool_matrix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """装配 / 权限 / 上下文 / 404 / 脱敏全矩阵（走真实 runner 注入链）。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime
    with TestClient(app) as admin:
        _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        ids = _build_env_project(rt, admin)

        # 1) 持 project.environment.view 的 alice：工具装配可见，返回脱敏内容。
        scopes_alice = _scopes_for(rt, ids["alice_id"], current_project_id=ids["pid_a"])
        assert scopes_alice is not None
        # 与真实回合同一装配路径：直接复用 runner 上服务端注入的 provider / 权限 resolver，
        # 同时验证 lifecycle 装配把数据链路接通。
        provider = rt.agent_runner._environments_provider
        resolver = rt.agent_runner._environment_view_resolver
        assert callable(provider) and callable(resolver)
        built = build_agent_toolkit(
            tool_bus=rt.agent_runner.tool_bus,
            ai_gateway=rt.core.ai_gateway,
            project_tool_scopes=scopes_alice,
            tenant_id="t-1",
            environments_provider=provider,
            environment_view_resolver=resolver,
        )
        tools = asyncio.run(built.toolkit._get_available_tools(set()))
        assert PROJECT_ENVIRONMENTS_TOOL_NAME in tools
        # 权限 resolver 在调用时按请求上下文判定：工具调用要落在 alice 的身份上下文里。
        with _as_user(rt, ids["alice_id"]):
            res = asyncio.run(
                _call_tool(tools[PROJECT_ENVIRONMENTS_TOOL_NAME].tool)
            )
        assert res["ok"] is True, res
        assert res["projectId"] == ids["pid_a"]
        assert res["isCurrent"] is True
        text = json.dumps(res, ensure_ascii=False)
        # 明文（非敏感配置）：URL 与变量键值。
        assert "https://prod.example.com" in text
        assert "BASE_PATH" in text and "/api/v1" in text
        assert "GLOBAL_VAR" in text and "global-value-ok" in text
        # 脱敏只遮值不遮键名：名称全部在。
        assert "Authorization" in text
        assert "X-Global-Trace" in text
        assert "signRequest" in text
        assert "pg-main-credentials" in text
        assert "usernameKey" in text and "passwordKey" in text
        # 敏感原文绝不出现：请求头值 / 函数代码 / 密钥条目值。
        for needle in ids["sensitive"]:
            assert needle not in text, needle
        # 数据库只列引用：主机 / 端口 / 类型也不进 AI 视图。
        assert "db.internal" not in text
        assert "TOP_SECRET" not in text
        # 测试账号是有意明文的测试凭据：随摘要带出，供登录 / 权限类用例直接引用。
        assert TEST_ACCOUNT_NAME in text and TEST_ACCOUNT_PASSWORD in text
        assert TEST_ACCOUNT_ROLE in text

        # 2) 未持有 project.environment.view 的 bob：403 语义，敏感原文不出现。
        scopes_bob = _scopes_for(rt, ids["bob_id"], current_project_id=ids["pid_b"])
        assert scopes_bob is not None
        built_bob = build_agent_toolkit(
            tool_bus=rt.agent_runner.tool_bus,
            ai_gateway=rt.core.ai_gateway,
            project_tool_scopes=scopes_bob,
            tenant_id="t-1",
            environments_provider=provider,
            environment_view_resolver=resolver,
        )
        tools_bob = asyncio.run(built_bob.toolkit._get_available_tools(set()))
        assert PROJECT_ENVIRONMENTS_TOOL_NAME in tools_bob
        with _as_user(rt, ids["bob_id"]):
            denied = asyncio.run(
                _call_tool(tools_bob[PROJECT_ENVIRONMENTS_TOOL_NAME].tool)
            )
        assert denied["ok"] is False
        assert denied["code"] == "project_environment_permission_denied"
        assert "project.environment.view" in denied["message"]
        # bob 的项目乙也有环境数据吗？没有也没关系：403 先于取数。
        for needle in ids["sensitive"]:
            assert needle not in json.dumps(denied, ensure_ascii=False)

        # 3) 平台层会话（无项目上下文）：明确提示。
        scopes_plat = _scopes_for(rt, ids["alice_id"], current_project_id="")
        assert scopes_plat is not None and scopes_plat.current_project_id == ""
        built_plat = build_agent_toolkit(
            tool_bus=rt.agent_runner.tool_bus,
            ai_gateway=rt.core.ai_gateway,
            project_tool_scopes=scopes_plat,
            tenant_id="t-1",
            environments_provider=provider,
            environment_view_resolver=resolver,
        )
        tools_plat = asyncio.run(built_plat.toolkit._get_available_tools(set()))
        assert PROJECT_ENVIRONMENTS_TOOL_NAME in tools_plat
        with _as_user(rt, ids["alice_id"]):
            plat_res = asyncio.run(
                _call_tool(tools_plat[PROJECT_ENVIRONMENTS_TOOL_NAME].tool)
            )
        assert plat_res["ok"] is False
        assert plat_res["code"] == "platform_layer_no_project_context"
        assert "平台层" in plat_res["message"]

        # 4) 显式 projectId：不可见 / 不存在同口径 404，不泄露存在性（alice 自己的身份上下文）。
        with _as_user(rt, ids["alice_id"]):
            hidden = asyncio.run(
                _call_tool(tools[PROJECT_ENVIRONMENTS_TOOL_NAME].tool, projectId=ids["pid_b"])
            )
            assert hidden["ok"] is False and hidden["code"] == "project_not_found"
            assert "绝密项目乙" not in json.dumps(hidden, ensure_ascii=False)
            missing = asyncio.run(
                _call_tool(tools[PROJECT_ENVIRONMENTS_TOOL_NAME].tool, projectId="p-ghost-000")
            )
            assert missing["ok"] is False and missing["code"] == "project_not_found"

            # 5) 显式传可见的另一个项目（alice 自己可见集合内的当前项目）走同一数据源。
            explicit = asyncio.run(
                _call_tool(tools[PROJECT_ENVIRONMENTS_TOOL_NAME].tool, projectId=ids["pid_a"])
            )
            assert explicit["ok"] is True and explicit["isCurrent"] is True

        # 6) 「插件工具权限」汇报工具输出保持兼容（结构与既有字段不删减）。
        assert ACCESSIBLE_PROJECTS_TOOL_NAME in tools
        disc = asyncio.run(_call_tool(tools[ACCESSIBLE_PROJECTS_TOOL_NAME].tool))
        assert disc["ok"] is True
        rec = next(p for p in disc["projects"] if p["projectId"] == ids["pid_a"])
        assert {"projectId", "name", "status", "isCurrent", "pluginTools", "mcpServers", "skills"} <= set(rec)


def test_describe_environments_for_ai_service_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """服务层 AI 摘要不回传敏感原文；REST 列表行为保持不变。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime
    with TestClient(app) as admin:
        _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        ids = _build_env_project(rt, admin)
        pid = ids["pid_a"]

        summary = asyncio.run(
            rt.core.project_config.describe_environments_for_ai("t-1", pid)
        )
        text = json.dumps(summary, ensure_ascii=False)
        assert summary["total"] == 1
        env = summary["items"][0]
        assert env["baseUrl"] == "https://prod.example.com"
        assert env["variables"] == [{"key": "BASE_PATH", "value": "/api/v1"}]
        assert env["headerNames"] == ["Authorization"]
        assert env["functionNames"] == ["signRequest"]
        assert env["database"]["secretName"] == "pg-main-credentials"
        assert env["database"]["hasSecret"] is True
        assert env["testAccounts"] == [
            {"account": TEST_ACCOUNT_NAME, "password": TEST_ACCOUNT_PASSWORD, "role": TEST_ACCOUNT_ROLE}
        ]
        assert summary["global"]["headerNames"] == ["X-Global-Trace"]
        for needle in ids["sensitive"]:
            assert needle not in text, needle

        # REST 列表保持完整视图（含请求头值与测试账号，供人工页面使用），行为不变。
        listing = admin.get(f"/api/v1/projects/{pid}/environments")
        assert listing.status_code == 200, listing.text
        assert HEADER_VALUE in listing.text
        assert TEST_ACCOUNT_PASSWORD in listing.text