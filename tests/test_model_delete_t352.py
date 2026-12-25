"""模型删除整链路的回归用例（T352）。

覆盖：删除成功（列表少一条）、未知 id 404、默认模型确定性转移、删除后重建 runtime
仍不存在（PostgreSQL 落盘）、权限不足被拒。
"""

from __future__ import annotations

import pickle

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_server.app import create_app
from wharttest_server.asgi_client import AsgiTestClient
from wharttest_server.runtime import PlatformRuntime
from wharttest_services.pg_driver import PostgresWireConnection


def _create(client: AsgiTestClient, payload: dict) -> dict:
    res = client.post("/api/v1/ai/models", json=payload)
    assert res.status_code == 200, res.text
    return res.json()


def _model_payload(model_id: str, name: str, model_type: str = "chat", enabled: bool = True) -> dict:
    return {
        "id": model_id,
        "name": name,
        "provider": "DeepSeek",
        # 每条记录一个上游 modelId：模型的唯一性按「服务商 × 模型 ID」判（WHTEST-1242），同一服务商下不能重复。
        "modelId": f"deepseek-{model_id}",
        "modelType": model_type,
        "baseUrl": "https://api.deepseek.com/v1",
        "enabled": enabled,
    }


def test_delete_model_removes_record_and_transfers_default() -> None:
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        chat_a = _create(client, _model_payload("t352-chat-a", "T352 对话 A"))
        chat_b = _create(client, _model_payload("t352-chat-b", "T352 对话 B"))
        chat_disabled = _create(client, _model_payload("t352-chat-off", "T352 停用", enabled=False))
        embed = _create(client, _model_payload("t352-embed", "T352 向量", model_type="embedding"))
        assert chat_a["isDefault"] is True  # 首个同类型模型自动成为默认
        assert chat_b["isDefault"] is False
        assert embed["isDefault"] is True
        assert chat_disabled["isDefault"] is False

        res = client.delete("/api/v1/ai/models/t352-chat-a")
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["deleted"] == "t352-chat-a"
        assert body["name"] == "T352 对话 A"
        assert body["modelType"] == "chat"
        assert body["wasDefault"] is True
        # 确定性地提升同类型"下一个已启用"模型：跳过停用的 model-...off，选中 B。
        assert body["promotedDefaultModel"] == "T352 对话 B"
        assert body["defaultChatModel"] == "T352 对话 B"
        assert body["defaultEmbeddingModel"] == "T352 向量"
        assert body["remainingTotal"] == 3

        # 列表少一条，默认标记只落在新默认模型上
        pool = client.get("/api/v1/ai/models").json()
        assert [m["id"] for m in pool["items"]] == ["t352-chat-b", "t352-chat-off", "t352-embed"]
        assert pool["total"] == 3
        assert pool["defaultChatModel"] == "T352 对话 B"
        assert [m["id"] for m in pool["items"] if m["isDefault"]] == ["t352-chat-b", "t352-embed"]
        # 对话链路仍然只认默认模型：删掉默认项后立刻解析到提升后的新默认。
        assert rt.core.ai_gateway.resolve_chat_model()["id"] == "t352-chat-b"

        # 再删向量模型默认项：同类型已无模型 -> 该类型默认清空，不跨类型顶替
        embed_del = client.delete("/api/v1/ai/models/t352-embed")
        assert embed_del.status_code == 200, embed_del.text
        assert embed_del.json()["wasDefault"] is True
        assert embed_del.json()["promotedDefaultModel"] == ""
        assert embed_del.json()["defaultEmbeddingModel"] == ""
        assert embed_del.json()["defaultChatModel"] == "T352 对话 B"
        assert embed_del.json()["remainingTotal"] == 2

        # 已删除的 id 再删一次：404（与 test 接口同口径）
        again = client.delete("/api/v1/ai/models/t352-embed")
        assert again.status_code == 404
        assert again.json()["code"] == "model_not_found"


def test_delete_model_requires_write_permission() -> None:
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        _create(client, _model_payload("t352-guard", "T352 受保护模型"))
        viewer = client.post("/api/role", json={"role": "viewer"})
        assert viewer.status_code == 200, viewer.text

        denied = client.delete("/api/v1/ai/models/t352-guard")
        assert denied.status_code == 403
        assert denied.json()["code"] == "permission_denied"
        # WHTEST-1076：viewer 读模型池 likewise 被拒；模型是否仍在改由 admin 复核。
        assert client.get("/api/v1/ai/models").status_code == 403

        admin = client.post("/api/role", json={"role": "admin"})
        assert admin.status_code == 200
        # 被拒后模型仍在
        assert [m["id"] for m in client.get("/api/v1/ai/models").json()["items"]] == ["t352-guard"]
        assert client.delete("/api/v1/ai/models/t352-guard").status_code == 200


@pytest.mark.asyncio
async def test_deleted_model_stays_deleted_after_runtime_rebuild(postgres_test_dsn: str) -> None:
    """PostgreSQL 落盘：删除请求成功后快照里就没有该模型，重启也不会复活。"""
    app1 = create_app(database_url=postgres_test_dsn)
    async with AsyncClient(transport=ASGITransport(app=app1), base_url="http://test") as client1:
        keep = await client1.post("/api/v1/ai/models", json=_model_payload("t352-keep", "T352 保留"))
        assert keep.status_code == 200, keep.text
        temp = await client1.post("/api/v1/ai/models", json=_model_payload("t352-temp", "T352 临时"))
        assert temp.status_code == 200, temp.text
        assert keep.json()["isDefault"] is True

        deleted = await client1.delete("/api/v1/ai/models/t352-temp")
        assert deleted.status_code == 200, deleted.text
        assert deleted.json()["remainingTotal"] == 1
        assert deleted.json()["defaultChatModel"] == "T352 保留"

        # 直接读库：ai_gateway 快照里已经不含被删模型（落库口径 = rt.persist_state）
        with PostgresWireConnection(postgres_test_dsn) as conn:
            rows = conn.execute(
                "SELECT state_blob FROM core_domain_snapshots WHERE namespace = 'ai_gateway'"
            )
        assert rows, "ai_gateway 快照缺失：删除没有被持久化"
        blob = rows[0]["state_blob"]
        state = pickle.loads(blob if isinstance(blob, bytes) else bytes(blob))
        assert "t352-temp" not in state["_models"]
        assert "t352-keep" in state["_models"]

    # 重建 runtime（等价进程重启）：被删模型不再出现，默认模型仍是保留的那个
    app2 = create_app(database_url=postgres_test_dsn)
    async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as client2:
        pool = (await client2.get("/api/v1/ai/models")).json()
        assert [m["id"] for m in pool["items"]] == ["t352-keep"]
        assert pool["total"] == 1
        assert pool["defaultChatModel"] == "T352 保留"
        gone = await client2.delete("/api/v1/ai/models/t352-temp")
        assert gone.status_code == 404
