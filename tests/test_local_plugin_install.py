"""本地插件包上传安装、T0/T1/T2 运行时装配、升级回滚、卸载与安全门禁回归。"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import sysconfig
import tarfile
import time
import zipfile
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from wharttest_contracts import ServiceError
from wharttest_server.app import _reject_oversized_multipart, create_app
from wharttest_server.plugin_packages import sign_plugin_asset_token, sign_plugin_package_files
from wharttest_server.runtime import PlatformRuntime, _invoke_http_route_handler

pytestmark = pytest.mark.heavy

REPO_ROOT = Path(__file__).resolve().parents[1]
T1_WORKER_SRC = (REPO_ROOT / "tests" / "fixtures" / "t1_jsonrpc_worker.py").read_bytes()


def _make_zip(files: dict[str, bytes | str], *, symlinks: dict[str, str] | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path, content in files.items():
            raw = content.encode("utf-8") if isinstance(content, str) else content
            zf.writestr(path, raw)
        for path, target in (symlinks or {}).items():
            info = zipfile.ZipInfo(path)
            info.create_system = 3
            info.external_attr = 0o120777 << 16
            zf.writestr(info, target.encode("utf-8"))
    return buf.getvalue()


def _make_tgz(files: dict[str, bytes | str], *, symlinks: dict[str, str] | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for path, content in files.items():
            raw = content.encode("utf-8") if isinstance(content, str) else content
            info = tarfile.TarInfo(name=path)
            info.size = len(raw)
            tf.addfile(info, io.BytesIO(raw))
        for path, target in (symlinks or {}).items():
            info = tarfile.TarInfo(name=path)
            info.type = tarfile.SYMTYPE
            info.linkname = target
            tf.addfile(info)
    return buf.getvalue()


def test_t2_iframe_zip_install_assets_composition_and_security(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage_dir = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage_dir))

    plugin_id = "com.acme.quality-iframe"
    manifest_yaml = f"""manifestVersion: 1
id: {plugin_id}
name: Quality Board Iframe
version: 1.0.0
apiVersion: "1.x"
kind: ui
tier: T2
distribution: binary
description: Local T2 iframe board
permissions:
  - project.view
data:
  class: none
client:
  runtime: iframe
  entry: index.html
  sdk: "^2.0"
  apiAllowlist:
    - host.context
    - x.echo
  slots:
    - slot: nav.item
      id: quality-iframe.nav
      label: Quality Board
      order: 60
      path: /quality-board
      permission: project.view
      contract: nav.item@1
    - slot: page.route
      id: quality-iframe.page
      label: Quality Board
      order: 60
      path: /quality-board
      permission: project.view
      contract: page.route@1
"""
    archive = _make_zip(
        {
            "package/wharttest.plugin.yaml": manifest_yaml,
            "package/index.html": "<!doctype html><html><body><div id='board'>OK</div><script src='./assets/app.js'></script></body></html>",
            "package/assets/app.js": "console.log('t2 loaded');",
            "package/assets/secret.env": "API_KEY=secret",
        }
    )

    with TestClient(create_app(PlatformRuntime())) as client:
        upload = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("quality-board-1.0.0.zip", archive, "application/zip")},
        )
        assert upload.status_code == 200, upload.text
        up_data = upload.json()
        assert up_data["pluginId"] == plugin_id
        assert up_data["version"] == "1.0.0"
        assert up_data["enabled"] is False
        assert up_data["unsigned"] is True

        # Installed on disk and disabled before manual activation
        assert (storage_dir / "plugins" / plugin_id / "versions" / "1.0.0" / "index.html").is_file()
        assert client.get(f"/api/v1/plugin-assets/{plugin_id}/1.0.0/index.html").status_code == 404
        assert [r["path"] for r in client.get("/api/ui/composition").json()["routes"]] == ["/projects"]

        # Enable plugin -> composition emits nav.item & page.route and asset host serves static assets
        enabled = client.post(f"/api/v1/plugins/{plugin_id}/enable")
        assert enabled.status_code == 200, enabled.text

        comp = client.get("/api/ui/composition").json()
        assert any(r["path"] == "/quality-board" for r in comp["routes"])
        page_slots = comp["slots"]["page.route"]
        t2_slot = next(item for item in page_slots if item["id"] == "quality-iframe.page")
        signed_iframe_url = t2_slot["data"]["iframeUrl"]
        assert signed_iframe_url.startswith("/api/v1/plugin-assets/s/")
        assert signed_iframe_url.endswith(f"/{plugin_id}/1.0.0/index.html")
        assert t2_slot["data"]["client"]["entry"] == signed_iframe_url
        assert t2_slot["data"]["client"]["apiAllowlist"] == ["host.context", "x.echo"]

        html_resp = client.get(signed_iframe_url)
        assert html_resp.status_code == 200
        assert html_resp.headers.get("x-content-type-options") == "nosniff"
        assert html_resp.headers.get("referrer-policy") == "no-referrer"
        assert "default-src 'self'" in html_resp.headers.get("content-security-policy", "")
        assert "<div id='board'>OK</div>" in html_resp.text
        signed_base = signed_iframe_url.rsplit("/", 1)[0]
        assert "t2 loaded" in client.get(f"{signed_base}/assets/app.js").text
        # Authenticated direct path still works under active session
        assert client.get(f"/api/v1/plugin-assets/{plugin_id}/1.0.0/index.html").status_code == 200

        # Non-web assets & manifest files & path escapes stay blocked (401/404)
        assert client.get(f"{signed_base}/wharttest.plugin.yaml").status_code == 404
        assert client.get(f"{signed_base}/assets/secret.env").status_code == 404
        assert client.get(f"{signed_base}/%2e%2e/meta.json").status_code == 404
        assert client.get(f"{signed_base}/../../meta.json").status_code in (401, 404)

        # Disable immediately stops asset serving and removes route from composition
        assert client.post(f"/api/v1/plugins/{plugin_id}/disable").status_code == 200
        assert client.get(signed_iframe_url).status_code == 404
        assert [r["path"] for r in client.get("/api/ui/composition").json()["routes"]] == ["/projects"]

    # Auth-required mode: bare asset URLs require auth, invalid/expired/wrong-scope tokens fail 401,
    # while composition's signed path tokens allow opaque null-origin iframe fetches.
    auth_rt = PlatformRuntime()
    auth_app = create_app(auth_rt, require_auth=True)
    with TestClient(auth_app) as auth_client, TestClient(auth_app) as anon_client:
        # Unauthenticated bare route rejected with 401
        bare_denied = anon_client.get(f"/api/v1/plugin-assets/{plugin_id}/1.0.0/index.html")
        assert bare_denied.status_code == 401
        assert bare_denied.json()["code"] == "unauthenticated"

        # Tampered token rejected with 401
        tampered = anon_client.get(
            f"/api/v1/plugin-assets/s/9999999999..tampered-sig/{plugin_id}/1.0.0/index.html"
        )
        assert tampered.status_code == 401
        assert tampered.json()["code"] == "invalid_asset_token"

        login = auth_client.post(
            "/api/v1/auth/login",
            json={"email": "admin@admin.com", "password": os.environ.get("WHARTTEST_ADMIN_PASSWORD", "123456")},
        )
        assert login.status_code == 200
        assert auth_client.post(f"/api/v1/plugins/{plugin_id}/enable").status_code == 200

        auth_comp = auth_client.get("/api/ui/composition").json()
        signed_url = next(
            item["data"]["iframeUrl"]
            for item in auth_comp["slots"]["page.route"]
            if item["id"] == "quality-iframe.page"
        )
        token_part = signed_url.removeprefix("/api/v1/plugin-assets/s/").split("/", 1)[0]

        # Scope mismatch (token reused for another plugin or version) -> 401
        wrong_ver = anon_client.get(f"/api/v1/plugin-assets/s/{token_part}/{plugin_id}/9.9.9/index.html")
        assert wrong_ver.status_code == 401
        assert wrong_ver.json()["code"] == "invalid_asset_token"
        wrong_pid = anon_client.get(f"/api/v1/plugin-assets/s/{token_part}/com.acme.other/1.0.0/index.html")
        assert wrong_pid.status_code == 401

        # Expired token -> 401
        expired_tok = sign_plugin_asset_token(
            auth_rt._asset_token_secret,
            plugin_id=plugin_id,
            version="1.0.0",
            exp=int(time.time()) - 10,
        )
        expired_res = anon_client.get(f"/api/v1/plugin-assets/s/{expired_tok}/{plugin_id}/1.0.0/index.html")
        assert expired_res.status_code == 401
        assert expired_res.json()["code"] == "invalid_asset_token"
        with pytest.raises(ServiceError) as exc_info:
            auth_rt.verify_plugin_asset_token(expired_tok, plugin_id=plugin_id, version="1.0.0")
        assert exc_info.value.code == "invalid_asset_token"

        # Anonymous fetch using valid signed composition URL (as inside sandbox="allow-scripts" null-origin iframe)
        anon_html = anon_client.get(signed_url)
        assert anon_html.status_code == 200
        assert "<div id='board'>OK</div>" in anon_html.text
        anon_base = signed_url.rsplit("/", 1)[0]
        assert "t2 loaded" in anon_client.get(f"{anon_base}/assets/app.js").text

        # Disabling plugin immediately revokes signed asset serving even before token exp
        assert auth_client.post(f"/api/v1/plugins/{plugin_id}/disable").status_code == 200
        assert anon_client.get(signed_url).status_code == 404


def _compile_binary_t0_extension(
    build_dir: Path, mod_name: str, ver: str, plugin_id: str
) -> tuple[str, bytes]:
    """Compile a native CPython extension (.so/.pyd) so T0 binary zips contain zero .py source."""
    gcc = shutil.which("gcc")
    inc = Path(sysconfig.get_paths()["include"])
    ext_suffix = sysconfig.get_config_var("EXT_SUFFIX") or ".so"
    if not gcc or not (inc / "Python.h").is_file():
        pytest.skip("C compiler or Python.h unavailable for binary T0 extension test")

    build_dir.mkdir(parents=True, exist_ok=True)
    c_src = f"""
