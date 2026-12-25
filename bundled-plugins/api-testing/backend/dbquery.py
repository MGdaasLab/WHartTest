"""Database hook execution for the API Testing plugin: one statement against the
environment's database (the project's 数据库密钥引用, resolved and decrypted by the host).

Drivers are imported lazily and declared in the manifest's ``requires.packages``
(psycopg for PostgreSQL, PyMySQL for MySQL) — a missing dependency is a clear runtime
error, never a silent skip: a skipped precondition would fake a pass. Oracle / SQL Server
are reported as unsupported. This module is pure driver I/O: SQL rendering and the
result-to-variable mapping live in the executor.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from datetime import time as time_of_day
from decimal import Decimal
from typing import Any

SUPPORTED_TYPES = ("postgresql", "mysql")
DEFAULT_TIMEOUT_MS = 10_000
MAX_SQL_CHARS = 20_000
# One hook result travels inside the stored request/result row: keep it bounded.
MAX_ROWS = 500
MAX_CELL_CHARS = 2_000


class SqlHookError(Exception):
    """A database hook failed (config, driver, connection or statement error)."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class SqlHookCancelled(SqlHookError):
    """The hook was interrupted by cancellation — distinct from a real failure so the
    executor can record a cancelled row instead of an error one (WHTEST-1717)."""

    def __init__(self) -> None:
        super().__init__("执行已取消。")


