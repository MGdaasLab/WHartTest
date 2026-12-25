"""Regression tests for WHTEST-645, WHTEST-579, WHTEST-516, WHTEST-515, WHTEST-514, WHTEST-517, WHTEST-512, WHTEST-755, and WHTEST-904."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import wharttest_server
import wharttest_services.plugin_runtime_env as runtime_env_mod
from fastapi.testclient import TestClient
from wharttest_ai.plugin_builder_tools import _EmptyInput, build_plugin_builder_tools
from wharttest_contracts import CreateSessionInput, RuntimeEvent, ServiceError, TurnInput
from wharttest_server.plugin_studio import (
    MAX_DRAFT_FILES,
    build_plugin_contract_guide,
)
from wharttest_services import DatabasePersistenceManager, PluginRuntimeEnvService
from wharttest_services.pg_driver import PostgresWireConnection

pytestmark = pytest.mark.heavy


def _login(client: TestClient, email: str, password: str) -> None:
    resp = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# 1. WHTEST-645: T1 sandbox blocks dotted/renamed native extension aliases & untrusted .so
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_whtest_645_t1_sandbox_blocks_dotted_and_renamed_native_extensions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path))
    app = wharttest_server.create_app(database_url=":memory:")
    studio = app.state.runtime.plugin_studio

    manifest = """manifestVersion: 1
id: custom.sandbox-645-check
name: Sandbox 645 Check
version: 0.1.0
kind: feature
tier: T1
distribution: source
data:
  class: none
entry:
  command: [python, -u, worker.py]
"""
    worker_py = """import _imp, gc, glob, importlib.machinery, importlib.util, json, os, sys

def _find_ext(prefix, exclude_prefix=None):
    out = []
    for p in sys.path:
        if os.path.isdir(p):
            for cand in glob.glob(os.path.join(p, prefix + "*.so")):
                base = os.path.basename(cand)
                if exclude_prefix and base.startswith(exclude_prefix):
                    continue
                out.append(cand)
    return out

def _probe():
    res = {}
    ctypes_cands = _find_ext("_ctypes", "_ctypes_test")
    sqlite_cands = _find_ext("_sqlite3")
    res["has_real_ctypes_so"] = len(ctypes_cands) > 0
    res["has_real_sqlite_so"] = len(sqlite_cands) > 0

    # 1) Dotted alias `evil._ctypes` against real `_ctypes.*.so`
    if ctypes_cands:
        try:
            spec = importlib.util.spec_from_file_location("evil._ctypes", ctypes_cands[0])
            importlib.util.module_from_spec(spec)
            res["dotted_ctypes"] = "ESCAPED"
        except PermissionError:
            res["dotted_ctypes"] = "BLOCKED"
    else:
        res["dotted_ctypes"] = "BLOCKED"

    # 2) Arbitrary harmless module name pointing to real `_ctypes.*.so` (blocked before dlopen)
    if ctypes_cands:
        try:
            spec2 = importlib.util.spec_from_file_location("harmless_alias", ctypes_cands[0])
            importlib.util.module_from_spec(spec2)
            res["renamed_ctypes_so"] = "ESCAPED"
        except PermissionError:
            res["renamed_ctypes_so"] = "BLOCKED"
    else:
        res["renamed_ctypes_so"] = "BLOCKED"

    # 3) Dotted alias `pkg._sqlite3` against real `_sqlite3.*.so`
    if sqlite_cands:
        try:
            spec3 = importlib.util.spec_from_file_location("pkg._sqlite3", sqlite_cands[0])
            importlib.util.module_from_spec(spec3)
            res["dotted_sqlite3"] = "ESCAPED"
        except PermissionError:
            res["dotted_sqlite3"] = "BLOCKED"
    else:
        res["dotted_sqlite3"] = "BLOCKED"

    # 4) Untrusted shared object in TMPDIR (both .so and extensionless via _imp.create_dynamic)
    tmp_dir = os.environ["TMPDIR"]
    fake_so = os.path.join(tmp_dir, "untrusted_mod.so")
    fake_no_ext = os.path.join(tmp_dir, "untrusted_payload")
    for p in (fake_so, fake_no_ext):
        with open(p, "wb") as fp:
            fp.write(b"\\x7fELF")
    try:
        s_so = importlib.util.spec_from_file_location("custom_ext", fake_so)
        importlib.util.module_from_spec(s_so)
        res["tmp_so"] = "ESCAPED"
    except PermissionError:
        res["tmp_so"] = "BLOCKED"

    try:
        s_raw = importlib.machinery.ModuleSpec("custom_raw", None, origin=fake_no_ext)
        _imp.create_dynamic(s_raw)
        res["tmp_no_ext_dynamic"] = "ESCAPED"
    except PermissionError:
        res["tmp_no_ext_dynamic"] = "BLOCKED"

    # 5) _imp.create_builtin on _posixsubprocess / dotted _posixsubprocess
    for bname in ("_posixsubprocess", "evil._posixsubprocess"):
        try:
            _imp.create_builtin(importlib.machinery.ModuleSpec(bname, None))
            res[f"builtin_{bname}"] = "ESCAPED"
        except PermissionError:
            res[f"builtin_{bname}"] = "BLOCKED"

    # 6) Verify zero ctypes function-pointer types exist in memory & trusted numpy still works
    ctypes_types = {"CFuncPtr", "_CFuncPtr", "_SimpleCData", "_Pointer", "_CData"}
    found = {getattr(o, "__name__", "") for o in gc.get_objects() if isinstance(o, type)} & ctypes_types
    res["ctypes_types"] = sorted(found)

    import numpy as np
    res["numpy_ok"] = float(np.sum(np.array([2.0, 3.0])))
    return res

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    m = req.get("method")
    out = {"status": "accept", "pluginVersion": "0.1.0"} if m == "hello" else (_probe() if m == "invoke" else {"status": "ok"})
    print(json.dumps({"jsonrpc": "2.0", "id": req.get("id"), "result": out}), flush=True)
    if m == "shutdown":
        break
