"""操作日志（安全 · security-oplogs）回归。

覆盖：
1. 中间件自动记录全部写操作（含认证失败 deny 分支），GET 不记录；
2. 登录成功 / 失败 / 登出在路由内显式记录真实操作人；
3. record() 直呼 API（供其他服务复用）+ detail 敏感键掩码 + 内存缓冲有界；
4. 查询过滤 / 分页 / 导出 CSV 自身留痕；
5. oplog.read 权限门禁（无权限角色 403 permission_denied）；
6. PG 真实落表与重启存活（postgres_test_dsn，无 PG 自动 skip）。
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_server import create_app
from wharttest_server.asgi_client import AsgiTestClient
from wharttest_server.runtime import PlatformRuntime
from wharttest_services.oplogs import MEMORY_BUFFER_LIMIT, CoreOperationLogService

ADMIN_PWD = "123456"
PWD = "Oplog#2026"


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


def test_oplog_starts_empty_and_records_write_operations() -> None:
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        # 零演示数据：基座启动后操作日志为空（GET 不产生记录）
        empty = client.get("/api/v1/security/oplogs").json()
        assert empty["total"] == 0
        assert empty["items"] == []

        # 写操作被中间件自动记录（内存模式进有界缓冲）
        client.post("/api/v1/auth/login", json={"email": "admin@admin.com", "password": ADMIN_PWD})
        put = client.put("/api/v1/system/config", json={"theme": "dark", "density": "紧凑"})
        assert put.status_code == 200

        data = client.get("/api/v1/security/oplogs").json()
        assert data["total"] >= 1
        actions = {item["action"] for item in data["items"]}
        assert "PUT /api/v1/system/config" in actions
        assert not any(action.startswith("GET ") for action in actions), "GET 读操作不应记入操作日志"

        row = next(item for item in data["items"] if item["action"] == "PUT /api/v1/system/config")
        assert row["module"] == "system"
        assert row["status"] == "success"
        assert row["statusCode"] == 200
        assert row["actor"] == "u-admin"  # require_auth=False 测试模式回落默认管理员
        assert row["actorName"]
        assert row["ts"]

        # 认证失败（公开端点之外）写请求的 anonymous 留痕，见异步用例
        # test_oplog_records_auth_lifecycle_and_permission_gate。


@pytest.mark.asyncio
async def test_oplog_records_auth_lifecycle_and_permission_gate() -> None:
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as viewer:
        await _login(admin, "admin@admin.com", ADMIN_PWD)
        await _provision(admin, "oplog_viewer_none", ["project.view"], "oplog-none@example.com")
        await _provision(admin, "oplog_reader", ["project.view", "oplog.read"], "oplog-reader@example.com")

        # 1. 无 oplog.read 的角色被拒
        await _login(viewer, "oplog-none@example.com", PWD)
        denied = await viewer.get("/api/v1/security/oplogs")
        assert denied.status_code == 403, denied.text
        assert denied.json()["code"] == "permission_denied"
        denied_export = await viewer.get("/api/v1/security/oplogs/export")
        assert denied_export.status_code == 403

        # 2. 未认证写请求：中间件 deny 分支记 anonymous
        anon = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
        async with anon:
            unauth = await anon.post("/api/v1/projects", json={"name": "X", "key": "x"})
            assert unauth.status_code == 401

        # 3. 登录失败留痕（记录尝试邮箱）
        bad = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
        async with bad:
            failed = await bad.post(
                "/api/v1/auth/login", json={"email": "nobody@example.com", "password": "wrong"}
            )
            assert failed.status_code == 401, failed.text

        # 4. 登出留痕（真实操作人）
        logout = await admin.post("/api/v1/auth/logout")
        assert logout.status_code == 200

        # 有权限的角色能查到上述全部事件
        reader = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
        async with reader:
            await _login(reader, "oplog-reader@example.com", PWD)
            data = (await reader.get("/api/v1/security/oplogs", params={"page_size": 50})).json()
            assert data["total"] >= 1
            by_action: dict[str, list[dict[str, Any]]] = {}
            for item in data["items"]:
                by_action.setdefault(item["action"], []).append(item)

            failure_rows = [row for row in by_action.get("auth.login", []) if row["status"] == "failure"]
            assert failure_rows, "登录失败必须留痕"
            assert failure_rows[0]["actor"] == "nobody@example.com"

            logout_rows = by_action.get("auth.logout", [])
            assert logout_rows, "登出必须留痕"
            assert logout_rows[0]["actor"] == "u-admin"

            anon_rows = [row for row in data["items"] if row["action"] == "POST /api/v1/projects"]
            assert anon_rows and anon_rows[0]["actor"] == "anonymous"
            assert anon_rows[0]["status"] == "failure"
            assert anon_rows[0]["statusCode"] == 401

            # 邀请成员（写操作）自动记录真实操作人
            invite_rows = [
                row
                for row in data["items"]
                if row["action"] == "POST /api/v1/users/invite" and row["status"] == "success"
            ]
            assert invite_rows and invite_rows[0]["actor"] == "u-admin"
            assert invite_rows[0]["module"] == "identity"

        # 5. 匿名登出（无 cookie / 无 session_id）的伪造与误杀回归见
        #    test_oplog_anonymous_logout_does_not_kill_sessions。


        # 6. SSO 公开端点：路由显式记录且中间件不双记（404 也要留一条 failure）。
        #    按 path 计数而不是按 action 过滤：中间件形态的记录 action 是
        #    "POST /api/v1/auth/sso/{provider_id}/login"，用 action=auth.sso_login 过滤会恰好把它筛掉，
        #    双记回归时断言仍然恒通过。
        async with _new_client(app) as admin3:
            await _login(admin3, "admin@admin.com", ADMIN_PWD)
            sso = await admin3.post("/api/v1/auth/sso/oidc-corp/login")
            assert sso.status_code == 404
            items = (await admin3.get("/api/v1/security/oplogs", params={"page_size": 20})).json()["items"]
            rows = [row for row in items if row["path"] == "/api/v1/auth/sso/oidc-corp/login"]
            assert len(rows) == 1, "公开认证端点只应由路由记录一次，中间件不得双记"
            assert rows[0]["action"] == "auth.sso_login"
            assert rows[0]["status"] == "failure"
            assert rows[0]["statusCode"] == 404
            assert rows[0]["traceId"], "路由内留痕必须带 trace id"

            # 7. 公开写端点显式留痕：forgot-password / mfa/verify
            forgot = await admin3.post("/api/v1/auth/forgot-password", json={"email": "admin@admin.com"})
            assert forgot.status_code == 200
            mfa = await admin3.post(
                "/api/v1/auth/mfa/verify", json={"userId": "u-nobody", "code": "000000"}
            )
            assert mfa.status_code == 404, mfa.text  # user_not_found（缺失 / 跨租户一律 404，WHTEST-1298）
            rows7 = (
                await admin3.get("/api/v1/security/oplogs", params={"page_size": 50})
            ).json()["items"]
            actions7 = {(row["action"], row["status"]) for row in rows7}
            assert ("auth.forgot_password", "success") in actions7
            assert ("auth.mfa_verify", "failure") in actions7


def test_oplog_record_api_filters_redaction_and_buffer_limit() -> None:
    svc = CoreOperationLogService()
    assert svc.record(action="manual.touch", module="ai", actor="u-1", actor_name="张三")["id"].startswith("op-")

    # 敏感键掩码：任意嵌套层级的 password/apikey/token 一律 ***
    row = svc.record(
        action="model.create",
        module="ai",
        actor="u-2",
        detail={"apiKey": "sk-secret", "nested": {"password": "p", "ok": 1}},
    )
    assert "sk-secret" not in row["detail"]
    assert "p\"" not in row["detail"].replace('"***"', "")
    assert '"***"' in row["detail"]
    assert '"ok": 1' in row["detail"]

    # 过滤 + 分页（内存路径）
    svc.record(action="model.delete", module="ai", actor="u-2", status="failure", status_code=404)
    svc.record(action="user.invite", module="identity", actor="u-3")

    by_module = svc.query(module="ai")
    assert by_module["total"] == 3
    by_status = svc.query(module="ai", status="failure")
    assert by_status["total"] == 1
    assert by_status["items"][0]["action"] == "model.delete"
    by_actor = svc.query(actor="u-3")
    assert by_actor["total"] == 1
    by_keyword = svc.query(keyword="model")
    assert by_keyword["total"] == 2
    paged = svc.query(page=1, page_size=2)
    assert paged["total"] == 4  # manual.touch 也计入
    assert len(paged["items"]) == 2
    assert paged["items"][0]["ts"] >= paged["items"][1]["ts"], "时间倒序"

    # 时间范围：用已记录的 ts 做边界
    all_rows = svc.query(page_size=10)["items"]
    newest, oldest = all_rows[0]["ts"], all_rows[-1]["ts"]
    assert svc.query(start=oldest, end=newest)["total"] == 4
    assert svc.query(start="2999-01-01T00:00:00+00:00")["total"] == 0

    # 导出 CSV：动作自身留痕，但不把自己写进导出结果（否则每次导出都多一行噪声）
    csv_text = svc.export_csv(tenant_id="t-1", actor="u-admin", actor_name="管理员")
    assert csv_text.lstrip("﻿").startswith("ID,时间,操作人")
    assert "oplog.exported" not in csv_text, "导出记录本身不应出现在导出文件里"
    assert svc.query(action="oplog.exported")["total"] == 1, "导出动作仍要留痕"

    # 内存缓冲有界：超限后裁剪到 MEMORY_BUFFER_LIMIT
    for i in range(MEMORY_BUFFER_LIMIT + 60):
        svc.record(action=f"bulk.{i}", module="platform", actor="u-bulk")
    assert len(svc._buffer) == MEMORY_BUFFER_LIMIT
    assert svc.query()["total"] == MEMORY_BUFFER_LIMIT
    assert svc.query()["items"][0]["action"] == f"bulk.{MEMORY_BUFFER_LIMIT + 59}"


def test_oplog_query_never_raises_without_database() -> None:
    svc = CoreOperationLogService()
    svc.bind_persistence(type("FakeManager", (), {"dsn": None, "enabled": False})())
    svc.record(action="mem.only", module="platform", actor="u-1")
    assert svc.query(keyword="mem")["total"] == 1


def test_oplog_export_csv_is_column_aligned_and_formula_safe() -> None:
    import csv
    import io

    svc = CoreOperationLogService()
    svc.record(
        action="auth.login",
        module="auth",
        actor="u-9",
        status="failure",
        status_code=401,
        ip="127.0.0.1",
        user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
        detail={"code": "invalid_credentials", "email": "a@b.c"},
    )
    svc.record(action="=cmd", module="platform", actor="=HYPERLINK('x')", detail={"k": "+sum(1)"})
    svc.record(action="user.invite", module="identity", actor="u-10")  # 无 status_code：占位符不能被当成公式
    csv_text = svc.export_csv(tenant_id="t-1", actor="u-admin", actor_name="管理员")

    assert csv_text.startswith("﻿"), "CSV 必须带 UTF-8 BOM，否则 zh-CN Excel 打开乱码"
    rows = list(csv.reader(io.StringIO(csv_text.lstrip("﻿"))))
    assert len(rows) >= 4
    header = rows[0]
    assert len(header) == 13
    for row in rows:
        assert len(row) == 13, f"CSV 列错位：{len(row)} != 13（UserAgent/detail 含逗号必须被引号包裹）"
    ua_col = header.index("UserAgent")
    detail_col = header.index("详情")
    action_col = header.index("动作")
    status_col = header.index("状态码")
    login_row = next(row for row in rows[1:] if row[action_col] == "auth.login")
    assert "KHTML, like Gecko" in login_row[ua_col], "UserAgent 必须整列保留"
    assert "invalid_credentials" in login_row[detail_col]
    # 公式注入防护：以 = 开头的单元格加 ' 前缀；空状态码保持 '-'（不能变成 "'-"）
    formula_row = next(row for row in rows[1:] if "cmd" in row[action_col])
    assert formula_row[action_col].startswith("'=")
    invite_row = next(row for row in rows[1:] if row[action_col] == "user.invite")
    assert invite_row[status_col] == "-", "无状态码的占位符不应被公式防护改写"


def test_oplog_export_honours_filters_and_language() -> None:
    import csv
    import io

    svc = CoreOperationLogService()
    svc.record(action="auth.login", module="auth", actor="u-1", status="failure", status_code=401)
    svc.record(action="user.invite", module="identity", actor="u-2", status="success", status_code=200)

    csv_text = svc.export_csv(
        tenant_id="t-1", actor="u-admin", language="en", filters={"module": "auth"}
    )
    rows = list(csv.reader(io.StringIO(csv_text.lstrip("﻿"))))
    assert rows[0][:3] == ["ID", "Time", "Actor"], "英文模式下 CSV 表头必须是英文"
    body = rows[1:]
    assert body, "导出必须包含筛选命中的行"
    assert all("auth" in row[4] for row in body), "导出必须沿用页面筛选（只导出 auth 模块）"
    assert not any("user.invite" in row for row in body)


def test_oplog_record_truncates_attacker_sized_fields_and_keeps_identifiers() -> None:
    svc = CoreOperationLogService()
    row = svc.record(
        action="A" * 5000,
        actor="x" * 5000,
        actor_name="n" * 5000,
        path="p" * 5000,
        ip="9" * 5000,
        detail={"apiKeyId": "ak-123", "apiKey": "sk-secret", "blob": "z" * 9000},
    )
    assert len(row["actor"]) <= 200
    assert len(row["actorName"]) <= 100
    assert len(row["action"]) <= 300
    assert len(row["path"]) <= 300
    assert len(row["ip"]) <= 64
    assert len(row["detail"]) <= 4000, "detail 必须有上限，避免未认证请求撑爆审计表"
    assert "sk-secret" not in row["detail"], "凭据必须掩码"
    assert "ak-123" in row["detail"], "以 id 结尾的标识符不应被掩码（否则无法定位哪个密钥）"


def test_oplog_query_reports_degraded_when_postgres_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    """PG 已配置但连不上：读取必须显式报告降级。

    用一构造就被拒绝的桩连接模拟故障，不去连真实端口（Windows 上连一个关闭的端口要等约 2 秒）。
    """
    import wharttest_services.oplogs as oplogs_module

    class RefusedConnection:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise ConnectionRefusedError("connection refused (stub)")

    monkeypatch.setattr(oplogs_module, "PostgresWireConnection", RefusedConnection)
    svc = CoreOperationLogService()
    svc._dsn = "postgresql://stub/db"
    svc.record(action="outage.event", module="ai", actor="u-1")
    payload = svc.query(module="ai")
    assert payload["degraded"] is True
    assert payload["degradedReason"] == "postgresql_unavailable"
    assert payload["total"] == 1  # 内存缓冲兜底可见

    # 内存模式不是降级
    memory_only = CoreOperationLogService()
    memory_only.record(action="mem.event", module="ai", actor="u-1")
    assert memory_only.query(module="ai")["degraded"] is False


def test_oplog_query_sorting_whitelist_fallback_and_pagination() -> None:
    svc = CoreOperationLogService()
    svc.record(action="b.action", module="zeta", actor="u-b", actor_name="Bravo", ip="10.0.0.2")
    svc.record(
        action="a.action",
        module="alpha",
        actor="u-a",
        actor_name="Alpha",
        status="failure",
        ip="10.0.0.1",
    )
    svc.record(action="c.action", module="beta", actor="u-c", actor_name="Charlie", ip="10.0.0.3")

    default = svc.query()
    assert [item["action"] for item in default["items"]] == [
        "c.action",
        "a.action",
        "b.action",
    ]

    asc = svc.query(sort_by="action", sort_dir="asc")
    assert [item["action"] for item in asc["items"]] == ["a.action", "b.action", "c.action"]
    desc = svc.query(sort_by="action", sort_dir="desc")
    assert [item["action"] for item in desc["items"]] == ["c.action", "b.action", "a.action"]
    by_module = svc.query(sort_by="module", sort_dir="asc")
    assert [item["module"] for item in by_module["items"]] == ["alpha", "beta", "zeta"]
    by_actor = svc.query(sort_by="actor", sort_dir="asc")
    assert [item["actorName"] for item in by_actor["items"]] == ["Alpha", "Bravo", "Charlie"]
    by_ip = svc.query(sort_by="ip", sort_dir="desc")
    assert [item["ip"] for item in by_ip["items"]] == ["10.0.0.3", "10.0.0.2", "10.0.0.1"]

    # 排序在分页切片之前：逐页拼接与整表升序一致。
    pages = [svc.query(sort_by="action", sort_dir="asc", page=page, page_size=1) for page in (1, 2, 3)]
    assert [item["action"] for page in pages for item in page["items"]] == [
        "a.action",
        "b.action",
        "c.action",
    ]

    # 白名单外的 sort_by 整体回落默认排序，非法 sort_dir 回落默认方向（desc）。
    fallback = svc.query(sort_by="action; DROP TABLE core_operation_logs", sort_dir="asc")
    assert [item["id"] for item in fallback["items"]] == [item["id"] for item in default["items"]]
    bad_dir = svc.query(sort_by="action", sort_dir="sideways")
    assert [item["action"] for item in bad_dir["items"]] == ["c.action", "b.action", "a.action"]


@pytest.mark.asyncio
async def test_oplog_anonymous_logout_does_not_kill_sessions() -> None:
    """匿名 logout 既不能伪造 u-admin 记录，也不能把最近登录的会话踢下线。"""
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as anon:
        await _login(admin, "admin@admin.com", ADMIN_PWD)
        resp = await anon.post("/api/v1/auth/logout")
        assert resp.status_code == 200
        assert (await anon.post("/api/v1/auth/logout")).json()["loggedOut"] is False
        # 已登录的管理员会话必须不受影响
        assert (await admin.get("/api/v1/auth/me")).status_code == 200

        rows = (await admin.get("/api/v1/security/oplogs", params={"page_size": 50})).json()["items"]
        anon_logout = [row for row in rows if row["action"] == "auth.logout"]
        assert anon_logout, "匿名登出也要留痕"
        assert anon_logout[0]["actor"] == "anonymous"
        assert anon_logout[0]["actorName"] == ""


def test_oplog_time_range_normalizes_timezone_offsets() -> None:
    """时间边界必须按时刻比较：+08:00 / Z / +00:00 三种写法指向同一时刻都要命中。"""
    from datetime import datetime, timedelta, timezone

    svc = CoreOperationLogService()
    row = svc.record(action="tz.check", module="platform", actor="u-1")
    ts = datetime.fromisoformat(row["ts"])

    shifted = ts.astimezone(timezone(timedelta(hours=8))).isoformat()
    assert svc.query(module="platform", start=shifted)["total"] == 1, "+08:00 下界必须命中同一时刻"
    assert svc.query(module="platform", end=shifted)["total"] == 1

    z_form = ts.isoformat().replace("+00:00", "Z")
    assert svc.query(module="platform", start=z_form)["total"] == 1, "Z 后缀下界必须命中"

    # 未来时刻用 +08:00 表示也必须正确判空（不能因字符串比较误判为"在过去"）
    future = (ts + timedelta(hours=1)).astimezone(timezone(timedelta(hours=8))).isoformat()
    assert svc.query(module="platform", start=future)["total"] == 0


def test_oplog_persists_to_postgres_and_survives_restart(postgres_test_dsn: str) -> None:
    pytest.importorskip("wharttest_services.pg_driver")
    from wharttest_services.pg_driver import PostgresWireConnection

    app = create_app(database_url=postgres_test_dsn)
    with AsgiTestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login", json={"email": "admin@admin.com", "password": ADMIN_PWD}
        )
        assert login.status_code == 200
        put = client.put("/api/v1/system/config", json={"theme": "dark"})
        assert put.status_code == 200

        # 真实表里有行
        with PostgresWireConnection(postgres_test_dsn) as conn:
            rows = conn.execute("SELECT actor, module, action FROM core_operation_logs")
        assert any(row["action"] == "PUT /api/v1/system/config" for row in rows)
        assert any(row["action"] == "auth.login" for row in rows)

        # API 与表同形（camelCase）
        api_rows = client.get("/api/v1/security/oplogs").json()["items"]
        assert api_rows and {"id", "tenantId", "actorName", "statusCode"} <= set(api_rows[0])

    # 重启后操作日志仍在（不依赖 pickle 快照）
    with AsgiTestClient(create_app(database_url=postgres_test_dsn)) as client2:
        assert client2.post(
            "/api/v1/auth/login", json={"email": "admin@admin.com", "password": ADMIN_PWD}
        ).status_code == 200
        data = client2.get("/api/v1/security/oplogs", params={"page_size": 50}).json()
        actions = {item["action"] for item in data["items"]}
        assert "PUT /api/v1/system/config" in actions


def test_oplog_postgres_query_filters_and_drain_recovery(postgres_test_dsn: str) -> None:
    """PG 查询路径的过滤/分页/通配符转义，以及 PG 故障恢复后缓冲自动回补。"""
    from wharttest_services.persistence import CORE_SCHEMA_DDL
    from wharttest_services.pg_driver import PostgresWireConnection

    # 该 fixture 建的是全新空库：先执行基座 DDL 建出 core_operation_logs。
    with PostgresWireConnection(postgres_test_dsn) as conn:
        conn.executescript(CORE_SCHEMA_DDL)
        before = conn.execute("SELECT COUNT(*) AS cnt FROM core_operation_logs")[0]["cnt"]
    assert before == 0

    svc = CoreOperationLogService()
    # 模拟 PG 故障期：DSN 指向不存在的库 → 写失败退避，行落入内存缓冲
    svc._dsn = postgres_test_dsn.rsplit("/", 1)[0] + "/wharttest_missing_db"
    svc.record(action="outage.event", module="ai", actor="u-out", actor_name="故障期")
    svc.record(action="pct%wild", module="ai", actor="u-out")
    assert svc.query()["total"] == 2  # PG 不可用时内存路径兜底可见
    with PostgresWireConnection(postgres_test_dsn) as conn:
        still = conn.execute("SELECT COUNT(*) AS cnt FROM core_operation_logs")[0]["cnt"]
    assert still == 0, "故障期行不应落表"

    # 恢复：DSN 修好 → 首次 query 前自动 flush 缓冲，行进入 PG 且缓冲清空
    svc._dsn = postgres_test_dsn
    svc._write_retry_after = svc._read_retry_after = 0.0  # 退避窗口到期
    flushed = svc.query(module="ai")
    assert flushed["total"] == 2, "缓冲行应已回补进 PG 并可查"
    assert svc._buffer == [], "回补成功后缓冲必须清空"
    with PostgresWireConnection(postgres_test_dsn) as conn:
        after = conn.execute("SELECT COUNT(*) AS cnt FROM core_operation_logs")[0]["cnt"]
    assert after == 2

    # ILIKE 通配符按字面匹配：% 不再是通配符
    literal = svc.query(keyword="%wild")
    assert literal["total"] == 1
    assert literal["items"][0]["action"] == "pct%wild"
    # 分页：page_size=1 时两页各一条且不同
    paged = svc.query(module="ai", page=1, page_size=1)
    assert paged["total"] == 2 and len(paged["items"]) == 1
    page2 = svc.query(module="ai", page=2, page_size=1)
    assert len(page2["items"]) == 1
    assert page2["items"][0]["id"] != paged["items"][0]["id"]
    # 翻过最后一页：页查询返回空行，总数仍按精确 COUNT 报出
    beyond = svc.query(module="ai", page=50, page_size=1)
    assert beyond["total"] == 2 and beyond["items"] == []
    # 状态过滤（PG 路径）
    svc.record(action="outage.failed", module="ai", actor="u-out", status="failure", status_code=500)
    assert svc.query(module="ai", status="failure")["total"] == 1

    # 排序白名单在 PG 路径同样生效：双向、分页前排序、非法值回落默认时间倒序。
    sorted_asc = svc.query(module="ai", sort_by="action", sort_dir="asc", page_size=10)
    sorted_actions = [item["action"] for item in sorted_asc["items"]]
    assert sorted_actions == sorted(sorted_actions)
    sorted_desc = svc.query(module="ai", sort_by="action", sort_dir="desc", page_size=10)
    assert [item["action"] for item in sorted_desc["items"]] == list(reversed(sorted_actions))
    first_page = svc.query(module="ai", sort_by="action", sort_dir="asc", page=1, page_size=1)
    second_page = svc.query(module="ai", sort_by="action", sort_dir="asc", page=2, page_size=1)
    assert first_page["items"][0]["action"] == sorted_actions[0]
    assert second_page["items"][0]["action"] == sorted_actions[1]
    fallback_pg = svc.query(module="ai", sort_by="notAField", sort_dir="asc", page_size=10)
    default_pg = svc.query(module="ai", sort_by="ts", sort_dir="desc", page_size=10)
    assert [item["id"] for item in fallback_pg["items"]] == [
        item["id"] for item in default_pg["items"]
    ]

    # 读路径的数据级错误不能冻结写入：NUL 与越界页码在入口就被清洗 / 夹紧，
    # 查询正常返回、不进入任何退避，随后的写入照常落库。
    assert svc.query(keyword="x\x00")["degraded"] is False
    assert svc.query(page=10**20, page_size=200)["degraded"] is False
    assert svc._write_retry_after == svc._read_retry_after == 0.0
    svc.record(action="after.bad.read", module="ai", actor="u-out")
    assert svc._buffer == [] and svc.query(action="after.bad.read")["total"] == 1
    svc.close()


def test_oplog_pg_total_estimate_threshold_and_filtered_exact(
    postgres_test_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实 PG 上钉住总数策略：无筛选大表走 reltuples 估算（>= 门槛），未统计过/有筛选走精确 COUNT。

    背景：列表查询曾把 COUNT(*) OVER() 并进页查询——窗口总数要求 PG 先物化全部命中行，
    测试环境的表长大后每天都撞 2 秒语句超时、整页降级（2026-12-21 排查结论）。
    """
    import wharttest_services.oplogs as oplogs_module
    from wharttest_services.persistence import CORE_SCHEMA_DDL
    from wharttest_services.pg_driver import PostgresWireConnection

    # 该 fixture 建的是全新空库：先执行基座 DDL 建出 core_operation_logs。
    with PostgresWireConnection(postgres_test_dsn) as conn:
        conn.executescript(CORE_SCHEMA_DDL)
    svc = CoreOperationLogService()
    svc._dsn = postgres_test_dsn
    try:
        for index in range(3):
            svc.record(action=f"est.{index}", module="ai", actor="u-est")
        with PostgresWireConnection(postgres_test_dsn) as conn:
            conn.execute("ANALYZE core_operation_logs")

        # 真实估算 SQL 的形状与接线：门槛压到 0，任何统计过的估算值都直接采用。
        monkeypatch.setattr(oplogs_module, "_EXACT_COUNT_MAX_ROWS", 0)
        assert svc.query()["total"] == 3, "ANALYZE 后的 reltuples 在 3 行的表上就是精确值"
        assert svc.query()["degraded"] is False

        # 门槛语义：估算达到门槛才采用。
        monkeypatch.setattr(oplogs_module, "_EXACT_COUNT_MAX_ROWS", 200_000)
        monkeypatch.setattr(
            oplogs_module.CoreOperationLogService, "_pg_estimate_total", staticmethod(lambda _conn: 999_999)
        )
        assert svc.query()["total"] == 999_999

        # 有筛选必须精确计数，且根本不发起估算查询。
        def _no_estimate(_conn: object) -> int:
            raise AssertionError("有筛选不得发起估算查询")

        monkeypatch.setattr(oplogs_module.CoreOperationLogService, "_pg_estimate_total", staticmethod(_no_estimate))
        assert svc.query(module="ai")["total"] == 3
    finally:
        svc.close()


