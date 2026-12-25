"""Phase 1 验收测试：不可删主会话、PG 长期记忆隔离与 AgentScope AgenticMemoryMiddleware 接线。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from wharttest_ai.memory_middleware import (
    MemoryListInput,
    MemoryReadInput,
    PgMemoryBackend,
    WHartTestAgenticMemoryMiddleware,
    build_memory_tools,
)
from wharttest_contracts import ServiceError
from wharttest_server.app import create_app
from wharttest_services.memory import CoreAgentMemoryService, PgAgentMemoryStore


def _login(client: TestClient, email: str, password: str) -> None:
    resp = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


def _chat_completion(
    message: dict[str, Any], *, finish_reason: str = "stop"
) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-mem-test",
            "object": "chat.completion",
            "created": 1,
            "model": "gpt-mem-test",
            "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 24, "total_tokens": 144},
        },
    )


def test_main_session_is_unique_pinned_and_undeletable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=True)

    with TestClient(app) as admin_client, TestClient(app) as user_client:
        _login(admin_client, "admin@admin.com", "123456")

        # 1. 幂等获取/创建主会话
        r1 = admin_client.get("/api/v1/chat/main-session")
        assert r1.status_code == 200, r1.text
        main1 = r1.json()
        assert main1["kind"] == "main"
        assert main1["deletable"] is False
        assert main1["id"].startswith("main-")

        r2 = admin_client.get("/api/v1/chat/main-session")
        assert r2.status_code == 200
        assert r2.json()["id"] == main1["id"]

        # 2. 新建普通专题会话后，主会话依然稳居列表首位
        topic = admin_client.post("/api/v1/chat/sessions", json={"title": "临时排查"}).json()
        listed = admin_client.get("/api/v1/chat/sessions", params={"ensureMain": "true"}).json()
        ids = [s["id"] for s in listed["items"]]
        assert ids[0] == main1["id"]
        assert topic["id"] in ids

        # 3. 尝试删除主会话被服务端 fail-closed 拒绝 (400 main_session_protected)
        r_del_main = admin_client.delete(f"/api/v1/chat/sessions/{main1['id']}")
        assert r_del_main.status_code == 400
        assert r_del_main.json()["code"] == "main_session_protected"

        # 4. 普通专题会话可正常删除
        r_del_topic = admin_client.delete(f"/api/v1/chat/sessions/{topic['id']}")
        assert r_del_topic.status_code == 200

        # 5. 其他用户拥有各自独立的主会话，互不可见
        role = admin_client.post(
            "/api/v1/roles",
            json={
                "name": "只读成员",
                "code": "mem_viewer",
                "dataScope": "本项目",
                "permissions": ["project.view"],
                "assignable": True,
            },
        ).json()
        admin_client.post(
            "/api/v1/users/invite",
            json={
                "email": "bob.main@example.com",
                "displayName": "Bob",
                "role": role["id"],
                "initialPassword": "UserPass@12345",
            },
        )
        _login(user_client, "bob.main@example.com", "UserPass@12345")
        bob_main = user_client.get("/api/v1/chat/main-session").json()
        assert bob_main["kind"] == "main"
        assert bob_main["id"] != main1["id"]
        assert user_client.get(f"/api/v1/chat/sessions/{main1['id']}").status_code == 404


def test_long_term_memory_crud_isolation_rbac_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-943：记忆严格按用户隔离——同项目成员（哪怕有 project.write）也看不到对方的任何记忆。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=True)

    with TestClient(app) as admin, TestClient(app) as viewer:
        _login(admin, "admin@admin.com", "123456")
        # 邀请一个同时拥有 project.view + project.write 的成员并加入项目：
        # 旧版「项目共享记忆」靠 project.write 共享给同项目成员，现在有该权限也不能共享。
        role = admin.post(
            "/api/v1/roles",
            json={
                "name": "记忆隔离",
                "code": "mem_iso",
                "dataScope": "本项目",
                "permissions": ["project.view", "project.write"],
                "assignable": True,
            },
        ).json()
        bob = admin.post(
            "/api/v1/users/invite",
            json={
                "email": "bob.mem@example.com",
                "displayName": "Bob",
                "role": role["id"],
                "initialPassword": "UserPass@12345",
            },
        ).json()
        bob_uid = bob["id"]
        proj = admin.post(
            "/api/v1/projects",
            json={
                "key": "memproj",
                "name": "记忆项目",
                "lead": "段先生",
                "members": [{"userId": bob_uid, "name": "Bob", "role": "member"}],
            },
        ).json()
        pid = proj["id"]

        # 1. 管理员创建个人记忆
        u_mem = admin.post(
            "/api/v1/chat/memories",
            json={
                "title": "回复风格",
                "content": "结论先行，简洁直接，默认中文。",
                "description": "每次回答问题前先确认用户的表达偏好",
                "memType": "feedback",
                "filename": "user_style.md",
                "pinned": True,
            },
        )
        assert u_mem.status_code == 200, u_mem.text
        u_mem_data = u_mem.json()
        assert u_mem_data["scope"] == "user"
        assert u_mem_data["pinned"] is True

        # 旧客户端若仍带 scope=project / projectId：忽略，一律落到本人名下，不会共享
        legacy_shared = admin.post(
            "/api/v1/chat/memories",
            json={
                "title": "订单幂等规范",
                "content": "所有订单写接口必须校验 Idempotency-Key。",
                "description": "评审订单接口或生成用例前读取",
                "memType": "project",
                "scope": "project",
                "projectId": pid,
                "filename": "order_idempotency.md",
            },
        )
        assert legacy_shared.status_code == 200, legacy_shared.text
        assert legacy_shared.json()["scope"] == "user"
        p_mem_id = legacy_shared.json()["id"]

        # 2. 路径穿越与保留文件名 MEMORY.md 均被拒绝
        for bad_name in ("../escape.md", "sub/a.md", "MEMORY.md", "memory.md"):
            bad = admin.post(
                "/api/v1/chat/memories",
                json={"title": "bad", "content": "x", "filename": bad_name},
            )
            assert bad.status_code == 400, (bad_name, bad.text)

        # 3. MEMORY.md 预览只含本人记忆，全部挂在 user/ 下、不再出现 project/ 虚拟目录
        md = admin.get("/api/v1/chat/memories/markdown").json()
        assert "结论先行，简洁直接" in md["markdown"]
        assert "user/order_idempotency.md" in md["markdown"]
        assert "project/" not in md["markdown"]

        # 4. 同项目成员（有 project.write）：列表里完全没有管理员的任何记忆
        _login(viewer, "bob.mem@example.com", "UserPass@12345")
        bob_list = viewer.get("/api/v1/chat/memories").json()
        bob_ids = {item["id"] for item in bob_list["items"]}
        assert u_mem_data["id"] not in bob_ids
        assert p_mem_id not in bob_ids

        # 成员可写自己的个人记忆
        bob_own = viewer.post(
            "/api/v1/chat/memories",
            json={"title": "Bob 习惯", "content": "喜欢表格对比"},
        )
        assert bob_own.status_code == 200

        # 按 id 越权读/改/固定/删他人记忆 → 404（不泄露存在性），对方记忆原封不动
        assert viewer.put(f"/api/v1/chat/memories/{p_mem_id}", json={"content": "篡改"}).status_code == 404
        assert viewer.post(f"/api/v1/chat/memories/{p_mem_id}/pin").status_code == 404
        assert viewer.delete(f"/api/v1/chat/memories/{p_mem_id}").status_code == 404
        admin_ids = {item["id"] for item in admin.get("/api/v1/chat/memories").json()["items"]}
        assert p_mem_id in admin_ids
        assert bob_own.json()["id"] not in admin_ids

        # 5. auto-memory 偏好按用户独立持久化
        assert viewer.post("/api/v1/chat/memories/auto-memory", json={"enabled": False}).json() == {
            "autoMemory": False
        }
        assert viewer.get("/api/v1/chat/memories").json()["autoMemory"] is False
        assert admin.get("/api/v1/chat/memories").json()["autoMemory"] is True


@pytest.mark.asyncio
async def test_agentic_memory_middleware_end_to_end_with_mock_llm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """端到端验证：AgentScope AgenticMemoryMiddleware 注入 MEMORY.md、自动召回话题记忆并执行 wharttest__memory_upsert。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=False)

    captured_requests: list[dict[str, Any]] = []

    def _llm_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_requests.append(body)
        msgs = body.get("messages") or []
        tool_msgs = [m for m in msgs if m.get("role") == "tool"]

        if not tool_msgs:
            # 第一次响应：模型主动调用 wharttest__memory_upsert 记住用户的新工作习惯
            return _chat_completion(
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_mem_1",
                            "type": "function",
                            "function": {
                                "name": "wharttest__memory_upsert",
                                "arguments": json.dumps(
                                    {
                                        "title": "晨报输出偏好",
                                        "content": "每天早上的巡检晨报按「高风险阻塞 → 版本变更 → 待确认事项」三段输出。",
                                        "description": "生成巡检晨报或版本汇总前读取",
                                        "memType": "feedback",
                                        "filename": "morning_report_habit.md",
                                        "pinned": True,
                                    },
                                    ensure_ascii=False,
                                ),
                            },
                        }
                    ],
                },
                finish_reason="tool_calls",
            )
        return _chat_completion(
            {"role": "assistant", "content": "好的，已经把你的晨报输出习惯记入长期记忆了。"}
        )

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_llm_handler))
    rt = app.state.runtime
    rt.agent_runner._http_client_factory = lambda: mock_client

    # 预先写入一条已有个人偏好 + 一条未固定的话题记忆，验证本轮对话能读到它们
    rt.core.agent_memory.upsert_memory(
        tenant_id="t-1",
        user_id="u-admin",
        title="沟通风格",
        content="回答保持简洁直接，不堆砌客套话。",
        description="所有回复遵循简洁风格",
        mem_type="user",
        filename="comm_style.md",
        pinned=True,
    )
    rt.core.agent_memory.upsert_memory(
        tenant_id="t-1",
        user_id="u-admin",
        title="性能压测基线",
        content="压测接口 P99 延迟阈值固定为 200ms。",
        description="讨论性能压测与延迟阈值时必须读取",
        mem_type="reference",
        filename="perf_baseline.md",
        pinned=False,
    )

    from httpx import ASGITransport, AsyncClient

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 注册一个模拟聊天模型
        r_model = await client.post(
            "/api/v1/ai/models",
            json={
                "id": "m-mem-e2e",
                "name": "m-mem-e2e",
                "provider": "OpenAI",
                "vendor": "openai-completions",
                "modelId": "gpt-mem-test",
                "modelType": "chat",
                "baseUrl": "https://mock.memory.local/v1",
                "apiKey": "sk-mock-memory-key",
                "enabled": True,
                "isDefault": True,
                "stream": False,
                "supportsTools": True,
            },
        )
        assert r_model.status_code == 200, r_model.text

        # 预设一个全局垂直提示词「测试用例助手」，验证主会话不会被其劫持，而普通专题会话仍正常使用它
        rt.core.chat._prompts = [
            {
                "id": "p-tc",
                "name": "测试用例助手",
                "type": "case",
                "desc": "基于需求生成用例",
                "content": "你是垂直测试用例助手，只负责写测试用例。",
                "isDefault": True,
                "enabled": True,
                "updated": "刚刚",
                "tokens": 0.5,
            }
        ]
        rt.core.chat._active_prompt_id = "p-tc"

        main_sess = (await client.get("/api/v1/chat/main-session")).json()
        ctx_main = (await client.get("/api/v1/chat/context", params={"session_id": main_sess["id"]})).json()
        sys_main = next(g for g in ctx_main["groups"] if g["id"] == "sys")
        assert sys_main["items"][0]["name"] == "主会话助手"

        topic_sess = (await client.post("/api/v1/chat/sessions", json={"title": "专题用例"})).json()
        ctx_topic = (await client.get("/api/v1/chat/context", params={"session_id": topic_sess["id"]})).json()
        sys_topic = next(g for g in ctx_topic["groups"] if g["id"] == "sys")
        assert sys_topic["items"][0]["name"] == "测试用例助手"

        r_send = await client.post(
            f"/api/v1/chat/sessions/{main_sess['id']}/messages",
            json={
                "content": "记住：以后早上给我发巡检晨报时按三段输出，另外性能压测基线别忘了。",
                "model": "m-mem-e2e",
            },
        )
        assert r_send.status_code == 200, r_send.text
        data = r_send.json()
        assert data["assistantMessage"]["realLlm"] is True
        assert "记入长期记忆" in data["assistantMessage"]["content"]
        # 验证工具在默认「写操作需审批」策略下自动执行，不打断记忆落库
        tool_cards = data["assistantMessage"].get("toolCalls") or []
        assert any(c.get("tool") == "wharttest__memory_upsert" and c.get("status") == "done" for c in tool_cards)

        # 验证发给大模型的首轮请求里：
        # 1) system prompt 含有受控工具说明 + MEMORY.md（内联固定习惯 + 索引条目）
        # 2) 自动召回命中未固定的「性能压测基线」正文（单轮无竞态）
        # 3) 不包含任何宿主机 Write / Bash 工具，只包含受控 wharttest__memory_* 工具
        first_req = captured_requests[0]
        sys_text = "\n".join(str(m.get("content") or "") for m in first_req["messages"] if m.get("role") == "system")
        all_first_text = "\n".join(str(m.get("content") or "") for m in first_req["messages"])
        assert "常驻主智能体" in sys_text
        assert "垂直测试用例助手" not in sys_text
        assert "wharttest__memory_upsert" in sys_text
        assert "回答保持简洁直接" in sys_text
        assert "user/perf_baseline.md" in sys_text
        assert "P99 延迟阈值固定为 200ms" in all_first_text

        tool_names = {t["function"]["name"] for t in (first_req.get("tools") or [])}
        assert {
            "wharttest__memory_list",
            "wharttest__memory_read",
            "wharttest__memory_upsert",
            "wharttest__memory_delete",
        }.issubset(tool_names)
        assert "Write" not in tool_names
        assert "Bash" not in tool_names

        # 验证新写入的记忆已真实落库并出现在记忆列表与 MEMORY.md 中
        mems = (await client.get("/api/v1/chat/memories")).json()
        filenames = {m["filename"] for m in mems["items"]}
        assert "morning_report_habit.md" in filenames

        md_resp = (await client.get("/api/v1/chat/memories/markdown")).json()
        assert "高风险阻塞 → 版本变更 → 待确认事项" in md_resp["markdown"]