#define PY_SSIZE_T_CLEAN
#include <Python.h>

static PyObject* handle_ping(PyObject* self, PyObject* req) {{
    PyObject* query = PyDict_GetItemString(req, "query");
    PyObject* q_obj = query && PyDict_Check(query) ? PyDict_GetItemString(query, "q") : NULL;
    PyObject* q_val = q_obj ? q_obj : PyUnicode_FromString("");
    if (q_obj) Py_INCREF(q_val);
    PyObject* res = Py_BuildValue("{{s:O,s:s,s:O}}", "ok", Py_True, "ver", "{ver}", "echo", q_val);
    Py_DECREF(q_val);
    return res;
}}

static PyObject* handle_version(PyObject* self, PyObject* args) {{
    (void)self;
    (void)args;
    return Py_BuildValue("{{s:s}}", "version", "{ver}");
}}

static PyObject* handle_mcp_ping(PyObject* self, PyObject* args_obj) {{
    (void)self;
    PyObject* msg = PyObject_GetAttrString(args_obj, "msg");
    if (!msg) return NULL;
    PyObject* res = Py_BuildValue("{{s:O,s:s}}", "pong", msg, "ver", "{ver}");
    Py_DECREF(msg);
    return res;
}}

static PyMethodDef helper_methods[] = {{
    {{"handle_ping", handle_ping, METH_O, NULL}},
    {{"handle_version", handle_version, METH_VARARGS, NULL}},
    {{"handle_mcp_ping", handle_mcp_ping, METH_O, NULL}},
    {{NULL, NULL, 0, NULL}}
}};

static PyObject* ext_setup(PyObject* self, PyObject* args) {{
    (void)self;
    PyObject* ctx = NULL;
    PyObject* config = NULL;
    if (!PyArg_ParseTuple(args, "OO", &ctx, &config)) return NULL;

    PyObject* mod = PyImport_ImportModule("{mod_name}");
    if (!mod) return NULL;
    PyObject* f_ping = PyObject_GetAttrString(mod, "handle_ping");
    PyObject* f_ver = PyObject_GetAttrString(mod, "handle_version");
    PyObject* f_mcp = PyObject_GetAttrString(mod, "handle_mcp_ping");
    PyObject* contribute = PyObject_GetAttrString(ctx, "contribute");
    PyObject* pydantic = PyImport_ImportModule("pydantic");
    PyObject* tools_mod = PyImport_ImportModule("wharttest_ai.tools");
    if (!f_ping || !f_ver || !f_mcp || !contribute || !pydantic || !tools_mod) {{
        Py_XDECREF(mod); Py_XDECREF(f_ping); Py_XDECREF(f_ver); Py_XDECREF(f_mcp);
        Py_XDECREF(contribute); Py_XDECREF(pydantic); Py_XDECREF(tools_mod);
        return NULL;
    }}

    PyObject* ret = NULL;
    PyObject* ping_data = Py_BuildValue("{{s:[s,s],s:s}}", "methods", "GET", "POST", "path", "/ping");
    PyObject* ping_args = Py_BuildValue("(sO)", "http.route", f_ping);
    PyObject* ping_kw = Py_BuildValue("{{s:s,s:s,s:s,s:O}}", "id", "{plugin_id}.ping", "label", "Ping", "permission", "project.view", "data", ping_data);
    ret = PyObject_Call(contribute, ping_args, ping_kw);
    Py_DECREF(ping_data); Py_DECREF(ping_args); Py_DECREF(ping_kw);
    if (!ret) goto cleanup;
    Py_DECREF(ret);

    PyObject* ver_data = Py_BuildValue("{{s:s,s:s}}", "method", "GET", "path", "/version");
    PyObject* ver_args = Py_BuildValue("(sO)", "http.route", f_ver);
    PyObject* ver_kw = Py_BuildValue("{{s:s,s:s,s:O}}", "id", "{plugin_id}.version", "label", "Version", "data", ver_data);
    ret = PyObject_Call(contribute, ver_args, ver_kw);
    Py_DECREF(ver_data); Py_DECREF(ver_args); Py_DECREF(ver_kw);
    if (!ret) goto cleanup;
    Py_DECREF(ret);

    PyObject* create_model = PyObject_GetAttrString(pydantic, "create_model");
    PyObject* define_tool = PyObject_GetAttrString(tools_mod, "define_tool");
    PyObject* field_spec = Py_BuildValue("(Os)", (PyObject*)&PyUnicode_Type, "hi");
    PyObject* cm_args = Py_BuildValue("(s)", "_PingInput");
    PyObject* cm_kw = Py_BuildValue("{{s:O}}", "msg", field_spec);
    PyObject* model_cls = (create_model && field_spec && cm_args && cm_kw) ? PyObject_Call(create_model, cm_args, cm_kw) : NULL;
    Py_XDECREF(field_spec); Py_XDECREF(cm_args); Py_XDECREF(cm_kw); Py_XDECREF(create_model);
    if (!model_cls || !define_tool) {{
        Py_XDECREF(model_cls); Py_XDECREF(define_tool);
        goto cleanup;
    }}

    PyObject* empty_tuple = PyTuple_New(0);
    PyObject* dt_kw = Py_BuildValue("{{s:s,s:s,s:s,s:O,s:O}}", "domain", "localdemo", "action", "ping", "description", "Echo tool v{ver}", "input_model", model_cls, "handler", f_mcp);
    PyObject* tool = PyObject_Call(define_tool, empty_tuple, dt_kw);
    Py_DECREF(empty_tuple); Py_DECREF(dt_kw); Py_DECREF(model_cls); Py_DECREF(define_tool);
    if (!tool) goto cleanup;

    PyObject* mcp_args = Py_BuildValue("(sO)", "mcp.tool", tool);
    PyObject* mcp_kw = Py_BuildValue("{{s:s,s:s}}", "id", "{plugin_id}.mcp.ping", "label", "Ping Tool");
    ret = PyObject_Call(contribute, mcp_args, mcp_kw);
    Py_DECREF(tool); Py_DECREF(mcp_args); Py_DECREF(mcp_kw);
    Py_XDECREF(ret);

cleanup:
    Py_DECREF(mod); Py_DECREF(f_ping); Py_DECREF(f_ver); Py_DECREF(f_mcp);
    Py_DECREF(contribute); Py_DECREF(pydantic); Py_DECREF(tools_mod);
    if (PyErr_Occurred()) return NULL;
    Py_RETURN_NONE;
}}

static PyMethodDef ext_methods[] = {{
    {{"setup", ext_setup, METH_VARARGS, NULL}},
    {{"handle_ping", handle_ping, METH_O, NULL}},
    {{"handle_version", handle_version, METH_VARARGS, NULL}},
    {{"handle_mcp_ping", handle_mcp_ping, METH_O, NULL}},
    {{NULL, NULL, 0, NULL}}
}};

