"""Slice 2A integration & security tests for cross-plugin interop gateway (`plugin_interop_routes.py`).

Covers all 6 fail-closed gates and audit items (P0-1..P0-9, P1-1..P1-4, P1-7):
- Real dual-plugin E2E interop (consumer -> com.wharttest.requirements)
- Exact-match apiAllowlist (`host:write` / `plugin:write` never imply `host.plugin.call` / `listAvailable`)
- P0-1: Platform-scoped caller blocked from project-scoped exports even when bridgeToken carries a projectId
- P0-2: Bilateral ProjectPolicy `readonly` check (readonly caller CAN call read export; write blocked on either side)
- P0-3: Draft preview write block, default schema mock (zero live data), and explicit previewProjectId opt-in
- P0-5: `oplogs` omits raw payload & records sanitized metadata; `/bridge/call` avoids full L1 snapshot persistence
- P0-7: Mode drift protection (`mode: read` caller blocked if target export is `write`)
- P0-9: Target T1 `{"ok": false}` normalized to HTTP 422 `plugin_interop_target_error` (never `200 + {ok: false}`)
- P1-1/P1-2/P1-4: Collapsed `listAvailable` reasons, server `ContextVar` cycle/depth guard, runtime `inputSchema` validation
- Confused Deputy protection: read-only user blocked from target write export even when consumer declares it
- WHTEST-2557: the per-target concurrency gate queues a burst FIFO (never more than the gate's width reach the
  target) and answers 429 only when the target stays saturated for the call's whole queue budget
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from wharttest_contracts import ProjectPluginRule, ServiceError
from wharttest_server import plugin_interop_routes as interop_routes
from wharttest_server.app import create_app
from wharttest_server.plugin_bridge_routes import is_t2_bridge_method_allowed
from wharttest_server.plugin_interop_routes import enter_interop_call_frame
from wharttest_server.runtime import PlatformRuntime

REPO_ROOT = Path(__file__).resolve().parents[1]
REQ_PLUGIN_ID = "com.wharttest.requirements"


def _login(client: TestClient, email: str, password: str) -> None:
    resp = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


def _consumer_manifest(
    pid: str,
    *,
    scope: str = "project",
    api_allowlist: list[str] | None = None,
    optional_consumes: list[dict[str, Any]] | None = None,
    consumes: list[dict[str, Any]] | None = None,
) -> str:
    import yaml

    slot_kind = "project.page.route" if scope == "project" else "page.route"
    doc: dict[str, Any] = {
        "manifestVersion": 1,
        "id": pid,
        "name": pid,
        "version": "0.1.0",
        "apiVersion": "1.x",
        "kind": "module",
        "tier": "T2",
        "distribution": "source",
        "permissions": ["project.view"],
        "data": {"class": "none"},
        "client": {
            "runtime": "iframe",
            "entry": "ui/index.html",
            "scope": scope,
            "apiAllowlist": api_allowlist if api_allowlist is not None else ["host.plugin.call", "host.plugin.listAvailable"],
            "slots": [
                {
                    "slot": slot_kind,
                    "id": f"{pid}.page",
                    "label": pid,
                    "contract": f"{slot_kind}@1",
                    "path": f"/{pid.replace('.', '-')}",
                    "permission": "project.view",
                }
            ],
        },
    }
    if optional_consumes is not None:
        doc["optionalConsumes"] = optional_consumes
    if consumes is not None:
        doc["consumes"] = consumes
    return yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)


def _install_draft_plugin(client: TestClient, rt: Any, *, pid: str, manifest_yaml: str) -> None:
    assert client.portal is not None
    draft = client.portal.call(
        lambda: rt.plugin_studio.write_draft_files_async(
            draft_id=None,
            files={
                "wharttest.plugin.yaml": manifest_yaml,
                "ui/index.html": f"<!doctype html><html><body>{pid}</body></html>",
            },
            delete_files=None,
            tenant_id="t-1",
            owner_user_id="u-admin",
        )
    )
    inst = client.post(f"/api/v1/plugin-studio/drafts/{draft['draftId']}/install", json={"enable": True})
    assert inst.status_code == 200, inst.text


def _get_bridge_token(client: TestClient, *, pid: str, slot_key: str, project_id: str | None = None) -> str:
    url = f"/api/ui/composition?projectId={project_id}" if project_id else "/api/ui/composition"
    comp = client.get(url)
    assert comp.status_code == 200, comp.text
    slots = comp.json().get("slots", {}).get(slot_key, [])
    hit = next((s for s in slots if s.get("id") == f"{pid}.page"), None)
    assert hit is not None, f"Slot {pid}.page not found in {slot_key}; got {[s.get('id') for s in slots]}"
    data = hit.get("data") or {}
    tok = data.get("bridgeToken") or (data.get("client") or {}).get("bridgeToken") or ""
    assert tok
    return tok


_QUEUE_CONSUMER_PID = "custom.queue-consumer"
_QUEUE_CALL_URL = f"/api/v1/plugins/{_QUEUE_CONSUMER_PID}/bridge/call"


def _setup_queue_consumer(admin: TestClient, rt: Any) -> str:
    """A project where a project-scoped plugin may read and create requirements; returns its bridge token."""
    proj = admin.post("/api/v1/projects", json={"name": "Interop Queue", "key": "interop-queue"})
    assert proj.status_code == 200, proj.text
    proj_id = proj.json()["id"]
    _install_draft_plugin(
        admin,
        rt,
        pid=_QUEUE_CONSUMER_PID,
        manifest_yaml=_consumer_manifest(
            _QUEUE_CONSUMER_PID,
            scope="project",
            optional_consumes=[
                {"pluginId": REQ_PLUGIN_ID, "export": "requirements.get@1", "mode": "read"},
                {"pluginId": REQ_PLUGIN_ID, "export": "requirements.create@1", "mode": "write"},
            ],
        ),
    )
    en_req = admin.post(f"/api/v1/plugins/{REQ_PLUGIN_ID}/enable", json={})
    assert en_req.status_code == 200, en_req.text
    policy = rt.core.identity.get_project_policy(proj_id)
    policy.plugins.plugin_rules = {
        REQ_PLUGIN_ID: ProjectPluginRule(enabled=True, access="full"),
        _QUEUE_CONSUMER_PID: ProjectPluginRule(enabled=True, access="full"),
    }
    rt.core.identity.update_project_policy(proj_id, policy)
    return _get_bridge_token(
        admin, pid=_QUEUE_CONSUMER_PID, slot_key="project.page.route", project_id=proj_id
    )


def _create_requirement(admin: TestClient, token: str) -> str:
    created = admin.post(
        _QUEUE_CALL_URL,
        headers={"X-Wharttest-T2-Bridge": token},
        json={
            "pluginId": REQ_PLUGIN_ID,
            "export": "requirements.create@1",
            "payload": {"title": "排队用需求", "description": "target for queued reads", "priority": "P0"},
        },
    )
    assert created.status_code == 200, created.text
    return str(created.json()["requirement"]["id"])


def _requirements_t1_client(rt: Any) -> Any:
    contrib = next(
        c for c in rt.host.contributions if c.plugin_id == REQ_PLUGIN_ID and c.point == "t1.client"
    )
    return contrib.value


@asynccontextmanager
async def _logged_in_async_client(app: Any) -> AsyncIterator[httpx.AsyncClient]:
    """A client that talks to the app on its own event loop, so a gather of requests is real concurrency."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        login = await client.post(
            "/api/v1/auth/login", json={"email": "admin@admin.com", "password": "123456"}
        )
        assert login.status_code == 200, login.text
        yield client


