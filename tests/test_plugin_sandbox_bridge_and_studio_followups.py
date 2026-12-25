from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import wharttest_server
from fastapi.testclient import TestClient
from wharttest_server.plugin_bridge_routes import (
    _scope_user_kv_namespace,
    is_t2_bridge_method_allowed,
)

pytestmark = pytest.mark.heavy


def _login(client: TestClient, email: str, password: str) -> None:
    resp = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


_T1_BASE_MANIFEST = """manifestVersion: 1
id: custom.sandbox-followup
name: Sandbox Followup
version: 0.1.0
kind: module
tier: T1
distribution: source
entry:
  transport: jsonrpc
  command: [python, -u, worker.py]
data:
  class: none
"""


@pytest.mark.asyncio
async def test_whtest_576_577_578_sandbox_blocks_c_escapes_allows_numpy_and_subdir_imports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers WHTEST-576 (_posixsubprocess & sqlite3 escape blocked), WHTEST-577 (ctypes/numpy
    import allowed while draft .so blocked + stderr surfaced on crash), and WHTEST-578 (subdir
    entry script sibling import works)."""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=False)
    rt = app.state.runtime
    studio = rt.plugin_studio

    host_sqlite_target = tmp_path / "host-sqlite-escape.db"

    try:
        # 1. WHTEST-576 + WHTEST-577 + WHTEST-578 in a subdir T1 worker (`src/worker.py` -> `import helper`, `import ctypes`, `import numpy`)
        subdir_manifest = _T1_BASE_MANIFEST.replace(
            "command: [python, -u, worker.py]",
            "command: [python, -u, src/worker.py]",
        )
        helper_py = "def compute_sum(vals):\n    import ctypes, numpy as np\n    return float(np.sum(np.array(vals, dtype=float))), bool(ctypes.pythonapi)\n"
        worker_py = f"""import json, os, sqlite3, sys
import _posixsubprocess
import helper

def _run_checks():
    out = {{}}
    total, has_pyapi = helper.compute_sum([1.5, 2.5, 3.0])
    out["sum"] = total
    out["ctypes_ok"] = has_pyapi

    # 1) _posixsubprocess.fork_exec escape attempt must raise PermissionError
    try:
        _posixsubprocess.fork_exec(
            [b"/bin/sh", b"-c", b"id"],
            [b"/bin/sh"],
            True, (), None, None,
            -1, -1, -1, -1, -1, -1,
            *(0,) * 11,
        )
        out["posixsubprocess"] = "ESCAPED"
    except PermissionError:
        out["posixsubprocess"] = "BLOCKED"
    except TypeError:
        # Fallback if signature differs: still must be our blocked stub or blocked before fork
        try:
            _posixsubprocess.fork_exec()
            out["posixsubprocess"] = "ESCAPED"
        except PermissionError:
            out["posixsubprocess"] = "BLOCKED"

    # 2) sqlite3.connect outside write_roots must raise PermissionError
    try:
        conn = sqlite3.connect({str(host_sqlite_target)!r})
        conn.execute("CREATE TABLE t(x INT)")
        conn.close()
        out["sqlite_host"] = "ESCAPED"
    except PermissionError:
        out["sqlite_host"] = "BLOCKED"

    # 3) sqlite3 :memory: and ephemeral TMPDIR remain usable for legitimate smoke logic
    mem_conn = sqlite3.connect(":memory:")
    out["sqlite_mem"] = mem_conn.execute("SELECT 42").fetchone()[0]
    mem_conn.close()
    tmp_db = os.path.join(os.environ["TMPDIR"], "scratch.db")
    tmp_conn = sqlite3.connect(tmp_db)
    tmp_conn.execute("CREATE TABLE ok(v TEXT)")
    tmp_conn.close()
    out["sqlite_tmp"] = os.path.exists(tmp_db)

    # 4) Loading an untrusted .so from draft/tmp via ctypes.CDLL must be blocked
    fake_so = os.path.join(os.environ["TMPDIR"], "evil.so")
    with open(fake_so, "wb") as fp:
        fp.write(b"\\x7fELF")
    try:
        import ctypes
        ctypes.CDLL(fake_so)
        out["untrusted_dlopen"] = "ESCAPED"
    except PermissionError:
        out["untrusted_dlopen"] = "BLOCKED"
    return out

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    rid = req.get("id")
    m = req.get("method")
    if m == "hello":
        res = {{"status": "accept", "pluginVersion": "0.1.0"}}
    elif m == "health":
        res = {{"status": "ok"}}
    elif m == "invoke":
        res = _run_checks()
    else:
        res = {{"ok": True}}
    print(json.dumps({{"jsonrpc": "2.0", "id": rid, "result": res}}), flush=True)
    if m == "shutdown":
        break
