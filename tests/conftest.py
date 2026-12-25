from __future__ import annotations

import os
import time
from collections.abc import Iterator
from functools import lru_cache
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit
from uuid import uuid4

import pytest
from wharttest_services.core_plugins import CoreServicesContainer
from wharttest_services.persistence import CORE_SCHEMA_DDL, DEFAULT_POSTGRES_DSN
from wharttest_services.pg_driver import PostgresWireConnection

from tests.fixtures.demo_seeds import apply_demo_seeds

# 测试默认使用显式内存模式（等价 WHARTTEST_MEMORY_ONLY=1）：pytest 进程里任何
# create_app() / PlatformRuntime() 都不会连接本机 PostgreSQL，也不会把数据写进
# 真实库。需要验证真实落盘的用例显式传 database_url=<postgres_test_dsn>。
os.environ["WHARTTEST_MEMORY_ONLY"] = "1"
# 存量单测默认免登录直接调用接口（模拟已认证管理员），真鉴权用例显式传 require_auth=True。
os.environ.setdefault("WHARTTEST_REQUIRE_AUTH", "0")
# 测试默认隔离工作区预置插件目录（PG 集成用例若显式传入 bundled_plugins_dir 仍可覆盖）。
os.environ.setdefault("WHARTTEST_BUNDLED_PLUGINS_DIR", "none")

_PG_SCHEMES = ("postgresql://", "postgresql+psycopg://", "postgres://")
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _normalize_pg_host(host: str) -> str:
    norm = host.strip().lower()
    return "loopback" if norm in _LOOPBACK_HOSTS else norm


def _parse_pg_target(dsn: str) -> tuple[str, int, str] | None:
    raw = dsn.strip()
    if not raw.startswith(_PG_SCHEMES):
        return None
    parts = urlsplit(raw)
    try:
        port = parts.port or 5432
    except ValueError:
        return None
    host = _normalize_pg_host(parts.hostname or "127.0.0.1")
    database = unquote((parts.path or "/wharttest").lstrip("/")) or "wharttest"
    return (host, port, database)


def _protected_pg_targets() -> set[tuple[str, int, str]]:
    """Return non-test PG (host, port, db) targets that pytest must never touch."""
    targets: set[tuple[str, int, str]] = set()
    for raw in (
        DEFAULT_POSTGRES_DSN,
        os.environ.get("WHARTTEST_TEST_DATABASE_URL", ""),
        os.environ.get("DATABASE_URL", ""),
    ):
        target = _parse_pg_target(raw)
        if target is None:
            continue
        _, _, database = target
        if database == "postgres" or database.startswith("wharttest_test_"):
            continue
        targets.add(target)
    return targets


def _install_postgres_guard() -> None:
    """Prevent tests from silently connecting to the local/non-test PostgreSQL DB."""
    if getattr(PostgresWireConnection._connect_and_authenticate, "_wharttest_pytest_guard", False):
        return
    orig_connect = PostgresWireConnection._connect_and_authenticate

    def _guarded_connect(self: PostgresWireConnection) -> None:
        target = (_normalize_pg_host(self.host), self.port, self.database)
        if target in _protected_pg_targets():
            raise RuntimeError(
                f"Refusing to connect to non-test PostgreSQL database {self.database!r} "
                f"at {self.host}:{self.port} inside pytest; use the `postgres_test_dsn` "
                "fixture or an unreachable port such as 127.0.0.1:1."
            )
        orig_connect(self)

    _guarded_connect._wharttest_pytest_guard = True  # type: ignore[attr-defined]
    PostgresWireConnection._connect_and_authenticate = _guarded_connect  # type: ignore[method-assign]


_install_postgres_guard()