static struct PyModuleDef ext_module = {{
    PyModuleDef_HEAD_INIT,
    "{mod_name}",
    NULL,
    -1,
    ext_methods
}};

PyMODINIT_FUNC PyInit_{mod_name}(void) {{
    (void)helper_methods;
    return PyModule_Create(&ext_module);
}}
"""
    c_file = build_dir / f"{mod_name}.c"
    so_name = f"{mod_name}{ext_suffix}"
    so_file = build_dir / so_name
    c_file.write_text(c_src, encoding="utf-8")
    subprocess.run(
        [gcc, "-shared", "-fPIC", "-O2", f"-I{inc}", str(c_file), "-o", str(so_file)],
        check=True,
        capture_output=True,
        text=True,
    )
    return so_name, so_file.read_bytes()












_SIGNED_KEY_ID = "release-2026"


def _trusted_signing_key(monkeypatch: pytest.MonkeyPatch) -> tuple[bytes, str]:
    """Register a fresh Ed25519 key as a trusted package-signing key; return (PEM, keyId)."""
    priv = Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_pem = priv.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")
    monkeypatch.setenv("WHARTTEST_PLUGIN_TRUSTED_PUBKEYS", json.dumps({_SIGNED_KEY_ID: pub_pem}))
    return priv_pem, _SIGNED_KEY_ID


def _attach_signature(
    files: dict[str, bytes | str],
    *,
    private_key_pem: bytes,
    key_id: str = _SIGNED_KEY_ID,
) -> dict[str, bytes | str]:
    """Return `files` plus a valid `wharttest.plugin.sig` covering every file."""
    sig = sign_plugin_package_files(files, private_key_pem=private_key_pem, key_id=key_id)
    return {**files, "wharttest.plugin.sig": sig}




def test_t0_signed_zip_install_routes_mcp_tools_upgrade_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    plugin_id = "com.acme.t0demo"
    build_root = tmp_path / "c_ext_build"
    priv_pem, key_id = _trusted_signing_key(monkeypatch)

    def _build_t0_zip(ver: str) -> bytes:
        # binary 分发包里不允许出现 .py/.pyi/.pyc/.map（scan_directory_no_source），且 T0
        # 只接受平台签名认证的包（unsigned_t0_forbidden），所以 demo 插件既编译成原生扩展，
        # 也用可信 Ed25519 密钥签名；模块名按版本区分以便真正换代码。
        mod_name = f"demo_entry_{ver.replace('.', '_')}"
        so_name, so_bytes = _compile_binary_t0_extension(build_root, mod_name, ver, plugin_id)
        manifest = f"""manifestVersion: 1
id: {plugin_id}
name: T0 Demo Plugin
version: {ver}
apiVersion: "1.x"
kind: module
tier: T0
distribution: binary
description: Local binary T0 plugin v{ver}
entry:
  python: {mod_name}:setup
permissions:
  - project.view
data:
  class: auxiliary
  schema: plugin_t0demo
  retention: keep
signature:
  algo: ed25519
  keyId: {key_id}
  files: wharttest.plugin.sig
"""
        return _make_zip(
            _attach_signature(
                {"wharttest.plugin.yaml": manifest, so_name: so_bytes},
                private_key_pem=priv_pem,
                key_id=key_id,
            )
        )

    with TestClient(create_app(PlatformRuntime())) as client:
        res1 = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("t0demo-1.0.0.zip", _build_t0_zip("1.0.0"), "application/zip")},
        )
        assert res1.status_code == 200, res1.text
        # 已验签的 T0 binary：安装后即启用，路由与 MCP 工具立即可用
        assert res1.json()["unsigned"] is False
        assert res1.json()["enabled"] is True
        ping_res = client.get(f"/api/v1/x/{plugin_id}/ping", params={"q": "hello"})
        assert ping_res.status_code == 200, ping_res.text
        assert ping_res.json() == {"ok": True, "ver": "1.0.0", "echo": "hello"}
        assert client.get(f"/api/v1/x/{plugin_id}/version").json() == {"version": "1.0.0"}

        # MCP tool registered in Platform MCP Server & callable via /mcp JSON-RPC
        mcp_info = client.get("/api/v1/ai/mcp/platform").json()
        assert "wharttest__localdemo_ping" in [t["name"] for t in mcp_info["tools"]]

        regen = client.post("/api/v1/ai/mcp/platform/regenerate-token")
        assert regen.status_code == 200
        mcp_token = regen.json()["rawToken"]
        mcp_call = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {mcp_token}"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "wharttest__localdemo_ping", "arguments": {"msg": "plugin-ok"}},
            },
        )
        assert mcp_call.status_code == 200, mcp_call.text
        mcp_text = mcp_call.json()["result"]["content"][0]["text"]
        assert "plugin-ok" in mcp_text and "1.0.0" in mcp_text

        # Upgrade via a signed v2.0.0 archive (keeps enabled state + really runs the new code)
        res2 = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("t0demo-2.0.0.zip", _build_t0_zip("2.0.0"), "application/zip")},
        )
        assert res2.status_code == 200, res2.text
        assert res2.json()["upgraded"] is True
        assert res2.json()["enabled"] is True
        assert res2.json()["snapshots"] == ["1.0.0", "2.0.0"]
        assert client.get(f"/api/v1/x/{plugin_id}/version").json() == {"version": "2.0.0"}

        # Real code rollback back to 1.0.0
        rb = client.post(f"/api/v1/plugins/{plugin_id}/rollback", json={"targetVersion": "1.0.0"})
        assert rb.status_code == 200, rb.text
        assert rb.json()["rolledBackTo"] == "1.0.0"
        assert client.get(f"/api/v1/x/{plugin_id}/version").json() == {"version": "1.0.0"}

        # Disable removes routes AND unregisters the MCP tool
        assert client.post(f"/api/v1/plugins/{plugin_id}/disable").status_code == 200
        assert client.get(f"/api/v1/x/{plugin_id}/ping").status_code == 404
        mcp_after = client.get("/api/v1/ai/mcp/platform").json()
        assert "wharttest__localdemo_ping" not in [t["name"] for t in mcp_after["tools"]]

        # Purge uninstall deletes disk files & catalog card
        uninstalled = client.post(f"/api/v1/plugins/{plugin_id}/uninstall", json={"retention": "purge"})
        assert uninstalled.status_code == 200
        assert not (tmp_path / "storage" / "plugins" / plugin_id).exists()
        assert client.get(f"/api/v1/market/plugins/{plugin_id}").status_code == 404


def test_restart_reverification_skips_tampered_t0_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重启装载前复验：磁盘上的 T0 包被塞源码 / 签名证据被改 -> 跳过该插件并记事件，其它插件照常加载。"""
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    plugin_id = "com.acme.restartguard"
    other_id = "com.acme.restartother"
    build_root = tmp_path / "c_ext_build"
    priv_pem, key_id = _trusted_signing_key(monkeypatch)

    mod_name = "restart_entry_1_0_0"
    so_name, so_bytes = _compile_binary_t0_extension(build_root, mod_name, "1.0.0", plugin_id)
    t0_manifest = f"""manifestVersion: 1
id: {plugin_id}
name: Restart Guard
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
  schema: plugin_restartguard
  retention: keep
signature:
  algo: ed25519
  keyId: {key_id}
  files: wharttest.plugin.sig
"""
    t0_archive = _make_zip(
        _attach_signature(
            {"wharttest.plugin.yaml": t0_manifest, so_name: so_bytes},
            private_key_pem=priv_pem,
            key_id=key_id,
        )
    )
    other_manifest = f"""manifestVersion: 1
id: {other_id}
name: Restart Neighbour
version: 1.0.0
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
"""
    other_archive = _make_zip({"wharttest.plugin.yaml": other_manifest, "index.html": "<div>ok</div>"})

    rt1 = PlatformRuntime()
    with TestClient(create_app(rt1)) as client:
        up = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("restartguard-1.0.0.zip", t0_archive, "application/zip")},
        )
        assert up.status_code == 200, up.text
        assert up.json()["enabled"] is True
        up_other = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("restartother-1.0.0.zip", other_archive, "application/zip")},
        )
        assert up_other.status_code == 200, up_other.text
        assert plugin_id in rt1.registry
        assert other_id in rt1.registry

    version_dir = storage / "plugins" / plugin_id / "versions" / "1.0.0"
    assert version_dir.is_dir()

    # 1) 共享卷被塞进 Python 源码：重启时源码扫描拦下，插件不装载
    (version_dir / "injected.py").write_text("print('pwned')", encoding="utf-8")
    rt2 = PlatformRuntime()
    with TestClient(create_app(rt2)) as client:
        assert plugin_id not in rt2.registry
        assert client.get(f"/api/v1/x/{plugin_id}/version").status_code == 404
        # 其它插件不受影响：启动没有被单个插件拖垮
        assert other_id in rt2.registry
    skipped = [
        event
        for event in rt2.events
        if event.get("event") == "plugin.load.skipped" and event.get("plugin") == plugin_id
    ]
    assert skipped, rt2.events
    assert skipped[-1]["reason"] == "binary_contains_source"

    # 2) 签名证据被改（只动文本清单，绝不动已在本进程 dlopen 的 .so）：
    #    重跑验签必须发现「安装后内容被改动」，插件不装载。
    (version_dir / "injected.py").unlink()
    manifest_path = version_dir / "wharttest.plugin.yaml"
    manifest_path.write_text(
        manifest_path.read_text(encoding="utf-8") + "# tampered after install\n",
        encoding="utf-8",
    )
    rt3 = PlatformRuntime()
    with TestClient(create_app(rt3)) as client:
        assert plugin_id not in rt3.registry
        assert client.get(f"/api/v1/x/{plugin_id}/version").status_code == 404
        assert other_id in rt3.registry
    skipped = [
        event
        for event in rt3.events
        if event.get("event") == "plugin.load.skipped" and event.get("plugin") == plugin_id
    ]
    assert skipped, rt3.events
    assert skipped[-1]["reason"] == "signature_changed_since_install"


