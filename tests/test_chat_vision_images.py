from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest
from agentscope.formatter import (
    AnthropicChatFormatter,
    DashScopeChatFormatter,
    OpenAIChatFormatter,
    OpenAIResponseFormatter,
)
from agentscope.message import DataBlock, Msg, TextBlock
from agentscope.model import ChatModelBase
from wharttest_ai.runtime import DefaultAgentScopeRunner, _build_user_msg_content
from wharttest_contracts import CreateSessionInput, RuntimeEvent, TurnInput
from wharttest_server import PlatformRuntime, create_app
from wharttest_server.asgi_client import AsgiTestClient

# Valid minimal 1x1 PNG (67 bytes)
_PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2ZkAAAAASUVORK5CYII="
)
_PNG_B64 = base64.b64encode(_PNG_BYTES).decode("ascii")
_PNG_DATA_URL = f"data:image/png;base64,{_PNG_B64}"


def _model_payload(mid: str, name: str, **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": mid,
        "name": name,
        "provider": "OpenAI",
        "vendor": "openai-completions",
        "modelId": f"{mid}-v1",
        "modelType": "chat",
        "baseUrl": "https://api.example.test/v1",
        "apiKey": "sk-vision-test-123456",
        "contextWindow": "128K",
        "enabled": True,
        "reasoningLevels": ["off", "low", "medium", "high"],
        "defaultReasoningLevel": "medium",
        "supportsVision": False,
    }
    body.update(overrides)
    return body