def _install_fastapi_test_caches() -> None:
    """仅测试期缓存不可变的 FastAPI/Starlette 路由编译产物（TypeAdapter 与 compile_path）。

    全量 pytest 中会反复调用上千次 ``create_app()``，每次都会为相同的 380+ 条路由重新编译
    Pydantic TypeAdapter 与 Starlette 路径正则（占单次 ``create_app()`` 耗时的大头）。
    这两类产物均为不可变、线程安全的只读对象，跨用例复用不引入任何可变状态串扰。
    """
    import fastapi.routing as fa_routing
    import starlette.routing as st_routing
    from fastapi._compat import v2 as fa_v2

    if not getattr(st_routing.compile_path, "_wharttest_cached", False):
        cached_compile = lru_cache(maxsize=2048)(st_routing.compile_path)
        cached_compile._wharttest_cached = True  # type: ignore[attr-defined]
        st_routing.compile_path = cached_compile  # type: ignore[assignment]
        if hasattr(fa_routing, "compile_path"):
            fa_routing.compile_path = cached_compile  # type: ignore[assignment]

    if not getattr(fa_v2.ModelField.__post_init__, "_wharttest_cached", False):
        orig_post_init = fa_v2.ModelField.__post_init__
        ta_cache: dict[Any, Any] = {}

        def _make_hashable(obj: Any) -> Any:
            if isinstance(obj, (str, int, float, bool, bytes, type(None), type)):
                return obj
            if isinstance(obj, tuple):
                return tuple(_make_hashable(item) for item in obj)
            if isinstance(obj, list):
                return ("__list__", tuple(_make_hashable(item) for item in obj))
            if isinstance(obj, dict):
                return ("__dict__", tuple(sorted((k, _make_hashable(v)) for k, v in obj.items())))
            if isinstance(obj, set):
                return ("__set__", frozenset(_make_hashable(item) for item in obj))
            hash(obj)
            return obj

        def _cached_post_init(self: fa_v2.ModelField) -> None:
            field_dict = fa_v2.asdict(self.field_info)
            try:
                key = (
                    field_dict["annotation"],
                    _make_hashable(field_dict["metadata"]),
                    _make_hashable(field_dict["attributes"]),
                    _make_hashable(self.config),
                )
            except TypeError:
                orig_post_init(self)
                return
            cached = ta_cache.get(key)
            if cached is not None:
                self._type_adapter = cached
                return
            orig_post_init(self)
            ta_cache[key] = self._type_adapter

        _cached_post_init._wharttest_cached = True  # type: ignore[attr-defined]
        fa_v2.ModelField.__post_init__ = _cached_post_init  # type: ignore[method-assign]


_install_fastapi_test_caches()


def _admin_dsn(dsn: str) -> str:
    """把业务库 DSN 换成同实例的 postgres 维护库，用于建库/删库。"""
    parts = urlsplit(dsn)
    return urlunsplit((parts.scheme, parts.netloc, "/postgres", "", ""))


_TRUNCATE_NON_EMPTY_TABLES_SQL = """
DO $$
DECLARE
    r record;
    has_row boolean;
    dirty_tables text[] := ARRAY[]::text[];
BEGIN
    FOR r IN SELECT tablename FROM pg_tables WHERE schemaname = 'public' LOOP
        EXECUTE format('SELECT EXISTS (SELECT 1 FROM public.%I LIMIT 1)', r.tablename) INTO has_row;
        IF has_row THEN
            dirty_tables := array_append(dirty_tables, format('public.%I', r.tablename));
        END IF;
    END LOOP;
    IF array_length(dirty_tables, 1) IS NOT NULL THEN
        EXECUTE 'TRUNCATE TABLE ' || array_to_string(dirty_tables, ', ') || ' RESTART IDENTITY CASCADE';
    END IF;
    FOR r IN SELECT sequencename FROM pg_sequences WHERE schemaname = 'public' AND last_value IS NOT NULL LOOP
        EXECUTE format('ALTER SEQUENCE public.%I RESTART', r.sequencename);
    END LOOP;
END $$;
"""