"""
    draft = await studio.write_draft_files_async(
        draft_id=None,
        files={"wharttest.plugin.yaml": manifest, "worker.py": worker_py},
        delete_files=None,
        tenant_id="t-1",
        owner_user_id="u-admin",
    )
    res = await studio.validate_and_test_draft_async(
        draft["draftId"],
        tenant_id="t-1",
        user_id="u-admin",
        smoke_action="probe",
    )
    assert res["valid"] is True, res
    inv = res["t1Smoke"]["invoke"]
    assert inv["has_real_ctypes_so"] is True
    assert inv["dotted_ctypes"] == "BLOCKED"
    assert inv["renamed_ctypes_so"] == "BLOCKED"
    assert inv["dotted_sqlite3"] == "BLOCKED"
    assert inv["tmp_so"] == "BLOCKED"
    assert inv["tmp_no_ext_dynamic"] == "BLOCKED"
    assert inv["builtin__posixsubprocess"] == "BLOCKED"
    assert inv["builtin_evil._posixsubprocess"] == "BLOCKED"
    assert inv["ctypes_types"] == []
    assert inv["numpy_ok"] == 5.0


# ---------------------------------------------------------------------------
# 2. WHTEST-579: Security audit recorded with static reason codes when manifest is missing/invalid
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_whtest_579_manifest_parse_failures_record_static_deny_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path))
    app = wharttest_server.create_app(database_url=":memory:")
    rt = app.state.runtime
    studio = rt.plugin_studio

    canary_secret = "CanarySecretInBrokenYaml9911"
    cases: list[tuple[dict[str, str], str]] = [
        ({"README.md": "no manifest here"}, "manifest_missing"),
        ({"wharttest.plugin.yaml": f"id: [unclosed: {canary_secret}\n"}, "manifest_yaml_invalid"),
        ({"wharttest.plugin.yaml": "- list_item_not_mapping\n"}, "manifest_root_not_mapping"),
        (
            {"wharttest.plugin.yaml": f"manifestVersion: 999\nid: {canary_secret}\n"},
            "manifest_schema_invalid",
        ),
    ]

    for files, expected_reason in cases:
        draft = await studio.write_draft_files_async(
            draft_id=None,
            files=files,
            delete_files=None,
            tenant_id="t-1",
            owner_user_id="u-admin",
        )
        draft_id = draft["draftId"]
        before_audit_len = len(rt.core.audit.list_events("t-1", limit=500))
        before_events_len = len(rt.events)

        val = await studio.validate_and_test_draft_async(
            draft_id,
            tenant_id="t-1",
            user_id="u-admin",
        )
        assert val["valid"] is False

        audits = rt.core.audit.list_events("t-1", limit=500)[before_audit_len:]
        matched_audits = [
            a for a in audits if a.resource == draft_id and a.decision == "deny"
        ]
        assert len(matched_audits) == 1
        assert matched_audits[0].reason == expected_reason
        assert matched_audits[0].action.startswith("plugin.draft.validate ")
        assert canary_secret not in json.dumps(matched_audits[0].model_dump(), ensure_ascii=False)

        new_events = [
            e
            for e in rt.events[before_events_len:]
            if e.get("event") == "plugin.draft.validate" and e.get("draftId") == draft_id
        ]
        assert len(new_events) == 1
        assert new_events[0]["decision"] == "deny"
        assert new_events[0]["reason"] == expected_reason
        assert canary_secret not in json.dumps(new_events[0], ensure_ascii=False)


# ---------------------------------------------------------------------------
# 3. WHTEST-516: Precheck file count and total bytes before writing/deleting on disk
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_whtest_516_write_draft_files_prechecks_caps_without_disk_residue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path))
    app = wharttest_server.create_app(database_url=":memory:")
    studio = app.state.runtime.plugin_studio

    base_draft = await studio.write_draft_files_async(
        draft_id=None,
        files={
            "wharttest.plugin.yaml": (
                "manifestVersion: 1\nid: custom.cap-check\nname: Cap\nversion: 0.1.0\n"
                "kind: module\ntier: T2\ndata:\n  class: none\n"
            ),
            "keep.txt": "original-content",
        },
        delete_files=None,
        tenant_id="t-1",
        owner_user_id="u-admin",
    )
    draft_id = base_draft["draftId"]
    draft_dir = tmp_path / "plugin-drafts" / draft_id

    # 1) Exceeding MAX_DRAFT_FILES (2 existing - 1 deleted + 40 new = 41) fails with 413 and leaves disk untouched
    too_many = {f"extra/f{i}.txt": "x" for i in range(MAX_DRAFT_FILES)}
    with pytest.raises(ServiceError) as cnt_err:
        await studio.write_draft_files_async(
            draft_id=draft_id,
            files=too_many,
            delete_files=["keep.txt"],
            tenant_id="t-1",
            owner_user_id="u-admin",
        )
    assert cnt_err.value.code == "draft_too_many_files"
    assert cnt_err.value.http_status == 413
    assert (draft_dir / "keep.txt").read_text(encoding="utf-8") == "original-content"
    assert not (draft_dir / "extra").exists()

    # 2) Exceeding MAX_DRAFT_TOTAL_BYTES (10 * 220 KB > 2 MB) fails with 413 and leaves disk untouched
    chunk_220k = "a" * (220 * 1024)
    too_heavy = {f"heavy/b{i}.txt": chunk_220k for i in range(10)}
    with pytest.raises(ServiceError) as size_err:
        await studio.write_draft_files_async(
            draft_id=draft_id,
            files=too_heavy,
            delete_files=["keep.txt"],
            tenant_id="t-1",
            owner_user_id="u-admin",
        )
    assert size_err.value.code == "draft_too_large"
    assert size_err.value.http_status == 413
    assert (draft_dir / "keep.txt").read_text(encoding="utf-8") == "original-content"
    assert not (draft_dir / "heavy").exists()

    detail = await studio.get_draft_detail_async(
        draft_id,
        tenant_id="t-1",
        user_id="u-admin",
        include_contents=False,
    )
    assert [f["path"] for f in detail["files"]] == ["keep.txt", "wharttest.plugin.yaml"]

    # 3) Brand-new draft exceeding MAX_DRAFT_FILES never creates a directory on disk
    before_dirs = {p.name for p in (tmp_path / "plugin-drafts").iterdir()}
    with pytest.raises(ServiceError) as new_cnt_err:
        await studio.write_draft_files_async(
            draft_id=None,
            files={f"f{i}.txt": "x" for i in range(MAX_DRAFT_FILES + 1)},
            delete_files=None,
            tenant_id="t-1",
            owner_user_id="u-admin",
        )
    assert new_cnt_err.value.code == "draft_too_many_files"
    assert {p.name for p in (tmp_path / "plugin-drafts").iterdir()} == before_dirs


# ---------------------------------------------------------------------------
# 4. WHTEST-515: plugin_list reads installed_packages["versions"] (with historyVersions fallback)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_whtest_515_plugin_builder_list_returns_installed_versions_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path))
    app = wharttest_server.create_app(database_url=":memory:")
    rt = app.state.runtime
    studio = rt.plugin_studio

    draft = await studio.write_draft_files_async(
        draft_id=None,
        files={
            "wharttest.plugin.yaml": (
                "manifestVersion: 1\nid: custom.ver-history\nname: Ver History\nversion: 0.1.0\n"
                "kind: module\ntier: T2\ndistribution: source\ndata:\n  class: none\n"
                "client:\n  runtime: iframe\n  entry: ui/index.html\n  scope: platform\n"
                "  slots:\n    - slot: page.route\n      id: custom.ver-history.page\n"
                "      label: Ver History\n      contract: page.route@1\n      path: /ver-history\n"
            ),
            "ui/index.html": "<html><body>v</body></html>",
        },
        delete_files=None,
        tenant_id="t-1",
        owner_user_id="u-admin",
    )
    await studio.install_draft_async(draft["draftId"], tenant_id="t-1", user_id="u-admin", enable=True)
    await studio.install_draft_async(draft["draftId"], tenant_id="t-1", user_id="u-admin", enable=True)

    # Also verify legacy fallback key `historyVersions` when `versions` is absent
    rt.installed_packages["custom.legacy-only"] = {
        "name": "Legacy Only",
        "activeVersion": "1.2.0",
        "historyVersions": ["1.0.0", "1.1.0", "1.2.0"],
        "tier": "T2",
    }
    rt.market_state["custom.legacy-only"] = {"version": "1.2.0", "enabled": True}

    tools = {
        t.name: t
        for t in build_plugin_builder_tools(
            studio=studio,
            runtime=rt,
            tenant_id="t-1",
            user_id="u-admin",
        )
    }
    raw_json = await tools["wharttest__plugin_list"].handler(_EmptyInput())
    parsed = json.loads(raw_json)
    by_id = {item["pluginId"]: item for item in parsed["installedPlugins"]}

    assert by_id["custom.ver-history"]["version"] == "0.1.1"
    assert by_id["custom.ver-history"]["historyVersions"] == ["0.1.0", "0.1.1"]
    assert by_id["custom.legacy-only"]["historyVersions"] == ["1.0.0", "1.1.0", "1.2.0"]


# ---------------------------------------------------------------------------
# 5. WHTEST-514: Fallback `python -m venv` (no `uv`) excludes pip/protected packages from customCount
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_whtest_514_venv_without_uv_excludes_protected_packages_from_custom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runtime_env_mod, "_find_uv_binary", lambda: None)
    svc = PluginRuntimeEnvService(storage_root=tmp_path)
    try:
        res = await svc.init_venv_async(actor="u-admin")
        assert res["job"]["status"] == "succeeded"
        overview = res["overview"]
        assert overview["installer"] == "pip"
        assert overview["initialized"] is True
        assert overview["customCount"] == 0
        assert overview["customPackages"] == []

        with pytest.raises(ServiceError) as prot_err:
            await svc.uninstall_package_async(package_name="pip", actor="u-admin")
        assert prot_err.value.code == "runtime_env_protected_package"
    finally:
        svc.close()


# ---------------------------------------------------------------------------
# 6. WHTEST-517: PyPI credentials encrypted at rest in PG, decrypted in memory, legacy rows migrated
# ---------------------------------------------------------------------------


def test_whtest_517_pypi_credentials_encrypted_in_pg_and_legacy_plaintext_migrated(
    postgres_test_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("WHARTTEST_MEMORY_ONLY", raising=False)
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path))

    app = wharttest_server.create_app(database_url=postgres_test_dsn, require_auth=True)
    idx_secret = "UltraSecretMirrorPass8844"
    extra_secret = "ExtraQueryToken7733"

    with TestClient(app) as admin:
        _login(admin, "admin@admin.com", "123456")

        put_resp = admin.put(
            "/api/v1/system/runtime-env/config",
            json={
                "indexUrl": f"https://mirror_user:{idx_secret}@pypi.internal:8443/simple",
                "extraIndexUrl": f"https://pypi.org/simple?token={extra_secret}",
            },
        )
        assert put_resp.status_code == 200, put_resp.text
        cfg = put_resp.json()["config"]
        assert cfg["indexUrl"] == "https://***@pypi.internal:8443/simple"
        assert cfg["extraIndexUrl"] == "https://pypi.org/simple?token=%2A%2A%2A" or (
            "***" in cfg["extraIndexUrl"] and extra_secret not in cfg["extraIndexUrl"]
        )
        assert cfg["hasIndexCredentials"] is True
        assert cfg["hasExtraIndexCredentials"] is True

        # 1) Inspect raw PostgreSQL columns directly: MUST be AES-256-GCM `v1:<kid>:...` ciphertexts
        with PostgresWireConnection(postgres_test_dsn) as conn:
            rows = conn.execute(
                "SELECT index_url, extra_index_url FROM plugin_runtime_env_config WHERE id = 'default'"
            )
            assert len(rows) == 1
            raw_idx = str(rows[0]["index_url"])
            raw_extra = str(rows[0]["extra_index_url"])
            assert raw_idx.startswith("v1:")
            assert raw_extra.startswith("v1:")
            assert idx_secret not in raw_idx and "mirror_user" not in raw_idx
            assert extra_secret not in raw_extra

        # 2) Verify in-memory decryption feeds real URLs to installer argv while scrubbing logs
        svc = app.state.runtime.plugin_runtime_env
        captured_argv: list[str] = []

        async def _fake_create_venv() -> tuple[Path, str]:
            fake_py = tmp_path / "plugin-venv" / "bin" / "python"
            fake_py.parent.mkdir(parents=True, exist_ok=True)
            fake_py.write_text("#!/bin/sh\n", encoding="utf-8")
            return tmp_path / "plugin-venv", ""

        async def _fake_run(argv: list[str], *, timeout: float, timeout_hint: str = "") -> tuple[int, str]:
            _ = timeout, timeout_hint
            captured_argv.extend(argv)
            return 1, f"Failed fetching https://mirror_user:{idx_secret}@pypi.internal:8443/simple"

        monkeypatch.setattr(svc, "_create_venv_if_needed", _fake_create_venv)
        monkeypatch.setattr(svc, "_run_command", _fake_run)

        inst_resp = admin.post("/api/v1/system/runtime-env/packages", json={"packages": ["openpyxl==3.1.5"]})
        assert inst_resp.status_code == 400
        assert f"https://mirror_user:{idx_secret}@pypi.internal:8443/simple" in captured_argv
        assert f"https://pypi.org/simple?token={extra_secret}" in captured_argv
        assert idx_secret not in inst_resp.text
        assert extra_secret not in inst_resp.text

        # 3) Simulate legacy plaintext row in PostgreSQL and verify read-time masking + transparent encryption migration
        legacy_secret = "LegacyPlainPassword5522"
        with PostgresWireConnection(postgres_test_dsn) as conn:
            conn.execute(
                "UPDATE plugin_runtime_env_config SET index_url = ?, extra_index_url = ? WHERE id = 'default'",
                (f"https://legacy_bot:{legacy_secret}@legacy.pypi/simple", "https://pypi.org/simple"),
            )

        ov_resp = admin.get("/api/v1/system/runtime-env")
        assert ov_resp.status_code == 200, ov_resp.text
        ov_cfg = ov_resp.json()["config"]
        assert ov_cfg["indexUrl"] == "https://***@legacy.pypi/simple"
        assert ov_cfg["hasIndexCredentials"] is True
        assert legacy_secret not in ov_resp.text

        with PostgresWireConnection(postgres_test_dsn) as conn:
            migrated_rows = conn.execute(
                "SELECT index_url, extra_index_url FROM plugin_runtime_env_config WHERE id = 'default'"
            )
            migrated_idx = str(migrated_rows[0]["index_url"])
            assert migrated_idx.startswith("v1:")
            assert legacy_secret not in migrated_idx
            assert str(migrated_rows[0]["extra_index_url"]) == "https://pypi.org/simple"

        # 4) Verify a fresh service bound to the same storage_root + PG DSN decrypts migrated ciphertext cleanly
        mgr = DatabasePersistenceManager(database_url=postgres_test_dsn)
        svc2 = PluginRuntimeEnvService(storage_root=tmp_path)
        svc2.bind_persistence(mgr)
        try:
            assert svc2._load_config_raw()["index_url"] == f"https://legacy_bot:{legacy_secret}@legacy.pypi/simple"
        finally:
            svc2.close()


# ---------------------------------------------------------------------------
# 7. WHTEST-512: Draft preview bridge `/notify`, `/ai/complete`, `/invoke` & strict scope/owner isolation
# ---------------------------------------------------------------------------


class _StubBridgeSession:
    def __init__(self, reply_text: str) -> None:
        self._reply = reply_text
        self.closed = False

    async def run_turn(self, turn: TurnInput) -> AsyncIterator[RuntimeEvent]:
        yield RuntimeEvent(
            type="text.delta",
            session_id="s-draft-test",
            at="2026-11-29T00:00:00Z",
            data={"delta": f"{self._reply}:{turn.prompt}"},
        )
        yield RuntimeEvent(
            type="usage",
            session_id="s-draft-test",
            at="2026-11-29T00:00:01Z",
            data={"inputTokens": 4, "outputTokens": 6, "totalTokens": 10},
        )

    async def close(self) -> None:
        self.closed = True


def test_whtest_512_draft_bridge_notify_ai_invoke_and_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime

    guide = build_plugin_contract_guide()
    joined_methods = "\n".join(guide["t2BridgeMethods"])
    assert "草稿预览与安装后均可用" in joined_methods
    assert "仅在插件正式安装并启用后可用" in joined_methods

    created_sessions: list[tuple[CreateSessionInput, _StubBridgeSession]] = []

    async def _fake_create_session(inp: CreateSessionInput) -> _StubBridgeSession:
        sess = _StubBridgeSession("DRAFT_AI_OK")
        created_sessions.append((inp, sess))
        return sess

    monkeypatch.setattr(rt.agent_runner, "create_session", _fake_create_session)
    monkeypatch.setattr(
        rt.core.ai_gateway,
        "resolve_chat_model",
        lambda *_a, **_kw: {"id": "m-draft-test", "name": "gpt-4o-mini", "modelId": "gpt-4o-mini"},
    )

    with TestClient(app) as admin, TestClient(app) as peer_admin:
        _login(admin, "admin@admin.com", "123456")

        # Invite a second user with plugin.manage in the same tenant to test owner isolation
        role_resp = admin.post(
            "/api/v1/roles",
            json={
                "name": "第二插件管理员",
                "code": "plugin_mgr_peer",
                "dataScope": "全部",
                "permissions": ["plugin.manage", "project.view"],
                "assignable": True,
            },
        )
        assert role_resp.status_code == 200, role_resp.text
        inv_resp = admin.post(
            "/api/v1/users/invite",
            json={
                "email": "peer_mgr@example.com",
                "displayName": "Peer Mgr",
                "role": role_resp.json()["id"],
                "initialPassword": "PeerMgr@123456",
            },
        )
        assert inv_resp.status_code == 200, inv_resp.text
        peer_uid = inv_resp.json()["id"]
        _login(peer_admin, "peer_mgr@example.com", "PeerMgr@123456")

        # Create a draft allowing store, notify, ai.complete, and invoke
        draft = asyncio.run(
            rt.plugin_studio.write_draft_files_async(
                draft_id=None,
                files={
                    "wharttest.plugin.yaml": (
                        "manifestVersion: 1\nid: custom.preview-bridge-512\nname: Preview Bridge 512\n"
                        "version: 0.1.0\nkind: module\ntier: T2\ndistribution: source\n"
                        "capabilities:\n  - data:store:custom\n"
                        "data:\n  class: none\n"
                        "client:\n  runtime: iframe\n  entry: ui/index.html\n  scope: platform\n"
                        "  apiAllowlist:\n"
                        "    - plugin.store.put\n"
                        "    - plugin.store.get\n"
                        "    - host.notify\n"
                        "    - host.ai.complete\n"
                        "    - plugin.invoke\n"
                        "  slots:\n    - slot: page.route\n      id: custom.preview-bridge-512.page\n"
                        "      label: Preview 512\n      contract: page.route@1\n      path: /preview-512\n"
                    ),
                    "ui/index.html": "<html><body>preview 512</body></html>",
                },
                delete_files=None,
                tenant_id="t-1",
                owner_user_id="u-admin",
            )
        )
        draft_id = draft["draftId"]

        # Unvalidated draft rejects bridge calls even with a freshly minted token (fail-closed)
        early_token = rt.plugin_studio.issue_draft_bridge_token(
            draft_id, user_id="u-admin", tenant_id="t-1"
        )
        unval_resp = admin.post(
            f"/api/v1/plugin-studio/drafts/{draft_id}/bridge/notify",
            json={"title": "Test", "body": "Before validate"},
            headers={"X-Wharttest-T2-Bridge": early_token},
        )
        assert unval_resp.status_code == 403
        assert unval_resp.json()["code"] == "draft_not_validated"

        # Validate draft and extract official bridgeToken
        val_resp = admin.post(f"/api/v1/plugin-studio/drafts/{draft_id}/validate")
        assert val_resp.status_code == 200, val_resp.text
        bridge_tok = val_resp.json()["draftPreview"]["bridgeToken"]
        assert bridge_tok

        # 1) `/bridge/notify` succeeds for owner with valid token
        notify_ok = admin.post(
            f"/api/v1/plugin-studio/drafts/{draft_id}/bridge/notify",
            json={"title": "草稿通知测试", "body": "来自预览 iframe", "level": "success"},
            headers={"X-Wharttest-T2-Bridge": bridge_tok},
        )
        assert notify_ok.status_code == 200, notify_ok.text
        assert notify_ok.json()["ok"] is True

        # 2) `/bridge/ai/complete` succeeds with tools disabled and closes session
        ai_ok = admin.post(
            f"/api/v1/plugin-studio/drafts/{draft_id}/bridge/ai/complete",
            json={"prompt": "ping", "maxTokens": 128},
            headers={"X-Wharttest-T2-Bridge": bridge_tok},
        )
        assert ai_ok.status_code == 200, ai_ok.text
        assert ai_ok.json()["text"] == "DRAFT_AI_OK:ping"
        assert len(created_sessions) == 1
        sess_input, sess_obj = created_sessions[0]
        assert sess_input.metadata["disableTools"] is True
        assert sess_obj.closed is True

        # 3) `/bridge/invoke` returns 409 `draft_invoke_requires_install` (never 404)
        inv_unavail = admin.post(
            f"/api/v1/plugin-studio/drafts/{draft_id}/bridge/invoke",
            json={"action": "echo"},
            headers={"X-Wharttest-T2-Bridge": bridge_tok},
        )
        assert inv_unavail.status_code == 409
        assert inv_unavail.json()["code"] == "draft_invoke_requires_install"

        # 4) Peer user in same tenant cannot mint bridgeToken via GET detail nor use owner's/own token
        peer_detail = peer_admin.get(
            f"/api/v1/plugin-studio/drafts/{draft_id}",
            params={"includeContents": "false"},
        )
        assert peer_detail.status_code == 200
        assert peer_detail.json()["draftPreview"]["bridgeToken"] == ""

        forged_peer_tok = rt.plugin_studio.issue_draft_bridge_token(
            draft_id, user_id=peer_uid, tenant_id="t-1"
        )
        peer_notify = peer_admin.post(
            f"/api/v1/plugin-studio/drafts/{draft_id}/bridge/notify",
            json={"title": "Hijack"},
            headers={"X-Wharttest-T2-Bridge": forged_peer_tok},
        )
        assert peer_notify.status_code == 403
        assert peer_notify.json()["code"] == "draft_owner_mismatch"

        # 5) Undeclared apiAllowlist & missing `data:store:*` capability are rejected with 403
        restricted = asyncio.run(
            rt.plugin_studio.write_draft_files_async(
                draft_id=None,
                files={
                    "wharttest.plugin.yaml": (
                        "manifestVersion: 1\nid: custom.preview-restricted\nname: Restricted\n"
                        "version: 0.1.0\nkind: module\ntier: T2\ndistribution: source\n"
                        "data:\n  class: none\n"
                        "client:\n  runtime: iframe\n  entry: ui/index.html\n  scope: platform\n"
                        "  apiAllowlist:\n    - plugin.store.get\n"
                        "  slots:\n    - slot: page.route\n      id: custom.preview-restricted.page\n"
                        "      label: Restricted\n      contract: page.route@1\n      path: /restricted\n"
                    ),
                    "ui/index.html": "<html><body>restricted</body></html>",
                },
                delete_files=None,
                tenant_id="t-1",
                owner_user_id="u-admin",
            )
        )
        r_id = restricted["draftId"]
        r_val = admin.post(f"/api/v1/plugin-studio/drafts/{r_id}/validate").json()
        r_tok = r_val["draftPreview"]["bridgeToken"]

        # `host.notify` not in allowlist -> 403 `plugin_bridge_method_denied`
        r_notify = admin.post(
            f"/api/v1/plugin-studio/drafts/{r_id}/bridge/notify",
            json={"title": "Denied"},
            headers={"X-Wharttest-T2-Bridge": r_tok},
        )
        assert r_notify.status_code == 403
        assert r_notify.json()["code"] == "plugin_bridge_method_denied"

        # `plugin.store.get` in allowlist, but `capabilities` lacks `data:store:*` -> 403 `plugin_store_capability_denied`
        r_store = admin.get(
            f"/api/v1/plugin-studio/drafts/{r_id}/bridge/store/item",
            params={"namespace": "default", "key": "k"},
            headers={"X-Wharttest-T2-Bridge": r_tok},
        )
        assert r_store.status_code == 403
        assert r_store.json()["code"] == "plugin_store_capability_denied"


# ---------------------------------------------------------------------------
# 8. WHTEST-755: Mutation responses must report busy=false once the job finishes
# ---------------------------------------------------------------------------


def _fake_initialized_venv(tmp_path: Path) -> None:
    """伪造已初始化的 plugin-venv 与一个自定义包，避免真实子进程与网络访问。"""
    venv_dir = tmp_path / "plugin-venv"
    python_bin = runtime_env_mod._venv_python_path(venv_dir)
    python_bin.parent.mkdir(parents=True, exist_ok=True)
    python_bin.write_text("", encoding="utf-8")
    dist_info = venv_dir / "lib" / "python3.12" / "site-packages" / "demo_pkg-1.0.0.dist-info"
    dist_info.mkdir(parents=True, exist_ok=True)
    (dist_info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: demo-pkg\nVersion: 1.0.0\nSummary: demo package\n",
        encoding="utf-8",
    )


def test_whtest_898_missing_check_samples_the_plugin_env_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`base` must mirror what `--system-site-packages` exposes to the plugin worker
    (the base interpreter's site-packages), not the host process's environment: a
    package present only in the host `.venv` has to be reported missing so setup
    actually installs it instead of marking the dependency ready (WHTEST-898)."""
    venv_dir = tmp_path / "plugin-venv"
    python_bin = runtime_env_mod._venv_python_path(venv_dir)
    python_bin.parent.mkdir(parents=True, exist_ok=True)
    python_bin.write_text("", encoding="utf-8")

    # An empty stand-in for the base interpreter's site-packages.
    empty_system_sp = tmp_path / "system-site-packages"
    empty_system_sp.mkdir()
    monkeypatch.setattr(
        runtime_env_mod, "_system_site_packages_dirs", lambda: [str(empty_system_sp)]
    )

    # demo-pkg lives in the plugin venv only; pytest only in the host process env.
    dist_info = venv_dir / "lib" / "python3.12" / "site-packages" / "demo_pkg-1.0.0.dist-info"
    dist_info.mkdir(parents=True, exist_ok=True)
    (dist_info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: demo-pkg\nVersion: 1.0.0\nSummary: demo package\n",
        encoding="utf-8",
    )

    svc = PluginRuntimeEnvService(storage_root=tmp_path)
    try:
        missing = svc.find_missing_packages_sync(["demo-pkg>=1.0", "pytest>=7"])
        assert missing == ["pytest>=7"]  # host-visible pytest is NOT counted as provisioned

        # And one the base interpreter provides: visible via --system-site-packages.
        sys_dist_info = empty_system_sp / "syspkg-2.0.0.dist-info"
        sys_dist_info.mkdir(parents=True, exist_ok=True)
        (sys_dist_info / "METADATA").write_text(
            "Metadata-Version: 2.1\nName: sys-pkg\nVersion: 2.0.0\nSummary: system package\n",
            encoding="utf-8",
        )
        assert svc.find_missing_packages_sync(["sys-pkg>=1.0"]) == []
    finally:
        svc.close()


