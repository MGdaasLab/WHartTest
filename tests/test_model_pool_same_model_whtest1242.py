"""WHTEST-1242 回归：新建服务商时允许添加列表里已存在的模型。

根因：模型池把「模型名称」当成模型的唯一身份（create_model 的名称查重 + 存量库的 PG 唯一索引
uq_ai_models_name），而批量添加直接拿上游模型 ID 当名称——同一个模型 ID 挂到第二个服务商下时被
当成重名，整批落进 skipped，前端只报「已添加 0 个模型，跳过 5 个」。

口径：模型的唯一性按「服务商 × 模型 ID」判。

1. 同名 / 同模型 ID 的模型可以挂在不同服务商下并存（各用各的协议 / 地址 / 密钥）；名称只是展示名。
2. 只有同一服务商下重复的模型 ID 才算重复：批量添加跳过并带原因回给调用方，单条写入 409 明确提示，
   都不静默吞掉；非冲突类的 ServiceError 不被批量结果吞掉。
3. 同名模型并存后，按记录 ID 取模型 / 服务商 / 凭据的地方（对话解析、模块路由、项目默认模型）必须是
   那一条记录，绝不落到别的服务商下的同名模型上；只点名服务商、没点名记录的写入不改挂别的服务商的记录；
   模块路由的回显（effectiveModel）一律是模型名，不露出记录 ID。
4. 表上的「服务商 × 模型 ID」部分唯一索引（WHTEST-1292）只做跨进程兜底：存量库先由启动期 DDL 清洗
   重复行再建索引；判重的主要关口在服务层。启动期 DDL 幂等删除早期的名称唯一索引 uq_ai_models_name，
   已有环境升级后同名的跨服务商模型直接能落库。
"""

from __future__ import annotations

import os
from typing import Any

import pytest
from fastapi.testclient import TestClient
from wharttest_contracts import ServiceError
from wharttest_server import create_app
from wharttest_services.model_pool import (
    CoreModelPoolService,
    MemoryPoolStore,
    PgPoolStore,
)
from wharttest_services.persistence import CORE_SCHEMA_DDL
from wharttest_services.pg_driver import PostgresWireConnection
from wharttest_services.project_config.secretbox import MasterKey, SecretBox

BASE_URL = "https://aigw.example/v1"