def test_restart_reverification_detects_tampered_binary_in_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """二进制被改的路径：安装放到子进程完成，主进程从不 dlopen 该扩展。

    就地改写一个已经 dlopen 的 .so（同一 inode）会让内存映射的代码页失效，解释器退出时
    析构模块就会 SIGSEGV —— 所以「二进制被篡改」这一路必须在没有任何进程映射它时篡改：
    安装放到子进程里跑，子进程退出后主进程改字节，再用新的 PlatformRuntime 断言装载被跳过。
    """
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    plugin_id = "com.acme.binaryguard"
    build_root = tmp_path / "c_ext_build"
    priv_pem, key_id = _trusted_signing_key(monkeypatch)
    mod_name = "binary_guard_1_0_0"
    so_name, so_bytes = _compile_binary_t0_extension(build_root, mod_name, "1.0.0", plugin_id)
    manifest = f"""manifestVersion: 1
id: {plugin_id}
name: Binary Guard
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
  schema: plugin_binaryguard
  retention: keep
signature:
  algo: ed25519
  keyId: {key_id}
  files: wharttest.plugin.sig
"""
    archive_path = tmp_path / "binaryguard-1.0.0.zip"
    archive_path.write_bytes(
        _make_zip(
            _attach_signature(
                {"wharttest.plugin.yaml": manifest, so_name: so_bytes},
                private_key_pem=priv_pem,
                key_id=key_id,
            )
        )
    )

    child_env = dict(os.environ)
    src_roots = [
        REPO_ROOT / "apps/server/src",
        REPO_ROOT / "packages/ai/src",
        REPO_ROOT / "packages/contracts/src",
        REPO_ROOT / "packages/kernel/src",
        REPO_ROOT / "packages/licensing/src",
        REPO_ROOT / "packages/plugins/src",
        REPO_ROOT / "packages/services/src",
    ]
    inherited = child_env.get("PYTHONPATH")
    child_env["PYTHONPATH"] = os.pathsep.join(
        [str(p) for p in src_roots] + ([inherited] if inherited else [])
    )
    child_env["WHARTTEST_STORAGE_DIR"] = str(storage)
    child_script = (
        "from fastapi.testclient import TestClient\n"
        "from wharttest_server.app import create_app\n"
        "from wharttest_server.runtime import PlatformRuntime\n"
        "rt = PlatformRuntime()\n"
        "with TestClient(create_app(rt)) as client:\n"
        f"    payload = open({str(archive_path)!r}, \"rb\").read()\n"
        "    res = client.post(\"/api/v1/plugins/install-offline\", "
        "files={\"file\": (\"binaryguard-1.0.0.zip\", payload, \"application/zip\")})\n"
        "    assert res.status_code == 200, res.text\n"
        "    assert res.json()[\"enabled\"] is True, res.text\n"
    )
    subprocess.run([sys.executable, "-c", child_script], check=True, env=child_env, cwd=str(REPO_ROOT))

    # 此刻没有任何进程映射这个扩展：就地改字节是安全的
    so_path = storage / "plugins" / plugin_id / "versions" / "1.0.0" / so_name
    assert so_path.is_file()
    so_path.write_bytes(so_path.read_bytes() + b"\x00")

    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        assert plugin_id not in rt.registry
        assert client.get(f"/api/v1/x/{plugin_id}/version").status_code == 404
    skipped = [
        event
        for event in rt.events
        if event.get("event") == "plugin.load.skipped" and event.get("plugin") == plugin_id
    ]
    assert skipped, rt.events
    assert skipped[-1]["reason"] == "signature_changed_since_install"

def test_restart_verification_trusts_package_manifest_over_meta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """顶层 meta 只是展示 / 审计副本：改它的 tier/distribution 不得影响锚点判定。

    信任判定只看 installRecords[version] 与包内 manifest：把 meta 改成 T2/source 之后
    重启，T0 包仍然按 T0 装载（签名照旧校验），不会被「降级」也不被误判篡改。
    """
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    plugin_id = "com.acme.metaguard"
    other_id = "com.acme.metaneighbour"
    build_root = tmp_path / "c_ext_build"
    priv_pem, key_id = _trusted_signing_key(monkeypatch)
    mod_name = "meta_guard_1_0_0"
    so_name, so_bytes = _compile_binary_t0_extension(build_root, mod_name, "1.0.0", plugin_id)
    manifest = f"""manifestVersion: 1
id: {plugin_id}
name: Meta Guard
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
  schema: plugin_metaguard
  retention: keep
signature:
  algo: ed25519
  keyId: {key_id}
  files: wharttest.plugin.sig
"""
    archive = _make_zip(
        _attach_signature(
            {"wharttest.plugin.yaml": manifest, so_name: so_bytes},
            private_key_pem=priv_pem,
            key_id=key_id,
        )
    )
    neighbour_manifest = f"""manifestVersion: 1
id: {other_id}
name: Meta Neighbour
version: 1.0.0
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
"""
    rt1 = PlatformRuntime()
    with TestClient(create_app(rt1)) as client:
        assert client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("metaguard-1.0.0.zip", archive, "application/zip")},
        ).status_code == 200
        assert client.post(
            "/api/v1/plugins/install-offline",
            files={
                "file": (
                    "metaneighbour-1.0.0.zip",
                    _make_zip({"wharttest.plugin.yaml": neighbour_manifest, "index.html": "<div>ok</div>"}),
                    "application/zip",
                )
            },
        ).status_code == 200

    # 只改 meta.json 的 tier/distribution（包内 manifest 仍是 T0/binary）
    meta_path = storage / "plugins" / plugin_id / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["tier"] = "T2"
    meta["distribution"] = "source"
    meta_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")

    rt2 = PlatformRuntime()
    with TestClient(create_app(rt2)) as client:
        # 顶层 meta 被改不影响锚点：插件仍按 T0 装载，邻居也不受影响
        assert plugin_id in rt2.registry
        assert other_id in rt2.registry
        assert client.get("/api/health").status_code == 200
    skipped = [
        event
        for event in rt2.events
        if event.get("event") == "plugin.load.skipped" and event.get("plugin") == plugin_id
    ]
    assert not skipped, rt2.events
    record = json.loads(meta_path.read_text(encoding="utf-8"))["installRecords"]["1.0.0"]
    assert record["tier"] == "T0" and record["distribution"] == "binary"


