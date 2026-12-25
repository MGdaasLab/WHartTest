from __future__ import annotations

import io
import json
from typing import Any

import pytest

from wharttest_plugin_sdk import ActionContext, NotificationQueue, PluginError, PluginWorker


def _run(worker: PluginWorker, requests: list[dict[str, Any]]) -> list[dict[str, Any]]:
    payload = "".join(json.dumps(req, ensure_ascii=False) + "\n" for req in requests).encode("utf-8")
    out = io.BytesIO()
    worker.serve(io.BytesIO(payload), out)
    return [json.loads(line) for line in out.getvalue().decode("utf-8").splitlines()]


def _hello(token: str = "tok-1") -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "hello",
        "params": {"protocolVersion": "wharttest.rpc/1", "capabilityToken": token},
    }


def test_handshake_health_renew_and_shutdown() -> None:
    worker = PluginWorker("com.example.test", "1.2.3", stderr=io.StringIO())
    responses = _run(
        worker,
        [
            _hello("tok-1"),
            {"jsonrpc": "2.0", "id": 2, "method": "health"},
            {"jsonrpc": "2.0", "id": 3, "method": "renew", "params": {"capabilityToken": "tok-2"}},
            {"jsonrpc": "2.0", "id": 4, "method": "shutdown"},
            {"jsonrpc": "2.0", "id": 5, "method": "health"},
        ],
    )
    assert len(responses) == 4, "shutdown must stop the loop; later requests are not served"
    hello = responses[0]["result"]
    assert hello["status"] == "accept"
    assert hello["pluginVersion"] == "1.2.3"
    assert hello["pid"] > 0
    assert set(hello["methods"]) == {
        "hello",
        "health",
        "invoke",
        "renew",
        "shutdown",
        "notifications/drain",
    }

    health = responses[1]["result"]
    assert health["ok"] is True
    assert health["transport"] == "jsonrpc/stdio"
    assert health["protocolVersion"] == "wharttest.rpc/1"
    assert health["hasToken"] is True
    assert health["pluginId"] == "com.example.test"
    assert health["pluginVersion"] == "1.2.3"

    assert responses[2]["result"] == {"ok": True, "renewed": True}
    assert worker.capability_token == "tok-2"
    assert responses[3]["result"] == {"ok": True}


def test_ping_alias_and_text_streams() -> None:
    worker = PluginWorker("com.example.test", stderr=io.StringIO())
    requests = [
        {"jsonrpc": "2.0", "id": "a", "method": "hello", "params": {}},
        {"jsonrpc": "2.0", "id": "b", "method": "ping"},
        {"jsonrpc": "2.0", "id": "c", "method": "shutdown"},
    ]
    text_in = io.StringIO("".join(json.dumps(req) + "\n" for req in requests))
    text_out = io.StringIO()
    worker.serve(text_in, text_out)
    lines = [json.loads(line) for line in text_out.getvalue().splitlines()]
    assert [line["id"] for line in lines] == ["a", "b", "c"]
    assert lines[1]["result"]["ok"] is True


def test_hello_denies_unsupported_protocol_version() -> None:
    worker = PluginWorker("com.example.test", "0.9.0", stderr=io.StringIO())
    responses = _run(
        worker,
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "hello",
                "params": {"protocolVersion": "wharttest.rpc/999"},
            },
            {"jsonrpc": "2.0", "id": 2, "method": "health"},
            {"jsonrpc": "2.0", "id": 3, "method": "shutdown"},
        ],
    )
    denied = responses[0]["result"]
    assert denied["status"] == "deny"
    assert denied["methods"] == []
    assert denied["pluginVersion"] == "0.9.0"
    assert denied["reason"] == "protocol_version_mismatch: wharttest.rpc/999"
    assert responses[1]["result"]["ok"] is True


