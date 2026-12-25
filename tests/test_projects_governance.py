from __future__ import annotations

from wharttest_server.app import create_app
from wharttest_server.asgi_client import AsgiTestClient
from wharttest_server.runtime import PlatformRuntime


def test_projects_crud_archive_restore_and_members_governance() -> None:
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        # 1. List projects with summary metrics
        r_list = client.get("/api/v1/projects")
        assert r_list.status_code == 200
        data = r_list.json()
        assert data["total"] == 4
        assert data["currentProjectId"] == "ecommerce"
        assert data["summary"]["totalModules"] >= 33
        assert data["summary"]["totalCases"] >= 3300

        # Filter by keyword
        r_search = client.get("/api/v1/projects", params={"keyword": "支付"})
        assert r_search.status_code == 200
        assert any(p["id"] == "payment" for p in r_search.json()["items"])

        # 2. Create a new project & verify key validation + duplicate key conflict
        r_bad_key = client.post(
            "/api/v1/projects",
            json={"name": "非法标识项目", "key": "Bad_Key!"},
        )
        assert r_bad_key.status_code == 400
        assert r_bad_key.json()["code"] == "invalid_project_key"

        r_create = client.post(
            "/api/v1/projects",
            json={
                "name": "电商平台二期",
                "key": "ecommerce-phase2",
                "description": "承接电商一期回归资产，覆盖支付链路重构与营销活动",
                "template": "回归模板",
            },
        )
        assert r_create.status_code == 200
        proj = r_create.json()
        assert proj["id"] == "ecommerce-phase2"
        assert proj["modulesCount"] == 0
        assert proj["casesCount"] == 0

        r_dup = client.post(
            "/api/v1/projects",
            json={"name": "重复项目", "key": "ecommerce-phase2"},
        )
        assert r_dup.status_code == 409

        # 3. Project member governance: first member automatically becomes project owner
        r_m1 = client.post(
            "/api/v1/projects/ecommerce-phase2/members",
            json={"name": "张三", "systemRole": "测试工程师", "owner": False},
        )
        assert r_m1.status_code == 200
        m1_data = r_m1.json()
        assert m1_data["total"] == 1
        assert m1_data["items"][0]["name"] == "张三"
        assert m1_data["items"][0]["owner"] is True

        # Add a second member
        r_m2 = client.post(
            "/api/v1/projects/ecommerce-phase2/members",
            json={"name": "李四", "systemRole": "测试工程师", "owner": False},
        )
        assert r_m2.status_code == 200
        assert r_m2.json()["total"] == 2

        # Transfer ownership to 李四
        r_own = client.put("/api/v1/projects/ecommerce-phase2/members/李四/owner")
        assert r_own.status_code == 200
        owners = [m["name"] for m in r_own.json()["items"] if m["owner"]]
        assert owners == ["李四"]

        # Remove current owner 李四 -> 张三 automatically becomes owner
        r_del_m = client.delete("/api/v1/projects/ecommerce-phase2/members/李四")
        assert r_del_m.status_code == 200
        remaining = r_del_m.json()["items"]
        assert len(remaining) == 1
        assert remaining[0]["name"] == "张三"
        assert remaining[0]["owner"] is True

        # 4. Archive project -> selecting archived project fails with 400 -> restore -> select succeeds
        r_arch = client.post("/api/v1/projects/ecommerce-phase2/archive")
        assert r_arch.status_code == 200
        assert r_arch.json()["status"] == "archived"

        r_sel_fail = client.post("/api/v1/projects/ecommerce-phase2/select")
        assert r_sel_fail.status_code == 400
        assert r_sel_fail.json()["code"] == "project_archived"

        r_rest = client.post("/api/v1/projects/ecommerce-phase2/restore")
        assert r_rest.status_code == 200
        assert r_rest.json()["status"] == "active"

        r_sel_ok = client.post("/api/v1/projects/ecommerce-phase2/select")
        assert r_sel_ok.status_code == 200
        assert r_sel_ok.json()["currentProject"]["id"] == "ecommerce-phase2"

        # Composition v1 reflects the newly selected project
        r_comp = client.get("/api/ui/composition")
        assert r_comp.status_code == 200
        assert r_comp.json()["project"]["id"] == "ecommerce-phase2"
        assert r_comp.json()["project"]["name"] == "电商平台二期"


