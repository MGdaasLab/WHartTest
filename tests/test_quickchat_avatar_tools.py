from __future__ import annotations

import json
import pickle
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_contracts import ServiceError
from wharttest_server import create_app
from wharttest_services.ai_gateway import CoreAiGatewayService


def _make_sse_chunk(
    *,
    content: str = "",
    reasoning: str = "",
    tool_calls: list[dict[str, Any]] | None = None,
    finish_reason: str | None = None,
    usage: dict[str, int] | None = None,
) -> str:
    delta: dict[str, Any] = {}
    if content:
        delta["content"] = content
    if reasoning:
        delta["reasoning_content"] = reasoning
    if tool_calls:
        delta["tool_calls"] = tool_calls
    payload: dict[str, Any] = {
        "id": "chatcmpl-qc-test",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "gpt-qc-test",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    if usage is not None:
        payload["usage"] = usage
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


_SAMPLE_SVG = (
    '<svg viewBox="0 0 100 100" xmlns="http://www.w3.org/2000/svg">'
    '<style>@keyframes pulse{0%,100%{transform:scale(1)}50%{transform:scale(1.06)}}</style>'
    '<g style="animation:pulse 2.4s infinite;transform-origin:center">'
    '<circle cx="50" cy="50" r="36" fill="#00a0e9"/>'
    '<circle cx="39" cy="46" r="4" fill="#ffffff"/>'
    '<circle cx="61" cy="46" r="4" fill="#ffffff"/>'
    "</g></svg>"
)

_SAMPLE_HTML_3D = (
    '<!doctype html><html><head>'
    '<meta http-equiv="Content-Security-Policy" content="default-src *">'
    '<style>.orb{width:56px;height:56px;border-radius:50%;'
    "background:radial-gradient(circle at 30% 30%,#7df9ff,#00a0e9);}</style>"
    '</head><body><div class="orb"></div>'
    "<script>window.__rendered = true;</script></body></html>"
)


@pytest.mark.asyncio
async def test_builtin_quickchat_tools_in_approval_rules_without_polluting_platform_mcp() -> None:
    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        plat = await client.get("/api/v1/ai/mcp/platform")
        assert plat.status_code == 200
        # 快捷对话工具只进审批清单；平台 MCP 常驻的是领域插件内置工具（UI 自动化 / 需求管理）
        plat_names = {t["name"] for t in plat.json()["tools"]}
        assert not any(name.startswith("wharttest__quickchat") for name in plat_names)
        assert "wharttest__ui_case_generate" in plat_names

        rules_resp = await client.get("/api/v1/ai/tool-approval-rules")
        assert rules_resp.status_code == 200
        builtin_tools = rules_resp.json().get("builtinTools") or []
        by_name = {item["name"]: item for item in builtin_tools}
        assert "wharttest__quickchat_get_config" in by_name
        assert by_name["wharttest__quickchat_get_config"]["mode"] == "读"
        assert "wharttest__quickchat_set_avatar" in by_name
        assert by_name["wharttest__quickchat_set_avatar"]["mode"] == "写"


@pytest.mark.asyncio
async def test_chat_quickchat_avatar_tools_with_unified_approval_and_rich_render() -> None:
    seen_tool_names: list[list[str]] = []

    async def _llm_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        msgs = body.get("messages") or []
        tools = body.get("tools") or []
        seen_tool_names.append([t["function"]["name"] for t in tools])

        tool_msgs = [m for m in msgs if m.get("role") == "tool"]
        user_texts = [str(m.get("content") or "") for m in msgs if m.get("role") == "user"]
        last_user = user_texts[-1] if user_texts else ""

        if not tool_msgs:
            if "看看当前源码" in last_user:
                fn_name = "wharttest__quickchat_get_config"
                fn_args = json.dumps({"includeCode": True})
            elif "看看当前" in last_user:
                fn_name = "wharttest__quickchat_get_config"
                fn_args = "{}"
            elif "全身站立" in last_user:
                fn_name = "wharttest__quickchat_set_avatar"
                fn_args = json.dumps(
                    {
                        "name": "全身站立数字人",
                        "renderType": "html",
                        "shape": "free",
                        "width": 160,
                        "height": 280,
                        "description": "全身站立式 3D 数字人（无 96px 上限）",
                        "code": _SAMPLE_HTML_3D,
                    },
                    ensure_ascii=False,
                )
            elif "切换矢量" in last_user:
                fn_name = "wharttest__quickchat_set_avatar"
                fn_args = json.dumps(
                    {
                        "name": "全息星灵",
                        "renderType": "svg",
                        "shape": "free",
                        "size": 72,
                        "color": "#00a0e9",
                        "description": "会呼吸眨眼的 2D 矢量精灵",
                        "code": _SAMPLE_SVG,
                    },
                    ensure_ascii=False,
                )
            else:
                fn_name = "wharttest__quickchat_set_avatar"
                fn_args = json.dumps(
                    {
                        "name": "全息 3D 数字人",
                        "renderType": "html",
                        "shape": "free",
                        "size": 80,
                        "description": "3D 全息球数字人",
                        "code": _SAMPLE_HTML_3D,
                    },
                    ensure_ascii=False,
                )
            sse = (
                _make_sse_chunk(
                    tool_calls=[
                        {
                            "index": 0,
                            "id": "call_qc_1",
                            "function": {"name": fn_name, "arguments": fn_args},
                        }
                    ]
                )
                + _make_sse_chunk(
                    finish_reason="tool_calls",
                    usage={"prompt_tokens": 12, "completion_tokens": 10, "total_tokens": 22},
                )
                + "data: [DONE]\n\n"
            )
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse.encode())

        last_tool_out = str(tool_msgs[-1].get("content") or "")
        sse = (
            _make_sse_chunk(
                content=f"已处理：{last_tool_out}",
                finish_reason="stop",
                usage={"prompt_tokens": 20, "completion_tokens": 8, "total_tokens": 28},
            )
            + "data: [DONE]\n\n"
        )
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse.encode())

    app = create_app()
    mock_llm = httpx.AsyncClient(transport=httpx.MockTransport(_llm_handler))
    app.state.runtime.agent_runner._http_client_factory = lambda: mock_llm
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await client.post(
                "/api/v1/ai/models",
                json={
                    "id": "m-qc",
                    "name": "QC-Model",
                    "provider": "OpenAI",
                    "modelId": "gpt-qc-test",
                    "baseUrl": "https://api.example.com/v1",
                    "apiKey": "sk-test",
                    "isDefault": True,
                },
            )

            # 1. 读工具在默认「写操作需审批」策略下自动放行
            sess_read = (await client.post("/api/v1/chat/sessions", json={"title": "读取快捷对话"})).json()["id"]
            r_read = await client.post(
                f"/api/v1/chat/sessions/{sess_read}/messages/stream",
                json={"content": "看看当前快捷对话形象"},
            )
            assert r_read.status_code == 200
            evts_read = [json.loads(line[6:]) for line in r_read.text.splitlines() if line.startswith("data: ")]
            assert any("wharttest__quickchat_get_config" in names for names in seen_tool_names)
            assert not any(e["type"] == "approval_requested" for e in evts_read)
            assert evts_read[-1]["type"] == "done"
            read_reply = evts_read[-1]["assistantMessage"]["content"]
            assert "capsule-star" in read_reply
            assert '"maxSize": null' in read_reply
            assert "sizeRange" not in read_reply

            # 2. 写工具在默认「写操作需审批」策略下走统一审批暂停，确认后才写入 SVG 动画形象
            sess_write = (await client.post("/api/v1/chat/sessions", json={"title": "设置 SVG 形象"})).json()["id"]
            r_ask = await client.post(
                f"/api/v1/chat/sessions/{sess_write}/messages/stream",
                json={"content": "确认切换到切换矢量方案"},
            )
            assert r_ask.status_code == 200
            evts_ask = [json.loads(line[6:]) for line in r_ask.text.splitlines() if line.startswith("data: ")]
            req_evts = [e for e in evts_ask if e["type"] == "approval_requested"]
            assert len(req_evts) == 1
            req_id = req_evts[0]["toolCall"]["approvalId"]

            # 审批未允许前，形象尚未切换
            cfg_before = (await client.get("/api/v1/ai/quickchat-config")).json()
            assert cfg_before["selectedAvatarId"] == "capsule-star"

            r_allow = await client.post(
                f"/api/v1/chat/sessions/{sess_write}/approvals/{req_id}/stream",
                json={"decision": "allow"},
            )
            assert r_allow.status_code == 200
            evts_allow = [json.loads(line[6:]) for line in r_allow.text.splitlines() if line.startswith("data: ")]
            assert evts_allow[-1]["type"] == "done"

            cfg_after_svg = (await client.get("/api/v1/ai/quickchat-config")).json()
            svg_avatar = cfg_after_svg["selectedAvatar"]
            assert svg_avatar["name"] == "全息星灵"
            assert svg_avatar["renderType"] == "svg"
            assert svg_avatar["shape"] == "free"
            assert svg_avatar["size"] == 72
            assert "<svg" in svg_avatar["code"]

            # 3. 统一工具审批将该写工具设为「自动通过」后，可直接应用 3D HTML 数字人并记录 lastCalledMap
            r_pol = await client.put(
                "/api/v1/ai/tool-approval-rules",
                json={"rules": [{"tool": "wharttest__quickchat_set_avatar", "policy": "自动通过"}]},
            )
            assert r_pol.status_code == 200

            sess_html = (await client.post("/api/v1/chat/sessions", json={"title": "设置 3D 形象"})).json()["id"]
            r_html = await client.post(
                f"/api/v1/chat/sessions/{sess_html}/messages/stream",
                json={"content": "确认启用 3D 全息数字人"},
            )
            assert r_html.status_code == 200
            evts_html = [json.loads(line[6:]) for line in r_html.text.splitlines() if line.startswith("data: ")]
            assert not any(e["type"] == "approval_requested" for e in evts_html)
            assert evts_html[-1]["type"] == "done"

            cfg_after_html = (await client.get("/api/v1/ai/quickchat-config")).json()
            html_avatar = cfg_after_html["selectedAvatar"]
            assert html_avatar["renderType"] == "html"
            assert html_avatar["size"] == 80
            assert "Content-Security-Policy" not in html_avatar["code"]

            # 3a. 在新会话中通过 includeCode=true 直接读回当前启用形象的 HTML 源码
            sess_read_code = (await client.post("/api/v1/chat/sessions", json={"title": "读取当前源码"})).json()["id"]
            r_read_code = await client.post(
                f"/api/v1/chat/sessions/{sess_read_code}/messages/stream",
                json={"content": "看看当前源码"},
            )
            assert r_read_code.status_code == 200
            evts_read_code = [
                json.loads(line[6:]) for line in r_read_code.text.splitlines() if line.startswith("data: ")
            ]
            assert not any(e["type"] == "approval_requested" for e in evts_read_code)
            assert evts_read_code[-1]["type"] == "done"
            assert '<div class=\\"orb\\">' in evts_read_code[-1]["assistantMessage"]["content"]

            rules_now = (await client.get("/api/v1/ai/tool-approval-rules")).json()
            assert rules_now["lastCalledMap"].get("wharttest__quickchat_set_avatar", "").startswith("今天 ")

            # 3b. 支持突破 96px 限制及独立 width/height（如全身站立数字人 160x280）
            sess_tall = (await client.post("/api/v1/chat/sessions", json={"title": "全身站立数字人"})).json()["id"]
            r_tall = await client.post(
                f"/api/v1/chat/sessions/{sess_tall}/messages/stream",
                json={"content": "换成全身站立 3D 数字人"},
            )
            assert r_tall.status_code == 200
            evts_tall = [json.loads(line[6:]) for line in r_tall.text.splitlines() if line.startswith("data: ")]
            assert evts_tall[-1]["type"] == "done"

            cfg_after_tall = (await client.get("/api/v1/ai/quickchat-config")).json()
            tall_avatar = cfg_after_tall["selectedAvatar"]
            assert tall_avatar["width"] == 160
            assert tall_avatar["height"] == 280
            assert tall_avatar["size"] == 280

            # 4. 内置形象禁止删除，自定义形象可删除并自动回落默认形象
            del_builtin = await client.delete("/api/v1/ai/quickchat-config/avatars/capsule-star")
            assert del_builtin.status_code == 400

            del_custom = await client.delete(f"/api/v1/ai/quickchat-config/avatars/{tall_avatar['id']}")
            assert del_custom.status_code == 200
            assert del_custom.json()["selectedAvatarId"] == "capsule-star"
    finally:
        await mock_llm.aclose()


