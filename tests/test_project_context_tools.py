"""WHTEST-2425：平台 MCP 项目上下文导航工具（wharttest__projects_list / switch）。

外部 MCP 客户端的每次 tools/call 都是无状态请求，不传 projectId 的领域工具全部落在
「当前用户的服务端当前项目指针」上；此前该指针只能进 Web UI 切换，外部客户端既看不到
可访问哪些项目、也无法切换工作区。回归面：

1. 工具行为：list 按 effective 当前项目标 isCurrent、keyword 过滤、含归档与描述截断；
   switch 成功落指针、不可见（404 语义）/ 空参 / 已归档的可读失败；
2. 注册切片：("builtin_core", "") 与领域工具重建切片 ("builtin", "") 互不影响，
   owner 恒空串（内置口径，绝不按插件归属处理）；
3. 外部通道审批：默认「写操作需审批」下 switch 照常执行（导航工具豁免 WHTEST-1309 的
   默认写门禁），显式「需审批 / 禁止」规则与「全部需审批」默认策略仍 fail-closed，
   且普通写工具的默认拦截不受豁免影响；
4. mcp:read 授权范围：switch（写）不出现在 tools/list，调用被范围门禁拦截；
5. 聊天装配：project_tool_scopes 存在时不挂载这批工具（项目级会话已有
   wharttest__list_accessible_projects，且会话钉住项目优先于服务端指针）；
6. 端到端：/mcp 通道 switch 绑定独立的 MCP 会话工作区（core_mcp_session_projects），
   与 Web UI 的 GET /api/v1/projects/me/current 彻底解耦、互不覆盖，支持多会话隔离与
   DELETE /mcp 释放；
7. 领域工具显式 projectId（多项目口径）：37 个输入模型统一带可选 projectId
   （省略 = 当前工作区，显式 = 目标项目，404 语义不泄露存在性），版本默认跟随目标项目。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any

import pytest
from pydantic import BaseModel
from wharttest_ai import (
    PLATFORM_TOOL_REGISTRY,
    PROJECTS_LIST_TOOL_NAME,
    PROJECTS_SWITCH_TOOL_NAME,
    build_agent_toolkit,
    ensure_project_context_tools_registered,
    normalize_chat_tool_scopes,
    platform_tool_bus,
    unregister_project_context_tools,
)
from wharttest_ai.api_testing_tools import build_api_testing_tools
from wharttest_ai.domain_plugin_common import DomainDeps
from wharttest_ai.project_tool_scope import is_plugin_owned_tool
from wharttest_ai.requirement_tools import REQUIREMENT_VIEW_TOOL_NAME, build_requirement_tools
from wharttest_ai.test_case_tools import TEST_CASE_LIST_TOOL_NAME, build_test_case_tools
from wharttest_ai.tools import (
    define_tool,
    get_platform_tool,
    get_platform_tool_owner,
    platform_tool_owner_scope,
    register_platform_tool,
)
from wharttest_ai.ui_automation_tools import build_ui_automation_tools
from wharttest_ai.ui_browser_tools import build_ui_browser_tools
from wharttest_contracts import ServiceError
from wharttest_server.app import create_app
from wharttest_server.asgi_client import AsgiTestClient
from wharttest_server.runtime import PlatformRuntime
from wharttest_services.ai_gateway.platform_mcp_approvals import AiGatewayPlatformMcpApprovalsMixin

_PLAIN_WRITE_OWNER = "test-context-plain-write"


@dataclass
class _Proj:
    id: str
    name: str
    description: str = ""
    status: str = "active"


def _register_stub_providers(
    *,
    projects: list[_Proj] | None = None,
    effective: str = "",
    switched: list[str] | None = None,
    switch_error: ServiceError | None = None,
) -> None:
    def _switch(pid: str) -> _Proj:
        if switch_error is not None:
            raise switch_error
        if switched is not None:
            switched.append(pid)
        return _Proj(id=pid, name=f"项目 {pid}")

    ensure_project_context_tools_registered(
        list_projects=lambda: list(projects or []),
        effective_project_id=lambda: effective,
        switch_project=_switch,
    )


@pytest.fixture(autouse=True)
def _clean_registry() -> Any:
    yield
    unregister_project_context_tools()
    PLATFORM_TOOL_REGISTRY.remove_all_for_owner("direct", _PLAIN_WRITE_OWNER)


# ---------------------------------------------------------------------------
# 1. 工具行为
# ---------------------------------------------------------------------------
def test_list_marks_effective_current_and_filters_keyword() -> None:
    _register_stub_providers(
        projects=[
            _Proj(id="p-a", name="任务管理平台", description="A " + "长" * 300),
            _Proj(id="p-b", name="归档项目", status="archived"),
            _Proj(id="p-c", name="接口中台", description="c"),
        ],
        effective="p-a",
    )
    tool = get_platform_tool(PROJECTS_LIST_TOOL_NAME)
    assert tool is not None
    result = tool.handler(tool.input_model())
    assert result["ok"] is True
    assert result["total"] == 3
    assert result["currentProjectId"] == "p-a"
    assert result["currentProjectName"] == "任务管理平台"
    by_id = {r["projectId"]: r for r in result["projects"]}
    assert by_id["p-a"]["isCurrent"] is True
    assert by_id["p-b"]["isCurrent"] is False
    assert by_id["p-b"]["status"] == "archived"
    assert len(by_id["p-a"]["description"]) == 201  # 200 字 + 省略号
    assert [r["projectId"] for r in result["projects"]] == ["p-a", "p-b", "p-c"]

    filtered = tool.handler(tool.input_model(keyword="接口"))
    assert filtered["total"] == 1
    assert filtered["projects"][0]["projectId"] == "p-c"

    no_match = tool.handler(tool.input_model(keyword="不存在"))
    assert no_match["ok"] is True
    assert no_match["total"] == 0


def test_switch_success_and_readable_failures() -> None:
    switched: list[str] = []
    _register_stub_providers(
        projects=[_Proj(id="p-a", name="项目 A")],
        effective="p-a",
        switched=switched,
    )
    tool = get_platform_tool(PROJECTS_SWITCH_TOOL_NAME)
    ok = tool.handler(tool.input_model(projectId="p-a"))
    assert ok["ok"] is True
    assert ok["currentProjectId"] == "p-a"
    assert switched == ["p-a"]

    # 不可见 / 不存在：404 语义 + 静态文案，不泄露存在性。
    _register_stub_providers(
        switch_error=ServiceError("project_not_found", "Project ghost not found", http_status=404)
    )
    tool = get_platform_tool(PROJECTS_SWITCH_TOOL_NAME)
    not_found = tool.handler(tool.input_model(projectId="ghost"))
    assert not_found == {
        "ok": False,
        "code": "project_not_found",
        "message": "项目不存在或当前账号无权访问，已拒绝切换。",
    }

    # 已归档：服务端静态文案原样透出。
    _register_stub_providers(
        switch_error=ServiceError(
            "project_archived", "已归档项目不可直接设为当前工作区，请先恢复项目", http_status=400
        )
    )
    tool = get_platform_tool(PROJECTS_SWITCH_TOOL_NAME)
    archived = tool.handler(tool.input_model(projectId="p-b"))
    assert archived["ok"] is False
    assert archived["code"] == "project_archived"
    assert "已归档" in archived["message"]

    # 空参：模型侧可读提示，指向 list 工具。
    tool = get_platform_tool(PROJECTS_SWITCH_TOOL_NAME)
    missing = tool.handler(tool.input_model(projectId="  "))
    assert missing["ok"] is False
    assert missing["code"] == "invalid_input"
    assert "wharttest__projects_list" in missing["message"]


# ---------------------------------------------------------------------------
# 2. 注册切片隔离与内置归属口径
# ---------------------------------------------------------------------------
def test_registration_slice_survives_domain_rebuild_and_owner_is_builtin() -> None:
    _register_stub_providers(projects=[_Proj(id="p-a", name="项目 A")], effective="p-a")
    # 领域工具重建（ensure_domain_plugin_tools_registered）清的是 ("builtin", "") 切片：
    # 同进程里先前测试可能遗留了该切片的领域工具，会被这次清理移走，但本项目上下文工具
    # 在 ("builtin_core", "") 切片，不受影响。
    PLATFORM_TOOL_REGISTRY.remove_all_for_owner("builtin", "")
    assert get_platform_tool(PROJECTS_LIST_TOOL_NAME) is not None
    assert get_platform_tool(PROJECTS_SWITCH_TOOL_NAME) is not None

    # owner 恒空串：is_plugin_owned_tool 按内置口径处理，绝不查插件注册表。
    assert get_platform_tool_owner(PROJECTS_LIST_TOOL_NAME) == ""
    assert get_platform_tool_owner(PROJECTS_SWITCH_TOOL_NAME) == ""
    assert not is_plugin_owned_tool(PROJECTS_LIST_TOOL_NAME)
    assert not is_plugin_owned_tool(PROJECTS_SWITCH_TOOL_NAME)

    # 幂等重建：重复 ensure 覆盖为最新 providers，不产生重复条目。
    switched: list[str] = []
    _register_stub_providers(projects=[], effective="", switched=switched)
    entries = [e["name"] for e in PLATFORM_TOOL_REGISTRY.as_entries()]
    assert entries.count(PROJECTS_LIST_TOOL_NAME) == 1
    assert entries.count(PROJECTS_SWITCH_TOOL_NAME) == 1


# ---------------------------------------------------------------------------
# 3. 外部通道审批门禁与授权范围
# ---------------------------------------------------------------------------
class _PlainWriteInput(BaseModel):
    value: str = "x"


class _ContextNavGateway(AiGatewayPlatformMcpApprovalsMixin):
    """最小网关桩：只带审批策略与曝光开关，工具读全局注册表。"""

    def __init__(self, approval_config: dict[str, Any] | None = None) -> None:
        self._platform_tool_exposure: dict[str, bool] = {}
        self._tool_approval_config: dict[str, Any] = approval_config or {}
        self.recorded: list[list[str]] = []

    def record_tool_rule_call(self, tool_names: list[str] | tuple[str, ...]) -> None:
        self.recorded.append(list(tool_names))


def _register_plain_write_tool() -> str:
    with platform_tool_owner_scope(_PLAIN_WRITE_OWNER):
        register_platform_tool(
            define_tool(
                domain="navdemo",
                action="write_info",
                description="普通写工具（对照：默认写门禁不受导航豁免影响）",
                input_model=_PlainWriteInput,
                handler=lambda payload: {"written": payload.value},
                approval="never",
                mode="写",
            )
        )
    return "wharttest__navdemo_write_info"


def test_external_channel_nav_write_gate_and_scope_isolation() -> None:
    switched: list[str] = []
    _register_stub_providers(projects=[], effective="", switched=switched)
    plain_write = _register_plain_write_tool()
    gateway = _ContextNavGateway({"defaultPolicy": "写操作需审批", "rules": []})

    # 默认「写操作需审批」：普通写工具 fail-closed 拒绝（WHTEST-1309 口径不变）。
    plain_result = asyncio.run(gateway._execute_platform_mcp_tool_call(plain_write, {"value": "v"}))
    assert plain_result["isError"] is True
    assert "写操作" in plain_result["content"][0]["text"]

    # 导航工具（wharttest__projects_switch）豁免默认写门禁：照常执行。
    nav_result = asyncio.run(
        gateway._execute_platform_mcp_tool_call(PROJECTS_SWITCH_TOOL_NAME, {"projectId": "p-2"})
    )
    assert nav_result["isError"] is False
    assert "p-2" in nav_result["content"][0]["text"]
    assert switched == ["p-2"]

    # 工具行显式「需审批 / 禁止」仍 fail-closed（管理员的显式选择优先生效）。
    gateway._tool_approval_config = {
        "defaultPolicy": "写操作需审批",
        "rules": [{"tool": PROJECTS_SWITCH_TOOL_NAME, "policy": "需审批"}],
    }
    ask_result = asyncio.run(
        gateway._execute_platform_mcp_tool_call(PROJECTS_SWITCH_TOOL_NAME, {"projectId": "p-3"})
    )
    assert ask_result["isError"] is True
    assert "需要人工审批" in ask_result["content"][0]["text"]
    assert switched == ["p-2"]

    gateway._tool_approval_config = {
        "defaultPolicy": "写操作需审批",
        "rules": [{"tool": PROJECTS_SWITCH_TOOL_NAME, "policy": "禁止"}],
    }
    deny_result = asyncio.run(
        gateway._execute_platform_mcp_tool_call(PROJECTS_SWITCH_TOOL_NAME, {"projectId": "p-3"})
    )
    assert deny_result["isError"] is True
    assert "禁止" in deny_result["content"][0]["text"]
    assert switched == ["p-2"]

    # 「全部需审批」是管理员对全部工具的显式选择：导航工具同样被拦。
    gateway._tool_approval_config = {"defaultPolicy": "全部需审批", "rules": []}
    ask_all = asyncio.run(
        gateway._execute_platform_mcp_tool_call(PROJECTS_SWITCH_TOOL_NAME, {"projectId": "p-4"})
    )
    assert ask_all["isError"] is True
    assert switched == ["p-2"]

    # mcp:read 授权范围：tools/list 只含只读工具（switch 是写，被剔除），调用被范围门禁拦截。
    listed = gateway._build_platform_mcp_protocol_result("tools/list", scope="mcp:read")
    read_names = {t["name"] for t in listed["tools"]}
    assert PROJECTS_LIST_TOOL_NAME in read_names
    assert PROJECTS_SWITCH_TOOL_NAME not in read_names
    with pytest.raises(PermissionError):
        asyncio.run(
            gateway._execute_platform_mcp_tool_call(
                PROJECTS_SWITCH_TOOL_NAME, {"projectId": "p-5"}, scope="mcp:read"
            )
        )
    assert switched == ["p-2"]

    # mcp:tools（完整授权）下 tools/list 同时含两个工具。
    full_listed = gateway._build_platform_mcp_protocol_result("tools/list", scope="mcp:tools")
    assert {PROJECTS_LIST_TOOL_NAME, PROJECTS_SWITCH_TOOL_NAME} <= {
        t["name"] for t in full_listed["tools"]
    }


# ---------------------------------------------------------------------------
# 4. 聊天装配排除
# ---------------------------------------------------------------------------
def test_chat_assembly_excludes_project_context_tools() -> None:
    _register_stub_providers(projects=[_Proj(id="p-1", name="P1")], effective="p-1")
    scopes = normalize_chat_tool_scopes(
        {
            "tenantId": "t-1",
            "userId": "u-1",
            "userDisplayName": "tester",
            "currentProjectId": "p-1",
            "currentProjectName": "P1",
            "projects": [
                {"id": "p-1", "name": "P1", "description": "", "status": "active", "policy": {}}
            ],
        }
    )
    assert scopes is not None
    meta_scoped: dict[str, Any] = {}
    build_agent_toolkit(
        tool_bus=platform_tool_bus(),
        ai_gateway=None,
        project_tool_scopes=scopes,
        shared_tool_meta=meta_scoped,
    )
    assert PROJECTS_LIST_TOOL_NAME not in meta_scoped
    assert PROJECTS_SWITCH_TOOL_NAME not in meta_scoped
    # 项目级会话的信息更全的发现工具仍在。
    assert "wharttest__list_accessible_projects" in meta_scoped

    # 无作用域运行时（平台 MCP 通道之外的兜底装配）照常挂载。
    meta_plain: dict[str, Any] = {}
    build_agent_toolkit(
        tool_bus=platform_tool_bus(),
        ai_gateway=None,
        project_tool_scopes=None,
        shared_tool_meta=meta_plain,
    )
    assert PROJECTS_LIST_TOOL_NAME in meta_plain
    assert PROJECTS_SWITCH_TOOL_NAME in meta_plain


# ---------------------------------------------------------------------------
# 5. 端到端：/mcp 会话工作区与 Web UI current_project_id 彻底解耦
# ---------------------------------------------------------------------------
def test_platform_mcp_switch_decoupled_from_web_current_project() -> None:
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        proj_a = client.post(
            "/api/v1/projects",
            json={"name": "导航项目 A", "key": "nav-a", "description": "first"},
        ).json()["id"]
        proj_c = client.post(
            "/api/v1/projects",
            json={"name": "导航项目 C", "key": "nav-c", "description": "third"},
        ).json()["id"]
        regen = client.post("/api/v1/ai/mcp/platform/regenerate-token")
        assert regen.status_code == 200
        token = regen.json()["rawToken"]
        base_headers = {"Authorization": f"Bearer {token}"}

        def call_tool(
            name: str,
            arguments: dict[str, Any],
            *,
            session_id: str | None = None,
        ) -> tuple[dict[str, Any], dict[str, str]]:
            headers = dict(base_headers)
            if session_id:
                headers["Mcp-Session-Id"] = session_id
            resp = client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 42,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                },
            )
            assert resp.status_code == 200, resp.text
            return resp.json(), dict(resp.headers)

        def call_text(resp: dict[str, Any]) -> dict[str, Any]:
            return json.loads(resp["result"]["content"][0]["text"])

        # tools/list 含两个项目上下文工具（默认曝光）。
        listed = client.post(
            "/mcp",
            headers=base_headers,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        names = {t["name"] for t in listed.json()["result"]["tools"]}
        assert {PROJECTS_LIST_TOOL_NAME, PROJECTS_SWITCH_TOOL_NAME} <= names

        # 经 Web 路由把 Web UI 当前项目设为 A。
        select_resp = client.post(f"/api/v1/projects/{proj_a}/select")
        assert select_resp.status_code == 200
        assert client.get("/api/v1/projects/me/current").json()["projectId"] == proj_a

        # 未绑定前的 MCP 会话（sess-1）仍回落 Web UI 的 A，作为兼容默认值。
        payload = call_text(call_tool(PROJECTS_LIST_TOOL_NAME, {}, session_id="sess-1")[0])
        assert payload["ok"] is True
        assert payload["currentProjectId"] == proj_a
        assert next(r for r in payload["projects"] if r["projectId"] == proj_a)["isCurrent"] is True
        assert any(r["projectId"] == proj_c for r in payload["projects"])

        # sess-1 切换到 C：只改 MCP 会话绑定，Web UI 的当前项目指针保持在 A 不动！
        switch_payload = call_text(
            call_tool(PROJECTS_SWITCH_TOOL_NAME, {"projectId": proj_c}, session_id="sess-1")[0]
        )
        assert switch_payload["ok"] is True
        assert switch_payload["currentProjectId"] == proj_c
        assert client.get("/api/v1/projects/me/current").json()["projectId"] == proj_a

        # Web UI 再次 select(A)（模拟切回浏览器标签页触发 recheck -> align）：
        # sess-1 绑定必须仍稳在 C，绝不被拉回 A！
        assert client.post(f"/api/v1/projects/{proj_a}/select").status_code == 200
        relisted = call_text(call_tool(PROJECTS_LIST_TOOL_NAME, {}, session_id="sess-1")[0])
        assert relisted["currentProjectId"] == proj_c
        assert next(r for r in relisted["projects"] if r["projectId"] == proj_c)["isCurrent"] is True

        # 另一个 MCP 会话（sess-2）独立隔离：未绑定时看 A，切换到 A 后不影响 sess-1 的 C。
        sess2_list = call_text(call_tool(PROJECTS_LIST_TOOL_NAME, {}, session_id="sess-2")[0])
        assert sess2_list["currentProjectId"] == proj_a
        call_tool(PROJECTS_SWITCH_TOOL_NAME, {"projectId": proj_a}, session_id="sess-2")
        assert (
            call_text(call_tool(PROJECTS_LIST_TOOL_NAME, {}, session_id="sess-1")[0])[
                "currentProjectId"
            ]
            == proj_c
        )

        # 不带 Mcp-Session-Id 的请求也独立于 Web UI 和命名会话：切换到 C 后回传的头同样可命中。
        no_hdr_resp, no_hdr_out = call_tool(PROJECTS_SWITCH_TOOL_NAME, {"projectId": proj_c})
        assert call_text(no_hdr_resp)["currentProjectId"] == proj_c
        assert client.get("/api/v1/projects/me/current").json()["projectId"] == proj_a
        assert call_text(call_tool(PROJECTS_LIST_TOOL_NAME, {})[0])["currentProjectId"] == proj_c
        gen_sid = no_hdr_out.get("mcp-session-id") or no_hdr_out.get("Mcp-Session-Id")
        if gen_sid:
            assert (
                call_text(call_tool(PROJECTS_LIST_TOOL_NAME, {}, session_id=gen_sid)[0])[
                    "currentProjectId"
                ]
                == proj_c
            )

        # DELETE /mcp 携带 Mcp-Session-Id 释放绑定：sess-1 回到未绑定回落 A。
        del_resp = client.delete(
            "/mcp",
            headers={**base_headers, "Mcp-Session-Id": "sess-1"},
        )
        assert del_resp.status_code == 204
        assert (
            call_text(call_tool(PROJECTS_LIST_TOOL_NAME, {}, session_id="sess-1")[0])[
                "currentProjectId"
            ]
            == proj_a
        )

        # 再次绑定 sess-1 到 C 后测试错误与审批门禁。
        call_tool(PROJECTS_SWITCH_TOOL_NAME, {"projectId": proj_c}, session_id="sess-1")

        # 不存在的项目：可读失败，不泄露存在性；sess-1 绑定与 Web UI 指针均不动。
        ghost = call_tool(PROJECTS_SWITCH_TOOL_NAME, {"projectId": "proj-ghost"}, session_id="sess-1")[0]
        ghost_payload = json.loads(ghost["result"]["content"][0]["text"])
        assert ghost_payload["ok"] is False
        assert ghost_payload["code"] == "project_not_found"
        assert "项目不存在或当前账号无权访问" in ghost_payload["message"]
        assert (
            call_text(call_tool(PROJECTS_LIST_TOOL_NAME, {}, session_id="sess-1")[0])[
                "currentProjectId"
            ]
            == proj_c
        )
        assert client.get("/api/v1/projects/me/current").json()["projectId"] == proj_a

        # 显式「需审批」规则：外部通道 fail-closed 拒绝，绑定不动。
        put_rules = client.put(
            "/api/v1/ai/tool-approval-rules",
            json={
                "defaultPolicy": "写操作需审批",
                "rules": [{"tool": PROJECTS_SWITCH_TOOL_NAME, "policy": "需审批"}],
            },
        )
        assert put_rules.status_code == 200
        blocked = call_tool(PROJECTS_SWITCH_TOOL_NAME, {"projectId": proj_a}, session_id="sess-1")[0]
        assert blocked["result"]["isError"] is True
        assert "需要人工审批" in blocked["result"]["content"][0]["text"]
        assert (
            call_text(call_tool(PROJECTS_LIST_TOOL_NAME, {}, session_id="sess-1")[0])[
                "currentProjectId"
            ]
            == proj_c
        )
        client.put(
            "/api/v1/ai/tool-approval-rules",
            json={"defaultPolicy": "写操作需审批", "rules": []},
        )


def test_platform_mcp_domain_call_uses_bound_session_project_over_web_ui() -> None:
    """领域工具省略 projectId 时优先命中 MCP 会话绑定项目；被删 / 撤权后 fail-closed 404 不漂移。"""
    rt = PlatformRuntime()
    app = create_app(rt)

    class _ProbeInput(BaseModel):
        pass

    probe_name = "wharttest__probe_ctx_resolve"
    with AsgiTestClient(app) as client:
        with platform_tool_owner_scope(_PLAIN_WRITE_OWNER):
            register_platform_tool(
                define_tool(
                    domain="probe_ctx",
                    action="resolve",
                    description="probe _resolve_domain_project_context",
                    input_model=_ProbeInput,
                    handler=lambda _p: {
                        "ok": True,
                        "projectId": rt._resolve_domain_project_context(None)[1],
                    },
                    approval="never",
                    mode="读",
                )
            )
        proj_web = client.post(
            "/api/v1/projects",
            json={"name": "Web项目", "key": "web-only", "description": "web"},
        ).json()["id"]
        proj_mcp = client.post(
            "/api/v1/projects",
            json={"name": "MCP项目", "key": "mcp-only", "description": "mcp"},
        ).json()["id"]
        regen = client.post("/api/v1/ai/mcp/platform/regenerate-token")
        assert regen.status_code == 200
        headers = {
            "Authorization": f"Bearer {regen.json()['rawToken']}",
            "Mcp-Session-Id": "sess-domain",
        }

        def call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            resp = client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                },
            )
            assert resp.status_code == 200, resp.text
            return resp.json()

        def call_json(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            return json.loads(call_tool(name, arguments)["result"]["content"][0]["text"])

        assert client.post(f"/api/v1/projects/{proj_web}/select").status_code == 200
        assert call_json(PROJECTS_SWITCH_TOOL_NAME, {"projectId": proj_mcp})["ok"] is True
        # Web 端再次把当前项目设为 proj_web，MCP 省略 projectId 调用仍解析为 proj_mcp。
        assert client.post(f"/api/v1/projects/{proj_web}/select").status_code == 200
        assert rt._resolve_domain_project_context(None)[1] == proj_web
        assert call_json(PROJECTS_LIST_TOOL_NAME, {})["currentProjectId"] == proj_mcp
        assert call_json(probe_name, {})["projectId"] == proj_mcp

        # 删除 MCP 绑定的项目后：list 不伪装回 proj_web，省略 projectId 的领域调用 fail-closed 404！
        assert client.delete(f"/api/v1/projects/{proj_mcp}").status_code == 200
        assert call_json(PROJECTS_LIST_TOOL_NAME, {})["currentProjectId"] is None
        deleted_resp = call_tool(probe_name, {})
        assert deleted_resp["result"]["isError"] is True
        assert "项目不存在或当前账号无权访问" in deleted_resp["result"]["content"][0]["text"]


# ---------------------------------------------------------------------------
# 6. 领域工具显式 projectId（WHTEST-2425 多项目口径）
# ---------------------------------------------------------------------------
def _probe_deps(
    requested_sink: list[str | None],
    *,
    resolve_error: ServiceError | None = None,
) -> DomainDeps:
    """最小 DomainDeps 桩：记录 resolver 收到的显式 projectId；插件派发统一返回 probe_stop。"""

    async def _invoke(
        plugin_id: str,
        action: str,
        payload: dict[str, Any],
        *,
        project_id: str,
        method: str = "POST",
    ) -> dict[str, Any]:
        _ = plugin_id, action, payload, method
        return {"ok": False, "code": "probe_stop", "message": "probe", "sinkProjectId": project_id}

    def _resolver(requested_project_id: str | None = None) -> tuple[str, str, str]:
        requested_sink.append(requested_project_id)
        if resolve_error is not None:
            raise resolve_error
        return ("t-1", "p-target", "目标项目")

    return DomainDeps(
        resolve_project_context=_resolver,  # type: ignore[arg-type]
        invoke_plugin_action=_invoke,
        one_shot_factory=None,  # type: ignore[arg-type]
    )


def test_all_domain_tool_inputs_expose_optional_project_id() -> None:
    """五个域 builder 的全部顶层输入模型统一继承可选 projectId（37 个，一个不少）。"""
    deps = _probe_deps([])
    built = [
        *build_ui_automation_tools(deps=deps),
        *build_ui_browser_tools(deps=deps),
        *build_requirement_tools(deps=deps),
        *build_test_case_tools(deps=deps),
        *build_api_testing_tools(deps=deps),
    ]
    assert len(built) == 37
    missing = [t.name for t in built if "projectId" not in t.input_model.model_fields]
    assert missing == []
    # 统一口径：可选 + 80 字上限（ProjectScopedToolInput 单一事实源）。
    # pydantic 把 str | None 的约束收进 anyOf 的 string 分支。
    schema = built[0].input_model.model_json_schema()["properties"]["projectId"]
    string_branches = [
        branch
        for branch in schema.get("anyOf", [])
        if isinstance(branch, dict) and branch.get("type") == "string"
    ]
    assert len(string_branches) == 1 and string_branches[0].get("maxLength") == 80


def test_domain_tool_threads_explicit_project_id_and_keeps_error_code() -> None:
    """穿线语义：省略归一 None（维持既有解析链）、显式 strip 后透传、404 语义不被兜底吞掉。"""
    sink: list[str | None] = []
    deps = _probe_deps(sink)
    tool = next(
        t for t in build_test_case_tools(deps=deps) if t.name == TEST_CASE_LIST_TOOL_NAME
    )
    # MCP 客户端可见的 input schema 带可选 projectId。
    assert "projectId" in tool.input_model.model_json_schema()["properties"]

    # 省略 → None：会话钉住 / 服务端指针的既有解析链不变。
    asyncio.run(tool.handler(tool.input_model()))
    assert sink[-1] is None

    # 显式（含首尾空白）→ strip 后透传给服务端解析器。
    result = asyncio.run(tool.handler(tool.input_model(projectId="  p-b  ")))
    assert sink[-1] == "p-b"
    # 桩派发返回 probe_stop：错误结构化透出（领域工具约定），不掩盖穿线是否发生。
    assert result["ok"] is False
    assert result["code"] == "probe_stop"

    # 解析器 ServiceError（不可见 / 不存在 / 会话无项目）→ DomainActionError 保留 code，
    # 走 handler 既有 DomainActionError 分支，而不是被 except Exception 兜成「请稍后重试」。
    err_deps = _probe_deps(
        [],
        resolve_error=ServiceError(
            "project_not_found", "项目不存在或当前账号无权访问，已拒绝执行。", http_status=404
        ),
    )
    err_tool = next(
        t for t in build_requirement_tools(deps=err_deps) if t.name == REQUIREMENT_VIEW_TOOL_NAME
    )
    err = asyncio.run(err_tool.handler(err_tool.input_model(projectId="ghost")))
    assert err["ok"] is False
    assert err["code"] == "project_not_found"
    assert "项目不存在或当前账号无权访问" in err["message"]


def test_platform_mcp_domain_tool_explicit_project_id() -> None:
    """端到端：/mcp 通道领域工具显式 projectId——schema 暴露、404 语义、显式与省略两种解析。"""
    from wharttest_ai.domain_plugin_common import (
        DomainActionError,
        ProjectScopedToolInput,
        payload_project_id,
        resolve_project_or_error,
    )

    rt = PlatformRuntime()
    app = create_app(rt)

    class _ScopedProbeInput(ProjectScopedToolInput):
        pass

    def _probe_handler(payload: _ScopedProbeInput) -> dict[str, Any]:
        try:
            _tid, pid, _name = resolve_project_or_error(
                DomainDeps(
                    resolve_project_context=rt._resolve_domain_project_context,  # type: ignore[arg-type]
                    invoke_plugin_action=None,  # type: ignore[arg-type]
                    one_shot_factory=None,  # type: ignore[arg-type]
                ),
                payload_project_id(payload),
            )
            return {"ok": True, "projectId": pid}
        except DomainActionError as exc:
            return {"ok": False, "code": exc.code, "message": exc.message}

    probe_tool_name = "wharttest__scoped_project_probe"

    with AsgiTestClient(app) as client:
        with platform_tool_owner_scope(_PLAIN_WRITE_OWNER):
            register_platform_tool(
                define_tool(
                    domain="scoped_project",
                    action="probe",
                    description="probe explicit projectId resolution",
                    input_model=_ScopedProbeInput,
                    handler=_probe_handler,
                    approval="never",
                    mode="读",
                )
            )
        proj_b = client.post(
            "/api/v1/projects",
            json={"name": "多项目B", "key": "multi-b", "description": "second"},
        ).json()["id"]
        regen = client.post("/api/v1/ai/mcp/platform/regenerate-token")
        assert regen.status_code == 200
        headers = {"Authorization": f"Bearer {regen.json()['rawToken']}"}

        def call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            resp = client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                },
            )
            assert resp.status_code == 200, resp.text
            return resp.json()

        # tools/list：带 ProjectScopedToolInput 的工具在 inputSchema 暴露可选 projectId；
        # 插件未启用时其领域静态工具按 59b60c52 隐藏。
        listed = client.post(
            "/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )
        tools = {t["name"]: t for t in listed.json()["result"]["tools"]}
        assert "projectId" in tools[probe_tool_name]["inputSchema"]["properties"]

        host_entries = getattr(getattr(rt, "host", None), "entries", ()) or ()
        active_plugins = {
            str(getattr(entry, "id", "") or "")
            for entry in host_entries
            if str(getattr(entry, "state", "") or "") == "active"
        }
        if not host_entries or "com.wharttest.test-cases" in active_plugins:
            assert "projectId" in tools[TEST_CASE_LIST_TOOL_NAME]["inputSchema"]["properties"]
        else:
            assert TEST_CASE_LIST_TOOL_NAME not in tools
        if not host_entries or "com.wharttest.requirements" in active_plugins:
            assert "projectId" in tools[REQUIREMENT_VIEW_TOOL_NAME]["inputSchema"]["properties"]
        else:
            assert REQUIREMENT_VIEW_TOOL_NAME not in tools

        # 不存在 / 不可见：结构化 404 语义（领域工具约定 isError=False），不泄露存在性。
        ghost = call_tool(probe_tool_name, {"projectId": "proj-ghost"})
        assert ghost["result"]["isError"] is False
        ghost_payload = json.loads(ghost["result"]["content"][0]["text"])
        assert ghost_payload["ok"] is False
        assert ghost_payload["code"] == "project_not_found"
        assert "项目不存在或当前账号无权访问" in ghost_payload["message"]

        # 显式可见项目：精确解析为目标项目。
        explicit = call_tool(probe_tool_name, {"projectId": proj_b})
        assert explicit["result"]["isError"] is False
        explicit_payload = json.loads(explicit["result"]["content"][0]["text"])
        assert explicit_payload == {"ok": True, "projectId": proj_b}

        # 省略 projectId：按当前指针解析，不返回 project_not_found。
        omitted = call_tool(probe_tool_name, {})
        assert omitted["result"]["isError"] is False
        omitted_payload = json.loads(omitted["result"]["content"][0]["text"])
        assert omitted_payload["ok"] is True
        assert omitted_payload["projectId"]


def test_plugin_tool_host_scope_respects_mcp_workspace_and_chat_turn_pin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """动态插件工具（wharttest__plugin_*）的 _host.projectId 必须与内置工具同源解耦：
    对话钉住项目 > 外部 MCP 会话工作区 > Web UI 当前项目；绑定项目失效时 fail-closed 404，
    绝不静默漂移回 Web UI 当前项目。"""
    import asyncio

    from wharttest_ai.tools import mcp_session_workspace
    from wharttest_contracts import ServiceError
    from wharttest_server.chat_scope import pin_chat_turn_project
    import wharttest_server.runtime.lifecycle_loader as loader_mod

    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        proj_a = client.post(
            "/api/v1/projects", json={"name": "Web项目A", "key": "plug-a"}
        ).json()["id"]
        proj_b = client.post(
            "/api/v1/projects", json={"name": "MCP项目B", "key": "plug-b"}
        ).json()["id"]
        proj_c = client.post(
            "/api/v1/projects", json={"name": "对话项目C", "key": "plug-c"}
        ).json()["id"]
        assert client.post(f"/api/v1/projects/{proj_a}/select").status_code == 200

        captured_resolver: dict[str, Any] = {}
        orig_reg = loader_mod.register_active_plugin_ai_tools

        def _capture_reg(*args: Any, **kwargs: Any) -> Any:
            captured_resolver["fn"] = kwargs.get("host_context_resolver")
            return []

        monkeypatch.setattr(loader_mod, "register_active_plugin_ai_tools", _capture_reg)
        try:
            asyncio.run(rt.reload())
        finally:
            monkeypatch.setattr(loader_mod, "register_active_plugin_ai_tools", orig_reg)

        resolver = captured_resolver["fn"]
        assert callable(resolver)

        # ① 无绑定 → 回落 Web 当前项目 A
        assert resolver()["projectId"] == proj_a

        # ② MCP 会话绑定到 B → 插件工具必须读 B，不受 Web 当前项目 A 影响
        with mcp_session_workspace(proj_b):
            scope = resolver()
            assert scope["projectId"] == proj_b
            assert "projectMissing" not in scope

            # ③ 对话钉住 C → 优先级高于 MCP 会话 B 和 Web 当前项目 A
            with pin_chat_turn_project(proj_c):
                assert resolver()["projectId"] == proj_c

        # ④ MCP 会话绑定到已删除 / 不可见项目 → projectMissing=True，授权门 fail-closed 404
        with mcp_session_workspace("proj-deleted"):
            bad_scope = resolver()
            assert bad_scope["projectId"] == ""
            assert bad_scope.get("projectMissing") is True
            with pytest.raises(ServiceError) as exc_info:
                asyncio.run(
                    rt.plugin_tool_project_access_allowed(
                        "com.wharttest.ui-automation", "GET", bad_scope
                    )
                )
            assert exc_info.value.code == "project_not_found"
            assert exc_info.value.http_status == 404
