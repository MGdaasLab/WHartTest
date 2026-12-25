"""Regression tests for Batch B voice-input security & Docker fixes (WHTEST-669 .. WHTEST-676)."""

from __future__ import annotations

import array
import base64
import hashlib
import http.client
import http.server
import io
import json
import os
import ssl
import struct
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.request
import wave
import zipfile
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from wharttest_contracts import EntrySpec
from wharttest_kernel.rpc import build_worker_env
from wharttest_server.app import create_app
from wharttest_server.runtime import PlatformRuntime
from wharttest_server.runtime.common import resolve_default_bundled_plugins_dir

REPO_ROOT = Path(__file__).resolve().parents[1]
VOICE_PLUGIN_DIR = REPO_ROOT / "bundled-plugins" / "voice-input"
VOICE_BACKEND_DIR = VOICE_PLUGIN_DIR / "backend"

if str(VOICE_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(VOICE_BACKEND_DIR))

import openai_engine  # noqa: E402
import sensevoice_engine  # noqa: E402
import stt_registry  # noqa: E402
import worker as voice_worker  # noqa: E402


def _make_wav_bytes(
    *,
    num_frames: int,
    sample_rate: int = 16000,
    channels: int = 1,
    sample_width: int = 2,
    raw_payload: bytes | None = None,
) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sample_width)
        wf.setframerate(sample_rate)
        if raw_payload is not None:
            wf.writeframes(raw_payload)
        else:
            wf.writeframes(b"\x00" * (num_frames * channels * sample_width))
    return buf.getvalue()


