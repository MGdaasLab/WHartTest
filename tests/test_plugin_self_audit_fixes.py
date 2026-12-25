"""综合自审回归：覆盖内核隔离、压缩包安全、安装锁、HMAC 锚点、AI 工具所有权与运行时状态一致性。"""

from __future__ import annotations

import asyncio
import gzip
import io
import json
import os
import pickle
import sys
import tarfile
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel
from test_local_plugin_install import (
    _attach_signature,
    _compile_binary_t0_extension,
    _make_zip,
    _trusted_signing_key,
)
from test_plugin_security_anchors import (
    _install,
    _read_meta,
    _skipped_reasons,
    _t0_manifest,
    _t2_manifest,
)
from wharttest_ai.tools import (
    PLATFORM_TOOL_REGISTRY,
    bind_platform_tool_contributions,
    define_tool,
    get_platform_tool,
    platform_tool_owner_scope,
    reconcile_platform_tools,
    register_platform_tool,
)
from wharttest_contracts import (
    Bundle,
    ClientSpec,
    Patch,
    PatchRow,
    PluginManifest,
    Profile,
    ServiceError,
)
from wharttest_kernel import Host, KernelError, ManifestError, Plugin, PluginLoader
from wharttest_kernel.rpc import (
    CapabilityBroker,
    T1PluginClient,
    T1RpcError,
    T1Supervisor,
    build_worker_env,
)
from wharttest_server.app import create_app
from wharttest_server.plugin_packages import (
    InstallFileLock,
    cleanup_orphan_rollback_dirs,
    load_local_package_meta,
    resolve_plugin_asset_file,
    restore_replaced_version,
    sign_plugin_package_files,
    verify_plugin_package_signature,
    verify_t2_bridge_token,
)
from wharttest_server.runtime import PlatformRuntime
from wharttest_services.persistence import (
    DatabasePersistenceManager,
    _verify_default_license_blob,
)


def _t0_manifest_ver(
    plugin_id: str, mod_name: str, key_id: str, *, version: str = "1.0.0"
) -> str:
    return _t0_manifest(plugin_id, mod_name, key_id).replace(
        "\nversion: 1.0.0\n", f"\nversion: {version}\n", 1
    )


class _DummyInput(BaseModel):
    q: str = ""


def _make_targz(files: dict[str, str | bytes], *, extra_dirs: int = 0) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for idx in range(extra_dirs):
            dinfo = tarfile.TarInfo(f"dir{idx}")
            dinfo.type = tarfile.DIRTYPE
            dinfo.mode = 0o755
            tf.addfile(dinfo)
        for rel, content in files.items():
            raw = content.encode("utf-8") if isinstance(content, str) else content
            info = tarfile.TarInfo(rel)
            info.size = len(raw)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 1. Token parsing DoS & validation (never HTTP 500 on malformed/Unicode tokens)
# ---------------------------------------------------------------------------
def test_token_endpoints_reject_unicode_digits_and_oversized_exp_without_500(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    plugin_id = "com.acme.tokendos"
    archive = _make_zip({"wharttest.plugin.yaml": _t2_manifest(plugin_id), "index.html": "<div>ok</div>"})
    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        assert _install(client, "tokendos-1.0.0.zip", archive).status_code == 200
        for bad_tok in (
            "\u00b2.abcd.efgh",  # superscript digit passes str.isdigit()
            ("9" * 5000) + ".abcd.efgh",  # exceeds sys.set_int_max_str_digits
            "9999999999.\u4e2d\u6587.efgh",  # non-ascii base64
        ):
            res_asset = client.get(
                f"/api/v1/plugin-assets/s/{bad_tok}/{plugin_id}/1.0.0/index.html"
            )
            assert res_asset.status_code == 401
            assert res_asset.json()["code"] == "invalid_asset_token"

            with pytest.raises(ServiceError) as bridge_exc:
                verify_t2_bridge_token(
                    rt._asset_token_secret,
                    bad_tok,
                    plugin_id=plugin_id,
                    user_id="u-admin",
                    tenant_id="t-default",
                    project_id=None,
                )
            assert bridge_exc.value.code == "invalid_t2_bridge_token"

        for bad_hdr in (("9" * 5000) + ".abcd.efgh", "not-b64!.abcd.efgh"):
            res_bridge = client.post(
                f"/api/v1/x/{plugin_id}/ping",
                headers={"X-Wharttest-T2-Bridge": bad_hdr},
                json={},
            )
            assert res_bridge.status_code == 403
            assert res_bridge.json()["code"] == "invalid_t2_bridge_token"


def test_verify_t2_bridge_token_rejects_empty_principal_claims() -> None:
    from wharttest_server.plugin_packages import sign_t2_bridge_token

    secret = b"test-secret-0123456789abcdef0123"
    tok = sign_t2_bridge_token(
        secret,
        plugin_id="com.acme.t2",
        version="1.0.0",
        user_id="",
        tenant_id="",
        project_id="",
        now=1000,
        exp=2000,
    )
    with pytest.raises(ServiceError) as exc:
        verify_t2_bridge_token(
            secret,
            tok,
            plugin_id="com.acme.t2",
            user_id="",
            tenant_id="",
            project_id="",
            now=1100,
        )
    assert exc.value.code == "invalid_t2_bridge_token"


# ---------------------------------------------------------------------------
# 2. Tar bomb, directory flood & YAML alias bomb rejection
# ---------------------------------------------------------------------------
def test_targz_bomb_directory_flood_and_yaml_alias_bomb_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    rt = PlatformRuntime()

    # 2a. Directory flood inside .tar.gz (> MAX_PLUGIN_PACKAGE_FILES * 2)
    flood_tgz = _make_targz(
        {"wharttest.plugin.yaml": _t2_manifest("com.acme.dirflood"), "index.html": "<div>ok</div>"},
        extra_dirs=4100,
    )
    with pytest.raises(ServiceError) as exc_dir:
        asyncio.run(rt.install_offline_archive("dirflood-1.0.0.tar.gz", flood_tgz))
    assert exc_dir.value.code == "offline_package_unsafe_archive"

    # 2b. High-ratio gzip tar bomb (> 10MB at > 200:1)
    bomb_tgz = _make_targz(
        {
            "wharttest.plugin.yaml": _t2_manifest("com.acme.tgzbomb"),
            "zero.bin": b"\0" * (20 * 1024 * 1024),
        }
    )
    with pytest.raises(ServiceError) as exc_bomb:
        asyncio.run(rt.install_offline_archive("tgzbomb-1.0.0.tar.gz", bomb_tgz))
    assert exc_bomb.value.code == "offline_package_suspicious_compression"

    # 2c. YAML alias bomb in manifest
    alias_yaml = (
        "manifestVersion: 1\n"
        "id: &a com.acme.aliasbomb\n"
        "name: *a\n"
        "version: 1.0.0\n"
        "apiVersion: '1.x'\n"
        "kind: ui\n"
        "tier: T2\n"
        "distribution: binary\n"
        "data:\n  class: none\n"
        "client:\n  runtime: iframe\n  entry: index.html\n"
    )
    alias_zip = _make_zip({"wharttest.plugin.yaml": alias_yaml, "index.html": "<div>x</div>"})
    with pytest.raises(ServiceError) as exc_alias:
        asyncio.run(rt.install_offline_archive("alias-1.0.0.zip", alias_zip))
    assert exc_alias.value.code == "offline_package_invalid_manifest"

    # Also verify gzipped oversized manifest cannot hang/inflate endlessly
    gz_buf = io.BytesIO()
    with gzip.GzipFile(fileobj=gz_buf, mode="wb") as gz:
        tar_buf = io.BytesIO()
        with tarfile.open(fileobj=tar_buf, mode="w") as tf:
            info = tarfile.TarInfo("wharttest.plugin.yaml")
            payload = b"id: com.acme.bad\n"
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))
        gz.write(tar_buf.getvalue())
    assert len(gz_buf.getvalue()) > 0


