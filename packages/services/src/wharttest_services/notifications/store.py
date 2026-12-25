"""通知持久化：渠道 / 规则 / 投递记录 / 个人偏好 / 平台策略五张表的 PostgreSQL 存储与内存模式实现。

设计要点（与操作日志同一套口径）：

- 表结构在启动期由 ``CORE_SCHEMA_DDL`` 的 ``CREATE TABLE IF NOT EXISTS`` 幂等创建；本服务**不进**
  ``DatabasePersistenceManager.SERVICE_NAMES``，任何数据都不经过 L1 pickle 快照——
  SMTP 密码、Webhook 签名密钥也就不会被打进快照二进制里。
- 模式看配置而不是看健康状态：只要绑定了 PG（``dsn`` 非空），哪怕此刻连不上也按「已配置但不可用」
  处理，绝不静默变成内存模式。
- 配置（渠道 / 规则）是管理员写的、必须可靠落盘：PG 不可用时读写都抛 ``StoreUnavailable``，
  由服务层转成明确的 503，不接受「看起来保存成功」的假象。
- 「不可用」不只有连不上：语句超时、表缺失、没有权限这类失败同样是「这一次没读写成」，
  读路径照样降级、写路径照样报 503；只有连接类故障才让后续调用进入退避窗口（与操作日志同一口径）。
- 投递记录是机器产生的：PG 不可用时进入有界内存缓冲，恢复后补写；期间照常投递（行内容还在缓冲里），
  读路径降级为「只可见缓冲中的记录」并显式标记 ``degraded``。
- **读写退避互相独立**：一次慢查询被取消不能冻结全系统的投递写入，一次写失败也不该让读取无限等超时。
- 同步 IO：事件循环上必须经 ``asyncio.to_thread`` 调用（见 ``CoreNotificationService``）。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

from ..oplogs import CoreOperationLogService
from ..pg_driver import PostgresWireConnection

logger = logging.getLogger("wharttest.notifications")

CHANNEL_TABLE = "core_notification_channels"
RULE_TABLE = "core_notification_rules"
DELIVERY_TABLE = "core_notification_deliveries"
PREFERENCE_TABLE = "core_notification_preferences"
POLICY_TABLE = "core_notification_policies"

CHANNEL_COLUMNS: tuple[str, ...] = (
    "id",
    "tenant_id",
    "kind",
    "name",
    "enabled",
    "builtin",
    "config_json",
    "created_at",
    "updated_at",
)
RULE_COLUMNS: tuple[str, ...] = (
    "id",
    "tenant_id",
    "name",
    "enabled",
    "spec_json",
    "created_at",
    "updated_at",
)
PREFERENCE_COLUMNS: tuple[str, ...] = (
    "id",
    "tenant_id",
    "user_id",
    "prefs_json",
    "created_at",
    "updated_at",
)
POLICY_COLUMNS: tuple[str, ...] = (
    "id",
    "tenant_id",
    "event_key",
    "enabled",
    "updated_by",
    "created_at",
    "updated_at",
)
DELIVERY_COLUMNS: tuple[str, ...] = (
    "id",
    "tenant_id",
    "user_id",
    "rule_id",
    "rule_name",
    "event",
    "level",
    "channel_id",
    "channel_kind",
    "target",
    "title",
    "body",
    "link",
    "payload_json",
    "status",
    "read_at",
    "repeat_count",
    "attempt_count",
    "next_attempt_at",
    "last_error",
    "latency_ms",
    "created_at",
    "updated_at",
    "sent_at",
)

# PG 故障后的退避窗口（秒）：期间不再反复建连。
_PG_RETRY_BACKOFF_SECONDS = 30.0
# 投递记录的 PG 连接 / 语句超时（秒）。PG 挂起时单次调用最多阻塞这么久（在工作线程上）。
_PG_CONNECT_TIMEOUT = 3.0
_PG_STATEMENT_TIMEOUT_MS = 5000
# 清理过期记录走独立短连接，不占用请求路径的常驻连接与锁。
_PG_MAINTENANCE_TIMEOUT = 120.0
_PG_MAINTENANCE_STATEMENT_TIMEOUT_MS = 30_000
# 缓冲回补 / 单条多行 INSERT 的批大小。
_BATCH_SIZE = 100
_PURGE_BATCH_SIZE = 5000
_PURGE_MAX_BATCHES = 20

# 内存模式 / PG 故障期间投递记录的有界上限：进程状态不会无限膨胀。
MEMORY_DELIVERY_LIMIT = 1000
# 导出 CSV 的行数上限（与操作日志一致）。
EXPORT_ROW_LIMIT = 10_000
MAX_PAGE_SIZE = 200
MAX_PAGE = 100_000

# 发送日志排序白名单：前端列 key / API 字段 → PostgreSQL 表达式；白名单外的 sort_by /
# sort_dir 一律回落默认排序（时间倒序），排序表达式绝不直接拼接用户输入。
_LOG_SORT_COLUMNS: dict[str, str] = {
    "createdAt": "created_at",
    "channelName": (
        f"LOWER(COALESCE((SELECT c.name FROM {CHANNEL_TABLE} c "
        f"WHERE c.id = {DELIVERY_TABLE}.channel_id), channel_kind, ''))"
    ),
    "event": "LOWER(event)",
    "target": "LOWER(target)",
    "status": "LOWER(status)",
    "attemptCount": "attempt_count",
    "lastError": "LOWER(last_error)",
}
_LOG_DEFAULT_SORT = "createdAt"
_LOG_DEFAULT_SORT_DIR = "desc"
# 「发送中」停留超过这个时长视为进程中途退出留下的僵尸行，巡检时放回队列。
STALE_SENDING_AFTER = timedelta(minutes=10)

# 故障分类与操作日志共用同一份规则（连接类 vs 数据级），避免两处口径漂移。
_is_infra_error: Callable[[BaseException], bool] = CoreOperationLogService._is_infra_error
_is_statement_timeout: Callable[[BaseException], bool] = CoreOperationLogService._is_statement_timeout


class StoreUnavailable(RuntimeError):
    """PostgreSQL 存储这一次没能完成读写：调用方按「已配置但不可用」处理，绝不静默当成空结果。"""


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def day_start(now: datetime, tz_offset_minutes: int | None) -> datetime:
    """「今天零点」（UTC 时刻）：``tz_offset_minutes`` 是查看者相对 UTC 的分钟偏移，缺省按 UTC 算日界。

    东八区的早上 7 点才是 UTC 的零点——按 UTC 截断会把本地昨天清早的投递算进「今日」。
    """
    if tz_offset_minutes is None:
        return now.replace(hour=0, minute=0, second=0, microsecond=0)
    clamped = max(-14 * 60, min(14 * 60, int(tz_offset_minutes)))
    local_midnight = now.astimezone(timezone(timedelta(minutes=clamped)))
    return local_midnight.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)


def _short(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:300]


def _like_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _upsert_sql(table: str, columns: tuple[str, ...]) -> str:
    """按主键 upsert：缓冲补写是「至少一次」语义，重放同一条记录不能产生重复行。"""
    placeholders = ",".join("?" for _ in columns)
    updates = ", ".join(f"{column} = excluded.{column}" for column in columns if column != "id")
    return f"INSERT INTO {table} ({','.join(columns)}) VALUES ({placeholders}) ON CONFLICT (id) DO UPDATE SET {updates}"


def _payloads(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in rows:
        try:
            payload = json.loads(item["payload"])
        except (ValueError, TypeError, KeyError):
            continue
        if isinstance(payload, dict):
            out.append(payload)
    return out


def _json_rows(conn: Any, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
    """整行交给 PostgreSQL 序列化成 JSON 再取回：pg_driver 会把纯数字文本转 int、把 \\x 开头当 bytea，
    逐列读取会悄悄改写掩码 / 地址之类的值。"""
    return _payloads(
        conn.execute(f"SELECT row_to_json(x) AS payload FROM ({sql}) x", tuple(params))
    )


def _json_write(conn: Any, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
    """执行一条带 RETURNING 的写语句并取回受影响的行。

    PostgreSQL 只允许把数据修改语句放在顶层 WITH 子句里（不能当作 FROM 子查询），
    所以这里不能复用 ``_json_rows`` 的包装方式。
    """
    statement = f"WITH changed AS ({sql}) SELECT row_to_json(changed) AS payload FROM changed"
    return _payloads(conn.execute(statement, tuple(params)))


def _log_where(
    *,
    tenant_id: str,
    channel_id: str = "",
    status: str = "",
    event: str = "",
    keyword: str = "",
    start: str = "",
    end: str = "",
) -> tuple[str, list[Any]]:
    clauses = ["tenant_id = ?"]
    params: list[Any] = [tenant_id]
    if channel_id:
        clauses.append("channel_id = ?")
        params.append(channel_id)
    if status == "pending":
        clauses.append("status IN ('pending', 'sending')")
    elif status:
        clauses.append("status = ?")
        params.append(status)
    if event:
        clauses.append("event = ?")
        params.append(event)
    if keyword:
        like = f"%{_like_escape(keyword.strip())}%"
        clauses.append(
            "(event ILIKE ? ESCAPE '\\' OR target ILIKE ? ESCAPE '\\' OR title ILIKE ? ESCAPE '\\' "
            "OR last_error ILIKE ? ESCAPE '\\' OR rule_name ILIKE ? ESCAPE '\\')"
        )
        params.extend([like] * 5)
    if start:
        clauses.append("created_at >= ?")
        params.append(start)
    if end:
        clauses.append("created_at <= ?")
        params.append(end)
    return f" WHERE {' AND '.join(clauses)}", params


def _log_match(
    row: dict[str, Any],
    *,
    tenant_id: str,
    channel_id: str = "",
    status: str = "",
    event: str = "",
    keyword: str = "",
    start: str = "",
    end: str = "",
) -> bool:
    """内存路径的筛选：与 ``_log_where`` 的 SQL 语义保持一致。"""
    if row.get("tenant_id") != tenant_id:
        return False
    if channel_id and row.get("channel_id") != channel_id:
        return False
    if status == "pending":
        if row.get("status") not in ("pending", "sending"):
            return False
    elif status and row.get("status") != status:
        return False
    if event and row.get("event") != event:
        return False
    if keyword:
        needle = keyword.strip().lower()
        if not any(
            needle in str(row.get(field) or "").lower()
            for field in ("event", "target", "title", "last_error", "rule_name")
        ):
            return False
    if start and str(row.get("created_at") or "") < start:
        return False
    if end and str(row.get("created_at") or "") > end:
        return False
    return True


def _resolve_log_sort(sort_by: str, sort_dir: str) -> tuple[str, str]:
    """校验排序字段 / 方向；白名单外的字段整体回落默认排序，非法方向回落默认方向。"""
    sort_key = sort_by if sort_by in _LOG_SORT_COLUMNS else _LOG_DEFAULT_SORT
    if sort_key != sort_by:
        return sort_key, _LOG_DEFAULT_SORT_DIR
    raw_dir = str(sort_dir or "").strip().lower()
    direction = raw_dir if raw_dir in ("asc", "desc") else _LOG_DEFAULT_SORT_DIR
    return sort_key, direction


def _log_sort_value(
    row: dict[str, Any], *, sort_key: str, channel_names: dict[str, str]
) -> str | int:
    """内存路径的排序键：与 ``_LOG_SORT_COLUMNS`` 的 SQL 表达式保持同一口径。"""
    if sort_key == "createdAt":
        return str(row.get("created_at") or "")
    if sort_key == "channelName":
        channel_id = str(row.get("channel_id") or "")
        name = channel_names.get(channel_id) or str(row.get("channel_kind") or "")
        return name.casefold()
    if sort_key == "attemptCount":
        try:
            return int(row.get("attempt_count") or 0)
        except (TypeError, ValueError):
            return 0
    field = {
        "event": "event",
        "target": "target",
        "status": "status",
        "lastError": "last_error",
    }[sort_key]
    return str(row.get(field) or "").casefold()


class NotificationStore:
    """渠道 / 规则 / 投递记录的存储。线程安全：所有 PG IO 与缓冲读写都在一把锁内。"""

    def __init__(self, *, memory_limit: int = MEMORY_DELIVERY_LIMIT) -> None:
        self._dsn: str | None = None
        self._lock = threading.Lock()
        self._conn: PostgresWireConnection | None = None
        self._conn_dsn: str | None = None
        self._write_retry_after: float = 0.0
        self._read_retry_after: float = 0.0
        self._limit = max(1, int(memory_limit))
        # 内存模式：全部投递记录（插入序即时间序）；PG 模式：仅「尚未落库」的缓冲行。
        self._deliveries: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._dropped_while_buffered = 0
        self._mem_channels: dict[str, dict[str, Any]] = {}
        self._mem_rules: dict[str, dict[str, Any]] = {}
        self._mem_prefs: dict[str, dict[str, Any]] = {}
        self._mem_policies: dict[str, dict[str, Any]] = {}
        # 最近一次健康快照：IO 锁被工作线程占着时，status() 直接回报它（见 status）。
        self._status_snapshot: dict[str, Any] = {"backend": "memory", "buffered": 0, "degraded": False}

    # ------------------------------------------------------------------
    # 装配与状态
    # ------------------------------------------------------------------
    @property
    def needs_io(self) -> bool:
        """已绑定 PG：调用方必须在工作线程上使用（asyncio.to_thread）。"""
        return bool(self._dsn)

    @property
    def memory_only(self) -> bool:
        return not self._dsn

    def bind_persistence(self, manager: Any) -> None:
        """从 DatabasePersistenceManager 解析直写 DSN；显式内存模式保持 None。

        只看「是否配置了 PG」（``dsn``），不看「此刻是否连得上」（``enabled``）。
        """
        dsn = getattr(manager, "dsn", None)
        if getattr(manager, "memory_only", False):
            dsn = None
        dsn = dsn if isinstance(dsn, str) and dsn else None
        with self._lock:
            if dsn == self._dsn:
                return
            self._close_connection()
            self._dsn = dsn
            self._write_retry_after = self._read_retry_after = 0.0
            self._deliveries.clear()
            self._mem_channels.clear()
            self._mem_rules.clear()
            self._mem_prefs.clear()
            self._mem_policies.clear()
            # 绑定关系一变就先刷新快照：此后的第一次 IO 之前健康检查也要报对后端。
            self._status_snapshot = {
                "backend": "postgresql" if dsn else "memory",
                "buffered": 0,
                "degraded": False,
            }

    def close(self) -> None:
        """停机：把缓冲中的投递记录补写进表再释放常驻连接。绝不抛错。"""
        with self._lock:
            try:
                if self._dsn and self._deliveries:
                    self._write_retry_after = 0.0  # 退避窗口内也试最后一次
                    self._run(self._drain_locked)
            except Exception as exc:  # noqa: BLE001 - 停机补写失败只能放弃
                logger.warning(
                    "通知停机补写失败，%s 行投递记录丢失：%s", len(self._deliveries), _short(exc)
                )
            finally:
                self._close_connection()

    def reset(self) -> None:
        """清空内存状态（reset_to_clean_state / 测试用）；PG 表数据不受影响。"""
        with self._lock:
            self._deliveries.clear()
            self._mem_channels.clear()
            self._mem_rules.clear()
            self._mem_prefs.clear()
            self._mem_policies.clear()
            self._write_retry_after = self._read_retry_after = 0.0
            self._dropped_while_buffered = 0

    def status(self) -> dict[str, Any]:
        """供健康检查展示：后端、缓冲行数、是否处于退避。

        绝不等待 IO 锁：PG 挂起时，持有这把锁的工作线程会卡满建连 / 语句超时（最长数秒），而健康检查
        跑在事件循环上——等锁等于把整个控制面一并冻住。拿不到锁就回报上一次的快照，健康指标晚几秒无妨。
        """
        if self._lock.acquire(blocking=False):
            try:
                self._status_snapshot = {
                    "backend": "postgresql" if self._dsn else "memory",
                    "buffered": len(self._deliveries) if self._dsn else 0,
                    "degraded": bool(self._dsn)
                    and time.monotonic() < max(self._write_retry_after, self._read_retry_after),
                }
            finally:
                self._lock.release()
        return dict(self._status_snapshot)

    # ------------------------------------------------------------------
    # PostgreSQL 连接与故障分类
    # ------------------------------------------------------------------
    def _close_connection(self) -> None:
        conn, self._conn, self._conn_dsn = self._conn, None, None
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001 - 关闭旧连接失败无所谓，套接字会随 GC 回收
                pass

    def _connection(self) -> PostgresWireConnection:
        """取常驻连接；没有或 DSN 变了就新建，并让 PostgreSQL 主动取消过慢的语句。"""
        if self._conn is not None and self._conn_dsn == self._dsn:
            return self._conn
        self._close_connection()
        if not self._dsn:
            raise StoreUnavailable("通知存储未绑定 PostgreSQL")
        conn = PostgresWireConnection(self._dsn, timeout=_PG_CONNECT_TIMEOUT)
        try:
            conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
        except Exception:
            conn.close()
            raise
        self._conn, self._conn_dsn = conn, self._dsn
        return conn

    def _run(self, op: Callable[[Any], Any], *, retry: bool = True) -> Any:
        """在常驻连接上执行 op；连接类故障换一条新连接重试一次（这里的操作默认是幂等的）。

        条件写（认领 / 手动重发这类「匹配到某个状态才改」的语句）不能用 ``retry=True``：提交成功但
        回包丢了的连接错误会被重试成「没匹配到行」，把已经生效的操作误判成失败。调用方传
        ``retry=False``，并在需要时用一次读来确认提交结果。
        超时不重试：超时本身已经等满一个周期，再试只会让这次调用的耗时翻倍。
        """
        for attempt in ((1, 2) if retry else (1,)):
            conn = self._connection()
            try:
                return op(conn)
            except Exception as exc:
                self._close_connection()
                if attempt == 2 or isinstance(exc, TimeoutError) or not _is_infra_error(exc):
                    raise
        return None

    def _enter_backoff_locked(self, exc: BaseException, *, write: bool) -> None:
        """连接类故障进入退避。写路径故障时读写一起退避（同一个实例不可用）；读路径故障只退避读。"""
        now = time.monotonic()
        if write:
            self._write_retry_after = now + _PG_RETRY_BACKOFF_SECONDS
        self._read_retry_after = now + _PG_RETRY_BACKOFF_SECONDS
        logger.warning(
            "通知存储 %s PostgreSQL 失败，%s 秒内不再重试：%s",
            "写入" if write else "读取",
            int(_PG_RETRY_BACKOFF_SECONDS),
            _short(exc),
        )

    def _note_healthy_locked(self) -> None:
        """一次成功的 PG 操作之后调用：实例已恢复，读写一起退出退避。"""
        self._write_retry_after = self._read_retry_after = 0.0
        dropped, self._dropped_while_buffered = self._dropped_while_buffered, 0
        if dropped:
            logger.warning("通知存储已恢复：故障期间缓冲溢出丢弃了 %s 行投递记录", dropped)

    def _classify_locked(self, exc: BaseException, *, write: bool) -> None:
        """一次 PG 调用失败后的处置（持有锁）：连接类故障进入退避；数据级失败只告警、不影响后续调用。

        数据级失败（语句超时、表缺失、没有权限……）只说明这一次调用没完成，不是实例不可用；
        让它打开退避窗口等于一次慢查询就冻结之后 30 秒的全部读写。
        """
        if _is_infra_error(exc):
            self._enter_backoff_locked(exc, write=write)
        else:
            logger.warning(
                "通知存储%s失败（数据级错误，不进入退避）：%s",
                "写入" if write else "读取",
                _short(exc),
            )

    def _read_pg(self, op: Callable[[Any], Any]) -> Any:
        """读路径。失败一律以 ``StoreUnavailable`` 抛出：调用方据此降级，绝不把「没读成」伪装成「没有」。

        连接类故障让「读」进入退避；数据级错误原样归类后同样抛 ``StoreUnavailable``，只是不进退避。
        """
        if time.monotonic() < self._read_retry_after:
            raise StoreUnavailable("通知存储读取处于退避窗口")
        with self._lock:
            try:
                result = self._run(op)
            except Exception as exc:
                self._classify_locked(exc, write=False)
                raise StoreUnavailable(_short(exc)) from exc
            self._note_healthy_locked()
            return result

    def _write_pg(self, op: Callable[[Any], Any], *, retry: bool = True) -> Any:
        """写路径。失败一律以 ``StoreUnavailable`` 抛出（配置写入由此转成明确的 503）。

        连接类故障让读写一起退避（同一个实例不可用）；数据级错误只告警、不进退避。
        """
        with self._lock:
            if time.monotonic() < self._write_retry_after:
                raise StoreUnavailable("通知存储写入处于退避窗口")
            try:
                result = self._run(op, retry=retry)
            except Exception as exc:
                self._classify_locked(exc, write=True)
                raise StoreUnavailable(_short(exc)) from exc
            self._note_healthy_locked()
            return result

    def _maintenance_connection(self) -> PostgresWireConnection:
        if not self._dsn:
            raise StoreUnavailable("通知存储未绑定 PostgreSQL")
        return PostgresWireConnection(self._dsn, timeout=_PG_MAINTENANCE_TIMEOUT)

    # ------------------------------------------------------------------
    # 渠道 / 规则（配置）
    # ------------------------------------------------------------------
    def load_channels(self) -> list[dict[str, Any]]:
        if not self._dsn:
            with self._lock:
                return [dict(row) for row in self._mem_channels.values()]

        def _read(conn: Any) -> list[dict[str, Any]]:
            self._drain_locked(conn)
            return _json_rows(conn, f"SELECT * FROM {CHANNEL_TABLE}")

        return self._read_pg(_read)

    def load_rules(self) -> list[dict[str, Any]]:
        if not self._dsn:
            with self._lock:
                return [dict(row) for row in self._mem_rules.values()]

        def _read(conn: Any) -> list[dict[str, Any]]:
            self._drain_locked(conn)
            return _json_rows(conn, f"SELECT * FROM {RULE_TABLE}")

        return self._read_pg(_read)

    def save_channel(self, row: dict[str, Any]) -> None:
        self._save_config(CHANNEL_TABLE, CHANNEL_COLUMNS, row, self._mem_channels)

    def delete_channel(self, channel_id: str) -> None:
        self._delete_config(CHANNEL_TABLE, channel_id, self._mem_channels)

    def save_rule(self, row: dict[str, Any]) -> None:
        self._save_config(RULE_TABLE, RULE_COLUMNS, row, self._mem_rules)

    def delete_rule(self, rule_id: str) -> None:
        self._delete_config(RULE_TABLE, rule_id, self._mem_rules)

    def load_preferences(self) -> list[dict[str, Any]]:
        if not self._dsn:
            with self._lock:
                return [dict(row) for row in self._mem_prefs.values()]

        def _read(conn: Any) -> list[dict[str, Any]]:
            self._drain_locked(conn)
            return _json_rows(conn, f"SELECT * FROM {PREFERENCE_TABLE}")

        return self._read_pg(_read)

    def save_preference(self, row: dict[str, Any]) -> None:
        self._save_config(PREFERENCE_TABLE, PREFERENCE_COLUMNS, row, self._mem_prefs)

    def load_policies(self) -> list[dict[str, Any]]:
        if not self._dsn:
            with self._lock:
                return [dict(row) for row in self._mem_policies.values()]

        def _read(conn: Any) -> list[dict[str, Any]]:
            self._drain_locked(conn)
            return _json_rows(conn, f"SELECT * FROM {POLICY_TABLE}")

        return self._read_pg(_read)

    def save_policy(self, row: dict[str, Any]) -> None:
        self._save_config(POLICY_TABLE, POLICY_COLUMNS, row, self._mem_policies)

    def _save_config(
        self,
        table: str,
        columns: tuple[str, ...],
        row: dict[str, Any],
        memory: dict[str, dict[str, Any]],
    ) -> None:
        if not self._dsn:
            with self._lock:
                memory[str(row["id"])] = dict(row)
            return
        sql = _upsert_sql(table, columns)
        params = [row.get(column) for column in columns]

        self._write_pg(lambda conn: (self._drain_locked(conn), conn.execute(sql, params)))

    def _delete_config(self, table: str, row_id: str, memory: dict[str, dict[str, Any]]) -> None:
        if not self._dsn:
            with self._lock:
                memory.pop(row_id, None)
            return
        self._write_pg(
            lambda conn: (
                self._drain_locked(conn),
                conn.execute(f"DELETE FROM {table} WHERE id = ?", (row_id,)),
            )
        )

    # ------------------------------------------------------------------
    # 投递记录：写入
    # ------------------------------------------------------------------
    def insert_deliveries(self, rows: list[dict[str, Any]]) -> set[str]:
        """追加投递记录，返回「已收下」的记录 id（已落库，或在有界缓冲里等着补写）。

        PG 连接类故障、语句被超时取消时整批进入有界缓冲，恢复后补写；被 PostgreSQL 按数据级错误拒绝的行
        只丢弃出问题的那一行。调用方据返回值处理没被收下的行（被拒绝，或缓冲溢出时被挤掉）。
        """
        if not rows:
            return set()
        batch = [dict(row) for row in rows]
        if not self._dsn:
            with self._lock:
                for row in batch:
                    self._remember_locked(row)
                return self._retained_locked(batch)
        with self._lock:
            if time.monotonic() < self._write_retry_after:
                for row in batch:
                    self._remember_locked(row, buffered=True)
                return self._retained_locked(batch)
            try:
                accepted = self._run(lambda conn: self._persist_locked(conn, batch))
            except Exception as exc:
                if _is_statement_timeout(exc):
                    # 语句被取消只是这一次没写完，行本身没有问题：与连接类故障同样进缓冲（至少一次语义），
                    # 但这是「这一批写得太慢」而不是实例不可用，不打开退避窗口。
                    logger.warning(
                        "通知投递记录写入超时，%s 行已转入缓冲：%s", len(batch), _short(exc)
                    )
                    for row in batch:
                        self._remember_locked(row, buffered=True)
                elif _is_infra_error(exc):
                    self._enter_backoff_locked(exc, write=True)
                    for row in batch:
                        self._remember_locked(row, buffered=True)
                else:
                    logger.warning(
                        "通知投递记录写入失败，已丢弃 %s 行：%s", len(batch), _short(exc)
                    )
                return self._retained_locked(batch)
            self._note_healthy_locked()
            return accepted

    def _persist_locked(self, conn: Any, rows: list[dict[str, Any]]) -> set[str]:
        """一次落库：先把缓冲里的行补写完，再写当前批。返回被 PostgreSQL 接受的行 id。"""
        self._drain_locked(conn)
        rejected = self._insert_batch(conn, rows)
        for row in rows:
            if str(row["id"]) in rejected:
                logger.warning("通知投递记录被 PostgreSQL 拒绝，已丢弃（id=%s）", row.get("id"))
        return {str(row["id"]) for row in rows} - rejected

    def _insert_batch(self, conn: Any, rows: list[dict[str, Any]]) -> set[str]:
        """逐行 upsert，返回被 PostgreSQL 按数据级错误拒绝的行 id；连接类故障与语句超时原样抛出。

        pg_driver 在客户端做参数替换，逐行绑定最简单也最不容易出错；批量场景由调用方分批。
        """
        rejected: set[str] = set()
        for row in rows:
            params = [row.get(column) for column in DELIVERY_COLUMNS]
            try:
                conn.execute(_upsert_sql(DELIVERY_TABLE, DELIVERY_COLUMNS), params)
            except Exception as exc:  # noqa: BLE001 - 连接故障原样上抛，单行数据级约束冲突单独记录跳过
                if _is_infra_error(exc) or _is_statement_timeout(exc):
                    raise
                rejected.add(str(row["id"]))
        return rejected

    def _remember_locked(self, row: dict[str, Any], *, buffered: bool = False) -> None:
        """记入内存。内存模式下这就是存储本身；``buffered=True`` 表示 PG 故障期间的有界兜底。"""
        self._deliveries.pop(row["id"], None)
        self._deliveries[row["id"]] = row
        overflow = len(self._deliveries) - self._limit
        if overflow > 0:
            for key in list(self._deliveries)[:overflow]:
                del self._deliveries[key]
            if buffered:
                self._dropped_while_buffered += overflow

    def _retained_locked(self, rows: list[dict[str, Any]]) -> set[str]:
        """``rows`` 里此刻仍留在内存中的记录 id（调用方持有锁）：缓冲溢出时被挤掉的不算「已收下」。"""
        return {str(row["id"]) for row in rows if row["id"] in self._deliveries}

    def _drain_locked(self, conn: Any) -> None:
        """把故障期间积压的缓冲行补写进表；缓冲里存的是行对象本身，状态更新会随之一并落库。

        连接类 / 系统性故障直接抛出，剩余行留在缓冲等下次。
        """
        if not self._deliveries:
            return
        while self._deliveries:
            batch = [self._deliveries[key] for key in list(self._deliveries)[:_BATCH_SIZE]]
            rejected = self._insert_batch(conn, batch)
            for row in batch:
                self._deliveries.pop(row["id"], None)
                if str(row["id"]) in rejected:
                    logger.warning("通知缓冲投递记录被拒绝，已丢弃（id=%s）", row.get("id"))

    # ------------------------------------------------------------------
    # 投递记录：单行读写（worker 用）
    # ------------------------------------------------------------------
    def get_delivery(self, delivery_id: str, *, strict: bool = False) -> dict[str, Any] | None:
        """读一条投递记录；不存在返回 None。

        ``strict=True``：数据库不可用时直接抛 ``StoreUnavailable``，绝不返回 None——调用方要据此回答
        「暂不可用」（503），而不是把「没读成」误报成「记录不存在」。
        """
        with self._lock:
            buffered = self._deliveries.get(delivery_id)
            if buffered is not None:
                return dict(buffered)
        if not self._dsn:
            return None

        def _read(conn: Any) -> dict[str, Any] | None:
            self._drain_locked(conn)
            rows = _json_rows(conn, f"SELECT * FROM {DELIVERY_TABLE} WHERE id = ?", (delivery_id,))
            return rows[0] if rows else None

        try:
            return self._read_pg(_read)
        except StoreUnavailable:
            if strict:
                raise
            return None

    def claim_delivery(self, delivery_id: str, *, now: str) -> dict[str, Any] | None:
        """认领一条到期的待发送记录（pending → sending，尝试次数 +1）。

        PG 下是一条带条件的 UPDATE：多个进程同时抢同一行时只有一个能认领成功。
        返回 None 表示这条记录不存在、已被认领或还没到重试时间。
        """
        with self._lock:
            buffered = self._deliveries.get(delivery_id)
            if buffered is not None:
                if buffered.get("status") != "pending":
                    return None
                if str(buffered.get("next_attempt_at") or "") > now:
                    return None
                buffered["status"] = "sending"
                buffered["attempt_count"] = int(buffered.get("attempt_count") or 0) + 1
                buffered["updated_at"] = now
                return dict(buffered)
        if not self._dsn:
            return None

        def _claim(conn: Any) -> dict[str, Any] | None:
            self._drain_locked(conn)
            rows = _json_write(
                conn,
                f"UPDATE {DELIVERY_TABLE} SET status = 'sending', attempt_count = attempt_count + 1, "
                "updated_at = ? WHERE id = ? AND status = 'pending' AND next_attempt_at <= ? RETURNING *",
                (now, delivery_id, now),
            )
            return rows[0] if rows else None

        try:
            # 条件写不盲目重试：提交成功但回包丢失时，重试会「匹配不到 pending 行」而误报没认领到。
            # 返回 None 安全吗？安全——那一行已经处于 sending，最迟由 10 分钟僵尸巡检放回队列。
            return self._write_pg(_claim, retry=False)
        except StoreUnavailable:
            return None

    def update_delivery(self, delivery_id: str, fields: dict[str, Any]) -> None:
        """更新一条投递记录（状态 / 错误 / 已读时间 / 重复次数）。缓冲中的行只改副本，落库时一并写入。"""
        patch = {key: value for key, value in fields.items() if key in DELIVERY_COLUMNS}
        if not patch:
            return
        patch["updated_at"] = now_iso()
        with self._lock:
            buffered = self._deliveries.get(delivery_id)
            if buffered is not None:
                buffered.update(patch)
        if not self._dsn or buffered is not None:
            return
        assignments = ", ".join(f"{key} = ?" for key in patch)

        def _write(conn: Any) -> None:
            self._drain_locked(conn)
            conn.execute(
                f"UPDATE {DELIVERY_TABLE} SET {assignments} WHERE id = ?",
                [*patch.values(), delivery_id],
            )

        try:
            self._write_pg(_write)
        except StoreUnavailable as exc:
            logger.warning("通知投递记录状态更新失败（不影响投递本身）：%s", _short(exc))
        except Exception as exc:  # noqa: BLE001 - 状态回写异常只记告警，避免外发成功后因回写抛错重复投递
            logger.warning("通知投递记录状态更新异常（不影响投递本身）：%s", _short(exc))

    def retry_delivery(self, delivery_id: str, *, now: str) -> bool:
        """手动重发：把已失败的记录放回队列，并把重试预算归零（重新开始一轮完整的自动重试）。

        返回 False 只表示这条记录此刻已不是「失败」状态；数据库不可用时抛 ``StoreUnavailable``，
        调用方不能把它误报成「不能重发」。
        """
        with self._lock:
            buffered = self._deliveries.get(delivery_id)
            if buffered is not None:
                if buffered.get("status") != "failed":
                    return False
                buffered.update(
                    status="pending",
                    next_attempt_at="",
                    last_error="",
                    attempt_count=0,
                    updated_at=now,
                )
                return True
        if not self._dsn:
            return False

        def _write(conn: Any) -> bool:
            self._drain_locked(conn)
            rows = _json_write(
                conn,
                f"UPDATE {DELIVERY_TABLE} SET status = 'pending', next_attempt_at = '', "
                "last_error = '', attempt_count = 0, updated_at = ? "
                "WHERE id = ? AND status = 'failed' RETURNING id",
                (now, delivery_id),
            )
            return bool(rows)

        try:
            # 同 claim：不能盲重试。提交成功但回包丢了时用一次严格读确认状态，
            # 否则会把「已经重新排队」误报成「只有失败记录才能重发」。
            return bool(self._write_pg(_write, retry=False))
        except StoreUnavailable:
            row = self.get_delivery(delivery_id, strict=True)
            if row is not None and str(row.get("status") or "") == "pending":
                return True
            raise

    def due_delivery_ids(self, *, now: str, limit: int = 200) -> list[str]:
        """到期可发送的记录 id：pending 且已到重试时间。「发送中」超过宽限期的僵尸行先放回队列。"""
        with self._lock:
            memory_rows = list(self._deliveries.values())
            stale_before = (datetime.now(UTC) - STALE_SENDING_AFTER).isoformat()
            for row in memory_rows:
                if (
                    row.get("status") == "sending"
                    and str(row.get("updated_at") or "") < stale_before
                ):
                    row["status"] = "pending"
                    row["updated_at"] = now
        if not self._dsn:
            return [
                str(row["id"])
                for row in memory_rows
                if row.get("status") == "pending" and str(row.get("next_attempt_at") or "") <= now
            ][-limit:]

        def _read(conn: Any) -> list[str]:
            self._drain_locked(conn)
            conn.execute(
                f"UPDATE {DELIVERY_TABLE} SET status = 'pending', updated_at = ? "
                "WHERE status = 'sending' AND updated_at < ?",
                (now, stale_before),
            )
            rows = _json_rows(
                conn,
                f"SELECT id FROM {DELIVERY_TABLE} WHERE status = 'pending' AND next_attempt_at <= ? "
                "ORDER BY created_at LIMIT ?",
                (now, limit),
            )
            return [str(row["id"]) for row in rows]

        try:
            return self._read_pg(_read)
        except StoreUnavailable:
            with self._lock:
                return [
                    str(row["id"])
                    for row in self._deliveries.values()
                    if row.get("status") == "pending"
                    and str(row.get("next_attempt_at") or "") <= now
                ][-limit:]

    # ------------------------------------------------------------------
    # 投递记录：查询
    # ------------------------------------------------------------------
    def _memory_rows(self) -> list[dict[str, Any]]:
        """内存 / 缓冲中的投递记录快照（时间倒序）。"""
        with self._lock:
            return [dict(row) for row in reversed(self._deliveries.values())]

    def _page(
        self,
        pg_read: Callable[[Any], dict[str, Any]],
        rows: list[dict[str, Any]],
        *,
        page: int,
        page_size: int,
    ) -> dict[str, Any]:
        """统一分页。PG 不可用时对给定的内存行分页并标记 degraded——绝不把「查不到」伪装成「没有」。"""
        if not self._dsn:
            offset = (page - 1) * page_size
            return {
                "items": rows[offset : offset + page_size],
                "total": len(rows),
                "page": page,
                "pageSize": page_size,
                "degraded": False,
            }
        try:
            result = self._read_pg(pg_read)
        except StoreUnavailable:
            result = None
        if result is not None:
            return {**result, "page": page, "pageSize": page_size, "degraded": False}
        offset = (page - 1) * page_size
        return {
            "items": rows[offset : offset + page_size],
            "total": len(rows),
            "page": page,
            "pageSize": page_size,
            "degraded": True,
        }

    def list_inbox(
        self,
        *,
        tenant_id: str,
        user_id: str,
        unread_only: bool = False,
        page: int = 1,
        page_size: int = 20,
    ) -> dict[str, Any]:
        """个人通知中心：站内信按时间倒序分页。只能读到自己的记录。

        返回值带 ``unread``（该用户全部未读站内信数，不受当前筛选影响）：与列表来自同一次
        存储读取，前端据此同步铃铛红点，避免未读数轮询落后于列表（WHTEST-1296）。
        """
        page = max(1, min(int(page), MAX_PAGE))
        page_size = max(1, min(int(page_size), MAX_PAGE_SIZE))

        def _match(row: dict[str, Any]) -> bool:
            if row.get("tenant_id") != tenant_id or row.get("user_id") != user_id:
                return False
            return row.get("channel_kind") == "inapp"

        all_rows = [row for row in self._memory_rows() if _match(row)]
        memory = [row for row in all_rows if not (unread_only and row.get("read_at"))]
        memory_unread = sum(1 for row in all_rows if not row.get("read_at"))

        def _read(conn: Any) -> dict[str, Any]:
            self._drain_locked(conn)
            where = "tenant_id = ? AND user_id = ? AND channel_kind = 'inapp'"
            params: list[Any] = [tenant_id, user_id]
            if unread_only:
                where += " AND read_at = ''"
            rows = _json_rows(
                conn,
                f"SELECT *, COUNT(*) OVER() AS total_rows FROM {DELIVERY_TABLE} WHERE {where} "
                "ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                (*params, page_size, (page - 1) * page_size),
            )
            if rows:
                total = int(rows[0].get("total_rows") or 0)
            else:
                # 翻过了最后一页：拿不到窗口总数，单独数一次。
                counted = _json_rows(
                    conn,
                    f"SELECT COUNT(*) AS cnt FROM {DELIVERY_TABLE} WHERE {where}",
                    tuple(params),
                )
                total = int(counted[0].get("cnt") or 0) if counted else 0
            unread_rows = _json_rows(
                conn,
                f"SELECT COUNT(*) AS cnt FROM {DELIVERY_TABLE} WHERE tenant_id = ? "
                "AND user_id = ? AND channel_kind = 'inapp' AND read_at = ''",
                (tenant_id, user_id),
            )
            return {
                "items": [{k: v for k, v in row.items() if k != "total_rows"} for row in rows],
                "total": total,
                "unread": int(unread_rows[0].get("cnt") or 0) if unread_rows else 0,
            }

        result = self._page(_read, memory, page=page, page_size=page_size)
        # PG 不可用而回退内存行时，未读数也按同一份内存行算，绝不与列表各说各话。
        result.setdefault("unread", memory_unread)
        return result

    def unread_count(self, *, tenant_id: str, user_id: str) -> dict[str, Any]:
        def _count(rows: list[dict[str, Any]]) -> int:
            return sum(
                1
                for row in rows
                if row.get("tenant_id") == tenant_id
                and row.get("user_id") == user_id
                and row.get("channel_kind") == "inapp"
                and not row.get("read_at")
            )

        if not self._dsn:
            return {"unread": _count(self._memory_rows()), "degraded": False}

        def _read(conn: Any) -> dict[str, Any]:
            self._drain_locked(conn)
            rows = _json_rows(
                conn,
                f"SELECT COUNT(*) AS cnt FROM {DELIVERY_TABLE} WHERE tenant_id = ? AND user_id = ? "
                "AND channel_kind = 'inapp' AND read_at = ''",
                (tenant_id, user_id),
            )
            return {"unread": int(rows[0].get("cnt") or 0) if rows else 0}

        try:
            return {**self._read_pg(_read), "degraded": False}
        except StoreUnavailable:
            return {"unread": _count(self._memory_rows()), "degraded": True}

    def mark_read(
        self,
        *,
        tenant_id: str,
        user_id: str,
        delivery_ids: Iterable[str] | None = None,
    ) -> int:
        """把站内信标记为已读，返回实际改动的行数。只能改自己租户下自己的记录。

        ``delivery_ids=None`` 表示全部未读；显式空列表表示「没有指定任何记录」，什么也不改。
        数据库不可用时抛 ``StoreUnavailable``（路由转成 503）：已读标记没有落盘就不能回报成功，
        否则铃铛先归零、数据库恢复后整批通知又变回未读。

        PG 模式下**先落库再改内存**：缓冲里的行会随 ``_drain_locked`` 一起写入并同一条 UPDATE
        标记已读。写失败时内存里没有留下任何「已读」痕迹，不会出现「接口报 503、铃铛却已归零」。
        """
        requested: list[str] | None = (
            None if delivery_ids is None else [str(item) for item in delivery_ids if item]
        )
        now = now_iso()

        def _own_unread(row: dict[str, Any]) -> bool:
            return (
                row.get("tenant_id") == tenant_id
                and row.get("user_id") == user_id
                and row.get("channel_kind") == "inapp"
                and not row.get("read_at")
                and (requested is None or row.get("id") in requested)
            )

        if not self._dsn:
            with self._lock:
                count = 0
                for row in self._deliveries.values():
                    if _own_unread(row):
                        row["read_at"] = now
                        row["updated_at"] = now
                        count += 1
            return count

        if requested is not None and not requested:
            return 0

        def _write(conn: Any) -> int:
            self._drain_locked(conn)
            sql = (
                f"UPDATE {DELIVERY_TABLE} SET read_at = ?, updated_at = ? WHERE tenant_id = ? "
                "AND user_id = ? AND channel_kind = 'inapp' AND read_at = ''"
            )
            params: list[Any] = [now, now, tenant_id, user_id]
            if requested is not None:
                sql += f" AND id IN ({','.join('?' for _ in requested)})"
                params.extend(requested)
            return len(_json_write(conn, sql + " RETURNING id", params))

        return int(self._write_pg(_write))

    def list_log(
        self,
        *,
        tenant_id: str,
        channel_id: str = "",
        status: str = "",
        event: str = "",
        keyword: str = "",
        start: str = "",
        end: str = "",
        sort_by: str = _LOG_DEFAULT_SORT,
        sort_dir: str = _LOG_DEFAULT_SORT_DIR,
        channel_names: dict[str, str] | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> dict[str, Any]:
        """发送日志（管理员视角，全部通道）：按时间倒序分页。``status='pending'`` 含发送中的记录。"""
        page = max(1, min(int(page), MAX_PAGE))
        page_size = max(1, min(int(page_size), EXPORT_ROW_LIMIT))
        sort_key, direction = _resolve_log_sort(sort_by, sort_dir)
        filters = {
            "tenant_id": tenant_id,
            "channel_id": channel_id,
            "status": status,
            "event": event,
            "keyword": keyword,
            "start": start,
            "end": end,
        }
        memory = [row for row in self._memory_rows() if _log_match(row, **filters)]
        # 先按默认口径（created_at DESC, id DESC）摆好，再稳定排序：同值行保持与 PG 一致的
        # 次级顺序，跨页翻页不会出现重复 / 漏行。
        memory.sort(
            key=lambda row: (str(row.get("created_at") or ""), str(row.get("id") or "")),
            reverse=True,
        )
        names = channel_names or {}
        memory.sort(
            key=lambda row: _log_sort_value(row, sort_key=sort_key, channel_names=names),
            reverse=direction == "desc",
        )
        order_expr = _LOG_SORT_COLUMNS[sort_key]
        direction_sql = "ASC" if direction == "asc" else "DESC"

        def _read(conn: Any) -> dict[str, Any]:
            self._drain_locked(conn)
            where, params = _log_where(**filters)
            rows = _json_rows(
                conn,
                f"SELECT *, COUNT(*) OVER() AS total_rows FROM {DELIVERY_TABLE}{where} "
                f"ORDER BY {order_expr} {direction_sql}, created_at DESC, id DESC "
                "LIMIT ? OFFSET ?",
                (*params, page_size, (page - 1) * page_size),
            )
            if rows:
                total = int(rows[0].get("total_rows") or 0)
            else:
                counted = _json_rows(
                    conn, f"SELECT COUNT(*) AS cnt FROM {DELIVERY_TABLE}{where}", tuple(params)
                )
                total = int(counted[0].get("cnt") or 0) if counted else 0
            return {
                "items": [{k: v for k, v in row.items() if k != "total_rows"} for row in rows],
                "total": total,
            }

        return self._page(_read, memory, page=page, page_size=page_size)

    def summary(
        self,
        *,
        tenant_id: str,
        tz_offset_minutes: int | None = None,
        start: str | None = None,
        end: str | None = None,
    ) -> dict[str, Any]:
        """发送日志页与仪表盘顶部决策信息：待重试 / 失败 / 指定时间窗（默认今日）送达数量。

        ``tz_offset_minutes`` 是查看者相对 UTC 的分钟偏移，「今日」的日界按它算（缺省按 UTC）；
        显式传入 ``start`` / ``end`` 时按闭区间统计送达数。
        SQL 路径与降级时的内存路径必须用同一个边界，两种模式才不会给出两个不同的数。
        """
        window_start = start or day_start(datetime.now(UTC), tz_offset_minutes).isoformat()
        window_end = end or None

        def _in_sent_window(ts: str) -> bool:
            if not ts or ts < window_start:
                return False
            if window_end and ts > window_end:
                return False
            return True

        def _tally(rows: list[dict[str, Any]]) -> dict[str, Any]:
            mine = [row for row in rows if row.get("tenant_id") == tenant_id]
            return {
                "pending": sum(1 for row in mine if row.get("status") in ("pending", "sending")),
                "failed": sum(1 for row in mine if row.get("status") == "failed"),
                "sentToday": sum(
                    1
                    for row in mine
                    if row.get("status") == "sent" and _in_sent_window(str(row.get("sent_at") or ""))
                ),
            }

        if not self._dsn:
            return {**_tally(self._memory_rows()), "degraded": False}

        def _read(conn: Any) -> dict[str, Any]:
            self._drain_locked(conn)
            if window_end:
                rows = _json_rows(
                    conn,
                    f"SELECT status, COUNT(*) AS cnt, "
                    "COUNT(*) FILTER (WHERE status = 'sent' AND sent_at >= ? AND sent_at <= ?) AS sent_today "
                    f"FROM {DELIVERY_TABLE} WHERE tenant_id = ? GROUP BY status",
                    (window_start, window_end, tenant_id),
                )
            else:
                rows = _json_rows(
                    conn,
                    f"SELECT status, COUNT(*) AS cnt, "
                    "COUNT(*) FILTER (WHERE status = 'sent' AND sent_at >= ?) AS sent_today "
                    f"FROM {DELIVERY_TABLE} WHERE tenant_id = ? GROUP BY status",
                    (window_start, tenant_id),
                )
            return {
                "pending": sum(
                    int(r.get("cnt") or 0)
                    for r in rows
                    if r.get("status") in ("pending", "sending")
                ),
                "failed": sum(int(r.get("cnt") or 0) for r in rows if r.get("status") == "failed"),
                "sentToday": sum(int(r.get("sent_today") or 0) for r in rows),
            }

        try:
            return {**self._read_pg(_read), "degraded": False}
        except StoreUnavailable:
            return {**_tally(self._memory_rows()), "degraded": True}

    def last_activity(self, *, tenant_id: str) -> dict[str, dict[str, dict[str, Any]]]:
        """每条规则 / 每个通道最近一次产生通知的时间与累计条数（由投递记录推导，不额外写库）。"""
        rules: dict[str, dict[str, Any]] = {}
        channels: dict[str, dict[str, Any]] = {}

        def _absorb(key: str, bucket: dict[str, dict[str, Any]], row: dict[str, Any]) -> None:
            if not key:
                return
            slot = bucket.setdefault(key, {"lastAt": "", "total": 0})
            slot["total"] += 1
            slot["lastAt"] = max(slot["lastAt"], str(row.get("created_at") or ""))

        def _from_rows(rows: list[dict[str, Any]]) -> None:
            for row in rows:
                if row.get("tenant_id") != tenant_id:
                    continue
                if row.get("rule_id"):
                    _absorb(str(row["rule_id"]), rules, row)
                _absorb(str(row.get("channel_id") or ""), channels, row)

        if not self._dsn:
            _from_rows(self._memory_rows())
            return {"rules": rules, "channels": channels}

        def _read(conn: Any) -> None:
            self._drain_locked(conn)
            for row in _json_rows(
                conn,
                f"SELECT rule_id, channel_id, MAX(created_at) AS last_at, COUNT(*) AS total "
                f"FROM {DELIVERY_TABLE} WHERE tenant_id = ? GROUP BY rule_id, channel_id",
                (tenant_id,),
            ):
                if row.get("rule_id"):
                    slot = rules.setdefault(str(row["rule_id"]), {"lastAt": "", "total": 0})
                    slot["total"] += int(row.get("total") or 0)
                    slot["lastAt"] = max(slot["lastAt"], str(row.get("last_at") or ""))
                channel_id = str(row.get("channel_id") or "")
                if channel_id:
                    slot = channels.setdefault(channel_id, {"lastAt": "", "total": 0})
                    slot["total"] += int(row.get("total") or 0)
                    slot["lastAt"] = max(slot["lastAt"], str(row.get("last_at") or ""))

        try:
            self._read_pg(_read)
        except StoreUnavailable:
            _from_rows(self._memory_rows())
        return {"rules": rules, "channels": channels}

    def purge_expired(self, days: int) -> int:
        """按留存天数清理过期投递记录，返回删除的行数；失败只告警，不影响读写。"""
        if days <= 0:
            return 0
        cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat()
        if not self._dsn:
            with self._lock:
                stale = [
                    key
                    for key, row in self._deliveries.items()
                    if str(row.get("created_at") or "") < cutoff
                ]
                for key in stale:
                    del self._deliveries[key]
                return len(stale)
        deleted = 0
        try:
            with self._maintenance_connection() as conn:
                conn.execute(f"SET statement_timeout = {_PG_MAINTENANCE_STATEMENT_TIMEOUT_MS}")
                for _ in range(_PURGE_MAX_BATCHES):
                    rows = conn.execute(
                        f"WITH gone AS (DELETE FROM {DELIVERY_TABLE} WHERE ctid IN "
                        f"(SELECT ctid FROM {DELIVERY_TABLE} WHERE created_at < ? LIMIT ?) RETURNING 1) "
                        "SELECT COUNT(*) AS cnt FROM gone",
                        (cutoff, _PURGE_BATCH_SIZE),
                    )
                    batch = int(rows[0]["cnt"]) if rows else 0
                    deleted += batch
                    if batch < _PURGE_BATCH_SIZE:
                        break
        except Exception as exc:  # noqa: BLE001 - 清理失败只告警
            logger.warning("通知过期清理失败（不影响读写）：%s", _short(exc))
        return deleted
