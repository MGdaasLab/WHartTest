from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from pydantic import BaseModel
from wharttest_ai import (
    DefaultAgentScopeRunner,
    McpToolBus,
    define_tool,
)
from wharttest_contracts import CreateSessionInput, TurnInput
from wharttest_services.ai_gateway import CoreAiGatewayService
from wharttest_services.chat.subagent_runs import (
    CoreChatSubagentRunsService,
    InMemoryChatSubagentRunsStore,
)


class _ProbeInput(BaseModel):
    query: str
    apiKey: str = ""


def _model_cfg() -> dict[str, Any]:
    return {
        "id": "sub-inspect-model",
        "name": "SubagentInspectModel",
        "provider": "OpenAI",
        "modelId": "gpt-sub-inspect",
        "baseUrl": "https://api.example.com/v1",
        "apiKey": "sk-test",
        "isDefault": True,
        "stream": False,
    }


def _completion(
    *,
    content: str | None = None,
    reasoning_content: str | None = None,
    tool_calls: list[dict[str, Any]] | None = None,
    prompt_tokens: int = 30,
    completion_tokens: int = 15,
) -> httpx.Response:
    msg: dict[str, Any] = {"role": "assistant", "content": content}
    if reasoning_content:
        msg["reasoning_content"] = reasoning_content
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return httpx.Response(
        200,
        json={
            "id": "cmp-1",
            "object": "chat.completion",
            "created": 1,
            "model": "gpt-sub-inspect",
            "choices": [
                {
                    "index": 0,
                    "message": msg,
                    "finish_reason": "tool_calls" if tool_calls else "stop",
                }
            ],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        },
    )


def test_subagent_runs_service_live_merge_redaction_and_restart_recovery() -> None:
    store = InMemoryChatSubagentRunsStore()
    svc = CoreChatSubagentRunsService(store=store)

    svc.start_run(
        "t-1",
        "sess-1",
        run_id="sub-1",
        role="接口调研员",
        access="readonly",
        task="检查 /api/v1/orders 接口结构",
        max_steps=6,
    )
    svc.append_stream_delta("t-1", "sess-1", "sub-1", kind="thinking", delta="先查")
    svc.append_stream_delta("t-1", "sess-1", "sub-1", kind="thinking", delta="订单接口")
    svc.record_tool_call(
        "t-1",
        "sess-1",
        "sub-1",
        tool_call_id="tc-1",
        tool_name="wharttest__demo_probe",
        arguments={"query": "orders", "apiKey": "super-secret-value"},
    )

    live_list = svc.list_runs("t-1", "sess-1")
    assert live_list["summary"] == {"total": 1, "running": 1, "done": 0, "error": 0}
    assert live_list["runs"][0]["latestActivity"] == "正在调用 wharttest__demo_probe"

    live_detail = svc.get_run("t-1", "sess-1", "sub-1")
    assert live_detail is not None
    assert live_detail["events"][0]["kind"] == "thinking"
    assert live_detail["events"][0]["text"] == "先查订单接口"
    assert live_detail["events"][1]["arguments"] == {"query": "orders", "apiKey": "***"}

    svc.record_tool_result(
        "t-1",
        "sess-1",
        "sub-1",
        tool_call_id="tc-1",
        tool_name="wharttest__demo_probe",
        status="done",
        output='{"ok": true, "count": 5}',
    )
    svc.append_stream_delta("t-1", "sess-1", "sub-1", kind="text", delta="共发现 5 个订单接口。")
    svc.finish_run(
        "t-1",
        "sess-1",
        "sub-1",
        status="done",
        final_output="共发现 5 个订单接口。",
        input_tokens=100,
        output_tokens=40,
    )

    finished_list = svc.list_runs("t-1", "sess-1")
    assert finished_list["summary"] == {"total": 1, "running": 0, "done": 1, "error": 0}
    finished_detail = svc.get_run("t-1", "sess-1", "sub-1")
    assert finished_detail is not None
    assert finished_detail["status"] == "done"
    assert finished_detail["totalTokens"] == 140
    assert finished_detail["events"][1]["status"] == "done"
    assert '"count": 5' in finished_detail["events"][1]["output"]
    assert finished_detail["events"][2]["kind"] == "text"

    # 模拟进程重启：库里残留 running 记录，内存无活跃项时自动标为 interrupted
    store.upsert_run(
        "t-1",
        "sess-1",
        {
            "id": "sub-stale",
            "sessionId": "sess-1",
            "role": "中断代理",
            "access": "readonly",
            "status": "running",
            "task": "任务",
            "events": [],
            "startedAt": "2026-12-22T00:00:00+00:00",
        },
    )
    restarted = CoreChatSubagentRunsService(store=store)
    stale_detail = restarted.get_run("t-1", "sess-1", "sub-stale")
    assert stale_detail is not None and stale_detail["status"] == "interrupted"


