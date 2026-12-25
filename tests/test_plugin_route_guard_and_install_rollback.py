"""Regression: plugin HTTP route host-level default permission + same-version reupload rollback."""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from wharttest_contracts import ServiceError
from wharttest_server.app import create_app
from wharttest_server.runtime import PlatformRuntime

pytestmark = pytest.mark.heavy

REPO_ROOT = Path(__file__).resolve().parents[1]
T1_WORKER_SRC = (REPO_ROOT / "tests" / "fixtures" / "t1_jsonrpc_worker.py").read_bytes()

# Exits before the JSON-RPC handshake completes, so activation must fail.
FAILING_WORKER_SRC = b"import sys\n\nsys.exit(1)\n"


def _make_tgz(files: dict[str, bytes | str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for path, content in files.items():
            raw = content.encode("utf-8") if isinstance(content, str) else content
            info = tarfile.TarInfo(name=path)
            info.size = len(raw)
            tf.addfile(info, io.BytesIO(raw))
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


def test_plugin_route_undeclared_permission_denied_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.delenv("WHARTTEST_PLUGIN_ROUTE_FALLBACK_PERMISSION", raising=False)
    plugin_id = "com.acme.t1guard"
    archive = _make_tgz(
        {
            "wharttest.plugin.yaml": _t1_manifest(plugin_id, permissions=" []"),
            "worker.py": T1_WORKER_SRC,
        }
    )

    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        up = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("t1guard-1.0.0.tar.gz", archive, "application/gzip")},
        )
        assert up.status_code == 200, up.text
        assert up.json()["enabled"] is False
        assert client.post(f"/api/v1/plugins/{plugin_id}/enable").status_code == 200

        # Admin (default principal, permissions == {"*"}) must also be denied:
        # an undeclared permission is a plugin configuration defect, not a role issue.
        denied = client.post(f"/api/v1/x/{plugin_id}/sync", json={"project": "DEMO"})
        assert denied.status_code == 403, denied.text
        assert denied.json()["code"] == "plugin_route_permission_undeclared"
        assert any(
            event.get("event") == "plugin.http.denied"
            and event.get("plugin") == plugin_id
            and event.get("reason") == "permission_undeclared"
            for event in rt.events
        )

        # Operator-declared host fallback permission re-opens the route.
        monkeypatch.setenv("WHARTTEST_PLUGIN_ROUTE_FALLBACK_PERMISSION", "project.view")
        allowed = client.post(f"/api/v1/x/{plugin_id}/sync", json={"project": "DEMO"})
        assert allowed.status_code == 200, allowed.text
        assert allowed.json()["source"] == "t1-subprocess"
        assert allowed.json()["synced"] == 3

        # The fallback permission is enforced like any other RBAC point.
        client.post("/api/role", json={"role": "viewer"})
        monkeypatch.setenv("WHARTTEST_PLUGIN_ROUTE_FALLBACK_PERMISSION", "project.write")
        still_denied = client.post(f"/api/v1/x/{plugin_id}/sync", json={"project": "DEMO"})
        assert still_denied.status_code == 403, still_denied.text
        assert still_denied.json()["code"] == "permission_denied"


def test_same_version_reupload_activation_failure_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.delenv("WHARTTEST_PLUGIN_ROUTE_FALLBACK_PERMISSION", raising=False)
    plugin_id = "com.acme.t1rollback"
    manifest = _t1_manifest(plugin_id, permissions="\n  - project.write")
    good_archive = _make_tgz({"wharttest.plugin.yaml": manifest, "worker.py": T1_WORKER_SRC})
    bad_archive = _make_tgz({"wharttest.plugin.yaml": manifest, "worker.py": FAILING_WORKER_SRC})

    plugins_root = tmp_path / "storage" / "plugins"
    version_dir = plugins_root / plugin_id / "versions" / "1.0.0"
    meta_path = plugins_root / plugin_id / "meta.json"

    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        up = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("t1rollback-1.0.0.tar.gz", good_archive, "application/gzip")},
        )
        assert up.status_code == 200, up.text
        assert client.post(f"/api/v1/plugins/{plugin_id}/enable").status_code == 200
        first = client.post(f"/api/v1/x/{plugin_id}/sync", json={"project": "DEMO"})
        assert first.status_code == 200, first.text
        assert first.json()["source"] == "t1-subprocess"
        assert (version_dir / "worker.py").read_bytes() == T1_WORKER_SRC
        assert json.loads(meta_path.read_text(encoding="utf-8"))["activeVersion"] == "1.0.0"

        # Same-version re-upload of a broken package. An unsigned re-upload is no
        # longer activated automatically (so it can never reach the handshake), so the
        # failure is injected one step earlier: the package cannot be loaded from disk.
        # This keeps the regression honest — any failure between "package landed on
        # disk" and "activation finished" must restore package + in-memory state.
        real_load = rt.loader.load_from_directory
        armed = {"fail_next": False}

        def _fail_next_load(*args, **kwargs):
            if armed["fail_next"]:
                armed["fail_next"] = False  # one-shot: the rollback reload must succeed
                raise ServiceError(
                    "plugin_load_failed",
                    "simulated loader failure before activation",
                    http_status=500,
                )
            return real_load(*args, **kwargs)

        monkeypatch.setattr(rt.loader, "load_from_directory", _fail_next_load)
        armed["fail_next"] = True

        failed = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("t1rollback-1.0.0.tar.gz", bad_archive, "application/gzip")},
        )
        assert failed.status_code >= 400, failed.text
        assert failed.json()["code"] == "plugin_load_failed"

        # Disk rolled back to the previous working package and metadata.
        assert (version_dir / "worker.py").read_bytes() == T1_WORKER_SRC
        assert json.loads(meta_path.read_text(encoding="utf-8"))["activeVersion"] == "1.0.0"
        assert rt.market_state[plugin_id]["enabled"] is True
        assert rt.installed_packages[plugin_id]["enabled"] is True
        entry = next(e for e in rt.host.entries if e.id == plugin_id)
        assert entry.state == "active"

        # The rolled-back re-upload must not announce an install: only the initial
        # successful install may have produced a plugin.installed event.
        installed_events = [
            record
            for record in rt.core.outbox.records
            if record.envelope.type == "plugin.installed"
            and record.envelope.payload.get("pluginId") == plugin_id
        ]
        assert len(installed_events) == 1
        assert installed_events[0].dispatched_at is not None

        # Old version still serves requests.
        second = client.post(f"/api/v1/x/{plugin_id}/sync", json={"project": "DEMO"})
        assert second.status_code == 200, second.text
        assert second.json()["source"] == "t1-subprocess"
        assert second.json()["synced"] == 3

        # Rollback audit trail.
        assert any(
            event.action == f"plugin.install.rollback {plugin_id}"
            and event.reason == "activation_failed_rolled_back"
            for event in rt.core.audit.list_events()
        )

    assert _leftover_transient_dirs(plugins_root) == []
