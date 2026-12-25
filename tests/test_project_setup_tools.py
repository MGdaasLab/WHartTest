"""内置项目版本与环境管理工具的回归测试。

覆盖：
1. ``wharttest__project_versions_list``：空版本提示、正常列出与默认版本标识、过滤归档、
   缺 project.view 403 fail-closed、不可见项目 404 不泄露存在性；
2. ``wharttest__project_version_create``：创建落库、立即成为默认活动版本（解除下游阻塞）、
   重名 409 可读错误、归档项目 400、缺 project.version.manage 403 fail-closed；
3. ``wharttest__project_environment_save``：新建环境（含 baseUrl / variables / testAccounts /
   insecureSkipVerify / isDefault）、部分更新保留既有敏感请求头 / 函数脚本 / 数据库凭证且响应
   绝不回显敏感原文、未放行域名带 outboundWarnings、放行后告警消失、缺 project.environment.manage 403；
4. 装配与治理：注册在独立 ``("builtin_project", "")`` 切片，owner 恒空串；进入 ``list_builtin_tool_metadata()``
   与 ``/api/v1/ai/tool-approval-rules``；聊天工具箱（主会话/快捷对话）可装配；只读模式自动过滤写工具；
   不受 ``unregister_domain_plugin_tools()`` 与 ``unregister_project_context_tools()`` 影响。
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
    PROJECT_CREATE_TOOL_NAME,
    PROJECT_ENVIRONMENT_DELETE_TOOL_NAME,
    PROJECT_ENVIRONMENT_SAVE_TOOL_NAME,
    PROJECT_OUTBOUND_ALLOWLIST_ADD_TOOL_NAME,
    PROJECT_SETUP_TOOL_NAMES,
    PROJECT_VERSION_CREATE_TOOL_NAME,
    PROJECT_VERSIONS_LIST_TOOL_NAME,
    build_agent_toolkit,
    get_platform_tool,
    get_platform_tool_owner,
    list_builtin_tool_metadata,
    normalize_chat_tool_scopes,
    unregister_domain_plugin_tools,
    unregister_project_context_tools,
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
SECRET_HEADER_VALUE = "Bearer sk-super-secret-header-token-888"
SECRET_FUNC_BODY = "return TOP_SECRET_SCRIPT_888"
SECRET_DB_PASS = "db-password-secret-888"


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


async def _call_wrapped_tool(tool: Any, **kwargs: Any) -> dict[str, Any]:
    res = tool.call(**kwargs)
    if hasattr(res, "__await__"):
        res = await res
    texts = [
        str(getattr(blk, "text", ""))
        for blk in (getattr(res, "content", None) or ())
        if getattr(blk, "text", None)
    ]
    return json.loads("".join(texts))


def _seed_roles_users_and_projects(admin: TestClient) -> dict[str, str]:
    mgr_role = admin.post(
        "/api/v1/roles",
        json={
            "name": "项目配置管理员",
            "code": "proj_setup_mgr",
            "dataScope": "本项目",
            "permissions": [
                "project.view",
                "project.version.manage",
                "project.environment.view",
                "project.environment.manage",
            ],
            "assignable": True,
        },
    )
    assert mgr_role.status_code == 200, mgr_role.text
    mgr_role_id = mgr_role.json()["id"]

    viewer_role = admin.post(
        "/api/v1/roles",
        json={
            "name": "项目只读成员",
            "code": "proj_setup_viewer",
            "dataScope": "本项目",
            "permissions": ["project.view"],
            "assignable": True,
        },
    )
    assert viewer_role.status_code == 200, viewer_role.text
    viewer_role_id = viewer_role.json()["id"]

    no_proj_role = admin.post(
        "/api/v1/roles",
        json={
            "name": "仅审计无项目权限成员",
            "code": "proj_setup_none",
            "dataScope": "本项目",
            "permissions": ["audit.view"],
            "assignable": True,
        },
    )
    assert no_proj_role.status_code == 200, no_proj_role.text
    no_proj_role_id = no_proj_role.json()["id"]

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

    mgr_id = _invite("mgr.setup@example.com", "Mgr Setup", mgr_role_id)
    viewer_id = _invite("viewer.setup@example.com", "Viewer Setup", viewer_role_id)
    no_perm_id = _invite("noperm.setup@example.com", "NoPerm Setup", no_proj_role_id)

    proj_a = admin.post(
        "/api/v1/projects",
        json={
            "name": "探索测试项目",
            "key": "setup-a",
            "description": "主测试项目",
            "members": [
                {"userId": mgr_id, "name": "Mgr Setup", "role": "member"},
                {"userId": viewer_id, "name": "Viewer Setup", "role": "member"},
            ],
        },
    )
    assert proj_a.status_code == 200, proj_a.text
    pid_a = proj_a.json()["id"]

    proj_hidden = admin.post(
        "/api/v1/projects",
        json={
            "name": "隐藏项目",
            "key": "setup-hidden",
            "description": "不可见",
            "members": [],
        },
    )
    assert proj_hidden.status_code == 200, proj_hidden.text
    pid_hidden = proj_hidden.json()["id"]

    return {
        "mgr_id": mgr_id,
        "viewer_id": viewer_id,
        "no_perm_id": no_perm_id,
        "pid_a": pid_a,
        "pid_hidden": pid_hidden,
    }


def test_project_versions_list_and_create_end_to_end_with_rbac(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """版本查询与创建：空库提示 → 创建落库 → 自动成为默认版本 → 重名/归档/越权 fail-closed。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime

    with TestClient(app) as admin:
        _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        ids = _seed_roles_users_and_projects(admin)
        list_tool = get_platform_tool(PROJECT_VERSIONS_LIST_TOOL_NAME)
        create_tool = get_platform_tool(PROJECT_VERSION_CREATE_TOOL_NAME)
        assert list_tool is not None and create_tool is not None

        # 1. 空项目先查版本 → 返回空列表与建版引导
        with _as_user(rt, ids["mgr_id"]):
            empty = asyncio.run(list_tool.handler(list_tool.input_model(projectId=ids["pid_a"])))
        assert empty["ok"] is True
        assert empty["total"] == 0
        assert empty["defaultVersionId"] is None
        assert PROJECT_VERSION_CREATE_TOOL_NAME in empty["message"]

        # 2. 只读成员缺 project.version.manage → 创建版本 403 fail-closed
        with _as_user(rt, ids["viewer_id"]):
            denied = asyncio.run(
                create_tool.handler(create_tool.input_model(projectId=ids["pid_a"], name="v1.0"))
            )
        assert denied["ok"] is False
        assert denied["code"] == "permission_denied"

        # 3. 无 project.view 成员查版本 → 403 fail-closed
        with _as_user(rt, ids["no_perm_id"]):
            denied_list = asyncio.run(list_tool.handler(list_tool.input_model(projectId=ids["pid_a"])))
        assert denied_list["ok"] is False
        assert denied_list["code"] == "permission_denied"

        # 4. 不可见项目 → 404 语义，不泄露存在性
        with _as_user(rt, ids["mgr_id"]):
            hidden_res = asyncio.run(list_tool.handler(list_tool.input_model(projectId=ids["pid_hidden"])))
        assert hidden_res["ok"] is False
        assert hidden_res["code"] == "project_not_found"

        # 5. 有权限成员创建版本 v1.0 → 落库且成为默认活动版本
        with _as_user(rt, ids["mgr_id"]):
            created = asyncio.run(
                create_tool.handler(
                    create_tool.input_model(
                        projectId=ids["pid_a"],
                        name="v1.0",
                        note="全量探索式自动化测试初始版本",
                    )
                )
            )
        assert created["ok"] is True, created
        ver_id = created["version"]["id"]
        assert created["version"]["name"] == "v1.0"
        assert created["version"]["status"] == "active"

        # 领域插件解析默认版本能立刻拿到该新建版本（解除「请先创建项目版本」阻塞）
        default_vid = asyncio.run(rt._domain_default_project_version("t-1", ids["pid_a"]))
        assert default_vid == ver_id

        # 6. 同名再次创建 → 409 version_name_conflict
        with _as_user(rt, ids["mgr_id"]):
            dup = asyncio.run(
                create_tool.handler(create_tool.input_model(projectId=ids["pid_a"], name="V1.0"))
            )
        assert dup["ok"] is False
        assert dup["code"] == "version_name_conflict"

        # 7. 再建 v1.1 并归档 v1.0，校验 includeArchived 开关
        with _as_user(rt, ids["mgr_id"]):
            created2 = asyncio.run(
                create_tool.handler(create_tool.input_model(projectId=ids["pid_a"], name="v1.1"))
            )
        assert created2["ok"] is True
        assert admin.post(f"/api/v1/projects/{ids['pid_a']}/versions/{ver_id}/archive").status_code == 200

        with _as_user(rt, ids["viewer_id"]):
            active_only = asyncio.run(list_tool.handler(list_tool.input_model(projectId=ids["pid_a"])))
            with_archived = asyncio.run(
                list_tool.handler(list_tool.input_model(projectId=ids["pid_a"], includeArchived=True))
            )
        assert active_only["total"] == 1
        assert active_only["defaultVersionId"] == created2["version"]["id"]
        assert with_archived["total"] == 2

        # 8. 归档项目拒绝建版
        assert admin.post(f"/api/v1/projects/{ids['pid_a']}/archive").status_code == 200
        with _as_user(rt, ids["mgr_id"]):
            archived_err = asyncio.run(
                create_tool.handler(create_tool.input_model(projectId=ids["pid_a"], name="v2.0"))
            )
        assert archived_err["ok"] is False
        assert archived_err["code"] == "project_archived"


