"""Plugin handoff sessions (`host.openChat`) are scoped system-execution runs.

Covers:
- create_session normalizes the handoff descriptor: system origin, sourcePlugin, title,
  sanitized tool allow-list, automatic title generation off; invalid descriptors are ignored;
- a handoff turn never injects SOP map / precheck, memory, skills, subagent or tasks; it uses the
  minimal handoff system prompt and passes the task tool allow-list as a strict runtime filter;
- the strict toolkit mode hides every tool outside the allow-list (empty allow-list = no tools).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from wharttest_ai import build_agent_toolkit
from wharttest_contracts import CreateSessionInput, RuntimeEvent, TurnInput
from wharttest_services.chat import CoreChatService
from wharttest_services.chat.common import HANDOFF_SYSTEM_PROMPT

STUB_MODEL_CONFIG = {
    "provider": "OpenAI",
    "baseUrl": "https://api.example.com/v1",
    "apiKey": "test-key",
    "modelId": "stub-model",
    "name": "Stub 模型",
}
OWNER = {"owner_user_id": "u-1", "tenant_id": "t-1"}


@pytest.fixture(autouse=True)
def _isolated_storage(tmp_path: Path) -> Iterator[None]:
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
        yield


class _EchoSession:
    native_session_id = "native-handoff"

    async def run_turn(self, turn_input: TurnInput) -> AsyncIterator[RuntimeEvent]:
        now = datetime.now(UTC).isoformat()
        yield RuntimeEvent(
            type="text.delta",
            session_id=self.native_session_id,
            at=now,
            data={"delta": "ok", "text": "ok"},
        )
        yield RuntimeEvent(
            type="turn.finished",
            session_id=self.native_session_id,
            at=now,
            data={"status": "completed"},
        )

    async def close(self) -> None:
        return None


class _CapturingRunner:
    def __init__(self) -> None:
        self.specs: list[CreateSessionInput] = []

    async def create_session(self, spec: CreateSessionInput) -> _EchoSession:
        if str(spec.metadata.get("chatSessionId") or ""):
            self.specs.append(spec)
        return _EchoSession()

    async def close_all(self) -> None:
        return None


class _ForbiddenSops:
    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"handoff turn must not touch SOP service ({name})")


def test_create_session_normalizes_handoff_descriptor() -> None:
    chat = CoreChatService()
    out = chat.create_session(
        {
            "title": "ignored prompt-derived title",
            "handoff": {
                "pluginId": "com.wharttest.requirements",
                "title": "  AI 拆分需求\u0007 ",
                "tools": [
                    " wharttest__requirement_generate ",
                    "bad tool",
                    "wharttest__requirement_generate",
                    7,
                ],
            },
        },
        **OWNER,
    )
    assert out["origin"] == "system"
    assert out["sourcePlugin"] == "com.wharttest.requirements"
    assert out["handoff"] is True
    assert out["handoffTools"] == ["wharttest__requirement_generate"]
    assert out["title"] == "AI 拆分需求"
    assert not out.get("autoTitle")
    assert "promptId" not in out


def test_create_session_ignores_invalid_handoff_descriptor() -> None:
    chat = CoreChatService()
    out = chat.create_session(
        {"title": "普通对话", "handoff": {"pluginId": "bad plugin id!", "tools": ["x"]}},
        **OWNER,
    )
    assert out["origin"] == "user"
    assert "handoff" not in out
    assert "sourcePlugin" not in out

    untitled = chat.create_session(
        {"handoff": {"pluginId": "com.wharttest.test-cases", "tools": []}}, **OWNER
    )
    assert untitled["title"] == "插件任务"
    assert untitled["handoffTools"] == []


def test_create_session_keeps_the_handoff_placeholder_ref() -> None:
    """转交描述里的 ref = 发起页为这次转交登记的占位 id（page-run 行 progress.handoffId）。

    回合结束时平台按它找到对应的占位行收口（`chat_handoff_settle`）：转交会话此前只带来源插件，
    服务端不知道这条会话对应哪一行。非法 / 缺省的 ref 不带这一键——旧宿主建的会话照常工作。
    """
    chat = CoreChatService()
    out = chat.create_session(
        {
            "handoff": {
                "pluginId": "com.wharttest.requirements",
                "ref": " handoff-3f2a1c4e-5b6d-4e7f-9a0b-1c2d3e4f5a6b ",
            }
        },
        **OWNER,
    )
    assert out["handoffRef"] == "handoff-3f2a1c4e-5b6d-4e7f-9a0b-1c2d3e4f5a6b"
    for bad in (None, "", "   ", "x" * 81, "has space", "line\nbreak", 7, ["a"]):
        session = chat.create_session(
            {"handoff": {"pluginId": "com.wharttest.requirements", "ref": bad}}, **OWNER
        )
        assert session["handoff"] is True, bad
        assert "handoffRef" not in session, bad


@pytest.mark.asyncio
async def test_handoff_turn_uses_lean_prompt_tool_allowlist_and_disables_sop(monkeypatch: pytest.MonkeyPatch) -> None:
    chat = CoreChatService()
    chat._prompts = [
        {
            "id": "p-general",
            "name": "通用助手",
            "type": "general",
            "desc": "",
            "content": "USER-SELECTED-GENERAL-PROMPT",
            "isDefault": True,
            "enabled": True,
            "updated": "刚刚",
            "tokens": 0.5,
        }
    ]
    chat._active_prompt_id = "p-general"
    chat._memories = [
        {"id": "m1", "title": "记忆一", "text": "MEMORY-TEXT-SHOULD-NOT-INJECT"}
    ]
    session = chat.create_session(
        {
            "handoff": {
                "pluginId": "com.wharttest.requirements",
                "title": "AI 拆分需求",
                "tools": ["wharttest__requirement_generate", "wharttest__requirement_view"],
            }
        },
        **OWNER,
    )
    runner = _CapturingRunner()
    await chat.send_message(
        session["id"],
        {
            "content": "请调用需求生成工具 wharttest__requirement_generate 拆解需求",
            "modelConfig": STUB_MODEL_CONFIG,
            "sopMode": True,
            "sopId": "builtin-full-test",
        },
        runner=runner,
        sops=_ForbiddenSops(),
        **OWNER,
    )
    assert len(runner.specs) == 1
    spec = runner.specs[0]
    meta = spec.metadata
    assert meta["systemPrompt"] == HANDOFF_SYSTEM_PROMPT
    assert "USER-SELECTED-GENERAL-PROMPT" not in meta["systemPrompt"]
    assert "MEMORY-TEXT-SHOULD-NOT-INJECT" not in meta["systemPrompt"]
    assert meta["sopMode"] is False
    assert "sopId" not in meta and "sopSteps" not in meta
    assert meta["disableSkills"] is True
    assert meta["disableMemory"] is True
    assert meta["disableSubagent"] is True
    assert meta["disableTasks"] is True
    assert meta["restrictTools"] is True
    assert meta["autoMemory"] is False
    assert spec.mcp_tools == [
        "wharttest__requirement_generate",
        "wharttest__requirement_view",
    ]
    stored = next(s for s in chat._sessions if s["id"] == session["id"])
    assert not stored.get("sopMode")


@pytest.mark.asyncio
async def test_handoff_turn_without_tools_gets_empty_strict_allowlist() -> None:
    chat = CoreChatService()
    session = chat.create_session(
        {"handoff": {"pluginId": "com.wharttest.requirements"}}, **OWNER
    )
    runner = _CapturingRunner()
    await chat.send_message(
        session["id"],
        {"content": "无工具任务", "modelConfig": STUB_MODEL_CONFIG},
        runner=runner,
        **OWNER,
    )
    spec = runner.specs[0]
    assert spec.mcp_tools == []
    assert spec.metadata["restrictTools"] is True


def test_context_panel_shows_handoff_prompt_and_hides_memories() -> None:
    chat = CoreChatService()
    chat._prompts = [
        {
            "id": "p-general",
            "name": "通用助手",
            "type": "general",
            "desc": "",
            "content": "USER-SELECTED-GENERAL-PROMPT",
            "isDefault": True,
            "enabled": True,
            "updated": "刚刚",
            "tokens": 0.5,
        }
    ]
    chat._active_prompt_id = "p-general"
    chat._memories = [{"id": "m1", "title": "记忆一", "text": "MEMORY-TEXT"}]
    session = chat.create_session(
        {"handoff": {"pluginId": "com.wharttest.requirements", "title": "AI 拆分需求"}},
        **OWNER,
    )
    ctx = chat.get_context_window(
        session_id=session["id"], owner_user_id="u-1", tenant_id="t-1"
    )
    sys_group = next(g for g in ctx["groups"] if g["id"] == "sys")
    assert sys_group["items"][0]["name"] == "插件任务执行助手"
    assert sys_group["items"][0]["desc"] == "系统提示词 · 插件任务"
    assert not any(g["id"] == "memory" for g in ctx["groups"])


def test_strict_toolkit_only_exposes_allowlisted_tools() -> None:
    class _Gateway:
        def get_quickchat_config(self, user_id: str = "u-admin") -> dict[str, Any]:
            return {"builtinAvatars": [], "customAvatars": [], "selectedAvatar": {}}

        def save_quickchat_avatar(self, **kwargs: Any) -> dict[str, Any]:
            return {}

        def get_tool_approval_rules(self) -> dict[str, Any]:
            return {}

        def platform_tools(self) -> list[dict[str, Any]]:
            return []

    built = build_agent_toolkit(
        ai_gateway=_Gateway(),
        allowed_tools=["wharttest__quickchat_get_config"],
        strict_tools=True,
    )
    names = asyncio.run(built.toolkit._get_available_tools(set()))
    assert set(names) == {"wharttest__quickchat_get_config"}

    empty = build_agent_toolkit(ai_gateway=_Gateway(), allowed_tools=[], strict_tools=True)
    assert asyncio.run(empty.toolkit._get_available_tools(set())) == {}
