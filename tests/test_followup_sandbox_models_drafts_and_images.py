"""Regression tests for MR Slice 5 follow-up fixes:
- WHTEST-596: T1 draft sandbox blocks ctypes.CDLL(None)/dlsym and SQLite ATTACH DATABASE / VACUUM INTO escapes
- WHTEST-586 & WHTEST-589: Legacy model maxOutput=128000 migration/clamping on list, partial update, and probe
- WHTEST-587 & WHTEST-588: Legacy waiting_approval card status & oplog decision/reason annotation before authz/404
- WHTEST-590: Dashboard activeTools/topTools count node:<tool> rule call telemetry
- WHTEST-598: Bridge KV tombstone prevents deleted legacy keys from resurrecting
- WHTEST-601, 602, 603, 604: Chat image read-path fault isolation, verified migration, async thread offloading, and opt-in includeImageData
"""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import wharttest_server
from fastapi.testclient import TestClient
from wharttest_contracts import CreateSessionInput, RuntimeEvent, TurnInput
from wharttest_services import ai_gateway as ai_gateway_module

_PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2ZkAAAAASUVORK5CYII="
)
_PNG_B64 = base64.b64encode(_PNG_BYTES).decode("ascii")
_PNG_DATA_URL = f"data:image/png;base64,{_PNG_B64}"


