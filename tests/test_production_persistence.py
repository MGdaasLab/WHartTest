from __future__ import annotations

import json
import pickle
from datetime import UTC, datetime
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_server import create_app
from wharttest_services.pg_driver import PostgresWireConnection

PROJECT_KEY = "prod-persist-t350"
MODEL_ID = "t350-persist-model"
SESSION_TITLE = "T350 持久化会话"


@pytest.mark.asyncio
async def test_clean_slate_production_state_zero_demo_data(postgres_test_dsn: str) -> None:
    """Verify that a fresh production instance starts with 0 demo data records,
    retaining only the built-in tenant, admin account (admin@admin.com, member of the single
    default root organization), the sole system administrator role (admin), and the 3 base
    core plugin definitions (plugin market ships empty).
    """
    app = create_app(database_url=postgres_test_dsn)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        health = (await client.get("/api/health")).json()
        assert health["persistenceEnabled"] is True
        assert health["databaseBackend"] == "postgresql"
        # 健康检查暴露的 DSN 必须脱敏：不能出现明文密码。
        assert ":***@" in (health["dbPath"] or "")
        assert "wharttest:wharttest@" not in (health["dbPath"] or "")

        assert (await client.get("/api/v1/projects")).json()["total"] == 0
        assert (await client.get("/api/v1/approvals")).json()["total"] == 0
        users_res = (await client.get("/api/v1/users")).json()
        assert users_res["total"] == 1
        assert users_res["items"][0]["orgId"] == "DEFAULT"
        assert users_res["items"][0]["orgName"] == "默认组织"
        orgs_res = (await client.get("/api/v1/organizations")).json()
        assert orgs_res["total"] == 1
        root_org = orgs_res["items"][0]
        assert (root_org["id"], root_org["code"], root_org["name"]) == ("DEFAULT", "DEFAULT", "默认组织")
        assert root_org["isRoot"] is True
        assert root_org["status"] == "启用"
        assert orgs_res["rootSummary"]["code"] == "DEFAULT"
        assert orgs_res["rootSummary"]["name"] == "默认组织"
        assert orgs_res["rootSummary"]["memberCount"] == users_res["summary"]["totalMembers"] == 1
        # 默认根组织不可停用/删除（不变量在干净库上同样成立）。
        disable_root = await client.put("/api/v1/organizations/DEFAULT", json={"status": "停用"})
        assert disable_root.status_code == 400
        assert disable_root.json()["code"] == "root_org_immutable"
        delete_root = await client.delete("/api/v1/organizations/DEFAULT")
        assert delete_root.status_code == 400
        assert delete_root.json()["code"] == "root_org_immutable"
        roles_res = (await client.get("/api/v1/roles")).json()
        assert roles_res["total"] == 1
        assert [item["id"] for item in roles_res["items"]] == ["admin"]
        assert (await client.get("/api/v1/ai/mcp/external")).json()["total"] == 0
        rules_res = (await client.get("/api/v1/ai/tool-approval-rules")).json()
        assert rules_res["rules"] == []
        assert rules_res["lastCalledMap"] == {}


