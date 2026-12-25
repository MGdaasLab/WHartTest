from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest
from agentscope.model import AnthropicChatModel, ChatModelBase, OpenAIChatModel, OpenAIResponseModel
from wharttest_ai.models import build_chat_model, resolve_chat_request_url
from wharttest_ai.runtime import DefaultAgentScopeRunner
from wharttest_contracts import CreateSessionInput, TurnInput
from wharttest_server import PlatformRuntime, create_app
from wharttest_server.asgi_client import AsgiTestClient
from wharttest_services import ai_gateway as ai_gateway_module
from wharttest_services.chat import MAX_AGENT_ITERS, CoreChatService


def _base_model(mid: str, name: str, **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": mid,
        "name": name,
        "provider": "DeepSeek",
        "vendor": "openai-completions",
        "modelId": f"{mid}-v1",
        "modelType": "chat",
        "baseUrl": "https://api.example.test/v1",
        "apiKey": "sk-secret-1234567890",
        "contextWindow": "128K",
        "enabled": True,
        "reasoningLevels": ["off", "low", "medium", "high"],
        "defaultReasoningLevel": "medium",
    }
    body.update(overrides)
    return body


def test_providers_presets_and_advanced_model_fields_persistence_and_masking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        pool = client.get("/api/v1/ai/models").json()
        for provider in ("DeepSeek", "OpenAI", "Anthropic", "Google Gemini", "Moonshot", "Zhipu", "Volcengine", "MiniMax", "OpenRouter", "SiliconFlow", "Ollama", "vLLM"):
            assert provider in pool["providers"]

        preset = client.post("/api/v1/ai/models/pull-levels", json={"provider": "Google Gemini"}).json()
        assert preset["protocol"] == "openai-completions"
        assert preset["contextWindow"] == "1M"
        assert preset["maxOutputLimit"] == 1_000_000
        assert "minimal" in preset["levels"]

        # Create backup chat model (omitting maxOutput -> defaults to safe 8192) + embedding model
        r_backup = client.post("/api/v1/ai/models", json=_base_model("backup-chat", "Backup Chat"))
        assert r_backup.status_code == 200
        assert r_backup.json()["maxOutput"] == 8192
        r_shorthand = client.post(
            "/api/v1/ai/models",
            json=_base_model("shorthand-chat", "Shorthand Chat", contextWindow="1M", maxOutput="128K"),
        )
        assert r_shorthand.status_code == 200
        assert r_shorthand.json()["maxOutput"] == 128_000
        r_embed = client.post(
            "/api/v1/ai/models",
            json=_base_model(
                "embed-1",
                "Embed One",
                modelType="embedding",
                reasoningLevels=[],
                defaultReasoningLevel=None,
            ),
        )
        assert r_embed.status_code == 200
        assert r_embed.json()["reasoningLevels"] == []
        assert r_embed.json()["defaultReasoningLevel"] is None

        # Create primary model with all advanced settings & custom headers
        r_primary = client.post(
            "/api/v1/ai/models",
            json=_base_model(
                "primary-chat",
                "Primary Chat",
                vendor="openai-responses",
                temperature=0.7,
                topP=0.9,
                maxOutput=16384,
                timeout=120,
                concurrency=4,
                stream=False,
                fallbackEnabled=True,
                fallbackModel="backup-chat",
                systemPrompt="你是严谨的测试助手。",
                supportsVision=True,
                supportsTools=False,
                customHeaders={"X-Tenant-Token": "tok-super-secret-9999", "X-Env": "staging-001"},
            ),
        )
        assert r_primary.status_code == 200
        saved = r_primary.json()
        assert saved["temperature"] == 0.7
        assert saved["topP"] == 0.9
        assert saved["maxOutput"] == 16384
        assert saved["timeout"] == 120
        assert saved["concurrency"] == 4
        assert saved["stream"] is False
        assert saved["fallbackEnabled"] is True
        assert saved["fallbackModel"] == "backup-chat"
        assert saved["systemPrompt"] == "你是严谨的测试助手。"
        assert saved["supportsVision"] is True
        assert saved["supportsTools"] is False
        # Plaintext secrets MUST never appear in responses
        assert "apiKey" not in saved
        assert "customHeaders" not in saved
        assert saved["hasApiKey"] is True
        assert saved["customHeaderNames"] == ["X-Env", "X-Tenant-Token"]
        assert "tok-super-secret-9999" not in str(saved)
        assert saved["customHeadersMasked"]["X-Tenant-Token"].endswith("9999")

        # Partial update (toggle enabled) MUST preserve all advanced fields & customHeaders
        r_toggle = client.put("/api/v1/ai/models/primary-chat", json={"enabled": False})
        assert r_toggle.status_code == 200
        toggled = r_toggle.json()
        assert toggled["enabled"] is False
        assert toggled["temperature"] == 0.7
        assert toggled["systemPrompt"] == "你是严谨的测试助手。"
        assert toggled["supportsVision"] is True
        assert toggled["supportsTools"] is False
        assert toggled["customHeaderNames"] == ["X-Env", "X-Tenant-Token"]

        # Edit with blank value for existing header preserves stored value; omitting X-Env deletes it
        r_keep = client.put(
            "/api/v1/ai/models/primary-chat",
            json={"enabled": True, "customHeaders": {"X-Tenant-Token": "", "X-Trace": "trace-abc"}},
        )
        assert r_keep.status_code == 200
        assert r_keep.json()["customHeaderNames"] == ["X-Tenant-Token", "X-Trace"]
        internal = rt.core.ai_gateway._models["primary-chat"]["customHeaders"]
        assert internal["X-Tenant-Token"] == "tok-super-secret-9999"
        assert internal["X-Trace"] == "trace-abc"
        assert "X-Env" not in internal

        # Operation logs must redact customHeaders values & apiKey
        oplogs = client.get("/api/v1/security/oplogs").json()["items"]
        raw_oplogs = str(oplogs)
        assert "tok-super-secret-9999" not in raw_oplogs
        assert "sk-secret-1234567890" not in raw_oplogs

        # Deleting the fallback target clears dangling reference on primary
        r_del = client.delete("/api/v1/ai/models/backup-chat")
        assert r_del.status_code == 200
        after_pool = {m["id"]: m for m in client.get("/api/v1/ai/models").json()["items"]}
        assert after_pool["primary-chat"]["fallbackEnabled"] is False
        assert after_pool["primary-chat"]["fallbackModel"] is None


