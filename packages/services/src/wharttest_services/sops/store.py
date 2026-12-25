"""流程 SOP 定义存储层（InMemory + PostgreSQL 16 直写，不进 L1 pickle 快照）。

按租户隔离（WHTEST-949）：每条流程归属一个租户，所有读写都必须显式带 ``tenant_id``，
仓库层强制按 ``(tenant_id, id)`` 定位，默认流程（``is_default``）也按租户各自一份。
"""

from __future__ import annotations

import copy
import json
import logging
import re
import threading
from typing import Any, Protocol

from ..item_scope import normalize_scope
from ..pg_driver import PostgresWireConnection

logger = logging.getLogger("wharttest.sops.store")

_PG_CONNECT_TIMEOUT = 5.0
_PG_STATEMENT_TIMEOUT_MS = 5000

# 与 ``core_ai_sops.tenant_id`` 的列默认值、identity 服务的默认租户一致：历史行与未带租户的调用都归默认租户。
DEFAULT_TENANT_ID = "t-1"

SOP_COLUMNS: tuple[str, ...] = (
    "id",
    "tenant_id",
    "name",
    "name_en",
    "description",
    "description_en",
    "instructions",
    "default_model_id",
    "steps_json",
    "is_default",
    "scope",
    "owner_user_id",
    "updated_at",
)

# 日志里只允许出现抹掉口令的错误摘要：URL 形式的 user:pass@ 与 libpq 形式的 password=... 都要盖住。
_DSN_CREDENTIAL_RE = re.compile(r"\b(postgres(?:ql)?(?:\+[a-z0-9_]+)?://[^/\s:@]+):[^@\s/]+@", re.IGNORECASE)
_PASSWORD_KV_RE = re.compile(r"\b(password|pwd)\s*=\s*[^\s;'\"() ]+", re.IGNORECASE)
_ERROR_SUMMARY_MAX = 300


class SopStoreUnavailable(RuntimeError):
    """PostgreSQL 不可达或发生存储错误时抛出，由服务层转为 503 fail-closed。"""


class SopIdConflict(RuntimeError):
    """只插不改的创建撞上租户内已有的同 id 流程（PG 主键冲突），由服务层转为 409 sop_id_conflict。"""


def _error_summary(exc: BaseException) -> str:
    """异常文本的安全摘要（只进日志）：压成单行、抹掉 DSN 口令、截断，方便定位又不带凭据。"""
    text = " ".join(str(exc).split()) or type(exc).__name__
    text = _DSN_CREDENTIAL_RE.sub(r"\1:***@", text)
    text = _PASSWORD_KV_RE.sub(r"\1=***", text)
    if len(text) > _ERROR_SUMMARY_MAX:
        text = text[:_ERROR_SUMMARY_MAX] + "…"
    return text


def _is_unique_violation(exc: BaseException) -> bool:
    """驱动把 PG ErrorResponse 的各字段用 `` | `` 拼成一段文本，SQLSTATE 23505（唯一约束冲突）单独成段。"""
    return "| 23505 |" in str(exc)


# 默认翻转按租户串行：事务里第一条语句先拿租户级事务咨询锁（先于任何行锁），后到者等先到者提交后才取
# 快照，因而一定看得到先到者刚新建 / 改动的行——READ COMMITTED 下单条 UPDATE 看不到语句开始后才提交
# 的新行，光靠行锁会漏掉并发「新建并设默认」的那一行而留下双默认（WHTEST-955）。
_DEFAULT_FLIP_LOCK_PREFIX = "wharttest.core_ai_sops.default:"


def _default_flip_lock(tenant_id: str) -> list[tuple[str, tuple[Any, ...]]]:
    return [
        (
            "SELECT pg_advisory_xact_lock(hashtext(?))",
            (_DEFAULT_FLIP_LOCK_PREFIX + tenant_id,),
        )
    ]


