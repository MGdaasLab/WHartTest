"""流程 SOP（Workflow SOP）配置管理、RBAC、PG 持久化、fail-closed 与搜索/看板集成测试。"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import pytest
from wharttest_contracts import RoleCreateRequest, ServiceError, UserInviteRequest
from wharttest_server.app import create_app
from wharttest_server.asgi_client import AsgiTestClient
from wharttest_services.chat.turns import _build_sop_resolvers
from wharttest_services.notifications.catalog import events_for_route
from wharttest_services.persistence import CORE_SCHEMA_DDL
from wharttest_services.pg_driver import PostgresWireConnection
from wharttest_services.sops import (
    BUILTIN_DEFAULT_SOP_ID,
    BUILTIN_FULL_TEST_SOP_ID,
    BUILTIN_SOP_IDS,
    CoreSopService,
    InMemorySopStore,
    PgSopStore,
    SopIdConflict,
    SopStoreUnavailable,
    builtin_sop_records,
    full_test_builtin_sop_record,
)
from wharttest_services.sops.store import _DEFAULT_FLIP_LOCK_PREFIX

_SOP_STORE_LOGGER = "wharttest.sops.store"


def _login_as(
    client: AsgiTestClient, email: str, password: str = "TestPass123!"
) -> dict[str, str]:
    res = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert res.status_code == 200, res.text
    # 登录态由 Set-Cookie 的 wharttest_session 携带（LoginResponse 无 token 字段），
    # AsgiTestClient 没有 cookie jar，按请求显式透传。
    session_cookie = res.headers["set-cookie"].split(";", 1)[0].strip()
    assert session_cookie.startswith("wharttest_session=")
    return {"Cookie": session_cookie}


def _sample_steps() -> list[dict[str, Any]]:
    return [
        {
            "id": "fact-check",
            "subject": "事实核查",
            "subjectEn": "Fact Check",
            "description": "检索关键文档与现状边界，输出核查结论交接给下一步。",
            "toolAccess": "readonly",
            "verifyEnabled": False,
            "maxAttempts": 2,
        },
        {
            "id": "final-report",
            "subject": "终稿输出",
            "subjectEn": "Final Output",
            "description": "基于上一步结论生成结构化评审报告。",
            "toolAccess": "none",
            "verifyEnabled": True,
            "verifyCriteria": "必须给出风险等级与回滚方案。",
            "maxAttempts": 3,
        },
    ]


def _session_header_for(identity: Any, user_id: str) -> dict[str, str]:
    """直接给指定用户建会话：登录接口按服务级当前租户找人，跨租户用户走不了 /auth/login。"""
    saved_active = identity._active_session_id
    sess = identity._create_session_for_user(identity._users[user_id])
    identity._active_session_id = saved_active
    return {"Cookie": f"wharttest_session={sess.session_id}"}


def test_workflow_sop_crud_validation_and_default_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=False)

    with AsgiTestClient(app) as client:
        listed = (client.get("/api/v1/ai/sops")).json()
        assert listed["defaultSopId"] == BUILTIN_DEFAULT_SOP_ID
        assert listed["total"] == len(BUILTIN_SOP_IDS)
        builtin = listed["items"][0]
        assert builtin["id"] == BUILTIN_DEFAULT_SOP_ID
        assert builtin["builtin"] is True
        assert builtin["isDefault"] is True
        assert len(builtin["steps"]) == 3
        for token in ("TaskCreate", "TaskUpdate", "TaskList", "wharttest__subagent_run"):
            assert token in builtin["instructions"]
        assert "TaskCreate" in builtin["steps"][0]["description"]
        assert "wharttest__subagent_run" in builtin["steps"][0]["description"]
        assert "TaskUpdate" in builtin["steps"][1]["description"]
        assert "TaskList" in builtin["steps"][2]["description"]

        # Built-in template is immutable
        put_builtin = client.put(
            f"/api/v1/ai/sops/{BUILTIN_DEFAULT_SOP_ID}",
            json={"name": "篡改内置", "steps": _sample_steps()},
        )
        assert put_builtin.status_code == 400
        assert put_builtin.json()["code"] == "builtin_sop_immutable"

        del_builtin = client.delete(f"/api/v1/ai/sops/{BUILTIN_DEFAULT_SOP_ID}")
        assert del_builtin.status_code == 400
        assert del_builtin.json()["code"] == "builtin_sop_immutable"

        # Validation failures
        bad_name = client.post("/api/v1/ai/sops", json={"name": "  ", "steps": _sample_steps()})
        assert bad_name.status_code == 400
        assert bad_name.json()["code"] == "invalid_sop_name"

        bad_empty_steps = client.post("/api/v1/ai/sops", json={"name": "空步骤", "steps": []})
        assert bad_empty_steps.status_code == 400
        assert bad_empty_steps.json()["code"] == "invalid_sop_steps"

        too_many = client.post(
            "/api/v1/ai/sops",
            json={
                "name": "超限步骤",
                "steps": [
                    {"id": f"s-{i}", "subject": f"步骤{i}", "description": "desc"}
                    for i in range(13)
                ],
            },
        )
        assert too_many.status_code == 400
        assert too_many.json()["code"] == "too_many_sop_steps"

        dup_step = client.post(
            "/api/v1/ai/sops",
            json={
                "name": "重名步骤",
                "steps": [
                    {"id": "dup", "subject": "A", "description": "a"},
                    {"id": "dup", "subject": "B", "description": "b"},
                ],
            },
        )
        assert dup_step.status_code == 400
        assert dup_step.json()["code"] == "duplicate_step_id"

        # Create custom SOP
        created_resp = client.post(
            "/api/v1/ai/sops",
            json={
                "id": "api-change-review",
                "name": "接口变更评审流程",
                "description": "变更前先核查契约再输出评审结论",
                "instructions": "始终保留接口路径和字段名原文",
                "steps": _sample_steps(),
            },
        )
        assert created_resp.status_code == 201, created_resp.text
        created = created_resp.json()
        assert created["id"] == "api-change-review"
        assert created["builtin"] is False
        assert created["isDefault"] is False
        assert len(created["steps"]) == 2
        assert created["steps"][1]["verifyEnabled"] is True
        assert created["steps"][1]["maxAttempts"] == 3

        # Duplicate built-in template with empty body
        dup_resp = client.post(f"/api/v1/ai/sops/{BUILTIN_DEFAULT_SOP_ID}/duplicate")
        assert dup_resp.status_code == 201
        dup = dup_resp.json()
        assert dup["builtin"] is False
        assert len(dup["steps"]) == 3

        # Set custom SOP as default
        set_def = client.post("/api/v1/ai/sops/api-change-review/default")
        assert set_def.status_code == 200
        assert set_def.json()["isDefault"] is True

        # Update custom SOP keeps default flag
        upd = client.put(
            "/api/v1/ai/sops/api-change-review",
            json={
                "name": "接口变更评审流程 v2",
                "steps": _sample_steps(),
            },
        )
        assert upd.status_code == 200
        assert upd.json()["name"] == "接口变更评审流程 v2"
        assert upd.json()["isDefault"] is True

        # Deleting current default SOP falls back to builtin-default
        deleted = client.delete("/api/v1/ai/sops/api-change-review")
        assert deleted.status_code == 200
        assert deleted.json()["defaultSopId"] == BUILTIN_DEFAULT_SOP_ID

        after = (client.get("/api/v1/ai/sops")).json()
        assert after["defaultSopId"] == BUILTIN_DEFAULT_SOP_ID


def test_workflow_sop_rbac_enforces_view_vs_manage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """写权限按记录逐条判定（口径同 Skill / 外部 MCP）：公共流程需流程管理权限，私有流程任何登录用户可自建、
    仅创建者本人可改；管理权限不放大可见面；设默认整体需管理权限。
    """
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=True)
    rt = app.state.runtime

    viewer_role = rt.core.identity.create_role(
        RoleCreateRequest(name="仅查看角色", code="sop_viewer", permissions=["project.view"])
    )
    viewer = rt.core.identity.invite_user(
        UserInviteRequest(
            email="sop-viewer@example.com",
            display_name="只读成员",
            role=viewer_role.id,
            initial_password="TestPass123!",
        )
    )
    mgr_role = rt.core.identity.create_role(
        RoleCreateRequest(
            name="模型管理角色", code="sop_model_mgr", permissions=["project.view", "ai.model.manage"]
        )
    )
    manager = rt.core.identity.invite_user(
        UserInviteRequest(
            email="sop-mgr@example.com",
            display_name="模型管理员",
            role=mgr_role.id,
            initial_password="TestPass123!",
        )
    )

    # One client for both principals: two clients on the same app would start/stop the
    # runtime twice on different loops; auth is carried per request instead.
    with AsgiTestClient(app) as client:
        viewer_hdr = _login_as(client, "sop-viewer@example.com")
        # WHTEST-1076：SOP 清单 / 详情读收口 ai.model.manage，仅 project.view 的查看者读被拒。
        assert client.get("/api/v1/ai/sops", headers=viewer_hdr).status_code == 403
        assert client.get(f"/api/v1/ai/sops/{BUILTIN_DEFAULT_SOP_ID}", headers=viewer_hdr).status_code == 403

        # 内置模板是公共流程：没有管理权限的查看者一律 403（先按归属判权，再谈不可改）
        for method, url, body in (
            ("PUT", f"/api/v1/ai/sops/{BUILTIN_DEFAULT_SOP_ID}", {"name": "x", "steps": _sample_steps()}),
            ("POST", f"/api/v1/ai/sops/{BUILTIN_DEFAULT_SOP_ID}/default", None),
            ("DELETE", f"/api/v1/ai/sops/{BUILTIN_DEFAULT_SOP_ID}", None),
            ("POST", f"/api/v1/ai/sops/{BUILTIN_DEFAULT_SOP_ID}/scope", {"scope": "private"}),
        ):
            res = client.request(method, url, json=body, headers=viewer_hdr)
            assert res.status_code == 403, f"{method} {url} -> {res.status_code}"

        # 查看者不能建公共流程（403），但可自建私有流程（201，归属本人）
        denied = client.post(
            "/api/v1/ai/sops",
            json={"name": "无权建公共", "steps": _sample_steps(), "scope": "public"},
            headers=viewer_hdr,
        )
        assert denied.status_code == 403
        assert denied.json()["code"] == "public_item_forbidden"
        mine = client.post(
            "/api/v1/ai/sops",
            json={"id": "viewer-private", "name": "我的私有流程", "steps": _sample_steps()},
            headers=viewer_hdr,
        )
        assert mine.status_code == 201, mine.text
        assert mine.json()["scope"] == "private"
        assert mine.json()["ownerUserId"] == viewer.id
        # 私有流程不能设为默认；设默认整体需管理权限
        set_default_mine = client.post("/api/v1/ai/sops/viewer-private/default", headers=viewer_hdr)
        assert set_default_mine.status_code == 403
        assert set_default_mine.json()["code"] == "sop_default_forbidden"
        # 复制内置模板 → 未传 scope 按调用者权限取默认：查看者得到私有副本
        dup = client.post(f"/api/v1/ai/sops/{BUILTIN_DEFAULT_SOP_ID}/duplicate", json={}, headers=viewer_hdr)
        assert dup.status_code == 201, dup.text
        assert dup.json()["scope"] == "private"
        # 创建者本人无需管理权限即可改、删自己的私有流程
        renamed = client.put(
            "/api/v1/ai/sops/viewer-private",
            json={"name": "我的私有流程 v2", "steps": _sample_steps()},
            headers=viewer_hdr,
        )
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["name"] == "我的私有流程 v2"

        mgr = _login_as(client, "sop-mgr@example.com")
        # 持 ai.model.manage 的管理者读清单 / 内置模板放行。
        assert client.get("/api/v1/ai/sops", headers=mgr).status_code == 200
        assert client.get(f"/api/v1/ai/sops/{BUILTIN_DEFAULT_SOP_ID}", headers=mgr).status_code == 200
        cr = client.post(
            "/api/v1/ai/sops",
            json={"name": "可写流程", "steps": _sample_steps()},
            headers=mgr,
        )
        assert cr.status_code == 201, cr.text
        sid = cr.json()["id"]
        # 管理者未传 scope → 默认公共（保持旧行为）
        assert cr.json()["scope"] == "public"
        assert cr.json()["ownerUserId"] is None
        # 公共流程对管理者可读；查看者读被拒（WHTEST-1076），改 / 删 / 设默认 / 改可见范围都需管理权限（403）
        assert client.get(f"/api/v1/ai/sops/{sid}", headers=mgr).status_code == 200
        assert client.get(f"/api/v1/ai/sops/{sid}", headers=viewer_hdr).status_code == 403
        for method, url, body in (
            ("PUT", f"/api/v1/ai/sops/{sid}", {"name": "x", "steps": _sample_steps()}),
            ("POST", f"/api/v1/ai/sops/{sid}/default", None),
            ("POST", f"/api/v1/ai/sops/{sid}/scope", {"scope": "private"}),
            ("DELETE", f"/api/v1/ai/sops/{sid}", None),
        ):
            res = client.request(method, url, json=body, headers=viewer_hdr)
            assert res.status_code == 403, f"{method} {url} -> {res.status_code}"
            assert res.json()["code"] in {"public_item_forbidden", "sop_default_forbidden"}

        # 管理权限不放大可见面：查看者的私有流程对管理者一律 404（像不存在一样）
        assert "viewer-private" not in {
            item["id"] for item in client.get("/api/v1/ai/sops", headers=mgr).json()["items"]
        }
        assert client.get("/api/v1/ai/sops/viewer-private", headers=mgr).status_code == 404
        assert (
            client.put(
                "/api/v1/ai/sops/viewer-private",
                json={"name": "x", "steps": _sample_steps()},
                headers=mgr,
            ).status_code
            == 404
        )
        assert client.delete("/api/v1/ai/sops/viewer-private", headers=mgr).status_code == 404
        assert client.post("/api/v1/ai/sops/viewer-private/default", headers=mgr).status_code == 404

        # 管理者：设默认、行内切可见范围；默认流程不能变私有（400），私有流程不能设默认（400）
        assert client.post(f"/api/v1/ai/sops/{sid}/default", headers=mgr).status_code == 200
        to_private = client.post(f"/api/v1/ai/sops/{sid}/scope", json={"scope": "private"}, headers=mgr)
        assert to_private.status_code == 400
        assert to_private.json()["code"] == "sop_private_default"
        assert client.post(f"/api/v1/ai/sops/{BUILTIN_DEFAULT_SOP_ID}/default", headers=mgr).status_code == 200
        made_private = client.post(f"/api/v1/ai/sops/{sid}/scope", json={"scope": "private"}, headers=mgr)
        assert made_private.status_code == 200, made_private.text
        assert made_private.json()["scope"] == "private"
        assert made_private.json()["ownerUserId"] == manager.id
        # 设为私有后不再出现在公共列表里（查看者已无读权限，改由管理者公共口径核对）
        assert sid not in {
            item["id"]
            for item in client.get("/api/v1/ai/sops", params={"scope": "public"}, headers=mgr).json()["items"]
        }
        bad_default = client.post(f"/api/v1/ai/sops/{sid}/default", json=None, headers=mgr)
        assert bad_default.status_code == 400
        assert bad_default.json()["code"] == "sop_private_default"
        # scope 取值非法
        assert (
            client.post(f"/api/v1/ai/sops/{sid}/scope", json={"scope": "team"}, headers=mgr).json()["code"]
            == "invalid_item_scope"
        )
        assert client.delete(f"/api/v1/ai/sops/{sid}", headers=mgr).status_code == 200
        assert client.delete("/api/v1/ai/sops/viewer-private", headers=viewer_hdr).status_code == 200


def test_workflow_sop_tenant_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-949：流程 SOP 按租户隔离——甲租户管理员的流程与「默认流程」对乙租户完全不可见、不可改
    （连乙租户自己的管理员也不行），乙租户可以用同一个流程 ID 建自己的流程，两边的默认互不影响。
    """
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=True)
    rt = app.state.runtime
    identity = rt.core.identity

    mgr_role = identity.create_role(
        RoleCreateRequest(
            name="模型管理角色", code="sop_tenant_mgr", permissions=["project.view", "ai.model.manage"]
        )
    )
    viewer_role = identity.create_role(
        RoleCreateRequest(name="仅查看角色", code="sop_tenant_viewer", permissions=["project.view"])
    )
    identity.invite_user(
        UserInviteRequest(
            email="a-mgr@example.com", display_name="甲租户管理员", role=mgr_role.id, initial_password="TestPass123!"
        )
    )
    identity.invite_user(
        UserInviteRequest(
            email="a-viewer@example.com", display_name="甲租户成员", role=viewer_role.id, initial_password="TestPass123!"
        )
    )
    # 乙租户成员：测试线程上临时切租户建人，用完还原
    saved_tenant = identity.current_tenant_id
    identity.current_tenant_id = "t-2"
    try:
        b_viewer = identity.invite_user(
            UserInviteRequest(
                email="b-viewer@example.com",
                display_name="乙租户成员",
                role=viewer_role.id,
                initial_password="TestPass123!",
            )
        )
        b_mgr = identity.invite_user(
            UserInviteRequest(
                email="b-mgr@example.com",
                display_name="乙租户管理员",
                role=mgr_role.id,
                initial_password="TestPass123!",
            )
        )
    finally:
        identity.current_tenant_id = saved_tenant
    assert (b_viewer.tenant_id, b_mgr.tenant_id) == ("t-2", "t-2")

    with AsgiTestClient(app) as client:
        a_mgr = _login_as(client, "a-mgr@example.com")
        a_view = _login_as(client, "a-viewer@example.com")
        b_view = _session_header_for(identity, b_viewer.id)
        b_admin = _session_header_for(identity, b_mgr.id)
        assert client.get("/api/v1/auth/me", headers=b_admin).json()["tenantId"] == "t-2"

        # 甲租户管理员：建公共流程并设为甲租户的默认
        cr = client.post(
            "/api/v1/ai/sops",
            json={
                "id": "release-checklist",
                "name": "甲租户发版流程",
                "instructions": "A-TENANT-ONLY-INSTRUCTIONS",
                "steps": _sample_steps(),
            },
            headers=a_mgr,
        )
        assert cr.status_code == 201, cr.text
        assert client.post("/api/v1/ai/sops/release-checklist/default", headers=a_mgr).status_code == 200
        assert client.get("/api/v1/ai/sops", headers=a_mgr).json()["defaultSopId"] == "release-checklist"
        # 仅 project.view 的甲租户成员读被拒（WHTEST-1076）。
        assert client.get("/api/v1/ai/sops", headers=a_view).status_code == 403

        # 乙租户（含它自己的管理员）：列表只有内置模板、默认是内置；甲租户的流程按 id 读、改、删、
        # 设默认、复制、改可见范围一律 404（像不存在一样），拿不到它的 instructions
        b_list = client.get("/api/v1/ai/sops", headers=b_admin)
        assert b_list.status_code == 200
        assert b_list.json()["defaultSopId"] == BUILTIN_DEFAULT_SOP_ID
        assert [item["id"] for item in b_list.json()["items"]] == list(BUILTIN_SOP_IDS)
        assert "A-TENANT-ONLY-INSTRUCTIONS" not in b_list.text
        # WHTEST-1076：仅 project.view 的乙租户成员读先被权限拒（403）；乙租户管理员按租户隔离 404。
        res_view = client.get("/api/v1/ai/sops/release-checklist", headers=b_view)
        assert res_view.status_code == 403 and res_view.json()["code"] == "permission_denied"
        res = client.get("/api/v1/ai/sops/release-checklist", headers=b_admin)
        assert res.status_code == 404, res.text
        assert "A-TENANT-ONLY-INSTRUCTIONS" not in res.text
        for hdr in (b_view, b_admin):
            for method, url, body in (
                ("PUT", "/api/v1/ai/sops/release-checklist", {"name": "篡改", "steps": _sample_steps()}),
                ("POST", "/api/v1/ai/sops/release-checklist/duplicate", None),
                ("POST", "/api/v1/ai/sops/release-checklist/scope", {"scope": "private"}),
                ("DELETE", "/api/v1/ai/sops/release-checklist", None),
            ):
                res = client.request(method, url, json=body, headers=hdr)
                assert res.status_code == 404, f"{method} {url} -> {res.status_code}"
                assert res.json()["code"] == "sop_not_found"
        # 设默认整体需管理权限：乙租户普通成员先被 403（与是否存在无关），乙租户管理员则按不存在 404
        denied = client.post("/api/v1/ai/sops/release-checklist/default", headers=b_view)
        assert (denied.status_code, denied.json()["code"]) == (403, "sop_default_forbidden")
        missed = client.post("/api/v1/ai/sops/release-checklist/default", headers=b_admin)
        assert (missed.status_code, missed.json()["code"]) == (404, "sop_not_found")

        # 乙租户管理员用同一个流程 ID 建自己的流程、设自己的默认：不影响甲租户的流程与默认
        b_cr = client.post(
            "/api/v1/ai/sops",
            json={"id": "release-checklist", "name": "乙租户发版流程", "steps": _sample_steps()},
            headers=b_admin,
        )
        assert b_cr.status_code == 201, b_cr.text
        assert client.post("/api/v1/ai/sops/release-checklist/default", headers=b_admin).status_code == 200
        assert client.get("/api/v1/ai/sops", headers=b_admin).json()["defaultSopId"] == "release-checklist"
        a_view_list = client.get("/api/v1/ai/sops", headers=a_mgr).json()
        assert a_view_list["defaultSopId"] == "release-checklist"
        assert [
            item["name"] for item in a_view_list["items"] if item["id"] == "release-checklist"
        ] == ["甲租户发版流程"]
        a_item = client.get("/api/v1/ai/sops/release-checklist", headers=a_mgr).json()
        assert a_item["instructions"] == "A-TENANT-ONLY-INSTRUCTIONS"
        # 乙租户删掉自己的流程，甲租户的那条仍在
        assert client.delete("/api/v1/ai/sops/release-checklist", headers=b_admin).status_code == 200
        assert client.get("/api/v1/ai/sops/release-checklist", headers=a_mgr).status_code == 200
        assert client.get("/api/v1/ai/sops", headers=b_admin).json()["defaultSopId"] == BUILTIN_DEFAULT_SOP_ID