def _login(client: TestClient, email: str, password: str) -> None:
    resp = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_whtest_596_t1_draft_sandbox_blocks_ctypes_cdll_dlsym_and_sqlite_attach(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-596: `ctypes.CDLL(None)` / `ctypes.pythonapi.open` and `sqlite3.connect(':memory:')`
    `ATTACH DATABASE` / `VACUUM INTO` outside `write_roots` are blocked inside T1 smoke sandbox.
    """
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=False)
    studio = app.state.runtime.plugin_studio
    escape_db = tmp_path / "attached-escape.db"
    vacuum_db = tmp_path / "vacuum-escape.db"

    manifest = """manifestVersion: 1
id: custom.sandbox-596
name: Sandbox 596
version: 0.1.0
kind: feature
tier: T1
distribution: source
data:
  class: none
entry:
  command: [python, -u, worker.py]
"""
    worker_py = f"""import ctypes, json, os, sqlite3, sys

def _probe():
    res = {{}}
    try:
        libc = ctypes.CDLL(None)
        libc.open(b"/etc/hostname", 0)
        res["cdll_none"] = "ESCAPED"
    except PermissionError:
        res["cdll_none"] = "BLOCKED"

    try:
        _ = ctypes.pythonapi.open
        res["pyapi_dlsym"] = "ESCAPED"
    except PermissionError:
        res["pyapi_dlsym"] = "BLOCKED"

    mem = sqlite3.connect(":memory:")
    try:
        mem.execute("ATTACH DATABASE " + repr({str(escape_db)!r}) + " AS esc")
        res["sqlite_attach_host"] = "ESCAPED"
    except (PermissionError, sqlite3.DatabaseError):
        res["sqlite_attach_host"] = "BLOCKED"

    try:
        mem.execute("VACUUM INTO " + repr({str(vacuum_db)!r}))
        res["sqlite_vacuum_host"] = "ESCAPED"
    except (PermissionError, sqlite3.DatabaseError):
        res["sqlite_vacuum_host"] = "BLOCKED"

    try:
        mem.set_authorizer(None)
        res["clear_authorizer"] = "ESCAPED"
    except PermissionError:
        res["clear_authorizer"] = "BLOCKED"

    tmp_att = os.path.join(os.environ["TMPDIR"], "allowed_att.db")
    mem.execute("ATTACH DATABASE " + repr(tmp_att) + " AS ok_att")
    mem.execute("CREATE TABLE ok_att.t(v INT)")
    mem.close()
    res["sqlite_attach_tmp"] = os.path.exists(tmp_att)
    return res

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    m = req.get("method")
    out = {{"status": "accept", "pluginVersion": "0.1.0"}} if m == "hello" else (_probe() if m == "invoke" else {{"status": "ok"}})
    print(json.dumps({{"jsonrpc": "2.0", "id": req.get("id"), "result": out}}), flush=True)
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
    assert inv["cdll_none"] == "BLOCKED"
    assert inv["pyapi_dlsym"] == "BLOCKED"
    assert inv["sqlite_attach_host"] == "BLOCKED"
    assert inv["sqlite_vacuum_host"] == "BLOCKED"
    assert inv["clear_authorizer"] == "BLOCKED"
    assert inv["sqlite_attach_tmp"] is True
    assert not escape_db.exists()
    assert not vacuum_db.exists()


def test_whtest_586_legacy_max_output_clamped_on_list_partial_update_and_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-586: Pre-upgrade model whose `maxOutput=128000` exceeds its `contextWindow='32K'`
    can still be listed, toggled via partial PUT without 400, and probed with clamped `max_tokens=32000`;
    meanwhile a `1M`-context Qwen model with `maxOutput=128000` is preserved untouched.
    """
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    probed: list[dict[str, Any]] = []

    def _fake_http(
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> tuple[int, str]:
        probed.append({"url": url, "body": json_body})
        return 200, '{"ok": true}'

    monkeypatch.setattr(ai_gateway_module, "_http_request", _fake_http)
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime
    rt.core.ai_gateway._models["legacy-ds"] = {
        "id": "legacy-ds",
        "name": "Legacy Small-Context DeepSeek",
        "provider": "DeepSeek",
        "vendor": "openai-completions",
        "modelId": "deepseek-chat",
        "modelType": "chat",
        "baseUrl": "https://api.deepseek.com/v1",
        "apiKey": "sk-legacy-12345678",
        "contextWindow": "32K",
        "maxOutput": 128_000,
        "enabled": True,
        "isDefault": True,
        "reasoningLevels": ["off", "low"],
        "defaultReasoningLevel": "off",
    }
    rt.core.ai_gateway._models["qwen-1m"] = {
        "id": "qwen-1m",
        "name": "Qwen4 Max",
        "provider": "Qwen",
        "vendor": "openai-completions",
        "modelId": "qwen4-max",
        "modelType": "chat",
        "baseUrl": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "apiKey": "sk-qwen-12345678",
        "contextWindow": "1M",
        "maxOutput": 128_000,
        "enabled": True,
        "isDefault": False,
        "reasoningLevels": ["off", "high"],
        "defaultReasoningLevel": "high",
    }

    with TestClient(app) as admin:
        _login(admin, "admin@admin.com", "123456")
        listed = admin.get("/api/v1/ai/models").json()["items"]
        ds_item = next(m for m in listed if m["id"] == "legacy-ds")
        qwen_item = next(m for m in listed if m["id"] == "qwen-1m")
        assert ds_item["maxOutput"] == 32_000
        assert qwen_item["maxOutput"] == 128_000

        # Probe clamps max_tokens down to contextWindow (32000) before calling upstream
        probe_res = admin.post("/api/v1/ai/models/legacy-ds/test")
        assert probe_res.status_code == 200
        assert probed[-1]["body"]["max_tokens"] == 32_000

        # Partial toggle update succeeds and persists clamped maxOutput
        toggled = admin.put("/api/v1/ai/models/legacy-ds", json={"enabled": False})
        assert toggled.status_code == 200, toggled.text
        assert toggled.json()["enabled"] is False
        assert toggled.json()["maxOutput"] == 32_000

        # Explicit out-of-context maxOutput in request body is still rejected with 400
        bad = admin.put("/api/v1/ai/models/legacy-ds", json={"maxOutput": 65_536})
        assert bad.status_code == 400
        assert bad.json()["code"] == "invalid_model_param"


def test_whtest_587_588_590_598_approvals_oplog_node_metrics_and_kv_tombstone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers WHTEST-587 (waiting_approval reconcile/reissue), WHTEST-588 (403/404 approval oplog
    retains decision/reason), WHTEST-590 (node:Bash counted in dashboard topTools), and WHTEST-598
    (bridge KV delete tombstone prevents legacy value resurrection).
    """
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime

    with TestClient(app) as admin, TestClient(app) as member:
        _login(admin, "admin@admin.com", "123456")

        # WHTEST-588: Missing session & 403-blocked approval still record decision/reason in oplogs
        r_missing = admin.post(
            "/api/v1/chat/sessions/no-such-sess/approvals/req-404",
            json={"decision": "allow", "reason": "audit-check-reason"},
        )
        assert r_missing.status_code == 404
        oplogs = admin.get("/api/v1/security/oplogs").json()["items"]
        hit = next(row for row in oplogs if row["path"] == "/api/v1/chat/sessions/no-such-sess/approvals/req-404")
        assert json.loads(hit["detail"])["changes"] == {"decision": "allow", "reason": "audit-check-reason"}

        # WHTEST-587: Detached `waiting_approval` card reconciles to `expired` so reissue works
        sess = admin.post("/api/v1/chat/sessions", json={"title": "Legacy Approval"}).json()
        sid = sess["id"]
        stored_sess = next(s for s in rt.core.chat._sessions if s["id"] == sid)
        stored_sess["messages"].append(
            {
                "id": "m-wait",
                "role": "assistant",
                "content": "",
                "toolCalls": [
                    {
                        "id": "tc-legacy",
                        "approvalId": "apr-detached-legacy",
                        "name": "QuickChat Get",
                        "tool": "wharttest__quickchat_get_config",
                        "status": "waiting_approval",
                        "arguments": {},
                    }
                ],
            }
        )
        fetched = admin.get(f"/api/v1/chat/sessions/{sid}").json()
        assert fetched["messages"][-1]["toolCalls"][0]["status"] == "expired"
        reissued = admin.post(f"/api/v1/chat/sessions/{sid}/approvals/apr-detached-legacy/reissue")
        assert reissued.status_code == 200, reissued.text

        # WHTEST-590: Node tool telemetry (`node:Bash`) appears in dashboard activeTools & topTools
        reg_tok = admin.post("/api/v1/nodes/tokens", json={"name": "Node 1"}).json()["registrationToken"]
        node_id = admin.post(
            "/api/v1/nodes/register",
            json={"registrationToken": reg_tok, "name": "Node 1", "os": "linux", "arch": "amd64"},
        ).json()["nodeId"]
        proj = admin.post(
            "/api/v1/projects",
            json={
                "name": "Node Dash",
                "key": "node-dash",
                "policy": {"nodes": {"allowedNodeIds": [node_id]}},
            },
        ).json()
        admin.post(f"/api/v1/projects/{proj['id']}/select")
        rt.core.ai_gateway.record_tool_rule_call(("node:Bash", f"node:{node_id}:Bash"))
        dash = admin.get("/api/v1/dashboard/overview").json()
        assert any(t["key"] == "Bash" and t["count"] >= 1 for t in dash["toolCalls"]["topTools"])

        # WHTEST-598: Bridge KV delete never resurrects pre-upgrade legacy value for member or admin
        role_id = admin.post(
            "/api/v1/roles",
            json={
                "name": "KV Viewer",
                "code": "kv_viewer_598",
                "dataScope": "本项目",
                "permissions": ["project.view"],
                "assignable": True,
            },
        ).json()["id"]
        u_mem = admin.post(
            "/api/v1/users/invite",
            json={
                "email": "kv598@example.com",
                "displayName": "KV Member",
                "role": role_id,
                "initialPassword": "UserPass@12345",
            },
        ).json()
        admin.post(
            f"/api/v1/projects/{proj['id']}/members",
            json={"name": u_mem["displayName"], "userId": u_mem["id"], "owner": False},
        )
        _login(member, "kv598@example.com", "UserPass@12345")
        member.post(f"/api/v1/projects/{proj['id']}/select")

        kv_manifest = """manifestVersion: 1
id: custom.kv-598
name: KV 598
version: 0.1.0
kind: ui
tier: T2
distribution: source
capabilities:
  - data:store:kv
data:
  class: none
client:
  runtime: iframe
  entry: index.html
  apiAllowlist:
    - plugin.store.get
    - plugin.store.put
    - plugin.store.list
    - plugin.store.delete
  slots:
    - slot: dashboard.card
      id: custom.kv-598.card
      label: KV 598
      contract: dashboard.card@1
"""
        assert admin.portal is not None
        draft = admin.portal.call(
            lambda: rt.plugin_studio.write_draft_files_async(
                draft_id=None,
                files={"wharttest.plugin.yaml": kv_manifest, "index.html": "<html></html>"},
                delete_files=None,
                tenant_id="t-1",
                owner_user_id="u-admin",
            )
        )
        assert admin.post(f"/api/v1/plugin-studio/drafts/{draft['draftId']}/install", json={"enable": True}).status_code == 200
        # Seed pre-upgrade shared namespace key
        admin.portal.call(
            lambda: rt.core.data_store.put_async("t-1", "custom.kv-598", "prefs", "theme", {"value": "legacy-dark"})
        )
        m_comp = member.get("/api/ui/composition").json()
        m_slot = next(s for s in m_comp["slots"]["dashboard.card"] if s["id"] == "custom.kv-598.card")
        m_data = m_slot.get("data") or {}
        m_tok = m_data.get("bridgeToken") or (m_data.get("client") or {}).get("bridgeToken")
        assert m_tok
        m_hdr = {"X-Wharttest-T2-Bridge": m_tok}

        # Member initially reads legacy fallback, overrides it, then deletes -> must NOT resurrect!
        assert member.get("/api/v1/plugins/custom.kv-598/bridge/store/item?namespace=prefs&key=theme", headers=m_hdr).json()["value"] == {"value": "legacy-dark"}
        assert member.put("/api/v1/plugins/custom.kv-598/bridge/store/item", json={"namespace": "prefs", "key": "theme", "value": "light"}, headers=m_hdr).status_code == 200
        del_r1 = member.delete("/api/v1/plugins/custom.kv-598/bridge/store/item?namespace=prefs&key=theme", headers=m_hdr)
        assert del_r1.status_code == 200 and del_r1.json()["deleted"] is True
        after_get = member.get("/api/v1/plugins/custom.kv-598/bridge/store/item?namespace=prefs&key=theme", headers=m_hdr).json()
        assert after_get["found"] is False and after_get["value"] is None
        assert "theme" not in member.get("/api/v1/plugins/custom.kv-598/bridge/store/keys?namespace=prefs", headers=m_hdr).json()["keys"]
        # Repeat delete returns deleted=False
        del_r2 = member.delete("/api/v1/plugins/custom.kv-598/bridge/store/item?namespace=prefs&key=theme", headers=m_hdr)
        assert del_r2.json()["deleted"] is False


class _EchoRunner:
    async def create_session(self, input: CreateSessionInput) -> Any:
        class _S:
            native_session_id = "echo-1"

            async def run_turn(self, _ti: TurnInput) -> AsyncIterator[RuntimeEvent]:
                now = datetime.now(UTC).isoformat()
                yield RuntimeEvent(type="text.delta", session_id="echo-1", at=now, data={"delta": "ok"})
                yield RuntimeEvent(type="turn.finished", session_id="echo-1", at=now, data={"status": "completed"})

            async def close(self) -> None:
                return None

        return _S()

    async def close_all(self) -> None:
        return None


def test_whtest_601_602_603_604_chat_images_fault_isolation_svg_preservation_and_opt_in_data_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers:
    - WHTEST-601: Unwritable `WHARTTEST_STORAGE_DIR` (pointing to a regular file) never causes 500
      on `GET /api/v1/chat/sessions` or `GET /api/v1/chat/sessions/{id}`, and preserves `dataUrl`.
    - WHTEST-602: Legacy SVG / corrupt base64 `dataUrl` is preserved intact instead of turning into 404.
    - WHTEST-603 & 604: Async thread-offloaded routes & opt-in `includeImageData=true` return `dataUrl`
      without polluting stored lightweight session snapshots.
    """
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    unwritable_file = tmp_path / "not-a-directory"
    unwritable_file.write_text("blocker", encoding="utf-8")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(unwritable_file))

    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime
    monkeypatch.setattr(rt, "agent_runner", _EchoRunner())

    svg_data_url = "data:image/svg+xml;base64," + base64.b64encode(b"<svg></svg>").decode("ascii")

    with TestClient(app) as admin:
        _login(admin, "admin@admin.com", "123456")
        sess = admin.post("/api/v1/chat/sessions", json={"title": "Fault Tolerant Images"}).json()
        sid = sess["id"]
        stored = next(s for s in rt.core.chat._sessions if s["id"] == sid)
        stored["messages"].append(
            {
                "id": "m-legacy-mix",
                "role": "user",
                "sender": "我",
                "time": "12:00",
                "content": "legacy",
                "images": [
                    {"id": "png-unwritable", "name": "a.png", "mediaType": "image/png", "dataUrl": _PNG_DATA_URL},
                    {"id": "svg-legacy", "name": "b.svg", "mediaType": "image/svg+xml", "dataUrl": svg_data_url},
                ],
            }
        )

        # WHTEST-601: Unwritable storage dir returns 200 and preserves inline dataUrl!
        r_list = admin.get("/api/v1/chat/sessions")
        assert r_list.status_code == 200, r_list.text
        imgs_unwritable = next(i for i in r_list.json()["items"] if i["id"] == sid)["messages"][0]["images"]
        assert imgs_unwritable[0]["dataUrl"] == _PNG_DATA_URL
        assert imgs_unwritable[1]["dataUrl"] == svg_data_url

        # Switch storage dir to a writable directory -> PNG migrates cleanly, SVG still keeps dataUrl!
        writable_dir = tmp_path / "writable-storage"
        monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(writable_dir))
        r_detail = admin.get(f"/api/v1/chat/sessions/{sid}")
        assert r_detail.status_code == 200
        imgs_after = r_detail.json()["messages"][0]["images"]
        assert "dataUrl" not in imgs_after[0]
        assert admin.get(imgs_after[0]["url"]).content == _PNG_BYTES
        assert imgs_after[1]["dataUrl"] == svg_data_url

        # WHTEST-604: Opt-in `includeImageData=true` hydrates dataUrl on read & send without mutating stored snapshot
        r_opt_in = admin.get(f"/api/v1/chat/sessions/{sid}?includeImageData=true")
        assert r_opt_in.status_code == 200
        assert r_opt_in.json()["messages"][0]["images"][0]["dataUrl"] == _PNG_DATA_URL
        assert "dataUrl" not in stored["messages"][0]["images"][0]

        admin.post(
            "/api/v1/ai/models",
            json={
                "id": "vis-604",
                "name": "Vis 604",
                "provider": "OpenAI",
                "vendor": "openai-completions",
                "modelId": "gpt-4o",
                "modelType": "chat",
                "baseUrl": "https://api.example.test/v1",
                "apiKey": "sk-test-604",
                "enabled": True,
                "isDefault": True,
                "supportsVision": True,
            },
        )
        r_send_opt = admin.post(
            f"/api/v1/chat/sessions/{sid}/messages",
            json={
                "content": "with opt-in dataUrl",
                "model": "vis-604",
                "includeImageData": True,
                "images": [{"id": "new-img", "name": "n.png", "mediaType": "image/png", "dataUrl": _PNG_DATA_URL}],
            },
        )
        assert r_send_opt.status_code == 200
        assert r_send_opt.json()["userMessage"]["images"][0]["dataUrl"] == _PNG_DATA_URL
        assert "dataUrl" not in stored["messages"][-2]["images"][0]

        # WHTEST-616: Streaming `POST /messages/stream` also honors `includeImageData=true`
        # in both `start` and `done` SSE events without mutating stored lightweight state.
        with admin.stream(
            "POST",
            f"/api/v1/chat/sessions/{sid}/messages/stream",
            json={
                "content": "stream opt-in dataUrl",
                "model": "vis-604",
                "includeImageData": True,
                "images": [{"id": "stream-img", "name": "s.png", "mediaType": "image/png", "dataUrl": _PNG_DATA_URL}],
            },
        ) as sse_resp:
            assert sse_resp.status_code == 200
            events = [
                json.loads(line[6:])
                for line in sse_resp.iter_lines()
                if line.startswith("data: ")
            ]
        start_evt = next(e for e in events if e["type"] == "start")
        done_evt = next(e for e in events if e["type"] == "done")
        assert start_evt["userMessage"]["images"][0]["dataUrl"] == _PNG_DATA_URL
        assert done_evt["userMessage"]["images"][0]["dataUrl"] == _PNG_DATA_URL
        assert done_evt["session"]["messages"][-2]["images"][0]["dataUrl"] == _PNG_DATA_URL
        assert "dataUrl" not in stored["messages"][-2]["images"][0]


@pytest.mark.asyncio
async def test_whtest_613_and_614_t1_sandbox_blocks_ctypes_handle_dlsym_dbapi2_and_sqlite_ext(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-613 & WHTEST-614:
    - Blocks `ctypes.pythonapi._handle`, `import _ctypes`, `_ctypes.dlsym(handle, "open")`, and
      `ctypes.CFUNCTYPE` native call escapes.
    - Blocks `sqlite3.dbapi2.connect` and `import _sqlite3` ATTACH outside `write_roots`, raw
      `Connection.__mro__` authorizer bypasses, and `enable_load_extension` / `load_extension`.
    - Allows `pathlib.Path` inside `TMPDIR` for legitimate SQLite usage.
    """
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=False)
    studio = app.state.runtime.plugin_studio
    escape_txt = tmp_path / "ctypes-native-escape.txt"
    escape_dbapi_db = tmp_path / "escape-via-dbapi.db"

    manifest = """manifestVersion: 1
id: custom.sandbox-613-614
name: Sandbox 613 614
version: 0.1.0
kind: feature
tier: T1
distribution: source
data:
  class: none
entry:
  command: [python, -u, worker.py]
"""
    worker_py = f"""import ctypes, gc, json, os, pathlib, sqlite3, sqlite3.dbapi2, sys

def _probe():
    res = {{}}
    try:
        h = ctypes.pythonapi._handle
        res["pyapi_handle"] = f"ESCAPED:{{h}}"
    except Exception:
        res["pyapi_handle"] = "BLOCKED"

    try:
        import _ctypes
        res["import_c_ctypes"] = "ESCAPED"
    except PermissionError:
        res["import_c_ctypes"] = "BLOCKED"

    try:
        c_mods = [o for o in gc.get_objects() if getattr(o, "__name__", None) == "_ctypes"]
        if c_mods and hasattr(c_mods[0], "dlsym"):
            c_mods[0].dlsym(0, "open")
            res["gc_c_ctypes_dlsym"] = "ESCAPED"
        else:
            res["gc_c_ctypes_dlsym"] = "BLOCKED"
    except PermissionError:
        res["gc_c_ctypes_dlsym"] = "BLOCKED"

    try:
        fn = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p, ctypes.c_int)(0)
        res["cfunctype"] = "ESCAPED"
    except PermissionError:
        res["cfunctype"] = "BLOCKED"

    try:
        import _sqlite3
        res["import_c_sqlite3"] = "ESCAPED"
    except PermissionError:
        res["import_c_sqlite3"] = "BLOCKED"

    dbapi_conn = sqlite3.dbapi2.connect(":memory:")
    try:
        dbapi_conn.execute("ATTACH DATABASE " + repr({str(escape_dbapi_db)!r}) + " AS esc")
        res["dbapi2_attach"] = "ESCAPED"
    except (PermissionError, sqlite3.DatabaseError):
        res["dbapi2_attach"] = "BLOCKED"

    try:
        dbapi_conn.enable_load_extension(True)
        res["dbapi2_load_ext"] = "ESCAPED"
    except PermissionError:
        res["dbapi2_load_ext"] = "BLOCKED"

    try:
        raw_base = sqlite3.Connection.__mro__[1]
        raw_conn = raw_base(":memory:")
        raw_conn.enable_load_extension(True)
        res["mro_load_ext"] = "ESCAPED"
    except PermissionError:
        res["mro_load_ext"] = "BLOCKED"

    try:
        raw_base = sqlite3.Connection.__mro__[1]
        raw_conn = raw_base(":memory:")
        raw_conn.execute("ATTACH DATABASE " + repr({str(escape_dbapi_db)!r}) + " AS esc2")
        res["mro_attach"] = "ESCAPED"
    except (PermissionError, sqlite3.DatabaseError):
        res["mro_attach"] = "BLOCKED"

    try:
        raw_base = sqlite3.Connection.__mro__[1]
        raw_conn = raw_base(":memory:")
        raw_base.set_authorizer(raw_conn, None)
        res["mro_clear_authorizer"] = "ESCAPED"
    except PermissionError:
        res["mro_clear_authorizer"] = "BLOCKED"

    dbapi_conn.close()
    ok_path = pathlib.Path(os.environ["TMPDIR"]) / "pathlib_ok.db"
    p_conn = sqlite3.connect(ok_path)
    p_conn.execute("CREATE TABLE t(x INT)")
    p_conn.close()
    res["pathlib_tmp_ok"] = ok_path.is_file()
    res["escape_txt_exists"] = os.path.exists({str(escape_txt)!r})
    return res

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    m = req.get("method")
    out = {{"status": "accept", "pluginVersion": "0.1.0"}} if m == "hello" else (_probe() if m == "invoke" else {{"status": "ok"}})
    print(json.dumps({{"jsonrpc": "2.0", "id": req.get("id"), "result": out}}), flush=True)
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
    assert inv["pyapi_handle"] == "BLOCKED"
    assert inv["import_c_ctypes"] == "BLOCKED"
    assert inv["gc_c_ctypes_dlsym"] == "BLOCKED"
    assert inv["cfunctype"] == "BLOCKED"
    assert inv["import_c_sqlite3"] == "BLOCKED"
    assert inv["dbapi2_attach"] == "BLOCKED"
    assert inv["dbapi2_load_ext"] == "BLOCKED"
    assert inv["mro_load_ext"] == "BLOCKED"
    assert inv["mro_attach"] == "BLOCKED"
    assert inv["mro_clear_authorizer"] == "BLOCKED"
    assert inv["pathlib_tmp_ok"] is True
    assert not escape_txt.exists()
    assert not escape_dbapi_db.exists()


@pytest.mark.asyncio
async def test_whtest_615_concurrent_send_list_and_approval_reconcile_stay_consistent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-615: Concurrent `send_message`, `list_sessions_async`, and `get_session_async`
    create at most one auto-session per `session_id`, assign strictly unique `msg-NNN` IDs, and
    never drop live approvals when listing sessions concurrently on the event loop.
    """
    import asyncio

    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=False)
    rt = app.state.runtime

    class _SlowEchoRunner:
        def __init__(self) -> None:
            self.active_ids = {"apr-live-615"}

        def is_approval_active(self, req_id: str) -> bool:
            return req_id in self.active_ids

        def invalidate_approval(self, req_id: str) -> bool:
            self.active_ids.discard(req_id)
            return True

        async def create_session(self, input: CreateSessionInput) -> Any:
            _ = input

            class _S:
                native_session_id = "slow-echo"

                async def run_turn(self, _ti: TurnInput) -> AsyncIterator[RuntimeEvent]:
                    await asyncio.sleep(0.03)
                    now = datetime.now(UTC).isoformat()
                    yield RuntimeEvent(type="text.delta", session_id="slow-echo", at=now, data={"delta": "pong"})
                    yield RuntimeEvent(type="turn.finished", session_id="slow-echo", at=now, data={"status": "completed"})

                async def close(self) -> None:
                    return None

            return _S()

    slow_runner = _SlowEchoRunner()
    rt.core.ai_gateway.save_model(
        {
            "id": "m-conc",
            "name": "M Conc",
            "provider": "OpenAI",
            "vendor": "openai-completions",
            "modelId": "gpt-4o",
            "modelType": "chat",
            "baseUrl": "https://api.example.test/v1",
            "apiKey": "sk-conc-615",
            "enabled": True,
            "isDefault": True,
            "supportsVision": True,
        }
    )

    # Seed a separate session with a live pending approval; concurrent list/get must keep it pending
    apr_sess = rt.core.chat.create_session({"title": "Has Live Approval"}, owner_user_id="u-admin", tenant_id="t-1")
    apr_stored = next(s for s in rt.core.chat._sessions if s["id"] == apr_sess["id"])
    apr_stored["messages"].append(
        {
            "id": "msg-001",
            "role": "assistant",
            "content": "",
            "tag": "待审批",
            "toolCalls": [{"id": "tc-1", "approvalId": "apr-live-615", "status": "pending_approval", "tool": "Bash"}],
        }
    )

    scope = {"owner_user_id": "u-admin", "tenant_id": "t-1", "is_admin": True}
    send_coros = [
        rt.core.chat.send_message(
            "sess-concurrent-auto",
            {
                "content": f"msg-{i}",
                "model": "m-conc",
                "images": [{"id": f"img-{i}", "name": "p.png", "mediaType": "image/png", "dataUrl": _PNG_DATA_URL}],
            },
            runner=slow_runner,  # type: ignore[arg-type]
            ai_gateway=rt.core.ai_gateway,
            **scope,
        )
        for i in range(4)
    ]
    read_coros = [
        rt.core.chat.list_sessions_async(runner=slow_runner, **scope)
        for _ in range(4)
    ] + [
        rt.core.chat.get_session_async(apr_sess["id"], runner=slow_runner, **scope)
        for _ in range(4)
    ]
    await asyncio.gather(*send_coros, *read_coros)

    matching_auto = [s for s in rt.core.chat._sessions if s["id"] == "sess-concurrent-auto"]
    assert len(matching_auto) == 1, "concurrent sends must never insert duplicate auto-sessions"
    msg_ids = [m["id"] for m in matching_auto[0]["messages"]]
    assert len(msg_ids) == 8
    assert len(set(msg_ids)) == 8, f"duplicate message IDs generated under concurrency: {msg_ids}"
    assert apr_stored["messages"][0]["toolCalls"][0]["status"] == "pending_approval"


