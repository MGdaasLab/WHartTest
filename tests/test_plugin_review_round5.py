"""MR !38 复审（13 条）回归：环境白名单 / 启动健壮性 / 假成功 / 跨版本模块 / 锁 /
回滚提交序 / 内容指纹 / 归档炸弹 / 停机韧性 / 兼容接口标注 / 错误信息脱敏。
"""

from __future__ import annotations

import asyncio
import io
import json
import sys
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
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
from wharttest_contracts import PluginUninstallRequest
from wharttest_kernel import PluginLoader
from wharttest_kernel.rpc import T1Supervisor, build_worker_env
from wharttest_server.app import create_app
from wharttest_server.plugin_packages import restore_replaced_version
from wharttest_server.runtime import PlatformRuntime

pytestmark = pytest.mark.heavy


# ---------------------------------------------------------------------------
# 1. T1 子进程只拿到最小环境变量
# ---------------------------------------------------------------------------
def test_t1_worker_env_strips_host_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:secret@db/prod")
    monkeypatch.setenv("WHARTTEST_ASSET_TOKEN_SECRET", "asset-secret")
    monkeypatch.setenv("WHARTTEST_INSTALL_RECORD_SECRET", "install-secret")
    monkeypatch.setenv("WHARTTEST_PLUGIN_TRUSTED_PUBKEYS", "pubkey")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-deepseek")

    env = build_worker_env(Path("/tmp/plugin-dir"))
    assert env["PYTHONPATH"] == "/tmp/plugin-dir"
    for leaked in (
        "DATABASE_URL",
        "WHARTTEST_ASSET_TOKEN_SECRET",
        "WHARTTEST_INSTALL_RECORD_SECRET",
        "WHARTTEST_PLUGIN_TRUSTED_PUBKEYS",
        "OPENAI_API_KEY",
        "DEEPSEEK_API_KEY",
    ):
        assert leaked not in env
    assert not [key for key in env if key.startswith("WHARTTEST_")]

    # spawn 必须真的把这份白名单传给子进程
    supervisor = T1Supervisor()
    captured: dict[str, object] = {}

    async def _fake_spawn(*argv: str, **kwargs: object) -> None:
        captured.update(kwargs)
        raise RuntimeError("stop before handshake")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_spawn)
    with pytest.raises(RuntimeError):
        asyncio.run(
            supervisor.spawn_stdio_worker("com.acme.envprobe", Path("/bin/true"), cwd=Path("/tmp"))
        )
    spawn_env = captured.get("env")
    assert isinstance(spawn_env, dict)
    assert "DATABASE_URL" not in spawn_env
    assert not [key for key in spawn_env if key.startswith("WHARTTEST_")]


def test_t1_worker_env_passes_through_gui_session_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    """图形会话变量按名单透传：宿主有才传、宿主无则不注入。

    插件 GUI 自动化子进程（whart-ui CLI / Playwright）要连宿主图形会话起有头浏览器，
    缺 DISPLAY 会报 "Missing X server or $DISPLAY" 秒退（WHART-诊断 2026-12-13）。
    """
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("XAUTHORITY", "/run/user/1000/gdm/Xauthority")
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1000")
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:secret@db/prod")

    env = build_worker_env(Path("/tmp/plugin-dir"))
    assert env["DISPLAY"] == ":0"
    assert env["WAYLAND_DISPLAY"] == "wayland-0"
    assert env["XAUTHORITY"] == "/run/user/1000/gdm/Xauthority"
    assert env["XDG_RUNTIME_DIR"] == "/run/user/1000"
    # 放行图形变量不放大凭据面：白名单语义不变，凭据仍不透传。
    assert "DATABASE_URL" not in env

    # 宿主没有这些变量时不注入默认值。
    for name in ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR"):
        monkeypatch.delenv(name, raising=False)
    clean = build_worker_env(Path("/tmp/plugin-dir"))
    for name in ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR"):
        assert name not in clean