@pytest.mark.asyncio
async def test_pg_memory_backend_blocks_host_filesystem_and_shell() -> None:
    svc = CoreAgentMemoryService()
    backend = PgMemoryBackend(memory_service=svc, tenant_id="t-1", user_id="u-1")
    with pytest.raises(PermissionError):
        await backend.exec_shell("ls -la")
    with pytest.raises(PermissionError):
        await backend.write_file("/memory/user/hack.md", b"nope")
    with pytest.raises(PermissionError):
        await backend.delete_path("/memory/user/hack.md")

    # 校验构建出的工具与中间件实例均能正常初始化
    mw = WHartTestAgenticMemoryMiddleware(memory_service=svc, tenant_id="t-1", user_id="u-1")
    assert mw is not None
    tools = build_memory_tools(memory_service=svc, tenant_id="t-1", user_id="u-1")
    assert len(tools) == 4


_LEGACY_PROJECT_ROW = {
    "id": "mem-legacy-project",
    "tenant_id": "t-1",
    "scope_type": "project",
    "scope_id": "p-legacy",
    "filename": "legacy_shared.md",
    "mem_type": "project",
    "title": "历史项目共享",
    "description": "",
    "content": "旧的项目共享记忆正文",
    "source": "项目记忆",
    "pinned": 1,
    "recalls": 0,
    "expires_at": None,
    "created_by": "u-admin",
    "created_at": "2026-01-01T00:00:00+00:00",
    "updated_at": "2026-01-01T00:00:00+00:00",
}