def _normalize_row(raw: dict[str, Any]) -> dict[str, Any]:
    steps_raw = raw.get("steps_json")
    if isinstance(steps_raw, str):
        try:
            steps = json.loads(steps_raw)
        except ValueError:
            steps = []
    elif isinstance(steps_raw, list):
        steps = steps_raw
    else:
        steps = []
    return {
        "id": str(raw.get("id") or ""),
        "tenant_id": str(raw.get("tenant_id") or "").strip() or DEFAULT_TENANT_ID,
        "name": str(raw.get("name") or ""),
        "name_en": str(raw.get("name_en") or ""),
        "description": str(raw.get("description") or ""),
        "description_en": str(raw.get("description_en") or ""),
        "instructions": str(raw.get("instructions") or ""),
        "default_model_id": str(raw.get("default_model_id") or ""),
        "steps_json": json.dumps(steps if isinstance(steps, list) else [], ensure_ascii=False),
        "is_default": 1 if int(raw.get("is_default") or 0) else 0,
        # 可见范围走 item_scope：缺字段的历史记录按 public（见 item_scope 模块说明）。
        "scope": normalize_scope(raw.get("scope")),
        "owner_user_id": str(raw.get("owner_user_id") or ""),
        "updated_at": str(raw.get("updated_at") or ""),
    }


class SopStore(Protocol):
    def list_sops(self, *, tenant_id: str) -> list[dict[str, Any]]: ...

    def get_sop(self, sop_id: str, *, tenant_id: str) -> dict[str, Any] | None: ...

    def upsert_sop(
        self,
        row: dict[str, Any],
        *,
        tenant_id: str,
        set_as_default: bool = False,
        insert_only: bool = False,
    ) -> dict[str, Any]: ...

    def set_default_sop(self, sop_id: str | None, *, tenant_id: str) -> None: ...

    def delete_sop(self, sop_id: str, *, tenant_id: str) -> bool: ...

    def reset(self) -> None: ...


