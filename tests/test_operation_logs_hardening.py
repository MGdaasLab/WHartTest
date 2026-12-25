"""操作日志加固回归：采集详情、来源 IP、毒数据隔离、读回保真、留存清理。

与 test_operation_logs.py 的分工：那边覆盖功能主链路（记录 / 查询 / 导出 / 权限），
这里覆盖 review 中发现并修复的缺陷，防止回归。
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_server import create_app
from wharttest_services.oplogs import CoreOperationLogService, annotate_operation

ADMIN_PWD = "123456"


def _new_client(app: Any, peer: str = "127.0.0.1") -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app, client=(peer, 50000)), base_url="http://test")


async def _login(client: AsyncClient, email: str, password: str) -> None:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# 采集层：写请求的详情、路由模板、公开端点 422、GET 导出留痕、来源 IP
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_oplog_middleware_captures_request_detail_and_route_template() -> None:
    """编辑类写请求必须留下"改了什么"：路径参数 + 请求体，action 用路由模板便于聚合。"""
    app = create_app()
    async with _new_client(app) as client:
        patched = await client.patch("/api/v1/users/u-admin", json={"displayName": "新名字"})
        assert patched.status_code == 200, patched.text
        created = await client.post(
            "/api/v1/ai/models",
            json={
                "name": "m-detail",
                "provider": "DeepSeek",
                "modelId": "x",
                "apiKey": "sk-PLAINTEXT-SECRET",
                "baseUrl": "https://api.example.com",
            },
        )
        assert created.status_code == 200, created.text

        rows = (await client.get("/api/v1/security/oplogs", params={"page_size": 50})).json()["items"]
        patch_row = next(r for r in rows if r["action"] == "PATCH /api/v1/users/{user_id}")
        assert patch_row["path"] == "/api/v1/users/u-admin"
        patch_detail = json.loads(patch_row["detail"])
        assert patch_detail["params"] == {"user_id": "u-admin"}
        assert patch_detail["request"] == {"displayName": "新名字"}

        model_row = next(r for r in rows if r["action"] == "POST /api/v1/ai/models")
        model_detail = json.loads(model_row["detail"])
        assert model_detail["request"]["apiKey"] == "***", "请求体里的凭据必须掩码"
        assert model_detail["request"]["name"] == "m-detail"


@pytest.mark.asyncio
async def test_oplog_records_public_validation_failure_and_export_once() -> None:
    """公开端点的 422 由中间件补记；GET 导出留痕且不双记。"""
    app = create_app(require_auth=True)
    async with _new_client(app) as client:
        await _login(client, "admin@admin.com", ADMIN_PWD)
        invalid = await client.post("/api/v1/auth/login", json={})
        assert invalid.status_code == 422

        await client.get("/api/v1/audit/export")
        await client.get("/api/v1/security/oplogs/export")

        rows = (await client.get("/api/v1/security/oplogs", params={"page_size": 100})).json()["items"]
        invalid_rows = [
            r for r in rows if r["action"] == "POST /api/v1/auth/login" and r["status"] == "failure"
        ]
        assert invalid_rows, "公开端点的参数校验失败也必须留痕"
        assert invalid_rows[0]["actor"] == "anonymous"
        assert "errors" in json.loads(invalid_rows[0]["detail"])

        export_rows = [r for r in rows if r["action"] == "GET /api/v1/security/oplogs/export"]
        assert len(export_rows) == 1, "一次导出只应留一条记录（中间件记录，服务层不再自我留痕）"
        audit_rows = [r for r in rows if r["action"] == "GET /api/v1/audit/export"]
        assert len(audit_rows) == 1, "带数据外带能力的 GET 导出也要留痕"


@pytest.mark.asyncio
async def test_oplog_source_ip_ignores_spoofed_forwarded_for(monkeypatch: pytest.MonkeyPatch) -> None:
    """X-Forwarded-For 从右往左取第一个不可信地址：客户端自报的最左段不能污染来源 IP。"""
    # 来源 IP 的断言不能受开发机 / CI 上可信代理环境变量的影响。
    monkeypatch.delenv("WHARTTEST_TRUSTED_PROXIES", raising=False)
    app = create_app()

    async with _new_client(app, "127.0.0.1") as trusted:
        await trusted.post(
            "/api/v1/projects",
            json={"name": "P1", "key": "p1"},
            headers={"x-forwarded-for": "1.1.1.1, 203.0.113.9"},
        )
    async with _new_client(app, "10.0.0.9") as untrusted:
        await untrusted.post(
            "/api/v1/projects",
            json={"name": "P2", "key": "p2"},
            headers={"x-forwarded-for": "8.8.8.8"},
        )
    async with _new_client(app, "127.0.0.1") as garbage:
        await garbage.post(
            "/api/v1/projects",
            json={"name": "P3", "key": "p3"},
            headers={"x-forwarded-for": "unknown"},
        )

    async with _new_client(app, "127.0.0.1") as reader:
        rows = (await reader.get("/api/v1/security/oplogs", params={"page_size": 50})).json()["items"]
    ips = [r["ip"] for r in rows if r["action"] == "POST /api/v1/projects"]
    assert ips == ["127.0.0.1", "10.0.0.9", "203.0.113.9"], ips


# ---------------------------------------------------------------------------
# 服务层：record() 契约、毒数据隔离、详情预算、变更标注
# ---------------------------------------------------------------------------


def test_oplog_record_never_raises_and_always_emits_valid_json() -> None:
    """record() 对任何输入都不抛错，落库的 detail 始终是合法 JSON。"""
    svc = CoreOperationLogService()
    deep: dict[str, Any] = {}
    cursor = deep
    for _ in range(500):
        cursor["n"] = {}
        cursor = cursor["n"]

    rows = [
        svc.record(action="hostile", detail={"when": datetime.now(), "raw": b"\x00", "set": {1, 2}}),
        svc.record(action="hostile", detail={"obj": object(), "nan": float("nan")}),
        svc.record(action="hostile", detail=deep),
        svc.record(action="hostile", actor="a\ud800b@a.com", actor_name="n\x00ame"),
        svc.record(action="hostile", status_code="not-a-number"),  # type: ignore[arg-type]
        svc.record(action="hostile", detail={"blob": "z" * 50_000}),
    ]
    for row in rows:
        json.loads(row["detail"] or "{}")  # 必须是合法 JSON
        assert len(row["detail"]) <= 4000
    assert "�" in rows[3]["actor"], "孤立代理字符必须被替换，否则列表接口无法编码"
    assert "�" in rows[3]["actorName"]
    assert "_truncated" in rows[5]["detail"]


def test_oplog_poison_rows_do_not_break_list_endpoint_in_memory_mode() -> None:
    """内存模式下一行毒数据不能让整个列表接口 500。"""
    app = create_app()

    async def _drive() -> None:
        async with _new_client(app) as client:
            await client.post(
                "/api/v1/auth/login",
                content=b'{"email": "\\ud800@a.com", "password": "x"}',
                headers={"content-type": "application/json"},
            )
            listed = await client.get("/api/v1/security/oplogs", params={"page_size": 50})
            assert listed.status_code == 200, listed.text
            exported = await client.get("/api/v1/security/oplogs/export")
            assert exported.status_code == 200, exported.text

    asyncio.run(_drive())


def test_oplog_annotate_operation_merges_changes() -> None:
    """模块可通过 annotate_operation 补充变更摘要，多次调用合并而不是覆盖。"""
    scope: dict[str, Any] = {}
    annotate_operation(scope, role={"from": "viewer", "to": "admin"})
    annotate_operation(scope, status={"from": "active", "to": "disabled"})
    assert scope["state"]["oplog_changes"] == {
        "role": {"from": "viewer", "to": "admin"},
        "status": {"from": "active", "to": "disabled"},
    }
    annotate_operation({}, role={"from": "a"})  # 无 state 的 scope 也不能抛错


def test_oplog_records_auth_method_for_api_key_calls() -> None:
    """API Key 调用与浏览器会话在日志里可区分：detail.auth = api_key / session。"""
    app = create_app()

    async def _drive() -> None:
        async with _new_client(app) as client:
            created = await client.post(
                "/api/v1/api-keys", json={"name": "review-key", "scopes": ["project.write"]}
            )
            assert created.status_code == 200, created.text
            raw_token = created.json()["rawToken"]
            async with _new_client(app) as key_client:
                key_client.headers["authorization"] = f"Bearer {raw_token}"
                written = await key_client.post(
                    "/api/v1/projects", json={"name": "通过 API Key 创建", "key": "ak"}
                )
                assert written.status_code == 200, written.text
            rows = (await client.get("/api/v1/security/oplogs", params={"page_size": 50})).json()["items"]
            api_row = next(r for r in rows if r["action"] == "POST /api/v1/projects")
            assert json.loads(api_row["detail"])["auth"] == "api_key"

    asyncio.run(_drive())


def test_oplog_export_marks_truncation_instead_of_silent_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    """超过导出上限时在文件末尾写明总数，不静默截断。"""
    import wharttest_services.oplogs as oplogs_module

    svc = CoreOperationLogService()
    for index in range(5):
        svc.record(action=f"bulk.{index}", actor="u-bulk")
    monkeypatch.setattr(oplogs_module, "EXPORT_ROW_LIMIT", 10)
    assert "已截断" not in svc.export_csv(tenant_id="t-1", actor="u-admin", record_self=False)
    monkeypatch.setattr(oplogs_module, "EXPORT_ROW_LIMIT", 2)
    csv_text = svc.export_csv(tenant_id="t-1", actor="u-admin", record_self=False)
    assert "已截断：共 5 条" in csv_text, "超上限时必须显式说明总数，不能静默截断"


# ---------------------------------------------------------------------------
# 真实 PostgreSQL：毒行隔离、读回保真、留存清理、连接复用
# ---------------------------------------------------------------------------


def _pg_rows(dsn: str, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    from wharttest_services.pg_driver import PostgresWireConnection

    with PostgresWireConnection(dsn) as conn:
        return conn.execute(sql, params)


def _prepare_schema(dsn: str) -> None:
    from wharttest_services.persistence import CORE_SCHEMA_DDL

    _pg_rows(dsn, CORE_SCHEMA_DDL)


def test_oplog_hostile_text_is_scrubbed_before_postgres(postgres_test_dsn: str) -> None:
    """匿名请求的 NUL / 孤立代理字符在入库前被替换，不再让整条写入失败。"""
    _prepare_schema(postgres_test_dsn)
    svc = CoreOperationLogService()
    svc._dsn = postgres_test_dsn

    svc.record(action="auth.mfa_verify", actor="a\x00b@a.com", status="failure", status_code=400)
    svc.record(action="auth.mfa_verify", actor="a\ud800b@a.com", status="failure", status_code=400)
    svc.record(action="good.admin.write", actor="u-admin")

    durable = [row["action"] for row in _pg_rows(postgres_test_dsn, "SELECT action FROM core_operation_logs")]
    assert durable.count("auth.mfa_verify") == 2, "清洗后的行必须能正常入库"
    assert "good.admin.write" in durable, "正常操作不能被前面的事件拖累"
    assert svc.query().get("degraded") is False, "清洗过的数据不应触发降级"
    svc.close()


class _RowFailingConn:
    """模拟 PostgreSQL 只拒绝某一行的数据级错误（非连接类故障）。"""

    def __init__(self) -> None:
        self.inserted: list[str] = []

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        if "INSERT INTO core_operation_logs" in sql:
            if params[2] == "poison-actor":
                raise RuntimeError("PostgreSQL query error: ERROR | 22001 | value too long for type text")
            self.inserted.append(str(params[0]))
        return []

    def close(self) -> None:
        pass


def test_oplog_row_level_failure_drops_only_that_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """数据级失败的只有那一行：后续日志照常落库，也不进入全局降级。"""
    svc = CoreOperationLogService()
    svc._dsn = "postgresql://stub/db"
    conn = _RowFailingConn()
    monkeypatch.setattr(svc, "_connection", lambda: conn)

    svc.record(action="before", actor="u-1")
    svc.record(action="poison", actor="poison-actor")
    svc.record(action="after", actor="u-2")

    assert len(conn.inserted) == 2, "毒行之外的两条都必须写入"
    assert svc._buffer == [], "数据级失败不应把后续行留在缓冲"
    assert svc._write_retry_after == svc._read_retry_after == 0.0, "数据级失败不触发全局退避"


def test_oplog_postgres_readback_preserves_text_values(postgres_test_dsn: str) -> None:
    """读回不能改写文本：007 不能变 7，\\x4142 不能被当成 bytea 解码。"""
    _prepare_schema(postgres_test_dsn)
    svc = CoreOperationLogService()
    svc._dsn = postgres_test_dsn
    recorded = svc.record(
        action="readback",
        actor="007",
        actor_name="\\x41424344",
        trace_id="\\x2d",
        user_agent="\\x4142zz",
        path="/p",
    )
    item = next(row for row in svc.query(action="readback")["items"] if row["id"] == recorded["id"])
    assert item["actor"] == "007"
    assert item["actorName"] == "\\x41424344"
    assert item["traceId"] == "\\x2d"
    assert item["userAgent"] == "\\x4142zz"
    svc.close()


def test_oplog_retention_purges_expired_rows(postgres_test_dsn: str) -> None:
    """按留存天数清理过期日志；清理失败不影响写入。"""
    _prepare_schema(postgres_test_dsn)
    _pg_rows(
        postgres_test_dsn,
        "INSERT INTO core_operation_logs (id, tenant_id, actor, action, created_at) VALUES (?, ?, ?, ?, ?)",
        ("op-ancient", "t-1", "u-old", "legacy.action", "2000-01-01T00:00:00+00:00"),
    )
    svc = CoreOperationLogService(retention_days=30)
    svc._dsn = postgres_test_dsn
    svc.record(action="retention.check", actor="u-admin")

    # 清理是独立的后台维护动作（不再搭在写请求里），返回删除的行数。
    assert svc.purge_expired() == 1
    remaining = [row["id"] for row in _pg_rows(postgres_test_dsn, "SELECT id FROM core_operation_logs")]
    assert "op-ancient" not in remaining, "超过留存期的日志应被清理"
    assert any(row_id != "op-ancient" for row_id in remaining)
    svc.close()


def test_oplog_reuses_single_postgres_connection(postgres_test_dsn: str) -> None:
    """写日志复用常驻连接，不再每条日志做一次建连 + SCRAM 握手。"""
    _prepare_schema(postgres_test_dsn)
    svc = CoreOperationLogService()
    svc._dsn = postgres_test_dsn
    svc.record(action="conn.one", actor="u-1")
    first = svc._connection()
    svc.record(action="conn.two", actor="u-1")
    assert svc._connection() is first, "两次写入之间应复用同一条连接"
    svc.close()