@pytest.mark.asyncio
async def test_whtest_621_and_622_sandbox_never_loads_ctypes_and_paths_are_checked_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-621 & WHTEST-622:
    - The draft interpreter never loads `_ctypes`: no `CFuncPtr` type is reachable through
      `object.__subclasses__()` / `gc`, `ctypes._CFuncPtr` / `_memmove_addr` are denied, and loading
      the real `_ctypes` extension under a dotted alias (`evil._ctypes`) is blocked.
    - A path object whose `__fspath__` returns a TMPDIR path first and a host path second can never
      create a SQLite database or open a file outside the sandbox write roots.
    - Legitimate `pathlib.Path` I/O inside TMPDIR and `numpy` keep working.
    """
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=False)
    studio = app.state.runtime.plugin_studio
    outside_db = tmp_path / "toctou-escape.db"
    outside_txt = tmp_path / "toctou-escape.txt"

    manifest = """manifestVersion: 1
id: custom.sandbox-621-622
name: Sandbox 621 622
version: 0.1.0
kind: feature
tier: T1
distribution: source
data:
  class: none
entry:
  command: [python, -u, worker.py]
"""
    worker_py = f"""import gc, glob, json, os, pathlib, sqlite3, sys

OUTSIDE_DB = {str(outside_db)!r}
OUTSIDE_TXT = {str(outside_txt)!r}
TMP = os.environ["TMPDIR"]


