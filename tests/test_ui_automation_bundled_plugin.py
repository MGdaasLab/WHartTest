"""Unit & end-to-end integration tests for bundled `com.wharttest.ui-automation` plugin."""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import io
import json
import os
import re
import socket
import socketserver
import sys
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from wharttest_ai.tools import PLATFORM_TOOL_REGISTRY
from wharttest_contracts.manifest import PluginManifest
from wharttest_server.app import create_app
from wharttest_server.runtime import PlatformRuntime
from wharttest_server.runtime.install_dispatch import _plugin_wants_outbound_targets

pytestmark = pytest.mark.heavy

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "bundled-plugins" / "ui-automation"
BACKEND_DIR = PLUGIN_DIR / "backend"  # 后端 worker 与同级模块在 backend/
PLUGIN_ID = "com.wharttest.ui-automation"

_TINY_JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"


def _load_modules() -> dict[str, Any]:
    """Load ui-automation modules under isolated sys.modules aliases to avoid colliding with sibling plugins."""
    plugin_path = str(BACKEND_DIR)
    cache_key = "_wharttest_ui_automation_loaded"
    cached = sys.modules.get(cache_key)
    if cached is not None:
        return cached  # type: ignore[return-value]

    # Temporarily place PLUGIN_DIR first on sys.path while loading its local imports cleanly.
    prev_path = list(sys.path)
    saved_collisions: dict[str, Any] = {}
    local_names = (
        "redact",
        "outbound",
        "outbound_proxy",
        "store",
        "browser_engine",
        "ai_prompts",
        "script_export",
        "host_context",
        "worker",
    )
    for name in local_names:
        if name in sys.modules:
            saved_collisions[name] = sys.modules.pop(name)
    sys.path.insert(0, plugin_path)
    loaded: dict[str, Any] = {}
    try:
        for name in local_names:
            spec = importlib.util.spec_from_file_location(name, BACKEND_DIR / f"{name}.py")
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            sys.modules[name] = mod
            spec.loader.exec_module(mod)
            loaded[name] = mod
    finally:
        sys.path[:] = prev_path
        for name in local_names:
            sys.modules.pop(name, None)
        sys.modules.update(saved_collisions)

    sys.modules[cache_key] = loaded  # type: ignore[assignment]
    return loaded


# ---------- Unit Tests: Outbound Guard, Redaction, AI Prompts, Exporters ----------


def test_outbound_guard_blocks_dangerous_schemes_and_metadata_ips() -> None:
    mods = _load_modules()
    outbound = mods["outbound"]
    allowlist = ("127.0.0.0/8", "192.168.0.0/16")

    # Allowed: intranet IP & localhost — but only because the project whitelist names them
    ok_local = outbound.validate_url("http://127.0.0.1:8080/login", resolve_dns=False, allowed=allowlist)
    assert ok_local.hostname == "127.0.0.1"
    ok_priv = outbound.validate_url(
        "/dashboard", base_url="http://192.168.20.50:3000", resolve_dns=False, allowed=allowlist
    )
    assert ok_priv.url == "http://192.168.20.50:3000/dashboard"

    # Blocked schemes & userinfo (judged before the whitelist)
    for bad in (
        "file:///etc/passwd",
        "javascript:alert(1)",
        "data:text/html,<h1>hi</h1>",
        "http://user:pass@127.0.0.1/app",
        "ftp://10.0.0.1/file",
    ):
        with pytest.raises(outbound.OutboundError) as exc:
            outbound.validate_url(bad, resolve_dns=False, allowed=allowlist)
        assert exc.value.code == "invalid_url"

    # Blocked cloud metadata & link-local IPs — no whitelist entry opens them
    for blocked in (
        "http://169.254.169.254/latest/meta-data/",
        "http://100.100.100.200/latest/meta-data/",
        "http://[fd00:ec2::254]/latest/meta-data/",
        "http://[::ffff:169.254.169.254]/",
        "http://0.0.0.0/",
    ):
        with pytest.raises(outbound.OutboundError) as exc:
            outbound.validate_url(blocked, resolve_dns=False, allowed=[*allowlist, "0.0.0.0/0", "::/0"])
        assert exc.value.code == "target_blocked"

    assert outbound.is_allowed_subrequest("http://127.0.0.1:8080/app.js", allowed=allowlist) is True
    assert outbound.is_allowed_subrequest("file:///etc/hosts", allowed=allowlist) is False
    assert outbound.is_allowed_subrequest("http://169.254.169.254/latest", allowed=allowlist) is False
    assert outbound.is_allowed_subrequest("http://metadata.google.internal/", allowed=allowlist) is False


def test_outbound_guard_enforces_project_outbound_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    """WHTEST-948：浏览器访问受项目出网白名单管控，与 api-testing 同一套 fail-closed 语义。"""
    mods = _load_modules()
    outbound = mods["outbound"]

    def refusal(url: str, allowed: Any, *, base_url: str = "") -> Any:
        with pytest.raises(outbound.OutboundError) as exc:
            outbound.validate_url(url, base_url=base_url, resolve_dns=False, allowed=allowed)
        return exc.value

    # Empty / missing whitelist denies everything — loopback and intranet included.
    for url in ("http://127.0.0.1:8080/login", "http://localhost/", "http://10.0.0.5/", "http://8.8.8.8/"):
        err = refusal(url, ())
        assert err.code == "target_not_allowed", url
        assert "尚未配置" in err.message
    assert outbound.is_allowed_subrequest("http://127.0.0.1:8080/app.js") is False
    # Unparseable entries are dropped, never widened into a match.
    assert outbound.is_allowed_subrequest("http://127.0.0.1:8080/app.js", allowed=["", "  ", "not a target!"]) is False

    # IP literal entry: exact address only; CIDR entry: any address inside.
    assert outbound.validate_url("http://127.0.0.1:8080/", resolve_dns=False, allowed=["127.0.0.1"]).port == 8080
    assert refusal("http://127.0.0.2/", ["127.0.0.1"]).code == "target_not_allowed"
    inside = outbound.validate_url("http://10.1.2.3:3000/", resolve_dns=False, allowed=["10.0.0.1/8"])
    assert inside.hostname == "10.1.2.3" and inside.addresses == ("10.1.2.3",)
    assert refusal("http://127.0.0.1/", ["10.0.0.0/8"]).code == "target_not_allowed"
    # IPv6-mapped spelling of an allowlisted IPv4 address is the same address.
    mapped = outbound.validate_url("http://[::ffff:10.1.2.3]/", resolve_dns=False, allowed=["10.0.0.0/8"])
    assert mapped.hostname == "::ffff:10.1.2.3"

    # Hostname entry: exact match, case-insensitive, one trailing root dot tolerated; no suffix match.
    for host in ("app.test", "APP.Test", "app.test."):
        assert outbound.validate_url(f"http://{host}/x", resolve_dns=False, allowed=["app.test"]).hostname == "app.test"
    assert refusal("http://sub.app.test/", ["app.test"]).code == "target_not_allowed"
    assert refusal("http://app.test/", ["xapp.test"]).code == "target_not_allowed"

    # The refusal names the target and tells the admin where to add it.
    err = refusal("http://192.168.9.9/", ["10.0.0.0/8"])
    assert err.code == "target_not_allowed" and "192.168.9.9" in err.message and "白名单" in err.message

    # A hostname without a hostname entry is judged by its resolved addresses: every one of
    # them must land in an IP / CIDR entry, a single outside address refuses the whole target.
    lookups: list[tuple[str, int]] = []
    answers = {
        "mixed.test": ["10.0.0.5", "8.8.8.8"],
        "inside.test": ["10.0.0.6", "10.0.0.7"],
        "blocked.test": ["169.254.169.254"],
    }

    def fake_resolve(host: str, port: int, *, timeout: float = 0.0) -> list[str]:
        lookups.append((host, port))
        return list(answers[host])

    monkeypatch.setattr(outbound, "resolve_host", fake_resolve)
    assert outbound.validate_url("http://inside.test:3000/", allowed=["10.0.0.0/8"]).addresses == ("10.0.0.6", "10.0.0.7")
    assert refusal("http://mixed.test/", ["10.0.0.0/8"]).code == "target_not_allowed"
    # ... and a hostname entry admits the host whatever DNS returns (block check still applies).
    assert outbound.validate_url("http://mixed.test/", allowed=["mixed.test"]).addresses == ("10.0.0.5", "8.8.8.8")
    with pytest.raises(outbound.OutboundError) as exc:
        outbound.validate_url("http://blocked.test/", allowed=["blocked.test", "169.254.0.0/16"])
    assert exc.value.code == "target_blocked"
    # Resolution failure is a clean error, never a fall-through to "allowed".
    monkeypatch.setattr(outbound, "resolve_host", lambda host, port, *, timeout=0.0: [])
    assert refusal("http://inside.test/", ["10.0.0.0/8"]).code == "target_not_allowed"
    with pytest.raises(outbound.OutboundError) as exc:
        outbound.validate_url("http://inside.test/", allowed=["10.0.0.0/8"])
    assert exc.value.code == "dns_error"

    # The page.route guard applies the same rule to redirects and subresources.
    monkeypatch.setattr(outbound, "resolve_host", fake_resolve)
    guard = outbound.SubrequestGuard(["10.0.0.0/8", "cdn.test"])
    assert guard.allows("http://10.0.0.5:3000/app.js") is True
    assert guard.allows("http://inside.test/lib.js") is True  # resolved inside the CIDR
    assert guard.allows("http://mixed.test/lib.js") is False  # one address outside
    assert guard.allows("http://cdn.test/lib.js") is True  # exact hostname entry
    assert guard.allows("http://127.0.0.1:8080/app.js") is False
    assert guard.allows("http://169.254.169.254/latest") is False
    assert guard.allows("http://metadata.google.internal/") is False
    assert guard.allows("file:///etc/hosts") is False
    assert guard.allows("chrome://settings") is False
    assert guard.allows("data:text/css,a{}") is True
    assert guard.allows("blob:http://10.0.0.5:3000/uuid") is True
    assert guard.allows("about:blank") is True
    assert guard.allows("") is False
    assert guard.allows("http://[::ffff:10.1.2.3]/x.js") is True
    assert guard.allows("http://blocked.test/x.js") is False
    # DNS is consulted once per host per browser context.
    fresh = outbound.SubrequestGuard(["10.0.0.0/8"])
    lookups.clear()
    for _ in range(5):
        fresh.allows("http://inside.test/a.js")
        fresh.allows("http://inside.test/b.js")
    assert lookups == [("inside.test", 80)]
    # Hostname-only or empty whitelists never trigger a lookup: nothing an IP answer could match.
    lookups.clear()
    assert outbound.SubrequestGuard(["app.test"]).allows("http://other.test/x.js") is False
    assert outbound.SubrequestGuard(()).allows("http://other.test/x.js") is False
    assert lookups == []


def test_manifest_declares_outbound_capability_for_whitelist_injection() -> None:
    """WHTEST-948：清单声明 outbound:http 且作用域为 project，宿主才会注入项目出网白名单。"""
    manifest = yaml.safe_load((PLUGIN_DIR / "wharttest.plugin.yaml").read_text(encoding="utf-8"))
    assert "outbound:http" in manifest["capabilities"]
    model = PluginManifest.model_validate(manifest)
    assert model.client is not None and model.client.scope == "project"
    assert _plugin_wants_outbound_targets(model) is True