# ---------------------------------------------------------------------------
# 2. 可解析但非法的 meta.json 不能阻断启动
# ---------------------------------------------------------------------------
def test_startup_skips_malformed_meta_and_keeps_neighbours(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    plugins_root = storage / "plugins"
    neighbor_id = "com.acme.goodneighbor"
    neighbor = _make_zip(
        {"wharttest.plugin.yaml": _t2_manifest(neighbor_id), "index.html": "<div>ok</div>"}
    )
    with TestClient(create_app(PlatformRuntime())) as client:
        assert _install(client, "goodneighbor-1.0.0.zip", neighbor).status_code == 200

    # 可解析但非法的 meta：版本号含路径穿越 / 插件目录名不合法
    evil_version = plugins_root / "com.acme.evilversion"
    evil_version.mkdir(parents=True, exist_ok=True)
    (evil_version / "meta.json").write_text(
        json.dumps({"pluginId": "com.acme.evilversion", "activeVersion": "../../etc"}),
        encoding="utf-8",
    )
    evil_pid_dir = plugins_root / "Evil_Plugin"
    evil_pid_dir.mkdir(parents=True, exist_ok=True)
    (evil_pid_dir / "meta.json").write_text(
        json.dumps({"pluginId": "Evil_Plugin", "activeVersion": "1.0.0"}),
        encoding="utf-8",
    )

    rt2 = PlatformRuntime()
    with TestClient(create_app(rt2)) as client:
        assert client.get("/api/health").status_code == 200
    assert neighbor_id in rt2.registry
    reasons = [event.get("reason") for event in rt2.events if event.get("event") == "plugin.load.skipped"]
    assert "invalid_local_package_meta" in reasons
    assert "Evil_Plugin" not in rt2.registry
    assert "com.acme.evilversion" not in rt2.registry


# ---------------------------------------------------------------------------
# 3. 启动复验失败的插件 enable 必须 400 且不改 meta
# ---------------------------------------------------------------------------
def test_enable_after_failed_verify_returns_400_and_keeps_meta_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    plugin_id = "com.acme.enableafterfail"
    archive = _make_zip(
        {"wharttest.plugin.yaml": _t2_manifest(plugin_id), "index.html": "<div>ok</div>"}
    )
    with TestClient(create_app(PlatformRuntime())) as client:
        assert _install(client, "enableafterfail-1.0.0.zip", archive).status_code == 200

    meta_path = storage / "plugins" / plugin_id / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["installRecords"]["1.0.0"]["signed"] = True  # 破坏 HMAC → 启动复验失败
    meta_path.write_text(json.dumps(meta), encoding="utf-8")

    rt2 = PlatformRuntime()
    with TestClient(create_app(rt2)) as client:
        assert plugin_id not in rt2.registry
        res = client.post(f"/api/v1/plugins/{plugin_id}/enable")
        assert res.status_code == 400, res.text
        assert res.json()["code"] in ("plugin_not_loaded", "plugin_activation_failed")
        assert rt2.runtime_overrides[plugin_id] is True
        assert rt2.installed_packages[plugin_id]["enabled"] is False
        persisted = json.loads(meta_path.read_text(encoding="utf-8"))
        assert persisted["enabled"] is False


# ---------------------------------------------------------------------------
# 4. T0 升级后 sys.modules 必须指向新版本目录（旧版本模块被永久逐出）
# ---------------------------------------------------------------------------
def _t0_plain_manifest(plugin_id: str, mod: str, version: str) -> str:
    return f"""manifestVersion: 1
id: {plugin_id}
name: Sysmodules Probe
version: {version}
apiVersion: "1.x"
kind: module
tier: T0
distribution: binary
entry:
  python: {mod}:setup
data:
  class: none
"""


def test_upgrade_evicts_previous_version_modules(tmp_path: Path) -> None:
    plugin_id = "com.acme.sysmodprobe"
    mod = "sysmod_probe"
    root = tmp_path / "plugins" / plugin_id / "versions"
    v1 = root / "1.0.0"
    v2 = root / "2.0.0"
    v1.mkdir(parents=True)
    v2.mkdir(parents=True)
    so_v1_name, so_v1 = _compile_binary_t0_extension(tmp_path / "c1", mod, "1.0.0", plugin_id)
    so_v2_name, so_v2 = _compile_binary_t0_extension(tmp_path / "c2", mod, "2.0.0", plugin_id)
    (v1 / "wharttest.plugin.yaml").write_text(_t0_plain_manifest(plugin_id, mod, "1.0.0"), encoding="utf-8")
    (v1 / so_v1_name).write_bytes(so_v1)
    (v2 / "wharttest.plugin.yaml").write_text(_t0_plain_manifest(plugin_id, mod, "2.0.0"), encoding="utf-8")
    (v2 / so_v2_name).write_bytes(so_v2)

    rt = PlatformRuntime(plugins_dir=tmp_path / "plugins")
    loader = rt.loader
    loader.load_from_directory(v1)
    assert "versions/1.0.0" in str(sys.modules[mod].__file__)
    loader.load_from_directory(v2)
    assert "versions/2.0.0" in str(sys.modules[mod].__file__), sys.modules[mod].__file__


# ---------------------------------------------------------------------------
# 5. 并发安装 + purge 卸载共享按插件锁
# ---------------------------------------------------------------------------
def test_concurrent_install_and_purge_uninstall_share_lock(tmp_path: Path) -> None:
    plugins_root = tmp_path / "plugins"
    rt = PlatformRuntime(plugins_dir=plugins_root)
    plugin_id = "com.acme.installpurge"
    archive = _make_zip(
        {"wharttest.plugin.yaml": _t2_manifest(plugin_id), "index.html": "<div>ok</div>"}
    )

    async def _run() -> list[object]:
        return await asyncio.gather(
            rt.install_offline_archive("installpurge-1.0.0.zip", archive),
            rt.uninstall_plugin(plugin_id, PluginUninstallRequest(retention="purge")),
            return_exceptions=True,
        )

    results = asyncio.run(_run())
    for item in results:
        assert not isinstance(item, (RuntimeError, OSError, KeyError)), item
    plugin_root = plugins_root / plugin_id
    if plugin_id in rt.installed_packages:
        meta = json.loads((plugin_root / "meta.json").read_text(encoding="utf-8"))
        assert meta["activeVersion"] in meta["versions"]
    else:
        assert not plugin_root.exists()
    leftovers = [p for p in plugins_root.rglob("*") if p.name.startswith((".staging-", ".rollback-"))]
    assert leftovers == []


# ---------------------------------------------------------------------------
# 6. 回滚：目标复验通过但装载失败 → 400 且不改磁盘 activeVersion
# ---------------------------------------------------------------------------
def test_rollback_load_failure_does_not_commit_meta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    plugin_id = "com.acme.rollbackloadfail"
    v1 = _make_zip({"wharttest.plugin.yaml": _t2_manifest(plugin_id), "index.html": "<div>v1</div>"})
    v2 = _make_zip(
        {
            "wharttest.plugin.yaml": _t2_manifest(plugin_id, version="2.0.0"),
            "index.html": "<div>v2</div>",
        }
    )
    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        assert _install(client, "rollbackloadfail-1.0.0.zip", v1).status_code == 200
        assert _install(client, "rollbackloadfail-2.0.0.zip", v2).status_code == 200

        original = PluginLoader.load_from_directory

        def _boom(self: object, directory: Path, **kwargs: object) -> object:
            if "1.0.0" in str(directory):
                raise RuntimeError("simulated load failure")
            return original(self, directory, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(PluginLoader, "load_from_directory", _boom)
        res = client.post(
            f"/api/v1/plugins/{plugin_id}/rollback", json={"targetVersion": "1.0.0"}
        )
        assert res.status_code == 400, res.text
        assert res.json()["code"] == "plugin_activation_failed"

    meta = _read_meta(storage, plugin_id)
    assert meta["activeVersion"] == "2.0.0"
    assert rt.registry[plugin_id].manifest.version == "2.0.0"


# ---------------------------------------------------------------------------
# 7. 目录内容指纹：改内容（不改 manifest / meta）也必须被发现
# ---------------------------------------------------------------------------
def test_directory_content_tamper_is_detected_on_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    plugin_id = "com.acme.contenttamper"
    archive = _make_zip(
        {"wharttest.plugin.yaml": _t2_manifest(plugin_id), "index.html": "<div>ok</div>"}
    )
    with TestClient(create_app(PlatformRuntime())) as client:
        assert _install(client, "contenttamper-1.0.0.zip", archive).status_code == 200

    index = storage / "plugins" / plugin_id / "versions" / "1.0.0" / "index.html"
    index.write_text("<div>tampered</div>", encoding="utf-8")

    rt2 = PlatformRuntime()
    with TestClient(create_app(rt2)) as client:
        assert client.get("/api/health").status_code == 200
    assert plugin_id not in rt2.registry
    assert _skipped_reasons(rt2, plugin_id)[-1] == "local_package_content_mismatch"
    assert rt2.installed_packages[plugin_id]["loadError"] == "plugin_verify_failed"


def test_t0_content_tamper_reports_signature_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T0：签名覆盖内容 → 非入口文件被改也先命中签名校验，报签名类错误码。"""
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    plugin_id = "com.acme.t0contenttamper"
    priv_pem, key_id = _trusted_signing_key(monkeypatch)
    mod = "t0_tamper_entry"
    so_name, so_bytes = _compile_binary_t0_extension(tmp_path / "c", mod, "1.0.0", plugin_id)
    archive = _make_zip(
        _attach_signature(
            {
                "wharttest.plugin.yaml": _t0_manifest(plugin_id, mod, key_id),
                so_name: so_bytes,
                "assets/note.txt": "v1",
            },
            private_key_pem=priv_pem,
            key_id=key_id,
        )
    )
    with TestClient(create_app(PlatformRuntime())) as client:
        assert _install(client, "t0contenttamper-1.0.0.zip", archive).status_code == 200

    # 改「非入口文件」：签名覆盖全部文件，因此先命中签名校验
    note = storage / "plugins" / plugin_id / "versions" / "1.0.0" / "assets" / "note.txt"
    note.write_text("tampered", encoding="utf-8")

    rt2 = PlatformRuntime()
    with TestClient(create_app(rt2)) as client:
        assert client.get("/api/health").status_code == 200
    assert plugin_id not in rt2.registry
    assert _skipped_reasons(rt2, plugin_id)[-1] == "signature_changed_since_install"


# ---------------------------------------------------------------------------
# 8. restore 在没有 metaBytes 时不能删掉 meta.json
# ---------------------------------------------------------------------------
def test_restore_replaced_version_keeps_meta_without_backup_bytes(tmp_path: Path) -> None:
    plugins_root = tmp_path / "plugins"
    plugin_id = "com.acme.restoremeta"
    version_dir = plugins_root / plugin_id / "versions" / "1.0.0"
    version_dir.mkdir(parents=True)
    meta_path = plugins_root / plugin_id / "meta.json"
    meta_path.write_text(json.dumps({"pluginId": plugin_id, "activeVersion": "1.0.0"}), encoding="utf-8")

    backup = version_dir.with_name(".rollback-1.0.0-dead")
    backup.mkdir()
    (backup / "index.html").write_text("old", encoding="utf-8")
    (version_dir / "index.html").write_text("new", encoding="utf-8")

    restore_replaced_version(plugins_root, plugin_id, "1.0.0", {"versionDir": backup})
    assert (version_dir / "index.html").read_text(encoding="utf-8") == "old"
    assert meta_path.is_file(), "restore 不应在 metaBytes 为空时删掉 meta.json"


# ---------------------------------------------------------------------------
# 9. 解压炸弹预检：高压缩比 / 条目数（含目录）
# ---------------------------------------------------------------------------
def test_zip_bomb_is_rejected_before_extraction(tmp_path: Path) -> None:
    rt = PlatformRuntime(plugins_dir=tmp_path / "plugins")
    plugin_id = "com.acme.bombprobe"
    manifest = _t2_manifest(plugin_id)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("wharttest.plugin.yaml", manifest)
        zf.writestr("blob.bin", b"\0" * (40 * 1024 * 1024))
    with pytest.raises(Exception) as bomb:
        asyncio.run(rt.install_offline_archive("bombprobe-1.0.0.zip", buf.getvalue()))
    assert getattr(bomb.value, "code", "") == "offline_package_suspicious_compression"

    buf2 = io.BytesIO()
    with zipfile.ZipFile(buf2, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("wharttest.plugin.yaml", manifest)
        for idx in range(4100):
            zf.writestr(f"dir{idx}/", b"")
    with pytest.raises(Exception) as many:
        asyncio.run(rt.install_offline_archive("bombprobe-2.0.0.zip", buf2.getvalue()))
    assert getattr(many.value, "code", "") == "offline_package_unsafe_archive"


# ---------------------------------------------------------------------------
# 10. stop_all：单个 worker 关闭失败不中断其余
# ---------------------------------------------------------------------------
def test_stop_all_survives_single_client_close_failure() -> None:
    class _BadClient:
        stderr_drain_task = None

        async def close(self) -> None:
            raise RuntimeError("boom")

    class _GoodClient:
        stderr_drain_task = None
        closed = False

        async def close(self) -> None:
            self.closed = True

    supervisor = T1Supervisor()
    good = _GoodClient()
    supervisor.clients = {"bad": _BadClient(), "good": good}
    asyncio.run(supervisor.stop_all())
    assert good.closed is True
    assert supervisor.clients == {}


# ---------------------------------------------------------------------------
# 11. 旧 JSON 安装接口响应标注 deprecated
# ---------------------------------------------------------------------------
def test_legacy_json_install_response_is_marked_deprecated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    plugin_id = "com.acme.legacydeprecated"
    with TestClient(create_app(PlatformRuntime())) as client:
        res = client.post(
            "/api/v1/plugins/install",
            json={
                "plugin_id": plugin_id,
                "version": "1.0.0",
                "tier": "T2",
                "distribution": "binary",
                "signed": True,
            },
        )
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["deprecated"] is True
        assert "install-offline" in body["deprecatedHint"]


# ---------------------------------------------------------------------------
# 12. 插件静态资源：HTML/SVG 顶层打开必须是 opaque origin（CSP sandbox）
# ---------------------------------------------------------------------------
def test_plugin_assets_html_and_svg_are_sandboxed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    plugin_id = "com.acme.assetsandbox"
    archive = _make_zip(
        {
            "wharttest.plugin.yaml": _t2_manifest(plugin_id),
            "index.html": "<!doctype html><html><body><script>window.x=1</script></body></html>",
            "icon.svg": "<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>",
        }
    )
    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        assert _install(client, "assetsandbox-1.0.0.zip", archive).status_code == 200
        assert client.post(f"/api/v1/plugins/{plugin_id}/enable").status_code == 200

        html = client.get(f"/api/v1/plugin-assets/{plugin_id}/1.0.0/index.html")
        assert html.status_code == 200, html.text
        csp = html.headers["content-security-policy"]
        assert "sandbox" in csp
        assert "allow-scripts" in csp
        # 关键：绝不允许 allow-same-origin，否则顶层打开仍是宿主源
        assert "allow-same-origin" not in csp
        assert "frame-ancestors 'self'" in csp
        assert html.headers.get("x-content-type-options") == "nosniff"
        # opaque-origin T2 文档加载 Vite 的 module script / stylesheet 需要 CORS 响应头。
        assert html.headers["access-control-allow-origin"] == "*"

        svg = client.get(f"/api/v1/plugin-assets/{plugin_id}/1.0.0/icon.svg")
        assert svg.status_code == 200, svg.text
        assert svg.headers["content-type"].startswith("image/svg+xml")
        svg_csp = svg.headers["content-security-policy"]
        assert "sandbox" in svg_csp
        assert "default-src 'none'" in svg_csp
        assert "allow-scripts" not in svg_csp

        # 签名路径与实际资源路径共用同一响应构造：HTML 同样带 sandbox
        token = rt.issue_plugin_asset_token(plugin_id, "1.0.0")
        signed = client.get(f"/api/v1/plugin-assets/s/{token}/{plugin_id}/1.0.0/index.html")
        assert signed.status_code == 200, signed.text
        signed_csp = signed.headers["content-security-policy"]
        assert "sandbox" in signed_csp and "allow-same-origin" not in signed_csp


# ---------------------------------------------------------------------------
# 13. 首次安装激活失败必须整体回滚（不留半装插件）
# ---------------------------------------------------------------------------
def test_first_install_activation_failure_rolls_back_completely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    plugin_id = "com.acme.firstinstallfail"
    priv_pem, key_id = _trusted_signing_key(monkeypatch)
    mod = "first_install_fail_entry"
    so_name, so_bytes = _compile_binary_t0_extension(tmp_path / "c", mod, "1.0.0", plugin_id)

    bad = _make_zip(
        _attach_signature(
            {
                "wharttest.plugin.yaml": _t0_manifest(plugin_id, "missing_first_module", key_id),
                so_name: so_bytes,
            },
            private_key_pem=priv_pem,
            key_id=key_id,
        )
    )
    good = _make_zip(
        _attach_signature(
            {"wharttest.plugin.yaml": _t0_manifest(plugin_id, mod, key_id), so_name: so_bytes},
            private_key_pem=priv_pem,
            key_id=key_id,
        )
    )

    rt = PlatformRuntime()
    plugin_root = storage / "plugins" / plugin_id
    with TestClient(create_app(rt)) as client:
        bad_res = _install(client, "firstinstallfail-1.0.0.zip", bad)
        assert bad_res.status_code == 400, bad_res.text
        assert bad_res.json()["code"] == "plugin_activation_failed"

        # 磁盘 / 内存 / 市场三处都不允许留下幽灵记录
        assert not plugin_root.exists(), list(plugin_root.rglob("*")) if plugin_root.exists() else ""
        assert plugin_id not in rt.installed_packages
        assert plugin_id not in rt.market_state
        assert plugin_id not in rt.registry
        events = [
            event
            for event in rt.events
            if event.get("event") == "plugin.install.failed_rolled_back"
            and event.get("plugin") == plugin_id
        ]
        assert events and events[-1]["reason"] == "install_failed_rolled_back"

        ok_res = _install(client, "firstinstallfail-1.0.0.zip", good)
        assert ok_res.status_code == 200, ok_res.text
        assert plugin_id in rt.installed_packages
        assert (plugin_root / "meta.json").is_file()
