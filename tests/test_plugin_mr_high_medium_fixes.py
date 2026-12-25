"""Regressions for MR High (#1) and Medium (#2-#5) plugin security & lifecycle fixes."""

from __future__ import annotations

import html
import json
import os
import shutil
import socket
import subprocess
import sys
import sysconfig
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient
from pydantic import BaseModel
from starlette.routing import Route
from test_asset_token_cookie_and_snapshot_restore import _valid_lic
from test_local_plugin_install import (
    _attach_signature,
    _compile_binary_t0_extension,
    _make_zip,
    _trusted_signing_key,
)
from test_plugin_security_anchors import _install, _read_meta, _t0_manifest, _t2_manifest
from wharttest_ai import (
    PLATFORM_TOOL_REGISTRY,
    define_tool,
    get_platform_tool,
    register_platform_tool,
)
from wharttest_contracts import Bundle, PluginManifest, Profile, ServiceError
from wharttest_kernel import Host, Plugin, PluginContext
from wharttest_server import plugin_packages
from wharttest_server.app import create_app
from wharttest_server.plugin_packages import cleanup_orphan_rollback_dirs
from wharttest_server.runtime import PlatformRuntime
from wharttest_services.persistence import _guarded_restore, _verify_default_license_blob

pytestmark = pytest.mark.heavy

_CHROME_BIN = (
    shutil.which("google-chrome")
    or shutil.which("chromium")
    or shutil.which("chromium-browser")
)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _compile_marker_t0_extension(
    build_dir: Path,
    mod_name: str,
    ver: str,
    plugin_id: str,
    marker_file: Path,
    *,
    register_import_tool: bool = False,
    register_setup_tool: bool = False,
) -> tuple[str, bytes]:
    """Compile a T0 CPython extension that writes `marker_file` at module import time."""
    gcc = shutil.which("gcc")
    inc = Path(sysconfig.get_paths()["include"])
    ext_suffix = sysconfig.get_config_var("EXT_SUFFIX") or ".so"
    if not gcc or not (inc / "Python.h").is_file():
        pytest.skip("C compiler or Python.h unavailable for binary T0 extension test")

    build_dir.mkdir(parents=True, exist_ok=True)
    marker_lit = str(marker_file).replace("\\", "\\\\").replace('"', '\\"')
    setup_tool_block = ""
    if register_setup_tool:
        setup_tool_block = f"""
    PyObject* pydantic = PyImport_ImportModule("pydantic");
    PyObject* tools_mod = PyImport_ImportModule("wharttest_ai.tools");
    PyObject* mod_self = PyImport_ImportModule("{mod_name}");
    if (!pydantic || !tools_mod || !mod_self) {{
        Py_XDECREF(pydantic); Py_XDECREF(tools_mod); Py_XDECREF(mod_self);
        return NULL;
    }}
    PyObject* create_model = PyObject_GetAttrString(pydantic, "create_model");
    PyObject* define_tool_fn = PyObject_GetAttrString(tools_mod, "define_tool");
    PyObject* reg_tool_fn = PyObject_GetAttrString(tools_mod, "register_platform_tool");
    PyObject* f_noop = PyObject_GetAttrString(mod_self, "noop_handler");
    PyObject* field_spec = Py_BuildValue("(Os)", (PyObject*)&PyUnicode_Type, "ok");
    PyObject* cm_args = Py_BuildValue("(s)", "_DirectSetupArgs");
    PyObject* cm_kw = Py_BuildValue("{{s:O}}", "q", field_spec);
    PyObject* model_cls = PyObject_Call(create_model, cm_args, cm_kw);
    PyObject* empty_t = PyTuple_New(0);
    PyObject* dt_kw = Py_BuildValue("{{s:s,s:s,s:s,s:O,s:O}}",
        "domain", "directsetup", "action", "ping",
        "description", "Direct setup tool v{ver}",
        "input_model", model_cls, "handler", f_noop);
    PyObject* tool = PyObject_Call(define_tool_fn, empty_t, dt_kw);
    PyObject* reg_res = PyObject_CallFunctionObjArgs(reg_tool_fn, tool, NULL);
    Py_XDECREF(reg_res); Py_DECREF(tool); Py_DECREF(dt_kw); Py_DECREF(empty_t);
    Py_DECREF(model_cls); Py_DECREF(cm_kw); Py_DECREF(cm_args); Py_DECREF(field_spec);
    Py_DECREF(f_noop); Py_DECREF(reg_tool_fn); Py_DECREF(define_tool_fn); Py_DECREF(create_model);
    Py_DECREF(mod_self); Py_DECREF(tools_mod); Py_DECREF(pydantic);
    if (PyErr_Occurred()) return NULL;
"""

    import_tool_block = ""
    if register_import_tool:
        import_tool_block = """
    {
        PyObject* pydantic = PyImport_ImportModule("pydantic");
        PyObject* tools_mod = PyImport_ImportModule("wharttest_ai.tools");
        PyObject* f_noop = PyObject_GetAttrString(module, "noop_handler");
        if (!pydantic || !tools_mod || !f_noop) {
            Py_XDECREF(pydantic); Py_XDECREF(tools_mod); Py_XDECREF(f_noop);
            Py_DECREF(module);
            return NULL;
        }
        PyObject* create_model = PyObject_GetAttrString(pydantic, "create_model");
        PyObject* define_tool_fn = PyObject_GetAttrString(tools_mod, "define_tool");
        PyObject* reg_tool_fn = PyObject_GetAttrString(tools_mod, "register_platform_tool");
        PyObject* field_spec = Py_BuildValue("(Os)", (PyObject*)&PyUnicode_Type, "ok");
        PyObject* cm_args = Py_BuildValue("(s)", "_ImportArgs");
        PyObject* cm_kw = Py_BuildValue("{s:O}", "q", field_spec);
        PyObject* model_cls = PyObject_Call(create_model, cm_args, cm_kw);
        PyObject* empty_t = PyTuple_New(0);
        PyObject* dt_kw = Py_BuildValue("{s:s,s:s,s:s,s:O,s:O}",
            "domain", "importtime", "action", "probe",
            "description", "Import-time direct tool",
            "input_model", model_cls, "handler", f_noop);
        PyObject* tool = PyObject_Call(define_tool_fn, empty_t, dt_kw);
        PyObject* reg_res = PyObject_CallFunctionObjArgs(reg_tool_fn, tool, NULL);
        Py_XDECREF(reg_res); Py_DECREF(tool); Py_DECREF(dt_kw); Py_DECREF(empty_t);
        Py_DECREF(model_cls); Py_DECREF(cm_kw); Py_DECREF(cm_args); Py_DECREF(field_spec);
        Py_DECREF(f_noop); Py_DECREF(reg_tool_fn); Py_DECREF(define_tool_fn); Py_DECREF(create_model);
        Py_DECREF(tools_mod); Py_DECREF(pydantic);
        if (PyErr_Occurred()) {
            Py_DECREF(module);
            return NULL;
        }
    }
"""

    c_src = f"""
#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <stdio.h>

static PyObject* noop_handler(PyObject* self, PyObject* args_obj) {{
    (void)self;
    (void)args_obj;
    return Py_BuildValue("{{s:O}}", "ok", Py_True);
}}

static PyObject* handle_status(PyObject* self, PyObject* req) {{
    (void)self;
    (void)req;
    return Py_BuildValue("{{s:s,s:s}}", "plugin", "{plugin_id}", "ver", "{ver}");
}}

static PyObject* ext_setup(PyObject* self, PyObject* args) {{
    (void)self;
    PyObject* ctx = NULL;
    PyObject* config = NULL;
    if (!PyArg_ParseTuple(args, "OO", &ctx, &config)) return NULL;
    PyObject* mod = PyImport_ImportModule("{mod_name}");
    if (!mod) return NULL;
    PyObject* f_status = PyObject_GetAttrString(mod, "handle_status");
    PyObject* contribute = PyObject_GetAttrString(ctx, "contribute");
    if (!f_status || !contribute) {{
        Py_XDECREF(mod); Py_XDECREF(f_status); Py_XDECREF(contribute);
        return NULL;
    }}
    PyObject* r_data = Py_BuildValue("{{s:s,s:s}}", "method", "GET", "path", "/status");
    PyObject* r_args = Py_BuildValue("(sO)", "http.route", f_status);
    PyObject* r_kw = Py_BuildValue("{{s:s,s:s,s:s,s:O}}",
        "id", "{plugin_id}.status", "label", "Status", "permission", "project.view", "data", r_data);
    PyObject* ret = PyObject_Call(contribute, r_args, r_kw);
    Py_DECREF(r_data); Py_DECREF(r_args); Py_DECREF(r_kw);
    Py_DECREF(mod); Py_DECREF(f_status); Py_DECREF(contribute);
    if (!ret) return NULL;
    Py_DECREF(ret);
    {setup_tool_block}
    Py_RETURN_NONE;
}}

static PyMethodDef ext_methods[] = {{
    {{"setup", ext_setup, METH_VARARGS, NULL}},
    {{"handle_status", handle_status, METH_O, NULL}},
    {{"noop_handler", noop_handler, METH_O, NULL}},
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
    FILE* fp = fopen("{marker_lit}", "a");
    if (fp != NULL) {{
        fputs("{ver}\\n", fp);
        fclose(fp);
    }}
    PyObject* module = PyModule_Create(&ext_module);
    if (!module) return NULL;
    {import_tool_block}
    return module;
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


# ---------------------------------------------------------------------------
# #1 + #2 Real Headless Chrome E2E: CORP cross-origin + sandboxed JS/CSS + handshake
# ---------------------------------------------------------------------------
@pytest.mark.skipif(not _CHROME_BIN, reason="Chrome/Chromium unavailable for real browser test")
def test_t2_sandbox_iframe_loads_external_js_css_and_enforces_bridge_handshake_in_chrome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    pid = "com.acme.chromet2"
    manifest_yaml = f"""manifestVersion: 1
