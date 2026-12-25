"""模型请求日志（安全 · security-llmlogs）回归。

覆盖：
1. 零演示数据：启动后日志与统计均为空，且只读查询不产生操作日志；
2. CoreLlmLogService 记录、Token 派生（未缓存输入/总 Token/缓存命中率/输出 TPS）、错误脱敏与端点去查询串；
3. 多维筛选（模型 / 来源 / 项目含平台层 / 推理强度 / 流式 / 状态 / 关键词 / 时间窗）、排序与分页；
4. analytics 统计聚合（4 项 KPI、模型/来源/项目/端点分布、按小时/按天趋势与时区桶、筛选项、非法 start/end 尽力而为不 500、
   坏 end 趋势与过滤口径一致）；
5. CSV 导出（zh/en 双语表头、BOM、CSV 公式注入防卫）；
6. 鉴权与独立权限点 llmlog.read 门禁（未登录 401、仅持 oplog.read 403、仅持 llmlog.read 200 且不越权访问操作日志）；
7. AgentScope 逐次模型调用采集（ModelCallStartEvent -> Delta -> ModelCallEndEvent 与失败 ReplyEndEvent）；
8. DDL 与迁移链（0013_llm_request_logs -> 0012_api_key_id_sequence）+ PG 真实落表与重启存活；
9. 全窗口聚合回归（WHTEST-775）：时间窗超过 ANALYTICS_SCAN_LIMIT 条时 KPI/分布/趋势与列表 COUNT 一致；
10. 极端日期 × 非 UTC 时区回归（WHTEST-793）：0001/9999 年边界叠加 tz_offset_minutes 或字符串自带偏移，
    analytics（内存与 PG 聚合路径）与列表 / 导出均 200，不抛 OverflowError、不误触发 PG 降级退避；
11. 非法 ts 坏行回归（WHTEST-795）：形如日期但日期非法的 ts 不让 SQL 趋势聚合报错，KPI/列表不降级归零；
12. 窄窗口终点落在 9999-12-31 回归（WHTEST-820）：跨度在补桶范围内时补桶游标不再越过 datetime 上界，
    analytics（内存与 PG 聚合路径）不抛 OverflowError、不污染共享读退避。
13. 聚合参数缺陷与 PG 故障分流回归（WHTEST-802）：_analytics_sql 内的参数缺陷（极端日期换算等
    OverflowError/ValueError）不断连、不置 30 秒共享读退避，一次畸形请求不再打降全体用户的列表与 KPI；
    真正的 PG 故障仍按既有口径降级退避；内存路径与导出对极端 ts 行 × 非 UTC 时区不再溢出。
14. 宽窗口规模防护回归（WHTEST-796）：跨多天（多分段）窗口的 SQL 聚合与列表 COUNT 完全一致；
    聚合分段间释放锁（写入与列表可在聚合进行中即时执行）；聚合单条查询超时只退避 analytics 自身，
    不再把列表拖进 30 秒共享读退避（列表不随统计归零）。
15. 切片G 补充回归见 tests/test_llm_logs_slice_g.py：退避按筛选窗口分键（WHTEST-1013）、
    筛选项全窗口口径（WHTEST-1010）、team 历史来源标签（WHTEST-978）、读路径单连接复用
    （WHTEST-1014 口径核验）。
"""

from __future__ import annotations

import asyncio
import importlib.util
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import wharttest_services.llm_logs as llm_logs_mod
from httpx import ASGITransport, AsyncClient
from wharttest_contracts.agentscope import CreateSessionInput
from wharttest_server import create_app
from wharttest_server.asgi_client import AsgiTestClient
from wharttest_server.runtime import PlatformRuntime
from wharttest_services.llm_logs import CoreLlmLogService
from wharttest_services.persistence import CORE_SCHEMA_DDL
from wharttest_services.pg_driver import PostgresQueryCanceledError, PostgresWireConnection

ADMIN_PWD = "123456"
PWD = "LlmLog#2026"
REPO_ROOT = Path(__file__).resolve().parents[1]


def _new_client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _login(client: AsyncClient, email: str, password: str) -> None:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


async def _provision(admin: AsyncClient, role_code: str, permissions: list[str], email: str) -> None:
    created = await admin.post(
        "/api/v1/roles",
        json={"name": role_code, "code": role_code, "permissions": permissions, "assignable": True},
    )
    assert created.status_code == 200, created.text
    invited = await admin.post(
        "/api/v1/users/invite",
        json={
            "email": email,
            "displayName": email.split("@")[0],
            "role": role_code,
            "initialPassword": PWD,
        },
    )
    assert invited.status_code == 200, invited.text


def test_llm_logs_starts_empty_and_zero_demo_data() -> None:
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        res = client.get("/api/v1/security/llm-logs")
        assert res.status_code == 200
        body = res.json()
        assert body["total"] == 0
        assert body["items"] == []

        analytics = client.get("/api/v1/security/llm-logs/analytics")
        assert analytics.status_code == 200
        ab = analytics.json()
        assert ab["summary"]["totalRequests"] == 0
        assert ab["summary"]["totalTokens"] == 0
        assert ab["byModel"] == []
        assert ab["trend"] == []


def test_llm_log_service_record_redaction_filtering_sorting_analytics_and_csv() -> None:
    svc = CoreLlmLogService()

    # 1. 成功记录（自动计算 uncachedInputTokens、totalTokens、cacheHitRate、outputTps，去 query 串）
    row1 = svc.record(
        {
            "tenant_id": "t-1",
            "ts": "2026-12-01T10:29:00+00:00",
            "model_name": "qwen4-max",
            "model_id": "qwen4-max",
            "provider": "openai_compat",
            "reasoning_level": "max",
            "endpoint": "/v1/chat/completions?api-version=2025-01&api_key=secret-abc",
            "source": "llm_chat",
            "stream": True,
            "status": "ok",
            "actor": "u-admin",
            "actor_name": "管理员",
            "project_id": "p-alpha",
            "project_name": "核心项目",
            "session_id": "s-1",
            "input_tokens": 38682,
            "output_tokens": 871,
            "cache_read_tokens": 38100,
            "cache_write_tokens": 200,
            "ttft_ms": 1750,
            "duration_ms": 8450,
        }
    )
    assert row1["endpoint"] == "/v1/chat/completions"
    assert row1["uncachedInputTokens"] == 582
    assert row1["totalTokens"] == 39553
    assert row1["cacheHitRate"] == round(38100 / 38682 * 100.0, 1)
    assert row1["outputTps"] == 103.1

    # 2. 失败记录 + 平台层 + 敏感密钥脱敏 + CSV 公式字符防卫
    row2 = svc.record(
        {
            "tenant_id": "t-1",
            "ts": "2026-12-01T11:05:00+00:00",
            "model_name": "=deepseek-v4",
            "model_id": "deepseek-v4",
            "provider": "deepseek",
            "reasoning_level": "off",
            "endpoint": "/v1/chat/completions",
            "source": "change_doc",
            "stream": False,
            "status": "error",
            "actor": "u-bob",
            "actor_name": "+Bob",
            "project_id": "",
            "project_name": "",
            "input_tokens": 1200,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "ttft_ms": None,
            "duration_ms": 2100,
            "error_message": "401 Unauthorized: Bearer sk-1234567890abcdef1234567890 api_key=raw_secret_val",
        }
    )
    assert "sk-1234567890" not in row2["errorMessage"]
    assert "raw_secret_val" not in row2["errorMessage"]
    assert "[REDACTED]" in row2["errorMessage"]

    # 3. 另一条跨天记录（用于按天趋势验证）
    svc.record(
        {
            "tenant_id": "t-1",
            "ts": "2026-11-30T15:10:00+00:00",
            "model_name": "qwen4-max",
            "model_id": "qwen4-max",
            "provider": "openai_compat",
            "reasoning_level": "medium",
            "endpoint": "/v1/responses",
            "source": "sop_step",
            "stream": True,
            "status": "ok",
            "actor": "u-admin",
            "actor_name": "管理员",
            "project_id": "p-alpha",
            "project_name": "核心项目",
            "agent_name": "tester",
            "input_tokens": 2000,
            "output_tokens": 400,
            "cache_read_tokens": 1000,
            "ttft_ms": 800,
            "duration_ms": 4000,
        }
    )

    # 筛选：模型、来源、项目（含平台层）、推理强度（含无推理）、流式、状态、端点、关键词
    assert svc.query(tenant_id="t-1", model="qwen4-max")["total"] == 2
    assert svc.query(tenant_id="t-1", source="change_doc")["total"] == 1
    assert svc.query(tenant_id="t-1", project_id="__platform__")["total"] == 1
    assert svc.query(tenant_id="t-1", project_id="p-alpha")["total"] == 2
    assert svc.query(tenant_id="t-1", reasoning_level="__none__")["total"] == 1
    assert svc.query(tenant_id="t-1", reasoning_level="max")["total"] == 1
    assert svc.query(tenant_id="t-1", stream="false")["total"] == 1
    assert svc.query(tenant_id="t-1", status="error")["total"] == 1
    assert svc.query(tenant_id="t-1", endpoint="/v1/responses")["total"] == 1
    assert svc.query(tenant_id="t-1", keyword="deepseek")["total"] == 1

    # 排序：按 totalTokens 降序 / 升序
    desc = svc.query(tenant_id="t-1", sort_by="totalTokens", sort_dir="desc")["items"]
    asc = svc.query(tenant_id="t-1", sort_by="totalTokens", sort_dir="asc")["items"]
    assert desc[0]["totalTokens"] >= desc[-1]["totalTokens"]
    assert asc[0]["totalTokens"] <= asc[-1]["totalTokens"]

    # 排序：其余非操作列（推理强度 / 端点 / 来源 / 操作者与项目 / 流式 / 状态）均可排
    by_reasoning = svc.query(tenant_id="t-1", sort_by="reasoning", sort_dir="asc")["items"]
    assert [item["reasoningLevel"] for item in by_reasoning] == ["max", "medium", "off"]
    by_endpoint = svc.query(tenant_id="t-1", sort_by="endpoint", sort_dir="asc")["items"]
    assert [item["endpoint"] for item in by_endpoint] == [
        "/v1/chat/completions",
        "/v1/chat/completions",
        "/v1/responses",
    ]
    by_source = svc.query(tenant_id="t-1", sort_by="source", sort_dir="asc")["items"]
    assert [item["source"] for item in by_source] == ["change_doc", "llm_chat", "sop_step"]
    by_actor = svc.query(tenant_id="t-1", sort_by="actorProject", sort_dir="asc")["items"]
    assert [item["actorName"] for item in by_actor] == ["+Bob", "管理员", "管理员"]
    by_stream = svc.query(tenant_id="t-1", sort_by="stream", sort_dir="asc")["items"]
    assert [item["stream"] for item in by_stream] == [False, True, True]
    by_status = svc.query(tenant_id="t-1", sort_by="status", sort_dir="asc")["items"]
    assert [item["status"] for item in by_status] == ["error", "ok", "ok"]

    # 分页
    p1 = svc.query(tenant_id="t-1", page=1, page_size=2)
    p2 = svc.query(tenant_id="t-1", page=2, page_size=2)
    assert p1["total"] == 3 and len(p1["items"]) == 2
    assert p2["total"] == 3 and len(p2["items"]) == 1

    # Analytics：KPI + 4 分布 + 按天/按小时趋势 + filterOptions
    an_day = svc.analytics(tenant_id="t-1", granularity="day", tz_offset_minutes=480)
    assert an_day["summary"]["totalRequests"] == 3
    assert an_day["summary"]["okRequests"] == 2
    assert an_day["summary"]["errorRequests"] == 1
    assert an_day["summary"]["totalTokens"] == 39553 + 1200 + 2400
    assert an_day["summary"]["cacheReadTokens"] == 39100
    assert len(an_day["byModel"]) == 2
    assert len(an_day["bySource"]) == 3
    assert len(an_day["byProject"]) == 2
    assert len(an_day["byEndpoint"]) == 2
    assert len(an_day["trend"]) == 2  # 2026-11-30 & 2026-12-01 in UTC+8
    assert "qwen4-max" in an_day["filterOptions"]["models"]
    assert "llm_chat" in an_day["filterOptions"]["sources"]

    an_hour = svc.analytics(tenant_id="t-1", granularity="hour", tz_offset_minutes=480)
    assert len(an_hour["trend"]) == 3

    # CSV 导出（zh + en + 公式防卫）
    csv_zh = svc.export_csv(tenant_id="t-1", language="zh", tz_offset_minutes=480)
    assert csv_zh.startswith("\ufeff时间,模型,厂商,推理强度,端点")
    assert "'=deepseek-v4" in csv_zh
    assert "'+Bob" in csv_zh
    assert "sk-1234567890" not in csv_zh

    csv_en = svc.export_csv(tenant_id="t-1", language="en", tz_offset_minutes=0)
    assert csv_en.startswith("\ufeffTime,Model,Provider,Reasoning,Endpoint")


