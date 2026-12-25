"""WHTEST-1173：LLM 对话可查询已归档项目。

归档项目进入对话工具作用域（发现工具可见、读插件工具可执行）；
写模式对归档项目保持 fail-closed（``tool_not_allowed_in_project``），
可见性口径（成员名单 / 管理员全可见）不因归档改变。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_ai.project_tool_scope import (
    AccessibleProjectsInput,
    authorized_projects_for_plugin_tool,
    build_accessible_projects_tool,
    inject_project_id_schema,
    normalize_chat_tool_scopes,
    resolve_plugin_tool_target_project,
)
from wharttest_server import create_app
from wharttest_server.chat_scope import build_chat_project_tool_scopes
from wharttest_services.identity.common import (
    RequestIdentityContext,
    bind_request_context,
    reset_request_context,
)

ADMIN_EMAIL = "admin@admin.com"
ADMIN_PWD = "123456"
USER_PWD = "ArchivedScope#2026"
PROBE_TOOL = "wharttest__probe-not-optin__read_items"


@contextmanager
def _as_user(rt: Any, email: str, tenant_id: str = "t-1") -> Iterator[None]:
    user = next(u for u in rt.core.identity._users.values() if u.get("email") == email)  # noqa: SLF001 - test helper
    tok = bind_request_context(
        RequestIdentityContext(
            user_id=str(user["id"]),
            tenant_id=tenant_id,
            role=str(user.get("role") or ""),
            display_name=str(user.get("displayName") or ""),
            email=str(user.get("email") or ""),
        )
    )
    try:
        yield
    finally:
        reset_request_context(tok)


def _client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _login(client: AsyncClient, email: str, password: str) -> None:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_archived_projects_enter_chat_scope_readonly_whtest1173() -> None:
    app = create_app(database_url=":memory:", require_auth=True)
    await app.state.runtime.start()
    rt = app.state.runtime
    try:
        async with _client(app) as admin:
            await _login(admin, ADMIN_EMAIL, ADMIN_PWD)

            role = await admin.post(
                "/api/v1/roles",
                json={
                    "name": "归档可见成员",
                    "code": "archived_scope_member",
                    "permissions": ["project.view"],
                    "assignable": True,
                },
            )
            assert role.status_code == 200, role.text

            insider = await admin.post(
                "/api/v1/users/invite",
                json={
                    "email": "archived-insider@example.com",
                    "displayName": "归档成员",
                    "role": role.json()["id"],
                    "initialPassword": USER_PWD,
                },
            )
            outsider = await admin.post(
                "/api/v1/users/invite",
                json={
                    "email": "archived-outsider@example.com",
                    "displayName": "圈外用户",
                    "role": role.json()["id"],
                    "initialPassword": USER_PWD,
                },
            )
            assert insider.status_code == outsider.status_code == 200, (insider.text, outsider.text)

            created_active = await admin.post(
                "/api/v1/projects",
                json={
                    "name": "活跃项目",
                    "key": "whtest1173-active",
                    "members": [{"name": "归档成员", "role": "member"}],
                },
            )
            created_archived = await admin.post(
                "/api/v1/projects",
                json={
                    "name": "归档项目",
                    "key": "whtest1173-archived",
                    "members": [{"name": "归档成员", "role": "member"}],
                },
            )
            assert created_active.status_code == created_archived.status_code == 200, (
                created_active.text,
                created_archived.text,
            )
            active_id = created_active.json()["id"]
            archived_id = created_archived.json()["id"]
            archived = await admin.post(f"/api/v1/projects/{archived_id}/archive")
            assert archived.status_code == 200, archived.text

            with _as_user(rt, ADMIN_EMAIL):
                # 归档项目进对话作用域，带 status 标记。
                raw = build_chat_project_tool_scopes(rt)
                by_id = {p["id"]: p for p in raw["projects"]}
                assert by_id[active_id]["status"] == "active"
                assert by_id[archived_id]["status"] == "archived"

            # 成员口径不变（WHTEST-1173 只放开归档可见性，不放大可见面）：圈外用户仍看不到。
            with _as_user(rt, "archived-outsider@example.com"):
                outsider_ids = {p["id"] for p in build_chat_project_tool_scopes(rt)["projects"]}
                assert archived_id not in outsider_ids and active_id not in outsider_ids

            with _as_user(rt, "archived-insider@example.com"):
                insider_ids = {p["id"] for p in build_chat_project_tool_scopes(rt)["projects"]}
                assert insider_ids == {active_id, archived_id}

                # 在归档项目里发起对话：当前项目上下文不再丢失。
                raw_in_archived = build_chat_project_tool_scopes(
                    rt, payload={"currentProjectId": archived_id}
                )
                assert raw_in_archived["currentProjectId"] == archived_id
                assert raw_in_archived["currentProjectName"] == "归档项目"

            scopes = normalize_chat_tool_scopes(raw)
            assert scopes is not None
            arch_entry = scopes.project_by_id(archived_id)
            assert arch_entry is not None and arch_entry.is_archived

            # 旧会话快照缺 status 键 → 兼容按 active 处理。
            legacy = normalize_chat_tool_scopes(
                {"projects": [{"id": "p-old", "name": "旧项目", "description": "", "policy": {}}]}
            )
            assert legacy is not None
            assert legacy.projects[0].status == "active" and not legacy.projects[0].is_archived

            # 发现工具（wharttest__list_accessible_projects 同一构建器）列出归档项目并带状态。
            discovery = build_accessible_projects_tool(scopes=scopes)
            all_records = discovery.handler(AccessibleProjectsInput())
            arch_record = next(
                r for r in all_records["projects"] if r["projectId"] == archived_id
            )
            assert arch_record["status"] == "archived"
            records = discovery.handler(AccessibleProjectsInput(keyword="归档项目"))
            assert [r["projectId"] for r in records["projects"]] == [archived_id]
            assert records["projects"][0]["status"] == "archived"

            # 读放行、写 fail-closed：归档项目上的写工具一律拒绝。
            read_auth = authorized_projects_for_plugin_tool(PROBE_TOOL, "读", scopes)
            write_auth = authorized_projects_for_plugin_tool(PROBE_TOOL, "写", scopes)
            read_ids = {p.id for p in read_auth}
            write_ids = {p.id for p in write_auth}
            assert {active_id, archived_id} <= read_ids
            assert active_id in write_ids
            assert archived_id not in write_ids

            target, denied = resolve_plugin_tool_target_project(
                archived_id,
                tool_name=PROBE_TOOL,
                tool_mode="读",
                scopes=scopes,
                authorized=read_auth,
            )
            assert denied is None and target is not None and target.id == archived_id

            write_target, write_denied = resolve_plugin_tool_target_project(
                archived_id,
                tool_name=PROBE_TOOL,
                tool_mode="写",
                scopes=scopes,
                authorized=write_auth,
            )
            assert write_target is None
            assert write_denied is not None
            assert write_denied["code"] == "tool_not_allowed_in_project"

            # 注入 schema：读工具的 projectId 候选含归档项目，写工具不含归档项目。
            base_schema = {"type": "object", "properties": {"projectId": {"type": "string"}}}
            read_schema, _ = inject_project_id_schema(
                base_schema, authorized=read_auth, scopes=scopes
            )
            assert {active_id, archived_id} <= set(read_schema["properties"]["projectId"]["enum"])
            write_schema, _ = inject_project_id_schema(
                base_schema, authorized=write_auth, scopes=scopes
            )
            write_enum = set(write_schema["properties"]["projectId"]["enum"])
            assert active_id in write_enum and archived_id not in write_enum
    finally:
        await app.state.runtime.stop()
