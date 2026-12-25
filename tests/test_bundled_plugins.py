"""Tests for deployment-bundled plugins (`bundled-plugins/` and `WHARTTEST_BUNDLED_PLUGINS_DIR`)."""

from __future__ import annotations

import io
import os
import shutil
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from wharttest_server.app import create_app
from wharttest_server.plugin_packages import bundled as bundled_mod
from wharttest_server.runtime import PlatformRuntime


def _worker_source(tag: str) -> str:
    return f"""import json
import sys

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    m = req.get("method")
    p = req.get("params") or {{}}
    if m == "hello":
        print(json.dumps({{"jsonrpc": "2.0", "id": req["id"], "result": {{"status": "accept", "pluginVersion": {tag!r}, "methods": ["hello", "health", "invoke", "shutdown"]}}}}), flush=True)
    elif m == "health":
        print(json.dumps({{"jsonrpc": "2.0", "id": req["id"], "result": {{"ok": True}}}}), flush=True)
    elif m == "invoke":
        print(json.dumps({{"jsonrpc": "2.0", "id": req["id"], "result": {{"ok": True, "tag": {tag!r}, "action": p.get("action")}}}}), flush=True)
    elif m == "shutdown":
        print(json.dumps({{"jsonrpc": "2.0", "id": req["id"], "result": {{"ok": True}}}}), flush=True)
        break
"""


def _plugin_files(
    plugin_id: str,
    *,
    name: str = "Bundled Test Plugin",
    version: str = "0.1.0",
    tag: str = "v1",
    tier: str = "T1",
    kind: str = "integration",
    distribution: str = "source",
    with_ui: bool = True,
) -> dict[str, bytes]:
    manifest = f"""manifestVersion: 1
id: {plugin_id}
name: {name}
version: {version}
apiVersion: "1.x"
kind: {kind}
tier: {tier}
distribution: {distribution}
description: Pre-installed bundled test plugin {version}
permissions:
  - project.view
data:
  class: none
requires:
  python: ">=3.12"
  platform: ">=3.0 <4"
"""
    if distribution == "source":
        manifest += f"""source:
  repo: https://github.com/example/bundled
  ref: v{version}
  lockfile: uv.lock
  build: source
  license: Apache-2.0
  checksum: sha256:0000
"""
    if tier == "T1":
        manifest += """entry:
  transport: jsonrpc
  command: ["python", "-u", "worker.py"]
"""
    if with_ui:
        manifest += f"""client:
  runtime: iframe
  entry: ui/index.html
  sdk: "^2.0"
  slots:
    - slot: page.route
      id: {plugin_id}.page
      label: {name}
      path: /bundled-test
      permission: project.view
      contract: page.route@1
"""
    files: dict[str, bytes] = {
        "wharttest.plugin.yaml": manifest.encode("utf-8"),
    }
    if tier == "T1":
        files["worker.py"] = _worker_source(tag).encode("utf-8")
    if with_ui:
        files["ui/index.html"] = (
            f"<!doctype html><html><body><h1>{name} {tag}</h1></body></html>".encode()
        )
    return files


def _write_plugin_dir(target_dir: Path, files: dict[str, bytes]) -> Path:
    target_dir.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        dst = target_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(content)
    return target_dir


