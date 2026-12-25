"""Base-platform extensions for composer actions, host.audio allowlist, oplog masking, and T1 RPC timeout."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import struct
import time
import wave
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from wharttest_contracts import EntrySpec, PluginManifest, RequiresSpec, SourceSpec
from wharttest_kernel.context import Contribution
from wharttest_server.app import create_app
from wharttest_server.plugin_bridge_routes import is_t2_bridge_method_allowed
from wharttest_server.runtime import PlatformRuntime
from wharttest_services.oplogs import _redact_detail

REPO_ROOT = Path(__file__).resolve().parents[1]
VOICE_ZIP_PATH = (
    REPO_ROOT.parent / "wharttest-plugins" / "dist" / "voice-input-0.1.0.zip"
)
T1_WORKER_SRC = (REPO_ROOT / "tests" / "fixtures" / "t1_jsonrpc_worker.py").read_bytes()


def _make_wav_bytes(samples: list[int], *, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return buf.getvalue()


def test_entry_spec_timeout_validation_and_aliases() -> None:
    default_entry = EntrySpec(transport="jsonrpc", command=["python", "-u", "worker.py"])
    assert default_entry.timeout is None

    custom_entry = EntrySpec.model_validate(
        {"transport": "jsonrpc", "command": ["python", "-u", "worker.py"], "timeoutSeconds": 90}
    )
    assert custom_entry.timeout == 90.0

    with pytest.raises(ValidationError):
        EntrySpec(transport="jsonrpc", command=["python"], timeout=0.2)
    with pytest.raises(ValidationError):
        EntrySpec(transport="jsonrpc", command=["python"], timeout=121.0)

    ok_entry = EntrySpec(transport="jsonrpc", command=["python"], setupAction="setup")
    assert ok_entry.setup_action == "setup"
    with pytest.raises(ValidationError):
        EntrySpec(transport="jsonrpc", command=["python"], setupAction="../escape")


def test_requires_spec_packages_validation() -> None:
    req = RequiresSpec(packages=["sherpa-onnx", "numpy>=1.26"])
    assert req.packages == ["sherpa-onnx", "numpy>=1.26"]

    for bad in (["--index-url"], ["git+https://evil.com/x.git"], ["../local"], ["a;rm -rf /"]):
        with pytest.raises(ValidationError):
            RequiresSpec(packages=bad)


def test_t2_bridge_audio_and_setup_allowlist_is_fail_closed() -> None:
    for method in ("host.audio.start", "host.audio.stop", "host.audio.cancel"):
        assert is_t2_bridge_method_allowed(method, [method]) is True
        assert is_t2_bridge_method_allowed(method, ["audio:read"]) is True
        assert is_t2_bridge_method_allowed(method, ["host:audio"]) is True
        assert is_t2_bridge_method_allowed(method, ["host:read"]) is False
        assert is_t2_bridge_method_allowed(method, ["host:write"]) is False
        assert is_t2_bridge_method_allowed(method, ["*"]) is False

    for method in ("host.plugin.setup", "host.plugin.retrySetup"):
        assert is_t2_bridge_method_allowed(method, [method]) is True
        assert is_t2_bridge_method_allowed(method, ["host:read"]) is False
        assert is_t2_bridge_method_allowed(method, ["host:write"]) is False

    # `host.download` (plugin file export) never reaches the server, but the matcher must stay 1:1 with the
    # SDK: writing plugin-supplied bytes to the user's disk is an explicit opt-in that no scope implies.
    assert is_t2_bridge_method_allowed("host.download", ["host.download"]) is True
    assert is_t2_bridge_method_allowed("host.download", ["host.download", "host:write"]) is True
    for scope in ("host:read", "host:write", "host:ai", "host:audio", "audio:read", "ai:write", "*"):
        assert is_t2_bridge_method_allowed("host.download", [scope]) is False, scope
    assert is_t2_bridge_method_allowed("host.download", ["HOST.DOWNLOAD"]) is False
    assert is_t2_bridge_method_allowed("host.downloads", ["host.download"]) is False
    for method in ("host.project.changeset", "host.project.changeDoc"):
        assert is_t2_bridge_method_allowed(method, [method]) is True
        for scope in ("host:read", "host:write", "project:read", "*"):
            assert is_t2_bridge_method_allowed(method, [scope]) is False, (method, scope)
    # Other host.* methods keep their documented scopes.
    assert is_t2_bridge_method_allowed("host.notify", ["host:write"]) is True
    assert is_t2_bridge_method_allowed("host.context", ["host:read"]) is True


def test_oplog_masks_audio_base64_payloads() -> None:
    redacted = _redact_detail(
        {
            "audioBase64": "UklGRiQAAABXQVZFZm10IBAAAAABAAEAQB8AAEAfAAABAAgAZGF0YQAAAAA=",
            "audio_data": "abcdefg",
            "mimeType": "audio/wav",
        }
    )
    assert redacted["mimeType"] == "audio/wav"
    assert redacted["audioBase64"] != "UklGRiQAAABXQVZFZm10IBAAAAABAAEAQB8AAEAfAAABAAgAZGF0YQAAAAA="
    assert redacted["audio_data"] != "abcdefg"


def test_dispatch_plugin_http_forwards_manifest_entry_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))

    rt = PlatformRuntime()
    rt.host = type("FakeHost", (), {})()
    recorded_timeouts: list[float] = []

    class _FakeT1Client:
        async def invoke(
            self,
            action: str,
            payload: dict[str, Any] | None = None,
            *,
            tenant: str = "t-1",
            timeout: float = 5.0,
        ) -> dict[str, Any]:
            recorded_timeouts.append(timeout)
            return {"ok": True, "action": action, "tenant": tenant}

    manifest_custom = PluginManifest(
        id="com.acme.voice",
        name="Voice",
        kind="integration",
        tier="T1",
        distribution="source",
        source=SourceSpec(repo="https://example.com/r", ref="v1", checksum="sha256:00"),
        permissions=["project.view"],
        entry=EntrySpec(transport="jsonrpc", command=["python", "-u", "worker.py"], timeout=75.0),
    )
    manifest_default = PluginManifest(
        id="com.acme.fast",
        name="Fast",
        kind="integration",
        tier="T1",
        distribution="source",
        source=SourceSpec(repo="https://example.com/r", ref="v1", checksum="sha256:00"),
        permissions=["project.view"],
        entry=EntrySpec(transport="jsonrpc", command=["python", "-u", "worker.py"]),
    )

    rt.registry["com.acme.voice"] = type("P", (), {"manifest": manifest_custom})()  # type: ignore[assignment]
    rt.registry["com.acme.fast"] = type("P", (), {"manifest": manifest_default})()  # type: ignore[assignment]
    rt.host.entries = [
        type("E", (), {"id": "com.acme.voice", "state": "active", "manifest": manifest_custom})(),
        type("E", (), {"id": "com.acme.fast", "state": "active", "manifest": manifest_default})(),
    ]
    rt.host.contributions = [
        Contribution(plugin_id="com.acme.voice", point="t1.client", id="v", label="Voice", value=_FakeT1Client()),
        Contribution(plugin_id="com.acme.fast", point="t1.client", id="f", label="Fast", value=_FakeT1Client()),
    ]
    rt._record_event = lambda *_args, **_kwargs: None  # type: ignore[method-assign]

    res1 = asyncio.run(
        rt.dispatch_plugin_http("com.acme.voice", "POST", "transcribe", query={}, body={}, headers={})
    )
    res2 = asyncio.run(
        rt.dispatch_plugin_http("com.acme.fast", "GET", "status", query={}, body=None, headers={})
    )
    assert res1["ok"] is True and res2["ok"] is True
    assert recorded_timeouts == [75.0, 5.0]


def test_composer_slot_and_t1_zip_lifecycle_in_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))

    pid = "com.acme.composer-voice-test"
    manifest_yaml = f"""manifestVersion: 1