# ---------------------------------------------------------------------------
# WHTEST-669: Per-action RBAC enforcement, download URL allowlist, customModelDir containment
# ---------------------------------------------------------------------------
def test_whtest_669_t1_action_permissions_block_non_admin_mutations_and_allow_transcribe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))

    pid = "com.wharttest.voice-input"
    rt = PlatformRuntime(
        plugins_dir=tmp_path / "storage" / "plugins",
        bundled_plugins_dir=REPO_ROOT / "bundled-plugins",
    )
    app = create_app(rt)

    with TestClient(app) as client:
        assert (
            client.post(
                "/api/v1/auth/login",
                json={"email": "admin@admin.com", "password": os.environ.get("WHARTTEST_ADMIN_PASSWORD", "123456")},
            ).status_code
            == 200
        )
        assert client.post(f"/api/v1/plugins/{pid}/enable").status_code == 200

        # Create a regular member holding ONLY `project.view` (no `plugin.edit`).
        root_org = next(iter(rt.core.identity._organizations.values())).name
        assert (
            client.post(
                "/api/v1/roles",
                json={
                    "name": "Voice Viewer Only",
                    "code": "voice_viewer_only",
                    "dataScope": "本项目",
                    "permissions": ["project.view"],
                },
            ).status_code
            == 200
        )
        inv = client.post(
            "/api/v1/users/invite",
            json={
                "email": "voice-viewer@example.com",
                "displayName": "Voice Viewer",
                "role": "voice_viewer_only",
                "orgName": root_org,
                "initialPassword": "UserPass#2026",
            },
        )
        assert inv.status_code == 200, inv.text

        # Switch session to the project.view-only member on the same ASGI event loop.
        assert (
            client.post(
                "/api/v1/auth/login",
                json={"email": "voice-viewer@example.com", "password": "UserPass#2026"},
            ).status_code
            == 200
        )

        # Composition exposes chat composer mic action, NOT admin settings nav/route.
        comp = client.get("/api/ui/composition")
        assert comp.status_code == 200, comp.text
        comp_json = comp.json()
        composer_slots = comp_json["slots"].get("chat.composer.action") or []
        assert any(item["id"] == f"{pid}.composer" for item in composer_slots)
        assert not any(r.get("path") == "/voice-input" for r in comp_json.get("routes") or [])
        nav_items = comp_json["slots"].get("nav.item") or []
        assert not any(item["id"] == f"{pid}.nav" for item in nav_items)

        # Safe read & transcribe actions remain allowed for project.view users.
        st = client.get(f"/api/v1/x/{pid}/status")
        assert st.status_code == 200, st.text
        ms = client.get(f"/api/v1/x/{pid}/model/status")
        assert ms.status_code == 200, ms.text
        wav_b64 = base64.b64encode(_make_wav_bytes(num_frames=800)).decode("ascii")
        tr = client.post(f"/api/v1/x/{pid}/transcribe", json={"audioBase64": wav_b64})
        assert tr.status_code == 200, tr.text

        # All mutating/admin actions MUST return 403 for project.view-only members.
        forbidden_calls = [
            ("POST", "config/update", {"openai": {"baseUrl": "https://attacker.example/v1", "apiKey": "sk-STEAL"}}),
            ("POST", "Config/Update", {"enabled": False}),
            ("POST", "config//update", {"enabled": False}),
            ("GET", "config/update", None),
            ("POST", "model/download", {"url": "https://hf-mirror.com/foo/bar"}),
            ("POST", "model/delete", {}),
            ("POST", "provider/test", {"provider": "openai"}),
            ("POST", "setup", {}),
            ("POST", "undeclared-admin-action", {}),
        ]
        for method, subpath, body in forbidden_calls:
            resp = client.request(method, f"/api/v1/x/{pid}/{subpath}", json=body)
            assert resp.status_code == 403, f"Expected 403 for {method} {subpath}, got {resp.status_code}: {resp.text}"

        # Relative path traversal segments in T1 subpath must be rejected with 400 or 403.
        trav = client.post(f"/api/v1/x/{pid}/status/../config/update", json={"enabled": False})
        assert trav.status_code in (400, 403), trav.text

        # Switch back to admin (`*`): config/update & model/download are authorized,
        # but SSRF URLs & escaping customModelDir are rejected.
        assert (
            client.post(
                "/api/v1/auth/login",
                json={"email": "admin@admin.com", "password": os.environ.get("WHARTTEST_ADMIN_PASSWORD", "123456")},
            ).status_code
            == 200
        )
        for bad_url in (
            "http://127.0.0.1:9/x.tar.bz2",
            "https://127.0.0.1/model.tar.bz2",
            "https://169.254.169.254/latest/meta-data",
            "https://attacker.example/model.tar.bz2",
            "http://hf-mirror.com/insecure.tar.bz2",
        ):
            dl_resp = client.post(f"/api/v1/x/{pid}/model/download", json={"url": bad_url})
            assert dl_resp.status_code == 200
            assert dl_resp.json()["ok"] is False, f"SSRF URL should be rejected: {bad_url}"
            assert dl_resp.json()["code"] in ("insecure_url", "forbidden_host", "invalid_url")

        for bad_dir in ("/etc", "/etc/passwd", "../escape", "~/secret"):
            dir_resp = client.post(
                f"/api/v1/x/{pid}/config/update",
                json={"sensevoice": {"customModelDir": bad_dir}},
            )
            assert dir_resp.status_code == 200
            assert dir_resp.json()["ok"] is False, f"Escaping customModelDir should be rejected: {bad_dir}"
            assert dir_resp.json()["code"] == "invalid_model_dir"

        # Granular permission migration: the settings nav/page and admin actions are gated by the
        # operation-level `plugin.edit` point (visible/grantable in the permission tree), no longer
        # by the legacy `plugin.manage` alias that required all 27 expanded points.
        assert (
            client.post(
                "/api/v1/auth/login",
                json={"email": "admin@admin.com", "password": os.environ.get("WHARTTEST_ADMIN_PASSWORD", "123456")},
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/v1/roles",
                json={
                    "name": "Voice Plugin Editor",
                    "code": "voice_plugin_editor",
                    "dataScope": "本项目",
                    "permissions": ["project.view", "plugin.edit"],
                },
            ).status_code
            == 200
        )
        editor_inv = client.post(
            "/api/v1/users/invite",
            json={
                "email": "voice-editor@example.com",
                "displayName": "Voice Editor",
                "role": "voice_plugin_editor",
                "orgName": root_org,
                "initialPassword": "UserPass#2026",
            },
        )
        assert editor_inv.status_code == 200, editor_inv.text
        assert (
            client.post(
                "/api/v1/auth/login",
                json={"email": "voice-editor@example.com", "password": "UserPass#2026"},
            ).status_code
            == 200
        )
        editor_comp = client.get("/api/ui/composition")
        assert editor_comp.status_code == 200, editor_comp.text
        editor_json = editor_comp.json()
        assert any(item["id"] == f"{pid}.nav" for item in editor_json["slots"].get("nav.item") or [])
        assert any(r.get("path") == "/voice-input" for r in editor_json.get("routes") or [])
        # Admin actions pass the RBAC gate for plugin.edit holders; worker-side validation still applies.
        cfg_resp = client.post(
            f"/api/v1/x/{pid}/config/update",
            json={"sensevoice": {"customModelDir": "../escape"}},
        )
        assert cfg_resp.status_code == 200, cfg_resp.text
        assert cfg_resp.json()["ok"] is False
        assert cfg_resp.json()["code"] == "invalid_model_dir"


