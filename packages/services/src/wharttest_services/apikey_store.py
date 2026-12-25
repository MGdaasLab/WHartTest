"""Platform API Key store (PostgreSQL direct-write; the table is the only runtime source).

Follows the same fail-closed persistence contract as `NodeRegistryStore`:
- Table `core_api_keys` is created idempotently by `CORE_SCHEMA_DDL` and never enters
  `DatabasePersistenceManager.SERVICE_NAMES` pickle snapshots (identity's `_api_keys` dict is
  excluded from the snapshot; in PG mode it only carries records handed over by a legacy
  snapshot until they are imported once, and identity keeps no second in-process index).
- Every lookup goes to the table: revoking deletes the row, so the key is rejected by the very next
  authentication and no "first fill overwrites a concurrent revoke" window exists.
- A legacy snapshot is imported row by row (`import_legacy`): a row PostgreSQL rejects as data is
  skipped with a warning instead of blocking every other key. Anything else is not that row's fault
  (an outage, a statement timeout 57014, a deadlock 40P01, a serialization failure 40001, a missing
  table ...) and aborts the import so it is retried instead of dropping a valid key.
- Values carrying NUL never reach the wire (`_no_nul`): the simple-query protocol would truncate the
  statement and the resulting 08P01 is classified as an outage, i.e. one malformed id or name would
  open the 30-second backoff for every key.
- Only the SHA-256 hash of a token is stored; the plaintext exists once in the create response.
- Every read / write holds the store lock on its own; a create that must decide on a quota first
  (`quota_zone`) holds it across "count active keys, then insert", so concurrent creates from
  `to_thread` cannot each read "one slot left" and then all insert past the per-user limit.
- When PostgreSQL is configured, connectivity or query failures fail closed with
  `ServiceError("api_key_store_unavailable", ..., 503)` instead of silently dropping state.
- In explicit memory mode (`_dsn is None`) every method is a no-op: `CoreIdentityService._api_keys`
  itself is the memory fallback, so the store keeps no second copy.
"""

from __future__ import annotations

import hmac
import json
import logging
import re
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from typing import Any

from wharttest_contracts import ApiKeyRecord, ServiceError

from .node_store import _json_rows
from .oplogs import CoreOperationLogService
from .pg_driver import PostgresWireConnection

logger = logging.getLogger("wharttest.identity.apikeys")

API_KEY_TABLE = "core_api_keys"
# 密钥 id（ak-NNN）的序号由它发放：撤销即删行，序号不按表里现存的最大 id 回退（见 CORE_SCHEMA_DDL 里的说明）。
API_KEY_ID_SEQUENCE = "core_api_keys_id_seq"

API_KEY_COLUMNS: tuple[str, ...] = (
    "id",
    "tenant_id",
    "name",
    "token_prefix",
    "key_hash",
    "scopes_json",
    "created_by",
    "created_at",
    "expires_at",
    "last_used_at",
    "status",
)

_PG_RETRY_BACKOFF_SECONDS = 30.0
_PG_CONNECT_TIMEOUT = 3.0
_PG_STATEMENT_TIMEOUT_MS = 5000

_UNAVAILABLE_MESSAGE = "API Key 存储（PostgreSQL）当前不可用，请稍后重试。"

_is_infra_error = CoreOperationLogService._is_infra_error

# pg_driver 把 ErrorResponse 的字段按 " | " 拼接：severity | severity | SQLSTATE | message | Detail | …
# SQLSTATE 按位置取第 3 个字段，不做子串匹配——Detail 会回显行数据，名称里带 "| 57014 |" 也会被带偏。
_PG_QUERY_ERROR_PREFIX = "PostgreSQL query error: "
_PG_SQLSTATE_RE = re.compile(r"^\S+ \| \S+ \| (\w{5}) \|")
# 只有这两类是 PostgreSQL 对「这一行的数据」的拒绝：22 Data Exception（非法编码、值超长、日期格式……）、
# 23 Integrity Constraint Violation（非空 / 外键 / CHECK……）。
_ROW_DATA_SQLSTATE_CLASSES = ("22", "23")


