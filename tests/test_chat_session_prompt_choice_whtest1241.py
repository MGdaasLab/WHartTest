"""WHTEST-1241：一个对话切换了提示词，其它对话不跟着切换。

根因：所选提示词只有服务端一份全局生效项（所有会话、所有用户共用）。现在用户专题会话各自记住所选
（会话上的 promptId，PATCH /api/v1/chat/sessions/{id} 写入）；主会话用专属的主会话提示词、系统执行会话
沿用全局缺省，既有口径不变；旧会话缺字段时沿用现有默认（首次读到时补上当时生效的那一个）。
"""

from __future__ import annotations

from wharttest_server.app import create_app
from wharttest_server.asgi_client import AsgiTestClient


def _two_enabled_prompt_ids(client: AsgiTestClient) -> tuple[str, str]:
    prompts = client.get("/api/v1/chat/prompts").json()
    ids = [str(p["id"]) for p in prompts["items"] if p.get("enabled", True)]
    assert len(ids) >= 2, prompts
    active = str(prompts["activePromptId"] or ids[0])
    return active, next(i for i in ids if i != active)


def test_topic_sessions_keep_their_own_prompt_choice() -> None:
    app = create_app()
    with AsgiTestClient(app) as client:
        first, other = _two_enabled_prompt_ids(client)

        # 新建的专题会话从创建起就记住此刻全局生效的那一个。
        session_a = client.post("/api/v1/chat/sessions", json={"title": "会话 A"}).json()
        session_b = client.post("/api/v1/chat/sessions", json={"title": "会话 B"}).json()
        assert session_a["promptId"] == first
        assert session_b["promptId"] == first

        # 在 A 里切换：只写 A 自己的字段。
        switched = client.request(
            "PATCH", f"/api/v1/chat/sessions/{session_a['id']}", json={"promptId": other}
        )
        assert switched.status_code == 200, switched.text
        assert switched.json()["promptId"] == other

        # B 不跟着切换；重新读取（相当于刷新）后仍是各自所选。
        assert client.get(f"/api/v1/chat/sessions/{session_b['id']}").json()["promptId"] == first
        assert client.get(f"/api/v1/chat/sessions/{session_a['id']}").json()["promptId"] == other
        listed = {
            item["id"]: item
            for item in client.get(
                "/api/v1/chat/sessions", params={"summary_only": "true"}
            ).json()["items"]
        }
        assert listed[session_a["id"]]["promptId"] == other
        assert listed[session_b["id"]]["promptId"] == first

        # 会话级切换不动全局生效项：系统执行会话与没有自选的会话仍用它。
        assert client.get("/api/v1/chat/prompts").json()["activePromptId"] == first

        # 再切回：清除自选后回到此刻的缺省并就此固定。
        cleared = client.request(
            "PATCH", f"/api/v1/chat/sessions/{session_a['id']}", json={"promptId": ""}
        )
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["promptId"] == first


def test_prompt_choice_validation_main_and_system_sessions_keep_legacy_behaviour() -> None:
    app = create_app()
    with AsgiTestClient(app) as client:
        first, other = _two_enabled_prompt_ids(client)
        session = client.post("/api/v1/chat/sessions", json={"title": "校验用会话"}).json()

        # 所选提示词不存在 / 已停用：与全局切换同一套错误码，不落库。
        missing = client.request(
            "PATCH", f"/api/v1/chat/sessions/{session['id']}", json={"promptId": "p-missing"}
        )
        assert missing.status_code == 404
        assert missing.json()["code"] == "prompt_not_found"
        target = next(p for p in client.get("/api/v1/chat/prompts").json()["items"] if p["id"] == other)
        disabled = client.put(
            f"/api/v1/chat/prompts/{other}",
            json={
                "name": target["name"],
                "type": target["type"],
                "desc": target.get("desc", ""),
                "content": target["content"],
                "enabled": False,
            },
        )
        assert disabled.status_code == 200, disabled.text
        rejected = client.request(
            "PATCH", f"/api/v1/chat/sessions/{session['id']}", json={"promptId": other}
        )
        assert rejected.status_code == 400, rejected.text
        assert rejected.json()["code"] == "prompt_disabled"
        assert client.get(f"/api/v1/chat/sessions/{session['id']}").json()["promptId"] == first

        # 只有提示词、没有标题的 PATCH 是合法请求（不是「会话标题不能为空」）。
        assert (
            client.request(
                "PATCH", f"/api/v1/chat/sessions/{session['id']}", json={}
            ).status_code
            == 422
        )

        # 主会话用专属的主会话提示词：不保存自选（传一条可用的提示词，验证的是「不落到主会话上」）。
        main_session = client.get("/api/v1/chat/main-session").json()
        pinned_main = client.request(
            "PATCH", f"/api/v1/chat/sessions/{main_session['id']}", json={"promptId": first}
        )
        assert pinned_main.status_code == 200, pinned_main.text
        assert "promptId" not in pinned_main.json()

        # 系统执行会话沿用全局缺省：不保存自选，读回来也没有这个字段。
        rt = app.state.runtime
        system_session = rt.core.chat.create_session(
            {"title": "系统执行会话"},
            owner_user_id=rt.core.identity.current_user_id,
            tenant_id=rt.core.identity.current_tenant_id,
            origin="system",
        )
        pinned_system = client.request(
            "PATCH", f"/api/v1/chat/sessions/{system_session['id']}", json={"promptId": first}
        )
        assert pinned_system.status_code == 200, pinned_system.text
        assert "promptId" not in pinned_system.json()
        assert "promptId" not in client.get(f"/api/v1/chat/sessions/{system_session['id']}").json()


def test_legacy_sessions_without_the_field_keep_the_default_then_stay() -> None:
    app = create_app()
    with AsgiTestClient(app) as client:
        first, other = _two_enabled_prompt_ids(client)
        session = client.post("/api/v1/chat/sessions", json={"title": "旧会话"}).json()
        # 模拟升级前创建的旧会话：没有 promptId 字段。
        rt = app.state.runtime
        legacy = next(s for s in rt.core.chat._sessions if s.get("id") == session["id"])
        legacy.pop("promptId", None)

        # 缺字段时沿用现有默认：全局生效项是哪一条，它读出来就是哪一条。
        assert client.get(f"/api/v1/chat/sessions/{session['id']}").json()["promptId"] == first
        # 此后就固定在自己身上：别的入口再切全局生效项，它不跟着漂移。
        assert client.post("/api/v1/chat/prompts/select", json={"promptId": other}).status_code == 200
        assert client.get(f"/api/v1/chat/sessions/{session['id']}").json()["promptId"] == first

        # 所选提示词被停用后（用不了了）回落到此刻的全局缺省，不引用一个用不了的提示词。
        stale = next(s for s in rt.core.chat._sessions if s.get("id") == session["id"])
        stale["promptId"] = other
        target = next(p for p in client.get("/api/v1/chat/prompts").json()["items"] if p["id"] == other)
        disabled = client.put(
            f"/api/v1/chat/prompts/{other}",
            json={
                "name": target["name"],
                "type": target["type"],
                "desc": target.get("desc", ""),
                "content": target["content"],
                "enabled": False,
            },
        )
        assert disabled.status_code == 200, disabled.text
        fallback = client.get("/api/v1/chat/prompts").json()["activePromptId"]
        assert fallback != other
        assert client.get(f"/api/v1/chat/sessions/{session['id']}").json()["promptId"] == fallback