async def test_workflow_sop_chat_injection_is_tenant_and_scope_aware(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """对话注入路径（流程参考地图 / wharttest__sop_lookup / 显式 sopId）按发起对话的租户与用户取数：
    乙租户读不到甲租户的流程与默认（回落内置模板）；同租户里他人私有的流程既不进地图也不能按 id 读；
    不传用户即只回公共（fail-closed）。
    """
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=True)
    sops = app.state.runtime.core.sops
    await sops.save_sop_async(
        {"id": "a-public", "name": "甲租户公共流程", "instructions": "A-PUBLIC", "steps": _sample_steps()},
        tenant_id="t-1",
        user_id="u-a-mgr",
        can_manage=True,
    )
    await sops.save_sop_async(
        {"id": "a-default", "name": "甲租户默认流程", "steps": _sample_steps(), "isDefault": True},
        tenant_id="t-1",
        user_id="u-a-mgr",
        can_manage=True,
    )
    await sops.save_sop_async(
        {"id": "a-private", "name": "甲租户私有流程", "instructions": "A-PRIVATE", "steps": _sample_steps()},
        tenant_id="t-1",
        user_id="u-a-mgr",
    )

    t2_catalog, t2_lookup, _ = _build_sop_resolvers(sops, tenant_id="t-2", user_id="u-b")
    assert [c["id"] for c in await t2_catalog()] == list(BUILTIN_SOP_IDS)
    assert await t2_lookup("a-public") is None
    assert await t2_lookup("a-default") is None
    assert (
        await sops.resolve_sop_async("a-public", fallback_to_default=False, tenant_id="t-2", user_id="u-b")
        is None
    )
    assert (await sops.resolve_sop_async(None, tenant_id="t-2", user_id="u-b"))["id"] == BUILTIN_DEFAULT_SOP_ID

    t1_catalog, t1_lookup, _ = _build_sop_resolvers(sops, tenant_id="t-1", user_id="u-a-other")
    # 同租户其他成员：公共流程可见（默认在前，内置模板其次），管理者自己的私有流程不可见
    assert [c["id"] for c in await t1_catalog()] == [
        "a-default",
        *BUILTIN_SOP_IDS,
        "a-public",
    ]
    assert await t1_lookup("a-private") is None
    assert (await t1_lookup("a-public"))["instructions"] == "A-PUBLIC"
    owner_catalog, owner_lookup, _ = _build_sop_resolvers(sops, tenant_id="t-1", user_id="u-a-mgr")
    assert {c["id"] for c in await owner_catalog()} == {
        "a-default",
        "a-public",
        "a-private",
        *BUILTIN_SOP_IDS,
    }
    assert (await owner_lookup("a-private"))["instructions"] == "A-PRIVATE"
    # 不传用户即只回公共（fail-closed）
    anon_catalog, anon_lookup, _ = _build_sop_resolvers(sops, tenant_id="t-1", user_id="")
    assert "a-private" not in {c["id"] for c in await anon_catalog()}
    assert await anon_lookup("a-private") is None