@pytest.mark.asyncio
async def test_postgresql_persistence_survives_server_restart(postgres_test_dsn: str) -> None:
    """PostgreSQL 落盘回归：项目 / 模型配置 / 会话在进程重建后仍然存在。"""
    # 1. 第一个服务实例：从 0 开始写入项目、模型配置与对话会话。
    app1 = create_app(database_url=postgres_test_dsn)
    async with AsyncClient(transport=ASGITransport(app=app1), base_url="http://test") as client1:
        proj_res = await client1.post(
            "/api/v1/projects",
            json={
                "name": "生产持久化回归项目",
                "key": PROJECT_KEY,
                "lead": "段先生",
                "description": "验证重启后 PostgreSQL 持久化",
            },
        )
        assert proj_res.status_code == 200, proj_res.text

        model_res = await client1.post(
            "/api/v1/ai/models",
            json={
                "id": MODEL_ID,
                "name": "T350 持久化模型",
                "provider": "DeepSeek",
                "modelId": "deepseek-chat",
                "baseUrl": "https://api.deepseek.com/v1",
            },
        )
        assert model_res.status_code == 200, model_res.text

        session_res = await client1.post(
            "/api/v1/chat/sessions",
            json={"title": SESSION_TITLE},
        )
        assert session_res.status_code == 200, session_res.text

        mcp_res = await client1.post(
            "/api/v1/ai/mcp/external",
            json={
                "id": "pg-remote-mcp",
                "name": "PG 远程 MCP",
                "transport": "HTTP",
                "command": "https://mcp.example.com/pg",
                "authToken": "sk-pg-secret-1234",
            },
        )
        assert mcp_res.status_code == 200, mcp_res.text

        db_status = (await client1.get("/api/v1/system/database-status")).json()
        assert db_status["enabled"] is True
        assert db_status["backend"] == "postgresql"
        assert db_status["tableCounts"]["core_projects"] == 1
        assert db_status["tableCounts"]["core_users"] == 1
        assert db_status["tableCounts"]["core_domain_snapshots"] >= 5

    # 2. 模拟完整重启：全新 app 实例指向同一个 PostgreSQL 库。
    app2 = create_app(database_url=postgres_test_dsn)
    async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as client2:
        projects = (await client2.get("/api/v1/projects")).json()["items"]
        assert [p["id"] for p in projects] == [PROJECT_KEY]

        models = (await client2.get("/api/v1/ai/models")).json()["items"]
        assert [m["id"] for m in models] == [MODEL_ID]

        sessions = (await client2.get("/api/v1/chat/sessions")).json()["items"]
        assert any(s["title"] == SESSION_TITLE for s in sessions)

        mcps = (await client2.get("/api/v1/ai/mcp/external")).json()["items"]
        assert [m["id"] for m in mcps] == ["pg-remote-mcp"]
        assert mcps[0]["hasAuthToken"] is True
        assert mcps[0]["authTokenMasked"] == "sk-••••1234"


