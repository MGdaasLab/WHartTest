from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_server import create_app
from wharttest_services import persistence as persistence_module
from wharttest_services.persistence import (
    DEFAULT_POSTGRES_DSN,
    DatabasePersistenceManager,
    redact_dsn,
    resolve_database_url,
)
from wharttest_services.pg_driver import PostgresWireConnection


def _clear_persistence_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("WHARTTEST_MEMORY_ONLY", raising=False)


def test_default_target_is_local_postgresql(monkeypatch: pytest.MonkeyPatch) -> None:
    """没有任何环境变量时，默认连 PostgreSQL 16，而不是内存。"""
    _clear_persistence_env(monkeypatch)
    assert resolve_database_url() == DEFAULT_POSTGRES_DSN
    assert DEFAULT_POSTGRES_DSN.startswith("postgresql://")


def test_target_resolution_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_persistence_env(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@db:5432/wharttest")
    assert resolve_database_url() == "postgresql://u:p@db:5432/wharttest"

    # 显式内存开关优先于 DATABASE_URL（测试保护）。
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    assert resolve_database_url() == ":memory:"

    # 显式参数优先级最高（PG 集成用例依赖它绕开测试内存模式）。
    assert resolve_database_url("postgresql://u:p@db:5432/other") == "postgresql://u:p@db:5432/other"
    assert resolve_database_url(":memory:") == ":memory:"


def test_redact_dsn_hides_password() -> None:
    assert (
        redact_dsn("postgresql://wharttest:s3cret@127.0.0.1:5432/wharttest")
        == "postgresql://wharttest:***@127.0.0.1:5432/wharttest"
    )


def test_unreachable_postgres_is_unavailable_not_memory() -> None:
    """连不上 PostgreSQL 时显式标记不可用，绝不静默降级成 memory。"""
    manager = DatabasePersistenceManager(
        database_url="postgresql://wharttest:s3cret@127.0.0.1:1/wharttest"
    )
    assert manager.enabled is False
    assert manager.backend == "postgresql-unavailable"
    assert manager.error
    assert "s3cret" not in manager.error
    assert manager.display_target == "postgresql://wharttest:***@127.0.0.1:1/wharttest"
    assert manager.inspect_counts() == {}


def test_non_postgres_target_is_rejected() -> None:
    """SQLite 文件路径不再是合法后端，必须显式报错。"""
    with pytest.raises(ValueError, match="PostgreSQL"):
        DatabasePersistenceManager(database_url="/tmp/wharttest.db")


@pytest.mark.asyncio
async def test_health_reports_unavailable_postgres() -> None:
    app = create_app(database_url="postgresql://wharttest:s3cret@127.0.0.1:1/wharttest")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/health")
        assert response.status_code == 503
        health = response.json()
    assert health["status"] == "degraded"
    assert health["databaseBackend"] == "postgresql-unavailable"
    assert health["persistenceEnabled"] is False
    assert "s3cret" not in (health["dbPath"] or "")
    assert "s3cret" not in (health["persistenceError"] or "")


@pytest.mark.asyncio
async def test_explicit_memory_mode_does_not_persist() -> None:
    """显式内存模式（database_url=':memory:'）不落盘：重建 runtime 后写入消失。"""
    project_key = "mem-temp-t350"
    app1 = create_app(database_url=":memory:")
    async with AsyncClient(transport=ASGITransport(app=app1), base_url="http://test") as client1:
        health = (await client1.get("/api/health")).json()
        assert health["databaseBackend"] == "memory"
        assert health["persistenceEnabled"] is False
        created = await client1.post(
            "/api/v1/projects",
            json={"name": "内存态临时项目", "key": project_key, "lead": "段先生"},
        )
        assert created.status_code == 200, created.text
        ids = [p["id"] for p in (await client1.get("/api/v1/projects")).json()["items"]]
        assert project_key in ids

    app2 = create_app(database_url=":memory:")
    async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as client2:
        ids = [p["id"] for p in (await client2.get("/api/v1/projects")).json()["items"]]
        assert project_key not in ids


@pytest.mark.asyncio
async def test_memory_only_env_switch_does_not_touch_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        health = (await client.get("/api/health")).json()
    assert health["databaseBackend"] == "memory"
    assert health["persistenceEnabled"] is False
    assert health["dbPath"] is None


@pytest.mark.asyncio
async def test_default_postgres_target_persists_project_model_and_session(
    postgres_test_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """默认口径实证：不传任何参数、不设 DATABASE_URL，只把默认 DSN 指向测试库，
    项目 / 模型配置 / 会话在重建 runtime 后仍然存在。"""
    _clear_persistence_env(monkeypatch)
    monkeypatch.setattr(persistence_module, "DEFAULT_POSTGRES_DSN", postgres_test_dsn)

    project_key = "def-persist-t350"
    model_id = "t350-default-model"
    title = "T350 默认口径会话"

    app1 = create_app()
    async with AsyncClient(transport=ASGITransport(app=app1), base_url="http://test") as client1:
        health = (await client1.get("/api/health")).json()
        assert health["databaseBackend"] == "postgresql"
        assert health["persistenceEnabled"] is True
        assert health["dbPath"] == redact_dsn(postgres_test_dsn)

        assert (
            await client1.post(
                "/api/v1/projects",
                json={"name": "默认口径持久化项目", "key": project_key, "lead": "段先生"},
            )
        ).status_code == 200
        assert (
            await client1.post(
                "/api/v1/ai/models",
                json={
                    "id": model_id,
                    "name": "默认口径模型",
                    "provider": "DeepSeek",
                    "modelId": "deepseek-chat",
                    "baseUrl": "https://api.deepseek.com/v1",
                },
            )
        ).status_code == 200
        assert (
            await client1.post("/api/v1/chat/sessions", json={"title": title})
        ).status_code == 200

    app2 = create_app()
    async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as client2:
        ids = [p["id"] for p in (await client2.get("/api/v1/projects")).json()["items"]]
        assert project_key in ids
        model_ids = [m["id"] for m in (await client2.get("/api/v1/ai/models")).json()["items"]]
        assert model_id in model_ids
        titles = [s["title"] for s in (await client2.get("/api/v1/chat/sessions")).json()["items"]]
        assert title in titles


def test_pytest_blocks_connections_to_local_dev_postgres() -> None:
    """pytest 进程严禁直连本地默认/非测试 PostgreSQL 库（含 localhost 别名）。"""
    for dsn in (
        DEFAULT_POSTGRES_DSN,
        "postgresql://wharttest:wharttest@localhost:5432/wharttest",
    ):
        with pytest.raises(RuntimeError, match="non-test PostgreSQL"):
            PostgresWireConnection(dsn)