def test_oplog_deep_page_scan_plan_picks_cheaper_end() -> None:
    """深翻页从跳过行数更少的一端扫描：最后一页 O(page_size)，越界页为空窗口（WHTEST-2581）。"""
    from wharttest_services.page_scan import page_scan_plan

    # 第 1 页永远从最新端扫描，浅层页与旧 OFFSET 分页行为一致。
    assert page_scan_plan(100, 1, 20) == (False, 20, 0)
    assert page_scan_plan(3, 1, 20) == (False, 20, 0)
    # 100 行第 4 页：从最老端只跳 20 行 < 最新端 60 行，改从最老端扫描。
    assert page_scan_plan(100, 4, 20) == (True, 20, 20)
    # 100 行第 5 页（最后一页）：最老端 OFFSET 0。
    assert page_scan_plan(100, 5, 20) == (True, 20, 0)
    # 尾部残页（105 行第 6 页 = 最老 5 条）；窗口越过最老端按余量截短。
    assert page_scan_plan(105, 6, 20) == (True, 5, 0)
    # 整页越界（100 行第 6 页）= 空 LIMIT，等价于翻过最后一页。
    assert page_scan_plan(100, 6, 20) == (True, 0, 0)
    # page_size=1 的小表：第 2 页即最后一页；翻到第 50 页为空。
    assert page_scan_plan(2, 2, 1) == (True, 1, 0)
    assert page_scan_plan(2, 50, 1) == (True, 0, 0)
    # 中点两侧各取更便宜的一端：40 行第 1 页最新端、第 2 页最老端。
    assert page_scan_plan(40, 1, 20) == (False, 20, 0)
    assert page_scan_plan(40, 2, 20) == (True, 20, 0)