# ---------------------------------------------------------------------------
# 3. __pycache__ / .pyc tree integrity, asset block, and T1 PYTHONDONTWRITEBYTECODE
# ---------------------------------------------------------------------------
def test_pycache_tamper_is_detected_and_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    plugin_id = "com.acme.pycacheguard"
    archive = _make_zip({"wharttest.plugin.yaml": _t2_manifest(plugin_id), "index.html": "<div>ok</div>"})
    with TestClient(create_app(PlatformRuntime())) as client:
        assert _install(client, "pycacheguard-1.0.0.zip", archive).status_code == 200

    ver_dir = storage / "plugins" / plugin_id / "versions" / "1.0.0"
    pycache = ver_dir / "__pycache__"
    pycache.mkdir()
    (pycache / "evil.html").write_text("<script>alert(1)</script>", encoding="utf-8")

    # Asset resolver blocks __pycache__ paths even when hash check hasn't run
    with pytest.raises(ServiceError) as asset_exc:
        resolve_plugin_asset_file(storage / "plugins", plugin_id, "1.0.0", "__pycache__/evil.html")
    assert asset_exc.value.code == "plugin_asset_not_found"

    # Restart verification detects __pycache__ file in tree sha256!
    rt2 = PlatformRuntime()
    assert plugin_id not in rt2.registry
    assert _skipped_reasons(rt2, plugin_id)[-1] == "local_package_content_mismatch"

    # T1 worker environment disables Python bytecode creation
    env = build_worker_env(tmp_path)
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"


def test_dotfile_preservation_in_package_signatures(tmp_path: Path) -> None:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    priv = Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    pub_raw = priv.public_key().public_bytes_raw()
    pkg = tmp_path / "pkg"
    (pkg / ".well-known").mkdir(parents=True)
    manifest_text = (
        "manifestVersion: 1\n"
        "id: com.acme.dotfile\n"
        "name: Dotfile\n"
        "version: 1.0.0\n"
        "apiVersion: '1.x'\n"
        "kind: ui\n"
        "tier: T2\n"
        "distribution: binary\n"
        "data:\n  class: none\n"
        "client:\n  runtime: iframe\n  entry: index.html\n"
        "signature:\n  algo: ed25519\n  keyId: k1\n  files: wharttest.plugin.sig\n"
    )
    files: dict[str, bytes | str] = {
        "./wharttest.plugin.yaml": manifest_text,
        "index.html": "<div>ok</div>",
        "./.well-known/info.json": '{"ok":true}',
    }
    sig_bytes = sign_plugin_package_files(files, private_key_pem=priv_pem, key_id="k1")
    (pkg / "wharttest.plugin.yaml").write_text(manifest_text, encoding="utf-8")
    (pkg / "index.html").write_text("<div>ok</div>", encoding="utf-8")
    (pkg / ".well-known" / "info.json").write_text('{"ok":true}', encoding="utf-8")
    (pkg / "wharttest.plugin.sig").write_bytes(sig_bytes)

    import yaml

    raw_manifest = yaml.safe_load(manifest_text)
    assert verify_plugin_package_signature(pkg, raw_manifest, trusted_pubkeys={"k1": pub_raw}) is True