def test_quickchat_avatar_validation_isolation_and_snapshot_compat() -> None:
    svc = CoreAiGatewayService()

    # 1. 安全校验：拦截 SVG 脚本/事件/外链，HTML 外链，超大体积与非法图片地址
    with pytest.raises(ServiceError) as exc_svg_script:
        svc.save_quickchat_avatar(
            name="bad-svg",
            render_type="svg",
            code='<svg viewBox="0 0 10 10"><script>alert(1)</script></svg>',
        )
    assert exc_svg_script.value.code == "invalid_avatar_code"

    with pytest.raises(ServiceError) as exc_svg_event:
        svc.save_quickchat_avatar(
            name="bad-evt",
            render_type="svg",
            code='<svg viewBox="0 0 10 10" onload="alert(1)"><circle cx="5" cy="5" r="3"/></svg>',
        )
    assert exc_svg_event.value.code == "invalid_avatar_code"

    with pytest.raises(ServiceError) as exc_svg_href:
        svc.save_quickchat_avatar(
            name="bad-href",
            render_type="svg",
            code='<svg viewBox="0 0 10 10"><image href="https://evil.example/a.png"/></svg>',
        )
    assert exc_svg_href.value.code == "invalid_avatar_code"

    with pytest.raises(ServiceError) as exc_html_cdn:
        svc.save_quickchat_avatar(
            name="bad-cdn",
            render_type="html",
            code='<script src="https://cdn.example.com/three.js"></script>',
        )
    assert exc_html_cdn.value.code == "invalid_avatar_code"

    with pytest.raises(ServiceError) as exc_oversize:
        svc.save_quickchat_avatar(
            name="too-big",
            render_type="html",
            code="<div>" + ("a" * 2_200_000) + "</div>",
        )
    assert exc_oversize.value.code == "invalid_avatar_code"

    # 上限放宽到 2MB：超过旧 64KB 上限但仍在此范围内的 HTML/3D 形象可正常保存。
    saved_large = svc.save_quickchat_avatar(
        name="large-html",
        render_type="html",
        code="<div>" + ("a" * 1_200_000) + "</div>",
    )
    assert saved_large["avatar"]["renderType"] == "html"

    with pytest.raises(ServiceError) as exc_img:
        svc.save_quickchat_avatar(
            name="bad-img",
            render_type="image",
            image_url="javascript:alert(1)",
        )
    assert exc_img.value.code == "invalid_avatar_image"

    # 2. 按账号隔离：Alice 创建的定制形象不可被 Bob 读取、选用或删除
    saved = svc.save_quickchat_avatar(
        user_id="u-alice",
        name="Alice 数字人",
        render_type="svg",
        code=_SAMPLE_SVG,
    )
    alice_id = saved["avatar"]["id"]
    assert any(a["id"] == alice_id for a in svc.get_quickchat_config("u-alice")["customAvatars"])
    assert svc.get_quickchat_config("u-bob")["customAvatars"] == []

    with pytest.raises(ServiceError) as exc_bob_pick:
        svc.update_quickchat_config(user_id="u-bob", avatar_id=alice_id)
    assert exc_bob_pick.value.code == "avatar_not_found"

    with pytest.raises(ServiceError) as exc_bob_del:
        svc.delete_custom_quickchat_avatar(alice_id, user_id="u-bob")
    assert exc_bob_del.value.code == "avatar_not_found"

    # 3. 旧快照兼容性 + pickle 往返可序列化
    svc._custom_avatars.append(
        {
            "id": "custom-legacy1",
            "name": "旧快照形象",
            "shape": "circle",
            "icon": "sparkles",
            "color": "#00a0e9",
            "builtin": False,
        }
    )
    restored = pickle.loads(pickle.dumps(svc))
    assert isinstance(restored, CoreAiGatewayService)
    cfg = restored.get_quickchat_config("u-alice")
    legacy = next(a for a in cfg["customAvatars"] if a["id"] == "custom-legacy1")
    assert legacy["renderType"] == "preset"
    assert legacy["size"] == 40