id: {pid}
name: Composer Voice Fixture
version: 1.0.0
apiVersion: "1.x"
kind: integration
tier: T1
distribution: source
source:
  repo: https://github.com/example/fixture
  ref: v1.0.0
  lockfile: uv.lock
  build: source
  license: Apache-2.0
  checksum: sha256:0000
entry:
  transport: jsonrpc
  command: ["python", "-u", "worker.py"]
  timeout: 45
permissions:
  - project.view
data:
  class: none
client:
  runtime: iframe
  entry: ui/index.html
  sdk: "^2.0"
  apiAllowlist:
    - host.context
    - plugin.invoke
    - audio:read
  slots:
    - slot: chat.composer.action
      id: {pid}.composer
      label: Voice Fixture
      order: 15
      permission: project.view
      contract: chat.composer.action@1
      data:
        kind: voice-input
        transcribeAction: echo
"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("fixture/wharttest.plugin.yaml", manifest_yaml.encode("utf-8"))
        zf.writestr("fixture/worker.py", T1_WORKER_SRC)
        zf.writestr("fixture/ui/index.html", "<!doctype html><html><body>OK</body></html>")

    with TestClient(create_app(PlatformRuntime())) as client:
        up = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("composer-voice-1.0.0.zip", buf.getvalue(), "application/zip")},
        )
        assert up.status_code == 200, up.text
        assert client.post(f"/api/v1/plugins/{pid}/enable").status_code == 200

        comp = client.get("/api/ui/composition").json()
        composer_items = comp["slots"].get("chat.composer.action") or []
        match = next((it for it in composer_items if it["id"] == f"{pid}.composer"), None)
        assert match is not None
        assert match["data"]["kind"] == "voice-input"
        assert match["data"]["pluginId"] == pid

        sync_resp = client.post(f"/api/v1/x/{pid}/sync", json={"project": "hello"})
        assert sync_resp.status_code == 200, sync_resp.text
        assert sync_resp.json()["project"] == "hello"

        assert client.post(f"/api/v1/plugins/{pid}/disable").status_code == 200
        comp_after = client.get("/api/ui/composition").json()
        assert not (comp_after["slots"].get("chat.composer.action") or [])


