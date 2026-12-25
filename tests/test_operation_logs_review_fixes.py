"""操作日志 review 修复的回归。

每个用例对应一次 review 里确认的缺陷，按根因归类：
1. 脱敏与隐私：凭据容器整体掩码、纯凭据端点只记体积、按值形态兜底、路径键只在子树生效；
2. 查询参数：bytes 必须在入口解码（否则 detail.query 全是 b'…'、refresh 留痕失效）；
3. 读写解耦：读路径的错误不能冻结写入，读写退避互相独立，超时不重试；
4. 模式判定看配置：启动期 PG 不可达按降级处理而不是静默内存化；
5. 缓冲与批量回补、毒行隔离、未认证事件合并；
6. 中间件：trace 共享、深层嵌套 JSON、500 / 公开端点崩溃留痕、批量读取留痕、参数校验；
7. 运行时与部署：统计失败不关持久化、停机必补写、编排透传环境变量。
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import struct
import threading
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from fastapi.responses import StreamingResponse
from httpx import ASGITransport, AsyncClient
from starlette.requests import ClientDisconnect
from wharttest_contracts import ServiceError, SsoProviderSaveRequest
from wharttest_server import create_app
from wharttest_server.app import _client_ip, _parse_ip, _trusted_networks
from wharttest_server.runtime import PlatformRuntime
from wharttest_services import compute_totp
from wharttest_services.oplogs import (
    MAX_PAGE,
    MAX_PAGE_SIZE,
    CoreOperationLogService,
    body_detail,
    encode_detail,
    query_params,
)

ADMIN_EMAIL = "admin@admin.com"
ADMIN_PWD = "123456"
_COLUMNS = (
    "id tenant_id actor actor_name module action path status status_code ip user_agent trace_id detail_json created_at"
).split()


def _client(app: Any, **transport: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app, **transport), base_url="http://test")


async def _login(client: AsyncClient, email: str = ADMIN_EMAIL, password: str = ADMIN_PWD) -> str:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text
    return str(resp.headers["x-trace-id"])


async def _rows(client: AsyncClient, **params: Any) -> list[dict[str, Any]]:
    query = {"page_size": 20, **params}
    return (await client.get("/api/v1/security/oplogs", params=query)).json()["items"]


class _MemoryConn:
    """记录执行过的语句、把插入的行存进内存的桩连接（不触网）。``fail`` 返回异常即模拟该语句失败。"""

    def __init__(self, store: list[dict[str, Any]], fail: Any = None) -> None:
        self.store = store
        self.fail = fail
        self.log: list[tuple[str, int]] = []

    def execute(self, sql: str, params: Any = ()) -> list[dict[str, Any]]:
        params = list(params)
        self.log.append((sql, len(params)))
        if self.fail is not None:
            error = self.fail(sql, params)
            if error is not None:
                raise error
        if sql.startswith("SET "):
            return []
        if sql.startswith("INSERT INTO core_operation_logs"):
            known = {row["id"] for row in self.store}
            for start in range(0, len(params), 14):
                row = dict(zip(_COLUMNS, params[start : start + 14], strict=True))
                if row["id"] not in known:
                    self.store.append(row)
            return []
        if "row_to_json(x) AS payload" in sql:
            limit, offset = params[-2], params[-1]
            ordered = sorted(self.store, key=lambda row: row["created_at"], reverse=True)
            page = ordered[offset : offset + limit]
            return [{"payload": json.dumps({**row, "total_rows": len(self.store)}, ensure_ascii=False)} for row in page]
        if sql.startswith("SELECT COUNT(*)"):
            return [{"cnt": len(self.store)}]
        return []

    def __enter__(self) -> _MemoryConn:
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    def close(self) -> None:
        pass


class _BigTableConn(_MemoryConn):
    """在桩上模拟"表已大到走估算"：pg_class 估算查询返回一个超过门槛的行数。"""

    def execute(self, sql: str, params: Any = ()) -> list[dict[str, Any]]:
        if "FROM pg_class" in sql:
            self.log.append((sql, len(params)))
            return [{"estimate": 10**7}]
        return super().execute(sql, params)


def _stub_connection(monkeypatch: pytest.MonkeyPatch, factory: Any) -> None:
    import wharttest_services.oplogs as oplogs_module

    monkeypatch.setattr(oplogs_module, "PostgresWireConnection", factory)


# ---------------------------------------------------------------------------
# 1. 脱敏与隐私
# ---------------------------------------------------------------------------
def _detail_of(path: str = "/api/v1/ai/mcp/external", **detail: Any) -> Any:
    row = CoreOperationLogService().record(action="probe", path=path, detail=detail)
    return json.loads(row["detail"])


def test_headers_container_is_masked_wholesale() -> None:
    """自定义请求头整体是凭据容器：保留头名，值一律掩码，不靠逐个头名去猜。"""
    detail = _detail_of(
        None,
        headers={"X-Api-Key": "KEY", "Authorization": "AUTH", "X-Signature": "SIG", "X-Auth": "XAUTH", "X-Custom": "CUSTOM"},
        name="jira-mcp",
    )
    assert detail["headers"] == {
        "X-Api-Key": "***",
        "Authorization": "***",
        "X-Signature": "***",
        "X-Auth": "***",
        "X-Custom": "***",
    }
    assert detail["name"] == "jira-mcp"


def test_oauth_and_opaque_payloads_never_store_values() -> None:
    detail = _detail_of(accessToken="ACCESS", refreshToken="REFRESH", licBase64="MIIB" * 40, expiresIn=3600)
    assert detail["accessToken"] == "***" and detail["refreshToken"] == "***" and detail["expiresIn"] == 3600
    assert detail["licBase64"] == "***"


def test_secret_shapes_are_masked_even_under_harmless_keys() -> None:
    """键名无害但值本身是密钥（Bearer / JWT / PEM）：按值形态兜底。"""
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    pem = "-----BEGIN PRIVATE KEY-----\nMC4CAQAwBQYDK2VwBCIEIK\n-----END PRIVATE KEY-----"
    detail = _detail_of(config=f"Authorization: Bearer {'abcDEF0123456789' * 3}", note=jwt, cert=pem, plain="ok")
    assert "abcDEF0123456789" not in detail["config"] and detail["config"].startswith("Authorization: Bearer ***")
    assert detail["note"] == "***" and detail["cert"] == "***"
    assert detail["plain"] == "ok"
    # 短 token（不足 16 位）与普通单词不受影响
    assert _detail_of(text="Bearer of the ring")["text"] == "Bearer of the ring"


def test_path_scoped_keys_only_apply_to_request_and_query() -> None:
    """/auth/mfa/ 路径下的 code 是验证码；error.code 是错误标识，不能被一起掩掉。"""
    path = "/api/v1/auth/mfa/verify"
    detail = _detail_of(path, request={"code": "123456"}, query={"code": "123456"}, error={"code": "invalid_mfa_code"})
    assert detail["request"] == {"code": "***"} and detail["query"] == {"code": "***"}
    assert detail["error"] == {"code": "invalid_mfa_code"}


def test_url_and_named_secrets_are_scrubbed() -> None:
    detail = _detail_of(
        None,
        url="https://alice:hunter2@mcp.example.com/sse?token=t0ken&sig=s1g&api_version=1",
        items=[{"name": "X-Api-Key", "value": "s"}, {"name": "X-Tenant", "value": "acme"}],
    )
    assert detail["url"] == "https://mcp.example.com/sse?token=%2A%2A%2A&sig=%2A%2A%2A&api_version=1"
    assert detail["items"][0]["value"] == "***" and detail["items"][1]["value"] == "acme"


def test_credential_only_endpoints_omit_the_whole_body() -> None:
    for suffix in ("/oauth/exchange", "/oauth/token"):
        assert body_detail(f"/api/v1/ai/mcp/external/srv-1{suffix}", {"code": "X"}, 42) == {"_omitted": True, "bytes": 42}
    assert body_detail("/api/v1/chat/sessions/s1/messages/stream", {"prompt": "hi"}, 7) == {"_omitted": True, "bytes": 7}
    assert body_detail("/api/v1/projects", {"name": "p"}, 3) == {"name": "p"}


def test_pathologically_deep_body_is_omitted_without_recursion() -> None:
    """超深嵌套请求体在入口收口即省略（只记体积），脱敏/序列化不得递归打穿栈；浅层敏感键照常掩码。"""

    def nest(depth: int, leaf: Any) -> Any:
        node: Any = leaf
        for _ in range(depth):
            node = [node]
        return node

    deep = nest(60, "TOP-SECRET-LEAF")
    omitted = body_detail("/api/v1/projects", deep, 123)
    assert omitted == {"_omitted": True, "bytes": 123}
    assert "TOP-SECRET-LEAF" not in json.dumps(omitted)

    # 深度封顶边界：超过 _MAX_CAPTURE_DEPTH(12) 才省略，未超的浅结构原样保留交给脱敏。
    assert body_detail("/api/v1/projects", nest(12, "ok"), 1) == nest(12, "ok")
    assert body_detail("/api/v1/projects", nest(13, "ok"), 1) == {"_omitted": True, "bytes": 1}

    # 浅层敏感键脱敏语义不降级：照常掩码；encode_detail 对超深结构返回合法 JSON 而非抛 RecursionError。
    shallow = {"password": "hunter2", "profile": {"name": "alice"}}
    assert body_detail("/api/v1/projects", shallow, 9) == shallow
    encoded = json.loads(encode_detail(shallow, path="/api/v1/projects"))
    assert encoded["password"] == "***" and encoded["profile"]["name"] == "alice"

    deep_encoded = encode_detail({"request": nest(5000, "x")}, path="/api/v1/projects")
    assert deep_encoded and isinstance(json.loads(deep_encoded), dict)


def test_wide_body_is_pruned_not_collapsed() -> None:
    """上百个键的请求体：裁剪 detail，但不能把 params / query / auth 一起丢掉。"""
    svc = CoreOperationLogService()
    row = svc.record(
        action="bulk.update",
        detail={
            **{f"field{i}": "v" * 30 for i in range(200)},
            "params": {"user_id": "u-1"},
            "query": {"force": "1"},
            "auth": "session",
        },
    )
    detail = json.loads(row["detail"])
    assert len(row["detail"]) <= 4000
    assert detail["params"] == {"user_id": "u-1"} and detail["query"] == {"force": "1"} and detail["auth"] == "session"
    assert detail["_truncated"] is True


def test_unprintable_values_are_scrubbed_before_json() -> None:
    """非基础类型走 str() 兜底时也必须清洗：否则孤立代理字符会让这一行永远无法入库。"""

    class Broken:
        def __str__(self) -> str:
            return "bad\ud800value\x00!"

    row = CoreOperationLogService().record(action="hostile", detail={"obj": Broken()})
    row["detail"].encode("utf-8")  # 不抛 UnicodeEncodeError
    assert "�" in row["detail"] and "bad" in row["detail"]


def test_invisible_characters_are_removed_but_zwj_is_kept() -> None:
    svc = CoreOperationLogService()
    row = svc.record(
        action="spoof",
        actor="u-admin‮@evil.com​",
        actor_name="family \U0001f468‍\U0001f469‍\U0001f467",
        path="/api/v1/users/1 x",
    )
    assert row["actor"] == "u-admin@evil.com"
    assert row["actorName"] == "family \U0001f468‍\U0001f469‍\U0001f467"
    assert " " not in row["path"] and row["path"] == "/api/v1/users/1 x"


# ---------------------------------------------------------------------------
# 2. 查询参数
# ---------------------------------------------------------------------------
def test_query_params_decode_bytes_into_text() -> None:
    parsed = query_params(b"lang=zh&kw=%E4%BD%A0%E5%A5%BD&page=2&tag=a&tag=b")
    assert parsed == {"lang": "zh", "kw": "你好", "page": "2", "tag": ["a", "b"]}
    assert query_params("lang=zh") == {"lang": "zh"}
    assert query_params(b"") == {} and query_params(b"broken=%ff") == {"broken": "�"}


def test_query_params_output_contains_no_bytes() -> None:
    for value in query_params(b"a=1&b=x&c=y&c=z").values():
        for item in value if isinstance(value, list) else [value]:
            assert isinstance(item, str)


# ---------------------------------------------------------------------------
# 5. 未认证事件合并（服务层）
# ---------------------------------------------------------------------------
def _anonymous(svc: CoreOperationLogService, ip: str = "203.0.113.9") -> dict[str, Any]:
    return svc.record(
        action="POST /api/v1/projects",
        status="failure",
        status_code=401,
        ip=ip,
        detail={"error": {"code": "unauthenticated"}},
        anonymous=True,
    )


def test_anonymous_events_are_coalesced_per_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """同一来源 IP 对同一动作的匿名事件，每分钟只保留前 30 条明细，其余合并成一条带次数的记录。"""
    import wharttest_services.oplogs as oplogs_module

    clock = [1000.0]
    monkeypatch.setattr(oplogs_module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    svc = CoreOperationLogService()
    results = [_anonymous(svc) for _ in range(35)]
    assert len(svc._buffer) == 30 and sum(1 for row in results if row.get("suppressed")) == 5
    # 其它来源 IP、已认证操作人的事件不受影响
    _anonymous(svc, ip="198.51.100.7")
    for _ in range(40):
        svc.record(action="POST /api/v1/projects", actor="u-admin", ip="203.0.113.9")
    assert len(svc._buffer) == 71
    # 窗口结束后的第一条事件先补上一条"合并 N 次"的记录
    clock[0] += 61.0
    _anonymous(svc)
    rows = svc._buffer
    assert len(rows) == 73
    summary = rows[-2]
    assert summary["ip"] == "203.0.113.9" and summary["action"] == "POST /api/v1/projects"
    assert json.loads(summary["detail"]) == {
        "repeated": 5,
        "windowSeconds": 60,
        "error": {"code": "unauthenticated"},
    }


def test_suppressed_events_are_summarised_on_close(monkeypatch: pytest.MonkeyPatch) -> None:
    import wharttest_services.oplogs as oplogs_module

    clock = [500.0]
    monkeypatch.setattr(oplogs_module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    svc = CoreOperationLogService()
    for _ in range(33):
        _anonymous(svc)
    assert len(svc._buffer) == 30
    svc.close()
    assert len(svc._buffer) == 31 and json.loads(svc._buffer[-1]["detail"])["repeated"] == 3


def test_buffer_limit_cannot_be_disabled() -> None:
    svc = CoreOperationLogService(buffer_limit=0)
    svc.record(action="a.1", actor="u")
    svc.record(action="a.2", actor="u")
    assert [row["action"] for row in svc._buffer] == ["a.2"]


# ---------------------------------------------------------------------------
# 留存
# ---------------------------------------------------------------------------
def test_retention_precedence_and_invalid_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WHARTTEST_OPLOG_RETENTION_DAYS", raising=False)
    svc = CoreOperationLogService()
    assert svc._current_retention_days() == 180
    svc.bind_retention_provider(lambda: 90)
    assert svc._current_retention_days() == 90, "设置页的留存天数生效"
    svc.bind_retention_provider(lambda: 0)
    assert svc._current_retention_days() == 180, "非正数回落默认值"
    svc.bind_retention_provider(lambda: "bad")  # type: ignore[return-value, arg-type]
    assert svc._current_retention_days() == 180
    # 环境变量显式设置时以部署配置为准
    monkeypatch.setenv("WHARTTEST_OPLOG_RETENTION_DAYS", "30")
    assert CoreOperationLogService()._current_retention_days() == 30
    monkeypatch.setenv("WHARTTEST_OPLOG_RETENTION_DAYS", "0")
    assert CoreOperationLogService()._current_retention_days() == 0
    # 负数不是"更短的保留期"而是配置错误：不能悄悄折成 0（那等于永久保留）
    monkeypatch.setenv("WHARTTEST_OPLOG_RETENTION_DAYS", "-30")
    assert CoreOperationLogService()._current_retention_days() == 180
    monkeypatch.setenv("WHARTTEST_OPLOG_RETENTION_DAYS", "soon")
    assert CoreOperationLogService()._current_retention_days() == 180
    assert CoreOperationLogService(retention_days=7)._current_retention_days() == 7

# ---------------------------------------------------------------------------
# 3 / 4. 读写解耦、故障分类、缓冲回补（服务层，桩连接）
# ---------------------------------------------------------------------------
def test_pg_configured_but_unreachable_is_degraded_then_recovers(monkeypatch: pytest.MonkeyPatch) -> None:
    """模式看配置不看健康：启动期 PG 不可达时按"已配置但不可用"处理，绝不静默变成内存模式。"""
    store: list[dict[str, Any]] = []
    holder = {"refused": True}

    def factory(dsn: str, timeout: float = 10.0) -> Any:
        if holder["refused"]:
            raise ConnectionRefusedError("connection refused (stub)")
        return _MemoryConn(store)

    _stub_connection(monkeypatch, factory)
    svc = CoreOperationLogService()
    manager = type("Manager", (), {"dsn": "postgresql://stub/db", "enabled": False, "memory_only": False})()
    svc.bind_persistence(manager)  # enabled=False：启动时连不上，但 PG 确实配置了
    assert svc.needs_io is True
    svc.record(action="boot.write", actor="u-admin")
    payload = svc.query()
    assert payload["degraded"] is True and payload["degradedReason"] == "postgresql_unavailable"
    assert payload["total"] == 1, "缓冲里的行仍然可见"
    assert svc.status() == {"backend": "postgresql", "buffered": 1, "degraded": True, "retentionDays": 180}
    with pytest.raises(ServiceError) as excinfo:
        svc.export_csv(actor="u-admin", record_self=False)
    assert excinfo.value.code == "oplog_backend_unavailable", "降级期间导出必须明确失败，而不是给出一份不完整的文件"

    # PG 恢复：不需要重启或重新绑定，退避窗口到期后的下一次写入自动补写。
    holder["refused"] = False
    svc._write_retry_after = svc._read_retry_after = 0.0
    svc.record(action="after.recover", actor="u-admin")
    assert [row["action"] for row in store] == ["boot.write", "after.recover"]
    assert svc._buffer == [] and svc.query()["degraded"] is False
    assert svc.status()["degraded"] is False

    # 显式内存模式不是降级
    memory = CoreOperationLogService()
    memory.bind_persistence(type("Manager", (), {"dsn": None, "enabled": False, "memory_only": True})())
    assert memory.needs_io is False and memory.status()["backend"] == "memory"


def test_read_errors_do_not_freeze_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    """读路径的任何错误只影响这一次读取：不进入写退避，随后的写入照常落库。"""
    store: list[dict[str, Any]] = []
    state: dict[str, Any] = {
        "error": RuntimeError("PostgreSQL query error: ERROR | 57014 | canceling statement due to statement timeout")
    }

    def fail(sql: str, params: list[Any]) -> Any:
        if "row_to_json" in sql and state["error"] is not None:
            raise state["error"]
        return None

    conn = _MemoryConn(store, fail=fail)
    _stub_connection(monkeypatch, lambda *a, **k: conn)
    svc = CoreOperationLogService()
    svc._dsn = "postgresql://stub/db"
    svc.record(action="w.1", actor="u-1")

    timed_out = svc.query(keyword="x")
    assert timed_out["degraded"] is True and timed_out["degradedReason"] == "query_timeout"
    assert timed_out["items"] == [], "超时的查询不能拿内存缓冲冒充结果"
    assert svc._write_retry_after == 0.0 and svc._read_retry_after == 0.0
    svc.record(action="w.2", actor="u-1")
    assert [row["action"] for row in store] == ["w.1", "w.2"]

    state["error"] = RuntimeError("PostgreSQL query error: ERROR | 42601 | syntax error in query")
    assert svc.query()["degradedReason"] == "query_failed"
    assert svc._write_retry_after == 0.0

    # 连接类错误：只有"读"退避，写入不受牵连
    state["error"] = ConnectionResetError("connection reset by peer")
    assert svc.query()["degradedReason"] == "postgresql_unavailable"
    assert svc._write_retry_after == 0.0 and svc._read_retry_after > 0.0
    assert svc.query()["degradedReason"] == "postgresql_unavailable", "退避窗口内不再发起连接"
    svc.record(action="w.3", actor="u-1")
    assert len(store) == 3 and svc._buffer == []


def test_landing_page_never_materializes_the_whole_table_for_a_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """列表查询不得携带 COUNT(*) OVER()：窗口总数要求 PG 先物化全部命中行，大表必撞语句超时
    （测试环境 2026-12-21 实测，列表页一天内多次整页降级）。无筛选走估算，有筛选才精确 COUNT。"""
    store: list[dict[str, Any]] = []
    conn = _BigTableConn(store)
    _stub_connection(monkeypatch, lambda *a, **k: conn)
    svc = CoreOperationLogService()
    svc._dsn = "postgresql://stub/db"
    for index in range(3):
        svc.record(action=f"q.{index}", module="platform", actor="u-1")

    landing = svc.query()
    assert landing["degraded"] is False and landing["items"]
    assert landing["total"] == 10**7, "无筛选的大表总数用规划器估算值"
    sqls = [sql for sql, _ in conn.log]
    assert not any("COUNT(*) OVER" in sql for sql in sqls), "页查询不得携带窗口总数"
    assert any("FROM pg_class" in sql for sql in sqls), "估算来自 pg_class 目录查询"
    assert not any(sql.startswith("SELECT COUNT(*)") for sql in sqls), "估算达到门槛时不再全表精确计数"

    before_filtered = len(conn.log)
    filtered = svc.query(module="platform")
    assert filtered["total"] == 3 and len(filtered["items"]) == 3, "有筛选仍精确计数"
    new_sqls = [sql for sql, _ in conn.log[before_filtered:]]
    assert not any("FROM pg_class" in sql for sql in new_sqls), "有筛选不得发起估算查询"
    assert any(sql.startswith("SELECT COUNT(*)") for sql in new_sqls)


def test_unanalyzed_or_small_tables_still_report_exact_totals(monkeypatch: pytest.MonkeyPatch) -> None:
    """估算还没统计过（reltuples=-1，桩上表现为 pg_class 查询无行）或低于门槛时，回退精确 COUNT。"""
    store: list[dict[str, Any]] = []
    conn = _MemoryConn(store)
    _stub_connection(monkeypatch, lambda *a, **k: conn)
    svc = CoreOperationLogService()
    svc._dsn = "postgresql://stub/db"
    svc.record(action="q.small", module="platform", actor="u-1")
    payload = svc.query()
    assert payload["total"] == 1 and payload["items"], "估算不可用时必须回退精确计数"
    sqls = [sql for sql, _ in conn.log]
    assert any(sql.startswith("SELECT COUNT(*)") for sql in sqls)
    assert not any("COUNT(*) OVER" in sql for sql in sqls)


def test_connection_asks_postgres_to_cancel_slow_statements(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _MemoryConn([])
    _stub_connection(monkeypatch, lambda *a, **k: conn)
    svc = CoreOperationLogService()
    svc._dsn = "postgresql://stub/db"
    svc.record(action="s.1", actor="u")
    assert conn.log[0][0] == "SET statement_timeout = 2000"


def test_timeout_is_not_retried_but_other_connection_errors_are(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = {"insert": 0, "mode": "timeout"}

    def fail(sql: str, params: list[Any]) -> Any:
        if sql.startswith("INSERT"):
            attempts["insert"] += 1
            if attempts["mode"] == "timeout":
                raise TimeoutError("timed out")
            raise ConnectionResetError("reset by peer")
        return None

    conn = _MemoryConn([], fail=fail)
    _stub_connection(monkeypatch, lambda *a, **k: conn)
    svc = CoreOperationLogService()
    svc._dsn = "postgresql://stub/db"

    svc.record(action="t.1", actor="u")
    assert attempts["insert"] == 1, "超时本身已经等满一个周期，再试只会把耗时翻倍"
    assert len(svc._buffer) == 1 and svc._write_retry_after > 0.0

    svc._write_retry_after = svc._read_retry_after = 0.0
    attempts["mode"] = "reset"
    svc.record(action="t.2", actor="u")
    assert attempts["insert"] == 3, "其它连接类故障换一条连接重试一次"
    assert len(svc._buffer) == 2


def test_buffered_rows_drain_in_batched_statements(monkeypatch: pytest.MonkeyPatch) -> None:
    store: list[dict[str, Any]] = []
    conn = _MemoryConn(store)
    _stub_connection(monkeypatch, lambda *a, **k: conn)
    svc = CoreOperationLogService()
    svc._dsn = "postgresql://stub/db"
    svc._write_retry_after = 1e18  # 模拟仍在退避窗口内：行只进缓冲
    for index in range(250):
        svc.record(action=f"b.{index}", actor="u")
    assert len(svc._buffer) == 250 and store == []

    conn.log.clear()
    svc._write_retry_after = 0.0
    svc.record(action="last", actor="u")
    inserts = [count for sql, count in conn.log if sql.startswith("INSERT INTO core_operation_logs")]
    assert inserts == [1400, 1400, 700, 14], "250 行缓冲按 100 行一批补写（每行 14 列），再写当前行"
    assert len(store) == 251 and svc._buffer == []


def test_poison_buffered_row_is_dropped_and_drain_continues(monkeypatch: pytest.MonkeyPatch) -> None:
    store: list[dict[str, Any]] = []

    def fail(sql: str, params: list[Any]) -> Any:
        if sql.startswith("INSERT") and "poison-actor" in params:
            raise RuntimeError("PostgreSQL query error: ERROR | 22001 | value too long for type text")
        return None

    conn = _MemoryConn(store, fail=fail)
    _stub_connection(monkeypatch, lambda *a, **k: conn)
    svc = CoreOperationLogService()
    svc._dsn = "postgresql://stub/db"
    svc._write_retry_after = 1e18
    svc.record(action="poison", actor="poison-actor")
    svc.record(action="good", actor="u-ok")
    svc._write_retry_after = 0.0
    svc.record(action="new", actor="u-ok")
    assert [row["action"] for row in store] == ["good", "new"], "毒行被丢弃，它后面的行不能被卡住"
    assert svc._buffer == [] and svc._write_retry_after == 0.0


def test_systemic_row_rejections_back_off_and_keep_the_buffer(monkeypatch: pytest.MonkeyPatch) -> None:
    store: list[dict[str, Any]] = []

    def fail(sql: str, params: list[Any]) -> Any:
        if sql.startswith("INSERT") and "poison" in params:
            raise RuntimeError("PostgreSQL query error: ERROR | 22001 | value too long for type text")
        return None

    conn = _MemoryConn(store, fail=fail)
    _stub_connection(monkeypatch, lambda *a, **k: conn)
    svc = CoreOperationLogService()
    svc._dsn = "postgresql://stub/db"
    svc._write_retry_after = 1e18
    for index in range(6):
        svc.record(action=f"p.{index}", actor="poison")
    svc.record(action="keep.me", actor="u-ok")
    svc._write_retry_after = 0.0
    svc.record(action="new", actor="u-ok")

    assert svc._write_retry_after > 0.0, "连续多行被拒绝 → 表结构类问题，按系统性故障退避"
    assert store == [] and [row["action"] for row in svc._buffer] == [*(f"p.{i}" for i in range(6)), "keep.me", "new"]


def test_failure_classification_separates_data_from_connection_health() -> None:
    is_infra = CoreOperationLogService._is_infra_error
    for infra in (
        ConnectionResetError("reset"),
        TimeoutError("timed out"),
        EOFError(),
        struct.error("short read"),
        RuntimeError("PostgreSQL startup error: FATAL | 3D000 | database does not exist"),
        RuntimeError("PostgreSQL query error: ERROR | 57P01 | terminating connection due to administrator command"),
    ):
        assert is_infra(infra), infra
    for data_level in (
        UnicodeEncodeError("utf-8", "\ud800", 0, 1, "surrogates not allowed"),
        ValueError("SQL placeholder count (1) != params (2)"),
        RuntimeError("PostgreSQL query error: ERROR | 22001 | value too long for type text"),
        RuntimeError("PostgreSQL query error: ERROR | 42P01 | relation does not exist"),
        RuntimeError("PostgreSQL query error: ERROR | 57014 | canceling statement due to statement timeout"),
    ):
        assert not is_infra(data_level), data_level


def test_recovery_is_logged_and_overflow_is_counted(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    store: list[dict[str, Any]] = []
    holder = {"refused": True}

    def factory(dsn: str, timeout: float = 10.0) -> Any:
        if holder["refused"]:
            raise ConnectionRefusedError("connection refused (stub)")
        return _MemoryConn(store)

    _stub_connection(monkeypatch, factory)
    caplog.set_level(logging.INFO, logger="wharttest.oplogs")
    svc = CoreOperationLogService(buffer_limit=3)
    svc._dsn = "postgresql://stub/db"
    for index in range(6):
        svc.record(action=f"outage.{index}", actor="u")
    assert "缓冲已满" in caplog.text and len(svc._buffer) == 3
    assert "已恢复" not in caplog.text

    holder["refused"] = False
    svc._write_retry_after = svc._read_retry_after = 0.0
    svc.record(action="recovered", actor="u")
    assert "操作日志后端已恢复" in caplog.text and "丢弃 3 行" in caplog.text
    assert len(store) == 4


# ---------------------------------------------------------------------------
# 导出
# ---------------------------------------------------------------------------
def test_export_total_only_excludes_the_self_row_when_it_was_there(monkeypatch: pytest.MonkeyPatch) -> None:
    import wharttest_services.oplogs as oplogs_module

    svc = CoreOperationLogService()
    svc.record(action="user.invite", module="identity", actor="u-1")
    svc.record(action="user.delete", module="identity", actor="u-1")
    text = svc.export_csv(actor="u-admin", filters={"module": "identity"})
    rows = list(csv.reader(io.StringIO(text.lstrip("﻿"))))
    assert len(rows) == 3, "自身留痕行不命中筛选，不该让总数少 1"
    assert not any("已截断" in cell for row in rows for cell in row)

    monkeypatch.setattr(oplogs_module, "EXPORT_ROW_LIMIT", 1)
    text = svc.export_csv(actor="u-admin", filters={"module": "identity"})
    assert "已截断：共 2 条，仅导出最新的 1 条" in text


def test_export_time_follows_the_viewer_timezone() -> None:
    svc = CoreOperationLogService()
    row = svc.record(action="tz.check", actor="u-1")
    local = datetime.fromisoformat(row["ts"]).astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S %z")

    def time_cell(text: str) -> str:
        return list(csv.reader(io.StringIO(text.lstrip("﻿"))))[1][1]

    assert time_cell(svc.export_csv(actor="u-admin", record_self=False)) == row["ts"], "不给时区保持 UTC ISO 原文"
    assert time_cell(svc.export_csv(actor="u-admin", record_self=False, tz_offset_minutes=480)) == local
    assert time_cell(svc.export_csv(actor="u-admin", record_self=False, tz_offset_minutes=0)).endswith("+0000")


def test_export_refuses_when_the_query_itself_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    store: list[dict[str, Any]] = []

    def fail(sql: str, params: list[Any]) -> Any:
        if "row_to_json" in sql:
            raise RuntimeError("PostgreSQL query error: ERROR | 57014 | canceling statement due to statement timeout")
        return None

    conn = _MemoryConn(store, fail=fail)
    _stub_connection(monkeypatch, lambda *a, **k: conn)
    svc = CoreOperationLogService()
    svc._dsn = "postgresql://stub/db"
    svc.record(action="w.1", actor="u")
    with pytest.raises(ServiceError) as excinfo:
        svc.export_csv(actor="u-admin", record_self=False)
    assert excinfo.value.code == "oplog_query_failed"
    assert svc._write_retry_after == 0.0


# ---------------------------------------------------------------------------
# 6. 中间件与路由
# ---------------------------------------------------------------------------
async def test_side_effect_gets_are_logged_and_query_detail_is_text() -> None:
    app = create_app(require_auth=False)
    async with _client(app) as client:
        assert (await client.get("/api/v1/ai/mcp/external/srv-1/tools?refresh=true")).status_code == 404
        assert (await client.get("/api/v1/ai/mcp/external/srv-1/tools?refresh=on")).status_code == 404
        assert (await client.get("/api/v1/ai/mcp/external/srv-1/tools")).status_code == 404
        rows = await _rows(client)
        logged = [row for row in rows if row["path"].endswith("/tools")]
        assert len(logged) == 2, "refresh=true / on 必须留痕；不带 refresh 的读取不留痕"
        assert logged[0]["action"] == "GET /api/v1/ai/mcp/external/{server_id}/tools"
        assert json.loads(logged[0]["detail"])["query"] == {"refresh": "on"}

        assert (await client.get("/api/v1/security/oplogs/export", params={"lang": "zh", "module": "auth"})).status_code == 200
        export_row = next(row for row in await _rows(client) if row["action"] == "GET /api/v1/security/oplogs/export")
        assert json.loads(export_row["detail"])["query"] == {"lang": "zh", "module": "auth"}, "查询参数不能是 b'…' 字面量"


async def test_bulk_list_reads_are_logged_but_paging_is_not() -> None:
    app = create_app(require_auth=False)
    async with _client(app) as client:
        assert (await client.get("/api/v1/security/oplogs")).status_code == 200
        assert (await client.get("/api/v1/security/oplogs", params={"page_size": 50, "module": "auth"})).status_code == 200
        reads = [row for row in await _rows(client) if row["action"] == "GET /api/v1/security/oplogs"]
        assert len(reads) == 1, "页面按 20 条翻页不留痕；超过页面页宽的批量读取必须留痕"
        assert json.loads(reads[0]["detail"])["query"] == {"page_size": "50", "module": "auth"}


async def test_list_route_validates_ranges_before_querying() -> None:
    app = create_app(require_auth=False)
    async with _client(app) as client:
        for bad in (
            {"page": 0},
            {"page": MAX_PAGE + 1},
            {"page": 100000000000000000000},
            {"page_size": 0},
            {"page_size": MAX_PAGE_SIZE + 1},
            {"keyword": "x" * 201},
            {"start": "x" * 65},
        ):
            assert (await client.get("/api/v1/security/oplogs", params=bad)).status_code == 422, bad
        ok = await client.get("/api/v1/security/oplogs", params={"page": MAX_PAGE, "page_size": MAX_PAGE_SIZE})
        assert ok.status_code == 200 and ok.json()["degraded"] is False
        assert (await client.get("/api/v1/security/oplogs", params={"keyword": "x" * 200})).status_code == 200
        assert (await client.get("/api/v1/security/oplogs/export", params={"tz_offset_minutes": 841})).status_code == 422
        assert (await client.get("/api/v1/security/oplogs/export", params={"tz_offset_minutes": 480})).status_code == 200


async def test_route_level_records_share_the_response_trace() -> None:
    rt = PlatformRuntime()
    app = create_app(rt, require_auth=True)
    async with _client(app) as client, _client(app) as anon:
        trace = await _login(client)
        rows = await _rows(client, action="auth.login")
        assert rows[0]["traceId"] == trace
        login_events = [event for event in rt.core.audit.list_events() if event.action == "auth.login"]
        assert login_events and login_events[-1].trace_id == trace, "审计、操作日志、响应头是同一个 trace"

        denied = await anon.post("/api/v1/projects", json={"name": "X", "key": "x"})
        assert denied.status_code == 401
        row = next(item for item in await _rows(client) if item["action"] == "POST /api/v1/projects")
        assert row["actor"] == "anonymous" and row["traceId"] == denied.headers["x-trace-id"]

        # 登出后这个会话就读不了列表了：换一个管理员会话来核对登出那一行。
        async with _client(app) as observer:
            await _login(observer)
            logout = await client.post("/api/v1/auth/logout")
            row = next(item for item in await _rows(observer) if item["action"] == "auth.logout")
            assert row["traceId"] == logout.headers["x-trace-id"] and row["actor"] == "u-admin"


async def test_deeply_nested_json_failure_is_still_logged() -> None:
    app = create_app(require_auth=False)
    async with _client(app) as client:
        body = ("[" * 5000 + "]" * 5000).encode()
        resp = await client.post("/api/v1/projects", content=body, headers={"content-type": "application/json"})
        assert resp.status_code == 422, resp.text  # 深嵌套体可解析但不符 schema → 422；安全处理器封顶 input，不再递归成 500
        row = next(item for item in await _rows(client) if item["action"] == "POST /api/v1/projects")
        assert row["status"] == "failure"
        assert json.loads(row["detail"])["request"]["_omitted"] is True


async def test_validation_error_handler_keeps_422_and_caps_deep_input() -> None:
    """安全 RequestValidationError 处理器：浅 input 原样回显、超深 input 封顶，422 与错误信息不丢。"""
    app = create_app(require_auth=False)
    async with _client(app) as client:
        shallow = await client.post("/api/v1/projects", json=["not", "an", "object"])
        assert shallow.status_code == 422, shallow.text
        errs = shallow.json()["detail"]
        assert errs and {"type", "loc", "msg"} <= set(errs[0])
        assert isinstance(errs[0]["input"], list)  # 浅 input 照常回显结构

        deep = await client.post(
            "/api/v1/projects",
            content=("[" * 5000 + "]" * 5000).encode(),
            headers={"content-type": "application/json"},
        )
        assert deep.status_code == 422, deep.text  # 不再因 jsonable_encoder 递归变成 500
        deep_errs = deep.json()["detail"]
        assert deep_errs and {"type", "loc", "msg"} <= set(deep_errs[0])
        assert isinstance(deep_errs[0]["input"], str)  # 超深 input 封顶为占位串


async def test_unhandled_exceptions_are_logged_and_traceable(monkeypatch: pytest.MonkeyPatch) -> None:
    rt = PlatformRuntime()
    app = create_app(rt, require_auth=False)

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("secret internal detail")

    async with _client(app, raise_app_exceptions=False) as client:
        monkeypatch.setattr(rt.core.identity, "forgot_password", boom)
        resp = await client.post("/api/v1/auth/forgot-password", json={"email": ADMIN_EMAIL})
        assert resp.status_code == 500
        assert resp.json()["code"] == "internal_error" and "secret internal" not in resp.text
        trace = resp.headers["x-trace-id"]

        monkeypatch.setattr(rt.core.oplogs, "export_csv", boom)
        export = await client.get("/api/v1/security/oplogs/export")
        assert export.status_code == 500

        rows = await _rows(client)
        forgot = next(row for row in rows if row["action"] == "POST /api/v1/auth/forgot-password")
        crashed_export = next(row for row in rows if row["action"] == "GET /api/v1/security/oplogs/export")
        # 公开端点崩溃同样留痕（匿名），并带上异常类型；trace 与 500 响应头一致。
        assert forgot["actor"] == "anonymous" and forgot["status"] == "failure" and forgot["statusCode"] == 500
        assert json.loads(forgot["detail"])["error"] == {"type": "RuntimeError"}
        assert forgot["traceId"] == trace
        assert crashed_export["status"] == "failure"
        assert crashed_export["traceId"] == export.headers["x-trace-id"]


async def test_credential_only_endpoints_store_no_body_values() -> None:
    app = create_app(require_auth=False)
    async with _client(app) as client:
        code = "http://127.0.0.1:8765/cb?code=OAUTH-AUTH-CODE-PLAINTEXT&state=OAUTH-STATE-PLAINTEXT"
        resp = await client.post(
            "/api/v1/ai/mcp/external/srv-1/oauth/exchange",
            json={"code": code, "redirectUri": "http://127.0.0.1:8765/cb"},
        )
        assert resp.status_code == 404
        resp = await client.post(
            "/api/v1/ai/mcp/external/srv-1/oauth/token",
            json={"accessToken": "ACCESS-TOKEN-PLAINTEXT", "refreshToken": "REFRESH-PLAINTEXT", "expiresIn": 3600},
        )
        assert resp.status_code == 404
        rows = await _rows(client)
        for suffix in ("oauth/exchange", "oauth/token"):
            row = next(item for item in rows if item["action"].endswith(suffix))
            assert json.loads(row["detail"])["request"]["_omitted"] is True
            assert "PLAINTEXT" not in row["detail"]


async def test_oauth_callback_is_logged_without_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    rt = PlatformRuntime()
    app = create_app(rt, require_auth=True)
    async with _client(app) as client:
        monkeypatch.setattr(
            rt.core.ai_gateway,
            "complete_oauth_callback",
            lambda **kwargs: {"serverId": "srv-1", "name": "Jira MCP", "initiatedBy": "u-admin", "oauth": {}},
        )
        ok = await client.get("/api/v1/ai/mcp/oauth/callback", params={"code": "SECRET-CODE", "state": "SECRET-STATE"})
        assert ok.status_code == 200

        def rejected(**kwargs: Any) -> Any:
            raise ServiceError("mcp_oauth_invalid_state", "state 无效", http_status=400)

        monkeypatch.setattr(rt.core.ai_gateway, "complete_oauth_callback", rejected)
        failed = await client.get("/api/v1/ai/mcp/oauth/callback", params={"state": "bad", "error": "access_denied"})
        assert failed.status_code == 400

        await _login(client)
        callbacks = [row for row in await _rows(client) if row["action"] == "mcp.oauth_callback"]
        assert [(row["status"], row["statusCode"]) for row in callbacks] == [("failure", 400), ("success", 200)]
        assert json.loads(callbacks[0]["detail"]) == {
            "error": {"code": "mcp_oauth_invalid_state"},
            "authError": "access_denied",
        }
        assert json.loads(callbacks[1]["detail"]) == {"serverId": "srv-1", "name": "Jira MCP"}
        assert callbacks[1]["actor"] == "u-admin" and callbacks[0]["actor"] == "anonymous"
        assert all("SECRET" not in row["detail"] for row in callbacks)
        assert all(row["traceId"] for row in callbacks)


async def test_chat_bodies_are_omitted_but_approval_decisions_are_kept() -> None:
    app = create_app(require_auth=False)
    async with _client(app, raise_app_exceptions=False) as client:
        await client.post("/api/v1/chat/quick", json={"prompt": "SECRET-PROMPT-TEXT", "message": "SECRET-PROMPT-TEXT"})
        row = next(item for item in await _rows(client) if item["path"] == "/api/v1/chat/quick")
        assert json.loads(row["detail"])["request"]["_omitted"] is True
        assert "SECRET-PROMPT-TEXT" not in row["detail"]

        await client.post(
            "/api/v1/chat/sessions/s1/approvals/r1", json={"decision": "allow", "reason": "looks safe"}
        )
        row = next(item for item in await _rows(client) if item["path"] == "/api/v1/chat/sessions/s1/approvals/r1")
        detail = json.loads(row["detail"])
        assert detail["request"] == {"_omitted": True, "bytes": detail["request"]["bytes"]}
        assert detail["changes"] == {"decision": "allow", "reason": "looks safe"}


async def test_mfa_code_in_query_string_is_masked() -> None:
    app = create_app(require_auth=False)
    async with _client(app) as client:
        resp = await client.post("/api/v1/auth/mfa/verify?code=123456", json={})
        assert resp.status_code == 422
        row = next(item for item in await _rows(client) if item["path"] == "/api/v1/auth/mfa/verify")
        detail = json.loads(row["detail"])
        assert detail["query"] == {"code": "***"} and "errors" in detail
        assert row["actor"] == "anonymous"


async def test_anonymous_write_flood_is_bounded_at_http_level() -> None:
    app = create_app(require_auth=True)
    async with _client(app) as anon, _client(app) as admin:
        for _ in range(35):
            assert (await anon.post("/api/v1/projects", json={"name": "X", "key": "x"})).status_code == 401
        await _login(admin)
        data = (await admin.get("/api/v1/security/oplogs", params={"page_size": 200, "status": "failure"})).json()
        hits = [row for row in data["items"] if row["action"] == "POST /api/v1/projects"]
        assert len(hits) == 30, "同一来源的匿名写请求每分钟只保留 30 条明细"


async def test_explicit_records_cover_the_success_branches() -> None:
    rt = PlatformRuntime()
    app = create_app(rt, require_auth=True)
    async with _client(app) as client:
        login_trace = await _login(client)

        setup = await client.post("/api/v1/auth/mfa/setup")
        assert setup.status_code == 200, setup.text
        verified = await client.post(
            "/api/v1/auth/mfa/verify", json={"userId": "u-admin", "code": compute_totp(setup.json()["secret"])}
        )
        assert verified.status_code == 200, verified.text

        created = await client.post("/api/v1/api-keys", json={"name": "review-key", "scopes": ["project.write"]})
        assert created.status_code == 200, created.text
        async with _client(app) as key_client:
            key_ok = await key_client.post(
                "/api/v1/api-keys/verify", headers={"Authorization": f"Bearer {created.json()['rawToken']}"}
            )
            key_bad = await key_client.post("/api/v1/api-keys/verify")
        assert key_ok.status_code == 200 and key_bad.status_code == 401

        rt.host = SimpleNamespace(entries=[SimpleNamespace(id="wharttest.integration.sso", state="active")])
        rt.core.identity.save_sso_provider(SsoProviderSaveRequest(id="oidc-corp", name="Corp OIDC"))
        # 这个账号刚开了 MFA：登录不再强制第二步（用户裁决）——SSO 不带码也直接建会话，
        # 成功记录照常落真实用户。
        sso = await client.post("/api/v1/auth/sso/oidc-corp/login")
        assert (sso.status_code, sso.json()["session"]["userId"]) == (200, "u-admin"), sso.text

        rows = await _rows(client, page_size=50)
        by_key = {(row["action"], row["status"]): row for row in rows}
        assert by_key[("auth.mfa_verify", "success")]["actor"] == "u-admin"
        assert by_key[("apikey.verify", "success")]["actor"] == "u-admin"
        assert by_key[("apikey.verify", "failure")]["actor"] == "anonymous"
        sso_ok = [row for row in rows if row["action"] == "auth.sso_login" and row["status"] == "success"]
        assert {row["actor"] for row in sso_ok} == {"u-admin"}
        assert by_key[("auth.login", "success")]["traceId"] == login_trace
        assert all(row["traceId"] for row in rows if not row["action"].startswith(("GET", "POST", "PUT")))


async def test_session_auth_method_and_oversized_bodies() -> None:
    app = create_app(require_auth=True)
    async with _client(app) as client:
        await _login(client)
        assert (await client.put("/api/v1/system/config", json={"theme": "dark"})).status_code == 200
        row = next(item for item in await _rows(client) if item["action"] == "PUT /api/v1/system/config")
        assert json.loads(row["detail"])["auth"] == "session"

        await client.post("/api/v1/projects", json={"name": "big", "key": "big", "padding": "x" * 70000})
        row = next(item for item in await _rows(client) if item["action"] == "POST /api/v1/projects")
        request = json.loads(row["detail"])["request"]
        assert request == {"_omitted": True, "bytes": request["bytes"]} and request["bytes"] >= 70000

        await client.post(
            "/api/v1/projects", content=b'{"name": "x", ', headers={"content-type": "application/json"}
        )
        rows = [item for item in await _rows(client) if item["action"] == "POST /api/v1/projects"]
        assert json.loads(rows[0]["detail"])["request"]["_omitted"] is True

# ---------------------------------------------------------------------------
# 来源 IP
# ---------------------------------------------------------------------------
def test_client_ip_handles_mapped_addresses_and_ports(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WHARTTEST_TRUSTED_PROXIES", raising=False)
    # IPv4-mapped 的回环对端同样是可信代理
    assert _client_ip("203.0.113.5", "::ffff:127.0.0.1") == "203.0.113.5"
    # XFF 条目带端口：剥掉端口再判断，取到的是右起第一个不可信地址，而不是左侧伪造的那一段
    assert _client_ip("6.6.6.6, 203.0.113.5:5555", "127.0.0.1") == "203.0.113.5"
    assert _client_ip("6.6.6.6, [2001:db8::1]:443", "127.0.0.1") == "2001:db8::1"
    # 无法解析的条目立即终止回溯：它左侧的内容一律不可信
    assert _client_ip("6.6.6.6, unknown", "127.0.0.1") == "127.0.0.1"
    assert _client_ip("6.6.6.6, 203.0.113.5 not-an-ip:x", "127.0.0.1") == "127.0.0.1"
    for junk in ("unknown", "example.com", "", "127.0.0.1:notaport"):
        assert _parse_ip(junk) is None, junk


def test_trusted_proxies_accept_cidr_and_ipv6_spellings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WHARTTEST_TRUSTED_PROXIES", "10.0.0.0/8, 0:0:0:0:0:0:0:1, localhost, not-an-ip")
    assert _client_ip("1.1.1.1, 203.0.113.9", "10.0.0.5") == "203.0.113.9"
    assert _client_ip("203.0.113.9", "::1") == "203.0.113.9"
    assert _client_ip("203.0.113.9", "127.0.0.1") == "203.0.113.9"
    assert len(_trusted_networks()) == 3, "无法解析的条目被忽略，不让一个写错的配置让服务起不来"
    # 多跳：每一跳都可信时逐跳回溯到真实客户端
    monkeypatch.setenv("WHARTTEST_TRUSTED_PROXIES", "127.0.0.1,10.0.0.2")
    assert _client_ip("1.1.1.1, 203.0.113.9, 10.0.0.2", "10.0.0.2") == "203.0.113.9"
    # 一旦配置，回环不再默认受信：本机的反代也要写进来
    monkeypatch.setenv("WHARTTEST_TRUSTED_PROXIES", "10.0.0.5")
    assert _client_ip("203.0.113.9", "127.0.0.1") == "127.0.0.1"


# ---------------------------------------------------------------------------
# 7. 运行时与部署
# ---------------------------------------------------------------------------
def test_runtime_stop_always_closes_operation_logs(monkeypatch: pytest.MonkeyPatch) -> None:
    rt = PlatformRuntime()
    closed: list[bool] = []
    monkeypatch.setattr(rt.core.oplogs, "close", lambda: closed.append(True))

    async def failing_cleanup() -> None:
        raise RuntimeError("agent runner cleanup failed")

    monkeypatch.setattr(rt.agent_runner, "close_all", failing_cleanup)
    with pytest.raises(RuntimeError):
        asyncio.run(rt.stop())
    assert closed == [True], "前面的清理抛错，也必须在停机前补写缓冲并释放连接"


def test_compose_forwards_operation_log_settings() -> None:
    compose = yaml.safe_load((Path(__file__).resolve().parents[1] / "docker-compose.yml").read_text(encoding="utf-8"))
    environment = compose["services"]["control-plane"]["environment"]
    assert environment["WHARTTEST_TRUSTED_PROXIES"] == "${WHARTTEST_TRUSTED_PROXIES:-}"
    assert environment["WHARTTEST_OPLOG_RETENTION_DAYS"] == "${WHARTTEST_OPLOG_RETENTION_DAYS:-}"


def test_health_and_database_status_expose_the_operation_log_backend() -> None:
    from wharttest_server.asgi_client import AsgiTestClient

    app = create_app()
    with AsgiTestClient(app) as client:
        status = client.get("/api/v1/system/database-status").json()
        assert status["operationLog"] == {"backend": "memory", "buffered": 0, "degraded": False, "retentionDays": 180}
        assert client.get("/api/health").json()["operationLog"]["backend"] == "memory"


def _prepare_schema(dsn: str) -> None:
    from wharttest_services.persistence import CORE_SCHEMA_DDL
    from wharttest_services.pg_driver import PostgresWireConnection

    with PostgresWireConnection(dsn) as conn:
        conn.executescript(CORE_SCHEMA_DDL)


def test_inspect_counts_failure_never_disables_persistence(postgres_test_dsn: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from wharttest_services.persistence import DatabasePersistenceManager

    _prepare_schema(postgres_test_dsn)
    manager = DatabasePersistenceManager(database_url=postgres_test_dsn)
    assert manager.enabled is True
    original = manager._count_table

    def flaky(table: str) -> int:
        if table == "core_operation_logs":
            raise TimeoutError("statement timeout (simulated)")
        return original(table)

    monkeypatch.setattr(manager, "_count_table", flaky)
    counts = manager.inspect_counts()
    assert "core_operation_logs" not in counts and "core_users" in counts
    assert manager.enabled is True and manager.backend == "postgresql", "只读统计失败不能把持久化引擎关掉"
    monkeypatch.setattr(manager, "_count_table", original)
    assert "core_operation_logs" in manager.inspect_counts()


def test_large_log_tables_are_counted_by_estimate(postgres_test_dsn: str, monkeypatch: pytest.MonkeyPatch) -> None:
    import wharttest_services.persistence as persistence_module
    from wharttest_services.persistence import DatabasePersistenceManager

    _prepare_schema(postgres_test_dsn)
    svc = CoreOperationLogService()
    svc._dsn = postgres_test_dsn
    try:
        for index in range(3):
            svc.record(action=f"count.{index}", actor="u")
    finally:
        svc.close()
    manager = DatabasePersistenceManager(database_url=postgres_test_dsn)
    assert manager._count_table("core_operation_logs") == 3, "不大的表仍然精确计数"
    monkeypatch.setattr(persistence_module, "_EXACT_COUNT_MAX_ROWS", 0)
    assert manager._count_table("core_operation_logs") == 3, "估算值来自 ANALYZE，与精确计数一致"


def test_search_index_is_created_and_keeps_keyword_search_correct(postgres_test_dsn: str) -> None:
    from wharttest_services.pg_driver import PostgresWireConnection

    _prepare_schema(postgres_test_dsn)
    svc = CoreOperationLogService()
    svc._dsn = postgres_test_dsn
    try:
        assert svc.ensure_search_index() is True
        assert svc.ensure_search_index() is True, "重复调用是幂等的"
        with PostgresWireConnection(postgres_test_dsn) as conn:
            rows = conn.execute(
                "SELECT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname = ?",
                ("idx_core_operation_logs_search_trgm",),
            )
        assert rows and str(rows[0]["indisvalid"]).lower() in ("t", "true", "1")
        svc.record(action="auth.login", actor="nobody@example.com", ip="203.0.113.9")
        assert svc.query(keyword="nobody@exam")["total"] == 1
        assert svc.query(keyword="203.0.113")["total"] == 1
        assert svc.query(keyword="example")["degraded"] is False
    finally:
        svc.close()


def test_purge_is_batched_and_reports_deleted_rows(postgres_test_dsn: str) -> None:
    from wharttest_services.pg_driver import PostgresWireConnection

    _prepare_schema(postgres_test_dsn)
    with PostgresWireConnection(postgres_test_dsn) as conn:
        for index in range(3):
            conn.execute(
                "INSERT INTO core_operation_logs (id, tenant_id, actor, action, created_at) VALUES (?, ?, ?, ?, ?)",
                (f"op-ancient-{index}", "t-1", "u-old", "legacy.action", "2000-01-01T00:00:00+00:00"),
            )
    svc = CoreOperationLogService(retention_days=30)
    svc._dsn = postgres_test_dsn
    try:
        fresh = svc.record(action="fresh.write", actor="u")
        assert svc.purge_expired() == 3
        assert svc.purge_expired() == 0, "没有过期行时不再删除"
        assert [row["id"] for row in svc.query(page_size=50)["items"]] == [fresh["id"]]
    finally:
        svc.close()


async def test_maintenance_runs_off_the_request_and_at_most_once_per_interval(
    postgres_test_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _prepare_schema(postgres_test_dsn)
    svc = CoreOperationLogService()
    svc._dsn = postgres_test_dsn
    calls: list[str] = []
    monkeypatch.setattr(svc, "ensure_search_index", lambda: calls.append("index") or True)
    monkeypatch.setattr(svc, "purge_expired", lambda: calls.append("purge") or 0)
    try:
        await svc.record_async(action="m.1", actor="u")
        for _ in range(50):
            if len(calls) == 2:
                break
            await asyncio.sleep(0.05)
        assert sorted(calls) == ["index", "purge"]
        await svc.record_async(action="m.2", actor="u")
        await asyncio.sleep(0.1)
        assert len(calls) == 2, "6 小时的间隔内不再重复调度"
    finally:
        svc.close()


def test_close_drains_buffered_rows_and_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    store: list[dict[str, Any]] = []
    holder = {"refused": True}

    def factory(dsn: str, timeout: float = 10.0) -> Any:
        if holder["refused"]:
            raise ConnectionRefusedError("connection refused (stub)")
        return _MemoryConn(store)

    _stub_connection(monkeypatch, factory)

    def service() -> CoreOperationLogService:
        svc = CoreOperationLogService()
        svc._dsn = "postgresql://stub/db"
        svc.record(action="b.1", actor="u")
        svc.record(action="b.2", actor="u")
        assert len(svc._buffer) == 2
        return svc

    # PG 仍不可用：停机补写只能放弃并告警，绝不能让停机本身抛错；行留在缓冲里等恢复。
    unavailable = service()
    unavailable.close()
    holder["refused"] = False
    unavailable.record(action="b.3", actor="u")
    assert [row["action"] for row in store] == ["b.1", "b.2", "b.3"]

    # PG 已恢复：close() 把退避窗口也忽略掉，停机前把缓冲行补写进表。
    store.clear()
    holder["refused"] = True
    recovered = service()
    holder["refused"] = False
    recovered.close()
    assert [row["action"] for row in store] == ["b.1", "b.2"] and recovered._buffer == []


def test_purge_failure_never_affects_writes(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    store: list[dict[str, Any]] = []
    state: dict[str, Any] = {
        "error": RuntimeError("PostgreSQL query error: ERROR | 42P01 | relation does not exist")
    }

    def fail(sql: str, params: list[Any]) -> Any:
        if sql.startswith("WITH gone AS (DELETE"):
            raise state["error"]
        return None

    conn = _MemoryConn(store, fail=fail)
    _stub_connection(monkeypatch, lambda *a, **k: conn)
    caplog.set_level(logging.WARNING, logger="wharttest.oplogs")
    svc = CoreOperationLogService()
    svc._dsn = "postgresql://stub/db"

    assert svc.purge_expired() == 0
    assert "过期清理失败" in caplog.text
    svc.record(action="after.purge", actor="u")
    assert [row["action"] for row in store] == ["after.purge"], "清理失败不影响写入"
    assert svc._write_retry_after == 0.0

    state["error"] = ConnectionResetError("connection reset by peer")
    assert svc.purge_expired() == 0, "连接类失败只告警并退避，同样不抛出"
    assert svc._write_retry_after > 0.0


def test_maintenance_never_blocks_request_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    """建索引 / 清理走独立连接与独立的锁：大表上维护再慢，也不能让请求的留痕排队等它。"""
    store: list[dict[str, Any]] = []
    write_conn = _MemoryConn(store)
    started, release = threading.Event(), threading.Event()

    class SlowMaintenanceConn(_MemoryConn):
        def execute(self, sql: str, params: Any = ()) -> list[dict[str, Any]]:
            if sql.startswith("CREATE INDEX"):
                started.set()
                assert release.wait(5), "写入路径在等后台维护：维护不该占用写入的锁"
            return super().execute(sql, params)

    def factory(dsn: str, timeout: float = 10.0) -> Any:
        return SlowMaintenanceConn([]) if timeout >= 600 else write_conn

    _stub_connection(monkeypatch, factory)
    svc = CoreOperationLogService()
    svc._dsn = "postgresql://stub/db"

    maintenance = threading.Thread(target=svc.ensure_search_index)
    maintenance.start()
    assert started.wait(5), "维护应已在执行建索引"
    written: list[str] = []
    threading.Thread(target=lambda: written.append(svc.record(action="w.during", actor="u")["id"])).start()
    for _ in range(200):
        if written:
            break
        time.sleep(0.01)
    assert written, "后台维护持锁期间，写入必须照常完成"
    release.set()
    maintenance.join(5)
    assert [row["action"] for row in store] == ["w.during"]


async def test_client_disconnect_midstream_is_not_recorded_as_failure() -> None:
    """响应头已发出后客户端断开：不是操作失败——保留实际发出的 200，只在详情里标记 aborted。"""
    app = create_app(require_auth=False)

    async def disconnected() -> AsyncIterator[bytes]:
        yield b"data: first\n\n"
        raise ClientDisconnect()

    async def broken() -> AsyncIterator[bytes]:
        yield b"data: first\n\n"
        raise RuntimeError("boom after start")

    app.add_api_route("/api/v1/__probe/stream", lambda: StreamingResponse(disconnected()), methods=["POST"])
    app.add_api_route("/api/v1/__probe/broken", lambda: StreamingResponse(broken()), methods=["POST"])
    async with _client(app) as client:
        with pytest.raises(ClientDisconnect):
            await client.post("/api/v1/__probe/stream")
        with pytest.raises(RuntimeError):
            await client.post("/api/v1/__probe/broken")

        rows = await _rows(client)
        gone = next(row for row in rows if row["action"] == "POST /api/v1/__probe/stream")
        crashed = next(row for row in rows if row["action"] == "POST /api/v1/__probe/broken")
        assert gone["status"] == "success" and gone["statusCode"] == 200
        assert json.loads(gone["detail"])["error"] == {
            "type": "ClientDisconnect",
            "aborted": "client_disconnected",
        }
        # 真正的服务端异常即使发生在响应开始之后，仍然是失败。
        assert crashed["status"] == "failure" and crashed["statusCode"] == 200
        assert json.loads(crashed["detail"])["error"] == {"type": "RuntimeError"}


async def test_export_route_returns_a_localized_csv() -> None:
    app = create_app(require_auth=False)
    async with _client(app) as client:
        await client.post("/api/v1/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PWD})
        resp = await client.get(
            "/api/v1/security/oplogs/export",
            params={"lang": "zh", "module": "auth", "tz_offset_minutes": 480},
        )
        assert resp.status_code == 200, resp.text
        assert resp.headers["content-type"].startswith("text/csv")
        assert 'filename="wharttest-operation-logs.csv"' in resp.headers["content-disposition"]
        assert resp.headers["x-trace-id"], "导出响应同样带 trace，能对上它的留痕行"
        text = resp.text
        assert text.startswith("﻿"), "CSV 必须带 UTF-8 BOM，否则 zh-CN Excel 打开乱码"
        rows = list(csv.reader(io.StringIO(text.lstrip("﻿"))))
        assert rows[0] == [
            "ID", "时间", "操作人", "操作人名称", "模块", "动作", "路径", "结果", "状态码", "IP", "UserAgent", "TraceID", "详情",
        ]
        assert all(len(row) == 13 for row in rows)
        login_row = next(row for row in rows[1:] if row[5] == "auth.login")
        assert login_row[1].endswith("+0800"), "时间列按查看者时区换算"
        assert login_row[12].endswith("}"), "详情列是合法 JSON 文本"

        english = await client.get("/api/v1/security/oplogs/export", params={"lang": "en", "module": "auth"})
        assert english.text.lstrip("﻿").startswith("ID,Time,Actor,Actor name,Module,Action")
        assert " +0800" not in english.text, "不给时区时保持 UTC ISO 原文"


def test_summary_since_pg_failure_does_not_deadlock_and_preserves_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归 WHTEST-466：PG 连接或聚合查询报错时 summary_since 不得在 self._lock 内重入自死锁。"""
    store: list[dict[str, Any]] = []

    def fail_summary_select(sql: str, _params: list[Any]) -> Exception | None:
        if "COUNT(*) FILTER" in sql:
            return OSError("connection refused")
        return None

    _stub_connection(monkeypatch, lambda _dsn, **_kw: _MemoryConn(store, fail=fail_summary_select))
    svc = CoreOperationLogService()
    svc.bind_persistence(SimpleNamespace(dsn="postgresql://stub/oplogs", memory_only=False))

    # 先让写入也进入内存缓冲，模拟 PG 故障期间积压的本租户与跨租户操作日志
    _stub_connection(
        monkeypatch,
        lambda _dsn, **_kw: _MemoryConn(store, fail=lambda _s, _p: OSError("pg down")),
    )
    start_ts = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    svc.record(action="POST /api/v1/projects", actor="u-1", status="success", tenant_id="t-1")
    svc.record(action="POST /api/v1/projects", actor="u-1", status="failure", tenant_id="t-1")
    svc.record(action="POST /api/v1/projects", actor="u-2", status="failure", tenant_id="t-other")

    # 清掉读退避，强制走 summary_since 的 with self._lock -> self._run(_read) 异常分支
    svc._read_retry_after = 0.0
    result_holder: dict[str, Any] = {}
    err_holder: list[BaseException] = []

    def _call_summary() -> None:
        try:
            result_holder["summary"] = svc.summary_since(tenant_id="t-1", start=start_ts)
        except BaseException as exc:  # pragma: no cover
            err_holder.append(exc)

    worker = threading.Thread(target=_call_summary, daemon=True)
    worker.start()
    worker.join(timeout=2.0)
    assert not worker.is_alive(), "summary_since 在 PG 异常分支发生死锁"
    assert not err_holder
    assert result_holder["summary"] == {"total": 2, "failed": 1, "degraded": True}

    # 验证锁已正常释放，后续审计写入与查询均不会挂起
    write_done = threading.Event()

    def _call_record() -> None:
        svc.record(action="GET /api/v1/nodes", actor="u-1", status="success", tenant_id="t-1")
        write_done.set()

    writer = threading.Thread(target=_call_record, daemon=True)
    writer.start()
    assert write_done.wait(timeout=2.0), "summary_since 异常后阻塞了后续操作日志写入"
    after = svc.summary_since(tenant_id="t-1", start=start_ts)
    assert after == {"total": 3, "failed": 1, "degraded": True}

