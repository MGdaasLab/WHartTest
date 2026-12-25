"""The api-testing backend runs on the Python plugin SDK (`wharttest_plugin_sdk`).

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
PLUGIN_DIR = REPO_ROOT / "bundled-plugins" / "api-testing"
BACKEND_DIR = PLUGIN_DIR / "backend"
PLUGIN_ID = "com.wharttest.api-testing"

_MODULE_NAMES = (
    "redact", "outbound", "scripts", "dbquery", "executor", "dataset", "store", "importers",
    "exports", "ai_prompts", "worker",
)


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
    cached = sys.modules.get("_at_sdk_worker")
    if cached is not None:
        return cached
    saved = {name: sys.modules.get(name) for name in _MODULE_NAMES[:-1]}
    try:
        # Load in dependency order and borrow the short names as we go, so each module's own
        # ``from executor import ...`` style imports resolve while it executes.
        for name in _MODULE_NAMES[:-1]:
            module = _exec_module(f"_at_sdk_{name}", f"{name}.py")
            sys.modules[name] = module
        return _exec_module("_at_sdk_worker", "worker.py")
    finally:
        for name, mod in saved.items():
            if mod is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod


def test_api_testing_backend_imports_installed_sdk() -> None:
    """The SDK is installed (pip/uv), never vendored into the plugin directory."""
    import wharttest_plugin_sdk

    assert not (BACKEND_DIR / "wharttest_plugin_sdk").exists()
    assert not (BACKEND_DIR / "seal.py").exists()  # the SDK's seal module replaced the vendored copy
    assert not (PLUGIN_DIR / "worker.py").exists()  # the backend lives in backend/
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
    store = worker.ApiTestingStore()
    assert store.data_dir == host_dir.resolve()
    assert store.db_path == host_dir.resolve() / "api_testing.sqlite3"


def test_worker_protocol_loop_and_notifications_come_from_sdk(tmp_path: Path) -> None:
    worker = _load_worker_module()
    runtime = worker.ApiTestingRuntime(worker.ApiTestingStore(tmp_path / "data"))
    built = worker.build_worker(runtime)
    assert set(built.actions) == set(worker._HANDLERS)
    assert built.notifications is runtime.notifications

    runtime.notifications.emit(
        "ai.generated",
        "ai:job1",
        project_id="p-1",
        actor_id="u-1",
        target_name="1 个场景用例 / 1 个接口用例",
        facts={"scenarios": 1, "tests": 1, "rejected": 0},
    )
    host = {"tenantId": "t-1", "projectId": "p-1", "userId": "u-1", "userDisplayName": "操作人"}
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
            "params": {"action": "runs/start", "payload": {"_host": host}},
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
    assert status["ok"] is True and status["hasVersion"] is False
    assert status["counts"] == {"apis": 0, "tests": 0, "scenarios": 0, "models": 0, "environments": 0, "runs": 0, "suites": 0}

    refused = responses[2]["result"]
    assert refused == {"ok": False, "code": "version_required", "message": "请先在顶栏选择或创建项目版本"}
    assert responses[3]["error"]["code"] == -32601

    assert responses[4]["result"] == {
        "events": [
            {
                "event": "ai.generated",
                "instanceKey": "ai:job1",
                "projectId": "p-1",
                "actorId": "u-1",
                "targetId": "",
                "targetName": "1 个场景用例 / 1 个接口用例",
                "linkQuery": "",
                "facts": {"scenarios": "1", "tests": "1", "rejected": "0"},
            }
        ],
        "dropped": 0,
    }
    assert responses[5]["result"] == {"ok": True}


def test_manifest_entry_points_at_the_sdk_backend() -> None:
    import yaml

    manifest = yaml.safe_load((PLUGIN_DIR / "wharttest.plugin.yaml").read_text(encoding="utf-8"))
    assert manifest["id"] == PLUGIN_ID and manifest["tier"] == "T1"
    assert manifest["entry"]["command"][-1] == "backend/worker.py"
    # 依赖只声明 SDK；密封 / 出网 / 协议循环都来自它，不再进 requires.packages。
    # psycopg / PyMySQL 是数据库钩子的驱动（缺失时执行明确报错，不静默跳过）。
    assert manifest["requires"]["packages"] == [
        "PyYAML>=6.0",
        "regex>=2024.11.6",
        "cryptography>=44",
        "quickjs-ng>=0.18",
        "psycopg[binary]>=3.2",
        "PyMySQL>=1.1",
    ]