def _is_row_data_rejection(exc: BaseException) -> bool:
    """这一行自己的数据问题：PG 按数据级拒绝（SQLSTATE 22 / 23 类），或进 SQL 前就被拒的客户端数据错误
    （ValueError：NUL、无法编码成 UTF-8）。其余——连接类故障、语句超时、死锁、序列化失败、表缺失、
    权限不足、驱动里的编程错误——都不是这一行的问题，调用方要重试而不是丢弃。"""
    if isinstance(exc, ValueError):
        return True
    text = str(exc)
    if not text.startswith(_PG_QUERY_ERROR_PREFIX):
        return False
    match = _PG_SQLSTATE_RE.match(text[len(_PG_QUERY_ERROR_PREFIX) :])
    return match is not None and match.group(1)[:2] in _ROW_DATA_SQLSTATE_CLASSES


def _short(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:300]


def _no_nul(label: str, value: str) -> str:
    """PostgreSQL 文本不能含 NUL：简单查询协议里它会把语句截断，服务端回 08P01，而 08P01 会被当成
    连接类故障触发 30 秒退避——一个畸形值就能让所有密钥操作 503。进 SQL 之前就按数据错误拒掉。"""
    if "\x00" in value:
        raise ValueError(f"{label} contains NUL")
    return value


def _to_row(record: ApiKeyRecord) -> dict[str, Any]:
    row = {
        "id": record.id,
        "tenant_id": record.tenant_id,
        "name": record.name,
        "token_prefix": record.prefix,
        "key_hash": record.key_hash,
        "scopes_json": json.dumps(list(record.scopes), ensure_ascii=False),
        "created_by": record.created_by,
        "created_at": record.created_at,
        "expires_at": record.expires_at,
        "last_used_at": record.last_used_at,
        "status": record.status,
    }
    for column in API_KEY_COLUMNS:
        value = row[column]
        if isinstance(value, str):
            _no_nul(column, value)
    return row


def _to_record(row: dict[str, Any]) -> ApiKeyRecord:
    raw_scopes = row.get("scopes_json") or "[]"
    try:
        scopes = json.loads(raw_scopes) if isinstance(raw_scopes, str) else list(raw_scopes)
    except ValueError:
        scopes = []
    last_used = row.get("last_used_at")
    return ApiKeyRecord(
        id=str(row.get("id") or ""),
        tenant_id=str(row.get("tenant_id") or ""),
        name=str(row.get("name") or ""),
        prefix=str(row.get("token_prefix") or ""),
        key_hash=str(row.get("key_hash") or ""),
        scopes=[str(s) for s in scopes if str(s)],
        created_by=str(row.get("created_by") or ""),
        created_at=str(row.get("created_at") or ""),
        expires_at=str(row.get("expires_at") or ""),
        last_used_at=str(last_used) if last_used else None,
        status=str(row.get("status") or "active"),  # type: ignore[arg-type]
    )