@pytest.mark.asyncio
async def test_legacy_project_scope_memories_invisible_and_rehomed_on_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-943/1059：升级前的「项目共享记忆」行对任何用户不可见，启动期幂等迁回作者个人名下（内容不丢）。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=False)
    rt = app.state.runtime
    svc = rt.core.agent_memory

    own = svc.upsert_memory(
        tenant_id="t-1",
        user_id="u-admin",
        title="本人偏好",
        content="先给结论再展开细节。",
        mem_type="user",
        filename="own_pref.md",
        pinned=True,
    )
    # 模拟升级前遗留的项目共享记忆行（绕过服务层直接写存储）
    svc._store.upsert_row(dict(_LEGACY_PROJECT_ROW))

    # 服务层：管理员也看不到这条记忆，按 id 读为 404、MEMORY.md 不包含
    assert [r["id"] for r in svc.list_scope_rows(tenant_id="t-1", user_id="u-admin")] == [own["id"]]
    assert "旧的项目共享记忆正文" not in svc.render_memory_md(tenant_id="t-1", user_id="u-admin")
    with pytest.raises(ServiceError) as exc_info:
        svc.get_memory_by_id(tenant_id="t-1", user_id="u-admin", mem_id="mem-legacy-project")
    assert exc_info.value.code == "memory_not_found"

    # 中间件虚拟文件系统：不再认 project/ 目录，只列本人文件
    backend = PgMemoryBackend(memory_service=svc, tenant_id="t-1", user_id="u-admin")
    assert await backend.file_exists("/memory/project/legacy_shared.md") is False
    with pytest.raises(FileNotFoundError):
        await backend.read_file("/memory/project/legacy_shared.md")
    assert await backend.list_dir("/memory") == ["/memory/MEMORY.md", "/memory/user/own_pref.md"]

    # 受控记忆工具：list / read（含 project/ 路径与 id）均拿不到历史项目行
    tools = {t.name: t for t in build_memory_tools(memory_service=svc, tenant_id="t-1", user_id="u-admin")}
    listed = json.loads(await tools["wharttest__memory_list"].handler(MemoryListInput()))
    assert [item["id"] for item in listed["items"]] == [own["id"]]
    assert listed["items"][0]["filename"] == "user/own_pref.md"
    read_by_path = json.loads(
        await tools["wharttest__memory_read"].handler(MemoryReadInput(filename="project/legacy_shared.md"))
    )
    assert read_by_path["ok"] is False and read_by_path["error"] == "memory_not_found"
    read_by_id = json.loads(
        await tools["wharttest__memory_read"].handler(MemoryReadInput(id="mem-legacy-project"))
    )
    assert read_by_id["ok"] is False and read_by_id["error"] == "memory_not_found"

    # 启动期迁移：TestClient lifespan → rt.start() → migrate_project_scope_to_authors_async +
    # purge_non_user_scope_async（WHTEST-1059：迁回作者个人名下而非物理删除；幂等）
    with TestClient(app):
        assert svc.migrate_project_scope_to_authors() == 0
        assert svc.purge_non_user_scope() == 0
    rows = svc.list_scope_rows(tenant_id="t-1", user_id="u-admin")
    assert {r["filename"] for r in rows} == {"own_pref.md", "legacy_shared.md"}
    rehomed = next(r for r in rows if r["filename"] == "legacy_shared.md")
    assert rehomed["id"] != "mem-legacy-project", "迁移生成新 id，原 project 行已被清理"
    assert rehomed["content"] == "旧的项目共享记忆正文"
    assert rehomed["pinned"] == 1
    assert (rehomed["scope_type"], rehomed["scope_id"]) == ("user", "u-admin")
    assert own["id"] in {r["id"] for r in rows}
    assert {r["scope_type"] for r in svc._store._rows} == {"user"}
    assert svc.purge_non_user_scope() == 0