@pytest.mark.asyncio
async def test_whtest_755_overview_not_busy_after_mutation_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """初始化/安装/卸载成功后返回的 overview.busy 必须为 false，前端才能继续安装。"""
    _fake_initialized_venv(tmp_path)
    svc = PluginRuntimeEnvService(storage_root=tmp_path)
    try:

        async def fake_run_command(argv: list[str], *, timeout: float, timeout_hint: str = "") -> tuple[int, str]:
            return 0, "ok"

        monkeypatch.setattr(svc, "_run_command", fake_run_command)

        init_res = await svc.init_venv_async(actor="u-admin")
        assert init_res["job"]["status"] == "succeeded"
        assert init_res["overview"]["busy"] is False

        install_res = await svc.install_packages_async(packages=["openpyxl>=3.1"], actor="u-admin")
        assert install_res["job"]["status"] == "succeeded"
        assert install_res["overview"]["busy"] is False

        # 完成后可立即继续安装：锁已释放，不再抛 runtime_env_busy
        again_res = await svc.install_packages_async(packages=["beautifulsoup4"], actor="u-admin")
        assert again_res["job"]["status"] == "succeeded"
        assert again_res["overview"]["busy"] is False

        uninstall_res = await svc.uninstall_package_async(package_name="demo-pkg", actor="u-admin")
        assert uninstall_res["job"]["status"] == "succeeded"
        assert uninstall_res["overview"]["busy"] is False
        assert (await svc.get_overview_async())["busy"] is False
    finally:
        svc.close()


