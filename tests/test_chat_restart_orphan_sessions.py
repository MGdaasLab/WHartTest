"""启动期对账：上一进程遗留的「只有提问、没有回复」的插件系统会话收成「已停止」。

后台任务回合先只落用户提问占位、回复在回合终态才落库；换 pod / 崩溃打断 begin → finish 之后，
重启时登记表是空的、回复永远不会来——对话面板里就剩一条孤零零的提问，连状态标记都没有。
这里钉住启动期对账的判据与修复形状：只修 ``sourcePlugin`` 会话、只修最后一条是提问的，
补上的回复与「首个输出之前被停止」同形状（status=stopped / tag=已停止 / 空正文），
正常完成的会话与用户会话一律不动。
"""

from __future__ import annotations

from typing import Any

from wharttest_services.chat import CoreChatService


def _begin(chat: CoreChatService, *, user_content: str = "请生成用例") -> dict[str, Any]:
    return chat.begin_plugin_ai_turn(
        title="用例生成 · REQ-0001",
        user_content=user_content,
        plugin_id="com.wharttest.test-cases",
        owner_user_id="u-1",
        tenant_id="t-1",
        project_id="p-1",
        layer="project",
        model_name="M",
        model_id="m-1",
    )


def test_interrupted_plugin_session_gains_a_stopped_reply_at_startup() -> None:
    chat = CoreChatService()
    started = _begin(chat)
    session_id = started["session"]["id"]

    repaired = chat.finalize_interrupted_plugin_ai_turns()
    assert repaired == 1
    detail = chat.get_session(session_id, owner_user_id="u-1", tenant_id="t-1")
    messages = detail["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant"]
    reply = messages[-1]
    assert reply["status"] == "stopped"
    assert reply["tag"] == "已停止"
    assert reply["content"] == ""
    # 幂等：再跑一遍不再追加。
    assert chat.finalize_interrupted_plugin_ai_turns() == 0
    detail_again = chat.get_session(session_id, owner_user_id="u-1", tenant_id="t-1")
    assert len(detail_again["messages"]) == 2


def test_finished_and_user_sessions_are_left_alone() -> None:
    chat = CoreChatService()
    # 正常收尾的插件会话：有回复，不动。
    started = _begin(chat)
    chat.finish_plugin_ai_turn(
        started["session"]["id"],
        assistant_msg_id=started["assistantMessage"]["id"],
        assistant_content="已生成 3 条用例。",
        owner_user_id="u-1",
        tenant_id="t-1",
        project_id="p-1",
        model_name="M",
        model_id="m-1",
    )
    # 用户会话（无 sourcePlugin）：即使最后一条是提问也不动（那是对话进行中的正常形状）。
    user_sess = chat.create_session({"title": "随便聊聊"}, owner_user_id="u-1", tenant_id="t-1")
    internal = next(s for s in chat._sessions if s["id"] == user_sess["id"])
    internal["messages"].append(
        {
            "id": "msg-001",
            "role": "user",
            "sender": "u-1",
            "time": "12:00",
            "content": "你好",
        }
    )

    assert chat.finalize_interrupted_plugin_ai_turns() == 0
    finished_detail = chat.get_session(
        started["session"]["id"], owner_user_id="u-1", tenant_id="t-1"
    )
    assert finished_detail["messages"][-1]["role"] == "assistant"
    assert finished_detail["messages"][-1].get("status") != "stopped"