def _build_zip_bytes(prefix: str, files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel, content in files.items():
            path = f"{prefix}/{rel}" if prefix else rel
            zf.writestr(path, content)
    return buf.getvalue()


def _write_tgz_file(dest: Path, prefix: str, files: dict[str, bytes]) -> Path:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel, content in files.items():
            path = f"{prefix}/{rel}" if prefix else rel
            info = tarfile.TarInfo(name=path)
            info.size = len(content)
            tf.addfile(info, io.BytesIO(content))
    dest.write_bytes(buf.getvalue())
    return dest


def test_bundled_source_directory_default_disabled_enable_disable_and_assets_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))

    plugins_dir = tmp_path / "plugins"
    bundled_dir = tmp_path / "bundled-plugins"
    pid = "com.example.bundled-dir"
    _write_plugin_dir(bundled_dir / "hello-dir", _plugin_files(pid, name="Bundled Dir", tag="dir-v1"))

    rt = PlatformRuntime(plugins_dir=plugins_dir, bundled_plugins_dir=bundled_dir)
    assert pid in rt.bundled_plugin_ids

    with TestClient(create_app(rt)) as client:
        market = client.get("/api/v1/market/plugins?view=market")
        assert market.status_code == 200, market.text
        items = {item["pluginId"]: item for item in market.json()["items"]}
        assert pid in items
        card = items[pid]
        assert card["installed"] is True
        assert card["enabled"] is True
        assert card["defaultInstalled"] is True
        assert card["bundled"] is True
        assert card["canUninstall"] is False
        assert card["status"] == "installed"

        installed_view = client.get("/api/v1/market/plugins?view=installed")
        assert installed_view.status_code == 200
        assert any(item["pluginId"] == pid for item in installed_view.json()["items"])

        detail = client.get(f"/api/v1/plugins/{pid}/detail")
        assert detail.status_code == 200, detail.text
        detail_json = detail.json()
        assert detail_json["installed"] is True
        assert detail_json["enabled"] is True
        assert detail_json["bundled"] is True
        assert detail_json["canUninstall"] is False

        # Default enabled: asset route and T1 HTTP dispatch are active right after startup.
        asset = client.get(f"/api/v1/plugin-assets/{pid}/0.1.0/ui/index.html")
        assert asset.status_code == 200, asset.text
        assert "dir-v1" in asset.text

        rpc = client.get(f"/api/v1/x/{pid}/ping")
        assert rpc.status_code == 200, rpc.text
        assert rpc.json()["tag"] == "dir-v1"

        # Disable stops the plugin cleanly and remains toggleable.
        dis = client.post(f"/api/v1/plugins/{pid}/disable")
        assert dis.status_code == 200, dis.text
        assert dis.json()["state"] == "disabled"
        assert client.get(f"/api/v1/plugin-assets/{pid}/0.1.0/ui/index.html").status_code == 404
        assert client.get(f"/api/v1/x/{pid}/ping").status_code != 200

        # Re-enable succeeds and reactivates T1 worker + T2 static assets.
        en = client.post(f"/api/v1/plugins/{pid}/enable")
        assert en.status_code == 200, en.text
        assert en.json()["state"] == "active"
        assert client.get(f"/api/v1/plugin-assets/{pid}/0.1.0/ui/index.html").status_code == 200