def test_runtime_cases_suites_runs_ai_and_exporters(tmp_path: Path) -> None:
    mods = _load_modules()
    store_mod = mods["store"]
    worker_mod = mods["worker"]

    def fake_runner(
        cases: list[dict[str, Any]],
        *,
        environment: Any,
        element_map: dict[str, Any],
        artifact_saver: Any,
        cancel_event: Any,
        stop_on_fail: bool,
        headless_override: Any,
        data_dir: Any,
        on_progress: Any,
        allowed_targets: Any = None,
        trace_saver: Any = None,
    ) -> tuple[str, list[dict[str, Any]], int, int, int, int, str]:
        results = []
        passed = failed = 0
        for idx, case in enumerate(cases):
            shot_id = artifact_saver(_TINY_JPEG_BYTES)
            if idx == 0:
                passed += 1
                results.append(
                    {
                        "caseId": case["id"],
                        "code": case["code"],
                        "name": case["name"],
                        "status": "passed",
                        "durationMs": 420,
                        "message": "",
                        "lastUrl": "http://127.0.0.1:8080/dashboard",
                        "screenshotId": shot_id,
                        "traceArtifactId": "",
                        "steps": [
                            {
                                "stepId": case["steps"][0]["id"],
                                "no": 1,
                                "name": "打开登录页",
                                "action": "goto",
                                "target": "",
                                "value": "http://127.0.0.1:8080/login",
                                "status": "passed",
                                "durationMs": 180,
                                "message": "已打开",
                                "screenshotId": shot_id,
                                "locatorHealed": False,
                                "usedLocator": None,
                                "domSnapshot": "",
                            }
                        ],
                    }
                )
            else:
                failed += 1
                results.append(
                    {
                        "caseId": case["id"],
                        "code": case["code"],
                        "name": case["name"],
                        "status": "failed",
                        "durationMs": 510,
                        "message": "Timeout waiting for #old-btn",
                        "lastUrl": "http://127.0.0.1:8080/login",
                        "screenshotId": shot_id,
                        "traceArtifactId": "",
                        "steps": [
                            {
                                "stepId": case["steps"][0]["id"],
                                "no": 1,
                                "name": "点击提交",
                                "action": "click",
                                "target": "#old-btn",
                                "value": "",
                                "status": "failed",
                                "durationMs": 510,
                                "message": "Timeout waiting for #old-btn",
                                "screenshotId": shot_id,
                                "locatorHealed": False,
                                "usedLocator": {"strategy": "css", "value": "#old-btn"},
                                "domSnapshot": '<button data-testid="submit-v2">确认登录</button>',
                            }
                        ],
                    }
                )
            if on_progress:
                on_progress(results, passed, failed, 0, 0)
        return "done", results, passed, failed, 0, 0, ""

    st = store_mod.UiAutomationStore(tmp_path / "ua-data")
    rt = worker_mod.UiAutomationRuntime(st)
    host = {"tenantId": "t-1", "projectId": "p-ui", "userId": "u-1", "userDisplayName": "Alice", "outboundTargets": ["127.0.0.1"]}

    # 1. The plugin no longer owns environments. Where the system under test is (project
    #    environment: address + variables) and where the run executes (execution node) are two
    #    different things, both resolved by the host and injected in _host; the CRUD actions are gone.
    env_id = "env-staging"
    node = {"nodeId": "node-1", "name": "CI 测试机", "status": "online", "osName": "posix", "arch": "amd64"}
    scoped = {
        **host,
        "environment": {
            "id": env_id,
            "name": "Staging",
            "baseUrl": "http://127.0.0.1:8080",
            "variables": [
                {"key": "ADMIN_USER", "value": "alice"},
                {"key": "ADMIN_PASSWORD", "value": "SuperSecret99!"},
            ],
        },
        "executionNode": node,
    }
    for gone in (
        "environments/create",
        "environments/update",
        "environments/delete",
        "environments/set-default",
        "environments/list",
        "environments/get",
    ):
        with pytest.raises(ValueError, match="Unsupported action"):
            rt.handle_invoke(gone, {"_host": host, "id": env_id, "name": "x", "baseUrl": "http://127.0.0.1:1"})

    # No node selected: a whart-ui run (节点引擎) never starts on a guessed node; the
    # Playwright step engine keeps its own thread path and no longer demands a node.
    refused = rt.handle_invoke(
        "runs/start",
        {"_host": scoped, "projectVersionId": "v-1", "caseIds": ["c-none"], "environmentId": env_id, "engine": "whart-ui"},
    )
    assert refused["ok"] is False and refused["code"] == "node_missing"

    # 2. Create two UI cases (inline locators; no review workflow anymore). 元素库已下线
    #    （t-1094）：步骤定位器只来自步骤自身的 locator 字段，不再有 pageId / elementId 引用。
    c1 = rt.handle_invoke(
        "cases/create",
        {
            "_host": host,
            "projectVersionId": "v-1",
            "name": "管理员正常登录",
            "module": "认证中心",
            "priority": "P0",
            "steps": [
                {"action": "goto", "name": "打开登录页", "value": "/login"},
                {"action": "fill", "name": "输入密码", "locator": {"strategy": "css", "value": "#pwd"}, "value": "{{ADMIN_PASSWORD}}"},
                {"action": "click", "name": "点击登录", "locator": {"strategy": "testid", "value": "login-submit"}, "screenshot": True},
                {"action": "assert", "name": "验证跳转", "assertType": "urlContains", "expected": "/dashboard"},
            ],
        },
    )
    assert c1["ok"] is True
    c1_id = c1["item"]["id"]
    assert c1["item"]["code"] == "UIC-0001"
    # 步骤投影不再有元素库引用语义：pageId / elementId 恒为空串。
    assert c1["item"]["steps"][2]["pageId"] == "" and c1["item"]["steps"][2]["elementId"] == ""

    c2 = rt.handle_invoke(
        "cases/create",
        {
            "_host": host,
            "projectVersionId": "v-1",
            "name": "=FORMULA_CHECK",
            "module": "认证中心",
            "priority": "P1",
            "steps": [{"action": "click", "name": "点击旧按钮", "locator": {"strategy": "css", "value": "#old-btn"}}],
        },
    )
    assert c2["ok"] is True
    c2_id = c2["item"]["id"]

    # 评审流转已整体移除（用例只看执行结果）：用例没有 status 字段、没有评审动作、
    # 编辑不再打回任何评审状态。
    assert "status" not in c1["item"], "创建投影不返回评审 status 字段"
    r_upd = rt.handle_invoke("cases/update", {"_host": host, "id": c1_id, "description": "已补充说明"})
    assert r_upd["ok"] is True and "status" not in r_upd["item"], "编辑投影不返回评审 status 字段"
    r_req = rt.handle_invoke(
        "cases/update",
        {
            "_host": host,
            "id": c1_id,
            "requirements": [{"id": "req-1", "code": "REQ-0001", "title": "用户管理模块"}],
        },
    )
    assert r_req["ok"] is True
    assert r_req["item"]["requirements"] == [
        {"id": "req-1", "code": "REQ-0001", "title": "用户管理模块"}
    ]
    # cases/review 动作已从 worker 注册表移除：fail-closed（未知动作）。
    with pytest.raises(ValueError, match="Unsupported action"):
        rt.handle_invoke("cases/review", {"_host": host, "id": c1_id, "reviewAction": "submit"})

    # 4. Suite creation + script preview & zip export (must compile as valid Python & never leak secret!)
    suite = rt.handle_invoke(
        "suites/create",
        {
            "_host": host,
            "projectVersionId": "v-1",
            "name": "登录回归套件",
            "caseIds": [c1_id, c2_id],
            "stopOnFail": False,
        },
    )
    assert suite["ok"] is True
    suite_id = suite["item"]["id"]

    preview = rt.handle_invoke(
        "exports/script-preview", {"_host": scoped, "suiteId": suite_id, "environmentId": env_id}
    )
    assert preview["ok"] is True
    assert "SuperSecret99!" not in preview["code"]
    assert "get_by_test_id('login-submit')" in preview["code"]
    compile(preview["code"], preview["filename"], "exec")  # syntactically valid Python

    z_res = rt.handle_invoke("exports/script-zip", {"_host": scoped, "suiteId": suite_id, "environmentId": env_id})
    assert z_res["ok"] is True and z_res["mimeType"] == "application/zip"
    z_bytes = base64.b64decode(z_res["contentBase64"])
    with zipfile.ZipFile(io.BytesIO(z_bytes), "r") as zf:
        names = set(zf.namelist())
        assert {"conftest.py", "requirements.txt", "README.md"}.issubset(names)
        py_files = [n for n in names if n.endswith(".py") and n != "conftest.py"]
        assert len(py_files) == 1
        assert "SuperSecret99!" not in zf.read(py_files[0]).decode("utf-8")

    # CSV formula injection neutralization
    csv_res = rt.handle_invoke("exports/cases", {"_host": host, "projectVersionId": "v-1"})
    assert csv_res["ok"] is True
    csv_text = base64.b64decode(csv_res["contentBase64"]).decode("utf-8")
    assert "'=FORMULA_CHECK" in csv_text

    # 5. Execute suite through the node orchestration protocol (切片E): runs/start 只落
    # queued + 计划；截图经 artifacts/import-chunk 入库；node-result 驱动逐条结果落库。
    run_start = rt.handle_invoke(
        "runs/start",
        {
            "_host": scoped,
            "projectVersionId": "v-1",
            "suiteIds": [suite_id],
            "nodeId": "node-1",
            "environmentId": env_id,
        },
    )
    assert run_start["ok"] is True, run_start
    assert run_start["mode"] == "node" and run_start["item"]["status"] == "queued"
    assert run_start["item"]["nodeName"] == "CI 测试机" and run_start["item"]["nodeId"] == "node-1"
    assert run_start["plan"][0]["kind"] == "steps"
    run_id = run_start["item"]["id"]

    # 截图走节点产物通道：JPEG 字节分块导入，回传的 artifactId 就是步骤行 screenshotId。
    imported = rt.handle_invoke(
        "artifacts/import-chunk",
        {
            "_host": host,
            "runId": run_id,
            "name": "whart-ui-01-step.png",
            "mime": "image/jpeg",
            "seq": 1,
            "total": 1,
            "contentB64": base64.b64encode(_TINY_JPEG_BYTES).decode("ascii"),
        },
    )
    assert imported["ok"] is True and imported["artifactId"], imported
    shot_id = str(imported["artifactId"])

    def _drive_case(case_id: str, code: str, name: str, *, ok: bool) -> None:
        steps = [
            {
                "index": 1,
                "status": "passed" if ok else "failed",
                "message": "已点击提交" if ok else "Timeout waiting for #old-btn；页面已迁移至 data-testid=submit-v2",
                "usedLocator": None if ok else {"strategy": "css", "value": "#old-btn"},
                "locatorHealed": False,
                "screenshot": "step.png",
                "durationMs": 120 if ok else 510,
            }
        ]
        res = rt.handle_invoke(
            "runs/node-result",
            {
                "_host": host,
                "runId": run_id,
                "caseId": case_id,
                "exitCode": 0 if ok else 1,
                "timedOut": False,
                "message": "节点 whart-ui steps 执行成功（exit 0）。" if ok else "节点 whart-ui steps 执行失败（exit 1）。",
                "outRecord": {
                    "caseId": case_id,
                    "code": code,
                    "name": name,
                    "status": "passed" if ok else "failed",
                    "passed": 1 if ok else 0,
                    "failed": 0 if ok else 1,
                    "error": 0,
                    "durationMs": 120 if ok else 510,
                    "finalUrl": "http://127.0.0.1:8080/dashboard" if ok else "http://127.0.0.1:8080/login",
                    "steps": steps,
                    "screenshots": ["step.png"],
                },
                "durationMs": 120 if ok else 510,
                "caseStatus": "passed" if ok else "failed",
                "screenshotArtifactIds": [shot_id],
                "screenshots": [{"artifactId": shot_id, "name": "whart-ui-01-step.png", "srcName": "step.png"}],
            },
        )
        assert res["ok"] is True, res

    nxt = rt.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    assert nxt["done"] is False and nxt["case"]["caseId"] == c1_id
    _drive_case(c1_id, "UIC-0001", "管理员正常登录", ok=True)
    nxt2 = rt.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    assert nxt2["done"] is False and nxt2["case"]["caseId"] == c2_id
    _drive_case(c2_id, nxt2["case"]["code"], nxt2["case"]["name"], ok=False)
    done = rt.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    assert done["done"] is True and done["status"] == "finished"
    fin = rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": run_id})
    assert fin["ok"] is True
    final_run = rt.handle_invoke("runs/get", {"_host": host, "runId": run_id})["item"]
    assert final_run["status"] == "done"
    assert final_run["passed"] == 1 and final_run["failed"] == 1 and final_run["passRate"] == 50
    # The run records snapshots of both: the base environment it ran against and the node it ran on.
    assert final_run["environmentId"] == env_id and final_run["environmentName"] == "Staging"
    assert final_run["nodeId"] == "node-1" and final_run["nodeName"] == "CI 测试机"
    assert final_run["headless"] is True
    # Nothing the host resolved beyond address + variables reaches a response (headers, functions, DB credentials).
    assert "db-pass-secret" not in json.dumps(final_run, ensure_ascii=False)

    assert final_run["results"][0]["steps"][0]["screenshotId"] == shot_id
    art = rt.handle_invoke("artifacts/get", {"_host": host, "artifactId": shot_id})
    assert art["ok"] is True and base64.b64decode(art["dataBase64"]) == _TINY_JPEG_BYTES

    # Cross-project IDOR check on screenshot artifact
    other_host = {**host, "projectId": "p-other"}
    denied_art = rt.handle_invoke("artifacts/get", {"_host": other_host, "artifactId": shot_id})
    assert denied_art["ok"] is False and denied_art["code"] == "not_found"

    # HTML report skeleton: every screenshot is a `wht-shot:<artifactId>:<sizeBytes>` placeholder the
    # page resolves (WHTEST-2238) — image bytes no longer ride the single T1 frame. Both cases
    # reference the same imported shot, so it is referenced twice.
    rep = rt.handle_invoke("exports/run", {"_host": host, "runId": run_id})
    assert rep["ok"] is True and rep["mimeType"] == "text/html"
    rep_html = base64.b64decode(rep["contentBase64"]).decode("utf-8")
    assert rep_html.count(f'src="wht-shot:{shot_id}:{len(_TINY_JPEG_BYTES)}"') == 2
    assert "data:image" not in rep_html
    assert "CI 测试机" in rep_html and "Staging" in rep_html

    # 6. AI Failure Diagnosis -> apply recommended locator fix back into case c2
    diag_prep = rt.handle_invoke("ai/prepare-diagnose", {"_host": host, "runId": run_id, "caseId": c2_id})
    assert diag_prep["ok"] is True and "submit-v2" in diag_prep["prompt"]

    diag_parsed = rt.handle_invoke(
        "ai/parse-diagnose",
        {
            "_host": host,
            "content": (
                '```json\n{"category":"locator_drift","summary":"提交按钮选择器已变更",'
                '"rootCause":"页面已迁移至 data-testid=submit-v2","suggestions":["替换为 testid"],'
                '"suggestedLocator":{"strategy":"testid","value":"submit-v2"},"recommendedTimeoutMs":10000}\n```'
            ),
        },
    )
    assert diag_parsed["ok"] is True
    assert diag_parsed["diagnosis"]["suggestedLocator"] == {"strategy": "testid", "value": "submit-v2"}

    fixed = rt.handle_invoke(
        "cases/apply-locator-fix",
        {
            "_host": host,
            "caseId": c2_id,
            # 切片E：节点 steps 模式没有平台 stepId（CLI 只有步骤序号），按 stepNo 定位。
            "stepNo": diag_prep["stepNo"],
            "locator": diag_parsed["diagnosis"]["suggestedLocator"],
            "timeoutMs": 10000,
        },
    )
    assert fixed["ok"] is True
    assert fixed["item"]["steps"][0]["locator"] == {"strategy": "testid", "value": "submit-v2"}
    assert fixed["item"]["steps"][0]["timeoutMs"] == 10000

    # 7. AI Generate cases & duplicate flagging
    # 环境地址不进生成提示词（模型经 get_environment 只读工具查询）；元素库上下文不再
    # 注入（t-1094），提示词只带静态「定位器生成规则」与环境工具查询规则。
    gen_prep = rt.handle_invoke(
        "ai/prepare-generate",
        {"_host": scoped, "projectVersionId": "v-1", "goal": "测试登录", "environmentId": env_id},
    )
    assert gen_prep["ok"] is True
    assert "【定位器生成规则（本插件没有页面元素库）】" in gen_prep["prompt"]
    assert "【已录入页面对象与元素库" not in gen_prep["prompt"]
    assert "http://127.0.0.1:8080" not in gen_prep["prompt"] and "SuperSecret99!" not in gen_prep["prompt"]
    assert "get_environment" in gen_prep["prompt"]
    # prepare 不再消费环境入参：宿主没解析出的 id 也不报错（环境数据走工具查询）。
    lost = rt.handle_invoke(
        "ai/prepare-generate",
        {"_host": host, "projectVersionId": "v-1", "goal": "测试登录", "environmentId": "env-legacy"},
    )
    assert lost["ok"] is True and lost["prompt"] == gen_prep["prompt"]

    gen_parsed = rt.handle_invoke(
        "ai/parse-generate",
        {
            "_host": host,
            "projectVersionId": "v-1",
            "content": json.dumps(
                {
                    "cases": [
                        {
                            "name": "管理员正常登录",
                            "priority": "P0",
                            "steps": [{"action": "goto", "value": "/login"}],
                        },
                        {
                            "name": "密码错误弹窗校验",
                            "module": "认证中心",
                            "priority": "P1",
                            "steps": [
                                {"action": "goto", "value": "/login"},
                                {"action": "assert", "assertType": "visible", "locator": {"strategy": "role", "value": "alert"}},
                            ],
                        },
                    ]
                }
            ),
        },
    )
    assert gen_parsed["ok"] is True
    assert gen_parsed["items"][0]["duplicate"] is True and gen_parsed["items"][0]["selected"] is False
    assert gen_parsed["items"][1]["duplicate"] is False and gen_parsed["items"][1]["selected"] is True

    saved_ai = rt.handle_invoke(
        "cases/apply-ai",
        {"_host": host, "projectVersionId": "v-1", "items": gen_parsed["items"]},
    )
    assert saved_ai["ok"] is True and len(saved_ai["created"]) == 1 and len(saved_ai["skipped"]) == 1

    # 8. Clone from v-1 to empty v-2 remaps suite cases（元素库下线：克隆不再复制页面，
    #    返回体也没有 clonedPages 字段）。
    cloned = rt.handle_invoke(
        "library/clone-from-version",
        {"_host": host, "projectVersionId": "v-2", "fromVersionId": "v-1", "fromVersionName": "v1.0.0"},
    )
    assert cloned["ok"] is True
    assert cloned["clonedCases"] == 3 and cloned["clonedSuites"] == 1
    assert "clonedPages" not in cloned

    # Re-cloning into non-empty v-2 is rejected
    dup_clone = rt.handle_invoke(
        "library/clone-from-version",
        {"_host": host, "projectVersionId": "v-2", "fromVersionId": "v-1"},
    )
    assert dup_clone["ok"] is False and dup_clone["code"] == "version_not_empty"

    # 9. Deleting run cleans up on-disk artifacts
    del_run = rt.handle_invoke("runs/delete", {"_host": host, "runId": run_id})
    assert del_run["ok"] is True
    gone = rt.handle_invoke("artifacts/get", {"_host": host, "artifactId": shot_id})
    assert gone["ok"] is False and gone["code"] == "not_found"


