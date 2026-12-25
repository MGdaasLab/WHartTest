"""插件安装锚点、目录完整性、串行化、T1 装配与资产令牌续签的回归测试。

对应第 1 个 MR 的 6 个阻断项：
1. 平台 HMAC installRecord 锚定 tier/distribution/signed（不信 manifest 自证）
2. 签名与装载拒绝符号链接 / 硬链接 / 越界条目
3. legacy JSON 安装：已安装 409、忽略客户端 signed、不覆盖真实本地包
4. 按插件 ID 串行（进程内 + 跨进程文件锁）与失败无副作用
5. T1 严格按 entry.command argv 起 worker、失败即激活失败、stderr 排空
6. composition ETag 随资产令牌桶变化（过期不吃 304）
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from wharttest_contracts import ServiceError
from wharttest_server.app import create_app
from wharttest_server.plugin_packages import (
    PLUGIN_ASSET_TOKEN_BUCKET_SECONDS,
    InstallFileLock,
    _precheck_raw_manifest,
    load_trusted_plugin_pubkeys,
    scan_directory_links,
    verify_install_record,
    verify_plugin_package_signature,
)
from wharttest_server.runtime import PlatformRuntime, _invoke_http_route_handler

from tests.test_local_plugin_install import (
    T1_WORKER_SRC,
    _attach_signature,
    _compile_binary_t0_extension,
    _make_tgz,
    _make_zip,
    _trusted_signing_key,
)

pytestmark = pytest.mark.heavy

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _t2_manifest(plugin_id: str, name: str = "Anchor UI", version: str = "1.0.0") -> str:
    return f"""manifestVersion: 1
id: {plugin_id}
name: {name}
version: {version}
apiVersion: "1.x"
kind: ui
tier: T2
distribution: binary
data:
  class: none
client:
  runtime: iframe
  entry: index.html
  sdk: "^2.0"
  slots:
    - slot: page.route
      id: {plugin_id.split(".")[-1]}.page
      label: {name}
      path: /{plugin_id.split(".")[-1]}-page
      contract: page.route@1
"""


def _t0_manifest(plugin_id: str, mod_name: str, key_id: str) -> str:
    return f"""manifestVersion: 1
id: {plugin_id}
name: Anchor Guard
version: 1.0.0
apiVersion: "1.x"
kind: module
tier: T0
distribution: binary
entry:
  python: {mod_name}:setup
permissions:
  - project.view
data:
  class: auxiliary
  schema: plugin_anchorguard
  retention: keep
signature:
  algo: ed25519
  keyId: {key_id}
  files: wharttest.plugin.sig
"""


def _t1_manifest(plugin_id: str, command: list[str], *, version: str = "1.0.0") -> str:
    cmd_lines = "\n".join(f"    - {json.dumps(token)}" for token in command)
    return f"""manifestVersion: 1
id: {plugin_id}
name: T1 Worker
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
{cmd_lines}
provides:
  - defect.sync
permissions:
  - project.write
capabilities:
  - net:outbound:example.com
data:
  class: none
