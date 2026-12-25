"""WHTEST-751 插件 AI 记录会话查找的项目隔离回归。

根因：`record_plugin_ai_turn` 的 req_sid 查找只按 owner+tenant 校验可见性，忽略入参
project_id，项目 A 的插件可凭 sessionId 把问答串写进同用户项目 B / 平台层会话并置顶；
另有 `next(..., self._sessions[0])` 回退，新建 id 未命中时会写进列表首个无关会话。
修复：查找追加项目匹配（平台层只认无 projectId 的会话）；新建后未命中抛 ServiceError，
禁止回退 self._sessions[0]。本文件覆盖跨项目/跨层/跨用户拒绝（反例）与同项目/同层追加（正例）。
"""

from __future__ import annotations

from typing import Any

import pytest
from wharttest_contracts import ServiceError
from wharttest_services.chat import CoreChatService


def _mk_session(
    chat: CoreChatService,
    *,
    owner: str = "u-1",
    tenant: str = "t-1",
    project: str | None = None,
    title: str = "会话",
) -> dict[str, Any]:
    return chat.create_session(
        {"title": title, "autoTitle": False},
        owner_user_id=owner,
        tenant_id=tenant,
        project_id=project,
    )


def _raw(chat: CoreChatService, sid: str) -> dict[str, Any]:
    return next(s for s in chat._sessions if s["id"] == sid)


def _record(
    chat: CoreChatService,
    *,
    project: str | None,
    session_id: str | None = None,
    owner: str = "u-1",
    tenant: str = "t-1",
) -> dict[str, Any]:
    return chat.record_plugin_ai_turn(
        title="插件 AI 分析",
        user_content="请评审需求",
        assistant_content='{"score": 95}',
        plugin_id="requirements",
        owner_user_id=owner,
        tenant_id=tenant,
        project_id=project,
        layer="project" if project else "platform",
        session_id=session_id,
    )


def test_cross_project_session_id_does_not_write_into_other_project() -> None:
    """缺陷复现：项目 B 的 sess-X 被项目 A 的插件凭 sessionId 引用，不得串写/置顶。"""
    chat = CoreChatService()
    target = _mk_session(chat, project="proj-B", title="项目B会话")
    sid = target["id"]
    before_ts = _raw(chat, sid).get("updatedAtTs")

    out = _record(chat, project="proj-A", session_id=sid)

    # 项目 B 会话原封不动：无新消息、未被置顶、更新时间未刷新。
    target_raw = _raw(chat, sid)
    assert target_raw["messages"] == []
    assert target_raw["projectId"] == "proj-B"
    assert target_raw.get("updatedAtTs") == before_ts
    assert chat._sessions[0]["id"] != sid
    # 问答落在项目 A 的新会话里。
    assert out["id"] != sid
    assert out["projectId"] == "proj-A"
    assert out["messageCount"] == 2
    assert len(_raw(chat, out["id"])["messages"]) == 2


def test_project_plugin_cannot_write_into_platform_session() -> None:
    """项目层插件不得把问答写进同用户的平台层（无 projectId）会话。"""
    chat = CoreChatService()
    target = _mk_session(chat, project=None, title="平台会话")
    sid = target["id"]

    out = _record(chat, project="proj-A", session_id=sid)

    target_raw = _raw(chat, sid)
    assert "projectId" not in target_raw
    assert target_raw["messages"] == []
    assert out["id"] != sid
    assert out["projectId"] == "proj-A"


def test_platform_plugin_cannot_write_into_project_session() -> None:
    """平台层插件不得把问答写进同用户的项目层会话。"""
    chat = CoreChatService()
    target = _mk_session(chat, project="proj-B", title="项目B会话")
    sid = target["id"]

    out = _record(chat, project=None, session_id=sid)

    target_raw = _raw(chat, sid)
    assert target_raw["messages"] == []
    assert target_raw["projectId"] == "proj-B"
    assert out["id"] != sid
    assert "projectId" not in out  # 新会话落在平台层


def test_other_users_session_not_written_even_in_same_project() -> None:
    """即便项目一致，他人会话也不得被串写（owner 隔离与项目隔离叠加）。"""
    chat = CoreChatService()
    target = _mk_session(chat, owner="u-2", project="proj-A", title="他人会话")
    sid = target["id"]

    out = _record(chat, project="proj-A", session_id=sid, owner="u-1")

    assert _raw(chat, sid)["messages"] == []
    assert out["id"] != sid
    assert out["ownerUserId"] == "u-1"


def test_same_project_session_id_appends_and_promotes() -> None:
    """正例：同项目会话凭 sessionId 追加问答并置顶，不新建会话。"""
    chat = CoreChatService()
    target = _mk_session(chat, project="proj-A", title="项目A会话")
    sid = target["id"]
    _mk_session(chat, project="proj-A", title="项目A另一会话")  # 占据列表首位

    out = _record(chat, project="proj-A", session_id=sid)

    assert out["id"] == sid
    assert out["messageCount"] == 2
    assert chat._sessions[0]["id"] == sid  # 已置顶
    assert len(chat._sessions) == 2  # 未新建


def test_platform_session_id_appends_within_platform() -> None:
    """正例：平台层会话凭 sessionId 在平台层内追加，不新建、不串入项目。"""
    chat = CoreChatService()
    target = _mk_session(chat, project=None, title="平台会话")
    sid = target["id"]

    out = _record(chat, project=None, session_id=sid)

    assert out["id"] == sid
    assert out["messageCount"] == 2
    assert "projectId" not in out
    assert len(chat._sessions) == 1


def test_missing_created_id_raises_instead_of_writing_first_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """新建后未命中必须抛 ServiceError，严禁回退写进列表首个无关（他人）会话。"""
    chat = CoreChatService()
    victim = _mk_session(chat, owner="u-2", project="proj-B", title="无辜会话")
    victim_sid = victim["id"]

    def _ghost_create(payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        # 模拟“新建 id 未命中”：返回一个不在 self._sessions 中的 id。
        return {"id": "sess-ghost"}

    monkeypatch.setattr(chat, "create_session", _ghost_create)

    with pytest.raises(ServiceError) as ei:
        _record(chat, project="proj-A")

    assert ei.value.code == "session_not_found"
    assert _raw(chat, victim_sid)["messages"] == []  # 首个会话未被串写