def test_oplog_postgres_last_page_scans_from_oldest_end(postgres_test_dsn: str) -> None:
    """深翻页从最老端扫描后，最后一页返回真实的最早记录且逐页拼接无缝（WHTEST-2581）。

    背景：OFFSET 深翻页要逐行跳过 ≈ 全表行数，几十万行的大表上「切到最后一页」必然
    撞 2 秒语句超时、整页读取降级（测试环境 2026-12-23 报单）。
    """
    from wharttest_services.persistence import CORE_SCHEMA_DDL
    from wharttest_services.pg_driver import PostgresWireConnection

    # 该 fixture 建的是全新空库：先执行基座 DDL 建出 core_operation_logs。
    with PostgresWireConnection(postgres_test_dsn) as conn:
        conn.executescript(CORE_SCHEMA_DDL)
    svc = CoreOperationLogService()
    svc._dsn = postgres_test_dsn
    try:
        total = 45
        ids: list[str] = []
        for index in range(total):
            ids.append(svc.record(action=f"walk.{index:02d}", module="ai", actor="u-walk")["id"])
        # created_at 统一改写成与创建序一致的离散时刻，钉死时间序，不依赖时钟粒度。
        with PostgresWireConnection(postgres_test_dsn) as conn:
            for index, row_id in enumerate(ids):
                conn.execute(
                    "UPDATE core_operation_logs SET created_at = ? WHERE id = ?",
                    (f"2026-01-01T00:{index // 60:02d}:{index % 60:02d}+00:00", row_id),
                )

        page_size = 20
        first = svc.query(module="ai", page=1, page_size=page_size)
        middle = svc.query(module="ai", page=2, page_size=page_size)
        last = svc.query(module="ai", page=3, page_size=page_size)
        beyond = svc.query(module="ai", page=4, page_size=page_size)
        assert first["total"] == total and len(first["items"]) == page_size
        assert len(middle["items"]) == page_size
        assert len(last["items"]) == 5, "最后一页是尾部残页（45 = 20 + 20 + 5）"
        assert beyond["items"] == [] and beyond["total"] == total
        # 逐页拼接 = 创建序的反序（最新在前），无重复无缺口；最后一页正是最老的 5 条。
        walked = [item["id"] for item in (*first["items"], *middle["items"], *last["items"])]
        assert walked == list(reversed(ids))
        assert [item["id"] for item in last["items"]] == list(reversed(ids[:5]))

        # 非时间列排序同样从更便宜的一端扫描：action 正序的最后一页是最大 5 个（正序呈现）。
        asc_tail = svc.query(module="ai", sort_by="action", sort_dir="asc", page=3, page_size=page_size)
        assert [item["action"] for item in asc_tail["items"]] == [
            "walk.40",
            "walk.41",
            "walk.42",
            "walk.43",
            "walk.44",
        ]
        desc_tail = svc.query(module="ai", sort_by="action", sort_dir="desc", page=3, page_size=page_size)
        assert [item["action"] for item in desc_tail["items"]] == [
            "walk.04",
            "walk.03",
            "walk.02",
            "walk.01",
            "walk.00",
        ]
    finally:
        svc.close()