def test_project_environment_save_create_update_sanitization_and_outbound_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """环境创建与部分更新：支持 baseUrl/testAccounts/TLS、保留既有敏感字段且绝不泄露原文、附带出网预检告警。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime

    with TestClient(app) as admin:
        _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        ids = _seed_roles_users_and_projects(admin)
        save_tool = get_platform_tool(PROJECT_ENVIRONMENT_SAVE_TOOL_NAME)
        assert save_tool is not None

        # 1. 缺 project.environment.manage → 403 fail-closed
        with _as_user(rt, ids["viewer_id"]):
            denied = asyncio.run(
                save_tool.handler(
                    save_tool.input_model(
                        projectId=ids["pid_a"],
                        name="测试环境",
                        baseUrl="https://office.example.com:4430",
                    )
                )
            )
        assert denied["ok"] is False
        assert denied["code"] == "permission_denied"

        # 2. 有权限新建环境（含 baseUrl + variables + testAccounts + insecureSkipVerify）
        with _as_user(rt, ids["mgr_id"]):
            created = asyncio.run(
                save_tool.handler(
                    save_tool.input_model(
                        projectId=ids["pid_a"],
                        name="探索测试环境",
                        baseUrl="https://office.example.com:4430",
                        variables=[{"key": "API_PREFIX", "value": "/api"}],
                        testAccounts=[
                            {"account": "qa_admin", "password": "QaPass@123", "role": "管理员"}
                        ],
                        insecureSkipVerify=True,
                    )
                )
            )
        assert created["ok"] is True, created
        assert created["action"] == "created"
        env = created["environment"]
        env_id = env["id"]
        assert env["name"] == "探索测试环境"
        assert env["baseUrl"] == "https://office.example.com:4430"
        assert env["isDefault"] is True
        assert env["insecureSkipVerify"] is True
        assert env["variables"] == [{"key": "API_PREFIX", "value": "/api"}]
        assert env["testAccounts"] == [
            {"account": "qa_admin", "password": "QaPass@123", "role": "管理员"}
        ]
        # 项目尚未配置出网白名单，应主动给出 outboundWarnings
        assert created.get("outboundWarnings")
        assert created["outboundWarnings"][0]["code"] == "target_not_allowed"

        # 3. 管理员在 Web 端补配敏感请求头 / 函数脚本 / 数据库密钥引用 + 放行目标主机白名单
        secret_resp = admin.post(
            f"/api/v1/projects/{ids['pid_a']}/secrets",
            json={
                "name": "env-db-kv",
                "kind": "kv",
                "items": [
                    {"key": "username", "value": "db_u"},
                    {"key": "password", "value": SECRET_DB_PASS},
                ],
            },
        )
        assert secret_resp.status_code == 201, secret_resp.text
        secret_id = secret_resp.json()["id"]

        put_resp = admin.put(
            f"/api/v1/projects/{ids['pid_a']}/environments/{env_id}",
            json={
                "headers": [{"key": "Authorization", "value": SECRET_HEADER_VALUE}],
                "functions": [{"name": "signReq", "description": "签名", "code": SECRET_FUNC_BODY}],
                "database": {
                    "type": "postgresql",
                    "host": "10.0.0.8",
                    "port": 5432,
                    "database": "app",
                    "schema": "public",
                    "secretId": secret_id,
                    "usernameKey": "username",
                    "passwordKey": "password",
                },
            },
        )
        assert put_resp.status_code == 200, put_resp.text

        pol_resp = admin.put(
            f"/api/v1/projects/{ids['pid_a']}/policy",
            json={"outbound": {"allowedTargets": ["office.example.com"]}},
        )
        assert pol_resp.status_code == 200, pol_resp.text

        # 4. AI 工具只更新 baseUrl/variables：原有 headers / functions / database 完整保留，且响应绝不泄露敏感原文
        with _as_user(rt, ids["mgr_id"]):
            updated = asyncio.run(
                save_tool.handler(
                    save_tool.input_model(
                        projectId=ids["pid_a"],
                        environmentId=env_id,
                        variables=[{"key": "API_PREFIX", "value": "/api/v2"}],
                    )
                )
            )
        assert updated["ok"] is True, updated
        assert updated["action"] == "updated"
        assert "outboundWarnings" not in updated  # 白名单放行后不再告警
        serialized = json.dumps(updated, ensure_ascii=False)
        assert SECRET_HEADER_VALUE not in serialized
        assert SECRET_FUNC_BODY not in serialized
        assert SECRET_DB_PASS not in serialized
        assert "10.0.0.8" not in serialized
        assert updated["environment"]["headerNames"] == ["Authorization"]
        assert updated["environment"]["functionNames"] == ["signReq"]
        assert updated["environment"]["database"]["secretName"] == "env-db-kv"

        # 4. mergeVariables=true 增量合并环境变量：刷新单变量不丢失其他变量
        merged_res = asyncio.run(
            save_tool.handler(
                save_tool.input_model(
                    projectId=ids["pid_a"],
                    environmentId=env_id,
                    variables=[{"key": "ACCESS_TOKEN", "value": "tok-new-1"}],
                    mergeVariables=True,
                )
            )
        )
        assert merged_res["ok"] is True
        merged_vars = {v["key"]: v["value"] for v in merged_res["environment"]["variables"]}
        assert merged_vars == {"API_PREFIX": "/api/v2", "ACCESS_TOKEN": "tok-new-1"}

        # 确认 REST 完整视图里原有 headers / functions / database 未被清空
        listed = admin.get(f"/api/v1/projects/{ids['pid_a']}/environments").json()["items"]
        full_env = next(item for item in listed if item["id"] == env_id)
        assert full_env["headers"] == [{"key": "Authorization", "value": SECRET_HEADER_VALUE}]
        assert full_env["functions"][0]["code"] == SECRET_FUNC_BODY
        assert full_env["database"]["host"] == "10.0.0.8"


def test_project_setup_tools_registration_toolkit_and_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """内置元数据、审批目录、聊天工具箱装配（含只读过滤）以及与其它切片卸载隔离。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime

    with TestClient(app) as admin:
        _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        ids = _seed_roles_users_and_projects(admin)

        # 1. 元数据与工具审批清单完整露出
        by_name = {item["name"]: item for item in list_builtin_tool_metadata()}
        for name in PROJECT_SETUP_TOOL_NAMES:
            assert name in by_name
            assert get_platform_tool(name) is not None
            assert get_platform_tool_owner(name) == ""
        approval_rules = admin.get("/api/v1/ai/tool-approval-rules").json()
        listed_names = {item["name"] for item in approval_rules["builtinTools"]}
        assert PROJECT_SETUP_TOOL_NAMES <= listed_names

        # 2. 对话工具箱装配：常规模式全挂载，只读模式只留 versions_list
        with _as_user(rt, ids["mgr_id"]):
            raw_scopes = build_chat_project_tool_scopes(rt, payload={"currentProjectId": ids["pid_a"]})
        scopes = normalize_chat_tool_scopes(raw_scopes)
        assert scopes is not None

        built_full = build_agent_toolkit(
            tool_bus=rt.agent_runner.tool_bus,
            ai_gateway=rt.core.ai_gateway,
            project_tool_scopes=scopes,
            tenant_id="t-1",
        )
        full_tools = asyncio.run(built_full.toolkit._get_available_tools(set()))
        assert PROJECT_SETUP_TOOL_NAMES <= set(full_tools.keys())

        built_ro = build_agent_toolkit(
            tool_bus=rt.agent_runner.tool_bus,
            ai_gateway=rt.core.ai_gateway,
            project_tool_scopes=scopes,
            tenant_id="t-1",
            read_only_only=True,
        )
        ro_tools = asyncio.run(built_ro.toolkit._get_available_tools(set()))
        assert PROJECT_VERSIONS_LIST_TOOL_NAME in ro_tools
        assert PROJECT_VERSION_CREATE_TOOL_NAME not in ro_tools
        assert PROJECT_ENVIRONMENT_SAVE_TOOL_NAME not in ro_tools

        # 3. 聊天工具调用（经过 PolicyAwareFunctionTool 包装）端到端打通
        with _as_user(rt, ids["mgr_id"]):
            res = asyncio.run(
                _call_wrapped_tool(
                    full_tools[PROJECT_VERSIONS_LIST_TOOL_NAME].tool,
                    projectId=ids["pid_a"],
                )
            )
        assert res["ok"] is True and res["projectId"] == ids["pid_a"]

        # 4. 切片隔离：卸载领域插件工具或导航工具不影响内置项目配置工具
        unregister_domain_plugin_tools()
        unregister_project_context_tools()
        for name in PROJECT_SETUP_TOOL_NAMES:
            assert get_platform_tool(name) is not None