def test_workflow_sop_search_dashboard_and_notifications(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=False)

    with AsgiTestClient(app) as client:
        cr = client.post(
            "/api/v1/ai/sops",
            json={
                "id": "release-checklist",
                "name": "发版巡检 SOP",
                "description": "发版前自动核查依赖和回滚预案",
                "steps": _sample_steps(),
            },
        )
        assert cr.status_code == 201

        search = (client.get("/api/v1/search", params={"q": "发版巡检"})).json()
        assert "sops" in search
        assert any(
            item["id"] == "release-checklist" and item["stepCount"] == 2
            for item in search["sops"]
        )

        overview = (client.get("/api/v1/dashboard/overview")).json()
        assert overview["sops"]["total"] == len(BUILTIN_SOP_IDS) + 1
        assert overview["sops"]["stepsTotal"] == sum(len(item["steps"]) for item in builtin_sop_records()) + 2
        assert overview["sops"]["defaultSopName"] == "标准任务闭环流程"

    # Notification route bindings
    assert events_for_route("POST", "/api/v1/ai/sops") == ("ai_sop.created",)
    assert events_for_route("PUT", "/api/v1/ai/sops/{sop_id}") == ("ai_sop.updated",)
    assert events_for_route("POST", "/api/v1/ai/sops/{sop_id}/default") == ("ai_sop.default_changed",)
    assert events_for_route("DELETE", "/api/v1/ai/sops/{sop_id}") == ("ai_sop.deleted",)


