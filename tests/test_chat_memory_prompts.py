from __future__ import annotations

import pytest
from wharttest_server.app import create_app
from wharttest_server.asgi_client import AsgiTestClient


def _split_platform_and_agentscope_calls(reqs: list[dict]) -> tuple[list[dict], list[dict]]:
    """把平台发起的调用与 AgentScope 2.0.12 内部硬压缩调用分开。

    库的硬压缩请求只带 generate_structured_output 一个工具 schema；平台调用（one_shot 滚动
    摘要 / 主对话）不是这个形状。硬压缩是 agentscope==2.0.12 的库行为：每轮推理前按 bytes/4
    估 token，>= trigger_ratio×context_size（默认 0.8×窗口）即触发，ContextConfig 无关闭开关
    （trigger_ratio 上限 0.9），平台侧无配置可收敛；其 generate_structured_output 走
    forced→auto→none 策略梯（OpenAI 模型无 thinking 开关，no_think 跳过；max_retries=0）。
    """
    platform: list[dict] = []
    compression: list[dict] = []
    for req in reqs:
        names = [t.get("function", {}).get("name") for t in (req.get("tools") or [])]
        (compression if names == ["generate_structured_output"] else platform).append(req)
    return platform, compression


def test_chat_sessions_messages_and_case_acceptance() -> None:
    app = create_app()
    with AsgiTestClient(app) as client:
        # 1. List 5 seed sessions and monthly token usage
        r_list = client.get("/api/v1/chat/sessions")
        assert r_list.status_code == 200
        data = r_list.json()
        assert data["total"] == 5
        assert data["usage"]["used"] == "486.2K"
        assert data["usage"]["percent"] == 38

        # 2. Get sess-001 detail (5 messages with thinking, toolCalls, generatedCases)
        r_sess = client.get("/api/v1/chat/sessions/sess-001")
        assert r_sess.status_code == 200
        sess = r_sess.json()
        assert sess["title"] == "支付链路用例生成"
        assert len(sess["messages"]) == 5
        assert len(sess["messages"][1]["toolCalls"]) == 2
        assert len(sess["messages"][1]["generatedCases"]) == 3

        # 3. Without API Key configured, send_message returns clear guidance
        r_send_nokey = client.post(
            "/api/v1/chat/sessions/sess-001/messages",
            json={
                "content": "补充退款接口的参数校验用例",
                "model": "Qwen3-Max",
                "thinkingLevel": "high",
                "graphEnabled": True,
            },
        )
        assert r_send_nokey.status_code == 200
        sent_nokey = r_send_nokey.json()
        assert sent_nokey["assistantMessage"]["sender"] == "Qwen3-Max"
        assert sent_nokey["assistantMessage"]["tag"] == "未配置 API Key"
        assert sent_nokey["assistantMessage"]["realLlm"] is False

        # 4. Accept generated cases into review queue
        r_acc = client.post("/api/v1/chat/sessions/sess-001/accept-cases", json={"count": 3})
        assert r_acc.status_code == 200
        assert r_acc.json()["pendingReview"] == 6

        # 5. Create new session
        r_new = client.post("/api/v1/chat/sessions", json={"title": "优惠券叠加规则拆解"})
        assert r_new.status_code == 200
        assert r_new.json()["id"] == "sess-006"


