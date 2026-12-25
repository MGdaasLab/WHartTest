"""t-735 切片G · 模型请求统计缺陷回归（WHTEST-1013 / 1010 / 978 / 1014 口径核验）。

- WHTEST-1013：analytics 超时退避按归一化筛选窗口分键，宽窗口超时不连带其他用户的窄窗口；
  退避字典有界（过期清理 + 上限淘汰）。
- WHTEST-1010：PG 健康路径筛选项由全窗口聚合键集派生，只出现在较老行（超出有界拉行上限）
  中的模型 / 来源 / 项目 / 端点 / 推理强度仍完整可过滤，与 KPI / 分布同口径。
- WHTEST-978：team_chat / team_member 历史来源标签保留，CSV 导出（zh/en）不显示裸 key。
- WHTEST-1014：缺陷报告针对的每请求短连接版本（b66e0a7）未合入本基线；这里钉住现行口径——
  统计 / 列表 / 导出多次请求复用同一条持久 PG 连接，不按请求建连。
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import wharttest_services.llm_logs as llm_logs_mod
from wharttest_server.runtime import PlatformRuntime
from wharttest_services.llm_logs import CoreLlmLogService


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


# ----------------------------------------------------------------------
# WHTEST-1013：退避按筛选窗口分键
# ----------------------------------------------------------------------
def test_llm_logs_analytics_timeout_backoff_is_per_window(
    postgres_test_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """宽窗口聚合超时只退避触发窗口本身，窄窗口照常走 PG 精确聚合。

    旧实现退避是服务级单一时间戳：用户 A 的宽窗口超时后 30 秒内，用户 B 本可精确聚合的
    窄窗口也被打成 degraded 有界口径。修复后退避键 = 归一化筛选（租户 + 全部过滤参数）。
    """
    rt = PlatformRuntime(database_url=postgres_test_dsn)
    svc = rt.core.llm_logs
    now = datetime.now(UTC)
    for back in (0, 3, 6, 9):
        _record_one(svc, (now - timedelta(days=back, minutes=5)).isoformat())

    real_analytics_sql = CoreLlmLogService._analytics_sql
    calls = {"wide": 0, "narrow": 0}

    def _timeout_on_wide(
        self: CoreLlmLogService, flt: dict[str, Any], gran: str, tz: Any
    ) -> dict[str, Any]:
        if not flt["start"] and not flt["end"]:
            calls["wide"] += 1
            if calls["wide"] == 1:
                raise TimeoutError("simulated segment timeout on the wide window")
        else:
            calls["narrow"] += 1
        return real_analytics_sql(self, flt, gran, tz)

    monkeypatch.setattr(CoreLlmLogService, "_analytics_sql", _timeout_on_wide)

    # 宽窗口（不带时间过滤）超时 → 本请求降级，只给本窗口置退避
    wide1 = svc.analytics(tenant_id="t-1", granularity="day")
    assert wide1["degraded"] is True
    assert wide1["summary"]["totalRequests"] == 4  # 有界拉行仍尽力而为
    assert svc._read_retry_after == 0.0
    wide_key = llm_logs_mod._analytics_window_key(svc._clean_filters(tenant_id="t-1"))
    assert set(svc._analytics_backoff) == {wide_key}

    # 关键断言：另一用户的窄窗口（本可精确聚合）不被连带，仍走 PG 全窗口聚合
    narrow = svc.analytics(
        tenant_id="t-1",
        start=(now - timedelta(days=12)).isoformat(),
        end=(now + timedelta(hours=1)).isoformat(),
        granularity="day",
    )
    assert narrow["degraded"] is False
    assert narrow["summary"]["totalRequests"] == 4
    assert calls["narrow"] == 1
    assert set(svc._analytics_backoff) == {wide_key}  # 窄窗口不新增退避键

    # 退避期内同窗口不再重试 SQL；列表始终健康
    wide2 = svc.analytics(tenant_id="t-1", granularity="day")
    assert wide2["degraded"] is True
    assert calls["wide"] == 1
    page = svc.query(tenant_id="t-1")
    assert page["degraded"] is False and page["total"] == 4

    # 退避清掉后宽窗口恢复 PG 路径
    svc._analytics_backoff.clear()
    wide3 = svc.analytics(tenant_id="t-1", granularity="day")
    assert wide3["degraded"] is False
    assert wide3["summary"]["totalRequests"] == 4
    assert calls["wide"] == 2


def test_llm_logs_analytics_backoff_dict_stays_bounded() -> None:
    """退避字典按窗口分键后必须有界：过期键清理 + 上限淘汰最早到期者。"""
    svc = CoreLlmLogService()
    limit = llm_logs_mod._ANALYTICS_BACKOFF_MAX_WINDOWS
    with svc._lock:
        for i in range(limit + 50):
            flt = svc._clean_filters(tenant_id="t-1", keyword=f"win-{i}")
            svc._set_analytics_backoff_locked(flt)
        assert len(svc._analytics_backoff) <= limit
        # 最新置入的窗口必须还在（淘汰的是最早到期者）
        newest = svc._clean_filters(tenant_id="t-1", keyword=f"win-{limit + 49}")
        assert svc._analytics_backoff_active_locked(newest)
        # 过期键不再命中
        svc._analytics_backoff[llm_logs_mod._analytics_window_key(newest)] = time.monotonic() - 1
        assert not svc._analytics_backoff_active_locked(newest)
    svc.reset()
    assert not svc._analytics_backoff


# ----------------------------------------------------------------------
# WHTEST-1010：筛选项全窗口口径
# ----------------------------------------------------------------------
def test_llm_logs_filter_options_cover_rows_beyond_scan_limit(
    postgres_test_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """只出现在较老行中的筛选值仍完整出现在下拉且可过滤。

    旧实现筛选项按最近 ANALYTICS_SCAN_LIMIT 行去重：窗口行数超上限时，只存在于老行中的
    模型 / 来源 / 项目 / 端点 / 推理强度从下拉静默消失（KPI 里却仍在，口径分裂）。
    这里把有界上限缩到 50、造 300 行（最老一行带全套独有筛选值）：健康 PG 路径的
    filterOptions 必须含老行的全部值，且按老模型过滤仍能命中。
    """
    rt = PlatformRuntime(database_url=postgres_test_dsn)
    svc = rt.core.llm_logs
    monkeypatch.setattr(llm_logs_mod, "ANALYTICS_SCAN_LIMIT", 50)
    now = datetime.now(UTC)
    # 最老一行：20 天前，独有的模型 / 来源 / 项目 / 端点 / 推理强度
    svc.record(
        {
            "tenant_id": "t-1",
            "ts": (now - timedelta(days=20)).isoformat(),
            "model_name": "legacy-model",
            "model_id": "legacy-model",
            "source": "team_chat",
            "project_id": "p-legacy",
            "project_name": "历史项目",
            "endpoint": "/v1/legacy",
            "reasoning_level": "xhigh",
            "input_tokens": 100,
            "output_tokens": 20,
            "total_tokens": 120,
            "duration_ms": 1000,
        }
    )
    # 最近 299 行（约 5 小时内）：另一套筛选值，把老行挤出「最近 50 行」窗口
    for i in range(299):
        svc.record(
            {
                "tenant_id": "t-1",
                "ts": (now - timedelta(seconds=60 * (i + 1))).isoformat(),
                "model_name": "fresh-model",
                "model_id": "fresh-model",
                "source": "llm_chat",
                "project_id": "p-fresh",
                "project_name": "新项目",
                "endpoint": "/v1/chat/completions",
                "reasoning_level": "max",
                "input_tokens": 100,
                "output_tokens": 20,
                "total_tokens": 120,
                "duration_ms": 1000,
            }
        )

    an = svc.analytics(tenant_id="t-1", granularity="hour", tz_offset_minutes=0)
    assert an["degraded"] is False
    assert an["summary"]["totalRequests"] == 300
    opts = an["filterOptions"]
    assert "legacy-model" in opts["models"] and "fresh-model" in opts["models"]
    assert "team_chat" in opts["sources"]
    assert "xhigh" in opts["reasoningLevels"] and "max" in opts["reasoningLevels"]
    assert "/v1/legacy" in opts["endpoints"]
    assert {"id": "p-legacy", "name": "历史项目"} in opts["projects"]
    assert {"id": "p-fresh", "name": "新项目"} in opts["projects"]
    # 平台层选项由前端固定渲染，后端不得重复给出
    assert "__platform__" not in [p["id"] for p in opts["projects"]]
    # 下拉值必须真实可过滤（口径一致）
    assert svc.query(tenant_id="t-1", model="legacy-model")["total"] == 1
    assert svc.query(tenant_id="t-1", source="team_chat")["total"] == 1
    assert svc.query(tenant_id="t-1", project_id="p-legacy")["total"] == 1
    assert svc.query(tenant_id="t-1", reasoning_level="xhigh")["total"] == 1
    assert svc.query(tenant_id="t-1", endpoint="/v1/legacy")["total"] == 1


# ----------------------------------------------------------------------
# WHTEST-978：历史来源标签
# ----------------------------------------------------------------------
def test_llm_logs_team_source_history_labels_kept_in_csv() -> None:
    """升级前的智能团队日志导出仍显示历史标签而非裸 key（zh/en 对称）。

    旧实现 _SOURCE_LABELS 删除 team_chat / team_member 两条历史标签，CSV 回退显示原始串，
    与同文件「sop_step / sop_verifier 历史来源保留」的口径自相矛盾。
    """
    from wharttest_services.llm_logs import _SOURCE_LABELS

    assert _SOURCE_LABELS["zh"]["team_chat"] == "智能团队"
    assert _SOURCE_LABELS["zh"]["team_member"] == "团队成员"
    assert _SOURCE_LABELS["en"]["team_chat"] == "Agent Team"
    assert _SOURCE_LABELS["en"]["team_member"] == "Team Member"

    svc = CoreLlmLogService()
    for src in ("team_chat", "team_member"):
        svc.record(
            {
                "tenant_id": "t-1",
                "ts": "2026-12-01T10:29:00+00:00",
                "model_name": "qwen4-max",
                "source": src,
                "input_tokens": 100,
                "output_tokens": 20,
                "total_tokens": 120,
                "duration_ms": 1000,
            }
        )
    csv_zh = svc.export_csv(tenant_id="t-1", language="zh")
    assert "智能团队" in csv_zh and "团队成员" in csv_zh
    assert "team_chat" not in csv_zh and "team_member" not in csv_zh
    csv_en = svc.export_csv(tenant_id="t-1", language="en")
    assert "Agent Team" in csv_en and "Team Member" in csv_en
    assert "team_chat" not in csv_en and "team_member" not in csv_en
    # 统计分布的来源键仍是稳定英文 key（展示标签只在展示层映射）
    an = svc.analytics(tenant_id="t-1")
    assert {b["key"] for b in an["bySource"]} == {"team_chat", "team_member"}


# ----------------------------------------------------------------------
# WHTEST-1014 口径核验：读路径复用单条持久连接
# ----------------------------------------------------------------------
def test_llm_logs_read_paths_reuse_single_connection(
    postgres_test_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """统计 / 列表 / 导出多次请求只建立一条 PG 连接（钉住基线口径，防回归回每请求建连）。

    缺陷报告针对的 MR 版本（b66e0a7，未合入本基线）每请求经 _analytics_read_connection
    新建短连接、降级路径单请求串行开 2 条。本基线读路径复用同一条持久连接（每条查询单独
    持锁），这里用连接构造计数验证：健康路径连续多次 analytics（含不同窗口）+ query +
    export_csv 全程只构造 1 条连接。
    """
    created = {"n": 0}
    real_conn_cls = llm_logs_mod.PostgresWireConnection

    class CountingConnection(real_conn_cls):  # type: ignore[valid-type,misc]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            created["n"] += 1
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(llm_logs_mod, "PostgresWireConnection", CountingConnection)
    rt = PlatformRuntime(database_url=postgres_test_dsn)
    svc = rt.core.llm_logs
    now = datetime.now(UTC)
    for back in (0, 2):
        _record_one(svc, (now - timedelta(days=back, minutes=5)).isoformat())

    an1 = svc.analytics(tenant_id="t-1", granularity="day")
    an2 = svc.analytics(
        tenant_id="t-1",
        start=(now - timedelta(days=3)).isoformat(),
        granularity="hour",
    )
    page = svc.query(tenant_id="t-1")
    csv_text = svc.export_csv(tenant_id="t-1", language="zh")
    assert an1["degraded"] is False and an2["degraded"] is False
    assert page["total"] == 2 and csv_text
    assert created["n"] == 1  # 全程复用同一条连接，无每请求建连放大
    assert svc._conn is not None  # 请求结束后连接保持存活（每请求 finally 关闭的口径已不存在）