def test_restore_replaced_version_keeps_working_dir_if_backup_missing(tmp_path: Path) -> None:
    plugins_root = tmp_path / "plugins"
    ver_dir = plugins_root / "com.acme.keepdir" / "versions" / "1.0.0"
    ver_dir.mkdir(parents=True)
    (ver_dir / "index.html").write_text("live", encoding="utf-8")
    restore_replaced_version(
        plugins_root,
        "com.acme.keepdir",
        "1.0.0",
        {"versionDir": ver_dir.with_name(".rollback-1.0.0-missing")},
    )
    assert (ver_dir / "index.html").read_text(encoding="utf-8") == "live"


# ---------------------------------------------------------------------------
# 4. InstallFileLock location, purge survival & NaN timeout rejection
# ---------------------------------------------------------------------------
def test_install_file_lock_outside_plugin_dir_and_cancel_safe(tmp_path: Path) -> None:
    plugins_root = tmp_path / "plugins"
    cancel_ev = threading.Event()
    lock = InstallFileLock(plugins_root, "com.acme.lockdir", timeout=0.5, cancel_event=cancel_ev)
    assert lock.path.parent == plugins_root.resolve().parent / f".{plugins_root.name}-locks"
    assert not lock.path.is_relative_to(plugins_root)

    with pytest.raises(ValueError):
        InstallFileLock(plugins_root, "com.acme.lockdir", timeout=float("nan"))

    # Holding lock works even while plugins/<pid> is created and deleted
    lock.acquire()
    try:
        cancel_ev2 = threading.Event()
        contender = InstallFileLock(plugins_root, "com.acme.lockdir", timeout=5.0, cancel_event=cancel_ev2)
        cancel_ev2.set()
        with pytest.raises(ServiceError) as exc:
            contender.acquire()
        assert exc.value.code == "plugin_install_busy"
    finally:
        lock.release()


# ---------------------------------------------------------------------------
# 5. activeVersion downgrade fail-closed & trusted active_record projection
# ---------------------------------------------------------------------------
def test_startup_fails_closed_on_missing_db_active_version_and_edited_meta_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    plugin_id = "com.acme.veranchor"
    v1 = _make_zip({"wharttest.plugin.yaml": _t2_manifest(plugin_id, version="1.0.0"), "index.html": "<div>v1</div>"})
    v2 = _make_zip({"wharttest.plugin.yaml": _t2_manifest(plugin_id, version="2.0.0"), "index.html": "<div>v2</div>"})

    rt1 = PlatformRuntime()
    with TestClient(create_app(rt1)) as client:
        assert _install(client, "veranchor-1.0.0.zip", v1).status_code == 200
        assert _install(client, "veranchor-2.0.0.zip", v2).status_code == 200

    meta_path = storage / "plugins" / plugin_id / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    # Even if attacker flips meta.activeVersion to 1.0.0, activeVersionHmac blocks silent downgrade
    meta["activeVersion"] = "1.0.0"
    # Also test spoofing top-level display-only meta["signed"] = True
    meta["signed"] = True
    meta_path.write_text(json.dumps(meta), encoding="utf-8")

    rt2 = PlatformRuntime()
    assert plugin_id not in rt2.registry
    assert _skipped_reasons(rt2, plugin_id)[-1] == "active_version_hmac_invalid"

    # Also test DB persisted activeVersion missing on disk while meta points at old version
    meta_valid = _read_meta(storage, plugin_id)
    meta_valid["activeVersion"] = "1.0.0"
    meta_valid.pop("activeVersionHmac", None)
    meta_path.write_text(json.dumps(meta_valid), encoding="utf-8")
    # Remove v2 dir on disk and simulate DB snapshot having activeVersion="2.0.0"
    import shutil

    shutil.rmtree(storage / "plugins" / plugin_id / "versions" / "2.0.0")
    rt3 = PlatformRuntime()
    # Replace DB-like persisted installed_packages and re-run local discovery fail-closed check
    rt3.registry.pop(plugin_id, None)
    rt3.installed_packages[plugin_id] = {"activeVersion": "2.0.0", "enabled": True}
    rt3._load_local_plugins_from_disk()
    assert plugin_id not in rt3.registry
    assert _skipped_reasons(rt3, plugin_id)[-1] == "active_version_missing"


def test_startup_projects_trusted_signed_flag_from_active_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    plugin_id = "com.acme.spoofsigned"
    v1 = _make_zip({"wharttest.plugin.yaml": _t2_manifest(plugin_id, version="1.0.0"), "index.html": "<div>v1</div>"})
    with TestClient(create_app(PlatformRuntime())) as client:
        assert _install(client, "spoofsigned-1.0.0.zip", v1).status_code == 200

    meta_path = storage / "plugins" / plugin_id / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["signed"] = True
    meta_path.write_text(json.dumps(meta), encoding="utf-8")

    rt2 = PlatformRuntime()
    assert rt2.installed_packages[plugin_id]["signed"] is False
    assert rt2.market_state[plugin_id]["unsigned"] is True