def test_worker_ai_case_edit_actions(tmp_path: Path) -> None:
    """对话工具链路的三个 worker 动作：ai/prepare-edit → parse-edit → apply-edit。

    - ai/prepare-edit 支持 caseId / caseCode 二选一（编号跨版本精确解析），缺意图报可读错误；
    - ai/parse-edit 严格白名单（步骤动作 / 定位策略 / 断言类型 / 提取来源越界即报错）、
      未变更步骤原位保留 id、与原用例 diff 摘要；pageId/elementId 随元素库下线一律清空（t-1094）；
    - ai/apply-edit 走 store.update_case 单一入口（保留编号与审计历史，评审 status 已不存在），
      版本归属变化拒绝写回。
    """
    mods = _load_modules()
    store_mod = mods["store"]
    worker_mod = mods["worker"]
    st = store_mod.UiAutomationStore(tmp_path / "ua-edit")
    rt = worker_mod.UiAutomationRuntime(st)
    host = {"tenantId": "t-1", "projectId": "p-edit", "userId": "u-1", "userDisplayName": "Alice"}

    c1 = rt.handle_invoke(
        "cases/create",
        {
            "_host": host,
            "projectVersionId": "v-1",
            "name": "管理员正常登录",
            "module": "认证中心",
            "priority": "P0",
            "steps": [
                {"action": "goto", "name": "打开登录页", "value": "/login"},
                {"action": "click", "name": "点击登录", "locator": {"strategy": "css", "value": "#old-btn"}},
            ],
        },
    )
    assert c1["ok"] is True
    case_id = c1["item"]["id"]
    case_code = c1["item"]["code"]
    original_first_step_id = c1["item"]["steps"][0]["id"]

    # 1. ai/prepare-edit：编号精确解析 + 提示词带当前用例与白名单；缺意图 / 未知编号报可读错误
    prep = rt.handle_invoke(
        "ai/prepare-edit",
        {"_host": host, "caseCode": case_code, "instruction": "把第 2 步定位器换成 testid submit-btn，并新增一步断言 URL 包含 dashboard"},
    )
    assert prep["ok"] is True
    assert prep["caseId"] == case_id and prep["caseCode"] == case_code and prep["versionId"] == "v-1"
    # 提示词带修改意图 + 当前用例完整内容（旧步骤定位器原样在列，作为编辑基础）
    assert "把第 2 步定位器换成 testid submit-btn" in prep["prompt"]
    assert "管理员正常登录" in prep["prompt"] and "#old-btn" in prep["prompt"]
    no_intent = rt.handle_invoke("ai/prepare-edit", {"_host": host, "caseId": case_id})
    assert no_intent["ok"] is False and no_intent["code"] == "invalid_input"
    unknown = rt.handle_invoke("ai/prepare-edit", {"_host": host, "caseCode": "UIC-9999", "instruction": "改"})
    assert unknown["ok"] is False and unknown["code"] == "not_found" and "UIC-9999" in unknown["message"]

    def model_edit(steps: list[dict[str, Any]]) -> str:
        return json.dumps(
            {
                "name": "管理员正常登录",
                "module": "认证中心",
                "priority": "P0",
                "description": "",
                "preconditions": "",
                "tags": [],
                "steps": steps,
            },
            ensure_ascii=False,
        )

    good_steps = [
        {"id": original_first_step_id, "action": "goto", "name": "打开登录页", "value": "/login"},
        {"action": "click", "name": "点击登录", "locator": {"strategy": "testid", "value": "submit-btn"}},
        {"action": "assert", "name": "验证跳转", "assertType": "urlContains", "expected": "dashboard"},
    ]
    parsed = rt.handle_invoke("ai/parse-edit", {"_host": host, "caseId": case_id, "content": model_edit(good_steps)})
    assert parsed["ok"] is True, parsed
    assert parsed["changedFields"] == ["steps"]
    assert parsed["diffSummary"] == ["steps：2 步 → 3 步（新增 1 步）", "步骤变更：#2"]
    # 未变更步骤原位保留原 id（执行结果 / 修复链路引用步骤 id）
    assert parsed["updates"]["steps"][0]["id"] == original_first_step_id

    # 2. 严格白名单：定位策略 / 断言类型 / 动作 / 缺 steps / 缺 name 一律 ai_output_invalid
    for bad_content, marker in (
        (model_edit([{**good_steps[1], "locator": {"strategy": "jquery", "value": "#x"}}]), "定位策略"),
        (model_edit([{**good_steps[2], "assertType": "urlStartsWith"}]), "断言类型"),
        (model_edit([{**good_steps[1], "action": "teleport"}]), "动作"),
        (json.dumps({"name": "x"}), "steps"),
        (json.dumps({"steps": []}), "name"),
    ):
        bad = rt.handle_invoke("ai/parse-edit", {"_host": host, "caseId": case_id, "content": bad_content})
        assert bad["ok"] is False and bad["code"] == "ai_output_invalid", (marker, bad)

    # 3. ai/apply-edit：store.update_case 单一入口——编号与审计历史保留（评审 status 已不存在）
    applied = rt.handle_invoke(
        "ai/apply-edit",
        {"_host": host, "caseId": case_id, "expectedVersionId": prep["versionId"], "updates": parsed["updates"]},
    )
    assert applied["ok"] is True, applied
    updated = applied["item"]
    assert updated["id"] == case_id and updated["code"] == case_code
    assert updated["steps"][1]["locator"] == {"strategy": "testid", "value": "submit-btn"}
    assert updated["steps"][2]["assertType"] == "urlContains"
    assert updated["history"][-1]["action"] == "update" and "steps" in updated["history"][-1]["fields"]

    # 再次编辑同一用例：无评审状态可打回，更新照常生效且投影不返回 status 字段
    re_parsed = rt.handle_invoke(
        "ai/parse-edit",
        {"_host": host, "caseId": case_id, "content": model_edit([{**good_steps[1], "name": "点击提交按钮"}])},
    )
    assert re_parsed["ok"] is True
    re_applied = rt.handle_invoke(
        "ai/apply-edit", {"_host": host, "caseId": case_id, "expectedVersionId": "v-1", "updates": re_parsed["updates"]}
    )
    assert re_applied["ok"] is True
    assert "status" not in re_applied["item"], "投影不返回评审 status 字段"

    # 4. 版本归属变化拒绝写回；updates 缺失报可读错误
    version_mismatch = rt.handle_invoke(
        "ai/apply-edit",
        {"_host": host, "caseId": case_id, "expectedVersionId": "v-other", "updates": parsed["updates"]},
    )
    assert version_mismatch["ok"] is False and version_mismatch["code"] == "version_mismatch"
    missing_updates = rt.handle_invoke("ai/apply-edit", {"_host": host, "caseId": case_id})
    assert missing_updates["ok"] is False and missing_updates["code"] == "invalid_input"



def test_runtime_threads_host_outbound_allowlist_into_browser_guard(tmp_path: Path) -> None:
    """WHTEST-948：worker 只认宿主注入的 _host.outboundTargets（缺省即空表 = 全拒），
    并原样交给真实页面探查与用例执行；真实浏览器引擎的 goto 步骤与 page.route 守卫按它放行。"""
    mods = _load_modules()
    store_mod = mods["store"]
    worker_mod = mods["worker"]
    engine_mod = mods["browser_engine"]
    outbound_mod = mods["outbound"]
    host = {"tenantId": "t-1", "projectId": "p-ui", "userId": "u-1", "userDisplayName": "Alice"}
    node = {"nodeId": "node-1", "name": "CI 测试机", "status": "online", "osName": "posix", "arch": "amd64"}

    seen: dict[str, Any] = {}

    def recording_prober(
        url: str, *, environment: Any, artifact_saver: Any, data_dir: Any, allowed_targets: Any = None,
        account: Any = None,
    ) -> dict[str, Any]:
        seen["prober"] = (url, tuple(allowed_targets or ()))
        return {
            "url": url,
            "title": "",
            "elements": [{"name": "按钮", "tag": "button", "locator": {"strategy": "css", "value": "#go"}}],
            "screenshotId": "",
            "domSnapshot": "",
            "loginDetected": False,
            "loginAttempted": False,
        }

    rt = worker_mod.UiAutomationRuntime(
        store_mod.UiAutomationStore(tmp_path / "ua-data"),
        page_prober=recording_prober,
    )

    def _probe(scoped: dict[str, Any]) -> dict[str, Any]:
        return rt.handle_invoke(
            "ai/probe-page",
            {
                "_host": {**scoped, "executionNode": node},
                "goal": "打开 http://127.0.0.1/",
                "nodeId": node["nodeId"],
            },
        )

    # Missing, non-list or wrongly shaped outboundTargets all mean "no whitelist" (deny all).
    for raw in (None, "127.0.0.0/8", {"targets": ["127.0.0.0/8"]}):
        scoped = dict(host) if raw is None else {**host, "outboundTargets": raw}
        assert _probe(scoped)["ok"] is True
        assert seen["prober"] == ("http://127.0.0.1/", ())
    # An injected whitelist is normalized (trimmed, blanks dropped, de-duplicated) and handed over as-is.
    scoped = {**host, "outboundTargets": [" 127.0.0.0/8 ", "localhost", "", "localhost", 42]}
    expected = ("127.0.0.0/8", "localhost", "42")
    assert _probe(scoped)["ok"] is True
    assert seen["prober"] == ("http://127.0.0.1/", expected)
    # 切片E 节点化：runs/start 提交侧按同一份白名单做环境地址预检（归一化后命中即放行），
    # 计划里的 url 即校验后的地址；执行本身在节点上，白名单不再经线程参数传给本地引擎。
    case = rt.handle_invoke(
        "cases/create",
        {"_host": scoped, "projectVersionId": "v-1", "name": "打开首页", "steps": [{"action": "goto", "value": "/"}]},
    )
    assert case["ok"] is True
    run_host = {
        **scoped,
        "executionNode": {"nodeId": "node-1", "name": "CI 测试机", "status": "online"},
        "environment": {"id": "env-1", "name": "Staging", "baseUrl": "http://127.0.0.1:8080", "variables": []},
    }
    started = rt.handle_invoke(
        "runs/start",
        {
            "_host": run_host,
            "projectVersionId": "v-1",
            "caseIds": [case["item"]["id"]],
            "nodeId": "node-1",
            "environmentId": "env-1",
        },
    )
    assert started["ok"] is True and started["mode"] == "node", started
    assert started["plan"][0]["url"] == "http://127.0.0.1:8080"
    rt.handle_invoke("runs/node-finalize", {"_host": scoped, "runId": started["item"]["id"]})

    # The real probe engine refuses an off-whitelist URL before the browser is even launched,
    # with the whitelist's own error (so a missing Playwright never masks the policy decision).
    real_rt = worker_mod.UiAutomationRuntime(store_mod.UiAutomationStore(tmp_path / "ua-real"))

    def _real_probe(outbound: dict[str, Any] | None) -> dict[str, Any]:
        return real_rt.handle_invoke(
            "ai/probe-page",
            {
                "_host": {**host, "executionNode": node, "outboundTargets": outbound},
                "goal": "打开 http://127.0.0.1:8080/login",
                "nodeId": node["nodeId"],
            },
        )

    denied = _real_probe(None)
    assert denied["ok"] is False and denied["code"] == "target_not_allowed", denied
    assert "尚未配置" in denied["message"]
    narrowed = _real_probe(["10.0.0.0/8"])
    assert narrowed["ok"] is False and narrowed["code"] == "target_not_allowed", narrowed
    assert "127.0.0.1" in narrowed["message"]

    # The step engine judges every goto against the same allowlist before touching the page ...
    class _FakePage:
        def __init__(self) -> None:
            self.goto_calls: list[str] = []
            self.url = ""

        def goto(self, url: str, **_kwargs: Any) -> None:
            self.goto_calls.append(url)

        def title(self) -> str:
            return ""

    page = _FakePage()
    step = {"id": "s1", "no": 1, "name": "打开", "action": "goto", "value": "http://10.0.0.5/"}
    common: dict[str, Any] = {
        "base_url": "",
        "variables": {},
        "secrets": set(),
        "element_map": {},
        "default_timeout_ms": 1000,
        "artifact_saver": lambda _raw: "",
    }
    refused = engine_mod._run_single_step(page, step, allowlist=outbound_mod.parse_allowlist(["127.0.0.0/8"]), **common)
    assert refused["status"] == "failed" and "白名单" in refused["message"] and page.goto_calls == []
    allowed = engine_mod._run_single_step(page, step, allowlist=outbound_mod.parse_allowlist(["10.0.0.0/8"]), **common)
    assert allowed["status"] == "passed" and page.goto_calls == ["http://10.0.0.5/"]

    # ... and the page.route guard wired onto the browser context keeps enforcing it for
    # redirects and subresources.
    class _FakeContext:
        handler: Any = None

        def route(self, pattern: str, handler: Any) -> None:
            assert pattern == "**/*"
            self.handler = handler

    class _FakeRoute:
        def __init__(self, url: str) -> None:
            self.request = SimpleNamespace(url=url)
            self.action = ""

        def continue_(self) -> None:
            self.action = "continue"

        def abort(self, code: str) -> None:
            self.action = f"abort:{code}"

    ctx = _FakeContext()
    block_log = outbound_mod.OutboundBlockLog()
    engine_mod._install_route_guard(ctx, outbound_mod.parse_allowlist(["127.0.0.0/8"]), block_log)
    outcomes = []
    for url in (
        "http://127.0.0.1:8080/app.js",
        "http://10.0.0.5/x.js",
        "http://169.254.169.254/latest",
        "file:///etc/hosts",
        "data:text/css,a{}",
    ):
        route = _FakeRoute(url)
        ctx.handler(route)
        outcomes.append((url, route.action))
    assert outcomes == [
        ("http://127.0.0.1:8080/app.js", "continue"),
        ("http://10.0.0.5/x.js", "abort:blockedbyclient"),
        ("http://169.254.169.254/latest", "abort:blockedbyclient"),
        ("file:///etc/hosts", "abort:blockedbyclient"),
        ("data:text/css,a{}", "continue"),
    ]
    # WHTEST-1062: every refusal is recorded (redacted, per host) for step/case feedback.
    blocks = block_log.blocks_since(0)
    assert [(b["host"], b["reason"]) for b in blocks] == [
        ("10.0.0.5", "target_not_allowed"),
        ("169.254.169.254", "target_blocked"),
        ("file:///etc/hosts", "invalid_url"),
    ]
    assert "被出网白名单拦截" in block_log.summary_since(0)
    assert "10.0.0.5" in block_log.summary_since(0)


