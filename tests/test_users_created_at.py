from __future__ import annotations

from wharttest_server.app import create_app
from wharttest_server.asgi_client import AsgiTestClient
from wharttest_server.runtime import PlatformRuntime
from wharttest_services.identity.common import LEGACY_USER_CREATED_AT


def _legacy_raw_user() -> dict[str, object]:
    """模拟旧快照恢复的存量用户：与现行字段一致但没有 createdAt。"""""
    return {
        "id": "u-legacy",
        "tenantId": "t-1",
        "email": "legacy.created@example.com",
        "displayName": "存量用户",
        "role": "tester",
        "orgId": "",
        "orgName": "",
        "status": "active",
        "presence": "离线",
        "lastActiveLabel": "刚刚",
        "passwordHash": "not-a-real-hash",
        "mfaEnabled": False,
        "mfaSecret": None,
        "recoveryCodes": [],
        "lastLoginAt": "",
        "avatarSeed": "legacy",
        "avatarRev": "",
    }


def test_users_list_returns_created_at_and_sorts_desc() -> None:
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        r_users = client.get("/api/v1/users")
        assert r_users.status_code == 200
        items = r_users.json()["items"]
        assert items
        # 契约映射：每个成员都带 createdAt，种子管理员是可读的基线时间。
        assert all(u.get("createdAt") for u in items)
        admin = next(u for u in items if u["id"] == "u-admin")
        assert admin["createdAt"] == LEGACY_USER_CREATED_AT

        # 新邀请的成员写真实创建时间戳；列表默认按创建时间倒序（最新在前）。
        r_invite = client.post(
            "/api/v1/users/invite",
            json={
                "email": "created.at@example.com",
                "displayName": "创建时间新成员",
                "role": "tester",
            },
        )
        assert r_invite.status_code == 200
        invited = r_invite.json()
        assert invited["createdAt"]
        assert invited["createdAt"] != LEGACY_USER_CREATED_AT

        r_again = client.get("/api/v1/users")
        assert r_again.status_code == 200
        assert r_again.json()["items"][0]["id"] == invited["id"]


def test_legacy_users_backfill_created_at_and_sort_last() -> None:
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        identity = rt.core.identity
        missing = _legacy_raw_user()
        identity._users["u-legacy"] = missing
        broken = _legacy_raw_user()
        broken["id"] = "u-legacy-broken"
        broken["email"] = "legacy.broken@example.com"
        broken["avatarSeed"] = "legacy-broken"
        # 存量脏数据：createdAt 非空但无法解析——保留原值、排序时排最后，绝不改写用户数据。
        broken["createdAt"] = "not-a-timestamp"
        identity._users["u-legacy-broken"] = broken

        r_users = client.get("/api/v1/users")
        assert r_users.status_code == 200
        items = r_users.json()["items"]
        by_id = {u["id"]: u for u in items}

        # 缺 createdAt 的存量成员：首次读取回填可读基线，且写回 raw（下次快照落盘带上）。
        assert by_id["u-legacy"]["createdAt"] == LEGACY_USER_CREATED_AT
        assert missing["createdAt"] == LEGACY_USER_CREATED_AT
        # 无法解析的时间保留原值并排到最后（新邀请成员在其之前）。
        assert by_id["u-legacy-broken"]["createdAt"] == "not-a-timestamp"
        assert items[-1]["id"] == "u-legacy-broken"
        assert items[0]["createdAt"] != "not-a-timestamp"


def test_users_list_sort_query_whitelist_directions_and_fallback() -> None:
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        invited_ids: list[str] = []
        for display_name in ("Beta", "Alpha", "Gamma"):
            resp = client.post(
                "/api/v1/users/invite",
                json={
                    "email": f"{display_name.lower()}@example.com",
                    "displayName": display_name,
                    "role": "tester",
                },
            )
            assert resp.status_code == 200, resp.text
            invited_ids.append(resp.json()["id"])

        default = client.get("/api/v1/users").json()
        assert [u["displayName"] for u in default["items"] if u["id"] in invited_ids] == [
            "Gamma",
            "Alpha",
            "Beta",
        ]

        asc = client.get(
            "/api/v1/users", params={"sort_by": "displayName", "sort_dir": "asc"}
        )
        assert asc.status_code == 200
        assert [u["displayName"] for u in asc.json()["items"] if u["id"] in invited_ids] == [
            "Alpha",
            "Beta",
            "Gamma",
        ]

        desc = client.get(
            "/api/v1/users", params={"sort_by": "displayName", "sort_dir": "desc"}
        )
        assert desc.status_code == 200
        assert [u["displayName"] for u in desc.json()["items"] if u["id"] in invited_ids] == [
            "Gamma",
            "Beta",
            "Alpha",
        ]

        created_asc = client.get(
            "/api/v1/users", params={"sort_by": "createdAt", "sort_dir": "asc"}
        ).json()
        assert [u["displayName"] for u in created_asc["items"] if u["id"] in invited_ids] == [
            "Beta",
            "Alpha",
            "Gamma",
        ]

        # 排序在分页切片之前：逐页拼接与整表升序口径一致。
        all_asc = asc.json()
        collected: list[str] = []
        page_count = max(1, (all_asc["total"] + 1) // 2)
        for page in range(1, page_count + 1):
            paged = client.get(
                "/api/v1/users",
                params={
                    "sort_by": "displayName",
                    "sort_dir": "asc",
                    "page": page,
                    "page_size": 2,
                },
            ).json()
            collected.extend(u["id"] for u in paged["items"])
        assert collected == [u["id"] for u in all_asc["items"]]

        # 白名单外的 sort_by 整体回落默认排序（创建时间倒序），非法方向回落默认方向。
        invalid_key = client.get(
            "/api/v1/users", params={"sort_by": "notAField", "sort_dir": "asc"}
        )
        assert invalid_key.status_code == 200
        assert [u["id"] for u in invalid_key.json()["items"]] == [
            u["id"] for u in default["items"]
        ]
        invalid_dir = client.get(
            "/api/v1/users", params={"sort_by": "displayName", "sort_dir": "sideways"}
        )
        assert invalid_dir.status_code == 200
        assert [u["displayName"] for u in invalid_dir.json()["items"] if u["id"] in invited_ids] == [
            "Gamma",
            "Beta",
            "Alpha",
        ]