def test_real_voice_input_zip_install_enable_and_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not VOICE_ZIP_PATH.is_file():
        pytest.skip(f"External plugin bundle not present: {VOICE_ZIP_PATH}")

    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))

    pid = "com.wharttest.voice-input"
    with TestClient(create_app(PlatformRuntime())) as client:
        up = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": (VOICE_ZIP_PATH.name, VOICE_ZIP_PATH.read_bytes(), "application/zip")},
        )
        assert up.status_code == 200, up.text
        assert up.json()["pluginId"] == pid

        enable = client.post(f"/api/v1/plugins/{pid}/enable")
        assert enable.status_code == 200, enable.text

        comp = client.get("/api/ui/composition").json()
        assert any(r["path"] == "/voice-input" for r in comp["routes"])
        composer_slots = comp["slots"].get("chat.composer.action") or []
        voice_slot = next((it for it in composer_slots if it["id"] == f"{pid}.composer"), None)
        assert voice_slot is not None
        assert voice_slot["data"]["kind"] == "voice-input"
        assert voice_slot["data"]["transcribeAction"] == "transcribe"

        # Status returns all 4 components cleanly.
        status_resp = client.get(f"/api/v1/x/{pid}/status")
        assert status_resp.status_code == 200, status_resp.text
        status_body = status_resp.json()
        assert len(status_body["components"]) == 4
        assert status_body["composerEnabled"] is True

        # Saving an OpenAI secret key must return masked form only.
        update_resp = client.post(
            f"/api/v1/x/{pid}/config/update",
            json={
                "openai": {
                    "baseUrl": "https://api.example.com/v1",
                    "apiKey": "sk-topsecret-123456",
                }
            },
        )
        assert update_resp.status_code == 200, update_resp.text
        updated = update_resp.json()
        assert updated["openai"]["hasApiKey"] is True
        assert updated["openai"]["apiKeyMasked"] == "sk-***3456"
        assert "sk-topsecret-123456" not in json.dumps(updated)

        # Transcribe with synthetic WAV returns clear setup guidance when sherpa-onnx/model isn't installed.
        wav_b64 = base64.b64encode(_make_wav_bytes([0, 400, -400] * 80)).decode("ascii")
        tr_resp = client.post(
            f"/api/v1/x/{pid}/transcribe",
            json={"audioBase64": wav_b64, "mimeType": "audio/wav", "sampleRate": 16000},
        )
        assert tr_resp.status_code == 200, tr_resp.text
        tr_body = tr_resp.json()
        assert tr_body["ok"] is False
        assert tr_body["code"] in ("dependency_missing", "model_not_ready")
        assert tr_body["needsSetup"] is True

        # Disabling removes voice composer slot and /voice-input route immediately.
        assert client.post(f"/api/v1/plugins/{pid}/disable").status_code == 200
        comp_off = client.get("/api/ui/composition").json()
        assert not (comp_off["slots"].get("chat.composer.action") or [])
        assert not any(r["path"] == "/voice-input" for r in comp_off["routes"])