def test_model_config_validation_rejects_invalid_params_and_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        assert client.post("/api/v1/ai/models", json=_base_model("chat-a", "Chat A")).status_code == 200
        assert (
            client.post(
                "/api/v1/ai/models",
                json=_base_model("embed-a", "Embed A", modelType="embedding", reasoningLevels=[]),
            ).status_code
            == 200
        )

        bad_payloads = [
            _base_model("bad-1", "Bad Temp", temperature=2.5),
            _base_model("bad-2", "Bad TopP", topP=0.0),
            _base_model("bad-3", "Bad MaxOut", maxOutput=0),
            _base_model("bad-3b", "Bad MaxOut Str", maxOutput="abc"),
            _base_model("bad-3c", "Bad MaxOut Exceeds Context", maxOutput="2M"),
            _base_model("bad-3d", "Bad MaxOut Global Overflow", contextWindow="20M", maxOutput="20M"),
            _base_model("bad-4", "Bad Timeout Low", timeout=2),
            _base_model("bad-4b", "Bad Timeout High", timeout=3601),
            _base_model("bad-5", "Bad Concurrency Low", concurrency=0),
            _base_model("bad-5b", "Bad Concurrency High", concurrency=1025),
            _base_model("bad-6", "Self Fallback", fallbackEnabled=True, fallbackModel="bad-6"),
            _base_model("bad-7", "Missing Fallback", fallbackEnabled=True, fallbackModel="nonexistent"),
            _base_model("bad-8", "Cross Type Fallback", fallbackEnabled=True, fallbackModel="embed-a"),
            _base_model("bad-9", "Bad Header Key", customHeaders={"Bad Key": "val"}),
            _base_model("bad-10", "CRLF Injection", customHeaders={"X-Test": "abc\r\nX-Evil: 1"}),
            _base_model("bad-11", "Empty New Header", customHeaders={"X-Empty": ""}),
        ]
        for body in bad_payloads:
            res = client.post("/api/v1/ai/models", json=body)
            assert res.status_code == 400, f"expected 400 for {body['id']}, got {res.status_code}: {res.text}"


