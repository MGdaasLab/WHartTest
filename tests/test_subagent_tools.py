from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from pydantic import BaseModel
from wharttest_ai import (
    SUBAGENT_TOOL_NAME,
    DefaultAgentScopeRunner,
    McpToolBus,
    SubagentRunInput,
    SubagentTurnBudget,
    build_subagent_tools,
    define_tool,
)
from wharttest_ai.subagent_tools import _SUBAGENT_DEPTH
from wharttest_contracts import CreateSessionInput, TurnInput
from wharttest_services.ai_gateway import CoreAiGatewayService
from wharttest_services.chat import CoreChatService
from wharttest_services.memory import CoreAgentMemoryService
from wharttest_services.wakeups import CoreAgentWakeupService


class _DemoReadInput(BaseModel):
    query: str


class _DemoWriteInput(BaseModel):
    target: str


def _model_cfg() -> dict[str, Any]:
    return {
        "id": "sub-model",
        "name": "SubagentTestModel",
        "provider": "OpenAI",
        "modelId": "gpt-sub-test",
        "baseUrl": "https://api.example.com/v1",
        "apiKey": "sk-sub-test",
        "isDefault": True,
        "stream": False,
    }


def _chat_completion_json(
    *,
    content: str | None = None,
    tool_calls: list[dict[str, Any]] | None = None,
    prompt_tokens: int = 20,
    completion_tokens: int = 10,
    finish_reason: str | None = None,
) -> httpx.Response:
    msg: dict[str, Any] = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return httpx.Response(
        200,
        json={
            "id": "cmp-sub-1",
            "object": "chat.completion",
            "created": 1,
            "model": "gpt-sub-test",
            "choices": [
                {
                    "index": 0,
                    "message": msg,
                    "finish_reason": finish_reason or ("tool_calls" if tool_calls else "stop"),
                }
            ],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        },
    )


def _tool_names_in_request(body: dict[str, Any]) -> set[str]:
    names: set[str] = set()
    for entry in body.get("tools") or []:
        if isinstance(entry, dict):
            fn = entry.get("function")
            if isinstance(fn, dict) and fn.get("name"):
                names.add(str(fn["name"]))
    return names