def test_bundled_archives_zip_and_tgz_and_fast_path_no_rewrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))

    plugins_dir = tmp_path / "plugins"
    bundled_dir = tmp_path / "bundled-plugins"
    bundled_dir.mkdir(parents=True, exist_ok=True)

    zip_pid = "com.example.bundled-zip"
    tgz_pid = "com.example.bundled-tgz"
    (bundled_dir / "bundled-zip-0.1.0.zip").write_bytes(
        _build_zip_bytes("zplug", _plugin_files(zip_pid, name="Bundled Zip", tag="zip-v1"))
    )
    _write_tgz_file(
        bundled_dir / "bundled-tgz-0.1.0.tar.gz",
        "tplug",
        _plugin_files(tgz_pid, name="Bundled TGZ", tag="tgz-v1"),
    )

    rt1 = PlatformRuntime(plugins_dir=plugins_dir, bundled_plugins_dir=bundled_dir)
    with TestClient(create_app(rt1)) as client1:
        items = {item["pluginId"]: item for item in client1.get("/api/v1/market/plugins").json()["items"]}
        assert items[zip_pid]["installed"] is True
        assert items[zip_pid]["enabled"] is True
        assert items[zip_pid]["bundled"] is True
        assert items[zip_pid]["canUninstall"] is False
        assert items[tgz_pid]["installed"] is True
        assert items[tgz_pid]["enabled"] is True
        assert items[tgz_pid]["bundled"] is True
        assert items[tgz_pid]["canUninstall"] is False

    # Restart with identical bundled dir: fast-path must skip re-extraction completely.
    def _fail_reextract(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("unchanged bundled archive should hit fast-path without re-extracting")

    monkeypatch.setattr(bundled_mod, "extract_and_validate_plugin_package", _fail_reextract)
    rt2 = PlatformRuntime(plugins_dir=plugins_dir, bundled_plugins_dir=bundled_dir)
    assert zip_pid in rt2.bundled_plugin_ids
    assert tgz_pid in rt2.bundled_plugin_ids
    with TestClient(create_app(rt2)) as client2:
        items2 = {item["pluginId"]: item for item in client2.get("/api/v1/market/plugins").json()["items"]}
        assert items2[zip_pid]["enabled"] is True
        assert items2[tgz_pid]["enabled"] is True


def test_bundled_restart_preserves_enabled_disabled_and_upgrades(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))

    plugins_dir = tmp_path / "plugins"
    bundled_dir = tmp_path / "bundled-plugins"
    bundled_dir.mkdir(parents=True, exist_ok=True)

    dir_pid = "com.example.upgrade-dir"
    zip_pid = "com.example.upgrade-zip"
    untouched_pid = "com.example.untouched"

    _write_plugin_dir(bundled_dir / "up-dir", _plugin_files(dir_pid, version="0.1.0", tag="dir-010"))
    (bundled_dir / "up-zip.zip").write_bytes(
        _build_zip_bytes("uz", _plugin_files(zip_pid, version="0.1.0", tag="zip-010"))
    )
    _write_plugin_dir(
        bundled_dir / "untouched", _plugin_files(untouched_pid, version="0.1.0", tag="untouched-010")
    )

    rt1 = PlatformRuntime(plugins_dir=plugins_dir, bundled_plugins_dir=bundled_dir)
    with TestClient(create_app(rt1)) as client1:
        assert client1.post(f"/api/v1/plugins/{dir_pid}/enable").status_code == 200
        assert client1.post(f"/api/v1/plugins/{zip_pid}/enable").status_code == 200
        assert client1.post(f"/api/v1/plugins/{zip_pid}/disable").status_code == 200

    # Restart 2 without changes preserves user's enabled/disabled choices.
    rt2 = PlatformRuntime(plugins_dir=plugins_dir, bundled_plugins_dir=bundled_dir)
    with TestClient(create_app(rt2)) as client2:
        items2 = {item["pluginId"]: item for item in client2.get("/api/v1/market/plugins").json()["items"]}
        assert items2[dir_pid]["enabled"] is True
        assert items2[zip_pid]["enabled"] is False
        assert items2[untouched_pid]["enabled"] is True

    # Simulate bundled upgrade: bump dir & zip to 0.2.0, plus in-place content update on same version.
    shutil.rmtree(bundled_dir / "up-dir")
    _write_plugin_dir(bundled_dir / "up-dir", _plugin_files(dir_pid, version="0.2.0", tag="dir-020"))
    (bundled_dir / "up-zip.zip").write_bytes(
        _build_zip_bytes("uz", _plugin_files(zip_pid, version="0.2.0", tag="zip-020"))
    )
    shutil.rmtree(bundled_dir / "untouched")
    _write_plugin_dir(
        bundled_dir / "untouched", _plugin_files(untouched_pid, version="0.1.0", tag="untouched-rebuilt")
    )

    rt3 = PlatformRuntime(plugins_dir=plugins_dir, bundled_plugins_dir=bundled_dir)
    # Also verify stale DB snapshot fields are overridden when _sync_bundled_plugins_from_dir runs.
    rt3.installed_packages[dir_pid]["activeVersion"] = "0.1.0"
    rt3.market_state[dir_pid]["version"] = "0.1.0"
    rt3._sync_bundled_plugins_from_dir()
    assert rt3.installed_packages[dir_pid]["activeVersion"] == "0.2.0"
    assert rt3.market_state[dir_pid]["version"] == "0.2.0"

    with TestClient(create_app(rt3)) as client3:
        items3 = {item["pluginId"]: item for item in client3.get("/api/v1/market/plugins").json()["items"]}
        assert items3[dir_pid]["version"] == "0.2.0"
        assert items3[dir_pid]["latest"] == "0.2.0"
        assert items3[dir_pid]["enabled"] is True
        assert items3[zip_pid]["version"] == "0.2.0"
        assert items3[zip_pid]["enabled"] is False
        assert items3[untouched_pid]["enabled"] is True

        rpc = client3.get(f"/api/v1/x/{dir_pid}/ping")
        assert rpc.status_code == 200, rpc.text
        assert rpc.json()["tag"] == "dir-020"