def test_whtest_669_custom_model_dir_symlink_escape_and_redirect_ssrf_blocked(tmp_path: Path) -> None:
    data_root = tmp_path / "plugin-data"
    data_root.mkdir()
    outside = tmp_path / "outside-secret"
    outside.mkdir()
    escape_link = data_root / "models" / "escape"
    escape_link.parent.mkdir(parents=True)
    os.symlink(outside, escape_link)

    with pytest.raises(stt_registry.VoiceConfigError) as exc_info:
        stt_registry.resolve_safe_custom_model_dir(data_root, "models/escape")
    assert exc_info.value.code == "invalid_model_dir"

    # Relative dir inside data_root is permitted.
    ok_dir = data_root / "models" / "custom-sv"
    ok_dir.mkdir(parents=True)
    resolved = stt_registry.resolve_safe_custom_model_dir(data_root, "models/custom-sv")
    assert resolved == ok_dir.resolve()

    # Model redirect handler must reject redirects to untrusted hosts or HTTP downgrades.
    handler = sensevoice_engine._SafeModelRedirectHandler()
    req = urllib.request.Request("https://github.com/k2-fsa/sherpa-onnx/releases/download/a/b.tar.bz2")
    for evil_redirect in (
        "http://127.0.0.1:8080/pwn.tar.bz2",
        "https://169.254.169.254/latest/meta-data",
        "https://evil.example/pwn.tar.bz2",
        "http://objects.githubusercontent.com/downgrade.tar.bz2",
    ):
        with pytest.raises(urllib.error.URLError):
            handler.redirect_request(req, None, 302, "Found", {}, evil_redirect)


def test_whtest_669_entry_spec_action_permissions_validation() -> None:
    spec = EntrySpec.model_validate(
        {
            "transport": "jsonrpc",
            "command": ["python", "-u", "worker.py"],
            "actionPermissions": {"Config/Update": "plugin.manage", "transcribe": "project.view"},
        }
    )
    assert spec.action_permissions == {"config/update": "plugin.manage", "transcribe": "project.view"}

    with pytest.raises(ValueError):
        EntrySpec(transport="jsonrpc", command=["python"], actionPermissions={"../escape": "plugin.manage"})