@pytest.mark.asyncio
async def test_subagent_parallel_execution_isolation_usage_and_telemetry() -> None:
    tool_bus = McpToolBus()
    read_calls: list[str] = []
    write_calls: list[str] = []

    tool_bus.register(
        define_tool(
            domain="demo",
            action="read",
            description="只读查询演示工具",
            input_model=_DemoReadInput,
            handler=lambda p: (read_calls.append(p.query) or f"READ_OK:{p.query}"),
            mode="读",
        )
    )
    tool_bus.register(
        define_tool(
            domain="demo",
            action="write",
            description="写操作演示工具",
            input_model=_DemoWriteInput,
            handler=lambda p: (write_calls.append(p.target) or f"WRITE_OK:{p.target}"),
            mode="写",
        )
    )

    ai_gateway = CoreAiGatewayService()
    memory_svc = CoreAgentMemoryService()
    wakeup_svc = CoreAgentWakeupService()
    model_call_records: list[dict[str, Any]] = []
    subagent_seen_tools: dict[str, set[str]] = {}
    inflight_subagents = 0
    max_concurrent_subagents = 0

    async def _llm_handler(request: httpx.Request) -> httpx.Response:
        nonlocal inflight_subagents, max_concurrent_subagents
        body = json.loads(request.content.decode("utf-8"))
        msgs = body.get("messages") or []
        sys_text = str(msgs[0].get("content") or "") if msgs else ""
        tool_msgs = [m for m in msgs if m.get("role") == "tool"]
        req_tools = _tool_names_in_request(body)

        if "担任「代码调研员」" in sys_text:
            subagent_seen_tools["代码调研员"] = req_tools
            if not tool_msgs:
                inflight_subagents += 1
                max_concurrent_subagents = max(max_concurrent_subagents, inflight_subagents)
                await asyncio.sleep(0.06)
                inflight_subagents -= 1
                return _chat_completion_json(
                    tool_calls=[
                        {
                            "id": "call_ro_1",
                            "type": "function",
                            "function": {
                                "name": "wharttest__demo_read",
                                "arguments": json.dumps({"query": "auth-flow"}, ensure_ascii=False),
                            },
                        }
                    ],
                    prompt_tokens=30,
                    completion_tokens=12,
                )
            return _chat_completion_json(
                content="调研结论：认证链路通过 wharttest__demo_read 核查正常。",
                prompt_tokens=40,
                completion_tokens=18,
            )

        if "担任「方案评审员」" in sys_text:
            subagent_seen_tools["方案评审员"] = req_tools
            inflight_subagents += 1
            max_concurrent_subagents = max(max_concurrent_subagents, inflight_subagents)
            await asyncio.sleep(0.06)
            inflight_subagents -= 1
            return _chat_completion_json(
                content="评审结论：未发现阻塞边界缺陷，建议补充超限回归用例。",
                prompt_tokens=25,
                completion_tokens=15,
            )

        # Parent Main Session agent
        assert SUBAGENT_TOOL_NAME in req_tools
        assert "wharttest__memory_upsert" in req_tools
        assert "wharttest__wakeup_upsert" in req_tools
        if not tool_msgs:
            return _chat_completion_json(
                tool_calls=[
                    {
                        "id": "call_sub_1",
                        "type": "function",
                        "function": {
                            "name": SUBAGENT_TOOL_NAME,
                            "arguments": json.dumps(
                                {
                                    "role": "代码调研员",
                                    "task": "核查 auth-flow 实现细节",
                                    "access": "readonly",
                                },
                                ensure_ascii=False,
                            ),
                        },
                    },
                    {
                        "id": "call_sub_2",
                        "type": "function",
                        "function": {
                            "name": SUBAGENT_TOOL_NAME,
                            "arguments": json.dumps(
                                {
                                    "role": "方案评审员",
                                    "task": "评审认证改造边界风险",
                                    "access": "none",
                                },
                                ensure_ascii=False,
                            ),
                        },
                    },
                ],
                prompt_tokens=50,
                completion_tokens=20,
            )

        return _chat_completion_json(
            content="已汇总两位子智能体的调研与评审结论。",
            prompt_tokens=80,
            completion_tokens=25,
        )

    runner = DefaultAgentScopeRunner(
        tool_bus=tool_bus,
        ai_gateway=ai_gateway,
        agent_memory=memory_svc,
        agent_wakeups=wakeup_svc,
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(_llm_handler)),
        on_model_call=model_call_records.append,
    )
    session = await runner.create_session(
        CreateSessionInput(
            tenant_id="t-1",
            project_id="p-1",
            preset_id="platform-assistant",
            model_profile="gpt-sub-test",
            metadata={
                "modelConfig": _model_cfg(),
                "stream": False,
                "chatSessionId": "s-main-sub",
                "requester": "u-admin",
            },
        )
    )
    try:
        events = [evt async for evt in session.run_turn(TurnInput(prompt="帮我并行调研和评审认证模块"))]
    finally:
        await session.close()

    # 1. Both subagents executed concurrently in the same ReAct step
    assert max_concurrent_subagents == 2
    assert read_calls == ["auth-flow"]
    assert write_calls == []

    # 2. Strict tool isolation per access tier
    ro_tools = subagent_seen_tools["代码调研员"]
    assert "wharttest__demo_read" in ro_tools
    assert "wharttest__memory_list" in ro_tools
    assert "wharttest__memory_read" in ro_tools
    assert "wharttest__demo_write" not in ro_tools
    assert SUBAGENT_TOOL_NAME not in ro_tools
    assert "wharttest__memory_upsert" not in ro_tools
    assert "wharttest__wakeup_upsert" not in ro_tools
    assert subagent_seen_tools["方案评审员"] == set()

    # 3. Runtime emitted live subagent tool.call / tool.result events & usage
    sub_calls = [e for e in events if e.type == "tool.call" and e.data.get("kind") == "subagent"]
    sub_results = [e for e in events if e.type == "tool.result" and e.data.get("kind") == "subagent"]
    assert {e.data.get("displayName") for e in sub_calls} == {
        "子智能体 · 代码调研员",
        "子智能体 · 方案评审员",
    }
    assert len(sub_results) == 2
    assert all(e.data.get("status") == "done" for e in sub_results)
    assert any("认证链路通过 wharttest__demo_read 核查正常" in str(e.data.get("output")) for e in sub_results)

    # 4. Telemetry recorded subagent LLM calls with source="subagent" and role name
    sub_logs = [r for r in model_call_records if r.get("source") == "subagent"]
    assert len(sub_logs) == 3  # 2 calls by 代码调研员 + 1 call by 方案评审员
    assert {r.get("agentName") for r in sub_logs} == {"代码调研员", "方案评审员"}

    # 5. Usage events sum parent (70 + 105) + subagents (42 + 58 + 40) = 315 tokens
    usage_total = sum(int(e.data.get("totalTokens") or 0) for e in events if e.type == "usage")
    assert usage_total == 315