class _StubModel(ChatModelBase):
    def __init__(self, model_id: str) -> None:
        self.model_id = model_id

    async def __call__(self, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError

    async def _call_stream(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        if False:
            yield None


class _RecordingSession:
    def __init__(self, session_input: CreateSessionInput, log: list[dict[str, Any]]) -> None:
        self.session_input = session_input
        self.log = log
        self.native_session_id = "rec-session-1"

    async def run_turn(self, turn_input: TurnInput) -> AsyncIterator[RuntimeEvent]:
        images = list((turn_input.context or {}).get("images") or [])
        self.log.append(
            {
                "model_id": (self.session_input.metadata.get("modelConfig") or {}).get("id"),
                "prompt": turn_input.prompt,
                "images": images,
                "history": list(self.session_input.metadata.get("history") or []),
            }
        )
        now = datetime.now(UTC).isoformat()
        text = f"seen:{len(images)}"
        yield RuntimeEvent(type="text.delta", session_id=self.native_session_id, at=now, data={"delta": text, "text": text})
        yield RuntimeEvent(
            type="usage",
            session_id=self.native_session_id,
            at=now,
            data={"inputTokens": 12, "outputTokens": 8, "totalTokens": 20},
        )
        yield RuntimeEvent(type="turn.finished", session_id=self.native_session_id, at=now, data={"status": "completed"})

    async def close(self) -> None:
        return None


class _RecordingRunner:
    def __init__(self, log: list[dict[str, Any]]) -> None:
        self.log = log

    async def create_session(self, input: CreateSessionInput) -> _RecordingSession:
        return _RecordingSession(input, self.log)

    async def close_all(self) -> None:
        return None


def test_chat_vision_image_validation_and_persistence(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    rt = PlatformRuntime()
    captured_turns: list[dict[str, Any]] = []
    monkeypatch.setattr(rt, "agent_runner", _RecordingRunner(captured_turns))
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        assert (
            client.post(
                "/api/v1/ai/models",
                json=_model_payload("text-only", "Text Only", supportsVision=False),
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/v1/ai/models",
                json=_model_payload("vision-pro", "Vision Pro", supportsVision=True, isDefault=True),
            ).status_code
            == 200
        )

        # GET /api/v1/ai/models exposes supportsVision accurately
        items_by_id = {m["id"]: m for m in client.get("/api/v1/ai/models?project_scope=true").json()["items"]}
        assert items_by_id["text-only"]["supportsVision"] is False
        assert items_by_id["vision-pro"]["supportsVision"] is True

        sess_id = client.post("/api/v1/chat/sessions", json={"title": "新对话", "autoTitle": True}).json()["id"]

        # 1. Empty text + empty images -> 400
        r_empty = client.post(
            f"/api/v1/chat/sessions/{sess_id}/messages",
            json={"content": "   ", "model": "vision-pro"},
        )
        assert r_empty.status_code == 400

        # 2. Sending image to non-vision model -> 400 vision_not_supported
        r_non_vision = client.post(
            f"/api/v1/chat/sessions/{sess_id}/messages",
            json={
                "content": "看看这张图",
                "model": "text-only",
                "images": [{"name": "a.png", "mediaType": "image/png", "dataUrl": _PNG_DATA_URL}],
            },
        )
        assert r_non_vision.status_code == 400
        assert r_non_vision.json()["code"] == "vision_not_supported"

        # 3. Reject SVG, mismatched magic bytes, corrupt base64, >6 images
        svg_url = "data:image/svg+xml;base64," + base64.b64encode(b"<svg/>").decode("ascii")
        fake_png_url = "data:image/png;base64," + base64.b64encode(b"not-a-png-file").decode("ascii")
        bad_payloads = [
            [{"name": "x.svg", "dataUrl": svg_url}],
            [{"name": "spoof.png", "dataUrl": fake_png_url}],
            [{"name": "broken.png", "dataUrl": "data:image/png;base64,!!!invalid!!!"}],
            [{"name": f"i{i}.png", "dataUrl": _PNG_DATA_URL} for i in range(7)],
        ]
        for imgs in bad_payloads:
            res = client.post(
                f"/api/v1/chat/sessions/{sess_id}/messages",
                json={"content": "check", "model": "vision-pro", "images": imgs},
            )
            assert res.status_code == 400

        # 4. Image-only message on vision model succeeds, persists images & sets auto-title
        r_img_only = client.post(
            f"/api/v1/chat/sessions/{sess_id}/messages",
            json={
                "content": "",
                "model": "vision-pro",
                "images": [{"name": "shot.png", "mediaType": "image/png", "dataUrl": _PNG_DATA_URL}],
            },
        )
        assert r_img_only.status_code == 200
        body = r_img_only.json()
        assert body["userMessage"]["content"] == ""
        assert len(body["userMessage"]["images"]) == 1
        img_meta = body["userMessage"]["images"][0]
        assert img_meta["mediaType"] == "image/png"
        assert img_meta["bytes"] == len(_PNG_BYTES)
        assert "dataUrl" not in img_meta
        assert img_meta["url"] == f"/api/v1/chat/sessions/{sess_id}/images/{img_meta['id']}"
        img_bin = client.get(img_meta["url"])
        assert img_bin.status_code == 200
        assert img_bin.body == _PNG_BYTES
        assert body["assistantMessage"]["content"] == "seen:1"
        assert body["session"]["title"] == "图片对话"
        assert len(captured_turns[-1]["images"]) == 1
        assert captured_turns[-1]["images"][0]["dataUrl"] == _PNG_DATA_URL

        # 5. Follow-up on vision model hydrates image in history on demand
        r_v2 = client.post(
            f"/api/v1/chat/sessions/{sess_id}/messages",
            json={"content": "图里有什么？", "model": "vision-pro"},
        )
        assert r_v2.status_code == 200
        first_hist = captured_turns[-1]["history"][0]
        assert first_hist["role"] == "user"
        assert len(first_hist.get("images") or []) == 1
        assert first_hist["images"][0]["dataUrl"] == _PNG_DATA_URL

        # 6. Switching to non-vision model strips images from history to "[图片]" fallback
        r_text_followup = client.post(
            f"/api/v1/chat/sessions/{sess_id}/messages",
            json={"content": "总结一下", "model": "text-only"},
        )
        assert r_text_followup.status_code == 200
        stripped_hist = captured_turns[-1]["history"][0]
        assert "images" not in stripped_hist
        assert stripped_hist["content"] == "[图片]"

        # 7. Session detail & list return lightweight image references without inline base64
        detail = client.get(f"/api/v1/chat/sessions/{sess_id}").json()
        assert "dataUrl" not in detail["messages"][0]["images"][0]
        assert detail["messages"][0]["images"][0]["url"] == img_meta["url"]
        listed = client.get("/api/v1/chat/sessions").json()["items"]
        assert "dataUrl" not in listed[0]["messages"][0]["images"][0]

        # 8. Streaming SSE endpoint also accepts images and emits lightweight URL references in start/done
        r_stream = client.post(
            f"/api/v1/chat/sessions/{sess_id}/messages/stream",
            json={
                "content": "流式看图",
                "model": "vision-pro",
                "images": [{"name": "stream.png", "mediaType": "image/png", "dataUrl": _PNG_DATA_URL}],
            },
        )
        assert r_stream.status_code == 200
        assert "seen:1" in r_stream.text
        assert f"/api/v1/chat/sessions/{sess_id}/images/" in r_stream.text
        assert _PNG_DATA_URL not in r_stream.text
        assert len(captured_turns[-1]["images"]) == 1


@pytest.mark.asyncio
async def test_agentscope_multimodal_blocks_and_formatters() -> None:
    images = [{"id": "img-1", "name": "shot.png", "mediaType": "image/png", "dataUrl": _PNG_DATA_URL}]

    # Text + image produces [TextBlock, DataBlock(Base64Source)]
    blocks = _build_user_msg_content("描述截图", images)
    assert isinstance(blocks, list)
    assert isinstance(blocks[0], TextBlock)
    assert blocks[0].text == "描述截图"
    assert isinstance(blocks[1], DataBlock)
    assert blocks[1].source.media_type == "image/png"
    assert blocks[1].source.data == _PNG_B64

    # Image-only produces [DataBlock] with no empty TextBlock
    only_blocks = _build_user_msg_content("", images)
    assert isinstance(only_blocks, list)
    assert len(only_blocks) == 1
    assert isinstance(only_blocks[0], DataBlock)

    # All 4 AgentScope formatters accept the multimodal UserMsg cleanly
    msg = Msg(name="user", content=blocks, role="user")
    oai = await OpenAIChatFormatter().format([msg])
    assert any(p.get("type") == "image_url" for p in oai[0]["content"])

    oai_resp = await OpenAIResponseFormatter().format([msg])
    assert any(p.get("type") == "input_image" for p in oai_resp[0]["content"])

    anth = await AnthropicChatFormatter().format([msg])
    assert any(p.get("type") == "image" and p["source"]["data"] == _PNG_B64 for p in anth[0]["content"])

    ds = await DashScopeChatFormatter().format([msg])
    assert any(p.get("type") == "image_url" or "image" in p for p in ds[0]["content"])


@pytest.mark.asyncio
async def test_runtime_delivers_images_and_guards_vision_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    rt = PlatformRuntime()
    gw = rt.core.ai_gateway

    gw.save_model(_model_payload("backup-text", "Backup Text", supportsVision=False))
    gw.save_model(_model_payload("backup-vision", "Backup Vision", supportsVision=True))
    gw.save_model(
        _model_payload(
            "primary-to-text",
            "Primary Vision -> Text Backup",
            supportsVision=True,
            fallbackEnabled=True,
            fallbackModel="backup-text",
        )
    )
    gw.save_model(
        _model_payload(
            "primary-to-vision",
            "Primary Vision -> Vision Backup",
            supportsVision=True,
            fallbackEnabled=True,
            fallbackModel="backup-vision",
        )
    )

    runner = DefaultAgentScopeRunner(
        ai_gateway=gw,
        model_factory=lambda cfg, **_: _StubModel(str(cfg.get("id") or "stub")),
    )

    seen_inputs: list[tuple[str, Any, list[Any]]] = []

    async def _fake_consume(
        self_sess: Any,
        target: Any,
        agent_input: Any,
        *,
        emit_turn_started: bool,
        prompt_for_event: str = "",
    ) -> AsyncIterator[Any]:
        active_id = str((self_sess._active_model_cfg or {}).get("id") or "")
        hist_msgs = list(target.state.context)
        seen_inputs.append((active_id, agent_input.content, [m.content for m in hist_msgs]))
        if active_id.startswith("primary-"):
            raise RuntimeError("primary vision upstream 503")
        yield self_sess._emit("text.delta", {"delta": f"ok:{active_id}", "text": f"ok:{active_id}"})
        yield self_sess._emit("turn.finished", {"status": "completed"})

    images = [{"id": "img-1", "name": "shot.png", "mediaType": "image/png", "dataUrl": _PNG_DATA_URL}]

    # 1. Image turn MUST NOT fall back to a non-vision backup model
    s_block = await runner.create_session(
        CreateSessionInput(
            tenant_id="t-1",
            project_id="p-1",
            preset_id="platform-assistant",
            model_profile="primary-to-text",
            metadata={
                "modelConfig": dict(gw._models["primary-to-text"]),
                "history": [{"role": "user", "content": "上一张", "images": images}],
            },
        )
    )
    monkeypatch.setattr(s_block.__class__, "_consume_agent_stream", _fake_consume)
    evts_block = [
        e async for e in s_block.run_turn(TurnInput(prompt="分析截图", context={"images": images}))
    ]
    assert any(e.type == "error" and "primary vision upstream 503" in e.data["message"] for e in evts_block)
    assert len(seen_inputs) == 1
    assert seen_inputs[0][0] == "primary-to-text"
    # Current turn & hydrated history both carry DataBlock
    assert any(isinstance(b, DataBlock) for b in seen_inputs[0][1])
    assert any(isinstance(b, DataBlock) for b in seen_inputs[0][2][0])

    # 2. Image turn CAN fall back to a vision-capable backup model
    seen_inputs.clear()
    s_allow = await runner.create_session(
        CreateSessionInput(
            tenant_id="t-1",
            project_id="p-1",
            preset_id="platform-assistant",
            model_profile="primary-to-vision",
            metadata={"modelConfig": dict(gw._models["primary-to-vision"])},
        )
    )
    evts_allow = [
        e async for e in s_allow.run_turn(TurnInput(prompt="看图", context={"images": images}))
    ]
    assert any(e.type == "text.delta" and e.data["text"] == "ok:backup-vision" for e in evts_allow)
    assert [entry[0] for entry in seen_inputs] == ["primary-to-vision", "backup-vision"]
    assert any(isinstance(b, DataBlock) for b in seen_inputs[1][1])

    await runner.close_all()