def test_workflow_sop_store_fail_closed_when_pg_unavailable() -> None:
    class _BrokenStore:
        def list_sops(self, *, tenant_id: str) -> list[dict[str, Any]]:
            raise SopStoreUnavailable("pg down")

        def get_sop(self, sop_id: str, *, tenant_id: str) -> dict[str, Any] | None:
            raise SopStoreUnavailable("pg down")

        def upsert_sop(
            self, row: dict[str, Any], *, tenant_id: str, set_as_default: bool = False
        ) -> dict[str, Any]:
            raise SopStoreUnavailable("pg down")

        def set_default_sop(self, sop_id: str | None, *, tenant_id: str) -> None:
            raise SopStoreUnavailable("pg down")

        def delete_sop(self, sop_id: str, *, tenant_id: str) -> bool:
            raise SopStoreUnavailable("pg down")

    svc = CoreSopService(store=_BrokenStore())
    with pytest.raises(ServiceError) as exc_info:
        svc.list_sops()
    assert exc_info.value.code == "sop_store_unavailable"
    assert exc_info.value.http_status == 503


@pytest.fixture
def sop_pg_dsn(postgres_test_dsn: str) -> Iterator[str]:
    """一次性 PG 库上执行 CORE_SCHEMA_DDL（含 ``core_ai_sops``）；本机没有 PostgreSQL 16 时由夹具 skip。"""
    with PostgresWireConnection(postgres_test_dsn) as conn:
        conn.executescript(CORE_SCHEMA_DDL)
    yield postgres_test_dsn


