"""WHTEST-707 方案A回归：选中模型服务端会话持久化。

根因：对话页 selectedModelId 是纯内存态，刷新后模型池对齐回落默认模型。
方案A：发送消息时把解析出的模型 id 写入会话（与 sopMode/executionTarget 同一模式），
显式选择即经 PATCH /sessions/{id} 落库（补口：只选未发送也恢复），
会话详情/列表字典透传原样返回，前端加载/切换会话时恢复选择（模型已不在池则回落默认）。
旧会话缺 model 键必须照常可用（向后兼容）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import wharttest_server
from fastapi.testclient import TestClient
from wharttest_contracts import ServiceError
from wharttest_services.chat import CoreChatService


def _memory_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))


class _PoolGateway:
    """最小模型池仿制：按 id 或名称解析，返回带 id 的记录（与 test_chat_one_shot 同模式）。"""

    def __init__(self) -> None:
        self._models = [
            {"id": "m-a", "name": "模型A"},
            {"id": "m-b", "name": "模型B"},
        ]

    def resolve_module_model(
        self, module_key: str, requested: Any = None, *, project_policy: Any = None
    ) -> dict[str, Any] | None:
        for model in self._models:
            if requested in (model["id"], model["name"]):
                return dict(model)
        return None


@pytest.mark.asyncio
async def test_send_persists_model_into_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _memory_env(tmp_path, monkeypatch)
    chat = CoreChatService()
    session_id = chat.create_session({"title": "模型持久化"})["id"]
    # 无网关（演示模式）：请求的模型 id 原样落会话。
    result = await chat.send_message(
        session_id, {"content": "你好", "model": "m-a"}, runner=None, ai_gateway=None
    )
    assert result["session"]["model"] == "m-a"
    assert chat.get_session(session_id)["model"] == "m-a"
    listed = chat.list_sessions()["items"]
    assert next(item for item in listed if item["id"] == session_id)["model"] == "m-a"


def test_patch_model_persists_selection_without_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-707 补口：显式选择即落库——只选模型未发送，刷新（重新拉详情）也能恢复。"""
    _memory_env(tmp_path, monkeypatch)
    chat = CoreChatService()
    session_id = chat.create_session({"title": "只选不发"})["id"]
    updated = chat.rename_session(session_id, {"model": "m-a"})
    assert updated["model"] == "m-a"
    assert chat.get_session(session_id)["model"] == "m-a"
    # 之后发送不带 model 的旧客户端请求：不得清除已持久化的选择。
    # （发送路径自身带 model 时会覆盖为实际解析值，见 test_send_updates_session_model_on_change。）
    assert chat.rename_session(session_id, {"title": "改名后仍在"})["model"] == "m-a"
    # 空串显式清除：回到「会话无持久化模型 → 前端回落默认」的旧会话语义。
    cleared = chat.rename_session(session_id, {"model": ""})
    assert "model" not in cleared


def test_patch_requires_title_or_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _memory_env(tmp_path, monkeypatch)
    chat = CoreChatService()
    session_id = chat.create_session({"title": "空载荷"})["id"]
    with pytest.raises(ServiceError) as exc:
        chat.rename_session(session_id, {})
    assert exc.value.http_status == 422
    assert chat.get_session(session_id)["title"] == "空载荷"


@pytest.mark.asyncio
async def test_send_persists_resolved_gateway_model_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """按名称请求时落库的必须是解析出的池内 id，前端才能按 id 恢复。"""
    _memory_env(tmp_path, monkeypatch)
    chat = CoreChatService()
    session_id = chat.create_session({"title": "网关解析"})["id"]
    await chat.send_message(
        session_id,
        {"content": "你好", "model": "模型A"},
        runner=None,
        ai_gateway=_PoolGateway(),
    )
    assert chat.get_session(session_id)["model"] == "m-a"


@pytest.mark.asyncio
async def test_send_updates_session_model_on_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _memory_env(tmp_path, monkeypatch)
    chat = CoreChatService()
    session_id = chat.create_session({"title": "切换模型"})["id"]
    await chat.send_message(
        session_id, {"content": "第一条", "model": "m-a"}, runner=None, ai_gateway=None
    )
    await chat.send_message(
        session_id, {"content": "第二条", "model": "m-b"}, runner=None, ai_gateway=None
    )
    assert chat.get_session(session_id)["model"] == "m-b"