def _terminate_db_backends(admin_dsn: str, dbname: str, *, wait: bool = False) -> None:
    try:
        with PostgresWireConnection(admin_dsn) as conn:
            conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = ? AND pid <> pg_backend_pid()",
                (dbname,),
            )
            if not wait:
                return
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                rows = conn.execute(
                    "SELECT count(*) AS n FROM pg_stat_activity "
                    "WHERE datname = ? AND pid <> pg_backend_pid()",
                    (dbname,),
                )
                if int(rows[0]["n"]) == 0:
                    return
                time.sleep(0.01)
    except Exception:  # noqa: BLE001 - 清理残留连接失败不应掩盖用例结果
        pass


def _snapshot_pg_schema(conn: PostgresWireConnection) -> tuple[frozenset[str], frozenset[str], int]:
    tables = frozenset(
        str(r["tablename"])
        for r in conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
    )
    indexes = frozenset(
        str(r["indexname"])
        for r in conn.execute("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'")
    )
    col_count = int(
        conn.execute(
            "SELECT count(*) AS n FROM information_schema.columns WHERE table_schema = 'public'"
        )[0]["n"]
    )
    return tables, indexes, col_count


def _init_worker_db(admin_dsn: str, worker_dsn: str, dbname: str) -> tuple[frozenset[str], frozenset[str], int]:
    with PostgresWireConnection(admin_dsn) as conn:
        conn.execute(f'CREATE DATABASE "{dbname}"')
        # 测试库无需磁盘 WAL 同步落盘，显著降低建表与写入耗时。
        conn.execute(f'ALTER DATABASE "{dbname}" SET synchronous_commit = off')
    with PostgresWireConnection(worker_dsn) as conn:
        conn.executescript(CORE_SCHEMA_DDL)
        return _snapshot_pg_schema(conn)


def _reset_or_recreate_worker_db(state: dict[str, Any]) -> None:
    """复用 worker 预建表测试库：仅清多余表/索引与非空表数据，避免 285 次重复 1s 建表。"""
    admin_dsn: str = state["admin"]
    worker_dsn: str = state["dsn"]
    dbname: str = state["dbname"]
    base_tables: frozenset[str] = state["base_tables"]
    base_indexes: frozenset[str] = state["base_indexes"]
    base_col_count: int = state["base_col_count"]

    _terminate_db_backends(admin_dsn, dbname, wait=True)
    try:
        with PostgresWireConnection(worker_dsn) as conn:
            # 1. 删除非 public 用户 schema 与测试自建的额外表（如历史遗留表测试）
            extra_schemas = [
                str(r["nspname"])
                for r in conn.execute(
                    "SELECT nspname FROM pg_namespace "
                    "WHERE nspname NOT LIKE 'pg_%' AND nspname NOT IN ('information_schema', 'public')"
                )
            ]
            for schema in extra_schemas:
                conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')

            cur_tables, cur_indexes, cur_col_count = _snapshot_pg_schema(conn)
            for tbl in cur_tables - base_tables:
                conn.execute(f'DROP TABLE IF EXISTS public."{tbl}" CASCADE')
            for idx in cur_indexes - base_indexes:
                conn.execute(f'DROP INDEX IF EXISTS public."{idx}"')

            # 2. 仅 TRUNCATE 真正写入过数据的表（通常 0–5 张，耗时十几毫秒）
            conn.executescript(_TRUNCATE_NON_EMPTY_TABLES_SQL)

            # 3. 若上一用例删过基线表 / 索引 / 列，幂等补齐 DDL（通常跳过，0ms）
            if (
                not base_tables.issubset(cur_tables)
                or not base_indexes.issubset(cur_indexes)
                or cur_col_count < base_col_count
            ):
                conn.executescript(CORE_SCHEMA_DDL)
        return
    except Exception:  # noqa: BLE001 - 若上一用例显式 DROP 了库则完整重建
        pass
    with PostgresWireConnection(admin_dsn) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)')
    bt, bi, bc = _init_worker_db(admin_dsn, worker_dsn, dbname)
    state["base_tables"] = bt
    state["base_indexes"] = bi
    state["base_col_count"] = bc