def test_restart_survives_invalid_meta_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """非法 meta.json 只是让该插件被跳过，绝不让启动抛异常。"""
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    broken_id = "com.acme.brokenmeta"
    other_id = "com.acme.healthymeta"
    broken_manifest = f"""manifestVersion: 1
id: {broken_id}
name: Broken Meta
version: 1.0.0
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
"""
    healthy_manifest = broken_manifest.replace(broken_id, other_id).replace("Broken Meta", "Healthy Meta")
    rt1 = PlatformRuntime()
    with TestClient(create_app(rt1)) as client:
        for pid, manifest in ((broken_id, broken_manifest), (other_id, healthy_manifest)):
            res = client.post(
                "/api/v1/plugins/install-offline",
                files={
                    "file": (
                        f"{pid.split('.')[-1]}-1.0.0.zip",
                        _make_zip({"wharttest.plugin.yaml": manifest, "index.html": "<div>ok</div>"}),
                        "application/zip",
                    )
                },
            )
            assert res.status_code == 200, res.text

    (storage / "plugins" / broken_id / "meta.json").write_text("{ not json", encoding="utf-8")
    rt2 = PlatformRuntime()
    with TestClient(create_app(rt2)) as client:
        assert other_id in rt2.registry
        assert client.get("/api/health").status_code == 200


def test_plugin_route_handler_with_two_positional_params_is_rejected() -> None:
    """多个位置参数（没有 *args）无法安全推断调用形态 → 501，而不是运行期 500。"""

    def _two_positional(a: Any, b: Any) -> Any:
        return None

    with pytest.raises(ServiceError) as unsupported:
        asyncio.run(_invoke_http_route_handler(_two_positional, {"path": "/bad"}))
    assert unsupported.value.code == "plugin_route_call_unsupported"
    assert unsupported.value.http_status == 501


def test_legacy_json_install_rejects_already_installed_plugin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧的 JSON 元数据安装路径：插件已安装时 409，且不再接受客户端 signed 声明。"""
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    plugin_id = "com.acme.legacyinstall"
    manifest = f"""manifestVersion: 1
id: {plugin_id}
name: Legacy Install
version: 1.0.0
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
"""
    with TestClient(create_app(PlatformRuntime())) as client:
        first = client.post(
            "/api/v1/plugins/install-offline",
            files={
                "file": (
                    "legacyinstall-1.0.0.zip",
                    _make_zip({"wharttest.plugin.yaml": manifest, "index.html": "<div>ok</div>"}),
                    "application/zip",
                )
            },
        )
        assert first.status_code == 200, first.text
        again = client.post(
            "/api/v1/plugins/install-offline",
            json={"filename": "legacyinstall-1.0.0.whl", "pluginId": plugin_id, "version": "1.0.0", "signed": True},
        )
        assert again.status_code == 409, again.text
        assert again.json()["code"] == "plugin_already_installed"


def test_unknown_signature_key_id_on_t0_is_recorded_before_reject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T0 包声明了不受信任的 keyId：拒绝安装，但先把 unknown_key_id 事件记下来。"""
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.delenv("WHARTTEST_PLUGIN_TRUSTED_PUBKEYS", raising=False)
    plugin_id = "com.acme.t0unknownkey"
    build_root = tmp_path / "c_ext_build"
    mod_name = "t0_unknown_key_1_0_0"
    so_name, so_bytes = _compile_binary_t0_extension(build_root, mod_name, "1.0.0", plugin_id)
    manifest = f"""manifestVersion: 1
id: {plugin_id}
name: T0 Unknown Key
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
  schema: plugin_t0unknownkey
  retention: keep
signature:
  algo: ed25519
  keyId: unknown-key-2026
  files: wharttest.plugin.sig
"""
    priv = Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    archive = _make_zip(
        _attach_signature(
            {"wharttest.plugin.yaml": manifest, so_name: so_bytes},
            private_key_pem=priv_pem,
            key_id="unknown-key-2026",
        )
    )
    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        res = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("t0unknownkey-1.0.0.zip", archive, "application/zip")},
        )
        assert res.status_code == 400, res.text
        assert res.json()["code"] == "unsigned_t0_forbidden"
    events = [
        event
        for event in rt.events
        if event.get("event") == "plugin.package.unknown_key_id" and event.get("plugin") == plugin_id
    ]
    assert events, rt.events
    assert events[-1]["keyId"] == "unknown-key-2026"

def test_t1_subprocess_tgz_install_spawns_and_stops_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    plugin_id = "com.acme.t1worker"
    manifest = f"""manifestVersion: 1
id: {plugin_id}
name: T1 RPC Worker
version: 1.2.0
apiVersion: "1.x"
kind: integration
tier: T1
distribution: source
source:
  repo: https://github.com/acme/t1worker
  ref: v1.2.0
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
permissions:
  - project.write
capabilities:
  - net:outbound:example.com
data:
  class: none
"""
    archive = _make_tgz({"wharttest.plugin.yaml": manifest, "worker.py": T1_WORKER_SRC})

    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        up = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("t1worker-1.2.0.tar.gz", archive, "application/gzip")},
        )
        assert up.status_code == 200, up.text
        assert up.json()["enabled"] is False
        assert plugin_id not in rt.supervisor.clients

        # Enable spawns real subprocess & handshakes
        en = client.post(f"/api/v1/plugins/{plugin_id}/enable")
        assert en.status_code == 200, en.text
        assert plugin_id in rt.supervisor.clients

        # HTTP dispatch invokes T1 subprocess over JSON-RPC stdio
        sync_res = client.post(f"/api/v1/x/{plugin_id}/sync", json={"project": "DEMO"})
        assert sync_res.status_code == 200, sync_res.text
        payload = sync_res.json()
        assert payload["source"] == "t1-subprocess"
        assert payload["project"] == "DEMO"
        assert payload["synced"] == 3
        assert isinstance(payload["pid"], int)

        # RBAC check enforced (viewer lacks project.write)
        client.post("/api/role", json={"role": "viewer"})
        denied = client.post(f"/api/v1/x/{plugin_id}/sync", json={"project": "DEMO"})
        assert denied.status_code == 403
        assert denied.json()["code"] == "permission_denied"
        client.post("/api/role", json={"role": "admin"})

        # Disable terminates worker process cleanly
        assert client.post(f"/api/v1/plugins/{plugin_id}/disable").status_code == 200
        assert plugin_id not in rt.supervisor.clients
        assert client.post(f"/api/v1/x/{plugin_id}/sync", json={"project": "DEMO"}).status_code == 404


def test_local_plugin_persists_across_pg_and_storage_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, postgres_test_dsn: str
) -> None:
    storage_dir = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage_dir))
    plugin_id = "com.acme.persist-board"
    archive = _make_zip(
        {
            "wharttest.plugin.yaml": f"""manifestVersion: 1
id: {plugin_id}
name: Persist Board
version: 1.0.0
apiVersion: "1.x"
kind: ui
tier: T2
distribution: binary
data:
  class: none
client:
  runtime: iframe
  entry: index.html
  slots:
    - slot: page.route
      id: persist-board.page
      label: Persist Board
      path: /persist-board
      contract: page.route@1
""",
            "index.html": "<!doctype html><html><body>Persist OK</body></html>",
        }
    )

    with TestClient(create_app(database_url=postgres_test_dsn)) as c1:
        up = c1.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("persist-board-1.0.0.zip", archive, "application/zip")},
        )
        assert up.status_code == 200, up.text
        assert c1.post(f"/api/v1/plugins/{plugin_id}/enable").status_code == 200
        assert (
            c1.post(
                f"/api/v1/plugins/{plugin_id}/config",
                json={"projectId": "ecommerce", "config": {"mode": "strict"}},
            ).status_code
            == 200
        )

    # Fresh runtime against same PG database and storage directory
    rt2 = PlatformRuntime(database_url=postgres_test_dsn)
    with TestClient(create_app(rt2)) as c2:
        routes = [r["path"] for r in c2.get("/api/ui/composition").json()["routes"]]
        assert "/persist-board" in routes
        html_res = c2.get(f"/api/v1/plugin-assets/{plugin_id}/1.0.0/index.html")
        assert html_res.status_code == 200
        assert "Persist OK" in html_res.text
        assert rt2.project_patches[("ecommerce", plugin_id)].config == {"mode": "strict"}