def _memory_app(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_REQUIRE_AUTH", "0")
    app = create_app()
    return app, app.state.runtime


def _provider(name: str, api_key: str, **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": name,
        "providerKey": "custom",
        "protocol": "openai-completions",
        # 单子里的两个服务商指向同一个网关地址、各用各的密钥。
        "baseUrl": BASE_URL,
        "apiKey": api_key,
        "enabled": True,
    }
    body.update(overrides)
    return body


def _create_provider(client: TestClient, name: str, api_key: str, model_ids: list[str]) -> str:
    created = client.post("/api/v1/ai/providers", json={**_provider(name, api_key), "modelIds": model_ids})
    assert created.status_code == 201, created.text
    return str(created.json()["provider"]["id"])


def _pool_index(client: TestClient) -> dict[tuple[str, str], dict[str, Any]]:
    """(服务商名, 上游模型 ID) → 模型读对象。"""
    items = client.get("/api/v1/ai/models").json()["items"]
    return {(str(item["providerName"]), str(item["modelId"])): item for item in items}


def test_new_provider_gets_every_selected_model_other_providers_already_have(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """单子场景：服务商 zw 下已有 glm-5.3 / glm-5.4，新建服务商 123 时远端拉到的 5 个模型全选。"""
    app, rt = _memory_app(monkeypatch)
    with TestClient(app) as client:
        _create_provider(client, "zw", "sk-zw-secret-00000001", ["glm-5.3", "glm-5.4"])

        selected = ["glm-5.3", "glm-5.3-flash", "glm-5.3-flashx", "glm-5.3-flashx-legal", "glm-5.4"]
        created = client.post(
            "/api/v1/ai/providers",
            json={**_provider("123", "sk-123-secret-00000002"), "modelIds": selected},
        )
        assert created.status_code == 201, created.text
        body = created.json()
        # 一个都不跳过：别的服务商下已有的模型 ID 是另一条模型，必须加得上。
        assert body["skipped"] == []
        assert [item["modelId"] for item in body["created"]] == selected
        assert body["provider"]["modelCount"] == len(selected)
        dumped = str(body)
        assert "sk-zw-secret-00000001" not in dumped
        assert "sk-123-secret-00000002" not in dumped

        counts = {item["name"]: item["modelCount"] for item in client.get("/api/v1/ai/providers").json()["items"]}
        assert counts == {"zw": 2, "123": 5}
        assert len(client.get("/api/v1/ai/models").json()["items"]) == 7

        # 两条 glm-5.3 是两条不同的记录（记录 ID 不同），各用各的服务商与凭据。
        runtime = rt.core.ai_gateway._models
        twins = {m["providerName"]: m for m in runtime.values() if m["modelId"] == "glm-5.3"}
        assert set(twins) == {"zw", "123"}
        assert twins["zw"]["id"] != twins["123"]["id"]
        assert (twins["zw"]["providerId"], twins["zw"]["apiKey"]) != (twins["123"]["providerId"], twins["123"]["apiKey"])
        assert twins["zw"]["apiKey"] == "sk-zw-secret-00000001"
        assert twins["123"]["apiKey"] == "sk-123-secret-00000002"


def test_same_provider_duplicates_are_skipped_with_a_reason_or_rejected_explicitly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """只有同一服务商下重复的模型 ID 才算重复：批量跳过带原因、单条 409 提示，都不静默吞掉。"""
    app, _rt = _memory_app(monkeypatch)
    with TestClient(app) as client:
        zw = _create_provider(client, "zw", "sk-zw-secret-00000001", ["glm-5.3", "glm-5.4"])

        again = client.post(
            f"/api/v1/ai/providers/{zw}/models/batch",
            json={"modelIds": ["glm-5.3", "GLM-5.4", "glm-5.3", "glm-5.5"]},
        )
        assert again.status_code == 201, again.text
        body = again.json()
        assert [item["modelId"] for item in body["created"]] == ["glm-5.5"]
        # 已有的两条（忽略大小写）与本次请求里重复勾选的那条都带原因回给调用方。
        assert body["skipped"] == [
            {"modelId": "glm-5.3", "reason": "model_upstream_conflict"},
            {"modelId": "GLM-5.4", "reason": "model_upstream_conflict"},
            {"modelId": "glm-5.3", "reason": "model_upstream_conflict"},
        ]
        assert len(client.get(f"/api/v1/ai/providers/{zw}").json()["models"]) == 3

        single = client.post(
            "/api/v1/ai/models",
            json={"name": "GLM 5.3 另一份", "modelId": "glm-5.3", "modelType": "chat", "providerId": zw},
        )
        assert single.status_code == 409, single.text
        assert single.json()["code"] == "model_upstream_conflict"
        assert single.json()["message"] == "同一服务商下已存在相同的模型 ID"

        # 不涉及模型 ID 的局部更新（启停 / 设默认）照常可用。
        glm_id = _pool_index(client)[("zw", "glm-5.3")]["id"]
        toggled = client.put(f"/api/v1/ai/models/{glm_id}", json={"providerId": zw, "enabled": False})
        assert toggled.status_code == 200, toggled.text
        assert toggled.json()["enabled"] is False


def test_update_rejects_a_duplicate_model_id_only_within_the_same_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _rt = _memory_app(monkeypatch)
    with TestClient(app) as client:
        zw = _create_provider(client, "zw", "sk-zw-secret-00000001", ["glm-5.3", "glm-5.4"])
        other = _create_provider(client, "other", "sk-other-secret-00000003", [])
        index = _pool_index(client)

        # 把 glm-5.4 改成同服务商下已有的 glm-5.3：409 明确提示。
        clash = client.put(
            f"/api/v1/ai/models/{index[('zw', 'glm-5.4')]['id']}",
            json={"providerId": zw, "modelId": "GLM-5.3"},
        )
        assert clash.status_code == 409, clash.text
        assert clash.json()["code"] == "model_upstream_conflict"
        assert ("zw", "glm-5.4") in _pool_index(client), "被拒的更新不落库"

        # 改挂到还没有这个模型 ID 的服务商下：允许（服务商 × 模型 ID 才是唯一键）。
        moved = client.put(
            f"/api/v1/ai/models/{index[('zw', 'glm-5.4')]['id']}",
            json={"providerId": other, "modelId": "glm-5.3"},
        )
        assert moved.status_code == 200, moved.text
        assert (moved.json()["providerId"], moved.json()["modelId"]) == (other, "glm-5.3")


def test_model_names_are_display_only_and_may_repeat() -> None:
    """名称不再参与唯一性：跨服务商、同服务商下不同模型 ID 的记录都可以同名（忽略大小写）。"""
    pool = CoreModelPoolService(store=MemoryPoolStore())
    pool.secret_box.bind(lambda: MasterKey(os.urandom(32), "deadbeef", "memory"))
    first = pool.create_provider({"name": "A", "base_url": "https://a.example/v1"})["id"]
    second = pool.create_provider({"name": "B", "base_url": "https://b.example/v1"})["id"]
    rows = [
        pool.create_model({"provider_id": first, "name": "GLM", "model_id": "glm-5.3"}),
        pool.create_model({"provider_id": second, "name": "glm", "model_id": "glm-5.3"}),
        pool.create_model({"provider_id": first, "name": "Glm", "model_id": "glm-5.4"}),
    ]
    assert len({str(row["id"]) for row in rows}) == 3
    assert [str(row["model_id"]) for row in rows] == ["glm-5.3", "glm-5.3", "glm-5.4"]
    with pytest.raises(ServiceError) as excinfo:
        pool.create_model({"provider_id": first, "name": "又一个名字", "model_id": "GLM-5.3"})
    assert excinfo.value.code == "model_upstream_conflict"


def _two_providers_with_the_same_model(client: TestClient) -> tuple[str, str, str, str, str]:
    """A：glm-5.3 + gpt-x（默认）；B：glm-5.3。返回 (A, B, id_a_glm, id_b_glm, id_gpt_x)。"""
    a = _create_provider(client, "A", "sk-a-secret-00000001", ["glm-5.3", "gpt-x"])
    b = _create_provider(client, "B", "sk-b-secret-00000002", ["glm-5.3"])
    index = _pool_index(client)
    made_default = client.put(
        f"/api/v1/ai/models/{index[('A', 'gpt-x')]['id']}", json={"providerId": a, "isDefault": True}
    )
    assert made_default.status_code == 200 and made_default.json()["isDefault"] is True
    return (
        a,
        b,
        str(index[("A", "glm-5.3")]["id"]),
        str(index[("B", "glm-5.3")]["id"]),
        str(index[("A", "gpt-x")]["id"]),
    )


def test_lookup_by_record_id_never_falls_through_to_another_providers_same_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """点名记录 ID 时服务商与凭据跟着记录走；那条停用就报它停用，绝不换成别家服务商的同名模型。"""
    app, rt = _memory_app(monkeypatch)
    gateway = rt.core.ai_gateway
    with TestClient(app) as client:
        _a, b, id_a, id_b, id_x = _two_providers_with_the_same_model(client)

        hit = gateway.resolve_chat_model(id_b)
        assert (hit["id"], hit["providerId"], hit["apiKey"]) == (id_b, b, "sk-b-secret-00000002")

        assert client.put(f"/api/v1/ai/models/{id_b}", json={"providerId": b, "enabled": False}).status_code == 200
        with pytest.raises(ServiceError) as excinfo:
            gateway.resolve_chat_model(id_b)
        assert excinfo.value.code == "model_disabled"

        # 只点名上游模型 ID / 名称（没点名记录）：同名并存时取池里顺序最前的那条可用模型，结果稳定。
        assert gateway.resolve_chat_model("glm-5.3")["id"] == id_a
        assert gateway.resolve_chat_model("GLM-5.3")["id"] == id_a

        # 列表里的默认标记同样按记录 ID 认：项目策略点名 B 那条已停用的记录时，不把 A 的同名模型标成默认。
        listing = gateway.list_models(project_policy={"models": {"mode": "all", "defaultModelId": id_b}})
        assert [item["id"] for item in listing["items"] if item["isDefault"]] == [id_x]


def test_module_routing_by_record_id_sticks_to_that_record(monkeypatch: pytest.MonkeyPatch) -> None:
    app, rt = _memory_app(monkeypatch)
    gateway = rt.core.ai_gateway
    with TestClient(app) as client:

        def _chat_row() -> dict[str, Any]:
            rows = client.get("/api/v1/ai/module-routing").json()["items"]
            return next(row for row in rows if row["module"] == "llm_chat")

        _a, b, id_a, id_b, id_x = _two_providers_with_the_same_model(client)

        assert client.put("/api/v1/ai/module-routing", json={"llm_chat": id_b}).status_code == 200
        row = _chat_row()
        assert row["selectedModel"] == id_b
        # 回显是模型名而不是记录 ID：按名称展示的消费方（快捷对话设置页等）不受同名模型并存的影响。
        assert row["effectiveModel"] == "glm-5.3"
        hit = gateway.resolve_module_model("llm_chat")
        assert (hit["id"], hit["providerId"], hit["apiKey"]) == (id_b, b, "sk-b-secret-00000002")

        # 这条路由点名的模型停用后回到默认模型（gpt-x），不换成 A 的 glm-5.3。
        assert client.put(f"/api/v1/ai/models/{id_b}", json={"providerId": b, "enabled": False}).status_code == 200
        assert gateway.resolve_module_model("llm_chat")["id"] == id_x

        # 旧数据按模型名存的路由照常可用，回显不变。
        assert client.put("/api/v1/ai/module-routing", json={"llm_chat": "glm-5.3"}).status_code == 200
        assert _chat_row()["effectiveModel"] == "glm-5.3"
        assert gateway.resolve_module_model("llm_chat")["id"] == id_a

        # 解析不到的路由值（模型已删除）原样回显，不编造名字；运行期回落到默认模型。
        assert client.put("/api/v1/ai/module-routing", json={"llm_chat": "amdl-gone"}).status_code == 200
        assert _chat_row()["effectiveModel"] == "amdl-gone"
        assert gateway.resolve_module_model("llm_chat")["id"] == id_x


def test_create_without_record_id_never_takes_over_another_providers_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """只点名服务商的写入是一次新建：按名称派生的记录 ID 撞上别家服务商的模型时另起一条，不改挂那条。"""
    app, _rt = _memory_app(monkeypatch)
    with TestClient(app) as client:
        a = _create_provider(client, "A", "sk-a-secret-00000001", [])
        b = _create_provider(client, "B", "sk-b-secret-00000002", [])
        first = client.post(
            "/api/v1/ai/models",
            json={"name": "Shared Name", "modelId": "shared-upstream", "modelType": "chat", "providerId": a},
        )
        assert first.status_code == 200, first.text
        assert first.json()["id"] == "shared-name"  # 旧写接口按名称派生记录 ID

        second = client.post(
            "/api/v1/ai/models",
            json={"name": "Shared Name", "modelId": "shared-upstream-2", "modelType": "chat", "providerId": b},
        )
        assert second.status_code == 200, second.text
        assert second.json()["id"] != "shared-name"
        assert second.json()["providerId"] == b

        rows = {
            (item["providerId"], item["modelId"]): item["id"]
            for item in client.get("/api/v1/ai/models").json()["items"]
        }
        assert rows == {(a, "shared-upstream"): "shared-name", (b, "shared-upstream-2"): second.json()["id"]}


def test_batch_add_only_turns_conflicts_into_skips(monkeypatch: pytest.MonkeyPatch) -> None:
    """批量结果不吞非冲突类错误：存储不可用等照常上抛，不让用户以为「只是跳过了」。"""
    pool = CoreModelPoolService(store=MemoryPoolStore())
    pool.secret_box.bind(lambda: MasterKey(os.urandom(32), "deadbeef", "memory"))
    pid = pool.create_provider({"name": "P", "base_url": "https://p.example/v1"})["id"]

    def _unavailable(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise ServiceError("model_pool_unavailable", "down", http_status=503)

    monkeypatch.setattr(CoreModelPoolService, "create_model", _unavailable)
    with pytest.raises(ServiceError) as excinfo:
        pool.add_models(pid, ["m1"])
    assert excinfo.value.code == "model_pool_unavailable"


# ---------------------------------------------------------------------------
# 启动期 DDL：名称唯一索引的幂等迁移
# ---------------------------------------------------------------------------


def _models_table_ddl() -> str:
    start = CORE_SCHEMA_DDL.index("CREATE TABLE IF NOT EXISTS core_ai_models (")
    return CORE_SCHEMA_DDL[start : CORE_SCHEMA_DDL.index(");", start) + 2]


def test_schema_ddl_drops_legacy_model_name_index_and_has_no_inline_unique() -> None:
    """模型名称不再是唯一键：建表语句里没有名称唯一约束，旧索引由每次启动都会执行的 DDL 幂等删除。"""
    assert "DROP INDEX IF EXISTS uq_ai_models_name;" in CORE_SCHEMA_DDL
    assert "CREATE UNIQUE INDEX IF NOT EXISTS uq_ai_models_name" not in CORE_SCHEMA_DDL
    table_ddl = _models_table_ddl()
    assert "UNIQUE" not in table_ddl.upper(), "建表语句里不得残留内联的名称唯一约束"
    # 「服务商 × 模型 ID」的部分唯一索引（WHTEST-1292 跨进程兜底）：只约束非空上游 ID，索引前先清洗存量重复行。
    assert "DELETE FROM core_ai_models a" in CORE_SCHEMA_DDL
    assert "CREATE UNIQUE INDEX IF NOT EXISTS uq_ai_models_provider_upstream" in CORE_SCHEMA_DDL
    assert "WHERE model_id <> ''" in CORE_SCHEMA_DDL


# ---------------------------------------------------------------------------
# 真实 PostgreSQL（每个用例自己的临时库，不碰开发库）
# ---------------------------------------------------------------------------


def _legacy_name_index_exists(dsn: str) -> bool:
    with PostgresWireConnection(dsn, timeout=5.0) as conn:
        rows = conn.execute(
            "SELECT indexname FROM pg_indexes WHERE tablename = 'core_ai_models' AND indexname = ?",
            ("uq_ai_models_name",),
        )
    return bool(rows)


def _pg_pool(dsn: str, master: MasterKey) -> CoreModelPoolService:
    box = SecretBox()
    box.bind(lambda: master)
    return CoreModelPoolService(store=PgPoolStore(dsn), secret_box=box)


def _pg_providers(dsn: str) -> tuple[CoreModelPoolService, str, str]:
    """按启动期同一份 DDL 建表；服务商 A 下已有 glm-5.3 / glm-5.4，返回 (池, A, B)。"""
    with PostgresWireConnection(dsn, timeout=5.0) as conn:
        conn.executescript(CORE_SCHEMA_DDL)
    pool = _pg_pool(dsn, MasterKey(os.urandom(32), "deadbeef", "memory"))
    a = pool.create_provider({"name": "A", "base_url": "https://a.example/v1"})["id"]
    b = pool.create_provider({"name": "B", "base_url": "https://b.example/v1"})["id"]
    assert pool.add_models(a, ["glm-5.3", "glm-5.4"])[1] == []
    return pool, a, b


def test_model_pool_pg_keeps_same_model_id_across_providers(postgres_test_dsn: str) -> None:
    """表上不按「服务商 × 模型 ID」设唯一索引：同一个模型 ID 挂在两个服务商下都能落库，运行期各用各的凭据。"""
    with PostgresWireConnection(postgres_test_dsn, timeout=5.0) as conn:
        conn.executescript(CORE_SCHEMA_DDL)
    master = MasterKey(os.urandom(32), "deadbeef", "memory")
    pool = _pg_pool(postgres_test_dsn, master)
    a = pool.create_provider({"name": "A", "base_url": "https://a.example/v1", "api_key": "sk-a-pg-0001"})["id"]
    b = pool.create_provider({"name": "B", "base_url": "https://b.example/v1", "api_key": "sk-b-pg-0002"})["id"]
    pool.create_model({"provider_id": a, "name": "GLM on A", "model_id": "glm-5.3"}, model_id="amdl-pg-a")
    pool.create_model({"provider_id": b, "name": "GLM on B", "model_id": "glm-5.3"}, model_id="amdl-pg-b")

    # 「重启」后读回：两条记录各用各的服务商凭据；判重只在服务层，同一服务商下再来一条同 ID 被拒。
    again = _pg_pool(postgres_test_dsn, master)
    records = again.runtime_records()
    assert {records["amdl-pg-a"]["apiKey"], records["amdl-pg-b"]["apiKey"]} == {
        "sk-a-pg-0001",
        "sk-b-pg-0002",
    }
    with pytest.raises(ServiceError) as excinfo:
        again.create_model({"provider_id": a, "name": "GLM again on A", "model_id": "GLM-5.3"})
    assert excinfo.value.code == "model_upstream_conflict"
    created, skipped = again.add_models(b, ["glm-5.3"])
    assert created == [] and [item["reason"] for item in skipped] == ["model_upstream_conflict"]


def test_model_pool_pg_same_name_models_coexist_across_providers(postgres_test_dsn: str) -> None:
    """真实落库：批量添加直接拿上游模型 ID 当名称，同名的模型能跨服务商并存，是两条不同的记录。"""
    pool, a, b = _pg_providers(postgres_test_dsn)
    created, skipped = pool.add_models(b, ["glm-5.3", "glm-5.4"])
    assert [item["modelId"] for item in created] == ["glm-5.3", "glm-5.4"]
    assert skipped == []

    rows = pool.list_model_rows()
    assert sorted(str(row["name"]) for row in rows) == ["glm-5.3", "glm-5.3", "glm-5.4", "glm-5.4"]
    by_pair = {(str(row["provider_id"]), str(row["model_id"])): str(row["id"]) for row in rows}
    assert by_pair[(a, "glm-5.3")] != by_pair[(b, "glm-5.3")]
    # 同一服务商下重复的模型 ID 仍由服务层拦住（部分唯一索引只是跨进程兜底，WHTEST-1292）。
    created_again, skipped_again = pool.add_models(b, ["glm-5.3"])
    assert created_again == []
    assert skipped_again == [{"modelId": "glm-5.3", "reason": "model_upstream_conflict"}]


def test_model_pool_pg_upgrade_drops_legacy_name_index(postgres_test_dsn: str) -> None:
    """已有环境升级：存量库里还带着早期的名称唯一索引，启动期 DDL 跑一次就删掉，之后不再重建。"""
    with PostgresWireConnection(postgres_test_dsn, timeout=5.0) as conn:
        # 升级前的库：旧 DDL 建出来的名称唯一索引 + 一个服务商与一条存量模型。
        conn.executescript(CORE_SCHEMA_DDL)
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_ai_models_name ON core_ai_models (lower(name))")
        conn.execute(
            "INSERT INTO core_ai_providers (id, name, provider_key, protocol, base_url, created_at, updated_at) "
            "VALUES ('aprov-legacy', '旧服务商', 'custom', 'openai-completions', 'https://old.example/v1', "
            "'2026-01-01T00:00:00+08:00', '2026-01-01T00:00:00+08:00')"
        )
        conn.execute(
            "INSERT INTO core_ai_models (id, provider_id, name, model_id, created_at, updated_at) "
            "VALUES ('amdl-legacy', 'aprov-legacy', 'glm-5.3', 'glm-5.3', "
            "'2026-01-01T00:00:00+08:00', '2026-01-01T00:00:00+08:00')"
        )
    assert _legacy_name_index_exists(postgres_test_dsn)

    # 升级后的第一次启动与之后的每一次启动都会执行这份 DDL：必须幂等，且不再重建该索引。
    with PostgresWireConnection(postgres_test_dsn, timeout=5.0) as conn:
        conn.executescript(CORE_SCHEMA_DDL)
        conn.executescript(CORE_SCHEMA_DDL)
    assert not _legacy_name_index_exists(postgres_test_dsn)

    pool = _pg_pool(postgres_test_dsn, MasterKey(os.urandom(32), "deadbeef", "memory"))
    # 存量行原样保留；新服务商下与存量同名的模型直接落得下（不再被旧索引拦住）。
    assert [str(row["id"]) for row in pool.list_model_rows()] == ["amdl-legacy"]
    new_pid = pool.create_provider({"name": "新服务商", "base_url": "https://new.example/v1"})["id"]
    created, skipped = pool.add_models(new_pid, ["glm-5.3", "glm-5.4"])
    assert [item["modelId"] for item in created] == ["glm-5.3", "glm-5.4"]
    assert skipped == []
    assert sorted(str(row["name"]) for row in pool.list_model_rows()) == ["glm-5.3", "glm-5.3", "glm-5.4"]