def test_quickchat_avatar_unrestricted_size_and_inplace_resize() -> None:
    svc = CoreAiGatewayService()

    # 1. 支持大尺寸正方形（不再卡在 96px）
    large = svc.save_quickchat_avatar(
        user_id="u-alice",
        name="大图精灵",
        render_type="svg",
        size=240,
        code=_SAMPLE_SVG,
    )["avatar"]
    assert large["size"] == 240
    assert "width" not in large
    assert "height" not in large

    # 2. 支持独立宽高（如站立数字人）与原地尺寸修改，并可 pickle 序列化
    standing = svc.save_quickchat_avatar(
        user_id="u-alice",
        name="站立数字人",
        render_type="html",
        shape="free",
        width=160,
        height=280,
        code=_SAMPLE_HTML_3D,
    )["avatar"]
    assert standing["width"] == 160
    assert standing["height"] == 280
    assert standing["size"] == 280

    restored = pickle.loads(pickle.dumps(svc))
    cfg = restored.get_quickchat_config("u-alice")
    assert cfg["selectedAvatar"]["width"] == 160
    assert cfg["selectedAvatar"]["height"] == 280

    # 3. 传入 avatar_id + 新宽高原地缩放，保留 renderType 与 code
    resized = restored.save_quickchat_avatar(
        user_id="u-alice",
        avatar_id=standing["id"],
        width=200,
        height=340,
    )["avatar"]
    assert resized["id"] == standing["id"]
    assert resized["renderType"] == "html"
    assert "<div class=\"orb\">" in resized["code"]
    assert resized["width"] == 200
    assert resized["height"] == 340
    assert resized["size"] == 340

    # 仅传 square size 重设为正方形，清理旧 width/height
    squared = restored.save_quickchat_avatar(
        user_id="u-alice",
        avatar_id=standing["id"],
        size=180,
    )["avatar"]
    assert squared["size"] == 180
    assert "width" not in squared
    assert "height" not in squared

    # 4. 非正数与布尔值安全兜底，不崩溃
    tiny = restored.save_quickchat_avatar(
        user_id="u-alice",
        name="极小值兜底",
        render_type="svg",
        size=0,
        width=-10,
        height=True,  # type: ignore[arg-type]
        code=_SAMPLE_SVG,
    )["avatar"]
    assert tiny["size"] == 24
    assert tiny["width"] == 24
    assert "height" not in tiny

    bool_size = restored.save_quickchat_avatar(
        user_id="u-alice",
        name="布尔兜底",
        render_type="svg",
        size=True,  # type: ignore[arg-type]
        code=_SAMPLE_SVG,
    )["avatar"]
    assert bool_size["size"] == 68


