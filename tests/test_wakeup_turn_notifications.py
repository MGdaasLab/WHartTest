"""唤醒回合收尾的站内通知回归（NOTIFICATIONS.md §12.5）。

裁决：推送仍归并进该唤醒独立的「系统执行」会话（会话归并架构不变），但每个唤醒回合完成时
同时给目标用户发一条站内通知（``proactive_runtime._send_turn_notification``）——通知中心
全局可见，点通知直达该会话。覆盖：完成 → info 通知（标题含唤醒名、正文 = 回复摘要、
link 直达会话）、失败 → warning 通知、同一回合重复收尾只发一条（幂等键
``wakeup-run:<run_id>``）、无唤醒名时回落目录标题。
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_server.app import create_app

_CLEAN_RE = re.compile(r"[\x00-\x1f\x7f]")


def _chat_completion(content: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-wakeup-notify",
            "object": "chat.completion",
            "created": 1,
            "model": "gpt-wakeup-notify",
            "choices": [
                {"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        },
    )


def _expected_summary(text: str, *, limit: int = 200) -> str:
    """与 ``proactive_runtime._notification_text`` 同口径的期望摘要。"""
    return " ".join(_CLEAN_RE.sub(" ", str(text or "")).split())[:limit]


async def _wait_for_inbox_total(client: AsyncClient, expected: int) -> dict[str, Any]:
    """通知是旁路能力：让出事件循环等它落地（不用固定时长 sleep）。"""
    resp = await client.get("/api/v1/notifications/me")
    inbox = resp.json()
    for _ in range(200):
        if int(inbox.get("total") or 0) >= expected:
            return inbox
        await asyncio.sleep(0)
        inbox = (await client.get("/api/v1/notifications/me")).json()
    return inbox


async def _create_cron_wakeup(client: AsyncClient, name: str) -> dict[str, Any]:
    resp = await client.post(
        "/api/v1/chat/wakeups",
        json={
            "name": name,
            "triggerType": "cron",
            "cronExpr": "0 9 * * *",
            "timezone": "Asia/Shanghai",
            "prompt": "输出今日工时登记提醒",
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.fixture
async def env() -> AsyncIterator[Any]:
    """（app, runtime, httpx 客户端）三件套；全程内存模式 + 免登录管理员（conftest 已设）。"""
    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield SimpleNamespace(app=app, rt=app.state.runtime, client=client)


async def test_completed_turn_sends_info_notification_with_session_link(
    env: Any,
) -> None:
    """完成 → info 通知：标题含唤醒名与「系统推送」、正文 = 回复摘要（去控制字符、截 200）、链接直达系统执行会话。"""
    rt = env.rt
    reply = "今日请登记工时。\n\x07第二行带控制字符。" + "补充说明，用于超过 200 字上限的截断验证。" * 10

    def _llm_handler(request: httpx.Request) -> httpx.Response:
        return _chat_completion(reply)

    rt.agent_runner._http_client_factory = lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(_llm_handler)
    )
    registered = await env.client.post(
        "/api/v1/ai/models",
        json={
            "id": "m-notify",
            "name": "NotifyModel",
            "provider": "OpenAI",
            "vendor": "openai-completions",
            "modelId": "gpt-wakeup-notify",
            "modelType": "chat",
            "baseUrl": "https://mock.notify.local/v1",
            "apiKey": "sk-mock-notify",
            "enabled": True,
            "isDefault": True,
            "stream": False,
            "supportsTools": True,
        },
    )
    assert registered.status_code == 200, registered.text

    wk = await _create_cron_wakeup(env.client, "每日工时登记提醒")
    due = datetime.fromisoformat(wk["nextRunAt"]) + timedelta(minutes=1)
    results = await rt.proactive_runner.poll_once(now=due.astimezone(UTC))
    assert len(results) == 1 and results[0]["status"] == "succeeded"
    session_id = str(results[0]["session"]["id"])

    inbox = await _wait_for_inbox_total(env.client, 1)
    assert inbox["total"] == 1, "同一回合只写一条站内通知"
    item = inbox["items"][0]
    assert item["event"] == "wakeup.turn_completed"
    assert item["level"] == "info"
    assert "每日工时登记提醒" in item["title"] and "系统推送" in item["title"]
    assert item["link"] == f"/app/chat?session={session_id}"
    summary = _expected_summary(reply)
    assert item["body"] == f"结果摘要：{summary}"
    assert "\n" not in item["body"] and "\x07" not in item["body"], "控制字符必须被清洗"
    assert len(summary) == 200, "正文摘要按 200 字截断"
    assert item["payload"]["origin"] == "personal"
    assert item["payload"]["instanceKey"].startswith("wakeup-run:")


async def test_failed_turn_sends_warning_notification(env: Any) -> None:
    """失败 → warning 通知：标题带「执行失败」与唤醒名，正文带失败原因，无会话时链接回落对话页。"""
    rt = env.rt
    # 不注册任何模型：默认对话模型解析不到 → 回合按「未配置可用的默认对话模型」失败。
    wk = await _create_cron_wakeup(env.client, "每日工时登记提醒")
    due = datetime.fromisoformat(wk["nextRunAt"]) + timedelta(minutes=1)
    results = await rt.proactive_runner.poll_once(now=due.astimezone(UTC))
    assert len(results) == 1 and results[0]["status"] == "failed"

    inbox = await _wait_for_inbox_total(env.client, 1)
    assert inbox["total"] == 1
    item = inbox["items"][0]
    assert item["event"] == "wakeup.turn_failed"
    assert item["level"] == "warning"
    assert "执行失败" in item["title"] and "每日工时登记提醒" in item["title"]
    assert item["link"] == "/app/chat"
    assert "未配置可用的默认对话模型" in item["body"]


async def test_duplicate_finalization_sends_once(env: Any) -> None:
    """幂等：同一回合重复收尾（同 run id）只投一条，重复次数不落成第二条通知。"""
    rt = env.rt
    for _ in range(2):
        await rt.proactive_runner._send_turn_notification(
            wakeup={"id": "w-idem", "name": "幂等规则"},
            tenant_id="t-1",
            user_id="u-admin",
            project_id="",
            session_id="sys-idem",
            run_id="wkr-idem0001",
            status="succeeded",
            result_text="第一次的结果",
        )
    inbox = await _wait_for_inbox_total(env.client, 1)
    assert inbox["total"] == 1, "同一回合只能收到一条通知"
    assert inbox["items"][0]["payload"]["instanceKey"] == "wakeup-run:wkr-idem0001"


async def test_missing_wakeup_name_falls_back_to_catalog_title(env: Any) -> None:
    """无唤醒名：标题回落事件目录文案（不含空对象名分隔）。"""
    rt = env.rt
    await rt.proactive_runner._send_turn_notification(
        wakeup={"id": "w-noname"},
        tenant_id="t-1",
        user_id="u-admin",
        project_id="",
        session_id="sys-noname",
        run_id="wkr-noname01",
        status="succeeded",
        result_text="ok",
    )
    inbox = await _wait_for_inbox_total(env.client, 1)
    assert inbox["total"] == 1
    assert inbox["items"][0]["title"] == "主动唤醒结果（系统推送）"