def test_local_package_security_rejections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))

    with TestClient(create_app(PlatformRuntime())) as client:
        # 1. Path traversal in zip
        bad_zip = _make_zip({"../evil.txt": "owned", "wharttest.plugin.yaml": "manifestVersion: 1\n"})
        r = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("evil-1.0.0.zip", bad_zip, "application/zip")},
        )
        assert r.status_code == 400
        assert r.json()["code"] == "offline_package_unsafe_archive"

        # 2. Symlink in zip & tgz
        sym_zip = _make_zip({"wharttest.plugin.yaml": "manifestVersion: 1\n"}, symlinks={"link.html": "/etc/passwd"})
        r = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("sym-1.0.0.zip", sym_zip, "application/zip")},
        )
        assert r.status_code == 400
        assert r.json()["code"] == "offline_package_unsafe_archive"

        sym_tgz = _make_tgz({"wharttest.plugin.yaml": "manifestVersion: 1\n"}, symlinks={"link.html": "/etc/passwd"})
        r = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("sym-1.0.0.tgz", sym_tgz, "application/gzip")},
        )
        assert r.status_code == 400
        assert r.json()["code"] == "offline_package_unsafe_archive"

        # 3. Missing manifest
        no_manifest = _make_zip({"index.html": "<html></html>"})
        r = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("nomanifest-1.0.0.zip", no_manifest, "application/zip")},
        )
        assert r.status_code == 400
        assert r.json()["code"] == "offline_package_missing_manifest"

        # 4. Binary wheel containing .py source
        wheel_with_py = _make_zip(
            {
                "wharttest.plugin.yaml": """manifestVersion: 1
id: com.acme.binwheel
name: Binary Wheel
version: 1.0.0
kind: module
tier: T0
distribution: binary
""",
                "plugin.py": "x = 1\n",
            }
        )
        r = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("binwheel-1.0.0.whl", wheel_with_py, "application/zip")},
        )
        assert r.status_code == 400
        assert r.json()["code"] == "binary_contains_source"

        # 4b. 源码扫描同样覆盖非 .whl 归档（.zip / .tar.gz），不能只盯 wheel
        bin_manifest = """manifestVersion: 1
id: com.acme.binarchive
name: Binary Archive
version: 1.0.0
kind: ui
tier: T2
distribution: binary
data:
  class: none
client:
  runtime: iframe
  entry: index.html
  sdk: "^2.0"
"""
        archive_cases = (
            ("binarchive-1.0.0.zip", _make_zip({"wharttest.plugin.yaml": bin_manifest, "plugin.py": "x = 1"})),
            ("binarchive-1.0.0.tar.gz", _make_tgz({"wharttest.plugin.yaml": bin_manifest, "plugin.py": "x = 1"})),
        )
        for archive_name, archive_bytes in archive_cases:
            r = client.post(
                "/api/v1/plugins/install-offline",
                files={"file": (archive_name, archive_bytes, "application/octet-stream")},
            )
            assert r.status_code == 400, r.text
            assert r.json()["code"] == "binary_contains_source"


        # 4b. Binary T0 .zip containing .py source (must NOT bypass T0 redline)
        zip_with_py = _make_zip(
            {
                "wharttest.plugin.yaml": """manifestVersion: 1
id: com.acme.binzip
name: Binary Zip
version: 1.0.0
kind: module
tier: T0
distribution: binary
""",
                "plugin.py": "x = 1\n",
            }
        )
        r = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("binzip-1.0.0.zip", zip_with_py, "application/zip")},
        )
        assert r.status_code == 400
        assert r.json()["code"] == "binary_contains_source"

        # 4c. Binary T0 .tar.gz containing .py source
        tgz_with_py = _make_tgz(
            {
                "wharttest.plugin.yaml": """manifestVersion: 1
id: com.acme.bintgz
name: Binary Tgz
version: 1.0.0
kind: module
tier: T0
distribution: binary
""",
                "sub/plugin.py": "x = 1\n",
            }
        )
        r = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("bintgz-1.0.0.tar.gz", tgz_with_py, "application/gzip")},
        )
        assert r.status_code == 400
        assert r.json()["code"] == "binary_contains_source"

        # 4d. Binary T2 .zip containing .map sourcemap
        t2_with_map = _make_zip(
            {
                "wharttest.plugin.yaml": """manifestVersion: 1
id: com.acme.binmap
name: Binary Map
version: 1.0.0
kind: ui
tier: T2
distribution: binary
client:
  runtime: iframe
  entry: index.html
""",
                "index.html": "<!doctype html><html></html>",
                "assets/app.js.map": '{"version":3}',
            }
        )
        r = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("binmap-1.0.0.zip", t2_with_map, "application/zip")},
        )
        assert r.status_code == 400
        assert r.json()["code"] == "binary_contains_source"

        # 5. Source plugin targeting T0
        src_t0 = _make_zip(
            {
                "wharttest.plugin.yaml": """manifestVersion: 1
id: com.acme.srct0
name: Src T0
version: 1.0.0
kind: integration
tier: T0
distribution: source
source:
  repo: https://github.com/acme/srct0
  ref: v1.0.0
  checksum: sha256:1234
"""
            }
        )
        r = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("srct0-1.0.0.zip", src_t0, "application/zip")},
        )
        assert r.status_code == 400
        assert r.json()["code"] == "source_in_t0_forbidden"

        # 6. kind=core forbidden
        core_pkg = _make_zip(
            {
                "wharttest.plugin.yaml": """manifestVersion: 1
id: com.acme.fakecore
name: Fake Core
version: 1.0.0
kind: core
tier: T0
data:
  class: primary
"""
            }
        )
        r = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("fakecore-1.0.0.zip", core_pkg, "application/zip")},
        )
        assert r.status_code == 400
        assert r.json()["code"] == "core_install_forbidden"

        # 7. Overwriting builtin id rejected 409
        builtin_pkg = _make_zip(
            {
                "wharttest.plugin.yaml": """manifestVersion: 1
id: wharttest.core.identity
name: Hijack
version: 9.9.9
kind: module
tier: T1
data:
  class: none
"""
            }
        )
        r = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("hijack-9.9.9.zip", builtin_pkg, "application/zip")},
        )
        assert r.status_code == 409
        assert r.json()["code"] == "builtin_plugin_protected"

        # 8. Corrupt zip
        r = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("corrupt-1.0.0.zip", b"not-a-zip", "application/zip")},
        )
        assert r.status_code == 400
        assert r.json()["code"] == "offline_package_corrupt_archive"

        # 9. Form override mismatch rejected
        valid_zip = _make_zip(
            {
                "wharttest.plugin.yaml": """manifestVersion: 1
id: com.acme.match
name: Match
version: 1.0.0
kind: module
tier: T1
data:
  class: none
"""
            }
        )
        r = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("match-1.0.0.zip", valid_zip, "application/zip")},
            data={"pluginId": "com.acme.other"},
        )
        assert r.status_code == 400
        assert r.json()["code"] == "offline_package_manifest_mismatch"