def test_quickchat_config_self_heals_removed_builtin_avatar_selection() -> None:
    svc = CoreAiGatewayService()

    # 1. 模拟历史快照：用户曾选用已下线（仅保留 capsule-star）的内置形象 cube-mech
    svc._user_avatars["u-legacy"] = "cube-mech"

    cfg = svc.get_quickchat_config("u-legacy")
    assert [a["id"] for a in cfg["builtinAvatars"]] == ["capsule-star", "shield-guard", "jelly-spirit"]
    assert cfg["selectedAvatarId"] == "capsule-star"
    assert cfg["selectedAvatar"]["id"] == "capsule-star"
    # 默认内置形象换成自包含 HTML 的 星蓝，沿用 capsule-star id 以兼容存量选择。
    assert cfg["selectedAvatar"]["renderType"] == "html"
    assert cfg["selectedAvatar"]["shape"] == "free"
    assert cfg["selectedAvatar"]["name"] == "星蓝"
    html = cfg["selectedAvatar"]["code"]
    # 六组多图层状态：问候 / 跑测 / 通过 / 抓 Bug / 撒花 / 钓鱼。
    assert html.count("data:image/webp;base64,") == 24
    for mood in ("welcome", "coding", "pass", "alert", "celebrate", "fishing"):
        assert f'data-mood="{mood}"' in html
    assert html.count("sprite-img rig-container") == 6
    for layer in ("welcome-tail", "coding-gears", "pass-arm", "alert-lens", "celebrate-confetti", "fishing-rod"):
        assert layer in html
    assert "images/" not in html
    topbar_html = cfg["selectedAvatar"]["topbarCode"]
    assert topbar_html.count("data:image/webp;base64,") == 3
    for mood in ("check", "grumpy", "sleepy"):
        assert f'data-mood="{mood}"' in topbar_html
    guard = next(a for a in cfg["builtinAvatars"] if a["id"] == "shield-guard")
    assert guard["name"] == "盾牌守卫小宝"
    assert guard["renderType"] == "html"
    assert '<svg id="bot"' in guard["code"]
    for action in ("idle", "guard", "pass", "sprint", "sleep"):
        assert f"'{action}'" in guard["code"]
    jelly = next(a for a in cfg["builtinAvatars"] if a["id"] == "jelly-spirit")
    assert jelly["name"] == "软胶放大镜小精灵"
    assert jelly["renderType"] == "html"
    assert '<svg id="jelly"' in jelly["code"]
    for action in ("idle", "inspect", "bug", "pass", "sleep"):
        assert f"'{action}'" in jelly["code"]
    # 选择已被就地自愈，不再残留已删除形象的 id，且可被持久化快照带走
    assert svc._user_avatars["u-legacy"] == "capsule-star"
    restored = pickle.loads(pickle.dumps(svc))
    assert restored._user_avatars["u-legacy"] == "capsule-star"
    assert restored.get_quickchat_config("u-legacy")["selectedAvatarId"] == "capsule-star"

    # 2. 自定义形象的 cube 形状与图标能力不受内置形象精简影响
    custom = svc.save_quickchat_avatar(
        user_id="u-legacy",
        name="自定义方块形象",
        render_type="preset",
        shape="cube",
        icon="bot",
        color="#722ed1",
    )["avatar"]
    assert custom["shape"] == "cube"
    assert custom["icon"] == "bot"
    custom_cfg = svc.get_quickchat_config("u-legacy")
    assert custom_cfg["selectedAvatarId"] == custom["id"]
    assert custom_cfg["selectedAvatar"]["shape"] == "cube"
    assert [a["id"] for a in custom_cfg["builtinAvatars"]] == ["capsule-star", "shield-guard", "jelly-spirit"]


