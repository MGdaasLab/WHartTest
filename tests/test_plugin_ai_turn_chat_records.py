"""Plugin AI turn chat recording: terminal states stay readable, never blank or half-truthful.

The AI conversation renders plugin turns (generation batches / page `host.ai.complete` calls)
the same way as ordinary chat messages. These tests pin `finish_plugin_ai_turn` so a turn
that stopped / failed after partial output carries the main-chat stop reason fields, an error
before output carries the failure text, and a completed-but-textless tool turn never leaves an
empty assistant bubble.
"""

from __future__ import annotations

from typing import Any

from wharttest_services.chat import CoreChatService


def _begin(chat: CoreChatService, title: str = "用例生成 · REQ-0001") -> dict[str, Any]:
    return chat.begin_plugin_ai_turn(
        title=title,
        user_content="请生成用例",
        plugin_id="com.wharttest.test-cases",
        owner_user_id="u-1",
        tenant_id="t-1",
        project_id="p-1",
        layer="project",
        model_name="M",
        model_id="m-1",
    )


def _finish(chat: CoreChatService, started: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    return chat.finish_plugin_ai_turn(
        started["session"]["id"],
        assistant_msg_id=started["assistantMessage"]["id"],
        owner_user_id="u-1",
        tenant_id="t-1",
        project_id="p-1",
        model_name="M",
        model_id="m-1",
        **kwargs,
    )


def test_partial_error_is_recorded_as_stopped_with_error_reason() -> None:
    chat = CoreChatService()
    started = _begin(chat)
    finished = _finish(
        chat,
        started,
        assistant_content="我先读取需求，然后开始创建用例。",
        tool_calls=[{"name": "新建用例", "status": "done"}],
        status="error",
        error_message="上游连接被重置",
    )
    reply = finished["assistantMessage"]
    assert reply["status"] == "stopped"
    assert reply["tag"] == "已停止"
    assert reply["content"] == "我先读取需求，然后开始创建用例。"
    assert reply["stopReason"] == "error"
    assert "上游连接被重置" in reply["stopDetail"]
    assert [m["role"] for m in finished["session"]["messages"]] == ["user", "assistant"]


def test_error_before_output_records_failure_message_and_tag() -> None:
    chat = CoreChatService()
    started = _begin(chat)
    reply = _finish(
        chat,
        started,
        assistant_content="",
        status="error",
        error_message="网关超时",
    )["assistantMessage"]
    assert reply["status"] == "error"
    assert reply["tag"] == "调用异常"
    assert reply["content"] == "调用失败：网关超时"
    assert "stopReason" not in reply


def test_explicit_stop_reason_and_detail_ride_along() -> None:
    chat = CoreChatService()
    started = _begin(chat)
    reply = _finish(
        chat,
        started,
        assistant_content="已写 2 条…",
        status="stopped",
        stop_reason="max_iters",
        stop_detail="48",
    )["assistantMessage"]
    assert reply["status"] == "stopped"
    assert reply["tag"] == "已停止"
    assert reply["stopReason"] == "max_iters"
    assert reply["stopDetail"] == "48"


def test_empty_completed_reply_gets_readable_fallback() -> None:
    chat = CoreChatService()
    started = _begin(chat)
    with_tools = _finish(
        chat,
        started,
        assistant_content="",
        tool_calls=[{"name": "新建用例", "status": "done"}],
        status="done",
    )["assistantMessage"]
    assert with_tools["content"] == "已完成本轮操作。"
    assert with_tools["toolCalls"][0]["name"] == "新建用例"

    plain = _begin(chat, "AI 优化用例 · TC-0001")
    without_tools = _finish(chat, plain, assistant_content="", status="done")["assistantMessage"]
    assert without_tools["content"] == "模型未返回文字内容。"


def test_user_stop_with_no_output_still_records_stopped_message() -> None:
    chat = CoreChatService()
    started = _begin(chat)
    reply = _finish(chat, started, assistant_content="", status="stopped")["assistantMessage"]
    assert reply["status"] == "stopped"
    assert reply["tag"] == "已停止"
    assert reply["content"] == ""


# ---------- end-to-end-ish plugin turn into the real chat service ----------


class _ScriptedSession:
    def __init__(self, script: list[Any]) -> None:
        self.script = list(script)
        self.closed = False

    async def run_turn(self, _turn_input: Any):
        for evt in self.script:
            yield evt

    async def close(self) -> None:
        self.closed = True


class _ScriptedRunner:
    def __init__(self, scripts: list[list[Any]]) -> None:
        self.scripts = [list(script) for script in scripts]
        self.created: list[_ScriptedSession] = []

    async def create_session(self, _session_input: Any) -> _ScriptedSession:
        session = _ScriptedSession(self.scripts[len(self.created)])
        self.created.append(session)
        return session


class _Runtime:
    def __init__(self, chat: CoreChatService, runner: _ScriptedRunner) -> None:
        from types import SimpleNamespace

        self.agent_runner = runner
        self.core = SimpleNamespace(
            chat=chat,
            ai_gateway=SimpleNamespace(record_ai_usage=lambda **_kw: None),
        )
        self.persisted: list[str] = []

    async def persist_state_async(self, *, only: str = "") -> None:
        self.persisted.append(only)


def _turn_setup(title: str) -> Any:
    from types import SimpleNamespace

    from wharttest_contracts import CreateSessionInput
    from wharttest_server.plugin_ai_service import PluginAiTurnSetup

    return PluginAiTurnSetup(
        plugin_id="com.wharttest.test-cases",
        tenant_id="t-1",
        user_id="u-1",
        project_id="p-1",
        prompt="请生成用例",
        plugin_manifest=None,
        model_cfg={"id": "m-1", "name": "M", "modelId": "m-1"},
        effective_cfg={"id": "m-1", "name": "M", "modelId": "m-1"},
        limits=SimpleNamespace(max_prompt_chars=30000),
        max_tokens=1024,
        allowed_read_tools=[],
        tools_enabled=False,
        job_tools=[],
        session_input=CreateSessionInput(
            tenant_id="t-1",
            project_id="p-1",
            preset_id="plugin-bridge",
            model_profile="m-1",
            mcp_tools=[],
            metadata={},
        ),
        model_display="M",
        target_model_id="m-1",
        host_tool_scope={"tenantId": "t-1", "projectId": "p-1", "userId": "u-1"},
        record_to_chat=True,
        session_title=title,
        raw_user_msg="【用户提示词】请生成用例",
        req_session_id=None,
        owner_display_name="Tester",
    )


def test_two_items_produce_two_complete_dedicated_sessions_with_no_extras() -> None:
    import asyncio
    from types import SimpleNamespace

    from wharttest_server.chat_turn_hub import ChatTurnHub
    from wharttest_server.plugin_ai_service import run_plugin_ai_turn

    chat = CoreChatService()
    runner = _ScriptedRunner(
        [
            [
                SimpleNamespace(type="text.delta", data={"delta": "REQ-0001 用例已生成"}),
                SimpleNamespace(type="usage", data={"inputTokens": 3, "outputTokens": 2, "totalTokens": 5}),
            ],
            [
                SimpleNamespace(type="text.delta", data={"delta": "REQ-0002 用例已生成"}),
                SimpleNamespace(type="usage", data={"inputTokens": 3, "outputTokens": 2, "totalTokens": 5}),
            ],
        ]
    )
    rt = _Runtime(chat, runner)
    hub = ChatTurnHub()

    async def _run() -> None:
        await run_plugin_ai_turn(rt, _turn_setup("用例生成 · REQ-0001"), turn_hub=hub)
        await run_plugin_ai_turn(rt, _turn_setup("用例生成 · REQ-0002"), turn_hub=hub)

    asyncio.run(_run())
    sessions = list(chat._sessions)
    assert [s["title"] for s in sessions] == ["用例生成 · REQ-0002", "用例生成 · REQ-0001"]
    for sess, expected in zip(sessions, ("REQ-0002 用例已生成", "REQ-0001 用例已生成"), strict=True):
        assert [m["role"] for m in sess["messages"]] == ["user", "assistant"]
        reply = sess["messages"][1]
        assert reply["content"] == expected
        assert reply.get("status") in (None, "")
        assert sess.get("sourcePlugin") == "com.wharttest.test-cases"
    # begin persisted the prompt; finishing each turn persisted the terminal snapshot too.
    assert rt.persisted.count("chat") == 4


def test_retry_attempt_session_is_removed_and_only_final_reply_remains() -> None:
    import asyncio
    from types import SimpleNamespace

    import pytest
    from wharttest_contracts import ServiceError
    from wharttest_server.chat_turn_hub import ChatTurnHub
    from wharttest_server.plugin_ai_service import run_plugin_ai_turn

    chat = CoreChatService()
    runner = _ScriptedRunner(
        [
            [
                SimpleNamespace(type="text.delta", data={"delta": "半截输出"}),
                SimpleNamespace(type="error", data={"message": "上游连接被重置"}),
            ],
            [
                SimpleNamespace(type="text.delta", data={"delta": "最终完整回复"}),
            ],
        ]
    )
    rt = _Runtime(chat, runner)
    hub = ChatTurnHub()
    title = "用例生成 · REQ-0001"

    async def _run() -> str:
        with pytest.raises(ServiceError) as exc_info:
            await run_plugin_ai_turn(rt, _turn_setup(title), turn_hub=hub)
        failed_session_id = str(getattr(exc_info.value, "chat_session_id", ""))
        assert failed_session_id
        # Runner's transient-retry cleanup removes the failed attempt's chat turn.
        await chat.delete_session_async(
            failed_session_id, owner_user_id="u-1", tenant_id="t-1"
        )
        assert list(chat._sessions) == []
        await run_plugin_ai_turn(rt, _turn_setup(title), turn_hub=hub)
        return failed_session_id

    failed_session_id = asyncio.run(_run())
    sessions = list(chat._sessions)
    assert len(sessions) == 1
    assert sessions[0]["id"] != failed_session_id
    assert [m["role"] for m in sessions[0]["messages"]] == ["user", "assistant"]
    assert sessions[0]["messages"][1]["content"] == "最终完整回复"
    assert "半截输出" not in str(sessions[0]["messages"])