def test_project_outbound_allowlist_add_rbac_validation_and_tls_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """访问名单增量追加工具：RBAC 403 / 非法条目拒绝 / 增量去重不删旧项 / approval=always / TLS 预检告警。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime

    with TestClient(app) as admin:
        _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        ids = _seed_roles_users_and_projects(admin)
        add_tool = get_platform_tool(PROJECT_OUTBOUND_ALLOWLIST_ADD_TOOL_NAME)
        assert add_tool is not None
        assert add_tool.approval == "always"
        assert add_tool.mode == "写"

        # 1. 无 project.policy.manage 权限 → 403 fail-closed
        with _as_user(rt, ids["mgr_id"]):
            denied = asyncio.run(
                add_tool.handler(
                    add_tool.input_model(projectId=ids["pid_a"], targets=["office.example.com"])
                )
            )
        assert denied["ok"] is False and denied["code"] == "permission_denied"

        # 2. 管理员预置一条白名单，再用工具增量追加（保留旧项 + 去重 + 拒绝非法条目）
        assert (
            admin.put(
                f"/api/v1/projects/{ids['pid_a']}/policy",
                json={"outbound": {"allowedTargets": ["existing.example.com"]}},
            ).status_code
            == 200
        )
        bad = asyncio.run(
            add_tool.handler(
                add_tool.input_model(projectId=ids["pid_a"], targets=["https://bad.example.com"])
            )
        )
        assert bad["ok"] is False and bad["code"] == "outbound_target_invalid"

        added = asyncio.run(
            add_tool.handler(
                add_tool.input_model(
                    projectId=ids["pid_a"],
                    targets=["EXISTING.example.com", "office.example.com", "10.0.0.0/24"],
                )
            )
        )
        assert added["ok"] is True, added
        assert added["added"] == ["office.example.com", "10.0.0.0/24"]
        assert added["allowedTargets"] == [
            "existing.example.com",
            "office.example.com",
            "10.0.0.0/24",
        ]

        # 3. TLS 握手预检：不 mock _probe_environment_tls_warning，真实走 resolve_target + TLS 握手分支
        import socket
        import ssl

        from wharttest_plugin_sdk import outbound as sdk_outbound

        save_tool = get_platform_tool(PROJECT_ENVIRONMENT_SAVE_TOOL_NAME)
        assert save_tool is not None

        class _DummySock:
            def __enter__(self) -> _DummySock:
                return self

            def __exit__(self, *_args: Any) -> None:
                return None

        class _ExpiredCtx:
            def wrap_socket(self, _sock: Any, *, server_hostname: str) -> Any:
                _ = server_hostname
                err = ssl.SSLCertVerificationError(10, "certificate has expired")
                err.verify_message = "certificate has expired"
                raise err

        monkeypatch.setattr(sdk_outbound, "resolve_host", lambda _host, _port: ("93.184.216.34",))
        monkeypatch.setattr(socket, "create_connection", lambda *_a, **_kw: _DummySock())
        monkeypatch.setattr(ssl, "create_default_context", lambda: _ExpiredCtx())

        saved = asyncio.run(
            save_tool.handler(
                save_tool.input_model(
                    projectId=ids["pid_a"],
                    name="证书过期环境",
                    baseUrl="https://office.example.com:4430",
                    insecureSkipVerify=False,
                )
            )
        )
        assert saved["ok"] is True
        assert saved["outboundWarnings"][0]["code"] == "tls_cert_expired"
        assert saved["outboundWarnings"][0]["host"] == "office.example.com"


def test_project_environment_delete_rbac_default_promotion_and_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """环境删除工具：approval=always / 缺权限 403 / 不存在 404 / 删除默认环境后自动顺延。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime

    with TestClient(app) as admin:
        _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        ids = _seed_roles_users_and_projects(admin)
        save_tool = get_platform_tool(PROJECT_ENVIRONMENT_SAVE_TOOL_NAME)
        del_tool = get_platform_tool(PROJECT_ENVIRONMENT_DELETE_TOOL_NAME)
        assert save_tool is not None and del_tool is not None
        assert del_tool.approval == "always"
        assert del_tool.mode == "写"

        with _as_user(rt, ids["mgr_id"]):
            env1 = asyncio.run(
                save_tool.handler(
                    save_tool.input_model(
                        projectId=ids["pid_a"],
                        name="环境一",
                        baseUrl="https://one.example.com",
                        isDefault=True,
                    )
                )
            )
            env2 = asyncio.run(
                save_tool.handler(
                    save_tool.input_model(
                        projectId=ids["pid_a"],
                        name="环境二-临时",
                        baseUrl="https://two.example.com",
                    )
                )
            )
        assert env1["ok"] is True and env2["ok"] is True
        env1_id = env1["environment"]["id"]
        env2_id = env2["environment"]["id"]

        # 1. 无 project.environment.manage 权限 → 403 fail-closed
        with _as_user(rt, ids["viewer_id"]):
            denied = asyncio.run(
                del_tool.handler(del_tool.input_model(projectId=ids["pid_a"], environmentId=env2_id))
            )
        assert denied["ok"] is False and denied["code"] == "permission_denied"

        # 2. 不存在的环境 ID → 404
        with _as_user(rt, ids["mgr_id"]):
            missing = asyncio.run(
                del_tool.handler(del_tool.input_model(projectId=ids["pid_a"], environmentId="env-nonexistent"))
            )
        assert missing["ok"] is False and missing["code"] == "environment_not_found"

        # 3. 删除默认环境 env1 → 自动顺延 env2 为默认
        with _as_user(rt, ids["mgr_id"]):
            deleted = asyncio.run(
                del_tool.handler(del_tool.input_model(projectId=ids["pid_a"], environmentId=env1_id))
            )
        assert deleted["ok"] is True, deleted
        assert deleted["deleted"] == env1_id
        assert deleted["remainingTotal"] == 1
        items = admin.get(f"/api/v1/projects/{ids['pid_a']}/environments").json()["items"]
        assert len(items) == 1 and items[0]["id"] == env2_id and items[0]["isDefault"] is True


