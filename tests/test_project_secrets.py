"""凭据配置（``/secrets``）：校验、只写不读、origin 绑定、到期派生、权限与留痕（design-v2 §2.1、§7.1、§9.1）。

全部不联网：需要出站的用例注入 ``httpx.MockTransport`` 假 Git 服务端。固定「今天」为 2026-11-26（UTC）。
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from wharttest_server import create_app
from wharttest_services.project_config.secretbox import MasterKey, SecretBox, kid_of_key, secret_aad

from tests.test_project_config_contracts import (
    ADMIN_EMAIL,
    ADMIN_PWD,
    ORIGIN,
    PWD,
    FakeGit,
    create_project,
    login,
    make_app,
    new_client,
    provision,
    repo_url,
)

ITEM_KEYS = {
    "id",
    "name",
    "kind",
    "description",
    "origin",
    "username",
    "expiresOn",
    "expireState",
    "daysLeft",
    "decryptable",
    "keys",
    "itemCount",
    "referencedBy",
    "createdBy",
    "createdByName",
    "createdAt",
    "updatedBy",
    "updatedByName",
    "updatedAt",
}
PLAIN = "plain-token-value"
KV_VALUES = ("s3cr3t-password", "-----BEGIN PRIVATE KEY-----\nMIIE\n-----END PRIVATE KEY-----\n")
KV_ITEMS = [{"key": "host", "value": "10.0.8.7"}, {"key": "password", "value": KV_VALUES[0]}]


async def _secret(client: httpx.AsyncClient, project_id: str, **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"name": "token", "origin": ORIGIN, "secret": PLAIN}
    body.update(overrides)
    resp = await client.post(f"/api/v1/projects/{project_id}/secrets", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _kv(client: httpx.AsyncClient, project_id: str, **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"name": "db", "kind": "kv", "items": [dict(item) for item in KV_ITEMS]}
    body.update(overrides)
    resp = await client.post(f"/api/v1/projects/{project_id}/secrets", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


DB_PASSWORD = "db-pass-9527"


async def _database(client: httpx.AsyncClient, project_id: str, **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": "pg-main",
        "kind": "database",
        "username": "db-user",
        "secret": DB_PASSWORD,
    }
    body.update(overrides)
    resp = await client.post(f"/api/v1/projects/{project_id}/secrets", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _listed(client: httpx.AsyncClient, project_id: str) -> list[dict[str, Any]]:
    payload = (await client.get(f"/api/v1/projects/{project_id}/secrets")).json()
    assert payload["total"] == len(payload["items"])
    return payload["items"]


async def _code(resp: httpx.Response) -> tuple[int, str]:
    return resp.status_code, str(resp.json().get("code"))


# ----------------------------------------------------------------------
# 增删改查
# ----------------------------------------------------------------------
async def test_secret_crud_and_case_insensitive_unique_name() -> None:
    async with new_client(make_app(FakeGit())) as client:
        await create_project(client, "sec-crud")
        created = await _secret(client, "sec-crud", name="Prod", description="d", username="ci")
        assert set(created) == ITEM_KEYS and created["id"].startswith("sec-") and len(created["id"]) == 36
        assert (created["name"], created["origin"], created["username"]) == ("Prod", ORIGIN, "ci")
        assert (created["kind"], created["keys"], created["itemCount"]) == ("token", [], None)  # 令牌类的两个新字段是空值
        assert created["expireState"] == "none" and created["daysLeft"] is None and created["decryptable"] is True
        assert (created["createdAt"], created["updatedAt"]) == (
            "2026-11-26T10:00:00+00:00",
            "2026-11-26T10:00:00+00:00",
        )
        assert "secret" not in created and PLAIN not in str(created)

        assert await _code(await client.post("/api/v1/projects/sec-crud/secrets", json={"name": "pROD", "origin": ORIGIN, "secret": "x"})) == (409, "secret_name_conflict")
        # 改成自身的大小写变体放行
        renamed = await client.put(f"/api/v1/projects/sec-crud/secrets/{created['id']}", json={"name": "PROD"})
        assert renamed.status_code == 200 and renamed.json()["name"] == "PROD"
        assert renamed.json()["createdBy"] == renamed.json()["updatedBy"] == "u-admin"

        other = await _secret(client, "sec-crud", name="ci")
        assert await _code(await client.put(f"/api/v1/projects/sec-crud/secrets/{other['id']}", json={"name": "prod"})) == (409, "secret_name_conflict")

        # 部分合并：没出现的键保持原值；文本给 "" = 清空
        merged = await client.put(f"/api/v1/projects/sec-crud/secrets/{created['id']}", json={"description": ""})
        assert merged.status_code == 200
        assert (merged.json()["description"], merged.json()["username"], merged.json()["name"]) == ("", "ci", "PROD")

        # 排序：lower(name), name
        for name in ("b", "A", "C", "D"):
            await _secret(client, "sec-crud", name=name)
        assert [item["name"] for item in await _listed(client, "sec-crud")] == ["A", "b", "C", "ci", "D", "PROD"]

        deleted = await client.delete(f"/api/v1/projects/sec-crud/secrets/{other['id']}")
        assert (deleted.status_code, deleted.json()) == (200, {"deleted": other["id"], "name": "ci"})
        assert [item["id"] for item in await _listed(client, "sec-crud") if item["id"] == other["id"]] == []
        assert await _code(await client.delete(f"/api/v1/projects/sec-crud/secrets/{other['id']}")) == (404, "secret_not_found")


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"name": ""}, "invalid_name"),
        ({"name": "   "}, "invalid_name"),
        ({"name": "n" * 65}, "invalid_name"),
        ({"name": "a\nb"}, "invalid_name"),
        ({"name": "a\x00b"}, "invalid_name"),
        ({"name": "a​b"}, "invalid_name"),  # 零宽空格
        ({"name": "a‮b"}, "invalid_name"),  # 双向控制
        ({"name": None}, "invalid_name"),
        ({"name": 42}, "invalid_name"),
        ({"description": "d" * 201}, "invalid_description"),
        ({"description": None}, "invalid_description"),
        ({"username": "a:b"}, "invalid_username"),
        ({"username": "u" * 129}, "invalid_username"),
        ({"origin": ""}, "invalid_origin"),
        ({"origin": "ftp://git.example.com"}, "invalid_origin"),
        ({"origin": "https://git.example.com/path"}, "invalid_origin"),
        ({"origin": "https://git_example.com"}, "invalid_origin"),
        ({"origin": "git.example.com:abc"}, "invalid_origin"),
        ({"origin": None}, "invalid_origin"),
        ({"expiresOn": "2026-02-30"}, "invalid_expires_on"),
        ({"expiresOn": "2026-13-01"}, "invalid_expires_on"),
        ({"expiresOn": "26-11-26"}, "invalid_expires_on"),
        ({"expiresOn": "2026/11/26"}, "invalid_expires_on"),
        ({"expiresOn": "2026-11-26 "}, "invalid_expires_on"),
        ({"expiresOn": 20261126}, "invalid_expires_on"),
        ({"secret": ""}, "invalid_secret"),
        ({"secret": None}, "invalid_secret"),
        ({"secret": "x" * 8193}, "invalid_secret"),
        ({"secret": "a\tb"}, "invalid_secret"),
    ],
)
async def test_secret_field_validation(overrides: dict[str, Any], code: str) -> None:
    async with new_client(make_app(FakeGit())) as client:
        await create_project(client, "sec-validate")
        assert await _code(await client.post("/api/v1/projects/sec-validate/secrets", json={"name": "k", "origin": ORIGIN, "secret": PLAIN, **overrides})) == (400, code)
        assert (await _listed(client, "sec-validate")) == []


async def test_secret_value_is_write_only_and_kept_when_blank() -> None:
    app = make_app(FakeGit())
    async with new_client(app) as client:
        await create_project(client, "sec-value")
        created = await _secret(client, "sec-value", username="git", secret="  " + PLAIN + "  ")
        path = f"/api/v1/projects/sec-value/secrets/{created['id']}"
        store = app.state.runtime.core.project_config._store
        stored = store.get_secret("t-1", "sec-value", created["id"])["secret_enc"]
        assert stored.startswith("v1:") and PLAIN not in stored and "\\x" not in stored

        # 编辑：缺省或 "" = 保留原值（只去首尾空白后加密）；null → 400
        kept = await client.put(path, json={"description": "d"})
        assert kept.status_code == 200
        assert store.get_secret("t-1", "sec-value", created["id"])["secret_enc"] == stored
        assert (await client.put(path, json={"secret": ""})).status_code == 200
        assert store.get_secret("t-1", "sec-value", created["id"])["secret_enc"] == stored
        assert await _code(await client.put(path, json={"secret": None})) == (400, "invalid_secret")
        assert await _code(await client.put(path, json={"secret": 12345})) == (400, "invalid_secret")

        # 留空保留时改 origin → 400；换 origin 并交新值 → 200
        assert await _code(await client.put(path, json={"origin": "http://10.0.8.7"})) == (400, "secret_origin_requires_value")
        rotated = await client.put(path, json={"origin": "http://10.0.8.7", "secret": "rotated-token"})
        assert rotated.status_code == 200 and rotated.json()["origin"] == "http://10.0.8.7"
        new_enc = store.get_secret("t-1", "sec-value", created["id"])["secret_enc"]
        assert new_enc != stored and new_enc.startswith("v1:") and "rotated-token" not in new_enc

        # 任何响应与列表都不带 secret 字段
        for payload in (created, kept.json(), rotated.json(), *(await _listed(client, "sec-value"))):
            assert "secret" not in payload and "rotated-token" not in str(payload) and PLAIN not in str(payload)

        # 未知键被忽略，不会当成令牌
        assert (
            await client.put(path, json={"token": "ignored", "note": "x"})
        ).status_code == 200
        assert store.get_secret("t-1", "sec-value", created["id"])["secret_enc"] == new_enc


# ----------------------------------------------------------------------
# 键值对类密文（kind = kv）
# ----------------------------------------------------------------------


async def test_kv_secret_crud_and_write_only_values() -> None:
    app = make_app(FakeGit())
    async with new_client(app) as client:
        await create_project(client, "sec-kv")
        created = await _kv(client, "sec-kv", name="测试库")
        assert set(created) == ITEM_KEYS and created["id"].startswith("skv-") and len(created["id"]) == 36
        assert (created["kind"], created["keys"], created["itemCount"]) == ("kv", ["host", "password"], 2)
        assert (created["origin"], created["username"], created["expiresOn"]) == (None, None, None)
        assert (created["expireState"], created["daysLeft"], created["description"]) == ("none", None, "")
        assert (created["decryptable"], created["referencedBy"]) == (True, [])
        assert all(value not in str(created) for value in KV_VALUES)
        store = app.state.runtime.core.project_config._store
        cipher = store.get_secret_kv("t-1", "sec-kv", created["id"])["items_cipher"]
        assert cipher.startswith("v1:") and all(value not in cipher for value in KV_VALUES) and "host" not in cipher

        # 列表：两类混在一起按 lower(name), name 排序；键值对不带令牌字段
        await _secret(client, "sec-kv", name="api-token")
        listed = await _listed(client, "sec-kv")
        assert [(item["name"], item["kind"]) for item in listed] == [("api-token", "token"), ("测试库", "kv")]
        assert (listed[1]["keys"], listed[1]["itemCount"], listed[1]["origin"], listed[1]["referencedBy"]) == (
            ["host", "password"],
            2,
            None,
            [],
        )
        assert all(value not in str(listed) for value in KV_VALUES)

        path = f"/api/v1/projects/sec-kv/secrets/{created['id']}"
        # 新增条目：追加在末尾
        added = await client.put(path, json={"items": [{"key": "port", "value": "5432"}]})
        assert added.status_code == 200 and added.json()["keys"] == ["host", "password", "port"]
        assert added.json()["itemCount"] == 3 and "5432" not in str(added.json())
        # 覆盖已有键：顺序不变；值不出现在响应里
        overwritten = await client.put(path, json={"items": [{"key": "password", "value": "rotated-" + KV_VALUES[0]}]})
        assert overwritten.json()["keys"] == ["host", "password", "port"] and "rotated-" not in str(overwritten.json())
        # 删除键不需要输入旧值；可与新增同时给；不存在的键忽略
        removed = await client.put(path, json={"removeKeys": ["host", "nope"], "items": [{"key": "user", "value": "alice"}]})
        assert removed.json()["keys"] == ["password", "port", "user"]
        # 只改名
        renamed = await client.put(path, json={"name": "生产库"})
        assert (renamed.json()["name"], renamed.json()["keys"]) == ("生产库", ["password", "port", "user"])
        assert renamed.json()["updatedByName"] == "管理员"
        row = store.get_secret_kv("t-1", "sec-kv", created["id"])
        assert row["rev"] == 4
        # 库里的密文解出来确实是「先删再增」合并后的条目（接口永远不给值，只能从密文验）
        service = app.state.runtime.core.project_config
        plain = json.loads(service._secret_box.decrypt(row["items_cipher"], aad=secret_aad("t-1", "sec-kv", row["id"])))
        assert plain == [
            {"key": "password", "value": "rotated-" + KV_VALUES[0]},
            {"key": "port", "value": "5432"},
            {"key": "user", "value": "alice"},
        ]
        # 多行值（私钥）照收，首尾空白去掉
        cert = await _kv(client, "sec-kv", name="cert", items=[{"key": "key", "value": "  " + KV_VALUES[1] + "  "}])
        assert cert["keys"] == ["key"]
        # 键按精确判：Host 与 host 是两个键
        assert (await _kv(client, "sec-kv", name="case", items=[{"key": "Host", "value": "a"}, {"key": "host", "value": "b"}]))[
            "keys"
        ] == ["Host", "host"]

        deleted = await client.delete(path)
        assert (deleted.status_code, deleted.json()) == (200, {"deleted": created["id"], "name": "生产库"})
        assert await _code(await client.delete(path)) == (404, "secret_not_found")


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({"kind": "password"}, "invalid_kind"),
        ({"kind": None}, "invalid_kind"),
        ({"kind": ["kv"]}, "invalid_kind"),
        ({"items": "host"}, "invalid_items"),
        ({"items": None}, "invalid_items"),
        ({"items": []}, "invalid_items"),
        ({"items": [{"key": "a"}]}, "invalid_items"),  # 缺 value
        ({"items": [["a", "b"]]}, "invalid_items"),  # 条目不是对象
        ({"items": [{"key": "", "value": "b"}]}, "invalid_items"),
        ({"items": [{"key": "   ", "value": "b"}]}, "invalid_items"),
        ({"items": [{"key": "a\x00b", "value": "b"}]}, "invalid_items"),
        ({"items": [{"key": "a​b", "value": "b"}]}, "invalid_items"),  # 零宽空格
        ({"items": [{"key": "k" * 129, "value": "b"}]}, "invalid_items"),
        ({"items": [{"key": 42, "value": "b"}]}, "invalid_items"),
        ({"items": [{"key": "a", "value": ""}]}, "invalid_items"),
        ({"items": [{"key": "a", "value": None}]}, "invalid_items"),
        ({"items": [{"key": "a", "value": 1}]}, "invalid_items"),
        ({"items": [{"key": "a", "value": "x" * 65537}]}, "invalid_items"),  # 单条超过 64 KiB
        ({"items": [{"key": "a", "value": "b"}, {"key": "a", "value": "c"}]}, "invalid_items"),  # 重复的键
        ({"items": [{"key": f"k{i}", "value": "v"} for i in range(51)]}, "invalid_items"),  # 超过 50 条
        ({"items": [{"key": f"k{i}", "value": "x" * 60000} for i in range(5)]}, "invalid_items"),  # 合计超过 256 KiB
        # 两类混填：键值对的请求体带了令牌专属字段
        ({"items": KV_ITEMS, "origin": ORIGIN}, "invalid_items"),
        ({"items": KV_ITEMS, "secret": "x"}, "invalid_items"),
        ({"items": KV_ITEMS, "username": "u"}, "invalid_items"),
        ({"items": KV_ITEMS, "expiresOn": "2027-01-01"}, "invalid_items"),
    ],
)
async def test_kv_field_validation(body: dict[str, Any], code: str) -> None:
    async with new_client(make_app(FakeGit())) as client:
        await create_project(client, "sec-kv-validate")
        resp = await client.post("/api/v1/projects/sec-kv-validate/secrets", json={"name": "kv", "kind": "kv", **body})
        assert await _code(resp) == (400, code), resp.text
        assert all(value not in resp.text for value in KV_VALUES)
        assert (await _listed(client, "sec-kv-validate")) == []


async def test_mixed_fill_points_at_the_offending_field() -> None:
    async with new_client(make_app(FakeGit())) as client:
        await create_project(client, "sec-mixed")
        base = "/api/v1/projects/sec-mixed/secrets"
        kv_with_origin = await client.post(base, json={"name": "kv", "kind": "kv", "items": KV_ITEMS, "origin": ORIGIN})
        assert (kv_with_origin.status_code, kv_with_origin.json()["code"], kv_with_origin.json()["data"]) == (
            400,
            "invalid_items",
            {"field": "origin"},
        )
        # 令牌类（含 kind 缺省）的请求体带了键值对专属字段
        for field in ("items", "removeKeys"):
            token = await client.post(
                base, json={"name": "k", "origin": ORIGIN, "secret": PLAIN, field: KV_ITEMS if field == "items" else ["a"]}
            )
            assert (token.status_code, token.json()["code"], token.json()["data"]) == (400, "invalid_items", {"field": field})
        # 两类都不带的字段照旧被忽略（与令牌类的未知键一致）
        assert (
            await client.post(
                base, json={"name": "k", "kind": "kv", "items": KV_ITEMS, "description": "ignored", "note": "x"}
            )
        ).status_code == 201
        # kind 显式写成 token 与缺省等价
        assert (await client.post(base, json={"name": "t", "kind": "token", "origin": ORIGIN, "secret": PLAIN})).status_code == 201


async def test_kv_update_rules() -> None:
    async with new_client(make_app(FakeGit())) as client:
        await create_project(client, "sec-kv-update")
        created = await _kv(client, "sec-kv-update")
        path = f"/api/v1/projects/sec-kv-update/secrets/{created['id']}"
        # 什么都没改
        for body in ({}, {"name": "db"}, {"items": [], "removeKeys": []}, {"removeKeys": ["nope"]}):
            assert await _code(await client.put(path, json=body)) == (400, "invalid_items"), body
        # 同一个键既改又删
        both = await client.put(path, json={"items": [{"key": "host", "value": "x"}], "removeKeys": ["host"]})
        assert await _code(both) == (400, "invalid_items") and KV_VALUES[0] not in both.text
        # removeKeys 的形态
        for bad in ("host", [""], [1], None):
            assert await _code(await client.put(path, json={"removeKeys": bad})) == (400, "invalid_items"), bad
        # items 的条目校验与创建一致
        assert await _code(await client.put(path, json={"items": [{"key": "port", "value": ""}]})) == (400, "invalid_items")
        assert await _code(await client.put(path, json={"items": [{"key": "a", "value": "x"}, {"key": "a", "value": "y"}]})) == (
            400,
            "invalid_items",
        )
        # 删到空
        assert await _code(await client.put(path, json={"removeKeys": ["host", "password"]})) == (400, "invalid_items")
        # 删到 1 条再增到 51 条
        assert (await client.put(path, json={"removeKeys": ["password"]})).status_code == 200
        many = [{"key": f"k{i}", "value": "v"} for i in range(50)]
        assert await _code(await client.put(path, json={"items": many})) == (400, "invalid_items")
        assert (await client.put(path, json={"items": many[:49]})).json()["itemCount"] == 50
        # 合计上限按合并后的条目算：4 × 65536 恰好到顶，再加 1 个字符就超
        full = await _kv(
            client, "sec-kv-update", name="big", items=[{"key": f"b{i}", "value": "x" * 65536} for i in range(4)]
        )
        assert full["itemCount"] == 4
        one_more = await client.put(f"/api/v1/projects/sec-kv-update/secrets/{full['id']}", json={"items": [{"key": "more", "value": "y"}]})
        assert await _code(one_more) == (400, "invalid_items")
        # kind 与路径 id 不符
        assert await _code(await client.put(path, json={"kind": "token", "name": "x"})) == (400, "invalid_kind")
        assert (await client.put(path, json={"kind": "kv", "name": "db2"})).status_code == 200
        # 令牌类的编辑同样不接受键值对的字段
        token = await _secret(client, "sec-kv-update", name="tok")
        token_path = f"/api/v1/projects/sec-kv-update/secrets/{token['id']}"
        assert await _code(await client.put(token_path, json={"items": KV_ITEMS})) == (400, "invalid_items")
        assert await _code(await client.put(token_path, json={"kind": "kv", "name": "x"})) == (400, "invalid_kind")
        assert (await client.put(token_path, json={"kind": "token", "name": "tok2"})).status_code == 200


# ----------------------------------------------------------------------
# 数据库凭证类密文（kind = database）
# ----------------------------------------------------------------------


async def test_database_secret_crud_write_only_and_update_rules() -> None:
    app = make_app(FakeGit())
    async with new_client(app) as client:
        await create_project(client, "sec-db")
        created = await _database(client, "sec-db")
        assert set(created) == ITEM_KEYS and created["id"].startswith("sdb-") and len(created["id"]) == 36
        assert created["kind"] == "database" and created["username"] == "db-user"
        assert (
            created["description"],
            created["origin"],
            created["expiresOn"],
            created["expireState"],
            created["daysLeft"],
            created["keys"],
            created["itemCount"],
            created["decryptable"],
            created["referencedBy"],
        ) == ("", None, None, "none", None, [], None, True, [])
        assert DB_PASSWORD not in str(created)
        store = app.state.runtime.core.project_config._store
        service = app.state.runtime.core.project_config
        row = store.get_secret_db("t-1", "sec-db", created["id"])
        original_enc = row["password_enc"]
        assert original_enc.startswith("v1:") and DB_PASSWORD not in original_enc
        assert (
            service._secret_box.decrypt(original_enc, aad=secret_aad("t-1", "sec-db", row["id"])) == DB_PASSWORD
        )

        # 列表：三类混在一起按 lower(name), name 排序；数据库凭据不带密码值
        await _secret(client, "sec-db", name="b-token")
        await _kv(client, "sec-db", name="a-kv")
        listed = await _listed(client, "sec-db")
        assert [(item["name"], item["kind"]) for item in listed] == [
            ("a-kv", "kv"),
            ("b-token", "token"),
            ("pg-main", "database"),
        ]
        assert all(DB_PASSWORD not in str(item) for item in listed)

        path = f"/api/v1/projects/sec-db/secrets/{created['id']}"
        # 编辑：部分合并；缺省或 "" = 保留原密码；null / 非字符串 → 400 invalid_secret
        renamed = await client.put(path, json={"username": "ro"})
        assert renamed.status_code == 200 and renamed.json()["username"] == "ro"
        assert renamed.json()["name"] == "pg-main"
        assert store.get_secret_db("t-1", "sec-db", created["id"])["password_enc"] == original_enc
        edited = await client.put(path, json={"name": "PG"})
        assert edited.status_code == 200 and edited.json()["name"] == "PG"
        assert store.get_secret_db("t-1", "sec-db", created["id"])["password_enc"] == original_enc
        assert (await client.put(path, json={"secret": ""})).status_code == 200
        assert store.get_secret_db("t-1", "sec-db", created["id"])["password_enc"] == original_enc
        assert await _code(await client.put(path, json={"secret": None})) == (400, "invalid_secret")
        assert await _code(await client.put(path, json={"secret": 123})) == (400, "invalid_secret")
        rotated = await client.put(path, json={"secret": " new-db-pass "})
        assert rotated.status_code == 200 and "new-db-pass" not in rotated.text
        new_enc = store.get_secret_db("t-1", "sec-db", created["id"])["password_enc"]
        assert new_enc != original_enc and new_enc.startswith("v1:") and "new-db-pass" not in new_enc
        assert (
            service._secret_box.decrypt(new_enc, aad=secret_aad("t-1", "sec-db", created["id"]))
            == "new-db-pass"
        )
        # 未知键被忽略，不会当成密码
        assert (await client.put(path, json={"token": "ignored", "note": "x"})).status_code == 200
        assert store.get_secret_db("t-1", "sec-db", created["id"])["password_enc"] == new_enc

        # kind 与路径 id 不符、混填另一类的字段
        assert await _code(await client.put(path, json={"kind": "token", "name": "x"})) == (400, "invalid_kind")
        assert await _code(await client.put(path, json={"kind": "kv", "name": "x"})) == (400, "invalid_kind")
        for field, value in (
            ("origin", ORIGIN),
            ("description", "d"),
            ("expiresOn", "2027-01-01"),
            ("items", KV_ITEMS),
            ("removeKeys", ["a"]),
        ):
            resp = await client.put(path, json={field: value})
            assert (resp.status_code, resp.json()["code"], resp.json()["data"]) == (
                400,
                "invalid_items",
                {"field": field},
            ), field

        deleted = await client.delete(path)
        assert (deleted.status_code, deleted.json()) == (200, {"deleted": created["id"], "name": "PG"})
        assert await _code(await client.delete(path)) == (404, "secret_not_found")
        assert store.get_secret_db("t-1", "sec-db", created["id"]) is None


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({"name": "", "kind": "database", "username": "u", "secret": PLAIN}, "invalid_name"),
        ({"name": "n" * 65, "kind": "database", "username": "u", "secret": PLAIN}, "invalid_name"),
        ({"name": "db", "kind": "database", "secret": PLAIN}, "invalid_username"),
        ({"name": "db", "kind": "database", "username": "", "secret": PLAIN}, "invalid_username"),
        ({"name": "db", "kind": "database", "username": "a:b", "secret": PLAIN}, "invalid_username"),
        ({"name": "db", "kind": "database", "username": "u" * 129, "secret": PLAIN}, "invalid_username"),
        ({"name": "db", "kind": "database", "username": "u"}, "invalid_secret"),
        ({"name": "db", "kind": "database", "username": "u", "secret": ""}, "invalid_secret"),
        ({"name": "db", "kind": "database", "username": "u", "secret": None}, "invalid_secret"),
        ({"name": "db", "kind": "database", "username": "u", "secret": "x" * 8193}, "invalid_secret"),
        # 混填另一类的专属字段
        ({"name": "db", "kind": "database", "username": "u", "secret": PLAIN, "origin": ORIGIN}, "invalid_items"),
        ({"name": "db", "kind": "database", "username": "u", "secret": PLAIN, "description": "d"}, "invalid_items"),
        ({"name": "db", "kind": "database", "username": "u", "secret": PLAIN, "expiresOn": "2027-01-01"}, "invalid_items"),
        ({"name": "db", "kind": "database", "username": "u", "secret": PLAIN, "items": KV_ITEMS}, "invalid_items"),
    ],
)
async def test_database_secret_field_validation(body: dict[str, Any], code: str) -> None:
    async with new_client(make_app(FakeGit())) as client:
        await create_project(client, "sec-db-validate")
        resp = await client.post("/api/v1/projects/sec-db-validate/secrets", json=body)
        assert await _code(resp) == (400, code), resp.text
        assert PLAIN not in resp.text
        assert (await _listed(client, "sec-db-validate")) == []


async def test_database_secret_name_is_unique_across_three_kinds_and_scoped() -> None:
    async with new_client(make_app(FakeGit())) as client:
        await create_project(client, "sec-db-name")
        await create_project(client, "sec-db-other")
        base = "/api/v1/projects/sec-db-name/secrets"
        db = await _database(client, "sec-db-name", name="shared")
        assert await _code(await client.post(base, json={"name": "SHARED", "origin": ORIGIN, "secret": PLAIN})) == (
            409,
            "secret_name_conflict",
        )
        assert await _code(
            await client.post(base, json={"name": "Shared", "kind": "kv", "items": KV_ITEMS})
        ) == (409, "secret_name_conflict")
        assert await _code(
            await client.post(base, json={"name": "shared", "kind": "database", "username": "u", "secret": PLAIN})
        ) == (409, "secret_name_conflict")
        await _secret(client, "sec-db-name", name="tok")
        await _kv(client, "sec-db-name", name="kv")
        path = f"{base}/{db['id']}"
        assert await _code(await client.put(path, json={"name": "TOK"})) == (409, "secret_name_conflict")
        assert await _code(await client.put(path, json={"name": "KV"})) == (409, "secret_name_conflict")
        assert (await client.put(path, json={"name": "SHARED"})).status_code == 200  # 自身大小写变体放行
        # 别的项目不受影响；跨项目 / 不存在 → 404
        assert (await _database(client, "sec-db-other", name="shared"))["name"] == "shared"
        assert await _code(await client.put(f"{base}/sdb-missing", json={"name": "x"})) == (404, "secret_not_found")
        foreign = await _database(client, "sec-db-other", name="foreign")
        assert await _code(await client.put(f"{base}/{foreign['id']}", json={"name": "x"})) == (404, "secret_not_found")
        assert await _code(await client.delete(f"{base}/{foreign['id']}")) == (404, "secret_not_found")


async def test_database_secret_undecryptable_under_another_master_key() -> None:
    box = SecretBox()
    app = make_app(FakeGit(), secret_box=box)
    async with new_client(app) as client:
        await create_project(client, "sec-db-undec")
        db = await _database(client, "sec-db-undec")
        path = f"/api/v1/projects/sec-db-undec/secrets/{db['id']}"
        assert [item["decryptable"] for item in await _listed(client, "sec-db-undec")] == [True]

        key = bytes([1]) * 32
        box.bind(lambda: MasterKey(key, kid_of_key(key), "memory"))
        assert [item["decryptable"] for item in await _listed(client, "sec-db-undec")] == [False]
        # 只改名称 / 用户名不需要解密密文
        assert (await client.put(path, json={"name": "renamed", "username": "u2"})).status_code == 200
        # 重录密码用新密钥加密，恢复可解密
        assert (await client.put(path, json={"secret": "re-entered"})).status_code == 200
        assert [item["decryptable"] for item in await _listed(client, "sec-db-undec")] == [True]

        box.bind(lambda: MasterKey(b"", "", "invalid"))
        assert [item["decryptable"] for item in await _listed(client, "sec-db-undec")] == [False]
        assert await _code(await client.put(path, json={"secret": "again"})) == (503, "secret_key_unavailable")
        assert (await client.put(path, json={"name": "still-renamable"})).status_code == 200


async def test_database_secret_permission_matrix() -> None:
    await _permission_matrix({"name": "k", "kind": "database", "username": "u", "secret": PLAIN})


async def test_secret_name_is_unique_across_both_kinds() -> None:
    async with new_client(make_app(FakeGit())) as client:
        await create_project(client, "sec-kv-name")
        base = "/api/v1/projects/sec-kv-name/secrets"
        token = await _secret(client, "sec-kv-name", name="db")
        assert await _code(await client.post(base, json={"name": "DB", "kind": "kv", "items": KV_ITEMS})) == (409, "secret_name_conflict")
        kv = await _kv(client, "sec-kv-name", name="Prod")
        assert await _code(await client.post(base, json={"name": "pROD", "origin": ORIGIN, "secret": PLAIN})) == (409, "secret_name_conflict")
        # 改名撞上另一类
        kv_path, token_path = f"{base}/{kv['id']}", f"{base}/{token['id']}"
        assert await _code(await client.put(kv_path, json={"name": "DB"})) == (409, "secret_name_conflict")
        assert await _code(await client.put(token_path, json={"name": "prod"})) == (409, "secret_name_conflict")
        # 自身的大小写变体放行；改名与改条目一起给时同名判定在前
        assert (await client.put(kv_path, json={"name": "PROD"})).status_code == 200
        assert await _code(await client.put(kv_path, json={"name": "db", "items": [{"key": "x", "value": "y"}]})) == (409, "secret_name_conflict")
        assert (await client.put(token_path, json={"name": "Db"})).status_code == 200
        # 别的项目不受影响
        await create_project(client, "sec-kv-name-2")
        assert (await _kv(client, "sec-kv-name-2", name="db"))["name"] == "db"


async def test_kv_secret_scope_and_repository_credentials_only_see_tokens() -> None:
    fake = FakeGit()
    fake.stub("api")
    async with new_client(make_app(fake)) as client:
        await create_project(client, "sec-kv-scope-a")
        await create_project(client, "sec-kv-scope-b")
        base = "/api/v1/projects/sec-kv-scope-a"
        foreign = await _kv(client, "sec-kv-scope-b")
        assert await _code(await client.put(f"{base}/secrets/{foreign['id']}", json={"name": "x"})) == (404, "secret_not_found")
        assert await _code(await client.delete(f"{base}/secrets/{foreign['id']}")) == (404, "secret_not_found")
        local = await _kv(client, "sec-kv-scope-a")
        # 仓库拿键值对当凭据：入口就是 404 secret_not_found（data.field = secretId），不出站
        for secret_id in (local["id"], foreign["id"]):
            created = await client.post(f"{base}/repos", json={"url": repo_url("api"), "secretId": secret_id})
            assert (created.status_code, created.json()["code"], created.json()["data"]) == (
                404,
                "secret_not_found",
                {"field": "secretId"},
            )
        assert fake.requests == []
        # 仓库引用令牌后：令牌的引用判定照旧，键值对不受影响、随时可删
        token = await _secret(client, "sec-kv-scope-a", name="tok")
        repo = await client.post(f"{base}/repos", json={"url": repo_url("api"), "secretId": token["id"]})
        assert repo.status_code == 201, repo.text
        by_id = {item["id"]: item for item in await _listed(client, "sec-kv-scope-a")}
        assert by_id[token["id"]]["referencedBy"] == [{"repoId": repo.json()["id"], "repoName": "api"}]
        assert by_id[local["id"]]["referencedBy"] == [] and by_id[local["id"]]["kind"] == "kv"
        assert (await client.delete(f"{base}/secrets/{local['id']}")).status_code == 200
        assert await _code(await client.delete(f"{base}/secrets/{token['id']}")) == (409, "secret_in_use")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("gitlab.example.com", "https://gitlab.example.com"),
        ("HTTPS://GitLab.Example.COM", "https://gitlab.example.com"),
        ("https://gitlab.example.com.", "https://gitlab.example.com"),
        ("https://gitlab.example.com:443", "https://gitlab.example.com"),
        ("http://gitlab.example.com:80", "http://gitlab.example.com"),
        ("https://gitlab.example.com:8443", "https://gitlab.example.com:8443"),
        ("https://[2001:db8::1]:8443", "https://[2001:db8::1]:8443"),
        ("[2001:db8::1]", "https://[2001:db8::1]"),
        ("https://10.0.8.7", "https://10.0.8.7"),
    ],
)
async def test_origin_is_normalized(raw: str, expected: str) -> None:
    async with new_client(make_app(FakeGit())) as client:
        await create_project(client, "sec-origin")
        assert (await _secret(client, "sec-origin", origin=raw))["origin"] == expected


async def test_expiry_state_is_derived_on_the_server() -> None:
    async with new_client(make_app(FakeGit())) as client:
        await create_project(client, "sec-expiry")
        cases = {
            "2026-11-25": ("expired", -1),
            "2026-11-26": ("expired", 0),
            "2026-11-27": ("soon", 1),
            "2026-12-10": ("soon", 14),
            "2026-12-11": ("ok", 15),
            None: ("none", None),
        }
        for index, (expires, expected) in enumerate(cases.items()):
            item = await _secret(client, "sec-expiry", name=f"k{index}", expiresOn=expires)
            assert (item["expiresOn"], item["expireState"], item["daysLeft"]) == (expires, *expected)
        # 清空有效期：null 与 "" 都是「未填」
        first = (await _listed(client, "sec-expiry"))[0]["id"]
        assert (await client.put(f"/api/v1/projects/sec-expiry/secrets/{first}", json={"expiresOn": None})).json()[
            "expireState"
        ] == "none"
        second = (await _listed(client, "sec-expiry"))[1]["id"]
        cleared = await client.put(f"/api/v1/projects/sec-expiry/secrets/{second}", json={"expiresOn": ""})
        assert (cleared.json()["expiresOn"], cleared.json()["expireState"]) == (None, "none")


async def test_referenced_secret_cannot_be_deleted_or_change_origin() -> None:
    fake = FakeGit()
    fake.stub("api")
    async with new_client(make_app(fake)) as client:
        await create_project(client, "sec-ref")
        secret = await _secret(client, "sec-ref")
        repo = await client.post(
            "/api/v1/projects/sec-ref/repos",
            json={"url": repo_url("api"), "secretId": secret["id"]},
        )
        assert repo.status_code == 201, repo.text
        path = f"/api/v1/projects/sec-ref/secrets/{secret['id']}"
        listed = (await _listed(client, "sec-ref"))[0]
        assert listed["referencedBy"] == [{"repoId": repo.json()["id"], "repoName": "api"}]

        denied = await client.delete(path)
        assert (denied.status_code, denied.json()["code"], denied.json()["data"]) == (
            409,
            "secret_in_use",
            {"referencedBy": [{"repoId": repo.json()["id"], "repoName": "api"}]},
        )
        # 留空保留时换 origin 是 400；带上新令牌值再换 origin 才撞到「被引用不可改 origin」
        assert await _code(await client.put(path, json={"origin": "http://10.0.8.7", "secret": "new"})) == (409, "secret_in_use")
        # 更新令牌值、名称、用户名不受引用影响
        assert (await client.put(path, json={"secret": "rotated"})).status_code == 200
        assert (await client.put(path, json={"name": "renamed", "username": "deploy"})).status_code == 200
        assert (await client.delete(f"/api/v1/projects/sec-ref/repos/{repo.json()['id']}")).status_code == 200
        assert (await client.delete(path)).status_code == 200


# ----------------------------------------------------------------------
# 权限与作用域
# ----------------------------------------------------------------------
async def test_secret_permission_matrix() -> None:
    await _permission_matrix({"name": "k", "origin": ORIGIN, "secret": PLAIN})


async def test_kv_secret_permission_matrix() -> None:
    """键值对类走同一个权限点 ``project.secret.manage``：矩阵与令牌类逐条相同。"""
    await _permission_matrix({"name": "k", "kind": "kv", "items": [dict(item) for item in KV_ITEMS]})


async def _permission_matrix(body: dict[str, Any]) -> None:
    app = make_app(FakeGit(), require_auth=True)
    async with new_client(app) as admin:
        await login(admin, ADMIN_EMAIL, ADMIN_PWD)
        await create_project(admin, "sec-perm")
        await create_project(admin, "sec-archived")
        # 角色不能没有权限点（空集会被兜底成 project.view）：用一个与项目配置无关的点表示「无权限」。
        nothing = await provision(admin, "sec_nothing", ["approval.view"], "sec-nothing@example.com")
        writer = await provision(admin, "sec_writer", ["project.view", "project.write"], "sec-writer@example.com")
        keeper = await provision(admin, "sec_keeper", ["project.view", "project.secret.manage"], "sec-keeper@example.com")
        await provision(admin, "sec_outsider", ["project.view", "project.secret.manage"], "sec-outsider@example.com")
        for name in (nothing, writer, keeper):
            assert (await admin.post("/api/v1/projects/sec-perm/members", json={"name": name})).status_code == 200
        assert (await admin.post("/api/v1/projects/sec-archived/members", json={"name": keeper})).status_code == 200
        assert (await admin.post("/api/v1/projects/sec-archived/archive")).status_code == 200

        async with new_client(app) as nobody, new_client(app) as write, new_client(app) as keep, new_client(app) as out:
            await login(nobody, "sec-nothing@example.com", PWD)
            await login(write, "sec-writer@example.com", PWD)
            await login(keep, "sec-keeper@example.com", PWD)
            await login(out, "sec-outsider@example.com", PWD)

            # 无权限点：读与写都是 403（先于项目是否存在）
            assert await _code(await nobody.get("/api/v1/projects/sec-perm/secrets")) == (403, "permission_denied")
            assert await _code(await nobody.post("/api/v1/projects/sec-perm/secrets", json=body)) == (403, "permission_denied")
            assert await _code(await nobody.post("/api/v1/projects/does-not-exist/secrets", json=body)) == (403, "permission_denied")

            # 仅 project.write：密钥没有超集，读得到、写不了
            assert (await write.get("/api/v1/projects/sec-perm/secrets")).status_code == 200
            assert await _code(await write.post("/api/v1/projects/sec-perm/secrets", json=body)) == (403, "permission_denied")

            # 非成员：项目不可见 → 404
            assert await _code(await out.get("/api/v1/projects/sec-perm/secrets")) == (404, "project_not_found")
            assert await _code(await out.post("/api/v1/projects/sec-perm/secrets", json=body)) == (404, "project_not_found")

            created = await keep.post("/api/v1/projects/sec-perm/secrets", json=body)
            assert created.status_code == 201 and created.json()["createdByName"] == "sec-keeper"
            assert created.json()["createdBy"] != "u-admin"

            # 归档项目：读照常，写一律 400 project_archived
            assert (await keep.get("/api/v1/projects/sec-archived/secrets")).status_code == 200
            assert await _code(await keep.post("/api/v1/projects/sec-archived/secrets", json=body)) == (400, "project_archived")
            target = f"/api/v1/projects/sec-archived/secrets/{created.json()['id']}"
            assert await _code(await keep.put(target, json={"name": "x"})) == (400, "project_archived")
            assert await _code(await keep.delete(target)) == (400, "project_archived")


async def test_secret_scope_is_tenant_project_and_id() -> None:
    fake = FakeGit()
    fake.stub("api")
    async with new_client(make_app(fake)) as client:
        await create_project(client, "sec-scope-a")
        await create_project(client, "sec-scope-b")
        foreign = await _secret(client, "sec-scope-b")
        base = f"/api/v1/projects/sec-scope-a/secrets/{foreign['id']}"
        assert await _code(await client.put(base, json={"name": "x"})) == (404, "secret_not_found")
        assert await _code(await client.delete(base)) == (404, "secret_not_found")
        # 请求体里的 secretId 不存在或不属本项目：404 secret_not_found（data.field），且不出站
        created = await client.post(
            "/api/v1/projects/sec-scope-a/repos", json={"url": repo_url("api"), "secretId": foreign["id"]}
        )
        assert (created.status_code, created.json()["code"], created.json()["data"]) == (
            404,
            "secret_not_found",
            {"field": "secretId"},
        )
        assert (await client.get("/api/v1/projects/sec-scope-a/repos")).json()["total"] == 0
        missing = await client.post("/api/v1/projects/sec-scope-a/repos", json={"url": repo_url("api"), "secretId": "sec-nope"})
        assert (missing.status_code, missing.json()["code"]) == (404, "secret_not_found")
        assert fake.requests == []


async def test_secret_limit_counts_all_kinds_and_project_delete_purges_them() -> None:
    app = make_app(FakeGit())
    async with new_client(app) as client:
        await create_project(client, "sec-limit")
        service = app.state.runtime.core.project_config
        actor = ("u-admin", "管理员")
        for index in range(60):
            await service.create_secret("t-1", "sec-limit", actor, {"name": f"k{index}", "origin": ORIGIN, "secret": PLAIN})
        for index in range(20):
            await service.create_secret(
                "t-1", "sec-limit", actor, {"name": f"kv{index}", "kind": "kv", "items": [{"key": "password", "value": PLAIN}]}
            )
        for index in range(20):
            await service.create_secret(
                "t-1",
                "sec-limit",
                actor,
                {"name": f"db{index}", "kind": "database", "username": "u", "secret": PLAIN},
            )
        base = "/api/v1/projects/sec-limit/secrets"
        assert await _code(await client.post(base, json={"name": "k100", "origin": ORIGIN, "secret": PLAIN})) == (400, "secret_limit_reached")
        assert await _code(await client.post(base, json={"name": "kv100", "kind": "kv", "items": [{"key": "a", "value": "b"}]})) == (400, "secret_limit_reached")
        assert await _code(
            await client.post(base, json={"name": "db100", "kind": "database", "username": "u", "secret": PLAIN})
        ) == (400, "secret_limit_reached")
        listed = await _listed(client, "sec-limit")
        assert (listed[0]["name"], len(listed)) == ("db0", 100) and {item["kind"] for item in listed} == {"token", "kv", "database"}

        # 删项目连带清理：三类密文一并消失
        assert (await client.delete("/api/v1/projects/sec-limit")).status_code == 200
        assert (
            service._store.list_secrets("t-1", "sec-limit") == []
            and service._store.list_secret_kvs("t-1", "sec-limit") == []
            and service._store.list_secret_dbs("t-1", "sec-limit") == []
        )
        await create_project(client, "sec-limit")
        assert (await client.get(base)).json() == {"items": [], "total": 0}


@pytest.mark.parametrize("value", ["not*base64*at all", "AAAA"])
async def test_master_key_unavailable_blocks_secret_writes(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    """不是 base64，或合法 base64 但解不出 32 字节：主密钥都是 invalid，写入 503、一行不落（两类都一样）。
    环境变量在 ``bind_persistence()`` 那一刻取值一次，所以两种取值各建一个应用（同一个应用上再改环境变量不会被重读）。"""
    monkeypatch.setenv("WHARTTEST_SECRET_KEY", value)
    app = create_app()
    async with new_client(app) as client:
        await create_project(client, "sec-key")
        base = "/api/v1/projects/sec-key/secrets"
        resp = await client.post(base, json={"name": "k", "origin": ORIGIN, "secret": PLAIN})
        assert await _code(resp) == (503, "secret_key_unavailable")
        assert PLAIN not in resp.text
        kv = await client.post(base, json={"name": "kv", "kind": "kv", "items": [dict(item) for item in KV_ITEMS]})
        assert await _code(kv) == (503, "secret_key_unavailable") and all(value_ not in kv.text for value_ in KV_VALUES)
        assert (await client.get(base)).json()["total"] == 0
        assert (await client.get("/api/health")).json()["projectConfig"]["secretKeySource"] == "invalid"


async def test_secrets_undecryptable_under_another_master_key_are_visible_as_such() -> None:
    """换了主密钥：旧密文的 kid 不再匹配 → decryptable = false；主密钥 invalid 时重录令牌 503，改元数据照常。"""
    box = SecretBox()
    app = make_app(FakeGit(), secret_box=box)
    async with new_client(app) as client:
        await create_project(client, "sec-undec")
        old = await _secret(client, "sec-undec")
        assert old["decryptable"] is True

        key = bytes([1]) * 32  # 另一把主密钥（等价于重启后密钥文件丢失 / WHARTTEST_SECRET_KEY 被改）
        box.bind(lambda: MasterKey(key, kid_of_key(key), "memory"))
        assert [item["decryptable"] for item in await _listed(client, "sec-undec")] == [False]
        # 重录令牌值用新密钥加密，恢复可解密
        path = f"/api/v1/projects/sec-undec/secrets/{old['id']}"
        assert (await client.put(path, json={"secret": "re-entered"})).status_code == 200
        assert (await _listed(client, "sec-undec"))[0]["decryptable"] is True

        box.bind(lambda: MasterKey(b"", "", "invalid"))
        assert [item["decryptable"] for item in await _listed(client, "sec-undec")] == [False]
        assert await _code(await client.put(path, json={"secret": "again"})) == (503, "secret_key_unavailable")
        assert (await client.put(path, json={"name": "renamed"})).status_code == 200


async def test_kv_undecryptable_under_another_master_key_is_listed_with_null_keys() -> None:
    """换了主密钥：键值对密文解不开 → 列表照常（不整张 503），``decryptable = false``、``keys`` / ``itemCount`` 为 null；
    改条目要先解出当前条目 → 409 ``secret_undecryptable``，只改名照常。主密钥 invalid 同样降级。"""
    box = SecretBox()
    app = make_app(FakeGit(), secret_box=box)
    async with new_client(app) as client:
        await create_project(client, "sec-kv-undec")
        kv = await _kv(client, "sec-kv-undec")
        assert (kv["decryptable"], kv["keys"]) == (True, ["host", "password"])
        path = f"/api/v1/projects/sec-kv-undec/secrets/{kv['id']}"

        key = bytes([1]) * 32  # 另一把主密钥（等价于重启后密钥文件丢失 / WHARTTEST_SECRET_KEY 被改）
        box.bind(lambda: MasterKey(key, kid_of_key(key), "memory"))
        assert [(item["decryptable"], item["keys"], item["itemCount"]) for item in await _listed(client, "sec-kv-undec")] == [
            (False, None, None)
        ]
        for body in ({"items": [{"key": "port", "value": "5432"}]}, {"removeKeys": ["host"]}):
            resp = await client.put(path, json=body)
            assert await _code(resp) == (409, "secret_undecryptable"), resp.text
            assert "5432" not in resp.text
        assert (await client.put(path, json={"name": "renamed"})).status_code == 200
        assert (await _listed(client, "sec-kv-undec"))[0]["name"] == "renamed"

        box.bind(lambda: MasterKey(b"", "", "invalid"))
        assert [(item["decryptable"], item["keys"]) for item in await _listed(client, "sec-kv-undec")] == [(False, None)]


@pytest.mark.parametrize(
    ("plain", "keys"),
    [
        ('[{"key": 1, "value": 2}]', None),  # 键、值都不是字符串
        ('[{"key": "host", "value": null}]', None),
        ('[{"key": "host", "value": {"port": 5432}}]', None),  # 嵌套的值
        ('[{"key": ["host"], "value": "x"}]', None),  # 嵌套的键
        ('[{"key": true, "value": "x"}]', None),
        ('[{"key": "host", "value": NaN}]', None),
        ('[{"key": "host\\u0000x", "value": "v"}]', None),  # 键名含不可打印字符
        ('[{"key": "host", "value": "x"}, {"key": "host", "value": "y"}]', None),  # 键重复
        ('[{"key": "", "value": "v"}]', None),
        ('[{"key": "' + "k" * 129 + '", "value": "v"}]', None),  # 键超过 128 个字符
        ("[]", None),
        ('[{"key": "host"}]', None),  # 缺 value
        ('[["host", "x"]]', None),  # 条目不是对象
        ('{"key": "host", "value": "x"}', None),  # 不是列表
        ('[ {"value": "x", "key": "host"} ]', ["host"]),  # 对照：手写的合法形态（键序、空白与本服务写的不同）
    ],
    ids=(
        "number-key-and-value",
        "null-value",
        "nested-value",
        "nested-key",
        "bool-key",
        "nan-value",
        "nul-in-key",
        "duplicate-key",
        "empty-key",
        "overlong-key",
        "empty-list",
        "missing-value",
        "entry-not-object",
        "not-a-list",
        "valid-hand-written",
    ),
)
async def test_kv_rewritten_ciphertext_with_malformed_items_is_undecryptable(plain: str, keys: list[str] | None) -> None:
    """库里的条目密文被持有主密钥者改写：kid 与 AAD 都对、明文也是合法 JSON，但不是本服务写进去的形态。
    这样的行按「解不开」处理——畸形键名不进列表响应（``keys`` / ``itemCount`` 为 null；``decryptable`` 只看 kid，
    仍是 true），改条目 409 ``secret_undecryptable`` 且密文原样不动，只改名与删除照常（只能删除后重建）。
    以前只拦「不是列表 / 条目不是对象 / 缺键」，键或值是数字、``null``、嵌套的条目会原样透传。"""
    app = make_app(FakeGit())
    async with new_client(app) as client:
        await create_project(client, "sec-kv-rewritten")
        kv = await _kv(client, "sec-kv-rewritten")
        path = f"/api/v1/projects/sec-kv-rewritten/secrets/{kv['id']}"
        service = app.state.runtime.core.project_config

        def stored() -> dict[str, Any]:
            return service._store.get_secret_kv("t-1", "sec-kv-rewritten", kv["id"])

        # 用服务自己的主密钥和这一行的 AAD 加密后直接改写库里的密文：等价于拿得到主密钥的人绕过接口改了这一列
        rewritten = service._secret_box.encrypt(plain, aad=secret_aad("t-1", "sec-kv-rewritten", kv["id"]))
        service._store.update_secret_kv("t-1", "sec-kv-rewritten", kv["id"], {"items_cipher": rewritten})
        assert stored()["items_cipher"] == rewritten

        assert [(item["decryptable"], item["keys"], item["itemCount"]) for item in await _listed(client, "sec-kv-rewritten")] == [
            (True, keys, len(keys) if keys is not None else None)
        ]
        if keys is None:
            for body in (
                {"items": [{"key": "port", "value": "5432"}]},
                {"removeKeys": ["host"]},
                {"name": "改不掉", "items": [{"key": "port", "value": "5432"}]},  # 带着条目的改名同样被拒
            ):
                edit = await client.put(path, json=body)
                assert await _code(edit) == (409, "secret_undecryptable"), edit.text
                assert "5432" not in edit.text
            assert (stored()["items_cipher"], stored()["name"]) == (rewritten, "db")  # 被拒的编辑什么都没动
        else:
            edit = await client.put(path, json={"items": [{"key": "port", "value": "5432"}]})
            assert edit.status_code == 200 and edit.json()["keys"] == [*keys, "port"], edit.text
        renamed = await client.put(path, json={"name": "renamed"})  # 只改名不碰密文
        assert renamed.status_code == 200 and renamed.json()["keys"] == (keys if keys is None else [*keys, "port"])
        assert (await client.delete(path)).status_code == 200