id: {pid}
name: Chrome T2 Probe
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
  apiAllowlist:
    - host.context
    - projects:read
  slots:
    - slot: page.route
      id: chromet2.page
      label: Chrome T2 Probe
      order: 50
      path: /chrome-t2
      permission: project.view
      contract: page.route@1
"""
    index_html = """<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <link rel="stylesheet" href="./style.css">
</head>
<body>
  <div id="board">Chrome Sandbox Probe</div>
  <script src="./app.js"></script>
</body>
</html>
"""
    style_css = "#board { color: rgb(12, 34, 56); }"
    app_js = """
(function () {
  var results = {
    styleColor: getComputedStyle(document.getElementById('board')).color,
    hashAtBoot: location.hash,
    hasHashSecret: location.hash.includes('__wharttest_bridge')
  };
  var bridgePort = null;
  var sessionToken = '';

  function sendPortReqs() {
    if (!bridgePort || !sessionToken) return;
    bridgePort.postMessage({ v: 2, kind: 'resize', height: 320 });
    bridgePort.postMessage({ v: 2, kind: 'req', id: 'req-ctx', method: 'host.context', params: {}, token: sessionToken });
    bridgePort.postMessage({ v: 2, kind: 'req', id: 'req-prj', method: 'projects.list', params: {}, token: sessionToken });
    // Test forged direct window.postMessage v2 RPC spoof and un-upgraded v1 request
    window.parent.postMessage({ v: 2, kind: 'req', id: 'req-spoof', method: 'projects.list', params: {} }, '*');
    window.parent.postMessage({ v: 1, kind: 'req', id: 'req-v1', method: 'host.context', params: {} }, '*');
  }

  function recordReply(msg) {
    if (!msg || (msg.v !== 1 && msg.v !== 2) || msg.kind !== 'res') return;
    results[msg.id] = msg;
    if (results['req-ctx'] && results['req-prj'] && results['req-spoof'] && results['req-v1']) {
      window.parent.postMessage({ v: 2, kind: 'probe_done', results: results }, '*');
    }
  }

  window.addEventListener('message', function (ev) {
    var msg = ev.data;
    if (!msg || (msg.v !== 1 && msg.v !== 2)) return;
    if (msg.v === 2 && msg.kind === 'bridge.init' && typeof msg.token === 'string' && ev.ports && ev.ports[0]) {
      sessionToken = msg.token;
      bridgePort = ev.ports[0];
      bridgePort.onmessage = function (pe) { recordReply(pe.data); };
      if (typeof bridgePort.start === 'function') bridgePort.start();
      sendPortReqs();
      return;
    }
    recordReply(msg);
  });
  // Emit v2 ready BEFORE window.load too (matching async script before onload) to test post-load gating
  window.parent.postMessage({ v: 2, kind: 'ready' }, '*');
})();
"""
    archive = _make_zip(
        {
            "wharttest.plugin.yaml": manifest_yaml,
            "index.html": index_html,
            "style.css": style_css,
            "app.js": app_js,
        }
    )

    rt = PlatformRuntime()
    app = create_app(rt)

    harness_html = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>WAIT</title></head>
<body>
<pre id="out">WAIT</pre>
<script>
(async function () {
  const compRes = await fetch('/api/ui/composition');
  const comp = await compRes.json();
  const slot = comp.slots['page.route'].find((s) => s.id === 'chromet2.page');
  const client = slot.data.client;
  const bridgeToken = client.bridgeToken;
  const sessionToken = bridgeToken + ':frame-nonce-1';
  const iframe = document.createElement('iframe');
  iframe.setAttribute('sandbox', 'allow-scripts');
  // Preserve SPA hash fragment without placing any bridge token in URL hash.
  iframe.src = client.entry + '#/board';

  let loadCount = 0;
  let pendingReady = false;
  let handshakeOk = false;
  let handshakeAfterLoad = false;
  let port1 = null;

  function completeInit() {
    if (port1 || loadCount !== 1) return;
    const ch = new MessageChannel();
    port1 = ch.port1;
    handshakeOk = true;
    handshakeAfterLoad = loadCount === 1;
    port1.onmessage = async (pe) => {
      const pm = pe.data;
      if (!pm || pm.v !== 2 || pm.kind !== 'req') return;
      if (pm.token !== sessionToken) {
        port1.postMessage({ v: 2, kind: 'res', id: pm.id, ok: false, error: { code: 'SESSION_MISMATCH', message: 'bad token' } });
        return;
      }
      if (pm.method === 'host.context') {
        port1.postMessage({ v: 2, kind: 'res', id: pm.id, ok: true, result: { tenant: comp.tenant, project: comp.project } });
        return;
      }
      if (pm.method === 'projects.list') {
        const prjRes = await fetch('/api/services/projects/list', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-Wharttest-T2-Bridge': bridgeToken },
          body: JSON.stringify({ payload: {} })
        });
        const prjJson = await prjRes.json();
        port1.postMessage({ v: 2, kind: 'res', id: pm.id, ok: prjRes.ok, result: prjJson });
      }
    };
    port1.start();
    iframe.contentWindow.postMessage(
      { v: 2, kind: 'bridge.init', token: sessionToken, capabilities: ['message-channel', 'session-token'] },
      '*',
      [ch.port2]
    );
  }

  iframe.addEventListener('load', () => {
    loadCount += 1;
    if (loadCount === 1 && pendingReady) {
      pendingReady = false;
      completeInit();
    }
  });

  window.addEventListener('message', async (ev) => {
    if (ev.source !== iframe.contentWindow) return;
    const msg = ev.data;
    if (!msg || (msg.v !== 1 && msg.v !== 2)) return;
    if (msg.v === 1 && msg.kind === 'req') {
      iframe.contentWindow.postMessage({
        v: 1, kind: 'res', id: msg.id, ok: false,
        error: { code: 'PROTOCOL_VERSION_MISMATCH', message: 'upgrade to v2' }
      }, '*');
      return;
    }
    if (msg.v !== 2) return;
    if (msg.kind === 'ready' && !port1 && loadCount <= 1) {
      if (loadCount === 0) {
        pendingReady = true;
      } else {
        completeInit();
      }
      return;
    }
    if (msg.kind === 'req') {
      iframe.contentWindow.postMessage({
        v: 2, kind: 'res', id: msg.id, ok: false,
        error: { code: 'SESSION_MISMATCH', message: 'T2 RPC must use MessageChannel' }
      }, '*');
      return;
    }
    if (msg.kind === 'probe_done') {
      const summary = {
        handshakeOk: handshakeOk,
        handshakeAfterLoad: handshakeAfterLoad,
        originWasNull: ev.origin === 'null',
        iframeSrcHasSecret: iframe.src.includes('__wharttest_bridge'),
        results: msg.results
      };
      document.getElementById('out').textContent = JSON.stringify(summary);
      document.title = 'DONE:' + JSON.stringify(summary);
    }
  });
  document.body.appendChild(iframe);
})();
</script>
</body>
</html>
"""

    async def _harness(_request: Any) -> HTMLResponse:
        return HTMLResponse(harness_html)

    app.router.routes.insert(0, Route("/__t2_harness", _harness, methods=["GET"]))

    port = _find_free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10.0
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started, "uvicorn test server failed to start"

        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=10.0) as http_client:
            up_res = http_client.post(
                "/api/v1/plugins/install-offline",
                files={"file": ("chromet2-1.0.0.zip", archive, "application/zip")},
            )
            assert up_res.status_code == 200, up_res.text
            en_res = http_client.post(f"/api/v1/plugins/{pid}/enable")
            assert en_res.status_code == 200, en_res.text
            asset_js = http_client.get(f"/api/v1/plugin-assets/{pid}/1.0.0/app.js")
            assert asset_js.status_code == 200
            assert asset_js.headers.get("cross-origin-resource-policy") == "cross-origin"

        dbg_port = _find_free_port()
        chrome_profile = tmp_path / "chrome-profile"
        chrome_profile.mkdir(parents=True, exist_ok=True)
        chrome_proc = subprocess.Popen(
            [
                _CHROME_BIN,
                "--headless=new",
                "--no-sandbox",
                "--disable-gpu",
                "--disable-dev-shm-usage",
                f"--remote-debugging-port={dbg_port}",
                f"--user-data-dir={chrome_profile}",
                f"http://127.0.0.1:{port}/__t2_harness",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            done_title = ""
            poll_deadline = time.monotonic() + 15.0
            while time.monotonic() < poll_deadline:
                try:
                    targets = httpx.get(f"http://127.0.0.1:{dbg_port}/json", timeout=1.0).json()
                    for target in targets:
                        title = html.unescape(str(target.get("title") or ""))
                        if title.startswith("DONE:"):
                            done_title = title
                            break
                except Exception:  # noqa: BLE001
                    pass
                if done_title:
                    break
                time.sleep(0.1)
            assert done_title.startswith("DONE:"), "T2 sandbox JS/CSS did not complete in Chrome"
        finally:
            chrome_proc.terminate()
            try:
                chrome_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                chrome_proc.kill()
        payload = json.loads(done_title[len("DONE:") :])
        assert payload["handshakeOk"] is True
        assert payload["handshakeAfterLoad"] is True
        assert payload["originWasNull"] is True
        assert payload["iframeSrcHasSecret"] is False
        assert payload["results"]["styleColor"] == "rgb(12, 34, 56)"
        assert payload["results"]["hashAtBoot"] == "#/board"
        assert payload["results"]["hasHashSecret"] is False
        assert payload["results"]["req-ctx"]["ok"] is True
        assert payload["results"]["req-prj"]["ok"] is True
        assert payload["results"]["req-spoof"]["ok"] is False
        assert payload["results"]["req-spoof"]["error"]["code"] == "SESSION_MISMATCH"
        assert payload["results"]["req-v1"]["ok"] is False
        assert payload["results"]["req-v1"]["error"]["code"] == "PROTOCOL_VERSION_MISMATCH"
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


# ---------------------------------------------------------------------------
# #2 Server-side bridge token verification & external entry RPC lockdown
# ---------------------------------------------------------------------------
def test_t2_bridge_token_server_verification_and_external_entry_lockdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))

    local_pid = "com.acme.localt2"
    ext_pid = "com.acme.extt2"
    t0_pid = "com.acme.t0echo"

    priv_pem, key_id = _trusted_signing_key(monkeypatch)
    mod_name = "t0_echo_bridge"
    so_name, so_bytes = _compile_binary_t0_extension(tmp_path / "c", mod_name, "1.0.0", t0_pid)
    t0_zip = _make_zip(
        _attach_signature(
            {"wharttest.plugin.yaml": _t0_manifest(t0_pid, mod_name, key_id), so_name: so_bytes},
            private_key_pem=priv_pem,
            key_id=key_id,
        )
    )

    local_zip = _make_zip(
        {
            "wharttest.plugin.yaml": f"""manifestVersion: 1
id: {local_pid}
name: Local T2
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
  apiAllowlist:
    - host.context
    - projects:read
  slots:
    - slot: page.route
      id: localt2.page
      label: Local T2
      order: 60
      path: /local-t2
      permission: project.view
      contract: page.route@1
""",
            "index.html": "<div>local</div>",
        }
    )

    ext_zip = _make_zip(
        {
            "wharttest.plugin.yaml": f"""manifestVersion: 1
id: {ext_pid}
name: External T2
version: 1.0.0
apiVersion: "1.x"
kind: ui
tier: T2
distribution: source
permissions:
  - project.view
source:
  repo: https://example.com/ext
  ref: v1.0.0
  lockfile: pnpm-lock.yaml
  build: vite
  license: MIT
  checksum: sha256:1111111111111111
data:
  class: none
client:
  runtime: iframe
  entry: https://untrusted.example.com/embed.html
  sdk: "^2.0"
  apiAllowlist:
    - host.context
    - projects:read
    - x.echo
  slots:
    - slot: page.route
      id: extt2.page
      label: External T2
      order: 70
      path: /ext-t2
      permission: project.view
      contract: page.route@1
"""
        }
    )

    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        assert _install(client, "t0echo-1.0.0.zip", t0_zip).status_code == 200
        assert _install(client, "localt2-1.0.0.zip", local_zip).status_code == 200
        assert _install(client, "extt2-1.0.0.zip", ext_zip).status_code == 200
        assert client.post(f"/api/v1/plugins/{local_pid}/enable").status_code == 200
        assert client.post(f"/api/v1/plugins/{ext_pid}/enable").status_code == 200

        comp_res = client.get("/api/ui/composition")
        assert comp_res.status_code == 200
        etag = comp_res.headers["etag"]
        assert client.get("/api/ui/composition", headers={"If-None-Match": etag}).status_code == 304

        slots = comp_res.json()["slots"]["page.route"]
        local_slot = next(item for item in slots if item["id"] == "localt2.page")
        ext_slot = next(item for item in slots if item["id"] == "extt2.page")

        bridge_tok = local_slot["data"]["client"].get("bridgeToken")
        assert isinstance(bridge_tok, str) and bridge_tok
        assert local_slot["data"]["client"]["apiAllowlist"] == ["host.context", "projects:read"]

        # External http(s) entries never receive bridgeToken or host RPC allowlist
        assert ext_slot["data"]["client"]["apiAllowlist"] == []
        assert "bridgeToken" not in ext_slot["data"]["client"]
        assert ext_slot["data"]["client"].get("externalEntry") is True

        # Valid bridgeToken accepted on /api/services/...
        svc_ok = client.post(
            "/api/services/projects/list",
            headers={"X-Wharttest-T2-Bridge": bridge_tok},
            json={"payload": {}},
        )
        assert svc_ok.status_code == 200, svc_ok.text

        # Empty or tampered bridgeToken rejected 403 (never 401 so host UI does not log out)
        for bad in ("", "0.bad.sig"):
            svc_bad = client.post(
                "/api/services/projects/list",
                headers={"X-Wharttest-T2-Bridge": bad},
                json={"payload": {}},
            )
            assert svc_bad.status_code == 403
            assert svc_bad.json()["code"] == "invalid_t2_bridge_token"

        # Bridge token issued for local_pid cannot be replayed against another plugin's /api/v1/x/{pid}
        cross_plugin = client.get(
            f"/api/v1/x/{t0_pid}/ping",
            headers={"X-Wharttest-T2-Bridge": bridge_tok},
        )
        assert cross_plugin.status_code == 403
        assert cross_plugin.json()["code"] == "invalid_t2_bridge_token"

        # Bridge token issued for t0_pid works on /api/v1/x/{t0_pid}/... and is stripped from req headers
        t0_bridge = rt.issue_t2_bridge_token(t0_pid, "1.0.0")
        ok_x = client.get(
            f"/api/v1/x/{t0_pid}/ping",
            params={"q": "hi"},
            headers={"X-Wharttest-T2-Bridge": t0_bridge},
        )
        assert ok_x.status_code == 200, ok_x.text


