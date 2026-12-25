"""End-to-end & security unit tests for execution-node HTTP sending (Route A).

Covers:
1. `node_gateway._emit_rpc_audit` redaction for `http.request` (headers/body/query/userinfo stripped).
2. `handle_host_node_http_rpc` fail-closed boundaries:
   - missing `node:exec` / `outbound:http` capability -> 403 `capability_denied`
   - missing `node.exec` RBAC permission -> 403 `permission_denied`
   - invisible private node owned by another user -> 404 `node_not_found`
   - plugin-supplied `allowedTargets` ignored; authoritative project allowlist injected
3. `HostNodeHttpClient` + `bundled-plugins/api-testing` worker:
   - `debug/send` without `nodeId` keeps server-side sender unchanged
   - `debug/send` with `nodeId` sends via `host.node.httpRequest` reverse RPC
   - `runs/start` & `ai/run-cases` with `nodeId` return `executionMode="node"` and complete
     end-to-end through `maybe_start_api_node_run` -> `runs/node-step`
   - offline node rejected fail-closed (`node_offline`)
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from wharttest_contracts import ServiceError
from wharttest_plugin_sdk import HostContext, HostNodeHttpClient, OutboundError, PreparedRequest
from wharttest_server.host_node_http_rpc import handle_host_node_http_rpc
from wharttest_server.runtime.api_node_run import _ACTIVE_API_NODE_RUNS, maybe_start_api_node_run
from wharttest_services.identity.common import RequestIdentityContext
from wharttest_services.node_gateway import NodeGatewayService

REPO_ROOT = Path(__file__).resolve().parents[1]
API_TESTING_BACKEND = REPO_ROOT / "bundled-plugins" / "api-testing" / "backend"


def _load_api_testing_worker_module() -> Any:
    backend_str = str(API_TESTING_BACKEND)
    if backend_str not in sys.path:
        sys.path.insert(0, backend_str)
    spec = importlib.util.spec_from_file_location(
        "wharttest_test_api_testing_worker", API_TESTING_BACKEND / "worker.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.asyncio
async def test_node_gateway_audit_redacts_http_request_secrets() -> None:
    recorded: list[dict[str, Any]] = []

    def auditor(**kwargs: Any) -> None:
        recorded.append(kwargs)

    gw = NodeGatewayService()
    gw._rpc_auditor = auditor
    await gw._emit_rpc_audit(
        node_id="node-1",
        tenant_id="t-1",
        method="http.request",
        params={
            "method": "post",
            "url": "http://user:secretpass@127.0.0.1:8080/api/login?token=leakme#frag",
            "headers": {"Authorization": "Bearer super-secret"},
            "body": '{"password":"top-secret"}',
            "allowedTargets": ["127.0.0.1"],
        },
        ok=True,
        status_code=200,
        error_code="",
        duration_ms=12,
    )
    assert len(recorded) == 1
    detail = recorded[0]["detail"]
    assert detail["httpMethod"] == "POST"
    assert detail["targetUrl"] == "http://127.0.0.1:8080/api/login"
    serialized = str(detail)
    assert "super-secret" not in serialized
    assert "top-secret" not in serialized
    assert "secretpass" not in serialized
    assert "leakme" not in serialized


def _make_fake_runtime(
    *,
    capabilities: list[str] | None = None,
    has_node_exec: bool = True,
    node_row: dict[str, Any] | None = None,
    allowed_targets: list[str] | None = None,
    call_node_log: list[tuple[str, str, dict[str, Any]]] | None = None,
) -> Any:
    caps = capabilities if capabilities is not None else ["outbound:http", "node:exec", "node:read"]
    manifest = SimpleNamespace(
        capabilities=caps,
        client=SimpleNamespace(scope="project"),
    )
    entry = SimpleNamespace(id="com.wharttest.api-testing", state="active", manifest=manifest)
    log = call_node_log if call_node_log is not None else []

    class _FakeIdentity:
        def get_project(self, project_id: str, **_kwargs: Any) -> Any:
            return SimpleNamespace(id=project_id, status="active")

        def project_visible_to_user(self, _project_id: str, _user_id: str) -> bool:
            return True

        def resolve_user_context(self, user_id: str, tenant_id: str | None = None) -> RequestIdentityContext:
            return RequestIdentityContext(
                user_id=user_id,
                tenant_id=tenant_id or "t-1",
                role="member",
                display_name=user_id,
                email=f"{user_id}@test.local",
            )

        def get_project_policy(self, _project_id: str) -> Any:
            return SimpleNamespace(
                outbound=SimpleNamespace(allowed_targets=list(allowed_targets or ()))
            )

    class _FakeNodeGateway:
        async def find_node_async(self, node_id: str, tenant_id: str | None = None) -> dict[str, Any] | None:
            del tenant_id
            if node_row is not None and node_row.get("nodeId") == node_id:
                return dict(node_row)
            return None

        async def call_node(
            self,
            node_id: str,
            method: str,
            params: dict[str, Any] | None = None,
            *,
            tenant_id: str | None = None,
            timeout: float = 120.0,
        ) -> dict[str, Any]:
            del tenant_id, timeout
            log.append((node_id, method, dict(params or {})))
            return {
                "statusCode": 200,
                "statusText": "OK",
                "durationMs": 5,
                "size": 11,
                "headers": {"Content-Type": "application/json"},
                "body": '{"ok":true}',
                "truncated": False,
                "contentType": "application/json",
                "error": None,
            }

    return SimpleNamespace(
        host=SimpleNamespace(entries=[entry], contributions=[]),
        core=SimpleNamespace(identity=_FakeIdentity()),
        node_gateway=_FakeNodeGateway(),
        allowed=lambda point: has_node_exec if point == "node.exec" else True,
    )


@pytest.mark.asyncio
async def test_host_node_http_rpc_enforces_security_boundaries() -> None:
    scope = {"tenantId": "t-1", "projectId": "p-1", "userId": "u-alice"}

    # 1. Missing node:exec capability -> 403
    rt_no_cap = _make_fake_runtime(capabilities=["outbound:http"])
    with pytest.raises(ServiceError) as exc_info:
        await handle_host_node_http_rpc(
            rt_no_cap,
            "com.wharttest.api-testing",
            "host.node.httpRequest",
            {"nodeId": "n-1", "url": "http://127.0.0.1:8000/ping"},
            scope,
        )
    assert exc_info.value.code == "capability_denied"

    # 2. Missing node.exec permission -> 403
    rt_no_perm = _make_fake_runtime(
        has_node_exec=False,
        node_row={"nodeId": "n-1", "scope": "public", "status": "online"},
    )
    with pytest.raises(ServiceError) as exc_info:
        await handle_host_node_http_rpc(
            rt_no_perm,
            "com.wharttest.api-testing",
            "host.node.httpRequest",
            {"nodeId": "n-1", "url": "http://127.0.0.1:8000/ping"},
            scope,
        )
    assert exc_info.value.code == "permission_denied"

    # 3. Invisible private node owned by u-bob -> 404 node_not_found
    rt_private = _make_fake_runtime(
        node_row={"nodeId": "n-bob", "scope": "private", "ownerUserId": "u-bob", "status": "online"},
    )
    with pytest.raises(ServiceError) as exc_info:
        await handle_host_node_http_rpc(
            rt_private,
            "com.wharttest.api-testing",
            "host.node.httpRequest",
            {"nodeId": "n-bob", "url": "http://127.0.0.1:8000/ping"},
            scope,
        )
    assert exc_info.value.code == "node_not_found"
    assert exc_info.value.http_status == 404

    # 4. Authorized call ignores payload-supplied allowedTargets and uses authoritative project allowlist
    calls: list[tuple[str, str, dict[str, Any]]] = []
    rt_ok = _make_fake_runtime(
        node_row={"nodeId": "n-alice", "scope": "private", "ownerUserId": "u-alice", "status": "online"},
        allowed_targets=["127.0.0.1"],
        call_node_log=calls,
    )
    res = await handle_host_node_http_rpc(
        rt_ok,
        "com.wharttest.api-testing",
        "host.node.httpRequest",
        {
            "nodeId": "n-alice",
            "method": "POST",
            "url": "http://127.0.0.1:8000/items",
            "headers": {"Authorization": "Bearer abc"},
            "body": '{"x":1}',
            "allowedTargets": ["evil.example.com"],  # MUST be ignored!
        },
        scope,
    )
    assert res["statusCode"] == 200
    assert len(calls) == 1
    assert calls[0][0] == "n-alice"
    assert calls[0][1] == "http.request"
    assert calls[0][2]["allowedTargets"] == ["127.0.0.1"]


@pytest.mark.asyncio
async def test_api_testing_worker_debug_and_batch_run_via_node(tmp_path: Path) -> None:
    worker_mod = _load_api_testing_worker_module()
    store = worker_mod.ApiTestingStore(str(tmp_path / "api_testing.db"))
    server_calls: list[str] = []
    node_calls: list[dict[str, Any]] = []

    def fake_server_sender(req: PreparedRequest, **_kwargs: Any) -> dict[str, Any]:
        server_calls.append(req.url)
        return {
            "statusCode": 200,
            "statusText": "OK",
            "durationMs": 3,
            "size": 15,
            "headers": {"Content-Type": "application/json"},
            "body": '{"via":"server"}',
            "truncated": False,
            "contentType": "application/json",
            "error": None,
        }

    def fake_host_rpc(method: str, params: dict[str, Any]) -> dict[str, Any]:
        assert method == "host.node.httpRequest"
        node_calls.append(dict(params))
        return {
            "statusCode": 200,
            "statusText": "OK",
            "durationMs": 4,
            "size": 13,
            "headers": {"Content-Type": "application/json"},
            "body": '{"via":"node"}',
            "truncated": False,
            "contentType": "application/json",
            "error": None,
        }

    runtime = worker_mod.ApiTestingRuntime(store=store, sender=fake_server_sender)
    node_http = HostNodeHttpClient(fake_host_rpc)

    base_host = {
        "tenantId": "t-1",
        "projectId": "p-1",
        "userId": "u-alice",
        "userDisplayName": "Alice",
        "outboundTargets": ["127.0.0.1"],
        "environment": {
            "id": "env-local",
            "name": "Local",
            "baseUrl": "http://127.0.0.1:8000",
            "variables": [],
            "headers": [],
        },
        "executionNode": {
            "nodeId": "node-local-1",
            "name": "Alice MacBook",
            "status": "online",
            "osName": "linux",
            "arch": "amd64",
            "scope": "private",
        },
        "executionNodes": [
            {"nodeId": "node-local-1", "name": "Alice MacBook", "status": "online", "scope": "private"}
        ],
    }

    # 1. nodes/list returns injected executionNodes
    nodes_res = runtime.handle_invoke(
        "nodes/list", {"_host": base_host}, host_node_http=node_http
    )
    assert len(nodes_res["items"]) == 1
    assert nodes_res["items"][0]["nodeId"] == "node-local-1"

    # 2. debug/send WITHOUT nodeId uses server sender
    res_srv = runtime.handle_invoke(
        "debug/send",
        {
            "_host": base_host,
            "environmentId": "env-local",
            "request": {"method": "GET", "path": "/health"},
        },
        host_node_http=node_http,
    )
    assert res_srv.get("body") == '{"via":"server"}', res_srv
    assert len(server_calls) == 1
    assert len(node_calls) == 0

    # 3. debug/send WITH nodeId uses host.node.httpRequest (including list-of-tuple PreparedRequest.headers)
    res_node = runtime.handle_invoke(
        "debug/send",
        {
            "_host": base_host,
            "environmentId": "env-local",
            "nodeId": "node-local-1",
            "request": {
                "method": "GET",
                "path": "/health",
                "headers": [{"key": "Authorization", "value": "Bearer test-tok", "enabled": True}],
            },
        },
        host_node_http=node_http,
    )
    assert res_node.get("body") == '{"via":"node"}', res_node
    assert len(node_calls) == 1
    assert node_calls[0]["nodeId"] == "node-local-1"
    assert node_calls[0]["url"] == "http://127.0.0.1:8000/health"
    assert node_calls[0]["headers"].get("Authorization") == "Bearer test-tok"

    # 4. Offline node rejected fail-closed
    offline_host = {
        **base_host,
        "executionNode": {**base_host["executionNode"], "status": "offline"},
    }
    res_offline = runtime.handle_invoke(
        "debug/send",
        {
            "_host": offline_host,
            "environmentId": "env-local",
            "nodeId": "node-local-1",
            "request": {"method": "GET", "path": "/health"},
        },
        host_node_http=node_http,
    )
    assert res_offline["ok"] is False
    assert res_offline["code"] == "node_offline"

    # 5. Batch run (`runs/start` with nodeId) driven to completion by `maybe_start_api_node_run`
    api_res = runtime.handle_invoke(
        "apis/create",
        {
            "_host": base_host,
            "projectVersionId": "v-1",
            "name": "Local Ping",
            "method": "GET",
            "path": "/ping",
        },
    )
    api_id = api_res["item"]["id"]
    item_res = runtime.handle_invoke(
        "tests/create",
        {
            "_host": base_host,
            "projectVersionId": "v-1",
            "apiId": api_id,
            "name": "Ping returns 200",
            "request": {"method": "GET", "path": "/ping"},
            "assertions": [{"source": "status", "operator": "eq", "value": "200"}],
        },
    )
    assert "item" in item_res, item_res
    item_id = item_res["item"]["id"]

    start_res = runtime.handle_invoke(
        "runs/start",
        {
            "_host": base_host,
            "projectVersionId": "v-1",
            "name": "Node Batch Run",
            "itemIds": [item_id],
            "environmentId": "env-local",
            "nodeId": "node-local-1",
        },
        host_node_http=node_http,
    )
    assert start_res["executionMode"] == "node"
    assert start_res["nodeId"] == "node-local-1"
    run_id = start_res["runId"]

    class _FakeT1Client:
        async def invoke(
            self,
            action: str,
            payload: dict[str, Any] | None = None,
            *,
            tenant: str = "t-1",
            timeout: float = 30.0,
        ) -> dict[str, Any]:
            del timeout
            return runtime.handle_invoke(
                action,
                dict(payload or {}),
                tenant=tenant,
                host_node_http=node_http,
            )

    manifest = SimpleNamespace(
        capabilities=["outbound:http", "node:read", "node:exec"],
        client=SimpleNamespace(scope="project"),
    )
    fake_rt = SimpleNamespace(
        host=SimpleNamespace(
            contributions=[
                SimpleNamespace(
                    plugin_id="com.wharttest.api-testing",
                    point="t1.client",
                    value=_FakeT1Client(),
                )
            ]
        )
    )
    _ACTIVE_API_NODE_RUNS.clear()
    started = maybe_start_api_node_run(
        fake_rt,
        plugin_id="com.wharttest.api-testing",
        manifest=manifest,
        result=start_res,
        tenant_id="t-1",
        project_id="p-1",
        user_id="u-alice",
        user_display_name="Alice",
    )
    assert started is True

    # Wait for detached orchestration task to finish
    for _ in range(50):
        run_state = store.get_run("t-1", "p-1", run_id)
        if run_state["status"] in ("done", "failed", "cancelled"):
            break
        await asyncio.sleep(0.02)

    final_run = store.get_run("t-1", "p-1", run_id)
    assert final_run["status"] == "done"
    assert final_run["passed"] == 1
    assert final_run["failed"] == 0
    assert len(node_calls) == 2
    assert node_calls[1]["url"] == "http://127.0.0.1:8000/ping"
    assert len(server_calls) == 1  # batch run did NOT touch server sender!

    # 6. ai/run-cases WITH nodeId returns executionMode="node" & runId & nodeId
    ai_start = runtime.handle_invoke(
        "ai/run-cases",
        {
            "_host": base_host,
            "projectVersionId": "v-1",
            "itemIds": [item_id],
            "environmentId": "env-local",
            "nodeId": "node-local-1",
        },
        host_node_http=node_http,
    )
    assert ai_start.get("executionMode") == "node", ai_start
    assert ai_start.get("nodeId") == "node-local-1"
    assert ai_start.get("runId")
    ai_run_id = ai_start["runId"]
    started_ai = maybe_start_api_node_run(
        fake_rt,
        plugin_id="com.wharttest.api-testing",
        manifest=manifest,
        result=ai_start,
        tenant_id="t-1",
        project_id="p-1",
        user_id="u-alice",
        user_display_name="Alice",
    )
    assert started_ai is True
    for _ in range(50):
        st = store.get_run("t-1", "p-1", ai_run_id)
        if st["status"] in ("done", "failed", "cancelled"):
            break
        await asyncio.sleep(0.02)
    final_ai = store.get_run("t-1", "p-1", ai_run_id)
    assert final_ai["status"] == "done"
    assert final_ai["passed"] == 1
    assert len(node_calls) == 3
    assert len(server_calls) == 1


@pytest.mark.asyncio
async def test_nodes_list_builtin_tool_filters_and_redacts() -> None:
    from wharttest_ai import build_node_discovery_tools

    async def fake_provider() -> list[dict[str, Any]]:
        return [
            {
                "nodeId": "node-off",
                "name": "Offline Win",
                "status": "offline",
                "osName": "windows",
                "arch": "amd64",
                "scope": "public",
                "capabilities": ["shell", "fs", "http"],
                "tokenHash": "should-never-leak",
                "secret": "secret-token",
            },
            {
                "nodeId": "node-on",
                "name": "Alice Local",
                "status": "online",
                "osName": "linux",
                "arch": "amd64",
                "scope": "private",
                "capabilities": ["shell", "fs", "http"],
            },
        ]

    tools = build_node_discovery_tools(list_nodes=fake_provider)
    assert len(tools) == 1
    tool = tools[0]
    assert tool.name == "wharttest__nodes_list"
    assert tool.mode == "读"
    assert tool.approval == "never"

    # All visible nodes: online sorted first, credentials stripped
    res_all = await tool.handler(tool.input_model())
    assert res_all["ok"] is True
    assert res_all["total"] == 2
    assert res_all["onlineCount"] == 1
    assert res_all["onlineNodeIds"] == ["node-on"]
    assert res_all["items"][0]["nodeId"] == "node-on"
    assert "tokenHash" not in str(res_all)
    assert "secret-token" not in str(res_all)

    # Filter status="online" + keyword
    res_online = await tool.handler(tool.input_model(status="online", keyword="alice"))
    assert res_online["total"] == 1
    assert res_online["items"][0]["nodeId"] == "node-on"
    assert "http" in res_online["items"][0]["capabilities"]

    # Permission error converted cleanly
    async def denied_provider() -> list[dict[str, Any]]:
        raise ServiceError("permission_denied", "缺少查看执行节点的权限", http_status=403)

    denied_tool = build_node_discovery_tools(list_nodes=denied_provider)[0]
    res_denied = await denied_tool.handler(denied_tool.input_model())
    assert res_denied["ok"] is False
    assert res_denied["code"] == "permission_denied"