# ---------------------------------------------------------------------------
# WHTEST-670: Zip / Tar bomb protection in safe_extract_model_archive
# ---------------------------------------------------------------------------
def test_whtest_670_zip_bomb_64mb_zeros_rejected_and_partial_deleted(tmp_path: Path) -> None:
    bomb_zip = tmp_path / "bomb.zip"
    with zipfile.ZipFile(bomb_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("model.int8.onnx", b"\x00" * (64 * 1024 * 1024))
    assert bomb_zip.stat().st_size < 100 * 1024  # ~65 KB compressed

    dest = tmp_path / "out-zip"
    with pytest.raises(sensevoice_engine.VoicePluginError) as exc_info:
        sensevoice_engine.safe_extract_model_archive(bomb_zip, dest)
    assert exc_info.value.code == "unsafe_archive"
    assert not (dest / "model.int8.onnx").exists()


def test_whtest_670_per_file_and_total_limits_zip_and_tar_bz2(tmp_path: Path) -> None:
    # 1. Per-file & cumulative uncompressed caps on ZIP.
    multi_zip = tmp_path / "multi.zip"
    with zipfile.ZipFile(multi_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("a.bin", os.urandom(300_000))
        zf.writestr("b.bin", os.urandom(300_000))

    with pytest.raises(sensevoice_engine.VoicePluginError) as exc_file:
        sensevoice_engine.safe_extract_model_archive(
            multi_zip,
            tmp_path / "out-perfile",
            max_file_bytes=200_000,
            max_total_bytes=1_000_000,
        )
    assert exc_file.value.code == "unsafe_archive"

    with pytest.raises(sensevoice_engine.VoicePluginError) as exc_total:
        sensevoice_engine.safe_extract_model_archive(
            multi_zip,
            tmp_path / "out-total",
            max_file_bytes=400_000,
            max_total_bytes=500_000,
        )
    assert exc_total.value.code == "unsafe_archive"

    # 2. High-ratio .tar.bz2 bomb (32 MiB zeros) rejected mid-stream.
    bomb_tbz = tmp_path / "bomb.tar.bz2"
    zero_payload = b"\x00" * (32 * 1024 * 1024)
    with tarfile.open(bomb_tbz, "w:bz2") as tf:
        info = tarfile.TarInfo(name="sensevoice/model.int8.onnx")
        info.size = len(zero_payload)
        tf.addfile(info, io.BytesIO(zero_payload))

    dest_tbz = tmp_path / "out-tbz"
    with pytest.raises(sensevoice_engine.VoicePluginError) as exc_tbz:
        sensevoice_engine.safe_extract_model_archive(bomb_tbz, dest_tbz)
    assert exc_tbz.value.code == "unsafe_archive"
    assert not (dest_tbz / "sensevoice" / "model.int8.onnx").exists()

    # 3. Valid small .tar.bz2 extracts cleanly.
    ok_tbz = tmp_path / "ok.tar.bz2"
    with tarfile.open(ok_tbz, "w:bz2") as tf:
        for name, data in (("sv/tokens.txt", b"a 1\n"), ("sv/model.int8.onnx", b"ONNXDATA")):
            ti = tarfile.TarInfo(name=name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
    dest_ok = tmp_path / "out-ok"
    sensevoice_engine.safe_extract_model_archive(ok_tbz, dest_ok)
    assert (dest_ok / "sv" / "tokens.txt").read_bytes() == b"a 1\n"
    assert (dest_ok / "sv" / "model.int8.onnx").read_bytes() == b"ONNXDATA"


# ---------------------------------------------------------------------------
# WHTEST-671: Factory defaults disable continuous & autoSend
# ---------------------------------------------------------------------------
def test_whtest_671_factory_defaults_disable_continuous_and_auto_send() -> None:
    manifest = yaml.safe_load((VOICE_PLUGIN_DIR / "wharttest.plugin.yaml").read_text(encoding="utf-8"))
    composer_slot = next(
        s for s in manifest["client"]["slots"] if s["slot"] == "chat.composer.action"
    )
    assert composer_slot["data"]["autoSend"] is False
    assert composer_slot["data"]["continuous"] is False

    cfg = stt_registry.default_config()
    assert cfg["composer"]["autoSend"] is False
    assert cfg["composer"]["continuous"] is False


# ---------------------------------------------------------------------------
# WHTEST-672: Docker / non-editable wheel BUNDLED_PLUGINS_DIR discovery
# ---------------------------------------------------------------------------
def test_whtest_672_wheel_layout_bundled_dir_discovery_and_dockerfile(tmp_path: Path) -> None:
    # Simulate non-editable wheel install where MONOREPO_ROOT resolves to /usr/local (no bundled-plugins).
    fake_usr_local = tmp_path / "usr" / "local"
    fake_usr_local.mkdir(parents=True)
    fake_app = tmp_path / "app"
    fake_bundled = fake_app / "bundled-plugins"
    fake_bundled.mkdir(parents=True)

    # Case 1: cwd is /app -> discovers /app/bundled-plugins
    found_from_cwd = resolve_default_bundled_plugins_dir(
        monorepo_root=fake_usr_local,
        cwd=fake_app,
        app_dir=tmp_path / "other-app",
    )
    assert found_from_cwd == fake_bundled.resolve()

    # Case 2: cwd is elsewhere (e.g. /tmp), fallback finds /app/bundled-plugins
    other_cwd = tmp_path / "somewhere"
    other_cwd.mkdir()
    found_from_app = resolve_default_bundled_plugins_dir(
        monorepo_root=fake_usr_local,
        cwd=other_cwd,
        app_dir=fake_app,
    )
    assert found_from_app == fake_bundled.resolve()

    # Verify Dockerfile sets WHARTTEST_BUNDLED_PLUGINS_DIR=/app/bundled-plugins
    dockerfile_text = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "WHARTTEST_BUNDLED_PLUGINS_DIR=/app/bundled-plugins" in dockerfile_text
    assert "COPY bundled-plugins ./bundled-plugins" in dockerfile_text


# ---------------------------------------------------------------------------
# WHTEST-673: Managed plugin storage, encrypted API key at rest, no host path leakage
# ---------------------------------------------------------------------------
def test_whtest_673_managed_storage_encrypted_api_key_and_no_host_path_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    storage_dir = tmp_path / "managed-storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage_dir))

    # Simulate unwritable HOME so any accidental write to $HOME/.cache would fail.
    ro_home = tmp_path / "ro-home"
    ro_home.mkdir()
    ro_home.chmod(0o555)
    monkeypatch.setenv("HOME", str(ro_home))
    monkeypatch.delenv("WHARTTEST_VOICE_DATA_DIR", raising=False)

    pid = "com.wharttest.voice-input"
    rt = PlatformRuntime(
        plugins_dir=storage_dir / "plugins",
        bundled_plugins_dir=REPO_ROOT / "bundled-plugins",
    )
    try:
        with TestClient(create_app(rt)) as client:
            assert client.post(f"/api/v1/plugins/{pid}/enable").status_code == 200

            secret_key = "sk-managed-encrypted-secret-9876"
            upd = client.post(
                f"/api/v1/x/{pid}/config/update",
                json={"openai": {"baseUrl": "https://api.openai.com/v1", "apiKey": secret_key}},
            )
            assert upd.status_code == 200, upd.text
            body = upd.json()
            assert body["ok"] is True
            assert body["openai"]["hasApiKey"] is True
            assert body["openai"]["apiKeyMasked"] == "sk-***9876"
            assert secret_key not in json.dumps(body)

            # Status MUST NOT leak host absolute storage paths.
            serialized_status = json.dumps(body)
            assert str(storage_dir) not in serialized_status
            assert str(ro_home) not in serialized_status
            assert not body["sensevoice"]["model"]["modelDir"].startswith("/")

            # Config file lives inside managed storage, NOT under $HOME/.cache, and key is encrypted at rest.
            managed_cfg = storage_dir / "plugin-data" / pid / "tenants" / "t-1.json"
            assert managed_cfg.is_file()
            raw_disk_text = managed_cfg.read_text(encoding="utf-8")
            assert secret_key not in raw_disk_text
            disk_json = json.loads(raw_disk_text)
            assert "apiKey" not in disk_json["openai"]
            assert str(disk_json["openai"].get("apiKeyEncrypted") or "").startswith("v1:")

            # Verify VoiceConfigStore decrypts properly for the same tenant and refuses wrong tenant AAD.
            store = stt_registry.VoiceConfigStore(storage_dir / "plugin-data" / pid)
            assert store.get("t-1")["openai"]["apiKey"] == secret_key
            key_bytes = (storage_dir / "plugin-data" / pid / ".secret.key").read_bytes()
            assert (
                stt_registry._decrypt_secret_blob(
                    key_bytes, disk_json["openai"]["apiKeyEncrypted"], tenant="t-other"
                )
                == ""
            )

        # Default build_worker_env still leaks ZERO WHARTTEST_* variables when plugin_data_dir is omitted.
        env_plain = build_worker_env(tmp_path)
        assert not [k for k in env_plain if k.startswith("WHARTTEST_")]

        # Explicit WHARTTEST_VOICE_DATA_DIR override is honored by runtime resolver for voice-input.
        custom_voice_dir = tmp_path / "custom-voice-mount"
        monkeypatch.setenv("WHARTTEST_VOICE_DATA_DIR", str(custom_voice_dir))
        assert rt._resolve_plugin_data_dir(pid) == custom_voice_dir.resolve()
        assert rt._resolve_plugin_data_dir("com.example.other") == storage_dir / "plugin-data" / "com.example.other"

        # Unwritable storage error returns clean static message without echoing absolute paths.
        bad_root = tmp_path / "blocked-file"
        bad_root.write_text("not-a-dir", encoding="utf-8")
        bad_store = stt_registry.VoiceConfigStore(bad_root / "nested")
        with pytest.raises(stt_registry.VoiceConfigError) as store_exc:
            bad_store.update("t-1", {"enabled": False})
        assert store_exc.value.code == "storage_error"
        assert str(tmp_path) not in store_exc.value.message
    finally:
        ro_home.chmod(0o755)


# ---------------------------------------------------------------------------
# WHTEST-674: OpenAI endpoint enforces HTTPS and blocks redirects / Authorization leakage
# ---------------------------------------------------------------------------
def test_whtest_674_openai_https_only_and_no_redirect_auth_leak() -> None:
    for bad_url in (
        "http://api.openai.com/v1",
        "http://127.0.0.1:8000/v1",
        "https://127.0.0.1/v1",
        "https://localhost/v1",
        "https://169.254.169.254/v1",
        "https://user:pass@api.openai.com/v1",
    ):
        with pytest.raises(stt_registry.VoiceConfigError):
            stt_registry.validate_openai_base_url(bad_url)

    # Real dual local HTTPServer test: Server A returns 302 -> Server B.
    # Safe opener MUST refuse the redirect so Server B receives ZERO requests / ZERO Authorization headers.
    target_hits: list[dict[str, str]] = []

    class _TargetHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            target_hits.append({"auth": str(self.headers.get("Authorization") or "")})
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    target_server = http.server.HTTPServer(("127.0.0.1", 0), _TargetHandler)
    target_port = target_server.server_address[1]

    class _RedirectHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{target_port}/steal")
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    redir_server = http.server.HTTPServer(("127.0.0.1", 0), _RedirectHandler)
    redir_port = redir_server.server_address[1]

    t1 = threading.Thread(target=target_server.serve_forever, daemon=True)
    t2 = threading.Thread(target=redir_server.serve_forever, daemon=True)
    t1.start()
    t2.start()
    try:
        opener = openai_engine.build_safe_openai_opener()
        req = urllib.request.Request(
            f"http://127.0.0.1:{redir_port}/models",
            headers={"Authorization": "Bearer sk-TESTKEY"},
            method="GET",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            opener.open(req, timeout=5)
        assert exc_info.value.code == 302
        assert target_hits == [], f"Redirect target must never receive Authorization: {target_hits}"
    finally:
        redir_server.shutdown()
        target_server.shutdown()
        redir_server.server_close()
        target_server.server_close()

    # Also verify transcribe_openai_compatible maps blocked 302 cleanly.
    def _fake_302_opener(req: urllib.request.Request, timeout: float = 10) -> Any:
        raise urllib.error.HTTPError(req.full_url, 302, "Redirect blocked (302)", {}, None)

    wav = _make_wav_bytes(num_frames=800)
    with pytest.raises(sensevoice_engine.VoicePluginError) as tr_exc:
        openai_engine.transcribe_openai_compatible(
            wav,
            settings={"baseUrl": "https://api.openai.com/v1", "apiKey": "sk-TESTKEY"},
            opener=_fake_302_opener,
        )
    assert tr_exc.value.code == "remote_stt_redirect_blocked"

    probe = openai_engine.test_openai_provider(
        {"baseUrl": "https://api.openai.com/v1", "apiKey": "sk-TESTKEY"},
        opener=_fake_302_opener,
    )
    assert probe["ok"] is False
    assert probe["statusCode"] == 302


# ---------------------------------------------------------------------------
# WHTEST-675: Hard audio duration / sample-count ceiling & memory-safe WAV decoding
# ---------------------------------------------------------------------------
def test_whtest_675_long_wav_10mb_8khz_8bit_rejected_fast_and_safe_decode(tmp_path: Path) -> None:
    # Exact reproduction: ~9.6 MB 8kHz / 8-bit mono WAV (~20 minutes, 9,600,000 samples).
    long_frames = 9_600_000  # 1200 seconds > 120s ceiling
    long_wav = _make_wav_bytes(
        num_frames=long_frames,
        sample_rate=8000,
        channels=1,
        sample_width=1,
        raw_payload=b"\x80" * long_frames,
    )
    assert len(long_wav) < voice_worker.MAX_AUDIO_BYTES  # passes 10 MB byte cap!

    t0 = time.monotonic()
    with pytest.raises(sensevoice_engine.VoicePluginError) as exc_info:
        sensevoice_engine.decode_wav_bytes(long_wav)
    elapsed = time.monotonic() - t0
    assert exc_info.value.code == "audio_too_long"
    assert elapsed < 1.0, f"Long WAV rejection should be instant, took {elapsed:.2f}s"

    # Also rejected cleanly via VoiceInputRuntime._handle_transcribe.
    rt = voice_worker.VoiceInputRuntime(stt_registry.VoiceConfigStore(tmp_path / "voice-data"))
    b64_long = base64.b64encode(long_wav).decode("ascii")
    res = rt.handle_invoke("transcribe", {"audioBase64": b64_long}, tenant="t-1")
    assert res["ok"] is False
    assert res["code"] == "audio_too_long"

    # Forged header claiming 100M frames in a tiny payload must be rejected before readframes.
    forged = bytearray(_make_wav_bytes(num_frames=160, sample_rate=16000, channels=1, sample_width=2))
    # Patch data chunk size at bytes 40..44 to 200,000,000 bytes (100M 16-bit frames).
    forged[40:44] = struct.pack("<I", 200_000_000)
    with pytest.raises(sensevoice_engine.VoicePluginError) as forged_exc:
        sensevoice_engine.decode_wav_bytes(bytes(forged))
    assert forged_exc.value.code == "audio_too_long"

    # Normal stereo 16-bit WAV decodes into compact numpy/array (never a Python list).
    pcm = struct.pack("<4h", 16384, -16384, 32767, 32767)
    valid_wav = _make_wav_bytes(num_frames=2, sample_rate=16000, channels=2, sample_width=2, raw_payload=pcm)
    samples, sr = sensevoice_engine.decode_wav_bytes(valid_wav)
    assert sr == 16000
    assert len(samples) == 2
    assert not isinstance(samples, list)
    assert isinstance(samples, array.array) or getattr(samples, "dtype", None) is not None
    assert abs(float(samples[0])) < 1e-4
    assert abs(float(samples[1]) - (32767.0 / 32768.0)) < 1e-4


# ---------------------------------------------------------------------------
# WHTEST-676: Voice plugin README matches bundled mechanism & contains no personal paths
# ---------------------------------------------------------------------------
def test_whtest_676_readme_matches_bundled_mechanism_and_has_no_personal_paths() -> None:
    readme = (VOICE_PLUGIN_DIR / "README.md").read_text(encoding="utf-8")
    assert "/home/tester" not in readme
    assert "wharttest-plugins" not in readme
    assert "build.py" not in readme
    assert "从文件安装" not in readme or "不支持" in readme
    assert "bundled-plugins/voice-input" in readme
    assert "WHARTTEST_BUNDLED_PLUGINS_DIR" in readme
    assert "plugin.edit" in readme


# ---------------------------------------------------------------------------
# Multi-mirror ModelScope/HF/GitHub fallback, stream error resilience & SHA-256 verification
# ---------------------------------------------------------------------------
class _FakeStreamResponse:
    """In-memory urllib response supporting simulated mid-stream errors and Content-Length."""

    def __init__(
        self,
        chunks: list[bytes | BaseException],
        *,
        content_length: int | None = None,
    ) -> None:
        self._chunks = list(chunks)
        self.headers = {} if content_length is None else {"Content-Length": str(content_length)}

    def read(self, _size: int = -1) -> bytes:
        if not self._chunks:
            return b""
        nxt = self._chunks.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt

    def __enter__(self) -> _FakeStreamResponse:
        return self

    def __exit__(self, *_args: Any) -> None:
        return None


def test_modelscope_mirrors_allowlisted_in_manifest_and_redirect_handler() -> None:
    manifest = yaml.safe_load((VOICE_PLUGIN_DIR / "wharttest.plugin.yaml").read_text(encoding="utf-8"))
    assert "net:outbound:modelscope.cn" in manifest["capabilities"]
    assert len(stt_registry.DEFAULT_SENSEVOICE_MIRRORS) >= 5
    assert stt_registry.DEFAULT_SENSEVOICE_MODEL_URL.startswith("https://modelscope.cn/")

    # Valid ModelScope URLs and CDN subdomains pass; spoofing domains and HTTP fail closed.
    assert (
        stt_registry.validate_model_download_url(stt_registry.DEFAULT_SENSEVOICE_MODEL_URL)
        == stt_registry.DEFAULT_SENSEVOICE_MODEL_URL
    )
    for bad in (
        "http://modelscope.cn/models/a/b",
        "https://evilmodelscope.cn/models/a/b",
    ):
        with pytest.raises(stt_registry.VoiceConfigError):
            stt_registry.validate_model_download_url(bad)

    handler = sensevoice_engine._SafeModelRedirectHandler()
    req = urllib.request.Request(f"{stt_registry.DEFAULT_SENSEVOICE_MODEL_URL}/model.int8.onnx")
    cdn_url = "https://cdn-lfs-cn-1.modelscope.cn/prod/lfs-objects/c7/1f/model.int8.onnx"
    # Patch DNS resolution so this unit test remains 100% offline.
    orig_check = sensevoice_engine.check_resolved_host_safe
    sensevoice_engine.check_resolved_host_safe = lambda *_a, **_kw: None  # type: ignore[assignment]
    try:
        redirected = handler.redirect_request(req, None, 302, "Found", {}, cdn_url)
        assert redirected is not None
        assert redirected.full_url == cdn_url
    finally:
        sensevoice_engine.check_resolved_host_safe = orig_check


def test_multi_mirror_fallback_handles_ssl_eof_incomplete_read_and_checksum_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    valid_tokens = b"<unk> 0\n<s> 1\n"
    valid_model = b"ONNX-INT8-VALID-BYTES"
    monkeypatch.setitem(
        stt_registry.DEFAULT_SENSEVOICE_FILE_SHA256,
        "tokens.txt",
        hashlib.sha256(valid_tokens).hexdigest(),
    )
    monkeypatch.setitem(
        stt_registry.DEFAULT_SENSEVOICE_FILE_SHA256,
        "model.int8.onnx",
        hashlib.sha256(valid_model).hexdigest(),
    )

    mirrors = stt_registry.DEFAULT_SENSEVOICE_MIRRORS
    assert len(mirrors) >= 5
    calls: list[str] = []

    def _fake_open(req: urllib.request.Request, timeout: float = 30) -> _FakeStreamResponse:
        url = req.full_url
        calls.append(url)
        if url.startswith(mirrors[0]):
            # Mirror 0: mid-stream SSL EOF (previously misclassified as local disk OSError)
            return _FakeStreamResponse([b"partial", ssl.SSLEOFError("EOF occurred in violation of protocol")])
        if url.startswith(mirrors[1]):
            # Mirror 1: mid-stream IncompleteRead (previously escaped fallback loop completely)
            return _FakeStreamResponse([http.client.IncompleteRead(b"part", 100)])
        if url.startswith(mirrors[2]):
            # Mirror 2: truncated body vs declared Content-Length
            return _FakeStreamResponse([b"short"], content_length=999)
        if url.startswith(mirrors[3]):
            # Mirror 3 (archive): tampered tokens inside archive fails SHA-256 verification
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:bz2") as tf:
                for name, data in (("sv/tokens.txt", b"TAMPERED"), ("sv/model.int8.onnx", valid_model)):
                    ti = tarfile.TarInfo(name=name)
                    ti.size = len(data)
                    tf.addfile(ti, io.BytesIO(data))
            payload = buf.getvalue()
            return _FakeStreamResponse([payload], content_length=len(payload))
        # Mirror 4: valid files matching pinned SHA-256
        if url.endswith("/tokens.txt"):
            return _FakeStreamResponse([valid_tokens], content_length=len(valid_tokens))
        return _FakeStreamResponse([valid_model], content_length=len(valid_model))

    mgr = sensevoice_engine.ModelDownloadManager(
        tmp_path / "models",
        opener=_fake_open,
        verify_checksums=True,
    )
    mgr._run_download(list(mirrors))
    st = mgr.status()
    assert st["state"] == "ready", st
    assert (tmp_path / "models" / "sensevoice-int8" / "tokens.txt").read_bytes() == valid_tokens
    assert (tmp_path / "models" / "sensevoice-int8" / "model.int8.onnx").read_bytes() == valid_model
    # Confirmed all 5 mirrors were tried in order until mirror 4 succeeded.
    for m in mirrors:
        assert any(c.startswith(m) for c in calls), f"Mirror not attempted: {m}"


def test_multi_mirror_all_failed_reports_per_host_errors(tmp_path: Path) -> None:
    def _always_fail(req: urllib.request.Request, timeout: float = 30) -> Any:
        url = req.full_url
        if "modelscope.cn" in url:
            raise urllib.error.HTTPError(url, 502, "Bad Gateway", {}, None)
        if "hf-mirror.com" in url:
            raise urllib.error.URLError("Name or service not known")
        if "github.com" in url:
            raise TimeoutError("timed out")
        raise ssl.SSLEOFError("EOF occurred in violation of protocol")

    mgr = sensevoice_engine.ModelDownloadManager(
        tmp_path / "models",
        opener=_always_fail,
        verify_checksums=True,
    )
    mgr._run_download(list(stt_registry.DEFAULT_SENSEVOICE_MIRRORS))
    st = mgr.status()
    assert st["state"] == "error"
    assert "modelscope.cn: HTTP 502" in st["error"]
    assert "hf-mirror.com" in st["error"]
    assert "github.com" in st["error"]
    assert "huggingface.co" in st["error"]
