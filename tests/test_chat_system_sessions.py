"""LLM 对话「系统执行会话」：主动唤醒运行归并进独立的 kind=system 会话，主会话只留用户对话。

覆盖口径：
- 同一唤醒多次运行 → 同一个系统会话、消息累加、未读在该会话上递增；主会话消息与未读不变；
- 另一唤醒 → 另一个系统会话；其它用户看不到也改不了；
- 列表 / 详情序列化补 origin（老会话缺省 user）与 projectName（有项目 / 无项目 / 项目不存在）；
- deliverToMain 已退役：旧请求体不报错且不再影响投递；事件 payload 带目标 sessionId。
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from wharttest_server.app import create_app
from wharttest_services.wakeups import CoreAgentWakeupService

SESSIONS_URL = "/api/v1/chat/sessions"

_MODEL_BODY = {
    "id": "m-sys-run",
    "name": "SysRunModel",
    "provider": "OpenAI",
    "vendor": "openai-completions",
    "modelId": "gpt-sys-run",
    "modelType": "chat",
    "baseUrl": "https://mock.sysrun.local/v1",
    "apiKey": "sk-mock-sysrun",
    "enabled": True,
    "isDefault": True,
    "stream": False,
    "supportsTools": True,
}


def _login(client: TestClient, email: str, password: str) -> None:
    resp = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


def _chat_completion(content: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-sys-run",
            "object": "chat.completion",
            "created": 1,
            "model": "gpt-sys-run",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 90, "completion_tokens": 30, "total_tokens": 120},
        },
    )


def _memory_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, require_auth: bool = False
) -> tuple[Any, Any, list[tuple[str, str, str, dict[str, Any]]]]:
    """显式内存模式 app + mock LLM + 事件总线探针（记录 publish 的事件 payload）。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=require_auth)
    rt = app.state.runtime
    mock_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: _chat_completion("【高风险】无阻塞\n【建议】继续观察。"))
    )
    rt.agent_runner._http_client_factory = lambda: mock_client
    published: list[tuple[str, str, str, dict[str, Any]]] = []
    original_publish = rt.chat_events.publish

    def _spy_publish(tenant_id: str, user_id: str, event_type: str, data: dict[str, Any]) -> int:
        published.append((tenant_id, user_id, event_type, copy.deepcopy(data)))
        return original_publish(tenant_id, user_id, event_type, data)

    rt.chat_events.publish = _spy_publish
    return app, rt, published


def _item_by_id(items: list[dict[str, Any]], session_id: str) -> dict[str, Any]:
    return next(item for item in items if item["id"] == session_id)


