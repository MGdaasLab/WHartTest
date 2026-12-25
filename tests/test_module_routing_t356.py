"""T356 回归：恢复「按模块分配模型」面板，模块只保留基座两个。

覆盖：
1. 模块注册表恰好是 llm_chat / chat_title_summary；
2. 历史快照里的业务域模块被丢弃，且不会回写（老库启动后仍然只有两个模块）；
3. PUT 未知模块 404；给 llm_chat 指定独立模型后生效模型/来源正确，重建 runtime 后保持。
"""

from __future__ import annotations

import json
import pickle
from datetime import UTC, datetime

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_server import create_app
from wharttest_services.ai_gateway import MODULE_ROUTING_KEYS, filter_module_routing_state
from wharttest_services.pg_driver import PostgresWireConnection

EXPECTED_MODULES = ("llm_chat", "chat_title_summary")
CHAT_MODEL_ID = "t356-chat-model"
CHAT_MODEL_NAME = "T356 对话模型"


def test_module_registry_has_exactly_two_base_modules() -> None:
    assert MODULE_ROUTING_KEYS == EXPECTED_MODULES


def test_filter_drops_legacy_business_modules() -> None:
    """旧快照（基座收敛前存过 8 个模块）加载后只剩注册表里的两个。"""
    legacy = {
        "llm_chat": {"selectedModel": "Claude-4-Sonnet", "lastCalled": "刚刚"},
        "chat_title_summary": {"selectedModel": None, "lastCalled": "暂无调用"},
        "requirement_review": {"selectedModel": "Claude-4-Sonnet"},
        "requirement_split": {"selectedModel": "Claude-4-Sonnet"},
        "testcase_generation": {"selectedModel": None},
        "testcase_execution": {"selectedModel": "Claude-4-Sonnet"},
        "knowledge_graph": {"selectedModel": None},
        "knowledge_graph_embedding": {"selectedModel": "BGE-M3"},
    }
    filtered = filter_module_routing_state(legacy)
    assert tuple(filtered) == EXPECTED_MODULES
    assert filtered["llm_chat"]["selectedModel"] == "Claude-4-Sonnet"
    assert filtered["llm_chat"]["lastCalled"] == "刚刚"
    assert filtered["chat_title_summary"]["selectedModel"] is None
    assert filter_module_routing_state(None) == filter_module_routing_state({})


@pytest.mark.asyncio
async def test_module_routing_api_roundtrip(postgres_test_dsn: str) -> None:
    """GET 恰好两个模块；PUT llm_chat 独立模型后生效模型正确；未知模块 404。"""
    app = create_app(database_url=postgres_test_dsn)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = await client.post(
            "/api/v1/ai/models",
            json={
                "id": CHAT_MODEL_ID,
                "name": CHAT_MODEL_NAME,
                "provider": "DeepSeek",
                "modelId": "deepseek-chat",
                "baseUrl": "https://api.deepseek.com/v1",
            },
        )
        assert created.status_code == 200, created.text

        routing = (await client.get("/api/v1/ai/module-routing")).json()
        assert [row["module"] for row in routing["items"]] == list(EXPECTED_MODULES)
        assert routing["total"] == 2
        assert routing["independentCount"] == 0

        unknown = await client.put(
            "/api/v1/ai/module-routing",
            json={"requirement_review": CHAT_MODEL_NAME},
        )
        assert unknown.status_code == 404

        updated = await client.put(
            "/api/v1/ai/module-routing",
            json={"llm_chat": CHAT_MODEL_NAME},
        )
        assert updated.status_code == 200, updated.text
        body = updated.json()
        assert body["total"] == 2
        rows = {row["module"]: row for row in body["items"]}
        assert set(rows) == set(EXPECTED_MODULES)
        assert rows["llm_chat"]["selectedModel"] == CHAT_MODEL_NAME
        assert rows["llm_chat"]["effectiveModel"] == CHAT_MODEL_NAME
        assert rows["llm_chat"]["source"] == "独立配置"
        assert rows["chat_title_summary"]["source"] == "继承默认"
        assert rows["chat_title_summary"]["effectiveModel"] == CHAT_MODEL_NAME


