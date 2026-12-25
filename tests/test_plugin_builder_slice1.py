"""Slice 1 tests for AI Plugin Builder foundation:
1. PluginManifest.aiTools additive contract validation.
2. PgPluginDataStore (isolated KV store + quotas + fail-closed PG).
3. PluginRuntimeEnvService (spec/URL validation, credential masking, isolated venv, fail-closed PG).
4. T1Supervisor / PluginLoader python_resolver integration with plugin-venv.
5. FastAPI /api/v1/system/runtime-env/* RBAC + oplog credential scrubbing + /api/health.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import wharttest_server
from fastapi.testclient import TestClient
from pydantic import ValidationError
from wharttest_contracts import EntrySpec, PluginAiToolSpec, PluginManifest, ServiceError
from wharttest_kernel import T1Supervisor
from wharttest_kernel.loader import _resolve_t1_command
from wharttest_services import PgPluginDataStore, PluginRuntimeEnvService
from wharttest_services.plugin_runtime_env import (
    mask_index_url,
    validate_index_url,
    validate_package_spec,
)

# ---------------------------------------------------------------------------
# 1. PluginManifest.aiTools contract
# ---------------------------------------------------------------------------


def test_manifest_ai_tools_valid_on_t1_with_camel_case_alias() -> None:
    manifest = PluginManifest.model_validate(
        {
            "id": "custom.excel_tool",
            "name": "Excel Tool",
            "version": "1.0.0",
            "kind": "module",
            "tier": "T1",
            "entry": {"transport": "jsonrpc", "command": ["python", "worker.py"]},
            "aiTools": [
                {
                    "name": "parse_sheet",
                    "description": "Parse Excel sheet rows",
                    "action": "sheet.parse",
                    "mode": "read",
                    "inputSchema": {"properties": {"path": {"type": "string"}}},
                },
                {
                    "name": "export_report",
                    "description": "Write report summary",
                    "action": "report.write",
                    "mode": "write",
                },
            ],
        }
    )
    assert len(manifest.ai_tools) == 2
    assert manifest.ai_tools[0].name == "parse_sheet"
    assert manifest.ai_tools[0].input_schema["type"] == "object"
    assert manifest.ai_tools[1].mode == "write"
    dumped = manifest.model_dump(by_alias=True)
    assert len(dumped["aiTools"]) == 2
    assert dumped["aiTools"][0]["inputSchema"]["type"] == "object"


def test_manifest_ai_tools_rejected_on_t2_and_duplicate_or_bad_names() -> None:
    with pytest.raises(ValidationError, match="tier='T2'"):
        PluginManifest.model_validate(
            {
                "id": "custom.ui_only",
                "name": "UI Only",
                "kind": "ui",
                "tier": "T2",
                "aiTools": [{"name": "ping_tool", "action": "ping"}],
            }
        )

    with pytest.raises(ValidationError, match="requires an 'entry'"):
        PluginManifest.model_validate(
            {
                "id": "custom.t1_no_entry",
                "name": "Missing Entry",
                "kind": "module",
                "tier": "T1",
                "aiTools": [{"name": "ping_tool", "action": "ping"}],
            }
        )

    with pytest.raises(ValidationError, match="Duplicate aiTools"):
        PluginManifest.model_validate(
            {
                "id": "custom.dup",
                "name": "Dup",
                "kind": "module",
                "tier": "T1",
                "entry": EntrySpec(transport="jsonrpc", command=["python", "worker.py"]),
                "aiTools": [
                    {"name": "same_name", "action": "a"},
                    {"name": "same_name", "action": "b"},
                ],
            }
        )

    for bad_name in ("BadName", "a", "has-dash", "has space", "1starts_digit"):
        with pytest.raises(ValidationError):
            PluginAiToolSpec(name=bad_name, action="ok")

    for bad_action in ("", "has space", "cmd;rm"):
        with pytest.raises(ValidationError):
            PluginAiToolSpec(name="valid_tool", action=bad_action)

    with pytest.raises(ValidationError, match="must be 'object'"):
        PluginAiToolSpec(name="valid_tool", action="ok", input_schema={"type": "array"})


# ---------------------------------------------------------------------------
# 2. PgPluginDataStore (memory mode, quotas, isolation, fail-closed PG)
# ---------------------------------------------------------------------------


def test_pg_plugin_data_store_isolation_and_quotas() -> None:
    store = PgPluginDataStore(max_keys_per_plugin=2, max_value_bytes=512)
    assert store.status() == {"backend": "memory", "degraded": False}

    store.put("t-1", "plugin.a", "default", "k1", {"v": 1})
    store.put("t-1", "plugin.a", "default", "k2", {"v": 2})
    # Updating existing key does not consume extra quota
    store.put("t-1", "plugin.a", "default", "k2", {"v": 22})
    assert store.get("t-1", "plugin.a", "default", "k2") == {"v": 22}
    assert store.list_keys("t-1", "plugin.a", "default") == ["k1", "k2"]

    # Strict tenant and plugin isolation
    assert store.get("t-2", "plugin.a", "default", "k1") is None
    assert store.get("t-1", "plugin.b", "default", "k1") is None
    assert store.get("t-1", "plugin.a", "other_ns", "k1") is None

    # Quota exceeded on 3rd distinct key for plugin.a in t-1
    with pytest.raises(ServiceError) as exc_info:
        store.put("t-1", "plugin.a", "default", "k3", {"v": 3})
    assert exc_info.value.code == "plugin_kv_quota_exceeded"
    assert exc_info.value.http_status == 400

    # Oversized payload rejected with 413
    with pytest.raises(ServiceError) as size_err:
        store.put("t-1", "plugin.b", "default", "big", {"blob": "x" * 600})
    assert size_err.value.code == "plugin_kv_value_too_large"
    assert size_err.value.http_status == 413

    # Empty tenant/plugin rejected
    with pytest.raises(ValueError):
        store.put("", "plugin.a", "default", "k1", {"v": 1})

    stats = store.stats("t-1", "plugin.a")
    assert stats["keyCount"] == 2
    assert stats["totalBytes"] > 0

    assert store.delete("t-1", "plugin.a", "default", "k1") is True
    assert store.delete("t-1", "plugin.a", "default", "k1") is False

    store.put("t-2", "plugin.a", "default", "k1", {"v": 9})
    purged = store.purge_plugin("plugin.a", tenant_id="t-1")
    assert purged == 1
    assert store.get("t-1", "plugin.a", "default", "k2") is None
    assert store.get("t-2", "plugin.a", "default", "k1") == {"v": 9}


def test_pg_plugin_data_store_fails_closed_when_pg_unreachable() -> None:
    store = PgPluginDataStore()
    fake_mgr = SimpleNamespace(dsn="postgresql://127.0.0.1:1/unreachable", memory_only=False)
    store.bind_persistence(fake_mgr)
    assert store.status()["backend"] == "postgresql"

    with pytest.raises(ServiceError) as exc_info:
        store.put("t-1", "plugin.a", "default", "k1", {"x": 1})
    assert exc_info.value.code == "plugin_kv_unavailable"
    assert exc_info.value.http_status == 503
    assert store.status()["degraded"] is True

    # Reads also fail closed during backoff (never silently return empty memory)
    with pytest.raises(ServiceError) as read_err:
        store.get("t-1", "plugin.a", "default", "k1")
    assert read_err.value.http_status == 503
    store.close()


# ---------------------------------------------------------------------------
# 3. PluginRuntimeEnvService validation, masking, isolated venv & T1 wiring
# ---------------------------------------------------------------------------


def test_runtime_env_spec_and_url_validation_and_masking() -> None:
    assert validate_package_spec("openpyxl>=3.1,<4.0") == ("openpyxl>=3.1,<4.0", "openpyxl")
    assert validate_package_spec("PyYAML[extra_1]==6.0.2") == ("PyYAML[extra_1]==6.0.2", "pyyaml")

    for bad_spec in (
        "",
        "--index-url=https://evil.example/simple",
        "-e ./local_pkg",
        "pkg @ https://evil.example/pkg.whl",
        "https://evil.example/pkg.tar.gz",
        "../escape",
        "requests; rm -rf /",
        "requests && whoami",
        "requests\nflask",
    ):
        with pytest.raises(ServiceError) as err:
            validate_package_spec(bad_spec)
        assert err.value.http_status == 400

    assert validate_index_url("") == ""
    assert (
        validate_index_url("https://pypi.tuna.tsinghua.edu.cn/simple")
        == "https://pypi.tuna.tsinghua.edu.cn/simple"
    )
    for bad_url in ("ftp://pypi.example/simple", "file:///etc/passwd", "not a url", "http://"):
        with pytest.raises(ServiceError) as err:
            validate_index_url(bad_url)
        assert err.value.http_status == 400

    masked, has_creds = mask_index_url("https://alice:supersecret@pypi.internal:8443/simple")
    assert has_creds is True
    assert masked == "https://***@pypi.internal:8443/simple"
    assert "alice" not in masked and "supersecret" not in masked

    plain, plain_creds = mask_index_url("https://pypi.org/simple")
    assert plain == "https://pypi.org/simple"
    assert plain_creds is False


@pytest.mark.asyncio
async def test_runtime_env_config_preserves_credentials_and_blocks_protected_uninstall(tmp_path: Path) -> None:
    svc = PluginRuntimeEnvService(storage_root=tmp_path)
    try:
        saved = await svc.update_config_async(
            index_url="https://bot:SecretPass123@pypi.internal/simple",
            extra_index_url="",
            actor="u-admin",
        )
        assert saved["indexUrl"] == "https://***@pypi.internal/simple"
        assert saved["hasIndexCredentials"] is True

        # Re-submitting masked indexUrl while setting extraIndexUrl preserves raw secret
        updated = await svc.update_config_async(
            index_url=saved["indexUrl"],
            extra_index_url="https://pypi.org/simple",
            actor="u-admin",
        )
        assert updated["hasIndexCredentials"] is True
        assert updated["extraIndexUrl"] == "https://pypi.org/simple"
        assert svc._load_config_raw()["index_url"] == "https://bot:SecretPass123@pypi.internal/simple"

        # Protected packages cannot be uninstalled
        with pytest.raises(ServiceError) as prot_err:
            await svc.uninstall_package_async(package_name="pip", actor="u-admin")
        assert prot_err.value.code == "runtime_env_protected_package"
    finally:
        svc.close()


@pytest.mark.asyncio
async def test_runtime_env_init_and_t1_worker_uses_isolated_venv(tmp_path: Path) -> None:
    svc = PluginRuntimeEnvService(storage_root=tmp_path)
    try:
        assert svc.is_initialized() is False
        assert svc.python_executable() == sys.executable

        res = await svc.init_venv_async(actor="u-admin")
        assert res["job"]["status"] == "succeeded"
        assert res["job"]["action"] == "init"
        assert svc.is_initialized() is True

        venv_dir = tmp_path / "plugin-venv"
        resolved_py = Path(svc.python_executable())
        assert resolved_py.is_relative_to(venv_dir)
        assert res["overview"]["initialized"] is True
        assert res["overview"]["baseCount"] > 0
        assert res["overview"]["customCount"] == 0

        # The host SDK is an editable workspace package: the plugin-venv bridge must process the
        # host site-packages .pth files, otherwise T1 workers fail with ModuleNotFoundError.
        sdk_probe = subprocess.run(
            [str(resolved_py), "-c", "import wharttest_plugin_sdk; print(wharttest_plugin_sdk.__file__)"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert sdk_probe.returncode == 0, sdk_probe.stderr

        # Base packages cannot be uninstalled (not in custom site-packages)
        with pytest.raises(ServiceError) as base_err:
            await svc.uninstall_package_async(package_name="pytest", actor="u-admin")
        assert base_err.value.code == "runtime_env_package_not_custom"

        # Verify _resolve_t1_command & T1Supervisor both use plugin-venv Python
        plugin_dir = tmp_path / "sample-t1-plugin"
        plugin_dir.mkdir()
        worker_py = plugin_dir / "worker.py"
        worker_py.write_text(
            "import json, sys\n"
            "for line in sys.stdin:\n"
            "    req = json.loads(line)\n"
            "    m = req.get('method')\n"
            "    rid = req.get('id')\n"
            "    if m == 'hello':\n"
            "        res = {'status': 'accept', 'pluginVersion': '1.0.0'}\n"
            "    elif m == 'invoke':\n"
            "        res = {'prefix': sys.prefix, 'executable': sys.executable}\n"
            "    elif m == 'shutdown':\n"
            "        print(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': {'ok': True}}), flush=True)\n"
            "        break\n"
            "    else:\n"
            "        res = {'ok': True}\n"
            "    print(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': res}), flush=True)\n",
            encoding="utf-8",
        )
        manifest = PluginManifest.model_validate(
            {
                "id": "custom.venv_probe",
                "name": "Venv Probe",
                "kind": "module",
                "tier": "T1",
                "entry": {"transport": "jsonrpc", "command": ["python", "worker.py"]},
            }
        )
        supervisor = T1Supervisor(python_resolver=svc.python_executable)
        argv, cwd = _resolve_t1_command(
            manifest,
            plugin_dir,
            python_executable=supervisor.resolve_python(),
        )
        assert argv[0] == str(resolved_py)
        client = await supervisor.spawn_stdio_worker("custom.venv_probe", argv, cwd=cwd)
        try:
            out = await client.invoke("probe", {})
            assert Path(out["prefix"]).resolve() == venv_dir.resolve()
        finally:
            await supervisor.stop_all()
    finally:
        svc.close()


@pytest.mark.asyncio
async def test_runtime_env_fails_closed_when_pg_unreachable(tmp_path: Path) -> None:
    svc = PluginRuntimeEnvService(storage_root=tmp_path)
    svc.bind_persistence(SimpleNamespace(dsn="postgresql://127.0.0.1:1/unreachable", memory_only=False))
    try:
        with pytest.raises(ServiceError) as exc_info:
            await svc.get_overview_async()
        assert exc_info.value.code == "runtime_env_store_unavailable"
        assert exc_info.value.http_status == 503
    finally:
        svc.close()


# ---------------------------------------------------------------------------
# 4. FastAPI Router RBAC, Oplog Credential Scrubbing & /api/health
# ---------------------------------------------------------------------------


def _login(client: TestClient, email: str, password: str) -> None:
    resp = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


def test_runtime_env_api_rbac_credential_scrubbing_and_health(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)

    with TestClient(app) as admin_client, TestClient(app) as dev_client, TestClient(app) as anon_client:
        # Unauthenticated blocked
        assert anon_client.get("/api/v1/system/runtime-env").status_code == 401

        # /api/health reports pluginKv and pluginRuntimeEnv
        health = anon_client.get("/api/health")
        assert health.status_code == 200
        hdata = health.json()
        assert hdata["pluginKv"]["backend"] == "memory"
        assert hdata["pluginRuntimeEnv"]["initialized"] is False

        _login(admin_client, "admin@admin.com", "123456")

        # 按钮级权限：建一个只拿 system.config.view（运行环境只读）的角色并邀请用户。
        # 注意：旧的 plugin.manage 按注册表 replacedBy 换算后含 system.config.edit，不再适合当只读样例。
        role_resp = admin_client.post(
            "/api/v1/roles",
            json={
                "name": "运行环境只读角色",
                "code": "plugin_viewer",
                "dataScope": "本项目",
                "permissions": ["system.config.view", "project.view"],
                "assignable": True,
            },
        )
        assert role_resp.status_code == 200, role_resp.text
        role_id = role_resp.json()["id"]

        user_resp = admin_client.post(
            "/api/v1/users/invite",
            json={
                "email": "plugin_dev@example.com",
                "displayName": "Plugin Dev",
                "role": role_id,
                "initialPassword": "DevUser@123456",
            },
        )
        assert user_resp.status_code == 200, user_resp.text
        _login(dev_client, "plugin_dev@example.com", "DevUser@123456")

        # system.config.view can inspect overview & jobs, but cannot mutate (writes need system.config.edit)
        dev_overview = dev_client.get("/api/v1/system/runtime-env")
        assert dev_overview.status_code == 200
        assert dev_overview.json()["canManage"] is False
        assert dev_client.get("/api/v1/system/runtime-env/jobs").status_code == 200
        assert dev_client.post("/api/v1/system/runtime-env/init").status_code == 403
        assert (
            dev_client.put(
                "/api/v1/system/runtime-env/config",
                json={"indexUrl": "https://pypi.org/simple"},
            ).status_code
            == 403
        )
        assert (
            dev_client.post(
                "/api/v1/system/runtime-env/packages",
                json={"packages": ["openpyxl"]},
            ).status_code
            == 403
        )
        assert dev_client.delete("/api/v1/system/runtime-env/packages/openpyxl").status_code == 403

        # Admin updates mirror with embedded credentials -> masked in response AND operation logs
        secret_token = "TopSecretMirrorPass9876"
        cfg_resp = admin_client.put(
            "/api/v1/system/runtime-env/config",
            json={
                "indexUrl": f"https://mirrorbot:{secret_token}@pypi.internal/simple",
                "extraIndexUrl": "https://pypi.org/simple",
            },
        )
        assert cfg_resp.status_code == 200, cfg_resp.text
        cfg = cfg_resp.json()["config"]
        assert cfg["indexUrl"] == "https://***@pypi.internal/simple"
        assert cfg["hasIndexCredentials"] is True
        assert secret_token not in cfg_resp.text
        # WHTEST-690：操作人/最近更新人展示用户名称，而不是用户 ID。
        assert cfg["updatedBy"] == "管理员"

        logs_resp = admin_client.get(
            "/api/v1/security/oplogs",
            params={"keyword": "runtime-env"},
        )
        assert logs_resp.status_code == 200, logs_resp.text
        assert secret_token not in json.dumps(logs_resp.json(), ensure_ascii=False)

        # Admin initializes isolated venv via HTTP
        init_resp = admin_client.post("/api/v1/system/runtime-env/init")
        assert init_resp.status_code == 200, init_resp.text
        body = init_resp.json()
        assert body["job"]["status"] == "succeeded"
        assert body["overview"]["initialized"] is True
        assert body["overview"]["canManage"] is True
        # WHTEST-690：变更任务的操作人字段在响应与列表里都是用户名称。
        assert body["job"]["actor"] == "管理员"
        assert body["overview"]["recentJobs"][0]["actor"] == "管理员"
        jobs_resp = admin_client.get("/api/v1/system/runtime-env/jobs")
        assert jobs_resp.status_code == 200
        assert jobs_resp.json()["items"][0]["actor"] == "管理员"

        # Health now reflects initialized=True
        assert anon_client.get("/api/health").json()["pluginRuntimeEnv"]["initialized"] is True


def test_pg_wire_sql_placeholders_bind_cleanly_for_kv_and_runtime_env(tmp_path: Path) -> None:
    """Every PG SQL query in PgPluginDataStore and PluginRuntimeEnvService must use `?` placeholders
    compatible with PostgresWireConnection._bind_sql (never `%s`).
    """
    from wharttest_services.pg_driver import PostgresWireConnection

    class _FakeWireConn:
        def __init__(self) -> None:
            self.bound_queries: list[str] = []

        def execute(self, sql: str, params: tuple[object, ...] | list[object] = ()) -> list[dict[str, object]]:
            bound = PostgresWireConnection._bind_sql(self, sql, params)  # type: ignore[arg-type]
            self.bound_queries.append(bound)
            if "row_to_json" in sql:
                if "COUNT(*)" in sql:
                    return [{"payload": json.dumps({"cnt": 0, "bytes": 0})}]
                if "FROM plugin_kv_store" in sql and "SELECT key" in sql:
                    return [{"payload": json.dumps({"key": "k1"})}]
                if "FROM plugin_kv_store" in sql and "value_json" in sql:
                    return [{"payload": json.dumps({"value_json": "{\"a\":1}"})}]
                if "FROM plugin_runtime_env_jobs" in sql:
                    return [
                        {
                            "payload": json.dumps(
                                {
                                    "id": "rtenv-1",
                                    "action": "init",
                                    "packages_json": "[]",
                                    "status": "succeeded",
                                    "output_log": "ok",
                                    "error_message": "",
                                    "actor": "u-admin",
                                    "created_at": "2026-11-27T00:00:00Z",
                                    "finished_at": "2026-11-27T00:00:01Z",
                                }
                            )
                        }
                    ]
                return []
            if "SELECT COUNT(*)::int AS cnt" in sql:
                return [{"cnt": 1}]
            return []

        def close(self) -> None:
            pass

        @staticmethod
        def _format_param(val: object) -> str:
            return PostgresWireConnection._format_param(val)

    fake_conn = _FakeWireConn()

    kv = PgPluginDataStore()
    kv._dsn = "postgresql://fake/db"
    kv._conn = fake_conn  # type: ignore[assignment]
    kv._conn_dsn = kv._dsn
    kv.put("t-1", "plugin.x", "default", "k1", {"a": 1})
    assert kv.get("t-1", "plugin.x", "default", "k1") == {"a": 1}
    assert kv.list_keys("t-1", "plugin.x", "default") == ["k1"]
    assert kv.stats("t-1", "plugin.x")["keyCount"] == 0
    assert kv.delete("t-1", "plugin.x", "default", "k1") is True
    assert kv.purge_plugin("plugin.x", tenant_id="t-1") == 1
    assert kv.purge_plugin("plugin.x") == 1

    rtenv = PluginRuntimeEnvService(storage_root=tmp_path)
    rtenv._dsn = "postgresql://fake/db"
    rtenv._conn = fake_conn  # type: ignore[assignment]
    rtenv._conn_dsn = rtenv._dsn
    assert rtenv._load_config_raw()["index_url"] == ""
    rtenv._save_config_raw(index_url="https://pypi.org/simple", extra_index_url="", custom_packages=[], actor="u-admin")
    job = rtenv._create_job_sync(action="init", packages=[], actor="u-admin")
    rtenv._finish_job_sync(job["id"], status="succeeded", output_log="ok", error_message="")
    assert len(rtenv._list_jobs_sync(limit=10)) == 1
    assert rtenv._get_job_sync("rtenv-1")["status"] == "succeeded"

    assert len(fake_conn.bound_queries) >= 12
    assert all("%s" not in q for q in fake_conn.bound_queries)