@pytest.mark.asyncio
async def test_wakeup_runs_merge_into_one_system_session_and_leave_main_session_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一唤醒两次运行 → 一个系统会话、两条消息、unreadCount=2；另一唤醒 → 另一个系统会话；主会话零变化。"""
    app, rt, published = _memory_app(tmp_path, monkeypatch)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post("/api/v1/ai/models", json=_MODEL_BODY)).status_code == 200
        pid = (
            await client.post(
                "/api/v1/projects", json={"key": "coreapp", "name": "核心交易平台", "lead": "段先生"}
            )
        ).json()["id"]

        # deliverToMain 已退役：旧请求体带该字段照样 200，响应里不再回显
        wk_a = (
            await client.post(
                "/api/v1/chat/wakeups",
                json={
                    "name": "定时晨报",
                    "triggerType": "cron",
                    "cronExpr": "0 9 * * *",
                    "projectId": pid,
                    "prompt": "输出今日项目晨报",
                    "deliverToMain": True,
                },
            )
        ).json()
        assert wk_a["id"].startswith("wk-") and "deliverToMain" not in wk_a
        wk_b = (
            await client.post(
                "/api/v1/chat/wakeups",
                json={
                    "name": "全局巡检",
                    "triggerType": "cron",
                    "cronExpr": "0 8 * * *",
                    "prompt": "全局巡检",
                    "deliverToMain": False,
                },
            )
        ).json()
        assert "deliverToMain" not in wk_b
        # 更新同样忽略该字段
        r_put = await client.put(f"/api/v1/chat/wakeups/{wk_a['id']}", json={"deliverToMain": False})
        assert r_put.status_code == 200, r_put.text
        assert "deliverToMain" not in r_put.json()

        # 1. 同一唤醒运行两次 → 同一个系统会话，消息与未读累加
        res1 = await rt.proactive_runner.run_wakeup_now_async(
            tenant_id="t-1", user_id="u-admin", wakeup_id=wk_a["id"]
        )
        assert res1["status"] == "succeeded"
        sys_sess = res1["session"]
        sid = sys_sess["id"]
        assert sid.startswith("sys-")
        assert sys_sess["kind"] == "system" and sys_sess["origin"] == "system"
        assert sys_sess["deletable"] is True and "autoTitle" not in sys_sess
        assert sys_sess["title"] == "定时晨报"
        assert sys_sess["wakeupId"] == wk_a["id"] and sys_sess["wakeupName"] == "定时晨报"
        assert sys_sess["triggerType"] == "cron"
        assert sys_sess["projectId"] == pid and sys_sess["layer"] == "project"
        assert sys_sess["ownerUserId"] == "u-admin" and sys_sess["tenantId"] == "t-1"
        assert sys_sess["unreadCount"] == 1 and sys_sess["messageCount"] == 1
        assert sys_sess["stats"]["tokenTotal"] == 120
        msg1 = res1["message"]
        assert msg1["proactive"] is True and msg1["wakeupId"] == wk_a["id"]
        assert msg1["triggerType"] == "cron" and msg1["triggerSummary"]
        assert res1["run"]["messageId"] == msg1["id"]

        res2 = await rt.proactive_runner.run_wakeup_now_async(
            tenant_id="t-1", user_id="u-admin", wakeup_id=wk_a["id"]
        )
        assert res2["status"] == "succeeded"
        assert res2["session"]["id"] == sid
        assert res2["message"]["id"] != msg1["id"]
        assert res2["session"]["unreadCount"] == 2
        assert res2["session"]["messageCount"] == 2
        assert res2["session"]["stats"]["tokenTotal"] == 240

        # 2. 另一唤醒 → 另一个系统会话（平台层、无项目）
        res_b = await rt.proactive_runner.run_wakeup_now_async(
            tenant_id="t-1", user_id="u-admin", wakeup_id=wk_b["id"]
        )
        assert res_b["status"] == "succeeded"
        assert res_b["session"]["id"] != sid
        assert res_b["session"]["title"] == "全局巡检"
        assert "projectId" not in res_b["session"] and res_b["session"]["layer"] == "platform"

        # 3. 主会话只留用户对话：没有主动消息、未读不再递增
        main_sess = (await client.get("/api/v1/chat/main-session")).json()
        assert main_sess["kind"] == "main" and main_sess["origin"] == "user"
        assert main_sess["messages"] == [] and main_sess["unreadCount"] == 0

        # 4. 列表 summary 带 origin / kind / wakeupId / triggerType / projectName，主会话仍置顶
        listing = (await client.get(SESSIONS_URL, params={"summary_only": "true"})).json()
        assert listing["items"][0]["kind"] == "main"
        item_a = _item_by_id(listing["items"], sid)
        assert item_a["origin"] == "system" and item_a["kind"] == "system"
        assert item_a["wakeupId"] == wk_a["id"] and item_a["triggerType"] == "cron"
        assert item_a["projectId"] == pid and item_a["projectName"] == "核心交易平台"
        assert item_a["unreadCount"] == 2 and item_a["totalMessages"] == 2 and item_a["messages"] == []
        item_b = _item_by_id(listing["items"], res_b["session"]["id"])
        assert item_b["origin"] == "system" and item_b["projectName"] is None
        assert _item_by_id(listing["items"], main_sess["id"])["origin"] == "user"

        # 5. 详情同口径，且运行记录的 messageId 指向系统会话里的消息
        detail = (await client.get(f"{SESSIONS_URL}/{sid}")).json()
        assert detail["origin"] == "system" and detail["kind"] == "system"
        assert detail["wakeupId"] == wk_a["id"] and detail["projectName"] == "核心交易平台"
        assert [m["id"] for m in detail["messages"]] == [msg1["id"], res2["message"]["id"]]
        assert all(m["proactive"] is True for m in detail["messages"])

        # 6. 事件 payload 带目标 sessionId（proactive_message 与 wakeup_run_updated 均带）
        pro_events = [e for e in published if e[2] == "proactive_message"]
        run_events = [e for e in published if e[2] == "wakeup_run_updated"]
        assert len(pro_events) == 3 and len(run_events) == 3
        assert [e[3]["sessionId"] for e in pro_events] == [sid, sid, res_b["session"]["id"]]
        assert [e[3]["unreadCount"] for e in pro_events] == [1, 2, 1]
        assert [e[3]["sessionId"] for e in run_events] == [sid, sid, res_b["session"]["id"]]
        assert run_events[0][3]["run"]["messageId"] == msg1["id"]
        assert all(e[0] == "t-1" and e[1] == "u-admin" for e in published)


@pytest.mark.asyncio
async def test_system_session_list_and_detail_project_name_three_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """projectName 三种口径：有项目 → 项目名；无项目 → None；项目不存在 / 无权 → None（不抛错）。"""
    app, rt, _ = _memory_app(tmp_path, monkeypatch)
    chat = rt.core.chat

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        pid = (
            await client.post(
                "/api/v1/projects", json={"key": "sysproj", "name": "系统会话项目", "lead": "段先生"}
            )
        ).json()["id"]

        with_proj, _ = chat.append_system_run_message(
            owner_user_id="u-admin",
            tenant_id="t-1",
            project_id=pid,
            wakeup_id="wk-with-proj",
            wakeup_name="项目巡检",
            trigger_type="repo_sync",
            trigger_summary="仓库同步 · trade-core",
            content="有项目",
        )
        no_proj, _ = chat.append_system_run_message(
            owner_user_id="u-admin",
            tenant_id="t-1",
            wakeup_id="wk-no-proj",
            wakeup_name=" ",
            trigger_type="once",
            trigger_summary="一次性定时",
            content="无项目",
        )
        ghost_proj, _ = chat.append_system_run_message(
            owner_user_id="u-admin",
            tenant_id="t-1",
            project_id="proj-missing",
            wakeup_id="wk-ghost",
            wakeup_name="幽灵项目巡检",
            trigger_type="version_changeset",
            trigger_summary="版本变更 · v1.2",
            content="项目不存在",
        )
        # wakeup_name 为空时标题回落「系统执行」
        assert no_proj["title"] == "系统执行"

        listing = (await client.get(SESSIONS_URL, params={"summary_only": "true"})).json()
        items = {item["id"]: item for item in listing["items"]}
        assert items[with_proj["id"]]["projectName"] == "系统会话项目"
        assert items[no_proj["id"]]["projectName"] is None and "projectId" not in items[no_proj["id"]]
        # 项目已不在：出站不再带失效的 projectId（前端不会拿它去拉项目私有模型 / 上下文），
        # 原属项目与状态改由 projectContext 说明（WHTEST-1250）。
        assert "projectId" not in items[ghost_proj["id"]]
        assert items[ghost_proj["id"]]["projectName"] is None
        assert items[ghost_proj["id"]]["projectContext"] == {
            "state": "deleted",
            "projectId": "proj-missing",
            "projectName": None,
        }
        assert items[ghost_proj["id"]]["triggerSummary"] == "版本变更 · v1.2"
        assert all(items[s["id"]]["origin"] == "system" for s in (with_proj, no_proj, ghost_proj))

        detail = (await client.get(f"{SESSIONS_URL}/{ghost_proj['id']}")).json()
        assert detail["projectName"] is None and "projectId" not in detail
        assert detail["projectContext"]["state"] == "deleted"
        # 非 summary 列表同样补齐
        full = (await client.get(SESSIONS_URL)).json()
        assert _item_by_id(full["items"], with_proj["id"])["projectName"] == "系统会话项目"


def test_system_sessions_are_private_per_user_and_behave_like_topic_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """其它用户看不到 / 改不了别人的系统会话；本人可重命名、可删除（与 topic 一致，只有主会话受保护）。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime

    with TestClient(app) as admin, TestClient(app) as bob:
        _login(admin, "admin@admin.com", "123456")
        admin_uid = admin.get("/api/v1/chat/main-session").json()["ownerUserId"]

        sys_sess, _ = rt.core.chat.append_system_run_message(
            owner_user_id=admin_uid,
            tenant_id="t-1",
            wakeup_id="wk-admin-private",
            wakeup_name="管理员巡检",
            trigger_type="cron",
            trigger_summary="定时巡检",
            content="仅管理员可见",
        )
        sid = sys_sess["id"]
        # 老会话缺 origin：列表 / 详情按 user 补齐；用户新建的会话显式 origin=user
        legacy = next(s for s in rt.core.chat._sessions if s.get("kind") != "system")
        legacy.pop("origin", None)
        created = admin.post(SESSIONS_URL, json={"title": "普通对话"}).json()
        assert created["origin"] == "user"

        listing = admin.get(SESSIONS_URL, params={"summary_only": "true"}).json()
        assert _item_by_id(listing["items"], legacy["id"])["origin"] == "user"
        assert _item_by_id(listing["items"], sid)["origin"] == "system"
        detail = admin.get(f"{SESSIONS_URL}/{legacy['id']}").json()
        assert detail["origin"] == "user" and "projectName" in detail

        # 重命名：与详情同构，且不改 origin
        renamed = admin.patch(f"{SESSIONS_URL}/{sid}", json={"title": "  每日巡检记录  "})
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["title"] == "每日巡检记录"
        assert set(renamed.json()) == set(admin.get(f"{SESSIONS_URL}/{sid}").json())
        assert renamed.json()["origin"] == "system" and renamed.json()["kind"] == "system"

        # 另一用户严格隔离：列表不含、详情 / 重命名 / 删除一律 404
        role = admin.post(
            "/api/v1/roles",
            json={
                "name": "对话成员",
                "code": "sys_member",
                "dataScope": "本项目",
                "permissions": ["project.view"],
                "assignable": True,
            },
        ).json()
        admin.post(
            "/api/v1/users/invite",
            json={
                "email": "bob.sys@example.com",
                "displayName": "Bob",
                "role": role["id"],
                "initialPassword": "UserPass@12345",
            },
        )
        _login(bob, "bob.sys@example.com", "UserPass@12345")
        bob_ids = {item["id"] for item in bob.get(SESSIONS_URL).json()["items"]}
        assert sid not in bob_ids and created["id"] not in bob_ids
        assert bob.get(f"{SESSIONS_URL}/{sid}").status_code == 404
        assert bob.patch(f"{SESSIONS_URL}/{sid}", json={"title": "x"}).status_code == 404
        assert bob.delete(f"{SESSIONS_URL}/{sid}").status_code == 404
        assert _item_by_id(admin.get(SESSIONS_URL).json()["items"], sid)["title"] == "每日巡检记录"

        # 本人可删除系统会话；主会话仍受保护
        r_del = admin.delete(f"{SESSIONS_URL}/{sid}")
        assert r_del.status_code == 200 and r_del.json()["deleted"] == sid
        assert sid not in {item["id"] for item in admin.get(SESSIONS_URL).json()["items"]}
        assert (
            admin.delete(f"{SESSIONS_URL}/{admin.get('/api/v1/chat/main-session').json()['id']}").status_code
            == 400
        )