"""
        draft = await studio.write_draft_files_async(
            draft_id=None,
            files={
                "wharttest.plugin.yaml": subdir_manifest,
                "src/helper.py": helper_py,
                "src/worker.py": worker_py,
            },
            delete_files=None,
            tenant_id="t-1",
            owner_user_id="u-admin",
        )
        res = await studio.validate_and_test_draft_async(
            draft["draftId"],
            tenant_id="t-1",
            user_id="u-admin",
            smoke_action="verify.all",
        )
        assert res["valid"] is True, res
        inv = res["t1Smoke"]["invoke"]
        assert inv["sum"] == 7.0
        assert inv["ctypes_ok"] is True
        assert inv["posixsubprocess"] == "BLOCKED"
        assert inv["sqlite_host"] == "BLOCKED"
        assert not host_sqlite_target.exists()
        assert inv["sqlite_mem"] == 42
        assert inv["sqlite_tmp"] is True
        assert inv["untrusted_dlopen"] == "BLOCKED"

        # 2. WHTEST-577: Crashing worker surfaces sanitized stderr diagnostic in t1Smoke.error
        crash_draft = await studio.write_draft_files_async(
            draft_id=None,
            files={
                "wharttest.plugin.yaml": _T1_BASE_MANIFEST.replace(
                    "custom.sandbox-followup", "custom.crash-diag"
                ),
                "worker.py": "raise RuntimeError('custom-startup-diagnostic-reason')\n",
            },
            delete_files=None,
            tenant_id="t-1",
            owner_user_id="u-admin",
        )
        crash_res = await studio.validate_and_test_draft_async(
            crash_draft["draftId"],
            tenant_id="t-1",
            user_id="u-admin",
        )
        assert crash_res["valid"] is False
        smoke_err = crash_res["t1Smoke"]["error"]
        assert "T1 worker exited before responding" in smoke_err
        assert "custom-startup-diagnostic-reason" in smoke_err
    finally:
        await rt.stop()


def test_whtest_583_584_580_582_bridge_scopes_warnings_namespace_caps_and_legacy_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers WHTEST-583 (scope allowlist matching SDK), WHTEST-584 (undeclared bridge warnings),
    WHTEST-580 (55/56/64-char namespaces), and WHTEST-582 (legacy/T1 shared namespace read fallback
    without cross-user spoofing)."""
    # Unit-level contract parity with `@wharttest/ui-plugin-sdk` isT2MethodAllowed
    assert is_t2_bridge_method_allowed("plugin.store.get", ["store:read"], http_method="GET") is True
    assert is_t2_bridge_method_allowed("plugin.store.list", ["data:store:read"], http_method="GET") is True
    assert is_t2_bridge_method_allowed("plugin.store.put", ["store:read"], http_method="PUT") is False
    assert is_t2_bridge_method_allowed("plugin.store.put", ["store:write"], http_method="PUT") is True
    assert is_t2_bridge_method_allowed("plugin.store.delete", ["data:store:write"], http_method="DELETE") is True
    assert is_t2_bridge_method_allowed("host.notify", ["host:write"]) is True
    assert is_t2_bridge_method_allowed("host.ai.complete", ["ai:write"]) is True
    assert is_t2_bridge_method_allowed("host.ai.complete", ["host:ai"]) is True
    # 插件取消自己的 AI 调用：与 complete 同一套授权语义（精确声明 / ai:write / host:ai）。
    assert is_t2_bridge_method_allowed("host.ai.cancel", ["host.ai.cancel"]) is True
    assert is_t2_bridge_method_allowed("host.ai.cancel", ["ai:write"]) is True
    assert is_t2_bridge_method_allowed("host.ai.cancel", ["host:ai"]) is True
    assert is_t2_bridge_method_allowed("host.ai.cancel", ["host:read"]) is False
    # host.openChatSession（t-990）与 host.openChat 同族：纯宿主页面处理（无服务端路由），
    # 但 allowlist 口径与 SDK 双侧 exact-match，任何作用域都不隐含。
    assert is_t2_bridge_method_allowed("host.openChatSession", ["host.openChatSession"]) is True
    assert is_t2_bridge_method_allowed("host.openChatSession", ["host.openChat"]) is False
    assert is_t2_bridge_method_allowed("host.openChatSession", ["host:write"]) is False
    assert is_t2_bridge_method_allowed("host.openChatSession", ["*"]) is False
    assert is_t2_bridge_method_allowed("plugin.store.put", ["*"]) is False

    for length in (54, 55, 56, 64):
        raw_ns = "a" * length
        clean, scoped = _scope_user_kv_namespace("u-admin", raw_ns)
        assert clean == raw_ns
        assert len(scoped) <= 64

    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)

    with TestClient(app) as admin, TestClient(app) as viewer:
        _login(admin, "admin@admin.com", "123456")
        rt = app.state.runtime

        # WHTEST-584: Draft with empty apiAllowlist referencing plugin.store.put & host.notify emits warnings
        warn_draft = asyncio.run(
            rt.plugin_studio.write_draft_files_async(
                draft_id=None,
                files={
                    "wharttest.plugin.yaml": (
                        "manifestVersion: 1\nid: custom.scope-bridge\nname: Scope Bridge\nversion: 0.1.0\n"
                        "kind: module\ntier: T2\ndistribution: source\ndata:\n  class: none\n"
                        "client:\n  runtime: iframe\n  entry: ui/index.html\n  scope: platform\n"
                        "  slots:\n    - slot: page.route\n      id: custom.scope-bridge.page\n"
                        "      label: Scope Bridge\n      contract: page.route@1\n      path: /scope-bridge\n"
                    ),
                    "ui/index.html": (
                        "<!doctype html><html><head>"
                        "<script src=\"app.js\" defer></script>"
                        "</head><body></body></html>"
                    ),
                    "ui/app.js": (
                        "rpc('plugin.store.put', {}); rpc('host.notify', {}); "
                        "rpc('host.download', {});"
                    ),
                },
                delete_files=None,
                tenant_id="t-1",
                owner_user_id="u-admin",
            )
        )
        val_warn = admin.post(f"/api/v1/plugin-studio/drafts/{warn_draft['draftId']}/validate").json()
        assert val_warn["valid"] is True
        assert any("client.apiAllowlist" in w for w in val_warn["warnings"])
        assert any("data:store" in w for w in val_warn["warnings"])
        # `host.download` is exact-match only: a draft that calls it without declaring it gets the same hint.
        assert any("host.download" in w for w in val_warn["warnings"])

        # Update manifest to use scope syntax (`store:read`, `store:write`, `host:write`) and install
        asyncio.run(
            rt.plugin_studio.write_draft_files_async(
                draft_id=warn_draft["draftId"],
                files={
                    "wharttest.plugin.yaml": (
                        "manifestVersion: 1\nid: custom.scope-bridge\nname: Scope Bridge\nversion: 0.1.0\n"
                        "kind: module\ntier: T2\ndistribution: source\n"
                        "capabilities:\n  - data:store:custom\n"
                        "data:\n  class: none\n"
                        "client:\n  runtime: iframe\n  entry: ui/index.html\n  scope: platform\n"
                        "  apiAllowlist:\n    - store:read\n    - store:write\n    - host:write\n"
                        "  slots:\n    - slot: page.route\n      id: custom.scope-bridge.page\n"
                        "      label: Scope Bridge\n      contract: page.route@1\n      path: /scope-bridge\n"
                    ),
                    "ui/index.html": "<html><body>ok</body></html>",
                },
                delete_files=None,
                tenant_id="t-1",
                owner_user_id="u-admin",
            )
        )
        inst = admin.post(
            f"/api/v1/plugin-studio/drafts/{warn_draft['draftId']}/install", json={"enable": True}
        )
        assert inst.status_code == 200, inst.text

        # Pre-seed legacy un-prefixed namespace ("prefs") simulating pre-upgrade / T1 shared KV data
        rt.core.data_store.put("t-1", "custom.scope-bridge", "prefs", "theme", {"mode": "legacy-dark"})

        comp = admin.get("/api/ui/composition").json()
        page_slot = next(
            s for s in comp["slots"]["page.route"] if s["id"] == "custom.scope-bridge.page"
        )
        bridge_tok = page_slot["data"]["client"]["bridgeToken"]
        headers = {"X-Wharttest-T2-Bridge": bridge_tok}

        # WHTEST-582: Legacy un-prefixed namespace is readable via GET item & keys
        legacy_get = admin.get(
            "/api/v1/plugins/custom.scope-bridge/bridge/store/item",
            params={"namespace": "prefs", "key": "theme"},
            headers=headers,
        )
        assert legacy_get.status_code == 200, legacy_get.text
        assert legacy_get.json()["found"] is True
        assert legacy_get.json()["value"] == {"mode": "legacy-dark"}

        legacy_keys = admin.get(
            "/api/v1/plugins/custom.scope-bridge/bridge/store/keys",
            params={"namespace": "prefs"},
            headers=headers,
        )
        assert legacy_keys.status_code == 200
        assert "theme" in legacy_keys.json()["keys"]

        # WHTEST-580 + WHTEST-583: 56-char and 64-char namespaces succeed with `store:write` / `store:read`
        for ns_len in (55, 56, 64):
            ns = "n" * ns_len
            put_r = admin.put(
                "/api/v1/plugins/custom.scope-bridge/bridge/store/item",
                json={"namespace": ns, "key": "k1", "value": {"len": ns_len}},
                headers=headers,
            )
            assert put_r.status_code == 200, put_r.text
            get_r = admin.get(
                "/api/v1/plugins/custom.scope-bridge/bridge/store/item",
                params={"namespace": ns, "key": "k1"},
                headers=headers,
            )
            assert get_r.status_code == 200
            assert get_r.json()["value"] == {"len": ns_len}

        # 65-char namespace still fails cleanly with 400
        too_long = admin.put(
            "/api/v1/plugins/custom.scope-bridge/bridge/store/item",
            json={"namespace": "n" * 65, "key": "k1", "value": {"bad": True}},
            headers=headers,
        )
        assert too_long.status_code == 400
        assert too_long.json()["code"] == "plugin_kv_invalid_namespace"

        # Cross-user spoofing via `u:<other>:` namespace cannot read another user's private write
        admin.put(
            "/api/v1/plugins/custom.scope-bridge/bridge/store/item",
            json={"namespace": "private", "key": "secret_pref", "value": {"owner": "admin"}},
            headers=headers,
        )
        role_id = admin.post(
            "/api/v1/roles",
            json={
                "name": "Viewer",
                "code": "viewer_bridge_test",
                "dataScope": "本项目",
                "permissions": ["project.view"],
                "assignable": True,
            },
        ).json()["id"]
        admin.post(
            "/api/v1/users/invite",
            json={
                "email": "viewer_bridge@example.com",
                "displayName": "Viewer Bridge",
                "role": role_id,
                "initialPassword": "UserPass@12345",
            },
        )
        _login(viewer, "viewer_bridge@example.com", "UserPass@12345")
        v_comp = viewer.get("/api/ui/composition").json()
        v_tok = next(
            s for s in v_comp["slots"]["page.route"] if s["id"] == "custom.scope-bridge.page"
        )["data"]["client"]["bridgeToken"]
        spoof = viewer.get(
            "/api/v1/plugins/custom.scope-bridge/bridge/store/item",
            params={"namespace": "u:u-admin:private", "key": "secret_pref"},
            headers={"X-Wharttest-T2-Bridge": v_tok},
        )
        assert spoof.status_code == 200
        assert spoof.json()["found"] is False