def test_llm_logs_analytics_tolerates_unparseable_time_bounds() -> None:
    """WHTEST-774 回归：非法 start/end 不再触发 AttributeError/500。

    解析失败的边界按未传处理（与 oplogs/query 尽力而为口径一致）；合法时间窗行为不变。
    """
    svc = CoreLlmLogService()
    for ts in ("2026-12-01T10:29:00+00:00", "2026-12-01T11:05:00+00:00"):
        svc.record(
            {
                "tenant_id": "t-1",
                "ts": ts,
                "model_name": "qwen4-max",
                "model_id": "qwen4-max",
                "source": "llm_chat",
                "status": "ok",
                "input_tokens": 1000,
                "output_tokens": 100,
                "duration_ms": 2000,
            }
        )

    # 坏边界与 query 同口径（尽力而为字符串比较），不抛异常
    for bad in ("garbage", "not-a-date", "2026-13-45T99:99:99Z"):
        assert (
            svc.analytics(tenant_id="t-1", start=bad)["summary"]["totalRequests"]
            == svc.query(tenant_id="t-1", start=bad)["total"]
        )
        assert (
            svc.analytics(tenant_id="t-1", end=bad)["summary"]["totalRequests"]
            == svc.query(tenant_id="t-1", end=bad)["total"]
        )
        assert (
            svc.analytics(tenant_id="t-1", start=bad, end=bad)["summary"]["totalRequests"]
            == svc.query(tenant_id="t-1", start=bad, end=bad)["total"]
        )

    # 坏 start + 合法 end：start 不参与补桶，过滤口径仍与 query 一致
    mix = svc.analytics(tenant_id="t-1", start="garbage", end="2026-12-01T23:59:59Z")
    assert mix["summary"]["totalRequests"] == 0
    assert mix["trend"] == []

    # 合法 start + 坏 end：end 按未传处理，记录照常统计
    mix2 = svc.analytics(tenant_id="t-1", start="2026-12-01T00:00:00Z", end="not-a-date")
    assert mix2["summary"]["totalRequests"] == 2

    # 合法时间窗行为不变：全天回填 24 个小时桶
    ok = svc.analytics(
        tenant_id="t-1",
        start="2026-12-01T00:00:00Z",
        end="2026-12-01T23:59:59Z",
        granularity="hour",
    )
    assert ok["summary"]["totalRequests"] == 2
    assert len(ok["trend"]) == 24


def test_llm_logs_analytics_http_tolerates_bad_time_bounds() -> None:
    """WHTEST-774 回归：HTTP 层 analytics 传非法 start/end 返回 200，不再 500；query/export 不受影响。"""
    rt = PlatformRuntime()
    app = create_app(rt)
    with AsgiTestClient(app) as client:
        for params in (
            {"start": "garbage"},
            {"end": "not-a-date"},
            {"start": "garbage", "end": "not-a-date"},
        ):
            res = client.get("/api/v1/security/llm-logs/analytics", params=params)
            assert res.status_code == 200, res.text
            assert res.json()["summary"]["totalRequests"] == 0
        for path in ("/api/v1/security/llm-logs", "/api/v1/security/llm-logs/export"):
            res = client.get(path, params={"start": "garbage", "end": "not-a-date"})
            assert res.status_code == 200, res.text


# WHTEST-793：(tz_offset_minutes, start, end) 组合——前两组是缺陷复现路径（UTC 视图下均 200），
# 末两组是字符串自带非 UTC 偏移的同源形态（换算到 UTC 时同样溢出 datetime 范围）。
_EXTREME_DATE_CASES: tuple[tuple[int | None, str | None, str | None], ...] = (
    (480, None, "9999-12-31T23:59:59Z"),
    (-480, "0001-01-01T00:00:00Z", None),
    (480, "0001-01-01T00:00:00Z", "9999-12-31T23:59:59Z"),
    (-480, "0001-01-01T00:00:00Z", "9999-12-31T23:59:59Z"),
    (480, "0001-01-01T00:00:00+08:00", "9999-12-31T23:59:59-08:00"),
    (None, "0001-01-01T00:00:00+08:00", "9999-12-31T23:59:59-08:00"),
)

# WHTEST-820：(tz_offset_minutes, start, end, granularity)——终点落在 9999-12-31 的窄窗口，跨度在补桶范围内
# （1–72 小时 / 1–62 天）。前三组是缺陷复现路径（任意正偏移与 UTC 视图均 500），末两组是前端日期输入的实际形态
# （LlmLogs.model.ts 把结束日期转成 9999-12-31T15:59:59.999Z，LlmLogs.api.ts 恒带 tz_offset_minutes=480）。
_EDGE_NARROW_DATE_CASES: tuple[tuple[int | None, str, str, str], ...] = (
    (480, "9999-12-31T10:00:00Z", "9999-12-31T17:00:00Z", "hour"),
    (60, "9999-12-31T23:00:00Z", "9999-12-31T23:30:00Z", "hour"),
    (None, "9999-12-31T00:00:00Z", "9999-12-31T23:59:59Z", "hour"),
    (None, "9999-12-31T00:00:00Z", "9999-12-31T23:59:59Z", "day"),
    (480, "9999-12-01T00:00:00Z", "9999-12-31T15:59:59.999Z", "day"),
)


def _record_one(svc: CoreLlmLogService, ts: str) -> None:
    svc.record(
        {
            "tenant_id": "t-1",
            "ts": ts,
            "model_name": "qwen4-max",
            "model_id": "qwen4-max",
            "source": "llm_chat",
            "status": "ok",
            "input_tokens": 1000,
            "output_tokens": 100,
            "duration_ms": 2000,
        }
    )


def test_llm_logs_analytics_tolerates_extreme_dates_with_tz_offset() -> None:
    """WHTEST-793 回归：0001/9999 年极端日期叠加非 UTC 时区不再 OverflowError/500。

    修前 _fill_trend_buckets 对解析成功的边界直接 astimezone(tz)，越出 datetime 范围即抛 OverflowError；
    无 tz（UTC 视图）时正常。前端恒传 tz_offset_minutes，上海 / 美洲等非 UTC 用户必现。
    """
    svc = CoreLlmLogService()
    _record_one(svc, "2026-12-01T10:29:00+00:00")

    utc_view = svc.analytics(
        tenant_id="t-1",
        start="0001-01-01T00:00:00Z",
        end="9999-12-31T23:59:59Z",
        granularity="day",
    )
    assert utc_view["summary"]["totalRequests"] == 1
    assert [b["bucket"] for b in utc_view["trend"]] == ["2026-12-01"]

    for tz_off, start, end in _EXTREME_DATE_CASES:
        res = svc.analytics(
            tenant_id="t-1", start=start, end=end, granularity="day", tz_offset_minutes=tz_off
        )
        # 统计照常、只含真实数据桶：极端窗口跨度太大不回填，与 UTC 视图完全一致
        assert res["summary"]["totalRequests"] == 1, (tz_off, start, end)
        assert res["trend"] == utc_view["trend"], (tz_off, start, end)
        assert res["degraded"] is False
        assert svc.query(tenant_id="t-1", start=start, end=end)["total"] == 1

    # 正常时间窗叠加时区的补桶行为不变：全天回填 24 个小时桶
    tz_ok = svc.analytics(
        tenant_id="t-1",
        start="2026-12-01T00:00:00Z",
        end="2026-12-01T23:59:59Z",
        granularity="hour",
        tz_offset_minutes=480,
    )
    assert len(tz_ok["trend"]) == 24


def test_llm_logs_analytics_http_tolerates_extreme_dates_with_tz_offset() -> None:
    """WHTEST-793 回归：HTTP 层 analytics 传极端日期 + 非UTC tz_offset_minutes 返回 200，不再 500。

    字符串自带偏移的同源形态在列表 / 导出同样 200。
    """
    rt = PlatformRuntime()
    app = create_app(rt)
    with AsgiTestClient(app) as client:
        for tz_off, start, end in _EXTREME_DATE_CASES:
            params = {"tz_offset_minutes": tz_off, "start": start, "end": end, "granularity": "day"}
            res = client.get(
                "/api/v1/security/llm-logs/analytics",
                params={k: v for k, v in params.items() if v is not None},
            )
            assert res.status_code == 200, (tz_off, start, end, res.text)
            body = res.json()
            assert body["summary"]["totalRequests"] == 0
            assert body["degraded"] is False
        for path in ("/api/v1/security/llm-logs", "/api/v1/security/llm-logs/export"):
            res = client.get(
                path,
                params={"start": "0001-01-01T00:00:00+08:00", "end": "9999-12-31T23:59:59-08:00"},
            )
            assert res.status_code == 200, (path, res.text)