@pytest.mark.asyncio
async def test_legacy_fake_skill_seed_snapshot_is_purged_on_restore(
    postgres_test_dsn: str,
    tmp_path: Path,
) -> None:
    """历史快照带回的假技能种子、stdio 演示 MCP 与演示审批规则在恢复时清洗并立刻回写（WHTEST-467）。"""
    now = datetime.now(UTC).isoformat()
    legacy_fake_skills = {
        f"legacy-seed-{index}": {
            "id": f"legacy-seed-{index}",
            "name": f"旧种子{index}",
            "category": "generation",
            "version": "1.0.0",
            "enabled": True,
            "description": "基座早期的假技能",
            "tags": [],
            "calls": 1,
        }
        for index in range(6)
    }
    real_skill = {
        "id": "test--api-automation",
        "namespace": "test",
        "name": "api-automation",
        "category": "test",
        "categoryLabel": "测试与自动化",
        "version": "20261103.033356",
        "enabled": True,
        "description": "真实安装",
        "tags": [],
        "calls": 0,
        "source": "skillhub",
        "packageName": "api-automation",
        "path": str(tmp_path / "skills" / "test--api-automation"),
    }
    local_skill = {
        "id": "local-checklist",
        "name": "local-checklist",
        "category": "other",
        "categoryLabel": "其它",
        "version": "1.0.0",
        "enabled": True,
        "description": "本地导入真实技能",
        "tags": ["自定义"],
        "calls": 2,
        "source": "local",
        "packageName": "local-checklist-1.0.0.md",
        "path": str(tmp_path / "skills" / "local-checklist" / "SKILL.md"),
    }
    remote_mcp = {
        "id": "real-remote-mcp",
        "name": "真实远程 MCP",
        "category": "自定义",
        "command": "https://mcp.example.com/real",
        "transport": "HTTP",
        "tools": [],
        "toolsCount": 0,
        "todayCalls": 0,
        "status": "未测试",
        "enabled": True,
        "source": "remote",
    }
    legacy_demo_mcps = {
        "filesystem": {
            "id": "filesystem",
            "name": "filesystem",
            "command": "npx @modelcontextprotocol/server-filesystem ~/workspace",
            "transport": "stdio",
            "toolsCount": 8,
            "todayCalls": 42,
            "status": "已连接",
            "enabled": True,
        },
        "gitlab": {
            "id": "gitlab",
            "name": "gitlab",
            "command": "https://mcp.example.com/gitlab/sse",
            "transport": "SSE",
            "toolsCount": 6,
            "todayCalls": 48,
            "status": "已连接",
            "enabled": True,
        },
        "real-remote-mcp": remote_mcp,
    }
    polluted_state = {
        "_skills": {
            **legacy_fake_skills,
            "test--api-automation": real_skill,
            "local-checklist": local_skill,
        },
        "_external_mcp": legacy_demo_mcps,
        "_skill_store": {
            "openapi-contract-fuzzer": {"id": "openapi-contract-fuzzer", "downloads": 1420},
        },
        "_tool_approval_config": {
            "defaultPolicy": "写操作需审批",
            "rules": [
                {"tool": "git_push", "policy": "需审批", "lastCalled": "3 小时前"},
                {"tool": "wharttest__custom_real", "ruleKind": "tool", "policy": "禁止"},
            ],
        },
        "_skillhub_settings": {
            "baseUrl": "https://skillhub.mgdaas.com",
            "token": "sk_legacy_snapshot_token",
            "updatedAt": "2026-11-21T20:00:00+08:00",
        },
    }

    create_app(database_url=postgres_test_dsn)
    with PostgresWireConnection(postgres_test_dsn) as conn:
        conn.execute(
            """
            INSERT INTO core_domain_snapshots
                (namespace, tenant_id, version, state_blob, state_summary_json, updated_at)
            VALUES (?, ?, 1, ?, ?, ?)
            ON CONFLICT(namespace) DO UPDATE SET
                version = core_domain_snapshots.version + 1,
                state_blob = excluded.state_blob,
                updated_at = excluded.updated_at
            """,
            (
                "ai_gateway",
                "t-1",
                pickle.dumps(polluted_state),
                json.dumps({"keys": sorted(polluted_state)}),
                now,
            ),
        )

    app = create_app(database_url=postgres_test_dsn)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        skills = (await client.get("/api/v1/ai/skills")).json()
        assert skills["total"] == 2
        assert {item["id"] for item in skills["items"]} == {
            "test--api-automation",
            "local-checklist",
        }
        mcps = (await client.get("/api/v1/ai/mcp/external")).json()
        assert mcps["total"] == 1
        assert [item["id"] for item in mcps["items"]] == ["real-remote-mcp"]

        rules = (await client.get("/api/v1/ai/tool-approval-rules")).json()["rules"]
        assert not any(r.get("tool") == "git_push" for r in rules)
        assert any(r.get("tool") == "wharttest__custom_real" for r in rules)

        settings = (await client.get("/api/v1/ai/skills/store/settings")).json()
        assert settings["baseUrl"] == "https://skillhub.mgdaas.com"
        assert settings["hasToken"] is True

    with PostgresWireConnection(postgres_test_dsn) as conn:
        row = conn.execute(
            "SELECT state_blob FROM core_domain_snapshots WHERE namespace = ?",
            ("ai_gateway",),
        )[0]
    blob = row["state_blob"]
    saved_state = pickle.loads(blob if isinstance(blob, bytes) else bytes(blob))
    assert "_skill_store" not in saved_state
    assert set(saved_state["_skills"]) == {"test--api-automation", "local-checklist"}
    assert set(saved_state["_external_mcp"]) == {"real-remote-mcp"}