async def _get_requirement(client: httpx.AsyncClient, token: str, req_id: str) -> httpx.Response:
    return await client.post(
        _QUEUE_CALL_URL,
        headers={"X-Wharttest-T2-Bridge": token},
        json={"pluginId": REQ_PLUGIN_ID, "export": "requirements.get@1", "payload": {"id": req_id}},
    )


def test_interop_bridge_allowlist_and_contextvar_cycle_guard() -> None:
    # Exact-match only: host:read/write & plugin:read/write must NEVER grant interop bridge methods
    for method in (
        "host.plugin.call",
        "host.plugin.listAvailable",
        "host.project.environments",
        "host.navigate",
    ):
        assert is_t2_bridge_method_allowed(method, [method], http_method="POST") is True
        assert is_t2_bridge_method_allowed(method, ["host:read", "host:write", "plugin:read", "plugin:write"], http_method="GET") is False
        assert is_t2_bridge_method_allowed(method, ["*"], http_method="POST") is False

    # Server-side ContextVar cycle & depth guard
    with enter_interop_call_frame("p.a", "p.b"):
        with pytest.raises(ServiceError) as cyc:
            with enter_interop_call_frame("p.b", "p.a"):
                pass
        assert cyc.value.code == "plugin_interop_cycle_detected"
        assert cyc.value.http_status == 409

        with enter_interop_call_frame("p.b", "p.c"):
            with pytest.raises(ServiceError) as deep:
                with enter_interop_call_frame("p.c", "p.d"):
                    pass
            assert deep.value.code == "plugin_interop_cycle_detected"