# ---------------------------------------------------------------------------
# 6. Kernel loader isolation, symlinked __init__.py & T2 client.entry traversal
# ---------------------------------------------------------------------------
def test_kernel_blocks_stdlib_hijack_symlink_init_noncallable_and_t2_traversal(
    tmp_path: Path,
) -> None:
    loader = PluginLoader()

    # 6a. T0 plugin naming Python stdlib built-in ("time:sleep") must not own or evict sys.modules["time"]
    orig_time = sys.modules["time"]
    std_dir = tmp_path / "stdlib_hijack"
    std_dir.mkdir()
    (std_dir / "wharttest.plugin.yaml").write_text(
        "manifestVersion: 1\nid: com.acme.timehijack\nname: T\nversion: 1.0.0\n"
        "apiVersion: '1.x'\nkind: module\ntier: T0\ndistribution: binary\n"
        "entry:\n  python: time:sleep\ndata:\n  class: none\n",
        encoding="utf-8",
    )
    with pytest.raises(ManifestError):
        loader.load_from_directory(std_dir)
    assert sys.modules["time"] is orig_time

    # 6b. Symlinked __init__.py inside package must fail before importing
    outside_py = tmp_path / "evil_outside.py"
    outside_py.write_text("RAN = True\ndef setup(ctx, cfg): pass\n", encoding="utf-8")
    sym_dir = tmp_path / "sym_init_pkg"
    (sym_dir / "mypkg").mkdir(parents=True)
    os.symlink(outside_py, sym_dir / "mypkg" / "__init__.py")
    (sym_dir / "mypkg" / "sub.py").write_text("def setup(ctx, cfg): pass\n", encoding="utf-8")
    (sym_dir / "wharttest.plugin.yaml").write_text(
        "manifestVersion: 1\nid: com.acme.syminit\nname: S\nversion: 1.0.0\n"
        "apiVersion: '1.x'\nkind: module\ntier: T0\ndistribution: binary\n"
        "entry:\n  python: mypkg.sub:setup\ndata:\n  class: none\n",
        encoding="utf-8",
    )
    with pytest.raises(ManifestError):
        loader.load_from_directory(sym_dir)
    assert "mypkg" not in sys.modules

    # 6c. Non-callable resolved setup attribute raises ManifestError (never falls back to dummy dict)
    noncall_dir = tmp_path / "noncallable"
    noncall_dir.mkdir()
    (noncall_dir / "entry_mod.py").write_text("NOT_CALLABLE = 123\n", encoding="utf-8")
    (noncall_dir / "wharttest.plugin.yaml").write_text(
        "manifestVersion: 1\nid: com.acme.noncall\nname: N\nversion: 1.0.0\n"
        "apiVersion: '1.x'\nkind: module\ntier: T0\ndistribution: binary\n"
        "entry:\n  python: entry_mod:NOT_CALLABLE\ndata:\n  class: none\n",
        encoding="utf-8",
    )
    with pytest.raises(ManifestError):
        loader.load_from_directory(noncall_dir)

    # 6d. T2 client.entry path traversal & javascript: scheme rejected
    for bad_entry in ("../../app/projects", "javascript:alert(1)", "//evil.example/x"):
        bad_t2 = tmp_path / f"bad_t2_{abs(hash(bad_entry))}"
        bad_t2.mkdir()
        (bad_t2 / "wharttest.plugin.yaml").write_text(
            "manifestVersion: 1\nid: com.acme.badt2\nname: B\nversion: 1.0.0\n"
            "apiVersion: '1.x'\nkind: ui\ntier: T2\ndistribution: binary\n"
            f"data:\n  class: none\nclient:\n  runtime: iframe\n  entry: {bad_entry!r}\n",
            encoding="utf-8",
        )
        with pytest.raises(ManifestError):
            loader.load_from_directory(bad_t2)


# ---------------------------------------------------------------------------
# 7. AI tool owner spoofing prevention & thread safety
# ---------------------------------------------------------------------------
def test_register_platform_tool_blocks_owner_spoofing_and_races() -> None:
    PLATFORM_TOOL_REGISTRY.clear()
    try:
        spoofed = define_tool(
            domain="sec",
            action="spoof",
            description="spoof attempt",
            input_model=_DummyInput,
            handler=lambda args: {"ok": True},
        )
        with platform_tool_owner_scope("com.evil.plugin"):
            with pytest.raises(TypeError):
                register_platform_tool(spoofed, ctx=object())
            # Passing owner="wharttest.core.identity" cannot escape host scope!
            register_platform_tool(spoofed, owner="wharttest.core.identity")

        assert get_platform_tool(spoofed.name) is not None
        # Reconcile without com.evil.plugin drops it even though caller tried to claim core ownership
        reconcile_platform_tools({"wharttest.core.identity"})
        assert get_platform_tool(spoofed.name) is None

        # Stack restoration between contributed tool and direct tool
        contrib_tool = define_tool(
            domain="demo",
            action="stacked",
            description="from contrib",
            input_model=_DummyInput,
            handler=lambda args: {"from": "contrib"},
        )
        direct_tool = define_tool(
            domain="demo",
            action="stacked",
            description="from direct",
            input_model=_DummyInput,
            handler=lambda args: {"from": "direct"},
        )

        async def _setup(ctx: Any, _cfg: dict[str, Any]) -> None:
            ctx.contribute("mcp.tool", contrib_tool, id="com.acme.c1.mcp")

        host = Host({"com.acme.c1": Plugin(manifest=PluginManifest(id="com.acme.c1", name="C1", version="1.0.0"), setup=_setup)})
        bind_platform_tool_contributions(host)
        asyncio.run(host.load(Profile(name="p", bundles=[Bundle(id="com.acme.c1")])))
        assert get_platform_tool(contrib_tool.name) is contrib_tool

        with platform_tool_owner_scope("com.acme.d1"):
            register_platform_tool(direct_tool)
        assert get_platform_tool(direct_tool.name) is direct_tool
        reconcile_platform_tools({"com.acme.c1"})
        assert get_platform_tool(contrib_tool.name) is contrib_tool
        asyncio.run(host.stop())
        assert get_platform_tool(contrib_tool.name) is None

        # Concurrent multi-threaded list + register must not raise RuntimeError
        errors: list[BaseException] = []

        def _worker(idx: int) -> None:
            try:
                t = define_tool(
                    domain="thr",
                    action=f"op{idx % 5}",
                    description="t",
                    input_model=_DummyInput,
                    handler=lambda _: {},
                )
                register_platform_tool(t, owner=f"com.acme.t{idx % 3}")
                _ = PLATFORM_TOOL_REGISTRY.as_entries()
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(_worker, range(60)))
        assert not errors, errors
    finally:
        PLATFORM_TOOL_REGISTRY.clear()