@pytest.mark.asyncio
async def test_quickchat_avatar_http_create_edit_validation_and_isolation() -> None:
    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1. 新建自定义 SVG 形象（直接粘贴代码）并立即启用
        r_create_svg = await client.post(
            "/api/v1/ai/quickchat-config/avatars",
            json={
                "name": "手动粘贴小猫",
                "renderType": "svg",
                "shape": "free",
                "size": 76,
                "code": _SAMPLE_SVG,
                "description": "粘贴的 2D 矢量代码",
                "activate": True,
            },
        )
        assert r_create_svg.status_code == 201, r_create_svg.text
        created_svg = r_create_svg.json()
        svg_id = created_svg["avatar"]["id"]
        assert svg_id.startswith("custom-")
        assert created_svg["avatar"]["name"] == "手动粘贴小猫"
        assert created_svg["avatar"]["renderType"] == "svg"
        assert created_svg["avatar"]["size"] == 76
        assert created_svg["config"]["selectedAvatarId"] == svg_id

        # 2. 再新建一个 HTML/3D 形象且不立即启用（activate=False）
        r_create_html = await client.post(
            "/api/v1/ai/quickchat-config/avatars",
            json={
                "name": "立绘数字人",
                "renderType": "html",
                "shape": "free",
                "width": 150,
                "height": 260,
                "code": _SAMPLE_HTML_3D,
                "activate": False,
            },
        )
        assert r_create_html.status_code == 201, r_create_html.text
        created_html = r_create_html.json()
        html_id = created_html["avatar"]["id"]
        assert created_html["avatar"]["width"] == 150
        assert created_html["avatar"]["height"] == 260
        assert created_html["config"]["selectedAvatarId"] == svg_id
        assert [a["id"] for a in created_html["config"]["customAvatars"]] == [svg_id, html_id]

        # 3. 原地编辑第一个形象：切换为 HTML 并更新宽高，保持列表顺序且自动同步到 selectedAvatar
        r_edit_first = await client.put(
            f"/api/v1/ai/quickchat-config/avatars/{svg_id}",
            json={
                "name": "小猫 · 3D 升级版",
                "renderType": "html",
                "shape": "free",
                "width": 120,
                "height": 180,
                "size": None,
                "code": _SAMPLE_HTML_3D,
                "description": "升级为 HTML 沙箱渲染",
                "activate": False,
            },
        )
        assert r_edit_first.status_code == 200, r_edit_first.text
        edited = r_edit_first.json()
        assert edited["avatar"]["id"] == svg_id
        assert edited["avatar"]["name"] == "小猫 · 3D 升级版"
        assert edited["avatar"]["renderType"] == "html"
        assert edited["avatar"]["width"] == 120
        assert edited["avatar"]["height"] == 180
        assert edited["avatar"]["size"] == 180
        assert "Content-Security-Policy" not in edited["avatar"]["code"]
        assert [a["id"] for a in edited["config"]["customAvatars"]] == [svg_id, html_id]
        assert edited["config"]["selectedAvatar"]["name"] == "小猫 · 3D 升级版"

        # 4. 仅改名（局部更新）保留既有 renderType/code/width/height
        r_rename = await client.put(
            f"/api/v1/ai/quickchat-config/avatars/{svg_id}",
            json={"name": "小猫 · 最终版"},
        )
        assert r_rename.status_code == 200, r_rename.text
        renamed = r_rename.json()["avatar"]
        assert renamed["name"] == "小猫 · 最终版"
        assert renamed["renderType"] == "html"
        assert renamed["width"] == 120
        assert renamed["height"] == 180
        assert '<div class="orb">' in renamed["code"]

        # 5. 编辑时切换为 preset 并重置回正方形，清理旧 code 与 width/height；传入 activate=True 切换选中
        r_to_preset = await client.put(
            f"/api/v1/ai/quickchat-config/avatars/{html_id}",
            json={
                "name": "极简徽章",
                "renderType": "preset",
                "shape": "badge",
                "icon": "bot",
                "color": "#722ed1",
                "size": 40,
                "width": None,
                "height": None,
                "activate": True,
            },
        )
        assert r_to_preset.status_code == 200, r_to_preset.text
        preset_body = r_to_preset.json()
        assert preset_body["avatar"]["renderType"] == "preset"
        assert preset_body["avatar"]["shape"] == "badge"
        assert "code" not in preset_body["avatar"]
        assert "width" not in preset_body["avatar"]
        assert "height" not in preset_body["avatar"]
        assert preset_body["config"]["selectedAvatarId"] == html_id

        # 6. 非法输入与只读保护：空名称、内置形象编辑、未知 ID、不安全代码均严格拒绝
        r_empty_name = await client.post(
            "/api/v1/ai/quickchat-config/avatars",
            json={"name": "   ", "renderType": "svg", "code": _SAMPLE_SVG},
        )
        assert r_empty_name.status_code == 400
        assert r_empty_name.json()["code"] == "empty_avatar_name"

        r_edit_builtin = await client.put(
            "/api/v1/ai/quickchat-config/avatars/capsule-star",
            json={"name": "篡改内置", "renderType": "svg", "code": _SAMPLE_SVG},
        )
        assert r_edit_builtin.status_code == 400
        assert r_edit_builtin.json()["code"] == "builtin_avatar_readonly"

        r_edit_missing = await client.put(
            "/api/v1/ai/quickchat-config/avatars/custom-nonexistent",
            json={"name": "不存在"},
        )
        assert r_edit_missing.status_code == 404
        assert r_edit_missing.json()["code"] == "avatar_not_found"

        r_bad_cdn = await client.post(
            "/api/v1/ai/quickchat-config/avatars",
            json={
                "name": "外链脚本",
                "renderType": "html",
                "code": '<script src="https://evil.example/x.js"></script>',
            },
        )
        assert r_bad_cdn.status_code == 400
        assert r_bad_cdn.json()["code"] == "invalid_avatar_code"

        r_bad_svg = await client.put(
            f"/api/v1/ai/quickchat-config/avatars/{svg_id}",
            json={
                "name": "注入脚本",
                "renderType": "svg",
                "code": '<svg viewBox="0 0 10 10"><script>alert(1)</script></svg>',
            },
        )
        assert r_bad_svg.status_code == 400
        assert r_bad_svg.json()["code"] == "invalid_avatar_code"