@pytest.mark.asyncio
async def test_subagent_standard_mode_fail_closes_ask_and_blocks_proactive_and_recursion() -> None:
    tool_bus = McpToolBus()
    write_executed = False

    def _do_write(payload: _DemoWriteInput) -> str:
        nonlocal write_executed
        write_executed = True
        return f"WRITTEN:{payload.target}"

    tool_bus.register(
        define_tool(
            domain="demo",
            action="write",
            description="需要审批的写操作工具",
            input_model=_DemoWriteInput,
            handler=_do_write,
            mode="写",
        )
    )
    ai_gateway = CoreAiGatewayService()

    async def _llm_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        msgs = body.get("messages") or []
        sys_text = str(msgs[0].get("content") or "") if msgs else ""
        tool_msgs = [m for m in msgs if m.get("role") == "tool"]

        if "担任「发布助手」" in sys_text:
            if not tool_msgs:
                return _chat_completion_json(
                    tool_calls=[
                        {
                            "id": "call_sub_write",
                            "type": "function",
                            "function": {
                                "name": "wharttest__demo_write",
                                "arguments": json.dumps({"target": "prod"}, ensure_ascii=False),
                            },
                        }
                    ]
                )
            # Subagent sees fail-closed denial message and escalates back
            denied_msg = str(tool_msgs[-1].get("content") or "")
            assert "非交互模式" in denied_msg or "审批" in denied_msg
            return _chat_completion_json(content="需要主会话向用户确认后再执行 wharttest__demo_write(target='prod')。")

        if not tool_msgs:
            return _chat_completion_json(
                tool_calls=[
                    {
                        "id": "call_sub_std",
                        "type": "function",
                        "function": {
                            "name": SUBAGENT_TOOL_NAME,
                            "arguments": json.dumps(
                                {
                                    "role": "发布助手",
                                    "task": "尝试更新 prod 环境配置",
                                    "access": "standard",
                                },
                                ensure_ascii=False,
                            ),
                        },
                    }
                ]
            )
        return _chat_completion_json(content="子智能体已拦截写操作并退回确认。")

    runner = DefaultAgentScopeRunner(
        tool_bus=tool_bus,
        ai_gateway=ai_gateway,
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(_llm_handler)),
    )
    session = await runner.create_session(
        CreateSessionInput(
            tenant_id="t-1",
            project_id="p-1",
            preset_id="platform-assistant",
            model_profile="gpt-sub-test",
            metadata={"modelConfig": _model_cfg(), "stream": False},
        )
    )
    try:
        events = [evt async for evt in session.run_turn(TurnInput(prompt="让子智能体试试写 prod"))]
    finally:
        await session.close()

    assert write_executed is False
    assert not any(e.type == "approval.requested" for e in events)
    sub_res = next(e for e in events if e.type == "tool.result" and e.data.get("kind") == "subagent")
    assert "wharttest__demo_write" in str(sub_res.data.get("output"))

    # Proactive read-only background sessions must NOT expose wharttest__subagent_run
    seen_proactive_tools: set[str] = set()

    async def _proactive_llm(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_proactive_tools.update(_tool_names_in_request(body))
        return _chat_completion_json(content="巡检完成")

    proactive_runner = DefaultAgentScopeRunner(
        tool_bus=tool_bus,
        ai_gateway=ai_gateway,
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(_proactive_llm)),
    )
    proactive_session = await proactive_runner.create_session(
        CreateSessionInput(
            tenant_id="t-1",
            project_id="p-1",
            preset_id="platform-assistant",
            model_profile="gpt-sub-test",
            metadata={"modelConfig": _model_cfg(), "stream": False, "proactiveReadonly": True},
        )
    )
    try:
        _ = [evt async for evt in proactive_session.run_turn(TurnInput(prompt="每日巡检"))]
    finally:
        await proactive_session.close()
    assert SUBAGENT_TOOL_NAME not in seen_proactive_tools

    # Direct recursion guard & per-turn budget cap + reset
    budget = SubagentTurnBudget(max_calls=1)
    tools = build_subagent_tools(
        native_session_id="s-guard",
        chat_model=object(),  # type: ignore[arg-type]
        budget=budget,
    )
    handler = tools[0].handler
    token = _SUBAGENT_DEPTH.set(1)
    try:
        rec_out = await handler(SubagentRunInput(role="嵌套测试", task="禁止嵌套", access="none"))
    finally:
        _SUBAGENT_DEPTH.reset(token)
    assert "禁止递归嵌套" in rec_out

    assert budget.try_reserve_call() == 1
    assert budget.try_reserve_call() is None
    budget_out = await handler(SubagentRunInput(role="超限测试", task="测试上限", access="none"))
    assert "已达本轮上限" in budget_out
    budget.reset_turn()
    assert budget.try_reserve_call() == 1