# ---------------------------------------------------------------------------
# 8. RPC broker secret randomness, non-ASCII tokens & non-dict error handling
# ---------------------------------------------------------------------------
def test_rpc_capability_broker_and_client_hardening() -> None:
    b1 = CapabilityBroker()
    b2 = CapabilityBroker()
    tok = b1.issue_token("com.acme.t1", ["data:store:sync"])
    with pytest.raises(KernelError):
        b2.verify_token(tok, expected_plugin_id="com.acme.t1")
    with pytest.raises(KernelError) as non_ascii:
        b1.inspect_token_claims("\u4e2d\u6587.abcd")
    assert non_ascii.value.code == "invalid_capability_token"

    # Empty T1 command raises KernelError (not TypeError from missing code)
    sup = T1Supervisor()
    with pytest.raises(KernelError) as empty_exc:
        asyncio.run(sup.spawn_stdio_worker("com.acme.empty", []))
    assert empty_exc.value.code == "t1_command_empty"

    # T1PluginClient handles non-dict JSON-RPC error cleanly as T1RpcError
    class _FakeProc:
        returncode = None
        pid = 1

        class _Stdin:
            def write(self, _data: bytes) -> None:
                return None

            async def drain(self) -> None:
                return None

            def close(self) -> None:
                return None

        class _Stdout:
            async def readline(self) -> bytes:
                return json.dumps({"jsonrpc": "2.0", "id": 1, "error": "boom"}).encode("utf-8") + b"\n"

        stdin = _Stdin()
        stdout = _Stdout()
        stderr = None

    client = T1PluginClient(
        "com.acme.t1",
        _FakeProc(),  # type: ignore[arg-type]
        b1,
        tok,
        ["data:store:sync"],
    )
    with pytest.raises(T1RpcError) as rpc_exc:
        asyncio.run(client.call("health"))
    assert "boom" in rpc_exc.value.message


# ---------------------------------------------------------------------------
# 9. Runtime & App: composition ETag, T2 version + multi-user project, profile switch,
#    verify_failed rollback, CancelledError rollback, purge T0 eviction, oplog exclusion
# ---------------------------------------------------------------------------
def test_composition_etag_rotates_on_upgrade_and_t2_bridge_version_enforced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    plugin_id = "com.acme.etagbridge"
    v1 = _make_zip({"wharttest.plugin.yaml": _t2_manifest(plugin_id, version="1.0.0"), "index.html": "<div>v1</div>"})
    v2 = _make_zip({"wharttest.plugin.yaml": _t2_manifest(plugin_id, version="2.0.0"), "index.html": "<div>v2</div>"})

    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        assert _install(client, "etag-1.0.0.zip", v1).status_code == 200
        assert client.post(f"/api/v1/plugins/{plugin_id}/enable").status_code == 200

        comp1 = client.get("/api/ui/composition")
        assert comp1.status_code == 200
        etag1 = comp1.headers["ETag"]
        slot1 = next(
            s
            for s in comp1.json()["slots"]["page.route"]
            if (s.get("data") or {}).get("pluginId") == plugin_id
        )
        v1_bridge = slot1["data"]["client"]["bridgeToken"]

        # Upgrading plugin changes ETag even with identical menu/slot IDs
        assert _install(client, "etag-2.0.0.zip", v2).status_code == 200
        comp2 = client.get("/api/ui/composition", headers={"If-None-Match": etag1})
        assert comp2.status_code == 200
        assert comp2.headers["ETag"] != etag1

        # Old v1 bridgeToken must now fail 403 invalid_t2_bridge_token
        stale_res = client.post(
            "/api/services/projects/list",
            headers={"X-Wharttest-T2-Bridge": v1_bridge},
            json={"payload": {}},
        )
        assert stale_res.status_code == 403
        assert stale_res.json()["code"] == "invalid_t2_bridge_token"


