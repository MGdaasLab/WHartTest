from __future__ import annotations

from wharttest_server.app import create_app
from wharttest_server.asgi_client import AsgiTestClient

SESSIONS_URL = "/api/v1/chat/sessions"


def _session_ids(client: AsgiTestClient) -> list[str]:
    payload = client.get(SESSIONS_URL).json()
    return [item["id"] for item in payload["items"]]


def test_rename_chat_session_updates_title_and_keeps_detail_shape() -> None:
    """PATCH 会话用于重命名；修复前该路由缺失，接口返回 405。"""
    app = create_app()
    with AsgiTestClient(app) as client:
        original_ids = _session_ids(client)
        original = client.get(f"{SESSIONS_URL}/sess-001").json()

        r = client.request(
            "PATCH", f"{SESSIONS_URL}/sess-001", json={"title": "  支付链路回归用例  "}
        )
        assert r.status_code == 200, r.text
        renamed = r.json()
        assert renamed["id"] == "sess-001"
        assert renamed["title"] == "支付链路回归用例"
        assert renamed["updatedAt"] == "刚刚"

        # 返回与 get_session 同构的完整会话对象（消息、统计、引用文件等都保留）
        fetched = client.get(f"{SESSIONS_URL}/sess-001").json()
        assert {k: v for k, v in renamed.items() if k != "serverNow"} == {
            k: v for k, v in fetched.items() if k != "serverNow"
        }
        # WHTEST-967：重命名新增 titleCustomized 标记（系统会话据此保留用户标题），其余键保持同构
        assert set(renamed) - {"titleCustomized"} == set(original)
        assert renamed["titleCustomized"] is True
        assert renamed["messages"] == original["messages"]
        assert renamed["stats"] == original["stats"]
        assert renamed["messageCount"] == original["messageCount"]

        # 列表体现新标题，且会话顺序不变
        listed = client.get(SESSIONS_URL).json()
        assert listed["total"] == 5
        assert [item["id"] for item in listed["items"]] == original_ids
        target = next(item for item in listed["items"] if item["id"] == "sess-001")
        assert target["title"] == "支付链路回归用例"
        assert target["updatedAt"] == "刚刚"


def test_rename_chat_session_rejects_blank_title_and_unknown_id() -> None:
    app = create_app()
    with AsgiTestClient(app) as client:
        original_title = client.get(f"{SESSIONS_URL}/sess-002").json()["title"]
        for bad_title in ("", "   ", None):
            r = client.request("PATCH", f"{SESSIONS_URL}/sess-002", json={"title": bad_title})
            assert r.status_code == 422, (bad_title, r.text)
            assert r.json()["code"] == "invalid_session_title"

        # body 缺少 title 同样按空标题拒绝
        r_missing = client.request("PATCH", f"{SESSIONS_URL}/sess-002", json={})
        assert r_missing.status_code == 422
        assert r_missing.json()["code"] == "invalid_session_title"

        # 校验失败不得改动标题
        assert client.get(f"{SESSIONS_URL}/sess-002").json()["title"] == original_title

        r_unknown = client.request("PATCH", f"{SESSIONS_URL}/sess-404", json={"title": "新标题"})
        assert r_unknown.status_code == 404, r_unknown.text
        assert r_unknown.json()["code"] == "session_not_found"


def test_delete_chat_session_removes_it_and_returns_remaining_total() -> None:
    """DELETE 会话；修复前该路由缺失，接口返回 405。"""
    app = create_app()
    with AsgiTestClient(app) as client:
        original_ids = _session_ids(client)

        created = client.post(SESSIONS_URL, json={"title": "待删除会话"}).json()
        assert _session_ids(client) == [created["id"], *original_ids]

        r_delete = client.delete(f"{SESSIONS_URL}/{created['id']}")
        assert r_delete.status_code == 200, r_delete.text
        assert r_delete.json() == {"deleted": created["id"], "remainingTotal": 5}

        # 列表不再包含该会话，其余顺序不变
        assert _session_ids(client) == original_ids
        assert client.get(f"{SESSIONS_URL}/{created['id']}").status_code == 404

        # 删除列表中已有会话，剩余会话顺序保持
        r_mid = client.delete(f"{SESSIONS_URL}/sess-002")
        assert r_mid.status_code == 200
        assert r_mid.json() == {"deleted": "sess-002", "remainingTotal": 4}
        assert _session_ids(client) == [sid for sid in original_ids if sid != "sess-002"]
        assert client.get(SESSIONS_URL).json()["total"] == 4

        # 重复删除未知 id 返回 404
        r_again = client.delete(f"{SESSIONS_URL}/sess-002")
        assert r_again.status_code == 404, r_again.text
        assert r_again.json()["code"] == "session_not_found"
