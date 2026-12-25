from __future__ import annotations

import io
import zipfile
from pathlib import Path
from typing import Any

import pytest
from wharttest_server.app import create_app
from wharttest_server.asgi_client import AsgiTestClient
from wharttest_server.runtime import PlatformRuntime
from wharttest_services import ai_gateway as ai_gateway_module

SKILLHUB_SKILL_SLUG = "test--api-automation"

# 安装链路用到的技能包：内含带 YAML frontmatter 的 SKILL.md（测试全程不联网）。
SKILLHUB_PACKAGE = (
    "---\n"
    "name: api-automation\n"
    "description: 接口自动化管理工具\n"
    "version: 20261103.033356\n"
    "---\n"
    "\n"
    "# api-automation\n"
)


class _FakeSkillHubClient:
    """假的 SkillHub 客户端：只实现被网关调用到的方法，避免测试访问真实站点。"""

    def __init__(
        self, *, base_url: str | None = None, token: str | None = None, **_: object
    ) -> None:
        self.base_url = base_url or "https://skillhub.mgdaas.com"
        self.token = token
        self.downloaded: list[tuple[str, str]] = []

    def list_skills(self, keyword: str | None = None) -> list[dict[str, object]]:
        return [{"slug": SKILLHUB_SKILL_SLUG, "displayName": "api-automation", "summary": "", "tags": {}}]

    def get_current_user(self) -> dict[str, str]:
        return {"displayName": "test-user", "email": "owner@example.com", "userId": "u-test"}

    def list_namespaces(self) -> list[dict[str, str]]:
        return [{"slug": "test", "label": "测试与自动化", "description": ""}]

    def get_skill(self, slug: str) -> dict[str, object]:
        return {
            "skill": {"slug": slug, "displayName": "api-automation", "summary": "接口自动化管理工具", "tags": {}},
            "latestVersion": {"version": "20261103.033356"},
        }

    def download_version(self, slug: str, version: str) -> bytes:
        self.downloaded.append((slug, version))
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("api-automation/SKILL.md", SKILLHUB_PACKAGE)
        return buffer.getvalue()


