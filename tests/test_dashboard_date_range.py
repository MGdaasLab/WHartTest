"""Regression tests for dashboard overview date-range filtering (`startDate` / `endDate`)."""

from __future__ import annotations

import pickle
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_server.app import create_app
from wharttest_services.notifications.store import DELIVERY_COLUMNS
from wharttest_services.persistence import _SNAPSHOT_EXCLUDED_ATTRS


def _client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


# WHTEST-766 之前的旧版本 main 认得的日桶字段：其 _normalize_daily_activity_dict 只重建这些，
# 桶内其余键（分项）被静默剥离。
_LEGACY_DAILY_FIELDS = (
    "aiCalls",
    "chatCalls",
    "summaryCalls",
    "toolCalls",
    "tokens",
    "inputTokens",
    "outputTokens",
    "cacheReadTokens",
    "cacheWriteTokens",
)


def _simulate_legacy_rollback(gw: Any) -> str:
    """模拟回滚到上一版 main（WHTEST-792 修复前的 merge-base）跑一段，返回旧版写入的槽键。

    快照恢复 / 落盘对服务属性是整体 pickle + 逐键 setattr / vars 透传：服务状态的同一对象
    关系（`_daily_activity_normalized is _daily_activity`）与旧版本不认识的属性（旁路分项、
    形状版本标记）都原样保留，旧版本「对象变了才规范化」因此不会重跑；随后旧版本按
    merge-base 写法往当前槽桶内追加一次桶内分项 toolCounts/modelUsage（WHTEST-819：再升级
    后这些分项必须被抬回旁路并计入区间排行，而不是永久残留桶内少计）。
    """
    state = pickle.loads(
        pickle.dumps({k: v for k, v in vars(gw).items() if k not in _SNAPSHOT_EXCLUDED_ATTRS})
    )
    daily = state.get("_daily_activity")
    if not isinstance(daily, dict):
        daily = {}
        state["_daily_activity"] = daily
    now = datetime.now(UTC)
    slot_key = now.strftime("%Y-%m-%dT%H:") + f"{(now.minute // 15) * 15:02d}"
    bucket = daily.setdefault(slot_key, {field: 0 for field in _LEGACY_DAILY_FIELDS})
    # merge-base 的一次 record_module_call（Rollback-Model 对话）+ record_tool_rule_call（deploy）
    bucket["aiCalls"] = int(bucket.get("aiCalls", 0)) + 1
    bucket["chatCalls"] = int(bucket.get("chatCalls", 0)) + 1
    bucket["toolCalls"] = int(bucket.get("toolCalls", 0)) + 1
    bucket["tokens"] = int(bucket.get("tokens", 0)) + 150
    bucket["inputTokens"] = int(bucket.get("inputTokens", 0)) + 100
    bucket["outputTokens"] = int(bucket.get("outputTokens", 0)) + 50
    tools = bucket.get("toolCounts")
    if not isinstance(tools, dict):
        tools = {}
        bucket["toolCounts"] = tools
    tools["ops-srv:deploy"] = int(tools.get("ops-srv:deploy", 0)) + 1
    models = bucket.get("modelUsage")
    if not isinstance(models, dict):
        models = {}
        bucket["modelUsage"] = models
    m_bucket = models.setdefault(
        "Rollback-Model",
        {
            "calls": 0,
            "inputTokens": 0,
            "outputTokens": 0,
            "cacheReadTokens": 0,
            "cacheWriteTokens": 0,
            "totalTokens": 0,
        },
    )
    m_bucket["calls"] += 1
    m_bucket["inputTokens"] += 100
    m_bucket["outputTokens"] += 50
    m_bucket["totalTokens"] += 150
    for key, value in state.items():
        setattr(gw, key, value)
    return slot_key


def _delivery_row(delivery_id: str, *, tenant_id: str, sent_at: str) -> dict[str, Any]:
    row: dict[str, Any] = {column: "" for column in DELIVERY_COLUMNS}
    row.update(
        {
            "id": delivery_id,
            "tenant_id": tenant_id,
            "user_id": "u-admin",
            "event": "system.config_changed",
            "level": "info",
            "channel_id": "inapp",
            "channel_kind": "inapp",
            "title": "区间筛选通知",
            "status": "sent",
            "repeat_count": 1,
            "attempt_count": 1,
            "latency_ms": 10,
            "created_at": sent_at,
            "updated_at": sent_at,
            "sent_at": sent_at,
        }
    )
    return row


