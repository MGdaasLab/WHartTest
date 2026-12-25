"""WHTEST-1290 / 1291 / 1292 / 1293 回归：模型唯一性改造（!506 / WHTEST-1242）的合并守护跟进。

- WHTEST-1290：旧写接口 POST /api/v1/ai/models 不带 providerId、名称命中已有模型时，绝不能把那条
  记录改挂到按 vendor + baseUrl 解析出的另一个服务商（原服务商的记录原样保留）。
- WHTEST-1291：带 providerId、不带记录 id 的创建请求，同服务商下名称 slug 撞已有记录但上游模型 ID
  不同时，另起一条新记录，绝不把已有模型的参数静默覆盖掉。
- WHTEST-1292：「服务商 × 上游模型 ID」的唯一性有数据库级兜底——启动期 DDL 先清洗存量重复行，再建
  部分唯一索引（只约束非空上游 ID）；内存存储与服务层捕获唯一冲突转 409 model_upstream_conflict。
- WHTEST-1293：存量按名称存的模块路由在投影刷新时固化为记录 ID（不再随池序漂移到别的服务商的
  同名模型），同名并存的绑定在路由接口带 ambiguous 标记，提示管理员重新选择。
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient
from wharttest_contracts import ServiceError
from wharttest_server import create_app
from wharttest_services.model_pool import (
    CoreModelPoolService,
    MemoryPoolStore,
    PoolUniqueConflict,
)
from wharttest_services.persistence import CORE_SCHEMA_DDL
from wharttest_services.pg_driver import PostgresWireConnection
from wharttest_services.project_config.secretbox import MasterKey, SecretBox


def _memory_client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_REQUIRE_AUTH", "0")
    app = create_app()
    return TestClient(app)


def _create_provider(client: TestClient, name: str, api_key: str, model_ids: list[str] | None = None) -> str:
    body: dict[str, Any] = {
        "name": name,
        "providerKey": "custom",
        "protocol": "openai-completions",
        "baseUrl": "https://aigw.example/v1",
        "apiKey": api_key,
        "enabled": True,
    }
    if model_ids:
        body["modelIds"] = model_ids
    created = client.post("/api/v1/ai/providers", json=body)
    assert created.status_code == 201, created.text
    return str(created.json()["provider"]["id"])


def _pool_rows(client: TestClient) -> list[dict[str, Any]]:
    return client.get("/api/v1/ai/models").json()["items"]


# ---------------------------------------------------------------------------
# WHTEST-1290：隐式服务商路径（不带 providerId）不得改挂别的服务商的同名模型
# ---------------------------------------------------------------------------


def test_legacy_write_without_provider_never_moves_another_providers_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, rt = _memory_app_runtime(monkeypatch)
    with TestClient(app) as client:
        a = _create_provider(client, "A", "sk-a-secret-00000001", [])
        first = client.post(
            "/api/v1/ai/models",
            json={"name": "Shared Name", "modelId": "shared-upstream", "modelType": "chat", "providerId": a},
        )
        assert first.status_code == 200, first.text
        original_id = first.json()["id"]

        # 旧写接口：不带 providerId，同名但 Base URL 指向另一个网关（会解析 / 新建另一个服务商）。
        moved = client.post(
            "/api/v1/ai/models",
            json={
                "name": "Shared Name",
                "modelId": "legacy-upstream",
                "modelType": "chat",
                "baseUrl": "https://other-gw.example/v1",
                "apiKey": "sk-other-secret-00000009",
            },
        )
        assert moved.status_code == 200, moved.text

        rows = {item["id"]: item for item in _pool_rows(client)}
        # 原记录原样留在服务商 A：providerId 与上游模型 ID 都没被改写。
        assert rows[original_id]["providerId"] == a
        assert rows[original_id]["modelId"] == "shared-upstream"
        assert rows[original_id]["providerName"] == "A"
        # 新请求落成另一条记录（另一个服务商），不是把原记录搬过去。
        new_id = moved.json()["id"]
        assert new_id != original_id
        assert rows[new_id]["providerId"] != a
        assert rows[new_id]["modelId"] == "legacy-upstream"
        assert rows[new_id]["baseUrl"] == "https://other-gw.example/v1"
        # 运行期投影：A 的记录还带 A 的密钥，新记录带新密钥（凭据不串）。
        records = rt.core.ai_gateway._models
        assert records[original_id]["apiKey"] == "sk-a-secret-00000001"
        assert records[new_id]["apiKey"] == "sk-other-secret-00000009"


def _memory_app_runtime(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_REQUIRE_AUTH", "0")
    app = create_app()
    return app, app.state.runtime


# ---------------------------------------------------------------------------
# WHTEST-1291：同服务商下同名、不同上游模型 ID → 新建，不静默覆盖
# ---------------------------------------------------------------------------


def test_same_provider_same_name_new_upstream_creates_a_new_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _rt = _memory_app_runtime(monkeypatch)
    with TestClient(app) as client:
        a = _create_provider(client, "A", "sk-a-secret-00000001", [])
        first = client.post(
            "/api/v1/ai/models",
            json={"name": "GPT 4o", "modelId": "shared-upstream", "modelType": "chat", "providerId": a},
        )
        assert first.status_code == 200, first.text
        original_id = first.json()["id"]

        # 名称 slug 归一后同串（gpt-4o）、上游模型 ID 不同：必须新建一条，原记录参数不动。
        second = client.post(
            "/api/v1/ai/models",
            json={"name": "GPT 4o", "modelId": "another-upstream", "modelType": "chat", "providerId": a},
        )
        assert second.status_code == 200, second.text

        rows = {item["id"]: item for item in _pool_rows(client)}
        assert len(rows) == 2
        assert rows[original_id]["modelId"] == "shared-upstream"
        new_id = second.json()["id"]
        assert new_id != original_id
        assert rows[new_id]["providerId"] == a
        assert rows[new_id]["modelId"] == "another-upstream"

        # 同服务商下重复提交同一个上游模型 ID（真正的重复）明确 409，与 !506 契约一致：
        # 「服务商 × 模型 ID」重复就是冲突，绝不静默改写已有记录。
        again = client.post(
            "/api/v1/ai/models",
            json={"name": "GPT 4o", "modelId": "another-upstream", "modelType": "chat", "providerId": a},
        )
        assert again.status_code == 409, again.text
        assert again.json()["code"] == "model_upstream_conflict"
        assert len(_pool_rows(client)) == 2


# ---------------------------------------------------------------------------
# WHTEST-1292：「服务商 × 上游模型 ID」唯一性的跨进程兜底
# ---------------------------------------------------------------------------


def _pool_with_master() -> CoreModelPoolService:
    pool = CoreModelPoolService(store=MemoryPoolStore())
    pool.secret_box.bind(lambda: MasterKey(b"0" * 32, "deadbeef", "memory"))
    return pool


def test_memory_store_rejects_duplicate_upstream_within_a_provider() -> None:
    """内存路径与 PG 部分唯一索引同一语义：并发兜底层把同服务商重复上游 ID 拦成唯一冲突。"""
    pool = _pool_with_master()
    pid = pool.create_provider({"name": "P", "base_url": "https://p.example/v1"})["id"]
    pool.create_model({"provider_id": pid, "name": "first", "model_id": "m-1"}, model_id="amdl-1")
    row = pool.find_model_row("amdl-1")
    assert row is not None
    duplicate = {**row, "id": "amdl-2", "name": "second", "sort_order": 99}
    with pytest.raises(PoolUniqueConflict) as excinfo:
        pool._store.insert_model(duplicate)
    assert excinfo.value.constraint == "upstream"

    # 服务层把它转成 409 model_upstream_conflict（绕过服务层预检也能被存储层兜住）。
    monkeypatched = CoreModelPoolService(store=pool._store)
    monkeypatched.secret_box.bind(lambda: MasterKey(b"0" * 32, "deadbeef", "memory"))
    monkeypatched._store = pool._store
    with pytest.raises(ServiceError) as excinfo:
        monkeypatched.create_model({"provider_id": pid, "name": "third", "model_id": "M-1"})
    assert excinfo.value.code == "model_upstream_conflict"
    assert excinfo.value.http_status == 409

    # 空上游 ID 的行不参与唯一性（与服务层 _reject_upstream_conflict 同口径）。
    empty = {**row, "id": "amdl-3", "name": "blank", "model_id": ""}
    inserted = pool._store.insert_model(empty)
    assert str(inserted["id"]) == "amdl-3"


def test_pg_unique_violation_translates_to_upstream_conflict() -> None:
    """PG 路径：唯一索引冲突（SQLSTATE 23505）按新索引名映射成「上游 ID 冲突」，409 文案静态。"""
    from wharttest_services.model_pool.store import translate_pg_error

    raw = RuntimeError(
        'PostgreSQL query error: ERROR | ERROR | 23505 | duplicate key value violates unique constraint '
        '"uq_ai_models_provider_upstream" | Key (provider_id, lower(model_id))=(aprov-dup, glm-5.3) already '
        "exists. | public | core_ai_models | uq_ai_models_provider_upstream | nbtinsert.c | 666 | _bt_check_unique"
    )
    translated = translate_pg_error(raw, entity="model")
    assert isinstance(translated, PoolUniqueConflict)
    assert translated.constraint == "upstream"


def test_schema_ddl_is_idempotent_with_upstream_cleanup_and_unique_index(
    postgres_test_dsn: str,
) -> None:
    """存量库里的同服务商重复上游 ID 行先被清洗（留最早一条），再建部分唯一索引；DDL 可重复执行。"""
    with PostgresWireConnection(postgres_test_dsn, timeout=5.0) as conn:
        conn.executescript(CORE_SCHEMA_DDL)
        # 造一份「升级前的脏库」：先撤掉新索引再播入同服务商重复的上游 ID（真实存量长这样）。
        conn.execute("DROP INDEX IF EXISTS uq_ai_models_provider_upstream")
        conn.execute(
            "INSERT INTO core_ai_providers (id, name, provider_key, protocol, base_url, created_at, updated_at) "
            "VALUES ('aprov-dup', '重复服务商', 'custom', 'openai-completions', 'https://dup.example/v1', "
            "'2026-01-01T00:00:00+08:00', '2026-01-01T00:00:00+08:00')"
        )
        for mid, name, sort_order in (("amdl-keep", "glm-5.3", 1), ("amdl-dupe", "glm-5.3 复制", 5)):
            conn.execute(
                "INSERT INTO core_ai_models (id, provider_id, name, model_id, sort_order, created_at, updated_at) "
                "VALUES (?, 'aprov-dup', ?, 'glm-5.3', ?, "
                "'2026-01-01T00:00:00+08:00', '2026-01-01T00:00:00+08:00')",
                (mid, name, sort_order),
            )
        # 空上游 ID 的两行同名不参与唯一性，都保留。
        for mid in ("amdl-blank-1", "amdl-blank-2"):
            conn.execute(
                "INSERT INTO core_ai_models (id, provider_id, name, model_id, sort_order, created_at, updated_at) "
                "VALUES (?, 'aprov-dup', ?, '', ?, "
                "'2026-01-01T00:00:00+08:00', '2026-01-01T00:00:00+08:00')",
                (mid, mid, 9),
            )

    # 升级后的第一次启动与之后的每一次启动都执行同一份 DDL：必须幂等。
    for _ in range(2):
        with PostgresWireConnection(postgres_test_dsn, timeout=5.0) as conn:
            conn.executescript(CORE_SCHEMA_DDL)

    with PostgresWireConnection(postgres_test_dsn, timeout=5.0) as conn:
        rows = conn.execute("SELECT id FROM core_ai_models ORDER BY id", [])
        indexes = conn.execute(
            "SELECT indexname FROM pg_indexes WHERE tablename = 'core_ai_models' "
            "AND indexname = 'uq_ai_models_provider_upstream'",
            [],
        )
    assert [str(row["id"]) for row in rows] == ["amdl-blank-1", "amdl-blank-2", "amdl-keep"]
    assert indexes, "部分唯一索引 uq_ai_models_provider_upstream 应已建好"

    # 兜底生效：绕过服务层预检直接插重复行，唯一索引拒之门外并转 409。
    box = SecretBox()
    box.bind(lambda: MasterKey(b"1" * 32, "deadbeef", "memory"))
    pool = CoreModelPoolService(store=__import__("wharttest_services.model_pool.store", fromlist=["PgPoolStore"]).PgPoolStore(postgres_test_dsn), secret_box=box)
    with pytest.raises(ServiceError) as excinfo:
        pool.create_model({"provider_id": "aprov-dup", "name": "绕过预检", "model_id": "GLM-5.3"})
    assert excinfo.value.code == "model_upstream_conflict"


# ---------------------------------------------------------------------------
# WHTEST-1293：存量名称路由固化 + 同名并存标记
# ---------------------------------------------------------------------------


def test_name_routing_pins_to_a_record_and_flags_ambiguity(monkeypatch: pytest.MonkeyPatch) -> None:
    app, rt = _memory_app_runtime(monkeypatch)
    gateway = rt.core.ai_gateway
    with TestClient(app) as client:
        a = _create_provider(client, "A", "sk-a-secret-00000001", ["glm-x", "solo-model"])
        b = _create_provider(client, "B", "sk-b-secret-00000002", [])
        index = {item["modelId"]: item["id"] for item in _pool_rows(client)}
        id_a_glm, id_solo = str(index["glm-x"]), str(index["solo-model"])

        def _row() -> dict[str, Any]:
            rows = client.get("/api/v1/ai/module-routing").json()["items"]
            return next(item for item in rows if item["module"] == "llm_chat")

        # 旧数据口径：路由按模型名存。此时池里 glm-x 只有一条（A 下），唯一可解析。
        assert client.put("/api/v1/ai/module-routing", json={"llm_chat": "glm-x"}).status_code == 200
        assert _row()["selectedModel"] == "glm-x"
        assert _row()["ambiguous"] is False

        # 触发一次池写入（投影刷新）：名称仍唯一的老路由保持按名称存（既有口径不变），不带歧义标记。
        toggled = client.put(
            f"/api/v1/ai/models/{id_solo}", json={"providerId": a, "enabled": False}
        )
        assert toggled.status_code == 200, toggled.text
        assert _row()["selectedModel"] == "glm-x"
        assert _row()["ambiguous"] is False

        # 另一家服务商随后加一个同名模型（池写入触发固化）：路由被固化为 A 的那条记录（配置时的原绑定，
        # 池序最前的可用同名模型），解析绝不漂移到 B 的同名模型。
        batch = client.post(f"/api/v1/ai/providers/{b}/models/batch", json={"modelIds": ["glm-x"]})
        assert batch.status_code == 201, batch.text
        assert batch.json()["skipped"] == []
        assert _row()["selectedModel"] == id_a_glm
        hit = gateway.resolve_module_model("llm_chat")
        assert (hit["id"], hit["providerId"], hit["apiKey"]) == (id_a_glm, a, "sk-a-secret-00000001")
        # 同名并存：接口带 ambiguous 标记，提示管理员重新选择确认归属。
        assert _row()["ambiguous"] is True
        assert _row()["effectiveModel"] == "glm-x"

        # 升级时就已歧义的存量路由（同名多条时仍按名称存）：固化到当前解析的那条（池序最前 = 原绑定），
        # 之后继续稳定，不静默换服务商。
        gateway._module_routing["llm_chat"]["selectedModel"] = "glm-x"
        reloaded = client.put(
            f"/api/v1/ai/models/{id_solo}", json={"providerId": a, "enabled": True}
        )
        assert reloaded.status_code == 200, reloaded.text
        assert _row()["selectedModel"] == id_a_glm
        assert gateway.resolve_module_model("llm_chat")["id"] == id_a_glm