def test_quickchat_avatar_update_enforces_user_isolation() -> None:
    svc = CoreAiGatewayService()
    created = svc.create_custom_quickchat_avatar(
        user_id="u-alice",
        name="Alice 定制",
        render_type="svg",
        code=_SAMPLE_SVG,
    )
    aid = created["avatar"]["id"]

    with pytest.raises(ServiceError) as exc_other_edit:
        svc.update_custom_quickchat_avatar(aid, user_id="u-bob", name="Bob 篡改")
    assert exc_other_edit.value.code == "avatar_not_found"

    with pytest.raises(ServiceError) as exc_builtin:
        svc.update_custom_quickchat_avatar("capsule-star", user_id="u-alice", name="改内置")
    assert exc_builtin.value.code == "builtin_avatar_readonly"

    # Alice 本人编辑后仍可 pickle 持久化往返
    updated = svc.update_custom_quickchat_avatar(
        aid,
        user_id="u-alice",
        name="Alice 升级",
        render_type="html",
        code=_SAMPLE_HTML_3D,
        width=140,
        height=220,
    )
    restored = pickle.loads(pickle.dumps(svc))
    alice_cfg = restored.get_quickchat_config("u-alice")
    assert alice_cfg["selectedAvatar"]["name"] == "Alice 升级"
    assert alice_cfg["selectedAvatar"]["width"] == 140
    assert alice_cfg["selectedAvatar"]["height"] == 220
    assert updated["avatar"]["id"] == aid
    assert restored.get_quickchat_config("u-bob")["customAvatars"] == []