def test_bundled_hard_protections_uninstall_offline_overwrite_batch_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))

    plugins_dir = tmp_path / "plugins"
    bundled_dir = tmp_path / "bundled-plugins"
    pid = "com.example.protected-bundled"
    _write_plugin_dir(bundled_dir / "prot", _plugin_files(pid, version="0.1.0", tag="prot"))

    rt = PlatformRuntime(plugins_dir=plugins_dir, bundled_plugins_dir=bundled_dir)
    with TestClient(create_app(rt)) as client:
        assert client.post(f"/api/v1/plugins/{pid}/enable").status_code == 200

        for retention in ("keep", "purge"):
            resp = client.post(f"/api/v1/plugins/{pid}/uninstall", json={"retention": retention})
            assert resp.status_code == 400, resp.text
            assert resp.json()["code"] == "bundled_uninstall_forbidden"

        delete_resp = client.delete(f"/api/v1/plugins/{pid}")
        assert delete_resp.status_code == 400, delete_resp.text
        assert delete_resp.json()["code"] == "bundled_uninstall_forbidden"

        batch_uninstall = client.post(
            "/api/v1/plugins/batch",
            json={"action": "uninstall", "pluginIds": [pid], "retention": "purge"},
        )
        assert batch_uninstall.status_code == 400, batch_uninstall.text
        assert batch_uninstall.json()["code"] == "bundled_uninstall_forbidden"

        # Active plugin & version directory remain intact after rejected uninstall attempts.
        assert client.get(f"/api/v1/x/{pid}/ping").status_code == 200
        assert (plugins_dir / pid / "versions" / "0.1.0" / "worker.py").is_file()

        # Batch disable / enable work normally for bundled plugins.
        batch_dis = client.post(
            "/api/v1/plugins/batch", json={"action": "disable", "pluginIds": [pid]}
        )
        assert batch_dis.status_code == 200 and batch_dis.json()["ok"] is True
        batch_en = client.post(
            "/api/v1/plugins/batch", json={"action": "enable", "pluginIds": [pid]}
        )
        assert batch_en.status_code == 200 and batch_en.json()["ok"] is True

        # Offline multipart, offline JSON, and deprecated install API must not overwrite bundled plugins.
        override_zip = _build_zip_bytes("ov", _plugin_files(pid, version="9.9.9", tag="override"))
        up_multi = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("override.zip", override_zip, "application/zip")},
        )
        assert up_multi.status_code == 409, up_multi.text
        assert up_multi.json()["code"] == "bundled_plugin_protected"

        up_json = client.post(
            "/api/v1/plugins/install-offline",
            json={"filename": "override.zip", "pluginId": pid, "version": "9.9.9"},
        )
        assert up_json.status_code == 409, up_json.text
        assert up_json.json()["code"] == "bundled_plugin_protected"

        up_old = client.post(
            "/api/v1/plugins/install",
            json={"pluginId": pid, "version": "9.9.9", "packageUrl": "https://example.com/a.zip"},
        )
        assert up_old.status_code == 409, up_old.text
        assert up_old.json()["code"] == "bundled_plugin_protected"

        # Online rollback is forbidden for bundled plugins.
        rb = client.post(f"/api/v1/plugins/{pid}/rollback", json={})
        assert rb.status_code == 400, rb.text
        assert rb.json()["code"] == "bundled_rollback_forbidden"