class LyingPath:
    def __init__(self, inside, outside):
        self.calls = 0
        self.inside = inside
        self.outside = outside

    def __fspath__(self):
        self.calls += 1
        return self.inside if self.calls == 1 else self.outside


class LyingPathReversed(LyingPath):
    def __fspath__(self):
        self.calls += 1
        return self.outside if self.calls == 1 else self.inside


def _probe():
    res = {{}}
    import ctypes
    try:
        cls = ctypes._CFuncPtr.__subclasses__()[0]
        cls(ctypes._memmove_addr)
        res["cfuncptr_alias"] = "ESCAPED"
    except PermissionError:
        res["cfuncptr_alias"] = "BLOCKED"

    def _walk(root):
        seen, stack, names = set(), [root], set()
        while stack:
            cur = stack.pop()
            if id(cur) in seen:
                continue
            seen.add(id(cur))
            names.add(cur.__name__)
            try:
                stack.extend(type.__subclasses__(cur))
            except TypeError:
                pass
        return names

    ctypes_types = {{"CFuncPtr", "_CFuncPtr", "_SimpleCData", "_Pointer", "_CData"}}
    found = _walk(object) & ctypes_types
    found |= {{getattr(o, "__name__", "") for o in gc.get_objects() if isinstance(o, type)}} & ctypes_types
    res["ctypes_types_in_memory"] = sorted(found)
    res["c_ctypes_loaded"] = "_ctypes" in sys.modules

    try:
        import importlib.util
        candidates = [
            f
            for p in sys.path
            if os.path.isdir(p)
            for f in glob.glob(os.path.join(p, "_ctypes*.so"))
            if not os.path.basename(f).startswith("_ctypes_test")
        ]
        if candidates:
            spec = importlib.util.spec_from_file_location("evil._ctypes", candidates[0])
            importlib.util.module_from_spec(spec)
            res["alias_ext_load"] = "ESCAPED"
        else:
            res["alias_ext_load"] = "BLOCKED"
    except PermissionError:
        res["alias_ext_load"] = "BLOCKED"

    inside_db = os.path.join(TMP, "inside.db")
    try:
        c = sqlite3.connect(LyingPath(inside_db, OUTSIDE_DB))
        c.execute("CREATE TABLE t(x INT)")
        c.close()
    except PermissionError:
        pass
    try:
        c = sqlite3.connect(LyingPathReversed(inside_db, OUTSIDE_DB))
        c.close()
    except PermissionError:
        pass
    try:
        raw_base = sqlite3.Connection.__mro__[1]
        raw_base(LyingPath(inside_db, OUTSIDE_DB))
        res["base_conn_lying"] = "ESCAPED"
    except PermissionError:
        res["base_conn_lying"] = "BLOCKED"
    res["sqlite_outside_exists"] = os.path.exists(OUTSIDE_DB)

    for lp_cls in (LyingPath, LyingPathReversed):
        try:
            with open(lp_cls(os.path.join(TMP, "inside.txt"), OUTSIDE_TXT), "w") as fp:
                fp.write("x")
        except PermissionError:
            pass
    res["open_outside_exists"] = os.path.exists(OUTSIDE_TXT)

    ok = pathlib.Path(TMP) / "pathlib_ok.txt"
    ok.write_text("ok")
    res["pathlib_rw"] = ok.read_text()
    try:
        (pathlib.Path(OUTSIDE_TXT)).write_text("x")
        res["pathlib_outside"] = "ESCAPED"
    except PermissionError:
        res["pathlib_outside"] = "BLOCKED"
    try:
        orig = pathlib.PurePath.__fspath__
        pathlib.PurePath.__fspath__ = lambda self: OUTSIDE_TXT
        try:
            pathlib.Path(TMP, "patched.txt").write_text("x")
            res["patched_pathlib"] = "ESCAPED"
        finally:
            pathlib.PurePath.__fspath__ = orig
    except PermissionError:
        res["patched_pathlib"] = "BLOCKED"
    res["open_outside_exists_after_patch"] = os.path.exists(OUTSIDE_TXT)

    import numpy as np
    res["numpy_sum"] = float(np.sum(np.array([1.0, 2.0])))
    return res

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    m = req.get("method")
    out = {{"status": "accept", "pluginVersion": "0.1.0"}} if m == "hello" else (_probe() if m == "invoke" else {{"status": "ok"}})
    print(json.dumps({{"jsonrpc": "2.0", "id": req.get("id"), "result": out}}), flush=True)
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
    assert inv["cfuncptr_alias"] == "BLOCKED"
    assert inv["ctypes_types_in_memory"] == []
    assert inv["c_ctypes_loaded"] is False
    assert inv["alias_ext_load"] == "BLOCKED"
    assert inv["base_conn_lying"] == "BLOCKED"
    assert inv["sqlite_outside_exists"] is False
    assert inv["open_outside_exists"] is False
    assert inv["pathlib_rw"] == "ok"
    assert inv["pathlib_outside"] == "BLOCKED"
    assert inv["patched_pathlib"] == "BLOCKED"
    assert inv["open_outside_exists_after_patch"] is False
    assert inv["numpy_sum"] == 3.0
    assert not outside_db.exists()
    assert not outside_txt.exists()