@pytest.mark.asyncio
async def test_send_without_model_keeps_previous(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧客户端不带 model 键：不得清除已持久化的选择。"""
    _memory_env(tmp_path, monkeypatch)
    chat = CoreChatService()
    session_id = chat.create_session({"title": "旧客户端"})["id"]
    await chat.send_message(
        session_id, {"content": "第一条", "model": "m-a"}, runner=None, ai_gateway=None
    )
    await chat.send_message(session_id, {"content": "第二条"}, runner=None, ai_gateway=None)
    assert chat.get_session(session_id)["model"] == "m-a"


@pytest.mark.asyncio
async def test_stream_persists_model_into_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _memory_env(tmp_path, monkeypatch)
    chat = CoreChatService()
    session_id = chat.create_session({"title": "流式持久化"})["id"]
    events = [
        evt
        async for evt in chat.stream_message(
            session_id, {"content": "你好", "model": "m-b"}, runner=None, ai_gateway=None
        )
    ]
    assert any(evt["type"] == "done" for evt in events)
    assert chat.get_session(session_id)["model"] == "m-b"


@pytest.mark.asyncio
async def test_legacy_session_without_model_key_still_loads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧会话缺 model 键：详情/列表照常返回，由前端回落默认（向后兼容）。"""
    _memory_env(tmp_path, monkeypatch)
    chat = CoreChatService()
    session_id = chat.create_session({"title": "旧会话"})["id"]
    detail = chat.get_session(session_id)
    assert "model" not in detail
    assert any(item["id"] == session_id for item in chat.list_sessions()["items"])


def test_route_session_detail_and_list_return_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _memory_env(tmp_path, monkeypatch)
    app = wharttest_server.create_app(database_url=":memory:")
    with TestClient(app) as client:
        sid = client.post("/api/v1/chat/sessions", json={"title": "WHTEST-707"}).json()["id"]
        sent = client.post(
            f"/api/v1/chat/sessions/{sid}/messages", json={"content": "你好", "model": "m-a"}
        )
        assert sent.status_code == 200, sent.text
        assert sent.json()["session"]["model"] == "m-a"
        detail = client.get(f"/api/v1/chat/sessions/{sid}")
        assert detail.status_code == 200, detail.text
        assert detail.json()["model"] == "m-a"
        listed = client.get("/api/v1/chat/sessions")
        assert listed.status_code == 200, listed.text
        assert next(item for item in listed.json()["items"] if item["id"] == sid)["model"] == "m-a"


def test_route_patch_model_persists_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """路由层回归：PATCH 带 model 键即持久化所选模型；空载荷仍 422；只改标题不受影响。"""
    _memory_env(tmp_path, monkeypatch)
    app = wharttest_server.create_app(database_url=":memory:")
    with TestClient(app) as client:
        sid = client.post("/api/v1/chat/sessions", json={"title": "只选不发"}).json()["id"]
        patched = client.patch(f"/api/v1/chat/sessions/{sid}", json={"model": "m-b"})
        assert patched.status_code == 200, patched.text
        assert patched.json()["model"] == "m-b"
        # 只改标题的既有语义保持不变，且不清除已持久化的模型。
        renamed = client.patch(f"/api/v1/chat/sessions/{sid}", json={"title": "新标题"})
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["title"] == "新标题"
        assert renamed.json()["model"] == "m-b"
        # 刷新后重新拉详情：选择仍在。
        detail = client.get(f"/api/v1/chat/sessions/{sid}")
        assert detail.status_code == 200, detail.text
        assert detail.json()["model"] == "m-b"
        empty = client.patch(f"/api/v1/chat/sessions/{sid}", json={})
        assert empty.status_code == 422, empty.text


# ----------------------------------------------------------------------
# WHTEST-707 重开回归：所选模型按会话保存与恢复的完整链路（页面 / 抽屉 / 新建会话同一口径）
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_create_session_with_model_persists_selection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """新建会话随请求带上所选模型（WHTEST-715）：未发消息就刷新也恢复得出它；不带 model 的旧客户端照旧没有这个键。"""
    _memory_env(tmp_path, monkeypatch)
    chat = CoreChatService()
    with_model = chat.create_session({"title": "带模型新建", "model": "m-b"})["id"]
    assert chat.get_session(with_model)["model"] == "m-b"
    listed = next(item for item in chat.list_sessions()["items"] if item["id"] == with_model)
    assert listed["model"] == "m-b", "列表项与详情带的是同一个 model"
    legacy = chat.create_session({"title": "旧客户端新建"})["id"]
    assert "model" not in chat.get_session(legacy)
    blank = chat.create_session({"title": "空白 model"})["id"]
    assert "model" not in chat.get_session(blank)


@pytest.mark.asyncio
async def test_refresh_restore_chain_branches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """刷新恢复链各分支（服务端这一半）：每次读到的都是会话此刻持久化的 model，不做任何「解析回落」。"""
    _memory_env(tmp_path, monkeypatch)
    chat = CoreChatService()
    sid = chat.create_session({"title": "恢复链"})["id"]
    # 旧会话：没有 model → 前端回落池默认（服务端不替它写默认值）。
    assert "model" not in chat.get_session(sid)
    # 只选不发：PATCH 落库，详情与列表都带。
    chat.rename_session(sid, {"model": "m-a"})
    assert chat.get_session(sid)["model"] == "m-a"
    assert next(item for item in chat.list_sessions(summary_only=True)["items"] if item["id"] == sid)["model"] == "m-a"
    # 发消息换了模型：以实际使用的为准。
    await chat.send_message(sid, {"content": "你好", "model": "m-b"}, runner=None, ai_gateway=None)
    assert chat.get_session(sid)["model"] == "m-b"
    # 旧客户端不带 model 发送：不清除已持久化的选择。
    await chat.send_message(sid, {"content": "继续"}, runner=None, ai_gateway=None)
    assert chat.get_session(sid)["model"] == "m-b"
    # 显式清除：回到「会话无持久化模型」的旧会话语义。
    assert "model" not in chat.rename_session(sid, {"model": ""})
    # 选了池里没有的模型也原样保存：显示上的回落是前端的事，不在这里悄悄改写成默认模型。
    unknown = chat.rename_session(sid, {"model": "removed-model"})["model"]
    assert unknown == "removed-model"


def test_route_create_session_with_model_round_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """路由层：POST /sessions 带 model → 详情 / 列表 / PATCH / 发送之后的每一步都带会话模型。"""
    _memory_env(tmp_path, monkeypatch)
    app = wharttest_server.create_app(database_url=":memory:")
    with TestClient(app) as client:
        created = client.post("/api/v1/chat/sessions", json={"title": "WHTEST-707", "model": "m-b"})
        assert created.status_code in (200, 201), created.text
        sid = created.json()["id"]
        assert created.json()["model"] == "m-b"
        assert client.get(f"/api/v1/chat/sessions/{sid}").json()["model"] == "m-b"
        listed = client.get("/api/v1/chat/sessions").json()["items"]
        assert next(item for item in listed if item["id"] == sid)["model"] == "m-b"
        # 只选未发：PATCH 之后「刷新」（重新拉详情与列表）仍是它。
        assert client.patch(f"/api/v1/chat/sessions/{sid}", json={"model": "m-a"}).json()["model"] == "m-a"
        assert client.get(f"/api/v1/chat/sessions/{sid}").json()["model"] == "m-a"
        # 选了并发消息：发送后是实际使用的模型。
        sent = client.post(f"/api/v1/chat/sessions/{sid}/messages", json={"content": "你好", "model": "m-b"})
        assert sent.status_code == 200, sent.text
        assert client.get(f"/api/v1/chat/sessions/{sid}").json()["model"] == "m-b"
        assert client.get(f"/api/v1/chat/sessions/{sid}?summaryOnly=true").json()["model"] == "m-b"
        assert next(
            item for item in client.get("/api/v1/chat/sessions").json()["items"] if item["id"] == sid
        )["model"] == "m-b"