@pytest.mark.asyncio
async def test_system_session_read_clears_unread_and_is_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """通用已读接口：系统会话运行两次 unread=2 → read 后 unread=0 且响应含 origin=system；他人调 read 404。"""
    app, rt, published = _memory_app(tmp_path, monkeypatch, require_auth=True)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as admin:
        r_login = await admin.post(
            "/api/v1/auth/login", json={"email": "admin@admin.com", "password": "123456"}
        )
        assert r_login.status_code == 200, r_login.text
        assert (await admin.post("/api/v1/ai/models", json=_MODEL_BODY)).status_code == 200
        admin_uid = (await admin.get("/api/v1/chat/main-session")).json()["ownerUserId"]
        wk = (
            await admin.post(
                "/api/v1/chat/wakeups",
                json={"name": "已读巡检", "triggerType": "cron", "cronExpr": "0 9 * * *", "prompt": "巡检"},
            )
        ).json()

        for _ in range(2):
            res = await rt.proactive_runner.run_wakeup_now_async(
                tenant_id="t-1", user_id=admin_uid, wakeup_id=wk["id"]
            )
            assert res["status"] == "succeeded"
        sid = res["session"]["id"]
        assert (await admin.get(f"{SESSIONS_URL}/{sid}")).json()["unreadCount"] == 2

        # 他人调 read → 404（沿用 session_not_found，不泄露存在性），且不影响未读
        role = (
            await admin.post(
                "/api/v1/roles",
                json={
                    "name": "已读成员",
                    "code": "sys_reader",
                    "dataScope": "本项目",
                    "permissions": ["project.view"],
                    "assignable": True,
                },
            )
        ).json()
        await admin.post(
            "/api/v1/users/invite",
            json={
                "email": "bob.read@example.com",
                "displayName": "Bob",
                "role": role["id"],
                "initialPassword": "UserPass@12345",
            },
        )
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as bob:
            assert (
                await bob.post(
                    "/api/v1/auth/login", json={"email": "bob.read@example.com", "password": "UserPass@12345"}
                )
            ).status_code == 200
            r_forbidden = await bob.post(f"{SESSIONS_URL}/{sid}/read")
            assert r_forbidden.status_code == 404, r_forbidden.text
            assert r_forbidden.json()["code"] == "session_not_found"
            assert (await bob.post(f"{SESSIONS_URL}/sess-404/read")).status_code == 404
        assert (await admin.get(f"{SESSIONS_URL}/{sid}")).json()["unreadCount"] == 2

        # 本人 read → unread=0，响应带 origin=system / projectName；
        # WHTEST-970：已读响应仅含摘要（messages 为空、不带 turnIndex），不再回全量历史。
        r_read = await admin.post(f"{SESSIONS_URL}/{sid}/read")
        assert r_read.status_code == 200, r_read.text
        body = r_read.json()
        assert body["unreadCount"] == 0
        assert body["origin"] == "system" and body["kind"] == "system"
        assert body["wakeupId"] == wk["id"] and body["projectName"] is None
        assert body["messages"] == [] and body["messageCount"] == 2
        assert body["totalMessages"] == 2 and body["hasMore"] is True
        assert "turnIndex" not in body
        detail = (await admin.get(f"{SESSIONS_URL}/{sid}")).json()
        assert detail["unreadCount"] == 0
        # 摘要字段与详情一致，正文仍由详情分页返回
        assert body["totalMessages"] == detail["totalMessages"] == len(detail["messages"]) == 2
        assert body["latestTurnTitle"] == detail["latestTurnTitle"]
        # 有变化才落盘并广播 unread_updated（其它标签页刷新角标）；幂等重复 read 仍 200
        assert published[-1][:3] == ("t-1", admin_uid, "unread_updated")
        assert published[-1][3] == {"sessionId": sid, "unreadCount": 0}
        assert (await admin.post(f"{SESSIONS_URL}/{sid}/read")).json()["unreadCount"] == 0
        assert sum(1 for e in published if e[2] == "unread_updated") == 1