def _cell(value: Any) -> str:
    """One result cell as the string a variable / JSON result carries."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (datetime, date, time_of_day)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<binary {len(value)} bytes>"
    if isinstance(value, (dict, list)):
        try:
            return json.dumps(value, ensure_ascii=False, default=str)[:MAX_CELL_CHARS]
        except (TypeError, ValueError):
            return str(value)
    return str(value)[:MAX_CELL_CHARS]


def _require_config(db: Any) -> dict[str, Any]:
    if not isinstance(db, dict):
        raise SqlHookError("当前环境没有配置数据库（数据库密钥引用），无法执行数据库钩子。")
    kind = str(db.get("type") or "").strip().lower()
    if kind not in SUPPORTED_TYPES:
        raise SqlHookError(
            f"数据库类型 {kind or '（空）'} 暂不支持：数据库钩子当前支持 PostgreSQL 与 MySQL。"
        )
    host = str(db.get("host") or "").strip()
    database = str(db.get("database") or "").strip()
    if not host or not database:
        raise SqlHookError("环境数据库配置缺少主机或库名，无法连接。")
    return db


def _walk_placeholders(sql: str, *, convert: bool) -> tuple[str, int]:
    """遍历语句统计 / 转换 ``?`` 占位符（WHTEST-1712/1714/1718）。

    以下位置的 ``?`` 不是参数位、也不被转换：单引号字面量（``''`` 转义、MySQL 的
    ``\\'`` 反斜杠转义）、双引号（标识符 / MySQL 字符串，``""`` 与 ``\\"`` 转义）、
    ``--`` 行注释与 ``/* */`` 块注释。``??`` 是字面问号的转义——PG 的 jsonb ``?``
    运算符写 ``??`` 就能通过。``convert=True`` 时同时产出 DBAPI 形态：字面 ``%`` 全部
    转义成 ``%%``（LIKE / DATE_FORMAT，WHTEST-1705/1709），字面量外的 ``?`` 换 ``%s``，
    ``??`` 换回一个 ``?``；``convert=False`` 时原样返回。
    """
    out: list[str] = []
    total = 0
    state = "code"  # code | single | double | line_comment | block_comment
    index = 0
    length = len(sql)
    while index < length:
        char = sql[index]
        nxt = sql[index + 1] if index + 1 < length else ""
        if state == "code":
            if char == "'":
                state = "single"
                out.append(char)
            elif char == '"':
                state = "double"
                out.append(char)
            elif char == "-" and nxt == "-":
                state = "line_comment"
                out.append(char)
                index += 1
                out.append(nxt if convert else nxt)
            elif char == "/" and nxt == "*":
                state = "block_comment"
                out.append(char)
                index += 1
                out.append(nxt if convert else nxt)
            elif char == "?":
                if nxt == "?":
                    out.append("?")
                    index += 2
                    continue
                total += 1
                out.append("%s" if convert else "?")
            else:
                out.append("%%" if (convert and char == "%") else char)
        elif state == "single":
            if char == "'" and nxt == "'":
                out.append("''")
                index += 2
                continue
            if char == "\\" and nxt:
                out.append(char)
                out.append("%%" if (convert and nxt == "%") else nxt)
                index += 2
                continue
            if char == "'":
                state = "code"
            out.append("%%" if (convert and char == "%") else char)
        elif state == "double":
            if char == '"' and nxt == '"':
                out.append('""')
                index += 2
                continue
            if char == "\\" and nxt:
                out.append(char)
                out.append("%%" if (convert and nxt == "%") else nxt)
                index += 2
                continue
            if char == '"':
                state = "code"
            out.append("%%" if (convert and char == "%") else char)
        elif state == "line_comment":
            if char == "\n":
                state = "code"
            out.append(char)
        else:  # block_comment
            if char == "*" and nxt == "/":
                out.append("*/" if convert else "*/")
                index += 2
                state = "code"
                continue
            out.append(char)
        index += 1
    return "".join(out), total


def count_placeholders(sql: str) -> int:
    return _walk_placeholders(sql, convert=False)[1]


def to_paramstyle(sql: str) -> str:
    """DBAPI ``%s`` 化（只在带参数执行时调用——无参数的语句一个字符都不动）。"""
    return _walk_placeholders(sql, convert=True)[0]


def run_query(
    db: dict[str, Any], sql: str, timeout_ms: int, params: list[str] | None = None
) -> dict[str, Any]:
    """Execute one statement (``?`` placeholders bound to ``params``); returns
    ``{columns, rows, rowCount, affected, truncated}``.

    Bound values never enter the statement text — that is the injection boundary
    (WHTEST-1700). The user-facing placeholder is ``?`` because ``%`` collides with
    DATE_FORMAT / LIKE literals (WHTEST-1705/1706); each driver gets its own paramstyle
    conversion here, counting placeholders only outside string literals (WHTEST-1712).
    One statement per hook: multi-statement scripts are the driver's syntax error, so a
    later statement's failure can never stay invisible (WHTEST-1703). The connect and
    statement phases share one timeout budget (WHTEST-1707) instead of each capping
    independently at 2–3× the caller's allowance.
    ``rows`` are ``{column: cell}`` dicts capped at ``MAX_ROWS``; a non-SELECT keeps
    ``rows`` empty and reports the affected count.
    """
    db = _require_config(db)
    sql = str(sql or "").strip()
    if not sql:
        raise SqlHookError("SQL 语句为空。")
    if len(sql) > MAX_SQL_CHARS:
        raise SqlHookError(f"SQL 过长（上限 {MAX_SQL_CHARS} 字符）。")
    bound = [str(value) for value in (params or [])]
    placeholders = count_placeholders(sql)
    if placeholders != len(bound):
        raise SqlHookError(
            f"占位符数量不一致：语句里有 {placeholders} 个 ?（字符串字面量里的 ? 不计），参数给了 {len(bound)} 个。"
        )
    timeout_seconds = max(2, min(int(timeout_ms or DEFAULT_TIMEOUT_MS), 60_000)) // 1000
    # 一份预算两段用（WHTEST-1707）：连接最多拿三分之一，剩下全给语句执行。
    connect_seconds = max(1, timeout_seconds // 3)
    exec_seconds = max(1, timeout_seconds - connect_seconds)
    kind = str(db.get("type") or "").strip().lower()
    if kind == "postgresql":
        return _run_postgres(db, sql, connect_seconds, exec_seconds, bound)
    return _run_mysql(db, sql, connect_seconds, exec_seconds, bound)


def _run_postgres(
    db: dict[str, Any], sql: str, connect_seconds: int, exec_seconds: int, params: list[str]
) -> dict[str, Any]:
    try:
        import psycopg
    except ImportError as exc:
        raise SqlHookError(
            "运行环境缺少 PostgreSQL 驱动（psycopg）：请重新准备插件环境后重试。"
        ) from exc
    # psycopg 的占位符是 %s，且带参数时字面 % 也要转义（WHTEST-1709）；无参数的语句
    # 原样执行（? 是合法的 jsonb 操作符，不该被动）。
    statement = to_paramstyle(sql) if params else sql
    try:
        with psycopg.connect(
            host=str(db.get("host") or "").strip(),
            port=int(db.get("port") or 5432),
            dbname=str(db.get("database") or "").strip(),
            user=str(db.get("username") or ""),
            password=str(db.get("password") or ""),
            connect_timeout=connect_seconds,
        ) as conn:
            with conn.cursor() as cursor:
                # Session-scoped statement timeout (its slice of the shared budget,
                # WHTEST-1707): a runaway query cannot hold the worker's only execution
                # thread past the hook's own budget.
                cursor.execute(f"SET statement_timeout = {exec_seconds * 1000}")
                # 环境数据库配置带的 schema 决定 search_path（WHTEST-1695）；sql.Identifier
                # 负责安全引用，schema 缺省时不碰会话默认。
                schema = str(db.get("schema") or "").strip()
                if schema:
                    from psycopg import sql as psql

                    cursor.execute(
                        psql.SQL("SET search_path TO {}, public").format(psql.Identifier(schema))
                    )
                cursor.execute(statement, params or None)
                result = _collect(cursor)
                # 显式提交：写语句立即落库，不依赖连接退出时的隐式提交语义（WHTEST-1713）。
                conn.commit()
                return result
    except SqlHookError:
        raise
    except Exception as exc:  # driver errors are business errors here (masked upstream)
        raise SqlHookError(_driver_message("PostgreSQL", exc)) from exc


def _run_mysql(
    db: dict[str, Any], sql: str, connect_seconds: int, exec_seconds: int, params: list[str]
) -> dict[str, Any]:
    try:
        import pymysql
        from pymysql.cursors import SSCursor
    except ImportError as exc:
        raise SqlHookError(
            "运行环境缺少 MySQL 驱动（PyMySQL）：请重新准备插件环境后重试。"
        ) from exc
    # pymysql 在客户端做参数插值：带参数时字面 % 要转义成 %%，字面量外的 ? 换成 %s
    # （WHTEST-1705/1712）；无参数的语句原样执行。
    statement = to_paramstyle(sql) if params else sql
    try:
        conn = pymysql.connect(
            host=str(db.get("host") or "").strip(),
            port=int(db.get("port") or 3306),
            user=str(db.get("username") or ""),
            password=str(db.get("password") or ""),
            database=str(db.get("database") or "").strip(),
            charset="utf8mb4",
            connect_timeout=connect_seconds,
            read_timeout=exec_seconds,
            write_timeout=exec_seconds,
            # 语句各自提交：钩子写完就生效，绝不能因为连接关闭把写语句静默回滚
            # （WHTEST-1692：affected 上报了成功，库里却什么都没有）。
            autocommit=True,
            # 不开 MULTI_STATEMENTS：一条钩子一条语句（WHTEST-1703），后续语句的错误
            # 不可以不可见地生效。
        )
    except Exception as exc:
        raise SqlHookError(_driver_message("MySQL", exc)) from exc
    try:
        # 流式游标（WHTEST-1719）：结果集按行取，行数上限之前不会把整包结果拉进
        # worker 内存；未读的剩余行随连接关闭丢弃（本钩子是这条连接的唯一语句）。
        with conn.cursor(SSCursor) as cursor:
            cursor.execute(statement, params or None)
            return _collect(cursor)
    except SqlHookError:
        raise
    except Exception as exc:
        raise SqlHookError(_driver_message("MySQL", exc)) from exc
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _collect(cursor: Any) -> dict[str, Any]:
    """Read one result set out of a live cursor."""
    if cursor.description is None:
        affected = int(cursor.rowcount or 0)
        return {"columns": [], "rows": [], "rowCount": 0, "affected": affected, "truncated": False}
    columns = [str(item[0]) for item in cursor.description]
    fetched = cursor.fetchmany(MAX_ROWS + 1)
    truncated = len(fetched) > MAX_ROWS
    rows = fetched[:MAX_ROWS]
    result_rows = [
        {columns[index]: _cell(value) for index, value in enumerate(row) if index < len(columns)}
        for row in rows
    ]
    return {
        "columns": columns,
        "rows": result_rows,
        "rowCount": len(result_rows),
        "affected": 0,
        "truncated": truncated,
    }


def _driver_message(kind: str, exc: Exception) -> str:
    text = str(exc).strip() or exc.__class__.__name__
    return f"{kind} 查询失败：{text[:500]}"