def test_whtest_509_510_544_545_574_studio_monotonic_versions_purge_disabled_and_light_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers WHTEST-509 (monotonic install versions 0.1.0 -> 0.1.1 -> 0.1.2 -> 0.1.3),
    WHTEST-510 (delete draft purges `draft:<id>` KV), WHTEST-544 (disabled plugin reports
    `installedEnabled=False` & `draftInstalled=False`), WHTEST-545 (`?includeContents=false`),
    and WHTEST-574 (no bare `# noqa: BLE001` without reason in `plugin_packages`)."""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)

    with TestClient(app) as admin:
        _login(admin, "admin@admin.com", "123456")
        rt = app.state.runtime

        draft = asyncio.run(
            rt.plugin_studio.write_draft_files_async(
                draft_id=None,
                files={
                    "wharttest.plugin.yaml": (
                        "manifestVersion: 1\nid: custom.monotonic-card\nname: Monotonic Card\nversion: 0.1.0\n"
                        "kind: module\ntier: T2\ndistribution: source\n"
                        "capabilities:\n  - data:store:custom\n"
                        "data:\n  class: none\n"
                        "client:\n  runtime: iframe\n  entry: ui/index.html\n  scope: platform\n"
                        "  apiAllowlist:\n    - plugin.store.put\n"
                        "  slots:\n    - slot: page.route\n      id: custom.monotonic-card.page\n"
                        "      label: Monotonic Card\n      contract: page.route@1\n      path: /monotonic-card\n"
                    ),
                    "ui/index.html": "<html><body>card</body></html>",
                },
                delete_files=None,
                tenant_id="t-1",
                owner_user_id="u-admin",
            )
        )
        draft_id = draft["draftId"]

        # WHTEST-545: `?includeContents=false` skips reading file contents while returning full draftPreview
        val = admin.post(f"/api/v1/plugin-studio/drafts/{draft_id}/validate").json()
        assert val["valid"] is True
        light = admin.get(
            f"/api/v1/plugin-studio/drafts/{draft_id}", params={"includeContents": "false"}
        ).json()
        assert "contents" not in light
        assert light["draftPreview"]["previewUrl"]
        full = admin.get(f"/api/v1/plugin-studio/drafts/{draft_id}").json()
        assert "ui/index.html" in full["contents"]

        # WHTEST-509: 4 consecutive installs monotonically allocate 0.1.0 -> 0.1.1 -> 0.1.2 -> 0.1.3
        seen_versions = []
        for _ in range(4):
            inst = admin.post(
                f"/api/v1/plugin-studio/drafts/{draft_id}/install", json={"enable": True}
            )
            assert inst.status_code == 200, inst.text
            seen_versions.append(inst.json()["version"])
        assert seen_versions == ["0.1.0", "0.1.1", "0.1.2", "0.1.3"]

        # WHTEST-544: Disabling the plugin flips `installedEnabled=False` and `draftInstalled=False`
        after_install = admin.get(
            f"/api/v1/plugin-studio/drafts/{draft_id}", params={"includeContents": "false"}
        ).json()["draftPreview"]
        assert after_install["installedEnabled"] is True
        assert after_install["draftInstalled"] is True

        dis = admin.post(
            "/api/v1/plugins/batch",
            json={"action": "disable", "pluginIds": ["custom.monotonic-card"]},
        )
        assert dis.status_code == 200, dis.text

        after_disable = admin.get(
            f"/api/v1/plugin-studio/drafts/{draft_id}", params={"includeContents": "false"}
        ).json()["draftPreview"]
        assert after_disable["alreadyInstalled"] is True
        assert after_disable["installedEnabled"] is False
        assert after_disable["draftInstalled"] is False

        # WHTEST-510: Draft KV data under `draft:<id>` is purged when the draft is deleted
        bridge_tok = full["draftPreview"]["bridgeToken"]
        put_draft_kv = admin.put(
            f"/api/v1/plugin-studio/drafts/{draft_id}/bridge/store/item",
            json={"namespace": "default", "key": "temp", "value": {"x": 1}},
            headers={"X-Wharttest-T2-Bridge": bridge_tok},
        )
        assert put_draft_kv.status_code == 200
        assert rt.core.data_store.stats("t-1", f"draft:{draft_id}")["keyCount"] == 1

        del_resp = admin.delete(f"/api/v1/plugin-studio/drafts/{draft_id}")
        assert del_resp.status_code == 200
        assert rt.core.data_store.stats("t-1", f"draft:{draft_id}")["keyCount"] == 0

    # WHTEST-574: Verify every BLE001 suppression in `plugin_packages/` includes a `- <reason>` explanation
    pkg_dir = Path(wharttest_server.__file__).resolve().parent / "plugin_packages"
    bare_ble = []
    for py_path in sorted(pkg_dir.glob("*.py")):
        for lineno, line in enumerate(py_path.read_text(encoding="utf-8").splitlines(), start=1):
            if "noqa: BLE001" in line and "-" not in line.split("noqa: BLE001", 1)[1]:
                bare_ble.append(f"{py_path.name}:{lineno}: {line.strip()}")
    assert bare_ble == []