def test_context_window_memories_prompts_and_quick_chat() -> None:
    app = create_app()
    with AsgiTestClient(app) as client:
        # 1. Context window: 101.3K / 128K (79%, 10/10 fragments)
        r_ctx = client.get("/api/v1/chat/context")
        assert r_ctx.status_code == 200
        ctx = r_ctx.json()
        assert ctx["usedTokensK"] == 101.3
        assert ctx["percent"] == 79
        assert ctx["enabledCount"] == 10
        assert ctx["totalCount"] == 10

        # Locked fragment sys cannot be toggled off
        r_lock = client.post("/api/v1/chat/context/fragments/sys/toggle")
        assert r_lock.status_code == 400
        assert r_lock.json()["code"] == "fragment_locked"

        # Toggle off file-req (8.4K) -> 92.9K
        r_tog = client.post("/api/v1/chat/context/fragments/file-req/toggle")
        assert r_tog.status_code == 200
        assert r_tog.json()["usedTokensK"] == 92.9
        assert r_tog.json()["enabledCount"] == 9

        # Compress history (62.4K -> 12.4K, releasing 50.0K -> 42.9K)
        r_comp = client.post("/api/v1/chat/context/compress-history")
        assert r_comp.status_code == 200
        assert r_comp.json()["historyCompressed"] is True
        assert r_comp.json()["releasedTokensK"] == 50.0
        assert r_comp.json()["usedTokensK"] == 42.9

        # 2. Project Memories (9 seed items)
        r_mem = client.get("/api/v1/chat/memories")
        assert r_mem.status_code == 200
        assert r_mem.json()["total"] == 9

        # Extract memory from session -> total becomes 10
        r_ext = client.post("/api/v1/chat/memories/extract")
        assert r_ext.status_code == 200
        assert r_ext.json()["total"] == 10
        ext_id = r_ext.json()["extracted"]["id"]

        # Pin and forget extracted memory
        r_pin = client.post(f"/api/v1/chat/memories/{ext_id}/pin")
        assert r_pin.status_code == 200
        assert r_pin.json()["pinned"] is True

        r_del_mem = client.delete(f"/api/v1/chat/memories/{ext_id}")
        assert r_del_mem.status_code == 200
        assert r_del_mem.json()["remainingTotal"] == 9

        # 3. System Prompts (4 built-in, p-case default)
        r_pr = client.get("/api/v1/chat/prompts")
        assert r_pr.status_code == 200
        assert r_pr.json()["total"] == 4
        assert r_pr.json()["activePromptId"] == "p-case"

        # Select p-review (1.8K tokens) -> updates sys context fragment
        r_sel = client.post("/api/v1/chat/prompts/select", json={"promptId": "p-review"})
        assert r_sel.status_code == 200
        assert r_sel.json()["activePromptId"] == "p-review"
        r_ctx2 = client.get("/api/v1/chat/context")
        sys_group = next(g for g in r_ctx2.json()["groups"] if g["id"] == "sys")
        assert sys_group["items"][0]["name"] == "接口评审专家"
        assert sys_group["items"][0]["tokens"] == 1.8

        # Create custom default prompt, duplicate, and delete
        r_new_pr = client.post(
            "/api/v1/chat/prompts",
            json={
                "name": "性能压测顾问",
                "type": "general",
                "desc": "评估接口压测模型与阈值",
                "content": "你是 {{projectName}} 的性能压测顾问。",
                "isDefault": True,
                "enabled": True,
            },
        )
        assert r_new_pr.status_code == 200
        new_pid = r_new_pr.json()["id"]
        assert r_new_pr.json()["isDefault"] is True

        r_dup_pr = client.post(f"/api/v1/chat/prompts/{new_pid}/duplicate")
        assert r_dup_pr.status_code == 200
        dup_pid = r_dup_pr.json()["id"]
        assert r_dup_pr.json()["name"] == "性能压测顾问 副本"

        r_del_pr = client.delete(f"/api/v1/chat/prompts/{dup_pid}")
        assert r_del_pr.status_code == 200

        # 4. Quick Chat contextual Q&A
        r_quick = client.post(
            "/api/v1/chat/quick",
            json={
                "page": "requirements",
                "selection": "REQ-2026-0042 支付超时回滚",
                "question": "这条需求的边界值有哪些？",
            },
        )
        assert r_quick.status_code == 200
        assert "REQ-2026-0042" in r_quick.json()["answer"]


@pytest.mark.asyncio
async def test_chat_message_sse_streaming() -> None:
    import json

    from httpx import ASGITransport, AsyncClient

    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r_stream = await client.post(
            "/api/v1/chat/sessions/sess-001/messages/stream",
            json={"content": "流式输出测试"},
        )
        assert r_stream.status_code == 200
        assert "text/event-stream" in r_stream.headers.get("content-type", "")
        events = []
        for line in r_stream.text.splitlines():
            if line.startswith("data: "):
                events.append(json.loads(line[6:]))
        assert events[0]["type"] == "start"
        assert any(e["type"] == "delta" and e.get("content") for e in events)
        assert events[-1]["type"] == "done"
        assert events[-1]["assistantMessage"]["tag"] == "未配置 API Key"


