"""Phase 2 验收测试：主动唤醒（Cron + 项目事件）、后台只读安全边界、系统执行会话投递、SSE 推送与 PG 持久化。"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from wharttest_contracts import ServiceError
from wharttest_server.app import create_app
from wharttest_services.wakeups import (
    CoreAgentWakeupService,
    PgAgentWakeupStore,
    is_in_quiet_hours,
    next_cron_run,
    parse_cron,
)


def _login(client: TestClient, email: str, password: str) -> None:
    resp = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


def _chat_completion(
    message: dict[str, Any], *, finish_reason: str = "stop"
) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-wakeup-test",
            "object": "chat.completion",
            "created": 1,
            "model": "gpt-wakeup-test",
            "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
            "usage": {"prompt_tokens": 90, "completion_tokens": 30, "total_tokens": 120},
        },
    )


def test_cron_parser_next_run_and_quiet_hours() -> None:
    # 2026-12-04 is Friday (Asia/Shanghai UTC+8)
    base = datetime(2026, 12, 4, 0, 30, tzinfo=UTC)  # 08:30 CST Friday
    nxt = next_cron_run("0 9 * * 1-5", "Asia/Shanghai", after=base)
    assert nxt == datetime(2026, 12, 4, 1, 0, tzinfo=UTC)  # 09:00 CST Friday

    # Friday 09:30 CST -> jumps over weekend to Monday 2026-12-07 09:00 CST (01:00 UTC)
    fri_after = datetime(2026, 12, 4, 1, 30, tzinfo=UTC)
    mon = next_cron_run("0 9 * * 1-5", "Asia/Shanghai", after=fri_after)
    assert mon == datetime(2026, 12, 7, 1, 0, tzinfo=UTC)

    # Weekday 0 and 7 both map to Sunday
    assert parse_cron("0 8 * * 7").weekdays == frozenset({0})
    assert parse_cron("*/15 * * * *").minutes == frozenset({0, 15, 30, 45})

    with pytest.raises(ServiceError) as exc_bad:
        parse_cron("invalid cron")
    assert exc_bad.value.code == "invalid_cron_expr"

    with pytest.raises(ServiceError) as exc_impossible:
        next_cron_run("0 9 30 2 *", "UTC", after=base)
    assert exc_impossible.value.code == "invalid_cron_expr"

    # 跨午夜静默时段 23:00–08:00（Asia/Shanghai）
    t_2330_cst = datetime(2026, 12, 4, 15, 30, tzinfo=UTC)  # 23:30 CST
    t_0730_cst = datetime(2026, 12, 4, 23, 30, tzinfo=UTC)  # 07:30 CST (+1d)
    t_0900_cst = datetime(2026, 12, 4, 1, 0, tzinfo=UTC)  # 09:00 CST
    assert is_in_quiet_hours(t_2330_cst, "Asia/Shanghai", "23:00", "08:00") is True
    assert is_in_quiet_hours(t_0730_cst, "Asia/Shanghai", "23:00", "08:00") is True
    assert is_in_quiet_hours(t_0900_cst, "Asia/Shanghai", "23:00", "08:00") is False


def test_wakeup_run_summary_keeps_full_text_beyond_legacy_caps() -> None:
    """WHTEST-1176 回归：执行记录 summary 存全文，不再按旧逻辑截断（曾先压平换行截 240、再截 300）。"""
    svc = CoreAgentWakeupService()
    w = svc.create_wakeup(
        tenant_id="t-sum",
        user_id="u-sum",
        name="长结果规则",
        trigger_type="cron",
        cron_expr="0 9 * * *",
        timezone="Asia/Shanghai",
        prompt="输出长晨报",
    )
    run = svc.start_run(wakeup=w, trigger_source="cron")
    long_summary = "【高风险】无阻塞。\n【变更】核心接口回归全部通过。\n【建议】优先复核支付域用例。" + (
        "补充结论行，用于超过旧 300 字上限并验证换行保留。" * 12
    )
    assert len(long_summary) > 300 and "\n" in long_summary

    finished = svc.finish_run(
        tenant_id="t-sum",
        wakeup_id=w["id"],
        run_id=run["id"],
        status="succeeded",
        message_id="m-full",
        summary=long_summary,
    )
    assert finished["summary"] == long_summary

    runs = svc.list_runs(tenant_id="t-sum", user_id="u-sum", wakeup_id=w["id"])
    assert runs["items"][0]["summary"] == long_summary

    listed = svc.list_wakeups(tenant_id="t-sum", user_id="u-sum")
    assert listed["items"][0]["lastSummary"] == long_summary


def test_wakeup_crud_isolation_validation_and_project_delete_purge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=True)

    with TestClient(app) as admin, TestClient(app) as bob:
        _login(admin, "admin@admin.com", "123456")
        proj = admin.post(
            "/api/v1/projects",
            json={"key": "wkproj", "name": "主动巡检项目", "lead": "段先生"},
        ).json()
        pid = proj["id"]

        # 创建 Cron 规则与项目事件规则
        r1 = admin.post(
            "/api/v1/chat/wakeups",
            json={
                "name": "工作日晨报",
                "triggerType": "cron",
                "cronExpr": "0 9 * * 1-5",
                "timezone": "Asia/Shanghai",
                "prompt": "帮我总结今日风险与重点事项",
                "quietStart": "23:00",
                "quietEnd": "08:00",
            },
        )
        assert r1.status_code == 200, r1.text
        w1 = r1.json()
        assert w1["triggerType"] == "cron"
        assert w1["nextRunAt"] is not None

        r2 = admin.post(
            "/api/v1/chat/wakeups",
            json={
                "name": "仓库同步速报",
                "triggerType": "repo_sync",
                "projectId": pid,
                "prompt": "汇总本次代码同步的影响模块",
                "cooldownSeconds": 600,
            },
        )
        assert r2.status_code == 200, r2.text
        w2 = r2.json()
        assert w2["projectId"] == pid

        # 参数校验 fail-closed
        assert (
            admin.post(
                "/api/v1/chat/wakeups",
                json={"name": "坏表达式", "triggerType": "cron", "cronExpr": "99 * * * *", "prompt": "x"},
            ).status_code
            == 400
        )
        assert (
            admin.post(
                "/api/v1/chat/wakeups",
                json={"name": "残缺静默", "triggerType": "repo_sync", "prompt": "x", "quietStart": "23:00"},
            ).status_code
            == 400
        )

        # 另一用户严格隔离（看不到也改/删/跑不了管理员的规则）
        role = admin.post(
            "/api/v1/roles",
            json={
                "name": "唤醒成员",
                "code": "wk_member",
                "dataScope": "本项目",
                "permissions": ["project.view"],
                "assignable": True,
            },
        ).json()
        admin.post(
            "/api/v1/users/invite",
            json={
                "email": "bob.wk@example.com",
                "displayName": "Bob",
                "role": role["id"],
                "initialPassword": "UserPass@12345",
            },
        )
        _login(bob, "bob.wk@example.com", "UserPass@12345")
        assert bob.get("/api/v1/chat/wakeups").json()["items"] == []
        assert bob.put(f"/api/v1/chat/wakeups/{w1['id']}", json={"enabled": False}).status_code == 404
        assert bob.delete(f"/api/v1/chat/wakeups/{w1['id']}").status_code == 404
        assert bob.post(f"/api/v1/chat/wakeups/{w1['id']}/run").status_code == 404
        # 无权访问目标项目时绑定失败（403/404）
        assert (
            bob.post(
                "/api/v1/chat/wakeups",
                json={"name": "越权监听", "triggerType": "repo_sync", "projectId": pid, "prompt": "hi"},
            ).status_code
            in (403, 404)
        )

        # 删除项目自动清理绑定该项目的主动唤醒规则，保留全局规则
        assert admin.delete(f"/api/v1/projects/{pid}").status_code == 200
        remaining_ids = {item["id"] for item in admin.get("/api/v1/chat/wakeups").json()["items"]}
        assert w2["id"] not in remaining_ids
        assert w1["id"] in remaining_ids


@pytest.mark.asyncio
async def test_proactive_cron_event_memory_readonly_and_sse_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """全链路验证：Cron 到期 + 仓库同步事件 → AgentScope 读长期记忆（纯只读工具）→ 系统执行会话投递 → 未读计数 & SSE 推送 → 冷却/静默与手动穿透。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=False)
    rt = app.state.runtime

    captured_requests: list[dict[str, Any]] = []

    def _llm_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_requests.append(body)
        return _chat_completion(
            {"role": "assistant", "content": "【高风险】无阻塞\n【变更】已检查最新仓库同步\n【建议】今日优先复核核心接口回归。"}
        )

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_llm_handler))
    rt.agent_runner._http_client_factory = lambda: mock_client

    # 预先写入一条用户长期记忆，验证后台主动唤醒能够自动读取用户的输出风格偏好
    rt.core.agent_memory.upsert_memory(
        tenant_id="t-1",
        user_id="u-admin",
        title="晨报输出习惯",
        content="所有主动汇报必须按【高风险】【变更】【建议】三段输出。",
        description="生成任何巡检或主动汇报时读取",
        mem_type="feedback",
        filename="briefing_format.md",
        pinned=True,
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (
            await client.post(
                "/api/v1/ai/models",
                json={
                    "id": "m-wk",
                    "name": "WakeupModel",
                    "provider": "OpenAI",
                    "vendor": "openai-completions",
                    "modelId": "gpt-wakeup-test",
                    "modelType": "chat",
                    "baseUrl": "https://mock.wakeup.local/v1",
                    "apiKey": "sk-mock-wakeup",
                    "enabled": True,
                    "isDefault": True,
                    "stream": False,
                    "supportsTools": True,
                },
            )
        ).status_code == 200

        proj = (
            await client.post(
                "/api/v1/projects",
                json={"key": "coreapp", "name": "核心交易平台", "lead": "段先生"},
            )
        ).json()
        pid = proj["id"]

        wk_cron = (
            await client.post(
                "/api/v1/chat/wakeups",
                json={
                    "name": "定时晨报",
                    "triggerType": "cron",
                    "cronExpr": "0 9 * * *",
                    "timezone": "Asia/Shanghai",
                    "projectId": pid,
                    "prompt": "输出今日项目晨报",
                    "quietStart": "23:00",
                    "quietEnd": "08:00",
                },
            )
        ).json()

        wk_repo = (
            await client.post(
                "/api/v1/chat/wakeups",
                json={
                    "name": "仓库同步巡检",
                    "triggerType": "repo_sync",
                    "projectId": pid,
                    "prompt": "分析本次仓库同步的风险与影响面",
                    "cooldownSeconds": 600,
                    "quietStart": "23:00",
                    "quietEnd": "08:00",
                },
            )
        ).json()

        # 启动实时 SSE 订阅协程，验证实时收到 connected / proactive_message / unread_updated
        received_events: list[dict[str, Any]] = []
        sub_gen = rt.chat_events.subscribe("t-1", "u-admin", heartbeat_seconds=10.0)
        first_chunk = await anext(sub_gen)
        assert '"connected"' in first_chunk

        async def _drain_one() -> dict[str, Any]:
            line = await asyncio.wait_for(anext(sub_gen), timeout=3.0)
            assert line.startswith("data: ")
            evt = json.loads(line[6:].strip())
            received_events.append(evt)
            return evt

        try:
            # 1. Cron 到期触发（选取次日 09:05 CST，避开静默时段）
            due_dt = datetime.fromisoformat(wk_cron["nextRunAt"]) + timedelta(minutes=1)
            cron_results = await rt.proactive_runner.poll_once(now=due_dt)
            assert len(cron_results) == 1
            assert cron_results[0]["status"] == "succeeded"

            evt1 = await _drain_one()
            evt2 = await _drain_one()
            evt_types = {evt1["type"], evt2["type"]}
            assert evt_types == {"proactive_message", "wakeup_run_updated"}
            pro_evt = evt1 if evt1["type"] == "proactive_message" else evt2
            assert pro_evt["unreadCount"] == 1
            assert pro_evt["message"]["proactive"] is True
            assert pro_evt["message"]["wakeupName"] == "定时晨报"

            # 校验后台执行请求：
            # 1) 注入了长期记忆 MEMORY.md；
            # 2) 只读安全边界：绝不包含写工具（wharttest__memory_upsert / wharttest__wakeup_upsert / Write / Bash）
            req0 = captured_requests[0]
            sys_prompt = "\n".join(str(m.get("content") or "") for m in req0["messages"] if m.get("role") == "system")
            assert "三段输出" in sys_prompt
            sent_tools = {t["function"]["name"] for t in (req0.get("tools") or [])}
            assert {"wharttest__memory_list", "wharttest__memory_read"}.issubset(sent_tools)
            assert "wharttest__memory_upsert" not in sent_tools
            assert "wharttest__memory_delete" not in sent_tools
            assert "wharttest__wakeup_upsert" not in sent_tools
            assert "Write" not in sent_tools
            assert "Bash" not in sent_tools

            # 2. 主动消息归并进该唤醒独立的「系统执行」会话（kind=system）；主会话只留用户对话，未读保持 0
            assert pro_evt["sessionId"] and pro_evt["sessionId"] != "main-u-admin"
            sys_sess = (await client.get(f"/api/v1/chat/sessions/{pro_evt['sessionId']}")).json()
            assert sys_sess["kind"] == "system" and sys_sess["origin"] == "system"
            assert sys_sess["wakeupId"] == wk_cron["id"]
            assert sys_sess["projectId"] == pid and sys_sess["projectName"] == "核心交易平台"
            assert sys_sess["unreadCount"] == 1
            assert sys_sess["messages"][-1]["proactive"] is True
            main_sess = (await client.get("/api/v1/chat/main-session")).json()
            assert main_sess["unreadCount"] == 0
            assert not any(m.get("proactive") is True for m in main_sess["messages"])

            # 3. 主会话已读接口幂等：主会话未读本就为 0，不再广播 unread_updated
            r_read = await client.post("/api/v1/chat/main-session/read")
            assert r_read.status_code == 200
            assert r_read.json()["unreadCount"] == 0

            # 4. 触发 repo_sync 事件（白天 10:00 CST）→ 推送系统执行会话，短时间第二次触发命中冷却跳过
            daytime = datetime(2026, 12, 8, 2, 0, tzinfo=UTC)  # 10:00 CST
            ev_res1 = await rt.proactive_runner.dispatch_project_event_async(
                "repo_sync",
                {
                    "tenantId": "t-1",
                    "projectId": pid,
                    "repoId": "repo-1",
                    "repoName": "trade-core",
                    "branch": "main",
                    "headSha": "abc1234567890",
                    "source": "webhook",
                },
                now=daytime,
            )
            assert len(ev_res1) == 1 and ev_res1[0]["status"] == "succeeded"
            # 校验事件数据被隔离在 <event_data> 内
            user_prompt_repo = "\n".join(
                str(m.get("content") or "") for m in captured_requests[-1]["messages"] if m.get("role") == "user"
            )
            assert "<event_data>" in user_prompt_repo
            assert "trade-core" in user_prompt_repo

            # 1 分钟后再次触发 -> 命中 600s 冷却被跳过
            ev_res2 = await rt.proactive_runner.dispatch_project_event_async(
                "repo_sync",
                {"tenantId": "t-1", "projectId": pid, "repoId": "repo-1", "repoName": "trade-core"},
                now=daytime + timedelta(minutes=1),
            )
            assert len(ev_res2) == 1
            assert ev_res2[0]["status"] == "skipped"
            assert ev_res2[0]["reason"] == "cooldown"

            # 5. 深夜静默时段触发 -> 跳过；手动立即运行 /run -> 穿透静默与冷却直接成功
            night_cst = datetime(2026, 12, 8, 16, 0, tzinfo=UTC)  # 00:00 CST
            ev_night = await rt.proactive_runner.dispatch_project_event_async(
                "repo_sync",
                {"tenantId": "t-1", "projectId": pid, "repoId": "repo-1", "repoName": "trade-core"},
                now=night_cst,
            )
            assert ev_night[0]["status"] == "skipped"
            assert ev_night[0]["reason"] == "quiet_hours"

            r_manual = await client.post(f"/api/v1/chat/wakeups/{wk_repo['id']}/run")
            assert r_manual.status_code == 200, r_manual.text
            assert r_manual.json()["status"] == "succeeded"

            # 6. 运行历史完整记录 succeeded + skipped
            runs = (await client.get(f"/api/v1/chat/wakeups/{wk_repo['id']}/runs")).json()
            statuses = [r["status"] for r in runs["items"]]
            assert "succeeded" in statuses
            assert "skipped" in statuses
        finally:
            await sub_gen.aclose()


@pytest.mark.asyncio
async def test_proactive_run_record_persists_full_result_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-1176 端到端回归：唤醒执行记录落库保存完整结果（不压平换行、不截 240），前端才能折叠 + 悬停看全。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=False)
    rt = app.state.runtime

    full_reply = (
        "【高风险】无阻塞。\n【变更】本次巡检覆盖 12 个模块，全部通过。\n【建议】优先复核支付域回归。\n"
        + "结论补充行：模型输出较长内容时执行记录必须保留全文，验证不再按旧逻辑截断。" * 10
    )

    def _llm_handler(request: httpx.Request) -> httpx.Response:
        return _chat_completion({"role": "assistant", "content": full_reply})

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_llm_handler))
    rt.agent_runner._http_client_factory = lambda: mock_client

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (
            await client.post(
                "/api/v1/ai/models",
                json={
                    "id": "m-wk-full",
                    "name": "WakeupFullTextModel",
                    "provider": "OpenAI",
                    "vendor": "openai-completions",
                    "modelId": "gpt-wakeup-full",
                    "modelType": "chat",
                    "baseUrl": "https://mock.wakeup.local/v1",
                    "apiKey": "sk-mock-wakeup-full",
                    "enabled": True,
                    "isDefault": True,
                    "stream": False,
                    "supportsTools": True,
                },
            )
        ).status_code == 200

        wk = (
            await client.post(
                "/api/v1/chat/wakeups",
                json={
                    "name": "长结果晨报",
                    "triggerType": "cron",
                    "cronExpr": "0 9 * * *",
                    "timezone": "Asia/Shanghai",
                    "prompt": "输出今日晨报",
                },
            )
        ).json()

        due_dt = datetime.fromisoformat(wk["nextRunAt"]) + timedelta(minutes=1)
        results = await rt.proactive_runner.poll_once(now=due_dt)
        assert len(results) == 1 and results[0]["status"] == "succeeded"

        runs = (await client.get(f"/api/v1/chat/wakeups/{wk['id']}/runs")).json()
        assert runs["items"], runs
        assert runs["items"][0]["summary"] == full_reply
        assert "\n" in runs["items"][0]["summary"]