def test_projects_overview_dashboard_metrics_and_reset() -> None:
    import pickle

    from wharttest_ai.builtin_tools import list_builtin_tool_metadata

    rt = PlatformRuntime()
    app = create_app(rt)
    expected_builtin = len(
        [
            b
            for b in list_builtin_tool_metadata()
            # skill_admin（技能商店查找 / 安装 / 卸载）与已启用技能数无关，任何时候都计入可用内置工具
            if b.get("scope")
            in (
                "quickchat",
                "memory",
                "wakeup",
                "subagent",
                "project_discovery",
                "project_context",
                "project_environments",
                "project_versions",
                "project_policy",
                "project_repos",
                "traceability",
                "skill_admin",
                "plugin_builder",
                # 领域插件内置工具（UI 自动化 / 需求管理 / 测试用例 / 接口测试）：与其它内置工具同口径计入可用工具数
                "ui_automation",
                "requirements",
                "test_cases",
                "api_testing",
            )
        ]
    )

    with AsgiTestClient(app) as client:
        # 1. Initial overview reflects real projects & built-in tools
        r_init = client.get("/api/v1/dashboard/overview")
        assert r_init.status_code == 200
        init_data = r_init.json()
        assert init_data["projects"]["total"] >= 1
        assert init_data["tools"]["builtin"] == expected_builtin
        assert init_data["tools"]["total"] >= expected_builtin
        assert "installed" in init_data["plugins"]
        assert "enabled" in init_data["plugins"]

        # 2. Register external MCP server tools + skill + tool/AI usage with alias dedup
        rt.core.ai_gateway._external_mcp["ops-srv"] = {
            "id": "ops-srv",
            "name": "运维 MCP",
            "transport": "HTTP",
            "enabled": True,
            "status": "已连接",
            "tools": [
                {"name": "deploy", "description": "部署"},
                {"name": "status", "description": "状态"},
            ],
        }
        rt.core.ai_gateway._skills["demo-skill"] = {
            "id": "demo-skill",
            "name": "Demo Skill",
            "enabled": True,
            "calls": 2,
        }

        # Multi-alias call for a single execution only increments total tool calls once
        rt.core.ai_gateway.record_tool_rule_call(
            ["mcp__ops-srv__deploy", "ops-srv:deploy", "deploy"]
        )
        rt.core.ai_gateway.record_module_call(
            "llm_chat",
            input_tokens=120,
            output_tokens=80,
            cache_read_tokens=60,
            cache_write_tokens=20,
            total_tokens=200,
            model_name="DeepSeek-V4",
        )
        rt.core.ai_gateway.record_module_call(
            "chat_title_summary",
            input_tokens=30,
            output_tokens=10,
            model_name="Qwen-Turbo",
        )

        r_gw = client.get("/api/v1/dashboard/overview")
        assert r_gw.status_code == 200
        gw_only = r_gw.json()
        assert gw_only["tokens"]["input"] == 150
        assert gw_only["tokens"]["output"] == 90
        assert gw_only["tokens"]["unsplit"] == 0
        assert gw_only["tokens"]["total"] == 240
        assert gw_only["tokens"]["cacheHitRate"] == 40.0
        assert gw_only["tokens"]["inputRatio"] == 62.5
        assert gw_only["tokens"]["outputRatio"] == 37.5
        assert gw_only["tokens"]["avgTokensPerCall"] == 120

        # Seed a legacy pre-telemetry chat session (unsplit tokenTotal) to verify totals, breakdown & avg stay mutually consistent
        rt.core.chat._sessions.append(
            {
                "id": "sess-legacy-pre-telemetry",
                "title": "旧会话",
                "tenantId": rt.core.identity.current_tenant_id,
                "ownerUserId": rt.core.identity.current_user_id,
                "stats": {"tokens": "500.0K", "tokenTotal": 500_000, "toolCalls": 50},
                "messages": [{"role": "assistant", "realLlm": True, "tokens": 500_000}],
            }
        )

        r_mid = client.get("/api/v1/dashboard/overview")
        assert r_mid.status_code == 200
        mid = r_mid.json()
        assert mid["tools"]["externalMcp"] == 2
        assert mid["tools"]["skills"] >= 1
        assert mid["tools"]["skillsEnabled"] >= 1
        assert mid["tools"]["mcpServers"] >= 1
        assert mid["tools"]["mcpServersConnected"] >= 1
        assert mid["toolCalls"]["total"] == 50  # reconciled with pre-telemetry session toolCalls so KPI >= recentSessions
        assert mid["toolCalls"]["activeTools"] >= 2  # ops-srv:deploy + demo-skill
        assert "approvalRulesCount" in mid["toolCalls"]
        assert [t["key"] for t in mid["toolCalls"]["topTools"][:2]] == [
            "skill:demo-skill",
            "ops-srv:deploy",
        ]
        assert mid["toolCalls"]["topTools"][0]["count"] == 2
        assert mid["toolCalls"]["topTools"][1]["count"] == 1
        assert mid["ai"]["totalCalls"] == 3
        assert mid["ai"]["chatCalls"] == 2
        assert mid["ai"]["summaryCalls"] == 1
        assert isinstance(mid["ai"]["defaultModel"], str)
        assert [m["name"] for m in mid["ai"]["modelUsage"][:2]] == ["DeepSeek-V4", "Qwen-Turbo"]
        assert mid["ai"]["modelUsage"][0]["cacheReadTokens"] == 60
        assert mid["ai"]["modelUsage"][0]["cacheHitRate"] == 50.0
        assert isinstance(mid["recentSessions"], list)
        assert isinstance(mid["recentProjects"], list)
        assert isinstance(mid["projects"]["currentName"], str)
        assert mid["organization"]["usersTotal"] >= 1
        assert mid["organization"]["rolesTotal"] >= 1
        assert len(mid["dailyTrend"]) == 7
        assert mid["dailyTrend"][-1]["aiCalls"] == 2
        assert mid["dailyTrend"][-1]["toolCalls"] == 1
        assert mid["dailyTrend"][-1]["tokens"] == 240
        assert mid["dailyTrend"][-1]["inputTokens"] == 150
        assert mid["dailyTrend"][-1]["outputTokens"] == 90
        assert mid["dailyTrend"][-1]["cacheReadTokens"] == 60
        assert mid["tokens"]["input"] == 150
        assert mid["tokens"]["output"] == 90
        assert mid["tokens"]["unsplit"] == 500_000
        assert mid["tokens"]["cacheRead"] == 60
        assert mid["tokens"]["cacheWrite"] == 20
        assert mid["tokens"]["cacheHitRate"] == 40.0
        assert mid["tokens"]["inputRatio"] == 0.0
        assert mid["tokens"]["outputRatio"] == 0.0
        assert mid["tokens"]["unsplitRatio"] == 100.0
        assert mid["tokens"]["total"] == 500_240
        assert (
            mid["tokens"]["input"] + mid["tokens"]["output"] + mid["tokens"]["unsplit"]
            == mid["tokens"]["total"]
        )
        assert mid["tokens"]["total"] >= mid["recentSessions"][0]["tokens"]
        assert mid["tokens"]["avgTokensPerCall"] == round(500_240 / 3)

        # 3. Snapshot missing _tool_total_calls / _ai_usage_stats / _daily_activity degrades cleanly
        #    and preserves legacy session totals rather than dropping to 0
        delattr(rt.core.ai_gateway, "_tool_total_calls")
        delattr(rt.core.ai_gateway, "_ai_usage_stats")
        delattr(rt.core.ai_gateway, "_daily_activity")
        rt.core.ai_gateway = pickle.loads(pickle.dumps(rt.core.ai_gateway))
        r_legacy = client.get("/api/v1/projects/overview")
        assert r_legacy.status_code == 200
        assert r_legacy.json()["tokens"]["input"] == 0
        assert r_legacy.json()["tokens"]["unsplit"] == 500_000
        assert r_legacy.json()["tokens"]["total"] == 500_000
        assert r_legacy.json()["tokens"]["avgTokensPerCall"] == 500_000
        assert r_legacy.json()["toolCalls"]["total"] == 50

        # 4. Reset to clean state zeroes tool/AI/token usage counters
        rt.core.reset_to_clean_state()
        r_clean = client.get("/api/v1/projects/overview")
        assert r_clean.status_code == 200
        clean = r_clean.json()
        assert clean["toolCalls"]["total"] == 0
        assert clean["toolCalls"]["activeTools"] == 0
        assert clean["ai"]["totalCalls"] == 0
        assert clean["ai"]["chatCalls"] == 0
        assert clean["ai"]["summaryCalls"] == 0
        assert clean["tokens"] == {
            "total": 0,
            "input": 0,
            "output": 0,
            "unsplit": 0,
            "cacheRead": 0,
            "cacheWrite": 0,
            "cacheHitRate": 0.0,
            "inputRatio": 0.0,
            "outputRatio": 0.0,
            "unsplitRatio": 0.0,
            "avgTokensPerCall": 0,
        }
        assert len(clean["dailyTrend"]) == 7
        assert clean["dailyTrend"][-1]["aiCalls"] == 0
        assert clean["dailyTrend"][-1]["toolCalls"] == 0
        assert clean["dailyTrend"][-1]["tokens"] == 0