def test_probe_page_masks_credentials_in_response_and_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-952：真实页面探查与执行路径同一套脱敏——快照 url 按敏感参数名打码，title / elements /
    domSnapshot 按环境 secrets 清洗；浏览器仍以原始地址打开，内存快照（probeId 引用，不入库）同样
    只带脱敏后的数据（t-1094：元素库下线后，落点由 store 页面对象改为 worker 内存快照）。"""
    mods = _load_modules()
    store_mod = mods["store"]
    worker_mod = mods["worker"]
    engine_mod = mods["browser_engine"]
    redact_mod = mods["redact"]
    host = {"tenantId": "t-1", "projectId": "p-ui", "userId": "u-1", "userDisplayName": "Alice"}
    node = {"nodeId": "node-1", "name": "CI 测试机", "status": "online", "osName": "posix", "arch": "amd64"}
    scoped = {**host, "outboundTargets": ["127.0.0.0/8"], "executionNode": node}

    secret = "SuperSecret99!"
    target = "http://127.0.0.1:8080/login?token=raw-token-42&next=%2Fhome"

    class _FakePage:
        goto_url = ""

        def set_default_timeout(self, _ms: int) -> None:
            return None

        url = ""  # what the engine reads back after goto

        def goto(self, url: str, **_kwargs: Any) -> None:
            self.goto_url = url
            self.url = url

        def wait_for_load_state(self, _state: str, timeout: int) -> None:
            raise TimeoutError("networkidle")  # the engine falls back to a fixed wait

        def wait_for_timeout(self, _ms: int) -> None:
            return None

        def screenshot(self, **_kwargs: Any) -> bytes:
            return _TINY_JPEG_BYTES

        # 实测校验（W8 起探页抓取必经 _verify_scraped_elements）：fake 页面按定位策略
        # 给出可数的 locator——label:密码 与 text:登录… 唯一命中、css:#ok 唯一命中。
        def locator(self, selector: str, **_kwargs: Any) -> Any:
            return SimpleNamespace(count=lambda: 1 if selector == "#ok" else 0)

        def get_by_label(self, text: str, **_kwargs: Any) -> Any:
            return SimpleNamespace(count=lambda: 1 if text == "密码" else 0)

        def get_by_text(self, text: str, **_kwargs: Any) -> Any:
            return SimpleNamespace(count=lambda: 1 if "登录" in text else 0)

        def get_by_role(self, role: str, name: str | None = None, **_kwargs: Any) -> Any:
            return SimpleNamespace(count=lambda: 0)

        def get_by_placeholder(self, text: str, **_kwargs: Any) -> Any:
            return SimpleNamespace(count=lambda: 0)

        def get_by_test_id(self, test_id: str, **_kwargs: Any) -> Any:
            return SimpleNamespace(count=lambda: 0)

        def evaluate(self, script: str, *_args: Any) -> Any:
            if "maxItems" in script:  # _INSPECT_JS: what the live page exposes
                return {
                    "title": f"Welcome alice / {secret}",
                    "url": target,
                    "elements": [
                        {
                            "name": "密码输入框",
                            "tag": "input[password]",
                            "locator": {"strategy": "label", "value": "密码"},
                            "fallbacks": [],
                            "description": "role=textbox",
                        },
                        {
                            "name": secret,
                            "tag": "button",
                            "locator": {"strategy": "text", "value": f"登录 {secret}"},
                            "fallbacks": [{"strategy": "css", "value": "#ok"}],
                            "description": f'role=button · text="{secret}"',
                        },
                    ],
                }
            # _capture_dom_snapshot: location.href verbatim, plus href attributes.
            return (
                f"URL: {target}\nTITLE: Welcome {secret}\nELEMENTS:\n"
                '<a href="http://127.0.0.1:8080/cb?access_token=abc&state=x">回调</a>'
                f'<input name="password" placeholder="{secret}">'
            )

    page = _FakePage()
    context = SimpleNamespace(new_page=lambda: page, close=lambda: None, route=lambda *_args: None)
    browser = SimpleNamespace(new_context=lambda **_kwargs: context, close=lambda: None)

    class _FakePlaywright:
        def __enter__(self) -> Any:
            return SimpleNamespace(chromium=SimpleNamespace(launch=lambda **_kwargs: browser))

        def __exit__(self, *_exc: Any) -> None:
            return None

    fake_sync_api = SimpleNamespace(sync_playwright=_FakePlaywright)
    monkeypatch.setitem(sys.modules, "playwright", SimpleNamespace(sync_api=fake_sync_api))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_sync_api)
    monkeypatch.setattr(
        engine_mod,
        "probe_engine_status",
        lambda _data_dir=None: {
            "ready": True,
            "playwrightInstalled": True,
            "browserReady": True,
            "hint": "",
        },
    )

    rt = worker_mod.UiAutomationRuntime(store_mod.UiAutomationStore(tmp_path / "ua-data"))
    # The project environment is injected by the host. It carries no explicit secret flag: a
    # variable whose *name* looks sensitive is still masked everywhere (WHTEST-964 heuristics).
    # 环境没有测试账号：检测到登录页也不尝试登录，快照即首次抓取（无截图）。
    scoped = {
        **scoped,
        "environment": {
            "id": "env-staging",
            "name": "Staging",
            "baseUrl": "http://127.0.0.1:8080",
            "variables": [{"key": "ADMIN_PASSWORD", "value": secret}],
        },
    }

    res = rt.handle_invoke(
        "ai/probe-page",
        {
            "_host": scoped,
            "goal": f"打开 {target}",
            "nodeId": node["nodeId"],
            "environmentId": "env-staging",
        },
    )
    assert res["ok"] is True, res
    probe = res["probe"]
    # The browser navigated with the real address: masking applies to what leaves the engine only.
    assert page.goto_url == target
    # 响应里的 url 按敏感参数名打码，title 经 secrets 清洗；无测试账号时登录未尝试。
    assert probe["url"] == "http://127.0.0.1:8080/login?token=******&next=%2Fhome"
    assert probe["loginAttempted"] is False

    # What the T2 page returned lands in the worker's in-memory snapshot (probeId 引用) masked
    # as well — the element library is gone, so this is the only "stored" copy of the scrape.
    snap = rt._probe_snapshots[probe["probeId"]]["snapshot"]
    assert snap["url"] == "http://127.0.0.1:8080/login?token=******&next=%2Fhome"
    assert snap["title"] == f"Welcome alice / {redact_mod.MASK}"
    assert [e["name"] for e in snap["elements"]] == ["密码输入框", redact_mod.MASK]
    assert snap["elements"][0]["locator"] == {"strategy": "label", "value": "密码", "matchCount": 1}
    assert snap["elements"][1]["locator"]["value"] == f"登录 {redact_mod.MASK}"
    assert snap["elements"][1]["fallbacks"] == [{"strategy": "css", "value": "#ok", "matchCount": 1}]
    assert snap["elements"][1]["description"] == f'role=button · text="{redact_mod.MASK}"'
    assert snap["testAccountUsed"] is False
    persisted = json.dumps(snap, ensure_ascii=False)
    assert secret not in persisted and "raw-token-42" not in persisted
    assert probe["probeId"] not in persisted  # snapshot id never leaks into the payload itself


def test_ui_i18n_zh_en_key_symmetry() -> None:
    """Verify zh and en dictionaries in frontend/src/i18n/index.ts have 1:1 identical keys."""
    source = (PLUGIN_DIR / "frontend" / "src" / "i18n" / "index.ts").read_text(encoding="utf-8")

    def _keys(dict_name: str) -> list[str]:
        start = source.index(f"const {dict_name}: Copy = {{")
        # 顶层对象以两空格缩进的「  };」收口（嵌套对象收口缩进更深）。
        end = source.index("\n  };", start)
        # 顶层键都是四空格缩进的对象属性；模板函数 / 字符串值不产生同级键。
        return re.findall(r"^    ([A-Za-z0-9_]+):", source[start:end], flags=re.M)

    zh_keys = _keys("zh")
    en_keys = _keys("en")
    assert sorted(zh_keys) == sorted(en_keys), (
        sorted(set(zh_keys) - set(en_keys)),
        sorted(set(en_keys) - set(zh_keys)),
    )
    assert len(zh_keys) > 100


# ---------- End-to-End Integration with PlatformRuntime & T1 Subprocess ----------


def test_ui_automation_e2e_platform_lifecycle_slots_interop_and_rbac(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))

    rt = PlatformRuntime(
        plugins_dir=tmp_path / "plugins",
        bundled_plugins_dir=REPO_ROOT / "bundled-plugins",
    )
    assert PLUGIN_ID in rt.bundled_plugin_ids

    with TestClient(create_app(rt, require_auth=True)) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={
                "email": "admin@admin.com",
                "password": os.environ.get("WHARTTEST_ADMIN_PASSWORD", "123456"),
            },
        )
        assert login.status_code == 200, login.text

        # 1. Default bundled state: installed, disabled, uninstall forbidden
        market = client.get("/api/v1/market/plugins?view=market")
        assert market.status_code == 200
        cards = {item["pluginId"]: item for item in market.json()["items"]}
        assert PLUGIN_ID in cards
        assert cards[PLUGIN_ID]["bundled"] is True
        assert cards[PLUGIN_ID]["installed"] is True
        assert cards[PLUGIN_ID]["enabled"] is True
        assert cards[PLUGIN_ID]["canUninstall"] is False

        un = client.post(f"/api/v1/plugins/{PLUGIN_ID}/uninstall", json={"retention": "keep"})
        assert un.status_code == 400 and un.json()["code"] == "bundled_uninstall_forbidden"

        # 2. Enable plugin & inspect interop declarations
        en = client.post(f"/api/v1/plugins/{PLUGIN_ID}/enable")
        assert en.status_code == 200, en.text
        assert en.json()["state"] == "active"

        detail = client.get(f"/api/v1/plugins/{PLUGIN_ID}/detail").json()
        export_names = [e["name"] for e in detail["interop"]["exports"]]
        # 元素库下线（t-1094）：pages.list@1 开放接口随之移除。
        assert export_names == ["cases.list@1", "cases.get@1", "suites.list@1", "runs.list@1"]
        consumed = {(c["pluginId"], c["export"]) for c in detail["interop"]["consumes"]}
        assert ("com.wharttest.test-cases", "cases.list@1") in consumed
        assert ("com.wharttest.test-cases", "cases.get@1") in consumed
        assert ("com.wharttest.requirements", "requirements.list@1") in consumed

        # 3. Create project, authorize plugin, create project version
        proj = client.post("/api/v1/projects", json={"name": "UI 验收项目", "key": "ui-auto-e2e"}).json()
        proj_id = proj["id"]
        assert client.post(f"/api/v1/projects/{proj_id}/select").status_code == 200
        assert (
            client.put(
                f"/api/v1/projects/{proj_id}/policy",
                json={
                    "plugins": {
                        "mode": "all",
                        "pluginRules": {PLUGIN_ID: {"enabled": True, "access": "full"}},
                    }
                },
            ).status_code
            == 200
        )
        v_resp = client.post(f"/api/v1/projects/{proj_id}/versions", json={"name": "v1.0.0"})
        assert v_resp.status_code == 201, v_resp.text
        ver_id = (v_resp.json().get("item") or v_resp.json())["id"]

        # 4. Composition emits nav item (monitor) + page route; the overview card slot is retired
        # (概览改由基座绘制图表卡，插件经 overview.metrics 供数——前端插件契约 §4.2 / §9)
        comp = client.get(f"/api/ui/composition?projectId={proj_id}").json()
        slots = comp["slots"]
        nav = next((s for s in slots.get("project.nav.item", []) if s["id"] == f"{PLUGIN_ID}.nav"), None)
        assert nav is not None and nav["label"] == "UI 自动化"
        nav_data = nav.get("data") or {}
        assert (nav_data.get("placement") or {}).get("icon") == "monitor"
        assert any(s["id"] == f"{PLUGIN_ID}.page" for s in slots.get("project.page.route", []))
        assert "project.overview.card" not in slots

        # AgentScope read-only aiTools registered（list_ui_pages 随元素库下线移除，t-1094）
        tool_names = {entry["name"] for entry in PLATFORM_TOOL_REGISTRY.as_entries()}
        assert "wharttest__plugin_com_wharttest_ui_automation__list_ui_cases" in tool_names
        assert "wharttest__plugin_com_wharttest_ui_automation__list_ui_pages" not in tool_names

        # Static assets served
        # Static assets served（清单 client.entry = frontend/dist/index.html；dist 由镜像构建或本地构建产出）
        asset = client.get(f"/api/v1/plugin-assets/{PLUGIN_ID}/0.1.0/frontend/dist/index.html")
        assert asset.status_code == 200 and "UI Automation" in asset.text

        # 5. Live T1 worker RPC through HTTP `/api/v1/x/com.wharttest.ui-automation/...`
        st_res = client.get(f"/api/v1/x/{PLUGIN_ID}/status", params={"projectVersionId": ver_id})
        assert st_res.status_code == 200, st_res.text
        assert st_res.json()["ok"] is True and st_res.json()["counts"]["cases"] == 0

        cr_res = client.post(
            f"/api/v1/x/{PLUGIN_ID}/cases/create",
            json={
                "projectVersionId": ver_id,
                "name": "首页加载验证",
                "module": "首页",
                "priority": "P0",
                "steps": [{"action": "goto", "value": "http://127.0.0.1:8080/"}],
            },
        )
        assert cr_res.status_code == 200 and cr_res.json()["ok"] is True

        # Forged _host cannot escape project scope
        forged = client.post(
            f"/api/v1/x/{PLUGIN_ID}/cases/list",
            json={"projectVersionId": ver_id, "_host": {"tenantId": "t-1", "projectId": "other-proj"}},
        )
        assert forged.status_code == 200 and forged.json()["total"] == 1

        # 5b. WHTEST-948: the manifest declares outbound:http, so the host injects the project
        # whitelist into _host and the worker's probe engine is default-deny. 元素库下线（t-1094）
        # 后唯一本地浏览器入口是 ai/probe-page：它在浏览器启动前先裁决白名单，所以不需要
        # 真实浏览器就能观察到策略判定（节点须先注册并保持在线，探页按在线节点 fail-closed）。
        base = f"/api/v1/x/{PLUGIN_ID}"

        minted = client.post("/api/v1/nodes/tokens", json={"label": "probe-host"})
        assert minted.status_code == 200, minted.text
        registered = client.post(
            "/api/v1/nodes/register",
            json={"registrationToken": minted.json()["registrationToken"], "name": "probe-host", "osName": "posix"},
        )
        assert registered.status_code == 200, registered.text
        probe_node_id = registered.json()["nodeId"]

        class _ProbeNodeWebSocket:
            async def send_text(self, _data: str) -> None:
                return None

            async def close(self, _code: int = 1000, _reason: str = "") -> None:
                return None

        cred = asyncio.run(rt.node_gateway.verify_node_token_async(registered.json()["nodeToken"]))
        asyncio.run(
            rt.node_gateway.attach_node(
                credential=cred,
                websocket=_ProbeNodeWebSocket(),
                hello={"name": "probe-host", "osName": "posix", "workdir": "/srv", "allowedRoots": ["/srv"]},
            )
        )

        def _put_policy(outbound: list[str]) -> Any:
            return client.put(
                f"/api/v1/projects/{proj_id}/policy",
                json={
                    "plugins": {"mode": "all", "pluginRules": {PLUGIN_ID: {"enabled": True, "access": "full"}}},
                    "outbound": {"allowedTargets": outbound},
                },
            )

        def _probe(extra: dict[str, Any] | None = None) -> Any:
            return client.post(
                f"{base}/ai/probe-page",
                json={"goal": "打开 http://127.0.0.1:8080/login", "nodeId": probe_node_id, **(extra or {})},
            )

        # Empty whitelist denies everything, even the loopback address the worker itself runs on.
        emptied = _probe()
        assert emptied.status_code == 200, emptied.text
        assert emptied.json()["ok"] is False and emptied.json()["code"] == "target_not_allowed", emptied.text
        assert "尚未配置" in emptied.json()["message"]

        # Shrinking the whitelist to an unrelated range: still refused, message names the target.
        assert _put_policy(["10.0.0.0/8"]).status_code == 200
        refused = _probe()
        assert refused.status_code == 200 and refused.json()["code"] == "target_not_allowed", refused.text
        assert "127.0.0.1" in refused.json()["message"] and "白名单" in refused.json()["message"]

        # A forged _host with a permissive outboundTargets must NOT open the net: the host strips
        # the whole _host key and re-injects the policy's (non-covering) whitelist.
        tampered = _probe({"_host": {"tenantId": "t-1", "projectId": proj_id, "outboundTargets": ["0.0.0.0/0", "::/0"]}})
        assert tampered.status_code == 200 and tampered.json()["code"] == "target_not_allowed", tampered.text

        # Allowing the loopback range: the guard admits the URL — the end-to-end proof that the
        # host injected the policy into _host and the worker used it. What happens next is up to
        # the local browser (a missing Playwright / Chrome reports that instead of a policy refusal).
        assert _put_policy(["127.0.0.0/8"]).status_code == 200
        through = _probe()
        assert not (through.status_code == 200 and through.json().get("code") == "target_not_allowed"), (
            through.status_code,
            through.text,
        )

        # 6. Project readonly policy blocks POST writes while allowing GET reads
        assert (
            client.put(
                f"/api/v1/projects/{proj_id}/policy",
                json={
                    "plugins": {
                        "mode": "all",
                        "pluginRules": {PLUGIN_ID: {"enabled": True, "access": "readonly"}},
                    }
                },
            ).status_code
            == 200
        )
        assert client.get(f"/api/v1/x/{PLUGIN_ID}/cases/list", params={"projectVersionId": ver_id}).status_code == 200
        # WHTEST-1470：读写档位下线——legacy readonly 收敛为 full，写放行（deny 才拦）。
        assert (
            client.post(
                f"/api/v1/x/{PLUGIN_ID}/cases/create",
                json={"projectVersionId": ver_id, "name": "legacy readonly 已收敛为读写"},
            ).status_code
            == 200
        )

        # 7. Disable cleanly unregisters aiTools
        dis = client.post(f"/api/v1/plugins/{PLUGIN_ID}/disable")
        assert dis.status_code == 200 and dis.json()["state"] == "disabled"
        tool_names_after = {entry["name"] for entry in PLATFORM_TOOL_REGISTRY.as_entries()}
        assert "wharttest__plugin_com_wharttest_ui_automation__list_ui_cases" not in tool_names_after


# ---------- WHTEST-1060 / 1061 / 1062: enforcing proxy, WS predicate, block feedback ----------


def test_outbound_guard_covers_websocket_urls() -> None:
    """WHTEST-1061: ws:// / wss:// are judged by the same host rules as http(s)."""
    mods = _load_modules()
    outbound = mods["outbound"]
    allow = ["127.0.0.1/32", "app.test"]
    assert outbound.is_allowed_subrequest("ws://127.0.0.1:8080/ws", allowed=allow) is True
    assert outbound.is_allowed_subrequest("wss://app.test/ws", allowed=allow) is True
    assert outbound.is_allowed_subrequest("ws://127.0.0.2/ws", allowed=allow) is False
    assert outbound.is_allowed_subrequest("wss://169.254.169.254/ws", allowed=allow) is False
    assert outbound.is_allowed_subrequest("ws://metadata.google.internal/", allowed=allow) is False
    assert outbound.is_allowed_subrequest("ws://127.0.0.1/ws", allowed=[]) is False
    guard = outbound.SubrequestGuard(allow)
    assert guard.allows("ws://127.0.0.1:9000/socket") is True
    assert guard.allows("ws://10.0.0.5/socket") is False