@pytest.mark.asyncio
async def test_subagent_execution_records_full_transcript_and_emits_progress() -> None:
    subagent_runs = CoreChatSubagentRunsService()
    tool_bus = McpToolBus()
    tool_bus.register(
        define_tool(
            domain="demo",
            action="probe",
            description="只读探针工具",
            mode="读",
            input_model=_ProbeInput,
            handler=lambda p: f"probe-result:{p.query}",
        )
    )
    ai_gw = CoreAiGatewayService()
    ai_gw._models = [_model_cfg()]

    call_idx = 0

    async def _llm_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        if call_idx == 1:
            # 主智能体委派子智能体
            return _completion(
                tool_calls=[
                    {
                        "id": "tc_main_sub",
                        "type": "function",
                        "function": {
                            "name": "wharttest__subagent_run",
                            "arguments": json.dumps(
                                {
                                    "role": "代码核查员",
                                    "task": "用探针核查订单接口字段",
                                    "access": "readonly",
                                    "maxSteps": 4,
                                }
                            ),
                        },
                    }
                ]
            )
        if call_idx == 2:
            # 子智能体内部调用只读工具（含敏感字段，验证落库自动脱敏）
            return _completion(
                tool_calls=[
                    {
                        "id": "tc_sub_probe",
                        "type": "function",
                        "function": {
                            "name": "wharttest__demo_probe",
                            "arguments": json.dumps({"query": "order-schema", "apiKey": "secret-999"}),
                        },
                    }
                ]
            )
        if call_idx == 3:
            # 子智能体给出内部结论
            return _completion(content="子代理核查结论：订单接口包含 id 与 status 字段。")
        # 主智能体汇总回复
        return _completion(content="主代理已收到核查结论并完成汇总。")

    transport = httpx.MockTransport(_llm_handler)
    runner = DefaultAgentScopeRunner(
        tool_bus=tool_bus,
        ai_gateway=ai_gw,
        http_client_factory=lambda: httpx.AsyncClient(transport=transport),
        chat_subagent_runs=subagent_runs,
    )
    session = await runner.create_session(
        CreateSessionInput(
            tenant_id="t-1",
            project_id="p-1",
            preset_id="platform-assistant",
            model_profile="sub-inspect-model",
            metadata={
                "modelConfig": _model_cfg(),
                "stream": False,
                "chatSessionId": "sess-sub-e2e",
                "disableTasks": True,
            },
        )
    )
    try:
        events = [evt async for evt in session.run_turn(TurnInput(prompt="请派子代理核查订单接口"))]
        progress_texts = [
            str(e.data.get("text") or "") for e in events if e.type == "tool.progress"
        ]
        assert any("代码核查员" in txt and "已启动" in txt for txt in progress_texts)
        assert any("wharttest__demo_probe" in txt for txt in progress_texts)

        listed = subagent_runs.list_runs("t-1", "sess-sub-e2e")
        assert listed["summary"] == {"total": 1, "running": 0, "done": 1, "error": 0}
        run_id = listed["runs"][0]["id"]
        assert listed["runs"][0]["role"] == "代码核查员"
        assert listed["runs"][0]["toolCallCount"] == 1

        detail = subagent_runs.get_run("t-1", "sess-sub-e2e", run_id)
        assert detail is not None
        assert detail["task"] == "用探针核查订单接口字段"
        tool_ev = next(e for e in detail["events"] if e["kind"] == "tool")
        assert tool_ev["tool"] == "wharttest__demo_probe"
        assert tool_ev["arguments"] == {"query": "order-schema", "apiKey": "***"}
        assert "probe-result:order-schema" in tool_ev["output"]
        assert tool_ev["status"] == "done"
        text_ev = next(e for e in detail["events"] if e["kind"] == "text")
        assert "订单接口包含 id 与 status 字段" in text_ev["text"]
    finally:
        await session.close()