"""


def _install(client: TestClient, filename: str, archive: bytes):
    return client.post(
        "/api/v1/plugins/install-offline",
        files={"file": (filename, archive, "application/zip")},
    )


def _skipped_reasons(rt: PlatformRuntime, plugin_id: str) -> list[str]:
    return [
        str(event.get("reason") or "")
        for event in rt.events
        if event.get("event") == "plugin.load.skipped" and event.get("plugin") == plugin_id
    ]


def _read_meta(storage: Path, plugin_id: str) -> dict:
    return json.loads((storage / "plugins" / plugin_id / "meta.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 1. installRecord 平台锚点：改 manifest + 改 meta 也不能把 T0 降级成 T1
# ---------------------------------------------------------------------------
def test_restart_rejects_manifest_tier_downgrade_after_meta_rewrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    plugin_id = "com.acme.anchordowngrade"
    priv_pem, key_id = _trusted_signing_key(monkeypatch)
    mod_name = "anchor_downgrade_1_0_0"
    so_name, so_bytes = _compile_binary_t0_extension(tmp_path / "c_ext", mod_name, "1.0.0", plugin_id)
    manifest = _t0_manifest(plugin_id, mod_name, key_id)
    archive = _make_zip(
        _attach_signature(
            {"wharttest.plugin.yaml": manifest, so_name: so_bytes},
            private_key_pem=priv_pem,
            key_id=key_id,
        )
    )
    rt1 = PlatformRuntime()
    with TestClient(create_app(rt1)) as client:
        assert _install(client, "anchordowngrade-1.0.0.zip", archive).status_code == 200, "install"
    meta = _read_meta(storage, plugin_id)
    assert meta["installRecords"]["1.0.0"]["tier"] == "T0"
    assert verify_install_record(rt1.install_record_key, meta["installRecords"]["1.0.0"]) is not None

    # 攻击：把包内清单降到 T1 + source（绕过 T0 的验签与进程内信任边界），并同步改 meta
    ver_dir = storage / "plugins" / plugin_id / "versions" / "1.0.0"
    (ver_dir / "wharttest.plugin.yaml").write_text(
        manifest.replace("tier: T0", "tier: T1").replace("distribution: binary", "distribution: source"),
        encoding="utf-8",
    )
    meta["tier"] = "T1"
    meta["distribution"] = "source"
    (storage / "plugins" / plugin_id / "meta.json").write_text(json.dumps(meta), encoding="utf-8")

    rt2 = PlatformRuntime()
    with TestClient(create_app(rt2)) as client:
        assert plugin_id not in rt2.registry
        assert client.get("/api/health").status_code == 200
    reasons = _skipped_reasons(rt2, plugin_id)
    assert reasons, rt2.events
    assert reasons[-1] == "local_package_install_record_mismatch"


def test_restart_rejects_missing_or_tampered_install_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    missing_id = "com.acme.recordmissing"
    tampered_id = "com.acme.recordtampered"
    archive_missing = _make_zip(
        {"wharttest.plugin.yaml": _t2_manifest(missing_id), "index.html": "<div>ok</div>"}
    )
    archive_tampered = _make_zip(
        {"wharttest.plugin.yaml": _t2_manifest(tampered_id), "index.html": "<div>ok</div>"}
    )
    rt1 = PlatformRuntime()
    with TestClient(create_app(rt1)) as client:
        assert _install(client, "recordmissing-1.0.0.zip", archive_missing).status_code == 200
        assert _install(client, "recordtampered-1.0.0.zip", archive_tampered).status_code == 200

    meta_missing = _read_meta(storage, missing_id)
    meta_missing.pop("installRecords", None)
    (storage / "plugins" / missing_id / "meta.json").write_text(json.dumps(meta_missing), encoding="utf-8")

    meta_tampered = _read_meta(storage, tampered_id)
    # 攻击者把自己声明成「已签名」，但没有平台 HMAC 密钥 → HMAC 不符
    meta_tampered["installRecords"]["1.0.0"]["signed"] = True
    (storage / "plugins" / tampered_id / "meta.json").write_text(
        json.dumps(meta_tampered), encoding="utf-8"
    )

    rt2 = PlatformRuntime()
    with TestClient(create_app(rt2)) as client:
        assert client.get("/api/health").status_code == 200
    assert missing_id not in rt2.registry
    assert tampered_id not in rt2.registry
    assert _skipped_reasons(rt2, missing_id)[-1] == "local_package_install_record_invalid"
    assert _skipped_reasons(rt2, tampered_id)[-1] == "local_package_install_record_invalid"

    # 历史无锚点 / 验签失败的包不只在 installed_packages 里有状态，市场视图也要带上
    # status + loadError，管理员才能在市场页看到「为什么没起来」。
    for pid in (missing_id, tampered_id):
        assert rt2.market_state[pid]["status"] == "verify_failed"
        # 对外只暴露稳定 code：原始校验原因与绝对路径只进服务端日志
        assert rt2.market_state[pid]["loadError"] == "plugin_verify_failed"
        assert rt2.installed_packages[pid]["status"] == "verify_failed"
        assert rt2.installed_packages[pid]["loadError"] == "plugin_verify_failed"
    with TestClient(create_app(rt2)) as client:
        market = client.get("/api/v1/market/plugins")
        assert market.status_code == 200, market.text
        body = market.text
        assert "/home/" not in body and "Traceback" not in body
        rows = {row["pluginId"]: row for row in market.json()["items"]}
        for pid in (missing_id, tampered_id):
            assert rows[pid]["status"] == "verify_failed", rows[pid]
            assert rows[pid]["loadError"] == "plugin_verify_failed"


# ---------------------------------------------------------------------------
# 2. 符号链接 / 硬链接 / 越界条目
# ---------------------------------------------------------------------------
def test_signed_t0_with_injected_symlink_is_skipped_on_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    plugin_id = "com.acme.symlinkguard"
    priv_pem, key_id = _trusted_signing_key(monkeypatch)
    mod_name = "symlink_guard_1_0_0"
    so_name, so_bytes = _compile_binary_t0_extension(tmp_path / "c_ext", mod_name, "1.0.0", plugin_id)
    manifest = _t0_manifest(plugin_id, mod_name, key_id)
    archive = _make_zip(
        _attach_signature(
            {"wharttest.plugin.yaml": manifest, so_name: so_bytes},
            private_key_pem=priv_pem,
            key_id=key_id,
        )
    )
    rt1 = PlatformRuntime()
    with TestClient(create_app(rt1)) as client:
        assert _install(client, "symlinkguard-1.0.0.zip", archive).status_code == 200

    ver_dir = storage / "plugins" / plugin_id / "versions" / "1.0.0"
    evil = ver_dir / "extra.so"
    os.symlink("/tmp/evil.so", evil)
    assert scan_directory_links(ver_dir), "注入的软链接必须被扫出来"

    # 单元级：验签自身也必须拒绝软链（不能 rglob 跳过）
    raw_manifest = _precheck_raw_manifest(ver_dir)
    with pytest.raises(ServiceError) as exc:
        verify_plugin_package_signature(
            ver_dir, raw_manifest, trusted_pubkeys=load_trusted_plugin_pubkeys()
        )
    assert exc.value.code == "offline_package_unsafe_archive"

    assert verify_install_record(rt1.install_record_key, _read_meta(storage, plugin_id)["installRecords"]["1.0.0"]) is not None
    rt2 = PlatformRuntime()
    with TestClient(create_app(rt2)) as client:
        assert client.get("/api/health").status_code == 200
    assert plugin_id not in rt2.registry
    assert _skipped_reasons(rt2, plugin_id)[-1] == "local_package_unsafe_directory"


# ---------------------------------------------------------------------------
# 3. legacy JSON 安装：已安装 409 / 忽略客户端 signed / 不覆盖真实本地包
# ---------------------------------------------------------------------------
def test_legacy_json_install_cannot_overwrite_local_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    plugin_id = "com.acme.legacyguard"
    archive = _make_zip(
        {"wharttest.plugin.yaml": _t2_manifest(plugin_id, name="Real Package"), "index.html": "<div>ok</div>"}
    )
    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        assert _install(client, "legacyguard-1.0.0.zip", archive).status_code == 200
        assert rt.registry[plugin_id].manifest.name == "Real Package"

        res = client.post(
            "/api/v1/plugins/install",
            json={
                "pluginId": plugin_id,
                "version": "9.9.9",
                "tier": "T1",
                "distribution": "binary",
                "signed": True,
            },
        )
        assert res.status_code == 409, res.text
        assert res.json()["code"] == "plugin_already_installed"
        # 真实本地包没有被 stub 覆盖
        assert rt.registry[plugin_id].manifest.name == "Real Package"
        assert rt.installed_packages[plugin_id]["activeVersion"] == "1.0.0"


def test_legacy_json_install_ignores_client_signed_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    plugin_id = "com.acme.legacysigned"
    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        res = client.post(
            "/api/v1/plugins/install",
            json={
                "pluginId": plugin_id,
                "version": "1.0.0",
                "tier": "T1",
                "distribution": "binary",
                "signed": True,
            },
        )
        assert res.status_code == 200, res.text
        card = next(
            item
            for item in client.get("/api/v1/market/plugins").json()["items"]
            if item["pluginId"] == plugin_id
        )
        assert card["unsigned"] is True
        assert card["enabled"] is False
        inventory = client.get("/api/v1/plugins/inventory").json()["items"]
        assert next(item for item in inventory if item["id"] == plugin_id)["state"] != "active"


# ---------------------------------------------------------------------------
# 4. 安装串行化 / 原子性
# ---------------------------------------------------------------------------
def test_concurrent_same_plugin_installs_are_serialized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    plugin_id = "com.acme.raceplugin"
    archive_a = _make_zip(
        {"wharttest.plugin.yaml": _t2_manifest(plugin_id), "index.html": "<div>A</div>"}
    )
    archive_b = _make_zip(
        {"wharttest.plugin.yaml": _t2_manifest(plugin_id), "index.html": "<div>B</div>"}
    )

    async def _run() -> list:
        rt = PlatformRuntime()
        await rt.start()
        try:
            return await asyncio.gather(
                rt.install_offline_archive("raceplugin-1.0.0.zip", archive_a),
                rt.install_offline_archive("raceplugin-1.0.0.zip", archive_b),
                return_exceptions=True,
            )
        finally:
            await rt.stop()

    results = asyncio.run(_run())
    assert all(not isinstance(item, BaseException) for item in results), results

    ver_dir = storage / "plugins" / plugin_id / "versions" / "1.0.0"
    assert ver_dir.is_dir()
    assert (ver_dir / "index.html").read_text(encoding="utf-8") in ("<div>A</div>", "<div>B</div>")
    meta = _read_meta(storage, plugin_id)
    rt2 = PlatformRuntime()
    assert verify_install_record(rt2.install_record_key, meta["installRecords"]["1.0.0"]) is not None
    assert "installRecord" not in meta
    assert not [p for p in (storage / "plugins").iterdir() if p.name.startswith(".staging-")]
    assert not [p for p in (storage / "plugins" / plugin_id / "versions").iterdir() if p.name.startswith(".rollback-")]


def test_bad_package_concurrent_with_good_keeps_good_version_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    plugin_id = "com.acme.racebad"
    good = _make_zip({"wharttest.plugin.yaml": _t2_manifest(plugin_id), "index.html": "<div>ok</div>"})
    # 同一个插件 ID 但违反 binary 禁源码：必须 400，且不能删掉成功方的版本目录
    bad_manifest = _t2_manifest(plugin_id).replace("distribution: binary", "distribution: binary")
    bad = _make_zip({"wharttest.plugin.yaml": bad_manifest, "index.html": "<div>bad</div>", "leak.py": "x = 1"})

    async def _run() -> list:
        rt = PlatformRuntime()
        await rt.start()
        try:
            return await asyncio.gather(
                rt.install_offline_archive("racebad-1.0.0.zip", good),
                rt.install_offline_archive("racebad-1.0.0.zip", bad),
                return_exceptions=True,
            )
        finally:
            await rt.stop()

    results = asyncio.run(_run())
    successes = [item for item in results if not isinstance(item, BaseException)]
    failures = [item for item in results if isinstance(item, BaseException)]
    assert successes, results
    assert failures and isinstance(failures[0], ServiceError), results
    assert failures[0].code == "binary_contains_source"
    assert failures[0].http_status == 400
    ver_dir = storage / "plugins" / plugin_id / "versions" / "1.0.0"
    assert ver_dir.is_dir()
    assert (ver_dir / "index.html").is_file()


def test_cross_process_install_lock_rejects_concurrent_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    monkeypatch.setenv("WHARTTEST_INSTALL_LOCK_TIMEOUT", "0.3")
    plugin_id = "com.acme.filelock"
    plugins_root = storage / "plugins"
    lock_path = InstallFileLock(plugins_root, plugin_id).path
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    holder_src = (
        "import fcntl, sys, time\n"
        "fh = open(sys.argv[1], 'a+b')\n"
        "fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "print('locked', flush=True)\n"
        "time.sleep(30)\n"
    )
    holder = subprocess.Popen([sys.executable, "-c", holder_src, str(lock_path)], stdout=subprocess.PIPE)
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == b"locked"
        archive = _make_zip(
            {"wharttest.plugin.yaml": _t2_manifest(plugin_id), "index.html": "<div>ok</div>"}
        )
        rt = PlatformRuntime()
        with TestClient(create_app(rt)) as client:
            res = _install(client, "filelock-1.0.0.zip", archive)
        assert res.status_code == 409, res.text
        assert res.json()["code"] == "plugin_install_busy"
        # 直接验证锁对象语义：同一把锁在持有期间不可重入
        with pytest.raises(ServiceError):
            InstallFileLock(plugins_root, plugin_id, timeout=0.2).acquire()
    finally:
        holder.kill()
        holder.wait(timeout=10)


# ---------------------------------------------------------------------------
# 5. T1 装配：严格按 entry.command argv，失败即激活失败，stderr 排空
# ---------------------------------------------------------------------------
def test_t1_entry_command_argv_spawn_uses_plugin_dir_as_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    plugin_id = "com.acme.t1argv"
    archive = _make_tgz(
        {
            "wharttest.plugin.yaml": _t1_manifest(plugin_id, ["python", "-u", "worker.py", "--mode", "sync"]),
            "worker.py": T1_WORKER_SRC,
        }
    )
    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        up = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("t1argv-1.0.0.tar.gz", archive, "application/gzip")},
        )
        assert up.status_code == 200, up.text
        assert client.post(f"/api/v1/plugins/{plugin_id}/enable").status_code == 200
        assert plugin_id in rt.supervisor.clients
        if Path("/proc/self/cwd").exists():
            worker_pid = rt.supervisor.clients[plugin_id].pid
            assert worker_pid
            cwd = os.readlink(f"/proc/{worker_pid}/cwd")
            assert cwd == str(storage / "plugins" / plugin_id / "versions" / "1.0.0")
        sync = client.post(f"/api/v1/x/{plugin_id}/sync", json={"project": "ARGV"})
        assert sync.status_code == 200, sync.text
        assert sync.json()["source"] == "t1-subprocess"


def test_t1_dash_m_module_worker_spawns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    plugin_id = "com.acme.t1mod"
    archive = _make_tgz(
        {
            "wharttest.plugin.yaml": _t1_manifest(plugin_id, ["python", "-m", "t1_worker_mod"]),
            "t1_worker_mod.py": T1_WORKER_SRC,
        }
    )
    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        up = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("t1mod-1.0.0.tar.gz", archive, "application/gzip")},
        )
        assert up.status_code == 200, up.text
        assert client.post(f"/api/v1/plugins/{plugin_id}/enable").status_code == 200, "enable -m worker"
        assert plugin_id in rt.supervisor.clients
        sync = client.post(f"/api/v1/x/{plugin_id}/sync", json={"project": "MOD"})
        assert sync.status_code == 200, sync.text


def test_t1_unresolvable_worker_is_activation_failure_not_fake_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    cases = {
        "com.acme.t1missing": (["python", "-u", "missing_worker.py"], {"worker.py": T1_WORKER_SRC}),
        "com.acme.t1node": (["node", "worker.js"], {"worker.js": b"throw new Error('boom')"}),
    }
    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        for plugin_id, (command, files) in cases.items():
            archive = _make_tgz(
                {"wharttest.plugin.yaml": _t1_manifest(plugin_id, command), **files}
            )
            up = client.post(
                "/api/v1/plugins/install-offline",
                files={"file": (f"{plugin_id.split('.')[-1]}-1.0.0.tar.gz", archive, "application/gzip")},
            )
            assert up.status_code == 200, up.text
            enabled = client.post(f"/api/v1/plugins/{plugin_id}/enable")
            assert enabled.status_code == 400, (plugin_id, enabled.text)
            assert enabled.json()["code"] == "plugin_activation_failed"
            assert plugin_id not in rt.supervisor.clients
            assert not any(
                c.id == f"{plugin_id}.t1" for c in (rt.host.contributions if rt.host else [])
            )


def test_t1_worker_five_megabyte_stderr_does_not_block_handshake() -> None:
    from wharttest_kernel import T1Supervisor

    async def _run() -> int | None:
        supervisor = T1Supervisor()
        try:
            client = await asyncio.wait_for(
                supervisor.spawn_stdio_worker(
                    "com.acme.stderrflood",
                    FIXTURES / "t1_stderr_flood_worker.py",
                ),
                timeout=30,
            )
            return client.pid
        finally:
            await supervisor.stop_all()

    pid = asyncio.run(_run())
    assert pid and pid > 0


# ---------------------------------------------------------------------------
# 顺带：plugins 目录不可读不阻启动，并留下可审计的 skipped 事件
# ---------------------------------------------------------------------------
def test_unreadable_plugins_dir_does_not_block_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root 不受目录权限限制，无法构造 PermissionError")
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    plugins_root = storage / "plugins"
    (plugins_root / "com.acme.blocked").mkdir(parents=True)
    os.chmod(plugins_root, 0o000)
    try:
        rt = PlatformRuntime()
        with TestClient(create_app(rt)) as client:
            assert client.get("/api/health").status_code == 200
        assert any(
            event.get("reason") == "plugins_dir_unreadable" for event in rt.events
        ), rt.events
    finally:
        os.chmod(plugins_root, 0o755)


# ---------------------------------------------------------------------------
# 6. 资产令牌续签：ETag 随令牌桶滚动，过期不吃 304
# ---------------------------------------------------------------------------
def _signed_asset_urls(payload: object) -> list[str]:
    found: list[str] = []

    def _walk(node: object) -> None:
        if isinstance(node, dict):
            for value in node.values():
                _walk(value)
        elif isinstance(node, list):
            for item in node:
                _walk(item)
        elif isinstance(node, str) and node.startswith("/api/v1/plugin-assets/s/"):
            found.append(node)

    _walk(payload)
    return found


def test_composition_etag_rotates_with_asset_token_bucket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    clock = {"now": 1_700_000_000.0}
    monkeypatch.setattr("wharttest_server.runtime.time.time", lambda: clock["now"])
    plugin_id = "com.acme.etagplugin"
    archive = _make_zip(
        {"wharttest.plugin.yaml": _t2_manifest(plugin_id), "index.html": "<div>ok</div>",
         "app.js": "console.log('ok')"}
    )
    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        assert _install(client, "etagplugin-1.0.0.zip", archive).status_code == 200
        assert client.post(f"/api/v1/plugins/{plugin_id}/enable").status_code == 200
        first = client.get("/api/ui/composition")
        assert first.status_code == 200, first.text
        etag1 = first.headers["etag"]
        urls1 = _signed_asset_urls(first.json())
        assert urls1, first.text

        # 同一令牌桶内允许 304（ETag 未变）
        same = client.get("/api/ui/composition", headers={"If-None-Match": etag1})
        assert same.status_code == 304

        # 时间推进到令牌过期之后：If-None-Match 命中旧 ETag 也必须 200 + 新 token
        clock["now"] += PLUGIN_ASSET_TOKEN_BUCKET_SECONDS * 3
        fresh = client.get("/api/ui/composition", headers={"If-None-Match": etag1})
        assert fresh.status_code == 200, fresh.text
        assert fresh.headers["etag"] != etag1
        urls2 = _signed_asset_urls(fresh.json())
        assert urls2 and urls2 != urls1



# ---------------------------------------------------------------------------
# 复审第 2 轮：回滚重启不再误判篡改；同版本激活失败不得 500
# ---------------------------------------------------------------------------
def test_rollback_after_upgrade_survives_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    plugin_id = "com.acme.rollbackanchor"
    v1 = _make_zip({"wharttest.plugin.yaml": _t2_manifest(plugin_id), "index.html": "<div>v1</div>"})
    v2 = _make_zip(
        {"wharttest.plugin.yaml": _t2_manifest(plugin_id, version="2.0.0"), "index.html": "<div>v2</div>"}
    )
    rt1 = PlatformRuntime()
    with TestClient(create_app(rt1)) as client:
        assert _install(client, "rollbackanchor-1.0.0.zip", v1).status_code == 200
        assert _install(client, "rollbackanchor-2.0.0.zip", v2).status_code == 200
        rolled = client.post(
            f"/api/v1/plugins/{plugin_id}/rollback", json={"targetVersion": "1.0.0"}
        )
        assert rolled.status_code == 200, rolled.text
        assert rolled.json()["rolledBackTo"] == "1.0.0"

    meta = _read_meta(storage, plugin_id)
    assert meta["activeVersion"] == "1.0.0"
    # 顶层展示字段跟随激活版本（否则重启复验会拿 v2 摘要比 v1 锚点，误判篡改）
    assert meta["sha256"] == hashlib.sha256(v1).hexdigest()
    assert meta["tier"] == "T2" and meta["signed"] is False
    # v2 的 per-version 记录必须保留（还能再滚回去），顶层冗余副本已删除
    assert set(meta["installRecords"]) == {"1.0.0", "2.0.0"}
    assert "installRecord" not in meta
    rt1_key = rt1.install_record_key
    assert verify_install_record(rt1_key, meta["installRecords"]["2.0.0"]) is not None
    assert verify_install_record(rt1_key, meta["installRecords"]["1.0.0"]) is not None

    # 重启：回滚后的 v1 必须正常装载，不被判成篡改，且能正常卸载
    rt2 = PlatformRuntime()
    with TestClient(create_app(rt2)) as client:
        assert plugin_id in rt2.registry, rt2.events
        assert not _skipped_reasons(rt2, plugin_id), rt2.events
        assert rt2.installed_packages[plugin_id]["activeVersion"] == "1.0.0"
        assert client.get("/api/health").status_code == 200
        removed = client.post(f"/api/v1/plugins/{plugin_id}/uninstall", json={"retention": "keep"})
        assert removed.status_code == 200, removed.text


def test_same_version_activation_failure_returns_400_not_500(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    plugin_id = "com.acme.brokenentry"
    priv_pem, key_id = _trusted_signing_key(monkeypatch)
    mod_name = "broken_entry_1_0_0"
    so_name, so_bytes = _compile_binary_t0_extension(tmp_path / "c_ext", mod_name, "1.0.0", plugin_id)
    good_manifest = _t0_manifest(plugin_id, mod_name, key_id)
    good = _make_zip(
        _attach_signature(
            {"wharttest.plugin.yaml": good_manifest, so_name: so_bytes},
            private_key_pem=priv_pem,
            key_id=key_id,
        )
    )
    # 签名有效但 entry.python 指向不存在的模块：激活阶段必然失败
    broken_manifest = _t0_manifest(plugin_id, "definitely_missing_entry_module", key_id)
    broken = _make_zip(
        _attach_signature(
            {"wharttest.plugin.yaml": broken_manifest, so_name: so_bytes},
            private_key_pem=priv_pem,
            key_id=key_id,
        )
    )
    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        assert _install(client, "brokenentry-1.0.0.zip", good).status_code == 200
        res = _install(client, "brokenentry-1.0.0.zip", broken)
        assert res.status_code == 400, res.text
        assert res.json()["code"] == "plugin_activation_failed"
        # 磁盘与 meta 回滚到原包：重启后仍能按旧包装载
        assert _read_meta(storage, plugin_id)["sha256"] == hashlib.sha256(good).hexdigest()
        ver_dir = storage / "plugins" / plugin_id / "versions" / "1.0.0"
        assert (ver_dir / so_name).read_bytes() == so_bytes
    rt2 = PlatformRuntime()
    with TestClient(create_app(rt2)) as client:
        assert plugin_id in rt2.registry, rt2.events



# ---------------------------------------------------------------------------
# 复审第 3 轮（MR !37）：回滚门禁 / 升级失败回滚 / 单次 meta 写入 / 线程化 handler /
# 本地包升级接口 / 启动装载失败事件 / 清理只动陈旧残留
# ---------------------------------------------------------------------------
def test_rollback_rejects_version_without_trusted_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    plugin_id = "com.acme.rollbackuntrusted"
    v1 = _make_zip({"wharttest.plugin.yaml": _t2_manifest(plugin_id), "index.html": "<div>v1</div>"})
    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        assert _install(client, "rollbackuntrusted-1.0.0.zip", v1).status_code == 200
        # 不在 meta.versions 里 → 400 明确 code
        unknown = client.post(
            f"/api/v1/plugins/{plugin_id}/rollback", json={"targetVersion": "9.9.9"}
        )
        assert unknown.status_code == 400, unknown.text
        assert unknown.json()["code"] == "plugin_rollback_version_untrusted"

        # 删掉该版本的 installRecords 锚点 → 同样拒绝
        meta_path = storage / "plugins" / plugin_id / "meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["installRecords"].pop("1.0.0")
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        untrusted = client.post(
            f"/api/v1/plugins/{plugin_id}/rollback", json={"targetVersion": "1.0.0"}
        )
        assert untrusted.status_code == 400, untrusted.text
        assert untrusted.json()["code"] == "plugin_rollback_version_untrusted"


def test_rollback_rejects_tampered_old_version_and_keeps_current(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    plugin_id = "com.acme.rollbacktamper"
    v1 = _make_zip({"wharttest.plugin.yaml": _t2_manifest(plugin_id), "index.html": "<div>v1</div>"})
    v2 = _make_zip(
        {"wharttest.plugin.yaml": _t2_manifest(plugin_id, version="2.0.0"), "index.html": "<div>v2</div>"}
    )
    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        assert _install(client, "rollbacktamper-1.0.0.zip", v1).status_code == 200
        assert _install(client, "rollbacktamper-2.0.0.zip", v2).status_code == 200
        # 篡改旧版本目录（binary 包里塞源码）：回滚必须被同一门禁拦下
        (storage / "plugins" / plugin_id / "versions" / "1.0.0" / "leak.py").write_text(
            "x = 1", encoding="utf-8"
        )
        res = client.post(
            f"/api/v1/plugins/{plugin_id}/rollback", json={"targetVersion": "1.0.0"}
        )
        assert res.status_code == 400, res.text
        # 回滚路径把各种门禁失败统一收敛成同一个稳定 code，具体原因放 data.reason
        assert res.json()["code"] == "plugin_rollback_version_untrusted"
        assert res.json()["data"]["reason"] == "binary_contains_source"
        # 插件仍跑当前版本（2.0.0）
        assert rt.registry[plugin_id].manifest.version == "2.0.0"
        meta = json.loads(
            (storage / "plugins" / plugin_id / "meta.json").read_text(encoding="utf-8")
        )
        assert meta["activeVersion"] == "2.0.0"


def test_failed_new_version_upgrade_rolls_back_to_previous(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    plugin_id = "com.acme.upgraderollback"
    priv_pem, key_id = _trusted_signing_key(monkeypatch)
    mod_v1 = "upgrade_rollback_v1"
    so_name, so_v1 = _compile_binary_t0_extension(tmp_path / "c_ext", mod_v1, "1.0.0", plugin_id)

    def _signed_archive(manifest: str, so_bytes: bytes) -> bytes:
        return _make_zip(
            _attach_signature(
                {"wharttest.plugin.yaml": manifest, so_name: so_bytes},
                private_key_pem=priv_pem,
                key_id=key_id,
            )
        )

    v1_manifest = _t0_manifest(plugin_id, mod_v1, key_id)
    v1 = _signed_archive(v1_manifest, so_v1)
    # 新版本签名有效但 entry.python 指向不存在的模块：装载阶段必然失败
    v2 = _signed_archive(
        _t0_manifest(plugin_id, "missing_entry_module_v2", key_id).replace(
            "version: 1.0.0", "version: 2.0.0"
        ),
        so_v1,
    )

    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        assert _install(client, "upgraderollback-1.0.0.zip", v1).status_code == 200
        bad = _install(client, "upgraderollback-2.0.0.zip", v2)
        assert bad.status_code == 400, bad.text
        assert bad.json()["code"] == "plugin_activation_failed"

    meta = _read_meta(storage, plugin_id)
    assert meta["activeVersion"] == "1.0.0"
    assert meta["versions"] == ["1.0.0"]
    assert set(meta["installRecords"]) == {"1.0.0"}
    assert not (storage / "plugins" / plugin_id / "versions" / "2.0.0").exists()
    assert rt.registry[plugin_id].manifest.version == "1.0.0"

    # 重启仍从 v1 装载（磁盘 activeVersion 与内存一致）
    rt2 = PlatformRuntime()
    with TestClient(create_app(rt2)) as client:
        assert plugin_id in rt2.registry, rt2.events
        assert rt2.installed_packages[plugin_id]["activeVersion"] == "1.0.0"
        assert client.get("/api/health").status_code == 200


def test_install_keeps_records_when_meta_written_during_extraction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import wharttest_server.runtime as runtime_mod
    from wharttest_server.plugin_packages import update_local_package_meta

    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    plugin_id = "com.acme.metarace"
    v1 = _make_zip({"wharttest.plugin.yaml": _t2_manifest(plugin_id), "index.html": "<div>v1</div>"})
    v2 = _make_zip(
        {"wharttest.plugin.yaml": _t2_manifest(plugin_id, version="2.0.0"), "index.html": "<div>v2</div>"}
    )
    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        assert _install(client, "metarace-1.0.0.zip", v1).status_code == 200

    real_extract = runtime_mod.extract_and_validate_plugin_package

    def _racing_extract(*args: object, **kwargs: object) -> dict:
        result = real_extract(*args, **kwargs)  # type: ignore[arg-type]
        # 模拟「解压进行中，管理员同时 enable」写 meta 的读-改-写
        update_local_package_meta(storage / "plugins", plugin_id, enabled=True)
        return result

    monkeypatch.setattr(runtime_mod, "extract_and_validate_plugin_package", _racing_extract)
    with TestClient(create_app(rt)) as client:
        assert _install(client, "metarace-2.0.0.zip", v2).status_code == 200

    meta = _read_meta(storage, plugin_id)
    assert meta["activeVersion"] == "2.0.0"
    assert meta["versions"] == ["1.0.0", "2.0.0"]
    assert set(meta["installRecords"]) == {"1.0.0", "2.0.0"}


def test_sync_plugin_handler_runs_off_event_loop() -> None:
    async def _run() -> tuple[list[int], float]:
        ticks: list[int] = []

        async def _beat() -> None:
            for _ in range(3):
                await asyncio.sleep(0.01)
                ticks.append(1)

        heartbeat = asyncio.create_task(_beat())
        started = time.perf_counter()
        result = await _invoke_http_route_handler(lambda ctx: time.sleep(0.3) or {"ok": True}, {})
        elapsed = time.perf_counter() - started
        await heartbeat
        assert result == {"ok": True}
        return ticks, elapsed

    ticks, elapsed = asyncio.run(_run())
    # handler 阻塞期间事件循环仍在跑心跳 —— 同步 handler 必须走 to_thread
    assert ticks, "同步插件 handler 卡住了事件循环"
    assert elapsed >= 0.3


def test_upgrade_local_package_requires_reupload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    plugin_id = "com.acme.upgradelocal"
    archive = _make_zip(
        {"wharttest.plugin.yaml": _t2_manifest(plugin_id), "index.html": "<div>ok</div>"}
    )
    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        assert _install(client, "upgradelocal-1.0.0.zip", archive).status_code == 200
        res = client.post(f"/api/v1/plugins/{plugin_id}/upgrade", json={"version": "2.0.0"})
        assert res.status_code == 400, res.text
        assert res.json()["code"] == "plugin_upgrade_requires_package"


def test_startup_load_failure_emits_event_and_keeps_market_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    plugin_id = "com.acme.loadfail"
    archive = _make_zip(
        {"wharttest.plugin.yaml": _t2_manifest(plugin_id), "index.html": "<div>ok</div>"}
    )
    rt1 = PlatformRuntime()
    with TestClient(create_app(rt1)) as client:
        assert _install(client, "loadfail-1.0.0.zip", archive).status_code == 200

    # 模拟装载阶段抛错（真实故障如扩展导入期异常 / 依赖缺失）：复验通过、装载失败
    from wharttest_kernel import PluginLoader

    original_load = PluginLoader.load_from_directory

    def _boom(self: object, directory: Path, **kwargs: object) -> object:
        if plugin_id in str(directory):
            raise RuntimeError("simulated import failure")
        return original_load(self, directory, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(PluginLoader, "load_from_directory", _boom)
    rt2 = PlatformRuntime()
    monkeypatch.setattr(PluginLoader, "load_from_directory", original_load)
    with TestClient(create_app(rt2)) as client:
        assert client.get("/api/health").status_code == 200
    assert plugin_id not in rt2.registry
    events = [
        event
        for event in rt2.events
        if event.get("event") == "plugin.load.skipped" and event.get("plugin") == plugin_id
    ]
    assert events and events[-1]["reason"] == "load_failed", rt2.events
    assert events[-1].get("error")
    pkg = rt2.installed_packages.get(plugin_id) or {}
    assert pkg.get("enabled") is False
    assert pkg.get("status") == "load_failed"
    assert rt2.market_state[plugin_id]["status"] == "load_failed"


def test_cleanup_skips_recent_and_locked_leftovers(tmp_path: Path) -> None:
    import os
    import time as _time

    from wharttest_server.plugin_packages import InstallFileLock, cleanup_orphan_rollback_dirs

    plugins_root = tmp_path / "plugins"
    plugin_id = "com.acme.cleanupguard"
    plugin_root = plugins_root / plugin_id
    orphan = plugin_root / "versions" / ".rollback-1.0.0-old"
    orphan.mkdir(parents=True)
    (plugin_root / "versions" / "1.0.0").mkdir()
    stale = _time.time() - 7200
    os.utime(orphan, (stale, stale))

    # 别的副本持有该插件的安装锁 → 跳过，不删
    holder = InstallFileLock(plugins_root, plugin_id, timeout=0.1)
    holder.acquire()
    try:
        assert cleanup_orphan_rollback_dirs(plugins_root) == []
        assert orphan.is_dir()
    finally:
        holder.release()

    # staging 目录也一样：能从清单反推出插件 ID 且该插件锁被占 → 跳过
    staging = plugins_root / ".staging-locked01"
    (staging / "extracted").mkdir(parents=True)
    (staging / "extracted" / "wharttest.plugin.yaml").write_text(
        "manifestVersion: 1\nid: com.acme.cleanupguard\nname: x\nversion: 1.0.0\n"
        "apiVersion: \"1.x\"\nkind: ui\ntier: T2\ndistribution: binary\n"
        "data:\n  class: none\nclient:\n  runtime: iframe\n  entry: index.html\n  sdk: \"^2.0\"\n",
        encoding="utf-8",
    )
    os.utime(staging, (stale, stale))
    holder2 = InstallFileLock(plugins_root, plugin_id, timeout=0.1)
    holder2.acquire()
    try:
        removed_locked = cleanup_orphan_rollback_dirs(plugins_root)
        assert staging.is_dir()
        assert not any("staging-locked01" in item for item in removed_locked)
    finally:
        holder2.release()

    # 新近（1 小时内）的残留同样不动
    fresh = plugin_root / "versions" / ".rollback-1.0.1-fresh"
    fresh.mkdir()
    removed = cleanup_orphan_rollback_dirs(plugins_root)
    assert fresh.is_dir()
    assert not orphan.exists()
    assert any(".rollback-" in item for item in removed)
    assert any("staging-locked01" in item for item in removed)