def test_outbound_block_log_redacts_dedups_and_summarizes(capsys: pytest.CaptureFixture[str]) -> None:
    """WHTEST-1062: refusals are redacted, deduplicated per host, windowed and summarized."""
    mods = _load_modules()
    outbound = mods["outbound"]
    log = outbound.OutboundBlockLog(secrets={"SuperSecret99!"})
    m0 = log.marker()
    log.record("http://cdn.test/app.js?token=SuperSecret99!", reason="target_not_allowed", source="route")
    log.record("http://cdn.test/other.js", reason="target_not_allowed", source="route")
    log.record("http://169.254.169.254/latest", reason="target_blocked", source="proxy")
    blocks = log.blocks_since(m0)
    assert [(b["host"], b["count"], b["reason"]) for b in blocks] == [
        ("cdn.test", 2, "target_not_allowed"),
        ("169.254.169.254", 1, "target_blocked"),
    ]
    assert "SuperSecret99!" not in json.dumps(blocks, ensure_ascii=False)
    assert "******" in blocks[0]["url"]
    summary = log.summary_since(m0)
    assert "3 个请求被出网白名单拦截" in summary
    assert "cdn.test" in summary and "169.254.169.254" in summary and "管理员" in summary
    # A fresh window sees nothing; counts are window-scoped, not session totals.
    m1 = log.marker()
    assert log.blocks_since(m1) == []
    assert log.summary_since(m1) == ""
    log.record("http://cdn.test/third.js", reason="target_not_allowed", source="route")
    assert log.blocks_since(m1)[0]["count"] == 1
    # stderr echoes the first refusal per host only (deduplicated).
    err = capsys.readouterr().err
    assert "cdn.test" in err and "169.254.169.254" in err
    assert err.count("cdn.test") == 1
    # Browser telemetry refused by the proxy stays out of user-facing feedback (still refused).
    log.record("https://www.google.com:443", reason="target_not_allowed", source="proxy")
    assert all(b["host"] != "www.google.com" for b in log.blocks_since(m0))
    # ... but a page-initiated request to the same host is reported by the route guard.
    log.record("http://www.google.com/recaptcha.js", reason="target_not_allowed", source="route")
    assert any(b["host"] == "www.google.com" for b in log.blocks_since(m0))


def _recv_all(sock: socket.socket) -> bytes:
    chunks: list[bytes] = []
    while True:
        data = sock.recv(65536)
        if not data:
            break
        chunks.append(data)
    return b"".join(chunks)