@pytest.mark.asyncio
async def test_sop_reference_mode_retains_memory_wakeup_and_subagent_tools() -> None:
    """流程 SOP 改为参考模式后仍是同一个单智能体：系统提示注入「参考流程」，记忆 / 唤醒 / 子智能体工具全部保留。"""
    ai_gateway = CoreAiGatewayService()
    memory_svc = CoreAgentMemoryService()
    wakeup_svc = CoreAgentWakeupService()
    seen_tools: set[str] = set()
    main_sys_prompt = ""
    main_replies = 0

    async def _llm_handler(request: httpx.Request) -> httpx.Response:
        nonlocal main_sys_prompt, main_replies
        body = json.loads(request.content.decode("utf-8"))
        msgs = body.get("messages") or []
        sys_text = str(msgs[0].get("content") or "") if msgs else ""
        tool_msgs = [m for m in msgs if m.get("role") == "tool"]

        if "专职子智能体" in sys_text:
            return _chat_completion_json(content="回归重点：鉴权、权限与超时边界。")

        main_sys_prompt = sys_text
        seen_tools.update(_tool_names_in_request(body))
        main_replies += 1
        if not tool_msgs:
            return _chat_completion_json(
                tool_calls=[
                    {
                        "id": "call_sop_mem",
                        "type": "function",
                        "function": {
                            "name": "wharttest__memory_upsert",
                            "arguments": json.dumps(
                                {
                                    "filename": "sop_pref.md",
                                    "title": "流程执行偏好",
                                    "description": "偏好先给结论再列步骤",
                                    "content": "回复保持结论先行。",
                                },
                                ensure_ascii=False,
                            ),
                        },
                    },
                    {
                        "id": "call_sop_wk",
                        "type": "function",
                        "function": {
                            "name": "wharttest__wakeup_upsert",
                            "arguments": json.dumps(
                                {
                                    "name": "30 分钟后复盘",
                                    "triggerType": "once",
                                    "delayMinutes": 30,
                                    "prompt": "提醒我复盘回归清单",
                                },
                                ensure_ascii=False,
                            ),
                        },
                    },
                    {
                        "id": "call_sop_sub",
                        "type": "function",
                        "function": {
                            "name": SUBAGENT_TOOL_NAME,
                            "arguments": json.dumps(
                                {"role": "回归分析师", "task": "列出回归重点", "access": "none"},
                                ensure_ascii=False,
                            ),
                        },
                    },
                ]
            )
        return _chat_completion_json(content="已记下你的偏好、设好 30 分钟后提醒，并整理好回归重点。")

    runner = DefaultAgentScopeRunner(
        ai_gateway=ai_gateway,
        agent_memory=memory_svc,
        agent_wakeups=wakeup_svc,
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(_llm_handler)),
    )
    session = await runner.create_session(
        CreateSessionInput(
            tenant_id="t-1",
            project_id="p-1",
            preset_id="platform-assistant",
            model_profile="gpt-sub-test",
            metadata={
                "modelConfig": _model_cfg(),
                "stream": False,
                "sopMode": True,
                "sopId": "mem-sub-sop",
                "sopName": "记忆与子任务测试流程",
                "sopSteps": [
                    {
                        "id": "step-exec",
                        "subject": "执行与记录",
                        "description": "写入记忆、配置提醒并按需委派子智能体",
                        "toolAccess": "full",
                    },
                    {
                        "id": "step-final",
                        "subject": "终稿汇总",
                        "description": "基于交接产出最终回复",
                        "toolAccess": "none",
                        "verifyCriteria": "结论先行且提醒已设置",
                    },
                ],
                "requester": "u-sop-main",
                "chatSessionId": "s-main-sop",
            },
        )
    )
    try:
        events = [evt async for evt in session.run_turn(TurnInput(prompt="记住我的偏好，30分钟后提醒我，顺便分析回归重点"))]
    finally:
        await session.close()

    # 单智能体回合：一次工具调用轮 + 一次收尾回复，没有分步引擎（不再是每步一个 Agent）。
    assert main_replies == 2
    assert "## 参考流程：记忆与子任务测试流程" in main_sys_prompt
    assert "执行与记录" in main_sys_prompt
    assert "终稿汇总" in main_sys_prompt
    assert "自检要点：结论先行且提醒已设置" in main_sys_prompt
    assert "步骤 1/2" not in main_sys_prompt
    assert not hasattr(session, "_sop_built")

    # The single agent keeps memory, wakeup, AND wharttest__subagent_run tools
    assert "wharttest__memory_upsert" in seen_tools
    assert "wharttest__memory_list" in seen_tools
    assert "wharttest__wakeup_upsert" in seen_tools
    assert "wharttest__wakeup_list" in seen_tools
    assert SUBAGENT_TOOL_NAME in seen_tools

    # Memory and wakeup writes persisted
    mem_items = memory_svc.list_memories(tenant_id="t-1", user_id="u-sop-main")["items"]
    assert any(it["filename"] == "sop_pref.md" for it in mem_items)
    wk_items = wakeup_svc.list_wakeups(tenant_id="t-1", user_id="u-sop-main")["items"]
    assert any(it["name"] == "30 分钟后复盘" and it["triggerType"] == "once" for it in wk_items)

    # Nested subagent card emitted cleanly; no legacy sop_step cards exist any more
    assert any(e.type == "tool.result" and e.data.get("kind") == "subagent" for e in events)
    assert not any(e.data.get("kind") == "sop_step" for e in events)
    fin = next(e for e in events if e.type == "turn.finished")
    assert "30 分钟后提醒" in str(fin.data.get("text"))


