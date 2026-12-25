"""节点环境初始化包库（离线派发切片一：登记 / 管理与分片下载的元数据与文件）。

按 `os + arch + component + version` 登记离线安装包：文件落
`WHARTTEST_STORAGE_DIR/node-env-packages/files/`，元数据落 PG `core_node_env_artifacts`
（显式内存模式回落进程内 dict，测试 / 演示用）。

设计裁决（2026-12-16，见 docs/AGENT-EXECUTION-ARCHITECTURE.md 环境初始化节）：
- 平台只派发「指令 + 文件」，安装执行逻辑内置于节点二进制（env.init，后续切片）；
  本模块只负责登记、管理与向节点传输，绝不在服务端解包或执行任何包内容。
- 下载端点只认节点令牌（处理器内 verify_node_token_async），在 app.py 的
  `/api/v1/nodes/env-package-files/` 专用前缀下豁免会话鉴权——该前缀下只许注册下载这一条 GET。
- 词表（component / os / arch）是封闭集合：与节点探测词表、打包脚本三方对齐，新增值是跨端契约变更。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
from datetime import UTC, datetime
from typing import Any

from wharttest_contracts import ServiceError
from wharttest_contracts.auth import resolve_default_data_directory

from .oplogs import CoreOperationLogService
from .pg_driver import PostgresWireConnection

logger = logging.getLogger("wharttest.nodes")

PACKAGE_TABLE = "core_node_env_artifacts"

PACKAGE_COMPONENTS: frozenset[str] = frozenset({"nodejs", "playwright", "browser"})
PACKAGE_OS: frozenset[str] = frozenset({"windows", "linux", "darwin"})
PACKAGE_ARCHES: frozenset[str] = frozenset({"amd64", "arm64", "loong64"})

# 单包上限：Chromium ~200MB、Node 运行时 ~50MB，留 20 倍余量防误传整盘镜像。
MAX_PACKAGE_BYTES = 4 * 1024 * 1024 * 1024

_PG_RETRY_BACKOFF_SECONDS = 30.0
_PG_CONNECT_TIMEOUT = 3.0
_PG_STATEMENT_TIMEOUT_MS = 30000

_IS_INFRA = CoreOperationLogService._is_infra_error

_PACKAGE_COLUMNS: tuple[str, ...] = (
    "id",
    "tenant_id",
    "component",
    "os_name",
    "arch",
    "version",
    "filename",
    "size_bytes",
    "sha256",
    "storage_path",
    "note",
    "created_by",
    "created_at",
    "updated_at",
)

# version 的统一口径：上传端与节点端 env.init 用同一正则，不合规版本入库即拦（WHTEST-1670）。
PACKAGE_VERSION_RE = re.compile(r"^[A-Za-z0-9._+-]{1,64}$")

_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _short(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:300]


def normalize_package_row(row: dict[str, Any]) -> dict[str, Any]:
    """行 → 对外形状；storage_path 是服务端内部路径，绝不出响应。"""
    return {
        "id": str(row.get("id") or ""),
        "component": str(row.get("component") or ""),
        "os": str(row.get("os_name") or ""),
        "arch": str(row.get("arch") or ""),
        "version": str(row.get("version") or ""),
        "filename": str(row.get("filename") or ""),
        "sizeBytes": int(row.get("size_bytes") or 0),
        "sha256": str(row.get("sha256") or ""),
        "note": str(row.get("note") or ""),
        "createdBy": str(row.get("created_by") or ""),
        "createdAt": str(row.get("created_at") or ""),
    }


def _json_rows(conn: Any, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    rows = conn.execute(f"SELECT row_to_json(x) AS payload FROM ({sql}) x", params)
    out: list[dict[str, Any]] = []
    for item in rows:
        try:
            payload = json.loads(item["payload"])
        except (ValueError, TypeError, KeyError):
            continue
        if isinstance(payload, dict):
            out.append(payload)
    return out


def _json_write(conn: Any, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    rows = conn.execute(
        f"WITH changed AS ({sql}) SELECT row_to_json(changed) AS payload FROM changed", params
    )
    out: list[dict[str, Any]] = []
    for item in rows:
        try:
            payload = json.loads(item["payload"])
        except (ValueError, TypeError, KeyError):
            continue
        if isinstance(payload, dict):
            out.append(payload)
    return out


def sanitize_filename(name: str) -> str:
    """包文件名只留安全字符，防路径拼接；空结果回退固定名（真正落盘名以 artifact id 为前缀）。"""
    cleaned = _SAFE_FILENAME_RE.sub("_", os.path.basename(str(name or "")).strip())
    return cleaned[:160] or "package.bin"


class NodeEnvPackageService:
    """环境初始化包库：元数据（PG / 内存双模式）+ 包文件落盘与流式读取。"""

    def __init__(self) -> None:
        self._dsn: str | None = None
        self._lock = threading.Lock()
        self._conn: PostgresWireConnection | None = None
        self._conn_dsn: str | None = None
        self._write_retry_after: float = 0.0
        self._read_retry_after: float = 0.0
        self._mem_packages: dict[str, dict[str, Any]] = {}
        self._root: str | None = None

    # ---------- 接线 ----------

    @property
    def needs_io(self) -> bool:
        return bool(self._dsn)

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
            self._mem_packages.clear()

    def close(self) -> None:
        with self._lock:
            self._close_connection()

    def set_root(self, root: str) -> None:
        self._root = str(root or "").strip() or None

    def _root_dir(self) -> str:
        if self._root:
            return self._root
        return os.path.join(resolve_default_data_directory(), "node-env-packages")

    def _package_dir(self) -> str:
        path = os.path.join(self._root_dir(), "files")
        os.makedirs(path, exist_ok=True)
        return path

    # ---------- PG 基础 ----------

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
                "node_package_store_unavailable",
                "环境初始化包库未绑定 PostgreSQL。",
                http_status=503,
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
        # 单条 wire 连接不并发复用：所有 PG 往返都在实例锁内串行（并发 to_thread 请求
        # 交错写同一连接会把帧搞串——与 node_store 同一约束，这里必须真拿锁）。
        for attempt in (1, 2) if retry else (1,):
            with self._lock:
                conn = self._connection()
                try:
                    return op(conn)
                except Exception as exc:
                    self._close_connection()
                    if attempt == 2 or isinstance(exc, TimeoutError) or not _IS_INFRA(exc):
                        raise
        return None

    def _read_pg(self, op: Any) -> Any:
        if time.monotonic() < self._read_retry_after:
            raise ServiceError(
                "node_package_store_unavailable",
                "环境初始化包库（PostgreSQL）当前不可用，请稍后重试。",
                http_status=503,
            )
        try:
            result = self._run_locked(op)
        except ServiceError:
            raise
        except Exception as exc:
            self._read_retry_after = time.monotonic() + _PG_RETRY_BACKOFF_SECONDS
            logger.warning("包库读取 PostgreSQL 失败：%s", _short(exc))
            raise ServiceError(
                "node_package_store_unavailable",
                "环境初始化包库（PostgreSQL）当前不可用，请稍后重试。",
                http_status=503,
            ) from exc
        return result

    def _write_pg(self, op: Any) -> Any:
        if time.monotonic() < self._write_retry_after:
            raise ServiceError(
                "node_package_store_unavailable",
                "环境初始化包库（PostgreSQL）当前不可用，请稍后重试。",
                http_status=503,
            )
        try:
            result = self._run_locked(op)
        except ServiceError:
            raise
        except Exception as exc:
            self._write_retry_after = time.monotonic() + _PG_RETRY_BACKOFF_SECONDS
            self._read_retry_after = self._write_retry_after
            logger.warning("包库写入 PostgreSQL 失败：%s", _short(exc))
            raise ServiceError(
                "node_package_store_unavailable",
                "环境初始化包库（PostgreSQL）当前不可用，请稍后重试。",
                http_status=503,
            ) from exc
        return result

    # ---------- 查询 ----------

    def list_artifacts(self, tenant_id: str | None = None) -> list[dict[str, Any]]:
        if not self._dsn:
            with self._lock:
                rows = sorted(
                    self._mem_packages.values(), key=lambda r: str(r.get("created_at") or "")
                )
            return [
                normalize_package_row(r)
                for r in rows
                if not tenant_id or str(r.get("tenant_id") or "") == tenant_id
            ]
        params: tuple[Any, ...] = ()
        where = ""
        if tenant_id:
            where = " WHERE tenant_id = ?"
            params = (tenant_id,)
        rows = self._read_pg(
            lambda conn: _json_rows(
                conn, f"SELECT * FROM {PACKAGE_TABLE}{where} ORDER BY created_at ASC", params
            )
        )
        return [normalize_package_row(r) for r in rows]

    def get_artifact(self, artifact_id: str, tenant_id: str | None = None) -> dict[str, Any] | None:
        clean = str(artifact_id or "").strip()
        if not self._dsn:
            with self._lock:
                row = self._mem_packages.get(clean)
            if row is not None and tenant_id and str(row.get("tenant_id") or "") != tenant_id:
                return None
            return normalize_package_row(row) if row else None
        sql = f"SELECT * FROM {PACKAGE_TABLE} WHERE id = ?"
        params: tuple[Any, ...] = (clean,)
        if tenant_id:
            sql += " AND tenant_id = ?"
            params = (clean, tenant_id)
        rows = self._read_pg(lambda conn: _json_rows(conn, sql, params))
        return normalize_package_row(rows[0]) if rows else None

    # ---------- 写入 ----------

    def insert_artifact(
        self,
        *,
        artifact_id: str | None = None,
        tenant_id: str = "t-1",
        component: str,
        os_name: str,
        arch: str,
        version: str,
        filename: str,
        size_bytes: int,
        sha256: str,
        note: str,
        created_by: str,
        storage_path: str,
    ) -> dict[str, Any]:
        """登记一条安装包元数据；storage_path 是包目录内的相对路径（<artifact_id>__<安全文件名>）。

        artifact_id 由调用方（prepare_artifact 先落盘后登记）显式传入以保证「文件前缀 = 库内 id」；
        直接调用时省略，自动生成。
        """
        now = _now_iso()
        artifact_id = str(artifact_id or "").strip() or f"nepkg_{secrets.token_hex(10)}"
        row = {
            "id": artifact_id,
            "tenant_id": str(tenant_id or "t-1"),
            "component": component,
            "os_name": os_name,
            "arch": arch,
            "version": version,
            "filename": filename,
            "size_bytes": int(size_bytes),
            "sha256": sha256,
            "storage_path": storage_path,
            "note": note,
            "created_by": created_by,
            "created_at": now,
            "updated_at": now,
        }
        if not self._dsn:
            with self._lock:
                self._mem_packages[artifact_id] = dict(row)
            return normalize_package_row(row)
        placeholders = ",".join("?" for _ in _PACKAGE_COLUMNS)
        sql = f"INSERT INTO {PACKAGE_TABLE} ({','.join(_PACKAGE_COLUMNS)}) VALUES ({placeholders})"
        self._write_pg(lambda conn: conn.execute(sql, tuple(row[c] for c in _PACKAGE_COLUMNS)))
        return normalize_package_row(row)

    def prepare_artifact(
        self,
        *,
        tenant_id: str = "t-1",
        component: str,
        os_name: str,
        arch: str,
        version: str,
        filename: str,
        note: str,
        created_by: str,
        source: Any,
    ) -> dict[str, Any]:
        """上传一条安装包：先分配正式 id 落盘（同程算 sha256 / 大小），成功才登记入库。

        任一步失败都清理半成品文件；空文件按 400 拒绝。
        """
        artifact_id = f"nepkg_{secrets.token_hex(10)}"
        try:
            safe_name, total, digest = self.write_package_file(artifact_id, filename, source)
        except ServiceError:
            self.remove_package_file(f"{artifact_id}__{sanitize_filename(filename)}")
            raise
        if total == 0:
            self.remove_package_file(f"{artifact_id}__{safe_name}")
            raise ServiceError("node_package_invalid", "上传内容为空。", http_status=400)
        try:
            return self.insert_artifact(
                artifact_id=artifact_id,
                tenant_id=tenant_id,
                component=component,
                os_name=os_name,
                arch=arch,
                version=version,
                filename=safe_name,
                size_bytes=total,
                sha256=digest,
                note=note,
                created_by=created_by,
                storage_path=f"{artifact_id}__{safe_name}",
            )
        except ServiceError:
            self.remove_package_file(f"{artifact_id}__{safe_name}")
            raise

    def delete_artifact(self, artifact_id: str, tenant_id: str | None = None) -> dict[str, Any] | None:
        """删除登记并返回被删行（供调用方清理文件）；不存在回 None。"""
        clean = str(artifact_id or "").strip()
        if not self._dsn:
            with self._lock:
                row = self._mem_packages.get(clean)
                if row is not None and tenant_id and str(row.get("tenant_id") or "") != tenant_id:
                    row = None
                if row is not None:
                    self._mem_packages.pop(clean, None)
            return normalize_package_row(row) if row else None
        sql = f"DELETE FROM {PACKAGE_TABLE} WHERE id = ?"
        params: tuple[Any, ...] = (clean,)
        if tenant_id:
            sql += " AND tenant_id = ?"
            params = (clean, tenant_id)
        rows = self._write_pg(lambda conn: _json_write(conn, f"{sql} RETURNING *", params))
        return normalize_package_row(rows[0]) if rows else None

    # ---------- 文件 ----------

    def artifact_file_path(self, storage_path: str) -> str:
        """storage_path → 绝对路径；越出包目录即拒（fail-closed，防落库值被篡改后的路径逃逸）。"""
        root = os.path.realpath(self._package_dir())
        full = os.path.realpath(os.path.join(root, str(storage_path or "")))
        if full != root and not full.startswith(root + os.sep):
            raise ServiceError("node_package_path_invalid", "包文件路径非法。", http_status=500)
        return full

    def write_package_file(
        self, artifact_id: str, filename: str, source: Any
    ) -> tuple[str, int, str]:
        """流式落盘 + 同程计算 sha256 / 大小；超出上限即中止并清理半成品，返回 (安全文件名, 字节数, sha256)。

        source 是带 ``read(size)`` 的文件型对象（FastAPI multipart 的 spooled file），同步读；
        调用方负责放到线程里跑（asyncio.to_thread），避免大文件阻塞事件循环。
        """
        safe_name = sanitize_filename(filename)
        target = os.path.join(self._package_dir(), f"{artifact_id}__{safe_name}")
        digest = hashlib.sha256()
        total = 0
        tmp_path = f"{target}.part"
        try:
            with open(tmp_path, "wb") as sink:
                while True:
                    chunk = source.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_PACKAGE_BYTES:
                        raise ServiceError(
                            "node_package_too_large",
                            f"安装包超出上限（>{MAX_PACKAGE_BYTES // (1024 * 1024)} MB）。",
                            http_status=413,
                        )
                    digest.update(chunk)
                    sink.write(chunk)
                sink.flush()
                os.fsync(sink.fileno())
            os.replace(tmp_path, target)
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
        return safe_name, total, digest.hexdigest()

    def remove_package_file(self, storage_path: str) -> None:
        try:
            os.remove(self.artifact_file_path(storage_path))
        except FileNotFoundError:
            return

    def open_package_file(self, storage_path: str) -> Any:
        return open(self.artifact_file_path(storage_path), "rb")

    def status(self) -> dict[str, Any]:
        return {
            "backend": "postgresql" if self._dsn else "memory",
            "packages": len(self._mem_packages),
        }