def test_enforcing_proxy_refuses_offwhitelist_and_metadata() -> None:
    """WHTEST-1060/1061: the proxy refuses redirect-hop / WS targets before any upstream byte."""
    mods = _load_modules()
    outbound, proxy_mod = mods["outbound"], mods["outbound_proxy"]
    hits: list[str] = []

    class Recorder(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def do_GET(self) -> None:
            hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    # Server B sits on an off-whitelist loopback address, exactly like the defect repro.
    srv_b = ThreadingHTTPServer(("127.0.0.2", 0), Recorder)
    threading.Thread(target=srv_b.serve_forever, daemon=True).start()
    port_b = srv_b.server_address[1]
    log = outbound.OutboundBlockLog()
    allow = outbound.parse_allowlist(["127.0.0.1/32"])
    try:
        with proxy_mod.enforcing_proxy(allow, log) as proxy_url:
            ph, pp = proxy_url.removeprefix("http://").split(":")
            proxy_addr = (ph, int(pp))
            # Absolute-form GET (a redirect hop) to the off-whitelist host.
            with socket.create_connection(proxy_addr, timeout=5) as s:
                s.sendall(f"GET http://127.0.0.2:{port_b}/x HTTP/1.1\r\nHost: 127.0.0.2:{port_b}\r\n\r\n".encode())
                resp = _recv_all(s)
            assert resp.startswith(b"HTTP/1.1 403")
            # CONNECT (HTTPS / WebSocket tunnel) to the off-whitelist host.
            with socket.create_connection(proxy_addr, timeout=5) as s:
                s.sendall(f"CONNECT 127.0.0.2:{port_b} HTTP/1.1\r\nHost: 127.0.0.2:{port_b}\r\n\r\n".encode())
                resp = _recv_all(s)
            assert resp.startswith(b"HTTP/1.1 403")
            # CONNECT to cloud metadata: hard floor, refused without any upstream connection.
            with socket.create_connection(proxy_addr, timeout=5) as s:
                s.sendall(b"CONNECT 169.254.169.254:80 HTTP/1.1\r\nHost: 169.254.169.254:80\r\n\r\n")
                resp = _recv_all(s)
            assert resp.startswith(b"HTTP/1.1 403")
            # Origin-form request cannot be judged: fail closed.
            with socket.create_connection(proxy_addr, timeout=5) as s:
                s.sendall(b"GET /x HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
                resp = _recv_all(s)
            assert resp.startswith(b"HTTP/1.1 403")
        assert hits == []  # nothing ever reached server B
        blocks = {b["host"]: b["reason"] for b in log.blocks_since(0)}
        assert blocks["127.0.0.2"] == "target_not_allowed"
        assert blocks["169.254.169.254"] == "target_blocked"
    finally:
        srv_b.shutdown()
        srv_b.server_close()


def test_enforcing_proxy_forwards_allowed_http_connect_and_upgrade() -> None:
    """Allowed traffic keeps working: origin-form rewrite, bodies, CONNECT and 101 tunnels."""
    mods = _load_modules()
    outbound, proxy_mod = mods["outbound"], mods["outbound_proxy"]
    seen: list[tuple[str, str]] = []

    class Upstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: Any) -> None:
            pass

        def do_GET(self) -> None:
            seen.append(("GET", self.path))
            body = b"upstream-ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            n = int(self.headers.get("Content-Length", "0"))
            seen.append(("POST", self.rfile.read(n).decode()))
            body = b"post-ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    class EchoHandler(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            data = self.request.recv(1024)
            self.request.sendall(b"echo:" + data)

    class UpgradeHandler(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            head = b""
            while b"\r\n\r\n" not in head:
                head += self.request.recv(4096)
            self.request.sendall(
                b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n"
            )
            data = self.request.recv(1024)
            self.request.sendall(b"ws:" + data)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    echo = socketserver.ThreadingTCPServer(("127.0.0.1", 0), EchoHandler)
    ws = socketserver.ThreadingTCPServer(("127.0.0.1", 0), UpgradeHandler)
    for server in (srv, echo, ws):
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
    log = outbound.OutboundBlockLog()
    allow = outbound.parse_allowlist(["127.0.0.1/32"])
    try:
        with proxy_mod.enforcing_proxy(allow, log) as proxy_url:
            ph, pp = proxy_url.removeprefix("http://").split(":")
            proxy_addr = (ph, int(pp))
            port = srv.server_address[1]
            with socket.create_connection(proxy_addr, timeout=5) as s:
                s.sendall(f"GET http://127.0.0.1:{port}/asset.js HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
                resp = _recv_all(s)
            assert resp.startswith(b"HTTP/1.1 200") and resp.endswith(b"upstream-ok")
            assert ("GET", "/asset.js") in seen  # rewritten to origin-form
            payload = "name=alice&pw=x"
            with socket.create_connection(proxy_addr, timeout=5) as s:
                s.sendall(
                    f"POST http://127.0.0.1:{port}/submit HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                    f"Content-Length: {len(payload)}\r\n\r\n{payload}".encode()
                )
                resp = _recv_all(s)
            assert resp.endswith(b"post-ok")
            assert ("POST", payload) in seen
            echo_port = echo.server_address[1]
            with socket.create_connection(proxy_addr, timeout=5) as s:
                s.sendall(f"CONNECT 127.0.0.1:{echo_port} HTTP/1.1\r\nHost: 127.0.0.1:{echo_port}\r\n\r\n".encode())
                head = s.recv(65536)
                assert b"200" in head.split(b"\r\n")[0]
                s.sendall(b"tunnel-payload")
                assert s.recv(65536) == b"echo:tunnel-payload"
            ws_port = ws.server_address[1]
            with socket.create_connection(proxy_addr, timeout=5) as s:
                s.sendall(
                    f"GET http://127.0.0.1:{ws_port}/ws HTTP/1.1\r\nHost: 127.0.0.1:{ws_port}\r\n"
                    f"Upgrade: websocket\r\nConnection: Upgrade\r\n\r\n".encode()
                )
                head = s.recv(65536)
                assert b"101" in head.split(b"\r\n")[0]
                s.sendall(b"frame-bytes")
                assert s.recv(65536) == b"ws:frame-bytes"
        assert log.blocks_since(0) == []  # allowed traffic is never recorded as blocked
    finally:
        for server in (srv, echo, ws):
            server.shutdown()
            server.server_close()


def test_enforcing_proxy_caps_bodies_and_concurrency(monkeypatch: pytest.MonkeyPatch) -> None:
    """WHTEST-1150: per-chunk and cumulative body caps, plus a relay concurrency cap.

    Caps are monkeypatched small so the regression runs fast; the production values only
    bound memory, they never change behavior for ordinary page traffic.
    """
    mods = _load_modules()
    outbound, proxy_mod = mods["outbound"], mods["outbound_proxy"]
    monkeypatch.setattr(proxy_mod, "_MAX_CHUNK_BYTES", 1024)
    monkeypatch.setattr(proxy_mod, "_MAX_BODY_BYTES", 4096)
    monkeypatch.setattr(proxy_mod, "_MAX_CONCURRENT_CONNECTIONS", 1)

    big_body = b"x" * 6144  # one oversized chunk / one oversized unframed body
    small_chunks = b"200\r\n" + b"x" * 512 + b"\r\n"  # 512-byte chunks, 10 of them > 4096 total

    class CapUpstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: Any) -> None:
            pass

        def do_GET(self) -> None:
            if self.path == "/close-big":
                self.send_response(200)
                self.end_headers()  # no framing: body ends at connection close
                self.wfile.write(big_body)
            elif self.path == "/chunked-big":
                self.send_response(200)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.wfile.write(b"%x\r\n" % len(big_body) + big_body + b"\r\n0\r\n\r\n")
            else:
                body = b"ok"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def do_POST(self) -> None:
            body = b"post-ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    class HoldHandler(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            try:
                while self.request.recv(4096):
                    pass
            except OSError:
                pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), CapUpstream)
    hold = socketserver.ThreadingTCPServer(("127.0.0.1", 0), HoldHandler)
    for server in (srv, hold):
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
    log = outbound.OutboundBlockLog()
    allow = outbound.parse_allowlist(["127.0.0.1/32"])
    port = srv.server_address[1]

    # The cap is one slot, and a slot is released only after the proxy thread that served the
    # connection returns — the client seeing EOF does not mean that has happened yet. Under
    # parallel load the next connection raced that thread and got 503 proxy_busy, so every
    # connection below waits for the real state (handler finished) instead of polling.
    finished = threading.Semaphore(0)
    serve = proxy_mod._ProxyServer.process_request_thread

    def _served_then_released(self: Any, request: Any, client_address: Any) -> None:
        try:
            serve(self, request, client_address)
        finally:
            finished.release()

    def _slot_released() -> None:
        assert finished.acquire(timeout=10), "the proxy handler of the previous connection never finished"

    monkeypatch.setattr(proxy_mod._ProxyServer, "process_request_thread", _served_then_released)
    try:
        with proxy_mod.enforcing_proxy(allow, log) as proxy_url:
            ph, pp = proxy_url.removeprefix("http://").split(":")
            proxy_addr = (ph, int(pp))

            # Chunked request body past the cumulative cap: the proxy cuts the exchange
            # instead of relaying the oversized body to completion.
            with socket.create_connection(proxy_addr, timeout=5) as s:
                s.sendall(
                    f"POST http://127.0.0.1:{port}/upload HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                    f"Transfer-Encoding: chunked\r\n\r\n".encode() + small_chunks * 10 + b"0\r\n\r\n"
                )
                try:
                    resp = _recv_all(s)
                except OSError:
                    resp = b""
                assert not resp.startswith(b"HTTP/1.1 200")
            _slot_released()

            # Unframed response past the cumulative cap: partial body at most, then cut.
            with socket.create_connection(proxy_addr, timeout=5) as s:
                s.sendall(f"GET http://127.0.0.1:{port}/close-big HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
                resp = _recv_all(s)
            assert resp.startswith(b"HTTP/1.1 200")
            assert len(resp.split(b"\r\n\r\n", 1)[1]) < len(big_body)
            _slot_released()

            # A single chunk over the per-chunk cap: chunk data is never forwarded.
            with socket.create_connection(proxy_addr, timeout=5) as s:
                s.sendall(
                    f"GET http://127.0.0.1:{port}/chunked-big HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode()
                )
                resp = _recv_all(s)
            assert resp.startswith(b"HTTP/1.1 200")
            assert big_body not in resp
            _slot_released()

            # Concurrency cap: one held tunnel occupies the only slot, the next
            # connection is refused with 503 instead of being relayed.
            with socket.create_connection(proxy_addr, timeout=5) as held:
                held.sendall(
                    f"CONNECT 127.0.0.1:{hold.server_address[1]} HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{hold.server_address[1]}\r\n\r\n".encode()
                )
                head = held.recv(65536)
                assert b"200" in head.split(b"\r\n")[0]
                with socket.create_connection(proxy_addr, timeout=5) as s:
                    s.sendall(b"GET http://127.0.0.1:1/x HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
                    resp = _recv_all(s)
                assert resp.startswith(b"HTTP/1.1 503")
            # Slot released: ordinary traffic flows again. Waited for, not polled — a 503 here
            # would only mean the held tunnel's handler had not returned yet.
            _slot_released()
            with socket.create_connection(proxy_addr, timeout=5) as s:
                s.sendall(f"GET http://127.0.0.1:{port}/small HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
                resp = _recv_all(s)
            assert resp.startswith(b"HTTP/1.1 200") and resp.endswith(b"ok")
        assert log.blocks_since(0) == []
    finally:
        for server in (srv, hold):
            server.shutdown()
            server.server_close()


def test_enforcing_proxy_warns_when_upstream_sends_no_header(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """连上即不响应的 upstream：阈值时刻打一条慢日志（脱敏 URL + 实际等待秒数），连接不被切断。

    The threshold constant is monkeypatched down to 0.3s so the watch fires while the
    connection is still waiting; the real 30s production value only moves the same line
    later. The upstream is a local socket that accepts and never answers.
    """
    mods = _load_modules()
    outbound, proxy_mod = mods["outbound"], mods["outbound_proxy"]
    monkeypatch.setattr(proxy_mod, "SLOW_UPSTREAM_HEADER_SECONDS", 0.3)
    conns: list[socket.socket] = []

    class NeverRespond(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            conns.append(self.request)
            try:
                while self.request.recv(4096):
                    pass
            except OSError:
                pass

    hung = socketserver.ThreadingTCPServer(("127.0.0.1", 0), NeverRespond)
    hung.daemon_threads = True
    threading.Thread(target=hung.serve_forever, daemon=True).start()
    hung_port = hung.server_address[1]
    log = outbound.OutboundBlockLog(("raw-secret",))
    allow = outbound.parse_allowlist(["127.0.0.1/32"])
    err = ""
    try:
        with proxy_mod.enforcing_proxy(allow, log) as proxy_url:
            ph, pp = proxy_url.removeprefix("http://").split(":")
            proxy_addr = (ph, int(pp))
            with socket.create_connection(proxy_addr, timeout=5) as s:
                s.sendall(
                    f"GET http://127.0.0.1:{hung_port}/login?token=abc&k=raw-secret HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{hung_port}\r\n\r\n".encode()
                )
                # Poll the real stderr output: the watch timer writes the line at the threshold.
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    err = capsys.readouterr().err
                    if "slow_upstream_header" in err:
                        break
                    time.sleep(0.05)
                assert "slow_upstream_header" in err, err
            assert err.count("slow_upstream_header") == 1  # 每条受影响连接恰好一条
            line = next(ln for ln in err.splitlines() if "slow_upstream_header" in ln)
            assert "出站代理慢上游" in line
            assert f"http://127.0.0.1:{hung_port}/login?token=******&k=******" in line
            assert "raw-secret" not in line and "token=abc" not in line
            waited = float(re.search(r"：([0-9.]+)s 未收到响应头", line).group(1))
            assert waited >= 0.3
    finally:
        # Close the accepted upstream sockets first: the handler's recv fails at once and the
        # thread exits instead of lingering for the head timeout.
        for conn in conns:
            try:
                conn.close()
            except OSError:
                pass
        hung.shutdown()
        hung.server_close()


def test_enforcing_proxy_fast_upstream_never_warns(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """正常 upstream（响应头在阈值内到达）不产生慢日志。"""
    mods = _load_modules()
    outbound, proxy_mod = mods["outbound"], mods["outbound_proxy"]
    monkeypatch.setattr(proxy_mod, "SLOW_UPSTREAM_HEADER_SECONDS", 0.05)

    class Fast(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: Any) -> None:
            pass

        def do_GET(self) -> None:
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Fast)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log = outbound.OutboundBlockLog()
    allow = outbound.parse_allowlist(["127.0.0.1/32"])
    try:
        with proxy_mod.enforcing_proxy(allow, log) as proxy_url:
            ph, pp = proxy_url.removeprefix("http://").split(":")
            proxy_addr = (ph, int(pp))
            port = srv.server_address[1]
            with socket.create_connection(proxy_addr, timeout=5) as s:
                s.sendall(f"GET http://127.0.0.1:{port}/fast HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
                resp = _recv_all(s)
            assert resp.startswith(b"HTTP/1.1 200") and resp.endswith(b"ok")
            # The threshold has passed by now: a fast upstream never produces the warning.
            time.sleep(0.2)
            assert "slow_upstream_header" not in capsys.readouterr().err
    finally:
        srv.shutdown()
        srv.server_close()


def test_step_results_include_blocked_requests_and_chrome_error_failure() -> None:
    """WHTEST-1062: steps carry blockedRequests; a goto landing on chrome-error with blocks fails."""
    mods = _load_modules()
    engine_mod, outbound_mod = mods["browser_engine"], mods["outbound"]
    log = outbound_mod.OutboundBlockLog()
    common: dict[str, Any] = {
        "base_url": "",
        "variables": {},
        "secrets": set(),
        "element_map": {},
        "default_timeout_ms": 1000,
        "artifact_saver": lambda _raw: "",
        "allowlist": outbound_mod.parse_allowlist(["127.0.0.0/8"]),
        "block_log": log,
    }

    class GotoPage:
        url = ""

        def goto(self, url: str, **_kwargs: Any) -> None:
            log.record("http://cdn.test/app.js", reason="target_not_allowed", source="route")
            self.url = url

    step = {"id": "s1", "no": 1, "name": "打开", "action": "goto", "value": "http://127.0.0.1:8080/"}
    res = engine_mod._run_single_step(GotoPage(), step, **common)
    assert res["status"] == "passed"
    assert res["blockedRequests"] == [
        {"host": "cdn.test", "url": "http://cdn.test/app.js", "reason": "target_not_allowed", "count": 1}
    ]

    class ErrorPage:
        url = "chrome-error://chromewebdata/"

        def goto(self, url: str, **_kwargs: Any) -> None:
            log.record("http://sso.test/login", reason="target_not_allowed", source="proxy")

    res2 = engine_mod._run_single_step(ErrorPage(), {**step, "id": "s2", "no": 2}, **common)
    assert res2["status"] == "failed"
    assert "被出网白名单拦截" in res2["message"] and "sso.test" in res2["message"]
    assert res2["blockedRequests"][0]["host"] == "sso.test"


def test_chrome_error_goto_fails_when_only_background_telemetry_was_refused() -> None:
    """WHTEST-1149: a redirect onto a background telemetry host (e.g. dl.google.com) is
    refused at the proxy but never enters the step's block window; the chrome-error
    terminal state must still fail instead of silently passing."""
    mods = _load_modules()
    engine_mod, outbound_mod = mods["browser_engine"], mods["outbound"]
    log = outbound_mod.OutboundBlockLog()
    common: dict[str, Any] = {
        "base_url": "",
        "variables": {},
        "secrets": set(),
        "element_map": {},
        "default_timeout_ms": 1000,
        "artifact_saver": lambda _raw: "",
        "allowlist": outbound_mod.parse_allowlist(["127.0.0.0/8"]),
        "block_log": log,
    }

    class BackgroundErrorPage:
        url = "chrome-error://chromewebdata/"

        def goto(self, url: str, **_kwargs: Any) -> None:
            # Proxy refusal of a well-known background host: enforcement happens, but the
            # refusal is deliberately kept out of the step-visible block window.
            log.record("https://dl.google.com/chrome/install/stub.nexe", reason="target_not_allowed", source="proxy")

    step = {"id": "s1", "no": 1, "name": "打开", "action": "goto", "value": "http://127.0.0.1:8080/"}
    res = engine_mod._run_single_step(BackgroundErrorPage(), step, **common)
    assert res["status"] == "failed"
    assert "chrome-error" in res["message"]
    assert log.blocks_since(0) == []  # background refusals stay out of the user-facing window


# ---------- WHTEST-959: export sweeps manually typed credentials ----------


def test_script_export_rewrites_manually_typed_credentials() -> None:
    mods = _load_modules()
    export_mod = mods["script_export"]
    secret = "SuperSecret99!"
    env = {
        "baseUrl": "http://app.test",
        "variables": [
            {"key": "ADMIN_PASSWORD", "value": secret, "secret": True},
            {"key": "ADMIN_USER", "value": "alice", "secret": False},
        ],
    }
    cases = [
        {
            "id": "c1",
            "code": "UIC-1",
            "name": "登录",
            "steps": [
                {"no": 1, "action": "goto", "value": "/login"},
                {"no": 2, "action": "fill", "locator": {"strategy": "css", "value": "#pwd"}, "value": secret},
                {"no": 3, "action": "fill", "locator": {"strategy": "css", "value": "#note"}, "value": f"prefix {secret} suffix"},
                {"no": 4, "action": "assert", "assertType": "valueEquals", "locator": {"strategy": "css", "value": "#pwd"}, "expected": secret},
                {"no": 5, "action": "fill", "locator": {"strategy": "css", "value": f'input[value="{secret}"]'}, "value": "plain"},
                {"no": 6, "action": "goto", "value": f"http://app.test/login?pw={secret}"},
                {"no": 7, "action": "fill", "locator": {"strategy": "css", "value": "#user"}, "value": "alice"},
            ],
        }
    ]
    filename, code = export_mod.generate_playwright_script(cases, environment=env, element_map={})
    assert secret not in code
    assert "_var(ctx, 'ADMIN_PASSWORD')" in code  # exact match -> env read
    assert "_render('prefix {{ADMIN_PASSWORD}} suffix', ctx)" in code  # partial hit -> template
    assert "_render('http://app.test/login?pw={{ADMIN_PASSWORD}}', ctx)" in code
    assert "安全提示" in code and "SECURITY" in code and "ADMIN_PASSWORD" in code
    assert "'alice'" in code  # non-secret manual values are untouched
    compile(code, filename, "exec")

    zip_name, raw_zip = export_mod.build_script_zip(cases, environment=env, element_map={})
    with zipfile.ZipFile(io.BytesIO(raw_zip), "r") as zf:
        for name in zf.namelist():
            assert secret not in zf.read(name).decode("utf-8"), name
        readme = zf.read("README.md").decode("utf-8")
        assert "export ADMIN_PASSWORD='<your-secret>'" in readme
        assert "playwright>=1.48" in zf.read("requirements.txt").decode("utf-8")

    # Existing {{var}} tokens must not be corrupted when a secret value is a name substring.
    env2 = {"variables": [{"key": "ADMIN_PASSWORD", "value": "ADMIN", "secret": True}]}
    cases2 = [{"id": "c2", "code": "UIC-2", "name": "t", "steps": [
        {"no": 1, "action": "fill", "locator": {"strategy": "css", "value": "#p"}, "value": "{{ADMIN_PASSWORD}}"},
        {"no": 2, "action": "fill", "locator": {"strategy": "css", "value": "#q"}, "value": "xADMINy"},
    ]}]
    _, code2 = export_mod.generate_playwright_script(cases2, environment=env2, element_map={})
    assert "_var(ctx, 'ADMIN_PASSWORD')" in code2
    assert "_render('x{{ADMIN_PASSWORD}}y', ctx)" in code2

    # A "plain" variable whose value contains a known secret is promoted to an env read.
    env3 = {"variables": [
        {"key": "ADMIN_PASSWORD", "value": secret, "secret": True},
        {"key": "NOTE", "value": f"pw={secret}", "secret": False},
    ]}
    _, code3 = export_mod.generate_playwright_script([], environment=env3, element_map={})
    assert secret not in code3
    secret_keys_line = next(ln for ln in code3.splitlines() if ln.startswith("SECRET_VAR_KEYS"))
    assert "'NOTE'" in secret_keys_line
    default_vars_line = next(ln for ln in code3.splitlines() if ln.startswith("DEFAULT_VARS"))
    assert "NOTE" not in default_vars_line

    # Masked environments (no raw values available) keep the legacy env-read behavior.
    masked_env = {"variables": [
        {"key": "ADMIN_PASSWORD", "value": "******", "secret": True},
        {"key": "ADMIN_USER", "value": "alice", "secret": False},
    ]}
    _, code4 = export_mod.generate_playwright_script(cases2, environment=masked_env, element_map={})
    compile(code4, "t.py", "exec")


def test_script_export_rewrites_url_encoded_secret_variants() -> None:
    """WHTEST-1145: quote/quote_plus variants of a secret are rewritten, never leaked."""
    from urllib.parse import quote, quote_plus

    mods = _load_modules()
    export_mod = mods["script_export"]
    secret = "p@ss word!"
    enc = quote(secret, safe="")  # p%40ss%20word%21
    enc_plus = quote_plus(secret)  # p%40ss+word%21
    assert enc != secret and enc_plus != secret and enc != enc_plus
    env = {
        "baseUrl": "http://app.test",
        "variables": [{"key": "ADMIN_PASSWORD", "value": secret, "secret": True}],
    }
    cases = [
        {
            "id": "c1",
            "code": "UIC-1",
            "name": f"login {enc}",
            "steps": [
                {"no": 1, "action": "goto", "value": f"http://app.test/login?pw={enc}"},
                {"no": 2, "action": "fill", "locator": {"strategy": "css", "value": "#note"}, "value": f"x={enc_plus}"},
                {"no": 3, "action": "fill", "locator": {"strategy": "css", "value": "#t"}, "value": "plain"},
            ],
        }
    ]
    filename, code = export_mod.generate_playwright_script(cases, environment=env, element_map={})
    for leak in (secret, enc, enc_plus):
        assert leak not in code and leak not in filename
    # An encoded match is re-encoded with the function that produced it, so the URL the browser
    # sees at run time is the one the author wrote — a raw read would decode it (WHTEST-1177).
    var = "_var(ctx, 'ADMIN_PASSWORD')"
    assert f"'http://app.test/login?pw=' + quote({var}, safe='')" in code  # encoded goto URL
    assert f"'x=' + quote_plus({var})" in code  # quote_plus variant
    assert "'plain'" in code  # non-secret values untouched
    assert "安全提示" in code and "SECURITY" in code
    compile(code, filename, "exec")

    zip_name, raw_zip = export_mod.build_script_zip(cases, environment=env, element_map={})
    with zipfile.ZipFile(io.BytesIO(raw_zip), "r") as zf:
        for name in zf.namelist():
            content = zf.read(name).decode("utf-8")
            for leak in (secret, enc, enc_plus):
                assert leak not in content, (name, leak)


def test_export_promotes_encoded_secret_in_plain_var_and_base_url() -> None:
    """WHTEST-1202: URL-encoded secret forms in plain vars / baseUrl never reach the export.

    A plain variable holding only the quote(...) form of a known secret used to pass the
    promotion check (raw values only) and land verbatim in DEFAULT_VARS; the same encoded
    form inside the environment baseUrl was emitted as a plain literal.
    """
    from urllib.parse import quote, quote_plus

    mods = _load_modules()
    export_mod = mods["script_export"]
    secret = "p@ss word!"
    enc = quote(secret, safe="")  # p%40ss%20word%21
    enc_plus = quote_plus(secret)  # p%40ss+word%21
    env = {
        "baseUrl": f"http://user:{enc}@app.test",
        "variables": [
            {"key": "ADMIN_PASSWORD", "value": secret, "secret": True},
            {"key": "NOTE", "value": f"pw={enc}", "secret": False},
            {"key": "NOTE2", "value": f"pw={enc_plus}", "secret": False},
            {"key": "PLAIN", "value": "untouched", "secret": False},
        ],
    }
    filename, code = export_mod.generate_playwright_script([], environment=env, element_map={})
    for leak in (secret, enc, enc_plus):
        assert leak not in code and leak not in filename
    default_vars_line = next(ln for ln in code.splitlines() if ln.startswith("DEFAULT_VARS"))
    assert "NOTE" not in default_vars_line and "PLAIN" in default_vars_line
    secret_keys_line = next(ln for ln in code.splitlines() if ln.startswith("SECRET_VAR_KEYS"))
    assert "'NOTE'" in secret_keys_line and "'NOTE2'" in secret_keys_line and "'PLAIN'" not in secret_keys_line
    # The baseUrl default reads the secret back from the environment in its encoded form.
    base_url_line = next(ln for ln in code.splitlines() if ln.startswith("BASE_URL"))
    assert "quote(os.environ.get('ADMIN_PASSWORD', ''), safe='')" in base_url_line
    assert "安全提示" in code and "SECURITY" in code  # baseUrl-only hits raise the note too
    compile(code, filename, "exec")

    zip_name, raw_zip = export_mod.build_script_zip([], environment=env, element_map={})
    with zipfile.ZipFile(io.BytesIO(raw_zip), "r") as zf:
        readme = zf.read("README.md").decode("utf-8")
        for name in zf.namelist():
            content = zf.read(name).decode("utf-8")
            for leak in (secret, enc, enc_plus):
                assert leak not in content, (name, leak)
        assert "export NOTE='<your-secret>'" in readme
        assert "export NOTE2='<your-secret>'" in readme
        assert "export PLAIN" not in readme


def test_export_actions_sweep_manual_credentials_end_to_end(tmp_path: Path) -> None:
    """WHTEST-959: preview & zip from the worker never embed a manually typed env secret."""
    mods = _load_modules()
    store_mod, worker_mod = mods["store"], mods["worker"]
    rt = worker_mod.UiAutomationRuntime(store_mod.UiAutomationStore(tmp_path / "ua-export"))
    host = {"tenantId": "t-1", "projectId": "p-ui", "userId": "u-1", "userDisplayName": "Alice"}
    secret = "SuperSecret99!"
    scoped = {
        **host,
        "environment": {
            "id": "env-staging",
            "name": "Staging",
            "baseUrl": "http://127.0.0.1:8080",
            "variables": [{"key": "ADMIN_PASSWORD", "value": secret}],
        },
    }
    case = rt.handle_invoke("cases/create", {
        "_host": host, "projectVersionId": "v-1", "name": "手填密码登录",
        "steps": [
            {"action": "goto", "value": "/login"},
            {"action": "fill", "locator": {"strategy": "css", "value": "#pwd"}, "value": secret},
            {"action": "assert", "assertType": "valueEquals", "locator": {"strategy": "css", "value": "#pwd"}, "expected": secret},
        ],
    })
    assert case["ok"] is True, case
    cid = case["item"]["id"]
    preview = rt.handle_invoke(
        "exports/script-preview", {"_host": scoped, "caseIds": [cid], "environmentId": "env-staging"}
    )
    assert preview["ok"] is True, preview
    assert secret not in preview["code"]
    assert "_var(ctx, 'ADMIN_PASSWORD')" in preview["code"]
    assert "安全提示" in preview["code"]
    compile(preview["code"], preview["filename"], "exec")
    z_res = rt.handle_invoke(
        "exports/script-zip", {"_host": scoped, "caseIds": [cid], "environmentId": "env-staging"}
    )
    assert z_res["ok"] is True, z_res
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(z_res["contentBase64"])), "r") as zf:
        for name in zf.namelist():
            assert secret not in zf.read(name).decode("utf-8"), name



def test_ui_cases_requirement_catalog_via_gateway_and_no_requirement_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """t-1297 / t-1307 回归钉死（照抄 test-cases 的页面驱动口径）：

    1. ui-automation 作为消费方经互操作网关调 requirements.list@1 → 200（六道门全过）——页面
       「从测试用例导入」清单仍按它补文档 / 模块名；
    2. 页面左侧树是插件自己的目录树：cases/list 不再带需求树 ride-along，旧页面把 withTree /
       requirements 目录随请求带上也不渲染（响应里没有 tree），只回目录元数据 modules。
    """
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    rt = PlatformRuntime(
        plugins_dir=tmp_path / "plugins",
        bundled_plugins_dir=REPO_ROOT / "bundled-plugins",
    )
    req_pid = "com.wharttest.requirements"
    with TestClient(create_app(rt, require_auth=True)) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"email": "admin@admin.com", "password": os.environ.get("WHARTTEST_ADMIN_PASSWORD", "123456")},
        )
        assert login.status_code == 200, login.text

        proj = client.post("/api/v1/projects", json={"name": "whart-ui 测试项目", "key": "whart-ui"}).json()
        proj_id = proj["id"]
        for pid in (req_pid, PLUGIN_ID):
            en = client.post(f"/api/v1/plugins/{pid}/enable", json={})
            assert en.status_code == 200, en.text
        policy = client.put(
            f"/api/v1/projects/{proj_id}/policy",
            json={
                "plugins": {
                    "mode": "all",
                    "pluginRules": {
                        req_pid: {"enabled": True, "access": "full"},
                        PLUGIN_ID: {"enabled": True, "access": "full"},
                    },
                },
            },
        )
        assert policy.status_code == 200, policy.text
        # 绑定管理员会话的当前项目：x-route 在 bridge token 无 projectId claim 时回落到它。
        assert client.post(f"/api/v1/projects/{proj_id}/select").status_code == 200
        ver = client.post(f"/api/v1/projects/{proj_id}/versions", json={"name": "V1"}).json()
        ver_id = (ver.get("item") or ver)["id"]

        # ui-automation 页面槽位的 T2 bridge token（composition 下发，与页面同源）。
        comp = client.get(f"/api/ui/composition?projectId={proj_id}").json()
        slot = next(s for s in comp["slots"]["project.page.route"] if s["id"] == f"{PLUGIN_ID}.page")
        slot_data = slot.get("data") or {}
        token = slot_data.get("bridgeToken") or (slot_data.get("client") or {}).get("bridgeToken") or ""
        assert token, slot
        headers = {"X-Wharttest-T2-Bridge": token}

        # 1. 网关 200 钉死：ui-automation 消费 requirements.list@1（六道门全过）。
        gateway = client.post(
            f"/api/v1/plugins/{PLUGIN_ID}/bridge/call",
            headers=headers,
            json={
                "pluginId": req_pid,
                "export": "requirements.list@1",
                "payload": {"archived": False, "page": 1, "pageSize": 50, "projectVersionId": ver_id},
            },
        )
        assert gateway.status_code == 200, gateway.text
        assert gateway.json().get("ok") is True, gateway.text

        # 2. 页面的左侧树是目录树：cases/list 只回目录元数据，需求目录即便随请求带上也不渲染。
        created = client.post(
            f"/api/v1/x/{PLUGIN_ID}/modules/create",
            headers=headers,
            json={"name": "电商需求"},
        )
        assert created.status_code == 200, created.text
        top_id = created.json()["item"]["id"]
        child = client.post(
            f"/api/v1/x/{PLUGIN_ID}/modules/create",
            headers=headers,
            json={"name": "账户", "parentId": top_id},
        )
        assert child.status_code == 200, child.text
        catalog = [
            {"id": "req-e1", "code": "REQ-001", "title": "登录成功", "documentId": "doc-e", "documentName": "电商需求", "moduleId": "mod-e1", "moduleName": "账户"},
            {"id": "req-e2", "code": "REQ-002", "title": "下单", "documentId": "doc-e", "documentName": "电商需求", "moduleId": "mod-e2", "moduleName": "交易"},
        ]
        listing = client.post(
            f"/api/v1/x/{PLUGIN_ID}/cases/list",
            json={"projectVersionId": ver_id, "withTree": True, "page": 1, "pageSize": 20, "requirements": catalog},
        )
        assert listing.status_code == 200, listing.text
        body = listing.json()
        assert "tree" not in body
        # 目录元数据是页面左侧树的唯一来源：需求目录里的「交易」不会被带进来。
        assert [(m["name"], m["parentId"]) for m in body["modules"]] == [("电商需求", ""), ("账户", top_id)]
        lean = client.post(
            f"/api/v1/x/{PLUGIN_ID}/cases/list",
            json={"projectVersionId": ver_id, "page": 1, "pageSize": 20},
        )
        assert "tree" not in lean.json()


def test_cases_list_exposes_ai_concurrency_hint(tmp_path: Path) -> None:
    """t-1316：cases/list 响应携带宿主注入的模型并发提示（缺省 8、随 _host.aiLimits），
    页面用它作为分批转交的每批条目数；伪造越界值钳制到 [1, 1024]。"""
    mods = _load_modules()
    st = mods["store"].UiAutomationStore(tmp_path / "ua-ai-conc")
    rt = mods["worker"].UiAutomationRuntime(st)
    host = {"tenantId": "t-1", "projectId": "p-ui", "userId": "u-1", "userDisplayName": "Alice"}
    listed = rt.handle_invoke("cases/list", {"_host": {**host, "aiLimits": {"concurrency": 5}}})
    assert listed["aiConcurrency"] == 5
    fallback = rt.handle_invoke("cases/list", {"_host": host})
    assert fallback["aiConcurrency"] == 8
    clamped = rt.handle_invoke("cases/list", {"_host": {**host, "aiLimits": {"concurrency": 99999}}})
    assert clamped["aiConcurrency"] == 1024
    broken = rt.handle_invoke("cases/list", {"_host": {**host, "aiLimits": {"concurrency": "oops"}}})
    assert broken["aiConcurrency"] == 8


def test_overview_quality_metrics_count_automation_coverage_and_run_results(tmp_path: Path) -> None:
    """概览质量指标（docs/前端插件契约.md §9；《质量指标》§20-§22 的 3 条）的取数口径与载荷形状。

    - UI 自动化执行通过率 = 已结束执行里的通过 ÷ 已执行（通过 + 失败 + 错误）：排队 / 运行中的没有结论、不计，
      被跳过的用例没有执行、不计——「失败即停」的一次执行不会因为一次失败被算成一片失败。
    - UI 自动化用例覆盖率只回分子「UI 自动化用例数」（分母在测试用例插件）。
    - 比率类指标回「value = 百分比、total = 100」，分母为 0 时 total 为 null；projectVersionId 收窄范围。
    - 清单声明的指标与 worker 供数表一一对应（漂移即红），每条指标的载荷格式与声明一致。
    """
    mods = _load_modules()
    store = mods["store"].UiAutomationStore(tmp_path / "ua-quality")
    rt = mods["worker"].UiAutomationRuntime(store)
    worker = mods["worker"]
    host = {"tenantId": "t-1", "projectId": "p-ui", "userId": "u-1", "userDisplayName": "Alice"}

    manifest = yaml.safe_load((PLUGIN_DIR / "wharttest.plugin.yaml").read_text(encoding="utf-8"))
    declared = {metric["id"]: metric for metric in manifest["overview"]["metrics"]}
    assert set(declared) == set(worker._OVERVIEW_METRICS)
    # 「数据来源」分组名对齐《质量指标》的类型列（UI自动化）
    assert manifest["overview"]["name"] == "UI自动化"
    # 逐指标适配图表：计数只给数字卡；覆盖率与通过率给仪表盘 / 进度条
    assert {mid: m["charts"] for mid, m in declared.items()} == {
        "cases-total": ["stat"],
        "ui-automation-coverage": ["stat", "gauge", "progress"],
        "ui-run-pass-rate": ["stat", "gauge", "progress"],
    }

    def metric(metric_id: str, version: str | None = "v-1") -> dict[str, Any]:
        payload: dict[str, Any] = {"_host": host, "metric": metric_id}
        if version:
            payload["projectVersionId"] = version
        res = rt.handle_invoke("overview/metric", payload)
        assert res.get("ok") is True, res
        return res

    # 空库：计数为 0、比率没有分母（total = null → 仪表盘 / 进度条回落数字卡）
    assert metric("ui-run-pass-rate") == {"ok": True, "format": "number", "value": 0, "total": None}
    assert metric("cases-total") == {"ok": True, "format": "number", "value": 0, "total": None}
    assert metric("ui-automation-coverage") == {"ok": True, "format": "number", "value": 0, "total": None}

    # 用例：本版本 3 条（P0 / P1 / P2 各一）、别的版本 1 条
    for version, priorities in (("v-1", ("P0", "P1", "P2")), ("v-2", ("P1",))):
        for index, priority in enumerate(priorities):
            store.create_case(
                "t-1",
                "p-ui",
                version,
                {"name": f"{version} 用例 {index}", "priority": priority, "steps": []},
                actor="u-1",
            )
    assert metric("cases-total") == {"ok": True, "format": "number", "value": 3, "total": None}
    assert metric("cases-total", version=None)["value"] == 4
    # 覆盖率的分子就是 UI 自动化用例数
    assert metric("ui-automation-coverage") == {"ok": True, "format": "number", "value": 3, "total": None}

    def run(
        version: str,
        counters: tuple[int, int, int],
        *,
        skipped: int = 0,
        status: str = "done",
    ) -> None:
        """一次执行记录：``counters`` 是（通过 / 失败 / 错误）的用例数，``skipped`` 是被跳过的用例数。"""
        created = store.create_run(
            "t-1",
            "p-ui",
            version,
            name="执行套件",
            environment=None,
            node=None,
            case_ids=[],
            suite_ids=[],
            total=sum(counters) + skipped,
            headless=True,
            actor="u-1",
        )
        store.finish_run(
            "t-1",
            "p-ui",
            created["id"],
            status=status,
            results=[],
            passed=counters[0],
            failed=counters[1],
            error=counters[2],
            skipped=skipped,
        )

    # 本版本：2 通过 1 失败 / 3 通过 / 1 通过 1 错误（另有 2 条被跳过）/ 什么都没执行就失败的一次
    run("v-1", (2, 1, 0))
    run("v-1", (3, 0, 0))
    run("v-1", (1, 0, 1), skipped=2)
    run("v-1", (0, 0, 0), status="failed")
    run("v-2", (4, 0, 0))
    # 还在排队的一次（计数器还没意义）：UI 自动化允许同项目多次在途
    store.create_run(
        "t-1", "p-ui", "v-1", name="排队中", environment=None, node=None, case_ids=[], suite_ids=[],
        total=9, headless=True, actor="u-1",
    )

    # 通过率：6 ÷（6 + 1 + 1）= 75；跳过与排队中的那次都不进分母
    assert metric("ui-run-pass-rate") == {"ok": True, "format": "number", "value": 75, "total": 100}
    assert metric("ui-run-pass-rate", version=None)["value"] == 83  # 10 ÷ 12

    # 每条声明指标的载荷格式与清单一致；带分母的比率只回分子（total = null），由宿主合成
    for metric_id, spec in declared.items():
        payload = metric(metric_id)
        assert payload["format"] == spec["format"], metric_id
        if "denominator" in spec:
            assert payload["format"] == "number" and payload["total"] is None, metric_id
            assert spec["denominator"] == {"pluginId": "com.wharttest.test-cases", "metric": "cases-total"}
        elif spec["format"] == "number":
            assert isinstance(payload["value"], int) and payload["total"] in (None, 100), metric_id
        elif spec["format"] == "distribution":
            assert payload["items"] and all({"label", "labelEn", "value"} <= set(item) for item in payload["items"])
    # 未声明的 id 报 metric_not_found（宿主按 404 呈现）
    missing = rt.handle_invoke("overview/metric", {"_host": host, "metric": "nope"})
    assert missing["ok"] is False and missing["code"] == "metric_not_found"


def test_normalize_steps_persists_upload_step_file_reference() -> None:
    mods = _load_modules()
    store = mods["store"]
    steps = store.normalize_steps(
        [
            {
                "name": "上传解析文档",
                "action": "upload",
                "locator": {"strategy": "css", "value": "input[type=file]"},
                "fileId": "fl-abc123",
                "fileName": "知识库手册.docx",
                "screenshot": True,
            }
        ]
    )
    assert steps[0]["action"] == "upload"
    assert steps[0]["fileId"] == "fl-abc123"
    assert steps[0]["fileName"] == "知识库手册.docx"
    assert steps[0]["locator"] == {"strategy": "css", "value": "input[type=file]"}
    with pytest.raises(store.StoreError) as missing_file:
        store.normalize_steps(
            [
                {
                    "action": "upload",
                    "locator": {"strategy": "css", "value": "input[type=file]"},
                }
            ]
        )
    assert missing_file.value.code == "invalid_input"
    with pytest.raises(store.StoreError) as missing_locator:
        store.normalize_steps([{"action": "upload", "fileId": "fl-abc123"}])
    assert missing_locator.value.code == "invalid_input"
    # 非 upload 步骤不保留残留文件引用。
    other = store.normalize_steps(
        [{"action": "click", "locator": {"strategy": "css", "value": "#ok"}, "fileId": "fl-x"}]
    )
    assert "fileId" not in other[0] and "fileName" not in other[0]


def test_ai_edit_and_repair_preserve_existing_upload_steps() -> None:
    """AI 编辑 / 修复：既有 upload 步骤原样保留，不得新建或更换上传文件。"""
    mods = _load_modules()
    ai = mods["ai_prompts"]
    original_steps = mods["store"].normalize_steps(
        [
            {"id": "st-1", "name": "打开导入页", "action": "goto", "value": "/import"},
            {
                "id": "st-2",
                "name": "上传需求手册",
                "action": "upload",
                "locator": {"strategy": "css", "value": 'input[type="file"]'},
                "fileId": "fl-abc123",
                "fileName": "需求手册.pdf",
            },
            {
                "id": "st-3",
                "name": "点击提交",
                "action": "click",
                "locator": {"strategy": "css", "value": "#submit"},
            },
        ]
    )
    original = {
        "code": "UIC-0001",
        "name": "导入需求手册",
        "module": "文档",
        "priority": "P1",
        "description": "",
        "preconditions": "",
        "tags": [],
        "steps": original_steps,
    }
    edit_prompt = ai.build_edit_prompt(case=original, instruction="把提交按钮选择器改为 #submit-btn", language="zh")
    assert "文件上传步骤规则" in edit_prompt["prompt"]
    edited_steps = [
        dict(original_steps[0]),
        dict(original_steps[1]),
        {**original_steps[2], "locator": {"strategy": "css", "value": "#submit-btn"}},
    ]
    edited = ai.parse_edit_response(
        content=json.dumps(
            {"name": original["name"], "module": "文档", "steps": edited_steps}, ensure_ascii=False
        ),
        original=original,
    )
    steps = edited["updates"]["steps"]
    assert steps[1]["action"] == "upload"
    assert steps[1]["fileId"] == "fl-abc123"
    assert steps[1]["fileName"] == "需求手册.pdf"
    assert steps[1]["id"] == "st-2"
    assert steps[0]["id"] == "st-1"
    assert steps[2]["locator"]["value"] == "#submit-btn"
    # 更换上传文件 / 原用例没有 upload 步骤时新建 upload 都被严格拒绝。
    with pytest.raises(ai.AiOutputError):
        ai.parse_edit_response(
            content=json.dumps(
                {
                    "name": original["name"],
                    "steps": [
                        dict(original_steps[0]),
                        {**original_steps[1], "fileId": "fl-invented"},
                        dict(original_steps[2]),
                    ],
                },
                ensure_ascii=False,
            ),
            original=original,
        )
    without_upload = {**original, "steps": [original_steps[0], original_steps[2]]}
    with pytest.raises(ai.AiOutputError):
        ai.parse_edit_response(
            content=json.dumps(
                {
                    "name": original["name"],
                    "steps": [
                        dict(original_steps[0]),
                        {**original_steps[1], "id": ""},
                        dict(original_steps[2]),
                    ],
                },
                ensure_ascii=False,
            ),
            original=without_upload,
        )
    repair_prompt = ai.build_repair_prompt(
        case=original,
        failure={"failedStep": {"no": 3, "name": "点击提交", "action": "click"}},
        round_no=1,
        max_rounds=3,
        language="zh",
    )
    assert "文件上传步骤规则" in repair_prompt["prompt"]
    repaired = ai.parse_repair_response(
        content=json.dumps(
            {
                "category": "locator_drift",
                "summary": "提交按钮定位漂移",
                "rootCause": "按钮 id 变更",
                "changes": "更新定位器",
                "steps": edited_steps,
            },
            ensure_ascii=False,
        ),
        original=original,
    )
    assert repaired["steps"][1]["action"] == "upload"
    assert repaired["steps"][1]["fileId"] == "fl-abc123"
    assert repaired["changedStepNos"] == [3]


def test_script_export_embeds_upload_steps_and_bundles_files(tmp_path: Path) -> None:
    """Playwright 导出：upload 步骤生成 set_input_files，zip 打包 files/ 并在文件缺失时显式告警。"""
    mods = _load_modules()
    store_mod, worker_mod = mods["store"], mods["worker"]
    uploaded = {
        "fl-abc123": (
            b"PDFDATA",
            {
                "id": "fl-abc123",
                "filename": "需求手册.pdf",
                "contentType": "application/pdf",
                "size": 7,
                "purpose": "ui-automation",
                "createdAt": "2026-12-22T00:00:00Z",
            },
        )
    }

    def host_rpc(method: str, params: dict[str, Any]) -> dict[str, Any]:
        assert method == "host.files.get"
        fid = str(params.get("fileId") or "")
        if fid not in uploaded:
            raise store_mod.StoreError("file_not_found", "文件不存在或已被删除。")
        raw, meta = uploaded[fid]
        if params.get("includeContent") is False:
            return {"item": meta}
        return {"item": meta, "contentBase64": base64.b64encode(raw).decode("ascii")}

    rt = worker_mod.UiAutomationRuntime(
        store_mod.UiAutomationStore(tmp_path / "ua-upload-export"), host_rpc=host_rpc
    )
    host = {"tenantId": "t-1", "projectId": "p-ui", "userId": "u-1", "userDisplayName": "Alice"}
    scoped = {
        **host,
        "environment": {"id": "env-1", "name": "Staging", "baseUrl": "http://127.0.0.1:8080"},
    }
    upload_step = {
        "action": "upload",
        "name": "上传需求手册",
        "locator": {"strategy": "css", "value": 'input[type="file"]'},
        "fileId": "fl-abc123",
        "fileName": "需求手册.pdf",
    }
    case = rt.handle_invoke(
        "cases/create",
        {
            "_host": host,
            "projectVersionId": "v-1",
            "name": "上传需求手册",
            "steps": [
                {"action": "goto", "value": "/import"},
                upload_step,
                {"action": "click", "locator": {"strategy": "css", "value": "#submit"}},
            ],
        },
    )
    assert case["ok"] is True, case
    cid = case["item"]["id"]

    preview = rt.handle_invoke(
        "exports/script-preview", {"_host": scoped, "caseIds": [cid], "environmentId": "env-1"}
    )
    assert preview["ok"] is True, preview
    assert preview["warnings"] == []
    assert "set_input_files(os.path.join(_SCRIPT_DIR, 'files/fl-abc123-需求手册.pdf'))" in preview["code"]
    assert "# Unbound step: action=upload" not in preview["code"]
    compile(preview["code"], preview["filename"], "exec")

    zip_res = rt.handle_invoke(
        "exports/script-zip", {"_host": scoped, "caseIds": [cid], "environmentId": "env-1"}
    )
    assert zip_res["ok"] is True, zip_res
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(zip_res["contentBase64"])), "r") as zf:
        names = set(zf.namelist())
        assert "files/fl-abc123-需求手册.pdf" in names
        assert zf.read("files/fl-abc123-需求手册.pdf") == b"PDFDATA"
        py_name = next(n for n in names if n.endswith(".py") and n != "conftest.py")
        assert "_SCRIPT_DIR" in zf.read(py_name).decode("utf-8")
        assert "files/fl-abc123-需求手册.pdf" in zf.read("README.md").decode("utf-8")

    # 引用的文件已被删除：preview / zip 都显式告警，脚本本体生成显式失败的 AssertionError。
    gone = rt.handle_invoke(
        "cases/create",
        {
            "_host": host,
            "projectVersionId": "v-1",
            "name": "上传已删文件",
            "steps": [
                {"action": "goto", "value": "/import"},
                {**upload_step, "fileId": "fl-gone", "fileName": "old.pdf"},
            ],
        },
    )
    assert gone["ok"] is True, gone
    gone_id = gone["item"]["id"]
    gone_preview = rt.handle_invoke(
        "exports/script-preview", {"_host": scoped, "caseIds": [gone_id], "environmentId": "env-1"}
    )
    assert gone_preview["ok"] is True, gone_preview
    assert "raise AssertionError(" in gone_preview["code"]
    assert [w.get("fileId") for w in gone_preview["warnings"]] == ["fl-gone"]
    gone_zip = rt.handle_invoke(
        "exports/script-zip", {"_host": scoped, "caseIds": [gone_id], "environmentId": "env-1"}
    )
    assert gone_zip["ok"] is True, gone_zip
    assert [w.get("fileId") for w in gone_zip["warnings"]] == ["fl-gone"]
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(gone_zip["contentBase64"])), "r") as zf:
        assert not any(n.startswith("files/") for n in zf.namelist())

    # 旧宿主未广告 host.files：同样降级为「文件不可用」显式告警，不静默丢步骤。
    legacy_rt = worker_mod.UiAutomationRuntime(
        store_mod.UiAutomationStore(tmp_path / "ua-upload-export-legacy")
    )
    legacy_case = legacy_rt.handle_invoke(
        "cases/create",
        {
            "_host": host,
            "projectVersionId": "v-1",
            "name": "旧宿主上传",
            "steps": [
                {"action": "goto", "value": "/import"},
                upload_step,
            ],
        },
    )
    assert legacy_case["ok"] is True, legacy_case
    legacy_preview = legacy_rt.handle_invoke(
        "exports/script-preview",
        {"_host": scoped, "caseIds": [legacy_case["item"]["id"]], "environmentId": "env-1"},
    )
    assert legacy_preview["ok"] is True, legacy_preview
    assert "raise AssertionError(" in legacy_preview["code"]
    assert [w.get("fileId") for w in legacy_preview["warnings"]] == ["fl-abc123"]


