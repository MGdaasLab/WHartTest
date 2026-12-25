"""UI 自动化插件：环境配置统一到基座的项目环境，执行节点取基座的执行节点。

两条线分开验证：

- **环境（被测系统在哪）**：地址与变量来自「项目配置 › 环境」。页面经 host.project.environments 读选项；
  worker 只认宿主按清单能力位 environment:read 注入的 _host.environment，且只留地址与变量——请求头、
  函数、数据库凭据不进插件的状态、存储与响应。插件自带的环境页签、增删改接口与存储写入全部下线；
  旧环境记录留在库里不再读写，只读一次名称与地址给迁移提示，并按名称 / 地址对应到项目环境，
  对不上标「环境缺失」。相对路径没有基础地址时不启动浏览器。
- **执行节点（在哪里跑）**：宿主按当前用户可见性（公共 ∪ 本人私有）与 node.exec 解析后注入
  _host.executionNode(s)（清单能力位 node:read），只含节点公开档案；执行必须显式选一个在线节点，
  执行记录留节点名称快照。
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from httpx import ASGITransport, AsyncClient
from wharttest_contracts import ServiceError
from wharttest_contracts.manifest import PluginManifest
from wharttest_server import create_app
from wharttest_server.runtime import PlatformRuntime
from wharttest_server.runtime.install_dispatch import _plugin_wants_environment
from wharttest_server.runtime.plugin_host_nodes import (
    plugin_wants_execution_nodes,
    resolve_execution_node_context,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "bundled-plugins" / "ui-automation"
BACKEND_DIR = PLUGIN_DIR / "backend"  # 后端 worker 与同级模块在 backend/
# 新前端是 React + antd 工程（frontend/src）；旧 ui/ 原生 JS 已随重构删除。
UI_SRC = PLUGIN_DIR / "frontend" / "src"
PLUGIN_ID = "com.wharttest.ui-automation"

HOST = {"tenantId": "t-1", "projectId": "p-ui", "userId": "u-1", "userDisplayName": "Alice"}
NODE = {"nodeId": "node-1", "name": "CI 测试机", "status": "online", "osName": "posix", "arch": "amd64"}
NODE_PROFILE_KEYS = {"nodeId", "name", "status", "osName", "arch", "scope"}
REMOVED_ENV_ACTIONS = (
    "environments/create",
    "environments/update",
    "environments/delete",
    "environments/set-default",
    "environments/list",
    "environments/get",
)
ADMIN_EMAIL = "admin@admin.com"
ADMIN_PWD = "123456"
USER_PWD = "NodeRole#2026"


def _load_modules() -> dict[str, Any]:
    """Load ui-automation modules under isolated sys.modules aliases (same pattern as the main test file)."""
    cache_key = "_wharttest_ui_automation_host_context_loaded"
    cached = sys.modules.get(cache_key)
    if cached is not None:
        return cached  # type: ignore[return-value]
    names = ("redact", "outbound", "outbound_proxy", "store", "browser_engine", "ai_prompts", "script_export", "host_context", "worker")
    saved = {name: sys.modules.pop(name) for name in names if name in sys.modules}
    sys.path.insert(0, str(BACKEND_DIR))
    loaded: dict[str, Any] = {}
    try:
        for name in names:
            spec = importlib.util.spec_from_file_location(name, BACKEND_DIR / f"{name}.py")
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            sys.modules[name] = mod
            spec.loader.exec_module(mod)
            loaded[name] = mod
    finally:
        del sys.path[0]
        for name in names:
            sys.modules.pop(name, None)
        sys.modules.update(saved)
    sys.modules[cache_key] = loaded  # type: ignore[assignment]
    return loaded


def _environment(env_id: str = "env-staging", **extra: Any) -> dict[str, Any]:
    """What the host resolves for a project environment (global merge + database secret decrypt)."""
    return {
        "id": env_id,
        "name": "Staging",
        "baseUrl": "https://sut.example.test",
        "variables": [{"key": "ADMIN_USER", "value": "alice"}],
        **extra,
    }


def _runtime(tmp_path: Path) -> tuple[dict[str, Any], Any, Any]:
    mods = _load_modules()
    store = mods["store"].UiAutomationStore(tmp_path / "data")
    # 切片E 节点化：runs/start 只创建 queued 记录并返回编排计划，无本地执行线程可注入。
    return mods, store, mods["worker"].UiAutomationRuntime(store)


def _case(rt: Any, host: dict[str, Any], *, value: str, name: str = "用例") -> str:
    res = rt.handle_invoke(
        "cases/create",
        {"_host": host, "projectVersionId": "v-1", "name": name, "steps": [{"action": "goto", "value": value}]},
    )
    assert res["ok"] is True, res
    return str(res["item"]["id"])


def _start(rt: Any, host: dict[str, Any], case_id: str, **extra: Any) -> dict[str, Any]:
    return rt.handle_invoke(
        "runs/start",
        {"_host": host, "projectVersionId": "v-1", "caseIds": [case_id], "nodeId": NODE["nodeId"], **extra},
    )


def _finalize(rt: Any, host: dict[str, Any], run_id: str) -> dict[str, Any]:
    """节点编排的收尾协议：终态落库后重读记录（queued 记录无本地线程，等不到 done）。"""
    fin = rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": run_id})
    assert fin["ok"] is True, fin
    got = rt.handle_invoke("runs/get", {"_host": host, "runId": run_id})
    assert got["ok"] is True, got
    return got["item"]


# ---------- manifest, worker surface & page guards ----------


def test_plugin_drops_environment_crud_and_declares_the_two_host_channels() -> None:
    raw = yaml.safe_load((PLUGIN_DIR / "wharttest.plugin.yaml").read_text(encoding="utf-8"))
    action_perms = raw["entry"]["actionPermissions"]
    for gone in REMOVED_ENV_ACTIONS:
        assert gone not in action_perms, gone
    assert action_perms["migration/legacy-environments"] == "project.view"
    assert action_perms["execution-nodes/list"] == "project.view"
    assert "environment:read" in raw["capabilities"] and "node:read" in raw["capabilities"]
    allowlist = raw["client"]["apiAllowlist"]
    assert "host.project.environments" in allowlist
    assert "plugin.store.get" in allowlist and "plugin.store.put" in allowlist

    model = PluginManifest.model_validate(raw)
    assert model.client is not None and model.client.scope == "project"
    assert _plugin_wants_environment(model) is True
    assert plugin_wants_execution_nodes(model) is True

    mods = _load_modules()
    handlers = set(mods["worker"]._HANDLERS)
    assert handlers.isdisjoint(REMOVED_ENV_ACTIONS)
    assert {"migration/legacy-environments", "execution-nodes/list"} <= handlers
    # No write path is left on the legacy table: only the read-only summary exists.
    store_cls = mods["store"].UiAutomationStore
    for gone in (
        "create_environment",
        "update_environment",
        "delete_environment",
        "set_default_environment",
        "get_environment",
        "get_default_environment",
        "list_environments",
    ):
        assert not hasattr(store_cls, gone), gone
    assert callable(store_cls.list_legacy_environments)


def test_ui_has_no_environment_tab_and_reads_environments_from_the_host() -> None:
    # 新前端（React + antd）没有环境页签：全部源码里不再出现 environments/* 本地增删改动作，
    # 环境配置只在基座的项目环境里维护。
    ui_sources = "\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted(UI_SRC.rglob("*"))
        if path.is_file() and path.suffix in (".ts", ".tsx", ".css")
    )
    for gone in REMOVED_ENV_ACTIONS:
        assert gone not in ui_sources, gone
    # 环境选项只读自宿主 host.project.environments；执行节点选项只读自 execution-nodes/list。
    assert "host.project.environments" in (UI_SRC / "hooks" / "useEnvironment.ts").read_text(encoding="utf-8")
    assert "execution-nodes/list" in (UI_SRC / "hooks" / "useExecutionNodes.ts").read_text(encoding="utf-8")
    # 执行记录列是节点名称快照；运行弹窗两种引擎都必发 nodeId（切片E 节点化）。
    runs_detail = (UI_SRC / "pages" / "ui-automation" / "runs" / "RunDetail.tsx").read_text(encoding="utf-8")
    assert "run.nodeName || '—'" in runs_detail
    assert "rfNodeLocalField" not in ui_sources
    start_dialog = (UI_SRC / "pages" / "ui-automation" / "runs" / "StartRunDialog.tsx").read_text(encoding="utf-8")
    assert "nodeId: chosenNode" in start_dialog
    assert "不带 nodeId 的执行请求一律不发" in start_dialog


# ---------- worker: project environment ----------


def test_selected_environment_comes_from_the_host_only(tmp_path: Path) -> None:
    _mods, store, rt = _runtime(tmp_path)
    node_host = {
        **HOST,
        "executionNode": NODE,
        "outboundTargets": ["127.0.0.1"],  # 提交侧出站白名单预检（切片E 节点化后 runs/start 即校验）
    }
    scoped = {**node_host, "environment": _environment(baseUrl="http://127.0.0.1:8080")}
    absolute = _case(rt, HOST, value="http://127.0.0.1:8080/login")

    # A selected id the host did not resolve (legacy plugin id, deleted environment) is
    # "environment missing" in both languages — never a fallback to the legacy table or to a run
    # without a base URL.
    for lang, fragment in (("zh", "项目配置 › 环境"), ("en", "Project Config › Environments")):
        refused = _start(rt, node_host, absolute, environmentId="env-legacy", language=lang)
        assert refused["ok"] is False and refused["code"] == "environment_missing", refused
        assert fragment in refused["message"]
    # A host environment that is not the selected one is refused the same way.
    mismatch = _start(rt, scoped, absolute, environmentId="env-other")
    assert mismatch["ok"] is False and mismatch["code"] == "environment_missing"
    assert store.list_runs("t-1", "p-ui")["total"] == 0

    # 切片E：没有任何环境也没有基础地址 → 节点 CLI 没有可跑的起点，提交即拒（不再有
    # 「纯绝对地址免环境本机执行」的旁路——基座不执行用例）。
    plain = _start(rt, node_host, absolute)
    assert plain["ok"] is False and plain["code"] == "environment_required", plain
    assert store.list_runs("t-1", "p-ui")["total"] == 0

    # Selected and resolved: plan 的 stepsSpec 带地址 + 变量（同源透传），记录带环境与节点快照。
    started = _start(rt, scoped, absolute, environmentId="env-staging", headless=False, ignoreHttpsErrors=True)
    assert started["ok"] is True and started["mode"] == "node", started
    item = started["plan"][0]
    assert item["kind"] == "steps" and item["headed"] is True
    spec = item["stepsSpec"]
    assert spec["baseUrl"] == "http://127.0.0.1:8080"
    assert spec["variables"] == {"ADMIN_USER": "alice"}
    assert "headers" not in spec and "functions" not in spec and "database" not in spec
    run_id = started["item"]["id"]
    got = rt.handle_invoke("runs/get", {"_host": scoped, "runId": run_id})["item"]
    assert got["status"] == "queued" and got["headless"] is False
    assert got["environmentId"] == "env-staging" and got["environmentName"] == "Staging"
    assert got["nodeId"] == NODE["nodeId"] and got["nodeName"] == NODE["name"]
    _finalize(rt, scoped, run_id)

    # AI 生成提示词不再注入环境地址（模型经 get_environment 只读工具查询环境）：
    # 提示词只带工具查询规则，与是否选择环境无关。
    prompt = rt.handle_invoke(
        "ai/prepare-generate",
        {"_host": scoped, "projectVersionId": "v-1", "goal": "登录", "environmentId": "env-staging"},
    )
    assert prompt["ok"] is True and "http://127.0.0.1:8080" not in prompt["prompt"]
    assert "get_environment" in prompt["prompt"]
    empty = rt.handle_invoke("ai/prepare-generate", {"_host": node_host, "projectVersionId": "v-1", "goal": "登录"})
    assert empty["ok"] is True and empty["prompt"] == prompt["prompt"]


def test_relative_paths_never_run_without_a_project_environment(tmp_path: Path) -> None:
    _mods, store, rt = _runtime(tmp_path)
    node_host = {**HOST, "executionNode": NODE, "outboundTargets": ["127.0.0.1"]}
    relative = _case(rt, HOST, value="/login")

    refused = _start(rt, node_host, relative)
    assert refused["ok"] is False and refused["code"] == "environment_missing", refused
    assert "相对路径" in refused["message"] and "项目配置 › 环境" in refused["message"]
    english = _start(rt, node_host, relative, language="en")
    assert "Relative paths" in english["message"] and "Project Config › Environments" in english["message"]
    # Refused before a run record exists.
    assert store.list_runs("t-1", "p-ui")["total"] == 0

    scoped = {**node_host, "environment": _environment(baseUrl="http://127.0.0.1:8080")}
    started = _start(rt, scoped, relative, environmentId="env-staging")
    assert started["ok"] is True and started["mode"] == "node", started
    assert started["plan"][0]["stepsSpec"]["baseUrl"] == "http://127.0.0.1:8080"
    _finalize(rt, scoped, started["item"]["id"])

    # 切片E：{{variable}} 开头的值同样要有基础地址（节点 CLI 的 --url / baseUrl 是唯一起点），
    # 没有环境提交即拒——不再留给执行期逐步校验。
    templated = _case(rt, HOST, value="{{BASE}}/login", name="模板地址")
    no_env = _start(rt, node_host, templated)
    assert no_env["ok"] is False and no_env["code"] == "environment_required", no_env
    assert store.list_runs("t-1", "p-ui")["total"] == 1  # 只有 relative 那一轮记录


def test_environment_secrets_never_reach_responses_or_storage(tmp_path: Path) -> None:
    db_password = "db-pass-secret-42"
    raw_token = "raw-token-42"
    _mods, _store, rt = _runtime(tmp_path)
    scoped = {
        **HOST,
        "executionNode": NODE,
        "outboundTargets": ["127.0.0.1"],
        "environment": _environment(
            "env-staging",
            baseUrl="http://127.0.0.1:8080",
            headers=[{"key": "Authorization", "value": f"Bearer {raw_token}"}],
            functions=[{"name": "sign", "description": "", "code": "return 1"}],
            database={
                "type": "postgresql",
                "host": "db.internal",
                "port": 5432,
                "database": "app",
                "schema": "public",
                "secretId": "skv-1",
                "usernameKey": "username",
                "passwordKey": "password",
                "username": "db-user",
                "password": db_password,
            },
        ),
    }
    relative = _case(rt, HOST, value="/login")
    started = _start(rt, scoped, relative, environmentId="env-staging")
    assert started["ok"] is True, started
    run_id = started["item"]["id"]
    # 切片E：计划项的 stepsSpec 只带地址 + variables（收窄后的环境），绝不带 headers/functions/database。
    spec = started["plan"][0]["stepsSpec"]
    assert spec["variables"] == {"ADMIN_USER": "alice"}
    assert not ({"headers", "functions", "database"} & set(spec))

    responses = [
        rt.handle_invoke("runs/get", {"_host": scoped, "runId": run_id}),
        rt.handle_invoke("runs/list", {"_host": scoped}),
        rt.handle_invoke("status", {"_host": scoped}),
        rt.handle_invoke(
            "ai/prepare-generate",
            {"_host": scoped, "projectVersionId": "v-1", "goal": "登录", "environmentId": "env-staging"},
        ),
        rt.handle_invoke(
            "exports/script-preview", {"_host": scoped, "caseIds": [relative], "environmentId": "env-staging"}
        ),
        rt.handle_invoke("exports/run", {"_host": scoped, "runId": run_id}),
    ]
    assert all(res.get("ok") is True for res in responses), responses
    dumped = json.dumps(responses, ensure_ascii=False)
    for secret in (db_password, raw_token, "db-user"):
        assert secret not in dumped, secret
    # ... and nothing of it was persisted in the plugin's own store (main file or WAL).
    for path in sorted((tmp_path / "data").glob("ui_automation.sqlite3*")):
        blob = path.read_bytes()
        for secret in (db_password, raw_token):
            assert secret.encode() not in blob, path.name


def test_legacy_environments_are_read_only_by_name_and_address(tmp_path: Path) -> None:
    mods = _load_modules()
    store = mods["store"].UiAutomationStore(tmp_path / "data")
    rt = mods["worker"].UiAutomationRuntime(store)
    stamp = "2025-01-01T00:00:00Z"
    rows = [
        ("env-old-a", "t-1", "p-ui", "测试环境", "https://sut.example.test/", 1, stamp),
        ("env-old-b", "t-1", "p-ui", "预发布", "https://pre.example.test", 0, stamp),
        ("env-other", "t-1", "p-other", "别的项目", "https://x.example.test", 1, stamp),
    ]
    legacy_secret = "legacy-secret-99"
    with sqlite3.connect(store.db_path) as conn:
        conn.executemany(
            "INSERT INTO environments (id, tenant_id, project_id, name, base_url, variables_json, is_default, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    row[0],
                    row[1],
                    row[2],
                    row[3],
                    row[4],
                    json.dumps([{"key": "ADMIN_PASSWORD", "value": legacy_secret, "secret": True}]),
                    row[5],
                    row[6],
                    row[6],
                )
                for row in rows
            ],
        )
        before = conn.execute("SELECT * FROM environments ORDER BY id").fetchall()

    res = rt.handle_invoke("migration/legacy-environments", {"_host": HOST})
    assert res["ok"] is True and res["total"] == 2
    # The old default comes first; only identity, name and address are handed out.
    assert [item["name"] for item in res["items"]] == ["测试环境", "预发布"]
    assert set(res["items"][0]) == {"id", "name", "baseUrl", "isDefault"}
    assert res["items"][0] == {
        "id": "env-old-a",
        "name": "测试环境",
        "baseUrl": "https://sut.example.test/",
        "isDefault": True,
    }
    assert legacy_secret not in json.dumps(res, ensure_ascii=False)
    # Rows are left exactly as they were, and another project never sees them.
    with sqlite3.connect(store.db_path) as conn:
        assert conn.execute("SELECT * FROM environments ORDER BY id").fetchall() == before
    other = rt.handle_invoke("migration/legacy-environments", {"_host": {**HOST, "projectId": "p-other"}})
    assert [item["name"] for item in other["items"]] == ["别的项目"]
    assert store.list_runs("t-1", "p-ui")["total"] == 0


def test_runs_table_gains_node_snapshot_columns_in_place(tmp_path: Path) -> None:
    mods = _load_modules()
    old_db_dir = tmp_path / "old"
    old_db_dir.mkdir()
    db_path = old_db_dir / "ui_automation.sqlite3"
    with sqlite3.connect(db_path) as conn:
        # The runs table as it was before execution nodes existed (no node_id / node_name).
        conn.execute(
            "CREATE TABLE runs (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, project_id TEXT NOT NULL, "
            "project_version_id TEXT NOT NULL, code TEXT NOT NULL, name TEXT NOT NULL, status TEXT NOT NULL, "
            "environment_id TEXT NOT NULL DEFAULT '', environment_name TEXT NOT NULL DEFAULT '', "
            "browser TEXT NOT NULL DEFAULT 'chromium', headless INTEGER NOT NULL DEFAULT 1, "
            "case_ids_json TEXT NOT NULL DEFAULT '[]', suite_ids_json TEXT NOT NULL DEFAULT '[]', "
            "total INTEGER NOT NULL DEFAULT 0, passed INTEGER NOT NULL DEFAULT 0, failed INTEGER NOT NULL DEFAULT 0, "
            "error INTEGER NOT NULL DEFAULT 0, skipped INTEGER NOT NULL DEFAULT 0, results_json TEXT NOT NULL DEFAULT '[]', "
            "error_message TEXT NOT NULL DEFAULT '', created_by TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, "
            "started_at TEXT, finished_at TEXT)"
        )
        conn.execute(
            "INSERT INTO runs (id, tenant_id, project_id, project_version_id, code, name, status, environment_name, "
            "created_at, finished_at) VALUES ('run-old', 't-1', 'p-ui', 'v-1', 'UIR-0001', '旧执行', 'done', "
            "'旧环境', '2025-01-01T00:00:00Z', '2025-01-01T00:00:05Z')"
        )

    store = mods["store"].UiAutomationStore(old_db_dir)
    with sqlite3.connect(db_path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(runs)").fetchall()}
    assert {"node_id", "node_name"} <= columns
    # Old runs stay readable: no node was recorded back then, so the snapshot is simply empty.
    old_run = store.get_run("t-1", "p-ui", "run-old")
    assert old_run["nodeId"] == "" and old_run["nodeName"] == "" and old_run["environmentName"] == "旧环境"
    # Opening again (fresh worker start) is idempotent; a fresh database has the columns from the start.
    mods["store"].UiAutomationStore(old_db_dir)
    fresh = mods["store"].UiAutomationStore(tmp_path / "new")
    with sqlite3.connect(fresh.db_path) as conn:
        assert {"node_id", "node_name"} <= {row[1] for row in conn.execute("PRAGMA table_info(runs)").fetchall()}


# ---------- worker & host: execution nodes ----------


def test_run_needs_an_explicit_online_node_and_lists_only_node_profiles(tmp_path: Path) -> None:
    _mods, store, rt = _runtime(tmp_path)
    absolute = _case(rt, HOST, value="http://127.0.0.1:8080/login")

    def start(host: dict[str, Any], **extra: Any) -> dict[str, Any]:
        return rt.handle_invoke(
            "runs/start", {"_host": host, "projectVersionId": "v-1", "caseIds": [absolute], **extra}
        )

    node_host = {
        **HOST,
        "executionNode": NODE,
        "executionNodes": [NODE],
        "environment": _environment(baseUrl="http://127.0.0.1:8080"),
        "outboundTargets": ["127.0.0.1"],
    }
    # t-1014 切片B/E：两种引擎都必选在线节点；缺节点 / 宿主未解析 / 节点不一致 / 离线全部
    # 先于读库拒绝（引擎缺省 = playwright，同样按节点引擎校验）。
    refusals = [
        # Nothing selected.
        start(node_host, engine="whart-ui"),
        # A nodeId the host did not hand over (client-supplied node objects are never trusted).
        start(HOST, nodeId=NODE["nodeId"], engine="whart-ui"),
        # Another node than the one the host validated.
        start(node_host, nodeId="node-2", engine="whart-ui"),
    ]
    for refused in refusals:
        assert refused["ok"] is False and refused["code"] == "node_missing", refused
        assert "执行节点" in refused["message"]
    english = start(HOST, nodeId=NODE["nodeId"], language="en", engine="whart-ui")
    assert english["code"] == "node_missing" and "Execution Nodes" in english["message"]
    offline_host = {**HOST, "executionNode": {**NODE, "status": "offline"}}
    for lang, fragment in (("zh", "wharttest-node"), ("en", "wharttest-node")):
        offline = start(offline_host, nodeId=NODE["nodeId"], language=lang, engine="whart-ui")
        assert offline["ok"] is False and offline["code"] == "node_offline", offline
        assert fragment in offline["message"]
    # playwright 引擎（缺省）同样缺节点即拒：基座不再执行用例。
    pw_no_node = start(node_host)
    assert pw_no_node["ok"] is False and pw_no_node["code"] == "node_missing", pw_no_node
    # Every refusal happened before a run record existed.
    assert store.list_runs("t-1", "p-ui")["total"] == 0

    started = start(node_host, nodeId=NODE["nodeId"], environmentId="env-staging")
    assert started["ok"] is True and started["mode"] == "node", started
    got = rt.handle_invoke("runs/get", {"_host": node_host, "runId": started["item"]["id"]})["item"]
    assert got["nodeId"] == NODE["nodeId"] and got["nodeName"] == NODE["name"]
    _finalize(rt, node_host, started["item"]["id"])

    # The list is whatever the host injected, narrowed to the public profile — nothing else.
    listed = rt.handle_invoke(
        "execution-nodes/list",
        {
            "_host": {
                **HOST,
                "executionNodes": [
                    {**NODE, "credentialHash": "secret-hash", "ownerUserId": "u-1", "allowedRoots": ["/srv"], "workdir": "/srv"}
                ],
            }
        },
    )
    # The profile always has the same six keys (scope is empty when the host sent none).
    assert listed == {"ok": True, "items": [{**NODE, "scope": ""}], "total": 1}
    assert "secret-hash" not in json.dumps(listed)
    # Without a host injection there is no list (the worker never looks nodes up by itself).
    assert rt.handle_invoke("execution-nodes/list", {"_host": HOST}) == {"ok": True, "items": [], "total": 0}


class _FakeGateway:
    def __init__(self, nodes: list[dict[str, Any]]) -> None:
        self.nodes = nodes
        self.calls: list[tuple[Any, ...]] = []

    async def list_nodes_async(self, *, tenant_id: str | None = None, online_only: bool = False) -> list[dict[str, Any]]:
        self.calls.append(("list", tenant_id))
        return [dict(node) for node in self.nodes]

    async def find_node_async(self, node_id: str, *, tenant_id: str | None = None) -> dict[str, Any] | None:
        self.calls.append(("find", node_id, tenant_id))
        # Same contract as the real gateway + store: another tenant's node simply does not exist.
        return next((dict(node) for node in self.nodes if node["nodeId"] == node_id and node["tenantId"] == tenant_id), None)


class _FakeRuntime:
    def __init__(self, permissions: set[str], nodes: list[dict[str, Any]]) -> None:
        self.permissions = permissions
        self.node_gateway = _FakeGateway(nodes)

    def allowed(self, permission: str | None) -> bool:
        return permission in self.permissions


def _manifest(*, capability: bool = True, scope: str = "project") -> SimpleNamespace:
    return SimpleNamespace(
        capabilities=["node:read"] if capability else ["outbound:http"],
        client=SimpleNamespace(scope=scope),
    )


PUBLIC = {
    "tenantId": "t-1",
    "nodeId": "node-public",
    "name": "shared-host",
    "status": "online",
    "osName": "posix",
    "arch": "amd64",
    "scope": "public",
    "ownerUserId": "",
    "credentialHash": "hash-public",
    "allowedRoots": ["/srv"],
}
MINE = {**PUBLIC, "nodeId": "node-mine", "name": "my laptop", "scope": "private", "ownerUserId": "u-1"}
THEIRS = {**PUBLIC, "nodeId": "node-theirs", "name": "their laptop", "scope": "private", "ownerUserId": "u-2"}
OFFLINE_STORED = {
    "tenantId": "t-1",
    "nodeId": "node-offline",
    "name": "stored node",
    "osName": "nt",
    "arch": "amd64",
    "scope": "public",
    "ownerUserId": "",
    "credentialHash": "hash-offline",
}


async def test_execution_node_context_follows_visibility_and_node_exec() -> None:
    assert plugin_wants_execution_nodes(_manifest()) is True
    assert plugin_wants_execution_nodes(_manifest(capability=False)) is False
    assert plugin_wants_execution_nodes(_manifest(scope="platform")) is False
    assert plugin_wants_execution_nodes(None) is False

    nodes = [PUBLIC, MINE, THEIRS, OFFLINE_STORED]
    viewer = _FakeRuntime({"node.view"}, nodes)
    executor = _FakeRuntime({"node.exec"}, nodes)
    nobody = _FakeRuntime(set(), nodes)

    # Without the capability nothing is handed over, whatever the payload asks for.
    plain = _FakeRuntime({"node.exec"}, nodes)
    assert await resolve_execution_node_context(
        plain, manifest=_manifest(capability=False), payload={"listExecutionNodes": "1", "nodeId": "node-public"},
        tenant_id="t-1", user_id="u-1",
    ) == {}
    assert plain.node_gateway.calls == []
    # Nothing asked, nothing resolved.
    assert await resolve_execution_node_context(
        executor, manifest=_manifest(), payload={}, tenant_id="t-1", user_id="u-1"
    ) == {}
    assert executor.node_gateway.calls == []

    # Listing needs one of the node list read points (same as GET /api/v1/nodes).
    with pytest.raises(ServiceError) as denied:
        await resolve_execution_node_context(
            nobody, manifest=_manifest(), payload={"listExecutionNodes": True}, tenant_id="t-1", user_id="u-1"
        )
    assert denied.value.code == "permission_denied" and denied.value.http_status == 403
    assert "node.view" in denied.value.message and "node.exec" in denied.value.message
    assert nobody.node_gateway.calls == []

    listed = await resolve_execution_node_context(
        viewer, manifest=_manifest(), payload={"listExecutionNodes": "1"}, tenant_id="t-1", user_id="u-1"
    )
    # public ∪ own private; another user's private node is not even visible to an administrator.
    assert [node["nodeId"] for node in listed["executionNodes"]] == ["node-public", "node-mine", "node-offline"]
    assert all(set(node) == NODE_PROFILE_KEYS for node in listed["executionNodes"])
    assert viewer.node_gateway.calls == [("list", "t-1")]

    # Selecting a node needs node.exec...
    with pytest.raises(ServiceError) as no_exec:
        await resolve_execution_node_context(
            viewer, manifest=_manifest(), payload={"nodeId": "node-public"}, tenant_id="t-1", user_id="u-1"
        )
    assert no_exec.value.code == "permission_denied" and no_exec.value.http_status == 403
    # ...then visibility: unknown, somebody else's private and cross-tenant ids are all the same 404.
    for node_id in ("node-missing", "node-theirs"):
        with pytest.raises(ServiceError) as hidden:
            await resolve_execution_node_context(
                executor, manifest=_manifest(), payload={"nodeId": node_id}, tenant_id="t-1", user_id="u-1"
            )
        assert hidden.value.code == "node_not_found" and hidden.value.http_status == 404
        assert node_id in hidden.value.message
    with pytest.raises(ServiceError) as cross_tenant:
        await resolve_execution_node_context(
            executor, manifest=_manifest(), payload={"nodeId": "node-public"}, tenant_id="t-2", user_id="u-1"
        )
    assert cross_tenant.value.code == "node_not_found" and cross_tenant.value.http_status == 404
    assert executor.node_gateway.calls[-1] == ("find", "node-public", "t-2")

    # A visible node is handed over as its public profile only (credentials never leave the base).
    picked = await resolve_execution_node_context(
        executor, manifest=_manifest(), payload={"nodeId": "node-mine"}, tenant_id="t-1", user_id="u-1"
    )
    assert picked == {"executionNode": {"nodeId": "node-mine", "name": "my laptop", "status": "online", "osName": "posix", "arch": "amd64", "scope": "private"}}
    assert "hash-public" not in json.dumps(picked)
    # A stored row carries no status: it reads as offline.
    stored = await resolve_execution_node_context(
        executor, manifest=_manifest(), payload={"nodeId": "node-offline"}, tenant_id="t-1", user_id="u-1"
    )
    assert stored["executionNode"]["status"] == "offline" and "credentialHash" not in stored["executionNode"]


# ---------- end to end through the platform (real T1 worker, no network) ----------


class _DummyNodeWebSocket:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.closed = False

    async def send_text(self, data: str) -> None:
        self.sent.append(data)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        _ = (code, reason)
        self.closed = True


def _client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _login(client: AsyncClient, email: str, password: str) -> None:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


async def _register_node(client: AsyncClient, anon: AsyncClient, *, label: str, scope: str | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {"label": label}
    if scope is not None:
        body["scope"] = scope
    minted = await client.post("/api/v1/nodes/tokens", json=body)
    assert minted.status_code == 200, minted.text
    reg = await anon.post(
        "/api/v1/nodes/register",
        json={"registrationToken": minted.json()["registrationToken"], "name": label, "osName": "posix"},
    )
    assert reg.status_code == 200, reg.text
    return {"mint": minted.json(), "reg": reg.json()}


@pytest.mark.heavy
async def test_nodes_and_environment_flow_through_the_platform(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    rt = PlatformRuntime(
        plugins_dir=tmp_path / "plugins",
        bundled_plugins_dir=REPO_ROOT / "bundled-plugins",
    )
    app = create_app(rt, require_auth=True)
    await rt.start()
    try:
        async with (
            _client(app) as admin,
            _client(app) as other,
            _client(app) as anon,
        ):
            await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
            enabled = await admin.post(f"/api/v1/plugins/{PLUGIN_ID}/enable")
            assert enabled.status_code == 200, enabled.text

            project = (await admin.post("/api/v1/projects", json={"name": "UI 环境", "key": "ui-env-e2e"})).json()
            proj_id = project["id"]
            assert (await admin.post(f"/api/v1/projects/{proj_id}/select")).status_code == 200
            assert (
                await admin.put(
                    f"/api/v1/projects/{proj_id}/policy",
                    json={"plugins": {"mode": "all", "pluginRules": {PLUGIN_ID: {"enabled": True, "access": "full"}}}},
                )
            ).status_code == 200
            version = await admin.post(f"/api/v1/projects/{proj_id}/versions", json={"name": "v1.0.0"})
            assert version.status_code == 201, version.text
            ver_id = (version.json().get("item") or version.json())["id"]

            # One public node (online) and one private node that belongs to somebody else (offline).
            role = await admin.post(
                "/api/v1/roles",
                json={"name": "node-owner", "code": "node-owner", "permissions": ["project.view", "node.exec"], "assignable": True},
            )
            assert role.status_code == 200, role.text
            invited = await admin.post(
                "/api/v1/users/invite",
                json={"email": "node-owner@example.com", "displayName": "node-owner", "role": "node-owner", "initialPassword": USER_PWD},
            )
            assert invited.status_code == 200, invited.text
            member = await admin.post(
                f"/api/v1/projects/{proj_id}/members",
                json={
                    "userId": invited.json()["id"],
                    "name": "node-owner",
                    "email": "node-owner@example.com",
                    "role": "node-owner",
                },
            )
            assert member.status_code == 200, member.text
            await _login(other, "node-owner@example.com", USER_PWD)
            selected = await other.post(f"/api/v1/projects/{proj_id}/select")
            assert selected.status_code == 200, selected.text
            public = await _register_node(admin, anon, label="shared-host")
            private = await _register_node(other, anon, label="private-laptop", scope="private")
            public_id = public["reg"]["nodeId"]
            cred = await rt.node_gateway.verify_node_token_async(public["reg"]["nodeToken"])
            await rt.node_gateway.attach_node(
                credential=cred,
                websocket=_DummyNodeWebSocket(),
                hello={"name": "shared-host", "osName": "posix", "workdir": "/srv", "allowedRoots": ["/srv"]},
            )

            base = f"/api/v1/x/{PLUGIN_ID}"
            # 1. Unauthenticated → 401, before any node is resolved.
            assert (await anon.get(f"{base}/execution-nodes/list", params={"listExecutionNodes": "1"})).status_code == 401

            # 2. The worker echoes the list the host injected: public nodes only for this user
            #    (somebody else's private node is invisible even to an administrator), public profile only.
            listed = await admin.get(f"{base}/execution-nodes/list", params={"listExecutionNodes": "1"})
            assert listed.status_code == 200, listed.text
            assert listed.json()["ok"] is True
            assert [item["nodeId"] for item in listed.json()["items"]] == [public_id]
            assert set(listed.json()["items"][0]) == NODE_PROFILE_KEYS
            assert listed.json()["items"][0]["status"] == "online"
            for secret in (public["reg"]["nodeToken"], public["mint"].get("registrationToken", ""), "credentialHash"):
                assert secret not in listed.text

            # 3. Selecting somebody else's private node → 404 from the host; the worker is never reached.
            foreign = await admin.post(
                f"{base}/runs/start", json={"projectVersionId": ver_id, "nodeId": private["reg"]["nodeId"], "caseIds": ["c-none"]}
            )
            assert foreign.status_code == 404 and foreign.json()["code"] == "node_not_found"

            # 4. A visible node is handed over. The worker validates the node before anything else, so
            #    with a case that does not exist it answers "not_found" (node_missing if it never got the
            #    node) and creates nothing — no browser, no network.
            accepted = await admin.post(
                f"{base}/runs/start", json={"projectVersionId": ver_id, "nodeId": public_id, "caseIds": ["c-none"]}
            )
            assert accepted.status_code == 200, accepted.text
            assert accepted.json()["ok"] is False and accepted.json()["code"] == "not_found"
            runs = await admin.get(f"{base}/runs/list", params={"allVersions": "1"})
            assert runs.status_code == 200 and runs.json()["total"] == 0

            # 5. The user who owns the private node (node.exec) sees it in their own list.
            mine = await other.get(f"{base}/execution-nodes/list", params={"listExecutionNodes": "1"})
            assert mine.status_code == 200, mine.text
            assert [item["nodeId"] for item in mine.json()["items"]] == [public_id, private["reg"]["nodeId"]]

            # 6. Project policy gates the whole channel: plugin not allowed in the project → 403.
            assert (
                await admin.put(
                    f"/api/v1/projects/{proj_id}/policy",
                    json={"plugins": {"mode": "all", "pluginRules": {PLUGIN_ID: {"enabled": False}}}},
                )
            ).status_code == 200
            denied = await admin.get(f"{base}/execution-nodes/list", params={"listExecutionNodes": "1"})
            assert denied.status_code == 403 and denied.json()["code"] == "plugin_denied_by_project"
            assert (
                await admin.put(
                    f"/api/v1/projects/{proj_id}/policy",
                    json={"plugins": {"mode": "all", "pluginRules": {PLUGIN_ID: {"enabled": True, "access": "full"}}}},
                )
            ).status_code == 200

            # 7. Project environment: the host resolves it (database credentials decrypted) and the
            #    worker only ever answers with address + variables.
            secret = await admin.post(
                f"/api/v1/projects/{proj_id}/secrets",
                json={
                    "name": "db-credentials",
                    "kind": "kv",
                    "items": [{"key": "username", "value": "db-user"}, {"key": "password", "value": "db-pass-secret-42"}],
                },
            )
            assert secret.status_code == 201, secret.text
            env_base = f"/api/v1/projects/{proj_id}/environments"
            environment = await admin.post(
                env_base,
                json={
                    "name": "Staging",
                    "baseUrl": "https://sut.example.test",
                    "variables": [{"key": "ADMIN_USER", "value": "alice"}],
                    "headers": [{"key": "X-Trace", "value": "trace-secret-42"}],
                    "database": {
                        "type": "postgresql",
                        "host": "db.internal",
                        "port": 5432,
                        "database": "app",
                        "schema": "public",
                        "secretId": secret.json()["id"],
                        "usernameKey": "username",
                        "passwordKey": "password",
                    },
                },
            )
            assert environment.status_code == 201, environment.text
            env_id = environment.json()["id"]
            case = await admin.post(
                f"{base}/cases/create",
                json={"projectVersionId": ver_id, "name": "打开登录页", "steps": [{"action": "goto", "value": "/login"}]},
            )
            assert case.status_code == 200 and case.json()["ok"] is True, case.text
            case_id = case.json()["item"]["id"]

            prompt = await admin.post(
                f"{base}/ai/prepare-generate",
                json={"projectVersionId": ver_id, "goal": "登录", "environmentId": env_id},
            )
            assert prompt.status_code == 200 and prompt.json()["ok"] is True, prompt.text
            # 环境地址不进生成提示词（模型经 get_environment 只读工具查询）：只有工具查询规则。
            assert "https://sut.example.test" not in prompt.json()["prompt"]
            assert "get_environment" in prompt.json()["prompt"]
            for leak in ("db-pass-secret-42", "trace-secret-42", "db-user"):
                assert leak not in prompt.text, leak

            # prepare 不再消费环境入参：宿主没解析出的 id 也不报错（环境数据走工具查询）。
            lost = await admin.post(
                f"{base}/ai/prepare-generate",
                json={"projectVersionId": ver_id, "goal": "登录", "environmentId": "env-legacy"},
            )
            assert lost.status_code == 200 and lost.json()["ok"] is True
            assert lost.json()["prompt"] == prompt.json()["prompt"]

            # Relative navigation with no environment is refused before a browser is launched.
            none = await admin.post(
                f"{base}/runs/start", json={"projectVersionId": ver_id, "nodeId": public_id, "caseIds": [case_id]}
            )
            assert none.status_code == 200 and none.json()["ok"] is False
            assert none.json()["code"] == "environment_missing"
            again = await admin.get(f"{base}/runs/list", params={"allVersions": "1"})
            assert again.status_code == 200 and again.json()["total"] == 0
    finally:
        await rt.stop()