def test_dependency_provisioner_auto_installs_missing_and_runs_setup_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_AUTO_INSTALL_PLUGIN_DEPS", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    (tmp_path / "home").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))

    pid = "com.acme.auto-setup-t1"
    worker_py = """from __future__ import annotations
import json, os, sys
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    m = req.get("method")
    p = req.get("params") or {}
    if m == "hello":
        print(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"status": "accept", "pluginVersion": "1.0.0", "methods": ["hello", "health", "invoke", "shutdown"], "pid": os.getpid()}}), flush=True)
    elif m == "health":
        print(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"ok": True}}), flush=True)
    elif m == "invoke":
        act = p.get("action")
        if act == "setup":
            marker = os.path.join(os.environ["HOME"], "setup_ran.txt")
            with open(marker, "w", encoding="utf-8") as fh:
                fh.write("done")
            print(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"ok": True, "state": "ready"}}), flush=True)
        else:
            print(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"ok": True, "action": act}}), flush=True)
    elif m == "shutdown":
        print(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"ok": True}}), flush=True)
        break
"""
    manifest_yaml = f"""manifestVersion: 1
id: {pid}
name: Auto Setup T1
version: 1.0.0
apiVersion: "1.x"
kind: integration
tier: T1
distribution: source
source:
  repo: https://github.com/example/autosetup
  ref: v1.0.0
  lockfile: uv.lock
  build: source
  license: Apache-2.0
  checksum: sha256:0000
requires:
  python: ">=3.12"
  platform: ">=3.0 <4"
  packages:
    - sherpa-onnx-nonexistent-testpkg
entry:
  transport: jsonrpc
  command: ["python", "-u", "worker.py"]
  setupAction: setup
permissions:
  - project.view
data:
  class: none
"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("autosetup/wharttest.plugin.yaml", manifest_yaml.encode("utf-8"))
        zf.writestr("autosetup/worker.py", worker_py.encode("utf-8"))

    rt = PlatformRuntime()
    installed_packages: list[list[str]] = []
    fake_installed_state = {"done": False}

    # The missing check samples the plugin env view (WHTEST-898): a controlled base
    # interpreter's site-packages provides pydantic, so the nonexistent package stays
    # the only miss — the host process env is no longer counted as provisioned.
    import wharttest_services.plugin_runtime_env as runtime_env_mod

    system_sp = tmp_path / "probe-system-site-packages"
    pydantic_info = system_sp / "pydantic-2.5.0.dist-info"
    pydantic_info.mkdir(parents=True)
    (pydantic_info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: pydantic\nVersion: 2.5.0\nSummary: data validation\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(runtime_env_mod, "_system_site_packages_dirs", lambda: [str(system_sp)])

    # Confirm real missing probe helper works against pydantic vs nonexistent package.
    real_missing = rt.plugin_runtime_env.find_missing_packages_sync(["pydantic", "definitely-missing-xyz-pkg"])
    assert "definitely-missing-xyz-pkg" in real_missing
    assert "pydantic" not in real_missing

    def fake_find_missing(pkgs: list[Any]) -> list[str]:
        return [] if fake_installed_state["done"] else [str(p) for p in pkgs]

    async def fake_install_packages(*, packages: list[Any], actor: str) -> dict[str, Any]:
        installed_packages.append([str(p) for p in packages])
        fake_installed_state["done"] = True
        return {"job": {"id": "rtenv-test123", "status": "succeeded"}, "overview": {}}

    monkeypatch.setattr(rt.plugin_runtime_env, "find_missing_packages_sync", fake_find_missing)
    monkeypatch.setattr(rt.plugin_runtime_env, "install_packages_async", fake_install_packages)

    with TestClient(create_app(rt)) as client:
        up = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("autosetup-1.0.0.zip", buf.getvalue(), "application/zip")},
        )
        assert up.status_code == 200, up.text

        enable_resp = client.post(f"/api/v1/plugins/{pid}/enable")
        assert enable_resp.status_code == 200, enable_resp.text
        enable_data = enable_resp.json()
        assert enable_data["setup"]["state"] in ("installing", "initializing", "ready")

        final_setup: dict[str, Any] = {}
        for _ in range(40):
            st = client.get(f"/api/v1/plugins/{pid}/setup-status")
            assert st.status_code == 200, st.text
            final_setup = st.json()
            if final_setup["state"] in ("ready", "failed"):
                break
            time.sleep(0.05)

        assert final_setup["state"] == "ready", final_setup
        assert installed_packages == [["sherpa-onnx-nonexistent-testpkg"]]
        assert (tmp_path / "home" / "setup_ran.txt").read_text(encoding="utf-8") == "done"

        # WHTEST-693: 依赖与模型准备完成后，停用再启用只应返回 ready（启用成功），
        # 不得再次触发后台准备——否则市场页每次启用都提示「正在后台安装依赖与模型」。
        marker = tmp_path / "home" / "setup_ran.txt"
        marker.unlink()
        assert client.post(f"/api/v1/plugins/{pid}/disable").status_code == 200
        reenable = client.post(f"/api/v1/plugins/{pid}/enable")
        assert reenable.status_code == 200, reenable.text
        assert reenable.json()["setup"]["state"] == "ready", reenable.json()
        assert not marker.exists(), "准备完成后再次启用不应重跑 setupAction"
        assert installed_packages == [["sherpa-onnx-nonexistent-testpkg"]]

        # Explicit retry endpoint runs setup-retry cleanly.
        retry = client.post(f"/api/v1/plugins/{pid}/setup-retry")
        assert retry.status_code == 200, retry.text

        missing_st = client.get("/api/v1/plugins/com.nonexistent.plugin/setup-status")
        assert missing_st.status_code == 404


def test_composer_status_and_action_slots_surface_in_composition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))

    pid = "com.example.websearch"
    manifest_yaml = f"""manifestVersion: 1