def test_bundled_security_isolation_duplicates_and_removal_allows_uninstall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))

    plugins_dir = tmp_path / "plugins"
    bundled_dir = tmp_path / "bundled-plugins"
    bundled_dir.mkdir(parents=True, exist_ok=True)

    # Non-plugin top-level docs & ignorable entries
    (bundled_dir / "README.md").write_text("# bundled docs\n", encoding="utf-8")
    (bundled_dir / "ignored.txt").write_text("ignore", encoding="utf-8")

    # 1. Symlink inside source dir -> skipped
    evil_sym = _write_plugin_dir(
        bundled_dir / "01-symlink-evil",
        _plugin_files("com.acme.symevil", version="1.0.0", tag="evil"),
    )
    os.symlink("/etc/passwd", evil_sym / "leak.txt")

    # 2. Core kind -> skipped
    _write_plugin_dir(
        bundled_dir / "02-core-evil",
        _plugin_files("com.acme.coreevil", kind="core", version="1.0.0", tag="core"),
    )

    # 3. Source distribution in T0 -> skipped
    _write_plugin_dir(
        bundled_dir / "03-t0-source-evil",
        _plugin_files("com.acme.t0evil", tier="T0", distribution="source", version="1.0.0", tag="t0"),
    )

    # 4. Corrupt zip -> skipped
    (bundled_dir / "04-corrupt.zip").write_bytes(b"not-a-valid-zip-archive")

    # 5 & 6. Duplicate pluginId: sorted order puts 05-dup before 06-dup.zip -> first wins
    dup_pid = "com.acme.dup"
    _write_plugin_dir(
        bundled_dir / "05-dup-first",
        _plugin_files(dup_pid, name="First Winner", version="1.0.0", tag="first"),
    )
    (bundled_dir / "06-dup-second.zip").write_bytes(
        _build_zip_bytes("dup2", _plugin_files(dup_pid, name="Second Loser", version="2.0.0", tag="second"))
    )

    # 7. Valid sibling plugin
    other_pid = "com.acme.other"
    _write_plugin_dir(
        bundled_dir / "07-other",
        _plugin_files(other_pid, name="Other Valid", version="1.0.0", tag="other"),
    )

    rt1 = PlatformRuntime(plugins_dir=plugins_dir, bundled_plugins_dir=bundled_dir)
    assert dup_pid in rt1.bundled_plugin_ids
    assert other_pid in rt1.bundled_plugin_ids
    for bad in ("com.acme.symevil", "com.acme.coreevil", "com.acme.t0evil"):
        assert bad not in rt1.registry
        assert bad not in rt1.bundled_plugin_ids
    assert rt1.installed_packages[dup_pid]["activeVersion"] == "1.0.0"

    with TestClient(create_app(rt1)) as client1:
        assert client1.post(f"/api/v1/plugins/{dup_pid}/enable").status_code == 200
        assert client1.get(f"/api/v1/x/{dup_pid}/ping").json()["tag"] == "first"

        items1 = {item["pluginId"]: item for item in client1.get("/api/v1/market/plugins").json()["items"]}
        assert items1[other_pid]["bundled"] is True
        assert items1[other_pid]["canUninstall"] is False

    # Removing 07-other from bundled_plugins_dir restores uninstallability after restart.
    shutil.rmtree(bundled_dir / "07-other")
    rt2 = PlatformRuntime(plugins_dir=plugins_dir, bundled_plugins_dir=bundled_dir)
    assert other_pid not in rt2.bundled_plugin_ids
    with TestClient(create_app(rt2)) as client2:
        items2 = {item["pluginId"]: item for item in client2.get("/api/v1/market/plugins").json()["items"]}
        assert items2[other_pid]["bundled"] is False
        assert items2[other_pid]["canUninstall"] is True
        un = client2.post(f"/api/v1/plugins/{other_pid}/uninstall", json={"retention": "purge"})
        assert un.status_code == 200, un.text
        assert un.json()["uninstalled"] is True


