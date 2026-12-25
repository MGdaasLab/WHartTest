"""项目环境（/api/v1/projects/{project_id}/environments）的服务与路由规则。

覆盖：全局变量 / 请求头与环境同名覆盖；默认环境切换与删除接任；数据库账号密码只引用键值对密钥、
响应不回显值而运行时能解出；被环境引用的密钥不可删除；非法数据库配置拒绝；跳过 TLS 证书校验
（insecureSkipVerify）的缺省 / 三视图带出 / 部分合并 / 运行时透传与非法输入拒绝。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from wharttest_server import create_app
from wharttest_server.runtime.install_dispatch import _plugin_wants_environment


def _make_memory_app(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_REQUIRE_AUTH", "0")
    app = create_app()
    return app, app.state.runtime


def _create_project(client: TestClient, *, key: str = "env-project", name: str = "环境项目") -> str:
    res = client.post("/api/v1/projects", json={"key": key, "name": name})
    assert res.status_code == 200, res.text
    return res.json()["id"]


def _create_kv_secret(client: TestClient, project_id: str) -> str:
    res = client.post(
        f"/api/v1/projects/{project_id}/secrets",
        json={
            "name": "db-credentials",
            "kind": "kv",
            "items": [
                {"key": "username", "value": "db-user"},
                {"key": "password", "value": "db-pass-secret"},
            ],
        },
    )
    assert res.status_code == 201, res.text
    return res.json()["id"]


def _create_db_secret(
    client: TestClient,
    project_id: str,
    *,
    name: str = "pg-cred",
    username: str = "db-role",
    password: str = "db-pass-9527",
) -> str:
    res = client.post(
        f"/api/v1/projects/{project_id}/secrets",
        json={"name": name, "kind": "database", "username": username, "secret": password},
    )
    assert res.status_code == 201, res.text
    return res.json()["id"]


def test_environment_capability_only_for_project_scoped_plugins() -> None:
    project_manifest = SimpleNamespace(
        capabilities=["environment:read"], client=SimpleNamespace(scope="project")
    )
    platform_manifest = SimpleNamespace(
        capabilities=["environment:read"], client=SimpleNamespace(scope="platform")
    )
    missing = SimpleNamespace(capabilities=["outbound:http"], client=SimpleNamespace(scope="project"))
    assert _plugin_wants_environment(project_manifest) is True
    assert _plugin_wants_environment(platform_manifest) is False
    assert _plugin_wants_environment(missing) is False
    assert _plugin_wants_environment(None) is False


def test_environment_global_override_defaults_and_database_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, rt = _make_memory_app(monkeypatch)
    with TestClient(app) as client:
        project_id = _create_project(client)
        base = f"/api/v1/projects/{project_id}/environments"
        secret_id = _create_kv_secret(client, project_id)

        global_res = client.put(
            f"{base}/global",
            json={
                "variables": [{"key": "host", "value": "global"}],
                "headers": [{"key": "X-Trace", "value": "global"}],
            },
        )
        assert global_res.status_code == 200, global_res.text
        assert global_res.json()["variables"] == [{"key": "host", "value": "global"}]

        created = client.post(
            base,
            json={
                "name": "测试环境",
                "baseUrl": "https://api.example.com",
                "variables": [{"key": "host", "value": "env"}],
                "headers": [{"key": "x-trace", "value": "env"}],
                "functions": [{"name": "sign", "description": "签名", "code": "return 1"}],
                "database": {
                    "type": "postgresql",
                    "host": "db.internal",
                    "port": 5432,
                    "database": "app",
                    "schema": "public",
                    "secretId": secret_id,
                    "usernameKey": "username",
                    "passwordKey": "password",
                },
            },
        )
        assert created.status_code == 201, created.text
        env = created.json()
        assert env["isDefault"] is True
        assert env["database"]["secretName"] == "db-credentials"
        assert "password" not in env["database"] and "username" not in env["database"]
        assert "db-pass-secret" not in created.text

        listing = client.get(base)
        assert listing.status_code == 200, listing.text
        payload = listing.json()
        assert payload["total"] == 1
        assert payload["global"]["headers"] == [{"key": "X-Trace", "value": "global"}]
        # 完整列表也不回显密钥值。
        assert "db-pass-secret" not in listing.text

        options = client.get(f"{base}/options")
        assert options.status_code == 200, options.text
        assert options.json()["items"] == [
            {
                "id": env["id"],
                "name": "测试环境",
                "baseUrl": "https://api.example.com",
                "isDefault": True,
                "insecureSkipVerify": False,
            }
        ]

        runtime = asyncio.run(
            rt.core.project_config.resolve_environment_runtime("t-1", project_id, env["id"])
        )
        assert runtime["variables"] == [{"key": "host", "value": "env"}]
        assert runtime["headers"] == [{"key": "x-trace", "value": "env"}]
        assert runtime["database"]["username"] == "db-user"
        assert runtime["database"]["password"] == "db-pass-secret"

        # 再建一个环境：不是默认；设默认后旧的自动取消。
        second = client.post(
            base,
            json={"name": "预发布", "baseUrl": "https://staging.example.com"},
        )
        assert second.status_code == 201, second.text
        second_id = second.json()["id"]
        assert second.json()["isDefault"] is False
        defaulted = client.post(f"{base}/{second_id}/default")
        assert defaulted.status_code == 200 and defaulted.json()["isDefault"] is True
        first_after = client.get(base).json()["items"]
        assert {item["name"]: item["isDefault"] for item in first_after} == {
            "测试环境": False,
            "预发布": True,
        }

        # 删除默认环境：剩余里最近创建的那个接任默认。
        removed = client.delete(f"{base}/{second_id}")
        assert removed.status_code == 200, removed.text
        assert removed.json()["remainingTotal"] == 1
        remaining = client.get(base).json()["items"]
        assert remaining[0]["name"] == "测试环境" and remaining[0]["isDefault"] is True

        # 被环境引用的键值对密钥不可删除。
        refused = client.delete(f"/api/v1/projects/{project_id}/secrets/{secret_id}")
        assert refused.status_code == 409, refused.text
        assert refused.json()["code"] == "secret_in_use"
        assert "测试环境" in refused.json()["data"]["referencedBy"]


def test_environment_rejects_invalid_database_secret_and_duplicate_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _ = _make_memory_app(monkeypatch)
    with TestClient(app) as client:
        project_id = _create_project(client, key="env-invalid", name="环境校验")
        base = f"/api/v1/projects/{project_id}/environments"
        secret_id = _create_kv_secret(client, project_id)

        missing = client.post(
            base,
            json={
                "name": "坏环境",
                "baseUrl": "https://api.example.com",
                "database": {
                    "type": "postgresql",
                    "host": "db.internal",
                    "port": 5432,
                    "database": "app",
                    "secretId": secret_id,
                    "usernameKey": "missing-user",
                    "passwordKey": "password",
                },
            },
        )
        assert missing.status_code == 400, missing.text
        assert missing.json()["code"] == "invalid_database"

        created = client.post(
            base,
            json={"name": "同名", "baseUrl": "https://api.example.com"},
        )
        assert created.status_code == 201, created.text
        duplicate = client.post(
            base,
            json={"name": "同名", "baseUrl": "https://api.example.com"},
        )
        assert duplicate.status_code == 409, duplicate.text
        assert duplicate.json()["code"] == "environment_name_conflict"

        bad_url = client.post(
            base,
            json={"name": "坏地址", "baseUrl": "ftp://example.com"},
        )
        assert bad_url.status_code == 400, bad_url.text
        assert bad_url.json()["code"] == "invalid_base_url"


def test_environment_database_credential_reference_and_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """数据库凭证（sdb-）：环境只存 secretId（不再有取值键名），运行时解出用户名与密码；只写不读；
    被环境引用时不可删；AI 摘要只列引用名、不带用户名与密码。"""
    app, rt = _make_memory_app(monkeypatch)
    with TestClient(app) as client:
        project_id = _create_project(client, key="env-dbcred", name="环境数据库凭证")
        base = f"/api/v1/projects/{project_id}/environments"
        db_id = _create_db_secret(client, project_id)

        created = client.post(
            base,
            json={
                "name": "测试环境",
                "baseUrl": "https://api.example.com",
                "database": {
                    "type": "postgresql",
                    "host": "db.internal",
                    "port": 5432,
                    "database": "app",
                    "schema": "public",
                    "secretId": db_id,
                },
            },
        )
        assert created.status_code == 201, created.text
        env = created.json()
        database = env["database"]
        assert database["secretId"] == db_id and database["secretName"] == "pg-cred"
        assert database["hasSecret"] is True
        assert "usernameKey" not in database and "passwordKey" not in database
        assert "db-pass-9527" not in created.text and "db-role" not in created.text
        listing = client.get(base)
        assert listing.status_code == 200 and "db-pass-9527" not in listing.text

        secrets = client.get(f"/api/v1/projects/{project_id}/secrets").json()["items"]
        db_item = next(item for item in secrets if item["id"] == db_id)
        assert db_item["kind"] == "database" and db_item["referencedBy"] == ["测试环境"]
        assert "db-pass-9527" not in str(secrets)

        runtime = asyncio.run(
            rt.core.project_config.resolve_environment_runtime("t-1", project_id, env["id"])
        )
        assert runtime["database"]["username"] == "db-role"
        assert runtime["database"]["password"] == "db-pass-9527"
        assert runtime["database"]["secretId"] == db_id

        summary = asyncio.run(rt.core.project_config.describe_environments_for_ai("t-1", project_id))
        assert summary["items"][0]["database"] == {
            "secretId": db_id,
            "secretName": "pg-cred",
            "hasSecret": True,
        }
        assert "db-pass-9527" not in str(summary) and "db-role" not in str(summary)

        refused = client.delete(f"/api/v1/projects/{project_id}/secrets/{db_id}")
        assert refused.status_code == 409, refused.text
        assert refused.json()["code"] == "secret_in_use"
        assert refused.json()["data"]["referencedBy"] == ["测试环境"]

        assert client.delete(f"{base}/{env['id']}").status_code == 200
        assert client.delete(f"/api/v1/projects/{project_id}/secrets/{db_id}").status_code == 200


def test_environment_database_switch_from_legacy_kv_to_credential_and_invalid_refs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """旧环境仍可引用键值对（带取值键名并照常解出）；编辑可切到数据库凭证（去掉键名）；坏 / 错类引用一律 400。"""
    app, rt = _make_memory_app(monkeypatch)
    with TestClient(app) as client:
        project_id = _create_project(client, key="env-dbswitch", name="环境凭据切换")
        base = f"/api/v1/projects/{project_id}/environments"
        kv_id = _create_kv_secret(client, project_id)
        db_id = _create_db_secret(
            client, project_id, name="new-cred", username="new-user", password="new-pass"
        )
        legacy_database = {
            "type": "postgresql",
            "host": "db.internal",
            "port": 5432,
            "database": "app",
            "schema": "public",
            "secretId": kv_id,
            "usernameKey": "username",
            "passwordKey": "password",
        }
        created = client.post(
            base,
            json={"name": "旧环境", "baseUrl": "https://api.example.com", "database": legacy_database},
        )
        assert created.status_code == 201, created.text
        env = created.json()
        assert env["database"]["usernameKey"] == "username"
        assert env["database"]["passwordKey"] == "password"
        legacy_runtime = asyncio.run(
            rt.core.project_config.resolve_environment_runtime("t-1", project_id, env["id"])
        )
        assert (
            legacy_runtime["database"]["username"],
            legacy_runtime["database"]["password"],
        ) == ("db-user", "db-pass-secret")

        switched = client.put(
            f"{base}/{env['id']}",
            json={
                "database": {
                    "type": "postgresql",
                    "host": "db.internal",
                    "port": 5432,
                    "database": "app",
                    "schema": "public",
                    "secretId": db_id,
                }
            },
        )
        assert switched.status_code == 200, switched.text
        assert "usernameKey" not in switched.json()["database"]
        assert switched.json()["database"]["secretName"] == "new-cred"
        runtime = asyncio.run(
            rt.core.project_config.resolve_environment_runtime("t-1", project_id, env["id"])
        )
        assert (runtime["database"]["username"], runtime["database"]["password"]) == (
            "new-user",
            "new-pass",
        )
        # 旧键值对已不再被环境引用，可以删除。
        assert client.delete(f"/api/v1/projects/{project_id}/secrets/{kv_id}").status_code == 200

        # 引用不存在 / 类别不符（令牌）的 secretId 一律 400 invalid_database。
        token_id = client.post(
            f"/api/v1/projects/{project_id}/secrets",
            json={"name": "tok", "origin": "https://gitlab.example.com", "secret": "plain-token-value"},
        ).json()["id"]
        for index, secret_id in enumerate(("sdb-missing", token_id)):
            bad = client.post(
                base,
                json={
                    "name": f"坏环境{index}",
                    "baseUrl": "https://api.example.com",
                    "database": {**legacy_database, "secretId": secret_id},
                },
            )
            assert bad.status_code == 400, bad.text
            assert bad.json()["code"] == "invalid_database"


def test_environment_test_accounts_roundtrip_validation_and_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """测试账号（账号 / 密码 / 角色，有意明文）：建改读三视图透传与非法输入拒绝。"""
    app, rt = _make_memory_app(monkeypatch)
    with TestClient(app) as client:
        project_id = _create_project(client, key="env-accounts", name="环境测试账号")
        base = f"/api/v1/projects/{project_id}/environments"
        accounts = [
            {"account": "admin", "password": "admin123", "role": "管理员"},
            {"account": "viewer", "password": "", "role": "只读"},
        ]
        created = client.post(
            base,
            json={
                "name": "测试环境",
                "baseUrl": "https://api.example.com",
                "testAccounts": accounts,
            },
        )
        assert created.status_code == 201, created.text
        env = created.json()
        assert env["testAccounts"] == accounts
        env_id = env["id"]

        # options 视图只供选环境：不带测试账号。
        options = client.get(f"{base}/options")
        assert options.status_code == 200, options.text
        assert options.json()["items"] == [
            {
                "id": env_id,
                "name": "测试环境",
                "baseUrl": "https://api.example.com",
                "isDefault": True,
                "insecureSkipVerify": False,
            }
        ]

        # 运行时视图（T1 插件执行 / AI 生成提示词的注入通道）带原文。
        runtime = asyncio.run(
            rt.core.project_config.resolve_environment_runtime("t-1", project_id, env_id)
        )
        assert runtime["testAccounts"] == accounts

        # AI 摘要带测试账号（登录 / 权限类用例的测试数据）。
        summary = asyncio.run(
            rt.core.project_config.describe_environments_for_ai("t-1", project_id)
        )
        assert summary["items"][0]["testAccounts"] == accounts

        # 编辑整组替换；不带 testAccounts 的编辑按部分合并保留原值。
        updated = client.put(
            f"{base}/{env_id}",
            json={"testAccounts": [{"account": "root", "password": "root-pass", "role": "超管"}]},
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["testAccounts"] == [
            {"account": "root", "password": "root-pass", "role": "超管"}
        ]
        renamed = client.put(f"{base}/{env_id}", json={"name": "改名"})
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["testAccounts"] == [
            {"account": "root", "password": "root-pass", "role": "超管"}
        ]

        # 非法输入统一 400 invalid_test_accounts。
        def _bad(accounts_payload: object, name: str) -> None:
            res = client.post(
                base,
                json={"name": name, "baseUrl": "https://api.example.com", "testAccounts": accounts_payload},
            )
            assert res.status_code == 400, res.text
            assert res.json()["code"] == "invalid_test_accounts"

        _bad([{"account": "", "password": "", "role": ""}], "空账号")
        _bad([{"account": "a", "password": 1, "role": ""}], "非字符串密码")
        _bad([{"account": "a", "password": "", "role": "", "note": "多出的字段"}], "未知字段")
        _bad([{"account": f"u{i}", "password": "", "role": ""} for i in range(21)], "超上限")
        # 不带 testAccounts 建环境：空清单。
        plain = client.post(base, json={"name": "朴素", "baseUrl": "https://api.example.com"})
        assert plain.status_code == 201, plain.text
        assert plain.json()["testAccounts"] == []


def test_environment_insecure_skip_verify_roundtrip_and_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """跳过 TLS 证书校验（insecureSkipVerify）：缺省 false、三视图带出、部分合并与运行时透传。"""
    app, rt = _make_memory_app(monkeypatch)
    with TestClient(app) as client:
        project_id = _create_project(client, key="env-tls", name="环境TLS")
        base = f"/api/v1/projects/{project_id}/environments"

        # 缺省建环境：不跳过。
        created = client.post(base, json={"name": "常规", "baseUrl": "https://api.example.com"})
        assert created.status_code == 201, created.text
        assert created.json()["insecureSkipVerify"] is False

        # 带字段建环境：完整视图 / options / 运行时视图都带出。
        skipped = client.post(
            base,
            json={"name": "自签", "baseUrl": "https://self-signed.example.com", "insecureSkipVerify": True},
        )
        assert skipped.status_code == 201, skipped.text
        env = skipped.json()
        env_id = env["id"]
        assert env["insecureSkipVerify"] is True
        listing = client.get(base).json()["items"]
        assert {item["name"]: item["insecureSkipVerify"] for item in listing} == {
            "常规": False,
            "自签": True,
        }
        options = client.get(f"{base}/options").json()["items"]
        assert {item["name"]: item["insecureSkipVerify"] for item in options} == {
            "常规": False,
            "自签": True,
        }
        runtime = asyncio.run(
            rt.core.project_config.resolve_environment_runtime("t-1", project_id, env_id)
        )
        assert runtime["insecureSkipVerify"] is True

        # 部分合并不带该字段：保持原值；显式置 false 才翻转。
        kept = client.put(f"{base}/{env_id}", json={"name": "自签改名"})
        assert kept.status_code == 200, kept.text
        assert kept.json()["insecureSkipVerify"] is True
        flipped = client.put(f"{base}/{env_id}", json={"insecureSkipVerify": False})
        assert flipped.status_code == 200, flipped.text
        assert flipped.json()["insecureSkipVerify"] is False
        runtime_off = asyncio.run(
            rt.core.project_config.resolve_environment_runtime("t-1", project_id, env_id)
        )
        assert runtime_off["insecureSkipVerify"] is False

        # 非布尔输入拒绝（400 invalid_insecure_skip_verify）。
        bad = client.put(f"{base}/{env_id}", json={"insecureSkipVerify": "yes"})
        assert bad.status_code == 400, bad.text
        assert bad.json()["code"] == "invalid_insecure_skip_verify"


def test_environment_database_test_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    """「测试连接」（POST /environments/database/test）：形状校验与保存同一条；账号密码按保存同一条
    路径从密钥解出后交给探测；探测结论 200 直通（失败是结论不是业务错误）；引用坏了 409 不去连。"""
    import wharttest_services.project_config.service_environments as env_service_module

    app, _rt = _make_memory_app(monkeypatch)
    with TestClient(app) as client:
        project_id = _create_project(client, key="env-dbtest", name="环境测试连接")
        base = f"/api/v1/projects/{project_id}/environments"
        db_id = _create_db_secret(client, project_id)
        kv_id = _create_kv_secret(client, project_id)

        captured: dict[str, object] = {}
        calls: list[dict[str, object]] = []

        def fake_probe(config, *, username, password, timeout=8.0):
            captured["config"] = dict(config)
            captured["credentials"] = (username, password)
            calls.append(dict(config))
            return {"ok": True, "latencyMs": 12, "reason": None, "detail": None}

        monkeypatch.setattr(env_service_module, "probe_database", fake_probe)

        database = {
            "type": "postgresql",
            "host": " db.internal ",
            "port": 5432,
            "database": " app ",
            "schema": "public",
            "secretId": db_id,
        }
        res = client.post(f"{base}/database/test", json={"database": database})
        assert res.status_code == 200, res.text
        assert res.json() == {"ok": True, "latencyMs": 12, "reason": None, "detail": None}
        assert captured["config"]["host"] == "db.internal", "主机与库名按保存口径去空白"
        assert captured["config"]["database"] == "app"
        assert captured["credentials"] == ("db-role", "db-pass-9527"), "数据库凭证解出明文凭据"

        legacy = {
            **database,
            "secretId": kv_id,
            "usernameKey": "username",
            "passwordKey": "password",
        }
        res = client.post(f"{base}/database/test", json={"database": legacy})
        assert res.status_code == 200 and res.json()["ok"] is True, res.text
        assert captured["credentials"] == ("db-user", "db-pass-secret"), "旧键值对按取值键名解出"

        monkeypatch.setattr(
            env_service_module,
            "probe_database",
            lambda config, *, username, password, timeout=8.0: {
                "ok": False,
                "latencyMs": 4021,
                "reason": "auth",
                "detail": 'password authentication failed for user "db-role"',
            },
        )
        res = client.post(f"{base}/database/test", json={"database": database})
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["ok"] is False and body["reason"] == "auth"
        assert body["latencyMs"] == 4021 and "db-pass-9527" not in res.text

        # 形状校验与保存同一条 _clean_database；引用不存在 / 解不开回 409，绝不带空凭据去连。
        for payload, status, code in (
            ({"database": {**database, "port": 0}}, 400, "invalid_database"),
            ({"database": {}}, 400, "invalid_database"),
            ({"database": {**database, "secretId": "sdb-none"}}, 409, "environment_secret_unavailable"),
            ({"database": {**database, "secretId": "skv-none"}}, 409, "environment_secret_unavailable"),
            ({"database": None}, 400, "invalid_database"),
        ):
            res = client.post(f"{base}/database/test", json=payload)
            assert res.status_code == status, f"{payload!r}: {res.text}"
            assert res.json()["code"] == code
        assert len(calls) == 2, "失败路径没有调用探测（校验 / 凭据解析先行拦截）"


@pytest.mark.asyncio
async def test_environment_database_test_connection_requires_manage() -> None:
    """「测试连接」会解密凭据材料：与其它环境写操作同门，只认 project.environment.manage，
    view 持有者 403（权限判定先于项目可见性），管理员过门后才是项目可见 404。"""
    from httpx import ASGITransport, AsyncClient

    admin_pwd = "123456"
    viewer_pwd = "DbTest#2026"
    app = create_app(require_auth=True)

    def _client() -> AsyncClient:
        return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")

    async with _client() as admin, _client() as viewer:
        resp = await admin.post(
            "/api/v1/auth/login", json={"email": "admin@admin.com", "password": admin_pwd}
        )
        assert resp.status_code == 200, resp.text
        role = await admin.post(
            "/api/v1/roles",
            json={
                "name": "dbtest_view",
                "code": "dbtest_view",
                "permissions": ["project.environment.view"],
                "assignable": True,
            },
        )
        assert role.status_code == 200, role.text
        invited = await admin.post(
            "/api/v1/users/invite",
            json={
                "email": "dbtest-viewer@example.com",
                "displayName": "DBTest Viewer",
                "role": "dbtest_view",
                "initialPassword": viewer_pwd,
            },
        )
        assert invited.status_code == 200, invited.text

        resp = await viewer.post(
            "/api/v1/auth/login", json={"email": "dbtest-viewer@example.com", "password": viewer_pwd}
        )
        assert resp.status_code == 200, resp.text

        body = {
            "database": {
                "type": "postgresql",
                "host": "db.internal",
                "port": 5432,
                "database": "app",
                "schema": "",
                "secretId": "sdb-x",
            }
        }
        denied = await viewer.post("/api/v1/projects/whatever/environments/database/test", json=body)
        assert denied.status_code == 403, denied.text
        assert denied.json()["code"] == "permission_denied"

        missing = await admin.post("/api/v1/projects/whatever/environments/database/test", json=body)
        assert missing.status_code == 404, missing.text
        assert missing.json()["code"] == "project_not_found"
