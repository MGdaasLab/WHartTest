"""One-shot model calls（``chat/one_shot.py``，``CONTRACTS-v1 C9`` 的唯一执行层之外的调用方都用它）：成功时收集文本与用量、
一次性会话禁用工具且不流式、输出上限与超时取模型配置、模型未配置 / 不在项目可用范围 / 运行时未就绪 / 调用失败的错误码与静态文案。

全部不联网：多数用例用假的 runner（按脚本吐事件）与假的网关；一条经真实的 AgentScope runner，HTTP 交给
``httpx.MockTransport``，坐实「请求里没有工具、不流式、输出上限就是模型配置里的那一份」。
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from wharttest_contracts import (
    OneShotGenerator,
    OneShotInput,
    OneShotOutput,
    ProjectModelPolicy,
    ProjectPolicy,
    RuntimeEvent,
    ServiceError,
    TurnInput,
)
from wharttest_server import create_app
from wharttest_services.chat import CoreChatService

MODEL = {
    "id": "chat-main",
    "name": "Claude Sonnet 4.5",
    "modelId": "claude-sonnet-4-5",
    "baseUrl": "https://api.example.com/v1",
    "apiKey": "sk-chat",
    "maxOutput": 4096,
    "timeout": 60,
    "fallbackEnabled": True,
    "fallbackModel": "backup",
}
AT = "2026-12-01T00:00:00+00:00"


def _event(kind: str, **data: Any) -> RuntimeEvent:
    return RuntimeEvent(type=kind, session_id="as-sess-1", at=AT, data=data)  # type: ignore[arg-type]


class FakeSession:
    """假的 AgentScope 会话：按脚本吐事件（``("text.delta", {...})`` …），或直接抛 ``boom``。记下每一轮的输入。"""

    def __init__(
        self,
        script: list[tuple[str, dict[str, Any]]] | None = None,
        *,
        boom: Exception | None = None,
        close_boom: Exception | None = None,
    ) -> None:
        self.script = script or []
        self.boom = boom
        self.turns: list[TurnInput] = []
        self.closed = 0
        self.close_boom = close_boom

    async def run_turn(self, turn: TurnInput):
        self.turns.append(turn)
        if self.boom is not None:
            raise self.boom
        for kind, data in self.script:
            yield _event(kind, **data)

    async def close(self) -> None:
        self.closed += 1
        if self.close_boom is not None:
            raise self.close_boom

    async def approve(self, request_id: str, decision: str) -> None: ...

    async def cancel(self) -> None: ...


class FakeRunner:
    def __init__(self, session: FakeSession) -> None:
        self.session = session
        self.inputs: list[Any] = []

    async def create_session(self, spec: Any) -> FakeSession:
        self.inputs.append(spec)
        return self.session

    async def resume_session(self, native_session_id: str) -> FakeSession:
        return self.session


class FakeGateway:
    """假的 AI 网关：只认 ``llm_chat`` 这条路由；项目白名单（``models.mode = custom``）不含这个模型时解析不出模型。"""

    def __init__(self, model: dict[str, Any] | None) -> None:
        self.model = model
        self.resolves: list[tuple[str, Any, Any]] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def resolve_module_model(self, module_key: str, requested: Any = None, *, project_policy: Any = None):
        self.resolves.append((module_key, requested, project_policy))
        policy = project_policy
        if isinstance(policy, ProjectPolicy) and policy.models.mode == "custom":
            if self.model is None or self.model["id"] not in policy.models.allowed_model_ids:
                return None
        return self.model

    def record_module_call(self, module_key: str, **usage: Any) -> None:
        self.calls.append((module_key, usage))


REPLY = [
    ("text.delta", {"delta": "## 概览\n"}),
    ("usage", {"inputTokens": 120, "outputTokens": 80, "totalTokens": 200}),
    ("text.delta", {"text": "改了三处"}),
    ("turn.finished", {"status": "completed"}),
]
REQUEST = OneShotInput(system_prompt="系统提示", prompt="用户提示")


def _generator(session: FakeSession, gateway: Any, **policy: Any) -> tuple[OneShotGenerator, FakeRunner]:
    runner = FakeRunner(session)
    chat = CoreChatService()
    generate = chat.one_shot_generator(
        runner=runner,  # type: ignore[arg-type]
        ai_gateway=gateway,
        project_policy=ProjectPolicy(**policy),
        tenant_id="t-1",
        project_id="p-1",
    )
    return generate, runner


async def test_one_shot_collects_text_and_usage_from_a_tool_less_non_streaming_session() -> None:
    session = FakeSession(REPLY)
    gateway = FakeGateway(MODEL)
    generate, runner = _generator(session, gateway)

    assert generate.model_key() == "claude-sonnet-4-5"  # 缓存键用模型的 modelId，不是条目 id
    output = await generate(REQUEST)

    assert output == OneShotOutput(
        text="## 概览\n改了三处",
        model_id="claude-sonnet-4-5",
        model_name="Claude Sonnet 4.5",
        input_tokens=120,
        output_tokens=80,
    )
    (spec,) = runner.inputs
    assert spec.preset_id == "platform-assistant" and (spec.tenant_id, spec.project_id) == ("t-1", "p-1")
    assert spec.mcp_tools == [] and spec.model_profile == "claude-sonnet-4-5"
    metadata = spec.metadata
    assert metadata["systemPrompt"] == "系统提示" and metadata["senderName"] == "Claude Sonnet 4.5"
    # 一次性会话：禁用工具、不流式、不思考、最多两轮
    assert (metadata["disableTools"], metadata["stream"], metadata["thinkingLevel"], metadata["maxIters"]) == (
        True,
        False,
        "off",
        2,
    )
    # 输出上限与超时取模型配置（调用方不另设预算）；不走备用降级模型（缓存键与文档里写的模型必须是实际生成的那个）
    config = metadata["modelConfig"]
    assert (config["maxOutput"], config["timeout"]) == (MODEL["maxOutput"], MODEL["timeout"])
    assert "fallbackEnabled" not in config and config["apiKey"] == "sk-chat"
    assert [turn.prompt for turn in session.turns] == ["用户提示"] and session.closed == 1
    # 用量照标题总结那样记到网关，记在「LLM 对话」这条路由名下；模型只解析一次（model_key 与调用共用）
    assert gateway.resolves == [("llm_chat", None, ProjectPolicy())]
    assert gateway.calls == [
        (
            "llm_chat",
            {
                "input_tokens": 120,
                "output_tokens": 80,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "total_tokens": 200,
                "model_name": "Claude Sonnet 4.5",
            },
        )
    ]


async def test_model_key_falls_back_to_the_entry_id_and_the_call_records_usage_per_step() -> None:
    session = FakeSession(
        [
            ("usage", {"inputTokens": 10, "outputTokens": 5}),
            ("text.delta", {"delta": "A"}),
            ("usage", {"inputTokens": 7, "outputTokens": 3, "cacheReadTokens": 4}),
            ("text.delta", {"delta": "B"}),
        ]
    )
    gateway = FakeGateway({"id": "local-1", "baseUrl": "http://localhost:11434", "apiKey": ""})
    generate, _ = _generator(session, gateway)  # 没有 modelId / name 的本地无密钥端点

    assert generate.model_key() == "local-1"
    output = await generate(REQUEST)

    assert (output.text, output.model_name, output.input_tokens, output.output_tokens) == ("AB", "local-1", 17, 8)
    assert gateway.calls[0][1]["cache_read_tokens"] == 4 and gateway.calls[0][1]["total_tokens"] == 25


async def test_a_model_outside_the_project_allowlist_is_unavailable_before_any_call() -> None:
    session = FakeSession(REPLY)
    gateway = FakeGateway(MODEL)
    closed = ProjectPolicy(models=ProjectModelPolicy(mode="custom", allowed_model_ids=["another-model"]))
    generate, runner = _generator(session, gateway, models=closed.models)

    with pytest.raises(ServiceError) as denied:
        generate.model_key()
    with pytest.raises(ServiceError) as denied_call:
        await generate(REQUEST)

    for exc_info in (denied, denied_call):
        assert (exc_info.value.code, exc_info.value.http_status, exc_info.value.message) == (
            "one_shot_model_unavailable",
            400,
            "请先配置可用的对话模型或 API Key",
        )
    assert (runner.inputs, session.turns, gateway.calls) == ([], [], [])  # 没有模型：一次都不调


@pytest.mark.parametrize("gateway", [None, FakeGateway(None)])
async def test_no_configured_model_is_unavailable(gateway: Any) -> None:
    generate, runner = _generator(FakeSession(REPLY), gateway)

    with pytest.raises(ServiceError) as exc_info:
        generate.model_key()

    assert (exc_info.value.code, exc_info.value.http_status) == ("one_shot_model_unavailable", 400)
    assert runner.inputs == []


@pytest.mark.parametrize(
    "model",
    [
        {**MODEL, "apiKey": ""},  # 远端端点没有密钥
        {**MODEL, "baseUrl": ""},  # 没有地址
    ],
)
async def test_a_model_without_usable_credentials_is_unavailable(model: dict[str, Any]) -> None:
    generate, _ = _generator(FakeSession(REPLY), FakeGateway(model))

    with pytest.raises(ServiceError) as exc_info:
        await generate(REQUEST)

    assert (exc_info.value.code, exc_info.value.http_status) == ("one_shot_model_unavailable", 400)


async def test_a_missing_runtime_is_reported_with_the_existing_code() -> None:
    session = FakeSession(REPLY)
    gateway = FakeGateway(MODEL)
    generate = CoreChatService().one_shot_generator(
        runner=None, ai_gateway=gateway, project_policy=None, tenant_id="t-1", project_id="p-1"
    )

    with pytest.raises(ServiceError) as key_error:
        generate.model_key()
    with pytest.raises(ServiceError) as call_error:
        await generate(REQUEST)
    for exc_info in (key_error, call_error):
        assert (exc_info.value.code, exc_info.value.http_status, exc_info.value.message) == (
            "agent_runner_unavailable",
            503,
            "AgentScope 执行运行时未就绪",
        )
    assert session.turns == [] and gateway.calls == []


@pytest.mark.parametrize(
    "session",
    [
        FakeSession(boom=RuntimeError("连接被拒: https://api.example.com/v1 上游 500")),  # 运行时抛异常
        FakeSession([("text.delta", {"delta": "写到一半"}), ("error", {"code": "llm_error", "message": "sk-chat 上游超时"})]),
        FakeSession([("turn.finished", {"status": "completed"})]),  # 没有输出
        FakeSession([("text.delta", {"delta": "  \n "})]),  # 只有空白
        FakeSession([], close_boom=RuntimeError("close failed")),  # 会话没吐任何事件就结束
    ],
    ids=["raises", "error-event", "empty", "blank", "close-fails"],
)
async def test_failures_and_unusable_output_are_one_shot_failed_with_a_static_message(session: FakeSession) -> None:
    gateway = FakeGateway(MODEL)
    generate, runner = _generator(session, gateway)

    with pytest.raises(ServiceError) as exc_info:
        await generate(REQUEST)

    assert (exc_info.value.code, exc_info.value.http_status, exc_info.value.message) == (
        "one_shot_failed",
        502,
        "一次性模型调用失败或没有返回内容",
    )
    assert exc_info.value.data == {}  # 异常文本不跟着走（它会原样进操作日志）
    assert len(runner.inputs) == 1 and gateway.calls == []  # 失败的调用不记用量
    assert session.closed == 1  # 会话总是被关掉（真 runner 里它占着会话表的名额）


async def test_a_failing_close_does_not_mask_a_usable_reply() -> None:
    session = FakeSession([("text.delta", {"delta": "## 概览\n内容"}), ("usage", {"inputTokens": 3, "outputTokens": 2})])
    session.close_boom = RuntimeError("close failed")
    gateway = FakeGateway(MODEL)
    generate, _ = _generator(session, gateway)

    output = await generate(REQUEST)

    assert (output.text, output.input_tokens) == ("## 概览\n内容", 3)
    assert session.closed == 1 and len(gateway.calls) == 1


async def test_the_generator_leaves_no_state_on_the_chat_service() -> None:
    chat = CoreChatService()
    before = len(chat._sessions)
    session = FakeSession(REPLY)
    generate = chat.one_shot_generator(
        runner=FakeRunner(session),  # type: ignore[arg-type]
        ai_gateway=FakeGateway(MODEL),
        project_policy=None,
        tenant_id="t-1",
        project_id="p-1",
    )

    await generate(REQUEST)
    await generate(REQUEST)

    assert len(chat._sessions) == before  # 一次性会话不进对话服务的会话表
    assert CoreChatService.__module__ == "wharttest_services.chat"  # L1 快照按这个模块名找类


async def test_the_real_runner_sends_no_tools_and_uses_the_model_config_budget() -> None:
    """经真实的 AgentScope runner：请求体里没有工具、不流式，输出上限就是模型配置里的那一个；会话用完即关。"""
    requests: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        requests.append(body)
        return httpx.Response(
            200,
            json={
                "id": "cmpl-1",
                "object": "chat.completion",
                "created": 1,
                "model": body.get("model"),
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "## 概览\n真实 runner 的回包"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 33, "completion_tokens": 11, "total_tokens": 44},
            },
        )

    app = create_app()
    runtime = app.state.runtime
    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    runtime.agent_runner._http_client_factory = lambda: mock_client
    try:
        runtime.core.ai_gateway.save_model({**MODEL, "fallbackEnabled": False, "fallbackModel": None})
        generate = runtime.core.chat.one_shot_generator(
            runner=runtime.agent_runner,
            ai_gateway=runtime.core.ai_gateway,
            project_policy=ProjectPolicy(),
            tenant_id="t-1",
            project_id="p-1",
        )

        output = await generate(REQUEST)
    finally:
        await mock_client.aclose()

    assert output.text == "## 概览\n真实 runner 的回包"
    assert output.model_id == "claude-sonnet-4-5" and output.model_name == "Claude Sonnet 4.5"
    assert (output.input_tokens, output.output_tokens) == (33, 11)
    (request,) = requests
    assert request["stream"] is False and not request.get("tools")
    assert request["max_tokens"] == MODEL["maxOutput"]  # 模型配置里的输出上限，调用方不再覆盖
    # 用完即关：runner 的会话缓存（有界）里留下的这一个已是关闭状态，没有待审批的引用
    (session,) = runtime.agent_runner._sessions.values()
    assert session.closed and runtime.agent_runner._approval_to_session == {}