@pytest.mark.asyncio
async def test_chat_service_stream_emits_running_and_completed_subagent_cards() -> None:
    ai_gateway = CoreAiGatewayService()
    ai_gateway.save_model(_model_cfg())
    chat_svc = CoreChatService()
    main_sess, _ = chat_svc.ensure_main_session(owner_user_id="u-1", tenant_id="t-1")

    async def _llm_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        msgs = body.get("messages") or []
        sys_text = str(msgs[0].get("content") or "") if msgs else ""
        tool_msgs = [m for m in msgs if m.get("role") == "tool"]

        if "担任「影响面分析员」" in sys_text:
            return _chat_completion_json(content="影响范围：仅涉及登录与令牌刷新模块。")
        if not tool_msgs:
            return _chat_completion_json(
                tool_calls=[
                    {
                        "id": "call_stream_sub",
                        "type": "function",
                        "function": {
                            "name": SUBAGENT_TOOL_NAME,
                            "arguments": json.dumps(
                                {
                                    "role": "影响面分析员",
                                    "task": "分析本次登录改动的影响范围",
                                    "access": "none",
                                },
                                ensure_ascii=False,
                            ),
                        },
                    }
                ]
            )
        return _chat_completion_json(content="汇总：本次改动仅影响登录与令牌刷新模块。")

    runner = DefaultAgentScopeRunner(
        ai_gateway=ai_gateway,
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(_llm_handler)),
    )

    streamed: list[dict[str, Any]] = []
    async for evt in chat_svc.stream_message(
        main_sess["id"],
        {"content": "派个子智能体帮我评估影响范围", "modelConfig": _model_cfg()},
        runner=runner,
        ai_gateway=ai_gateway,
        owner_user_id="u-1",
        tenant_id="t-1",
    ):
        streamed.append(evt)

    tool_events = [e["toolCall"] for e in streamed if e.get("type") == "tool_call"]
    assert len(tool_events) >= 2
    assert tool_events[0]["kind"] == "subagent"
    assert tool_events[0]["status"] == "running"
    assert tool_events[0]["badge"] == "执行中"
    assert tool_events[0]["name"] == "子智能体 · 影响面分析员"
    assert tool_events[-1]["kind"] == "subagent"
    assert tool_events[-1]["status"] == "done"
    assert tool_events[-1]["badge"] == "已完成"
    assert "登录与令牌刷新模块" in str(tool_events[-1]["output"])

    done_evt = next(e for e in streamed if e.get("type") == "done")
    saved_cards = done_evt["assistantMessage"].get("toolCalls") or []
    assert len(saved_cards) == 1
    assert saved_cards[0]["kind"] == "subagent"
    assert saved_cards[0]["status"] == "done"