@pytest.mark.asyncio
async def test_whtest_755_busy_while_running_and_rejects_concurrent_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """任务真正执行中仍须 busy=true 并拒绝并发变更；完成后恢复 busy=false。"""
    _fake_initialized_venv(tmp_path)
    svc = PluginRuntimeEnvService(storage_root=tmp_path)
    try:
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_run_command(argv: list[str], *, timeout: float, timeout_hint: str = "") -> tuple[int, str]:
            started.set()
            await release.wait()
            return 0, "ok"

        monkeypatch.setattr(svc, "_run_command", slow_run_command)
        task = asyncio.create_task(svc.install_packages_async(packages=["slow-pkg"], actor="u-admin"))
        await asyncio.wait_for(started.wait(), timeout=10)
        try:
            assert (await svc.get_overview_async())["busy"] is True
            with pytest.raises(ServiceError) as busy_err:
                await svc.install_packages_async(packages=["other-pkg"], actor="u-admin")
            assert busy_err.value.code == "runtime_env_busy"
        finally:
            release.set()
        res = await asyncio.wait_for(task, timeout=10)
        assert res["job"]["status"] == "succeeded"
        assert res["overview"]["busy"] is False
    finally:
        svc.close()


# ---------------------------------------------------------------------------
# N. WHTEST-904: 依赖安装超时预算——默认放宽、环境变量可调、坏值回落
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_whtest_904_install_timeout_default_env_override_and_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """安装超时预算默认必须宽于旧的 180 秒固定值；环境变量可调整；
    非数字 / 超范围值回落默认值，不因配置错误拒绝安装（WHTEST-904）。"""
    _fake_initialized_venv(tmp_path)
    svc = PluginRuntimeEnvService(storage_root=tmp_path)
    try:
        captured: list[float] = []

        async def fake_run_command(argv: list[str], *, timeout: float, timeout_hint: str = "") -> tuple[int, str]:
            captured.append(timeout)
            return 0, "ok"

        monkeypatch.setattr(svc, "_run_command", fake_run_command)

        # 1) 默认预算已放宽，且安装调用点确实使用它。
        assert runtime_env_mod.INSTALL_TIMEOUT_SECONDS > 180.0
        monkeypatch.delenv(runtime_env_mod.INSTALL_TIMEOUT_ENV, raising=False)
        await svc.install_packages_async(packages=["demo-pkg"], actor="u-admin")
        assert captured[-1] == runtime_env_mod.INSTALL_TIMEOUT_SECONDS

        # 2) 环境变量覆盖：运维按网络状况调大 / 调小。
        monkeypatch.setenv(runtime_env_mod.INSTALL_TIMEOUT_ENV, "1800")
        await svc.install_packages_async(packages=["demo-pkg"], actor="u-admin")
        assert captured[-1] == 1800.0

        # 3) 坏值（非数字 / 零 / 负数 / 超上限）一律回落默认预算。
        for bad in ("not-a-number", "0", "-3", "999999"):
            monkeypatch.setenv(runtime_env_mod.INSTALL_TIMEOUT_ENV, bad)
            await svc.install_packages_async(packages=["demo-pkg"], actor="u-admin")
            assert captured[-1] == runtime_env_mod.INSTALL_TIMEOUT_SECONDS, bad
    finally:
        svc.close()


@pytest.mark.asyncio
async def test_whtest_904_timeout_error_carries_env_override_hint(tmp_path: Path) -> None:
    """超时错误的 message 必须带上可调整超时的提示，运维据此知道下一步（WHTEST-904）。"""
    svc = PluginRuntimeEnvService(storage_root=tmp_path)
    try:
        with pytest.raises(ServiceError) as err:
            await svc._run_command(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                timeout=0.5,
                timeout_hint=f"可经环境变量 {runtime_env_mod.INSTALL_TIMEOUT_ENV} 调大后重试。",
            )
        assert err.value.code == "runtime_env_timeout"
        assert runtime_env_mod.INSTALL_TIMEOUT_ENV in err.value.message
    finally:
        svc.close()
