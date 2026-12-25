"""End-to-end protocol check: a plugin worker built on the Python backend SDK under T1Supervisor."""

from __future__ import annotations

from pathlib import Path

import pytest
from wharttest_kernel import T1Supervisor

pytestmark = pytest.mark.heavy

REPO_ROOT = Path(__file__).resolve().parents[1]
SDK_SRC = REPO_ROOT / "plugin-devkit" / "backend-sdk" / "src"
PLUGIN_ID = "com.example.sdk-smoke"

WORKER_BODY = f'''from __future__ import annotations

import sys

sys.path.insert(0, {str(SDK_SRC)!r})

from wharttest_plugin_sdk import ActionContext, PluginWorker

worker = PluginWorker({PLUGIN_ID!r}, "0.2.0")


@worker.action("echo")
def echo(ctx: ActionContext) -> dict:
    return {{
        "ok": True,
        "action": ctx.action,
        "tenantId": ctx.tenant_id,
        "projectId": ctx.project_id,
        "userId": ctx.user_id,
        "displayName": ctx.display_name,
        "tokenPresent": bool(ctx.capability_token),
        "payload": ctx.payload,
    }}


@worker.action("notify")
def notify(ctx: ActionContext) -> dict:
    ctx.notify(
        "run.finished",
        "run:r-1",
        target_id="r-1",
        target_name="SDK smoke",
        link_query="?run=RUN-1",
        facts={{"status": "done", "passed": 2}},
    )
    return {{"ok": True}}


if __name__ == "__main__":
    worker.run()
'''


async def test_plugin_backend_sdk_worker_under_t1_supervisor(tmp_path: Path) -> None:
    script = tmp_path / "sdk_worker.py"
    script.write_text(WORKER_BODY, encoding="utf-8")
    supervisor = T1Supervisor()
    client = await supervisor.spawn_stdio_worker(
        PLUGIN_ID,
        script,
        cwd=tmp_path,
        tenant="t-9",
    )
    try:
        assert client.hello_result is not None
        assert client.hello_result.status == "accept"
        assert client.hello_result.plugin_version == "0.2.0"
        assert "notifications/drain" in (client.hello_result.methods or [])

        health = await client.call("health", {}, timeout=5.0)
        assert health["ok"] is True
        assert health["pluginId"] == PLUGIN_ID
        assert health["hasToken"] is True

        host = {
            "tenantId": "t-9",
            "projectId": "p-9",
            "userId": "u-9",
            "userDisplayName": "Tester",
        }
        result = await client.invoke(
            "echo",
            {"_host": host, "value": 7},
            tenant="t-9",
        )
        assert result == {
            "ok": True,
            "action": "echo",
            "tenantId": "t-9",
            "projectId": "p-9",
            "userId": "u-9",
            "displayName": "Tester",
            "tokenPresent": True,
            "payload": {"value": 7},
        }

        notify = await client.invoke("notify", {"_host": host}, tenant="t-9")
        assert notify == {"ok": True}
        drained = await client.call("notifications/drain", {}, timeout=5.0)
        assert drained == {
            "events": [
                {
                    "event": "run.finished",
                    "instanceKey": "run:r-1",
                    "projectId": "p-9",
                    "actorId": "u-9",
                    "targetId": "r-1",
                    "targetName": "SDK smoke",
                    "linkQuery": "?run=RUN-1",
                    "facts": {"status": "done", "passed": "2"},
                }
            ],
            "dropped": 0,
        }

        renewed = await client.call(
            "renew", {"capabilityToken": client.capability_token}, timeout=5.0
        )
        assert renewed == {"ok": True, "renewed": True}
    finally:
        await supervisor.stop_all()
        assert client.process.returncode is not None