@pytest.mark.asyncio
async def test_subagent_reply_stream_explicitly_closed_on_break_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WHTEST-982：审批 break 与超时取消路径都必须显式 aclose() reply_stream，不依赖 GC 收尾。"""
    import wharttest_ai.subagent_tools as st
    from agentscope.event import RequireUserConfirmEvent
    from agentscope.message import ToolCallBlock

    async def _drive(*, hang: bool, timeout_seconds: float) -> tuple[str, dict[str, bool]]:
        tracker = {"aclose_called": False, "gen_closed": False}

        class _Proxy:
            def __init__(self, agen: Any) -> None:
                self._agen = agen

            def __aiter__(self) -> _Proxy:
                return self

            async def __anext__(self) -> Any:
                return await self._agen.__anext__()

            async def aclose(self) -> None:
                tracker["aclose_called"] = True
                await self._agen.aclose()

        class _FakeAgent:
            def __init__(self, **_kwargs: Any) -> None:
                pass

            def reply_stream(self, _msg: Any, yield_final_msg: bool = False) -> _Proxy:
                async def _gen() -> Any:
                    try:
                        if hang:
                            # 模拟无响应流：由 wait_for 在 timeout_seconds 后取消，绝不真正等满。
                            await asyncio.sleep(3600)
                            yield
                        else:
                            yield RequireUserConfirmEvent(
                                reply_id="r1",
                                tool_calls=[
                                    ToolCallBlock(id="c1", name="wharttest__demo_write", input="{}")
                                ],
                            )
                            # break 后生成器挂起在此，等待显式 aclose 收尾。
                            yield RequireUserConfirmEvent(reply_id="r2", tool_calls=[])
                    finally:
                        tracker["gen_closed"] = True

                return _Proxy(_gen())

        monkeypatch.setattr(st, "Agent", _FakeAgent)
        tools = st.build_subagent_tools(
            native_session_id="s-982",
            chat_model=object(),  # reply_stream 已被替身接管，模型不会被真正调用
            model_cfg={"modelId": "m-982", "name": "M982"},
            budget=st.SubagentTurnBudget(timeout_seconds=timeout_seconds),
        )
        result = await tools[0].handler(
            st.SubagentRunInput(role="核查员", task="核查任务", access="none")
        )
        return result, tracker

    # 1. 审批 break：必须显式 aclose（旧实现把生成器挂起交给 GC）。
    result, tracker = await _drive(hang=False, timeout_seconds=120.0)
    assert tracker["aclose_called"] is True
    assert tracker["gen_closed"] is True
    assert "需人工审批" in result

    # 2. 超时取消：同样显式 aclose，且返回可读超时说明。
    result2, tracker2 = await _drive(hang=True, timeout_seconds=0.05)
    assert tracker2["aclose_called"] is True
    assert "超时" in result2


@pytest.mark.asyncio
async def test_subagent_exposed_dead_branch_removed_governance_intact() -> None:
    """WHTEST-979：subagent 是会话级 extra_tool，平台 MCP exposed 位不适用（死分支已移除，
    不再 fail-open）；可用性仍由 disableSubagent / allowed_tools 治理，审批 DENY 口径不变。"""
    from wharttest_ai import platform_tool_entries

    # 根因前提：subagent 工具从不注册进平台注册表，exposed 检查永不命中。
    assert SUBAGENT_TOOL_NAME not in {str(e.get("name")) for e in platform_tool_entries()}

    class _StubGateway:
        def platform_tools(self) -> list[dict[str, Any]]:
            return [
                {"name": SUBAGENT_TOOL_NAME, "mcpName": SUBAGENT_TOOL_NAME, "exposed": False}
            ]

    runner = DefaultAgentScopeRunner(tool_bus=McpToolBus(), ai_gateway=_StubGateway())

    def _session_input(**meta: Any) -> CreateSessionInput:
        return CreateSessionInput(
            tenant_id="t-1",
            project_id="p-1",
            preset_id="platform-assistant",
            model_profile="gpt-sub-test",
            metadata={"modelConfig": _model_cfg(), "requester": "u-admin", **meta},
        )

    session = await runner.create_session(_session_input())
    try:
        # exposed=False 不再误拦会话级 subagent（旧死分支会返回 False）。
        assert session._allow_subagent_for_turn(None) is True
        assert session._allow_subagent_for_turn([SUBAGENT_TOOL_NAME]) is True
        assert session._allow_subagent_for_turn(["wharttest__other"]) is False
    finally:
        await session.close()

    session2 = await runner.create_session(_session_input(disableSubagent=True))
    try:
        assert session2._allow_subagent_for_turn(None) is False
    finally:
        await session2.close()

    session3 = await runner.create_session(_session_input(proactiveReadonly=True))
    try:
        assert session3._allow_subagent_for_turn(None) is False
    finally:
        await session3.close()


def test_subagent_default_unlimited_calls_per_turn_and_env_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """默认单轮不限总调用次数（0），并发仍保持 8；支持环境变量显式启用上限。"""
    from wharttest_ai.subagent_tools import (
        DEFAULT_SUBAGENT_MAX_CALLS_PER_TURN,
        DEFAULT_SUBAGENT_MAX_CONCURRENCY,
        SUBAGENT_MAX_CALLS_ENV,
        subagent_max_calls_per_turn,
    )

    monkeypatch.delenv(SUBAGENT_MAX_CALLS_ENV, raising=False)
    assert DEFAULT_SUBAGENT_MAX_CONCURRENCY == 8
    assert DEFAULT_SUBAGENT_MAX_CALLS_PER_TURN == 0
    assert subagent_max_calls_per_turn() == 0

    budget = SubagentTurnBudget()
    assert budget.max_concurrency == 8
    assert budget.max_calls == 0
    for i in range(1, 21):
        assert budget.try_reserve_call() == i

    monkeypatch.setenv(SUBAGENT_MAX_CALLS_ENV, "3")
    assert subagent_max_calls_per_turn() == 3
    capped = SubagentTurnBudget()
    assert capped.max_calls == 3
    assert [capped.try_reserve_call() for _ in range(4)] == [1, 2, 3, None]

    monkeypatch.setenv(SUBAGENT_MAX_CALLS_ENV, "0")
    assert subagent_max_calls_per_turn() == 0
    monkeypatch.setenv(SUBAGENT_MAX_CALLS_ENV, "invalid")
    assert subagent_max_calls_per_turn() == 0


@pytest.mark.asyncio
async def test_stream_message_emits_live_usage_and_ignores_subagent_context_overwrite() -> None:
    """主会话多步 ReAct 每次模型调用后实时推送 SSE usage（含真实上下文占比）；子智能体小请求不得覆盖主会话占用。"""
    model_cfg = {**_model_cfg(), "contextWindow": "100K"}
    ai_gateway = CoreAiGatewayService()
    ai_gateway.save_model(model_cfg)
    chat_svc = CoreChatService()
    main_sess, _ = chat_svc.ensure_main_session(owner_user_id="u-live", tenant_id="t-1")

    async def _llm_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        msgs = body.get("messages") or []
        sys_text = str(msgs[0].get("content") or "") if msgs else ""
        tool_msgs = [m for m in msgs if m.get("role") == "tool"]

        if "担任「子调研员」" in sys_text:
            # 子智能体上下文很小（2K），绝不能覆盖主会话的 35K / 62K 占用
            return _chat_completion_json(
                content="子调研结论：接口正常。",
                prompt_tokens=2000,
                completion_tokens=300,
            )
        if not tool_msgs:
            return _chat_completion_json(
                tool_calls=[
                    {
                        "id": "call_live_sub",
                        "type": "function",
                        "function": {
                            "name": SUBAGENT_TOOL_NAME,
                            "arguments": json.dumps(
                                {"role": "子调研员", "task": "核查接口", "access": "none"},
                                ensure_ascii=False,
                            ),
                        },
                    }
                ],
                prompt_tokens=35000,
                completion_tokens=500,
            )
        return _chat_completion_json(
            content="已整合子调研结果。",
            prompt_tokens=62000,
            completion_tokens=600,
        )

    runner = DefaultAgentScopeRunner(
        ai_gateway=ai_gateway,
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(_llm_handler)),
    )

    streamed: list[dict[str, Any]] = []
    async for evt in chat_svc.stream_message(
        main_sess["id"],
        {"content": "跑一轮带子智能体的任务", "modelConfig": model_cfg},
        runner=runner,
        ai_gateway=ai_gateway,
        owner_user_id="u-live",
        tenant_id="t-1",
    ):
        streamed.append(evt)

    usage_events = [e["usage"] for e in streamed if e.get("type") == "usage"]
    main_usages = [u for u in usage_events if u.get("source") == "main"]
    sub_usages = [u for u in usage_events if u.get("source") == "subagent"]

    assert len(main_usages) == 2
    assert main_usages[0]["contextUsedTokensK"] == 35.0
    assert main_usages[0]["contextCapacityK"] == 100.0
    assert main_usages[0]["contextPercent"] == 35
    assert main_usages[1]["contextUsedTokensK"] == 62.0
    assert main_usages[1]["contextPercent"] == 62

    assert len(sub_usages) == 1
    assert sub_usages[0]["inputTokens"] == 2000
    assert "contextUsedTokensK" not in sub_usages[0]
    assert "contextPercent" not in sub_usages[0]

    # get_context_window 同样反映主会话真实 62K / 100K = 62%，未被子智能体 2K 覆盖
    ctx_win = chat_svc.get_context_window(
        session_id=main_sess["id"],
        model=model_cfg["modelId"],
        ai_gateway=ai_gateway,
        owner_user_id="u-live",
        tenant_id="t-1",
    )
    assert ctx_win["usedTokensK"] == 62.0
    assert ctx_win["percent"] == 62