def test_pg_agent_memory_store_roundtrip_and_fail_closed(postgres_test_dsn: str) -> None:
    """真实 PostgreSQL 16 落盘与不可达 fail-closed 503 测试。"""
    from wharttest_services.persistence import DatabasePersistenceManager

    pm = DatabasePersistenceManager(database_url=postgres_test_dsn)
    assert pm.enabled and pm.backend == "postgresql"

    svc = CoreAgentMemoryService()
    svc.bind_persistence(pm)

    created = svc.upsert_memory(
        tenant_id="t-1",
        user_id="u-pg",
        title="PG 持久化偏好",
        content="优先使用规范化表持久化长期记忆。",
        description="架构评审前读取",
        mem_type="feedback",
        filename="pg_pref.md",
        pinned=True,
    )
    assert created["filename"] == "pg_pref.md"

    # WHTEST-943：历史「项目共享记忆」行由 purge_non_user_scope 幂等清理，本人记忆不受影响
    pg_store = svc._store
    stamp = created["updatedAt"]
    pg_store.upsert_row(
        {
            "id": "mem-pg-legacy-project",
            "tenant_id": "t-1",
            "scope_type": "project",
            "scope_id": "p-legacy-pg",
            "filename": "legacy_shared.md",
            "mem_type": "project",
            "title": "历史项目共享",
            "description": "",
            "content": "旧的项目共享记忆",
            "source": "项目记忆",
            "pinned": 0,
            "recalls": 0,
            "expires_at": None,
            "created_by": "u-pg",
            "created_at": stamp,
            "updated_at": stamp,
        }
    )
    assert svc.purge_non_user_scope() == 1
    assert svc.purge_non_user_scope() == 0

    # 重建新服务实例从 PG 读回，验证不依赖内存/pickle
    svc2 = CoreAgentMemoryService()
    svc2.bind_persistence(pm)
    listed = svc2.list_memories(tenant_id="t-1", user_id="u-pg")
    assert listed["total"] == 1
    assert listed["items"][0]["title"] == "PG 持久化偏好"
    assert listed["items"][0]["pinned"] is True

    svc2.set_auto_memory("t-1", "u-pg", False)
    assert svc2.get_auto_memory("t-1", "u-pg") is False

    # 主会话自定义提示词在 PG 持久化且不覆盖 auto_memory 偏好
    default_mp = svc2.get_main_prompt("t-1", "u-pg")
    assert default_mp["id"] == "p-main-session"
    assert default_mp["customized"] is False
    assert "常驻主智能体" in default_mp["content"]

    saved_mp = svc2.set_main_prompt(
        "t-1",
        "u-pg",
        {
            "name": "研发效率管家",
            "desc": "聚焦架构评审与测试协同",
            "content": "你是我的研发效率管家，回答先给结论再列风险。",
        },
    )
    assert saved_mp["customized"] is True
    assert saved_mp["name"] == "研发效率管家"

    svc3 = CoreAgentMemoryService()
    svc3.bind_persistence(pm)
    loaded_mp = svc3.get_main_prompt("t-1", "u-pg")
    assert loaded_mp["customized"] is True
    assert loaded_mp["name"] == "研发效率管家"
    assert "先给结论再列风险" in loaded_mp["content"]
    assert svc3.get_auto_memory("t-1", "u-pg") is False

    restored_mp = svc3.reset_main_prompt("t-1", "u-pg")
    assert restored_mp["customized"] is False
    assert restored_mp["name"] == "主会话助手"
    assert "常驻主智能体" in restored_mp["content"]

    # PG 不可达时 fail-closed 抛 503，不静默回落内存
    bad_svc = CoreAgentMemoryService(
        store=PgAgentMemoryStore("postgresql://wharttest:wharttest@127.0.0.1:1/wharttest", connect_timeout=0.3)
    )
    with pytest.raises(Exception) as exc_info:
        bad_svc.list_memories(tenant_id="t-1", user_id="u-pg")
    assert getattr(exc_info.value, "http_status", None) == 503