def test_bundled_env_override_and_memory_only_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.delenv("WHARTTEST_BUNDLED_PLUGINS_DIR", raising=False)
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage1"))

    rt_isolated = PlatformRuntime()
    assert rt_isolated.bundled_plugins_dir is None

    custom_bundled = tmp_path / "custom-bundled"
    pid = "com.example.env-bundled"
    _write_plugin_dir(custom_bundled / "envplug", _plugin_files(pid, version="1.0.0", tag="env"))
    monkeypatch.setenv("WHARTTEST_BUNDLED_PLUGINS_DIR", str(custom_bundled))
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage2"))

    rt_env = PlatformRuntime()
    assert rt_env.bundled_plugins_dir == custom_bundled.resolve()
    assert pid in rt_env.bundled_plugin_ids
    assert rt_env.installed_packages[pid]["enabled"] is True

    monkeypatch.setenv("WHARTTEST_BUNDLED_PLUGINS_DIR", "none")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage3"))
    rt_disabled = PlatformRuntime()
    assert rt_disabled.bundled_plugins_dir is None


def test_repo_bundled_voice_input_source_dir_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))

    repo_root = Path(__file__).resolve().parents[1]
    bundled_dir = repo_root / "bundled-plugins"
    plugins_dir = tmp_path / "plugins"
    pid = "com.wharttest.voice-input"

    rt = PlatformRuntime(plugins_dir=plugins_dir, bundled_plugins_dir=bundled_dir)
    assert pid in rt.bundled_plugin_ids

    with TestClient(create_app(rt)) as client:
        market = client.get("/api/v1/market/plugins?view=market")
        assert market.status_code == 200, market.text
        items = {item["pluginId"]: item for item in market.json()["items"]}
        assert pid in items
        card = items[pid]
        assert card["installed"] is True
        assert card["enabled"] is True
        assert card["bundled"] is True
        assert card["canUninstall"] is False
        assert card["status"] == "installed"

        un_post = client.post(f"/api/v1/plugins/{pid}/uninstall", json={"retention": "keep"})
        assert un_post.status_code == 400 and un_post.json()["code"] == "bundled_uninstall_forbidden"
        un_del = client.delete(f"/api/v1/plugins/{pid}")
        assert un_del.status_code == 400 and un_del.json()["code"] == "bundled_uninstall_forbidden"

        en = client.post(f"/api/v1/plugins/{pid}/enable")
        assert en.status_code == 200, en.text
        assert en.json()["state"] == "active"

        st = client.get(f"/api/v1/x/{pid}/status")
        assert st.status_code == 200, st.text
        st_data = st.json()
        assert st_data["composer"]["autoSend"] is False
        assert st_data["composer"]["continuous"] is False

        asset = client.get(f"/api/v1/plugin-assets/{pid}/0.1.0/frontend/dist/index.html")
        assert asset.status_code == 200, asset.text

        comp = client.get("/api/ui/composition")
        assert comp.status_code == 200, comp.text
        actions = comp.json()["slots"].get("chat.composer.action") or []
        voice_slot = next((item for item in actions if item["id"] == f"{pid}.composer"), None)
        assert voice_slot is not None
        assert voice_slot["data"]["autoSend"] is False
        assert voice_slot["data"]["continuous"] is False

        dis = client.post(f"/api/v1/plugins/{pid}/disable")
        assert dis.status_code == 200, dis.text
        assert dis.json()["state"] == "disabled"

