"""对话工具「待审批」的个人通知回归（NOTIFICATIONS.md §12.4）。

事件流 / 非流式应答里出现待审批的工具调用时，宿主给会话主人发 ``tool_approval.requested``
（``chat_routes._notify_approval_requested``）：发本人、不发给别的成员，幂等键是
``approval:<requestId>``，链接直达该会话；通知是旁路能力，失败不影响对话接口本身。
对话服务用受控假对象顶替（``stream_message`` / ``send_message``），其余全部走真实链路。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_server import create_app

MEMBER_PWD = "Notify#2026"


@pytest.fixture
async def env() -> AsyncIterator[Any]:
    """（app, runtime, httpx 客户端）三件套；全程内存模式 + 免登录管理员（conftest 已设）。"""
    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield SimpleNamespace(app=app, rt=app.state.runtime, client=client)


async def _login(client: AsyncClient, email: str, password: str) -> None:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


async def _provision_member(env: Any, email: str) -> str:
    """建一个普通成员并返回 id（管理员身份在免登录上下文里发出请求）。"""
    role_code = f"member-{email.split('@')[0]}"
    created = await env.client.post(
        "/api/v1/roles",
        json={
            "name": role_code,
            "code": role_code,
            "permissions": ["project.view"],
            "assignable": True,
        },
    )
    assert created.status_code == 200, created.text
    invited = await env.client.post(
        "/api/v1/users/invite",
        json={
            "email": email,
            "displayName": email.split("@")[0],
            "role": role_code,
            "initialPassword": MEMBER_PWD,
        },
    )
    assert invited.status_code == 200, invited.text
    return str(invited.json()["id"])


async def _new_session(env: Any, title: str) -> str:
    created = await env.client.post("/api/v1/chat/sessions", json={"title": title})
    assert created.status_code == 200, created.text
    return str(created.json()["id"])


async def _inbox(env: Any) -> dict[str, Any]:
    resp = await env.client.get("/api/v1/notifications/me")
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _wait_for_inbox_total(env: Any, expected: int) -> dict[str, Any]:
    """后台通知任务不拖慢响应：读完流后让出事件循环等它落地（不用固定时长 sleep）。"""
    inbox = await _inbox(env)
    for _ in range(200):
        if inbox["total"] >= expected:
            return inbox
        await asyncio.sleep(0)
        inbox = await _inbox(env)
    return inbox


def _stream_events(text: str) -> list[dict[str, Any]]:
    return [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]


def _fake_stream(*events: dict[str, Any]) -> Any:
    def _factory(session_id: str, payload: dict[str, Any], **kwargs: Any) -> AsyncIterator[Any]:
        async def _gen() -> AsyncIterator[Any]:
            for event in events:
                yield event

        return _gen()

    return _factory


# ---------------------------------------------------------------------------
# (a) 流式路由：事件流里出现待审批就给会话主人发通知
# ---------------------------------------------------------------------------


async def test_stream_route_notifies_session_owner_once(env: Any, monkeypatch: Any) -> None:
    rt = env.rt
    session_id = await _new_session(env, "高危工具待审批")
    stream_message = _fake_stream(
        {
            "type": "approval_requested",
            "approval": {"requestId": "apr-1", "displayName": "写文件", "tool": "fs.write"},
            "toolCall": {"name": "fs.write"},
        },
        {"type": "usage", "data": {"totalTokens": 3}},
    )
    monkeypatch.setattr(rt.core.chat, "stream_message", stream_message)

    resp = await env.client.post(
        f"/api/v1/chat/sessions/{session_id}/messages/stream",
        json={"content": "帮我写个文件"},
    )
    assert resp.status_code == 200, resp.text
    events = _stream_events(resp.text)
    assert events[0]["type"] == "approval_requested", "通知是旁路：事件本身原样下发"
    assert [event["type"] for event in events] == ["approval_requested", "usage"], "流照常结束"

    inbox = await _wait_for_inbox_total(env, 1)
    assert inbox["total"] == 1, "同一条待审批只发一条"
    item = inbox["items"][0]
    assert item["event"] == "tool_approval.requested"
    assert item["link"] == f"/app/chat?session={session_id}"
    assert item["payload"]["origin"] == "personal"
    assert "工具：写文件" in item["body"]

    # 别的成员收不到：登录另一个成员后收件箱必须还是空的。
    email = "approval-observer@example.com"
    await _provision_member(env, email)
    await _login(env.client, email, MEMBER_PWD)
    other = await _inbox(env)
    assert other["total"] == 0


# ---------------------------------------------------------------------------
# (b) 非流式路由：应答里的待审批卡片同样提醒
# ---------------------------------------------------------------------------


async def test_non_stream_route_notifies_on_pending_approval_card(
    env: Any, monkeypatch: Any
) -> None:
    rt = env.rt
    session_id = await _new_session(env, "非流式待审批")

    async def _fake_send(session_id: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        return {
            "toolCalls": [
                {"status": "pending_approval", "approvalId": "apr-2", "name": "写文件"}
            ]
        }

    monkeypatch.setattr(rt.core.chat, "send_message", _fake_send)

    resp = await env.client.post(
        f"/api/v1/chat/sessions/{session_id}/messages",
        json={"content": "帮我写个文件"},
    )
    assert resp.status_code == 200, resp.text

    inbox = await _wait_for_inbox_total(env, 1)
    assert inbox["total"] == 1
    item = inbox["items"][0]
    assert item["event"] == "tool_approval.requested"
    assert item["link"] == f"/app/chat?session={session_id}"
    assert item["payload"]["instanceKey"] == "approval:apr-2"
    assert "工具：写文件" in item["body"]


# ---------------------------------------------------------------------------
# (c) 缺 requestId 不发；通知失败不影响接口
# ---------------------------------------------------------------------------


async def test_card_without_request_id_is_silent(env: Any, monkeypatch: Any) -> None:
    rt = env.rt
    session_id = await _new_session(env, "缺 requestId")
    stream_message = _fake_stream(
        {"type": "approval_requested", "approval": {"displayName": "危险操作"}},
        {"type": "usage", "data": {"totalTokens": 1}},
    )
    monkeypatch.setattr(rt.core.chat, "stream_message", stream_message)

    resp = await env.client.post(
        f"/api/v1/chat/sessions/{session_id}/messages/stream",
        json={"content": "继续"},
    )
    assert resp.status_code == 200, resp.text
    await asyncio.sleep(0)
    inbox = await _inbox(env)
    assert inbox["total"] == 0, "没有 requestId 就没有幂等键，不发通知"


async def test_notification_failure_does_not_break_the_conversation(
    env: Any, monkeypatch: Any
) -> None:
    rt = env.rt
    session_id = await _new_session(env, "通知失败也不影响对话")

    async def _boom(event: Any) -> dict[str, int]:
        raise RuntimeError("notification backend down")

    monkeypatch.setattr(rt.core.notifications, "submit_event_async", _boom)
    stream_message = _fake_stream(
        {
            "type": "approval_requested",
            "approval": {"requestId": "apr-err", "displayName": "写文件", "tool": "fs.write"},
        },
        {"type": "usage", "data": {"totalTokens": 2}},
    )
    monkeypatch.setattr(rt.core.chat, "stream_message", stream_message)

    resp = await env.client.post(
        f"/api/v1/chat/sessions/{session_id}/messages/stream",
        json={"content": "继续"},
    )
    assert resp.status_code == 200, resp.text
    assert [event["type"] for event in _stream_events(resp.text)] == [
        "approval_requested",
        "usage",
    ], "流照常结束"

    # 非流式同样不受影响。
    async def _fake_send(session_id: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        return {"toolCalls": [{"status": "pending_approval", "approvalId": "apr-err2", "name": "删库"}]}

    monkeypatch.setattr(rt.core.chat, "send_message", _fake_send)
    plain = await env.client.post(
        f"/api/v1/chat/sessions/{session_id}/messages",
        json={"content": "继续"},
    )
    assert plain.status_code == 200, plain.text


# ---------------------------------------------------------------------------
# 非流式审批决定路由：续跑中再次冒出的待审批也要提醒
# ---------------------------------------------------------------------------


async def test_non_stream_decision_route_notifies_cards_in_resume_result(
    env: Any, monkeypatch: Any
) -> None:
    """审批决定路由把续跑流收齐成最终载荷：新待审批卡片按 send_message 同一形状扫描。

    同一张卡片在 assistantMessage 与 session.messages 两层各出现一次（后一层深一层，
    深度上限 6），靠 approval:<requestId> 幂等键只发一条。
    """
    rt = env.rt
    session_id = await _new_session(env, "审批后续跑")
    card = {
        "name": "写文件",
        "badge": "待审批",
        "status": "pending_approval",
        "approvalId": "apr-next",
        "tool": "fs.write",
    }
    assistant_message = {"role": "assistant", "content": "", "toolCalls": [dict(card)]}
    resumed_session = {
        "id": session_id,
        "messages": [{"role": "assistant", "content": "", "toolCalls": [dict(card)]}],
    }

    async def _fake_resume(
        session_id: str, request_id: str, decision: str, **kwargs: Any
    ) -> dict[str, Any]:
        return {
            "assistantMessage": assistant_message,
            "session": resumed_session,
            "needsTitleSummary": False,
        }

    monkeypatch.setattr(rt.core.chat, "resume_approval", _fake_resume)

    resp = await env.client.post(
        f"/api/v1/chat/sessions/{session_id}/approvals/req-old",
        json={"decision": "allow", "comment": "继续"},
    )
    assert resp.status_code == 200, resp.text

    inbox = await _wait_for_inbox_total(env, 1)
    assert inbox["total"] == 1, "两层扫到同一 requestId，幂等去重后只发一条"
    item = inbox["items"][0]
    assert item["event"] == "tool_approval.requested"
    assert item["payload"]["instanceKey"] == "approval:apr-next"
    assert "工具：写文件" in item["body"]


# ---------------------------------------------------------------------------
# (d) 同一 requestId 重复出现只发一条（幂等键 approval:<requestId>）
# ---------------------------------------------------------------------------


async def test_admin_on_members_session_notifies_the_owner(env: Any, monkeypatch: Any) -> None:
    """管理员代操作成员 A 的会话：待审批提醒进 A 的收件箱，管理员自己收不到（§12.4）。

    收件人按会话的真实主人（ownerUserId）算，不跟随请求者。
    """
    rt = env.rt
    email = "approval-owner@example.com"
    await _provision_member(env, email)
    await _login(env.client, email, MEMBER_PWD)
    session_id = await _new_session(env, "成员 A 的会话")

    # 会话可见性目前只放行主人（_session_visible 不认管理员代操作）；守护场景的前提是
    # 管理员经 is_admin 作用域可达成员会话，这里只在本用例内补上这个前提。
    real_visible = rt.core.chat._session_visible

    def _admin_can_operate(
        sess: dict[str, Any],
        *,
        owner_user_id: str | None = None,
        tenant_id: str | None = None,
        is_admin: bool = False,
    ) -> bool:
        if is_admin:
            return True
        return real_visible(sess, owner_user_id=owner_user_id, tenant_id=tenant_id, is_admin=False)

    monkeypatch.setattr(rt.core.chat, "_session_visible", _admin_can_operate)

    # 管理员身份（无 Cookie 即默认管理员上下文）对 A 的会话发消息；假事件流产出待审批。
    stream_message = _fake_stream(
        {
            "type": "approval_requested",
            "approval": {"requestId": "apr-admin", "displayName": "写文件", "tool": "fs.write"},
        },
        {"type": "usage", "data": {"totalTokens": 1}},
    )
    monkeypatch.setattr(rt.core.chat, "stream_message", stream_message)
    async with AsyncClient(transport=ASGITransport(app=env.app), base_url="http://test") as admin:
        resp = await admin.post(
            f"/api/v1/chat/sessions/{session_id}/messages/stream",
            json={"content": "继续"},
        )
        assert resp.status_code == 200, resp.text

    # 后台任务落地后再核对双方：主人 A 收到，管理员收不到。
    print("DEBUG sessions:", [(s.get("id"), s.get("ownerUserId")) for s in rt.core.chat._sessions])
    print("DEBUG rows:", [(r["user_id"], r["event"]) for r in rt.core.notifications.store._memory_rows()])
    inbox = await _wait_for_inbox_total(env, 1)
    assert inbox["total"] == 1, "会话主人 A 要收到提醒"
    item = inbox["items"][0]
    assert item["event"] == "tool_approval.requested"
    assert item["payload"]["instanceKey"] == "approval:apr-admin"
    assert item["payload"]["origin"] == "personal"
    assert "工具：写文件" in item["body"]

    async with AsyncClient(transport=ASGITransport(app=env.app), base_url="http://test") as admin:
        admin_inbox = await admin.get("/api/v1/notifications/me")
        assert admin_inbox.status_code == 200, admin_inbox.text
        assert admin_inbox.json()["total"] == 0, "提醒不能进管理员本人的收件箱"


async def test_duplicate_request_id_notifies_once(env: Any, monkeypatch: Any) -> None:
    rt = env.rt
    session_id = await _new_session(env, "重复 requestId")
    approval = {"requestId": "apr-dup", "displayName": "写文件", "tool": "fs.write"}
    stream_message = _fake_stream(
        {"type": "approval_requested", "approval": dict(approval)},
        {"type": "usage", "data": {"totalTokens": 1}},
        {"type": "approval_requested", "approval": dict(approval)},
        {"type": "usage", "data": {"totalTokens": 2}},
    )
    monkeypatch.setattr(rt.core.chat, "stream_message", stream_message)

    resp = await env.client.post(
        f"/api/v1/chat/sessions/{session_id}/messages/stream",
        json={"content": "继续"},
    )
    assert resp.status_code == 200, resp.text

    inbox = await _wait_for_inbox_total(env, 1)
    assert inbox["total"] == 1, "同一 requestId 只发一条"