def test_interop_gateway_six_gates_e2e_and_security(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    rt_init = PlatformRuntime(
        plugins_dir=tmp_path / "plugins",
        bundled_plugins_dir=REPO_ROOT / "bundled-plugins",
    )
    app = create_app(rt_init, require_auth=True)

    with TestClient(app) as admin:
        _login(admin, "admin@admin.com", "123456")
        rt = app.state.runtime

        # Create a test project and enable bundled requirements + project-scoped consumer
        proj_resp = admin.post("/api/v1/projects", json={"name": "Interop Demo", "key": "interop-demo"})
        assert proj_resp.status_code == 200, proj_resp.text
        proj_id = proj_resp.json()["id"]

        # Install drift-consumer with mode='write' first; after all installs reload the host, mutate
        # its in-memory manifest consume to 'read' to simulate a target upgrading from read -> write!
        _install_draft_plugin(
            admin,
            rt,
            pid="custom.drift-consumer",
            manifest_yaml=_consumer_manifest(
                "custom.drift-consumer",
                scope="project",
                optional_consumes=[
                    {"pluginId": REQ_PLUGIN_ID, "export": "requirements.create@1", "mode": "write"},
                ],
            ),
        )

        # Ensure bundled requirements plugin is enabled
        en_req = admin.post(f"/api/v1/plugins/{REQ_PLUGIN_ID}/enable", json={})
        assert en_req.status_code == 200, en_req.text

        # Install project-scoped & platform-scoped consumers
        _install_draft_plugin(
            admin,
            rt,
            pid="custom.proj-consumer",
            manifest_yaml=_consumer_manifest(
                "custom.proj-consumer",
                scope="project",
                optional_consumes=[
                    {"pluginId": REQ_PLUGIN_ID, "export": "requirements.list@1", "mode": "read"},
                    {"pluginId": REQ_PLUGIN_ID, "export": "requirements.get@1", "mode": "read"},
                    {"pluginId": REQ_PLUGIN_ID, "export": "requirements.create@1", "mode": "write"},
                    {"pluginId": "custom.nonexistent", "export": "foo.bar@1", "mode": "read"},
                ],
            ),
        )
        _install_draft_plugin(
            admin,
            rt,
            pid="custom.plat-consumer",
            manifest_yaml=_consumer_manifest(
                "custom.plat-consumer",
                scope="platform",
                optional_consumes=[
                    {"pluginId": REQ_PLUGIN_ID, "export": "requirements.list@1", "mode": "read"},
                ],
            ),
        )
        drift_entry = next(e for e in rt.host.entries if e.id == "custom.drift-consumer")
        drift_entry.manifest.optional_consumes[0].mode = "read"

        # Grant full project access to requirements + proj-consumer + drift-consumer
        policy = rt.core.identity.get_project_policy(proj_id)
        policy.plugins.plugin_rules = {
            REQ_PLUGIN_ID: ProjectPluginRule(enabled=True, access="full"),
            "custom.proj-consumer": ProjectPluginRule(enabled=True, access="full"),
            "custom.drift-consumer": ProjectPluginRule(enabled=True, access="full"),
        }
        rt.core.identity.update_project_policy(proj_id, policy)

        proj_tok = _get_bridge_token(
            admin, pid="custom.proj-consumer", slot_key="project.page.route", project_id=proj_id
        )
        plat_tok = _get_bridge_token(admin, pid="custom.plat-consumer", slot_key="page.route")
        drift_tok = _get_bridge_token(
            admin, pid="custom.drift-consumer", slot_key="project.page.route", project_id=proj_id
        )

        # 1. listAvailable returns ONLY declared consumes & collapses nonexistent target to 'unavailable'
        avail = admin.get(
            "/api/v1/plugins/custom.proj-consumer/bridge/available",
            headers={"X-Wharttest-T2-Bridge": proj_tok},
        )
        assert avail.status_code == 200, avail.text
        avail_map = {(i["pluginId"], i["export"]): i for i in avail.json()["items"]}
        assert len(avail_map) == 4
        assert avail_map[(REQ_PLUGIN_ID, "requirements.list@1")]["available"] is True, avail_map
        assert avail_map[(REQ_PLUGIN_ID, "requirements.create@1")]["available"] is True
        assert avail_map[("custom.nonexistent", "foo.bar@1")]["available"] is False
        assert avail_map[("custom.nonexistent", "foo.bar@1")]["reason"] == "unavailable"

        # 2. Real E2E write + read interop call + verify no full L1 snapshot flush + oplog omits raw payload
        persist_calls: list[str | None] = []
        orig_persist = rt.persist_state_async

        async def _spy_persist(*, only: str | None = None) -> None:
            persist_calls.append(only)
            await orig_persist(only=only)

        monkeypatch.setattr(rt, "persist_state_async", _spy_persist)

        secret_marker = "SUPER_PRIVATE_BUSINESS_PAYLOAD_12345"
        created = admin.post(
            "/api/v1/plugins/custom.proj-consumer/bridge/call",
            headers={"X-Wharttest-T2-Bridge": proj_tok},
            json={
                "pluginId": REQ_PLUGIN_ID,
                "export": "requirements.create@1",
                "payload": {"title": "跨插件创建需求", "description": secret_marker, "priority": "P0"},
            },
        )
        assert created.status_code == 200, created.text
        req_obj = created.json()["requirement"]
        assert req_obj["title"] == "跨插件创建需求"
        # Middleware MUST only persist 'audit', NEVER full L1 snapshot (only=None)!
        assert persist_calls and all(c == "audit" for c in persist_calls), persist_calls

        listed = admin.post(
            "/api/v1/plugins/custom.proj-consumer/bridge/call",
            headers={"X-Wharttest-T2-Bridge": proj_tok},
            json={
                "pluginId": REQ_PLUGIN_ID,
                "export": "requirements.list@1",
                "payload": {"page": 1, "pageSize": 10},
            },
        )
        assert listed.status_code == 200, listed.text
        assert listed.json()["total"] == 1
        assert listed.json()["items"][0]["id"] == req_obj["id"]

        # Verify oplog omitted raw payload body & recorded sanitized metadata
        oplogs_resp = admin.get("/api/v1/security/oplogs?page=1&page_size=20")
        assert oplogs_resp.status_code == 200
        call_logs = [row for row in oplogs_resp.json()["items"] if "/bridge/call" in (row.get("path") or "")]
        assert call_logs
        for row in call_logs:
            detail_str = str(row.get("detail") or "")
            assert secret_marker not in detail_str

        # 3. P0-9: Target T1 `{"ok": False}` normalized to HTTP 422 `plugin_interop_target_error`
        not_found_req = admin.post(
            "/api/v1/plugins/custom.proj-consumer/bridge/call",
            headers={"X-Wharttest-T2-Bridge": proj_tok},
            json={
                "pluginId": REQ_PLUGIN_ID,
                "export": "requirements.get@1",
                "payload": {"id": "req-does-not-exist"},
            },
        )
        assert not_found_req.status_code == 422, not_found_req.text
        assert not_found_req.json()["code"] == "plugin_interop_target_error"

        # 4. P1-4: Runtime inputSchema validation catches invalid payload (400 plugin_interop_invalid_payload)
        bad_payload = admin.post(
            "/api/v1/plugins/custom.proj-consumer/bridge/call",
            headers={"X-Wharttest-T2-Bridge": proj_tok},
            json={
                "pluginId": REQ_PLUGIN_ID,
                "export": "requirements.get@1",
                "payload": {},  # violates anyOf: [required id, required code]
            },
        )
        assert bad_payload.status_code == 400, bad_payload.text
        assert bad_payload.json()["code"] == "plugin_interop_invalid_payload"

        # 5. Undeclared export -> 403 plugin_interop_not_declared
        undeclared = admin.post(
            "/api/v1/plugins/custom.proj-consumer/bridge/call",
            headers={"X-Wharttest-T2-Bridge": proj_tok},
            json={
                "pluginId": REQ_PLUGIN_ID,
                "export": "documents.list@1",
                "payload": {},
            },
        )
        assert undeclared.status_code == 403
        assert undeclared.json()["code"] == "plugin_interop_not_declared"

        # 6. P0-1: Platform-scoped caller blocked from project-scoped export even when bridgeToken has projectId!
        plat_attempt = admin.post(
            "/api/v1/plugins/custom.plat-consumer/bridge/call",
            headers={"X-Wharttest-T2-Bridge": plat_tok},
            json={
                "pluginId": REQ_PLUGIN_ID,
                "export": "requirements.list@1",
                "payload": {},
            },
        )
        assert plat_attempt.status_code == 400, plat_attempt.text
        assert plat_attempt.json()["code"] == "plugin_interop_scope_mismatch"

        # 7. P0-7: Mode drift protection (caller declared read, target is write -> 403 plugin_interop_mode_mismatch)
        drift_attempt = admin.post(
            "/api/v1/plugins/custom.drift-consumer/bridge/call",
            headers={"X-Wharttest-T2-Bridge": drift_tok},
            json={
                "pluginId": REQ_PLUGIN_ID,
                "export": "requirements.create@1",
                "payload": {"title": "Should fail"},
            },
        )
        assert drift_attempt.status_code == 403, drift_attempt.text
        assert drift_attempt.json()["code"] == "plugin_interop_mode_mismatch"

        # 8. WHTEST-1470：读写档位下线——存量 readonly 规则在模型入口收敛为 full，
        #    双边 readonly 拦截不再触发：read / write export 都放行。
        # 8a) Caller submits legacy readonly -> converges to full, read AND write exports work.
        policy.plugins.plugin_rules = {
            REQ_PLUGIN_ID: ProjectPluginRule(enabled=True, access="full"),
            "custom.proj-consumer": ProjectPluginRule(enabled=True, access="readonly"),
        }
        rt.core.identity.update_project_policy(proj_id, policy)
        ro_caller_read = admin.post(
            "/api/v1/plugins/custom.proj-consumer/bridge/call",
            headers={"X-Wharttest-T2-Bridge": proj_tok},
            json={"pluginId": REQ_PLUGIN_ID, "export": "requirements.list@1", "payload": {}},
        )
        assert ro_caller_read.status_code == 200, ro_caller_read.text
        ro_caller_write = admin.post(
            "/api/v1/plugins/custom.proj-consumer/bridge/call",
            headers={"X-Wharttest-T2-Bridge": proj_tok},
            json={"pluginId": REQ_PLUGIN_ID, "export": "requirements.create@1", "payload": {"title": "Legacy readonly converges"}},
        )
        assert ro_caller_write.status_code == 200, ro_caller_write.text

        # 8b) Target submits legacy readonly -> converges to full, write export works too.
        policy.plugins.plugin_rules = {
            REQ_PLUGIN_ID: ProjectPluginRule(enabled=True, access="readonly"),
            "custom.proj-consumer": ProjectPluginRule(enabled=True, access="full"),
        }
        rt.core.identity.update_project_policy(proj_id, policy)
        ro_target_write = admin.post(
            "/api/v1/plugins/custom.proj-consumer/bridge/call",
            headers={"X-Wharttest-T2-Bridge": proj_tok},
            json={"pluginId": REQ_PLUGIN_ID, "export": "requirements.create@1", "payload": {"title": "Legacy readonly converges"}},
        )
        assert ro_target_write.status_code == 200, ro_target_write.text

        # Restore full access for draft preview tests
        policy.plugins.plugin_rules = {
            REQ_PLUGIN_ID: ProjectPluginRule(enabled=True, access="full"),
            "custom.proj-consumer": ProjectPluginRule(enabled=True, access="full"),
        }
        rt.core.identity.update_project_policy(proj_id, policy)

        # 9. P0-3: Draft preview — write blocked, default read returns _mock=True, explicit previewProjectId reads real data!
        assert admin.portal is not None
        draft = admin.portal.call(
            lambda: rt.plugin_studio.write_draft_files_async(
                draft_id=None,
                files={
                    "wharttest.plugin.yaml": _consumer_manifest(
                        "custom.draft-tester",
                        scope="project",
                        optional_consumes=[
                            {"pluginId": REQ_PLUGIN_ID, "export": "requirements.list@1", "mode": "read"},
                            {"pluginId": REQ_PLUGIN_ID, "export": "requirements.create@1", "mode": "write"},
                        ],
                    ),
                    "ui/index.html": "<!doctype html><html><body>draft</body></html>",
                },
                delete_files=None,
                tenant_id="t-1",
                owner_user_id="u-admin",
            )
        )
        draft_id = draft["draftId"]
        val_resp = admin.post(f"/api/v1/plugin-studio/drafts/{draft_id}/validate", json={})
        assert val_resp.status_code == 200, val_resp.text
        default_tok_resp = admin.post(
            f"/api/v1/plugin-studio/drafts/{draft_id}/bridge/preview-token",
            json={},
        )
        assert default_tok_resp.status_code == 200, default_tok_resp.text
        default_draft_tok = default_tok_resp.json()["bridgeToken"]
        assert default_tok_resp.json()["previewProjectId"] is None

        # 9a) Draft write -> 403 draft_write_interop_forbidden
        draft_write = admin.post(
            f"/api/v1/plugin-studio/drafts/{draft_id}/bridge/call",
            headers={"X-Wharttest-T2-Bridge": default_draft_tok},
            json={"pluginId": REQ_PLUGIN_ID, "export": "requirements.create@1", "payload": {"title": "No"}},
        )
        assert draft_write.status_code == 403, draft_write.text
        assert draft_write.json()["code"] == "draft_write_interop_forbidden"

        # 9b) Draft default read -> deterministic mock (_mock=True, does NOT leak real requirement!)
        draft_mock = admin.post(
            f"/api/v1/plugin-studio/drafts/{draft_id}/bridge/call",
            headers={"X-Wharttest-T2-Bridge": default_draft_tok},
            json={"pluginId": REQ_PLUGIN_ID, "export": "requirements.list@1", "payload": {}},
        )
        assert draft_mock.status_code == 200, draft_mock.text
        assert draft_mock.json().get("_mock") is True
        assert "跨插件创建需求" not in str(draft_mock.json())

        # 9c) Draft explicit previewProjectId opt-in token -> reads real data from selected test project!
        ptok_resp = admin.post(
            f"/api/v1/plugin-studio/drafts/{draft_id}/bridge/preview-token",
            json={"previewProjectId": proj_id},
        )
        assert ptok_resp.status_code == 200, ptok_resp.text
        scoped_draft_tok = ptok_resp.json()["bridgeToken"]
        draft_live_read = admin.post(
            f"/api/v1/plugin-studio/drafts/{draft_id}/bridge/call",
            headers={"X-Wharttest-T2-Bridge": scoped_draft_tok},
            json={"pluginId": REQ_PLUGIN_ID, "export": "requirements.list@1", "payload": {}},
        )
        assert draft_live_read.status_code == 200, draft_live_read.text
        assert draft_live_read.json().get("_mock") is None
        assert draft_live_read.json()["total"] == 3
        # The list defaults to most-recently-updated first, so the first live read must not depend on order.
        assert {item["title"] for item in draft_live_read.json()["items"]} == {
            "跨插件创建需求",
            "Legacy readonly converges",
        }


async def test_acquire_target_slot_queues_fifo_and_gives_up_at_deadline() -> None:
    acquire = interop_routes._acquire_target_slot
    sem = asyncio.Semaphore(1)
    assert await acquire(sem, wait_seconds=0.01) is True

    served: list[str] = []

    async def waiter(name: str) -> None:
        assert await acquire(sem, wait_seconds=5.0)
        served.append(name)
        sem.release()

    first = asyncio.create_task(waiter("first"))
    second = asyncio.create_task(waiter("second"))
    await asyncio.sleep(0.01)
    assert served == [], "callers behind the holder must wait, not be turned away"
    sem.release()
    await asyncio.gather(first, second)
    assert served == ["first", "second"], "waiters are served in arrival order"

    # A target that never frees up: give up when the budget is spent.
    await sem.acquire()
    started = time.monotonic()
    assert await acquire(sem, wait_seconds=0.05) is False
    assert time.monotonic() - started >= 0.04

    # A waiter cancelled mid-queue must hand its place back, not lose the slot for everyone after it.
    cancelled = asyncio.create_task(acquire(sem, wait_seconds=5.0))
    await asyncio.sleep(0.01)
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    sem.release()
    assert await acquire(sem, wait_seconds=0.01) is True


def test_interop_target_gate_queues_a_burst_instead_of_rejecting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WHTEST-2557: a burst wider than the per-target gate (the test-cases page reads changed
    requirements four at a time against a gate of three) waits its turn and is served."""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    rt_init = PlatformRuntime(
        plugins_dir=tmp_path / "plugins",
        bundled_plugins_dir=REPO_ROOT / "bundled-plugins",
    )
    app = create_app(rt_init, require_auth=True)

    with TestClient(app) as admin:
        _login(admin, "admin@admin.com", "123456")
        rt = app.state.runtime
        token = _setup_queue_consumer(admin, rt)
        req_id = _create_requirement(admin, token)
        t1_client = _requirements_t1_client(rt)

        # Keep every call inside the target for a moment, so eight of them cannot all clear the gate.
        in_flight = 0
        peak_in_flight = 0
        original_invoke = t1_client.invoke

        async def slow_invoke(
            action: str, payload: dict[str, Any] | None = None, **kwargs: Any
        ) -> dict[str, Any]:
            nonlocal in_flight, peak_in_flight
            in_flight += 1
            peak_in_flight = max(peak_in_flight, in_flight)
            try:
                await asyncio.sleep(0.3)
                return await original_invoke(action, payload, **kwargs)
            finally:
                in_flight -= 1

        monkeypatch.setattr(t1_client, "invoke", slow_invoke)
        found_gate_full = 0
        original_acquire = interop_routes._acquire_target_slot

        async def counting_acquire(sem: asyncio.Semaphore, *, wait_seconds: float) -> bool:
            nonlocal found_gate_full
            if sem.locked():
                found_gate_full += 1
            return await original_acquire(sem, wait_seconds=wait_seconds)

        monkeypatch.setattr(interop_routes, "_acquire_target_slot", counting_acquire)

        async def burst() -> list[httpx.Response]:
            async with _logged_in_async_client(app) as client:
                return await asyncio.gather(
                    *(_get_requirement(client, token, req_id) for _ in range(8))
                )

        assert admin.portal is not None
        responses = admin.portal.call(burst)

        assert [resp.status_code for resp in responses] == [200] * 8
        assert {resp.json()["requirement"]["id"] for resp in responses} == {req_id}
        assert found_gate_full >= 1, "the burst never overflowed the gate, so nothing was queued"
        assert peak_in_flight <= interop_routes.INTEROP_TARGET_CONCURRENCY


def test_interop_target_gate_gives_up_only_after_the_queue_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A target that stays saturated still ends in 429, but only once the caller's queue budget is
    spent; the turned-away caller leaves every permit with the calls holding them."""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    rt_init = PlatformRuntime(
        plugins_dir=tmp_path / "plugins",
        bundled_plugins_dir=REPO_ROOT / "bundled-plugins",
    )
    app = create_app(rt_init, require_auth=True)

    with TestClient(app) as admin:
        _login(admin, "admin@admin.com", "123456")
        rt = app.state.runtime
        token = _setup_queue_consumer(admin, rt)
        req_id = _create_requirement(admin, token)
        t1_client = _requirements_t1_client(rt)

        # A 1.5s call budget keeps 1.0s for execution, so the fourth caller may queue for 0.5s.
        monkeypatch.setattr(interop_routes, "INTEROP_MAX_TIMEOUT_SECONDS", 1.5)
        hold = asyncio.Event()
        three_held = asyncio.Event()
        entered = 0
        original_invoke = t1_client.invoke

        async def holding_invoke(
            action: str, payload: dict[str, Any] | None = None, **kwargs: Any
        ) -> dict[str, Any]:
            nonlocal entered
            entered += 1
            if entered <= 3:
                if entered == 3:
                    three_held.set()
                await hold.wait()
            return await original_invoke(action, payload, **kwargs)

        monkeypatch.setattr(t1_client, "invoke", holding_invoke)

        async def scenario() -> dict[str, Any]:
            async with _logged_in_async_client(app) as client:
                held = [asyncio.create_task(_get_requirement(client, token, req_id)) for _ in range(3)]
                await asyncio.wait_for(three_held.wait(), timeout=5.0)
                started = time.monotonic()
                fourth = await _get_requirement(client, token, req_id)
                queued_for = time.monotonic() - started
                hold.set()
                held_statuses = [resp.status_code for resp in await asyncio.gather(*held)]
                fifth = await _get_requirement(client, token, req_id)
                return {
                    "queuedFor": queued_for,
                    "fourth": (fourth.status_code, fourth.json().get("code")),
                    "held": held_statuses,
                    "fifth": fifth.status_code,
                }

        assert admin.portal is not None
        outcome = admin.portal.call(scenario)

        assert outcome["held"] == [200, 200, 200]
        assert outcome["fourth"] == (429, "plugin_interop_rate_limited")
        assert outcome["queuedFor"] >= 0.4, "the fourth caller must queue before it is turned away"
        assert outcome["fifth"] == 200, "permits held by the three calls must all come back"