def test_invoke_builds_context_and_strips_host_payload() -> None:
    stderr = io.StringIO()
    worker = PluginWorker("com.example.test", stderr=stderr)
    seen: list[ActionContext] = []

    @worker.action("echo")
    def echo(ctx: ActionContext) -> dict[str, Any]:
        seen.append(ctx)
        ctx.log("handler diagnostic")
        return {
            "ok": True,
            "action": ctx.action,
            "payload": ctx.payload,
            "tenant": ctx.tenant,
            "tenantId": ctx.tenant_id,
            "projectId": ctx.project_id,
            "userId": ctx.user_id,
            "displayName": ctx.display_name,
            "requestId": ctx.request_id,
            "deadlineMs": ctx.deadline_ms,
            "token": ctx.capability_token,
            "hasRawHost": bool(ctx.host.raw),
        }

    responses = _run(
        worker,
        [
            _hello("tok-1"),
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "invoke",
                "params": {
                    "action": " /Echo/ ",
                    "payload": {
                        "_host": {
                            "tenantId": "t-host",
                            "projectId": "p-1",
                            "userId": "u-1",
                            "userDisplayName": "Tester",
                            "outboundTargets": ["api.example.com"],
                        },
                        "value": 7,
                    },
                    "tenant": "t-param",
                    "requestId": "req-1",
                    "deadline": 1500,
                    "capabilityToken": "tok-invoke",
                },
            },
            {"jsonrpc": "2.0", "id": 3, "method": "shutdown"},
        ],
    )
    result = responses[1]["result"]
    assert result["ok"] is True
    assert result["action"] == "echo"
    assert result["payload"] == {"value": 7}
    assert result["tenant"] == "t-param"
    assert result["tenantId"] == "t-host"
    assert result["projectId"] == "p-1"
    assert result["userId"] == "u-1"
    assert result["displayName"] == "Tester"
    assert result["requestId"] == "req-1"
    assert result["deadlineMs"] == 1500
    assert result["token"] == "tok-invoke"
    assert result["hasRawHost"] is True

    assert len(seen) == 1
    assert seen[0].host.outbound_targets == ("api.example.com",)
    assert seen[0].outbound.allowlist.hostnames == frozenset({"api.example.com"})
    assert stderr.getvalue() == "[com.example.test] handler diagnostic\n"
    assert worker.capability_token == "tok-invoke"


def test_invoke_without_host_falls_back_to_tenant_and_project_id() -> None:
    worker = PluginWorker("com.example.test", stderr=io.StringIO())
    worker.register_action("who", lambda ctx: {"ok": True, "tenantId": ctx.tenant_id, "projectId": ctx.project_id})
    responses = _run(
        worker,
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "invoke",
                "params": {"action": "who", "payload": {"projectId": "p-9"}, "tenant": "t-7"},
            },
            {"jsonrpc": "2.0", "id": 2, "method": "shutdown"},
        ],
    )
    assert responses[0]["result"] == {"ok": True, "tenantId": "t-7", "projectId": "p-9"}


def test_plugin_error_becomes_business_failure_envelope() -> None:
    worker = PluginWorker("com.example.test", stderr=io.StringIO())

    @worker.action("fail")
    def fail(_ctx: ActionContext) -> dict[str, Any]:
        raise PluginError(
            "invalid_input",
            "标题不能为空。",
            details={"field": "title", "ok": True, "code": "spoofed", "message": "spoofed"},
        )

    responses = _run(
        worker,
        [
            {"jsonrpc": "2.0", "id": 1, "method": "invoke", "params": {"action": "fail"}},
            {"jsonrpc": "2.0", "id": 2, "method": "shutdown"},
        ],
    )
    assert responses[0]["jsonrpc"] == "2.0"
    assert responses[0]["id"] == 1
    assert responses[0]["result"] == {
        "ok": False,
        "code": "invalid_input",
        "message": "标题不能为空。",
        "field": "title",
    }


