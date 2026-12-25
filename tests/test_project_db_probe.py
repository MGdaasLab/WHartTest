"""环境数据库连接探测（``db_probe``）：失败分类、DSN 转义、驱动缺失的确定性结论——全程不联网。

真实连接的行为属于驱动的单测边界：这里把 ``PostgresWireConnection`` / ``pymysql`` 换成假件，
只验证 ``probe_database`` 自己的分支（形状兜底、异常到 reason 的映射、连接后必关闭、
凭据经 RFC 3986 转义进 DSN）。
"""

from __future__ import annotations

import socket
import sys
import types
from urllib.parse import unquote, urlsplit

import pytest
from wharttest_services.project_config import db_probe
from wharttest_services.project_config.db_probe import probe_database

CONFIG = {
    "type": "postgresql",
    "host": "db.internal",
    "port": 5432,
    "database": "app",
    "schema": "public",
    "secretId": "sdb-x",
}


class _FakeWire:
    """PostgresWireConnection 假件：记录 DSN 与 timeout，close 可断言。"""

    instances: list[_FakeWire] = []

    def __init__(self, dsn: str, timeout: float = 10.0) -> None:
        self.dsn = dsn
        self.timeout = timeout
        self.closed = False
        _FakeWire.instances.append(self)

    def close(self) -> None:
        self.closed = True


def test_probe_rejects_unsupported_and_bad_shapes() -> None:
    """Oracle / SQL Server 与数据库钩子同一口径确定性不支持；缺主机 / 坏端口是兜底 error，不抛异常。"""
    assert probe_database({**CONFIG, "type": "oracle"}, username="u", password="p")["reason"] == (
        "unsupported"
    )
    assert probe_database({**CONFIG, "type": "sqlserver"}, username="u", password="p")["reason"] == (
        "unsupported"
    )
    no_host = probe_database({**CONFIG, "host": ""}, username="u", password="p")
    assert no_host["ok"] is False and no_host["reason"] == "error"
    bad_port = probe_database({**CONFIG, "port": 70000}, username="u", password="p")
    assert bad_port["ok"] is False and bad_port["reason"] == "error"


def test_probe_postgresql_success_dsn_and_close(monkeypatch: pytest.MonkeyPatch) -> None:
    """成功：连接 + 认证即验证，连接对象必须关闭；DSN 各段 RFC 3986 转义（凭据含空格 / @ / : 不破坏解析）。"""
    _FakeWire.instances = []
    monkeypatch.setattr(db_probe, "PostgresWireConnection", _FakeWire)
    result = probe_database(CONFIG, username="db user", password="p@ss:word", timeout=3.5)
    assert result["ok"] is True and result["reason"] is None and result["detail"] is None
    assert isinstance(result["latencyMs"], int)
    wire = _FakeWire.instances[-1]
    assert wire.closed is True and wire.timeout == 3.5
    parts = urlsplit(wire.dsn)
    assert parts.hostname == "db.internal" and parts.port == 5432
    assert unquote(parts.username) == "db user"
    assert unquote(parts.password) == "p@ss:word"
    assert unquote(parts.path) == "/app"


@pytest.mark.parametrize(
    ("raised", "reason"),
    [
        (TimeoutError(), "timeout"),
        (TimeoutError(), "timeout"),
        (socket.gaierror(8, "nodename nor servname provided"), "dns"),
        (ConnectionRefusedError(), "connect"),
        (ConnectionError("PostgreSQL connection closed unexpectedly"), "connect"),
        (
            RuntimeError('PostgreSQL startup error: FATAL | 28P01 | password authentication failed for user "u"'),
            "auth",
        ),
        (RuntimeError('PostgreSQL startup error: FATAL | 3D000 | database "app" does not exist'), "error"),
    ],
)
def test_probe_postgresql_failure_classification(
    monkeypatch: pytest.MonkeyPatch, raised: Exception, reason: str
) -> None:
    """pg_driver 的异常到 reason 的映射：超时 / DNS / 连接 / 认证（SQLSTATE 28P01、28000）/ 兜底 error。"""

    def _raise(dsn: str, timeout: float = 10.0) -> None:
        raise raised

    monkeypatch.setattr(db_probe, "PostgresWireConnection", _raise)
    result = probe_database(CONFIG, username="u", password="p")
    assert result["ok"] is False
    assert result["reason"] == reason


class _OperationalError(Exception):
    pass


def _install_fake_pymysql(monkeypatch: pytest.MonkeyPatch, connect: object) -> dict:
    """把假 pymysql 塞进 sys.modules（与 api-testing 数据库钩子用例同一手法）。"""
    captured: dict = {}
    fake_err = types.ModuleType("pymysql.err")
    fake_err.OperationalError = _OperationalError  # type: ignore[attr-defined]
    fake_pymysql = types.ModuleType("pymysql")
    fake_pymysql.err = fake_err  # type: ignore[attr-defined]
    fake_pymysql.connect = connect  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pymysql", fake_pymysql)
    monkeypatch.setitem(sys.modules, "pymysql.err", fake_err)
    return captured


def test_probe_mysql_success_and_close(monkeypatch: pytest.MonkeyPatch) -> None:
    """成功：connect_timeout 取整传参，连接即验证并关闭。"""
    closed = {"value": False}

    class _Conn:
        def close(self) -> None:
            closed["value"] = True

    captured = _install_fake_pymysql(
        monkeypatch, lambda **kwargs: (captured.update(kwargs), _Conn())[1]
    )
    result = probe_database(
        {**CONFIG, "type": "mysql"}, username="root", password="pw", timeout=3.5
    )
    assert result["ok"] is True
    assert captured["host"] == "db.internal" and captured["port"] == 5432
    assert (captured["user"], captured["password"], captured["database"]) == ("root", "pw", "app")
    assert captured["connect_timeout"] == 3
    assert closed["value"] is True


@pytest.mark.parametrize(
    ("args", "reason"),
    [
        ((1045, "Access denied for user 'u'"), "auth"),
        ((2003, "Can't connect to MySQL server on 'db.internal'"), "connect"),
        ((2003, "Can't connect to MySQL server (timed out)"), "timeout"),
        ((1049, "Unknown database 'app'"), "error"),
    ],
)
def test_probe_mysql_operational_error_classification(
    monkeypatch: pytest.MonkeyPatch, args: tuple, reason: str
) -> None:
    """pymysql 的 OperationalError 按错误码分类；2003 消息带 timed out 判超时。"""

    def _raise(**kwargs: object) -> None:
        raise _OperationalError(*args)

    _install_fake_pymysql(monkeypatch, _raise)
    result = probe_database({**CONFIG, "type": "mysql"}, username="u", password="p")
    assert result["ok"] is False
    assert result["reason"] == reason
    assert args[1] in result["detail"]


def test_probe_mysql_missing_driver_is_deterministic(monkeypatch: pytest.MonkeyPatch) -> None:
    """PyMySQL 缺失是明确的探测结论 driver_missing，不是静默失败也不是异常。"""
    monkeypatch.setitem(sys.modules, "pymysql", None)
    result = probe_database({**CONFIG, "type": "mysql"}, username="u", password="p")
    assert result["ok"] is False
    assert result["reason"] == "driver_missing"
    assert result["detail"] is None
