"""The test-cases backend runs on the Python plugin SDK (`wharttest_plugin_sdk`).

Pins two things:
- the plugin directory carries no vendored SDK copy: the runtime imports the SDK installed in
  the host environment (`wharttest-plugin-sdk` is a workspace dependency shipped with the server);
- the worker is assembled by the SDK's `PluginWorker` (protocol loop, `_host` parsing, shared
  notification queue), so protocol envelopes and business failures keep their contracts.
"""

from __future__ import annotations

import importlib.util
import io
import json
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "bundled-plugins" / "test-cases"
BACKEND_DIR = PLUGIN_DIR / "backend"
PLUGIN_ID = "com.wharttest.test-cases"
INTERNAL_ACTIONS = frozenset({"ai/job-list-pending", "ai/job-state", "ai/job-mark-applied"})


def _exec_module(key: str, filename: str) -> Any:
    cached = sys.modules.get(key)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(key, BACKEND_DIR / filename)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[key] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_worker_module() -> Any:
    cached = sys.modules.get("_tc_sdk_worker")
    if cached is not None:
        return cached
    _exec_module("_tc_sdk_ai_prompts", "ai_prompts.py")
    _exec_module("_tc_sdk_xlsx", "xlsx.py")
    saved = {name: sys.modules.get(name) for name in ("store", "ai_prompts", "exports", "imports", "xlsx")}
    for name in ("store", "ai_prompts", "xlsx", "exports", "imports"):
        module = sys.modules.get("_tc_sdk_" + name) or _exec_module(
            "_tc_sdk_" + name, f"{name}.py"
        )
        sys.modules[name] = module
    try:
        return _exec_module("_tc_sdk_worker", "worker.py")
    finally:
        for name, mod in saved.items():
            if mod is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod


def test_test_cases_backend_imports_installed_sdk() -> None:
    """The SDK is installed (pip/uv), never vendored into the plugin directory."""
    import wharttest_plugin_sdk

    assert not (BACKEND_DIR / "wharttest_plugin_sdk").exists()
    sdk_path = Path(wharttest_plugin_sdk.__file__).resolve()
    assert BACKEND_DIR.resolve() not in sdk_path.parents
    assert (sdk_path.parent / "worker.py").is_file()
    assert (sdk_path.parent / "host.py").is_file()


def test_store_default_data_dir_reads_sdk_host_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = _load_worker_module()
    host_dir = tmp_path / "host-data"
    monkeypatch.setenv("WHARTTEST_PLUGIN_DATA_DIR", str(host_dir))
    store = worker.TestCasesStore()
    assert store.data_dir == host_dir.resolve()
    assert store.db_path == host_dir.resolve() / "test_cases.sqlite3"


def test_worker_protocol_loop_and_notifications_come_from_sdk(tmp_path: Path) -> None:
    worker = _load_worker_module()
    runtime = worker.TestCasesRuntime(worker.TestCasesStore(tmp_path / "data"))
    built = worker.build_worker(runtime)
    assert set(built.actions) == (
        set(worker.READ_ACTIONS) | set(worker.WRITE_ACTIONS) | set(INTERNAL_ACTIONS)
    )
    assert built.notifications is runtime.notifications

    runtime.notifications.emit(
        "cases.generated",
        "gen:test1",
        project_id="p-1",
        actor_id="u-1",
        target_name="1 条用例",
        facts={"accepted": 1, "rejected": 0},
    )
    host = {"tenantId": "t-1", "projectId": "p-1", "userId": "u-1", "userDisplayName": "Tester"}
    requests = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "hello",
            "params": {"protocolVersion": "wharttest.rpc/1", "capabilityToken": "tok-1"},
        },
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "invoke",
            "params": {"action": "status", "payload": {"_host": host}},
        },
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "invoke",
            "params": {"action": "cases/create", "payload": {"_host": host, "title": "缺版本"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "invoke",
            "params": {"action": "no/such-action", "payload": {"_host": host}},
        },
        {"jsonrpc": "2.0", "id": 5, "method": "notifications/drain"},
        {"jsonrpc": "2.0", "id": 6, "method": "shutdown"},
    ]
    payload = "".join(json.dumps(req, ensure_ascii=False) + "\n" for req in requests).encode(
        "utf-8"
    )
    out = io.BytesIO()
    built.serve(io.BytesIO(payload), out)
    responses = [json.loads(line) for line in out.getvalue().decode("utf-8").splitlines()]

    assert len(responses) == 6
    hello = responses[0]["result"]
    assert hello["status"] == "accept" and hello["pluginVersion"] == worker.PLUGIN_VERSION
    assert "notifications/drain" in hello["methods"]

    status = responses[1]["result"]
    assert status["ok"] is True and status["pluginId"] == PLUGIN_ID
    assert status["projectId"] == "p-1"

    refused = responses[2]["result"]
    assert refused == {
        "ok": False,
        "code": "version_required",
        "message": "请先在顶栏选择或创建项目版本",
    }
    assert responses[3]["error"]["code"] == -32601

    assert responses[4]["result"] == {
        "events": [
            {
                "event": "cases.generated",
                "instanceKey": "gen:test1",
                "projectId": "p-1",
                "actorId": "u-1",
                "targetId": "",
                "targetName": "1 条用例",
                "linkQuery": "",
                "facts": {"accepted": "1", "rejected": "0"},
            }
        ],
        "dropped": 0,
    }
    assert responses[5]["result"] == {"ok": True}