def test_offline_package_signature_verification_blocks_spoofed_signed_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))

    unsigned_zip = _make_zip(
        {
            "wharttest.plugin.yaml": """manifestVersion: 1
id: com.acme.spoofed
name: Spoofed Unsigned
version: 1.0.0
apiVersion: "1.x"
kind: ui
tier: T2
distribution: binary
data:
  class: none
client:
  runtime: iframe
  entry: index.html
  slots:
    - slot: page.route
      id: spoofed.page
      label: Spoofed
      path: /spoofed
      contract: page.route@1
""",
            "index.html": "<!doctype html><html><body>unsigned</body></html>",
        }
    )

    with TestClient(create_app(PlatformRuntime())) as client:
        # 1. Spoofing signed="true" in multipart upload or JSON must NOT enable or mark signed
        up = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("spoofed-1.0.0.zip", unsigned_zip, "application/zip")},
            data={"signed": "true"},
        )
        assert up.status_code == 200, up.text
        assert up.json()["unsigned"] is True
        assert up.json()["enabled"] is False

        json_up = client.post(
            "/api/v1/plugins/install-offline",
            json={"filename": "customer-jsonspoof-1.0.0.whl", "signed": True, "version": "1.0.0"},
        )
        assert json_up.status_code == 200, json_up.text
        assert json_up.json()["unsigned"] is True
        assert json_up.json()["enabled"] is False

    # 2. Real Ed25519 signature + trusted pubkey verifies & enables; tampering fails 400
    priv = Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_pem = priv.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")
    monkeypatch.setenv("WHARTTEST_PLUGIN_TRUSTED_PUBKEYS", json.dumps({"release-2026": pub_pem}))

    plugin_id = "com.acme.verified-board"
    html_bytes = b"<!doctype html><html><body>verified-ok</body></html>"
    manifest_template = f"""manifestVersion: 1
id: {plugin_id}
name: Verified Board
version: 1.0.0
apiVersion: "1.x"
kind: ui
tier: T2
distribution: binary
data:
  class: none
client:
  runtime: iframe
  entry: index.html
  slots:
    - slot: page.route
      id: verified-board.page
      label: Verified Board
      path: /verified-board
      contract: page.route@1
"""
    prelim_manifest = manifest_template + "signature:\n  algo: ed25519\n  keyId: release-2026\n  files: wharttest.plugin.sig\n"
    manifest_sha = hashlib.sha256(prelim_manifest.encode("utf-8")).hexdigest()
    # Canonical manifestHash can omit or match exact final file; compute exact manifest text first
    manifest_yaml = (
        manifest_template
        + "signature:\n"
        + "  algo: ed25519\n"
        + "  keyId: release-2026\n"
        + "  files: wharttest.plugin.sig\n"
    )
    _ = manifest_sha
    signed_files = {
        "wharttest.plugin.yaml": manifest_yaml.encode("utf-8"),
        "index.html": html_bytes,
    }
    sig_bytes = sign_plugin_package_files(
        signed_files,
        private_key_pem=priv_pem,
        key_id="release-2026",
    )
    signed_zip = _make_zip({**signed_files, "wharttest.plugin.sig": sig_bytes})

    tampered_zip = _make_zip(
        {
            "wharttest.plugin.yaml": manifest_yaml.encode("utf-8"),
            "index.html": b"<!doctype html><html><body>tampered!</body></html>",
            "wharttest.plugin.sig": sig_bytes,
        }
    )
    extra_file_zip = _make_zip(
        {
            **signed_files,
            "wharttest.plugin.sig": sig_bytes,
            "assets/injected.js": b"alert(1)",
        }
    )

    with TestClient(create_app(PlatformRuntime())) as client:
        ok_resp = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("verified-board-1.0.0.zip", signed_zip, "application/zip")},
        )
        assert ok_resp.status_code == 200, ok_resp.text
        assert ok_resp.json()["unsigned"] is False
        assert ok_resp.json()["enabled"] is True

        bad_resp = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("verified-board-1.0.0.zip", tampered_zip, "application/zip")},
        )
        assert bad_resp.status_code == 400, bad_resp.text
        assert bad_resp.json()["code"] == "offline_package_invalid_signature"

        extra_resp = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("verified-board-1.0.0.zip", extra_file_zip, "application/zip")},
        )
        assert extra_resp.status_code == 400, extra_resp.text
        assert extra_resp.json()["code"] == "offline_package_invalid_signature"


def test_plugin_http_handler_invoked_exactly_once() -> None:
    """签名探测只决定传参方式：handler 自身抛错时不得被二次调用；形态不支持要 501。"""
    calls: list[dict[str, Any]] = []

    def _failing(req: dict[str, Any]) -> Any:
        calls.append(req)
        raise ValueError("handler blew up")

    with pytest.raises(ValueError):
        asyncio.run(_invoke_http_route_handler(_failing, {"path": "/boom"}))
    assert len(calls) == 1

    async def _invoke(handler: Any, req_ctx: dict[str, Any]) -> Any:
        return await _invoke_http_route_handler(handler, req_ctx)

    # 零参 handler 不传参，单参 handler 收到 req_ctx
    assert asyncio.run(_invoke(lambda: {"version": "1.0.0"}, {})) == {"version": "1.0.0"}
    assert asyncio.run(_invoke(lambda req: req["path"], {"path": "/ping"})) == "/ping"
    # 编译扩展 / 内建函数无法内省签名：按宿主约定单参调用一次
    assert asyncio.run(_invoke(list, {"a": 1})) == ["a"]

    # 只有 **kwargs → 用 req_ctx 关键字传参
    assert asyncio.run(_invoke(lambda **kwargs: kwargs["req_ctx"]["path"], {"path": "/kw"})) == "/kw"

    # 纯关键字参数且名为 ctx / context / req_ctx → 用该名传参
    def _ctx_only(*, ctx: dict[str, Any]) -> Any:
        return ctx["path"]

    def _context_only(*, context: dict[str, Any]) -> Any:
        return context["path"]

    assert asyncio.run(_invoke(_ctx_only, {"path": "/ctx"})) == "/ctx"
    assert asyncio.run(_invoke(_context_only, {"path": "/context"})) == "/context"

    # 不支持的形态（位置参数 + 必填关键字混用、多个关键字参数）→ 501，而不是运行期 500
    def _mixed(req: dict[str, Any], *, required: str) -> Any:
        return None

    def _two_kwargs(*, a: Any, b: Any) -> Any:
        return None

    for bad_handler in (_mixed, _two_kwargs):
        with pytest.raises(ServiceError) as unsupported:
            asyncio.run(_invoke_http_route_handler(bad_handler, {"path": "/bad"}))
        assert unsupported.value.code == "plugin_route_call_unsupported"
        assert unsupported.value.http_status == 501


def test_client_declared_signed_flag_is_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """signed 只能来自真实验签结果：表单 / JSON 里的 signed=true 不再被采信。"""
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    plugin_id = "com.acme.unsignedprobe"
    manifest = f"""manifestVersion: 1
id: {plugin_id}
name: Unsigned Probe
version: 1.0.0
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
"""
    archive = _make_zip({"wharttest.plugin.yaml": manifest, "index.html": "<div>ok</div>"})

    with TestClient(create_app(PlatformRuntime())) as client:
        res = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("unsigned-1.0.0.zip", archive, "application/zip")},
            data={"signed": "true"},
        )
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["unsigned"] is True
        assert body["enabled"] is False
        meta_path = tmp_path / "storage" / "plugins" / plugin_id / "meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert meta["signed"] is False

        # JSON 安装路径同样忽略客户端声明的 signed
        res2 = client.post(
            "/api/v1/plugins/install-offline",
            json={
                "filename": "unsigned-json-1.0.0.whl",
                "pluginId": "com.acme.unsignedjson",
                "version": "1.0.0",
                "signed": True,
            },
        )
        assert res2.status_code == 200, res2.text
        assert res2.json()["unsigned"] is True
        assert res2.json()["enabled"] is False


def test_oversized_multipart_rejected_from_content_length() -> None:
    """超过上限的 multipart 上传在读表单之前就被拒，避免整包 spool 到临时文件。"""
    with pytest.raises(ServiceError) as exc:
        _reject_oversized_multipart({"content-length": str(64 * 1024 * 1024)})
    assert exc.value.code == "offline_package_too_large"
    assert exc.value.http_status == 400

    # 合法大小放行
    _reject_oversized_multipart({"content-length": str(1024 * 1024)})
    # 没有 Content-Length（chunked）→ 411，而不是先 spool 再判
    with pytest.raises(ServiceError) as missing:
        _reject_oversized_multipart({})
    assert missing.value.code == "upload_length_required"
    assert missing.value.http_status == 411
    with pytest.raises(ServiceError) as bad:
        _reject_oversized_multipart({"content-length": "not-a-number"})
    assert bad.value.code == "invalid_content_length"


def test_unsigned_t0_package_is_rejected_before_install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """AGENTS §3：T0 只允许平台签名认证的 binary，未验签包必须在写盘/加载前拒绝。"""
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.delenv("WHARTTEST_PLUGIN_TRUSTED_PUBKEYS", raising=False)
    plugin_id = "com.acme.t0unsigned"
    build_root = tmp_path / "c_ext_build"
    mod_name = "unsigned_entry_1_0_0"
    so_name, so_bytes = _compile_binary_t0_extension(build_root, mod_name, "1.0.0", plugin_id)
    manifest = f"""manifestVersion: 1
id: {plugin_id}
name: T0 Unsigned Probe
version: 1.0.0
apiVersion: "1.x"
kind: module
tier: T0
distribution: binary
description: unsigned T0 probe
entry:
  python: {mod_name}:setup
permissions:
  - project.view
data:
  class: auxiliary
  schema: plugin_t0unsigned
  retention: keep
"""
    archive = _make_zip({"wharttest.plugin.yaml": manifest, so_name: so_bytes})

    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        res = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("t0unsigned-1.0.0.zip", archive, "application/zip")},
        )
        assert res.status_code == 400, res.text
        assert res.json()["code"] == "unsigned_t0_forbidden"
        # 落盘前就拒绝：既没有版本目录，也没有任何进程内加载痕迹
        assert not (tmp_path / "storage" / "plugins" / plugin_id).exists()
        assert plugin_id not in rt.registry
        assert client.get(f"/api/v1/x/{plugin_id}/version").status_code == 404