def test_project_create_tool_creates_project_with_rbac_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """wharttest__project_create：真实建项目 + 重名 / 保留字 / 缺 project.create 权限 fail-closed。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime

    with TestClient(app) as admin:
        _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        ids = _seed_roles_users_and_projects(admin)
        create_tool = get_platform_tool(PROJECT_CREATE_TOOL_NAME)
        assert create_tool is not None
        assert create_tool.mode == "写" and create_tool.approval == "never"

        with _as_user(rt, "u-admin"):
            created = asyncio.run(
                create_tool.handler(
                    create_tool.input_model(
                        name="AI 创建项目",
                        key="ai-created",
                        description="由工具创建",
                        testingNotes="工具测试备注",
                        template="空白项目",
                    )
                )
            )
        assert created["ok"] is True, created
        assert created["projectId"] == "ai-created"
        assert created["projectName"] == "AI 创建项目"
        assert created["project"]["status"] == "active"
        detail = admin.get("/api/v1/projects/ai-created")
        assert detail.status_code == 200, detail.text
        body = detail.json()
        assert body["name"] == "AI 创建项目"
        assert body["description"] == "由工具创建"
        assert body["testingNotes"] == "工具测试备注"

        # key 重名 → 409 conflict；系统保留字 → 400 reserved_project_key
        with _as_user(rt, "u-admin"):
            duplicate = asyncio.run(
                create_tool.handler(create_tool.input_model(name="重复项目", key="ai-created"))
            )
        assert duplicate["ok"] is False and duplicate["code"] == "conflict"
        with _as_user(rt, "u-admin"):
            reserved = asyncio.run(
                create_tool.handler(create_tool.input_model(name="保留字项目", key="overview"))
            )
        assert reserved["ok"] is False and reserved["code"] == "reserved_project_key"

        # 只读成员没有 project.create 权限 → 403 fail-closed，且不会建出项目
        with _as_user(rt, ids["viewer_id"]):
            denied = asyncio.run(
                create_tool.handler(create_tool.input_model(name="无权限项目", key="ai-denied"))
            )
        assert denied["ok"] is False and denied["code"] == "permission_denied"
        assert admin.get("/api/v1/projects/ai-denied").status_code == 404

        # 省略 key：服务端生成 proj-xxxxxx，仍返回真实 projectId
        with _as_user(rt, "u-admin"):
            generated = asyncio.run(
                create_tool.handler(create_tool.input_model(name="自动标识项目"))
            )
        assert generated["ok"] is True
        assert generated["projectId"].startswith("proj-")
