"""环境数据库连接探测（「测试连接」）：一次真实连接 + 认证握手，立即断开。

纯阻塞 IO：服务层必须经 ``asyncio.to_thread`` 调用，绝不进事件循环。账号密码由服务层按
``resolve_environment_runtime`` 同一条路径从密钥解出后传入，本模块只见明文凭据、不碰密钥存储，
也绝不把凭据拼进任何返回值。

- PostgreSQL 走平台自带的纯 Python wire 客户端（``pg_driver.PostgresWireConnection``），
  连接 + 认证握手完成即验证了「主机可达、端口正确、账号密码可用、库存在」，不发业务查询；
- MySQL 懒加载 PyMySQL（纯 Python，随控制面依赖安装），连接参数带 ``connect_timeout``；
- Oracle / SQL Server 与 api-testing 数据库钩子同一口径：不支持，确定性回报 ``unsupported``。

结果 ``{ok, latencyMs, reason, detail}``：失败是探测结论（HTTP 200 返回），不是业务错误——
``reason`` ∈ ``unsupported`` / ``driver_missing`` / ``timeout`` / ``dns`` / ``connect`` / ``auth`` / ``error``；
``detail`` 是驱动的原始错误文本（只含主机 / 端口 / 服务端消息，服务端认证失败消息可能回显
用户名、但绝不含密码），前端只在兜底的 ``error`` 档展示它。项目出网白名单不拦数据库连接：
与数据库钩子同一行为（executor 的 outbound 守卫只管 HTTP 发送），环境管理权限（manage）是唯一的门。
"""

from __future__ import annotations

import socket
import time
from typing import Any
from urllib.parse import quote

from wharttest_services.pg_driver import PostgresWireConnection

SUPPORTED_TYPES = ("postgresql", "mysql")
DEFAULT_TIMEOUT_SECONDS = 8.0
# 驱动错误原文随探测结论返回，限个单行长度防长堆栈刷屏。
_MAX_DETAIL_CHARS = 300


class _ProbeFailure(Exception):
    """探测失败的内部载体：reason 是结论档位，detail 是可展示的驱动原文（可为空）。"""

    def __init__(self, reason: str, detail: str | None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


def _short_detail(text: str) -> str:
    """驱动错误压成单行短文本：去换行、限长。错误文本可能含主机与端口，不含凭据。"""
    collapsed = " ".join(str(text).split())
    return collapsed[:_MAX_DETAIL_CHARS]


def probe_database(
    config: dict[str, Any],
    *,
    username: str,
    password: str,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """按配置真实连接一次数据库，返回 ``{ok, latencyMs, reason, detail}``。

    ``config`` 是环境 ``database`` 的结构化配置（``type`` / ``host`` / ``port`` / ``database``），
    形状已由服务层 ``_clean_database`` 校验过；这里对缺字段仍做确定性兜底，不抛业务错误。
    """
    kind = str(config.get("type") or "").strip().lower()
    host = str(config.get("host") or "").strip()
    database = str(config.get("database") or "").strip()
    raw_port = config.get("port")
    try:
        port = int(raw_port)
    except (TypeError, ValueError):
        port = 0
    if kind not in SUPPORTED_TYPES:
        return _failure(0, "unsupported", None)
    if not host or not database or not 1 <= port <= 65535:
        return _failure(0, "error", "数据库配置缺少主机、端口或库名")
    started = time.perf_counter()
    try:
        if kind == "postgresql":
            _probe_postgresql(host, port, database, username, password, timeout)
        else:
            _probe_mysql(host, port, database, username, password, timeout)
    except _ProbeFailure as exc:
        return _failure(round((time.perf_counter() - started) * 1000), exc.reason, exc.detail)
    return {
        "ok": True,
        "latencyMs": round((time.perf_counter() - started) * 1000),
        "reason": None,
        "detail": None,
    }


def _failure(latency_ms: int, reason: str, detail: str | None) -> dict[str, Any]:
    return {"ok": False, "latencyMs": latency_ms, "reason": reason, "detail": detail}


def _probe_postgresql(
    host: str, port: int, database: str, username: str, password: str, timeout: float
) -> None:
    """连接 + 认证握手即验证；DSN 各段按 RFC 3986 转义（凭据里可能有 @ / : 等保留字符）。"""
    host_part = f"[{host}]" if ":" in host and not host.startswith("[") else host
    dsn = (
        f"postgresql://{quote(username, safe='')}:{quote(password, safe='')}"
        f"@{host_part}:{port}/{quote(database, safe='')}"
    )
    try:
        conn = PostgresWireConnection(dsn, timeout=timeout)
    except TimeoutError as exc:  # socket.timeout 是 TimeoutError 的别名
        raise _ProbeFailure("timeout", None) from exc
    except socket.gaierror as exc:
        raise _ProbeFailure("dns", _short_detail(exc)) from exc
    except ConnectionError as exc:
        raise _ProbeFailure("connect", _short_detail(exc)) from exc
    except RuntimeError as exc:
        # pg_driver 把服务端 ErrorResponse 与认证失败都抛成 RuntimeError，消息里带 SQLSTATE（C 字段）。
        message = str(exc)
        if "28P01" in message or "28000" in message:
            raise _ProbeFailure("auth", _short_detail(message)) from exc
        raise _ProbeFailure("error", _short_detail(message)) from exc
    else:
        conn.close()


def _probe_mysql(
    host: str, port: int, database: str, username: str, password: str, timeout: float
) -> None:
    """PyMySQL 懒加载：驱动缺失是明确的探测结论（driver_missing），不是静默失败。"""
    try:
        import pymysql
    except ImportError as exc:
        raise _ProbeFailure("driver_missing", None) from exc
    seconds = max(1, int(timeout))
    try:
        conn = pymysql.connect(
            host=host,
            port=port,
            user=username,
            password=password,
            database=database,
            connect_timeout=seconds,
            read_timeout=seconds,
            write_timeout=seconds,
            charset="utf8mb4",
        )
    except pymysql.err.OperationalError as exc:
        code = exc.args[0] if exc.args else 0
        text = _short_detail(exc.args[-1] if len(exc.args) > 1 else exc)
        if code in (1045, 1698):
            raise _ProbeFailure("auth", text) from exc
        if code in (2002, 2003):
            lowered = text.lower()
            if "timed out" in lowered or "timeout" in lowered:
                raise _ProbeFailure("timeout", text) from exc
            raise _ProbeFailure("connect", text) from exc
        raise _ProbeFailure("error", text) from exc
    except TimeoutError as exc:
        raise _ProbeFailure("timeout", None) from exc
    except OSError as exc:
        raise _ProbeFailure("connect", _short_detail(exc)) from exc
    else:
        conn.close()
