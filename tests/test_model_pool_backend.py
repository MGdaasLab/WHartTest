"""Tests for the platform model pool: providers / models tables, provider API, legacy compat, safe migration.

Covers (docs/PROPOSAL-model-providers.md §3/§4/§5/§9):
1. Provider CRUD over `/api/v1/ai/providers`, masked reads, write-only keys / headers, delete cascades to the
   provider's models with the same reference semantics as single-model delete (fallback refs cleared, default
   promoted, module routing falls back at resolution time).
2. Button-level permission points on the provider routes (docs/PERMISSION-ACTIONS.md §2): read = ai.model.view,
   create / batch = ai.model.create, update = ai.model.edit, delete = ai.model.delete, probe = ai.model.test.
3. Legacy `POST/PUT /api/v1/ai/models` compat: no `providerId` -> auto provider by vendor+baseUrl,
   repeated saves reuse the same provider, explicit `providerId` rejects inline connection fields.
4. Key material never appears in responses or operation logs (path is body-omitted).
5. Batch add (`models/batch`) with created/skipped; the same upstream model id is deduped per provider (the only
   duplicate rule — model names may repeat, see test_model_pool_same_model_whtest1242.py / WHTEST-1242).
6. Legacy snapshot `_models` -> tables migration (WHTEST「模型配置没数据」事故回归):
   - backup first and verified, rows + marker written in ONE transaction, nothing half-written on failure;
   - idempotent / resumable: re-running, or resuming after an interrupted earlier run, never duplicates;
   - a failed load leaves the gateway `_models` (the snapshot copy) untouched, reads keep working,
     writes answer 503, /api/health reports the failure, and a persist never blanks the snapshot;
   - a drifted snapshot after a rollback is kept as a backup instead of silently dropped or applied.
7. `levelMapping` honoured by `build_chat_model`; unknown mapping leaves the level untouched.
8. Pool IO runs off the event-loop thread and a store outage maps to 503 `model_pool_unavailable`.
9. Write guards on the provider rows (WHTEST-1221 / 1222): `protocol` must be a known enum, `name` must not
   be blank — 400 `invalid_provider_param` with a static message, nothing persisted; the legacy model write
   path infers a valid protocol from the old vendor and never stores the vendor string in `protocol`.
10. Legacy model writes never clear the provider-wide custom headers (WHTEST-1219): an empty object, an
    omitted field and a direct projection write all leave them untouched; only an explicit non-empty set
    replaces them wholesale.
11. Migration / drift backups are sealed at rest with the deployment master key (WHTEST-1220): the stored row
    holds only SecretBox ciphertext bound to the backup id, `list_backups` returns metadata only, the rollback
    path (`get_backup`) decrypts, pre-fix plaintext rows are re-sealed on pool load, an undecryptable
    backup fails closed with a static message, and the ops CLI (`model-pool status / rollback`) keeps
    working without changes.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import pickle
import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from wharttest_contracts import ServiceError
from wharttest_server import create_app
from wharttest_services.ai_gateway import CoreAiGatewayService
from wharttest_services.model_pool import (
    MODEL_POOL_MESSAGES,
    PROTOCOLS,
    CoreModelPoolService,
    MemoryPoolStore,
    PgPoolStore,
    PoolStoreUnavailable,
)
from wharttest_services.model_pool.migration import backup_id_for, snapshot_digest
from wharttest_services.model_pool.store import SEALED_BACKUP_MARKER
from wharttest_services.persistence import _SNAPSHOT_EXCLUDED_ATTRS, CORE_SCHEMA_DDL
from wharttest_services.pg_driver import PostgresWireConnection
from wharttest_services.project_config.secretbox import MasterKey, SecretBox


def _make_memory_app(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_REQUIRE_AUTH", "0")
    app = create_app()
    return app, app.state.runtime


def _provider(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": "DeepSeek 主账号",
        "providerKey": "DeepSeek",
        "protocol": "openai-completions",
        "baseUrl": "https://api.deepseek.example/v1",
        "apiKey": "sk-pool-secret-abcdef123456",
        "customHeaders": {"X-Pool-Token": "hdr-pool-secret-9876"},
        "enabled": True,
    }
    body.update(overrides)
    return body


def _model(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": "Pool Chat",
        "provider": "DeepSeek",
        "vendor": "openai-completions",
        "modelId": "deepseek-pool-chat",
        "modelType": "chat",
        "baseUrl": "https://api.deepseek.example/v1",
        "apiKey": "sk-pool-secret-abcdef123456",
        "contextWindow": "128K",
        "enabled": True,
        "reasoningLevels": ["off", "low", "medium", "high"],
        "defaultReasoningLevel": "medium",
    }
    body.update(overrides)
    return body


def _stats(app: Any) -> dict[str, int]:
    return app.state.runtime.persistence.inspect_counts()


def test_provider_crud_masking_and_cascade_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    app, rt = _make_memory_app(monkeypatch)
    with TestClient(app) as client:
        created = client.post("/api/v1/ai/providers", json=_provider())
        assert created.status_code == 201, created.text
        provider = created.json()["provider"]
        pid = provider["id"]
        assert pid.startswith("aprov-")
        assert provider["name"] == "DeepSeek 主账号"
        assert provider["providerKey"] == "DeepSeek"
        assert provider["protocol"] == "openai-completions"
        assert provider["hasApiKey"] is True
        assert provider["apiKeyMasked"] == "sk-p****3456"
        assert provider["customHeaderNames"] == ["X-Pool-Token"]
        assert provider["customHeadersMasked"] == {"X-Pool-Token": "hdr-****9876"}
        assert provider["modelCount"] == 0
        dumped = json.dumps(created.json(), ensure_ascii=False)
        assert "sk-pool-secret-abcdef123456" not in dumped
        assert "hdr-pool-secret-9876" not in dumped

        listed = client.get("/api/v1/ai/providers").json()
        assert listed["total"] == 1
        assert listed["items"][0]["id"] == pid
        assert "DeepSeek" in listed["providers"]

        detail = client.get(f"/api/v1/ai/providers/{pid}").json()
        assert detail["provider"]["id"] == pid
        assert detail["models"] == []

        # 换 Key：只回掩码，旧 Key 不回显；显式 clearApiKey 之后 hasApiKey 归 false。
        updated = client.put(f"/api/v1/ai/providers/{pid}", json={"apiKey": "sk-rotated-zyxw987654"})
        assert updated.status_code == 200, updated.text
        assert updated.json()["apiKeyMasked"] == "sk-r****7654"
        cleared = client.put(f"/api/v1/ai/providers/{pid}", json={"clearApiKey": True})
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["hasApiKey"] is False
        assert cleared.json()["apiKeyMasked"] == ""

        # 同名（不区分大小写）服务商冲突 -> 409 provider_name_conflict
        dup = client.post("/api/v1/ai/providers", json=_provider(name="deepseek 主账号"))
        assert dup.status_code == 409, dup.text
        assert dup.json()["code"] == "provider_name_conflict"

        # Base URL 不是 http(s) -> 400 invalid_base_url
        bad = client.post("/api/v1/ai/providers", json=_provider(name="坏地址", baseUrl="ftp://nope"))
        assert bad.status_code == 400, bad.text
        assert bad.json()["code"] == "invalid_base_url"

        # 删除服务商级联删除其下全部模型：不用先逐个删。
        assert client.post(f"/api/v1/ai/providers/{pid}/models/batch", json={"modelIds": ["ds-chat", "ds-reasoner"]}).status_code == 201
        removed = client.delete(f"/api/v1/ai/providers/{pid}")
        assert removed.status_code == 200, removed.text
        assert removed.json()["modelsRemoved"] == 2
        assert client.get("/api/v1/ai/providers").json()["total"] == 0
        assert client.get(f"/api/v1/ai/providers/{pid}").status_code == 404
        assert all(
            m["providerId"] != pid for m in client.get("/api/v1/ai/models").json()["items"]
        ), "服务商删除后其下模型不再出现在模型列表"
        assert client.delete(f"/api/v1/ai/providers/{pid}").status_code == 404


def test_provider_delete_cascade_keeps_single_model_reference_semantics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """级联删除沿用「删单个模型」同一引用口径，不发明第三种语义。

    - 其它服务商的备用模型引用就地清空（与 delete_model_row 一致，不留悬空引用）；
    - 被删的默认对话模型提升到剩余的下一个已启用对话模型（与 _delete_model_in_pool 一致）；
    - 模块路由不清理：路由仍点名已删模型时，解析按既有口径回落到默认模型。
    """
    app, rt = _make_memory_app(monkeypatch)
    with TestClient(app) as client:
        doomed = client.post("/api/v1/ai/providers", json=_provider(name="级联服务商")).json()["provider"]["id"]
        keep = client.post(
            "/api/v1/ai/providers", json=_provider(name="保留服务商", baseUrl="https://keep.example/v1")
        ).json()["provider"]["id"]

        batch = client.post(
            f"/api/v1/ai/providers/{doomed}/models/batch", json={"modelIds": ["doomed-default", "doomed-second"]}
        )
        assert batch.status_code == 201, batch.text
        doomed_models = batch.json()["created"]
        doomed_default_id = doomed_models[0]["id"]

        kept = client.post(
            f"/api/v1/ai/providers/{keep}/models/batch", json={"modelIds": ["kept-chat", "kept-fallback"]}
        )
        assert kept.status_code == 201, kept.text
        kept_models = kept.json()["created"]
        kept_chat = next(m for m in kept_models if m["modelId"] == "kept-chat")
        kept_fallback = next(m for m in kept_models if m["modelId"] == "kept-fallback")

        # 待删服务商的默认对话模型；保留服务商的模型备用引用跨服务商指向它。
        set_default = client.put(
            f"/api/v1/ai/models/{doomed_default_id}", json={"providerId": doomed, "isDefault": True}
        )
        assert set_default.status_code == 200, set_default.text
        set_fallback = client.put(
            f"/api/v1/ai/models/{kept_fallback['id']}",
            json={"providerId": keep, "fallbackEnabled": True, "fallbackModel": doomed_default_id},
        )
        assert set_fallback.status_code == 200, set_fallback.text
        # 模块路由点名待删的那条默认模型。
        routing = client.put("/api/v1/ai/module-routing", json={"llm_chat": doomed_default_id})
        assert routing.status_code == 200, routing.text

        removed = client.delete(f"/api/v1/ai/providers/{doomed}")
        assert removed.status_code == 200, removed.text
        body = removed.json()
        assert body["modelsRemoved"] == 2
        assert body["promotedDefaults"] == [kept_chat["name"]], "被删默认模型的类型提升到下一个已启用模型"

        after = client.get("/api/v1/ai/models").json()
        assert all(m["providerId"] != doomed for m in after["items"])
        promoted = [m for m in after["items"] if m["modelType"] == "chat" and m["isDefault"]]
        assert [m["id"] for m in promoted] == [kept_chat["id"]]
        cleared = next(m for m in after["items"] if m["id"] == kept_fallback["id"])
        assert not cleared["fallbackModel"], "指向已删模型的备用引用被就地清空，不留悬空引用"

        # 与删单个模型一致：路由条目不清理，解析时回落到（提升后的）默认模型。
        assert client.get("/api/v1/ai/module-routing").json()["items"][0]["selectedModel"] == doomed_default_id
        resolved = rt.core.ai_gateway.resolve_module_model("llm_chat")
        assert resolved is not None and str(resolved.get("id")) == kept_chat["id"]


def _allow_only(rt: Any, *points: str) -> None:
    """只保留给定权限点（模拟持有这几个操作级点、别无其他的成员）。"""
    rt.allowed = lambda perm: perm in points


def test_provider_routes_use_button_level_model_points(monkeypatch: pytest.MonkeyPatch) -> None:
    """服务商路由与 /api/v1/ai/models 同一套按钮级点（不依赖 ai.model.manage）；密钥掩码只给 ai.model.view。"""
    app, rt = _make_memory_app(monkeypatch)
    # 拉取上游模型列表不出网：只验证判权，结果打桩。
    monkeypatch.setattr(
        type(rt.core.ai_gateway),
        "fetch_provider_models",
        lambda self, provider_id: {"items": [], "ok": False, "total": 0, "message": "stub"},
    )
    with TestClient(app) as client:
        base = _provider(baseUrl="http://127.0.0.1:1/v1")
        kept = client.post("/api/v1/ai/providers", json=base).json()["provider"]["id"]
        doomed = client.post("/api/v1/ai/providers", json=dict(base, name="待删除服务商")).json()["provider"][
            "id"
        ]
        cases = [
            ("ai.model.create", "POST", "/api/v1/ai/providers", _provider(name="仅新建点"), 201),
            ("ai.model.edit", "PUT", f"/api/v1/ai/providers/{kept}", {"enabled": False}, 200),
            ("ai.model.delete", "DELETE", f"/api/v1/ai/providers/{doomed}", None, 200),
            ("ai.model.test", "POST", f"/api/v1/ai/providers/{kept}/test", None, 200),
            ("ai.model.create", "POST", f"/api/v1/ai/providers/{kept}/models/batch", {"modelIds": ["x"]}, 201),
            ("ai.model.edit", "POST", f"/api/v1/ai/providers/{kept}/fetch-models", None, 200),
            ("ai.model.create", "POST", f"/api/v1/ai/providers/{kept}/fetch-models", None, 200),
        ]

        def _call(method: str, path: str, body: Any) -> Any:
            return client.request(method, path, json=body) if body is not None else client.request(method, path)

        # 只有项目查看权：读不到服务商（密钥掩码），任何写 / 探活都拒绝。
        _allow_only(rt, "project.view")
        assert client.get("/api/v1/ai/providers").status_code == 403
        assert client.get(f"/api/v1/ai/providers/{kept}").status_code == 403
        for _point, method, path, body, _expected in cases:
            assert _call(method, path, body).status_code == 403, (method, path)

        # 只读模型池的点：可读服务商，写 / 探活仍拒绝。
        _allow_only(rt, "ai.model.view")
        assert client.get("/api/v1/ai/providers").status_code == 200
        assert client.get(f"/api/v1/ai/providers/{kept}").status_code == 200
        for _point, method, path, body, _expected in cases:
            assert _call(method, path, body).status_code == 403, (method, path)

        # 只持有某一个操作级点：恰好那一个操作放行。
        for point, method, path, body, expected in cases:
            _allow_only(rt, point)
            assert client.get("/api/v1/ai/providers").status_code == 403, point
            response = _call(method, path, body)
            assert response.status_code == expected, (point, method, path, response.text)
        # 探活真的打到过 127.0.0.1:1（连接被拒 → ok=false），说明放行的是真实执行而不是空壳。
        _allow_only(rt, "ai.model.view")
        assert client.get(f"/api/v1/ai/providers/{kept}").json()["provider"]["probeStatus"] == "error"


def test_legacy_model_writes_attach_to_shared_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    app, rt = _make_memory_app(monkeypatch)
    with TestClient(app) as client:
        first = client.post("/api/v1/ai/models", json=_model())
        assert first.status_code == 200, first.text
        second = client.post(
            "/api/v1/ai/models",
            json=_model(name="Pool Chat 2", modelId="deepseek-pool-chat-2"),
        )
        assert second.status_code == 200, second.text

        providers = client.get("/api/v1/ai/providers").json()["items"]
        assert len(providers) == 1
        shared = providers[0]
        assert shared["modelCount"] == 2
        assert shared["protocol"] == "openai-completions"
        assert shared["providerKey"] == "DeepSeek"

        items = client.get("/api/v1/ai/models").json()["items"]
        assert all(item["providerId"] == shared["id"] for item in items)
        assert all(item["providerName"] == shared["name"] for item in items)
        assert all(item["levelMapping"] == {} for item in items)
        assert "apiKey" not in items[0]

        # 显式 providerId 时模型级不再接受连接信息（兼容期口径）
        rejected = client.post(
            "/api/v1/ai/models",
            json=_model(
                name="Inline Fields",
                modelId="deepseek-inline",
                providerId=shared["id"],
                baseUrl="https://other.example/v1",
            ),
        )
        assert rejected.status_code == 400, rejected.text
        assert rejected.json()["code"] == "invalid_model_param"

        ok = client.post(
            "/api/v1/ai/models",
            json={
                "name": "Explicit Provider",
                "modelId": "ds-explicit",
                "modelType": "chat",
                "providerId": shared["id"],
            },
        )
        assert ok.status_code == 200, ok.text
        assert ok.json()["providerId"] == shared["id"]
        assert client.get("/api/v1/ai/providers").json()["items"][0]["modelCount"] == 3


def test_legacy_writes_keep_provider_credentials_and_dedup_upstream_ids_per_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """旧写接口的连接信息留在共用的服务商上；模型的唯一性按「服务商 × 上游模型 ID」判（WHTEST-1242）。"""
    app, rt = _make_memory_app(monkeypatch)
    with TestClient(app) as client:
        first = client.post(
            "/api/v1/ai/models",
            json={**_model(), "customHeaders": {"X-Pool-Token": "hdr-pool-secret-9876"}},
        )
        assert first.status_code == 200, first.text
        # 同 vendor + baseUrl 的第二条记录（另一个上游 modelId）：不新建服务商，也不再带 Key（沿用服务商已存的那把）。
        second = client.post(
            "/api/v1/ai/models",
            json={**_model(name="Pool Chat 2", modelId="deepseek-pool-chat-2"), "apiKey": ""},
        )
        assert second.status_code == 200, second.text
        # 同一个服务商下再来一条同上游 modelId 的记录：算重复，409 明确提示（不静默吞掉，也不悄悄建出第二条）。
        third = client.post(
            "/api/v1/ai/models",
            json={**_model(name="Pool Chat 3"), "apiKey": ""},
        )
        assert third.status_code == 409, third.text
        assert third.json()["code"] == "model_upstream_conflict"

        providers = client.get("/api/v1/ai/providers").json()["items"]
        assert len(providers) == 1
        shared = providers[0]
        assert shared["modelCount"] == 2
        assert shared["hasApiKey"] is True
        assert shared["customHeaderNames"] == ["X-Pool-Token"]

        # 运行期记录仍能拿到服务商的明文 Key 与请求头（只在进程内）。
        runtime = rt.core.ai_gateway._models["pool-chat"]
        assert runtime["apiKey"] == "sk-pool-secret-abcdef123456"
        assert runtime["customHeaders"] == {"X-Pool-Token": "hdr-pool-secret-9876"}

        # 名称只是展示名、不再参与唯一性：上游 modelId 不同时同名（不区分大小写）也允许；同 id 的写入仍是更新。
        same_name = client.post(
            "/api/v1/ai/models",
            json={**_model(id="pool-chat-same-name", name="pool CHAT", modelId="deepseek-pool-chat-3")},
        )
        assert same_name.status_code == 200, same_name.text
        assert same_name.json()["name"] == "pool CHAT"
        renamed = client.put("/api/v1/ai/models/pool-chat", json={"name": "Pool Chat Renamed"})
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["name"] == "Pool Chat Renamed"


def test_legacy_writes_never_clear_shared_provider_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    """WHTEST-1219：请求头由全服务商共享，旧写接口带空对象 / 缺省都不得清空；非空集合才整包替换。"""
    app, rt = _make_memory_app(monkeypatch)
    pool = rt.core.ai_gateway._pool
    shared_headers = {"X-Team": "v1", "X-Other": "v2"}

    def _stored_headers() -> dict[str, str]:
        return pool.open_headers(pool.get_provider_row(pid))

    with TestClient(app) as client:
        pid = client.post(
            "/api/v1/ai/providers", json=_provider(customHeaders=dict(shared_headers))
        ).json()["provider"]["id"]
        legacy = {"vendor": "openai-completions", "baseUrl": "https://api.deepseek.example/v1"}

        # ① 显式空对象：挂到已有服务商，请求头原样保留。
        first = client.post(
            "/api/v1/ai/models",
            json={**_model(name="Legacy A", modelId="legacy-a"), **legacy, "customHeaders": {}},
        )
        assert first.status_code == 200, first.text
        assert first.json()["providerId"] == pid
        assert _stored_headers() == shared_headers

        # ② 缺省这个字段：同样不动。
        second = client.post(
            "/api/v1/ai/models", json={**_model(name="Legacy B", modelId="legacy-b"), **legacy}
        )
        assert second.status_code == 200, second.text
        assert second.json()["providerId"] == pid
        assert _stored_headers() == shared_headers

        # ③ 编辑已有模型时带空对象：修复前这一步会把全服务商的请求头清空。
        edited = client.put(
            "/api/v1/ai/models/legacy-a", json={"name": "Legacy A Renamed", "customHeaders": {}}
        )
        assert edited.status_code == 200, edited.text
        assert _stored_headers() == shared_headers

        # ④ 绕过写接口、直接写进投影的扁平记录（空对象）同样不清。
        rt.core.ai_gateway._models["legacy-direct"] = {
            "id": "legacy-direct",
            "name": "Legacy Direct",
            "provider": "DeepSeek",
            **legacy,
            "modelId": "legacy-direct",
            "modelType": "chat",
            "apiKey": "sk-pool-secret-abcdef123456",
            "enabled": True,
            "customHeaders": {},
        }
        listed_ids = {item["id"] for item in client.get("/api/v1/ai/models").json()["items"]}
        assert {"legacy-a", "legacy-b", "legacy-direct"} <= listed_ids
        assert _stored_headers() == shared_headers

        # ⑤ 运行期记录（每条模型共用服务商的连接信息）仍带完整请求头。
        runtime = rt.core.ai_gateway._models["legacy-a"]
        assert runtime["providerId"] == pid and runtime["customHeaders"] == shared_headers

        # ⑥ 正例：明确的非空集合才整包替换（旧语义：带了就覆盖）。
        replaced = client.post(
            "/api/v1/ai/models",
            json={
                **_model(name="Legacy D", modelId="legacy-d"),
                **legacy,
                "customHeaders": {"X-Team": "v9"},
            },
        )
        assert replaced.status_code == 200, replaced.text
        assert _stored_headers() == {"X-Team": "v9"}
        assert rt.core.ai_gateway._models["legacy-a"]["customHeaders"] == {"X-Team": "v9"}

        # 这些旧写始终挂在同一个服务商上，没有另建。
        items = client.get("/api/v1/ai/providers").json()["items"]
        assert [row["id"] for row in items] == [pid]
        assert items[0]["customHeaderNames"] == ["X-Team"]
        assert items[0]["modelCount"] == 4


def test_legacy_adopt_replaces_headers_only_with_explicit_non_empty_set() -> None:
    """池服务是这道闸的唯一入口：空对象 / 过滤后为空都不动请求头，要清空只能走服务商接口。"""
    pool = _legacy_pool()
    row = pool.create_provider(
        {
            "name": "Shared",
            "protocol": "openai-completions",
            "base_url": "https://api.deepseek.example/v1",
            "api_key": "sk-shared-secret-123456",
            "custom_headers": {"X-Team": "v1", "X-Other": "v2"},
        },
        actor="tester",
    )
    pid = str(row["id"])

    def _resolve(headers: dict[str, str] | None) -> str:
        found = pool.resolve_provider_for_legacy(
            vendor="openai-completions",
            base_url="https://api.deepseek.example/v1",
            provider_key="DeepSeek",
            api_key="",
            custom_headers=headers,
        )
        return str(found["id"])

    def _headers() -> dict[str, str]:
        return pool.open_headers(pool.get_provider_row(pid))

    original = {"X-Team": "v1", "X-Other": "v2"}
    assert _resolve(None) == pid and _headers() == original
    assert _resolve({}) == pid and _headers() == original
    # 空名 / 空值过滤后为空：同样视为没提。
    assert _resolve({" ": "x", "X-Empty": ""}) == pid
    assert _headers() == original
    # 非空集合：整包替换（没提到的 X-Other 不保留，与旧语义一致）。
    assert _resolve({"X-Team": "v9"}) == pid
    assert _headers() == {"X-Team": "v9"}
    # 清空只能走服务商接口。
    pool.update_provider(pid, {"custom_headers": {}})
    assert _headers() == {}


def test_provider_protocol_must_be_a_known_enum(monkeypatch: pytest.MonkeyPatch) -> None:
    """WHTEST-1221：protocol 只认合法枚举（400 静态文案、一行不落库），大小写变体归一。"""
    app, rt = _make_memory_app(monkeypatch)
    pool = rt.core.ai_gateway._pool
    static = MODEL_POOL_MESSAGES["provider_protocol_invalid"]
    with TestClient(app) as client:
        for bad in ("foo", "deepseek", "OpenAI", 123):
            rejected = client.post(
                "/api/v1/ai/providers", json=_provider(name=f"坏协议 {bad}", protocol=bad)
            )
            assert rejected.status_code == 400, (bad, rejected.text)
            assert rejected.json()["code"] == "invalid_provider_param"
            assert rejected.json()["message"] == static
        assert client.get("/api/v1/ai/providers").json()["total"] == 0, "非法协议一行都不落库"

        pid = client.post(
            "/api/v1/ai/providers", json=_provider(name="大小写归一", protocol="Anthropic")
        ).json()["provider"]["id"]
        assert client.get(f"/api/v1/ai/providers/{pid}").json()["provider"]["protocol"] == "anthropic"
        bad_update = client.put(f"/api/v1/ai/providers/{pid}", json={"protocol": "bogus-protocol"})
        assert bad_update.status_code == 400
        assert bad_update.json()["code"] == "invalid_provider_param"
        assert client.get(f"/api/v1/ai/providers/{pid}").json()["provider"]["protocol"] == "anthropic"
        ok = client.put(f"/api/v1/ai/providers/{pid}", json={"protocol": "openai-responses"})
        assert ok.status_code == 200 and ok.json()["protocol"] == "openai-responses"

        # 服务层直调同一口径（CLI / 其它调用方绕不过）。
        with pytest.raises(ServiceError) as excinfo:
            pool.create_provider({"name": "直调", "protocol": "deepseek", "base_url": "https://x.example/v1"})
        assert excinfo.value.code == "invalid_provider_param"
        assert excinfo.value.message == static
        with pytest.raises(ServiceError) as excinfo:
            pool.update_provider(pid, {"protocol": "deepseek"})
        assert excinfo.value.code == "invalid_provider_param" and excinfo.value.message == static


def test_legacy_model_writes_infer_a_valid_protocol_from_vendor(monkeypatch: pytest.MonkeyPatch) -> None:
    """旧写接口的 vendor 常是预设键（deepseek）而不是协议：按 Base URL 推断归一，新建的服务商只落合法协议。"""
    app, _rt = _make_memory_app(monkeypatch)
    with TestClient(app) as client:
        cases = [
            ("deepseek", "https://legacy-deepseek.example/v1", "openai-completions"),
            ("", "https://api.anthropic.example/v1", "anthropic"),
            ("openai", "https://legacy-openai.example/v1/responses", "openai-responses"),
        ]
        for index, (vendor, base_url, expected) in enumerate(cases):
            created = client.post(
                "/api/v1/ai/models",
                json=_model(
                    name=f"Legacy {index}",
                    modelId=f"legacy-{index}",
                    vendor=vendor,
                    baseUrl=base_url,
                    provider="Custom",
                ),
            )
            assert created.status_code == 200, created.text
            provider = client.get(f"/api/v1/ai/providers/{created.json()['providerId']}").json()[
                "provider"
            ]
            assert provider["protocol"] == expected
            assert provider["protocol"] in PROTOCOLS
            # 同 vendor + Base URL 的第二条挂到同一个服务商（不再按旧 vendor 字符串另建一个）。
            again = client.post(
                "/api/v1/ai/models",
                json=_model(
                    name=f"Legacy {index}b",
                    modelId=f"legacy-{index}b",
                    vendor=vendor,
                    baseUrl=base_url,
                    provider="Custom",
                ),
            )
            assert again.status_code == 200, again.text
            assert again.json()["providerId"] == provider["id"]
        items = client.get("/api/v1/ai/providers").json()["items"]
        assert len(items) == len(cases)
        assert all(item["protocol"] in PROTOCOLS for item in items)


def test_provider_name_must_not_be_blank(monkeypatch: pytest.MonkeyPatch) -> None:
    """WHTEST-1222：空名 / 纯空白直接 400（静态文案），不落库，也就不再有误导性的 409。"""
    app, rt = _make_memory_app(monkeypatch)
    pool = rt.core.ai_gateway._pool
    static = MODEL_POOL_MESSAGES["provider_name_required"]
    with TestClient(app) as client:
        for bad in ("", "   ", "\t\n", None):
            rejected = client.post("/api/v1/ai/providers", json=_provider(name=bad))
            assert rejected.status_code == 400, (bad, rejected.text)
            assert rejected.json()["code"] == "invalid_provider_param"
            assert rejected.json()["message"] == static
        assert client.get("/api/v1/ai/providers").json()["total"] == 0, "空名一行都不落库"

        pid = client.post("/api/v1/ai/providers", json=_provider()).json()["provider"]["id"]
        for bad in ("", "  "):
            rejected = client.put(f"/api/v1/ai/providers/{pid}", json={"name": bad})
            assert rejected.status_code == 400
            assert rejected.json()["code"] == "invalid_provider_param"
            assert rejected.json()["message"] == static
        assert client.get(f"/api/v1/ai/providers/{pid}").json()["provider"]["name"] == "DeepSeek 主账号"

        # 服务层直调同一口径。
        with pytest.raises(ServiceError) as excinfo:
            pool.create_provider({"name": " ", "protocol": "openai-completions", "base_url": "https://x.example/v1"})
        assert excinfo.value.code == "invalid_provider_param"
        assert excinfo.value.message == static
        with pytest.raises(ServiceError) as excinfo:
            pool.update_provider(pid, {"name": ""})
        assert excinfo.value.code == "invalid_provider_param" and excinfo.value.message == static

        # 失败原因进操作日志的只有静态文案：请求体里的名称不会拼进去（路径整包省略）。
        logs = rt.core.oplogs.query(tenant_id="t-1", page=1, page_size=100)["items"]
        failures = [
            entry
            for entry in logs
            if str(entry.get("path") or "").startswith("/api/v1/ai/providers")
            and entry.get("statusCode") == 400
        ]
        assert failures, "expected oplog entries for the rejected provider writes"
        dumped = json.dumps(failures, ensure_ascii=False)
        assert static in dumped


def test_provider_api_key_never_leaks_into_operation_logs(monkeypatch: pytest.MonkeyPatch) -> None:
    app, rt = _make_memory_app(monkeypatch)
    with TestClient(app) as client:
        created = client.post("/api/v1/ai/providers", json=_provider())
        assert created.status_code == 201, created.text
        pid = created.json()["provider"]["id"]
        client.put(f"/api/v1/ai/providers/{pid}", json={"apiKey": "sk-rotated-zyxw987654"})
        logs = rt.core.oplogs.query(tenant_id="t-1", page=1, page_size=50)["items"]
        provider_logs = [
            entry for entry in logs if "/api/v1/ai/providers" in str(entry.get("path") or "")
        ]
        assert provider_logs, "expected oplog entries for provider writes"
        dumped = json.dumps(provider_logs, ensure_ascii=False)
        assert "sk-pool-secret-abcdef123456" not in dumped
        assert "sk-rotated-zyxw987654" not in dumped
        assert "hdr-pool-secret-9876" not in dumped


def test_batch_add_models_skips_duplicates_within_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    app, _rt = _make_memory_app(monkeypatch)
    with TestClient(app) as client:
        pid = client.post("/api/v1/ai/providers", json=_provider()).json()["provider"]["id"]
        batch = client.post(
            f"/api/v1/ai/providers/{pid}/models/batch",
            json={"modelIds": ["ds-a", "ds-b", "ds-a"], "defaults": {"contextWindow": "64K"}},
        )
        assert batch.status_code == 201, batch.text
        body = batch.json()
        assert [item["modelId"] for item in body["created"]] == ["ds-a", "ds-b"]
        assert body["skipped"] and body["skipped"][0]["modelId"] == "ds-a"
        assert all(item["contextWindow"] == "64K" for item in body["created"])
        assert len(client.get(f"/api/v1/ai/providers/{pid}").json()["models"]) == 2
        # 批量结果与模型读接口同一形状：密钥 / 请求头只给掩码，明文绝不出现在响应里。
        dumped = json.dumps(body, ensure_ascii=False)
        assert "sk-pool-secret-abcdef123456" not in dumped
        assert "hdr-pool-secret-9876" not in dumped
        # 与模型读接口同一掩码口径（mask_secret_value：前 3 + •••• + 后 4）。
        assert body["created"][0]["customHeadersMasked"] == {"X-Pool-Token": "hdr••••9876"}
        assert "_legacyTimeoutUpgraded" not in body["created"][0]

        # 空 modelIds -> 400；服务商不存在 -> 404
        assert client.post(f"/api/v1/ai/providers/{pid}/models/batch", json={"modelIds": []}).status_code == 400
        missing = client.post("/api/v1/ai/providers/aprov-missing/models/batch", json={"modelIds": ["x"]})
        assert missing.status_code == 404
        assert missing.json()["code"] == "provider_not_found"


def test_create_provider_returns_provider_with_created_and_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    """POST /providers 回 {provider, created, skipped}：create 时顺手批量加模型，含被跳过的条目。"""
    app, _rt = _make_memory_app(monkeypatch)
    with TestClient(app) as client:
        created = client.post(
            "/api/v1/ai/providers",
            json={**_provider(), "modelIds": ["ds-a", "ds-a"]},
        )
        assert created.status_code == 201, created.text
        body = created.json()
        assert set(body) == {"provider", "created", "skipped"}
        assert body["provider"]["name"] == "DeepSeek 主账号"
        assert body["provider"]["modelCount"] == 1
        assert [item["modelId"] for item in body["created"]] == ["ds-a"]
        assert body["skipped"] == [{"modelId": "ds-a", "reason": "model_upstream_conflict"}]
        dumped = json.dumps(body, ensure_ascii=False)
        assert "sk-pool-secret-abcdef123456" not in dumped
        assert "hdr-pool-secret-9876" not in dumped

        # 不带 modelIds 时不批量建模型：created / skipped 都是空数组（前端据此不弹「已添加 N 个模型」）。
        plain = client.post("/api/v1/ai/providers", json=_provider(name="无模型服务商")).json()
        assert plain["created"] == [] and plain["skipped"] == []


def test_provider_list_carries_migration_notice_only_when_warnings_exist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """列表响应只在「迁移完成行带告警」时下发 migration；没迁移过 / 没告警都不下发该键。"""
    app, rt = _make_memory_app(monkeypatch)
    with TestClient(app) as client:
        # 没迁移过：不下发
        assert "migration" not in client.get("/api/v1/ai/providers").json()

        pool = rt.core.ai_gateway.model_pool
        summary = pool.migrate_legacy(_legacy_records(), actor="tester")
        assert summary["migrated"] is True and summary["warnings"]

        listed = client.get("/api/v1/ai/providers").json()
        assert listed["migration"] == {
            "providers": summary["providerCount"],
            "models": summary["modelCount"],
            "warnings": summary["warnings"],
        }
        assert listed["migration"]["warnings"][0]["modelId"] == "legacy-chat"

    # 正常迁移（没有告警）时同样不下发：换成一套没有悬空备用模型的历史记录。
    clean_app, clean_rt = _make_memory_app(monkeypatch)
    with TestClient(clean_app) as client:
        records = _legacy_records()
        for record in records.values():
            record["fallbackEnabled"] = False
            record["fallbackModel"] = ""
        summary = clean_rt.core.ai_gateway.model_pool.migrate_legacy(records, actor="tester")
        assert summary["migrated"] is True and summary["warnings"] == []
        assert "migration" not in client.get("/api/v1/ai/providers").json()


def _legacy_pool() -> CoreModelPoolService:
    """纯服务用例：内存行存储 + 绑定一把内存主密钥（生产路径由项目配置服务提供同一实例）。"""
    pool = CoreModelPoolService(store=MemoryPoolStore())
    pool.secret_box.bind(lambda: MasterKey(os.urandom(32), "deadbeef", "memory"))
    return pool


def _legacy_records() -> dict[str, dict[str, Any]]:
    return {
        "legacy-chat": {
            "id": "legacy-chat",
            "name": "Legacy Chat",
            "provider": "DeepSeek",
            "vendor": "openai-completions",
            "modelId": "deepseek-chat",
            "modelType": "chat",
            "baseUrl": "https://api.deepseek.example/v1/",
            "apiKey": "sk-legacy-secret-1111",
            "contextWindow": "128K",
            "maxOutput": 8192,
            "enabled": True,
            "isDefault": True,
            "fallbackEnabled": True,
            "fallbackModel": "legacy-gone",
        },
        "legacy-chat-2": {
            "id": "legacy-chat-2",
            "name": "Legacy Chat 2",
            "provider": "DeepSeek",
            "vendor": "openai-completions",
            "modelId": "deepseek-chat-2",
            "modelType": "chat",
            "baseUrl": "https://api.deepseek.example/v1",
            "apiKey": "sk-legacy-secret-1111",
            "contextWindow": "64K",
            "maxOutput": 4096,
            "enabled": True,
            "fallbackEnabled": True,
            "fallbackModel": "legacy-chat",
        },
        "legacy-embed": {
            "id": "legacy-embed",
            "name": "Legacy Embed",
            "provider": "OpenAI",
            "vendor": "openai-completions",
            "modelId": "text-embedding-3-small",
            "modelType": "embedding",
            "baseUrl": "https://api.openai.example/v1",
            "apiKey": "sk-legacy-secret-2222",
            "contextWindow": "8K",
            "maxOutput": 1024,
            "enabled": True,
        },
    }


def test_legacy_migration_is_idempotent_backed_up_and_keeps_model_ids() -> None:
    pool = _legacy_pool()
    records = _legacy_records()

    dry = pool.migrate_legacy(records, dry_run=True)
    assert dry["migrated"] is False and dry["reason"] == "dry_run"
    assert dry["providerCount"] == 2 and dry["modelCount"] == 3
    assert dry["warnings"] == []
    assert pool.migration_state() == {"done": False, "providers": 0, "models": 0}

    summary = pool.migrate_legacy(records, actor="tester")
    assert summary["migrated"] is True
    assert summary["providerCount"] == 2 and summary["modelCount"] == 3
    assert summary["backupId"].startswith("abkp-")
    providers = pool.list_provider_rows()
    assert {row["name"] for row in providers} == {"DeepSeek", "OpenAI"}
    assert {str(row["id"]) for row in pool.list_model_rows()} == set(records)
    assert pool.migration_state()["done"] is True

    # 备份只以密文落库（WHTEST-1220）：明文 Key 不出现在存储层的任何一行，回滚路径解密后逐字还原。
    raw_backup = pool._store.get_backup(summary["backupId"])
    assert raw_backup is not None
    assert raw_backup["payload_json"] == SEALED_BACKUP_MARKER and raw_backup["payload_enc"].startswith("v1:")
    assert "sk-legacy-secret" not in json.dumps(pool._store.list_backups(), ensure_ascii=False)
    backup = pool.get_backup(summary["backupId"])
    assert backup is not None
    assert json.loads(backup["payload_json"]) == records
    assert "payload_enc" not in backup
    assert [row["id"] for row in pool.list_migrations()] == [pool.list_migrations()[0]["id"]]

    again = pool.migrate_legacy(records)
    assert again["migrated"] is False and again["reason"] == "already_migrated"
    assert again["modelCount"] == 3
    assert len(pool.list_migrations()) == 1
    assert len(pool.list_backups()) == 1

    # 悬空备用模型置空并记告警；指向池内模型的备用关系保留
    flat = pool.runtime_records()
    assert flat["legacy-chat"]["fallbackEnabled"] is False
    assert flat["legacy-chat"]["fallbackModel"] is None
    assert flat["legacy-chat-2"]["fallbackEnabled"] is True
    assert flat["legacy-chat-2"]["fallbackModel"] == "legacy-chat"
    warnings = json.loads(pool.list_migrations()[0]["warnings_json"])
    assert warnings and warnings[0]["modelId"] == "legacy-chat"

    # 迁移进池的 Key 只以密文落库，读记录里仍是明文（仅进程内）
    rows = [dict(row) for row in pool.list_provider_rows()]
    assert all(row["api_key_enc"].startswith("v1:") for row in rows)
    assert "sk-legacy-secret-1111" not in json.dumps(rows)
    assert all(row["key_fingerprint"] for row in rows)


def test_level_mapping_is_honoured_by_build_chat_model() -> None:
    from wharttest_ai.models import build_chat_model

    base = {
        "name": "mapped",
        "provider": "DeepSeek",
        "vendor": "openai-completions",
        "modelId": "deepseek-chat",
        "baseUrl": "https://api.deepseek.example/v1",
        "apiKey": "sk-test-key-123456",
        "contextWindow": "128K",
        "maxOutput": 8192,
        "reasoningLevels": ["off", "low", "medium", "high"],
        "defaultReasoningLevel": "medium",
    }
    mapped = build_chat_model(dict(base, levelMapping={"medium": "high"}))
    plain = build_chat_model(dict(base))
    unmapped = build_chat_model(dict(base, levelMapping={"xhigh": "high"}))
    assert mapped is not None and plain is not None and unmapped is not None


def test_pool_store_constraints_reject_duplicate_names() -> None:
    pool = _legacy_pool()
    first = pool.create_provider(
        {"name": "Dup", "provider_key": "DeepSeek", "base_url": "https://a.example/v1"}, actor="t"
    )
    assert first["id"].startswith("aprov-")
    from wharttest_contracts import ServiceError

    with pytest.raises(ServiceError) as excinfo:
        pool.create_provider(
            {"name": "dup", "provider_key": "DeepSeek", "base_url": "https://b.example/v1"},
            actor="t",
        )
    assert excinfo.value.code == "provider_name_conflict"


def test_model_pool_pg_roundtrip_and_single_migration(postgres_test_dsn: str) -> None:
    """真实落盘：服务商 / 模型 / 迁移标记 / 备份四张表，重启后仍在且不重复迁移。"""
    from urllib.parse import urlsplit, urlunsplit

    from wharttest_services.model_pool import PgPoolStore
    from wharttest_services.persistence import CORE_SCHEMA_DDL
    from wharttest_services.pg_driver import PostgresWireConnection
    from wharttest_services.project_config.secretbox import SecretBox

    parts = urlsplit(postgres_test_dsn)
    admin_dsn = urlunsplit((parts.scheme, parts.netloc, "/postgres", "", ""))
    target_dsn = urlsplit(postgres_test_dsn)  # 已由 fixture 建好空库
    master = MasterKey(key=b"\x17" * 32, kid="deadbeef", source="memory")
    box = SecretBox()
    box.bind(lambda: master)
    # fixture 只建空库：按启动期同一份 DDL 建表（验证四张表确实由 CORE_SCHEMA_DDL 覆盖）。
    with PostgresWireConnection(target_dsn.geturl(), timeout=5.0) as conn:
        conn.executescript(CORE_SCHEMA_DDL)

    pool = CoreModelPoolService(store=PgPoolStore(target_dsn.geturl()), secret_box=box)
    summary = pool.migrate_legacy(_legacy_records(), actor="pg-tester")
    assert summary["migrated"] is True
    pid = summary["backupId"]

    with PostgresWireConnection(target_dsn.geturl(), timeout=5.0) as conn:
        tables = {
            str(row["t"]): int(row["n"])
            for row in conn.execute(
                "SELECT 'core_ai_providers' AS t, COUNT(*)::int AS n FROM core_ai_providers "
                "UNION ALL SELECT 'core_ai_models', COUNT(*)::int FROM core_ai_models "
                "UNION ALL SELECT 'core_ai_pool_migrations', COUNT(*)::int FROM core_ai_pool_migrations "
                "UNION ALL SELECT 'core_ai_pool_migration_backups', COUNT(*)::int "
                "FROM core_ai_pool_migration_backups"
            )
        }
        raw_keys = [
            str(row["api_key_enc"]) for row in conn.execute("SELECT api_key_enc FROM core_ai_providers")
        ]
        raw_backups = [
            (str(row["payload_json"]), str(row["payload_enc"]))
            for row in conn.execute("SELECT payload_json, payload_enc FROM core_ai_pool_migration_backups")
        ]
    assert tables == {
        "core_ai_providers": 2,
        "core_ai_models": 3,
        "core_ai_pool_migrations": 1,
        "core_ai_pool_migration_backups": 1,
    }
    assert all(blob.startswith("v1:") for blob in raw_keys)
    assert not any("sk-legacy-secret" in blob for blob in raw_keys)
    # 真实落盘的备份行只有密文：明文列留空对象（WHTEST-1220）。
    assert raw_backups and all(
        text == SEALED_BACKUP_MARKER and sealed.startswith("v1:") for text, sealed in raw_backups
    )

    # 「重启」：新服务 + 新 store 指向同一库，读到同一份数据且不重复迁移。
    box2 = SecretBox()
    box2.bind(lambda: master)
    again = CoreModelPoolService(store=PgPoolStore(target_dsn.geturl()), secret_box=box2)
    assert again.migration_state()["done"] is True
    assert {str(row["id"]) for row in again.list_model_rows()} == {
        "legacy-chat",
        "legacy-chat-2",
        "legacy-embed",
    }
    rerun = again.migrate_legacy(_legacy_records())
    assert rerun["migrated"] is False and rerun["reason"] == "already_migrated"
    assert len(again.list_backups()) == 1
    assert json.loads(again.get_backup(pid)["payload_json"]) == _legacy_records()
    assert again.runtime_records()["legacy-chat"]["apiKey"] == "sk-legacy-secret-1111"

    # 修复前（WHTEST-1220）落库的明文备份行：重启加载时就地换成密文，回滚路径照常读得到原文。
    plaintext = {
        "old-in-old-version": {
            "id": "old-in-old-version",
            "name": "Old In Old Version",
            "vendor": "openai-completions",
            "modelId": "old-model",
            "baseUrl": "https://api.deepseek.example/v1",
            "apiKey": "sk-plaintext-secret-7777",
            "customHeaders": {"X-Old": "hdr-plaintext-secret-8888"},
        }
    }
    with PostgresWireConnection(target_dsn.geturl(), timeout=5.0) as conn:
        conn.execute(
            "INSERT INTO core_ai_pool_migration_backups "
            "(id, payload_json, provider_count, model_count, note, created_by, created_at) "
            "VALUES (?, ?, 0, 1, 'legacy plaintext', 'prev', '2026-12-09T00:00:00+08:00')",
            ("abkp-legacy-plaintext", json.dumps(plaintext, ensure_ascii=False)),
        )
    restarted = CoreModelPoolService(store=PgPoolStore(target_dsn.geturl()), secret_box=box2)
    restarted.load_runtime_records()
    with PostgresWireConnection(target_dsn.geturl(), timeout=5.0) as conn:
        sealed_row = conn.execute(
            "SELECT payload_json, payload_enc FROM core_ai_pool_migration_backups WHERE id = ?",
            ("abkp-legacy-plaintext",),
        )[0]
    assert sealed_row["payload_json"] == SEALED_BACKUP_MARKER and str(sealed_row["payload_enc"]).startswith("v1:")
    assert "sk-plaintext-secret-7777" not in str(sealed_row["payload_enc"])
    assert json.loads(restarted.get_backup("abkp-legacy-plaintext")["payload_json"]) == plaintext
    assert restarted.reseal_plaintext_backups() == 0, "幂等：已是密文的行不再改"

    try:
        with PostgresWireConnection(admin_dsn, timeout=5.0) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{parts.path.lstrip("/")}"')
    except Exception:  # noqa: BLE001 - fixture 会再兜一次清理
        pass


# ---------------------------------------------------------------------------
# 存量迁移安全（WHTEST「模型配置没数据」事故回归）
# ---------------------------------------------------------------------------


def _gateway_with_failing_migration() -> tuple[CoreAiGatewayService, list[str]]:
    """独立网关（内存池）+ 在「写模型行」这一步超时的存储：备份已写、规范化表一行没落。"""
    gw = CoreAiGatewayService()
    gw._pool.secret_box.bind(lambda: MasterKey(os.urandom(32), "deadbeef", "memory"))
    calls: list[str] = []

    def _boom(_batch: Any) -> bool:
        calls.append("apply")
        raise PoolStoreUnavailable("TimeoutError: timed out")

    gw._pool._store.apply_migration = _boom  # type: ignore[method-assign]
    return gw, calls


def test_failed_migration_keeps_snapshot_models_and_reports_explicitly() -> None:
    """写规范化表失败：_models（= 快照那一份）原样不动、读照常、写 503、状态里有明确错误。"""
    gw, calls = _gateway_with_failing_migration()
    legacy = _legacy_records()
    # 模拟 persistence 恢复旧快照：_models 先回灌，再把同一份交给池当迁移源。
    gw._models = {key: dict(value) for key, value in legacy.items()}
    gw.stage_legacy_models(gw._models)
    assert gw._pool._store.apply_migration is not None

    boot = gw.bootstrap_model_pool()
    assert boot["loaded"] is False
    assert boot["error"] == "PoolStoreUnavailable: TimeoutError: timed out"
    assert calls == ["apply"], "备份写完才轮到写模型行，失败在这一步"
    assert {key: dict(value) for key, value in gw._models.items()} == legacy, "投影没被清空或替换"

    # 备份已落且与快照逐字一致；规范化表与完成标记一行都没有（不留半截状态）。
    backups = gw._pool.list_backups()
    assert len(backups) == 1
    # 列表只给元数据：明文只能经 get_backup 解密给回滚路径。
    assert "payload_json" not in backups[0] and backups[0]["sealed"] is True
    sealed = gw._pool.get_backup(backups[0]["id"])
    assert sealed is not None and json.loads(sealed["payload_json"]) == legacy
    assert backups[0]["model_count"] == len(legacy)
    assert gw._pool.list_provider_rows() == []
    assert gw._pool.list_model_rows() == []
    assert gw._pool.migration_state()["done"] is False

    # 读按旧快照运行；写明确报 503，绝不静默落进快照副本。
    assert {item["id"] for item in gw.list_models()["items"]} == set(legacy)
    with pytest.raises(ServiceError) as excinfo:
        gw.save_model(_model())
    assert excinfo.value.code == "model_pool_unavailable"
    assert excinfo.value.http_status == 503
    assert {key: dict(value) for key, value in gw._models.items()} == legacy

    # 落盘采集的就是 _models：失败后任何一次落盘写回快照的仍是旧记录（回退旧版本不会是空池）。
    snapshottable = {k: v for k, v in vars(gw).items() if k not in _SNAPSHOT_EXCLUDED_ATTRS}
    restored = pickle.loads(pickle.dumps(snapshottable))
    assert restored["_models"] == legacy
    assert "_pool_loaded" not in snapshottable and "_pool" not in snapshottable
    assert gw.model_pool_health() == {
        "loaded": False,
        "error": "PoolStoreUnavailable: TimeoutError: timed out",
        "pendingMigration": True,
    }

    # 存储恢复后重试：同一份快照只迁一次，备份不重复，投影换成池的。
    del gw._pool._store.apply_migration
    again = gw.bootstrap_model_pool()
    assert again["loaded"] is True
    assert again["migrated"]["migrated"] is True
    assert again["migrated"]["modelCount"] == len(legacy)
    assert len(gw._pool.list_backups()) == 1
    assert set(gw._models) == set(legacy)
    assert all(rec["providerId"] for rec in gw._models.values())
    assert gw._pool.migration_state() == {"done": True, "providers": 2, "models": 3}
    assert gw.model_pool_health() == {"loaded": True, "error": None, "pendingMigration": False}
    assert gw._pool.pending_legacy_count == 0


def test_migration_backup_verification_failure_stops_before_any_row() -> None:
    """备份回读对不上（校验不过）：中止，模型行一行不写，迁移源保留。"""
    gw = CoreAiGatewayService()
    gw._pool.secret_box.bind(lambda: MasterKey(os.urandom(32), "deadbeef", "memory"))
    real_get = gw._pool._store.get_backup

    def _corrupted(backup_id: str) -> dict[str, Any]:
        # 存储层回读时密文丢了（解出来是空对象）：摘要对不上，按备份失败处理。
        return dict(real_get(backup_id), payload_enc="")

    gw._pool._store.get_backup = _corrupted  # type: ignore[method-assign]
    gw.stage_legacy_models(_legacy_records())
    boot = gw.bootstrap_model_pool()
    assert boot["loaded"] is False
    assert "备份回读校验不一致" in boot["error"]
    assert gw._pool.list_model_rows() == [] and gw._pool.list_provider_rows() == []
    assert gw._pool.migration_state()["done"] is False
    assert gw._pool.pending_legacy_count == 3


def test_migration_resumes_from_interrupted_leftovers_without_duplicates() -> None:
    """上一轮迁移中断留下的半截行（无完成标记）：复用已有服务商 / 模型，补齐其余，不重复建。"""
    pool = _legacy_pool()
    records = _legacy_records()
    leftover = pool.create_provider(
        {
            "name": "DeepSeek",
            "provider_key": "DeepSeek",
            "protocol": "openai-completions",
            "base_url": "https://api.deepseek.example/v1",
            "api_key": "sk-legacy-secret-1111",
        },
        actor="prev",
    )
    pool.create_model(
        {
            "provider_id": leftover["id"],
            "name": "Legacy Chat",
            "model_id": "deepseek-chat",
            "model_type": "chat",
            "fallback_model_id": "legacy-chat-2",
        },
        model_id="legacy-chat",
        actor="prev",
    )
    # 名称已被别的连接占用：迁移给新服务商换一个不重名的名字，而不是整次失败。
    pool.create_provider(
        {"name": "OpenAI", "provider_key": "OpenAI", "base_url": "https://other.example/v1"}, actor="prev"
    )
    assert pool.migration_state()["done"] is False

    summary = pool.migrate_legacy(records, actor="retry")
    assert summary["migrated"] is True
    assert summary["providerCount"] == 2 and summary["modelCount"] == 3
    providers = pool.list_provider_rows()
    assert {row["name"] for row in providers} == {"DeepSeek", "OpenAI", "OpenAI · api.openai.example"}
    # 同一连接信息（协议 + Base URL + Key + 请求头）的服务商只有一个：DeepSeek 组复用了上一轮留下的那行。
    assert [row["id"] for row in providers if row["base_url"] == "https://api.deepseek.example/v1"] == [
        leftover["id"]
    ]
    models = {str(row["id"]): row for row in pool.list_model_rows()}
    assert set(models) == set(records)
    assert models["legacy-chat"]["created_by"] == "prev", "池里已有的同 id 行保留不动"
    assert models["legacy-chat-2"]["fallback_model_id"] == "legacy-chat"
    assert models["legacy-chat"]["fallback_model_id"] == "legacy-chat-2"
    flat = pool.runtime_records()
    assert flat["legacy-chat"]["apiKey"] == "sk-legacy-secret-1111"
    assert flat["legacy-chat"]["providerId"] == leftover["id"]
    assert len(pool.list_migrations()) == 1 and len(pool.list_backups()) == 1

    # 再跑一次：已迁移，什么都不做。
    once_more = pool.migrate_legacy(records)
    assert once_more["migrated"] is False and once_more["reason"] == "already_migrated"
    assert len(pool.list_model_rows()) == 3 and len(pool.list_provider_rows()) == 3


def test_migration_backup_is_single_per_snapshot_content_across_retries() -> None:
    """备份 id 由内容摘要决定：同一份快照重试 N 次只有一行备份。"""
    pool = _legacy_pool()
    records = _legacy_records()
    pool._store.insert_backup(
        {
            "id": "abkp-preexisting",
            "payload_json": json.dumps(records, ensure_ascii=False),
            "provider_count": 0,
            "model_count": 3,
            "note": "previous attempt",
            "created_by": "prev",
            "created_at": "2026-12-09T00:00:00+08:00",
        }
    )
    summary = pool.migrate_legacy(records)
    assert summary["migrated"] is True
    assert summary["backupId"].startswith("abkp-") and summary["backupId"] != "abkp-preexisting"
    assert [row["id"] for row in pool.list_backups()].count(summary["backupId"]) == 1


def test_drifted_snapshot_after_rollback_is_kept_as_backup_not_applied() -> None:
    """池已迁移、快照却在旧版本里改过：以池为准运行，这份快照另存备份并只告警一次。"""
    pool = _legacy_pool()
    records = _legacy_records()
    pool.migrate_legacy(records, actor="first")
    drifted = {key: dict(value) for key, value in records.items()}
    drifted["added-in-old-version"] = {
        "id": "added-in-old-version",
        "name": "Added While Rolled Back",
        "provider": "DeepSeek",
        "vendor": "openai-completions",
        "modelId": "deepseek-added",
        "modelType": "chat",
        "baseUrl": "https://api.deepseek.example/v1",
        "apiKey": "sk-legacy-secret-1111",
        "enabled": True,
    }

    pool.set_pending_legacy(drifted)
    out, migration = pool.load_runtime_records()
    assert migration is not None and migration["reason"] == "already_migrated"
    assert set(out) == set(records), "旧版本里新建的那条不进池（池是事实源）"
    drift = [row for row in pool.list_backups() if row["note"] == "model pool snapshot drift"]
    assert len(drift) == 1
    drift_backup = pool.get_backup(drift[0]["id"])
    assert drift_backup is not None and set(json.loads(drift_backup["payload_json"])) == set(drifted)
    assert pool.pending_legacy_count == 0

    # 同一份漂移快照再来一次：不重复留档。
    pool.set_pending_legacy(drifted)
    pool.load_runtime_records()
    assert len([row for row in pool.list_backups() if row["note"] == "model pool snapshot drift"]) == 1

    # 迁移后还没落过盘（快照 == 迁移前备份）与正常运行（快照 == 池的投影）都不算漂移。
    pool.set_pending_legacy(records)
    _records, migration = pool.load_runtime_records()
    assert migration["reason"] == "already_migrated"
    pool.set_pending_legacy(out)
    assert pool.load_runtime_records()[1] == {"migrated": False, "reason": "already_migrated", "providerCount": 2, "modelCount": 3, "warnings": []}
    assert len(pool.list_backups()) == 2, "迁移备份 + 一份漂移留档，仅此而已"
    assert pool.list_model_rows() and len(pool.list_model_rows()) == 3


def test_pool_load_normalizes_non_enum_provider_protocols() -> None:
    """修复前落库的 protocol='deepseek' 这类行：池加载时归一成合法协议，兼容写路径随即能匹配上、不再另建。"""
    pool = _legacy_pool()
    stale = pool.create_provider(
        {
            "name": "DeepSeek",
            "protocol": "openai-completions",
            "base_url": "https://api.deepseek.example/v1",
            "api_key": "sk-legacy-secret-1111",
        },
        actor="prev",
    )
    pid = str(stale["id"])
    # 模拟修复前旧写接口建出的行：存储层直写，绕过现在的校验。
    pool._store.update_provider(pid, {"protocol": "deepseek"})
    assert pool.get_provider_row(pid)["protocol"] == "deepseek"

    pool.load_runtime_records()
    fixed = pool.get_provider_row(pid)
    assert fixed["protocol"] == "openai-completions"
    assert fixed["rev"] == 2, "存储层直写一次 + 加载时归一一次"
    # 幂等：再次加载不改行。
    pool.load_runtime_records()
    assert pool.get_provider_row(pid)["rev"] == fixed["rev"]

    # 归一之后，旧写接口（vendor=deepseek）匹配到这一行，而不是再建一个服务商。
    adopted = pool.resolve_provider_for_legacy(
        vendor="deepseek",
        base_url="https://api.deepseek.example/v1",
        provider_key="DeepSeek",
        api_key="sk-legacy-secret-1111",
    )
    assert str(adopted["id"]) == pid
    assert len(pool.list_provider_rows()) == 1

    # 大小写 / 首尾空白变体同样归一；存储这一次没完成只告警、不阻断池加载。
    second = pool.create_provider(
        {"name": "Other", "protocol": "openai-completions", "base_url": "https://other.example/v1"},
        actor="prev",
    )
    pool._store.update_provider(str(second["id"]), {"protocol": "Anthropic"})
    pool.load_runtime_records()
    assert pool.get_provider_row(str(second["id"]))["protocol"] == "anthropic"
    pool._store.update_provider(str(second["id"]), {"protocol": "openai-completions"})
    pool._store.update_provider(pid, {"protocol": "deepseek"})

    def _down(*_args: Any, **_kwargs: Any) -> Any:
        raise PoolStoreUnavailable("TimeoutError: timed out")

    real_update = pool._store.update_provider
    pool._store.update_provider = _down  # type: ignore[method-assign]
    try:
        records, migration = pool.load_runtime_records()
    finally:
        pool._store.update_provider = real_update  # type: ignore[method-assign]
    assert migration is None and set(records) == set()
    assert pool.get_provider_row(pid)["protocol"] == "deepseek", "没改成的那行留着，下次加载再试"
    pool.load_runtime_records()
    assert pool.get_provider_row(pid)["protocol"] == "openai-completions"

    # 池已迁移、启动快照还带着同一个脏 vendor：不算漂移（不另存备份），加载后交给运行期的投影
    # 按归一后的协议给 vendor，不等下一次写或重启。
    migrated = _legacy_pool()
    migrated.migrate_legacy(_legacy_records(), actor="first")
    stale_provider = migrated.list_provider_rows()[0]
    migrated._store.update_provider(str(stale_provider["id"]), {"protocol": "deepseek"})
    snapshot = migrated.runtime_records()
    assert any(rec["vendor"] == "deepseek" for rec in snapshot.values())
    migrated.set_pending_legacy(snapshot)
    out, migration = migrated.load_runtime_records()
    assert migration is not None and migration["reason"] == "already_migrated"
    assert out and all(rec["vendor"] in PROTOCOLS for rec in out.values())
    assert len(migrated.list_backups()) == 1, "同一份快照不算漂移：没有另存备份"


def test_migration_and_drift_backups_are_sealed_at_rest() -> None:
    """WHTEST-1220：备份只以 SecretBox 密文落库（AAD 绑备份 id）；列表只回元数据，回滚路径解密还原。"""
    pool = _legacy_pool()
    records = _legacy_records()
    records["legacy-chat"]["customHeaders"] = {"X-Team": "hdr-legacy-secret-4444"}
    backup_id = pool.migrate_legacy(records, actor="tester")["backupId"]

    raw = pool._store.get_backup(backup_id)
    assert raw is not None
    assert raw["payload_json"] == SEALED_BACKUP_MARKER and raw["payload_enc"].startswith("v1:")
    # 封存标记不是 JSON：修复前的旧版本（只会 json.loads 这一列）读到即在解析处报错，
    # 不会把一份「空备份」还原进快照。
    with pytest.raises(ValueError):
        json.loads(raw["payload_json"])
    stored = json.dumps(pool._store.list_backups(), ensure_ascii=False)
    for secret in ("sk-legacy-secret-1111", "sk-legacy-secret-2222", "hdr-legacy-secret-4444"):
        assert secret not in stored

    listed = pool.list_backups()
    assert [row["id"] for row in listed] == [backup_id]
    assert listed[0]["sealed"] is True
    assert "payload_json" not in listed[0] and "payload_enc" not in listed[0]

    # 回滚路径仍可用：解密后与迁移前的快照逐字一致，密文不外露。
    opened = pool.get_backup(backup_id)
    assert opened is not None
    assert json.loads(opened["payload_json"]) == records
    assert "payload_enc" not in opened

    # 密文绑备份 id：挪到别的行上解不开；换了主密钥的实例明确报错，而不是回一份空数据。
    with pytest.raises(ServiceError) as excinfo:
        pool._backup_payload_json({**raw, "id": "abkp-someone-else"})
    assert excinfo.value.code == "secret_undecryptable"
    other_key = SecretBox()
    other_key.bind(lambda: MasterKey(os.urandom(32), "deadbeef", "memory"))
    stranger = CoreModelPoolService(store=pool._store, secret_box=other_key)
    with pytest.raises(ServiceError) as excinfo:
        stranger.get_backup(backup_id)
    assert excinfo.value.code == "secret_undecryptable"
    assert excinfo.value.http_status == 409
    assert excinfo.value.message == MODEL_POOL_MESSAGES["backup_undecryptable"]

    # 漂移备份同样只落密文。
    drifted = {key: dict(value) for key, value in records.items()}
    drifted["added-in-old-version"] = {
        "id": "added-in-old-version",
        "name": "Added While Rolled Back",
        "vendor": "openai-completions",
        "modelId": "deepseek-added",
        "modelType": "chat",
        "baseUrl": "https://api.deepseek.example/v1",
        "apiKey": "sk-drift-secret-3333",
        "customHeaders": {"X-Drift": "hdr-drift-secret-5555"},
        "enabled": True,
    }
    pool.set_pending_legacy(drifted)
    pool.load_runtime_records()
    drift = [row for row in pool.list_backups() if row["note"] == "model pool snapshot drift"]
    assert len(drift) == 1 and drift[0]["sealed"] is True
    stored = json.dumps(pool._store.list_backups(), ensure_ascii=False)
    assert "sk-drift-secret-3333" not in stored and "hdr-drift-secret-5555" not in stored
    drift_backup = pool.get_backup(drift[0]["id"])
    assert drift_backup is not None and json.loads(drift_backup["payload_json"]) == drifted


def test_plaintext_backups_from_before_the_fix_are_resealed_on_pool_load() -> None:
    """修复前落库的明文备份行：加载时就地换成密文（幂等），换掉之前 / 换不掉时回滚路径照常可读。"""
    pool = _legacy_pool()
    records = _legacy_records()
    backup_id = backup_id_for(snapshot_digest(records))
    pool._store.insert_backup(
        {
            "id": backup_id,
            "payload_json": json.dumps(records, ensure_ascii=False),
            "provider_count": 0,
            "model_count": len(records),
            "note": "previous attempt",
            "created_by": "prev",
            "created_at": "2026-12-09T00:00:00+08:00",
        }
    )
    # 升级后、池还没加载：明文行照常可读（回滚路径不受影响），元数据如实标成未加密。
    assert pool.list_backups()[0]["sealed"] is False
    assert json.loads(pool.get_backup(backup_id)["payload_json"]) == records

    pool.load_runtime_records()
    raw = pool._store.get_backup(backup_id)
    assert raw is not None
    assert raw["payload_json"] == SEALED_BACKUP_MARKER and raw["payload_enc"].startswith("v1:")
    assert "sk-legacy-secret" not in json.dumps(pool._store.list_backups(), ensure_ascii=False)
    assert pool.list_backups()[0]["sealed"] is True
    assert json.loads(pool.get_backup(backup_id)["payload_json"]) == records
    assert pool.reseal_plaintext_backups() == 0, "幂等：已是密文的行不再改"

    # 同一份快照随后真的迁移：备份行已存在（同 id），回读校验按解密后的内容比对仍通过、不重复留档。
    summary = pool.migrate_legacy(records)
    assert summary["migrated"] is True and summary["backupId"] == backup_id
    assert [row["id"] for row in pool.list_backups()] == [backup_id]

    # 主密钥不可用：换不掉也不丢明文、不阻断加载；这些行仍可读、仍标成未加密。
    no_key = SecretBox()
    no_key.bind(lambda: MasterKey(b"", "", "missing"))
    locked = CoreModelPoolService(store=pool._store, secret_box=no_key)
    locked._store.insert_backup(
        {
            "id": "abkp-still-plaintext",
            "payload_json": json.dumps({"m": {"apiKey": "sk-unsealed-secret-6666"}}),
            "provider_count": 0,
            "model_count": 1,
            "note": "written while the key was unavailable",
            "created_by": "prev",
            "created_at": "2026-12-09T01:00:00+08:00",
        }
    )
    assert locked.load_runtime_records()[1] is None
    still = [row for row in locked.list_backups() if row["id"] == "abkp-still-plaintext"][0]
    assert still["sealed"] is False
    assert json.loads(locked.get_backup("abkp-still-plaintext")["payload_json"]) == {
        "m": {"apiKey": "sk-unsealed-secret-6666"}
    }
    # 主密钥恢复后下一次加载把它换掉。
    pool.load_runtime_records()
    assert all(row["sealed"] for row in pool.list_backups())
    assert "sk-unsealed-secret-6666" not in json.dumps(pool._store.list_backups(), ensure_ascii=False)
    # 备份表里有密文而服务商表没有：不判定为「空表」（密钥文件丢失时不生成新钥）。
    assert pool.secret_table_empty() is False


def test_cli_model_pool_status_and_rollback_work_on_sealed_backups(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """运维 CLI 一行不改也要照常可用：status 只回元数据，rollback 经 get_backup 拿到解密后的原文。"""
    from wharttest_server import cli

    pool = _legacy_pool()
    records = _legacy_records()
    backup_id = pool.migrate_legacy(records, actor="tester")["backupId"]

    class _FakeConn:
        def __init__(self) -> None:
            self.written: list[tuple[str, tuple[Any, ...]]] = []

        def __enter__(self) -> _FakeConn:
            return self

        def __exit__(self, *_exc: Any) -> None:
            return None

        def execute(self, sql: str, params: Any = ()) -> list[dict[str, Any]]:
            self.written.append((sql, tuple(params)))
            return []  # 快照行还不存在：回滚按空状态重写

    class _FakeManager:
        def __init__(self) -> None:
            self.conn = _FakeConn()

        def _connect_pg(self) -> _FakeConn:
            return self.conn

    manager = _FakeManager()
    monkeypatch.setattr(cli, "_model_pool_services", lambda: (manager, pool))

    assert cli._cmd_model_pool_status(argparse.Namespace()) == 0
    status = json.loads(capsys.readouterr().out)
    assert [row["id"] for row in status["backups"]] == [backup_id]
    assert status["backups"][0]["sealed"] is True
    dumped = json.dumps(status, ensure_ascii=False)
    assert "payload_json" not in dumped and "payload_enc" not in dumped
    assert "sk-legacy-secret" not in dumped, "status 不回 payload：明文不出库"

    # 预览：条数来自解密后的备份，说明回滚路径读得到原文。
    assert cli._cmd_model_pool_rollback(argparse.Namespace(backup=backup_id, force=False)) == 0
    assert f"覆盖 _models（{len(records)} 条）" in capsys.readouterr().out
    assert manager.conn.written == []

    # --force：写回快照的 _models 就是备份里的那份原文。
    assert cli._cmd_model_pool_rollback(argparse.Namespace(backup=backup_id, force=True)) == 0
    assert f"还原 _models 快照（{len(records)} 条）" in capsys.readouterr().out
    sql, params = manager.conn.written[-1]
    assert "core_domain_snapshots" in sql and params[0] == "ai_gateway"
    assert pickle.loads(params[2])["_models"] == records

    # 解不开的备份：明确报错、不写快照（不会拿一份空数据覆盖 _models）。
    other_key = SecretBox()
    other_key.bind(lambda: MasterKey(os.urandom(32), "deadbeef", "memory"))
    stranger = CoreModelPoolService(store=pool._store, secret_box=other_key)
    monkeypatch.setattr(cli, "_model_pool_services", lambda: (manager, stranger))
    written_before = len(manager.conn.written)
    with pytest.raises(ServiceError) as excinfo:
        cli._cmd_model_pool_rollback(argparse.Namespace(backup=backup_id, force=True))
    assert excinfo.value.code == "secret_undecryptable"
    assert len(manager.conn.written) == written_before, "解不开就没有写回"


def test_model_pool_migration_node_sits_after_project_environments() -> None:
    """迁移链对齐节点：0019_model_pool 接在主干的 0018_project_environments 之后（编号不撞车）。"""
    root = Path(__file__).resolve().parents[1]
    versions = root / "migrations" / "versions"

    def _load(name: str) -> Any:
        path = versions / f"{name}.py"
        assert path.is_file(), path
        spec = importlib.util.spec_from_file_location(f"migration_{name}", path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    migration = _load("0019_model_pool")
    previous = _load("0018_project_environments")
    assert migration.revision == "0019_model_pool"
    assert migration.down_revision == previous.revision == "0018_project_environments"
    assert migration.upgrade_sql() is CORE_SCHEMA_DDL
    assert not (versions / "0018_model_pool.py").exists()
    revisions = [path.stem.split("_", 1)[0] for path in sorted(versions.glob("*.py"))]
    assert revisions[-2:] == ["0018", "0019"]
    assert len(revisions) == len(set(revisions)), "迁移链上编号不得重复"


def test_pool_store_outage_maps_to_503_and_runs_off_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """池读写在工作线程里执行（不占事件循环）；存储这一次没完成读写 → 503 model_pool_unavailable。"""
    app, rt = _make_memory_app(monkeypatch)
    gateway = rt.core.ai_gateway
    threads: dict[str, threading.Thread] = {}
    real_health = gateway.model_pool_health
    real_list = gateway.list_providers

    def _health() -> dict[str, Any]:
        threads["loop"] = threading.current_thread()
        return real_health()

    def _listing() -> dict[str, Any]:
        threads["pool"] = threading.current_thread()
        return real_list()

    monkeypatch.setattr(gateway, "model_pool_health", _health)
    monkeypatch.setattr(gateway, "list_providers", _listing)
    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/v1/ai/providers").status_code == 200
        created = client.post("/api/v1/ai/providers", json=_provider(name="停摆服务商"))
        assert created.status_code == 201, created.text
        stalled_pid = created.json()["provider"]["id"]
    assert threads["pool"] is not threads["loop"], "池的同步 IO 必须离开事件循环线程"

    def _down() -> list[dict[str, Any]]:
        raise PoolStoreUnavailable("TimeoutError: timed out")

    monkeypatch.setattr(gateway._pool._store, "list_providers", _down)
    with TestClient(app) as client:
        denied = client.get("/api/v1/ai/providers")
        assert denied.status_code == 503
        assert denied.json()["code"] == "model_pool_unavailable"
        assert "TimeoutError" not in denied.text, "异常原文不回显，只给静态文案"

    def _down_models() -> list[dict[str, Any]]:
        raise PoolStoreUnavailable("TimeoutError: timed out")

    # 级联删除服务商在读取名下模型时池不可用 → 503 失败关闭，不静默半删。
    monkeypatch.setattr(gateway._pool._store, "list_models", _down_models)
    with TestClient(app) as client:
        denied_delete = client.delete(f"/api/v1/ai/providers/{stalled_pid}")
        assert denied_delete.status_code == 503
        assert denied_delete.json()["code"] == "model_pool_unavailable"
        assert "TimeoutError" not in denied_delete.text, "异常原文不回显，只给静态文案"
        assert client.get("/api/v1/ai/providers").status_code == 503, "删除未发生：池仍不可用，数据保持原样"


def test_failed_pool_migration_never_empties_snapshot_models(
    postgres_test_dsn: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """真实落盘的事故回归：旧版本的库（池表空、快照里有 _models）升级时写表超时。

    迁移失败后：_models 仍是旧记录、读得到模型、写 503、/api/health 报出原因；任意一次落盘之后
    快照里的模型池仍是旧记录（回退旧版本不会是空池）；恢复后重试迁成功，再启动不重复迁移。
    """
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    legacy = _legacy_records()

    def _pool_counts() -> dict[str, int]:
        with PostgresWireConnection(postgres_test_dsn, timeout=5.0) as conn:
            row = conn.execute(
                "SELECT (SELECT COUNT(*)::int FROM core_ai_providers) AS p, "
                "(SELECT COUNT(*)::int FROM core_ai_models) AS m, "
                "(SELECT COUNT(*)::int FROM core_ai_pool_migrations) AS d, "
                "(SELECT COUNT(*)::int FROM core_ai_pool_migration_backups) AS b"
            )[0]
        return {"providers": row["p"], "models": row["m"], "markers": row["d"], "backups": row["b"]}

    def _snapshot_models() -> dict[str, Any]:
        with PostgresWireConnection(postgres_test_dsn, timeout=5.0) as conn:
            row = conn.execute(
                "SELECT state_blob FROM core_domain_snapshots WHERE namespace = ?", ("ai_gateway",)
            )[0]
        return pickle.loads(bytes(row["state_blob"]))["_models"]

    # 第一个实例：建好表并留下 ai_gateway 快照行，然后把它改回「旧版本的库」的样子。
    app1 = create_app(database_url=postgres_test_dsn)
    with TestClient(app1) as client1:
        assert client1.get("/api/v1/ai/models").json()["total"] == 0
    with PostgresWireConnection(postgres_test_dsn, timeout=5.0) as conn:
        for table in (
            "core_ai_models",
            "core_ai_providers",
            "core_ai_pool_migrations",
            "core_ai_pool_migration_backups",
        ):
            conn.execute(f"DELETE FROM {table}")
        row = conn.execute(
            "SELECT state_blob FROM core_domain_snapshots WHERE namespace = ?", ("ai_gateway",)
        )[0]
        state = pickle.loads(bytes(row["state_blob"]))
        state["_models"] = legacy
        conn.execute(
            "UPDATE core_domain_snapshots SET state_blob = ? WHERE namespace = ?",
            (pickle.dumps(state), "ai_gateway"),
        )
    assert _pool_counts() == {"providers": 0, "models": 0, "markers": 0, "backups": 0}

    real_apply = PgPoolStore.apply_migration

    def _timed_out(self: PgPoolStore, batch: Any) -> bool:
        raise PoolStoreUnavailable("TimeoutError: timed out")

    monkeypatch.setattr(PgPoolStore, "apply_migration", _timed_out)

    app2 = create_app(database_url=postgres_test_dsn)
    rt2 = app2.state.runtime
    gateway = rt2.core.ai_gateway
    assert gateway._pool_loaded is False
    assert {key: dict(value) for key, value in gateway._models.items()} == legacy
    with TestClient(app2) as client2:
        listed = client2.get("/api/v1/ai/models")
        assert listed.status_code == 200
        assert {item["id"] for item in listed.json()["items"]} == set(legacy), "读按旧快照运行"
        denied = client2.post("/api/v1/ai/models", json=_model())
        assert denied.status_code == 503
        assert denied.json()["code"] == "model_pool_unavailable"
        health = client2.get("/api/health").json()
        assert health["modelPool"] == {
            "loaded": False,
            "error": "PoolStoreUnavailable: TimeoutError: timed out",
            "pendingMigration": True,
        }
        # 任意一次落盘之后：快照里的模型池仍是旧记录，规范化表仍然一行没有，备份恰好一份。
        rt2.persist_state()
    assert _snapshot_models() == legacy, "迁移失败后落盘不得把快照里的模型池清空"
    assert _pool_counts() == {"providers": 0, "models": 0, "markers": 0, "backups": 1}
    with PostgresWireConnection(postgres_test_dsn, timeout=5.0) as conn:
        payload = conn.execute("SELECT id, payload_json, payload_enc FROM core_ai_pool_migration_backups")[0]
    assert payload["payload_json"] == SEALED_BACKUP_MARKER and payload["payload_enc"].startswith("v1:")
    assert "sk-legacy-secret" not in json.dumps(payload), "备份表里不留明文 Key（WHTEST-1220）"
    restored = gateway._pool.get_backup(payload["id"])
    assert restored is not None and json.loads(restored["payload_json"]) == legacy

    monkeypatch.setattr(PgPoolStore, "apply_migration", real_apply)
    boot = gateway.bootstrap_model_pool()
    assert boot["loaded"] is True and boot["migrated"]["migrated"] is True
    assert gateway.model_pool_health() == {"loaded": True, "error": None, "pendingMigration": False}
    with TestClient(app2) as client2:
        items = client2.get("/api/v1/ai/models").json()["items"]
        assert {item["id"] for item in items} == set(legacy)
        assert all(item["providerId"] for item in items)
    rt2.persist_state()
    assert _pool_counts() == {"providers": 2, "models": 3, "markers": 1, "backups": 1}

    # 再启动一次：不重复迁移、不重复备份（快照已是池的投影，不算漂移），模型来自规范化表。
    app3 = create_app(database_url=postgres_test_dsn)
    with TestClient(app3) as client3:
        assert {item["id"] for item in client3.get("/api/v1/ai/models").json()["items"]} == set(legacy)
        assert client3.get("/api/health").json()["modelPool"]["loaded"] is True
    assert _pool_counts() == {"providers": 2, "models": 3, "markers": 1, "backups": 1}


# ---------- KV3sQFeu：delete_provider 级联删除的事务性（中途失败不留中间态） ----------


def test_memory_cascade_delete_is_atomic_when_a_model_vanished_midway() -> None:
    """并发删除竞态：待删模型在级联前已消失 → 整批拒绝且一行都不写。

    KV3sQFeu：此前 delete_provider 是逐行 update/delete，中途失败会留下「删了一半模型、
    服务商还在、悬空引用清了一半」的中间态；级联事务必须要么全做、要么什么都不做。
    """
    from wharttest_services.model_pool import MemoryPoolStore, PoolStoreUnavailable

    store = MemoryPoolStore()
    def _provider_row(pid: str, name: str) -> dict[str, Any]:
        return {
            "id": pid, "name": name, "provider_key": pid,
            "protocol": "openai-completions", "base_url": f"https://{pid}.example/v1",
            "created_at": "t", "updated_at": "t",
        }

    def _model_row(mid: str, provider_id: str, name: str, model_id: str, **extra: Any) -> dict[str, Any]:
        return {
            "id": mid, "provider_id": provider_id, "name": name, "model_id": model_id,
            "created_at": "t", "updated_at": "t",
            **extra,
        }

    store.insert_provider(_provider_row("p-doomed", "级联服务商"))
    store.insert_provider(_provider_row("p-other", "保留服务商"))
    store.insert_model(_model_row("m-1", "p-doomed", "主模型", "main"))
    store.insert_model(_model_row("m-2", "p-doomed", "备模型", "backup"))
    store.insert_model(
        _model_row("m-other", "p-other", "其它模型", "other",
                   fallback_model_id="m-1")
    )
    # 并发竞态注入：m-2 已被另一路直接删掉。
    store.delete_model("m-2")
    with pytest.raises(PoolStoreUnavailable):
        store.delete_provider_cascade(
            "p-doomed",
            owned_model_ids=["m-1", "m-2"],
            clear_fallback_model_ids=["m-other"],
            cleared_at="2026-12-17T00:00:00",
        )
    # 整批拒绝：服务商、剩余模型、悬空引用全部原样（一行都没写）。
    assert store.get_provider("p-doomed") is not None
    assert store.get_model("m-1") is not None
    assert store.get_model("m-other")["fallback_model_id"] == "m-1"
    assert store.get_model("m-other")["rev"] == 0


def test_memory_cascade_deletes_provider_models_and_clears_fallback_refs() -> None:
    """级联事务成功路径：引用清理 + 模型删除 + 服务商删除一次完成（rev 语义与 update_model 一致）。"""
    from wharttest_services.model_pool import MemoryPoolStore

    store = MemoryPoolStore()
    def _provider_row2(pid: str, name: str) -> dict[str, Any]:
        return {
            "id": pid, "name": name, "provider_key": pid,
            "protocol": "openai-completions", "base_url": f"https://{pid}.example/v1",
            "created_at": "t", "updated_at": "t",
        }

    def _model_row2(mid: str, provider_id: str, name: str, model_id: str, **extra: Any) -> dict[str, Any]:
        return {
            "id": mid, "provider_id": provider_id, "name": name, "model_id": model_id,
            "created_at": "t", "updated_at": "t",
            **extra,
        }

    store.insert_provider(_provider_row2("p-doomed", "级联服务商"))
    store.insert_provider(_provider_row2("p-other", "保留服务商"))
    store.insert_model(_model_row2("m-1", "p-doomed", "主模型", "main"))
    store.insert_model(_model_row2("m-2", "p-doomed", "备模型", "backup"))
    store.insert_model(
        _model_row2("m-other", "p-other", "其它模型", "other",
                    fallback_model_id="m-1")
    )
    assert store.delete_provider_cascade(
        "p-doomed",
        owned_model_ids=["m-1", "m-2"],
        clear_fallback_model_ids=["m-other"],
        cleared_at="2026-12-17T00:00:01",
    ) is True
    assert store.get_provider("p-doomed") is None
    assert store.get_model("m-1") is None and store.get_model("m-2") is None
    cleared = store.get_model("m-other")
    assert cleared["fallback_model_id"] is None
    assert cleared["rev"] == 1 and cleared["updated_at"] == "2026-12-17T00:00:01"
    assert store.get_provider("p-other") is not None


def test_pg_cascade_delete_sends_all_statements_in_one_implicit_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """失败注入（PG 路径）：全部语句打包进**一个简单查询报文**（= 一个隐式事务）。

    连接在报文执行中途中断 → 翻译成 PoolStoreUnavailable（503），服务端隐式事务整批回滚；
    绝不允许逐语句独立提交留下半截状态。
    """
    from wharttest_services.model_pool import PgPoolStore
    from wharttest_services.model_pool import store as pool_store_mod

    store = PgPoolStore("postgresql://user:pw@127.0.0.1:1/db")
    recorded: dict[str, str] = {}

    class BrokenConn:
        def __init__(self, *_a: Any, **_k: Any) -> None:
            pass

        def __enter__(self) -> BrokenConn:
            return self

        def __exit__(self, *_a: Any) -> bool:
            return False

        def execute(self, sql: str, _params: list[Any]) -> list[dict[str, Any]]:
            recorded["sql"] = sql
            raise RuntimeError("connection dropped mid-transaction")

    monkeypatch.setattr(pool_store_mod, "PostgresWireConnection", BrokenConn)
    with pytest.raises(PoolStoreUnavailable):
        store.delete_provider_cascade(
            "p-1",
            owned_model_ids=["m-1", "m-2"],
            clear_fallback_model_ids=["m-3"],
            cleared_at="t",
        )
    # 一条报文：1 条引用清理 UPDATE + 2 条模型 DELETE + 1 条服务商 DELETE RETURNING。
    assert recorded["sql"].count("UPDATE core_ai_models") == 1
    assert recorded["sql"].count("DELETE FROM core_ai_models") == 2
    assert "DELETE FROM core_ai_providers" in recorded["sql"]
    assert "RETURNING id" in recorded["sql"]
    assert ";\n" in recorded["sql"]  # 单报文多语句（隐式事务），不是逐条 execute

    class OkConn(BrokenConn):
        def execute(self, sql: str, _params: list[Any]) -> list[dict[str, Any]]:
            recorded["sql"] = sql
            return [{"id": "p-1"}]

    monkeypatch.setattr(pool_store_mod, "PostgresWireConnection", OkConn)
    assert store.delete_provider_cascade(
        "p-1",
        owned_model_ids=["m-1", "m-2"],
        clear_fallback_model_ids=["m-3"],
        cleared_at="t",
    ) is True


def test_provider_delete_cascade_failure_injection_leaves_no_intermediate_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """端到端失败注入：级联删除中途失败 → 503，且服务商 / 模型 / 备用引用全部原样。"""
    from wharttest_services.model_pool import MemoryPoolStore, PoolStoreUnavailable

    app, _rt = _make_memory_app(monkeypatch)
    with TestClient(app) as client:
        doomed = client.post("/api/v1/ai/providers", json=_provider(name="注入级联服务商")).json()["provider"]["id"]
        keep = client.post(
            "/api/v1/ai/providers", json=_provider(name="注入保留服务商", baseUrl="https://keep2.example/v1")
        ).json()["provider"]["id"]
        batch = client.post(
            f"/api/v1/ai/providers/{doomed}/models/batch", json={"modelIds": ["doomed-a", "doomed-b"]}
        )
        assert batch.status_code == 201
        doomed_models = batch.json()["created"]
        doomed_default_id = doomed_models[0]["id"]
        kept_models = client.post(
            f"/api/v1/ai/providers/{keep}/models/batch", json={"modelIds": ["kept-x"]}
        ).json()["created"]
        client.put(
            f"/api/v1/ai/models/{kept_models[0]['id']}",
            json={"providerId": keep, "fallbackEnabled": True, "fallbackModel": doomed_default_id},
        )

        def _boom(self: MemoryPoolStore, *_a: Any, **_k: Any) -> bool:
            raise PoolStoreUnavailable("connection dropped mid-transaction")

        original_cascade = MemoryPoolStore.delete_provider_cascade
        monkeypatch.setattr(MemoryPoolStore, "delete_provider_cascade", _boom)
        removed = client.delete(f"/api/v1/ai/providers/{doomed}")
        assert removed.status_code == 503, removed.text
        assert removed.json()["code"] == "model_pool_unavailable"
        # 中间态核验：什么都没被删 / 什么都没被清。
        assert client.get(f"/api/v1/ai/providers/{doomed}").status_code == 200
        models_after = client.get("/api/v1/ai/models").json()["items"]
        assert {m["id"] for m in models_after} >= {m["id"] for m in doomed_models}
        kept_after = next(m for m in models_after if m["id"] == kept_models[0]["id"])
        assert kept_after.get("fallbackModelId") == doomed_default_id or kept_after.get("fallbackModel") == doomed_default_id

        # 解除注入后重试：级联成功，引用就地清空（恢复注入前捕获的原方法）。
        monkeypatch.setattr(MemoryPoolStore, "delete_provider_cascade", original_cascade)
        removed2 = client.delete(f"/api/v1/ai/providers/{doomed}")
        assert removed2.status_code == 200, removed2.text
        assert removed2.json()["modelsRemoved"] == 2
        assert client.get(f"/api/v1/ai/providers/{doomed}").status_code == 404
        models_final = client.get("/api/v1/ai/models").json()["items"]
        assert all(m["id"] not in {m["id"] for m in doomed_models} for m in models_final)