def test_wakeup_service_silently_drops_retired_deliver_to_main() -> None:
    """服务层创建 / 更新忽略 deliverToMain：入参兼容不报错，输出不再回显，落库恒为默认值。"""
    svc = CoreAgentWakeupService()
    created = svc.create_wakeup(
        tenant_id="t-sys",
        user_id="u-sys",
        name="退役字段巡检",
        trigger_type="cron",
        cron_expr="0 9 * * *",
        prompt="p",
        deliver_to_main=False,
    )
    assert "deliverToMain" not in created
    assert svc._store.get_wakeup("t-sys", "u-sys", created["id"])["deliver_to_main"] == 1

    updated = svc.update_wakeup(
        tenant_id="t-sys", user_id="u-sys", wakeup_id=created["id"], patch={"deliverToMain": False}
    )
    assert "deliverToMain" not in updated
    assert svc._store.get_wakeup("t-sys", "u-sys", created["id"])["deliver_to_main"] == 1


@pytest.mark.asyncio
async def test_plugin_sessions_and_legacy_source_plugin_resolve_to_system_while_user_create_is_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """插件发起的会话（含 plugin_id 为空与存量 sourcePlugin）一律归 system；新对话与主会话恒为 user。"""
    app, rt, _ = _memory_app(tmp_path, monkeypatch)
    chat = rt.core.chat

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1. begin_plugin_ai_turn（有 plugin_id）与 finish_plugin_ai_turn
        started = chat.begin_plugin_ai_turn(
            title="文档评审 · 登录规范",
            user_content="请评审登录规范",
            plugin_id="requirements",
            owner_user_id="u-admin",
            tenant_id="t-1",
            layer="platform",
        )
        sid_begin = started["session"]["id"]
        assert started["session"]["origin"] == "system"
        finished = chat.finish_plugin_ai_turn(
            sid_begin,
            assistant_msg_id=started["assistantMessage"]["id"],
            assistant_content='{"score": 90}',
            owner_user_id="u-admin",
            tenant_id="t-1",
        )
        assert finished is not None
        assert finished["session"]["origin"] == "system"

        # 2. record_plugin_ai_turn（有 plugin_id 与 plugin_id 为空两种情形）
        rec_with_plugin = chat.record_plugin_ai_turn(
            title="需求拆解 · 用户注册",
            user_content="拆解需求",
            assistant_content='{"modules": []}',
            plugin_id="requirements",
            owner_user_id="u-admin",
            tenant_id="t-1",
            layer="platform",
        )
        assert rec_with_plugin["origin"] == "system"

        rec_no_plugin = chat.record_plugin_ai_turn(
            title="匿名插件分析",
            user_content="分析",
            assistant_content="完成",
            plugin_id="",
            owner_user_id="u-admin",
            tenant_id="t-1",
            layer="platform",
        )
        assert rec_no_plugin["origin"] == "system"

        # 3. 模拟存量插件会话：分别缺失 origin、或曾误落成 origin="user"
        legacy_missing = chat.create_session(
            {"title": "存量缺origin插件会话"},
            owner_user_id="u-admin",
            tenant_id="t-1",
        )
        raw_missing = next(s for s in chat._sessions if s["id"] == legacy_missing["id"])
        raw_missing.pop("origin", None)
        raw_missing["sourcePlugin"] = "requirements"

        legacy_wrong_user = chat.create_session(
            {"title": "存量误标user插件会话"},
            owner_user_id="u-admin",
            tenant_id="t-1",
        )
        raw_wrong = next(s for s in chat._sessions if s["id"] == legacy_wrong_user["id"])
        raw_wrong["origin"] = "user"
        raw_wrong["sourcePlugin"] = "test-cases"

        # 4. POST /api/v1/chat/sessions 即使伪造 origin="system" 也强制落为 user
        user_created_resp = await client.post(
            SESSIONS_URL,
            json={"title": "用户新对话", "origin": "system"},
        )
        assert user_created_resp.status_code == 200, user_created_resp.text
        user_created = user_created_resp.json()
        assert user_created["origin"] == "user"

        # 主会话始终为 user
        main_sess = (await client.get("/api/v1/chat/main-session")).json()
        assert main_sess["origin"] == "user"

        # 5. 列表（summary_only=true 与全量）、详情、重命名均统一按口径返回 origin
        for params in ({"summary_only": "true"}, {}):
            listing = (await client.get(SESSIONS_URL, params=params)).json()["items"]
            for sid in (
                sid_begin,
                rec_with_plugin["id"],
                rec_no_plugin["id"],
                legacy_missing["id"],
                legacy_wrong_user["id"],
            ):
                assert _item_by_id(listing, sid)["origin"] == "system", (params, sid)
            assert _item_by_id(listing, user_created["id"])["origin"] == "user"
            assert _item_by_id(listing, main_sess["id"])["origin"] == "user"

        for sid in (
            sid_begin,
            rec_with_plugin["id"],
            rec_no_plugin["id"],
            legacy_missing["id"],
            legacy_wrong_user["id"],
        ):
            detail = (await client.get(f"{SESSIONS_URL}/{sid}")).json()
            assert detail["origin"] == "system"

        renamed = await client.patch(
            f"{SESSIONS_URL}/{legacy_wrong_user['id']}",
            json={"title": "重命名存量插件会话"},
        )
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["origin"] == "system"
