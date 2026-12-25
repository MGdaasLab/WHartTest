"""AgentScope 原生任务看板、软提醒、未完成续跑守卫、持久化及全站探索限制回归测试。"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from wharttest_ai import (
    NATIVE_TASK_TOOL_NAMES,
    DefaultAgentScopeRunner,
    TaskGuardMiddleware,
    hydrate_tasks,
    serialize_tasks,
    summarize_tasks,
)
from wharttest_ai.sop import SOP_PRECHECK_EXEMPT_TOOLS
from wharttest_ai.tools import McpToolBus
from wharttest_ai.ui_browser_session import (
    MAX_CAPTURED_APIS,
    MAX_RECORDED_STEPS,
    MAX_STEP_NETWORK_ITEMS,
    SESSION_IDLE_TTL_SECONDS,
    NodeBrowserSessionManager,
)
from wharttest_contracts import CreateSessionInput, TurnInput
from wharttest_services.chat.session_tasks import CoreChatSessionTasksService
from wharttest_services.sops import BUILTIN_FULL_TEST_SOP_ID, builtin_sop_records


def _model_cfg() -> dict[str, Any]:
    return {
        "id": "mock-task-model",
        "modelId": "mock-task-model",
        "name": "mock-task-model",
        "provider": "openai",
        "baseUrl": "https://mock.llm.local/v1",
        "apiKey": "sk-mock",
        "supportsTools": True,
        "stream": False,
    }


def _llm_response(
    *,
    content: str = "",
    tool_calls: list[dict[str, Any]] | None = None,
    finish_reason: str = "stop",
) -> httpx.Response:
    msg: dict[str, Any] = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-task-test",
            "object": "chat.completion",
            "model": "mock-task-model",
            "choices": [{"index": 0, "message": msg, "finish_reason": finish_reason}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        },
    )


def _mock_runner(
    handler: Any,
    *,
    chat_session_tasks: CoreChatSessionTasksService | None = None,
) -> DefaultAgentScopeRunner:
    def _client_factory() -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    return DefaultAgentScopeRunner(
        tool_bus=McpToolBus(),
        http_client_factory=_client_factory,
        chat_session_tasks=chat_session_tasks,
    )


def test_task_tools_exempt_from_sop_precheck_and_summarize_blocked() -> None:
    assert NATIVE_TASK_TOOL_NAMES <= SOP_PRECHECK_EXEMPT_TOOLS
    tasks = hydrate_tasks(
        [
            {"id": "1", "subject": "我的文件", "description": "探索", "metadata": {}, "state": "completed"},
            {"id": "2", "subject": "模板库", "description": "探索", "metadata": {}, "state": "in_progress"},
            {"id": "3", "subject": "回收站", "description": "探索", "metadata": {}, "state": "pending"},
            {
                "id": "4",
                "subject": "系统管理",
                "description": "探索",
                "metadata": {"blocked": True, "reason": "实测 403"},
                "state": "pending",
            },
        ]
    )
    summary = summarize_tasks(tasks)
    assert summary["total"] == 4
    assert summary["completed"] == 1
    assert summary["inProgress"] == 1
    assert summary["pending"] == 1
    assert summary["blocked"] == 1
    assert summary["actionableCount"] == 2
    assert [x["id"] for x in summary["actionable"]] == ["2", "3"]
    assert len(serialize_tasks(tasks)) == 4


@pytest.mark.asyncio
async def test_task_board_persists_soft_reminds_and_nudges_until_completed() -> None:
    tasks_service = CoreChatSessionTasksService()
    calls = 0
    seen_bodies: list[str] = []

    async def _llm_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        body_text = request.content.decode("utf-8")
        seen_bodies.append(body_text)
        if calls == 1:
            return _llm_response(
                tool_calls=[
                    {
                        "id": "tc_create_1",
                        "type": "function",
                        "function": {
                            "name": "TaskCreate",
                            "arguments": json.dumps(
                                {"subject": "遍历模板库菜单", "description": "检查按钮与接口"}
                            ),
                        },
                    }
                ],
                finish_reason="tool_calls",
            )
        if calls == 2:
            # 模型试图提前收尾，但任务 #1 仍是 pending → 应被 TaskGuardMiddleware 拦截续跑
            return _llm_response(content="我先停在这里总结一下。", finish_reason="stop")
        if calls == 3:
            # 收到续跑提醒后，模型把任务 #1 标为 completed
            assert "任务看板未完成提醒" in body_text
            return _llm_response(
                tool_calls=[
                    {
                        "id": "tc_done_1",
                        "type": "function",
                        "function": {
                            "name": "TaskUpdate",
                            "arguments": json.dumps({"task_id": "1", "status": "completed"}),
                        },
                    }
                ],
                finish_reason="tool_calls",
            )
        return _llm_response(content="全部菜单任务已完成。", finish_reason="stop")

    runner = _mock_runner(_llm_handler, chat_session_tasks=tasks_service)
    session = await runner.create_session(
        CreateSessionInput(
            tenant_id="t-1",
            project_id="p-1",
            preset_id="platform-assistant",
            model_profile="mock-task-model",
            metadata={"modelConfig": _model_cfg(), "stream": False, "chatSessionId": "sess-tasks-1"},
        )
    )
    try:
        events = [evt async for evt in session.run_turn(TurnInput(prompt="开始探索"))]
        assert calls == 4
        assert any(
            e.type == "text.delta"
            and "全部菜单任务已完成" in str(e.data.get("text") or e.data.get("delta") or "")
            for e in events
        )
        saved = tasks_service.get_tasks("t-1", "sess-tasks-1")
        assert len(saved) == 1 and saved[0]["state"] == "completed"
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_task_soft_reminder_triggers_on_restored_session_without_history() -> None:
    tasks_service = CoreChatSessionTasksService()
    tasks_service.put_tasks(
        "t-1",
        "sess-restored",
        [
            {
                "id": "1",
                "subject": "遍历与我共享菜单",
                "description": "检查接口",
                "metadata": {},
                "state": "pending",
            }
        ],
    )
    captured: list[str] = []
    step = 0

    async def _llm_handler(request: httpx.Request) -> httpx.Response:
        nonlocal step
        step += 1
        captured.append(request.content.decode("utf-8"))
        if step == 1:
            return _llm_response(
                tool_calls=[
                    {
                        "id": "tc_block_1",
                        "type": "function",
                        "function": {
                            "name": "TaskUpdate",
                            "arguments": json.dumps(
                                {
                                    "task_id": "1",
                                    "metadata": {"blocked": True, "reason": "实测返回 403"},
                                }
                            ),
                        },
                    }
                ],
                finish_reason="tool_calls",
            )
        return _llm_response(content="已标注阻塞并收尾。", finish_reason="stop")

    runner = _mock_runner(_llm_handler, chat_session_tasks=tasks_service)
    session = await runner.create_session(
        CreateSessionInput(
            tenant_id="t-1",
            project_id="p-1",
            preset_id="platform-assistant",
            model_profile="mock-task-model",
            metadata={"modelConfig": _model_cfg(), "stream": False, "chatSessionId": "sess-restored"},
        )
    )
    try:
        _ = [evt async for evt in session.run_turn(TurnInput(prompt="继续"))]
        assert "<tasks>" in captured[0]
        assert "遍历与我共享菜单" in captured[0]
        # 标记 blocked 后不再被续跑拦截，直接正常结束
        assert step == 2
        saved = tasks_service.get_tasks("t-1", "sess-restored")
        assert saved[0]["metadata"]["blocked"] is True
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_task_guard_circuit_breaker_stops_after_max_nudges() -> None:
    tasks_service = CoreChatSessionTasksService()
    tasks_service.put_tasks(
        "t-1",
        "sess-loop",
        [
            {"id": "1", "subject": "卡住的任务", "description": "无进展", "metadata": {}, "state": "pending"}
        ],
    )
    calls = 0

    async def _llm_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _llm_response(content="我还是准备结束了。", finish_reason="stop")

    runner = _mock_runner(_llm_handler, chat_session_tasks=tasks_service)
    session = await runner.create_session(
        CreateSessionInput(
            tenant_id="t-1",
            project_id="p-1",
            preset_id="platform-assistant",
            model_profile="mock-task-model",
            metadata={"modelConfig": _model_cfg(), "stream": False, "chatSessionId": "sess-loop"},
        )
    )
    try:
        _ = [evt async for evt in session.run_turn(TurnInput(prompt="继续"))]
        # 初始 1 次 + 最多 3 次无进展提醒 = 4 次，熔断放行不死循环
        assert calls == 4
    finally:
        await session.close()
    assert isinstance(TaskGuardMiddleware(), TaskGuardMiddleware)


def test_browser_network_capture_does_not_drop_beyond_preview_limit() -> None:
    from types import SimpleNamespace

    assert SESSION_IDLE_TTL_SECONDS >= 600.0
    assert MAX_RECORDED_STEPS >= 500
    assert MAX_CAPTURED_APIS >= 1000
    mgr = NodeBrowserSessionManager()
    session = SimpleNamespace(captured_apis={}, secrets=set())
    raw = [
        {"method": "GET", "path": f"/api/item/{i}", "status": 200}
        for i in range(45)
    ]
    delta = mgr._record_network_requests(session, raw)  # type: ignore[arg-type]
    # 单步回显保持简洁（<= MAX_STEP_NETWORK_ITEMS），但全量接口不丢失
    assert len(delta) == MAX_STEP_NETWORK_ITEMS
    assert len(session.captured_apis) == 45


def test_builtin_full_test_sop_uses_task_board_and_removes_p0_shortcut() -> None:
    from wharttest_ai.api_testing_tools import MAX_APIS, MAX_CASES, MAX_IMPORT_APIS
    from wharttest_ai.sop import SOP_PROMPT_MAX_CHARS, build_sop_reference_prompt
    from wharttest_ai.ui_browser_session import ALLOWED_STEP_ACTIONS
    from wharttest_ai.ui_browser_tools import UiBrowserStepInput

    assert MAX_APIS == 100
    assert MAX_CASES == 50
    assert MAX_IMPORT_APIS == 300
    assert "scan_apis" in ALLOWED_STEP_ACTIONS
    parsed_step = UiBrowserStepInput(exploreSessionId="bs-1", action="scan_apis")
    assert parsed_step.action == "scan_apis"

    sop = next(item for item in builtin_sop_records() if item["id"] == BUILTIN_FULL_TEST_SOP_ID)
    assert "TaskCreate" in sop["instructions"]
    assert "TaskUpdate" in sop["instructions"]
    assert "严禁删改" not in sop["instructions"]
    assert "先按 P0 核心主干优先" not in sop["instructions"]
    assert "创建对应角色测试账号" in sop["instructions"]
    step2 = next(s for s in sop["steps"] if s["id"] == "browser-explore-capture")
    assert "scan_apis" in step2["description"]
    assert "站点测绘与接口清单表" in step2["description"]
    assert "errorResponseExample" in step2["description"]
    step5 = next(s for s in sop["steps"] if s["id"] == "api-and-scenario-persist")
    assert "TaskCreate" in step5["description"]
    step6 = next(s for s in sop["steps"] if s["id"] == "ui-cases-and-suite")
    assert "针对 P0 核心端到端流程" not in step6["description"]
    assert "wharttest__ui_case_generate" in step6["description"]
    step8 = next(s for s in sop["steps"] if s["id"] == "final-test-report")
    assert "TaskList" in step8["description"]
    rendered = build_sop_reference_prompt(
        sop["name"], sop["description"], sop["instructions"], sop["steps"]
    )
    assert len(rendered) <= SOP_PROMPT_MAX_CHARS
    assert "后续" not in rendered and "省略" not in rendered


def test_browser_snapshot_no_truncation_enriched_capture_and_scan_merge() -> None:
    from types import SimpleNamespace

    mgr = NodeBrowserSessionManager()
    # 1. 页面快照元素不再在 50 处截断
    many_elements = [{"ref": f"e{i}", "tag": "button", "name": f"按钮{i}"} for i in range(120)]
    snap = mgr._sanitize_snapshot({"url": "https://example.com", "elements": many_elements}, set())
    assert snap["elementCount"] == 120
    assert len(snap["elements"]) == 120

    # 2. 丰富抓包：保留 requestHeaderNames、requestSchema，并同时留存成功响应与错误响应
    session = SimpleNamespace(captured_apis={}, secrets=set())
    mgr._record_network_requests(
        session,  # type: ignore[arg-type]
        [
            {
                "method": "POST",
                "path": "/api/v1/orders",
                "status": 200,
                "requestContentType": "application/json",
                "requestHeaderNames": ["x-tenant-id", "x-request-id"],
                "requestBodyPreview": '{"name": "demo", "count": 2, "urgent": true}',
                "responseContentType": "application/json",
                "responseBodyPreview": '{"code": 0, "data": {"id": "o-1"}}',
            },
            {
                "method": "POST",
                "path": "/api/v1/orders",
                "status": 400,
                "requestContentType": "application/json",
                "requestBodyPreview": "{}",
                "responseContentType": "application/json",
                "responseBodyPreview": '{"code": 40001, "message": "name 必填"}',
            },
        ],
    )
    api = session.captured_apis[("POST", "/api/v1/orders")]
    assert api["requestHeaderNames"] == ["x-tenant-id", "x-request-id"]
    assert api["requestSchema"] == {"name": "string", "count": "number", "urgent": "boolean"}
    assert '"o-1"' in api["responseBodyExample"]
    assert "40001" in api["errorResponseExample"]

    # 3. scan_apis 合并：既能新增 OpenAPI/JS 候选接口，也能补强已有实测接口的 schema/枚举而不覆盖实测样例
    added = mgr._merge_discovered_apis(
        session,  # type: ignore[arg-type]
        [
            {
                "source": "openapi",
                "method": "POST",
                "path": "/api/v1/orders",
                "summary": "创建订单",
                "params": [{"name": "dryRun", "in": "query", "required": False, "type": "boolean"}],
                "requestSchema": {"name": {"type": "string", "required": True}},
                "responseCodes": ["200:成功", "400:参数错误"],
            },
            {
                "source": "js_scan",
                "method": "DELETE",
                "path": "/api/v1/orders/{id}",
            },
        ],
    )
    assert added == 1
    assert api["summary"] == "创建订单"
    assert api["requestSchema"]["name"]["required"] is True
    assert '"o-1"' in api["responseBodyExample"]
    assert ("DELETE", "/api/v1/orders/{id}") in session.captured_apis


def test_chat_session_tasks_route_returns_summary_and_cleans_on_delete(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient
    from wharttest_server.app import create_app

    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=False)
    rt = app.state.runtime

    with TestClient(app) as client:
        created = client.post("/api/v1/chat/sessions", json={"title": "任务看板测试"})
        assert created.status_code in (200, 201), created.text
        sid = created.json()["id"]

        # 空看板
        empty = client.get(f"/api/v1/chat/sessions/{sid}/tasks")
        assert empty.status_code == 200, empty.text
        assert empty.json()["tasks"] == []
        assert empty.json()["summary"]["total"] == 0

        # 写入任务后回读
        rt.core.chat_session_tasks.put_tasks(
            "t-1",
            sid,
            [
                {"id": "1", "subject": "我的文件", "description": "d", "metadata": {}, "state": "completed"},
                {"id": "2", "subject": "回收站", "description": "d", "metadata": {}, "state": "in_progress"},
                {
                    "id": "3",
                    "subject": "系统管理",
                    "description": "d",
                    "metadata": {"blocked": True, "reason": "实测 403"},
                    "state": "pending",
                },
            ],
        )
        got = client.get(f"/api/v1/chat/sessions/{sid}/tasks")
        assert got.status_code == 200, got.text
        data = got.json()
        assert len(data["tasks"]) == 3
        assert data["summary"] == {
            "total": 3,
            "pending": 0,
            "inProgress": 1,
            "completed": 1,
            "blocked": 1,
            "actionableCount": 1,
        }

        # 不存在的会话 → 404
        assert client.get("/api/v1/chat/sessions/nonexistent-sess/tasks").status_code == 404

        # 删除会话时同步清理任务
        assert client.delete(f"/api/v1/chat/sessions/{sid}").status_code == 200
        assert rt.core.chat_session_tasks.get_tasks("t-1", sid) == []