@pytest.mark.asyncio
async def test_legacy_builtin_roles_and_orgs_snapshot_is_purged_on_restore(
    postgres_test_dsn: str,
) -> None:
    """历史快照里的旧预置内置角色（lead/tester/security/viewer）与旧根组织 ORG-2041 在恢复时清洗并回写（WHTEST-467）。"""
    from wharttest_contracts import OrganizationRecord, RoleRecord
    from wharttest_services.identity import CoreIdentityService, hash_password

    now = datetime.now(UTC).isoformat()
    legacy_svc = CoreIdentityService()
    legacy_svc._roles.update(
        {
            "lead": RoleRecord(
                id="lead",
                code="qa_lead",
                name="测试负责人",
                role_type="内置",
                data_scope="本组织及下属项目",
                approval_scope=["ai.tool.high_risk"],
                permissions=["project.view", "project.write"],
                module_tags=["项目管理"],
            ),
            "tester": RoleRecord(
                id="tester",
                code="qa_engineer",
                name="测试工程师",
                role_type="内置",
                data_scope="本项目",
                permissions=["project.view"],
                module_tags=["项目管理"],
            ),
            "viewer": RoleRecord(
                id="viewer",
                code="viewer",
                name="只读用户",
                role_type="内置",
                data_scope="本项目",
                permissions=["project.view"],
                module_tags=["项目管理"],
            ),
            "reviewer": RoleRecord(
                id="reviewer",
                code="reviewer",
                name="自定义评审",
                role_type="自定义",
                data_scope="本项目",
                permissions=["project.view", "approval.view"],
                module_tags=["项目管理", "审批中心"],
            ),
        }
    )
    legacy_svc._organizations["ORG-2041"] = OrganizationRecord(
        id="ORG-2041",
        tenant_id="t-1",
        code="ORG-2041",
        name="质量工程部",
        description="WHartTest 质量工程部",
        leader="段先生",
        member_count=0,
        parent_id=None,
        is_root=True,
        status="启用",
        created_at="2025-03-18",
    )
    legacy_svc._users["u-bound"] = {
        "id": "u-bound",
        "tenantId": "t-1",
        "email": "bound.tester@example.com",
        "displayName": "已绑定测试",
        "role": "tester",
        "orgId": "",
        "orgName": "",
        "status": "active",
        "presence": "在线",
        "lastActiveLabel": "刚刚",
        "passwordHash": hash_password("WhartTest@2026"),
        "mfaEnabled": False,
        "mfaSecret": None,
        "recoveryCodes": [],
        "lastLoginAt": now,
    }
    identity_state = {
        k: v
        for k, v in vars(legacy_svc).items()
        if k not in ("_container", "_identity", "_outbox", "_idempotency", "_audit")
    }

    create_app(database_url=postgres_test_dsn)
    with PostgresWireConnection(postgres_test_dsn) as conn:
        conn.execute(
            """
            INSERT INTO core_domain_snapshots
                (namespace, tenant_id, version, state_blob, state_summary_json, updated_at)
            VALUES (?, ?, 1, ?, ?, ?)
            ON CONFLICT(namespace) DO UPDATE SET
                version = core_domain_snapshots.version + 1,
                state_blob = excluded.state_blob,
                updated_at = excluded.updated_at
            """,
            (
                "identity",
                "t-1",
                pickle.dumps(identity_state),
                json.dumps({"keys": sorted(identity_state)}),
                now,
            ),
        )

    app = create_app(database_url=postgres_test_dsn)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        roles_res = (await client.get("/api/v1/roles")).json()
        by_id = {item["id"]: item for item in roles_res["items"]}
        assert set(by_id) == {"admin", "tester", "reviewer"}
        assert by_id["tester"]["roleType"] == "自定义"

        reassigned = await client.put("/api/v1/users/u-bound", json={"role": "reviewer"})
        assert reassigned.status_code == 200, reassigned.text

        deleted = await client.delete("/api/v1/roles/tester")
        assert deleted.status_code == 200, deleted.text

        orgs_payload = (await client.get("/api/v1/organizations")).json()
        assert {o["id"] for o in orgs_payload["items"]} == {"DEFAULT"}