def _use_fake_skillhub(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.delenv("WHARTTEST_SKILLHUB_URL", raising=False)
    monkeypatch.delenv("WHARTTEST_SKILLHUB_TOKEN", raising=False)
    monkeypatch.setattr(ai_gateway_module, "SkillHubClient", _FakeSkillHubClient)


def test_ai_models_reasoning_levels_and_chat_resolution() -> None:
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        # 1. 基座不预置模型；只保留厂商模板与推理档位（能力而非数据）
        r_models = client.get("/api/v1/ai/models")
        assert r_models.status_code == 200
        m_data = r_models.json()
        assert m_data["total"] == 0
        assert m_data["items"] == []
        assert m_data["defaultChatModel"] == ""
        assert m_data["defaultEmbeddingModel"] == ""
        assert "DeepSeek" in m_data["providers"]

        r_pull_gpt = client.post(
            "/api/v1/ai/models/pull-levels",
            json={"provider": "OpenAI", "modelId": "gpt-5"},
        )
        assert r_pull_gpt.status_code == 200
        assert r_pull_gpt.json()["levels"] == ["minimal", "low", "medium", "high"]
        assert r_pull_gpt.json()["defaultLevel"] == "high"

        r_pull_claude = client.post(
            "/api/v1/ai/models/pull-levels",
            json={"provider": "Anthropic"},
        )
        assert r_pull_claude.status_code == 200
        assert "xhigh" in r_pull_claude.json()["levels"]

        # 2. Create a new LLM model & test connection
        r_save = client.post(
            "/api/v1/ai/models",
            json={
                "id": "claude-4-sonnet",
                "name": "Claude-4-Sonnet",
                "provider": "Anthropic",
                "modelId": "claude-sonnet-4-20260514",
                "baseUrl": "https://api.anthropic.com/v1",
                "reasoningLevels": ["off", "low", "medium", "high", "xhigh"],
                "defaultReasoningLevel": "high",
                "temperature": 0.25,
                "maxOutput": 16384,
                "timeout": 90,
                "concurrency": 6,
            },
        )
        assert r_save.status_code == 200
        assert r_save.json()["defaultReasoningLevel"] == "high"
        assert r_save.json()["maxOutput"] == 16384

        r_test = client.post("/api/v1/ai/models/claude-4-sonnet/test")
        assert r_test.status_code == 200
        # 未配置 API Key 时不发起真实请求：返回可读失败结果（旧实现伪造 118ms 成功）
        failed_test = r_test.json()
        assert failed_test["ok"] is False
        assert failed_test["needsApiKey"] is True
        assert "API Key" in failed_test["message"]
        assert failed_test.get("latencyMs") is None

        # 3. 模块路由只保留基座仍存在的能力模块：LLM 对话 + 对话标题总结
        r_route = client.get("/api/v1/ai/module-routing")
        assert r_route.status_code == 200
        route_data = r_route.json()
        modules = [row["module"] for row in route_data["items"]]
        assert modules == ["llm_chat", "chat_title_summary"]
        assert route_data["total"] == 2
        # 历史业务域模块不得再出现在注册表里（面板也只会有两行）
        for removed in (
            "knowledge_graph",
            "knowledge_graph_embedding",
            "requirement_review",
            "requirement_split",
            "testcase_generation",
            "testcase_execution",
        ):
            assert removed not in modules

        r_upd_route = client.put(
            "/api/v1/ai/module-routing",
            json={
                "llm_chat": "Claude-4-Sonnet",
                "chat_title_summary": "跟随默认（Claude-4-Sonnet）",
            },
        )
        assert r_upd_route.status_code == 200
        updated = r_upd_route.json()
        assert updated["total"] == 2
        assert updated["independentCount"] == 1
        assert updated["inheritedCount"] == 1
        updated_items = {row["module"]: row for row in updated["items"]}
        assert updated_items["llm_chat"]["effectiveModel"] == "Claude-4-Sonnet"
        assert updated_items["llm_chat"]["source"] == "独立配置"
        assert updated_items["chat_title_summary"]["source"] == "继承默认"

        # 已删模块的路由不能再写：未知模块一律 404
        for legacy_module in ("requirement_review", "testcase_execution", "knowledge_graph"):
            r_route_gone = client.put(
                "/api/v1/ai/module-routing",
                json={legacy_module: "Claude-4-Sonnet"},
            )
            assert r_route_gone.status_code == 404, legacy_module

        # 4. 对话链路仍解析到默认对话模型（模块独立配置不改变模型池默认口径）
        resolved = rt.core.ai_gateway.resolve_chat_model()
        assert resolved is not None
        assert resolved["id"] == "claude-4-sonnet"
        pool = client.get("/api/v1/ai/models").json()
        assert pool["defaultChatModel"] == pool["items"][0]["name"]


def _expected_platform_mcp_tool_names(rt: PlatformRuntime) -> set[str]:
    from wharttest_ai import (
        API_TESTING_TOOL_NAMES,
        NODE_DISCOVERY_TOOL_NAMES,
        PROJECT_CONTEXT_TOOL_NAMES,
        PROJECT_SETUP_TOOL_NAMES,
        REQUIREMENT_TOOL_NAMES,
        TEST_CASE_TOOL_NAMES,
        TRACEABILITY_TOOL_NAMES,
        UI_AUTOMATION_TOOL_NAMES,
    )

    names = (
        set(PROJECT_CONTEXT_TOOL_NAMES)
        | set(NODE_DISCOVERY_TOOL_NAMES)
        | set(PROJECT_SETUP_TOOL_NAMES)
        | set(TRACEABILITY_TOOL_NAMES)
    )
    host = getattr(rt, "host", None)
    entries = getattr(host, "entries", ()) if host is not None else ()
    active_plugins = {
        str(getattr(entry, "id", "") or "")
        for entry in entries
        if str(getattr(entry, "state", "") or "") == "active"
    }
    plugin_groups = (
        ("com.wharttest.requirements", REQUIREMENT_TOOL_NAMES),
        ("com.wharttest.test-cases", TEST_CASE_TOOL_NAMES),
        ("com.wharttest.api-testing", API_TESTING_TOOL_NAMES),
        ("com.wharttest.ui-automation", UI_AUTOMATION_TOOL_NAMES),
    )
    for plugin_id, tool_names in plugin_groups:
        if not entries or plugin_id in active_plugins:
            names.update(tool_names)
    return names


def test_platform_mcp_tools_come_from_live_registry() -> None:
    """平台 MCP 工具清单实时取自 packages/ai 注册表：仅暴露核心常驻与已启用插件工具，注册后立刻可见。"""
    from pydantic import BaseModel
    from wharttest_ai import (
        PLATFORM_TOOL_REGISTRY,
        define_tool,
        register_platform_tool,
    )

    class ProbeInput(BaseModel):
        target: str = ""

    rt = PlatformRuntime()
    app = create_app(rt)

    try:
        with AsgiTestClient(app) as client:
            expected_base = _expected_platform_mcp_tool_names(rt)
            base_names = {
                t["name"] for t in client.get("/api/v1/ai/mcp/platform").json()["tools"]
            }
            # 平台 MCP 暴露核心常驻与已启用插件工具（停用/未安装插件工具按 59b60c52 隐藏）；示例工具尚未注册
            assert expected_base <= base_names
            assert "wharttest__plugin_demo_probe" not in base_names

            register_platform_tool(
                define_tool(
                    domain="plugin_demo",
                    action="probe",
                    description="插件注册的示例工具",
                    input_model=ProbeInput,
                    handler=lambda payload: {"target": payload.target},
                    approval="always",
                    mode="写",
                )
            )

            plat = client.get("/api/v1/ai/mcp/platform").json()
            assert plat["totalToolsCount"] == len(base_names) + 1
            assert plat["exposedCount"] == len(base_names) + 1
            assert plat["emptyHint"] == ""
            probe = next(t for t in plat["tools"] if t["mcpName"] == "wharttest__plugin_demo_probe")
            assert probe["mode"] == "写"

            r_off = client.post(
                "/api/v1/ai/mcp/platform/tools/wharttest__plugin_demo_probe/toggle",
                json={"enabled": False},
            )
            assert r_off.status_code == 200
            assert r_off.json()["exposedCount"] == len(base_names)
    finally:
        PLATFORM_TOOL_REGISTRY.clear()


def test_quickchat_mcp_skills_and_tool_approval_rules(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _use_fake_skillhub(monkeypatch, tmp_path)
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        # 1. QuickChat config & custom avatar generation
        r_qc = client.get("/api/v1/ai/quickchat-config")
        assert r_qc.status_code == 200
        assert r_qc.json()["mode"] == "floating"
        assert [a["id"] for a in r_qc.json()["builtinAvatars"]] == ["capsule-star", "shield-guard", "jelly-spirit"]

        r_gen = client.post(
            "/api/v1/ai/quickchat-config/generate-avatar",
            json={"prompt": "戴眼镜的猫头鹰测试专家"},
        )
        assert r_gen.status_code == 200
        custom_id = r_gen.json()["id"]
        assert custom_id.startswith("custom-")

        r_qc_upd = client.put("/api/v1/ai/quickchat-config", json={"mode": "topbar"})
        assert r_qc_upd.status_code == 200
        assert r_qc_upd.json()["mode"] == "topbar"
        assert r_qc_upd.json()["selectedAvatarId"] == custom_id

        # 2. External MCP servers & Platform MCP Server
        r_ext = client.get("/api/v1/ai/mcp/external")
        assert r_ext.status_code == 200
        assert r_ext.json()["total"] == 4
        assert r_ext.json()["summary"]["connectedCount"] == 3

        r_add_mcp = client.post(
            "/api/v1/ai/mcp/external",
            json={
                "id": "jira-mcp",
                "name": "jira-mcp",
                "category": "缺陷协同",
                "command": "https://mcp.example.com/jira/http",
                "transport": "HTTP",
                "toolsCount": 6,
            },
        )
        assert r_add_mcp.status_code == 200
        assert r_add_mcp.json()["transport"] == "HTTP"

        # 基座下平台 MCP 暴露核心常驻工具 + 当前已启用插件的静态工具（59b60c52）
        r_plat = client.get("/api/v1/ai/mcp/platform")
        assert r_plat.status_code == 200
        plat = r_plat.json()
        expected_names = _expected_platform_mcp_tool_names(rt)
        assert {t["name"] for t in plat["tools"]} == expected_names
        assert plat["enabled"] is True
        assert plat["endpoint"]
        # 令牌按用户隔离（WHTEST-1301）：未生成个人令牌时 maskedToken 为空，旧共享令牌
        # 只在入站继续放行、不再对任何人展示。
        assert plat["maskedToken"] == ""
        assert plat["hasToken"] is False
        assert plat["legacySharedTokenActive"] is True
        assert plat["totalToolsCount"] == len(expected_names)
        assert plat["exposedCount"] == len(expected_names)
        assert plat["emptyHint"] == ""
        assert "wharttest" in plat["clientConfig"]["mcpServers"]

        r_regen = client.post("/api/v1/ai/mcp/platform/regenerate-token")
        assert r_regen.status_code == 200
        assert r_regen.json()["rawToken"].startswith("wht_live_")
        # 轮换后当前用户有了自己的个人令牌：列表只回显自己的掩码（WHTEST-1301）。
        plat_after = client.get("/api/v1/ai/mcp/platform").json()
        assert plat_after["hasToken"] is True
        assert plat_after["maskedToken"] == r_regen.json()["maskedToken"]

        # 没有工具可切换时返回可读的 404，而不是假装成功
        r_toggle_tool = client.post(
            "/api/v1/ai/mcp/platform/tools/run_test_suite/toggle",
            json={"enabled": False},
        )
        assert r_toggle_tool.status_code == 404
        assert r_toggle_tool.json()["code"] == "mcp_tool_not_found"

        r_plat_test = client.post("/api/v1/ai/mcp/platform/test")
        assert r_plat_test.status_code == 200
        assert r_plat_test.json()["ok"] is True
        assert set(r_plat_test.json()["exposedTools"]) == {
            t["name"] for t in plat["tools"]
        }

        # 3. Skills & SkillHub：已安装技能不再预置假数据，只来自真实安装（此处用 fake client，不联网）
        r_skills = client.get("/api/v1/ai/skills")
        assert r_skills.status_code == 200
        assert r_skills.json()["total"] == 0
        assert r_skills.json()["items"] == []
        # categories 现在是列表：all 固定第一，其余按数量降序
        assert r_skills.json()["categories"] == [{"id": "all", "label": "全部", "count": 0}]

        r_install_skill = client.post("/api/v1/ai/skills/store/test--api-automation/install")
        assert r_install_skill.status_code == 200
        installed_skill = r_install_skill.json()
        assert installed_skill["id"] == "test--api-automation"
        assert installed_skill["name"] == "api-automation"
        assert installed_skill["source"] == "skillhub"
        assert Path(installed_skill["path"]).is_dir()
        installed_page = client.get("/api/v1/ai/skills").json()
        assert installed_page["total"] == 1
        assert installed_page["items"][0]["id"] == "test--api-automation"
        # 分类 = SkillHub 命名空间 slug + 中文名
        assert installed_skill["category"] == "test"
        assert installed_skill["categoryLabel"] == "测试与自动化"
        assert installed_page["items"][0]["category"] == "test"
        assert installed_page["categories"] == [
            {"id": "all", "label": "全部", "count": 1},
            {"id": "test", "label": "测试与自动化", "count": 1},
        ]
        # 市场列表同样按命名空间分类，并带 categories 汇总
        store_page = client.get("/api/v1/ai/skills/store").json()
        assert store_page["total"] == 1
        assert store_page["items"][0]["category"] == "test"
        assert store_page["items"][0]["categoryLabel"] == "测试与自动化"
        assert store_page["categories"] == [
            {"id": "all", "label": "全部", "count": 1},
            {"id": "test", "label": "测试与自动化", "count": 1},
        ]

        # 3.1 SkillHub 接入配置：未配置时回显默认地址；保存后立即生效且令牌只回显掩码
        r_hub = client.get("/api/v1/ai/skills/store/settings")
        assert r_hub.status_code == 200
        assert r_hub.json() == {
            "baseUrl": "https://skillhub.mgdaas.com",
            "hasToken": False,
            "maskedToken": "",
            "source": "none",
            "updatedAt": None,
        }

        r_hub_save = client.put(
            "/api/v1/ai/skills/store/settings",
            json={"baseUrl": "https://hub.example", "token": "sk_test_token_abcd"},
        )
        assert r_hub_save.status_code == 200
        hub_saved = r_hub_save.json()
        assert hub_saved["baseUrl"] == "https://hub.example"
        assert hub_saved["hasToken"] is True
        assert hub_saved["maskedToken"] == "sk_••••••abcd"
        assert "sk_test_token_abcd" not in str(hub_saved)
        assert hub_saved["source"] == "settings"
        # 保存后立刻生效：同一实例的下一次读取就能看到（不重建服务）
        assert client.get("/api/v1/ai/skills/store/settings").json()["hasToken"] is True

        r_hub_test = client.post("/api/v1/ai/skills/store/settings/test", json={})
        assert r_hub_test.status_code == 200
        assert r_hub_test.json()["ok"] is True
        assert r_hub_test.json()["displayName"] == "test-user"
        assert r_hub_test.json()["skills"] == 1

        # 4. Tool approval rules: 基座零演示数据，初始规则为空，支持按工具覆盖并传空撤销
        r_rules = client.get("/api/v1/ai/tool-approval-rules")
        assert r_rules.status_code == 200
        rules_data = r_rules.json()
        assert rules_data["rules"] == []
        assert rules_data["lastCalledMap"] == {}

        r_upd_rules = client.put(
            "/api/v1/ai/tool-approval-rules",
            json={
                "defaultPolicy": "全部需审批",
                "rules": [{"tool": "ops:deploy_service", "policy": "需审批"}],
            },
        )
        assert r_upd_rules.status_code == 200
        assert r_upd_rules.json()["defaultPolicy"] == "全部需审批"
        deploy_rule = next(
            r for r in r_upd_rules.json()["rules"] if r["tool"] == "ops:deploy_service"
        )
        assert deploy_rule["policy"] == "需审批"

        # 传空 policy 撤销显式覆盖，恢复沿用全局 defaultPolicy
        r_clear = client.put(
            "/api/v1/ai/tool-approval-rules",
            json={"rules": [{"tool": "ops:deploy_service", "policy": ""}]},
        )
        assert r_clear.status_code == 200
        assert r_clear.json()["rules"] == []


def test_platform_mcp_remote_client_roundtrip() -> None:
    """用真实 RemoteMcpClient（Streamable HTTP）接入本机 /mcp 端点完成发现与工具调用。"""
    import json

    import httpx
    from pydantic import BaseModel
    from wharttest_ai import PLATFORM_TOOL_REGISTRY, define_tool, register_platform_tool
    from wharttest_services.mcp_client import RemoteMcpClient

    class EchoInput(BaseModel):
        text: str
        count: int = 1

    rt = PlatformRuntime()
    app = create_app(rt)

    try:
        register_platform_tool(
            define_tool(
                domain="platform_demo",
                action="echo",
                description="回显输入文本",
                input_model=EchoInput,
                handler=lambda payload: {"echo": payload.text * payload.count},
                approval="never",
                mode="读",
            )
        )

        with AsgiTestClient(app) as client:
            plat = client.get(
                "/api/v1/ai/mcp/platform",
                headers={"host": "127.0.0.1:8080", "x-forwarded-proto": "http"},
            ).json()
            assert "token" not in plat
            # WHTEST-1301：未生成个人令牌时 hasToken 为 False；旧共享令牌不再展示。
            assert plat["hasToken"] is False
            assert plat["legacySharedTokenActive"] is True
            assert plat["endpoint"] == "http://127.0.0.1:8080/mcp"
            assert plat["clientConfig"]["mcpServers"]["wharttest"]["url"] == "http://127.0.0.1:8080/mcp"

            regen = client.post("/api/v1/ai/mcp/platform/regenerate-token")
            assert regen.status_code == 200
            raw_token = regen.json()["rawToken"]
            plat_after_regen = client.get(
                "/api/v1/ai/mcp/platform",
                headers={"host": "127.0.0.1:8080", "x-forwarded-proto": "http"},
            ).json()
            assert plat_after_regen["hasToken"] is True
            assert plat_after_regen["maskedToken"] == regen.json()["maskedToken"]
            assert raw_token not in json.dumps(plat_after_regen, ensure_ascii=False)

            test_res = client.post("/api/v1/ai/mcp/platform/test").json()
            assert test_res["ok"] is True
            assert test_res["measured"] is True
            assert test_res["latencyMs"] >= 1
            assert "wharttest__platform_demo_echo" in test_res["exposedTools"]

            # 自带传输的注入替身：签名不声明 transport，按既有契约视为自带传输、只构造一次（WHTEST-1206）。
            def _asgi_bridge_client(
                *, timeout: Any = None, follow_redirects: bool = False
            ) -> httpx.Client:
                def _handler(req: httpx.Request) -> httpx.Response:
                    body = json.loads(req.content.decode("utf-8")) if req.content else None
                    res = client.request(
                        req.method,
                        str(req.url),
                        json=body,
                        headers=dict(req.headers),
                    )
                    return httpx.Response(res.status_code, headers=res.headers, content=res.body)

                return httpx.Client(
                    transport=httpx.MockTransport(_handler),
                    timeout=timeout,
                    follow_redirects=follow_redirects,
                )

            mcp_client = RemoteMcpClient(
                url="http://127.0.0.1:8080/mcp",
                transport="HTTP",
                auth_token=raw_token,
                http_client_factory=_asgi_bridge_client,
            )
            discovered = mcp_client.discover_tools()
            assert discovered["serverInfo"]["name"] == "wharttest-platform-mcp"
            discovered_names = {t["name"] for t in discovered["tools"]}
            assert "wharttest__platform_demo_echo" in discovered_names
            expected_base = _expected_platform_mcp_tool_names(rt)
            assert expected_base <= discovered_names
            # UI 自动化插件启用时全部暴露；停用/未安装时按 59b60c52 隐藏。
            ui_tools = {
                "wharttest__ui_case_generate",
                "wharttest__ui_case_edit",
                "wharttest__ui_run_report",
                "wharttest__ui_run_start",
                "wharttest__ui_run_cancel",
                "wharttest__ui_goal_run",
                "wharttest__ui_suite_save",
                "wharttest__ui_case_duplicate",
            }
            if "wharttest__ui_case_generate" in expected_base:
                assert ui_tools <= discovered_names
            else:
                assert not (ui_tools & discovered_names)

            call_res = mcp_client.call_tool("wharttest__platform_demo_echo", {"text": "hi", "count": 2})
            assert call_res["ok"] is True
            assert call_res["isError"] is False
            assert '"echo": "hihi"' in call_res["output"]

            # 工具调用会记入 tool-approval-rules.lastCalledMap
            rules_now = client.get("/api/v1/ai/tool-approval-rules").json()
            assert rules_now["lastCalledMap"].get("wharttest__platform_demo_echo", "").startswith("今天 ")
    finally:
        PLATFORM_TOOL_REGISTRY.clear()


@pytest.mark.asyncio
async def test_platform_mcp_streamable_http_server_end_to_end() -> None:
    """平台 MCP Server 协议边界：鉴权、方法检查、工具开关、审批拦截、启停与限流。"""
    from httpx import ASGITransport, AsyncClient
    from pydantic import BaseModel
    from wharttest_ai import PLATFORM_TOOL_REGISTRY, define_tool, register_platform_tool

    class EchoInput(BaseModel):
        text: str
        count: int = 1

    rt = PlatformRuntime()
    app = create_app(rt)

    try:
        register_platform_tool(
            define_tool(
                domain="platform_demo",
                action="echo",
                description="回显输入文本",
                input_model=EchoInput,
                handler=lambda payload: {"echo": payload.text * payload.count},
                approval="never",
                mode="读",
            )
        )

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as aclient:
            regen = await aclient.post("/api/v1/ai/mcp/platform/regenerate-token")
            assert regen.status_code == 200
            raw_token = regen.json()["rawToken"]

            # 1. 无/错令牌 -> 401 + WWW-Authenticate
            no_auth = await aclient.post(
                "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            )
            assert no_auth.status_code == 401
            assert "Bearer" in (no_auth.headers.get("www-authenticate") or "")

            bad_auth = await aclient.post(
                "/api/v1/mcp",
                headers={"Authorization": "Bearer wht_live_wrong"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            assert bad_auth.status_code == 401

            # GET -> 405, DELETE -> 204, notification -> 202
            get_res = await aclient.get("/mcp", headers={"Authorization": f"Bearer {raw_token}"})
            assert get_res.status_code == 405
            del_res = await aclient.delete("/mcp", headers={"Authorization": f"Bearer {raw_token}"})
            assert del_res.status_code == 204
            notif_res = await aclient.post(
                "/mcp",
                headers={"Authorization": f"Bearer {raw_token}"},
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            )
            assert notif_res.status_code == 202

            # 2. 工具审批设为「禁止」后，tools/call 返回 isError=True 且拒绝执行
            await aclient.put(
                "/api/v1/ai/tool-approval-rules",
                json={"rules": [{"tool": "wharttest__platform_demo_echo", "policy": "禁止"}]},
            )
            denied_call = await aclient.post(
                "/mcp",
                headers={"Authorization": f"Bearer {raw_token}"},
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "wharttest__platform_demo_echo", "arguments": {"text": "x"}},
                },
            )
            assert denied_call.status_code == 200
            assert denied_call.json()["result"]["isError"] is True
            assert "禁止" in denied_call.json()["result"]["content"][0]["text"]

            # 3. 关闭工具暴露开关后，toggle / tools/list 均按停用插件过滤保持一致，tools/call 返回 JSON-RPC -32602
            expected_after_off = _expected_platform_mcp_tool_names(rt)
            off = await aclient.post(
                "/api/v1/ai/mcp/platform/tools/wharttest__platform_demo_echo/toggle",
                json={"enabled": False},
            )
            assert off.status_code == 200
            assert off.json()["exposedCount"] == len(expected_after_off)

            listed = await aclient.post(
                "/mcp",
                headers={"Authorization": f"Bearer {raw_token}"},
                json={"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
            )
            assert listed.status_code == 200
            assert {t["name"] for t in listed.json()["result"]["tools"]} == expected_after_off

            hidden_call = await aclient.post(
                "/mcp",
                headers={"Authorization": f"Bearer {raw_token}"},
                json={
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "wharttest__platform_demo_echo", "arguments": {"text": "x"}},
                },
            )
            assert hidden_call.status_code == 200
            assert hidden_call.json()["error"]["code"] == -32602

            # 4. 停用平台 MCP Server -> /mcp 返回 503，/test 返回 ok=False
            disabled = await aclient.post(
                "/api/v1/ai/mcp/platform/toggle", json={"enabled": False}
            )
            assert disabled.status_code == 200
            assert disabled.json()["enabled"] is False
            assert (await aclient.post("/api/v1/ai/mcp/platform/test")).json()["ok"] is False

            srv_off = await aclient.post(
                "/mcp",
                headers={"Authorization": f"Bearer {raw_token}"},
                json={"jsonrpc": "2.0", "id": 5, "method": "ping"},
            )
            assert srv_off.status_code == 503

            # 5. 重新启用并确认已认证请求不再受全局配额限流
            await aclient.post("/api/v1/ai/mcp/platform/toggle", json={"enabled": True})
            rt.core.ai_gateway._platform_mcp["rateLimitPerMin"] = 2
            ai_gateway_module._PLATFORM_MCP_RATE_WINDOWS.clear()
            for idx in range(3):
                ok_ping = await aclient.post(
                    "/mcp",
                    headers={"Authorization": f"Bearer {raw_token}"},
                    json={"jsonrpc": "2.0", "id": 10 + idx, "method": "ping"},
                )
                assert ok_ping.status_code == 200
    finally:
        PLATFORM_TOOL_REGISTRY.clear()


# ---- 「测试工具调用」探针（带 1 个 dummy tool 的最小请求，验证网关 tools 支持）----------------


def test_model_tools_probe_sends_dummy_tool_and_returns_upstream_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """带工具探针：请求体只带 1 个固定 dummy tool；400 时把上游响应体原样带回。"""
    from wharttest_services.ai_gateway import CoreAiGatewayService

    seen: list[dict[str, Any]] = []

    def _fake_request(
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> tuple[int, str]:
        seen.append(dict(json_body or {}))
        return 400, '{"message": "API 调用参数有误，请检查文档。", "type": "invalid_request_error"}'

    monkeypatch.setattr(ai_gateway_module, "_http_request", _fake_request)
    svc = CoreAiGatewayService()
    result = svc.test_model_connection(
        {
            "name": "aigw-glm",
            "modelId": "glm-5.3-flash",
            "baseUrl": "http://aigw.example.com/v1",
            "apiKey": "sk-gw",
        },
        with_tools=True,
    )

    assert result["ok"] is False
    assert "HTTP 400" in result["message"]
    assert "API 调用参数有误" in result["message"]
    assert len(seen) == 1
    tools = seen[0].get("tools")
    assert isinstance(tools, list) and len(tools) == 1
    assert tools[0]["function"]["name"] == "wharttest_probe_get_time"
    assert seen[0]["messages"] == [{"role": "user", "content": "hi"}]
    assert seen[0]["stream"] is False


def test_model_tools_probe_success_reports_gateway_tools_support(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """带工具探针成功：明确告知网关支持 tools 参数。"""
    from wharttest_services.ai_gateway import CoreAiGatewayService

    def _fake_request(method: str, url: str, **kwargs: object) -> tuple[int, str]:
        return 200, '{"choices":[{"message":{"role":"assistant","content":"ok"}}]}'

    monkeypatch.setattr(ai_gateway_module, "_http_request", _fake_request)
    svc = CoreAiGatewayService()
    result = svc.test_model_connection(
        {
            "name": "aigw-glm",
            "modelId": "glm-5.3-flash",
            "baseUrl": "http://aigw.example.com/v1",
            "apiKey": "sk-gw",
        },
        with_tools=True,
    )

    assert result["ok"] is True
    assert "网关支持 tools" in result["message"]


def test_model_plain_probe_does_not_send_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    """回归保护：普通连通性测试（with_tools=False）不带 tools，行为与旧版一致。"""
    from wharttest_services.ai_gateway import CoreAiGatewayService

    seen: list[dict[str, Any]] = []

    def _fake_request(
        method: str,
        url: str,
        *,
        json_body: dict[str, Any] | None = None,
        **kwargs: object,
    ) -> tuple[int, str]:
        seen.append(dict(json_body or {}))
        return 200, '{"choices":[{"message":{"content":"hi"}}]}'

    monkeypatch.setattr(ai_gateway_module, "_http_request", _fake_request)
    svc = CoreAiGatewayService()
    result = svc.test_model_connection(
        {
            "name": "plain",
            "modelId": "glm-5.3-flash",
            "baseUrl": "http://aigw.example.com/v1",
            "apiKey": "sk-gw",
        }
    )

    assert result["ok"] is True
    assert "tools" not in seen[0]