def test_chat_context_capacity_follows_selected_model() -> None:
    app = create_app()
    with AsgiTestClient(app) as client:
        r_create = client.post(
            "/api/v1/ai/models",
            json={
                "id": "glm-5.3-flash",
                "name": "glm-5.3-flash",
                "provider": "OpenAI",
                "modelId": "glm-5.3-flash",
                "baseUrl": "https://api.example.com/v1",
                "contextWindow": "1M",
                "enabled": True,
            },
        )
        assert r_create.status_code == 200

        r_ctx = client.get("/api/v1/chat/context", params={"model": "glm-5.3-flash"})
        assert r_ctx.status_code == 200
        ctx = r_ctx.json()
        assert ctx["capacityK"] == 1000.0
        assert ctx["capacityLabel"] == "1M"


@pytest.mark.asyncio
async def test_auto_compaction_triggers_on_window_overflow_capacity_and_per_session_isolation(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证自动滚动压缩（超 10 条 / 达 75% 窗口）、autoTrim 开关控制与按会话隔离重压。"""
    import json

    import httpx
    from httpx import ASGITransport, AsyncClient

    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=False)
    rt = app.state.runtime
    # 清除旧静态上下文夹具以走真实动态会话上下文路径
    rt.core.chat._context_groups = []

    captured: list[dict] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            body = json.loads(request.content.decode("utf-8"))
            captured.append(body)
            sys_text = "\n".join(
                str(m.get("content") or "")
                for m in (body.get("messages") or [])
                if m.get("role") == "system"
            )
            if "对话上下文压缩助手" in sys_text:
                reply = "早期摘要：已确认使用 PostgreSQL 16 持久化，并完成阶段一与阶段二验收。"
            elif "Harness Memory Consolidator" in sys_text:
                reply = '{"items":[]}'
            elif "Harness Memory Deduplicator" in sys_text:
                reply = '{"merges":[]}'
            else:
                reply = "收到，已基于压缩后的历史上下文继续回复。"
            return httpx.Response(
                200,
                json={
                    "id": f"chatcmpl-comp-{len(captured)}",
                    "object": "chat.completion",
                    "created": 1730000200,
                    "model": "mock-8k",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {"role": "assistant", "content": reply},
                        }
                    ],
                    "usage": {"prompt_tokens": 120, "completion_tokens": 24, "total_tokens": 144},
                },
            )
        return httpx.Response(404)

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    rt.agent_runner._http_client_factory = lambda: mock_client

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r_model = await client.post(
            "/api/v1/ai/models",
            json={
                "id": "m-compact-8k",
                "name": "m-compact-8k",
                "provider": "OpenAI",
                "vendor": "openai-completions",
                "modelId": "mock-8k",
                "modelType": "chat",
                "contextWindow": "8K",
                "baseUrl": "https://mock.compact.local/v1",
                "apiKey": "sk-mock-compact",
                "enabled": True,
                "isDefault": True,
                "stream": False,
                "supportsTools": True,
            },
        )
        assert r_model.status_code == 200, r_model.text

        # A. 超 10 条历史自动触发滚动摘要（不丢早期上下文，且不重复发已摘要原话）
        main_sess = (await client.get("/api/v1/chat/main-session")).json()
        raw_main = next(s for s in rt.core.chat._sessions if s["id"] == main_sess["id"])
        raw_main["messages"] = [
            {
                "id": f"msg-{i + 1:03d}",
                "role": "user" if i % 2 == 0 else "assistant",
                "sender": "我" if i % 2 == 0 else "助手",
                "time": "10:00",
                "content": f"第 {i + 1} 条历史记录，唯一标记 OLD_MARKER_{i + 1:02d}",
            }
            for i in range(12)
        ]
        raw_main["messageCount"] = 12

        r_send = await client.post(
            f"/api/v1/chat/sessions/{main_sess['id']}/messages",
            json={"content": "继续推进下一阶段", "model": "m-compact-8k"},
        )
        assert r_send.status_code == 200, r_send.text
        send_data = r_send.json()
        assert send_data["autoCompacted"] is True
        from wharttest_server.chat_memory_harness import await_background_memory_tasks

        await await_background_memory_tasks(rt)
        non_memory_reqs = [
            req
            for req in captured
            if "Harness Memory Consolidator"
            not in "\n".join(str(m.get("content") or "") for m in req["messages"] if m.get("role") == "system")
        ]

        platform_reqs, compression_reqs = _split_platform_and_agentscope_calls(non_memory_reqs)
        assert len(platform_reqs) == 2  # 1 次 one_shot 摘要 + 1 次主对话
        # agentscope==2.0.12 库行为（平台侧无配置可收敛）：每轮推理前 _compress_context_impl 按
        # bytes/4 估 token，>= trigger_ratio×context_size（默认 0.8×8000=6400；本例系统提示词 +
        # 15 个工具 schema + 压缩后历史 ≈ 7420）即触发硬压缩。ContextConfig 无关闭开关
        # （trigger_ratio 上限 0.9）；generate_structured_output 走 forced→auto→none 策略梯
        # （OpenAI 模型无 thinking 开关，no_think 跳过；max_retries=0），mock 只回纯文本，
        # 3 次尝试全失败 → compression_fallback_to_truncation 兜底截断。
        assert len(compression_reqs) == 3
        assert "对话上下文压缩助手" in "\n".join(
            str(m.get("content") or "") for m in platform_reqs[0]["messages"] if m.get("role") == "system"
        )
        assert len(platform_reqs[1].get("tools") or []) > 1  # 主对话带完整工具集

        # 平台滚动压缩的产物（早期摘要 + 保留最近 6 条原话）正是 AgentScope 待压缩的上下文：
        # 对第一次硬压缩请求的 messages 断言（主对话请求已被库兜底截断，不再携带原话）。
        chat_req_text = "\n".join(str(m.get("content") or "") for m in compression_reqs[0]["messages"])
        assert "[早期对话摘要]" in chat_req_text
        assert "PostgreSQL 16 持久化" in chat_req_text
        # 前 6 条已折叠进摘要，不应重复出现在原话历史里；后 6 条（7..12）保留原话
        assert "OLD_MARKER_01" not in chat_req_text
        assert "OLD_MARKER_06" not in chat_req_text
        assert "OLD_MARKER_07" in chat_req_text
        assert "OLD_MARKER_12" in chat_req_text

        ctx_main = (
            await client.get(
                "/api/v1/chat/context",
                params={"session_id": main_sess["id"], "model": "m-compact-8k"},
            )
        ).json()
        assert ctx_main["compressedMessages"] == 6

        # 其他未压缩会话不受影响（按会话独立状态，不锁死）
        other_sess = (await client.post("/api/v1/chat/sessions", json={"title": "独立会话"})).json()
        ctx_other = (
            await client.get(
                "/api/v1/chat/context",
                params={"session_id": other_sess["id"], "model": "m-compact-8k"},
            )
        ).json()
        assert ctx_other["historyCompressed"] is False
        assert ctx_other["compressedMessages"] == 0

        # B. 少于 10 条但总占用 >= 75%（8K 窗口 -> >= 6K tokens）时自动触发压缩
        big_sess = (await client.post("/api/v1/chat/sessions", json={"title": "长文本会话"})).json()
        raw_big = next(s for s in rt.core.chat._sessions if s["id"] == big_sess["id"])
        raw_big["messages"] = [
            {
                "id": f"msg-{i + 1:03d}",
                "role": "user" if i % 2 == 0 else "assistant",
                "sender": "我" if i % 2 == 0 else "助手",
                "time": "10:01",
                "content": f"大块日志片段 {i + 1}：" + ("长日志数据测试内容" * 600),
            }
            for i in range(4)
        ]
        raw_big["messageCount"] = 4
        before_big = (
            await client.get(
                "/api/v1/chat/context",
                params={"session_id": big_sess["id"], "model": "m-compact-8k"},
            )
        ).json()
        assert before_big["percent"] >= 75

        captured.clear()
        r_big = await client.post(
            f"/api/v1/chat/sessions/{big_sess['id']}/messages",
            json={"content": "总结上面的错误原因", "model": "m-compact-8k"},
        )
        assert r_big.status_code == 200, r_big.text
        assert r_big.json()["autoCompacted"] is True
        platform_big, compression_big = _split_platform_and_agentscope_calls(captured)
        assert len(platform_big) == 2  # 1 次 one_shot 摘要 + 1 次主对话
        assert len(compression_big) == 3  # AgentScope 2.0.12 硬压缩策略梯（库行为，同 A）
        after_big = (
            await client.get(
                "/api/v1/chat/context",
                params={"session_id": big_sess["id"], "model": "m-compact-8k"},
            )
        ).json()
        assert after_big["usedTokensK"] < before_big["usedTokensK"]
        assert after_big["compressedMessages"] >= 2

        # C. 关闭 autoTrim 后，即使超 10 条也不会自动触发平台滚动压缩，平台侧仅 1 次主对话请求
        # （AgentScope 内部硬压缩独立于平台 autoTrim 开关，仍会发起，见 _split 助手注释）
        r_off = await client.post(
            "/api/v1/chat/context/auto-trim",
            params={"session_id": other_sess["id"], "model": "m-compact-8k"},
            json={"enabled": False},
        )
        assert r_off.status_code == 200
        assert r_off.json()["autoTrim"] is False

        raw_other = next(s for s in rt.core.chat._sessions if s["id"] == other_sess["id"])
        raw_other["messages"] = [
            {
                "id": f"msg-{i + 1:03d}",
                "role": "user" if i % 2 == 0 else "assistant",
                "sender": "我" if i % 2 == 0 else "助手",
                "time": "10:02",
                "content": f"普通消息 {i + 1}",
            }
            for i in range(12)
        ]
        raw_other["messageCount"] = 12
        captured.clear()
        r_no_auto = await client.post(
            f"/api/v1/chat/sessions/{other_sess['id']}/messages",
            json={"content": "不要自动压缩", "model": "m-compact-8k"},
        )
        assert r_no_auto.status_code == 200
        assert r_no_auto.json()["autoCompacted"] is False
        platform_off, compression_off = _split_platform_and_agentscope_calls(captured)
        assert len(platform_off) == 1  # 仅主对话：autoTrim 关闭 → 无平台滚动摘要
        assert len(compression_off) == 3  # 库硬压缩与平台开关无关（同 A）

        # D. 手动压缩仍可用，且压缩后新增多条消息会重新解除锁定允许再次滚动压缩
        r_manual = await client.post(
            "/api/v1/chat/context/compress-history",
            params={"session_id": other_sess["id"], "model": "m-compact-8k"},
        )
        assert r_manual.status_code == 200
        manual_ctx = r_manual.json()
        assert manual_ctx["historyCompressed"] is True
        assert manual_ctx["compressedMessages"] == 8  # 14 条保留最近 6 条

        for j in range(4):
            raw_other["messages"].append(
                {
                    "id": f"msg-extra-{j}",
                    "role": "user" if j % 2 == 0 else "assistant",
                    "sender": "我",
                    "time": "10:05",
                    "content": f"后续新消息 {j}",
                }
            )
        ctx_grow = (
            await client.get(
                "/api/v1/chat/context",
                params={"session_id": other_sess["id"], "model": "m-compact-8k"},
            )
        ).json()
        assert ctx_grow["historyCompressed"] is False  # 新增消息后自动重新允许压缩


@pytest.mark.asyncio
async def test_chat_session_message_cursor_pagination_and_summary_only(tmp_path, monkeypatch):
    """验证会话消息游标分页（limit/before_id）、向后兼容全量读取与 summary_only 摘要模式。"""
    from httpx import ASGITransport, AsyncClient

    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=False)
    rt = app.state.runtime

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        main_sess = (await client.get("/api/v1/chat/main-session")).json()
        raw_main = next(s for s in rt.core.chat._sessions if s["id"] == main_sess["id"])
        raw_main["messages"] = [
            {
                "id": f"msg-{i + 1:03d}",
                "role": "user" if i % 2 == 0 else "assistant",
                "sender": "我" if i % 2 == 0 else "助手",
                "time": "10:00",
                "content": f"消息正文 #{i + 1}",
            }
            for i in range(95)
        ]
        raw_main["messageCount"] = 95

        # 1. summary_only 列表与主会话接口只返回元信息，不携带大体积消息正文
        r_list = await client.get("/api/v1/chat/sessions", params={"summary_only": "true"})
        assert r_list.status_code == 200
        main_summary = next(item for item in r_list.json()["items"] if item["id"] == main_sess["id"])
        assert main_summary["messages"] == []
        assert main_summary["totalMessages"] == 95
        assert main_summary["hasMore"] is True
        assert main_summary["messageCount"] == 95

        r_main_slim = await client.get("/api/v1/chat/main-session", params={"summaryOnly": "true"})
        assert r_main_slim.status_code == 200
        assert r_main_slim.json()["messages"] == []
        assert r_main_slim.json()["totalMessages"] == 95
        assert r_main_slim.json()["hasMore"] is True

        # 2. 不传 limit/before_id 保持 100% 全量向后兼容
        r_full = await client.get(f"/api/v1/chat/sessions/{main_sess['id']}")
        assert r_full.status_code == 200
        full_body = r_full.json()
        assert len(full_body["messages"]) == 95
        assert full_body["hasMore"] is False
        assert full_body["totalMessages"] == 95
        assert full_body["oldestMessageId"] == "msg-001"

        # 3. 游标向后翻页：最新 40 -> 再往前 40 -> 剩余 15 -> 到头
        p1 = (
            await client.get(f"/api/v1/chat/sessions/{main_sess['id']}", params={"limit": 40})
        ).json()
        assert [m["id"] for m in p1["messages"]][:2] == ["msg-056", "msg-057"]
        assert p1["messages"][-1]["id"] == "msg-095"
        assert len(p1["messages"]) == 40
        assert p1["hasMore"] is True
        assert p1["oldestMessageId"] == "msg-056"
        assert p1["totalMessages"] == 95

        p2 = (
            await client.get(
                f"/api/v1/chat/sessions/{main_sess['id']}",
                params={"limit": 40, "before_id": p1["oldestMessageId"]},
            )
        ).json()
        assert len(p2["messages"]) == 40
        assert p2["messages"][0]["id"] == "msg-016"
        assert p2["messages"][-1]["id"] == "msg-055"
        assert p2["hasMore"] is True
        assert p2["oldestMessageId"] == "msg-016"

        p3 = (
            await client.get(
                f"/api/v1/chat/sessions/{main_sess['id']}",
                params={"limit": 40, "beforeId": p2["oldestMessageId"]},
            )
        ).json()
        assert len(p3["messages"]) == 15
        assert p3["messages"][0]["id"] == "msg-001"
        assert p3["messages"][-1]["id"] == "msg-015"
        assert p3["hasMore"] is False
        assert p3["oldestMessageId"] == "msg-001"

        # 4. 不存在的游标安全返回空页且 hasMore=False
        p_missing = (
            await client.get(
                f"/api/v1/chat/sessions/{main_sess['id']}",
                params={"limit": 40, "before_id": "msg-nonexistent"},
            )
        ).json()
        assert p_missing["messages"] == []
        assert p_missing["hasMore"] is False
        assert p_missing["oldestMessageId"] is None
        assert p_missing["totalMessages"] == 95


@pytest.mark.asyncio
async def test_chat_session_turn_index_and_cross_page_until_id_jump(tmp_path, monkeypatch) -> None:
    """全量轮次轻索引（含常规问答与主动推送）随分页返回，并支持 beforeId+untilId 跨页直达。"""
    from httpx import ASGITransport, AsyncClient

    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=False)
    rt = app.state.runtime
    main_sess, _ = rt.core.chat.ensure_main_session(
        owner_user_id=rt.core.identity.current_user_id,
        tenant_id=rt.core.identity.current_tenant_id,
    )
    live = next(s for s in rt.core.chat._sessions if s["id"] == main_sess["id"])

    # 构造 42 轮常规对话（84 条）+ 中间穿插 2 条主动唤醒推送 = 86 条消息，共 44 轮
    msgs: list[dict[str, object]] = []
    seq = 1
    for turn_no in range(1, 43):
        if turn_no == 10:
            msgs.append(
                {
                    "id": f"msg-{seq:03d}",
                    "role": "assistant",
                    "proactive": True,
                    "wakeupName": "工作日早报巡检",
                    "content": "**巡检完成**：全部流水线绿色。",
                    "time": "09:00",
                }
            )
            seq += 1
        if turn_no == 35:
            msgs.append(
                {
                    "id": f"msg-{seq:03d}",
                    "role": "assistant",
                    "proactive": True,
                    "wakeupName": "发版前提醒",
                    "content": "请核对变更集与回归测试。",
                    "time": "17:30",
                }
            )
            seq += 1
        user_msg: dict[str, object] = {
            "id": f"msg-{seq:03d}",
            "role": "user",
            "content": "" if turn_no == 5 else f"### 第 {turn_no} 轮提问：检查 **核心链路**",
            "time": f"10:{turn_no:02d}",
        }
        if turn_no == 5:
            user_msg["images"] = [{"id": "img-1", "mediaType": "image/png", "bytes": 512}]
        msgs.append(user_msg)
        seq += 1
        msgs.append(
            {
                "id": f"msg-{seq:03d}",
                "role": "assistant",
                "content": f"> 已处理第 {turn_no} 轮，详见 [报告](https://example.com) `ok`",
                "time": f"10:{turn_no:02d}",
            }
        )
        seq += 1

    live["messages"] = msgs
    live["messageCount"] = len(msgs)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1. summaryOnly=true 省略 turnIndex 保持侧栏轻量化，同时返回 latestTurnTitle 供主会话动态显示标题
        r_slim = await client.get("/api/v1/chat/main-session", params={"summaryOnly": "true"})
        assert r_slim.status_code == 200
        assert "turnIndex" not in r_slim.json()
        assert r_slim.json()["latestTurnTitle"] == "第 42 轮提问：检查 核心链路"

        r_list = await client.get(
            "/api/v1/chat/sessions", params={"summaryOnly": "true", "keyword": "第 42 轮提问"}
        )
        assert r_list.status_code == 200
        matched_main = next(
            (s for s in r_list.json()["items"] if s["id"] == main_sess["id"]), None
        )
        assert matched_main is not None
        assert matched_main["latestTurnTitle"] == "第 42 轮提问：检查 核心链路"

        # 2. 首屏仅拉最新 40 条消息，但 turnIndex 包含全量 44 轮（含 2 条主动唤醒与纯图提问）
        p1 = (
            await client.get(f"/api/v1/chat/sessions/{main_sess['id']}", params={"limit": 40})
        ).json()
        assert len(p1["messages"]) == 40
        assert p1["hasMore"] is True
        assert p1["totalMessages"] == 86
        assert p1["totalTurns"] == 44
        assert p1["latestTurnTitle"] == "第 42 轮提问：检查 核心链路"
        assert len(p1["turnIndex"]) == 44
        assert p1["turnIndex"][0]["index"] == 1
        assert p1["turnIndex"][0]["title"] == "第 1 轮提问：检查 核心链路"
        assert p1["turnIndex"][0]["preview"] == "已处理第 1 轮，详见 报告 ok"
        assert p1["turnIndex"][4]["imageCount"] == 1
        proactive_items = [t for t in p1["turnIndex"] if t["kind"] == "proactive"]
        assert [t["title"] for t in proactive_items] == ["工作日早报巡检", "发版前提醒"]
        assert proactive_items[0]["preview"] == "巡检完成：全部流水线绿色。"

        # 3. 跨页跳转：点击第 3 轮（尚在未加载更早页中），单次请求通过 beforeId + untilId 连续拉齐
        target_turn = p1["turnIndex"][2]
        assert not any(m["id"] == target_turn["id"] for m in p1["messages"])
        p_jump = (
            await client.get(
                f"/api/v1/chat/sessions/{main_sess['id']}",
                params={
                    "limit": 40,
                    "beforeId": p1["oldestMessageId"],
                    "untilId": target_turn["id"],
                },
            )
        ).json()
        jumped_ids = [m["id"] for m in p_jump["messages"]]
        assert target_turn["id"] in jumped_ids
        # 返回区间严格紧贴 beforeId 之前，无缝衔接
        assert p_jump["messages"][-1]["id"] == "msg-046"
        assert p_jump["hasMore"] is False
        assert p_jump["oldestMessageId"] == "msg-001"
        assert p_jump["totalTurns"] == 44


def test_toggle_memory_fragment_in_dynamic_context_window() -> None:
    """WHTEST-986：动态构建的上下文窗口里，关闭「记忆召回」中的某段记忆不得报 404。

    记忆存在记忆服务（agent_memory）而非进程内 ``chat._memories`` 时，
    toggle 路由必须与 GET /api/v1/chat/context 同源加载记忆片段，
    否则记忆组不会被重建、fragment_not_found 404。
    """
    app = create_app()
    rt = app.state.runtime
    with AsgiTestClient(app) as client:
        # 切到动态路径：清掉演示种子预置的静态上下文组与进程内记忆
        # （种子有 17 条旧记忆而动态组只展示前 8 条，清掉后只留本用例新建的记忆）
        rt.core.chat._context_groups = []
        rt.core.chat._context_state = {}
        rt.core.chat._memories = []

        # 建一条长期记忆（落在记忆服务，不在 chat._memories）
        r_create = client.post(
            "/api/v1/chat/memories",
            json={"content": "支付网关以 orderNo 作为幂等键", "title": "幂等键约定"},
        )
        assert r_create.status_code == 200, r_create.text
        mem_id = str(r_create.json().get("id") or "")
        assert mem_id

        # 上下文窗口应包含「记忆召回」组及这条记忆（片段 id 为 mem-<记忆id>）
        r_ctx = client.get("/api/v1/chat/context")
        assert r_ctx.status_code == 200
        mem_group = next(
            (g for g in r_ctx.json()["groups"] if g["label"] == "记忆召回"), None
        )
        assert mem_group is not None
        frag_id = f"mem-{mem_id}"
        item = next((i for i in mem_group["items"] if i["id"] == frag_id), None)
        assert item is not None
        assert item["enabled"] is True

        # 关闭这段记忆：不得 404，且返回窗口里该片段变为关闭
        r_off = client.post(f"/api/v1/chat/context/fragments/{frag_id}/toggle")
        assert r_off.status_code == 200, r_off.text
        off_group = next(g for g in r_off.json()["groups"] if g["label"] == "记忆召回")
        off_item = next(i for i in off_group["items"] if i["id"] == frag_id)
        assert off_item["enabled"] is False

        # 再开回来：同样不 404
        r_on = client.post(f"/api/v1/chat/context/fragments/{frag_id}/toggle")
        assert r_on.status_code == 200, r_on.text
        on_group = next(g for g in r_on.json()["groups"] if g["label"] == "记忆召回")
        on_item = next(i for i in on_group["items"] if i["id"] == frag_id)
        assert on_item["enabled"] is True


def test_create_prompt_does_not_hijack_default_for_new_sessions_whtest1175() -> None:
    """WHTEST-1175：新建提示词（未勾选默认）不得抢占当前生效位，新对话仍使用默认提示词。

    回归：save_prompt 创建路径曾无条件 ``_active_prompt_id = new_id``，任何一次
    「新建提示词」都会把全局生效提示词静默顶掉，导致新对话偏离默认提示词。
    """
    app = create_app()
    with AsgiTestClient(app) as client:
        # 种子环境：当前生效是默认标记的 p-case（测试用例助手）
        r_pr = client.get("/api/v1/chat/prompts")
        assert r_pr.status_code == 200
        assert r_pr.json()["activePromptId"] == "p-case"

        # 新建一个未勾选「设为默认」的提示词：不得改变当前生效
        r_new = client.post(
            "/api/v1/chat/prompts",
            json={
                "name": "临时验证提示词",
                "type": "general",
                "desc": "仅验证不抢占",
                "content": "你是临时验证提示词。",
                "enabled": True,
            },
        )
        assert r_new.status_code == 200, r_new.text
        new_pid = r_new.json()["id"]
        assert r_new.json()["isDefault"] is False

        r_pr2 = client.get("/api/v1/chat/prompts")
        assert r_pr2.json()["activePromptId"] == "p-case"

        # 新对话的上下文面板仍展示默认提示词（带「默认」标记）
        r_sess = client.post("/api/v1/chat/sessions", json={"title": "新对话"})
        assert r_sess.status_code == 200, r_sess.text
        sid = r_sess.json()["id"]
        r_ctx = client.get(f"/api/v1/chat/context?sessionId={sid}")
        assert r_ctx.status_code == 200
        sys_group = next(g for g in r_ctx.json()["groups"] if g["id"] == "sys")
        assert sys_group["items"][0]["name"] == "测试用例助手"
        assert "默认" in sys_group["items"][0]["desc"]

        # 显式切换依旧生效，不受本次修复影响
        r_sel = client.post("/api/v1/chat/prompts/select", json={"promptId": new_pid})
        assert r_sel.status_code == 200
        assert r_sel.json()["activePromptId"] == new_pid

        # 删除后回落默认提示词
        r_del = client.delete(f"/api/v1/chat/prompts/{new_pid}")
        assert r_del.status_code == 200
        r_pr3 = client.get("/api/v1/chat/prompts")
        assert r_pr3.json()["activePromptId"] == "p-case"
