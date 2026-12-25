"""WHTEST-967/968/970/971/972 对话后端低级缺陷回归（t-735 切片D）。

覆盖口径：
- 972：纯图片提问轮次的 latestTurnTitle 按「[图片]」占位，不再回退上一轮；
- 971：流式回合被停止（CancelledError）/ 断连（GeneratorExit）时，已命中的 SOP 仍带 usedSopId 脚注；
- 970：已读接口只回会话摘要（messages 为空、不带 turnIndex），载荷不随历史线性增长；
- 968：系统执行会话 projectId/layer 随最近一次运行刷新（含项目→平台回迁）；
- 967：唤醒规则改名后系统会话标题跟随刷新，用户手动改过名的会话保留用户标题。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from wharttest_contracts import CreateSessionInput, RuntimeEvent, TurnInput
from wharttest_server.app import create_app
from wharttest_services.chat import CoreChatService
from wharttest_services.chat.turn_index import (
    attach_session_turn_index,
    extract_latest_turn_title,
)

STUB_MODEL_CONFIG = {
    "provider": "OpenAI",
    "baseUrl": "https://api.example.com/v1",
    "apiKey": "test-key",
    "modelId": "stub-model",
    "name": "Stub 模型",
}


def _event(kind: str, **data: Any) -> RuntimeEvent:
    return RuntimeEvent(type=kind, session_id="native-sop", at="now", data=data)


# ---------------------------------------------------------------------------
# WHTEST-972：纯图片提问轮次标题
# ---------------------------------------------------------------------------


def test_whtest_972_pure_image_turn_title_uses_placeholder() -> None:
    """最新 user 消息为纯图片（content 空）时返回「[图片]」占位，不回退上一轮文本。"""
    msgs = [
        {"id": "m1", "role": "user", "content": "上一问文本"},
        {"id": "m2", "role": "assistant", "content": "上一答"},
        {"id": "m3", "role": "user", "content": "", "images": [{"id": "img1"}]},
        {"id": "m4", "role": "assistant", "content": "图片回答"},
    ]
    assert extract_latest_turn_title(msgs) == "[图片]"
    # 多图按前端兜底口径带数量
    msgs[-2]["images"] = [{"id": "a"}, {"id": "b"}, {"id": "c"}]
    assert extract_latest_turn_title(msgs) == "[图片 ×3]"
    # 有文本时仍优先文本，不受图片影响
    msgs[-2]["content"] = "看看这张图"
    assert extract_latest_turn_title(msgs) == "看看这张图"
    # 纯图片且无 images 字段（异常旧数据）仍回退上一轮，不报错
    assert extract_latest_turn_title([{"id": "x", "role": "user", "content": ""}]) == ""


def test_whtest_972_session_summary_latest_turn_title_follows_image_turn() -> None:
    """会话列表摘要与详情 turnIndex 的 latestTurnTitle 都跟随纯图片轮次。"""
    chat = CoreChatService()
    sess = chat.create_session({"title": "图片会话"})
    sid = sess["id"]
    raw = next(s for s in chat._sessions if s["id"] == sid)
    raw["messages"] = [
        {"id": "msg-001", "role": "user", "content": "旧问题"},
        {"id": "msg-002", "role": "assistant", "content": "旧回答"},
        {"id": "msg-003", "role": "user", "content": "", "images": [{"id": "i1"}, {"id": "i2"}]},
        {"id": "msg-004", "role": "assistant", "content": "新回答"},
    ]
    raw["messageCount"] = 4
    listing = chat.list_sessions(owner_user_id="u-admin", summary_only=True)
    item = next(i for i in listing["items"] if i["id"] == sid)
    assert item["latestTurnTitle"] == "[图片 ×2]"
    detail = chat.get_session(sid)
    assert detail["latestTurnTitle"] == "[图片 ×2]"
    # attach_session_turn_index 直接口径一致
    out: dict[str, Any] = {}
    attach_session_turn_index(out, raw["messages"])
    assert out["latestTurnTitle"] == "[图片 ×2]"


# ---------------------------------------------------------------------------
# WHTEST-968 / 967：系统执行会话归属与标题跟随
# ---------------------------------------------------------------------------


def test_whtest_968_system_session_attribution_follows_latest_run() -> None:
    """先无项目运行、再带项目运行 → 会话刷新为 project 层 + projectId；再回平台运行 → 清除归属。"""
    chat = CoreChatService()
    s1, _ = chat.append_system_run_message(
        owner_user_id="u1", wakeup_id="wk-migrate", wakeup_name="巡检", content="平台运行"
    )
    assert s1["layer"] == "platform" and "projectId" not in s1
    s2, _ = chat.append_system_run_message(
        owner_user_id="u1",
        wakeup_id="wk-migrate",
        wakeup_name="巡检",
        project_id="proj-a",
        content="项目运行",
    )
    assert s2["id"] == s1["id"]
    assert s2["layer"] == "project" and s2["projectId"] == "proj-a"
    # 跨项目迁移：归属随最近一次运行刷新到 proj-b
    s3, _ = chat.append_system_run_message(
        owner_user_id="u1",
        wakeup_id="wk-migrate",
        wakeup_name="巡检",
        project_id="proj-b",
        content="迁移运行",
    )
    assert s3["layer"] == "project" and s3["projectId"] == "proj-b"
    # 回到平台运行：清除 projectId、layer 回 platform
    s4, _ = chat.append_system_run_message(
        owner_user_id="u1", wakeup_id="wk-migrate", wakeup_name="巡检", content="回平台"
    )
    assert s4["layer"] == "platform" and "projectId" not in s4


def test_whtest_967_system_session_title_follows_wakeup_rename() -> None:
    """规则改名后下次运行刷新标题；用户手动改过名的会话保留用户标题。"""
    chat = CoreChatService()
    s1, _ = chat.append_system_run_message(
        owner_user_id="u1", wakeup_id="wk-rename", wakeup_name="旧名字", content="r1"
    )
    assert s1["title"] == "旧名字"
    s2, _ = chat.append_system_run_message(
        owner_user_id="u1", wakeup_id="wk-rename", wakeup_name="新名字", content="r2"
    )
    assert s2["title"] == "新名字" and s2["wakeupName"] == "新名字"
    # 基于 title 的关键字搜索能匹配新名
    listing = chat.list_sessions(owner_user_id="u1", keyword="新名字")
    assert any(i["id"] == s1["id"] for i in listing["items"])

    # 用户手动改名后，规则再改名也不覆盖用户标题
    chat.rename_session(s1["id"], {"title": "我的巡检记录"}, owner_user_id="u1")
    s3, _ = chat.append_system_run_message(
        owner_user_id="u1", wakeup_id="wk-rename", wakeup_name="又改名", content="r3"
    )
    assert s3["title"] == "我的巡检记录"
    assert s3["wakeupName"] == "又改名"


def test_whtest_967_rename_flag_only_set_on_title_write() -> None:
    """仅写 model（不改标题）不置 titleCustomized，系统会话标题仍跟随规则。"""
    chat = CoreChatService()
    s1, _ = chat.append_system_run_message(
        owner_user_id="u1", wakeup_id="wk-model", wakeup_name="原名", content="r1"
    )
    chat.rename_session(s1["id"], {"model": "m-1"}, owner_user_id="u1")
    raw = next(s for s in chat._sessions if s["id"] == s1["id"])
    assert not raw.get("titleCustomized")
    s2, _ = chat.append_system_run_message(
        owner_user_id="u1", wakeup_id="wk-model", wakeup_name="改名", content="r2"
    )
    assert s2["title"] == "改名"


def test_whtest_967_rename_hook_refreshes_title_immediately() -> None:
    """改名钩子立即刷新系统会话标题与 wakeupName；幂等、按用户隔离、自定义标题不被覆盖。"""
    chat = CoreChatService()
    s1, _ = chat.append_system_run_message(
        owner_user_id="u1", wakeup_id="wk-now", wakeup_name="旧名字", content="r1"
    )
    assert chat.refresh_system_session_wakeup_name(
        owner_user_id="u1", wakeup_id="wk-now", wakeup_name="新名字"
    )
    raw = next(s for s in chat._sessions if s["id"] == s1["id"])
    assert raw["title"] == "新名字" and raw["wakeupName"] == "新名字"
    # 幂等：同名再刷不产生变化（路由据此决定是否落盘）
    assert not chat.refresh_system_session_wakeup_name(
        owner_user_id="u1", wakeup_id="wk-now", wakeup_name="新名字"
    )
    # 用户手动改过名：标题保留，wakeupName 仍跟随规则
    chat.rename_session(s1["id"], {"title": "我的巡检记录"}, owner_user_id="u1")
    assert chat.refresh_system_session_wakeup_name(
        owner_user_id="u1", wakeup_id="wk-now", wakeup_name="又改名"
    )
    assert raw["title"] == "我的巡检记录" and raw["wakeupName"] == "又改名"
    # 他人 / 不存在的唤醒不受影响
    assert not chat.refresh_system_session_wakeup_name(
        owner_user_id="u2", wakeup_id="wk-now", wakeup_name="越权"
    )
    assert not chat.refresh_system_session_wakeup_name(
        owner_user_id="u1", wakeup_id="wk-none", wakeup_name="不存在"
    )


def test_whtest_967_rename_route_refreshes_system_session_title_immediately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PUT 改名规则后系统执行会话标题立即刷新，不必等下次运行；用户自定义标题保留。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=False)
    rt = app.state.runtime
    with TestClient(app) as client:
        r_wk = client.post(
            "/api/v1/chat/wakeups",
            json={
                "name": "旧名字",
                "triggerType": "cron",
                "cronExpr": "0 9 * * 1-5",
                "prompt": "巡检",
            },
        )
        assert r_wk.status_code == 200, r_wk.text
        wk = r_wk.json()
        sess, _ = rt.core.chat.append_system_run_message(
            owner_user_id="u-admin", wakeup_id=wk["id"], wakeup_name="旧名字", content="r1"
        )
        r = client.put(f"/api/v1/chat/wakeups/{wk['id']}", json={"name": "新名字"})
        assert r.status_code == 200, r.text
        detail = client.get(f"/api/v1/chat/sessions/{sess['id']}").json()
        assert detail["title"] == "新名字" and detail["wakeupName"] == "新名字"
        # 用户手动改名后，规则再改名不覆盖用户标题
        r_patch = client.patch(
            f"/api/v1/chat/sessions/{sess['id']}", json={"title": "我的巡检"}
        )
        assert r_patch.status_code == 200, r_patch.text
        r2 = client.put(f"/api/v1/chat/wakeups/{wk['id']}", json={"name": "又改名"})
        assert r2.status_code == 200, r2.text
        detail2 = client.get(f"/api/v1/chat/sessions/{sess['id']}").json()
        assert detail2["title"] == "我的巡检" and detail2["wakeupName"] == "又改名"


# ---------------------------------------------------------------------------
# WHTEST-970：已读接口载荷瘦身
# ---------------------------------------------------------------------------


def test_whtest_970_mark_session_read_returns_summary_only() -> None:
    """已读响应 messages 为空、不带 turnIndex，载荷不随历史消息数线性增长。"""
    chat = CoreChatService()
    sess, _ = chat.append_system_run_message(
        owner_user_id="u1", wakeup_id="wk-read", wakeup_name="已读巡检", content="r0"
    )
    sid = sess["id"]
    for _i in range(200):
        chat.append_system_run_message(
            owner_user_id="u1", wakeup_id="wk-read", wakeup_name="已读巡检", content="x" * 300
        )
    res = chat.mark_session_read(sid, owner_user_id="u1")
    out = res["session"]
    assert res["unreadCount"] == 0 and res["changed"] is True
    assert out["messages"] == []
    assert "turnIndex" not in out
    assert out["totalMessages"] == 201 and out["messageCount"] == 201
    assert out["hasMore"] is True
    assert out["latestTurnTitle"] == "已读巡检"
    # 幂等重复已读仍回摘要
    res2 = chat.mark_session_read(sid, owner_user_id="u1")
    assert res2["changed"] is False and res2["session"]["messages"] == []
    # 详情接口仍正常分页返回正文
    detail = chat.get_session(sid, limit=10)
    assert len(detail["messages"]) == 10 and detail["totalMessages"] == 201


# ---------------------------------------------------------------------------
# WHTEST-971：停止 / 断连保留 usedSopId
# ---------------------------------------------------------------------------


class _SopHitSession:
    """run_turn 先吐增量，记录 SOP 命中，再吐 tool.result，然后挂起等待取消。"""

    native_session_id = "native-sop"

    def __init__(self, *, emit_result: bool = True) -> None:
        self.used_sop_id = ""
        self.used_sop_name = ""
        self.emit_result = emit_result
        self.reached_gate = asyncio.Event()
        self.gate = asyncio.Event()

    async def run_turn(self, _turn: TurnInput):
        yield _event("text.delta", delta="部分回答")
        # 模拟 wharttest__sop_lookup 命中：运行时在工具执行期间记录 used_sop_id
        self.used_sop_id = "sop-1"
        self.used_sop_name = "发布流程"
        if self.emit_result:
            yield _event("tool.result", name="wharttest__sop_lookup", output="ok")
        self.reached_gate.set()
        await self.gate.wait()


class _FakeRunner:
    def __init__(self, session: _SopHitSession) -> None:
        self.session = session

    async def create_session(self, _spec: CreateSessionInput) -> _SopHitSession:
        return self.session


def _start_sop_stream(chat: CoreChatService, session_id: str, runner: _FakeRunner):
    return chat.stream_message(
        session_id,
        {"content": "按流程发布", "modelConfig": STUB_MODEL_CONFIG, "sopMode": True},
        runner=runner,
    )


@pytest.mark.asyncio
async def test_whtest_971_cancelled_stream_keeps_used_sop_id() -> None:
    """用户停止（CancelledError）：已命中 SOP 的被停止消息仍带 usedSopId / usedSopName 脚注。"""
    chat = CoreChatService()
    sid = chat.create_session({"title": "SOP 停止"})["id"]
    runner = _FakeRunner(_SopHitSession())
    events: list[dict[str, Any]] = []

    async def _consume() -> None:
        async for evt in _start_sop_stream(chat, sid, runner):
            events.append(evt)

    task = asyncio.create_task(_consume())
    await asyncio.wait_for(runner.session.reached_gate.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    detail = chat.get_session(sid)
    assistant = detail["messages"][-1]
    assert assistant["status"] == "stopped" and assistant["tag"] == "已停止"
    assert assistant["sopMode"] is True
    assert assistant["usedSopId"] == "sop-1"
    assert assistant["usedSopName"] == "发布流程"


@pytest.mark.asyncio
async def test_whtest_971_cancel_mid_tool_before_result_keeps_used_sop_id() -> None:
    """命中已记录但 tool.result 尚未吐出即被取消：finally 快照仍保留脚注。"""
    chat = CoreChatService()
    sid = chat.create_session({"title": "SOP 中途停止"})["id"]
    runner = _FakeRunner(_SopHitSession(emit_result=False))

    async def _consume() -> None:
        async for _evt in _start_sop_stream(chat, sid, runner):
            pass

    task = asyncio.create_task(_consume())
    await asyncio.wait_for(runner.session.reached_gate.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assistant = chat.get_session(sid)["messages"][-1]
    assert assistant["status"] == "stopped"
    assert assistant["usedSopId"] == "sop-1"


@pytest.mark.asyncio
async def test_whtest_971_generator_exit_keeps_used_sop_id() -> None:
    """客户端断连（GeneratorExit / aclose）：被停止消息同样保留 usedSopId 脚注。"""
    chat = CoreChatService()
    sid = chat.create_session({"title": "SOP 断连"})["id"]
    runner = _FakeRunner(_SopHitSession())
    stream = _start_sop_stream(chat, sid, runner)
    assert (await anext(stream))["type"] == "start"
    # 消费到 tool_call（tool.result 已到达，命中已快照进 state）
    saw_tool_call = False
    for _ in range(6):
        evt = await anext(stream)
        if evt["type"] == "tool_call":
            saw_tool_call = True
            break
    assert saw_tool_call
    await stream.aclose()

    assistant = chat.get_session(sid)["messages"][-1]
    assert assistant["status"] == "stopped"
    assert assistant["usedSopId"] == "sop-1"
    assert assistant["usedSopName"] == "发布流程"