@pytest.mark.asyncio
async def test_dashboard_overview_filters_ai_notifications_oplogs_and_sessions_by_date_range(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app()
    rt = app.state.runtime
    tenant_id = rt.core.identity.current_tenant_id or "t-1"

    # Seed multi-day AI daily activity buckets
    rt.core.ai_gateway._daily_activity = {
        "2026-11-20": {
            "aiCalls": 2,
            "toolCalls": 3,
            "tokens": 1000,
            "inputTokens": 700,
            "outputTokens": 300,
            "cacheReadTokens": 200,
            "cacheWriteTokens": 0,
        },
        "2026-11-27": {
            "aiCalls": 10,
            "toolCalls": 15,
            "tokens": 5000,
            "inputTokens": 4000,
            "outputTokens": 1000,
            "cacheReadTokens": 2000,
            "cacheWriteTokens": 100,
        },
        "2026-11-28": {
            "aiCalls": 5,
            "toolCalls": 4,
            "tokens": 2500,
            "inputTokens": 2000,
            "outputTokens": 500,
            "cacheReadTokens": 1000,
            "cacheWriteTokens": 50,
        },
    }

    # Seed notifications across dates
    rt.core.notifications.store.insert_deliveries(
        [
            _delivery_row("n-early", tenant_id=tenant_id, sent_at="2026-11-20T06:00:00+00:00"),
            _delivery_row("n-in-1", tenant_id=tenant_id, sent_at="2026-11-27T04:00:00+00:00"),
            _delivery_row("n-in-2", tenant_id=tenant_id, sent_at="2026-11-28T10:00:00+00:00"),
        ]
    )

    # Seed oplogs across dates in memory buffer
    rt.core.oplogs._buffer.clear()
    rt.core.oplogs._buffer.extend(
        [
            {"id": "op-1", "tenantId": tenant_id, "ts": "2026-11-20T05:00:00+00:00", "status": "success"},
            {"id": "op-2", "tenantId": tenant_id, "ts": "2026-11-27T08:00:00+00:00", "status": "success"},
            {"id": "op-3", "tenantId": tenant_id, "ts": "2026-11-28T09:00:00+00:00", "status": "failure"},
        ]
    )

    # Seed sessions across dates
    rt.core.chat._sessions.clear()
    rt.core.chat._sessions.extend(
        [
            {
                "id": "sess-old",
                "title": "旧会话",
                "tenantId": tenant_id,
                "updatedAt": "11-20",
                "updatedAtTs": "2026-11-20T05:00:00+00:00",
                "stats": {"tokenTotal": 1000, "toolCalls": 1},
                "messages": [],
            },
            {
                "id": "sess-in",
                "title": "区间内会话",
                "tenantId": tenant_id,
                "updatedAt": "11-27",
                "updatedAtTs": "2026-11-27T08:00:00+00:00",
                "stats": {"tokenTotal": 5000, "toolCalls": 2},
                "messages": [],
            },
        ]
    )

    async with _client(app) as client:
        # Filtered 2-day window: 2026-11-27 ~ 2026-11-28
        resp = await client.get(
            "/api/v1/dashboard/overview",
            params={"tzOffsetMinutes": 480, "startDate": "2026-11-27", "endDate": "2026-11-28"},
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()

        assert data["dateRange"] == {
            "startDate": "2026-11-27",
            "endDate": "2026-11-28",
            "days": 2,
        }
        assert len(data["dailyTrend"]) == 2
        assert [pt["date"] for pt in data["dailyTrend"]] == ["2026-11-27", "2026-11-28"]
        assert data["tokens"]["total"] == 7500
        assert data["tokens"]["input"] == 6000
        assert data["tokens"]["output"] == 1500
        assert data["tokens"]["cacheRead"] == 3000
        assert data["tokens"]["cacheWrite"] == 150
        assert data["tokens"]["cacheHitRate"] == 50.0
        assert data["ai"]["totalCalls"] == 15
        assert data["toolCalls"]["total"] == 19
        assert data["notifications"]["sentToday"] == 2
        assert data["oplogs"]["total24h"] == 2
        assert data["oplogs"]["failed24h"] == 1
        assert [s["id"] for s in data["recentSessions"]] == ["sess-in"]

        # Single-day window: 2026-11-27 only
        single = await client.get(
            "/api/v1/dashboard/overview",
            params={"tzOffsetMinutes": 480, "startDate": "2026-11-27", "endDate": "2026-11-27"},
        )
        assert single.status_code == 200, single.text
        sdata = single.json()
        assert sdata["dateRange"]["days"] == 1
        assert len(sdata["dailyTrend"]) == 1
        assert sdata["tokens"]["total"] == 5000
        assert sdata["ai"]["totalCalls"] == 10
        assert sdata["toolCalls"]["total"] == 15
        assert sdata["notifications"]["sentToday"] == 1
        assert sdata["oplogs"]["total24h"] == 1
        assert sdata["oplogs"]["failed24h"] == 0

        # 30-day window returns 30 trend points
        thirty = await client.get(
            "/api/v1/dashboard/overview",
            params={"tzOffsetMinutes": 480, "startDate": "2026-11-02", "endDate": "2026-12-01"},
        )
        assert thirty.status_code == 200, thirty.text
        tdata = thirty.json()
        assert tdata["dateRange"]["days"] == 30
        assert len(tdata["dailyTrend"]) == 30
        assert tdata["tokens"]["total"] == 8500


@pytest.mark.asyncio
async def test_dashboard_overview_date_range_falls_back_to_last_message_timestamp(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """仅有消息时间戳的旧会话按侧栏同一回退口径参与区间过滤（WHTEST-768）。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app()
    rt = app.state.runtime
    tenant_id = rt.core.identity.current_tenant_id or "t-1"

    rt.core.chat._sessions.clear()
    rt.core.chat._sessions.extend(
        [
            {
                # 旧快照无 updatedAtTs/updatedAtIso，最后一条消息时间戳落在区间内 → 应入选
                "id": "sess-legacy-in",
                "title": "旧会话（区间内）",
                "tenantId": tenant_id,
                "updatedAt": "刚刚",
                "stats": {"tokenTotal": 100, "toolCalls": 1},
                "messages": [
                    {"role": "user", "content": "早先的消息", "timestamp": "2026-11-20T08:00:00+00:00"},
                    {"role": "assistant", "content": "最近的消息", "timestamp": "2026-11-27T08:00:00+00:00"},
                ],
            },
            {
                # 旧快照消息时间戳落在区间外 → 应排除
                "id": "sess-legacy-out",
                "title": "旧会话（区间外）",
                "tenantId": tenant_id,
                "updatedAt": "刚刚",
                "stats": {"tokenTotal": 100, "toolCalls": 1},
                "messages": [
                    {"role": "user", "content": "旧消息", "timestamp": "2026-11-20T08:00:00+00:00"},
                ],
            },
            {
                # 完全无时间戳 → 应排除，不伪造时间
                "id": "sess-legacy-none",
                "title": "旧会话（无时间戳）",
                "tenantId": tenant_id,
                "updatedAt": "刚刚",
                "stats": {"tokenTotal": 100, "toolCalls": 1},
                "messages": [{"role": "user", "content": "没有时间戳"}],
            },
            {
                # updatedAtTs 优先于消息时间戳：updatedAtTs 在区间外即排除，与侧栏口径一致
                "id": "sess-ts-priority",
                "title": "有 updatedAtTs 的会话",
                "tenantId": tenant_id,
                "updatedAt": "刚刚",
                "updatedAtTs": "2026-11-20T08:00:00+00:00",
                "stats": {"tokenTotal": 100, "toolCalls": 1},
                "messages": [
                    {"role": "user", "content": "消息在区间内", "timestamp": "2026-11-27T08:00:00+00:00"},
                ],
            },
        ]
    )

    async with _client(app) as client:
        resp = await client.get(
            "/api/v1/dashboard/overview",
            params={"tzOffsetMinutes": 480, "startDate": "2026-11-27", "endDate": "2026-11-28"},
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert [s["id"] for s in data["recentSessions"]] == ["sess-legacy-in"]
        # 展示与过滤同口径：仅有消息时间戳的旧会话不得显示存储原文案「刚刚」
        assert data["recentSessions"][0]["updatedAt"] != "刚刚"

        # 不带日期区间时回退口径不影响全量展示：旧会话照常可见
        unfiltered = await client.get("/api/v1/dashboard/overview", params={"tzOffsetMinutes": 480})
        assert unfiltered.status_code == 200, unfiltered.text
        ids = {s["id"] for s in unfiltered.json()["recentSessions"]}
        assert {"sess-legacy-in", "sess-legacy-out", "sess-legacy-none", "sess-ts-priority"} <= ids


@pytest.mark.asyncio
async def test_dashboard_overview_ai_activity_follows_viewer_local_day(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """WHTEST-765 探针场景：UTC 昨日 20:00（=东八区今日 04:00）的调用必须计入本地「今日」。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))

    # 冻结遥测时钟在 2026-11-27T20:00Z == 2026-11-28T04:00+08:00
    from datetime import UTC, datetime

    import wharttest_services.ai_gateway.routing_telemetry as telemetry_mod

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            fixed = datetime(2026, 11, 27, 20, 0, tzinfo=UTC)
            return fixed.astimezone(tz) if tz is not None else fixed.replace(tzinfo=None)

    monkeypatch.setattr(telemetry_mod, "datetime", FrozenDatetime)

    app = create_app()
    rt = app.state.runtime
    rt.core.chat._sessions.clear()
    rt.core.ai_gateway.record_module_call(
        "llm_chat", input_tokens=100, output_tokens=50, total_tokens=150, model_name="m-1"
    )
    rt.core.ai_gateway.record_tool_rule_call(["demo-tool"])
    # 写入侧按 15 分钟 UTC 槽落桶，而不是 UTC 日桶
    assert set(rt.core.ai_gateway._daily_activity) == {"2026-11-27T20:00"}

    async with _client(app) as client:
        today = await client.get(
            "/api/v1/dashboard/overview",
            params={"tzOffsetMinutes": 480, "startDate": "2026-11-28", "endDate": "2026-11-28"},
        )
        assert today.status_code == 200, today.text
        data = today.json()
        assert data["ai"]["totalCalls"] == 1
        assert data["toolCalls"]["total"] == 1
        assert data["tokens"]["total"] == 150
        assert [p["date"] for p in data["dailyTrend"]] == ["2026-11-28"]
        assert data["dailyTrend"][0]["aiCalls"] == 1
        assert data["dailyTrend"][0]["toolCalls"] == 1

        # 本地昨日（11-27）不应纳入这笔本地今日凌晨的调用
        yesterday = await client.get(
            "/api/v1/dashboard/overview",
            params={"tzOffsetMinutes": 480, "startDate": "2026-11-27", "endDate": "2026-11-27"},
        )
        assert yesterday.status_code == 200, yesterday.text
        assert yesterday.json()["ai"]["totalCalls"] == 0

        # UTC 查看者口径不变：该调用属于 UTC 11-27
        utc = await client.get(
            "/api/v1/dashboard/overview",
            params={"tzOffsetMinutes": 0, "startDate": "2026-11-27", "endDate": "2026-11-27"},
        )
        assert utc.status_code == 200, utc.text
        assert utc.json()["ai"]["totalCalls"] == 1

        # 未选区间时默认 7 日趋势也跟随查看者本地日
        default = await client.get(
            "/api/v1/dashboard/overview", params={"tzOffsetMinutes": 480}
        )
        assert default.status_code == 200, default.text
        trend = default.json()["dailyTrend"]
        assert len(trend) == 7
        assert trend[-1]["date"] == "2026-11-28"
        assert trend[-1]["aiCalls"] == 1


@pytest.mark.asyncio
async def test_dashboard_overview_ai_slot_boundaries_and_legacy_day_buckets(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """15 分钟槽在整点与 :30 偏移下都精确切日；旧快照日桶按 UTC 正午所属本地日归集。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app()
    rt = app.state.runtime
    rt.core.chat._sessions.clear()

    def bucket(ai_calls: int) -> dict[str, int]:
        return {
            "aiCalls": ai_calls,
            "toolCalls": ai_calls * 2,
            "tokens": ai_calls * 100,
            "inputTokens": ai_calls * 70,
            "outputTokens": ai_calls * 30,
            "cacheReadTokens": 0,
            "cacheWriteTokens": 0,
        }

    rt.core.ai_gateway._daily_activity = {
        # 旧快照日桶（无日内明细）
        "2026-11-27": bucket(4),
        "2026-11-28": bucket(10),
        # 15 分钟 UTC 槽：+480 日界在 16:00Z，+330 日界在 18:30Z
        "2026-11-27T15:45": bucket(1),
        "2026-11-27T16:00": bucket(2),
        "2026-11-27T18:15": bucket(5),
        "2026-11-27T18:30": bucket(6),
        "2026-11-28T15:45": bucket(3),
        "2026-11-28T16:00": bucket(4),
        # 非法键照常丢弃
        "not-a-day": bucket(99),
        "2026-11-27T25:00": bucket(99),
    }

    async with _client(app) as client:
        async def ai_calls(tz: int, start: str, end: str) -> dict[str, Any]:
            resp = await client.get(
                "/api/v1/dashboard/overview",
                params={"tzOffsetMinutes": tz, "startDate": start, "endDate": end},
            )
            assert resp.status_code == 200, resp.text
            return resp.json()

        # 东八区：local 11-28 = legacy 10 + 槽 2+5+6+3 = 26；11-27 = 4+1 = 5；11-29 = 4
        d = await ai_calls(480, "2026-11-28", "2026-11-28")
        assert d["ai"]["totalCalls"] == 26
        assert d["toolCalls"]["total"] == 52
        assert d["tokens"]["total"] == 2600
        assert d["dailyTrend"][0]["aiCalls"] == 26
        assert (await ai_calls(480, "2026-11-27", "2026-11-28"))["ai"]["totalCalls"] == 31
        assert (await ai_calls(480, "2026-11-29", "2026-11-29"))["ai"]["totalCalls"] == 4

        # UTC+5:30：18:15Z 属本地 11-27、18:30Z 属本地 11-28，:30 日界同样精确
        assert (await ai_calls(330, "2026-11-28", "2026-11-28"))["ai"]["totalCalls"] == 23
        assert (await ai_calls(330, "2026-11-27", "2026-11-27"))["ai"]["totalCalls"] == 12

        # UTC 查看者：日桶与槽都按 UTC 日归集（11-27 = 4+1+2+5+6 = 18，11-28 = 10+3+4 = 17）
        utc = await ai_calls(0, "2026-11-27", "2026-11-28")
        assert utc["ai"]["totalCalls"] == 35
        assert [p["aiCalls"] for p in utc["dailyTrend"]] == [18, 17]


@pytest.mark.asyncio
async def test_dashboard_overview_rejects_invalid_date_ranges(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app()
    async with _client(app) as client:
        for params in (
            {"startDate": "2026/11/01", "endDate": "2026-11-05"},
            {"startDate": "2026-02-30", "endDate": "2026-03-01"},
            {"startDate": "2026-11-10", "endDate": "2026-11-05"},
            {"startDate": "2024-01-01", "endDate": "2026-12-01"},
        ):
            resp = await client.get("/api/v1/dashboard/overview", params=params)
            assert resp.status_code == 422, (params, resp.status_code, resp.text)


@pytest.mark.asyncio
async def test_dashboard_overview_range_filters_top_tools_and_model_usage(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """WHTEST-766: 区间排行/模型分布必须与区间总数同口径，不得回退累计值。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app()
    rt = app.state.runtime
    gw = rt.core.ai_gateway

    today = datetime.now(UTC).date()
    day_out = (today - timedelta(days=11)).isoformat()
    day_legacy = (today - timedelta(days=6)).isoformat()
    day_a = (today - timedelta(days=4)).isoformat()
    day_b = (today - timedelta(days=3)).isoformat()

    gw._external_mcp["ops-srv"] = {
        "id": "ops-srv",
        "name": "运维 MCP",
        "transport": "HTTP",
        "enabled": True,
        "status": "已连接",
        "tools": [{"name": "deploy", "description": "部署"}],
    }
    gw._skills["demo-skill"] = {
        "id": "demo-skill",
        "name": "Demo Skill",
        "enabled": True,
        "calls": 40,
    }

    # 累计计数远大于区间（探针场景：累计 50/10000 vs 区间 4/700）
    gw._tool_call_counts = {"ops-srv:deploy": 50, "skill:demo-skill": 30}
    gw._tool_total_calls = 80
    gw._ai_usage_stats = {
        "totalCalls": 30,
        "callsByModule": {"llm_chat": 30},
        "totalTokens": 10000,
        "inputTokens": 7000,
        "outputTokens": 3000,
        "cacheReadTokens": 0,
        "cacheWriteTokens": 0,
        "modelUsage": {
            "Cumulative-Big": {
                "calls": 30,
                "inputTokens": 7000,
                "outputTokens": 3000,
                "cacheReadTokens": 0,
                "cacheWriteTokens": 0,
                "totalTokens": 10000,
            }
        },
    }
    gw._daily_activity = {
        day_out: {
            "aiCalls": 8,
            "toolCalls": 20,
            "tokens": 4000,
            "inputTokens": 3000,
            "outputTokens": 1000,
            "cacheReadTokens": 0,
            "cacheWriteTokens": 0,
            "toolCounts": {"ops-srv:deploy": 20},
            "modelUsage": {
                "Old-Model": {
                    "calls": 8,
                    "inputTokens": 3000,
                    "outputTokens": 1000,
                    "cacheReadTokens": 0,
                    "cacheWriteTokens": 0,
                    "totalTokens": 4000,
                }
            },
        },
        # 旧日桶只有总量、无分项：区间总数保留，分项为空而不是回填累计
        day_legacy: {
            "aiCalls": 1,
            "toolCalls": 5,
            "tokens": 100,
            "inputTokens": 60,
            "outputTokens": 40,
            "cacheReadTokens": 0,
            "cacheWriteTokens": 0,
        },
        day_a: {
            "aiCalls": 2,
            "toolCalls": 3,
            "tokens": 500,
            "inputTokens": 400,
            "outputTokens": 100,
            "cacheReadTokens": 0,
            "cacheWriteTokens": 0,
            "toolCounts": {"ops-srv:deploy": 2, "skill:demo-skill": 1},
            "modelUsage": {
                "Range-Model": {
                    "calls": 2,
                    "inputTokens": 400,
                    "outputTokens": 100,
                    "cacheReadTokens": 0,
                    "cacheWriteTokens": 0,
                    "totalTokens": 500,
                }
            },
        },
        day_b: {
            "aiCalls": 1,
            "toolCalls": 1,
            "tokens": 200,
            "inputTokens": 150,
            "outputTokens": 50,
            "cacheReadTokens": 0,
            "cacheWriteTokens": 0,
            "toolCounts": {"ops-srv:deploy": 1},
            "modelUsage": {
                "Range-Model": {
                    "calls": 1,
                    "inputTokens": 150,
                    "outputTokens": 50,
                    "cacheReadTokens": 0,
                    "cacheWriteTokens": 0,
                    "totalTokens": 200,
                }
            },
        },
    }

    async with _client(app) as client:
        resp = await client.get(
            "/api/v1/dashboard/overview",
            params={"tzOffsetMinutes": 480, "startDate": day_a, "endDate": day_b},
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["toolCalls"]["total"] == 4
        top = {t["key"]: t["count"] for t in data["toolCalls"]["topTools"]}
        assert top == {"ops-srv:deploy": 3, "skill:demo-skill": 1}
        assert data["toolCalls"]["activeTools"] == 2
        assert all(count <= data["toolCalls"]["total"] for count in top.values())
        # 区间内日桶均有分项：覆盖完整，无需降级提示
        assert data["toolCalls"]["breakdownIncomplete"] is False
        assert data["ai"]["modelUsageIncomplete"] is False
        assert data["tokens"]["total"] == 700
        usage = data["ai"]["modelUsage"]
        assert [m["name"] for m in usage] == ["Range-Model"]
        assert usage[0]["calls"] == 3
        assert usage[0]["inputTokens"] == 550
        assert usage[0]["outputTokens"] == 150
        assert usage[0]["totalTokens"] == 700
        assert sum(m["totalTokens"] for m in usage) <= data["tokens"]["total"]

        # 区间外的日桶分项与累计大值都不得进入区间视图
        assert "Old-Model" not in [m["name"] for m in usage]
        assert "Cumulative-Big" not in [m["name"] for m in usage]

        legacy = await client.get(
            "/api/v1/dashboard/overview",
            params={"tzOffsetMinutes": 480, "startDate": day_legacy, "endDate": day_legacy},
        )
        assert legacy.status_code == 200, legacy.text
        ldata = legacy.json()
        assert ldata["toolCalls"]["total"] == 5
        assert ldata["toolCalls"]["topTools"] == []
        assert ldata["toolCalls"]["activeTools"] == 0
        # 历史日桶无分项：总数保留，但必须显式标记覆盖缺口供前端降级提示，
        # 不得静默呈现「总数非零、明细为空」的矛盾（WHTEST-782）。
        assert ldata["toolCalls"]["breakdownIncomplete"] is True
        assert ldata["tokens"]["total"] == 100
        assert ldata["ai"]["modelUsage"] == []
        assert ldata["ai"]["modelUsageIncomplete"] is True

        # 全量视图保持累计口径不变
        full = await client.get("/api/v1/dashboard/overview", params={"tzOffsetMinutes": 480})
        assert full.status_code == 200, full.text
        fdata = full.json()
        ftop = {t["key"]: t["count"] for t in fdata["toolCalls"]["topTools"]}
        assert ftop["ops-srv:deploy"] == 50
        assert ftop["skill:demo-skill"] == 40
        assert any(
            m["name"] == "Cumulative-Big" and m["totalTokens"] == 10000
            for m in fdata["ai"]["modelUsage"]
        )

        # 实时记录写入当日分项：仅选今天时排行/分布与当日总数一致。
        # 写入侧按 UTC 15 分钟槽落桶，这里用 UTC 查看者的今天，避免本地日界跨日。
        today_iso = today.isoformat()
        gw.record_tool_rule_call(["ops-srv:deploy"])
        gw.record_module_call(
            "llm_chat",
            model_name="Live-Model",
            input_tokens=100,
            output_tokens=50,
            total_tokens=150,
        )
        live = await client.get(
            "/api/v1/dashboard/overview",
            params={"tzOffsetMinutes": 0, "startDate": today_iso, "endDate": today_iso},
        )
        assert live.status_code == 200, live.text
        vdata = live.json()
        assert vdata["toolCalls"]["total"] == 1
        assert {t["key"]: t["count"] for t in vdata["toolCalls"]["topTools"]} == {"ops-srv:deploy": 1}
        assert vdata["tokens"]["total"] == 150
        assert [m["name"] for m in vdata["ai"]["modelUsage"]] == ["Live-Model"]
        assert vdata["ai"]["modelUsage"][0]["calls"] == 1
        assert vdata["ai"]["modelUsage"][0]["totalTokens"] == 150


@pytest.mark.asyncio
async def test_daily_activity_subcounts_survive_rollback_and_reupgrade(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """WHTEST-792/819：桶内只留旧版本认得的整数字段、分项放旁路属性；回滚上一版 main 期间
    旧版本往桶内新写的分项，再升级后必须被抬回旁路并计入区间排行，不得永久残留桶内。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app()
    gw = app.state.runtime.core.ai_gateway
    today = datetime.now(UTC).date()

    gw.record_tool_rule_call(["ops-srv:deploy"])
    gw.record_module_call(
        "llm_chat",
        model_name="Live-Model",
        input_tokens=100,
        output_tokens=50,
        total_tokens=150,
    )

    # 落盘形状：桶内只有 9 个整数字段（旧版本规范化原样保留），分项在该 UTC 日的旁路键里
    slot_key = next(key for key in gw._daily_activity if key.startswith(today.isoformat()))
    assert set(gw._daily_activity[slot_key]) == set(_LEGACY_DAILY_FIELDS)
    assert gw._daily_activity_details[today.isoformat()] == {
        "toolCounts": {"ops-srv:deploy": 1},
        "modelUsage": {
            "Live-Model": {
                "calls": 1,
                "inputTokens": 100,
                "outputTokens": 50,
                "cacheReadTokens": 0,
                "cacheWriteTokens": 0,
                "totalTokens": 150,
            }
        },
    }

    # 回滚上一版 main 跑一段：整体 pickle 透传 + 旧版本往当前槽桶内写桶内分项
    rollback_slot = _simulate_legacy_rollback(gw)
    rollback_bucket = gw._daily_activity[rollback_slot]
    assert rollback_bucket["toolCounts"] == {"ops-srv:deploy": 1}
    assert rollback_bucket["modelUsage"]["Rollback-Model"]["calls"] == 1

    # 再升级：加载期清洗钩子补扫桶内残留分项并强制重跑规范化，抬到旁路 + 触发快照回写；
    # 第二次加载无残留分项、无变化，不再回写
    assert gw.sanitize_legacy_tool_approval_state() is True
    assert gw.sanitize_legacy_tool_approval_state() is False
    assert set(gw._daily_activity[rollback_slot]) == set(_LEGACY_DAILY_FIELDS)
    assert set(gw._daily_activity_details) == {today.isoformat()}
    # 两段相加：升级前旁路 1 次 + 回滚窗口桶内 1 次，不重复计数
    assert gw._daily_activity_details[today.isoformat()] == {
        "toolCounts": {"ops-srv:deploy": 2},
        "modelUsage": {
            "Live-Model": {
                "calls": 1,
                "inputTokens": 100,
                "outputTokens": 50,
                "cacheReadTokens": 0,
                "cacheWriteTokens": 0,
                "totalTokens": 150,
            },
            "Rollback-Model": {
                "calls": 1,
                "inputTokens": 100,
                "outputTokens": 50,
                "cacheReadTokens": 0,
                "cacheWriteTokens": 0,
                "totalTokens": 150,
            },
        },
    }

    summary = gw.get_usage_summary(start_date=today, end_date=today, tz_offset_minutes=0)
    range_summary = summary["rangeSummary"]
    assert range_summary["toolCalls"] == 2
    assert range_summary["toolCounts"] == {"ops-srv:deploy": 2}
    assert range_summary["toolCountsIncomplete"] is False
    assert range_summary["modelUsageIncomplete"] is False
    assert range_summary["modelUsage"]["Live-Model"]["calls"] == 1
    assert range_summary["modelUsage"]["Rollback-Model"]["calls"] == 1

    # 再升级后继续在同一天累加：分项接在旧值之上，既不清零也不重复计数
    gw.record_tool_rule_call(["ops-srv:deploy"])
    again = gw.get_usage_summary(start_date=today, end_date=today, tz_offset_minutes=0)["rangeSummary"]
    assert again["toolCalls"] == 3
    assert again["toolCounts"] == {"ops-srv:deploy": 3}
    assert again["modelUsage"]["Live-Model"]["calls"] == 1
    assert again["modelUsage"]["Rollback-Model"]["calls"] == 1


@pytest.mark.asyncio
async def test_daily_activity_legacy_inline_subcounts_migrate_to_sidecar(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """WHTEST-792：修复前写在桶内的分项（旧快照）首次加载即抬到旁路属性并触发回写。

    整体 pickle 保留了规范化缓存与数据字典的同一对象关系，“对象变了才规范化”不会触发，
    迁移必须靠形状版本标记补跑；抬走后桶内不再有分项，旧版本回滚剥离不到任何东西。
    """
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app()
    gw = app.state.runtime.core.ai_gateway
    slot = "2026-11-27T20:00"
    day = date(2026, 11, 27)

    # 修复前新版本写的快照：分项在桶内，且规范化缓存指向同一个字典对象
    gw._daily_activity = {
        slot: {
            "aiCalls": 3,
            "chatCalls": 3,
            "summaryCalls": 0,
            "toolCalls": 3,
            "tokens": 700,
            "inputTokens": 550,
            "outputTokens": 150,
            "cacheReadTokens": 0,
            "cacheWriteTokens": 0,
            "toolCounts": {"ops-srv:deploy": 2},
            "modelUsage": {
                "Range-Model": {
                    "calls": 2,
                    "inputTokens": 400,
                    "outputTokens": 100,
                    "cacheReadTokens": 0,
                    "cacheWriteTokens": 0,
                    "totalTokens": 500,
                }
            },
        },
        # 更早的日桶只有总量、无分项
        "2026-11-26": {
            "aiCalls": 1,
            "toolCalls": 5,
            "tokens": 100,
            "inputTokens": 60,
            "outputTokens": 40,
        },
    }
    gw._daily_activity_normalized = gw._daily_activity
    if hasattr(gw, "_daily_activity_shape_version"):
        delattr(gw, "_daily_activity_shape_version")
    # 旁路属性里已有同槽更早一段累计（上一轮修复版写过、被修复前版本原样透传）：迁移必须相加
    gw._daily_activity_details = {
        slot: {
            "toolCounts": {"ops-srv:deploy": 1},
            "modelUsage": {
                "Range-Model": {
                    "calls": 1,
                    "inputTokens": 150,
                    "outputTokens": 50,
                    "cacheReadTokens": 0,
                    "cacheWriteTokens": 0,
                    "totalTokens": 200,
                }
            },
        }
    }

    # 加载时的清洗钩子：抬完立刻回写快照，库里的形状才经得起回滚；第二次无变化不再回写
    assert gw.sanitize_legacy_tool_approval_state() is True
    assert set(gw._daily_activity[slot]) == set(_LEGACY_DAILY_FIELDS)
    assert "2026-11-26" in gw._daily_activity
    # 槽键分项已收敛为 UTC 日键（WHTEST-790）：桶内 2 次 + 旁路残留 1 次相加为 3，不重复计数
    assert gw._daily_activity_details == {
        day.isoformat(): {
            "toolCounts": {"ops-srv:deploy": 3},
            "modelUsage": {
                "Range-Model": {
                    "calls": 3,
                    "inputTokens": 550,
                    "outputTokens": 150,
                    "cacheReadTokens": 0,
                    "cacheWriteTokens": 0,
                    "totalTokens": 700,
                }
            },
        }
    }
    assert gw.sanitize_legacy_tool_approval_state() is False
    # 形状版本已缓存：同对象的后续调用不再重跑规范化
    normalized = gw._daily_activity
    gw._ensure_daily_activity()
    assert gw._daily_activity is normalized

    def _range(d: date) -> dict[str, Any]:
        return gw.get_usage_summary(start_date=d, end_date=d, tz_offset_minutes=0)["rangeSummary"]

    expected = {
        "toolCalls": 3,
        "toolCounts": {"ops-srv:deploy": 3},
        "toolCountsIncomplete": False,
        "modelUsageIncomplete": False,
    }
    before = _range(day)
    assert {k: before[k] for k in expected} == expected
    assert before["modelUsage"]["Range-Model"]["calls"] == 3
    assert before["modelUsage"]["Range-Model"]["totalTokens"] == 700
    legacy = _range(date(2026, 11, 26))
    assert legacy["toolCalls"] == 5
    assert legacy["toolCounts"] == {}
    assert legacy["toolCountsIncomplete"] is True

    # 迁移后的快照再经历一次「回滚旧版 → 再升级」：分项原样存活
    _simulate_legacy_rollback(gw)
    after = _range(day)
    assert {k: after[k] for k in expected} == expected
    assert after["modelUsage"]["Range-Model"]["calls"] == 3


@pytest.mark.asyncio
async def test_daily_activity_subcounts_stored_once_per_utc_day(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """WHTEST-790：工具/模型分项按 UTC 日键落旁路属性，同一天多个槽共用一份分项。

    分项与 15 分钟槽同键时键基数被槽数放大（35k 槽规模快照体积实测增约 2.2 倍）；
    收敛为日键后读取端随日桶一起归集，区间排行/分布口径不变。
    """
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))

    import wharttest_services.ai_gateway.routing_telemetry as telemetry_mod

    class FrozenDatetime(datetime):
        current = datetime(2026, 11, 27, 8, 0, tzinfo=UTC)

        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return cls.current.astimezone(tz) if tz is not None else cls.current.replace(tzinfo=None)

    monkeypatch.setattr(telemetry_mod, "datetime", FrozenDatetime)
    app = create_app()
    gw = app.state.runtime.core.ai_gateway
    for hour, minute in ((8, 0), (12, 30), (23, 50)):
        FrozenDatetime.current = datetime(2026, 11, 27, hour, minute, tzinfo=UTC)
        gw.record_tool_rule_call(["ops-srv:deploy"])
        gw.record_module_call(
            "llm_chat",
            model_name="Live-Model",
            input_tokens=100,
            output_tokens=50,
            total_tokens=150,
        )

    # 总量按 15 分钟槽落桶（3 个槽，23:50 落在 23:45 槽），分项收敛为该 UTC 日的一个键
    assert set(gw._daily_activity) == {
        "2026-11-27T08:00",
        "2026-11-27T12:30",
        "2026-11-27T23:45",
    }
    assert set(gw._daily_activity_details) == {"2026-11-27"}
    assert gw._daily_activity_details["2026-11-27"] == {
        "toolCounts": {"ops-srv:deploy": 3},
        "modelUsage": {
            "Live-Model": {
                "calls": 3,
                "inputTokens": 300,
                "outputTokens": 150,
                "cacheReadTokens": 0,
                "cacheWriteTokens": 0,
                "totalTokens": 450,
            }
        },
    }

    summary = gw.get_usage_summary(start_date=date(2026, 11, 27), end_date=date(2026, 11, 27))
    range_summary = summary["rangeSummary"]
    assert range_summary["toolCalls"] == 3
    assert range_summary["toolCounts"] == {"ops-srv:deploy": 3}
    assert range_summary["toolCountsIncomplete"] is False
    assert range_summary["modelUsageIncomplete"] is False
    assert range_summary["modelUsage"]["Live-Model"]["calls"] == 3
    assert range_summary["modelUsage"]["Live-Model"]["totalTokens"] == 450

    # 旧形状（分项与槽同键）的快照恢复后收敛为日键：同日槽分项相加、不重复；
    # 日键下没有任何桶的孤儿分项（旧版本剥掉桶后透传的残留）一并清掉，
    # 已是日键的合法分项原样保留
    gw._daily_activity["2026-11-26T20:00"] = dict.fromkeys(_LEGACY_DAILY_FIELDS, 0)
    gw._daily_activity["2026-11-26T20:15"] = dict.fromkeys(_LEGACY_DAILY_FIELDS, 0)
    gw._daily_activity_details = {
        "2026-11-26T20:00": {"toolCounts": {"ops-srv:deploy": 1}},
        "2026-11-26T20:15": {"toolCounts": {"ops-srv:deploy": 2}},
        "2026-11-25": {"toolCounts": {"ghost-tool": 9}},
        "2026-11-27": {"toolCounts": {"ops-srv:deploy": 3}},
    }
    gw._daily_activity_normalized = gw._daily_activity
    if hasattr(gw, "_daily_activity_shape_version"):
        delattr(gw, "_daily_activity_shape_version")
    gw._ensure_daily_activity()
    assert gw._daily_activity_details == {
        "2026-11-26": {"toolCounts": {"ops-srv:deploy": 3}},
        "2026-11-27": {"toolCounts": {"ops-srv:deploy": 3}},
    }


@pytest.mark.asyncio
async def test_daily_activity_old_slots_compress_into_day_buckets(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """WHTEST-779：满年全部按 15 分钟槽保留会把键基数放大 96 倍、快照体积增约百倍。

    最近 7 天（默认趋势窗口）保留槽精度，更早的槽在写入侧按天裁剪时加法压缩为其 UTC 日桶：
    总量不丢、同一天只跑一次、时间推进后逐日追赶压缩；滚出 364 天窗口的旧槽直接丢弃。
    """
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))

    import wharttest_services.ai_gateway.routing_telemetry as telemetry_mod

    class FrozenDatetime(datetime):
        current = datetime(2026, 11, 27, 8, 0, tzinfo=UTC)

        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return cls.current.astimezone(tz) if tz is not None else cls.current.replace(tzinfo=None)

    monkeypatch.setattr(telemetry_mod, "datetime", FrozenDatetime)
    app = create_app()
    gw = app.state.runtime.core.ai_gateway

    def bucket(n: int) -> dict[str, int]:
        return {field: n for field in _LEGACY_DAILY_FIELDS}

    today = date(2026, 11, 27)
    old_day = (today - timedelta(days=8)).isoformat()  # 超出槽精度窗口 → 压缩为日桶
    boundary_day = (today - timedelta(days=7)).isoformat()  # 恰在窗口上 → 保留槽
    near_day = (today - timedelta(days=6)).isoformat()  # 窗口内 → 保留槽
    ancient_day = (today - timedelta(days=400)).isoformat()  # 滚出 364 天窗口 → 丢弃
    gw._daily_activity = {
        f"{old_day}T10:15": bucket(2),
        f"{old_day}T23:45": bucket(3),
        f"{boundary_day}T12:00": bucket(9),
        f"{near_day}T12:30": bucket(4),
        f"{ancient_day}T10:00": bucket(7),
    }

    # 首次写入触发按天裁剪 + 压缩（工具调用只加 toolCalls，不写 aiCalls）
    gw.record_tool_rule_call(["ops-srv:deploy"])
    assert set(gw._daily_activity) == {
        old_day,
        f"{boundary_day}T12:00",
        f"{near_day}T12:30",
        "2026-11-27T08:00",
    }
    assert gw._daily_activity[old_day] == bucket(5)  # 同日两槽加法合并，总量不丢
    assert gw._daily_activity[f"{boundary_day}T12:00"] == bucket(9)
    assert gw._daily_activity[f"{near_day}T12:30"] == bucket(4)
    assert gw._daily_activity_normalized is gw._daily_activity

    # 读取端（UTC 与东八区查看者）区间总量一致：压缩只改变归属口径，不丢数
    for tz_offset in (0, 480):
        summary = gw.get_usage_summary(
            start_date=date(2025, 1, 1), end_date=today, tz_offset_minutes=tz_offset
        )["rangeSummary"]
        assert summary["aiCalls"] == 18  # 5 + 9 + 4
        assert summary["toolCalls"] == 19  # 18 + 本次工具调用

    # 同一天内再写不再重跑压缩/裁剪
    keys_after_first = set(gw._daily_activity)
    gw.record_tool_rule_call(["ops-srv:deploy"])
    assert set(gw._daily_activity) == keys_after_first

    # 时间推进到次日：新超窗的边界日槽在当天首次写入时被压缩
    FrozenDatetime.current = datetime(2026, 11, 28, 8, 0, tzinfo=UTC)
    gw.record_tool_rule_call(["ops-srv:deploy"])
    assert set(gw._daily_activity) == {
        old_day,
        boundary_day,
        f"{near_day}T12:30",
        "2026-11-27T08:00",
        "2026-11-28T08:00",
    }
    assert gw._daily_activity[boundary_day] == bucket(9)


@pytest.mark.asyncio
async def test_dashboard_overview_range_splits_chat_and_summary_calls(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """WHTEST-764：区间内真实发生对话与标题摘要调用时，分项不得把总数全计入对话。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app()
    rt = app.state.runtime

    # 走真实遥测路径：5 次对话 + 2 次标题摘要，全部落在今天（UTC）的 15 分钟槽。
    for _ in range(5):
        rt.core.ai_gateway.record_module_call("llm_chat", input_tokens=100, output_tokens=40)
    for _ in range(2):
        rt.core.ai_gateway.record_module_call("chat_title_summary", input_tokens=30, output_tokens=10)

    today = datetime.now(UTC).date().isoformat()
    buckets = rt.core.ai_gateway._daily_activity
    assert len(buckets) == 1
    bucket = next(iter(buckets.values()))
    assert bucket["aiCalls"] == 7
    assert bucket["chatCalls"] == 5
    assert bucket["summaryCalls"] == 2

    async with _client(app) as client:
        resp = await client.get(
            "/api/v1/dashboard/overview",
            params={"startDate": today, "endDate": today},
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["ai"]["totalCalls"] == 7
        assert data["ai"]["chatCalls"] == 5
        assert data["ai"]["summaryCalls"] == 2
        assert data["dailyTrend"][-1]["aiCalls"] == 7
        assert data["dailyTrend"][-1]["chatCalls"] == 5
        assert data["dailyTrend"][-1]["summaryCalls"] == 2


@pytest.mark.asyncio
async def test_dashboard_overview_range_keeps_legacy_unsplit_calls_out_of_chat(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """旧快照日桶只有总数没有分项：区间拆分保持 0，不得把无法拆分的调用回填成对话。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app()
    rt = app.state.runtime

    rt.core.ai_gateway._daily_activity = {
        # 旧日桶：无 chatCalls/summaryCalls 键。
        "2026-11-20": {
            "aiCalls": 4,
            "toolCalls": 1,
            "tokens": 800,
            "inputTokens": 500,
            "outputTokens": 300,
            "cacheReadTokens": 0,
            "cacheWriteTokens": 0,
        },
        # 新日桶：带按模块分项。
        "2026-11-21": {
            "aiCalls": 3,
            "chatCalls": 2,
            "summaryCalls": 1,
            "toolCalls": 0,
            "tokens": 600,
            "inputTokens": 400,
            "outputTokens": 200,
            "cacheReadTokens": 0,
            "cacheWriteTokens": 0,
        },
    }

    async with _client(app) as client:
        resp = await client.get(
            "/api/v1/dashboard/overview",
            params={"startDate": "2026-11-20", "endDate": "2026-11-21"},
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["ai"]["totalCalls"] == 7
        assert data["ai"]["chatCalls"] == 2
        assert data["ai"]["summaryCalls"] == 1
        assert data["dailyTrend"][0]["chatCalls"] == 0
        assert data["dailyTrend"][0]["summaryCalls"] == 0
        assert data["dailyTrend"][1]["chatCalls"] == 2
        assert data["dailyTrend"][1]["summaryCalls"] == 1


@pytest.mark.asyncio
async def test_dashboard_overview_extreme_dates_return_200(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """WHTEST-778：极端合法日期（0001-01-01 / 9999-12-31）不得触发 OverflowError 把概览打成 500。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app()
    rt = app.state.runtime

    # 边界日桶：窗口端点钳制后，边界当天的数据仍须归集，不得被粗筛丢掉。
    rt.core.ai_gateway._daily_activity = {
        "0001-01-01": {
            "aiCalls": 2,
            "toolCalls": 1,
            "tokens": 100,
            "inputTokens": 60,
            "outputTokens": 40,
        },
        "9999-12-31": {
            "aiCalls": 3,
            "toolCalls": 2,
            "tokens": 300,
            "inputTokens": 200,
            "outputTokens": 100,
        },
        "2026-11-27": {
            "aiCalls": 5,
            "toolCalls": 4,
            "tokens": 500,
            "inputTokens": 300,
            "outputTokens": 200,
        },
    }

    async with _client(app) as client:
        far_future = await client.get(
            "/api/v1/dashboard/overview", params={"endDate": "9999-12-31"}
        )
        assert far_future.status_code == 200, far_future.text
        fdata = far_future.json()
        assert fdata["dateRange"] == {
            "startDate": "9999-12-31",
            "endDate": "9999-12-31",
            "days": 1,
        }
        assert fdata["ai"]["totalCalls"] == 3
        assert fdata["tokens"]["total"] == 300

        far_past = await client.get(
            "/api/v1/dashboard/overview", params={"startDate": "0001-01-01"}
        )
        assert far_past.status_code == 200, far_past.text
        pdata = far_past.json()
        assert pdata["dateRange"] == {
            "startDate": "0001-01-01",
            "endDate": "0001-01-01",
            "days": 1,
        }
        assert pdata["ai"]["totalCalls"] == 2
        assert pdata["tokens"]["total"] == 100

        # 正常日期区间不受钳制影响
        normal = await client.get(
            "/api/v1/dashboard/overview",
            params={"startDate": "2026-11-27", "endDate": "2026-11-27"},
        )
        assert normal.status_code == 200, normal.text
        ndata = normal.json()
        assert ndata["ai"]["totalCalls"] == 5
        assert ndata["tokens"]["total"] == 500


@pytest.mark.asyncio
async def test_usage_summary_extreme_date_bounds_do_not_overflow(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """WHTEST-778：服务层直调极端日期端点（含 ±1 天窗口与时区换算）不得抛 OverflowError。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app()
    gw = app.state.runtime.core.ai_gateway
    gw._daily_activity = {
        "0001-01-01": {"aiCalls": 2, "tokens": 100},
        "9999-12-31": {"aiCalls": 3, "tokens": 300},
    }

    cases: list[tuple[dict[str, Any], str, str, int]] = [
        ({"end_date": date.max}, "9999-12-31", "9999-12-31", 1),
        ({"start_date": date.min}, "0001-01-01", "0001-01-01", 1),
        ({"start_date": date.min, "end_date": date(1, 12, 31)}, "0001-01-01", "0001-12-31", 365),
        ({"start_date": date(9999, 1, 1), "end_date": date.max}, "9999-01-01", "9999-12-31", 365),
        # 跨度超 366 天触发服务层裁剪：裁剪后的窗口端点同样不得溢出
        ({"start_date": date.min, "end_date": date.max}, "9998-12-31", "9999-12-31", 366),
        # 查看者时区换算与端点钳制叠加
        ({"start_date": date.min, "tz_offset_minutes": 480}, "0001-01-01", "0001-01-01", 1),
        ({"end_date": date.max, "tz_offset_minutes": -480}, "9999-12-31", "9999-12-31", 1),
    ]
    for kwargs, want_start, want_end, want_days in cases:
        summary = gw.get_usage_summary(**kwargs)
        range_summary = summary["rangeSummary"]
        assert range_summary["startDate"] == want_start, kwargs
        assert range_summary["endDate"] == want_end, kwargs
        assert range_summary["days"] == want_days, kwargs

    # 边界日桶在钳制后的窗口内仍被归集（UTC 正午锚点 ±8h 不跨日）
    assert gw.get_usage_summary(start_date=date.min)["rangeSummary"]["aiCalls"] == 2
    assert gw.get_usage_summary(end_date=date.max)["rangeSummary"]["aiCalls"] == 3
    assert (
        gw.get_usage_summary(start_date=date.min, tz_offset_minutes=480)["rangeSummary"]["aiCalls"]
        == 2
    )
    assert (
        gw.get_usage_summary(end_date=date.max, tz_offset_minutes=-480)["rangeSummary"]["aiCalls"]
        == 3
    )