def test_unknown_action_and_unexpected_exception_errors() -> None:
    stderr = io.StringIO()
    worker = PluginWorker("com.example.test", stderr=stderr)

    @worker.action("boom")
    def boom(_ctx: ActionContext) -> dict[str, Any]:
        raise RuntimeError("secret detail that must not leak")

    @worker.action("not-a-mapping")
    def not_a_mapping(_ctx: ActionContext) -> Any:
        return ["not", "a", "mapping"]

    responses = _run(
        worker,
        [
            {"jsonrpc": "2.0", "id": 1, "method": "invoke", "params": {"action": "missing"}},
            {"jsonrpc": "2.0", "id": 2, "method": "invoke", "params": {"action": "boom"}},
            {"jsonrpc": "2.0", "id": 3, "method": "invoke", "params": {"action": "not-a-mapping"}},
            {"jsonrpc": "2.0", "id": 4, "method": "shutdown"},
        ],
    )
    assert responses[0]["error"] == {"code": -32601, "message": "Unknown action: missing"}
    assert responses[1]["error"] == {"code": -32603, "message": "Worker internal error"}
    assert responses[2]["error"] == {"code": -32603, "message": "Worker internal error"}
    assert "secret detail" not in json.dumps(responses)
    logs = stderr.getvalue()
    assert "[com.example.test] unhandled invoke error (RuntimeError): secret detail" in logs
    assert "TypeError" in logs and "must return a mapping" in logs


def test_parse_error_invalid_request_and_unknown_method() -> None:
    worker = PluginWorker("com.example.test", stderr=io.StringIO())
    assert worker.handle_request([]) == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32600, "message": "Invalid Request"},
    }
    unknown = worker.handle_request({"jsonrpc": "2.0", "id": 9, "method": "nope"})
    assert unknown == {
        "jsonrpc": "2.0",
        "id": 9,
        "error": {"code": -32601, "message": "Method not found: nope"},
    }

    raw = (
        b"{not-json}\n"
        + (json.dumps(_hello()) + "\n").encode("utf-8")
        + (json.dumps({"jsonrpc": "2.0", "id": 2, "method": "shutdown"}) + "\n").encode("utf-8")
    )
    out = io.BytesIO()
    worker.serve(io.BytesIO(raw), out)
    responses = [json.loads(line) for line in out.getvalue().decode("utf-8").splitlines()]
    assert responses[0] == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32700, "message": "Parse error"},
    }
    assert responses[1]["result"]["status"] == "accept"
    assert responses[2]["result"] == {"ok": True}


def test_async_handler_is_awaited() -> None:
    worker = PluginWorker("com.example.test", stderr=io.StringIO())

    @worker.action("async/echo")
    async def async_echo(ctx: ActionContext) -> dict[str, Any]:
        return {"ok": True, "value": ctx.payload.get("value")}

    responses = _run(
        worker,
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "invoke",
                "params": {"action": "async/echo", "payload": {"value": 42}},
            },
            {"jsonrpc": "2.0", "id": 2, "method": "shutdown"},
        ],
    )
    assert responses[0]["result"] == {"ok": True, "value": 42}


def test_action_registration_guards() -> None:
    worker = PluginWorker("com.example.test", stderr=io.StringIO())
    worker.register_action("x/y", lambda _ctx: {"ok": True})
    with pytest.raises(ValueError):
        worker.register_action(" /X/Y ", lambda _ctx: {"ok": True})
    with pytest.raises(ValueError):
        worker.action("   ")
    with pytest.raises(TypeError):
        worker.register_action("another", "not-callable")  # type: ignore[arg-type]
    assert worker.actions == ("x/y",)