def test_unknown_signature_key_id_is_treated_as_unsigned(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """声明了签名但 keyId 不在可信表：按未签名处理，同时 warning + 审计事件留痕。"""
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.delenv("WHARTTEST_PLUGIN_TRUSTED_PUBKEYS", raising=False)
    plugin_id = "com.acme.unknownkey"
    manifest = f"""manifestVersion: 1
id: {plugin_id}
name: Unknown Key Plugin
version: 1.0.0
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
signature:
  algo: ed25519
  keyId: key-that-does-not-exist
  files: wharttest.plugin.sig
"""
    # 用一个随机私钥签名：签名字节合法，只是 keyId 不受信任
    priv = Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    archive = _make_zip(
        _attach_signature(
            {"wharttest.plugin.yaml": manifest, "index.html": "<div>ok</div>"},
            private_key_pem=priv_pem,
            key_id="key-that-does-not-exist",
        )
    )

    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        res = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("unknownkey-1.0.0.zip", archive, "application/zip")},
        )
        assert res.status_code == 200, res.text
        assert res.json()["unsigned"] is True
        assert res.json()["enabled"] is False
    events = [e for e in rt.events if e.get("event") == "plugin.package.unknown_key_id"]
    assert events, rt.events
    assert events[0]["keyId"] == "key-that-does-not-exist"
    assert events[0]["plugin"] == plugin_id


def test_t0_disable_reupload_enable_persists_across_pg_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, postgres_test_dsn: str
) -> None:
    """PG 快照恢复后，停用期重传再启用的签名 T0 插件重启后仍必须保持 active。"""
    storage_dir = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage_dir))
    monkeypatch.setenv("WHARTTEST_INSTALL_RECORD_SECRET", "pg-t0-install-secret")
    monkeypatch.setenv("WHARTTEST_ASSET_TOKEN_SECRET", "pg-t0-asset-secret")
    priv_pem, key_id = _trusted_signing_key(monkeypatch)
    plugin_id = "com.acme.pgt0cycle"
    mod_name = "pg_t0_cycle_ext"
    so_name, so_bytes = _compile_binary_t0_extension(tmp_path / "build", mod_name, "1.0.0", plugin_id)
    manifest = f"""manifestVersion: 1
id: {plugin_id}
name: PG T0 Cycle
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
  schema: plugin_pg_t0_cycle
  retention: keep
signature:
  algo: ed25519
  keyId: {key_id}
  files: wharttest.plugin.sig
"""
    archive = _make_zip(
        _attach_signature(
            {"wharttest.plugin.yaml": manifest, so_name: so_bytes},
            private_key_pem=priv_pem,
            key_id=key_id,
        )
    )

    rt1 = PlatformRuntime(database_url=postgres_test_dsn)
    with TestClient(create_app(rt1)) as c1:
        up1 = c1.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("pgt0cycle-1.0.0.zip", archive, "application/zip")},
        )
        assert up1.status_code == 200, up1.text
        assert up1.json()["enabled"] is True

        dis = c1.post(f"/api/v1/plugins/{plugin_id}/disable")
        assert dis.status_code == 200, dis.text

        # Wait — during disabled state, same-version reupload keeps enabled=False
        up2 = c1.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("pgt0cycle-1.0.0.zip", archive, "application/zip")},
        )
        assert up2.status_code == 200, up2.text
        assert up2.json()["enabled"] is False

        en = c1.post(f"/api/v1/plugins/{plugin_id}/enable")
        assert en.status_code == 200, en.text
        assert en.json()["state"] == "active"

    # Restart against the same PG database & storage dir
    rt2 = PlatformRuntime(database_url=postgres_test_dsn)
    with TestClient(create_app(rt2)) as c2:
        assert plugin_id in rt2.registry
        assert getattr(rt2.registry[plugin_id], "_deferred_entry", False) is False
        assert rt2.market_state[plugin_id]["enabled"] is True
        entry = next(e for e in (rt2.host.entries if rt2.host else []) if e.id == plugin_id)
        assert entry.state == "active"
        ping = c2.get(f"/api/v1/x/{plugin_id}/ping", params={"q": "pg"})
        assert ping.status_code == 200, ping.text
        assert ping.json()["ver"] == "1.0.0"


def test_whtest_702_same_version_reupload_reruns_setup_on_reenable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-702: 同版本离线重传（覆盖安装）后停用再启用必须重跑新包的 setupAction。

    完成签名只含 version|setupAction|packages、不含包内容哈希；覆盖安装成功路径
    必须失效完成记录，否则启用命中缓存直接 ready，新包的模型/资源准备被静默跳过。
    """
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("WHARTTEST_AUTO_INSTALL_PLUGIN_DEPS", "1")
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    marker = home / "setup_marker.txt"
    pid = "com.acme.reupload702"

    def _archive(marker_value: str) -> bytes:
        # 两版包的清单完全相同（同版本、同 setupAction、无依赖声明），只有 worker 内容不同：
        # setup 落盘的 marker 值从 v1 变 v2，正是完成签名无法区分的场景。
        worker_py = f"""from __future__ import annotations
import json, os, sys
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    m = req.get("method")
    p = req.get("params") or {{}}
    if m == "hello":
        print(json.dumps({{"jsonrpc": "2.0", "id": req["id"], "result": {{"status": "accept", "pluginVersion": "1.0.0", "methods": ["hello", "health", "invoke", "shutdown"], "pid": os.getpid()}}}}), flush=True)
    elif m == "health":
        print(json.dumps({{"jsonrpc": "2.0", "id": req["id"], "result": {{"ok": True}}}}), flush=True)
    elif m == "invoke" and p.get("action") == "setup":
        with open(os.path.join(os.environ["HOME"], "setup_marker.txt"), "w", encoding="utf-8") as fh:
            fh.write({marker_value!r})
        print(json.dumps({{"jsonrpc": "2.0", "id": req["id"], "result": {{"ok": True}}}}), flush=True)
    elif m == "shutdown":
        print(json.dumps({{"jsonrpc": "2.0", "id": req["id"], "result": {{"ok": True}}}}), flush=True)
        break
"""
        manifest = f"""manifestVersion: 1
id: {pid}
name: Reupload Setup
version: 1.0.0
apiVersion: "1.x"
kind: integration
tier: T1
distribution: source
source:
  repo: https://github.com/example/reupload702
  ref: v1.0.0
  lockfile: uv.lock
  build: source
  license: Apache-2.0
  checksum: sha256:0000
entry:
  transport: jsonrpc
  command: ["python", "-u", "worker.py"]
  setupAction: setup
permissions:
  - project.view
data:
  class: none
"""
        return _make_zip({"wharttest.plugin.yaml": manifest, "worker.py": worker_py})

    def _wait_setup_final(client: TestClient) -> dict[str, Any]:
        final: dict[str, Any] = {}
        for _ in range(100):
            st = client.get(f"/api/v1/plugins/{pid}/setup-status")
            assert st.status_code == 200, st.text
            final = st.json()
            if final["state"] in ("ready", "failed"):
                break
            time.sleep(0.05)
        return final

    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        up1 = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("reupload702-1.0.0.zip", _archive("v1"), "application/zip")},
        )
        assert up1.status_code == 200, up1.text
        en1 = client.post(f"/api/v1/plugins/{pid}/enable")
        assert en1.status_code == 200, en1.text
        assert _wait_setup_final(client)["state"] == "ready"
        assert marker.read_text(encoding="utf-8") == "v1"

        # 同版本重传（覆盖安装）：版本号不变，包内容已换成 setup 写 v2 的新包。
        up2 = client.post(
            "/api/v1/plugins/install-offline",
            files={"file": ("reupload702-1.0.0.zip", _archive("v2"), "application/zip")},
        )
        assert up2.status_code == 200, up2.text
        assert up2.json()["upgraded"] is True

        assert client.post(f"/api/v1/plugins/{pid}/disable").status_code == 200
        en2 = client.post(f"/api/v1/plugins/{pid}/enable")
        assert en2.status_code == 200, en2.text
        # 不得命中完成缓存直接 ready：新包的 setupAction 必须重新执行并落 marker=v2。
        assert en2.json()["setup"]["state"] == "initializing", en2.json()
        assert _wait_setup_final(client)["state"] == "ready"
        assert marker.read_text(encoding="utf-8") == "v2"