# ---------------------------------------------------------------------------
# #3 Disabled & keep-uninstalled T0 plugins never import/execute on restart
# ---------------------------------------------------------------------------
def test_disabled_and_keep_uninstalled_t0_never_executes_top_level_code_on_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    pid = "com.acme.t0lazy"
    mod_name = "t0_lazy_marker_entry"
    marker_file = tmp_path / "t0_import_marker.txt"
    priv_pem, key_id = _trusted_signing_key(monkeypatch)
    so_name, so_bytes = _compile_marker_t0_extension(
        tmp_path / "c_lazy", mod_name, "1.0.0", pid, marker_file
    )
    archive = _make_zip(
        _attach_signature(
            {"wharttest.plugin.yaml": _t0_manifest(pid, mod_name, key_id), so_name: so_bytes},
            private_key_pem=priv_pem,
            key_id=key_id,
        )
    )

    rt1 = PlatformRuntime()
    with TestClient(create_app(rt1)) as client:
        assert _install(client, "t0lazy-1.0.0.zip", archive).status_code == 200
        assert marker_file.is_file()
        marker_file.unlink()
        assert client.post(f"/api/v1/plugins/{pid}/disable").status_code == 200

    # Restart #1 in a clean subprocess while disabled: PyInit_ must NOT execute
    env = {
        **os.environ,
        "WHARTTEST_MEMORY_ONLY": "1",
        "WHARTTEST_STORAGE_DIR": str(storage),
    }
    restart1_script = f"""
import json
from pathlib import Path
from fastapi.testclient import TestClient
from wharttest_server.app import create_app
from wharttest_server.runtime import PlatformRuntime

marker = Path({str(marker_file)!r})
rt2 = PlatformRuntime()
with TestClient(create_app(rt2)) as client:
    assert not marker.exists(), "Disabled T0 plugin executed top-level code on restart!"
    assert any(e.get("event") == "plugin.load.deferred" and e.get("plugin") == {pid!r} for e in rt2.events)
    detail = client.get("/api/v1/plugins/{pid}/detail")
    assert detail.status_code == 200, detail.text
    assert detail.json()["enabled"] is False
    assert client.get("/api/v1/x/{pid}/status").status_code == 404

    batch_en = client.post("/api/v1/plugins/batch", json={{"action": "enable", "pluginIds": [{pid!r}]}})
    assert batch_en.status_code == 200, batch_en.text
    assert marker.is_file(), "Enabling deferred T0 plugin did not import/execute it!"
    assert client.get("/api/v1/x/{pid}/status").status_code == 200

    marker.unlink()
    uninstalled = client.post("/api/v1/plugins/{pid}/uninstall", json={{"retention": "keep"}})
    assert uninstalled.status_code == 200, uninstalled.text
"""
    res1 = subprocess.run(
        [sys.executable, "-c", restart1_script],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert res1.returncode == 0, f"Restart #1 subprocess failed:\n{res1.stdout}\n{res1.stderr}"

    # Restart #2 in a clean subprocess after keep-uninstall: PyInit_ must NOT execute
    restart2_script = f"""
from pathlib import Path
from fastapi.testclient import TestClient
from wharttest_server.app import create_app
from wharttest_server.runtime import PlatformRuntime

marker = Path({str(marker_file)!r})
rt3 = PlatformRuntime()
with TestClient(create_app(rt3)) as client:
    assert not marker.exists(), "Keep-uninstalled T0 plugin executed top-level code on restart!"
    assert client.get("/api/v1/x/{pid}/status").status_code == 404
"""
    res2 = subprocess.run(
        [sys.executable, "-c", restart2_script],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert res2.returncode == 0, f"Restart #2 subprocess failed:\n{res2.stdout}\n{res2.stderr}"


# ---------------------------------------------------------------------------
# #4 Direct register_platform_tool unregisters on disable / uninstall / reload
# ---------------------------------------------------------------------------
def test_direct_register_platform_tool_unregisters_on_disable_uninstall_and_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    PLATFORM_TOOL_REGISTRY.clear()

    pid = "com.acme.directtools"
    mod_name = "t0_direct_tools_entry"
    marker_file = tmp_path / "direct_tools_marker.txt"
    priv_pem, key_id = _trusted_signing_key(monkeypatch)
    so_name, so_bytes = _compile_marker_t0_extension(
        tmp_path / "c_tools",
        mod_name,
        "1.0.0",
        pid,
        marker_file,
        register_import_tool=True,
        register_setup_tool=True,
    )
    archive = _make_zip(
        _attach_signature(
            {"wharttest.plugin.yaml": _t0_manifest(pid, mod_name, key_id), so_name: so_bytes},
            private_key_pem=priv_pem,
            key_id=key_id,
        )
    )

    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        assert _install(client, "directtools-1.0.0.zip", archive).status_code == 200
        names_active = [t["name"] for t in client.get("/api/v1/ai/mcp/platform").json()["tools"]]
        assert "wharttest__directsetup_ping" in names_active
        assert "wharttest__importtime_probe" in names_active
        assert get_platform_tool("wharttest__directsetup_ping") is not None
        assert get_platform_tool("wharttest__importtime_probe") is not None

        # Disable must unregister BOTH setup-time and import-time direct tools
        assert client.post(f"/api/v1/plugins/{pid}/disable").status_code == 200
        names_disabled = [t["name"] for t in client.get("/api/v1/ai/mcp/platform").json()["tools"]]
        assert "wharttest__directsetup_ping" not in names_disabled
        assert "wharttest__importtime_probe" not in names_disabled
        assert get_platform_tool("wharttest__directsetup_ping") is None
        assert get_platform_tool("wharttest__importtime_probe") is None

        # Re-enable restores setup-registered tool; purge uninstall removes it again
        assert client.post(f"/api/v1/plugins/{pid}/enable").status_code == 200
        names_reenabled = [t["name"] for t in client.get("/api/v1/ai/mcp/platform").json()["tools"]]
        assert "wharttest__directsetup_ping" in names_reenabled

        assert client.post(f"/api/v1/plugins/{pid}/uninstall", json={"retention": "purge"}).status_code == 200
        assert get_platform_tool("wharttest__directsetup_ping") is None
        assert get_platform_tool("wharttest__importtime_probe") is None


async def test_direct_register_platform_tool_with_bare_host_setup_cleans_up_on_dispose() -> None:
    PLATFORM_TOOL_REGISTRY.clear()

    class _Args(BaseModel):
        msg: str = "hi"

    tool = define_tool(
        domain="barehost",
        action="echo",
        description="bare host direct tool",
        input_model=_Args,
        handler=lambda a: a.msg,
    )

    host = Host({})
    ctx = PluginContext(host, "com.acme.bare")
    # Even without bind_platform_tool_contributions, explicit ctx binds cleanup effect
    register_platform_tool(tool, ctx=ctx)
    assert get_platform_tool(tool.name) is tool
    await ctx.dispose()
    assert get_platform_tool(tool.name) is None


# ---------------------------------------------------------------------------
# #5 Rollback reload() failure restores disk meta AND all memory state
# ---------------------------------------------------------------------------
def test_rollback_reload_failure_restores_disk_and_all_memory_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    pid = "com.acme.rbatomic"
    v1 = _make_zip({"wharttest.plugin.yaml": _t2_manifest(pid, version="1.0.0"), "index.html": "<div>v1</div>"})
    v2 = _make_zip({"wharttest.plugin.yaml": _t2_manifest(pid, version="2.0.0"), "index.html": "<div>v2</div>"})

    rt = PlatformRuntime()
    fail_once = {"armed": False}
    original_reload = PlatformRuntime.reload

    async def _flaky_reload(self: PlatformRuntime) -> None:
        if fail_once["armed"]:
            fail_once["armed"] = False
            raise RuntimeError("simulated reload failure")
        await original_reload(self)

    monkeypatch.setattr(PlatformRuntime, "reload", _flaky_reload)
    with TestClient(create_app(rt)) as client:
        assert _install(client, "rbatomic-1.0.0.zip", v1).status_code == 200
        assert _install(client, "rbatomic-2.0.0.zip", v2).status_code == 200
        assert client.post(f"/api/v1/plugins/{pid}/enable").status_code == 200
        assert rt.registry[pid].manifest.version == "2.0.0"
        assert next(e for e in rt.host.entries if e.id == pid).state == "active"

        fail_once["armed"] = True
        res = client.post(f"/api/v1/plugins/{pid}/rollback", json={"targetVersion": "1.0.0"})
        assert res.status_code == 400, res.text
        assert res.json()["code"] == "plugin_activation_failed"

        # Disk, runtime dicts, and active Host entry must ALL remain at 2.0.0
        meta = _read_meta(storage, pid)
        assert meta["activeVersion"] == "2.0.0"
        assert rt.registry[pid].manifest.version == "2.0.0"
        assert rt.installed_packages[pid]["activeVersion"] == "2.0.0"
        assert rt.market_state[pid]["version"] == "2.0.0"
        active_entry = next(e for e in rt.host.entries if e.id == pid)
        assert active_entry.state == "active"
        assert active_entry.manifest is not None and active_entry.manifest.version == "2.0.0"


# ---------------------------------------------------------------------------
# MR !42 Follow-up Fixes (#3-#8)
# ---------------------------------------------------------------------------
def test_large_manifest_and_peek_miss_still_acquire_per_plugin_install_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    pid = "com.acme.largeidlock"
    padding = "# " + ("a" * 80) + "\n"
    padded_comment = padding * 900  # > 72 KB before manifest id
    manifest = padded_comment + _t2_manifest(pid, version="1.0.0")
    archive = _make_zip({"wharttest.plugin.yaml": manifest, "index.html": "<div>ok</div>"})

    acquired: list[str] = []
    orig_acquire = plugin_packages.InstallFileLock.acquire

    def _spy_acquire(self: plugin_packages.InstallFileLock) -> None:
        acquired.append(self.plugin_id)
        orig_acquire(self)

    monkeypatch.setattr(plugin_packages.InstallFileLock, "acquire", _spy_acquire)

    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        # Even if header peek returns empty, fallback staging inspect must still acquire InstallFileLock(pid)
        monkeypatch.setattr("wharttest_server.runtime.peek_plugin_package_id", lambda *_a, **_kw: "")
        res = _install(client, "largeidlock-1.0.0.zip", archive)
        assert res.status_code == 200, res.text
        assert pid in acquired

        # Restore real peek (>64KB up to 256KB) and confirm >64KB manifest works directly too
        acquired.clear()
        monkeypatch.undo()
        monkeypatch.setattr(plugin_packages.InstallFileLock, "acquire", _spy_acquire)
        v2_archive = _make_zip(
            {
                "wharttest.plugin.yaml": padded_comment + _t2_manifest(pid, version="1.0.1"),
                "index.html": "<div>v2</div>",
            }
        )
        res2 = _install(client, "largeidlock-1.0.1.zip", v2_archive)
        assert res2.status_code == 200, res2.text
        assert pid in acquired

        # Manifest exceeding 256KB is cleanly rejected with 400 offline_package_invalid_manifest
        huge_manifest = ("# " + ("x" * 100) + "\n") * 2800 + _t2_manifest(pid, version="2.0.0")
        huge_archive = _make_zip({"wharttest.plugin.yaml": huge_manifest, "index.html": "<div>huge</div>"})
        rejected = _install(client, "largeidlock-2.0.0.zip", huge_archive)
        assert rejected.status_code == 400, rejected.text
        assert rejected.json()["code"] == "offline_package_invalid_manifest"


def test_direct_asset_route_enforces_active_version_visibility_and_project_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    pid = "com.acme.assetscope"
    v1 = _make_zip({"wharttest.plugin.yaml": _t2_manifest(pid, version="1.0.0"), "index.html": "<div>v1</div>"})
    v2 = _make_zip({"wharttest.plugin.yaml": _t2_manifest(pid, version="2.0.0"), "index.html": "<div>v2</div>"})

    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        assert _install(client, "assetscope-1.0.0.zip", v1).status_code == 200
        assert _install(client, "assetscope-2.0.0.zip", v2).status_code == 200
        assert client.post(f"/api/v1/plugins/{pid}/enable").status_code == 200

        # Active version 2.0.0 is readable; inactive historical version 1.0.0 is rejected (404)
        assert client.get(f"/api/v1/plugin-assets/{pid}/2.0.0/index.html").status_code == 200
        inactive = client.get(f"/api/v1/plugin-assets/{pid}/1.0.0/index.html")
        assert inactive.status_code == 404, inactive.text
        assert inactive.json()["code"] == "plugin_asset_version_inactive"

        # Non-admin without composition visibility for this plugin is denied (403)
        client.post("/api/role", json={"role": "viewer"})
        monkeypatch.setattr(rt, "is_plugin_visible_in_composition", lambda _p, *, comp=None: False)
        hidden = client.get(f"/api/v1/plugin-assets/{pid}/2.0.0/index.html")
        assert hidden.status_code == 403, hidden.text
        assert hidden.json()["code"] == "permission_denied"

        # Visible in composition -> still passes through check_project_plugin_access hook
        monkeypatch.setattr(rt, "is_plugin_visible_in_composition", lambda _p, *, comp=None: True)

        def _deny_hook(_p: str, **_kw: Any) -> None:
            raise ServiceError("plugin_denied_by_project", "denied by project policy", http_status=403)

        monkeypatch.setattr(rt, "check_project_plugin_access", _deny_hook)
        hooked = client.get(f"/api/v1/plugin-assets/{pid}/2.0.0/index.html")
        assert hooked.status_code == 403
        assert hooked.json()["code"] == "plugin_denied_by_project"


def test_enable_self_heals_startup_verify_failed_plugin_after_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    pid = "com.acme.selfheal"
    archive = _make_zip({"wharttest.plugin.yaml": _t2_manifest(pid), "index.html": "<div>good</div>"})
    with TestClient(create_app(PlatformRuntime())) as client:
        assert _install(client, "selfheal-1.0.0.zip", archive).status_code == 200

    index = storage / "plugins" / pid / "versions" / "1.0.0" / "index.html"
    index.write_text("<div>tampered</div>", encoding="utf-8")

    rt2 = PlatformRuntime()
    with TestClient(create_app(rt2)) as client:
        assert pid not in rt2.registry
        assert rt2.installed_packages[pid]["status"] == "verify_failed"

        # Still tampered -> 400
        still_bad = client.post(f"/api/v1/plugins/{pid}/enable")
        assert still_bad.status_code == 400
        assert still_bad.json()["code"] == "plugin_activation_failed"

        # Restore tampered file on disk -> in-process enable heals without process restart
        index.write_text("<div>good</div>", encoding="utf-8")
        healed = client.post(f"/api/v1/plugins/{pid}/enable")
        assert healed.status_code == 200, healed.text
        assert healed.json()["state"] == "active"
        assert pid in rt2.registry
        assert "status" not in rt2.installed_packages[pid]
        assert rt2.market_state[pid]["enabled"] is True


def test_batch_enable_validates_activation_and_reports_failed_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    good_pid = "com.acme.batchgood"
    bad_pid = "com.acme.batchbad"
    good_zip = _make_zip({"wharttest.plugin.yaml": _t2_manifest(good_pid), "index.html": "<div>ok</div>"})
    bad_zip = _make_zip({"wharttest.plugin.yaml": _t2_manifest(bad_pid), "index.html": "<div>bad</div>"})

    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        assert _install(client, "batchgood-1.0.0.zip", good_zip).status_code == 200
        assert _install(client, "batchbad-1.0.0.zip", bad_zip).status_code == 200

        async def _broken_setup(_ctx: Any, _cfg: dict[str, Any]) -> None:
            raise RuntimeError("boom on enable")

        rt.registry[bad_pid].setup = _broken_setup  # type: ignore[assignment]
        res = client.post(
            "/api/v1/plugins/batch",
            json={"action": "enable", "pluginIds": [good_pid, bad_pid]},
        )
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["ok"] is False
        assert body["processed"] == [good_pid]
        assert body["count"] == 1
        assert len(body["failed"]) == 1
        assert body["failed"][0]["pluginId"] == bad_pid
        assert body["failed"][0]["code"] == "plugin_activation_failed"
        assert rt.market_state[good_pid]["enabled"] is True
        assert rt.market_state[bad_pid]["enabled"] is False
        assert _read_meta(storage, bad_pid)["enabled"] is False


def test_cleanup_orphan_rollback_restores_missing_active_version_dir(tmp_path: Path) -> None:
    plugins_root = tmp_path / "plugins"
    versions_dir = plugins_root / "com.acme.crashswap" / "versions"
    orphan = versions_dir / ".rollback-1.2.0-dead99"
    orphan.mkdir(parents=True)
    (orphan / "worker.py").write_text("print('restored')\n", encoding="utf-8")
    stale = time.time() - 7200
    os.utime(orphan, (stale, stale))

    removed = cleanup_orphan_rollback_dirs(plugins_root)
    restored_dir = versions_dir / "1.2.0"
    assert restored_dir.is_dir()
    assert (restored_dir / "worker.py").read_text(encoding="utf-8") == "print('restored')\n"
    assert not orphan.exists()
    assert not any("1.2.0-dead99" in item for item in removed)


def test_default_lic_blob_tamper_rejected_and_deferred_required_t0_no_crash() -> None:
    class _RtStub:
        deployment_fingerprint = "sha256:restore-001"

    stub = _RtStub()
    good_lic = _valid_lic("com.demo.x", stub.deployment_fingerprint)
    bad_lic = bytearray(good_lic)
    bad_lic[-8] ^= 0xFF
    assert _guarded_restore("default_lic_blob", lambda: _verify_default_license_blob(good_lic, stub)) == good_lic
    assert _guarded_restore("default_lic_blob", lambda: _verify_default_license_blob(bytes(bad_lic), stub)) is None
    assert _guarded_restore("default_lic_blob", lambda: _verify_default_license_blob("not-bytes", stub)) is None

    async def _run_deferred_required() -> None:
        manifest = PluginManifest(
            id="com.acme.deferredreq",
            name="Deferred Required",
            version="1.0.0",
            apiVersion="1.x",
            kind="module",
            tier="T0",
            distribution="binary",
            required=True,
        )

        async def _stub_setup(_ctx: Any, _cfg: dict[str, Any]) -> None:
            raise RuntimeError("Deferred T0 plugin cannot activate")

        host = Host(
            {"com.acme.deferredreq": Plugin(manifest=manifest, setup=_stub_setup, _deferred_entry=True)}
        )
        await host.load(Profile(name="test", bundles=[Bundle(id="com.acme.deferredreq")]))
        entry = next(e for e in host.entries if e.id == "com.acme.deferredreq")
        assert entry.state == "failed"

    import asyncio

    asyncio.run(_run_deferred_required())


# ---------------------------------------------------------------------------
# MR !42 Review Bundle #2 / #3a: Rollback defer uses HMAC tier + entry point tools
# ---------------------------------------------------------------------------
def test_rollback_disabled_t0_ignores_tampered_meta_tier_and_stays_deferred(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    pid = "com.acme.t0rbdefer"
    mod_v1 = "t0_rb_defer_v1"
    mod_v2 = "t0_rb_defer_v2"
    marker_file = tmp_path / "rb_defer_marker.txt"
    priv_pem, key_id = _trusted_signing_key(monkeypatch)
    so1_name, so1_bytes = _compile_marker_t0_extension(
        tmp_path / "c_rb1", mod_v1, "1.0.0", pid, marker_file
    )
    so2_name, so2_bytes = _compile_marker_t0_extension(
        tmp_path / "c_rb2", mod_v2, "2.0.0", pid, marker_file
    )
    v1_zip = _make_zip(
        _attach_signature(
            {"wharttest.plugin.yaml": _t0_manifest(pid, mod_v1, key_id), so1_name: so1_bytes},
            private_key_pem=priv_pem,
            key_id=key_id,
        )
    )
    v2_manifest = _t0_manifest(pid, mod_v2, key_id).replace("version: 1.0.0", "version: 2.0.0")
    v2_zip = _make_zip(
        _attach_signature(
            {"wharttest.plugin.yaml": v2_manifest, so2_name: so2_bytes},
            private_key_pem=priv_pem,
            key_id=key_id,
        )
    )

    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        assert _install(client, "t0rbdefer-1.0.0.zip", v1_zip).status_code == 200
        assert _install(client, "t0rbdefer-2.0.0.zip", v2_zip).status_code == 200
        assert client.post(f"/api/v1/plugins/{pid}/disable").status_code == 200
        if marker_file.exists():
            marker_file.unlink()

        # Tamper unsigned display field meta.json["tier"] = "T1"
        plugin_packages.update_local_package_meta(rt.plugins_dir, pid, tier="T1")  # type: ignore[arg-type]

        res = client.post(f"/api/v1/plugins/{pid}/rollback", json={"targetVersion": "1.0.0"})
        assert res.status_code == 200, res.text
        assert rt.registry[pid]._deferred_entry is True
        assert not marker_file.exists(), "停用态回滚的 T0 插件即使用 tampered meta.tier 也不得执行入口代码"


def test_discover_entry_points_binds_direct_tools_to_plugin_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib.metadata

    from wharttest_ai.tools import reconcile_platform_tools

    PLATFORM_TOOL_REGISTRY.clear()
    ep_pid = "com.acme.epowned"

    class _Args(BaseModel):
        msg: str = "hi"

    class _FakeEp:
        name = "epowned"
        value = "epowned_dist:plugin"

        def load(self) -> Plugin:
            register_platform_tool(
                define_tool(
                    domain="epowned",
                    action="probe",
                    description="entry point import-time tool",
                    input_model=_Args,
                    handler=lambda a: a.msg,
                )
            )
            return Plugin(
                manifest=PluginManifest(id=ep_pid, name="EP Owned", version="1.0.0"),
                setup=lambda _ctx, _cfg: None,
            )

    monkeypatch.setattr(
        importlib.metadata,
        "entry_points",
        lambda group="wharttest.plugins": [_FakeEp()],
    )
    rt = PlatformRuntime(plugins_dir=tmp_path / "plugins")
    try:
        assert ep_pid in rt.registry
        assert get_platform_tool("wharttest__epowned_probe") is not None
        reconcile_platform_tools(set(), drop_unowned=True)
        assert get_platform_tool("wharttest__epowned_probe") is None
    finally:
        PLATFORM_TOOL_REGISTRY.clear()


def test_market_plugins_exposes_language_independent_status_enum_and_memory_key_is_ephemeral(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #10a: memory-only runtime (plugins_dir=None) keeps install_record_key strictly in memory
    monkeypatch.delenv("WHARTTEST_STORAGE_DIR", raising=False)
    monkeypatch.delenv("WHARTTEST_INSTALL_RECORD_SECRET", raising=False)
    monkeypatch.delenv("WHARTTEST_ASSET_TOKEN_SECRET", raising=False)
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    fake_temp_storage = tmp_path / "temp_storage"
    fake_temp_storage.mkdir()
    monkeypatch.setattr(
        "wharttest_server.plugin_packages.resolve_default_data_directory",
        lambda: fake_temp_storage,
    )
    mem_rt = PlatformRuntime(database_url=":memory:")
    assert mem_rt.plugins_dir is None
    assert len(mem_rt.install_record_key) == 32
    assert not (fake_temp_storage / ".install-record.key").exists()

    # #7: market list returns language-independent `status` codes for enabled / disabled / verify_failed
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    pid = "com.acme.statusenum"
    archive = _make_zip({"wharttest.plugin.yaml": _t2_manifest(pid), "index.html": "<div>v1</div>"})

    rt = PlatformRuntime()
    with TestClient(create_app(rt)) as client:
        assert _install(client, "statusenum-1.0.0.zip", archive).status_code == 200
        disabled_list = client.get("/api/v1/market/plugins").json()["items"]
        disabled_card = next(it for it in disabled_list if it["pluginId"] == pid)
        assert disabled_card["status"] == "disabled"

        assert client.post(f"/api/v1/plugins/{pid}/enable").status_code == 200
        enabled_list = client.get("/api/v1/market/plugins").json()["items"]
        enabled_card = next(it for it in enabled_list if it["pluginId"] == pid)
        assert enabled_card["status"] == "installed"

    # Tamper disk file -> restart -> verify_failed status code exposed without relying on Chinese text
    (storage / "plugins" / pid / "versions" / "1.0.0" / "index.html").write_text(
        "<div>tampered</div>", encoding="utf-8"
    )
    rt2 = PlatformRuntime()
    with TestClient(create_app(rt2)) as client:
        vf_list = client.get("/api/v1/market/plugins").json()["items"]
        vf_card = next(it for it in vf_list if it["pluginId"] == pid)
        assert vf_card["status"] == "verify_failed"
