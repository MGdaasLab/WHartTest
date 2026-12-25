"""插件安装流水线加固回归：未签名升级策略 / tar 放大 / 版本替换原子性 / options 权限。"""

from __future__ import annotations

import io
import json
import os
import tarfile
import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_local_plugin_install import _attach_signature, _trusted_signing_key
from wharttest_contracts import RoleRecord
from wharttest_server import plugin_packages
from wharttest_server.app import create_app
from wharttest_server.plugin_packages import (
    cleanup_orphan_rollback_dirs,
    commit_replaced_version,
    extract_and_validate_plugin_package,
    restore_replaced_version,
    write_local_package_meta,
)
from wharttest_server.runtime import PlatformRuntime

REPO_ROOT = Path(__file__).resolve().parents[1]
T1_WORKER_SRC = (REPO_ROOT / "tests" / "fixtures" / "t1_jsonrpc_worker.py").read_bytes()


def _make_tgz(files: dict[str, bytes | str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for path, content in files.items():
            raw = content.encode("utf-8") if isinstance(content, str) else content
            info = tarfile.TarInfo(name=path)
            info.size = len(raw)
            tf.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


def _make_zip(files: dict[str, bytes | str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path, content in files.items():
            raw = content.encode("utf-8") if isinstance(content, str) else content
            zf.writestr(path, raw)
    return buf.getvalue()


def _t1_manifest(plugin_id: str, *, version: str = "1.0.0", permissions: str = "") -> str:
    return f"""manifestVersion: 1
id: {plugin_id}
name: T1 RPC Worker
version: {version}
apiVersion: "1.x"
kind: integration
tier: T1
distribution: source
source:
  repo: https://github.com/acme/t1worker
  ref: v{version}
  lockfile: uv.lock
  build: dockerfile
  license: MIT
  checksum: sha256:abcdef123456
entry:
  transport: stdio
  command:
    - python
    - -u
    - worker.py
provides:
  - defect.sync
permissions:{permissions}
capabilities:
  - net:outbound:example.com
data:
  class: none
"""


def _leftover_transient_dirs(plugins_root: Path) -> list[str]:
    if not plugins_root.is_dir():
        return []
    return [
        str(path.relative_to(plugins_root))
        for path in plugins_root.rglob("*")
        if path.name.startswith(".rollback-") or path.name.startswith(".staging-")
    ]


def _upload(client: TestClient, filename: str, archive: bytes):
    return client.post(
        "/api/v1/plugins/install-offline",
        files={"file": (filename, archive, "application/gzip")},
    )


def test_unsigned_same_version_reupload_disables_previously_enabled_plugin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    priv_pem, key_id = _trusted_signing_key(monkeypatch)

    # 1) Signed T1 plugin downgraded to an unsigned archive must be disabled and emit downgrade event.
    signed_pid = "com.acme.t1signeddown"
    base_manifest = _t1_manifest(signed_pid, permissions="\n  - project.write")
    signed_manifest = (
        base_manifest
        + f"""signature:
  algo: ed25519
  keyId: {key_id}
  files: wharttest.plugin.sig
"""
    )
    signed_archive = _make_tgz(
        _attach_signature(
            {"wharttest.plugin.yaml": signed_manifest, "worker.py": T1_WORKER_SRC},
            private_key_pem=priv_pem,
            key_id=key_id,
        )
    )
    unsigned_downgrade = _make_tgz(
        {"wharttest.plugin.yaml": base_manifest, "worker.py": T1_WORKER_SRC}
    )
    plugins_root = tmp_path / "storage" / "plugins"
    version_dir = plugins_root / signed_pid / "versions" / "1.0.0"
    meta_path = plugins_root / signed_pid / "meta.json"

    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        first_signed = _upload(client, "t1signeddown-1.0.0.tar.gz", signed_archive)
        assert first_signed.status_code == 200, first_signed.text
        assert first_signed.json()["unsigned"] is False
        assert client.post(f"/api/v1/plugins/{signed_pid}/enable").status_code == 200
        assert client.post(f"/api/v1/x/{signed_pid}/sync", json={"project": "DEMO"}).status_code == 200

        downgraded = _upload(client, "t1signeddown-1.0.0.tar.gz", unsigned_downgrade)
        assert downgraded.status_code == 200, downgraded.text
        payload = downgraded.json()
        assert payload["upgraded"] is True
        assert payload["unsigned"] is True
        assert payload["enabled"] is False
        assert payload["unsignedUpgrade"] is True
        assert payload["unsignedActivated"] is False
        assert rt.market_state[signed_pid]["enabled"] is False
        assert rt.market_state[signed_pid]["unsigned"] is True
        assert rt.installed_packages[signed_pid]["enabled"] is False
        assert client.post(f"/api/v1/x/{signed_pid}/sync", json={"project": "DEMO"}).status_code == 404
        assert (version_dir / "worker.py").is_file()
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert meta["activeVersion"] == "1.0.0"
        assert meta["enabled"] is False
        assert meta["signed"] is False
        assert any(
            event.get("event") == "plugin.unsigned_upgrade_disabled"
            and event.get("plugin") == signed_pid
            and event.get("version") == "1.0.0"
            for event in rt.events
        )
        installed_events = [
            record
            for record in rt.core.outbox.records
            if record.envelope.type == "plugin.installed"
            and record.envelope.payload.get("pluginId") == signed_pid
        ]
        assert installed_events
        assert installed_events[-1].envelope.payload["reason"] == "installed_disabled_unsigned"

        # 2) Already-enabled unsigned source T1 upgraded with an unsigned package keeps active state.
        unsigned_pid = "com.acme.t1unsigned"
        unsigned_manifest = _t1_manifest(unsigned_pid, permissions="\n  - project.write")
        unsigned_v1 = _make_tgz({"wharttest.plugin.yaml": unsigned_manifest, "worker.py": T1_WORKER_SRC})
        unsigned_v2 = _make_tgz(
            {
                "wharttest.plugin.yaml": _t1_manifest(
                    unsigned_pid, version="1.1.0", permissions="\n  - project.write"
                ),
                "worker.py": T1_WORKER_SRC,
            }
        )
        first = _upload(client, "t1unsigned-1.0.0.tar.gz", unsigned_v1)
        assert first.status_code == 200, first.text
        first_body = first.json()
        assert first_body["enabled"] is False  # 未签名首次安装仍默认停用
        assert first_body["unsignedUpgrade"] is False
        assert first_body["unsignedActivated"] is False

        assert client.post(f"/api/v1/plugins/{unsigned_pid}/enable").status_code == 200
        assert rt.market_state[unsigned_pid]["enabled"] is True
        assert client.post(f"/api/v1/x/{unsigned_pid}/sync", json={"project": "DEMO"}).status_code == 200

        kept = _upload(client, "t1unsigned-1.1.0.tar.gz", unsigned_v2)
        assert kept.status_code == 200, kept.text
        kept_body = kept.json()
        assert kept_body["upgraded"] is True
        assert kept_body["unsigned"] is True
        assert kept_body["enabled"] is True
        assert kept_body["unsignedUpgrade"] is True
        assert kept_body["unsignedActivated"] is True
        assert rt.market_state[unsigned_pid]["enabled"] is True
        assert rt.installed_packages[unsigned_pid]["enabled"] is True
        assert client.post(f"/api/v1/x/{unsigned_pid}/sync", json={"project": "DEMO"}).status_code == 200
        assert any(
            event.get("event") == "plugin.unsigned_upgrade_kept_enabled"
            and event.get("plugin") == unsigned_pid
            and event.get("version") == "1.1.0"
            for event in rt.events
        )
        assert any(
            ev.action == f"plugin.install.unsigned_upgrade_kept_enabled {unsigned_pid}"
            and ev.decision == "allow"
            for ev in rt.core.audit.list_events()
        )

    assert _leftover_transient_dirs(plugins_root) == []


def test_tar_and_zip_extraction_amplification_aborted_before_scan_and_disk_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setattr(plugin_packages, "MAX_PLUGIN_UNCOMPRESSED_BYTES", 1024 * 1024)

    def _forbidden_getmembers(self):  # noqa: ANN001 - 证明 tar 分支不再一次性解压到底
        raise AssertionError("safe_extract_archive 不得调用 TarFile.getmembers()")

    monkeypatch.setattr(tarfile.TarFile, "getmembers", _forbidden_getmembers)

    plugin_id = "com.acme.tarbomb"
    big = b"\0" * (8 * 1024 * 1024)  # 8MB 高压缩比数据，压缩后仅数十 KB
    tar_archive = _make_tgz(
        {
            "wharttest.plugin.yaml": _t1_manifest(plugin_id),
            "worker.py": T1_WORKER_SRC,
            "assets/blob.bin": big,
        }
    )
    assert len(tar_archive) < 1024 * 1024

    zip_archive = _make_zip(
        {
            "wharttest.plugin.yaml": _t1_manifest(plugin_id),
            "worker.py": T1_WORKER_SRC,
            "assets/blob.bin": big,
        }
    )

    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        for filename, archive in (("tarbomb-1.0.0.tar.gz", tar_archive), ("tarbomb-1.0.0.zip", zip_archive)):
            resp = client.post(
                "/api/v1/plugins/install-offline",
                files={"file": (filename, archive, "application/octet-stream")},
            )
            assert resp.status_code == 400, (filename, resp.text)
            assert resp.json()["code"] in {
                "offline_package_unsafe_archive",
                "offline_package_too_large",
            }, (filename, resp.text)

    plugins_root = tmp_path / "storage" / "plugins"
    assert _leftover_transient_dirs(plugins_root) == []
    assert not (plugins_root / plugin_id).exists()
    assert not any(p.is_file() for p in plugins_root.rglob("*"))


def test_same_version_replacement_meta_failure_restores_previous_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    plugins_root = tmp_path / "storage" / "plugins"
    plugin_id = "com.acme.atomic"
    rt = PlatformRuntime()

    old_archive = _make_tgz({"wharttest.plugin.yaml": _t1_manifest(plugin_id, permissions="\n  - project.write"), "worker.py": T1_WORKER_SRC})
    new_archive = _make_tgz(
        {"wharttest.plugin.yaml": _t1_manifest(plugin_id, permissions="\n  - project.write"), "worker.py": b"# v2\n" + T1_WORKER_SRC}
    )

    first = extract_and_validate_plugin_package(
        plugins_root, "atomic-1.0.0.tar.gz", old_archive,
        loader=rt.loader,
        builtin_plugin_ids=rt.builtin_plugin_ids,
    )
    commit_replaced_version(first["rollback"])
    version_dir = plugins_root / plugin_id / "versions" / "1.0.0"
    meta_path = plugins_root / plugin_id / "meta.json"
    # runtime 在成功路径写唯一一次 meta（解压阶段不写）；这里模拟该写入作为旧状态。
    write_local_package_meta(
        plugins_root, plugin_id, dict(first["meta"]), enabled=False, versions=["1.0.0"]
    )
    old_worker = (version_dir / "worker.py").read_bytes()
    old_meta = meta_path.read_bytes()

    # 解压 / 换目录阶段不再写 meta.json（写入统一由 runtime 在按插件锁 + self.lock 内完成，
    # 避免与 enable/disable/rollback 的读-改-写竞争）：重传后 meta 必须一字未动。
    extracted = extract_and_validate_plugin_package(
        plugins_root, "atomic-1.0.0.tar.gz", new_archive,
        loader=rt.loader,
        builtin_plugin_ids=rt.builtin_plugin_ids,
    )
    assert meta_path.read_bytes() == old_meta
    assert json.loads(meta_path.read_text(encoding="utf-8"))["activeVersion"] == "1.0.0"
    assert extracted["meta"]["versions"] == ["1.0.0"]
    assert extracted["rollback"] is not None
    # 新版本目录已就位，旧目录被保存在 .rollback-* 里等调用方确认
    assert (version_dir / "worker.py").read_bytes() != old_worker
    restore_replaced_version(plugins_root, plugin_id, "1.0.0", extracted["rollback"])
    assert (version_dir / "worker.py").read_bytes() == old_worker
    assert _leftover_transient_dirs(plugins_root) == []


def test_cleanup_orphan_rollback_dirs_removes_leftovers(tmp_path: Path) -> None:
    plugins_root = tmp_path / "plugins"
    plugin_root = plugins_root / "com.acme.orphan"
    orphan_rollback = plugin_root / "versions" / ".rollback-1.0.0-abc123"
    orphan_rollback.mkdir(parents=True)
    (orphan_rollback / "worker.py").write_text("old", encoding="utf-8")
    orphan_staging = plugins_root / ".staging-deadbeef"
    orphan_staging.mkdir(parents=True)
    (orphan_staging / "extracted").mkdir()
    live_version = plugin_root / "versions" / "1.0.0"
    live_version.mkdir()
    (live_version / "worker.py").write_text("live", encoding="utf-8")

    # 只有「超过 min_age_seconds 且拿得到该插件安装锁」的残留才会被清理：
    # 1 小时内的 staging / rollback 可能是别的副本正在安装，绝不能删。
    assert cleanup_orphan_rollback_dirs(plugins_root) == []
    stale = time.time() - 7200
    os.utime(orphan_rollback, (stale, stale))
    os.utime(orphan_staging, (stale, stale))

    removed = cleanup_orphan_rollback_dirs(plugins_root)
    assert not orphan_rollback.exists()
    assert not orphan_staging.exists()
    assert live_version.is_dir()
    assert (live_version / "worker.py").read_text(encoding="utf-8") == "live"
    assert any(".rollback-" in item for item in removed)

    # 幂等，且对不存在的根目录不抛错。
    assert cleanup_orphan_rollback_dirs(plugins_root) == []
    assert cleanup_orphan_rollback_dirs(tmp_path / "missing") == []


def test_project_policy_options_requires_member_or_policy_manage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    rt = PlatformRuntime()
    app = create_app(rt)

    rt.core.identity._roles["viewer_only"] = RoleRecord(
        id="viewer_only",
        code="viewer_only",
        name="Viewer Only",
        role_type="自定义",
        permissions=["project.view"],
    )
    rt.core.identity._roles["member_only"] = RoleRecord(
        id="member_only",
        code="member_only",
        name="Member Only",
        role_type="自定义",
        permissions=["project.view", "project.member.manage"],
    )

    with TestClient(app) as client:
        assert client.get("/api/v1/projects/options").status_code == 200

        assert client.post("/api/role", json={"role": "viewer_only"}).status_code == 200
        denied = client.get("/api/v1/projects/options")
        assert denied.status_code == 403, denied.text
        assert denied.json()["code"] == "permission_denied"

        assert client.post("/api/role", json={"role": "member_only"}).status_code == 200
        assert client.get("/api/v1/projects/options").status_code == 200

        assert client.post("/api/role", json={"role": "admin"}).status_code == 200
        assert client.get("/api/v1/projects/options").status_code == 200