@pytest.mark.asyncio
async def test_main_session_prompt_view_edit_reset_isolation_and_runtime_wiring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """用户可查看、编辑、恢复默认主会话提示词，每用户隔离，删除受保护，且实时作用于对话与上下文。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime
    captured_requests: list[dict[str, Any]] = []

    def _llm_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            body = json.loads(request.content.decode("utf-8"))
            captured_requests.append(body)
            return _chat_completion(
                {"role": "assistant", "content": "已按你的自定义主会话提示词回复。"}
            )
        return httpx.Response(404)

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_llm_handler))
    rt.agent_runner._http_client_factory = lambda: mock_client

    transport_app = httpx.ASGITransport(app=app)
    async with (
        httpx.AsyncClient(transport=transport_app, base_url="http://test") as admin,
        httpx.AsyncClient(transport=transport_app, base_url="http://test") as viewer,
    ):
        r_login = await admin.post(
            "/api/v1/auth/login",
            json={"email": "admin@admin.com", "password": "123456"},
        )
        assert r_login.status_code == 200, r_login.text

        r_model = await admin.post(
            "/api/v1/ai/models",
            json={
                "id": "m-mp-test",
                "name": "Main Prompt Mock",
                "provider": "OpenAI",
                "vendor": "openai-completions",
                "modelId": "mock-mp",
                "modelType": "chat",
                "baseUrl": "https://mock.wharttest.local/v1",
                "apiKey": "sk-mock-mp",
                "enabled": True,
                "isDefault": True,
                "stream": False,
                "supportsTools": True,
            },
        )
        assert r_model.status_code == 200, r_model.text

        # 1. GET /api/v1/chat/prompts 返回 mainPrompt 默认正文
        r_list = await admin.get("/api/v1/chat/prompts")
        assert r_list.status_code == 200
        prompts_data = r_list.json()
        mp = prompts_data["mainPrompt"]
        assert mp["id"] == "p-main-session"
        assert mp["isMain"] is True
        assert mp["customized"] is False
        assert "常驻主智能体" in mp["content"]

        # 2. 编辑主会话提示词（PUT /api/v1/chat/prompts/p-main-session）
        r_put = await admin.put(
            "/api/v1/chat/prompts/p-main-session",
            json={
                "name": "我的研发拍档",
                "desc": "自定义主会话人设",
                "content": "你是我的专属研发拍档，所有回答用【拍档摘要】开头，当前项目 {{project_name}}。",
            },
        )
        assert r_put.status_code == 200, r_put.text
        updated_mp = r_put.json()
        assert updated_mp["name"] == "我的研发拍档"
        assert updated_mp["customized"] is True
        assert "【拍档摘要】" in updated_mp["content"]

        # 3. 删除主会话提示词被 fail-closed 拦截
        r_del = await admin.delete("/api/v1/chat/prompts/p-main-session")
        assert r_del.status_code == 400
        assert r_del.json()["code"] == "main_prompt_protected"

        # 4. 上下文窗口与主会话真实对话回合均实时使用自定义提示词
        main_sess = (await admin.get("/api/v1/chat/main-session")).json()
        ctx_main = (
            await admin.get("/api/v1/chat/context", params={"session_id": main_sess["id"]})
        ).json()
        sys_main = next(g for g in ctx_main["groups"] if g["id"] == "sys")
        assert sys_main["items"][0]["name"] == "我的研发拍档"
        assert "已自定义" in sys_main["items"][0]["desc"]

        r_send = await admin.post(
            f"/api/v1/chat/sessions/{main_sess['id']}/messages",
            json={"content": "你好", "model": "m-mp-test"},
        )
        assert r_send.status_code == 200, r_send.text
        sys_text = "\n".join(
            str(m.get("content") or "")
            for m in captured_requests[0]["messages"]
            if m.get("role") == "system"
        )
        assert "你是我的专属研发拍档" in sys_text
        assert "【拍档摘要】" in sys_text

        # 5. 用户隔离：只读成员（project.view）看不到管理员自定义，且可独立编辑自己的主会话提示词
        role = (
            await admin.post(
                "/api/v1/roles",
                json={
                    "name": "提示词只读成员",
                    "code": "mp_viewer",
                    "dataScope": "本项目",
                    "permissions": ["project.view"],
                    "assignable": True,
                },
            )
        ).json()
        r_inv = await admin.post(
            "/api/v1/users/invite",
            json={
                "email": "viewer.mp@example.com",
                "displayName": "Viewer MP",
                "role": role["id"],
                "initialPassword": "UserPass@12345",
            },
        )
        assert r_inv.status_code == 200, r_inv.text
        r_vlogin = await viewer.post(
            "/api/v1/auth/login",
            json={"email": "viewer.mp@example.com", "password": "UserPass@12345"},
        )
        assert r_vlogin.status_code == 200, r_vlogin.text

        r_list_v = await viewer.get("/api/v1/chat/prompts")
        assert r_list_v.status_code == 200
        assert r_list_v.json()["mainPrompt"]["customized"] is False
        assert r_list_v.json()["mainPrompt"]["name"] == "主会话助手"

        r_put_v = await viewer.put(
            "/api/v1/chat/prompts/p-main-session",
            json={"name": "测试只读助手", "content": "以只读成员视角总结项目信息。"},
        )
        assert r_put_v.status_code == 200, r_put_v.text
        assert r_put_v.json()["name"] == "测试只读助手"

        # 管理员的提示词不受影响
        assert (await admin.get("/api/v1/chat/prompts")).json()["mainPrompt"]["name"] == "我的研发拍档"

        # 6. 恢复默认（POST /api/v1/chat/prompts/p-main-session/reset）
        r_reset = await admin.post("/api/v1/chat/prompts/p-main-session/reset")
        assert r_reset.status_code == 200
        reset_mp = r_reset.json()
        assert reset_mp["customized"] is False
        assert reset_mp["name"] == "主会话助手"
        assert "常驻主智能体" in reset_mp["content"]

        ctx_after = (
            await admin.get("/api/v1/chat/context", params={"session_id": main_sess["id"]})
        ).json()
        sys_after = next(g for g in ctx_after["groups"] if g["id"] == "sys")
        assert sys_after["items"][0]["name"] == "主会话助手"


@pytest.mark.asyncio
async def test_main_session_harness_auto_memory_post_turn_and_pre_compact(tmp_path, monkeypatch):
    """验证主会话 Harness 自动记忆沉淀（回合后后台沉淀 + 压缩前兜底沉淀 + 防凭据泄露 + SSE 广播）。"""
    import httpx
    from httpx import ASGITransport, AsyncClient
    from wharttest_server.chat_memory_harness import (
        await_background_memory_tasks,
        should_trigger_post_turn_consolidation,
    )

    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=False)
    rt = app.state.runtime
    rt.core.chat._context_groups = []
    rt.core.chat._memories = []

    consolidator_prompts: list[str] = []
    consolidator_reply_queue: list[str] = []

    def _extract_msg_text(msg: dict) -> str:
        raw = msg.get("content")
        if isinstance(raw, list):
            return "\n".join(
                str(part.get("text") or "") for part in raw if isinstance(part, dict)
            )
        return str(raw or "")

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            body = json.loads(request.content.decode("utf-8"))
            sys_text = "\n".join(
                _extract_msg_text(m)
                for m in (body.get("messages") or [])
                if m.get("role") == "system"
            )
            user_text = "\n".join(
                _extract_msg_text(m)
                for m in (body.get("messages") or [])
                if m.get("role") == "user"
            )
            if "Harness Memory Consolidator" in sys_text:
                consolidator_prompts.append(user_text)
                reply = consolidator_reply_queue.pop(0) if consolidator_reply_queue else '{"items":[]}'
            elif "对话上下文压缩助手" in sys_text:
                reply = "早期摘要：已完成订单与支付回归口径确认。"
            else:
                reply = "好的，已按你的要求处理。"
            return httpx.Response(
                200,
                json={
                    "id": f"chatcmpl-harness-{len(consolidator_prompts)}",
                    "object": "chat.completion",
                    "created": 1730000500,
                    "model": "mock-harness",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {"role": "assistant", "content": reply},
                        }
                    ],
                    "usage": {"prompt_tokens": 80, "completion_tokens": 20, "total_tokens": 100},
                },
            )
        return httpx.Response(404)

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    rt.agent_runner._http_client_factory = lambda: mock_client

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r_model = await client.post(
            "/api/v1/ai/models",
            json={
                "id": "m-harness",
                "name": "m-harness",
                "provider": "OpenAI",
                "vendor": "openai-completions",
                "modelId": "mock-harness",
                "modelType": "chat",
                "contextWindow": "32K",
                "baseUrl": "https://mock.harness.local/v1",
                "apiKey": "sk-mock-harness",
                "enabled": True,
                "isDefault": True,
                "stream": False,
                "supportsTools": True,
            },
        )
        assert r_model.status_code == 200, r_model.text

        main_sess = (await client.get("/api/v1/chat/main-session")).json()
        tenant_id = rt.core.identity.current_tenant_id
        user_id = rt.core.identity.current_user_id
        live_stream = rt.chat_events.subscribe(tenant_id, user_id, heartbeat_seconds=2.0)
        connected_line = await anext(live_stream)
        assert '"connected"' in connected_line

        try:
            # 1. 回合后偏好信号触发后台沉淀：自动剥离 user/ 前缀，并 fail-closed 拦截疑似密钥条目
            consolidator_reply_queue.append(
                json.dumps(
                    {
                        "items": [
                            {
                                "memType": "feedback",
                                "title": "测试用例默认格式",
                                "description": "生成或评审测试用例时读取",
                                "content": "默认按 P0/P1/P2 分级，并以 Markdown 表格输出。",
                                "filename": "user/case_output_format.md",
                            },
                            {
                                "memType": "reference",
                                "title": "疑似泄露的密钥",
                                "description": "不应被保存",
                                "content": "api_key=sk-live1234567890abcdefghij",
                                "filename": "leaked_secret.md",
                            },
                        ]
                    },
                    ensure_ascii=False,
                )
            )
            r1 = await client.post(
                f"/api/v1/chat/sessions/{main_sess['id']}/messages",
                json={
                    "content": "以后给我出测试用例都默认按 P0/P1/P2 分级，并且用 Markdown 表格输出",
                    "model": "m-harness",
                },
            )
            assert r1.status_code == 200, r1.text
            await await_background_memory_tasks(rt)

            assert len(consolidator_prompts) == 1
            mems = (await client.get("/api/v1/chat/memories")).json()["items"]
            assert len(mems) == 1
            assert mems[0]["filename"] == "case_output_format.md"
            assert mems[0]["source"] == "主会话自动沉淀"
            assert "Markdown 表格" in mems[0]["content"]
            assert not any("sk-live" in str(m.get("content") or "") for m in mems)

            # 校验 SSE 推送了 memories_updated 事件
            evt1_line = await anext(live_stream)
            evt1 = json.loads(evt1_line.removeprefix("data:").strip())
            assert evt1["type"] == "memories_updated"
            assert evt1["source"] == "post_turn"
            assert evt1["count"] == 1

            # 2. 单轮纯寒暄跳过不浪费调用；任何实质性对话（无需说“记住/以后”）首轮即触发高召回沉淀
            consolidator_reply_queue.append('{"items":[]}')
            await client.post(
                f"/api/v1/chat/sessions/{main_sess['id']}/messages",
                json={"content": "你好", "model": "m-harness"},
            )
            await await_background_memory_tasks(rt)
            assert len(consolidator_prompts) == 1  # 单轮纯寒暄跳过

            await client.post(
                f"/api/v1/chat/sessions/{main_sess['id']}/messages",
                json={"content": "顺便问下，今天北京天气怎么样？", "model": "m-harness"},
            )
            await await_background_memory_tasks(rt)
            assert len(consolidator_prompts) == 2
            assert "<existing_memories>" in consolidator_prompts[1]
            assert "case_output_format.md" in consolidator_prompts[1]
            assert len((await client.get("/api/v1/chat/memories")).json()["items"]) == 1

            # 3. 关闭 autoMemory 后，即使带强烈偏好信号也不会触发后台沉淀
            r_auto_off = await client.post("/api/v1/chat/memories/auto-memory", json={"enabled": False})
            assert r_auto_off.status_code == 200
            await client.post(
                f"/api/v1/chat/sessions/{main_sess['id']}/messages",
                json={"content": "以后回复一律控制在三句话以内", "model": "m-harness"},
            )
            await await_background_memory_tasks(rt)
            assert len(consolidator_prompts) == 2

            # 4. 重新开启 autoMemory + 压缩前兜底沉淀（Pre-Compaction Memory Flush）
            r_auto_on = await client.post("/api/v1/chat/memories/auto-memory", json={"enabled": True})
            assert r_auto_on.status_code == 200
            raw_main = next(s for s in rt.core.chat._sessions if s["id"] == main_sess["id"])
            base_idx = len(raw_main["messages"])
            raw_main["memoryConsolidatedUpTo"] = base_idx
            for i in range(12):
                raw_main["messages"].append(
                    {
                        "id": f"msg-pre-{i + 1:02d}",
                        "role": "user" if i % 2 == 0 else "assistant",
                        "sender": "我" if i % 2 == 0 else "助手",
                        "time": "11:00",
                        "content": f"历史轮次 {i + 1}：支付结算模块回归前必须核对幂等与对账表。",
                    }
                )
            raw_main["messageCount"] = len(raw_main["messages"])

            consolidator_reply_queue.append(
                json.dumps(
                    {
                        "items": [
                            {
                                "memType": "user",
                                "title": "支付回归必查项",
                                "description": "涉及支付结算模块测试或回归时读取",
                                "content": "支付结算模块回归前必须核对幂等键与对账表一致性。",
                                "filename": "payment_regression_rule.md",
                            }
                        ]
                    },
                    ensure_ascii=False,
                )
            )
            r_comp = await client.post(
                "/api/v1/chat/context/compress-history",
                params={"session_id": main_sess["id"], "model": "m-harness"},
            )
            assert r_comp.status_code == 200, r_comp.text
            assert len(consolidator_prompts) == 3
            mems_after_compact = (await client.get("/api/v1/chat/memories")).json()["items"]
            assert any(
                m["filename"] == "payment_regression_rule.md" and m["source"] == "主会话压缩沉淀"
                for m in mems_after_compact
            )
            evt2_line = await anext(live_stream)
            evt2 = json.loads(evt2_line.removeprefix("data:").strip())
            assert evt2["type"] == "memories_updated"
            assert evt2["source"] == "pre_compact"

            # 5. 普通专题会话不触发主会话 Harness 自动沉淀
            topic = (await client.post("/api/v1/chat/sessions", json={"title": "专题会话"})).json()
            await client.post(
                f"/api/v1/chat/sessions/{topic['id']}/messages",
                json={"content": "以后每次都记住这个专题偏好", "model": "m-harness"},
            )
            await await_background_memory_tasks(rt)
            assert len(consolidator_prompts) == 3
        finally:
            await live_stream.aclose()

    # 6. 主模型本轮已显式调用 wharttest__memory_upsert 时跳过重复后台沉淀
    should_run, already_saved = should_trigger_post_turn_consolidation(
        [
            {"id": "m1", "role": "user", "content": "记住我喜欢简洁输出"},
            {
                "id": "m2",
                "role": "assistant",
                "content": "已为你记下。",
                "realLlm": True,
                "toolCalls": [{"tool": "wharttest__memory_upsert", "status": "completed"}],
            },
        ],
        consolidated_up_to=0,
    )
    assert should_run is False
    assert already_saved is True


@pytest.mark.asyncio
async def test_high_recall_fast_dedup_semantic_dedup_and_rapid_fire_chaining(tmp_path, monkeypatch):
    """验证高召回首轮触发、写入时确定性快速去重（保留置顶）、后台自动语义合并（不跨作用域）与连发补跑。"""
    import asyncio

    import httpx
    from httpx import ASGITransport, AsyncClient
    from wharttest_server.chat_memory_harness import (
        await_background_memory_tasks,
        schedule_post_turn_memory_consolidation,
    )

    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=False)
    rt = app.state.runtime
    rt.core.chat._context_groups = []
    rt.core.chat._memories = []

    consolidator_calls: list[str] = []
    dedup_calls: list[str] = []
    consolidator_queue: list[str] = []
    dedup_queue: list[str] = []

    def _extract_msg_text(msg: dict) -> str:
        raw = msg.get("content")
        if isinstance(raw, list):
            return "\n".join(
                str(part.get("text") or "") for part in raw if isinstance(part, dict)
            )
        return str(raw or "")

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            body = json.loads(request.content.decode("utf-8"))
            sys_text = "\n".join(
                _extract_msg_text(m)
                for m in (body.get("messages") or [])
                if m.get("role") == "system"
            )
            user_text = "\n".join(
                _extract_msg_text(m)
                for m in (body.get("messages") or [])
                if m.get("role") == "user"
            )
            if "Harness Memory Consolidator" in sys_text:
                consolidator_calls.append(user_text)
                reply = consolidator_queue.pop(0) if consolidator_queue else '{"items":[]}'
            elif "Harness Memory Deduplicator" in sys_text:
                dedup_calls.append(user_text)
                if dedup_queue:
                    reply = dedup_queue.pop(0)
                else:
                    # 动态读取当前记忆卡片，将两条关于 PG16 数据库架构的同主题条目合并为一条
                    m_start = user_text.find("<memories>\n")
                    m_end = user_text.find("\n</memories>")
                    cards = json.loads(user_text[m_start + len("<memories>\n") : m_end])
                    pg_cards = [c for c in cards if "PG16" in c["content"] or "数据库" in c["title"]]
                    if len(pg_cards) >= 2:
                        keep = pg_cards[0]
                        rem = pg_cards[1]
                        reply = json.dumps(
                            {
                                "merges": [
                                    {
                                        "keepId": keep["id"],
                                        "removeIds": [rem["id"]],
                                        "memType": "user",
                                        "title": "订单与结算数据库规范（PG16）",
                                        "description": "涉及订单/结算数据库或性能调优时读取",
                                        "content": "订单与结算服务统一使用 PostgreSQL 16，结算接口超时阈值调整为 10 秒且开启连接池。",
                                    }
                                ]
                            },
                            ensure_ascii=False,
                        )
                    else:
                        reply = '{"merges":[]}'
            else:
                reply = "已了解，我们按这个背景推进。"
            return httpx.Response(
                200,
                json={
                    "id": f"chatcmpl-hr-{len(consolidator_calls)}-{len(dedup_calls)}",
                    "object": "chat.completion",
                    "created": 1730000800,
                    "model": "mock-hr",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {"role": "assistant", "content": reply},
                        }
                    ],
                    "usage": {"prompt_tokens": 90, "completion_tokens": 25, "total_tokens": 115},
                },
            )
        return httpx.Response(404)

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    rt.agent_runner._http_client_factory = lambda: mock_client

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r_model = await client.post(
            "/api/v1/ai/models",
            json={
                "id": "m-hr",
                "name": "m-hr",
                "provider": "OpenAI",
                "vendor": "openai-completions",
                "modelId": "mock-hr",
                "modelType": "chat",
                "contextWindow": "32K",
                "baseUrl": "https://mock.hr.local/v1",
                "apiKey": "sk-mock-hr",
                "enabled": True,
                "isDefault": True,
                "stream": False,
                "supportsTools": True,
            },
        )
        assert r_model.status_code == 200, r_model.text

        main_sess = (await client.get("/api/v1/chat/main-session")).json()
        tenant_id = rt.core.identity.current_tenant_id
        user_id = rt.core.identity.current_user_id
        live_stream = rt.chat_events.subscribe(tenant_id, user_id, heartbeat_seconds=2.0)
        await anext(live_stream)

        try:
            # 1. 高召回首轮触发：用户只陈述客观背景，未出现“记住/以后/偏好”任何关键字，首轮即沉淀
            consolidator_queue.append(
                json.dumps(
                    {
                        "items": [
                            {
                                "memType": "user",
                                "title": "订单数据库现状",
                                "description": "涉及订单库迁移时读取",
                                "content": "订单服务刚切换到 PG16 持久化，结算接口超时时间为 10 秒。",
                                "filename": "order_db_pg16.md",
                            }
                        ]
                    },
                    ensure_ascii=False,
                )
            )
            r1 = await client.post(
                f"/api/v1/chat/sessions/{main_sess['id']}/messages",
                json={"content": "订单服务刚切到 PG16 了，结算接口超时改成 10 秒", "model": "m-hr"},
            )
            assert r1.status_code == 200
            await await_background_memory_tasks(rt)
            assert len(consolidator_calls) == 1
            mems1 = (await client.get("/api/v1/chat/memories")).json()["items"]
            assert len(mems1) == 1
            first_id = mems1[0]["id"]
            # 把第 1 条置顶，验证后续快速去重与语义去重都不会丢掉 pinned 状态
            r_pin = await client.post(
                f"/api/v1/chat/memories/{first_id}/pin", json={"pinned": True}
            )
            assert r_pin.status_code == 200
            await anext(live_stream)  # post_turn

            # 2. Layer-1 写入时确定性快速去重：即使模型给出了不同的文件名，标题归一化一致时原位融合且保留 pinned
            consolidator_queue.append(
                json.dumps(
                    {
                        "items": [
                            {
                                "memType": "user",
                                "title": "订单数据库现状！",
                                "description": "涉及订单库配置时读取",
                                "content": "连接池最大连接数上限设置为 60。",
                                "filename": "completely_different_slug.md",
                            }
                        ]
                    },
                    ensure_ascii=False,
                )
            )
            await client.post(
                f"/api/v1/chat/sessions/{main_sess['id']}/messages",
                json={"content": "对了订单库连接池上限是 60", "model": "m-hr"},
            )
            await await_background_memory_tasks(rt)
            mems2 = (await client.get("/api/v1/chat/memories")).json()["items"]
            assert len(mems2) == 1  # 未裂变出第二张卡片
            assert mems2[0]["id"] == first_id
            assert mems2[0]["pinned"] is True  # 置顶态完整保留
            assert "PG16" in mems2[0]["content"]
            assert "连接池" in mems2[0]["content"]
            await anext(live_stream)  # post_turn

            # 3. 写入多条不同主题 + 1 条与 PG16 语义重叠但标题/文件名完全不同的记忆 -> 自动触发 Layer-2 后台语义去重
            consolidator_queue.append(
                json.dumps(
                    {
                        "items": [
                            {
                                "memType": "reference",
                                "title": "结算库引擎切换记录",
                                "description": "查询结算服务存储引擎时读取",
                                "content": "结算模块已使用 PG16 引擎并启用连接池，超时阈值 10 秒。",
                                "filename": "settlement_engine_pg16.md",
                            },
                            {
                                "memType": "user",
                                "title": "下周三发布 v2.3",
                                "description": "涉及近期发版计划时读取",
                                "content": "团队计划下周三发布 v2.3 版本，核心改动为支付与退款。",
                                "filename": "release_v23.md",
                            },
                            {
                                "memType": "feedback",
                                "title": "周报语言习惯",
                                "description": "整理周报或总结时读取",
                                "content": "周报按结论先行、分条列点的方式组织。",
                                "filename": "weekly_report_style.md",
                            },
                        ]
                    },
                    ensure_ascii=False,
                )
            )
            await client.post(
                f"/api/v1/chat/sessions/{main_sess['id']}/messages",
                json={
                    "content": "结算这边也上了 PG16，另外下周三发 v2.3，周报用结论先行列点写",
                    "model": "m-hr",
                },
            )
            await await_background_memory_tasks(rt)

            # 此时写入前有 4 条记忆（>=4）且累计写入 >=2，自动触发后台语义去重，将两条 PG16 合并为 1 条 -> 剩 3 条
            assert len(dedup_calls) == 1
            mems3 = (await client.get("/api/v1/chat/memories")).json()["items"]
            assert len(mems3) == 3
            merged_pg = next(m for m in mems3 if "PostgreSQL 16" in m["content"])
            assert merged_pg["pinned"] is True  # 保留被合并组中的置顶状态
            assert "订单与结算数据库规范" in merged_pg["title"]
            assert "10 秒" in merged_pg["content"]

            # 校验 SSE 先收到 post_turn，紧接着收到 auto_dedup 刷新事件
            e_post = json.loads((await anext(live_stream)).removeprefix("data:").strip())
            e_dedup = json.loads((await anext(live_stream)).removeprefix("data:").strip())
            assert e_post["type"] == "memories_updated" and e_post["source"] == "post_turn"
            assert e_dedup["type"] == "memories_updated" and e_dedup["source"] == "auto_dedup"
            assert e_dedup["removedCount"] == 1

            # 4. 连发补跑验证：第一轮后台沉淀尚在飞行中时追加第二轮消息，落定后自动链式补跑绝不漏记
            gate = asyncio.Event()
            orig_consolidate = rt.core.agent_memory.consolidate_messages_async
            call_idx = 0

            async def _slow_first_consolidate(**kwargs):
                nonlocal call_idx
                call_idx += 1
                if call_idx == 1:
                    await gate.wait()
                return await orig_consolidate(**kwargs)

            monkeypatch.setattr(
                rt.core.agent_memory, "consolidate_messages_async", _slow_first_consolidate
            )
            raw_main = next(s for s in rt.core.chat._sessions if s["id"] == main_sess["id"])
            raw_main["messages"].extend(
                [
                    {"id": "msg-rf-1", "role": "user", "content": "第一条连发：灰度环境域名是 gray.wharttest.local"},
                    {"id": "msg-rf-2", "role": "assistant", "content": "已收到灰度域名。", "realLlm": True},
                ]
            )
            consolidator_queue.extend(['{"items":[]}', '{"items":[]}'])
            scope = {"owner_user_id": user_id, "tenant_id": tenant_id, "is_admin": True}
            t1 = schedule_post_turn_memory_consolidation(
                rt,
                session_id=main_sess["id"],
                scope=scope,
                tenant_id=tenant_id,
                user_id=user_id,
                project_id="",
                project_policy=None,
                project_models=None,
                preferred_model="m-hr",
                auto_memory=True,
            )
            assert t1 is not None

            # 在 t1 尚未放行期间连发第二轮消息 -> 自动登记 pending_rerun
            raw_main["messages"].extend(
                [
                    {"id": "msg-rf-3", "role": "user", "content": "第二条连发：压测固定在每周四晚八点执行"},
                    {"id": "msg-rf-4", "role": "assistant", "content": "明白。", "realLlm": True},
                ]
            )
            t2 = schedule_post_turn_memory_consolidation(
                rt,
                session_id=main_sess["id"],
                scope=scope,
                tenant_id=tenant_id,
                user_id=user_id,
                project_id="",
                project_policy=None,
                project_models=None,
                preferred_model="m-hr",
                auto_memory=True,
            )
            assert t2 is None  # 正在飞行中，已排队等待补跑
            before_calls = len(consolidator_calls)
            gate.set()
            await await_background_memory_tasks(rt)
            assert len(consolidator_calls) == before_calls + 2  # 两轮全部沉淀，无一漏记
            assert "压测固定在每周四晚八点" in consolidator_calls[-1]
        finally:
            await live_stream.aclose()