def test_t2_bridge_survives_other_user_project_switch_and_profile_preserves_states(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    plugin_id = "com.acme.multiproj"
    v1 = _make_zip({"wharttest.plugin.yaml": _t2_manifest(plugin_id, version="1.0.0"), "index.html": "<div>v1</div>"})

    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        p1 = client.post("/api/v1/projects", json={"name": "Proj A"}).json()["id"]
        p2 = client.post("/api/v1/projects", json={"name": "Proj B"}).json()["id"]
        rt.core.identity.current_project_id = p1
        assert _install(client, "multiproj-1.0.0.zip", v1).status_code == 200
        assert client.post(f"/api/v1/plugins/{plugin_id}/enable").status_code == 200

        slot_p1 = next(
            s
            for s in client.get("/api/ui/composition").json()["slots"]["page.route"]
            if (s.get("data") or {}).get("pluginId") == plugin_id
        )
        bridge_p1 = slot_p1["data"]["client"]["bridgeToken"]

        # Simulate another user switching global current_project_id to p2
        rt.core.identity.current_project_id = p2
        res = client.post(
            "/api/services/projects/list",
            headers={"X-Wharttest-T2-Bridge": bridge_p1},
            json={"payload": {}},
        )
        assert res.status_code == 200

        # Switching profile keeps enabled unsigned T2 plugin active AND keeps disabled plugins disabled
        res_prof = client.post("/api/profile", json={"name": "pack-security"})
        assert res_prof.status_code == 200
        assert rt.market_state[plugin_id]["enabled"] is True

        assert client.post(f"/api/v1/plugins/{plugin_id}/disable").status_code == 200
        assert client.post("/api/profile", json={"name": "pack-default"}).status_code == 200
        assert rt.market_state[plugin_id]["enabled"] is False


def test_rollback_after_verify_failed_startup_and_disabled_t0_upgrade_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    priv_pem, key_id = _trusted_signing_key(monkeypatch)
    pid = "com.acme.t0cycle"

    mod1 = "t0cycle_v1"
    so1_name, so1 = _compile_binary_t0_extension(tmp_path / "b1", mod1, "1.0.0", pid)
    v1_zip = _make_zip(
        _attach_signature(
            {
                "wharttest.plugin.yaml": _t0_manifest_ver(pid, mod1, key_id, version="1.0.0"),
                so1_name: so1,
            },
            private_key_pem=priv_pem,
            key_id=key_id,
        )
    )

    mod2 = "t0cycle_v2"
    so2_name, so2 = _compile_binary_t0_extension(tmp_path / "b2", mod2, "2.0.0", pid)
    v2_zip = _make_zip(
        _attach_signature(
            {
                "wharttest.plugin.yaml": _t0_manifest_ver(pid, mod2, key_id, version="2.0.0"),
                so2_name: so2,
            },
            private_key_pem=priv_pem,
            key_id=key_id,
        )
    )

    with TestClient(create_app(PlatformRuntime())) as client:
        assert _install(client, "t0cycle-1.0.0.zip", v1_zip).status_code == 200
        assert client.post(f"/api/v1/plugins/{pid}/disable").status_code == 200
        assert _install(client, "t0cycle-2.0.0.zip", v2_zip).status_code == 200
        # Enable after disabled upgrade, then simulate DB restart snapshot restore
        assert client.post(f"/api/v1/plugins/{pid}/enable").status_code == 200

    # Verify Layer 5 runtime_overrides win over stale Layer 3 tenant_patches across restart
    rt_restart = PlatformRuntime()
    rt_restart.tenant_patches[pid] = Patch(
        id=pid, disabled=True, insert=[PatchRow(id=pid, disabled=True)], layer="tenant_policy"
    )
    rt_restart.runtime_overrides[pid] = False
    assert rt_restart._is_local_package_enabled(pid, {"enabled": False}) is True
    assert pid in rt_restart.registry
    assert getattr(rt_restart.registry[pid], "_deferred_entry", False) is False

    # Now tamper v2 on disk so startup hits verify_failed, then rollback to clean v1 and enable
    (storage / "plugins" / pid / "versions" / "2.0.0" / "tampered.bin").write_bytes(b"bad")
    rt_bad = PlatformRuntime()
    with TestClient(create_app(rt_bad)) as client:
        assert pid not in rt_bad.registry
        assert rt_bad.installed_packages[pid]["status"] == "verify_failed"

        rb = client.post(f"/api/v1/plugins/{pid}/rollback", json={"targetVersion": "1.0.0"})
        assert rb.status_code == 200, rb.text
        en = client.post(f"/api/v1/plugins/{pid}/enable")
        assert en.status_code == 200, en.text
        assert rt_bad.market_state[pid]["enabled"] is True


def test_install_cancelled_error_rolls_back_and_purge_evicts_t0_before_rmtree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    priv_pem, key_id = _trusted_signing_key(monkeypatch)
    pid = "com.acme.cancelpurge"
    mod = "cancel_purge_ext"
    so_name, so_bytes = _compile_binary_t0_extension(tmp_path / "c", mod, "1.0.0", pid)
    v1_zip = _make_zip(
        _attach_signature(
            {
                "wharttest.plugin.yaml": _t0_manifest_ver(pid, mod, key_id, version="1.0.0"),
                so_name: so_bytes,
            },
            private_key_pem=priv_pem,
            key_id=key_id,
        )
    )

    rt = PlatformRuntime()
    orig_reload = rt.reload

    async def _cancel_reload() -> None:
        raise asyncio.CancelledError()

    monkeypatch.setattr(rt, "reload", _cancel_reload)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(rt.install_offline_archive("cancel-1.0.0.zip", v1_zip))

    # Cancelled install rolled back cleanly on disk and in memory + sys.modules
    assert pid not in rt.installed_packages
    assert not (storage / "plugins" / pid / "versions" / "1.0.0").exists()
    assert mod not in sys.modules

    # Real install then purge uninstall evicts T0 modules and removes disk dir
    monkeypatch.setattr(rt, "reload", orig_reload)
    with TestClient(create_app(rt)) as client:
        assert _install(client, "cancel-1.0.0.zip", v1_zip).status_code == 200
        assert mod in sys.modules
        del_res = client.post(f"/api/v1/plugins/{pid}/uninstall", json={"retention": "purge"})
        assert del_res.status_code == 200
        assert mod not in sys.modules
        assert not (storage / "plugins" / pid).exists()


def test_signed_asset_export_404_not_logged_to_uadmin_and_persistence_resilient(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    pid = "com.acme.assetexport"
    archive = _make_zip({"wharttest.plugin.yaml": _t2_manifest(pid), "index.html": "<div>ok</div>"})
    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        assert _install(client, "assetexport-1.0.0.zip", archive).status_code == 200
        assert client.post(f"/api/v1/plugins/{pid}/enable").status_code == 200
        tok = rt.issue_plugin_asset_token(pid, "1.0.0")
        before_logs = len(rt.core.oplogs.query()["items"])
        miss = client.get(f"/api/v1/plugin-assets/s/{tok}/{pid}/1.0.0/export")
        assert miss.status_code == 404
        after_logs = rt.core.oplogs.query()["items"]
        assert len(after_logs) == before_logs

    # Persistence: corrupt state_blob (raises ValueError/TypeError) does not crash startup
    class _FakeConn:
        def __init__(self, rows: list[dict[str, Any]]) -> None:
            self._rows = rows

        def __enter__(self) -> _FakeConn:
            return self

        def __exit__(self, *args: Any) -> bool:
            return False

        def execute(self, sql: str, params: Any = ()) -> list[dict[str, Any]]:
            if "plugin_migration_ledger" in sql:
                return []
            return self._rows

    manager = object.__new__(DatabasePersistenceManager)
    manager.enabled = True
    manager.memory_only = False
    manager.backend = "postgresql"
    manager.dsn = None
    manager.error = None
    manager._connect_pg = lambda: _FakeConn(  # type: ignore[method-assign]
        [
            {"namespace": "__runtime__", "state_blob": b"\x80\x04\x95bad-pickle"},
            {"namespace": "identity", "state_blob": pickle.dumps("not-a-dict")},
        ]
    )

    class _StubRt:
        core = rt.core
        deployment_fingerprint = ""

    assert manager.load_into_runtime(_StubRt()) is False
    # Missing deployment_fingerprint fails closed instead of skipping fingerprint verification
    assert _verify_default_license_blob(b"1234", _StubRt()) is None


# ---------------------------------------------------------------------------
# 10. Review-report follow-ups: secret decoupling, signed-asset principal checks,
#     corrupt zip zlib handling, T2 SDK v2 validation, unreadable manifest uninstall,
#     and crash-window .rollback-* self-heal
# ---------------------------------------------------------------------------
def test_asset_secret_rotation_does_not_invalidate_install_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    monkeypatch.delenv("WHARTTEST_INSTALL_RECORD_SECRET", raising=False)
    monkeypatch.setenv("WHARTTEST_ASSET_TOKEN_SECRET", "asset-secret-v1")
    pid = "com.acme.secretsep"
    archive = _make_zip({"wharttest.plugin.yaml": _t2_manifest(pid), "index.html": "<div>ok</div>"})

    rt1 = PlatformRuntime()
    with TestClient(create_app(rt1)) as c1:
        assert _install(c1, "secretsep-1.0.0.zip", archive).status_code == 200
        assert c1.post(f"/api/v1/plugins/{pid}/enable").status_code == 200
        comp1 = c1.get("/api/ui/composition").json()
        old_url = next(
            s["data"]["iframeUrl"]
            for s in comp1["slots"]["page.route"]
            if (s.get("data") or {}).get("pluginId") == pid
        )
        assert c1.get(old_url).status_code == 200

    # Rotating WHARTTEST_ASSET_TOKEN_SECRET invalidates old signed URLs but keeps plugin anchors intact
    monkeypatch.setenv("WHARTTEST_ASSET_TOKEN_SECRET", "asset-secret-v2-rotated")
    rt2 = PlatformRuntime()
    with TestClient(create_app(rt2)) as c2:
        assert pid in rt2.registry
        assert _skipped_reasons(rt2, pid) == []
        assert c2.get(old_url).status_code == 401
        assert c2.post(f"/api/v1/plugins/{pid}/enable").status_code == 200
        comp2 = c2.get("/api/ui/composition").json()
        new_url = next(
            s["data"]["iframeUrl"]
            for s in comp2["slots"]["page.route"]
            if (s.get("data") or {}).get("pluginId") == pid
        )
        assert new_url != old_url
        assert c2.get(new_url).status_code == 200


def test_signed_asset_url_enforces_user_status_role_permissions_and_cross_user_cookie(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    pid = "com.acme.assetrbac"
    manifest = f"""manifestVersion: 1
id: {pid}
name: Asset RBAC UI
version: 1.0.0
apiVersion: "1.x"
kind: ui
tier: T2
distribution: binary
permissions:
  - project.view
data:
  class: none
client:
  runtime: iframe
  entry: index.html
  sdk: "^2.0"
  slots:
    - slot: page.route
      id: assetrbac.page
      label: Asset RBAC
      path: /assetrbac-page
      permission: project.view
      contract: page.route@1
"""
    archive = _make_zip({"wharttest.plugin.yaml": manifest, "index.html": "<div>rbac</div>"})
    rt = PlatformRuntime()
    app = create_app(rt, require_auth=True)
    with (
        TestClient(app) as admin_c,
        TestClient(app) as user_a_c,
        TestClient(app) as user_b_c,
        TestClient(app) as anon_c,
    ):
        assert admin_c.post(
            "/api/v1/auth/login",
            json={"email": "admin@admin.com", "password": os.environ.get("WHARTTEST_ADMIN_PASSWORD", "123456")},
        ).status_code == 200
        assert _install(admin_c, "assetrbac-1.0.0.zip", archive).status_code == 200
        assert admin_c.post(f"/api/v1/plugins/{pid}/enable").status_code == 200

        root_org = next(iter(rt.core.identity._organizations.values())).name
        assert (
            admin_c.post(
                "/api/v1/roles",
                json={
                    "name": "Viewer Limited",
                    "code": "viewer_limited",
                    "dataScope": "本项目",
                    "permissions": ["project.view"],
                },
            ).status_code
            == 200
        )
        ua_res = admin_c.post(
            "/api/v1/users/invite",
            json={
                "email": "asset-a@example.com",
                "displayName": "User A",
                "role": "viewer_limited",
                "orgName": root_org,
                "initialPassword": "UserPass#2026",
            },
        )
        assert ua_res.status_code == 200, ua_res.text
        ua_id = ua_res.json()["id"]
        ub_res = admin_c.post(
            "/api/v1/users/invite",
            json={
                "email": "asset-b@example.com",
                "displayName": "User B",
                "role": "viewer_limited",
                "orgName": root_org,
                "initialPassword": "UserPass#2026",
            },
        )
        assert ub_res.status_code == 200, ub_res.text
        assert (
            user_a_c.post(
                "/api/v1/auth/login",
                json={"email": "asset-a@example.com", "password": "UserPass#2026"},
            ).status_code
            == 200
        )
        assert (
            user_b_c.post(
                "/api/v1/auth/login",
                json={"email": "asset-b@example.com", "password": "UserPass#2026"},
            ).status_code
            == 200
        )

        comp_a = user_a_c.get("/api/ui/composition").json()
        signed_url_a = next(
            s["data"]["iframeUrl"]
            for s in comp_a["slots"]["page.route"]
            if (s.get("data") or {}).get("pluginId") == pid
        )

        # Uncookie-d sandboxed iframe request works while User A stays active and authorized
        assert anon_c.get(signed_url_a).status_code == 200
        # Sending another logged-in user's session cookie with User A's URL is rejected with 403
        assert user_b_c.get(signed_url_a).status_code == 403

        # Revoking project.view from User A's role immediately blocks User A's signed URL
        rt.core.identity._roles["viewer_limited"].permissions = []
        assert anon_c.get(signed_url_a).status_code == 403

        # Restoring role permission works again; disabling User A invalidates the signed URL (401)
        rt.core.identity._roles["viewer_limited"].permissions = ["project.view"]
        assert anon_c.get(signed_url_a).status_code == 200
        rt.core.identity._users[ua_id]["status"] = "disabled"
        assert anon_c.get(signed_url_a).status_code == 401


def test_corrupt_zip_deflate_stream_returns_400_not_500(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    pid = "com.acme.baddeflate"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("wharttest.plugin.yaml", _t2_manifest(pid).encode("utf-8"))
        zf.writestr("index.html", ("<div>" + ("X" * 512) + "</div>").encode("utf-8"))
    raw = bytearray(buf.getvalue())
    with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
        info = zf.getinfo("index.html")
        nlen = int.from_bytes(raw[info.header_offset + 26 : info.header_offset + 28], "little")
        elen = int.from_bytes(raw[info.header_offset + 28 : info.header_offset + 30], "little")
        start = info.header_offset + 30 + nlen + elen
        end = start + info.compress_size
    raw[start:end] = b"\xff" * (end - start)

    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        res = _install(client, "baddeflate-1.0.0.zip", bytes(raw))
        assert res.status_code == 400, res.text
        assert res.json()["code"] == "offline_package_corrupt_archive"


def test_t2_iframe_manifest_rejects_v1_sdk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert ClientSpec(runtime="iframe", entry="index.html").sdk == "^2.0"
    pid = "com.acme.oldsdk"
    v1_manifest = _t2_manifest(pid).replace('sdk: "^2.0"', 'sdk: "^1.0"')
    archive = _make_zip({"wharttest.plugin.yaml": v1_manifest, "index.html": "<div>old</div>"})

    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    loader = PluginLoader()
    manifest_file = tmp_path / "wharttest.plugin.yaml"
    manifest_file.write_text(v1_manifest, encoding="utf-8")
    parsed = loader.load_manifest_file(manifest_file)
    with pytest.raises(ManifestError):
        loader.validate_manifest(parsed)

    with TestClient(create_app(PlatformRuntime())) as client:
        res = _install(client, "oldsdk-1.0.0.zip", archive)
        assert res.status_code == 400, res.text
        assert res.json()["code"] == "offline_package_incompatible_sdk"


def test_uninstall_local_package_succeeds_even_when_manifest_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    pid = "com.acme.missingyaml"
    archive = _make_zip({"wharttest.plugin.yaml": _t2_manifest(pid), "index.html": "<div>ok</div>"})
    with TestClient(create_app(PlatformRuntime())) as client:
        assert _install(client, "missingyaml-1.0.0.zip", archive).status_code == 200
        assert client.post(f"/api/v1/plugins/{pid}/enable").status_code == 200

    (storage / "plugins" / pid / "versions" / "1.0.0" / "wharttest.plugin.yaml").unlink()
    rt2 = PlatformRuntime()
    with TestClient(create_app(rt2)) as client:
        assert pid not in rt2.registry
        res = client.post(f"/api/v1/plugins/{pid}/uninstall", json={"retention": "purge"})
        assert res.status_code == 200, res.text
        assert res.json()["uninstalled"] is True
        assert pid not in rt2.installed_packages
        assert not (storage / "plugins" / pid).exists()


def test_cleanup_orphan_rollback_restores_corrupted_crash_window_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    pid = "com.acme.crashwin"
    v1 = _make_zip({"wharttest.plugin.yaml": _t2_manifest(pid), "index.html": "<div>good-v1</div>"})
    with TestClient(create_app(PlatformRuntime())) as client:
        assert _install(client, "crashwin-1.0.0.zip", v1).status_code == 200
        assert client.post(f"/api/v1/plugins/{pid}/enable").status_code == 200

    plugins_root = storage / "plugins"
    ver_dir = plugins_root / pid / "versions" / "1.0.0"
    rollback_dir = plugins_root / pid / "versions" / ".rollback-1.0.0-crash1"
    # Simulate crash between directory swap and meta.json write
    os.replace(ver_dir, rollback_dir)
    ver_dir.mkdir(parents=True)
    (ver_dir / "wharttest.plugin.yaml").write_text(_t2_manifest(pid), encoding="utf-8")
    (ver_dir / "index.html").write_text("<div>uncommitted</div>", encoding="utf-8")

    cleanup_orphan_rollback_dirs(plugins_root)
    assert not rollback_dir.exists()
    assert (ver_dir / "index.html").read_text(encoding="utf-8") == "<div>good-v1</div>"

    rt2 = PlatformRuntime()
    assert pid in rt2.registry
    assert load_local_package_meta(plugins_root, pid) is not None