def test_model_max_iters_saved_echoed_and_consumed_by_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """模型配置 maxIters（每轮最大步数）：可选、1–100000（WHTEST-1218）；留空沿用 MAX_AGENT_ITERS（10000），回合侧优先消费，Plugin Builder 至少 12。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    rt = PlatformRuntime()
    app = create_app(rt)
    gw = rt.core.ai_gateway

    def turn_max_iters(model_cfg: dict[str, Any], **ctx_extra: Any) -> int:
        ctx: dict[str, Any] = {
            "model_cfg": model_cfg,
            "system_prompt": "hi",
            "history": [],
            "thinking_level": "off",
            "sender_name": "Custom",
            "user_sender": "u-admin",
            "target_model_id": str(model_cfg.get("id") or "default"),
            "sess": {"id": "s-1"},
            **ctx_extra,
        }
        sess_input = CoreChatService._build_session_input(
            ctx,
            stream=False,
            tenant_id="t-1",
            project_id="p-1",
            owner_user_id="u-admin",
        )
        return int(sess_input.metadata["maxIters"])

    with AsgiTestClient(app) as client:
        # 1. 不带字段：不写死值（回显 null），回合 maxIters 仍是 MAX_AGENT_ITERS —— 与写死常量时一致
        r_default = client.post("/api/v1/ai/models", json=_base_model("iters-default", "Iters Default"))
        assert r_default.status_code == 200
        assert r_default.json()["maxIters"] is None
        assert turn_max_iters(gw._models["iters-default"]) == MAX_AGENT_ITERS == 10000
        # 老快照：记录里根本没有这个键 —— 列表回显 null，回合仍回退缺省
        del gw._models["iters-default"]["maxIters"]
        assert turn_max_iters(gw._models["iters-default"]) == 10000
        legacy = {m["id"]: m for m in client.get("/api/v1/ai/models").json()["items"]}["iters-default"]
        assert legacy["maxIters"] is None

        # 2. 合法值：create 回显 → list 回显 → 局部更新保留 → 改值 → 显式 null 清掉
        r_saved = client.post("/api/v1/ai/models", json=_base_model("iters-20", "Iters 20", maxIters=20))
        assert r_saved.status_code == 200
        assert r_saved.json()["maxIters"] == 20
        assert {m["id"]: m for m in client.get("/api/v1/ai/models").json()["items"]}["iters-20"]["maxIters"] == 20
        assert turn_max_iters(gw._models["iters-20"]) == 20
        r_toggle = client.put("/api/v1/ai/models/iters-20", json={"enabled": False})
        assert r_toggle.status_code == 200
        assert r_toggle.json()["maxIters"] == 20
        r_updated = client.put("/api/v1/ai/models/iters-20", json={"maxIters": "12"})
        assert r_updated.status_code == 200
        assert r_updated.json()["maxIters"] == 12
        assert turn_max_iters(gw._models["iters-20"]) == 12
        r_clear = client.put("/api/v1/ai/models/iters-20", json={"maxIters": None})
        assert r_clear.status_code == 200
        assert r_clear.json()["maxIters"] is None
        assert turn_max_iters(gw._models["iters-20"]) == 10000

        # 边界 1 / 100000 可保存（WHTEST-1218：上限由 200 放大到 100000）；快照里越界或认不出的值由回合侧
        # 夹回 1–100000 / 回退缺省
        assert client.post("/api/v1/ai/models", json=_base_model("iters-1", "Iters 1", maxIters=1)).json()["maxIters"] == 1
        r_max = client.post("/api/v1/ai/models", json=_base_model("iters-100000", "Iters 100000", maxIters=100000))
        assert r_max.json()["maxIters"] == 100000
        assert turn_max_iters({**gw._models["iters-20"], "maxIters": 100001}) == 100000
        assert turn_max_iters({**gw._models["iters-20"], "maxIters": "abc"}) == 10000

        # 3. Plugin Builder 模式：配 5 仍至少 12，配 20 用 20
        assert turn_max_iters({**gw._models["iters-20"], "maxIters": 5}, plugin_builder_mode=True) == 12
        assert turn_max_iters({**gw._models["iters-20"], "maxIters": 20}, plugin_builder_mode=True) == 20

        # 4. 非法值保存即拒绝：400 invalid_model_param（带 field 供前端映射），且不落库
        for label, bad in (
            ("zero", 0),
            ("neg", -3),
            ("over", 100001),
            ("str", "abc"),
            ("float", 8.5),
            ("bool", True),
        ):
            res = client.post(
                "/api/v1/ai/models",
                json=_base_model(f"iters-bad-{label}", f"Bad Iters {label}", maxIters=bad),
            )
            assert res.status_code == 400, f"expected 400 for maxIters={bad!r}, got {res.status_code}: {res.text}"
            assert res.json()["code"] == "invalid_model_param"
            assert res.json()["data"] == {"field": "maxIters"}
        assert not any(mid.startswith("iters-bad-") for mid in gw._models)


def test_protocol_probes_and_custom_header_host_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    calls: list[dict[str, Any]] = []

    def _fake_http(
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> tuple[int, str]:
        calls.append({"method": method, "url": url, "headers": dict(headers or {}), "body": json_body, "timeout": timeout})
        return 200, '{"ok": true}'

    monkeypatch.setattr(ai_gateway_module, "_http_request", _fake_http)

    rt = PlatformRuntime()
    app = create_app(rt)
    with AsgiTestClient(app) as client:
        client.post(
            "/api/v1/ai/models",
            json=_base_model(
                "anth-1",
                "Claude",
                provider="Anthropic",
                vendor="anthropic",
                modelId="claude-sonnet-4-20260514",
                baseUrl="https://api.anthropic.com/v1",
                customHeaders={"X-Corp-Key": "corp-secret"},
            ),
        )
        r1 = client.post("/api/v1/ai/models/anth-1/test")
        assert r1.status_code == 200 and r1.json()["ok"] is True
        assert calls[-1]["url"] == "https://api.anthropic.com/v1/messages"
        assert calls[-1]["headers"]["x-api-key"] == "sk-secret-1234567890"
        assert calls[-1]["headers"]["X-Corp-Key"] == "corp-secret"

        # Draft test pointing at a DIFFERENT host must NOT reuse saved customHeaders or apiKey!
        r_diff = client.post(
            "/api/v1/ai/models/test",
            json={
                "id": "anth-1",
                "vendor": "openai-responses",
                "modelId": "gpt-5",
                "baseUrl": "https://other-host.example/v1",
                "apiKey": "sk-new-key",
                "customHeaders": {"X-Corp-Key": ""},
            },
        )
        assert r_diff.status_code == 200 and r_diff.json()["ok"] is True
        assert calls[-1]["url"] == "https://other-host.example/v1/responses"
        assert "X-Corp-Key" not in calls[-1]["headers"]
        assert calls[-1]["body"] == {"model": "gpt-5", "input": "hi", "max_output_tokens": 16}

        # Embedding model probes /embeddings
        r_emb = client.post(
            "/api/v1/ai/models/test",
            json={
                "modelType": "embedding",
                "modelId": "text-embedding-3-small",
                "baseUrl": "https://embed.example/v1",
                "apiKey": "sk-emb",
            },
        )
        assert r_emb.status_code == 200 and r_emb.json()["ok"] is True
        assert calls[-1]["url"] == "https://embed.example/v1/embeddings"
        assert calls[-1]["body"] == {"model": "text-embedding-3-small", "input": "hi"}


def test_build_chat_model_protocols_headers_and_stream_setting() -> None:
    resp_cfg = _base_model(
        "oai-resp",
        "GPT-5",
        provider="OpenAI",
        vendor="openai-responses",
        modelId="gpt-5",
        baseUrl="https://api.openai.com/v1",
        defaultReasoningLevel="max",
        customHeaders={"X-Gateway": "gw-1"},
    )
    resp_model = build_chat_model(resp_cfg, stream=False, thinking_level="max")
    assert isinstance(resp_model, OpenAIResponseModel)
    assert resp_model.client_kwargs["default_headers"] == {"X-Gateway": "gw-1"}
    assert resolve_chat_request_url(resp_cfg) == "https://api.openai.com/v1/responses"

    anth_cfg = _base_model(
        "claude-max",
        "Claude",
        provider="Anthropic",
        vendor="anthropic",
        modelId="claude-sonnet-4-20260514",
        baseUrl="https://api.anthropic.com/v1",
        customHeaders={"X-Anthropic-Beta": "prompt-caching"},
    )
    anth_model = build_chat_model(anth_cfg, thinking_level="max")
    assert isinstance(anth_model, AnthropicChatModel)
    assert anth_model.client_kwargs["default_headers"] == {"X-Anthropic-Beta": "prompt-caching"}
    assert resolve_chat_request_url(anth_cfg) == "https://api.anthropic.com/v1/messages"

    oai_cfg = _base_model(
        "custom-oai",
        "Custom",
        provider="OpenRouter",
        vendor="openai-completions",
        modelId="openai/gpt-5",
        baseUrl="https://openrouter.ai/api/v1",
        customHeaders={"HTTP-Referer": "https://wharttest.local"},
    )
    oai_model = build_chat_model(oai_cfg, thinking_level="high")
    assert isinstance(oai_model, OpenAIChatModel)
    assert oai_model.client_kwargs["default_headers"] == {"HTTP-Referer": "https://wharttest.local"}

    # Chat service respects model stream=False even on streaming turn
    sess_input = CoreChatService._build_session_input(
        {
            "model_cfg": {**oai_cfg, "stream": False},
            "system_prompt": "hi",
            "history": [],
            "thinking_level": "off",
            "sender_name": "Custom",
            "user_sender": "u-admin",
            "target_model_id": "openai/gpt-5",
            "sess": {"id": "s-1"},
        },
        stream=True,
        tenant_id="t-1",
        project_id="p-1",
        owner_user_id="u-admin",
    )
    assert sess_input.metadata["stream"] is False


class _StubModel(ChatModelBase):
    """Minimal ChatModelBase stub that raises or returns scripted text deterministically."""

    def __init__(
        self,
        model_id: str,
        *,
        fail_with: Exception | None = None,
        reply_text: str = "ok",
        on_call_started: asyncio.Event | None = None,
        allow_finish: asyncio.Event | None = None,
        active_counter: dict[str, int] | None = None,
    ) -> None:
        self.model_id = model_id
        self.fail_with = fail_with
        self.reply_text = reply_text
        self.on_call_started = on_call_started
        self.allow_finish = allow_finish
        self.active_counter = active_counter
        self.seen_tools: list[Any] = []

    async def __call__(self, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError

    async def _call_stream(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        if False:
            yield None


class _FakeAgentTarget:
    """Used via monkeypatching _consume_agent_stream to verify runtime concurrency, fallback, and supportsTools."""


@pytest.mark.asyncio
async def test_runtime_supports_tools_concurrency_limit_and_policy_guarded_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    rt = PlatformRuntime()
    gw = rt.core.ai_gateway
    gw.save_model(
        _base_model(
            "backup-ok",
            "Backup OK",
            concurrency=2,
            supportsTools=True,
        )
    )
    gw.save_model(
        _base_model(
            "primary-fail",
            "Primary Fail",
            concurrency=1,
            supportsTools=False,
            fallbackEnabled=True,
            fallbackModel="backup-ok",
        )
    )

    built_models: list[str] = []

    def _model_factory(model_cfg: dict[str, Any], **_: Any) -> ChatModelBase:
        mid = str(model_cfg.get("id") or model_cfg.get("modelId") or "unknown")
        built_models.append(mid)
        return _StubModel(mid)

    runner = DefaultAgentScopeRunner(ai_gateway=gw, model_factory=_model_factory)

    # 1. supportsTools=False disables tools on primary, and primary error triggers fallback to backup-ok
    session = await runner.create_session(
        CreateSessionInput(
            tenant_id="t-1",
            project_id="p-1",
            preset_id="platform-assistant",
            model_profile="primary-fail",
            metadata={"modelConfig": dict(gw._models["primary-fail"])},
        )
    )

    async def _fake_consume(
        self_sess: Any,
        target: Any,
        agent_input: Any,
        *,
        emit_turn_started: bool,
        prompt_for_event: str = "",
    ) -> AsyncIterator[Any]:
        active_id = str((self_sess._active_model_cfg or {}).get("id") or "")
        if active_id == "primary-fail":
            # Verify supportsTools=False stripped all tools from the agent toolkit
            assert await target.toolkit.get_tool_schemas() == []
            raise RuntimeError("primary upstream 503")
        assert len(await target.toolkit.get_tool_schemas()) > 0
        yield self_sess._emit("text.delta", {"delta": f"served-by:{active_id}", "text": f"served-by:{active_id}"})
        yield self_sess._emit("turn.finished", {"status": "completed"})

    monkeypatch.setattr(session.__class__, "_consume_agent_stream", _fake_consume)
    events = [evt async for evt in session.run_turn(TurnInput(prompt="hello"))]
    assert any(evt.type == "text.delta" and evt.data["text"] == "served-by:backup-ok" for evt in events)
    assert built_models == ["primary-fail", "backup-ok"]

    # 2. ProjectPolicy whitelist MUST block fallback to a disallowed model
    policy_session = await runner.create_session(
        CreateSessionInput(
            tenant_id="t-1",
            project_id="p-1",
            preset_id="platform-assistant",
            model_profile="primary-fail",
            metadata={
                "modelConfig": dict(gw._models["primary-fail"]),
                "projectPolicy": {"models": {"mode": "custom", "allowedModelIds": ["primary-fail"]}},
            },
        )
    )
    policy_events = [evt async for evt in policy_session.run_turn(TurnInput(prompt="hello"))]
    assert any(evt.type == "error" and "primary upstream 503" in evt.data["message"] for evt in policy_events)

    # 3. Concurrency limit=1 serializes two concurrent turns on the same model
    in_flight = 0
    max_in_flight = 0
    first_entered = asyncio.Event()
    release_first = asyncio.Event()

    async def _gated_consume(
        self_sess: Any,
        target: Any,
        agent_input: Any,
        *,
        emit_turn_started: bool,
        prompt_for_event: str = "",
    ) -> AsyncIterator[Any]:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            if prompt_for_event == "first":
                first_entered.set()
                await release_first.wait()
            yield self_sess._emit("text.delta", {"delta": prompt_for_event, "text": prompt_for_event})
            yield self_sess._emit("turn.finished", {"status": "completed"})
        finally:
            in_flight -= 1

    monkeypatch.setattr(session.__class__, "_consume_agent_stream", _gated_consume)
    single_slot_cfg = {**gw._models["backup-ok"], "id": "conc-one", "concurrency": 1}
    s1 = await runner.create_session(
        CreateSessionInput(
            tenant_id="t-1",
            project_id="p-1",
            preset_id="platform-assistant",
            model_profile="conc-one",
            metadata={"modelConfig": single_slot_cfg},
        )
    )
    s2 = await runner.create_session(
        CreateSessionInput(
            tenant_id="t-1",
            project_id="p-1",
            preset_id="platform-assistant",
            model_profile="conc-one",
            metadata={"modelConfig": single_slot_cfg},
        )
    )

    async def _drain(sess: Any, prompt: str) -> list[Any]:
        return [e async for e in sess.run_turn(TurnInput(prompt=prompt))]

    t1 = asyncio.create_task(_drain(s1, "first"))
    await first_entered.wait()
    t2 = asyncio.create_task(_drain(s2, "second"))
    # Give event loop a chance to try entering s2; semaphore(1) must keep max_in_flight == 1
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert max_in_flight == 1
    assert not t2.done()
    release_first.set()
    r1_evts, r2_evts = await asyncio.gather(t1, t2)
    assert max_in_flight == 1
    assert any(e.type == "text.delta" and e.data["text"] == "first" for e in r1_evts)
    assert any(e.type == "text.delta" and e.data["text"] == "second" for e in r2_evts)
    await runner.close_all()