def test_quickchat_builtin_tools_read_code_on_demand_and_preserve_metadata_on_update() -> None:
    from wharttest_ai.builtin_tools import build_builtin_platform_tools

    svc = CoreAiGatewayService()
    current_uid = "u-alice"
    tools = {
        t.name: t
        for t in build_builtin_platform_tools(
            ai_gateway=svc,
            current_user_resolver=lambda: current_uid,
        )
    }
    get_tool = tools["wharttest__quickchat_get_config"]
    set_tool = tools["wharttest__quickchat_set_avatar"]

    def _call_get(**kwargs: Any) -> dict[str, Any]:
        return json.loads(get_tool.handler(get_tool.input_model.model_validate(kwargs)))

    def _call_set(**kwargs: Any) -> dict[str, Any]:
        return json.loads(set_tool.handler(set_tool.input_model.model_validate(kwargs)))

    # 准备多种类型的自定义形象：SVG（非当前）、HTTPS 图片、data URI 图片、HTML（当前启用）
    svg_id = svc.create_custom_quickchat_avatar(
        user_id="u-alice",
        name="备用星灵",
        render_type="svg",
        shape="free",
        width=120,
        height=180,
        color="#00a0e9",
        description="备用 2D 矢量形象",
        code=_SAMPLE_SVG,
        activate=False,
    )["avatar"]["id"]
    http_img_id = svc.create_custom_quickchat_avatar(
        user_id="u-alice",
        name="外链猫咪",
        render_type="image",
        image_url="https://example.com/cat.png",
        activate=False,
    )["avatar"]["id"]
    data_img_id = svc.create_custom_quickchat_avatar(
        user_id="u-alice",
        name="内联猫咪",
        render_type="image",
        image_url="data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
        activate=False,
    )["avatar"]["id"]
    html_id = svc.create_custom_quickchat_avatar(
        user_id="u-alice",
        name="小猫-眯眯眼",
        render_type="html",
        shape="free",
        size=72,
        color="#f9822f",
        description="橘色小猫头，左右晃动",
        code=_SAMPLE_HTML_3D,
        activate=True,
    )["avatar"]["id"]

    # 1. 默认无参调用：保持轻量摘要，不吐出源码
    summary_only = _call_get()
    assert summary_only["selectedAvatarId"] == html_id
    assert summary_only["selectedAvatar"]["hasCode"] is True
    assert summary_only["selectedAvatar"]["codeLength"] > 0
    assert "code" not in summary_only["selectedAvatar"]
    assert "avatar" not in summary_only
    assert all("code" not in item for item in summary_only["customAvatars"])

    # 2. includeCode=True：仅展开当前选中形象的完整源码，列表中不重复吐出
    with_selected_code = _call_get(includeCode=True)
    assert '<div class="orb">' in with_selected_code["selectedAvatar"]["code"]
    assert "avatar" not in with_selected_code
    assert all("code" not in item for item in with_selected_code["customAvatars"])

    # 3. 指定非当前 avatarId：顶层 avatar 返回目标完整源码，selectedAvatar 与列表保持摘要
    by_svg_id = _call_get(avatarId=svg_id)
    assert by_svg_id["avatar"]["id"] == svg_id
    assert "<svg" in by_svg_id["avatar"]["code"]
    assert "code" not in by_svg_id["selectedAvatar"]
    assert all("code" not in item for item in by_svg_id["customAvatars"])

    # 4. 指定当前 avatarId 且同时传 includeCode=True：源码只出现在 avatar，不重复出现在 selectedAvatar
    by_html_id = _call_get(avatarId=html_id, includeCode=True)
    assert by_html_id["avatar"]["id"] == html_id
    assert '<div class="orb">' in by_html_id["avatar"]["code"]
    assert "code" not in by_html_id["selectedAvatar"]

    # 5. 图片形象详情：HTTPS 外链可返回 imageUrl，base64 data URI 仅返回元信息不撑爆上下文
    by_http_img = _call_get(avatarId=http_img_id)
    assert by_http_img["avatar"]["imageUrl"] == "https://example.com/cat.png"

    by_data_img = _call_get(avatarId=data_img_id)
    assert by_data_img["avatar"]["hasImage"] is True
    assert by_data_img["avatar"]["imageUrlType"] == "data_uri"
    assert by_data_img["avatar"]["imageLength"] > 0
    assert "imageUrl" not in by_data_img["avatar"]

    # 6. 未知 ID 与跨用户隔离：Bob 不能读取 Alice 的自定义形象源码
    missing_resp = _call_get(avatarId="custom-nonexistent")
    assert missing_resp["ok"] is False
    assert missing_resp["error"] == "avatar_not_found"

    current_uid = "u-bob"
    bob_peek = _call_get(avatarId=html_id)
    assert bob_peek["ok"] is False
    assert bob_peek["error"] == "avatar_not_found"

    # 7. 原地修改已有形象源码：不重传 renderType/name/size/color/description 时自动保留原元信息
    current_uid = "u-alice"
    fixed_html = '<!doctype html><html><body><div class="cat-fixed">ok</div></body></html>'
    save_resp = _call_set(avatarId=html_id, code=fixed_html)
    assert save_resp["ok"] is True
    assert save_resp["selectedAvatarId"] == html_id

    alice_selected = svc.get_quickchat_config("u-alice")["selectedAvatar"]
    assert alice_selected["id"] == html_id
    assert alice_selected["renderType"] == "html"
    assert alice_selected["name"] == "小猫-眯眯眼"
    assert alice_selected["shape"] == "free"
    assert alice_selected["size"] == 72
    assert alice_selected["color"] == "#f9822f"
    assert alice_selected["description"] == "橘色小猫头，左右晃动"
    assert '<div class="cat-fixed">ok</div>' in alice_selected["code"]

    # 非正方形形象仅更新 SVG 源码时保留原 width/height 与名称
    fixed_svg = _SAMPLE_SVG.replace("#00a0e9", "#ff7d00")
    save_svg_resp = _call_set(avatarId=svg_id, code=fixed_svg)
    assert save_svg_resp["ok"] is True
    alice_svg = svc.get_quickchat_config("u-alice")["selectedAvatar"]
    assert alice_svg["id"] == svg_id
    assert alice_svg["renderType"] == "svg"
    assert alice_svg["name"] == "备用星灵"
    assert alice_svg["width"] == 120
    assert alice_svg["height"] == 180
    assert "#ff7d00" in alice_svg["code"]

    # 8. 跨用户写隔离：Bob 传 Alice 的 avatarId + code 不会覆盖 Alice 的形象
    current_uid = "u-bob"
    bob_save = _call_set(avatarId=html_id, code="<div>bob</div>")
    assert bob_save["ok"] is True
    assert bob_save["avatar"]["id"] != html_id
    alice_html = next(
        a for a in svc.get_quickchat_config("u-alice")["customAvatars"] if a["id"] == html_id
    )
    assert '<div class="cat-fixed">ok</div>' in alice_html["code"]