def test_llm_logs_analytics_pg_path_tolerates_extreme_dates_with_tz_offset(
    postgres_test_dsn: str,
) -> None:
    """WHTEST-793 回归（PG 全窗口聚合路径）：极端日期 + 非 UTC 偏移不再把 SQL 聚合打成 500。

    修前 _analytics_sql 内的补桶溢出被当作 PG 故障：断连、置 30 秒降级退避、再在内存路径二次溢出成 500；
    修后 degraded 保持 False，趋势与 UTC 视图一致，且不影响后续聚合继续走 PG。
    """
    rt = PlatformRuntime(database_url=postgres_test_dsn)
    svc = rt.core.llm_logs
    _record_one(svc, "2026-12-01T10:29:00+00:00")

    utc_view = svc.analytics(
        tenant_id="t-1",
        start="0001-01-01T00:00:00Z",
        end="9999-12-31T23:59:59Z",
        granularity="day",
    )
    assert utc_view["degraded"] is False
    assert [b["bucket"] for b in utc_view["trend"]] == ["2026-12-01"]

    for tz_off, start, end in _EXTREME_DATE_CASES:
        res = svc.analytics(
            tenant_id="t-1", start=start, end=end, granularity="day", tz_offset_minutes=tz_off
        )
        assert res["degraded"] is False, (tz_off, start, end)
        assert res["summary"]["totalRequests"] == 1, (tz_off, start, end)
        assert res["trend"] == utc_view["trend"], (tz_off, start, end)

    # 之后的常规聚合仍在 PG 路径上（未被误判为 PG 故障而进入降级退避）
    follow = svc.analytics(tenant_id="t-1", granularity="day", tz_offset_minutes=480)
    assert follow["degraded"] is False
    assert follow["summary"]["totalRequests"] == 1
    assert [b["bucket"] for b in follow["trend"]] == ["2026-12-01"]


def test_llm_logs_analytics_tolerates_narrow_window_ending_at_max_date() -> None:
    """WHTEST-820 回归：终点落在 9999-12-31 的窄窗口补桶不再 OverflowError。

    WHTEST-793 只钳制了边界换算；_fill_trend_buckets 判定跨度在回填范围内后，补桶循环仍在每轮末尾
    无条件 +1h / +1d，末桶自增越过 datetime 上界——UTC 视图不经钳制同样触发，根因在循环而非换算。
    """
    svc = CoreLlmLogService()
    _record_one(svc, "2026-12-01T10:29:00+00:00")

    for tz_off, start, end, gran in _EDGE_NARROW_DATE_CASES:
        res = svc.analytics(
            tenant_id="t-1", start=start, end=end, granularity=gran, tz_offset_minutes=tz_off
        )
        # 窗口内无记录：KPI 为 0，趋势是窗口内的零值补桶（与 UTC 视图下任意普通窗口口径一致）
        assert res["degraded"] is False, (tz_off, start, end, gran)
        assert res["summary"]["totalRequests"] == 0, (tz_off, start, end, gran)
        assert all(b["requests"] == 0 for b in res["trend"]), (tz_off, start, end, gran)

    utc_day = svc.analytics(
        tenant_id="t-1",
        start="9999-12-31T00:00:00Z",
        end="9999-12-31T23:59:59Z",
        granularity="hour",
    )
    assert [b["bucket"] for b in utc_day["trend"]] == [f"9999-12-31 {h:02d}:00" for h in range(24)]
    # +480：end 换算溢出被钳制到 9999-12-31 23:59:59+08:00，start 10:00Z → 18:00+08:00，回填 18:00–23:00
    plus8 = svc.analytics(
        tenant_id="t-1",
        start="9999-12-31T10:00:00Z",
        end="9999-12-31T17:00:00Z",
        granularity="hour",
        tz_offset_minutes=480,
    )
    assert [b["bucket"] for b in plus8["trend"]] == [
        f"9999-12-31 {h:02d}:00" for h in range(18, 24)
    ]
    # 前端形态：结束日期 9999-12-31 × 按天 → 回填当月 31 个天桶，末桶即 9999-12-31
    ui_shape = svc.analytics(
        tenant_id="t-1",
        start="9999-12-01T00:00:00Z",
        end="9999-12-31T15:59:59.999Z",
        granularity="day",
        tz_offset_minutes=480,
    )
    assert len(ui_shape["trend"]) == 31
    assert ui_shape["trend"][0]["bucket"] == "9999-12-01"
    assert ui_shape["trend"][-1]["bucket"] == "9999-12-31"


def test_llm_logs_analytics_http_tolerates_narrow_window_ending_at_max_date() -> None:
    """WHTEST-820 回归（HTTP 层）：窄窗口终点落在 9999-12-31 的 analytics 返回 200，不再 500。"""
    rt = PlatformRuntime()
    app = create_app(rt)
    with AsgiTestClient(app) as client:
        for tz_off, start, end, gran in _EDGE_NARROW_DATE_CASES:
            params = {"tz_offset_minutes": tz_off, "start": start, "end": end, "granularity": gran}
            res = client.get(
                "/api/v1/security/llm-logs/analytics",
                params={k: v for k, v in params.items() if v is not None},
            )
            assert res.status_code == 200, (tz_off, start, end, gran, res.text)
            body = res.json()
            assert body["degraded"] is False
            assert body["summary"]["totalRequests"] == 0


def test_llm_logs_analytics_pg_path_tolerates_narrow_window_ending_at_max_date(
    postgres_test_dsn: str,
) -> None:
    """WHTEST-820 回归（PG 聚合路径）：补桶溢出不再被当作 PG 故障而污染 30s 共享读退避。

    修前 _analytics_sql 内的补桶溢出被 analytics() 的 except Exception 当作 PG 故障：断连、
    _read_retry_after 置 30 秒，随后所有用户的 analytics / 列表 / 导出 degraded=True。
    """
    rt = PlatformRuntime(database_url=postgres_test_dsn)
    svc = rt.core.llm_logs
    _record_one(svc, "2026-12-01T10:29:00+00:00")

    for tz_off, start, end, gran in _EDGE_NARROW_DATE_CASES:
        res = svc.analytics(
            tenant_id="t-1", start=start, end=end, granularity=gran, tz_offset_minutes=tz_off
        )
        assert res["degraded"] is False, (tz_off, start, end, gran)
        assert res["summary"]["totalRequests"] == 0, (tz_off, start, end, gran)
        assert svc._read_retry_after == 0.0, (tz_off, start, end, gran)

    # 读退避未置位：之后的常规聚合与列表仍走 PG，不连带降级
    follow = svc.analytics(tenant_id="t-1", granularity="day", tz_offset_minutes=480)
    assert follow["degraded"] is False
    assert follow["summary"]["totalRequests"] == 1
    assert [b["bucket"] for b in follow["trend"]] == ["2026-12-01"]
    page = svc.query(tenant_id="t-1")
    assert page["degraded"] is False
    assert page["total"] == 1