def test_worker_reverse_host_rpc_fetches_upload_file_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """main() 握手广告 host.files 后，导出脚本经反向 RPC host.files.get 获取上传文件元数据。"""
    mods = _load_modules()
    store_mod, worker_mod = mods["store"], mods["worker"]
    rt = worker_mod.UiAutomationRuntime(store_mod.UiAutomationStore(tmp_path / "ua-host-rpc"))
    host = {"tenantId": "t-1", "projectId": "p-ui", "userId": "u-1", "userDisplayName": "Alice"}
    scoped = {
        **host,
        "environment": {"id": "env-1", "name": "Staging", "baseUrl": "http://127.0.0.1:8080"},
    }
    case = rt.handle_invoke(
        "cases/create",
        {
            "_host": host,
            "projectVersionId": "v-1",
            "name": "上传需求手册",
            "steps": [
                {"action": "goto", "value": "/import"},
                {
                    "action": "upload",
                    "name": "上传需求手册",
                    "locator": {"strategy": "css", "value": 'input[type="file"]'},
                    "fileId": "fl-abc123",
                    "fileName": "需求手册.pdf",
                },
            ],
        },
    )
    assert case["ok"] is True, case
    cid = case["item"]["id"]

    class _ScriptedStdin:
        def __init__(self, lines: list[str]) -> None:
            self._lines = list(lines)

        def readline(self) -> str:
            return self._lines.pop(0) if self._lines else ""

    hello = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "hello",
        "params": {"protocolVersion": "wharttest.rpc/1", "hostCapabilities": ["host.files"]},
    }
    invoke = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "invoke",
        "params": {
            "action": "exports/script-preview",
            "tenant": "t-1",
            "payload": {"_host": scoped, "caseIds": [cid], "environmentId": "env-1"},
        },
    }
    host_item = {
        "id": "fl-abc123",
        "filename": "需求手册.pdf",
        "contentType": "application/pdf",
        "size": 7,
        "purpose": "ui-automation",
        "createdAt": "2026-12-22T00:00:00Z",
    }
    host_reply = {
        "jsonrpc": "2.0",
        "id": f"host-{os.getpid()}-1",
        "result": {"item": host_item},
    }
    shutdown = {"jsonrpc": "2.0", "id": 3, "method": "shutdown"}
    stdin = _ScriptedStdin(
        [json.dumps(item) + "\n" for item in (hello, invoke, host_reply, shutdown)]
    )
    stdout = io.StringIO()
    monkeypatch.setattr(worker_mod, "UiAutomationRuntime", lambda: rt)
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "stdout", stdout)
    worker_mod.main()

    frames = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    host_reqs = [f for f in frames if f.get("method") == "host.files.get"]
    assert host_reqs and host_reqs[0]["params"] == {"fileId": "fl-abc123", "includeContent": False}
    invoke_res = next(f for f in frames if f.get("id") == 2)["result"]
    assert invoke_res["ok"] is True, invoke_res
    assert invoke_res["warnings"] == []
    assert "set_input_files(os.path.join(_SCRIPT_DIR, 'files/fl-abc123-需求手册.pdf'))" in invoke_res["code"]