@pytest.mark.asyncio
async def test_agent_conversational_wakeup_upsert_tool_in_main_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """端到端验证：用户在主会话用自然语言设定定时巡检，Agent 调用 wharttest__wakeup_upsert 免审批落库。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=False)
    rt = app.state.runtime

    def _llm_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        msgs = body.get("messages") or []
        tool_msgs = [m for m in msgs if m.get("role") == "tool"]
        if not tool_msgs:
            return _chat_completion(
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_wk_1",
                            "type": "function",
                            "function": {
                                "name": "wharttest__wakeup_upsert",
                                "arguments": json.dumps(
                                    {
                                        "name": "每日质量晨报",
                                        "triggerType": "cron",
                                        "cronExpr": "0 9 * * 1-5",
                                        "timezone": "Asia/Shanghai",
                                        "prompt": "汇总项目高风险变更与待回归范围",
                                    },
                                    ensure_ascii=False,
                                ),
                            },
                        }
                    ],
                },
                finish_reason="tool_calls",
            )
        return _chat_completion({"role": "assistant", "content": "已为你创建「每日质量晨报」主动唤醒规则。"})

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_llm_handler))
    rt.agent_runner._http_client_factory = lambda: mock_client

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (
            await client.post(
                "/api/v1/ai/models",
                json={
                    "id": "m-wk-chat",
                    "name": "WakeupChatModel",
                    "provider": "OpenAI",
                    "vendor": "openai-completions",
                    "modelId": "gpt-wakeup-test",
                    "modelType": "chat",
                    "baseUrl": "https://mock.wakeup.local/v1",
                    "apiKey": "sk-mock-wakeup",
                    "enabled": True,
                    "isDefault": True,
                    "stream": False,
                    "supportsTools": True,
                },
            )
        ).status_code == 200

        main_sess = (await client.get("/api/v1/chat/main-session")).json()
        r_send = await client.post(
            f"/api/v1/chat/sessions/{main_sess['id']}/messages",
            json={"content": "以后工作日早上 9 点给我发一份质量晨报", "model": "m-wk-chat"},
        )
        assert r_send.status_code == 200, r_send.text
        data = r_send.json()
        assert data["assistantMessage"]["realLlm"] is True
        tool_cards = data["assistantMessage"].get("toolCalls") or []
        assert any(c.get("tool") == "wharttest__wakeup_upsert" and c.get("status") == "done" for c in tool_cards)

        wakeups = (await client.get("/api/v1/chat/wakeups")).json()["items"]
        assert any(w["name"] == "每日质量晨报" and w["cronExpr"] == "0 9 * * 1-5" for w in wakeups)


def test_pg_agent_wakeup_store_roundtrip_and_fail_closed(postgres_test_dsn: str) -> None:
    """真实 PostgreSQL 16 验证 core_agent_wakeups / core_agent_wakeup_runs 读写、到期查询、项目清理与故障 503。"""
    from wharttest_services.persistence import DatabasePersistenceManager

    mgr = DatabasePersistenceManager(database_url=postgres_test_dsn)
    assert mgr.backend == "postgresql"

    svc = CoreAgentWakeupService()
    svc.bind_persistence(mgr)

    w1 = svc.create_wakeup(
        tenant_id="t-pg-wk",
        user_id="u-pg-1",
        name="PG 定时巡检",
        trigger_type="cron",
        cron_expr="*/10 * * * *",
        timezone="Asia/Shanghai",
        project_id="proj-pg-1",
        prompt="检查项目状态",
    )
    assert w1["id"].startswith("wk-")
    assert w1["nextRunAt"] is not None

    listed = svc.list_wakeups(tenant_id="t-pg-wk", user_id="u-pg-1")
    assert any(item["id"] == w1["id"] for item in listed["items"])

    # 到期查询
    future = datetime.fromisoformat(w1["nextRunAt"]) + timedelta(minutes=1)
    due = svc.list_due_cron_wakeups(now=future)
    assert any(item["id"] == w1["id"] for item in due)

    # 运行记录落库
    run = svc.start_run(wakeup=w1, trigger_source="cron")
    finished = svc.finish_run(
        tenant_id="t-pg-wk",
        wakeup_id=w1["id"],
        run_id=run["id"],
        status="succeeded",
        message_id="pro-123",
        summary="PG 执行成功",
    )
    assert finished["status"] == "succeeded"
    runs = svc.list_runs(tenant_id="t-pg-wk", user_id="u-pg-1", wakeup_id=w1["id"])
    assert len(runs["items"]) == 1
    assert runs["items"][0]["summary"] == "PG 执行成功"

    # 一次性定时规则 PG 落库、到期命中与消费自动停用
    w_once = svc.create_wakeup(
        tenant_id="t-pg-wk",
        user_id="u-pg-1",
        name="PG 一次性提醒",
        trigger_type="once",
        delay_minutes=2,
        project_id="proj-pg-1",
        prompt="两分钟后打个招呼",
    )
    assert w_once["triggerType"] == "once"
    assert w_once["enabled"] is True
    assert w_once["nextRunAt"] is not None
    future_once = datetime.fromisoformat(w_once["nextRunAt"]) + timedelta(seconds=10)
    due_once = svc.list_due_cron_wakeups(now=future_once)
    assert any(item["id"] == w_once["id"] for item in due_once)

    consumed = svc.consume_once_wakeup(tenant_id="t-pg-wk", wakeup_id=w_once["id"], now=future_once)
    assert consumed is not None
    assert consumed["enabled"] is False
    assert consumed["nextRunAt"] is None
    assert not any(item["id"] == w_once["id"] for item in svc.list_due_cron_wakeups(now=future_once))

    # 按项目清理
    purged = svc.purge_project("t-pg-wk", "proj-pg-1")
    assert purged >= 2
    assert svc.list_wakeups(tenant_id="t-pg-wk", user_id="u-pg-1")["items"] == []

    # 坏 DSN 必须 fail-closed 抛 503
    bad_svc = CoreAgentWakeupService(
        store=PgAgentWakeupStore("postgresql://bad:bad@127.0.0.1:1/nonexistent", connect_timeout=0.2)
    )
    with pytest.raises(ServiceError) as exc_info:
        bad_svc.list_wakeups(tenant_id="t-pg-wk", user_id="u-pg-1")
    assert exc_info.value.http_status == 503
    assert exc_info.value.code == "wakeup_store_unavailable"


@pytest.mark.asyncio
async def test_one_shot_wakeup_fires_once_auto_disables_and_works_via_agent_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """一次性定时（once）支持 delayMinutes/runAt、AI 工具创建、到期只触发一次且自动停用、不再重复推送。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=False)
    rt = app.state.runtime

    call_count = 0

    def _llm_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        if request.url.path.endswith("/chat/completions"):
            call_count += 1
            body = json.loads(request.content.decode("utf-8"))
            sys_text = "\n".join(
                str(m.get("content") or "")
                for m in (body.get("messages") or [])
                if m.get("role") == "system"
            )
            if "主动唤醒执行规范" in sys_text:
                return _chat_completion(
                    {"role": "assistant", "content": "嗨，1 分钟到了，一次性招呼送达！"}
                )
            if call_count == 1:
                return _chat_completion(
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_once_1",
                                "type": "function",
                                "function": {
                                    "name": "wharttest__wakeup_upsert",
                                    "arguments": json.dumps(
                                        {
                                            "name": "1 分钟后一次性招呼",
                                            "triggerType": "once",
                                            "delayMinutes": 1,
                                            "prompt": "给用户发一句简短轻松的招呼。",
                                        },
                                        ensure_ascii=False,
                                    ),
                                },
                            }
                        ],
                    },
                    finish_reason="tool_calls",
                )
            return _chat_completion(
                {"role": "assistant", "content": "好的，1 分钟后我会发一条一次性招呼，发完自动停用。"}
            )
        return httpx.Response(404)

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_llm_handler))
    rt.agent_runner._http_client_factory = lambda: mock_client

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        r_model = await client.post(
            "/api/v1/ai/models",
            json={
                "id": "m-once-test",
                "name": "m-once-test",
                "provider": "OpenAI",
                "vendor": "openai-completions",
                "modelId": "gpt-once",
                "modelType": "chat",
                "baseUrl": "https://mock.once.local/v1",
                "apiKey": "sk-mock-once",
                "enabled": True,
                "isDefault": True,
                "stream": False,
                "supportsTools": True,
            },
        )
        assert r_model.status_code == 200, r_model.text

        # 1. 对话中由 Agent 调用 wharttest__wakeup_upsert(triggerType="once", delayMinutes=1)
        main_sess = (await client.get("/api/v1/chat/main-session")).json()
        r_send = await client.post(
            f"/api/v1/chat/sessions/{main_sess['id']}/messages",
            json={"content": "1 分钟后给我发一条一次性招呼", "model": "m-once-test"},
        )
        assert r_send.status_code == 200, r_send.text

        wakeups = (await client.get("/api/v1/chat/wakeups")).json()["items"]
        once_wk = next((w for w in wakeups if w["name"] == "1 分钟后一次性招呼"), None)
        assert once_wk is not None
        assert once_wk["triggerType"] == "once"
        assert once_wk["enabled"] is True
        assert once_wk["runAt"] is not None

        # 2. 尚未到期时 poll_once 不触发
        before_due = datetime.fromisoformat(once_wk["nextRunAt"]) - timedelta(seconds=30)
        assert await rt.proactive_runner.poll_once(now=before_due) == []

        # 3. 到期后 poll_once 精确触发一次，并自动停用规则（enabled=False, nextRunAt=None）
        at_due = datetime.fromisoformat(once_wk["nextRunAt"]) + timedelta(seconds=5)
        res1 = await rt.proactive_runner.poll_once(now=at_due)
        assert len(res1) == 1
        assert res1[0]["status"] == "succeeded"

        after_wk = next(
            w for w in (await client.get("/api/v1/chat/wakeups")).json()["items"] if w["id"] == once_wk["id"]
        )
        assert after_wk["enabled"] is False
        assert after_wk["nextRunAt"] is None
        assert after_wk["lastStatus"] == "succeeded"

        # 4. 后续轮询绝不再重复触发
        res2 = await rt.proactive_runner.poll_once(now=at_due + timedelta(minutes=1))
        assert res2 == []

        # 5. 已执行完毕的一次性规则直接切回启用（不给新时间）被 400 拦截，给出新 delayMinutes 可重新预约
        r_reenable_bad = await client.put(
            f"/api/v1/chat/wakeups/{once_wk['id']}",
            json={"enabled": True},
        )
        assert r_reenable_bad.status_code == 400
        assert r_reenable_bad.json()["code"] == "invalid_run_at"

        r_reenable_ok = await client.put(
            f"/api/v1/chat/wakeups/{once_wk['id']}",
            json={"enabled": True, "delayMinutes": 5},
        )
        assert r_reenable_ok.status_code == 200
        assert r_reenable_ok.json()["enabled"] is True
        assert r_reenable_ok.json()["nextRunAt"] is not None

        # 6. 过去时间创建一次性规则被 400 拦截
        r_past = await client.post(
            "/api/v1/chat/wakeups",
            json={
                "name": "过期时间",
                "triggerType": "once",
                "runAt": "2020-01-01T00:00:00+08:00",
                "prompt": "不应创建成功",
            },
        )
        assert r_past.status_code == 400
        assert r_past.json()["code"] == "invalid_run_at"