def test_workflow_sop_pg_store_roundtrip(sop_pg_dsn: str) -> None:
    """PgSopStore 按仓库自研驱动的真实 API 直写 ``core_ai_sops``：upsert（含 ON CONFLICT 更新）/
    list 排序（默认在前、再按 updated_at 倒序）/ get / set_default / delete RETURNING / 中文 steps_json 往返，
    以及服务层在真实 PG 上的读写；所有读写按租户隔离（WHTEST-949）。
    """
    store = PgSopStore(sop_pg_dsn)
    steps = _sample_steps()
    steps_json = json.dumps(steps, ensure_ascii=False)
    assert store.list_sops(tenant_id="t-1") == []
    assert store.get_sop("missing", tenant_id="t-1") is None
    assert store.delete_sop("missing", tenant_id="t-1") is False

    older = store.upsert_sop(
        {"id": "pg-older", "name": "较早流程", "steps_json": steps_json, "updated_at": "2026-01-01T00:00:00+00:00"},
        tenant_id="t-1",
    )
    newer = store.upsert_sop(
        {"id": "pg-newer", "name": "较新流程", "steps_json": steps_json, "updated_at": "2026-02-01T00:00:00+00:00"},
        tenant_id="t-1",
    )
    default = store.upsert_sop(
        {"id": "pg-default", "name": "默认流程", "steps_json": steps_json, "updated_at": "2025-01-01T00:00:00+00:00"},
        tenant_id="t-1",
        set_as_default=True,
    )
    assert (older["is_default"], newer["is_default"], default["is_default"]) == (0, 0, 1)
    # 历史风格的不带 scope / owner 的行按 public 落库
    assert (default["scope"], default["owner_user_id"], default["tenant_id"]) == ("public", "", "t-1")

    listed = store.list_sops(tenant_id="t-1")
    # 默认在前（哪怕它的 updated_at 最旧），其余按 updated_at 倒序；is_default 由驱动转成 int
    assert [r["id"] for r in listed] == ["pg-default", "pg-newer", "pg-older"]
    assert all(isinstance(r["is_default"], int) for r in listed)

    got = store.get_sop("pg-newer", tenant_id="t-1")
    assert got == newer
    assert got["steps_json"] == steps_json
    assert json.loads(got["steps_json"]) == steps

    # 同 id 再 upsert 走 ON CONFLICT (tenant_id, id) DO UPDATE，不新增行
    renamed = store.upsert_sop(
        {**newer, "name": "较新流程 v2", "updated_at": "2026-03-01T00:00:00+00:00"}, tenant_id="t-1"
    )
    assert renamed["name"] == "较新流程 v2"
    assert [r["id"] for r in store.list_sops(tenant_id="t-1")] == ["pg-default", "pg-newer", "pg-older"]

    store.set_default_sop("pg-older", tenant_id="t-1")
    assert [r["id"] for r in store.list_sops(tenant_id="t-1")] == ["pg-older", "pg-newer", "pg-default"]
    store.set_default_sop(None, tenant_id="t-1")
    assert all(r["is_default"] == 0 for r in store.list_sops(tenant_id="t-1"))
    assert [r["id"] for r in store.list_sops(tenant_id="t-1")] == ["pg-newer", "pg-older", "pg-default"]

    assert store.delete_sop("pg-default", tenant_id="t-1") is True
    assert store.delete_sop("pg-default", tenant_id="t-1") is False
    assert store.get_sop("pg-default", tenant_id="t-1") is None

    # 租户隔离：别的租户看不到 t-1 的行；同 id 可在两个租户各自存在；默认流程互不影响；
    # 行里自带的 tenant_id 不能把写入挪到别的租户；私有归属原样落库
    assert store.list_sops(tenant_id="t-2") == []
    assert store.get_sop("pg-newer", tenant_id="t-2") is None
    assert store.delete_sop("pg-newer", tenant_id="t-2") is False
    assert store.get_sop("pg-newer", tenant_id="t-1") is not None
    t2_default = store.upsert_sop(
        {
            "id": "pg-newer",
            "tenant_id": "t-1",  # 应被调用方的 tenant_id 覆盖
            "name": "乙租户同名流程",
            "steps_json": steps_json,
            "updated_at": "2026-04-01T00:00:00+00:00",
        },
        tenant_id="t-2",
        set_as_default=True,
    )
    t2_private = store.upsert_sop(
        {
            "id": "pg-private-t2",
            "name": "乙租户私有流程",
            "steps_json": steps_json,
            "updated_at": "2026-04-02T00:00:00+00:00",
            "scope": "private",
            "owner_user_id": "u-t2",
        },
        tenant_id="t-2",
    )
    assert t2_default["tenant_id"] == "t-2"
    assert (t2_private["scope"], t2_private["owner_user_id"]) == ("private", "u-t2")
    assert [r["id"] for r in store.list_sops(tenant_id="t-2")] == ["pg-newer", "pg-private-t2"]
    assert store.get_sop("pg-newer", tenant_id="t-1")["name"] == "较新流程 v2"
    assert store.get_sop("pg-newer", tenant_id="t-2")["name"] == "乙租户同名流程"
    # t-2 设默认不动 t-1 的默认标记
    assert all(r["is_default"] == 0 for r in store.list_sops(tenant_id="t-1"))

    # 服务层（路由实际走的路径）在真实 PG 上读写：中文 steps 经 steps_json 往返无损
    svc = CoreSopService(store=PgSopStore(sop_pg_dsn))
    saved = svc.save_sop(
        {"id": "pg-via-service", "name": "经服务层落库", "isDefault": True, "steps": steps},
        tenant_id="t-1",
        user_id="u-admin",
        can_manage=True,
    )
    assert saved["isDefault"] is True
    assert svc.list_sops(tenant_id="t-1")["defaultSopId"] == "pg-via-service"
    assert svc.list_sops(tenant_id="t-1")["items"][0]["id"] == "pg-via-service"
    assert [s["subject"] for s in svc.get_sop("pg-via-service", tenant_id="t-1")["steps"]] == [
        "事实核查",
        "终稿输出",
    ]
    # 服务层同样只看到本租户：t-2 看不到 t-1 经服务层落的流程，默认仍是它自己的那条
    t2_listing = svc.list_sops(tenant_id="t-2", user_id="u-t2")
    assert t2_listing["defaultSopId"] == "pg-newer"
    assert {item["id"] for item in t2_listing["items"]} == {
        *BUILTIN_SOP_IDS,
        "pg-newer",
        "pg-private-t2",
    }
    # 乙租户的另一个成员看不到 u-t2 的私有流程
    assert {item["id"] for item in svc.list_sops(tenant_id="t-2", user_id="u-t2-other")["items"]} == {
        *BUILTIN_SOP_IDS,
        "pg-newer",
    }
    assert svc.resolve_sop("pg-via-service", fallback_to_default=False, tenant_id="t-2", user_id="u-t2") is None

    store.reset()
    assert store.list_sops(tenant_id="t-1") == []