@pytest.fixture(scope="session")
def _pg_worker_db_pool() -> Iterator[dict[str, Any]]:
    """每个 pytest/xdist worker 维护一个预建表复用测试库，进程退出时统一 DROP DATABASE WITH (FORCE)。"""
    pool: dict[str, Any] = {}
    yield pool
    for state in pool.values():
        if not state.get("available"):
            continue
        try:
            with PostgresWireConnection(state["admin"]) as conn:
                conn.execute(f'DROP DATABASE IF EXISTS "{state["dbname"]}" WITH (FORCE)')
        except Exception:  # noqa: BLE001 - 清理失败不应让已通过的测试变红
            pass


@pytest.fixture
def postgres_test_dsn(_pg_worker_db_pool: dict[str, Any]) -> Iterator[str]:
    """为每个 PG 集成用例提供隔离空数据测试库；同 worker 复用预建表库并按需清理非空表。

    可通过 WHARTTEST_TEST_DATABASE_URL 指向本地/CI 的 PostgreSQL 16 实例；
    默认使用仓库 docker-compose.yml 的本地口径。不会读取 DATABASE_URL，
    避免把测试库建到生产实例上。
    """
    base = os.environ.get("WHARTTEST_TEST_DATABASE_URL", "").strip() or DEFAULT_POSTGRES_DSN
    state = _pg_worker_db_pool.get(base)
    if state is None:
        admin = _admin_dsn(base)
        dbname = f"wharttest_test_{os.getpid()}_{uuid4().hex[:8]}"
        parts = urlsplit(base)
        worker_dsn = urlunsplit((parts.scheme, parts.netloc, f"/{dbname}", "", ""))
        try:
            bt, bi, bc = _init_worker_db(admin, worker_dsn, dbname)
        except Exception as exc:  # noqa: BLE001 - 环境缺失时 skip，不是测试失败
            state = {"available": False, "error": str(exc)}
            _pg_worker_db_pool[base] = state
        else:
            state = {
                "available": True,
                "admin": admin,
                "dbname": dbname,
                "dsn": worker_dsn,
                "base_tables": bt,
                "base_indexes": bi,
                "base_col_count": bc,
                "dirty": False,
            }
            _pg_worker_db_pool[base] = state

    if not state["available"]:
        pytest.skip(
            "本机 PostgreSQL 16 不可用，跳过真实落盘集成测试（需要 "
            f"docker start wharttest3-postgres 或设置 WHARTTEST_TEST_DATABASE_URL）：{state['error']}"
        )

    if state["dirty"]:
        _reset_or_recreate_worker_db(state)
    state["dirty"] = True

    yield state["dsn"]

    # 注意：测试自己的夹具（如 _assert_no_open_sessions）已在 yield 返回前执行完毕；
    # 此处再兜底清理未显式关闭的连接池，保证下一用例重置时无锁等待。
    _terminate_db_backends(state["admin"], state["dbname"], wait=False)


@pytest.fixture(autouse=True)
def _configure_test_seed_mode(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep production persistence & E2E tests in Clean-Slate Production Mode,
    while injecting domain fixture seeds into CoreServicesContainer for unit tests
    that target specific fixture IDs (e.g. AP-2026-0142, sess-001, u-tester).
    """
    module_name = request.node.module.__name__ if request.node.module else ""
    if "test_production_persistence" in module_name or "test_e2e_playwright_ui" in module_name:
        return

    original_create = CoreServicesContainer.create.__func__  # type: ignore[attr-defined]

    @classmethod  # type: ignore[misc]
    def _seeded_create(cls: type[CoreServicesContainer]) -> CoreServicesContainer:
        container = original_create(cls)
        apply_demo_seeds(container)
        return container

    monkeypatch.setattr(CoreServicesContainer, "create", _seeded_create)