def test_chat_subagents_http_routes_and_delete_cleanup(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient
    from wharttest_server.app import create_app

    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=False)
    rt = app.state.runtime

    with TestClient(app) as client:
        created = client.post("/api/v1/chat/sessions", json={"title": "子代理可见性测试"})
        assert created.status_code in (200, 201), created.text
        sid = created.json()["id"]

        empty = client.get(f"/api/v1/chat/sessions/{sid}/subagents")
        assert empty.status_code == 200, empty.text
        assert empty.json()["summary"]["total"] == 0
        assert empty.json()["runs"] == []

        rt.core.chat_subagent_runs.start_run(
            "t-1",
            sid,
            run_id="sub-http-1",
            role="模块B探索员",
            access="readonly",
            task="遍历模块B全部菜单",
            max_steps=8,
        )
        rt.core.chat_subagent_runs.append_stream_delta(
            "t-1", sid, "sub-http-1", kind="text", delta="已打开模块B列表页"
        )

        listed = client.get(f"/api/v1/chat/sessions/{sid}/subagents")
        assert listed.status_code == 200
        assert listed.json()["summary"]["running"] == 1
        assert listed.json()["runs"][0]["id"] == "sub-http-1"

        detail = client.get(f"/api/v1/chat/sessions/{sid}/subagents/sub-http-1")
        assert detail.status_code == 200
        assert detail.json()["run"]["role"] == "模块B探索员"
        assert detail.json()["run"]["events"][0]["text"] == "已打开模块B列表页"

        assert client.get(f"/api/v1/chat/sessions/{sid}/subagents/not-exist").status_code == 404
        assert client.get("/api/v1/chat/sessions/nonexistent-sess/subagents").status_code == 404

        assert client.delete(f"/api/v1/chat/sessions/{sid}").status_code == 200
        assert rt.core.chat_subagent_runs.list_runs("t-1", sid)["runs"] == []


@pytest.mark.asyncio
async def test_subagent_defaults_support_8_parallel_agents_and_50_steps() -> None:
    import asyncio

    from pydantic import ValidationError
    from wharttest_ai import SubagentRunInput, SubagentTurnBudget, build_subagent_tools
    from wharttest_ai.subagent_tools import (
        DEFAULT_SUBAGENT_MAX_CALLS_PER_TURN,
        DEFAULT_SUBAGENT_MAX_CONCURRENCY,
        DEFAULT_SUBAGENT_TIMEOUT_SECONDS,
    )
    from wharttest_ai.ui_browser_session import MAX_CONCURRENT_SESSIONS, MAX_SESSIONS_PER_USER

    assert DEFAULT_SUBAGENT_MAX_CONCURRENCY == 8
    assert DEFAULT_SUBAGENT_MAX_CALLS_PER_TURN == 0
    assert DEFAULT_SUBAGENT_TIMEOUT_SECONDS == 0.0
    assert MAX_SESSIONS_PER_USER >= 10
    assert MAX_CONCURRENT_SESSIONS >= 24

    ok_input = SubagentRunInput(role="模块探索员", task="深度遍历", maxSteps=50)
    assert ok_input.maxSteps == 50
    with pytest.raises(ValidationError):
        SubagentRunInput(role="模块探索员", task="深度遍历", maxSteps=51)

    # 实测 8 个子代理同轮真正并发执行（不是 2～3 并发排队）
    in_flight = 0
    peak_in_flight = 0
    gate = asyncio.Event()

    async def _llm_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, peak_in_flight
        in_flight += 1
        peak_in_flight = max(peak_in_flight, in_flight)
        if peak_in_flight >= 8:
            gate.set()
        try:
            await asyncio.wait_for(gate.wait(), timeout=2.0)
        finally:
            in_flight -= 1
        return _completion(content="并发完成")

    from wharttest_ai.models import build_chat_model

    transport = httpx.MockTransport(_llm_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        model = build_chat_model(_model_cfg(), stream=False, http_client=client)
        budget = SubagentTurnBudget()
        tool = build_subagent_tools(
            native_session_id="ns-8",
            chat_model=model,
            model_cfg=_model_cfg(),
            budget=budget,
        )[0]
        results = await asyncio.gather(
            *(
                tool.handler(
                    SubagentRunInput(role=f"探索员{i}", task=f"任务{i}", access="none", maxSteps=50)
                )
                for i in range(1, 9)
            )
        )
        assert len(results) == 8
        assert all("并发完成" in r for r in results)
        assert peak_in_flight == 8
        # 单轮总调用次数默认不限：第 9 次仍可执行；并发峰值由信号量约束为 8。
        ninth = await tool.handler(
            SubagentRunInput(role="探索员9", task="任务9", access="none", maxSteps=50)
        )
        assert "并发完成" in ninth
        assert budget.max_calls == 0