@pytest.mark.asyncio
async def test_module_routing_survives_runtime_rebuild(postgres_test_dsn: str) -> None:
    """llm_chat 的独立配置写进 PG 快照，重建 runtime 后仍然生效（且仍只有两个模块）。"""
    app1 = create_app(database_url=postgres_test_dsn)
    async with AsyncClient(transport=ASGITransport(app=app1), base_url="http://test") as client1:
        created = await client1.post(
            "/api/v1/ai/models",
            json={
                "id": CHAT_MODEL_ID,
                "name": CHAT_MODEL_NAME,
                "provider": "DeepSeek",
                "modelId": "deepseek-chat",
                "baseUrl": "https://api.deepseek.com/v1",
            },
        )
        assert created.status_code == 200, created.text
        saved = await client1.put(
            "/api/v1/ai/module-routing",
            json={"llm_chat": CHAT_MODEL_NAME},
        )
        assert saved.status_code == 200, saved.text

    app2 = create_app(database_url=postgres_test_dsn)
    async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as client2:
        body = (await client2.get("/api/v1/ai/module-routing")).json()
        assert [row["module"] for row in body["items"]] == list(EXPECTED_MODULES)
        rows = {row["module"]: row for row in body["items"]}
        assert rows["llm_chat"]["selectedModel"] == CHAT_MODEL_NAME
        assert rows["llm_chat"]["effectiveModel"] == CHAT_MODEL_NAME
        assert rows["llm_chat"]["source"] == "独立配置"
        assert rows["chat_title_summary"]["source"] == "继承默认"


@pytest.mark.asyncio
async def test_legacy_snapshot_is_filtered_on_load_and_not_written_back(postgres_test_dsn: str) -> None:
    """老库快照含业务域模块：加载后模块仍只有两个，未知模块不回写。"""
    now = datetime.now(UTC).isoformat()
    legacy_routing = {
        "llm_chat": {"selectedModel": CHAT_MODEL_NAME},
        "chat_title_summary": {"selectedModel": None},
        "requirement_review": {"selectedModel": "Legacy-Only-Model"},
        "testcase_execution": {"selectedModel": "Legacy-Only-Model"},
        "knowledge_graph_embedding": {"selectedModel": "Legacy-Embedding"},
    }

    # 先建库建表，再写入一份"历史版本"的 ai_gateway 快照（含已下线模块）。
    create_app(database_url=postgres_test_dsn)
    with PostgresWireConnection(postgres_test_dsn) as conn:
        conn.execute(
            """
            INSERT INTO core_domain_snapshots
                (namespace, tenant_id, version, state_blob, state_summary_json, updated_at)
            VALUES (?, ?, 1, ?, ?, ?)
            ON CONFLICT(namespace) DO UPDATE SET
                version = core_domain_snapshots.version + 1,
                state_blob = excluded.state_blob,
                updated_at = excluded.updated_at
            """,
            (
                "ai_gateway",
                "t-1",
                pickle.dumps({"_module_routing": legacy_routing}),
                json.dumps({"keys": ["_module_routing"]}),
                now,
            ),
        )

    app = create_app(database_url=postgres_test_dsn)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        routing = (await client.get("/api/v1/ai/module-routing")).json()
        assert [row["module"] for row in routing["items"]] == list(EXPECTED_MODULES)
        assert routing["total"] == 2
        rows = {row["module"]: row for row in routing["items"]}
        # 已知模块的独立配置保留，未知模块被丢弃
        assert rows["llm_chat"]["selectedModel"] == CHAT_MODEL_NAME
        assert all(
            "requirement_review" not in row["module"] and "testcase_execution" not in row["module"]
            for row in routing["items"]
        )

        # 触发一次写操作让中间件落盘，确认未知模块没有被回写进快照。
        created = await client.post(
            "/api/v1/ai/models",
            json={
                "id": CHAT_MODEL_ID,
                "name": CHAT_MODEL_NAME,
                "provider": "DeepSeek",
                "modelId": "deepseek-chat",
                "baseUrl": "https://api.deepseek.com/v1",
            },
        )
        assert created.status_code == 200, created.text

    with PostgresWireConnection(postgres_test_dsn) as conn:
        row = conn.execute(
            "SELECT state_blob FROM core_domain_snapshots WHERE namespace = ?",
            ("ai_gateway",),
        )[0]
        blob = row["state_blob"]
        state = pickle.loads(blob if isinstance(blob, bytes) else bytes(blob))

    saved_routing = state["_module_routing"]
    assert tuple(saved_routing) == EXPECTED_MODULES
    assert saved_routing["llm_chat"]["selectedModel"] == CHAT_MODEL_NAME