def _sort_rows(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    items.sort(key=lambda r: (0 if r["is_default"] else 1, r["updated_at"]), reverse=False)
    items.sort(key=lambda r: r["updated_at"], reverse=True)
    items.sort(key=lambda r: 0 if r["is_default"] else 1)
    return items


class InMemorySopStore:
    """显式内存模式（WHARTTEST_MEMORY_ONLY=1 / 单测）使用的线程安全存储，行按 ``(tenant_id, id)`` 归属。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._rows: dict[tuple[str, str], dict[str, Any]] = {}

    def list_sops(self, *, tenant_id: str) -> list[dict[str, Any]]:
        with self._lock:
            items = [copy.deepcopy(r) for (tid, _), r in self._rows.items() if tid == tenant_id]
        return _sort_rows(items)

    def get_sop(self, sop_id: str, *, tenant_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._rows.get((tenant_id, sop_id))
            return copy.deepcopy(row) if row is not None else None

    def upsert_sop(
        self,
        row: dict[str, Any],
        *,
        tenant_id: str,
        set_as_default: bool = False,
        insert_only: bool = False,
    ) -> dict[str, Any]:
        # 归属以调用方传入的租户为准：行里自带的 tenant_id 不能把写入挪到别的租户。
        norm = _normalize_row({**row, "tenant_id": tenant_id})
        with self._lock:
            key = (tenant_id, norm["id"])
            if insert_only and key in self._rows:
                raise SopIdConflict(norm["id"])
            if set_as_default:
                for (tid, _), existing in self._rows.items():
                    if tid == tenant_id:
                        existing["is_default"] = 0
                norm["is_default"] = 1
            elif key in self._rows:
                # 不设默认的更新不碰默认位：保留现值而不是写回读到的旧值——读与写之间别人可能已把默认
                # 切到别的流程，写回旧值会与之形成双默认（WHTEST-955）。
                norm["is_default"] = self._rows[key]["is_default"]
            self._rows[key] = copy.deepcopy(norm)
            return copy.deepcopy(norm)

    def set_default_sop(self, sop_id: str | None, *, tenant_id: str) -> None:
        with self._lock:
            for (tid, sid), existing in self._rows.items():
                if tid == tenant_id:
                    existing["is_default"] = 1 if (sop_id and sid == sop_id) else 0

    def delete_sop(self, sop_id: str, *, tenant_id: str) -> bool:
        with self._lock:
            return self._rows.pop((tenant_id, sop_id), None) is not None

    def reset(self) -> None:
        with self._lock:
            self._rows.clear()


class PgSopStore:
    """PostgreSQL 16 直写存储（``core_ai_sops``）。PG 不可用时显式抛 SopStoreUnavailable。

    仓库自研驱动 ``PostgresWireConnection`` 走简单查询协议：``execute(sql, params)`` 直接返回按列名
    组织的字典列表（纯数字文本自动转 int、NULL 为 None），每条语句默认自动提交、没有游标与
    ``rowcount``；多条语句必须同生共死时用驱动的 ``begin`` / ``commit`` 放进同一事务（``_run(atomic=True)``），
    ``statement_timeout`` 要在连接后用 ``SET`` 设置。
    """

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn

    def _connect(self) -> PostgresWireConnection:
        try:
            conn = PostgresWireConnection(self._dsn, timeout=_PG_CONNECT_TIMEOUT)
            try:
                conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
            except Exception:
                conn.close()
                raise
            return conn
        except Exception as exc:  # noqa: BLE001 - 连接 / 认证 / 超时抛出的异常类型不一，统一 fail-closed
            logger.warning("SOP PG 连接失败：%s", _error_summary(exc))
            raise SopStoreUnavailable("PostgreSQL 不可用，无法访问流程 SOP 存储") from exc

    def _run(
        self,
        statements: list[tuple[str, tuple[Any, ...]]],
        *,
        action: str,
        atomic: bool = False,
        conflict: Exception | None = None,
    ) -> list[dict[str, Any]]:
        """打开连接、顺序执行并关闭；任何失败都包装成 SopStoreUnavailable（fail-closed）。

        ``atomic=True`` 时多条语句放进同一事务：任一失败整体回滚（退出 ``with`` 时驱动补 ROLLBACK），
        不会只生效一半；``conflict`` 给定异常实例时，唯一约束冲突（SQLSTATE 23505）改抛它而不是 503。
        """
        with self._connect() as conn:
            rows: list[dict[str, Any]] = []
            try:
                if atomic:
                    conn.begin()
                for sql, params in statements:
                    rows = conn.execute(sql, params)
                if atomic:
                    conn.commit()
            except Exception as exc:  # noqa: BLE001 - 驱动把 SQL 错误统一包成 RuntimeError，只做 fail-closed 包装
                logger.warning("SOP PG %s：%s", action, _error_summary(exc))
                if conflict is not None and _is_unique_violation(exc):
                    raise conflict from exc
                raise SopStoreUnavailable(f"{action}：{type(exc).__name__}") from exc
            return rows

    def list_sops(self, *, tenant_id: str) -> list[dict[str, Any]]:
        cols = ", ".join(SOP_COLUMNS)
        rows = self._run(
            [
                (
                    f"SELECT {cols} FROM core_ai_sops WHERE tenant_id = ? "
                    "ORDER BY is_default DESC, updated_at DESC",
                    (tenant_id,),
                )
            ],
            action="读取流程 SOP 列表失败",
        )
        return [_normalize_row(r) for r in rows]

    def get_sop(self, sop_id: str, *, tenant_id: str) -> dict[str, Any] | None:
        cols = ", ".join(SOP_COLUMNS)
        rows = self._run(
            [
                (
                    f"SELECT {cols} FROM core_ai_sops WHERE id = ? AND tenant_id = ?",
                    (sop_id, tenant_id),
                )
            ],
            action="读取流程 SOP 失败",
        )
        return _normalize_row(rows[0]) if rows else None

    def upsert_sop(
        self,
        row: dict[str, Any],
        *,
        tenant_id: str,
        set_as_default: bool = False,
        insert_only: bool = False,
    ) -> dict[str, Any]:
        norm = _normalize_row({**row, "tenant_id": tenant_id})
        if set_as_default:
            norm["is_default"] = 1
        cols = ", ".join(SOP_COLUMNS)
        placeholders = ", ".join("?" for _ in SOP_COLUMNS)
        if insert_only:
            # 创建只插不改：并发同 id 创建由主键冲突裁定（后者 409），不再静默覆盖前者（WHTEST-955）。
            sql = f"INSERT INTO core_ai_sops ({cols}) VALUES ({placeholders})"
        else:
            # 冲突键是租户内的 (tenant_id, id)：归属列不参与更新，别的租户的同名流程互不影响。
            # 不设默认的保存也不碰 is_default——保留库里的现值而不是写回读到的旧值：读与写之间别人可能
            # 已把默认切到别的流程，写回旧值会与之形成双默认（WHTEST-955）。
            preserved = ("id", "tenant_id") if set_as_default else ("id", "tenant_id", "is_default")
            updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in SOP_COLUMNS if c not in preserved)
            sql = (
                f"INSERT INTO core_ai_sops ({cols}) VALUES ({placeholders}) "
                f"ON CONFLICT (tenant_id, id) DO UPDATE SET {updates}"
            )
        statements: list[tuple[str, tuple[Any, ...]]] = []
        if set_as_default:
            # 设默认时「清其他行」与「写入本行」必须同生共死（同一事务）：否则清位已提交而置位失败会
            # 留下零默认，两次调用交错会留下双默认（WHTEST-955）；事务开头先拿租户级咨询锁，
            # 与 set_default_sop 及并发的新建默认行串行。
            statements.extend(_default_flip_lock(tenant_id))
            statements.append(
                (
                    "UPDATE core_ai_sops SET is_default = 0 WHERE tenant_id = ? AND id <> ?",
                    (tenant_id, norm["id"]),
                )
            )
        statements.append((sql, tuple(norm[c] for c in SOP_COLUMNS)))
        self._run(
            statements,
            action="保存流程 SOP 失败",
            atomic=set_as_default,
            conflict=SopIdConflict(norm["id"]) if insert_only else None,
        )
        return copy.deepcopy(norm)

    def set_default_sop(self, sop_id: str | None, *, tenant_id: str) -> None:
        # 清位 + 置位合并成一条语句（WHTEST-955）：简单查询协议逐条自动提交，拆成两条会在置位失败时
        # 留下零默认、在并发时交错留下双默认。
        if sop_id:
            sql = (
                "UPDATE core_ai_sops SET is_default = CASE WHEN id = ? THEN 1 ELSE 0 END "
                "WHERE tenant_id = ?"
            )
            params: tuple[Any, ...] = (sop_id, tenant_id)
        else:
            sql = "UPDATE core_ai_sops SET is_default = 0 WHERE tenant_id = ?"
            params = (tenant_id,)
        # 事务里先拿租户级咨询锁再翻转：与「保存并设默认」串行，后到者等先到者提交后才取快照，
        # 一定看得到先到者刚建的行；并发翻转也不再靠 PG 死锁检测（40P01 → 503）收场。
        self._run(
            [*_default_flip_lock(tenant_id), (sql, params)], action="设置默认流程 SOP 失败", atomic=True
        )

    def delete_sop(self, sop_id: str, *, tenant_id: str) -> bool:
        # 驱动没有 rowcount，用 RETURNING 判断是否真的删到了行。
        rows = self._run(
            [
                (
                    "DELETE FROM core_ai_sops WHERE id = ? AND tenant_id = ? RETURNING id",
                    (sop_id, tenant_id),
                )
            ],
            action="删除流程 SOP 失败",
        )
        return bool(rows)

    def reset(self) -> None:
        self._run([("DELETE FROM core_ai_sops", ())], action="清空流程 SOP 失败")