id: {pid}
name: Web Search Fixture
version: 1.0.0
apiVersion: "1.x"
kind: integration
tier: T2
distribution: source
source:
  repo: https://github.com/example/websearch
  ref: v1.0.0
  lockfile: uv.lock
  build: source
  license: Apache-2.0
  checksum: sha256:0000
permissions:
  - project.view
data:
  class: none
client:
  runtime: iframe
  entry: ui/index.html
  sdk: "^2.0"
  slots:
    - slot: chat.composer.status
      id: {pid}.status
      label: Web Search Active
      order: 10
      permission: project.view
      contract: chat.composer.status@1
      data:
        text: "已开启联网搜索"
        tone: active
        surface: chat
    - slot: chat.composer.action
      id: {pid}.toggle
      label: 联网搜索
      order: 30
      permission: project.view
      contract: chat.composer.action@1
      data:
        kind: toggle
        icon: globe
        showLabel: true
        activeStatusText: "正在使用实时联网搜索"
"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("websearch/wharttest.plugin.yaml", manifest_yaml.encode("utf-8"))
        zf.writestr("websearch/ui/index.html", "<!doctype html><html><body>OK</body></html>")

    with TestClient(create_app(PlatformRuntime())) as client:
        up = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("websearch-1.0.0.zip", buf.getvalue(), "application/zip")},
        )
        assert up.status_code == 200, up.text
        assert client.post(f"/api/v1/plugins/{pid}/enable").status_code == 200

        comp = client.get("/api/ui/composition").json()
        status_items = comp["slots"].get("chat.composer.status") or []
        action_items = comp["slots"].get("chat.composer.action") or []

        st = next((it for it in status_items if it["id"] == f"{pid}.status"), None)
        act = next((it for it in action_items if it["id"] == f"{pid}.toggle"), None)
        assert st is not None
        assert st["data"]["text"] == "已开启联网搜索"
        assert st["data"]["tone"] == "active"
        assert st["data"]["surface"] == "chat"

        assert act is not None
        assert act["data"]["kind"] == "toggle"
        assert act["data"]["icon"] == "globe"

        assert client.post(f"/api/v1/plugins/{pid}/disable").status_code == 200
        comp_after = client.get("/api/ui/composition").json()
        assert not (comp_after["slots"].get("chat.composer.status") or [])
        assert not (comp_after["slots"].get("chat.composer.action") or [])