def test_llm_logs_analytics_pg_param_defect_does_not_poison_shared_read_backoff(
    postgres_test_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-802 回归（服务层 · PG 聚合路径）：聚合内参数缺陷不再被当作 PG 故障。

    修前 analytics() 的 except Exception 把 _analytics_sql 内任何 Python 侧异常都按 PG 故障处理：
    断连并置 30 秒共享读退避，随后全体用户的列表与 KPI degraded=True、total=0（已实测复现）；
    修后参数缺陷只让本请求降入内存口径尽力而为，共享读路径与连接不受影响。
    """
    rt = PlatformRuntime(database_url=postgres_test_dsn)
    svc = rt.core.llm_logs
    _record_one(svc, "2026-12-01T10:29:00+00:00")

    def _overflow_defect(
        self: CoreLlmLogService,
        flt: dict[str, Any],
        gran: str,
        tz: Any,
    ) -> dict[str, Any]:
        raise OverflowError("simulated extreme-date astimezone overflow")

    monkeypatch.setattr(CoreLlmLogService, "_analytics_sql", _overflow_defect)
    res = svc.analytics(tenant_id="t-1", start="0001-01-01T00:00:00Z", tz_offset_minutes=-480)
    assert res["degraded"] is False
    assert res["summary"]["totalRequests"] == 1
    assert svc._read_retry_after == 0.0

    def _value_defect(
        self: CoreLlmLogService,
        flt: dict[str, Any],
        gran: str,
        tz: Any,
    ) -> dict[str, Any]:
        raise ValueError("simulated bad parameter")

    monkeypatch.setattr(CoreLlmLogService, "_analytics_sql", _value_defect)
    res = svc.analytics(tenant_id="t-1", granularity="hour", tz_offset_minutes=480)
    assert res["degraded"] is False
    assert res["summary"]["totalRequests"] == 1
    assert svc._read_retry_after == 0.0

    # 读退避未置位、连接未断：其他用户的列表与 KPI 仍在 PG 健康路径上
    page = svc.query(tenant_id="t-1")
    assert page["degraded"] is False
    assert page["total"] == 1

    # 正向对照：真正的 PG 故障仍按既有口径断连 + 置共享读退避
    def _pg_failure(
        self: CoreLlmLogService,
        flt: dict[str, Any],
        gran: str,
        tz: Any,
    ) -> dict[str, Any]:
        raise RuntimeError("simulated PG outage")

    monkeypatch.setattr(CoreLlmLogService, "_analytics_sql", _pg_failure)
    failed = svc.analytics(tenant_id="t-1", tz_offset_minutes=480)
    assert failed["degraded"] is True
    assert svc._read_retry_after > 0.0


def _insert_llm_rows_over_days(dsn: str, n: int, *, secs_per_row: int, model_cycle: int = 5) -> None:
    """批量造横跨多天的日志行（最近往前排，每 20 条 1 条失败，走 bulk INSERT 提速）。"""
    from wharttest_services.pg_driver import PostgresWireConnection

    with PostgresWireConnection(dsn) as conn:
        conn.execute(
            "INSERT INTO core_llm_request_logs ("
            "id, tenant_id, ts, model_name, model_id, provider, reasoning_level, endpoint, "
            "stream, source, actor, actor_name, project_id, project_name, session_id, reply_id, "
            "agent_name, status, finish_reason, error_message, "
            "input_tokens, uncached_input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, "
            "total_tokens, ttft_ms, duration_ms, output_tps) "
            "SELECT 'llm-seg-' || g, 't-1', "
            "to_char((now() AT TIME ZONE 'UTC') - make_interval(secs => g * ?), "
            "'YYYY-MM-DD\"T\"HH24:MI:SS\"+00:00\"'), "
            "'seg-model-' || (g % ?), 'seg-model-' || (g % ?), 'openai_compat', 'max', '/v1/chat/completions', "
            "1, 'llm_chat', 'u-admin', '管理员', 'p-seg', '分段项目', 's-seg', '', "
            "'', CASE WHEN g % 20 = 0 THEN 'error' ELSE 'ok' END, '', '', "
            "100, 50, 20, 50, 5, 120, 80, 1000, 20.0 "
            "FROM generate_series(1, ?) AS g",
            (secs_per_row, model_cycle, model_cycle, n),
        )


def test_llm_logs_analytics_wide_window_segmented_matches_list(
    postgres_test_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-796 回归：跨多天宽窗口的聚合按时间自适应分段执行，KPI/分布/趋势仍与列表 COUNT 一致。

    旧实现 7 条全窗口查询各扫窗口全部行、无规模兜底：大租户宽窗口下单条查询先于 statement_timeout
    撞上 socket 超时 → TimeoutError → 统计与列表整体归零。修复后主聚合（summary+四分布的
    GROUPING SETS）与趋势都按时间分段执行（这里用跨 45 天窗口强制多分段），段间 Python 相加，
    口径与全窗口单查完全一致。
    """
    n = 300
    err_n = n // 20
    rt = PlatformRuntime(database_url=postgres_test_dsn)
    app = create_app(rt)
    # 每行隔 3.6 小时 → 跨约 45 天，3 天一段下必产生多个分段
    _insert_llm_rows_over_days(postgres_test_dsn, n, secs_per_row=3 * 3600 + 600)

    seg_calls = {"n": 0}
    real_exec = CoreLlmLogService._exec_locked

    def _counting_exec(self: CoreLlmLogService, sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        if "GROUPING" in sql:
            seg_calls["n"] += 1
        return real_exec(self, sql, params)

    monkeypatch.setattr(CoreLlmLogService, "_exec_locked", _counting_exec)

    with AsgiTestClient(app) as client:
        assert client.post(
            "/api/v1/auth/login", json={"email": "admin@admin.com", "password": ADMIN_PWD}
        ).status_code == 200
        page = client.get("/api/v1/security/llm-logs").json()
        assert page["total"] == n

        an = client.get(
            "/api/v1/security/llm-logs/analytics",
            params={"granularity": "day", "tz_offset_minutes": 0},
        ).json()
        assert an["degraded"] is False
        assert seg_calls["n"] >= 2  # 确实走了多分段，而不是退回单条全窗口查询
        s = an["summary"]
        assert s["totalRequests"] == n
        assert s["errorRequests"] == err_n
        assert s["okRequests"] == n - err_n
        assert s["totalTokens"] == 120 * n
        assert s["inputTokens"] == 100 * n
        assert s["uncachedInputTokens"] == 50 * n
        assert s["outputTokens"] == 20 * n
        assert s["cacheReadTokens"] == 50 * n
        assert s["cacheWriteTokens"] == 5 * n
        assert s["cacheHitRate"] == 50.0
        assert s["avgDurationMs"] == 1000
        assert s["avgTtftMs"] == 80
        assert s["avgOutputTps"] == 20.0
        assert sum(b["requests"] for b in an["byModel"]) == n
        assert sum(b["requests"] for b in an["bySource"]) == n
        assert an["byProject"][0]["key"] == "p-seg"
        assert an["byProject"][0]["label"] == "分段项目"
        assert sum(b["requests"] for b in an["byEndpoint"]) == n
        assert sum(b["requests"] for b in an["trend"]) == n
        assert sum(b["totalTokens"] for b in an["trend"]) == 120 * n
        assert "seg-model-0" in an["filterOptions"]["models"]

        # 带时间窗 / 筛选时同样与列表 COUNT 一致
        start = (datetime.now(UTC) - timedelta(days=3)).isoformat()
        win_page = client.get(
            "/api/v1/security/llm-logs", params={"start": start}
        ).json()
        win_an = client.get(
            "/api/v1/security/llm-logs/analytics",
            params={"start": start, "granularity": "day", "tz_offset_minutes": 0},
        ).json()
        assert win_an["degraded"] is False
        assert win_an["summary"]["totalRequests"] == win_page["total"] > 0
        assert sum(b["requests"] for b in win_an["trend"]) == win_page["total"]

        err_an = client.get(
            "/api/v1/security/llm-logs/analytics",
            params={"status": "error", "granularity": "day", "tz_offset_minutes": 0},
        ).json()
        assert err_an["summary"]["totalRequests"] == err_n
        assert err_an["summary"]["errorRequests"] == err_n
        assert sum(b["requests"] for b in err_an["trend"]) == err_n


def test_llm_logs_analytics_query_timeout_does_not_poison_list(
    postgres_test_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-796 回归：聚合单条查询超时只退避 analytics 自身，列表不被拖进 30s 读退避。

    旧实现聚合任何失败都断连并置共享 _read_retry_after 30 秒：列表 degraded=True、total=0，
    与统计一起归零。修复后 TimeoutError 只置本筛选窗口的 _analytics_backoff（统计先走内存口径
    降级），列表 COUNT/分页在 PG 健康时照常返回。
    """
    rt = PlatformRuntime(database_url=postgres_test_dsn)
    svc = rt.core.llm_logs
    _record_one(svc, "2026-12-01T10:29:00+00:00")

    real_analytics_sql = CoreLlmLogService._analytics_sql
    calls = {"n": 0}

    def _timeout_once(
        self: CoreLlmLogService,
        flt: dict[str, Any],
        gran: str,
        tz: Any,
    ) -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] == 1:
            raise TimeoutError("simulated socket timeout on a segment query")
        return real_analytics_sql(self, flt, gran, tz)

    monkeypatch.setattr(CoreLlmLogService, "_analytics_sql", _timeout_once)

    failed = svc.analytics(tenant_id="t-1", granularity="day")
    assert failed["degraded"] is True
    # 降级口径仍尽力而为：内存聚合走的是 PG 健康的有界拉行（最近 50k），KPI 不是 0
    assert failed["summary"]["totalRequests"] == 1
    assert svc._read_retry_after == 0.0  # 共享读退避不得被置位
    assert svc._analytics_backoff  # 仅触发窗口自身进入退避

    # 列表完全不受影响：仍走 PG 健康路径
    page = svc.query(tenant_id="t-1")
    assert page["degraded"] is False
    assert page["total"] == 1

    # analytics 自身退避期内不再重试 SQL；退避清掉后恢复 PG 路径
    assert calls["n"] == 1
    svc._analytics_backoff.clear()
    recovered = svc.analytics(tenant_id="t-1", granularity="day")
    assert recovered["degraded"] is False
    assert recovered["summary"]["totalRequests"] == 1
    assert calls["n"] == 2
    assert not svc._analytics_backoff


def test_llm_logs_analytics_releases_lock_between_segment_queries(
    postgres_test_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-796 回归：分段聚合在两段之间释放锁，写入与列表可在聚合进行中即时执行。

    旧实现 7 条聚合查询在 self._lock 内串行执行：1M 行窗口聚合约 6.8s 全程持锁，
    record() 写入与列表被阻塞同等时长。修复后每段查询单独持锁（_exec_locked），
    段间锁可被写入 / 列表公平抢占。
    """
    svc = PlatformRuntime(database_url=postgres_test_dsn).core.llm_logs
    # 3 行跨约 20 天 → 多分段；此处 ts 落在留存期内，record 不会被过期清理影响
    for back_days in (0, 9, 20):
        svc.record(
            {
                "tenant_id": "t-1",
                "ts": (datetime.now(UTC) - timedelta(days=back_days, minutes=7)).isoformat(),
                "model_name": "seg-lock-model",
                "model_id": "seg-lock-model",
                "input_tokens": 10,
                "output_tokens": 2,
                "total_tokens": 12,
                "duration_ms": 300,
            }
        )

    real_exec = CoreLlmLogService._exec_locked
    seg1_parked = threading.Event()
    release = threading.Event()
    seg_calls = {"n": 0}

    def _park_after_first_segment(
        self: CoreLlmLogService, sql: str, params: tuple[Any, ...]
    ) -> list[dict[str, Any]]:
        rows = real_exec(self, sql, params)
        if "GROUPING" in sql:
            seg_calls["n"] += 1
            if seg_calls["n"] == 1:
                # 此刻第一条分段查询已返回、_exec_locked 已退出 → 服务不持有 self._lock
                seg1_parked.set()
                assert release.wait(10)
        return rows

    monkeypatch.setattr(CoreLlmLogService, "_exec_locked", _park_after_first_segment)

    box: dict[str, Any] = {}
    worker = threading.Thread(target=lambda: box.update(res=svc.analytics(tenant_id="t-1", granularity="day")))
    worker.start()
    assert seg1_parked.wait(10), "analytics 未按预期停在第一段之后"

    # 聚合停在两段之间：写入与列表必须能立刻完成，而不是等整轮聚合结束
    t0 = time.monotonic()
    written = svc.record(
        {
            "tenant_id": "t-other",
            "model_name": "interleaved",
            "model_id": "interleaved",
            "input_tokens": 1,
            "output_tokens": 1,
            "total_tokens": 2,
            "duration_ms": 5,
        }
    )
    rec_ms = (time.monotonic() - t0) * 1000
    assert written["id"]
    assert rec_ms < 2000, f"聚合进行中 record() 被阻塞 {rec_ms:.0f}ms（锁未按段拆分）"
    page = svc.query(tenant_id="t-1")
    assert page["degraded"] is False
    assert page["total"] == 3

    release.set()
    worker.join(30)
    assert seg_calls["n"] >= 2
    res = box["res"]
    assert res["degraded"] is False
    assert res["summary"]["totalRequests"] == 3
    assert sum(b["requests"] for b in res["trend"]) == 3
    # 其他租户的并发写入不混入本租户统计
    assert "interleaved" not in [b["key"] for b in res["byModel"]]


def test_llm_logs_analytics_http_param_defect_does_not_degrade_all_users(
    postgres_test_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-802 回归（HTTP 层）：一个畸形/极端日期 analytics 请求不再打降全体用户。

    缺陷复现形态（start=0001 年 + tz_offset_minutes=-480）注入聚合参数缺陷后：
    本请求仍 200 尽力而为，随后的列表请求 degraded=False、total 不归零。
    """
    rt = PlatformRuntime(database_url=postgres_test_dsn)
    svc = rt.core.llm_logs
    _record_one(svc, "2026-12-01T10:29:00+00:00")
    app = create_app(rt)

    def _overflow_defect(
        self: CoreLlmLogService,
        flt: dict[str, Any],
        gran: str,
        tz: Any,
    ) -> dict[str, Any]:
        raise OverflowError("simulated extreme-date astimezone overflow")

    monkeypatch.setattr(CoreLlmLogService, "_analytics_sql", _overflow_defect)
    with AsgiTestClient(app) as client:
        res = client.get(
            "/api/v1/security/llm-logs/analytics",
            params={
                "tz_offset_minutes": -480,
                "start": "0001-01-01T00:00:00Z",
                "granularity": "day",
            },
        )
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["degraded"] is False
        assert body["summary"]["totalRequests"] == 1

        page = client.get("/api/v1/security/llm-logs")
        assert page.status_code == 200, page.text
        assert page.json()["degraded"] is False
        assert page.json()["total"] == 1


def test_llm_logs_memory_analytics_and_export_tolerate_extreme_row_ts() -> None:
    """WHTEST-802 回归（内存降级路径与导出）：极端 ts 行 × 非 UTC 时区不再 OverflowError。

    修前内存趋势聚合对行 ts 直接 astimezone(tz)，0001/9999 年行叠加非 UTC 视图整体 500；
    现钳制到可表示边界：行仍计入 KPI 与趋势桶，CSV 导出同样不受单行极端 ts 影响。
    """
    svc = CoreLlmLogService()
    _record_one(svc, "0001-01-01T00:00:00Z")
    _record_one(svc, "9999-12-31T23:59:59Z")
    _record_one(svc, "2026-12-01T10:29:00+00:00")

    for tz_off in (-480, 480, None):
        res = svc.analytics(tenant_id="t-1", tz_offset_minutes=tz_off)
        assert res["degraded"] is False, tz_off
        assert res["summary"]["totalRequests"] == 3, tz_off
        assert sum(b["requests"] for b in res["trend"]) == 3, tz_off

    csv_txt = svc.export_csv(tenant_id="t-1", tz_offset_minutes=480)
    assert "qwen4-max" in csv_txt


def test_llm_logs_analytics_bad_end_keeps_trend_consistent_with_filter() -> None:
    """WHTEST-794 回归：坏 end 不再把补桶窗口回落到 now，趋势与过滤口径一致。

    过滤侧对坏 end 仍按原始串比较（与 oplogs/query 一致），补桶侧解析失败的 end 不参与补桶（与坏 start 对称）：
    坏 end 字典序早于记录 ts 时过滤排除全部记录，补桶也不得回填 start→now 的零桶。
    """
    svc = CoreLlmLogService()
    for ts in ("2026-12-01T10:29:00+00:00", "2026-12-01T11:05:00+00:00"):
        _record_one(svc, ts)

    start = "2026-12-01T00:00:00Z"

    # 坏 end 字典序早于记录 ts：过滤排除全部记录（summary=0），补桶不回填零桶，与合法 end<start 的自洽口径一致
    for bad_end in ("2026-00-00T00:00:00Z", "0000"):
        res = svc.analytics(tenant_id="t-1", start=start, end=bad_end, tz_offset_minutes=480)
        assert res["summary"]["totalRequests"] == 0
        assert res["trend"] == []

    # 合法 end<start 的既有自洽行为不变
    legal = svc.analytics(
        tenant_id="t-1", start=start, end="1970-01-01T00:00:00Z", tz_offset_minutes=480
    )
    assert legal["summary"]["totalRequests"] == 0
    assert legal["trend"] == []

    # 坏 end 字典序晚于记录 ts：过滤放行全部记录，趋势只含真实数据桶，不再零填充到 now
    late = svc.analytics(tenant_id="t-1", start=start, end="not-a-date", tz_offset_minutes=480)
    assert late["summary"]["totalRequests"] == 2
    assert sum(b["requests"] for b in late["trend"]) == late["summary"]["totalRequests"]
    assert all(b["requests"] > 0 for b in late["trend"])

    # 未传 end 仍按 start→now 回填零桶（合法行为不变）
    no_end = svc.analytics(tenant_id="t-1", start=start, tz_offset_minutes=480)
    assert no_end["summary"]["totalRequests"] == 2
    assert sum(b["requests"] for b in no_end["trend"]) == no_end["summary"]["totalRequests"]


@pytest.mark.asyncio
async def test_llm_logs_api_auth_and_independent_llmlog_read_rbac() -> None:
    rt = PlatformRuntime()
    await rt.start()
    try:
        rt.core.llm_logs.record(
            {
                "tenant_id": "t-1",
                "model_name": "qwen4-max",
                "model_id": "qwen4-max",
                "source": "llm_chat",
                "input_tokens": 500,
                "output_tokens": 120,
                "cache_read_tokens": 200,
                "ttft_ms": 650,
                "duration_ms": 2400,
            }
        )
        app = create_app(rt, require_auth=True)

        async with (
            _new_client(app) as admin,
            _new_client(app) as viewer_no,
            _new_client(app) as viewer_oplog_only,
            _new_client(app) as viewer_llm_only,
        ):
            # 1. 未认证 401
            for path in (
                "/api/v1/security/llm-logs",
                "/api/v1/security/llm-logs/analytics",
                "/api/v1/security/llm-logs/export",
            ):
                anon = await viewer_no.get(path)
                assert anon.status_code == 401

            # 2. 创建三种角色：仅 project.view、仅 oplog.read、仅 llmlog.read
            await _login(admin, "admin@admin.com", ADMIN_PWD)
            await _provision(admin, "llm_log_no_perm", ["project.view"], "llmlog-no@example.com")
            await _provision(admin, "oplog_only_role", ["project.view", "oplog.read"], "oplog-only@example.com")
            await _provision(admin, "llm_log_only_role", ["project.view", "llmlog.read"], "llmlog-only@example.com")

            # 2.1 管理员拥有完整能力位（oplog.read + llmlog.read）
            admin_comp_resp = await admin.get("/api/ui/composition")
            assert admin_comp_resp.status_code == 200, admin_comp_resp.text
            admin_comp = admin_comp_resp.json()
            assert "llmlog.read" in admin_comp["uiCapabilities"]
            assert "oplog.read" in admin_comp["uiCapabilities"]

            # 3. 仅有 project.view -> 403 permission_denied
            await _login(viewer_no, "llmlog-no@example.com", PWD)
            for path in (
                "/api/v1/security/llm-logs",
                "/api/v1/security/llm-logs/analytics",
                "/api/v1/security/llm-logs/export",
            ):
                denied = await viewer_no.get(path)
                assert denied.status_code == 403, f"{path}: {denied.text}"
                assert denied.json()["code"] == "permission_denied"

            # 4. 仅持 oplog.read（不含 llmlog.read）-> 独立隔离，模型请求 3 个接口全部 403，composition 无 llmlog.read
            await _login(viewer_oplog_only, "oplog-only@example.com", PWD)
            oplog_comp = (await viewer_oplog_only.get("/api/ui/composition")).json()
            assert "oplog.read" in oplog_comp["uiCapabilities"]
            assert "llmlog.read" not in oplog_comp["uiCapabilities"]
            for path in (
                "/api/v1/security/llm-logs",
                "/api/v1/security/llm-logs/analytics",
                "/api/v1/security/llm-logs/export",
            ):
                denied = await viewer_oplog_only.get(path)
                assert denied.status_code == 403, f"oplog.read 不应越权访问 {path}: {denied.text}"
                assert denied.json()["code"] == "permission_denied"

            # 5. 仅持 llmlog.read（不含 oplog.read）-> 模型请求全部 200，且访问操作日志 403
            await _login(viewer_llm_only, "llmlog-only@example.com", PWD)
            llm_comp = (await viewer_llm_only.get("/api/ui/composition")).json()
            assert "llmlog.read" in llm_comp["uiCapabilities"]
            assert "oplog.read" not in llm_comp["uiCapabilities"]

            page_resp = await viewer_llm_only.get("/api/v1/security/llm-logs")
            assert page_resp.status_code == 200
            assert page_resp.json()["total"] == 1

            an_resp = await viewer_llm_only.get("/api/v1/security/llm-logs/analytics")
            assert an_resp.status_code == 200
            assert an_resp.json()["summary"]["totalRequests"] == 1

            exp_resp = await viewer_llm_only.get("/api/v1/security/llm-logs/export", params={"lang": "zh"})
            assert exp_resp.status_code == 200
            assert "text/csv" in exp_resp.headers.get("content-type", "")
            assert "qwen4-max" in exp_resp.text

            oplog_denied = await viewer_llm_only.get("/api/v1/security/oplogs")
            assert oplog_denied.status_code == 403
            assert oplog_denied.json()["code"] == "permission_denied"
    finally:
        await rt.stop()


@pytest.mark.asyncio
async def test_agentscope_session_emits_per_model_call_telemetry() -> None:
    """验证 AgentScopeSession._consume_agent_stream 在每次模型调用结束与失败时回调 on_model_call。"""
    from agentscope.event import (
        ModelCallEndEvent,
        ModelCallStartEvent,
        ReplyEndEvent,
        ReplyFinishedReason,
        TextBlockDeltaEvent,
    )
    from agentscope.types._reply import ErrorInfo
    from wharttest_ai.runtime import AgentScopeSession
    from wharttest_ai.tools import McpToolBus

    captured: list[dict[str, Any]] = []
    session_input = CreateSessionInput(
        tenant_id="t-1",
        project_id="p-demo",
        model_profile="qwen4-max",
        metadata={
            "chatSessionId": "sess-99",
            "requester": "u-alice",
            "thinkingLevel": "high",
            "stream": True,
            "modelConfig": {
                "name": "qwen4-max",
                "modelId": "qwen4-max",
                "provider": "openai_compat",
                "baseUrl": "https://api.example.com/v1",
                "stream": True,
            },
        },
    )
    session = AgentScopeSession("ns-1", session_input, McpToolBus(), on_model_call=captured.append)
    session._chat_request_url = "https://api.example.com/v1/chat/completions"

    class _FakeTarget:
        name = "assistant"
        state = SimpleNamespace(reply_id="r-1")

        def __init__(self, events: list[Any]) -> None:
            self._events = events

        async def reply_stream(self, _msg: Any, **_kwargs: Any) -> Any:
            for ev in self._events:
                await asyncio.sleep(0.01)
                yield ev

    # 场景 1：正常流式调用（Start -> TextDelta -> ModelCallEnd）
    ok_events = [
        ModelCallStartEvent(reply_id="r-1", model_name="qwen4-max"),
        TextBlockDeltaEvent(reply_id="r-1", block_id="b-1", delta="你好"),
        ModelCallEndEvent(
            reply_id="r-1",
            input_tokens=1500,
            output_tokens=200,
            cache_input_tokens=1000,
            cache_creation_input_tokens=100,
        ),
        ReplyEndEvent(session_id="ns-1", reply_id="r-1", finished_reason=ReplyFinishedReason.COMPLETED),
    ]
    async for _ in session._consume_agent_stream(
        _FakeTarget(ok_events),
        None,
        emit_turn_started=False,
        prompt_for_event="hello",
    ):
        pass

    assert len(captured) == 1
    rec = captured[0]
    stored = CoreLlmLogService().record(rec)
    assert stored["status"] == "ok"
    assert stored["modelName"] == "qwen4-max"
    assert stored["provider"] == "openai_compat"
    assert stored["reasoningLevel"] == "high"
    assert stored["endpoint"] == "/v1/chat/completions"
    assert stored["source"] == "llm_chat"
    assert stored["actor"] == "u-alice"
    assert stored["projectId"] == "p-demo"
    assert stored["sessionId"] == "sess-99"
    assert stored["inputTokens"] == 1500
    assert stored["uncachedInputTokens"] == 500
    assert stored["outputTokens"] == 200
    assert stored["cacheReadTokens"] == 1000
    assert stored["cacheWriteTokens"] == 100
    assert stored["ttftMs"] is not None and stored["ttftMs"] >= 0
    assert stored["durationMs"] >= 1
    assert stored["outputTps"] > 0

    # 场景 2：调用失败（Start -> ReplyEndEvent(ERROR) 未收到 ModelCallEndEvent）
    err_events = [
        ModelCallStartEvent(reply_id="r-2", model_name="qwen4-max"),
        ReplyEndEvent(
            session_id="ns-1",
            reply_id="r-2",
            finished_reason=ReplyFinishedReason.ERROR,
            error=ErrorInfo(message="upstream 502 bad gateway"),
        ),
    ]
    async for _ in session._consume_agent_stream(
        _FakeTarget(err_events),
        None,
        emit_turn_started=False,
        prompt_for_event="hello",
    ):
        pass

    assert len(captured) == 2
    err_rec = captured[1]
    assert err_rec["status"] == "error"
    assert "502" in err_rec["errorMessage"]
    assert err_rec["durationMs"] >= 1


def test_ddl_and_alembic_migration_0013_chain() -> None:
    assert "CREATE TABLE IF NOT EXISTS core_llm_request_logs" in CORE_SCHEMA_DDL
    assert "idx_llm_req_logs_tenant_ts" in CORE_SCHEMA_DDL

    mig_path = REPO_ROOT / "migrations" / "versions" / "0013_llm_request_logs.py"
    assert mig_path.is_file()
    spec = importlib.util.spec_from_file_location("mig_0013", mig_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.revision == "0013_llm_request_logs"
    assert mod.down_revision == "0012_api_key_id_sequence"


def test_llm_logs_postgres_persistence_and_restart_survival(postgres_test_dsn: str) -> None:
    """PG 真实落表、查询、统计、导出与重启后存活（无 PG 时由 fixture 自动 skip）。"""
    from wharttest_services.pg_driver import PostgresWireConnection

    rt1 = PlatformRuntime(database_url=postgres_test_dsn)
    app1 = create_app(rt1)
    with AsgiTestClient(app1) as client:
        login = client.post(
            "/api/v1/auth/login", json={"email": "admin@admin.com", "password": ADMIN_PWD}
        )
        assert login.status_code == 200
        rt1.core.llm_logs.record(
            {
                "tenant_id": "t-1",
                "model_name": "qwen4-max",
                "model_id": "qwen4-max",
                "provider": "openai_compat",
                "reasoning_level": "max",
                "endpoint": "/v1/chat/completions",
                "source": "llm_chat",
                "stream": True,
                "status": "ok",
                "actor": "u-admin",
                "actor_name": "管理员",
                "project_id": "p-1",
                "project_name": "Demo",
                "input_tokens": 4000,
                "output_tokens": 600,
                "cache_read_tokens": 3000,
                "ttft_ms": 1200,
                "duration_ms": 6000,
            }
        )
        with PostgresWireConnection(postgres_test_dsn) as conn:
            rows = conn.execute("SELECT model_name, total_tokens FROM core_llm_request_logs")
        assert len(rows) == 1
        assert rows[0]["model_name"] == "qwen4-max"
        assert rows[0]["total_tokens"] == 4600

        an = client.get("/api/v1/security/llm-logs/analytics").json()
        assert an["summary"]["totalRequests"] == 1
        assert an["summary"]["totalTokens"] == 4600
        assert an["summary"]["cacheHitRate"] == 75.0

    # 重启实例后数据仍在（直写 PG 规范化表，不依赖 pickle 快照）
    with AsgiTestClient(create_app(database_url=postgres_test_dsn)) as client2:
        assert client2.post(
            "/api/v1/auth/login", json={"email": "admin@admin.com", "password": ADMIN_PWD}
        ).status_code == 200
        res = client2.get("/api/v1/security/llm-logs").json()
        assert res["total"] == 1
        assert res["items"][0]["modelName"] == "qwen4-max"
        assert res["items"][0]["outputTps"] == 100.0


def test_llm_logs_postgres_sorts_all_list_columns(postgres_test_dsn: str) -> None:
    """PG 路径列表全列排序：新增排序列（推理强度 / 端点 / 来源 / 操作者与项目 / 流式 / 状态）走 SQL ORDER BY 且不降级。"""
    rt = PlatformRuntime(database_url=postgres_test_dsn)
    svc = rt.core.llm_logs
    records = [
        {
            "tenant_id": "t-sort",
            "ts": "2026-12-01T10:00:00+00:00",
            "model_name": "m-a",
            "reasoning_level": "low",
            "endpoint": "/v1/a",
            "source": "ai_call",
            "stream": True,
            "status": "ok",
            "actor": "u-1",
            "actor_name": "Alice",
            "project_id": "p-1",
            "project_name": "P1",
            "input_tokens": 100,
            "output_tokens": 10,
        },
        {
            "tenant_id": "t-sort",
            "ts": "2026-12-01T11:00:00+00:00",
            "model_name": "m-b",
            "reasoning_level": "high",
            "endpoint": "/v1/b",
            "source": "llm_chat",
            "stream": False,
            "status": "error",
            "actor": "u-2",
            "actor_name": "Bob",
            "project_id": "p-2",
            "project_name": "P2",
            "input_tokens": 200,
            "output_tokens": 20,
        },
        {
            "tenant_id": "t-sort",
            "ts": "2026-12-01T12:00:00+00:00",
            "model_name": "m-c",
            "reasoning_level": "medium",
            "endpoint": "/v1/c",
            "source": "one_shot",
            "stream": True,
            "status": "ok",
            "actor": "u-3",
            "actor_name": "Cara",
            "project_id": "p-3",
            "project_name": "P3",
            "input_tokens": 300,
            "output_tokens": 30,
        },
    ]
    for record in records:
        svc.record(record)

    def ordered(sort_by: str) -> list[dict[str, Any]]:
        result = svc.query(tenant_id="t-sort", sort_by=sort_by, sort_dir="asc")
        assert result["degraded"] is False
        assert result["total"] == 3
        return result["items"]

    assert [item["reasoningLevel"] for item in ordered("reasoning")] == ["high", "low", "medium"]
    assert [item["endpoint"] for item in ordered("endpoint")] == ["/v1/a", "/v1/b", "/v1/c"]
    assert [item["source"] for item in ordered("source")] == ["ai_call", "llm_chat", "one_shot"]
    assert [item["actorName"] for item in ordered("actorProject")] == ["Alice", "Bob", "Cara"]
    assert [item["stream"] for item in ordered("stream")] == [False, True, True]
    assert [item["status"] for item in ordered("status")] == ["error", "ok", "ok"]


def test_llm_logs_analytics_full_window_beyond_scan_limit(postgres_test_dsn: str) -> None:
    """WHTEST-775：时间窗超过 ANALYTICS_SCAN_LIMIT 条时，KPI/分布/趋势须与列表真实 COUNT 一致。

    旧实现只拉最近 ANALYTICS_SCAN_LIMIT 行进 Python 累加，totalRequests 等被静默截断；
    PG 侧改为 SQL 全窗口聚合后，统计口径必须与分页列表的 COUNT(*) 完全一致。
    """
    from wharttest_services.llm_logs import ANALYTICS_SCAN_LIMIT
    from wharttest_services.pg_driver import PostgresWireConnection

    n = ANALYTICS_SCAN_LIMIT + 1
    err_n = n // 100
    rt = PlatformRuntime(database_url=postgres_test_dsn)
    app = create_app(rt)
    with AsgiTestClient(app) as client:
        assert client.post(
            "/api/v1/auth/login", json={"email": "admin@admin.com", "password": ADMIN_PWD}
        ).status_code == 200
        # 批量造 n 条日志（最近 ~14 小时内，每 100 条 1 条失败，偶数条带 TTFT）
        with PostgresWireConnection(postgres_test_dsn) as conn:
            conn.execute(
                "INSERT INTO core_llm_request_logs ("
                "id, tenant_id, ts, model_name, model_id, provider, reasoning_level, endpoint, "
                "stream, source, actor, actor_name, project_id, project_name, session_id, reply_id, "
                "agent_name, status, finish_reason, error_message, "
                "input_tokens, uncached_input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, "
                "total_tokens, ttft_ms, duration_ms, output_tps) "
                "SELECT 'llm-bulk-' || g, 't-1', "
                "to_char((now() AT TIME ZONE 'UTC') - make_interval(secs => g), "
                "'YYYY-MM-DD\"T\"HH24:MI:SS\"+00:00\"'), "
                "'qwen4-max', 'qwen4-max', 'openai_compat', 'max', '/v1/chat/completions', "
                "1, 'llm_chat', 'u-admin', '管理员', '', '', 's-bulk', '', "
                "'', CASE WHEN g % 100 = 0 THEN 'error' ELSE 'ok' END, '', '', "
                "100, 50, 20, 50, 5, 120, CASE WHEN g % 2 = 0 THEN 100 ELSE NULL END, 1000, 20.0 "
                "FROM generate_series(1, ?) AS g",
                (n,),
            )

        page = client.get("/api/v1/security/llm-logs").json()
        assert page["total"] == n

        an = client.get(
            "/api/v1/security/llm-logs/analytics",
            params={"granularity": "day", "tz_offset_minutes": 0},
        ).json()
        assert an["degraded"] is False
        s = an["summary"]
        assert s["totalRequests"] == n  # 旧实现此处被截断为 ANALYTICS_SCAN_LIMIT
        assert s["errorRequests"] == err_n
        assert s["okRequests"] == n - err_n
        assert s["totalTokens"] == 120 * n
        assert s["inputTokens"] == 100 * n
        assert s["uncachedInputTokens"] == 50 * n
        assert s["outputTokens"] == 20 * n
        assert s["cacheReadTokens"] == 50 * n
        assert s["cacheWriteTokens"] == 5 * n
        assert s["cacheHitRate"] == 50.0
        assert s["avgDurationMs"] == 1000
        assert s["avgTtftMs"] == 100
        assert s["avgOutputTps"] == 20.0
        assert an["byModel"][0]["requests"] == n
        assert an["byModel"][0]["totalTokens"] == 120 * n
        assert an["bySource"][0]["requests"] == n
        assert an["byProject"][0]["key"] == "__platform__"
        assert an["byProject"][0]["requests"] == n
        assert an["byEndpoint"][0]["requests"] == n
        assert sum(b["requests"] for b in an["trend"]) == n
        assert sum(b["totalTokens"] for b in an["trend"]) == 120 * n
        assert "qwen4-max" in an["filterOptions"]["models"]

        # 带筛选时同样覆盖全窗口，且与列表 COUNT 一致
        err_page = client.get("/api/v1/security/llm-logs", params={"status": "error"}).json()
        assert err_page["total"] == err_n
        an_err = client.get("/api/v1/security/llm-logs/analytics", params={"status": "error"}).json()
        assert an_err["summary"]["totalRequests"] == err_n
        assert an_err["summary"]["errorRequests"] == err_n
        assert an_err["summary"]["okRequests"] == 0
        assert sum(b["requests"] for b in an_err["trend"]) == err_n


def test_llm_logs_analytics_tolerates_invalid_ts_rows(postgres_test_dsn: str) -> None:
    """WHTEST-795：ts 形如日期但日期非法（如 2026-12-32）的坏行不得让 SQL 趋势聚合整体报错。

    旧实现 _TS_CAST_SQL 只按正则校验形状就 ts::timestamptz，PG 抛 out of range 后整个
    _analytics_sql 失败并进入 30s 读退避：analytics degraded=true、summary 全 0，列表也 total=0。
    修复后坏行不进趋势桶但仍计入 KPI（与内存路径 _parse_iso_utc 跳过口径一致），且不触发降级。
    """
    rt = PlatformRuntime(database_url=postgres_test_dsn)
    app = create_app(rt)
    with AsgiTestClient(app) as client:
        assert client.post(
            "/api/v1/auth/login", json={"email": "admin@admin.com", "password": ADMIN_PWD}
        ).status_code == 200
        base_row = {
            "tenant_id": "t-1",
            "model_name": "qwen4-max",
            "input_tokens": 100,
            "output_tokens": 20,
            "total_tokens": 120,
            "duration_ms": 1000,
        }
        # 正常行取最近 3 个整点（必须落在 90 天留存期内，否则会被 record() 的过期清理删掉）
        base = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
        for back in (3, 2, 1):
            rt.core.llm_logs.record({**base_row, "ts": (base - timedelta(hours=back)).isoformat()})
        # 写入侧 _normalize_ts 解析失败会原样入库（其他调用方 / 手工 SQL / 备份恢复都可能带入这类行）
        rt.core.llm_logs.record({**base_row, "ts": "2026-12-32T00:00:00Z"})

        an = client.get(
            "/api/v1/security/llm-logs/analytics",
            params={"granularity": "hour", "tz_offset_minutes": 0},
        ).json()
        assert an["degraded"] is False
        s = an["summary"]
        assert s["totalRequests"] == 4
        assert s["okRequests"] == 4
        assert s["totalTokens"] == 480
        assert an["byModel"][0]["requests"] == 4
        # 坏行不进趋势桶，3 条正常行各成一小时桶
        assert [b["requests"] for b in an["trend"]] == [1, 1, 1]
        assert sum(b["totalTokens"] for b in an["trend"]) == 360

        # 列表不受连带影响（旧实现经读退避连带 degraded=true、total=0）
        page = client.get("/api/v1/security/llm-logs").json()
        assert page["degraded"] is False
        assert page["total"] == 4

        # 坏行仍在库中，再次访问也不得复发
        an2 = client.get("/api/v1/security/llm-logs/analytics").json()
        assert an2["degraded"] is False
        assert an2["summary"]["totalRequests"] == 4


def test_llm_logs_session_telemetry_memory_and_context_endpoint() -> None:
    """单会话遥测在内存模式与 /api/v1/chat/context 正确返回缓存命中、输出速度、首字延迟及历史回落。"""
    rt = PlatformRuntime()
    app = create_app(rt)
    with AsgiTestClient(app) as client:
        assert client.post(
            "/api/v1/auth/login", json={"email": "admin@admin.com", "password": ADMIN_PWD}
        ).status_code == 200
        sess = client.post("/api/v1/chat/sessions", json={"title": "遥测验证会话"}).json()
        sid = sess["id"]

        # 无调用记录时 telemetry 为 None
        ctx_empty = client.get("/api/v1/chat/context", params={"session_id": sid}).json()
        assert ctx_empty["telemetry"] is None

        # 写入两次调用：第一次冷启动，第二次命中缓存；第三次错误调用不覆盖 lastCall（优先最近 ok 调用）
        rt.core.llm_logs.record(
            {
                "tenant_id": "t-1",
                "ts": "2026-12-02T11:00:00+00:00",
                "model_name": "glm-5.3-flash",
                "session_id": sid,
                "status": "ok",
                "input_tokens": 10000,
                "output_tokens": 2000,
                "cache_read_tokens": 0,
                "cache_write_tokens": 1000,
                "ttft_ms": 1200,
                "duration_ms": 20000,
                "output_tps": 100.0,
            }
        )
        rt.core.llm_logs.record(
            {
                "tenant_id": "t-1",
                "ts": "2026-12-02T11:05:00+00:00",
                "model_name": "glm-5.3-flash",
                "session_id": sid,
                "status": "ok",
                "input_tokens": 15000,
                "output_tokens": 3000,
                "cache_read_tokens": 10000,
                "cache_write_tokens": 0,
                "ttft_ms": 800,
                "duration_ms": 37500,
                "output_tps": 80.0,
            }
        )
        rt.core.llm_logs.record(
            {
                "tenant_id": "t-1",
                "ts": "2026-12-02T11:06:00+00:00",
                "model_name": "glm-5.3-flash",
                "session_id": sid,
                "status": "error",
                "input_tokens": 0,
                "output_tokens": 0,
                "duration_ms": 500,
            }
        )

        ctx = client.get("/api/v1/chat/context", params={"session_id": sid}).json()
        tel = ctx["telemetry"]
        assert tel is not None
        assert tel["requests"] == 3
        assert tel["okRequests"] == 2
        assert tel["errorRequests"] == 1
        assert tel["inputTokens"] == 25000
        assert tel["cacheReadTokens"] == 10000
        assert tel["cacheWriteTokens"] == 1000
        assert tel["uncachedInputTokens"] == 15000
        assert tel["outputTokens"] == 5000
        assert tel["totalTokens"] == 30000
        assert tel["cacheHitRate"] == 40.0
        assert tel["avgTtftMs"] == 1000
        assert tel["avgOutputTps"] == 90.0
        assert tel["lastCall"]["outputTps"] == 80.0
        assert tel["lastCall"]["ttftMs"] == 800
        assert tel["lastCall"]["cacheHitRate"] == 66.7

        # 不可见 / 不存在会话不得返回其他会话的遥测
        ctx_missing = client.get(
            "/api/v1/chat/context", params={"session_id": "nonexistent-session-id"}
        ).json()
        assert ctx_missing["telemetry"] is None

        # 历史仅含 session.stats 的会话应回落返回真实 token / 缓存统计且不编造速度
        legacy = client.post("/api/v1/chat/sessions", json={"title": "历史统计会话"}).json()
        legacy_id = legacy["id"]
        raw_sess = rt.core.chat._find_session_in_memory(legacy_id, is_admin=True)
        raw_sess["stats"] = {
            "tokenTotal": 16000,
            "inputTokens": 12000,
            "outputTokens": 4000,
            "cacheReadTokens": 6000,
            "cacheWriteTokens": 0,
            "toolCalls": 2,
        }
        ctx_legacy = client.get("/api/v1/chat/context", params={"session_id": legacy_id}).json()
        lt = ctx_legacy["telemetry"]
        assert lt is not None
        assert lt["requests"] == 0
        assert lt["cacheHitRate"] == 50.0
        assert lt["cacheReadTokens"] == 6000
        assert lt["toolCalls"] == 2
        assert lt["avgOutputTps"] is None
        assert lt["lastCall"] is None


def test_llm_logs_session_telemetry_pg_path(postgres_test_dsn: str) -> None:
    """PG SQL 路径下的 get_session_telemetry 聚合口径与内存路径保持一致，且空会话不死锁。"""
    rt = PlatformRuntime(database_url=postgres_test_dsn)
    svc = rt.core.llm_logs
    assert svc.get_session_telemetry(tenant_id="t-1", session_id="empty-pg-sess") is None

    now = datetime.now(UTC)
    svc.record(
        {
            "tenant_id": "t-1",
            "ts": (now - timedelta(minutes=2)).isoformat(),
            "model_name": "glm-5.3-flash",
            "session_id": "pg-sess-1",
            "status": "ok",
            "input_tokens": 10000,
            "output_tokens": 2500,
            "cache_read_tokens": 5000,
            "cache_write_tokens": 500,
            "ttft_ms": 900,
            "duration_ms": 25000,
            "output_tps": 100.0,
        }
    )
    svc.record(
        {
            "tenant_id": "t-1",
            "ts": (now - timedelta(minutes=1)).isoformat(),
            "model_name": "glm-5.3-flash",
            "session_id": "pg-sess-1",
            "status": "ok",
            "input_tokens": 10000,
            "output_tokens": 1500,
            "cache_read_tokens": 8000,
            "cache_write_tokens": 0,
            "ttft_ms": 700,
            "duration_ms": 20000,
            "output_tps": 75.0,
        }
    )

    tel = svc.get_session_telemetry(tenant_id="t-1", session_id="pg-sess-1")
    assert tel is not None
    assert tel["requests"] == 2
    assert tel["inputTokens"] == 20000
    assert tel["cacheReadTokens"] == 13000
    assert tel["cacheWriteTokens"] == 500
    assert tel["cacheHitRate"] == 65.0
    assert tel["avgTtftMs"] == 800
    assert tel["avgOutputTps"] == 87.5
    assert tel["lastCall"]["outputTps"] == 75.0
    assert tel["lastCall"]["ttftMs"] == 700
    assert tel["lastCall"]["cacheHitRate"] == 80.0


# ----------------------------------------------------------------------
# WHTEST-1007 / 1008 / 1009：分段聚合防护链路（超时分类 / 行数封顶 / 坏 ts 边界兜底）
# ----------------------------------------------------------------------
def _insert_raw_ts_row(dsn: str, ts: str, row_id: str, tenant: str = "t-1") -> None:
    """直写一条任意 ts 的行（绕过 record 的归一与留存清理）：模拟手工 SQL / 备份恢复带入的坏 ts 行。"""
    with PostgresWireConnection(dsn) as conn:
        conn.execute(
            "INSERT INTO core_llm_request_logs ("
            "id, tenant_id, ts, model_name, model_id, provider, reasoning_level, endpoint, "
            "stream, source, actor, actor_name, project_id, project_name, session_id, reply_id, "
            "agent_name, status, finish_reason, error_message, "
            "input_tokens, uncached_input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, "
            "total_tokens, ttft_ms, duration_ms, output_tps) "
            "VALUES (?, ?, ?, 'raw-model', 'raw-model', 'openai_compat', '', '/v1/chat/completions', "
            "1, 'llm_chat', 'u-admin', '管理员', '', '', '', '', '', 'ok', '', '', "
            "100, 50, 20, 50, 5, 120, 80, 1000, 20.0)",
            (row_id, tenant, ts),
        )


def test_pg_driver_statement_timeout_cancel_is_typed_not_generic(postgres_test_dsn: str) -> None:
    """WHTEST-1007 根因回归（真实服务端取消）：statement_timeout 取消（SQLSTATE 57014）必须抛
    可区分的 PostgresQueryCanceledError，而非通用 RuntimeError——服务层据此把取消归入「仅 analytics
    退避、不断共享读」分支。旧实现 pg_driver 对任何 ErrorResponse 统一抛 RuntimeError，57014 被
    当成 PG 故障断连置共享读退避。这里用真实 pg_sleep 触发服务端取消（50ms ≪ socket 10s，取消先到）。
    """
    with PostgresWireConnection(postgres_test_dsn) as conn:
        conn.execute("SET statement_timeout = 50")
        with pytest.raises(PostgresQueryCanceledError) as ei:
            conn.execute("SELECT pg_sleep(0.3)")
        assert ei.value.sqlstate == "57014"
        assert isinstance(ei.value, RuntimeError)  # 仍是 RuntimeError 子类，兼容既有 except
        assert "57014" in str(ei.value)
    # 正反对照：真正的 SQL 错误（division_by_zero 22012，非 57014）仍抛通用 RuntimeError，不误判为取消
    with PostgresWireConnection(postgres_test_dsn) as conn:
        with pytest.raises(RuntimeError) as ei2:
            conn.execute("SELECT 1/0")
        assert not isinstance(ei2.value, PostgresQueryCanceledError)


def test_llm_logs_analytics_real_statement_timeout_cancel_keeps_list_healthy(
    postgres_test_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-1007 回归（真实服务端取消 · 端到端）：聚合被 statement_timeout 取消（57014，先于
    socket 超时到达）时只退避 analytics 自身，列表不被拖进 30s 共享读退避、不随统计归零。

    现用例只 mock TimeoutError，覆盖不到真实取消路径。这里把 statement_timeout 降到 1ms 并聚簇
    2000 行于首段，聚合必被服务端取消（socket 超时 4s 远大于 1ms，取消先触发 → PostgresQueryCanceledError）。
    """
    rt = PlatformRuntime(database_url=postgres_test_dsn)
    svc = rt.core.llm_logs
    _insert_llm_rows_over_days(postgres_test_dsn, 2000, secs_per_row=1)  # ~33 分钟，全落首段

    orig_timeout = llm_logs_mod._PG_STATEMENT_TIMEOUT_MS
    monkeypatch.setattr(llm_logs_mod, "_PG_STATEMENT_TIMEOUT_MS", 1)
    failed = svc.analytics(tenant_id="t-1", granularity="day")
    monkeypatch.setattr(llm_logs_mod, "_PG_STATEMENT_TIMEOUT_MS", orig_timeout)

    assert failed["degraded"] is True
    assert svc._read_retry_after == 0.0          # 共享读退避不得被置位（列表不归零）
    assert svc._analytics_backoff                # 仅触发窗口的 analytics 自身退避
    page = svc.query(tenant_id="t-1")
    assert page["degraded"] is False
    assert page["total"] == 2000
    # 退避清掉后恢复 PG 路径，统计与列表 COUNT 一致
    svc._analytics_backoff.clear()
    recovered = svc.analytics(tenant_id="t-1", granularity="day")
    assert recovered["degraded"] is False
    assert recovered["summary"]["totalRequests"] == 2000


def test_llm_logs_analytics_first_segment_row_capped_not_fixed_24h(
    postgres_test_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-1008 回归：首段不再固定 24 小时且无行数上限，密集窗口按行数探针收窄并分多段。

    旧实现首段按 _AGG_INIT_SEGMENT=24h 划分、无行数封顶，密集租户（80 万行/24h）首段即扫全段
    必超时。这里把目标行数缩到 50、聚簇 300 行于约 1 小时：首段候选超目标 → 探针收窄 → 分多段，
    每段先 COUNT 探针封顶，KPI 仍与列表 COUNT 完全一致（口径不重不漏）。
    """
    rt = PlatformRuntime(database_url=postgres_test_dsn)
    svc = rt.core.llm_logs
    _insert_llm_rows_over_days(postgres_test_dsn, 300, secs_per_row=12)  # 300×12s ≈ 1 小时
    monkeypatch.setattr(llm_logs_mod, "_AGG_TARGET_SEGMENT_ROWS", 50)

    calls = {"seg": 0, "probe": 0}
    real_exec = CoreLlmLogService._exec_locked

    def _counting(self: CoreLlmLogService, sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        if "GROUPING" in sql:
            calls["seg"] += 1
        if "COUNT(*)" in sql and "AS cnt" in sql:
            calls["probe"] += 1
        return real_exec(self, sql, params)

    monkeypatch.setattr(CoreLlmLogService, "_exec_locked", _counting)
    an = svc.analytics(tenant_id="t-1", granularity="hour", tz_offset_minutes=0)
    assert an["degraded"] is False
    assert calls["seg"] >= 3                    # 密集首段被按行数拆成多段，而非单条 24h 全扫
    assert calls["probe"] >= calls["seg"]       # 每段聚合前先做行数探针封顶
    assert an["summary"]["totalRequests"] == 300
    assert sum(b["requests"] for b in an["trend"]) == 300
    assert svc.query(tenant_id="t-1")["total"] == 300


def test_llm_logs_analytics_scale_cap_degrades_gracefully_not_unbounded_tail(
    postgres_test_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-1008 回归：分段触顶后不再跑必超时的不封顶尾段，转有界近似口径（degraded）。

    旧实现触顶 _AGG_MAX_SEGMENTS 后把剩余窗口并入一段不封顶段，密集大窗口必超时并（叠加 1007）
    把列表一起归零。修后触顶抛 _AnalyticsScaleLimit：本请求 degraded=True 转有界拉行，不置任何
    退避（非 PG 故障），列表与连接不受影响。
    """
    rt = PlatformRuntime(database_url=postgres_test_dsn)
    svc = rt.core.llm_logs
    _insert_llm_rows_over_days(postgres_test_dsn, 300, secs_per_row=12)
    monkeypatch.setattr(llm_logs_mod, "_AGG_TARGET_SEGMENT_ROWS", 50)
    monkeypatch.setattr(llm_logs_mod, "_AGG_MAX_SEGMENTS", 2)  # 强制触顶
    res = svc.analytics(tenant_id="t-1", granularity="hour", tz_offset_minutes=0)
    assert res["degraded"] is True             # 转有界近似口径
    assert svc._read_retry_after == 0.0        # 不置共享读退避
    assert not svc._analytics_backoff          # 也不置任何窗口退避（非 PG 故障）
    page = svc.query(tenant_id="t-1")
    assert page["degraded"] is False
    assert page["total"] == 300


def test_llm_logs_analytics_bad_ts_min_boundary_still_segments(
    postgres_test_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-1009 回归：坏格式 ts 行占据 MIN 探针边界时不再退回单条全窗口查询。

    旧实现 MIN/MAX 探针返回坏 ts（0000 年，文本排序最前）解析失败 → _analytics_walk_bounds 返回
    None → 退回单条全窗口聚合，大表上被 statement_timeout 取消、规模防护失效。修后改用可解析边界
    探针 / 留存期锚点强制分段；首段开放下界仍把坏行计入 KPI（口径不漏），坏行不进趋势桶。
    """
    rt = PlatformRuntime(database_url=postgres_test_dsn)
    svc = rt.core.llm_logs
    now = datetime.now(UTC)
    for back in (0, 3, 6, 9):
        _record_one(svc, (now - timedelta(days=back, minutes=5)).isoformat())
    _insert_raw_ts_row(postgres_test_dsn, "0000-01-01T00:00:00Z", "llm-bad-min")  # 占据 MIN 边界

    seg = {"n": 0}
    real_exec = CoreLlmLogService._exec_locked

    def _counting(self: CoreLlmLogService, sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        if "GROUPING" in sql:
            seg["n"] += 1
        return real_exec(self, sql, params)

    monkeypatch.setattr(CoreLlmLogService, "_exec_locked", _counting)
    an = svc.analytics(tenant_id="t-1", granularity="day", tz_offset_minutes=0)
    assert an["degraded"] is False
    assert seg["n"] >= 2                       # 确实分段，未退回单条全窗口查询
    assert an["summary"]["totalRequests"] == 5  # 坏行仍计入 KPI（首段开放下界）
    assert sum(b["requests"] for b in an["trend"]) == 4  # 坏行不进趋势桶
    page = svc.query(tenant_id="t-1")
    assert page["degraded"] is False
    assert page["total"] == 5


def test_llm_logs_analytics_bad_ts_max_boundary_still_segments(
    postgres_test_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-1009 回归：坏格式 ts 行占据 MAX 探针边界（文本排序最后）时同样强制分段、口径不漏。"""
    rt = PlatformRuntime(database_url=postgres_test_dsn)
    svc = rt.core.llm_logs
    now = datetime.now(UTC)
    for back in (0, 3, 6, 9):
        _record_one(svc, (now - timedelta(days=back, minutes=5)).isoformat())
    _insert_raw_ts_row(postgres_test_dsn, "~~~~-bad-ts", "llm-bad-max")  # 占据 MAX 边界

    seg = {"n": 0}
    real_exec = CoreLlmLogService._exec_locked

    def _counting(self: CoreLlmLogService, sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        if "GROUPING" in sql:
            seg["n"] += 1
        return real_exec(self, sql, params)

    monkeypatch.setattr(CoreLlmLogService, "_exec_locked", _counting)
    an = svc.analytics(tenant_id="t-1", granularity="day", tz_offset_minutes=0)
    assert an["degraded"] is False
    assert seg["n"] >= 2
    assert an["summary"]["totalRequests"] == 5  # 坏行经尾段开放上界计入 KPI
    assert sum(b["requests"] for b in an["trend"]) == 4
    assert svc.query(tenant_id="t-1")["total"] == 5


def test_llm_logs_analytics_bad_ts_boundary_start_only_window_segments(
    postgres_test_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-1009 回归：只传 start 不传 end 的半无界窗口，坏 MAX 行同样不使防护退回全窗口单查。"""
    rt = PlatformRuntime(database_url=postgres_test_dsn)
    svc = rt.core.llm_logs
    now = datetime.now(UTC)
    for back in (0, 3, 6, 9):
        _record_one(svc, (now - timedelta(days=back, minutes=5)).isoformat())
    _insert_raw_ts_row(postgres_test_dsn, "~~~~-bad-ts", "llm-bad-max-so")

    seg = {"n": 0}
    real_exec = CoreLlmLogService._exec_locked

    def _counting(self: CoreLlmLogService, sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        if "GROUPING" in sql:
            seg["n"] += 1
        return real_exec(self, sql, params)

    monkeypatch.setattr(CoreLlmLogService, "_exec_locked", _counting)
    start = (now - timedelta(days=12)).isoformat()
    an = svc.analytics(tenant_id="t-1", start=start, granularity="day", tz_offset_minutes=0)
    assert an["degraded"] is False
    assert seg["n"] >= 2
    assert an["summary"]["totalRequests"] == 5
    assert sum(b["requests"] for b in an["trend"]) == 4
    assert svc.query(tenant_id="t-1", start=start)["total"] == 5


def test_llm_logs_postgres_last_page_scans_from_oldest_end(postgres_test_dsn: str) -> None:
    """深翻页从最老端扫描：模型请求日志最后一页返回真实的最早记录且逐页拼接无缝（WHTEST-2581）。

    同操作日志（tests/test_operation_logs.py）：OFFSET 深翻页要逐行跳过 ≈ 全表行数，
    几十万行的大表上「切到最后一页」必然撞语句超时、整页降级。
    """
    rt = PlatformRuntime(database_url=postgres_test_dsn)
    svc = rt.core.llm_logs
    total = 45
    for index in range(total):
        svc.record(
            {
                "tenant_id": "t-llm-page",
                "ts": f"2026-01-01T00:{index // 60:02d}:{index % 60:02d}+00:00",
                "model_name": f"m-{index:02d}",
                "source": "llm_chat",
                "status": "ok",
                "input_tokens": 1000,
                "output_tokens": 100,
                "duration_ms": 2000,
            }
        )

    page_size = 20
    first = svc.query(tenant_id="t-llm-page", page=1, page_size=page_size)
    middle = svc.query(tenant_id="t-llm-page", page=2, page_size=page_size)
    last = svc.query(tenant_id="t-llm-page", page=3, page_size=page_size)
    beyond = svc.query(tenant_id="t-llm-page", page=4, page_size=page_size)
    assert first["degraded"] is False
    assert first["total"] == total and len(first["items"]) == page_size
    assert len(middle["items"]) == page_size
    assert len(last["items"]) == 5, "最后一页是尾部残页（45 = 20 + 20 + 5）"
    assert beyond["items"] == [] and beyond["total"] == total

    # 逐页拼接 = ts 的严格倒序（最新在前），无重复无缺口；最后一页正是最老的 5 条。
    walked = [item["ts"] for item in (*first["items"], *middle["items"], *last["items"])]
    assert walked == [f"2026-01-01T00:{i // 60:02d}:{i % 60:02d}+00:00" for i in reversed(range(total))]
    assert [item["ts"] for item in last["items"]] == [
        f"2026-01-01T00:{i // 60:02d}:{i % 60:02d}+00:00" for i in (4, 3, 2, 1, 0)
    ]

    # 非时间列排序同样从更便宜的一端扫描：model 正序最后一页是最大 5 个（正序呈现）。
    asc_tail = svc.query(
        tenant_id="t-llm-page", sort_by="model", sort_dir="asc", page=3, page_size=page_size
    )
    assert [item["modelName"] for item in asc_tail["items"]] == [
        "m-40",
        "m-41",
        "m-42",
        "m-43",
        "m-44",
    ]
    desc_tail = svc.query(
        tenant_id="t-llm-page", sort_by="model", sort_dir="desc", page=3, page_size=page_size
    )
    assert [item["modelName"] for item in desc_tail["items"]] == [
        "m-04",
        "m-03",
        "m-02",
        "m-01",
        "m-00",
    ]