class ApiKeyStore:
    """Thread-safe API Key persistence store (direct PostgreSQL writes)."""

    def __init__(self) -> None:
        self._dsn: str | None = None
        # 可重入：``quota_zone`` 持有锁期间还要调 ``list_for`` / ``insert``，它们各自也拿这把锁。
        self._lock = threading.RLock()
        self._conn: PostgresWireConnection | None = None
        self._conn_dsn: str | None = None
        self._write_retry_after: float = 0.0
        self._read_retry_after: float = 0.0

    def __reduce__(self) -> tuple[type[ApiKeyStore], tuple[()]]:
        # identity 是 L1 快照服务，对象本身须能直接 pickle：锁与活连接是进程内的，DSN 含库密码，
        # 都不随对象走——还原得到未绑定的新句柄，与 vars() 快照排除它后再 bind_persistence 等价。
        return (ApiKeyStore, ())

    @property
    def needs_io(self) -> bool:
        return bool(self._dsn)

    @property
    def memory_only(self) -> bool:
        return not self._dsn

    def bind_persistence(self, manager: Any) -> None:
        dsn = getattr(manager, "dsn", None)
        if getattr(manager, "memory_only", False):
            dsn = None
        dsn = dsn if isinstance(dsn, str) and dsn else None
        with self._lock:
            if dsn == self._dsn:
                return
            self._close_connection()
            self._dsn = dsn
            self._write_retry_after = 0.0
            self._read_retry_after = 0.0

    def close(self) -> None:
        with self._lock:
            self._close_connection()

    def _close_connection(self) -> None:
        conn, self._conn, self._conn_dsn = self._conn, None, None
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def _connection(self) -> PostgresWireConnection:
        if self._conn is not None and self._conn_dsn == self._dsn:
            return self._conn
        self._close_connection()
        if not self._dsn:
            raise ServiceError(
                "api_key_store_unavailable", "API Key 存储未绑定 PostgreSQL。", http_status=503
            )
        conn = PostgresWireConnection(self._dsn, timeout=_PG_CONNECT_TIMEOUT)
        try:
            conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
        except Exception:
            conn.close()
            raise
        self._conn, self._conn_dsn = conn, self._dsn
        return conn

    def _run_locked(self, op: Any, *, retry: bool = True) -> Any:
        for attempt in (1, 2) if retry else (1,):
            conn = self._connection()
            try:
                return op(conn)
            except Exception as exc:
                self._close_connection()
                if attempt == 2 or isinstance(exc, TimeoutError) or not _is_infra_error(exc):
                    raise
        return None

    def _classify_locked(self, exc: BaseException, *, write: bool) -> None:
        if _is_infra_error(exc):
            now = time.monotonic()
            if write:
                self._write_retry_after = now + _PG_RETRY_BACKOFF_SECONDS
            self._read_retry_after = now + _PG_RETRY_BACKOFF_SECONDS
            logger.warning(
                "API Key 存储%s PostgreSQL 失败，%s 秒内不再重试：%s",
                "写入" if write else "读取",
                int(_PG_RETRY_BACKOFF_SECONDS),
                _short(exc),
            )
        else:
            logger.warning("API Key 存储%s失败：%s", "写入" if write else "读取", _short(exc))

    def _note_healthy_locked(self) -> None:
        self._write_retry_after = 0.0
        self._read_retry_after = 0.0

    def _read_pg(self, op: Any) -> Any:
        with self._lock:
            if time.monotonic() < self._read_retry_after:
                raise ServiceError(
                    "api_key_store_unavailable", _UNAVAILABLE_MESSAGE, http_status=503
                )
            try:
                result = self._run_locked(op)
            except ServiceError:
                raise
            except Exception as exc:
                self._classify_locked(exc, write=False)
                raise ServiceError(
                    "api_key_store_unavailable", _UNAVAILABLE_MESSAGE, http_status=503
                ) from exc
            self._note_healthy_locked()
            return result

    def _write_pg(self, op: Any, *, retry: bool = True) -> Any:
        with self._lock:
            if time.monotonic() < self._write_retry_after:
                raise ServiceError(
                    "api_key_store_unavailable", _UNAVAILABLE_MESSAGE, http_status=503
                )
            try:
                result = self._run_locked(op, retry=retry)
            except ServiceError:
                raise
            except Exception as exc:
                self._classify_locked(exc, write=True)
                raise ServiceError(
                    "api_key_store_unavailable", _UNAVAILABLE_MESSAGE, http_status=503
                ) from exc
            self._note_healthy_locked()
            return result

    def list_ids(self) -> list[str]:
        """表里全部 id（PG 模式首次使用时对齐自增序号）。"""
        if not self._dsn:
            return []
        rows = self._read_pg(lambda conn: _json_rows(conn, f"SELECT id FROM {API_KEY_TABLE}"))
        return [str(row.get("id")) for row in rows if row.get("id")]

    def find_by_hash(self, key_hash: str) -> ApiKeyRecord | None:
        """按哈希精确取一行（命中唯一索引 uq_core_api_keys_hash）：认证热路径不扫全表。"""
        if not self._dsn:
            return None
        rows = self._read_pg(
            lambda conn: _json_rows(
                conn, f"SELECT * FROM {API_KEY_TABLE} WHERE key_hash = ? LIMIT 1", (key_hash,)
            )
        )
        if not rows or not hmac.compare_digest(str(rows[0].get("key_hash") or ""), key_hash):
            return None
        return _to_record(rows[0])

    def get(self, key_id: str) -> ApiKeyRecord | None:
        # 含 NUL 的 id 不可能出现在表里（写入时就被拒）：按不存在处理，不碰连接。
        if not self._dsn or "\x00" in key_id:
            return None
        rows = self._read_pg(
            lambda conn: _json_rows(conn, f"SELECT * FROM {API_KEY_TABLE} WHERE id = ?", (key_id,))
        )
        return _to_record(rows[0]) if rows else None

    def list_for(
        self, tenant_id: str, *, created_by: str | None = None, status: str | None = None
    ) -> list[ApiKeyRecord]:
        """按租户（可选：再按创建者 / 状态）列出行；租户隔离与归属判定在服务层，这里只按条件取。"""
        if not self._dsn:
            return []
        clauses = ["tenant_id = ?"]
        params: list[Any] = [_no_nul("tenant_id", tenant_id)]
        if created_by is not None:
            clauses.append("created_by = ?")
            params.append(_no_nul("created_by", created_by))
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        sql = f"SELECT * FROM {API_KEY_TABLE} WHERE {' AND '.join(clauses)} ORDER BY created_at, id"
        rows = self._read_pg(lambda conn: _json_rows(conn, sql, tuple(params)))
        return [_to_record(row) for row in rows]

    def next_id_number(self) -> int:
        """从 SEQUENCE 取下一个序号：只增不减——撤销删掉的行不回收编号，重启也不回退。"""
        rows = self._write_pg(
            lambda conn: _json_rows(
                conn, f"SELECT nextval('{API_KEY_ID_SEQUENCE}') AS number"
            )
        )
        number = rows[0].get("number") if rows else None
        if not isinstance(number, int):
            raise ServiceError("api_key_store_unavailable", _UNAVAILABLE_MESSAGE, http_status=503)
        return number

    def align_id_sequence(self, number: int) -> None:
        """把 SEQUENCE 抬到不小于 ``number``（只升不降）。

        表里已有的 ak-NNN 未必是它发的（旧快照一次性导入的行、升级前发的行），首次使用时对齐一次，
        新密钥才不会撞上这些行的主键。``number`` 为 0（表里没有 ak-NNN）时不动，全新部署的第一把仍是 ak-001。
        """
        if not self._dsn or number <= 0:
            return
        seq = API_KEY_ID_SEQUENCE
        self._write_pg(
            lambda conn: conn.execute(
                f"SELECT setval('{seq}', GREATEST((SELECT last_value FROM {seq}), ?::bigint))",
                (number,),
            )
        )

    @contextmanager
    def quota_zone(self) -> Iterator[None]:
        """把「数有效密钥 → 插入」合成一个进程内互斥区。

        每次读写本来就各自串行，但两次调用之间锁是松开的：PG 模式下创建请求由 to_thread 并发执行，
        分开做会各自读到「还差一把」再各自插入、一起越过每用户限额。锁可重入，区内的 ``list_for`` /
        ``insert`` 照常拿同一把锁。身份服务是 L1 快照服务、不能持有锁，所以互斥区开在存储上——它
        本来就有锁，也不随快照走。内存模式下没有别的线程与它竞争，只是一个空操作。
        """
        with self._lock:
            yield

    def insert(self, record: ApiKeyRecord) -> bool:
        """插入一把新密钥；id 已存在（或哈希撞上已有行）时不覆盖并返回 False。

        唯一性由表的主键与哈希唯一索引保证，调用方拿到 False 换下一个 id 重试即可，并发创建
        不会互相覆盖；旧快照导入也走这里，已有的行（状态可能更新）绝不被动。
        """
        if not self._dsn:
            return True
        row = _to_row(record)
        placeholders = ",".join("?" for _ in API_KEY_COLUMNS)
        sql = (
            f"INSERT INTO {API_KEY_TABLE} ({','.join(API_KEY_COLUMNS)}) VALUES ({placeholders}) "
            "ON CONFLICT DO NOTHING RETURNING id"
        )
        inserted = self._write_pg(
            lambda conn: conn.execute(sql, [row[col] for col in API_KEY_COLUMNS])
        )
        return bool(inserted)

    def update_status(self, key_id: str, status: str, *, only_if: str | None = None) -> bool:
        """改写状态，返回是否真的改了行；``only_if`` 限定只有仍处于该状态的行才改。

        认证路径上把 active 改成 expired 是记账式回写，带 ``only_if="active"`` 兜底：只改仍是 active
        的行——并发撤销已把这行删掉时，回写改不到任何行。内存模式字典就是存储，这里 no-op。
        """
        if not self._dsn:
            return True
        sql = f"UPDATE {API_KEY_TABLE} SET status = ? WHERE id = ?"
        params: list[Any] = [_no_nul("status", status), _no_nul("key_id", key_id)]
        if only_if is not None:
            sql += " AND status = ?"
            params.append(only_if)
        changed = self._write_pg(lambda conn: conn.execute(sql + " RETURNING id", params))
        return bool(changed)

    def delete(self, key_id: str) -> bool:
        """物理删除一行，返回是否真的删了行；行已不在（并发撤销先删了）为 False。

        撤销就是删行，不留 revoked 墓碑：这把密钥从此按「不存在」认证失败，谁在何时撤销了哪把
        密钥只在操作日志里留痕。内存模式字典就是存储，这里 no-op。
        """
        if not self._dsn:
            return True
        sql = f"DELETE FROM {API_KEY_TABLE} WHERE id = ? RETURNING id"
        changed = self._write_pg(lambda conn: conn.execute(sql, [_no_nul("key_id", key_id)]))
        return bool(changed)

    def import_legacy(self, records: Iterable[ApiKeyRecord]) -> list[str]:
        """旧快照一次性导入：逐行 ``insert``（已有的行不动），返回被跳过的 id。

        只有这一行自己的数据问题才跳过并告警——PG 按数据级拒绝（SQLSTATE 22 / 23 类）或进 SQL 前就被拒的值：
        它不进表、不能认证，别的密钥照常导入。其余失败都不是这一行的问题：库不可用（连接类故障，含退避窗口内
        直接抛出的 503）、语句超时（57014）、死锁（40P01）、序列化失败（40001）这类瞬态查询错误，以及表缺失、
        权限不足这类配置问题——照常抛出，调用方不要标记已加载，下次重试。判定是白名单：把「不是连接类故障」
        当成「这一行的数据被拒」会让一次死锁静默丢掉一把有效密钥且不再重试。
        """
        skipped: list[str] = []
        for record in records:
            try:
                self.insert(record)
            except (ServiceError, ValueError) as exc:
                # ValueError 是进 SQL 之前就被拒的数据（NUL）；ServiceError 看 cause——退避窗口里直接
                # 抛出的没有 cause，要重试。
                cause = exc.__cause__ if isinstance(exc, ServiceError) else exc
                if cause is None or not _is_row_data_rejection(cause):
                    raise
                skipped.append(record.id)
                logger.warning(
                    "旧快照里的 API Key %s 被存储拒收，已跳过（不进表、不能认证）：%s",
                    record.id,
                    _short(cause),
                )
        return skipped

    def touch_last_used(self, key_id: str, last_used_at: str) -> None:
        """尽力而为的回写：失败只告警 / 退避，不影响已经通过认证的请求。"""
        if not self._dsn:
            return
        with self._lock:
            if time.monotonic() < self._write_retry_after:
                return
            try:
                self._run_locked(
                    lambda conn: conn.execute(
                        f"UPDATE {API_KEY_TABLE} SET last_used_at = ? WHERE id = ?",
                        (last_used_at, key_id),
                    )
                )
            except Exception as exc:  # noqa: BLE001
                self._classify_locked(exc, write=True)
                return
            self._note_healthy_locked()