class _FlakyConn:
    """包一层真实连接：命中 ``state.fails`` 任一片段的语句模拟语句超时（57014）失败，其余原样透传。"""

    def __init__(self, inner: PostgresWireConnection, state: _FlakyConnect) -> None:
        self._inner = inner
        self._state = state

    def __enter__(self) -> _FlakyConn:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self._inner.__exit__(exc_type, exc_val, exc_tb)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def begin(self) -> None:
        self._state.begins += 1
        self._inner.begin()

    def commit(self) -> None:
        self._state.commits += 1
        self._inner.commit()

    def execute(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> list[dict[str, Any]]:
        self._state.executed.append(sql)
        if any(marker in sql for marker in self._state.fails):
            raise RuntimeError(
                "PostgreSQL query error: ERROR | 57014 | canceling statement due to statement timeout"
            )
        return self._inner.execute(sql, params)


class _FlakyConnect:
    fails: tuple[str, ...] = ()
    executed: list[str] = []
    begins: int = 0
    commits: int = 0


def _install_flaky_connect(monkeypatch: pytest.MonkeyPatch) -> _FlakyConnect:
    """替换 ``PgSopStore._connect``：每次连接都经 :class:`_FlakyConn` 包一层，返回共享的开关 / 记录。"""
    orig_connect = PgSopStore._connect
    state = _FlakyConnect()

    def _connect(self: PgSopStore) -> _FlakyConn:
        return _FlakyConn(orig_connect(self), state)

    monkeypatch.setattr(PgSopStore, "_connect", _connect)
    return state


def _default_ids(store: PgSopStore, tenant_id: str) -> list[str]:
    return [r["id"] for r in store.list_sops(tenant_id=tenant_id) if r["is_default"]]


def _wait_for_advisory_waiter(dsn: str) -> None:
    """等到有会话在咨询锁上等待（上限 5s），而不是靠固定 sleep。"""
    with PostgresWireConnection(dsn) as probe:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            waiting = probe.execute(
                "SELECT count(*) AS n FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
            )
            if int(waiting[0]["n"]) > 0:
                return
            time.sleep(0.02)
    pytest.fail("设默认没有在租户咨询锁上等待并发的事务")


def test_workflow_sop_pg_default_flip_is_atomic(sop_pg_dsn: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """WHTEST-955：默认翻转的「清位 + 置位」必须是一条语句 / 一个事务。置位语句失败（如语句超时）时
    旧默认原样保留——曾拆成两条自动提交语句，清位已提交而置位失败会留下零默认、静默回落内置模板。
    """
    store = PgSopStore(sop_pg_dsn)
    steps_json = json.dumps(_sample_steps(), ensure_ascii=False)
    store.upsert_sop(
        {"id": "d-a", "name": "A", "steps_json": steps_json, "updated_at": "2026-01-01T00:00:00+00:00"},
        tenant_id="t-1",
        set_as_default=True,
    )
    store.upsert_sop(
        {"id": "d-b", "name": "B", "steps_json": steps_json, "updated_at": "2026-01-02T00:00:00+00:00"},
        tenant_id="t-1",
    )

    # set_default：事务里先拿租户咨询锁，清位与置位合并成唯一一条写语句，失败即整体不生效
    state = _install_flaky_connect(monkeypatch)
    state.fails = ("THEN 1 ELSE 0", "is_default = 1")
    with pytest.raises(SopStoreUnavailable, match="设置默认流程 SOP 失败"):
        store.set_default_sop("d-b", tenant_id="t-1")
    assert state.executed[0].startswith("SELECT pg_advisory_xact_lock(")
    assert [s for s in state.executed if s.startswith("UPDATE")] == state.executed[1:]
    assert (state.begins, state.commits) == (1, 0)
    assert _default_ids(store, "t-1") == ["d-a"]

    # 保存并设默认：锁、清位与写入在同一事务，写入失败时清位一起回滚
    state.executed.clear()
    state.begins = state.commits = 0
    state.fails = ("INSERT INTO core_ai_sops",)
    with pytest.raises(SopStoreUnavailable, match="保存流程 SOP 失败"):
        store.upsert_sop(
            {"id": "d-c", "name": "C", "steps_json": steps_json, "updated_at": "2026-01-03T00:00:00+00:00"},
            tenant_id="t-1",
            set_as_default=True,
        )
    assert state.executed[0].startswith("SELECT pg_advisory_xact_lock(")
    assert (state.begins, state.commits) == (1, 0)
    assert _default_ids(store, "t-1") == ["d-a"]
    assert store.get_sop("d-c", tenant_id="t-1") is None


def test_workflow_sop_pg_set_default_waits_for_concurrent_create_with_default(sop_pg_dsn: str) -> None:
    """WHTEST-955：另一事务正在「新建并设默认」尚未提交时，set_default 必须等它提交后再翻转，
    这样才看得到并清掉那行新默认——READ COMMITTED 下单条 UPDATE 看不到语句开始后才提交的新行，
    只靠行锁会留下双默认。
    """
    store = PgSopStore(sop_pg_dsn)
    steps_json = json.dumps(_sample_steps(), ensure_ascii=False)
    store.upsert_sop(
        {"id": "w-old", "name": "旧默认", "steps_json": steps_json, "updated_at": "2026-01-01T00:00:00+00:00"},
        tenant_id="t-1",
        set_as_default=True,
    )
    with PostgresWireConnection(sop_pg_dsn) as holder:
        holder.begin()
        holder.execute(
            "SELECT pg_advisory_xact_lock(hashtext(?))", (_DEFAULT_FLIP_LOCK_PREFIX + "t-1",)
        )
        holder.execute(
            "INSERT INTO core_ai_sops (id, tenant_id, name, steps_json, is_default, updated_at) "
            "VALUES ('w-new', 't-1', '并发新建的默认', ?, 1, '2026-01-02T00:00:00+00:00')",
            (steps_json,),
        )
        setter = threading.Thread(target=store.set_default_sop, args=("w-old",), kwargs={"tenant_id": "t-1"})
        setter.start()
        try:
            _wait_for_advisory_waiter(sop_pg_dsn)
        finally:
            holder.commit()
            setter.join(timeout=10)
    assert not setter.is_alive()
    assert _default_ids(store, "t-1") == ["w-old"]


def test_workflow_sop_pg_edit_keeps_stored_default_flag(sop_pg_dsn: str) -> None:
    """WHTEST-955：不设默认的保存不碰默认位——读到的「本行是默认」可能在写回前已被别人切走，
    写回旧值会与新的默认流程形成双默认；保存只改内容，默认位以库里的现值为准。"""
    store = PgSopStore(sop_pg_dsn)
    steps_json = json.dumps(_sample_steps(), ensure_ascii=False)
    store.upsert_sop(
        {"id": "k-x", "name": "X", "steps_json": steps_json, "updated_at": "2026-01-01T00:00:00+00:00"},
        tenant_id="t-1",
        set_as_default=True,
    )
    store.upsert_sop(
        {"id": "k-y", "name": "Y", "steps_json": steps_json, "updated_at": "2026-01-02T00:00:00+00:00"},
        tenant_id="t-1",
    )
    stale = store.get_sop("k-x", tenant_id="t-1")  # 打开编辑时读到 k-x 仍是默认
    assert stale["is_default"] == 1
    store.set_default_sop("k-y", tenant_id="t-1")  # 保存前别人把默认切到 k-y
    saved = store.upsert_sop({**stale, "name": "X v2"}, tenant_id="t-1")
    assert saved["name"] == "X v2"
    assert store.get_sop("k-x", tenant_id="t-1")["is_default"] == 0
    assert _default_ids(store, "t-1") == ["k-y"]
    # 仍是默认时正常保存内容，默认位保留
    store.set_default_sop("k-x", tenant_id="t-1")
    store.upsert_sop({**store.get_sop("k-x", tenant_id="t-1"), "name": "X v3"}, tenant_id="t-1")
    assert _default_ids(store, "t-1") == ["k-x"]


def test_workflow_sop_pg_create_same_id_never_overwrites(
    sop_pg_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-955：创建只插不改——同 id 已存在（含并发创建、查重时对方尚未提交）由主键冲突裁定 409，
    先建者的内容不被静默覆盖；带 isDefault 创建撞 id 时清位随事务回滚，原默认不变。
    """
    store = PgSopStore(sop_pg_dsn)
    steps_json = json.dumps(_sample_steps(), ensure_ascii=False)
    store.upsert_sop(
        {"id": "c-default", "name": "原默认", "steps_json": steps_json, "updated_at": "2026-01-01T00:00:00+00:00"},
        tenant_id="t-1",
        set_as_default=True,
    )
    first = store.upsert_sop(
        {"id": "c-dup", "name": "先建者", "steps_json": steps_json, "updated_at": "2026-01-02T00:00:00+00:00"},
        tenant_id="t-1",
        insert_only=True,
    )
    assert first["name"] == "先建者"

    with pytest.raises(SopIdConflict):
        store.upsert_sop(
            {"id": "c-dup", "name": "后到者", "steps_json": steps_json, "updated_at": "2026-01-03T00:00:00+00:00"},
            tenant_id="t-1",
            insert_only=True,
        )
    assert store.get_sop("c-dup", tenant_id="t-1")["name"] == "先建者"
    # 冲突键含租户：别的租户仍可建同名流程
    other = store.upsert_sop(
        {"id": "c-dup", "name": "乙租户", "steps_json": steps_json, "updated_at": "2026-01-04T00:00:00+00:00"},
        tenant_id="t-2",
        insert_only=True,
    )
    assert other["tenant_id"] == "t-2"

    # 带 isDefault 的创建撞 id：409，且清位随事务回滚
    with pytest.raises(SopIdConflict):
        store.upsert_sop(
            {"id": "c-dup", "name": "后到默认", "steps_json": steps_json, "updated_at": "2026-01-05T00:00:00+00:00"},
            tenant_id="t-1",
            insert_only=True,
            set_as_default=True,
        )
    assert _default_ids(store, "t-1") == ["c-default"]

    # 服务层：查重时对方尚未提交（_get_row 看不到）同样 409，不覆盖
    svc = CoreSopService(store=PgSopStore(sop_pg_dsn))
    monkeypatch.setattr(svc, "_get_row", lambda *args, **kwargs: None)
    with pytest.raises(ServiceError) as exc_info:
        svc.save_sop(
            {"id": "c-dup", "name": "服务层后到者", "steps": _sample_steps()},
            tenant_id="t-1",
            user_id="u-admin",
            can_manage=True,
        )
    assert (exc_info.value.code, exc_info.value.http_status) == ("sop_id_conflict", 409)
    assert svc.get_sop("c-dup", tenant_id="t-1")["name"] == "先建者"
    assert svc.list_sops(tenant_id="t-1")["defaultSopId"] == "c-default"


def test_workflow_sop_create_duplicate_id_rejected_in_memory() -> None:
    """内存模式同样只插不改：同 id 再建 409 sop_id_conflict、先建者不被覆盖；更新已有流程不受影响。"""
    svc = CoreSopService(store=InMemorySopStore())
    svc.save_sop(
        {"id": "mem-dup", "name": "先建者", "steps": _sample_steps()}, tenant_id="t-1", user_id="u-1"
    )
    with pytest.raises(ServiceError) as exc_info:
        svc.save_sop(
            {"id": "mem-dup", "name": "后到者", "steps": _sample_steps()}, tenant_id="t-1", user_id="u-1"
        )
    assert (exc_info.value.code, exc_info.value.http_status) == ("sop_id_conflict", 409)
    assert svc.get_sop("mem-dup", tenant_id="t-1", user_id="u-1")["name"] == "先建者"
    updated = svc.save_sop({"name": "改名"}, sop_id="mem-dup", tenant_id="t-1", user_id="u-1")
    assert updated["name"] == "改名"

    # WHTEST-955：默认被切走后再保存原默认的内容，不会把它的默认位写回（仍是单默认）
    svc.save_sop(
        {"id": "mem-x", "name": "X", "steps": _sample_steps(), "isDefault": True},
        tenant_id="t-1",
        user_id="u-admin",
        can_manage=True,
    )
    svc.save_sop(
        {"id": "mem-y", "name": "Y", "steps": _sample_steps()},
        tenant_id="t-1",
        user_id="u-admin",
        can_manage=True,
    )
    svc.set_default_sop("mem-y", tenant_id="t-1", user_id="u-admin", can_manage=True)
    svc.save_sop({"name": "X v2"}, sop_id="mem-x", tenant_id="t-1", user_id="u-admin", can_manage=True)
    listing = svc.list_sops(tenant_id="t-1", user_id="u-admin")
    assert listing["defaultSopId"] == "mem-y"
    assert [item["id"] for item in listing["items"] if item["isDefault"]] == ["mem-y"]
    assert svc.get_sop("mem-x", tenant_id="t-1", user_id="u-admin")["name"] == "X v2"

    # 存储层直接写回过期读（读时是默认、写前已被切走）同样不碰默认位
    store = InMemorySopStore()
    store.upsert_sop({"id": "m-x", "name": "X", "steps_json": "[]"}, tenant_id="t-1", set_as_default=True)
    store.upsert_sop({"id": "m-y", "name": "Y", "steps_json": "[]"}, tenant_id="t-1")
    stale = store.get_sop("m-x", tenant_id="t-1")
    store.set_default_sop("m-y", tenant_id="t-1")
    store.upsert_sop({**stale, "name": "X v2"}, tenant_id="t-1")
    assert [r["id"] for r in store.list_sops(tenant_id="t-1") if r["is_default"]] == ["m-y"]
    assert store.get_sop("m-x", tenant_id="t-1")["name"] == "X v2"


def test_workflow_sop_duplicate_name_rejected() -> None:
    """SOP 重名校验的修复：创建 / 改名都判重，409 sop_name_conflict；判重只看当前用户可见集。

    - 同名（不分大小写 / 首尾空白）创建被拒，先建者不被动；
    - 改名撞别人的名字被拒，改名保留自己原名不受影响；
    - 与内置模板「标准任务闭环流程」重名同样被拒；
    - 他人私有流程不在可见集里：创建同名不被它拦（不借 409 泄露存在性）。
    """
    svc = CoreSopService(store=InMemorySopStore())
    svc.save_sop({"id": "name-a", "name": "发布守门", "steps": _sample_steps()}, tenant_id="t-1", user_id="u-1")

    # 同名创建（含首尾空白变体）一律拒绝。
    for variant in ("发布守门", "  发布守门  "):
        with pytest.raises(ServiceError) as exc_info:
            svc.save_sop({"id": "name-b", "name": variant, "steps": _sample_steps()}, tenant_id="t-1", user_id="u-1")
        assert (exc_info.value.code, exc_info.value.http_status) == ("sop_name_conflict", 409)
    assert svc.get_sop("name-a", tenant_id="t-1", user_id="u-1")["name"] == "发布守门"

    # 英文名与既有流程的中文名撞线也拒绝（名称是对话注入 sop_lookup 的统一解析键）。
    with pytest.raises(ServiceError) as exc_info:
        svc.save_sop(
            {"id": "name-c", "name": "全新流程", "nameEn": "发布守门", "steps": _sample_steps()},
            tenant_id="t-1",
            user_id="u-1",
        )
    assert exc_info.value.code == "sop_name_conflict"

    # 改名撞别人的名字被拒；排除自身后保留原名不受影响。
    svc.save_sop({"id": "name-d", "name": "回归三件套", "steps": _sample_steps()}, tenant_id="t-1", user_id="u-1")
    with pytest.raises(ServiceError) as exc_info:
        svc.save_sop({"name": "发布守门"}, sop_id="name-d", tenant_id="t-1", user_id="u-1")
    assert (exc_info.value.code, exc_info.value.http_status) == ("sop_name_conflict", 409)
    assert svc.get_sop("name-d", tenant_id="t-1", user_id="u-1")["name"] == "回归三件套"

    # 与内置模板重名同样被拒。
    with pytest.raises(ServiceError) as exc_info:
        svc.save_sop(
            {"id": "name-e", "name": "标准任务闭环流程", "steps": _sample_steps()},
            tenant_id="t-1",
            user_id="u-1",
        )
    assert (exc_info.value.code, exc_info.value.http_status) == ("sop_name_conflict", 409)

    # 他人私有流程不进判重：u-2 看不到 u-1 的「发布守门」，可创建同名（可见性红线不借判重泄露）。
    svc.save_sop({"id": "name-f", "name": "发布守门", "steps": _sample_steps(), "scope": "private"}, tenant_id="t-1", user_id="u-2")
    assert svc.get_sop("name-f", tenant_id="t-1", user_id="u-2")["name"] == "发布守门"
    # 反例：同一用户自己的私有同名仍然拒绝。
    with pytest.raises(ServiceError) as exc_info:
        svc.save_sop(
            {"id": "name-g", "name": "发布守门", "steps": _sample_steps(), "scope": "private"},
            tenant_id="t-1",
            user_id="u-1",
        )
    assert exc_info.value.code == "sop_name_conflict"


def test_workflow_sop_duplicate_step_subject_rejected() -> None:
    """WHTEST-1617 追加：同一流程内步骤名称（subject）判重，400 duplicate_step_subject。

    - 创建时两个同名步骤（含大小写 / 首尾空白变体）被拒；
    - 编辑时把某一步改成另一步的名字被拒，流程内容不被动；
    - 判重只在单条流程内部，不同流程之间步骤同名不受影响。
    """
    svc = CoreSopService(store=InMemorySopStore())
    steps = _sample_steps()

    # 创建：第二条步骤与第一条同名 → 拒绝。
    with pytest.raises(ServiceError) as exc_info:
        svc.save_sop(
            {
                "id": "step-dup-a",
                "name": "步骤判重",
                "steps": [steps[0], {**steps[1], "subject": steps[0]["subject"]}],
            },
            tenant_id="t-1",
            user_id="u-1",
        )
    assert (exc_info.value.code, exc_info.value.http_status) == ("duplicate_step_subject", 400)

    # 大小写 / 首尾空白变体同样拒绝。
    with pytest.raises(ServiceError) as exc_info:
        svc.save_sop(
            {
                "id": "step-dup-b",
                "name": "步骤判重",
                "steps": [steps[0], {**steps[1], "subject": f"  {steps[0]['subject'].upper()}  "}],
            },
            tenant_id="t-1",
            user_id="u-1",
        )
    assert exc_info.value.code == "duplicate_step_subject"

    # 编辑路径：已有流程里把某一步改成另一步的名字被拒；改成新名字不受影响。
    svc.save_sop({"id": "step-dup-c", "name": "步骤判重", "steps": steps}, tenant_id="t-1", user_id="u-1")
    with pytest.raises(ServiceError) as exc_info:
        svc.save_sop(
            {"steps": [steps[0], {**steps[1], "subject": steps[0]["subject"]}]},
            sop_id="step-dup-c",
            tenant_id="t-1",
            user_id="u-1",
        )
    assert exc_info.value.code == "duplicate_step_subject"
    assert svc.get_sop("step-dup-c", tenant_id="t-1", user_id="u-1")["name"] == "步骤判重"
    renamed = svc.save_sop(
        {"steps": [steps[0], {**steps[1], "subject": "终稿输出（修订）"}]},
        sop_id="step-dup-c",
        tenant_id="t-1",
        user_id="u-1",
    )
    assert renamed["steps"][1]["subject"] == "终稿输出（修订）"

    # 不同流程之间步骤同名不受影响（判重只在单条流程内部）。
    other = svc.save_sop({"id": "step-dup-d", "name": "另一条流程", "steps": steps}, tenant_id="t-1", user_id="u-1")
    assert other["id"] == "step-dup-d"


def test_workflow_sop_pg_store_fail_closed_logs_safe_summary(
    postgres_test_dsn: str, caplog: pytest.LogCaptureFixture
) -> None:
    """连接失败（口令错误）与查询失败（表不存在）都包成 SopStoreUnavailable；日志给出可定位的错误摘要且不带口令。"""
    parts = urlsplit(postgres_test_dsn)
    wrong_password = urlunsplit(
        (parts.scheme, f"{parts.username}:wrong-password@{parts.hostname}:{parts.port}", parts.path, "", "")
    )
    store = PgSopStore(wrong_password)
    operations = (
        lambda: store.list_sops(tenant_id="t-1"),
        lambda: store.get_sop("x", tenant_id="t-1"),
        lambda: store.upsert_sop({"id": "x", "name": "x", "steps": []}, tenant_id="t-1"),
        lambda: store.set_default_sop("x", tenant_id="t-1"),
        lambda: store.delete_sop("x", tenant_id="t-1"),
        store.reset,
    )
    with caplog.at_level(logging.WARNING, logger=_SOP_STORE_LOGGER):
        for operation in operations:
            with pytest.raises(SopStoreUnavailable):
                operation()
    assert "authentication failed" in caplog.text
    assert "wrong-password" not in caplog.text
    assert re.search(r"://[^/\s:@]+:[^@\s/]+@", caplog.text) is None

    # 表还没建：查询期错误同样 fail-closed，摘要能定位到具体的表
    caplog.clear()
    empty_store = PgSopStore(postgres_test_dsn)
    with caplog.at_level(logging.WARNING, logger=_SOP_STORE_LOGGER):
        with pytest.raises(SopStoreUnavailable, match="读取流程 SOP 列表失败"):
            empty_store.list_sops(tenant_id="t-1")
    assert "core_ai_sops" in caplog.text
    assert "does not exist" in caplog.text


def test_workflow_sop_route_serves_from_postgres(
    postgres_test_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """路由级回归：PG 模式下 GET /api/v1/ai/sops 必须是 200（曾因 PgSopStore 误按 DB-API 游标调用而 503），
    自定义 SOP 落库后在「重启」的新实例里仍可读到。
    """
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=False, database_url=postgres_test_dsn)
    with AsgiTestClient(app) as client:
        res = client.get("/api/v1/ai/sops")
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["total"] >= 1
        assert body["items"][0]["id"] == BUILTIN_DEFAULT_SOP_ID

        created = client.post(
            "/api/v1/ai/sops",
            json={"id": "pg-route-sop", "name": "路由落库流程", "steps": _sample_steps()},
        )
        assert created.status_code == 201, created.text

    restarted = create_app(require_auth=False, database_url=postgres_test_dsn)
    with AsgiTestClient(restarted) as client:
        body = (client.get("/api/v1/ai/sops")).json()
        assert body["total"] == len(BUILTIN_SOP_IDS) + 1
        assert {item["id"] for item in body["items"]} == {*BUILTIN_SOP_IDS, "pg-route-sop"}


def test_builtin_full_test_sop_template_immutable_duplicatable_and_within_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """内置全量探索式测试 SOP：公共可见、不可修改/删除/改可见性/直接设默认、可一键复制，且整节注入不超 8000 字预算。"""
    from wharttest_ai.sop import SOP_PROMPT_MAX_CHARS, build_sop_reference_prompt

    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=False)
    with AsgiTestClient(app) as client:
        listed = client.get("/api/v1/ai/sops").json()
        by_id = {item["id"]: item for item in listed["items"]}
        assert BUILTIN_FULL_TEST_SOP_ID in by_id
        full_sop = by_id[BUILTIN_FULL_TEST_SOP_ID]
        assert full_sop["builtin"] is True
        assert full_sop["isDefault"] is False
        assert full_sop["scope"] == "public"
        assert len(full_sop["steps"]) == 8

        # 详情可读、修改/删除/改可见性/直接设默认均被拒。
        detail = client.get(f"/api/v1/ai/sops/{BUILTIN_FULL_TEST_SOP_ID}")
        assert detail.status_code == 200
        assert detail.json()["name"] == "全量探索式自动化测试"
        assert client.put(
            f"/api/v1/ai/sops/{BUILTIN_FULL_TEST_SOP_ID}",
            json={"name": "篡改", "steps": _sample_steps()},
        ).status_code == 400
        assert client.delete(f"/api/v1/ai/sops/{BUILTIN_FULL_TEST_SOP_ID}").status_code == 400
        assert client.post(
            f"/api/v1/ai/sops/{BUILTIN_FULL_TEST_SOP_ID}/scope",
            json={"scope": "private"},
        ).status_code == 400
        default_res = client.post(f"/api/v1/ai/sops/{BUILTIN_FULL_TEST_SOP_ID}/default")
        assert default_res.status_code == 400
        assert default_res.json()["code"] == "builtin_sop_default_requires_copy"

        # 一键复制得到可编辑自定义副本，包含全部 8 个步骤。
        dup = client.post(f"/api/v1/ai/sops/{BUILTIN_FULL_TEST_SOP_ID}/duplicate")
        assert dup.status_code == 201, dup.text
        assert dup.json()["builtin"] is False
        assert len(dup.json()["steps"]) == 8

    # 校验整节注入严格落在 8000 字预算内，8 个步骤全部完整保留、无省略截断。
    rec = full_test_builtin_sop_record()
    rendered = build_sop_reference_prompt(
        rec["name"],
        rec["description"],
        rec["instructions"],
        rec["steps"],
    )
    assert "后续" not in rendered and "省略" not in rendered
    assert "wharttest__ui_browser_step" in rendered
    assert "wharttest__api_testing_import_apis" in rendered
    assert "全量测试汇总报告交付" in rendered
    assert len(rendered) < SOP_PROMPT_MAX_CHARS + 500