def test_notifications_are_queued_and_drained() -> None:
    worker = PluginWorker("com.example.test", stderr=io.StringIO())
    seen: list[ActionContext] = []

    @worker.action("notify")
    def notify(ctx: ActionContext) -> dict[str, Any]:
        seen.append(ctx)
        event = ctx.notify(
            "run.finished",
            "run:r-1",
            target_id="r-1",
            target_name="Regression",
            link_query="?run=RUN-1",
            facts={"status": "failed", "passed": 3, "ok": True, "Bad-Key": "dropped"},
        )
        return {"ok": True, "event": event.event}

    responses = _run(
        worker,
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "invoke",
                "params": {
                    "action": "notify",
                    "payload": {"_host": {"tenantId": "t-1", "projectId": "p-1", "userId": "u-1"}},
                },
            },
            {"jsonrpc": "2.0", "id": 2, "method": "notifications/drain"},
            {"jsonrpc": "2.0", "id": 3, "method": "shutdown"},
        ],
    )
    assert responses[0]["result"] == {"ok": True, "event": "run.finished"}
    assert responses[1]["result"] == {
        "events": [
            {
                "event": "run.finished",
                "instanceKey": "run:r-1",
                "projectId": "p-1",
                "actorId": "u-1",
                "targetId": "r-1",
                "targetName": "Regression",
                "linkQuery": "?run=RUN-1",
                "facts": {"status": "failed", "passed": "3", "ok": "true"},
            }
        ],
        "dropped": 0,
    }
    assert seen[0].notifications is worker.notifications


def test_worker_keeps_injected_empty_notification_queue() -> None:
    # A queue is falsy while empty (it defines __len__); the constructor must still keep it so a
    # shared queue injected by the plugin keeps receiving events the worker's drain answers.
    queue = NotificationQueue()
    worker = PluginWorker("com.example.test", notifications=queue, stderr=io.StringIO())
    assert worker.notifications is queue

    @worker.action("notify")
    def notify(ctx: ActionContext) -> dict[str, Any]:
        ctx.notify("run.finished", "run:r-1")
        return {"ok": True}

    responses = _run(
        worker,
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "invoke",
                "params": {
                    "action": "notify",
                    "payload": {
                        "_host": {"tenantId": "t-1", "projectId": "p-1", "userId": "u-1"}
                    },
                },
            },
            {"jsonrpc": "2.0", "id": 2, "method": "notifications/drain"},
            {"jsonrpc": "2.0", "id": 3, "method": "shutdown"},
        ],
    )
    events = responses[1]["result"]["events"]
    assert [event["instanceKey"] for event in events] == ["run:r-1"]
    assert len(queue) == 0


def test_notifications_can_be_disabled() -> None:
    worker = PluginWorker("com.example.test", enable_notifications=False, stderr=io.StringIO())
    responses = _run(
        worker,
        [
            _hello(),
            {"jsonrpc": "2.0", "id": 2, "method": "notifications/drain"},
            {"jsonrpc": "2.0", "id": 3, "method": "shutdown"},
        ],
    )
    assert "notifications/drain" not in responses[0]["result"]["methods"]
    assert responses[1]["error"] == {
        "code": -32601,
        "message": "Method not found: notifications/drain",
    }


def test_frame_budget_replaces_oversized_result() -> None:
    stderr = io.StringIO()
    worker = PluginWorker("com.example.test", frame_budget_bytes=160, stderr=stderr)

    @worker.action("big")
    def big(_ctx: ActionContext) -> dict[str, Any]:
        return {"ok": True, "data": "x" * 2000}

    responses = _run(
        worker,
        [
            {"jsonrpc": "2.0", "id": 1, "method": "invoke", "params": {"action": "big"}},
            {"jsonrpc": "2.0", "id": 2, "method": "shutdown"},
        ],
    )
    result = responses[0]["result"]
    assert result["ok"] is False
    assert result["code"] == "response_too_large"
    assert "too large" in stderr.getvalue()
    assert "x" * 100 not in json.dumps(responses)

    unlimited = PluginWorker("com.example.test", frame_budget_bytes=None, stderr=io.StringIO())
    unlimited.register_action("big", lambda _ctx: {"ok": True, "data": "x" * 2000})
    responses = _run(
        unlimited,
        [
            {"jsonrpc": "2.0", "id": 1, "method": "invoke", "params": {"action": "big"}},
            {"jsonrpc": "2.0", "id": 2, "method": "shutdown"},
        ],
    )
    assert len(responses[0]["result"]["data"]) == 2000


def test_worker_requires_non_empty_plugin_id() -> None:
    with pytest.raises(ValueError):
        PluginWorker("   ")
