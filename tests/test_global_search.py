"""Tests for unified global command-palette search (`GET /api/v1/search`).

验证：
1. 未认证请求 fail-closed 返回 401；
2. 管理员检索项目、会话、模型、MCP、Skills、智能团队、节点、插件及项目层版本/仓库，且响应严禁包含任何凭据/密钥字段；
3. 受限只读角色按 RBAC 裁剪：不返回未授权节点/插件/他人私密会话/无权访问项目的版本与仓库，同时返回 200 无 403 噪音。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_contracts import ProjectCreateRequest
from wharttest_server.app import create_app


def _client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


FORBIDDEN_SECRET_KEYS = {
    "apiKey",
    "apiKeyMasked",
    "authToken",
    "authTokenMasked",
    "customHeaders",
    "customHeadersMasked",
    "headers",
    "credential",
    "credentialHash",
    "secret",
    "hookUrl",
    "password",
    "passwordHash",
    "workdir",
    "allowedRoots",
}


def _collect_keys(obj: Any) -> set[str]:
    keys: set[str] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            keys.add(str(k))
            keys.update(_collect_keys(v))
    elif isinstance(obj, list):
        for item in obj:
            keys.update(_collect_keys(item))
    return keys


@pytest.mark.asyncio
async def test_global_search_requires_auth(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=True)
    async with _client(app) as client:
        resp = await client.get("/api/v1/search", params={"q": "demo"})
        assert resp.status_code == 401


@pytest.mark.asyncio
async def test_global_search_returns_ranked_resources_without_secrets(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=False)
    rt = app.state.runtime
    tenant_id = rt.core.identity.current_tenant_id

    proj = rt.core.identity.create_project(
        ProjectCreateRequest(name="Alpha QA", description="Core automation workspace")
    )
    rt.core.chat.create_session(
        {"title": "排查 Alpha 登录故障"},
        owner_user_id=rt.core.identity.current_user_id,
        tenant_id=tenant_id,
        project_id=proj.id,
    )
    rt.core.ai_gateway.save_model(
        {
            "name": "Alpha DeepSeek",
            "provider": "DeepSeek",
            "modelId": "deepseek-chat",
            "baseUrl": "https://api.deepseek.com/v1",
            "apiKey": "sk-super-secret-plaintext-key-9999",
            "customHeaders": {"X-Secret-Header": "top-secret-header-value"},
            "enabled": True,
        }
    )
    rt.core.ai_gateway.add_external_mcp(
        {
            "name": "Alpha MCP Server",
            "transport": "sse",
            "command": "https://mcp.example.com/sse",
            "authToken": "mcp-bearer-secret-token-777",
            "headers": {"Authorization": "Bearer raw-secret"},
            "enabled": True,
        }, user_id="u-admin", can_manage=True,
    )
    await rt.core.project_config.create_version(
        tenant_id,
        proj.id,
        (rt.core.identity.current_user_id, "Admin"),
        {"name": "v2.4-alpha", "note": "Release candidate"},
    )

    async with _client(app) as client:
        # 1. Filtered search across resources + active project versions
        resp = await client.get(
            "/api/v1/search",
            params={"q": "alpha", "projectId": proj.id},
        )
        assert resp.status_code == 200
        body = resp.json()

        assert any(p["id"] == proj.id and p["name"] == "Alpha QA" for p in body["projects"])
        assert any("排查 Alpha 登录故障" in s["title"] for s in body["sessions"])
        assert any(m["name"] == "Alpha DeepSeek" for m in body["models"])
        assert any(m["name"] == "Alpha MCP Server" for m in body["mcpServers"])
        assert any(v["name"] == "v2.4-alpha" for v in body["versions"])

        # Strict secret redaction invariant
        dumped = json.dumps(body, ensure_ascii=False)
        assert "sk-super-secret" not in dumped
        assert "top-secret-header-value" not in dumped
        assert "mcp-bearer-secret-token" not in dumped
        assert not (FORBIDDEN_SECRET_KEYS & _collect_keys(body))

        # 2. Empty query returns bounded preview (<= 4 per category; WHTEST-1613:
        #    projects are exempt — the palette browse view must list every visible project)
        empty_resp = await client.get("/api/v1/search", params={"q": "", "projectId": proj.id})
        assert empty_resp.status_code == 200
        empty_body = empty_resp.json()
        for bucket in (
            "sessions",
            "models",
            "mcpServers",
            "skills",
            "sops",
            "nodes",
            "plugins",
            "versions",
            "repos",
        ):
            assert len(empty_body[bucket]) <= 4


@pytest.mark.asyncio
async def test_global_search_empty_query_lists_all_visible_projects(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """WHTEST-1613：空词浏览态「项目」节不再被 4 条预览截断。

    面板打开（无检索词）是导航场景：全部可见的非归档项目都要出现在「项目」节里；
    已归档项目仍不出现在空词浏览里；带词检索仍按 limit 截断。
    """
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=False)
    rt = app.state.runtime

    seeded = ["巡检平台A", "巡检平台B", "巡检平台C", "巡检平台D", "巡检平台E", "巡检平台F"]
    for name in seeded:
        rt.core.identity.create_project(ProjectCreateRequest(name=name))
    archived = rt.core.identity.create_project(ProjectCreateRequest(name="巡检平台归档"))
    rt.core.identity.archive_project(archived.id)

    async with _client(app) as client:
        empty_body = (await client.get("/api/v1/search", params={"q": ""})).json()
        names = [p["name"] for p in empty_body["projects"]]
        for name in seeded:
            assert name in names, f"空词浏览必须展示项目 {name}"
        assert "巡检平台归档" not in names, "空词浏览不展示已归档项目"

        searched_body = (await client.get("/api/v1/search", params={"q": "巡检", "limit": 8})).json()
        assert len(searched_body["projects"]) <= 8, "带词检索仍按 limit 截断"


@pytest.mark.asyncio
async def test_global_search_enforces_rbac_and_project_isolation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=True)
    rt = app.state.runtime
    tenant_id = rt.core.identity.current_tenant_id

    # Seed admin-only private project, admin session, and version
    secret_proj = rt.core.identity.create_project(
        ProjectCreateRequest(name="Secret Vault Project", description="Admins only")
    )
    await rt.core.project_config.create_version(
        tenant_id,
        secret_proj.id,
        (rt.core.identity.current_user_id, "Admin"),
        {"name": "v9.9-secret", "note": "Private"},
    )
    rt.core.chat.create_session(
        {"title": "管理员机密对话"},
        owner_user_id=rt.core.identity.current_user_id,
        tenant_id=tenant_id,
        project_id=secret_proj.id,
    )

    async with _client(app) as admin, _client(app) as viewer:
        login_admin = await admin.post(
            "/api/v1/auth/login",
            json={"email": "admin@admin.com", "password": "123456"},
        )
        assert login_admin.status_code == 200, login_admin.text

        orgs = (await admin.get("/api/v1/organizations")).json()["items"]
        root_name = next((o["name"] for o in orgs if o.get("isRoot")), orgs[0]["name"])

        role_resp = await admin.post(
            "/api/v1/roles",
            json={
                "code": "search-viewer",
                "name": "SearchViewer",
                "description": "Read-only project viewer",
                "permissions": ["project.view"],
            },
        )
        assert role_resp.status_code in (200, 201), role_resp.text

        invited = await admin.post(
            "/api/v1/users/invite",
            json={
                "email": "search-viewer@example.com",
                "displayName": "Search Viewer",
                "role": "search-viewer",
                "orgName": root_name,
                "initialPassword": "ViewerPass#2026",
            },
        )
        assert invited.status_code == 200, invited.text

        login_viewer = await viewer.post(
            "/api/v1/auth/login",
            json={"email": "search-viewer@example.com", "password": "ViewerPass#2026"},
        )
        assert login_viewer.status_code == 200, login_viewer.text

        # Probe restricted resources + unauthorized projectId
        resp = await viewer.get(
            "/api/v1/search",
            params={"q": "", "projectId": secret_proj.id},
        )
        assert resp.status_code == 200
        body = resp.json()
        # No plugin.manage / license.manage -> plugins omitted
        assert body["plugins"] == []
        # No node.view / node.manage / node.exec -> nodes omitted
        assert body["nodes"] == []
        # Non-member cannot see secret_proj or its versions/repos
        assert all(p["id"] != secret_proj.id for p in body["projects"])
        assert body["versions"] == []
        assert body["repos"] == []
        # Non-admin cannot see admin's chat session
        assert all("管理员机密对话" not in s["title"] for s in body["sessions"])
