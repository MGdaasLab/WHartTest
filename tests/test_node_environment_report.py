"""节点环境探测快照（node.environment 上报 / env.probe 重探 / 列表 envReport）。

契约口径：快照是节点自报的只读展示数据——组件名 / 状态收进封闭集合、畸形静默丢弃；
在线与离线节点都展示最后一次快照（hello 落库不清快照）；重探走
POST /api/v1/nodes/{id}/env/probe（读面权限 + 可见性 404 不泄露存在性），报告经白名单归一后落库。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_server import create_app
from wharttest_services.node_gateway import normalize_env_report

ADMIN_EMAIL = "admin@admin.com"
ADMIN_PWD = "123456"
USER_PWD = "EnvNode#2026"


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


async def _create_role_and_user(
    admin: AsyncClient, *, role_code: str, permissions: list[str], email: str
) -> None:
    role_resp = await admin.post(
        "/api/v1/roles",
        json={"name": role_code, "code": role_code, "permissions": permissions, "assignable": True},
    )
    assert role_resp.status_code == 200, role_resp.text
    user_resp = await admin.post(
        "/api/v1/users/invite",
        json={
            "email": email,
            "displayName": role_code,
            "role": role_code,
            "initialPassword": USER_PWD,
        },
    )
    assert user_resp.status_code == 200, role_resp.text


async def _mint_register_attach(
    app: Any,
    client: AsyncClient,
    anon: AsyncClient,
    *,
    label: str,
) -> dict[str, Any]:
    minted = await client.post("/api/v1/nodes/tokens", json={"label": label, "scope": "private"})
    assert minted.status_code == 200, minted.text
    reg = await anon.post(
        "/api/v1/nodes/register",
        json={
            "registrationToken": minted.json()["registrationToken"],
            "name": label,
            "osName": "posix",
            "arch": "amd64",
        },
    )
    assert reg.status_code == 200, reg.text
    cred = await app.state.runtime.node_gateway.verify_node_token_async(reg.json()["nodeToken"])
    await app.state.runtime.node_gateway.attach_node(
        credential=cred,
        websocket=_DummyNodeWebSocket(),
        hello={
            "name": label,
            "osName": "posix",
            "arch": "amd64",
            "workdir": "/tmp/env-node",
            "allowedRoots": ["/tmp/env-node"],
        },
    )
    return reg.json()


def _valid_report() -> dict[str, Any]:
    return {
        "components": [
            {"name": "nodejs", "status": "ok", "version": "v22.13.1", "path": "/usr/bin/node"},
            {"name": "playwright", "status": "missing"},
            {
                "name": "browser",
                "status": "ok",
                "kind": "chrome",
                "version": "131.0",
                "path": "/usr/bin/google-chrome",
            },
        ],
        "probedAt": "2026-12-16T08:00:00Z",
    }


def _report_at(
    probed_at: str, *, playwright_status: str = "missing", playwright_version: str = ""
) -> dict[str, Any]:
    report = _valid_report()
    report["probedAt"] = probed_at
    playwright = next(c for c in report["components"] if c["name"] == "playwright")
    playwright["status"] = playwright_status
    if playwright_version:
        playwright["version"] = playwright_version
    return report


def test_normalize_env_report_whitelist() -> None:
    report = normalize_env_report(_valid_report())
    assert report is not None
    assert [c["name"] for c in report["components"]] == ["nodejs", "playwright", "browser"]
    assert report["components"][0]["version"] == "v22.13.1"

    polluted = {
        "components": [
            {"name": "cpu", "status": "ok", "version": "x"},  # 未知组件整条丢弃
            {"name": "nodejs", "status": "maybe"},  # 未知状态整条丢弃
            {"name": "browser", "status": "ok", "version": "v" * 500, "path": "/" + "a" * 2000},
            "not-a-dict",
        ],
        "probedAt": "2026-12-16T08:00:00Z",
    }
    cleaned = normalize_env_report(polluted)
    assert cleaned is not None
    assert len(cleaned["components"]) == 1
    assert len(cleaned["components"][0]["version"]) <= 64
    assert len(cleaned["components"][0]["path"]) <= 512


@pytest.mark.parametrize("raw", [None, "text", 42, {}, {"components": "x"}, {"components": None}])
def test_normalize_env_report_rejects_malformed(raw: Any) -> None:
    assert normalize_env_report(raw) is None


@pytest.mark.asyncio
async def test_environment_notification_persists_and_survives_reconnect() -> None:
    app = create_app(database_url=":memory:", require_auth=True)
    await app.state.runtime.start()
    try:
        async with _client(app) as admin, _client(app) as exec_a, _client(app) as anon:
            await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
            await _create_role_and_user(
                admin,
                role_code="env_exec",
                permissions=["project.view", "node.exec"],
                email="env-a@example.com",
            )
            await _login(exec_a, "env-a@example.com", USER_PWD)
            reg = await _mint_register_attach(app, exec_a, anon, label="env-node")
            node_id = reg["nodeId"]
            gateway = app.state.runtime.node_gateway

            await gateway.handle_ws_message(
                node_id,
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": "env-1",
                        "method": "node.environment",
                        "params": _valid_report(),
                    }
                ),
            )

            listed = await exec_a.get("/api/v1/nodes")
            assert listed.status_code == 200, listed.text
            item = next(i for i in listed.json()["items"] if i["nodeId"] == node_id)
            assert item["envReport"] is not None
            assert [c["status"] for c in item["envReport"]["components"]] == ["ok", "missing", "ok"]

            # 畸形上报静默丢弃：上一份快照原样保留，连接不断。
            await gateway.handle_ws_message(
                node_id,
                json.dumps(
                    {"jsonrpc": "2.0", "method": "node.environment", "params": {"components": "x"}}
                ),
            )
            still = await exec_a.get("/api/v1/nodes")
            kept = next(i for i in still.json()["items"] if i["nodeId"] == node_id)
            assert kept["envReport"]["probedAt"] == "2026-12-16T08:00:00Z"

            # 重连（hello 落库）不清快照：离线节点展示最后一次上报。
            cred = await gateway.verify_node_token_async(reg["nodeToken"])
            await gateway.attach_node(
                credential=cred,
                websocket=_DummyNodeWebSocket(),
                hello={
                    "name": "env-node",
                    "osName": "posix",
                    "workdir": "/tmp/env-node",
                    "allowedRoots": ["/tmp/env-node"],
                },
            )
            listed = await exec_a.get("/api/v1/nodes")
            reattached = next(i for i in listed.json()["items"] if i["nodeId"] == node_id)
            assert reattached["envReport"] is not None
            assert reattached["envReport"]["components"][1]["name"] == "playwright"

            # 掉线后列表仍带最后一份快照（离线分支逐键构造不得丢 envReport）。
            await gateway.detach_node(node_id)
            offline = await exec_a.get("/api/v1/nodes")
            gone = next(i for i in offline.json()["items"] if i["nodeId"] == node_id)
            assert gone["status"] == "offline"
            assert gone["envReport"] is not None
            assert gone["envReport"]["probedAt"] == "2026-12-16T08:00:00Z"
    finally:
        await app.state.runtime.stop()


@pytest.mark.asyncio
async def test_stale_environment_report_does_not_overwrite_newer_snapshot() -> None:
    app = create_app(database_url=":memory:", require_auth=True)
    await app.state.runtime.start()
    try:
        async with _client(app) as admin, _client(app) as exec_a, _client(app) as anon:
            await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
            await _create_role_and_user(
                admin,
                role_code="env_stale_exec",
                permissions=["project.view", "node.exec"],
                email="env-stale@example.com",
            )
            await _login(exec_a, "env-stale@example.com", USER_PWD)
            reg = await _mint_register_attach(app, exec_a, anon, label="env-stale-node")
            node_id = reg["nodeId"]
            gateway = app.state.runtime.node_gateway

            async def _send(report: dict[str, Any]) -> None:
                await gateway.handle_ws_message(
                    node_id,
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "method": "node.environment",
                            "params": report,
                        }
                    ),
                )

            await _send(
                _report_at(
                    "2026-12-16T09:00:00Z",
                    playwright_status="ok",
                    playwright_version="Version 1.49.1",
                )
            )
            listed = await exec_a.get("/api/v1/nodes")
            fresh = next(i for i in listed.json()["items"] if i["nodeId"] == node_id)
            assert fresh["envReport"]["probedAt"] == "2026-12-16T09:00:00Z"
            assert fresh["envReport"]["components"][1]["status"] == "ok"

            # 旧握手报告（probedAt 更早）不得覆盖较新快照，内存与落库都不变。
            await _send(_report_at("2026-12-16T08:00:00Z", playwright_status="missing"))
            listed = await exec_a.get("/api/v1/nodes")
            kept = next(i for i in listed.json()["items"] if i["nodeId"] == node_id)
            assert kept["envReport"]["probedAt"] == "2026-12-16T09:00:00Z"
            assert kept["envReport"]["components"][1]["status"] == "ok"
            assert kept["envReport"]["components"][1]["version"] == "Version 1.49.1"

            # 同时间与无法解析的 probedAt 仍按既有行为更新。
            await _send(_report_at("2026-12-16T09:00:00Z", playwright_status="missing"))
            listed = await exec_a.get("/api/v1/nodes")
            same_time = next(i for i in listed.json()["items"] if i["nodeId"] == node_id)
            assert same_time["envReport"]["components"][1]["status"] == "missing"
            await _send(_report_at("not-a-time", playwright_status="ok"))
            listed = await exec_a.get("/api/v1/nodes")
            unparseable = next(i for i in listed.json()["items"] if i["nodeId"] == node_id)
            assert unparseable["envReport"]["probedAt"] == "not-a-time"
            assert unparseable["envReport"]["components"][1]["status"] == "ok"
    finally:
        await app.state.runtime.stop()


@pytest.mark.asyncio
async def test_manual_reprobe_not_overwritten_by_stale_handshake_report() -> None:
    app = create_app(database_url=":memory:", require_auth=True)
    await app.state.runtime.start()
    try:
        async with _client(app) as admin, _client(app) as exec_a, _client(app) as anon:
            await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
            await _create_role_and_user(
                admin,
                role_code="env_reprobe_exec",
                permissions=["project.view", "node.exec"],
                email="env-reprobe@example.com",
            )
            await _login(exec_a, "env-reprobe@example.com", USER_PWD)
            reg = await _mint_register_attach(app, exec_a, anon, label="env-reprobe-node")
            node_id = reg["nodeId"]
            gateway = app.state.runtime.node_gateway

            async def _fake_call_node(
                nid: str, method: str, params: dict[str, Any], **_: Any
            ) -> dict[str, Any]:
                return _report_at(
                    "2026-12-16T10:00:00Z",
                    playwright_status="ok",
                    playwright_version="Version 1.50.0",
                )

            monkey = pytest.MonkeyPatch()
            monkey.setattr(gateway, "call_node", _fake_call_node)
            try:
                probed = await exec_a.post(f"/api/v1/nodes/{node_id}/env/probe")
                assert probed.status_code == 200, probed.text
                assert probed.json()["envReport"]["probedAt"] == "2026-12-16T10:00:00Z"
            finally:
                monkey.undo()

            # 初始握手探测晚到（probedAt 更早）也不得盖回手动重探结果。
            await gateway.handle_ws_message(
                node_id,
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": "env-1",
                        "method": "node.environment",
                        "params": _report_at("2026-12-16T09:00:00Z"),
                    }
                ),
            )
            listed = await exec_a.get("/api/v1/nodes")
            live = next(i for i in listed.json()["items"] if i["nodeId"] == node_id)
            assert live["envReport"]["probedAt"] == "2026-12-16T10:00:00Z"
            assert live["envReport"]["components"][1]["status"] == "ok"
            assert live["envReport"]["components"][1]["version"] == "Version 1.50.0"

            # 离线读的是落库快照：旧报告同样没有落库覆盖新结果。
            await gateway.detach_node(node_id)
            listed = await exec_a.get("/api/v1/nodes")
            offline = next(i for i in listed.json()["items"] if i["nodeId"] == node_id)
            assert offline["status"] == "offline"
            assert offline["envReport"]["probedAt"] == "2026-12-16T10:00:00Z"
            assert offline["envReport"]["components"][1]["version"] == "Version 1.50.0"
    finally:
        await app.state.runtime.stop()


@pytest.mark.asyncio
async def test_env_probe_endpoint_and_privacy() -> None:
    app = create_app(database_url=":memory:", require_auth=True)
    await app.state.runtime.start()
    try:
        async with (
            _client(app) as admin,
            _client(app) as exec_a,
            _client(app) as exec_b,
            _client(app) as anon,
        ):
            await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
            await _create_role_and_user(
                admin,
                role_code="env_exec_a",
                permissions=["project.view", "node.exec"],
                email="env-probe-a@example.com",
            )
            await _create_role_and_user(
                admin,
                role_code="env_exec_b",
                permissions=["project.view", "node.exec"],
                email="env-probe-b@example.com",
            )
            await _login(exec_a, "env-probe-a@example.com", USER_PWD)
            await _login(exec_b, "env-probe-b@example.com", USER_PWD)
            reg = await _mint_register_attach(app, exec_a, anon, label="probe-node")
            node_id = reg["nodeId"]

            # env.probe 的 RPC 往返由隧道测试覆盖；这里只验编排：归一 → 落库 → 会话与列表同步。
            calls: list[str] = []

            async def _fake_call_node(
                nid: str, method: str, params: dict[str, Any], **_: Any
            ) -> dict[str, Any]:
                calls.append(method)
                return _valid_report()

            monkey = pytest.MonkeyPatch()
            monkey.setattr(app.state.runtime.node_gateway, "call_node", _fake_call_node)
            try:
                probed = await exec_a.post(f"/api/v1/nodes/{node_id}/env/probe")
                assert probed.status_code == 200, probed.text
                assert calls == ["env.probe"]
                report = probed.json()["envReport"]
                assert report["components"][2]["kind"] == "chrome"

                listed = await exec_a.get("/api/v1/nodes")
                item = next(i for i in listed.json()["items"] if i["nodeId"] == node_id)
                assert item["envReport"]["probedAt"] == "2026-12-16T08:00:00Z"

                # 他人私有一律 404（不泄露存在性）。
                stranger = await exec_b.post(f"/api/v1/nodes/{node_id}/env/probe")
                assert stranger.status_code == 404
                assert stranger.json()["code"] == "node_not_found"
            finally:
                monkey.undo()
    finally:
        await app.state.runtime.stop()


@pytest.mark.asyncio
async def test_env_init_orchestration(tmp_path: Any, monkeypatch: Any) -> None:
    """env/init 编排：平台匹配校验（os/arch/存在性）→ 逐包下发 env.init → 随响应带最新快照。"""
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=True)
    await app.state.runtime.start()
    try:
        async with _client(app) as admin, _client(app) as exec_a, _client(app) as anon:
            await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
            await _create_role_and_user(
                admin,
                role_code="env_init_a",
                permissions=["project.view", "node.exec"],
                email="env-init-a@example.com",
            )
            await _login(exec_a, "env-init-a@example.com", USER_PWD)
            reg = await _mint_register_attach(app, exec_a, anon, label="init-node")
            node_id = reg["nodeId"]

            # 包由管理员上传（node.package.manage）；节点属主（仅 node.exec）发起初始化——权限分工与线上一致。
            upload = await admin.post(
                "/api/v1/nodes/env-packages",
                files={"file": ("playwright-bundle.tar.gz", b"pw-bundle")},
                data={"component": "playwright", "os": "linux", "arch": "amd64", "version": "1.49.1"},
            )
            assert upload.status_code == 200, upload.text
            artifact_id = upload.json()["id"]
            bad_arch = await admin.post(
                "/api/v1/nodes/env-packages",
                files={"file": ("pw-arm64.tar.gz", b"pw-arm")},
                data={"component": "playwright", "os": "linux", "arch": "arm64", "version": "1.49.1"},
            )
            assert bad_arch.status_code == 200
            bad_arch_id = bad_arch.json()["id"]

            captured: list[tuple[str, dict[str, Any]]] = []

            async def _fake_call_node(nid: str, method: str, params: dict[str, Any], **_: Any) -> dict[str, Any]:
                if method == "env.probe":
                    return _valid_report()
                captured.append((method, params))
                return {"component": params.get("component"), "ok": True, "version": params.get("version")}

            monkey = pytest.MonkeyPatch()
            monkey.setattr(app.state.runtime.node_gateway, "call_node", _fake_call_node)
            try:
                wrong_os = await admin.post(
                    "/api/v1/nodes/env-packages",
                    files={"file": ("pw-win.zip", b"pw-win")},
                    data={"component": "playwright", "os": "windows", "arch": "amd64", "version": "1.49.1"},
                )
                assert wrong_os.status_code == 200
                # 0. 平台不匹配（windows 包发给 linux 节点，goos 精确判定）→ 400，不下发。
                os_mismatch = await exec_a.post(
                    f"/api/v1/nodes/{node_id}/env/init", json={"artifactIds": [wrong_os.json()["id"]]}
                )
                assert os_mismatch.status_code == 400, os_mismatch.text
                assert captured == []

                # 1. 平台不匹配（arm64 包发给 amd64 节点）→ 400，不下发。
                # 1. 平台不匹配（arm64 包发给 amd64 节点）→ 400，不下发。
                mismatch = await exec_a.post(
                    f"/api/v1/nodes/{node_id}/env/init", json={"artifactIds": [bad_arch_id]}
                )
                assert mismatch.status_code == 400, mismatch.text
                assert mismatch.json()["code"] == "node_env_init_invalid"
                assert captured == []

                # 2. 缺参数 / 未知包。
                none_ids = await exec_a.post(f"/api/v1/nodes/{node_id}/env/init", json={"artifactIds": []})
                assert none_ids.status_code == 400
                unknown = await exec_a.post(
                    f"/api/v1/nodes/{node_id}/env/init", json={"artifactIds": ["nepkg_missing"]}
                )
                assert unknown.status_code == 404

                # 3. 命中：POST 秒回异步批次，后台任务跑 env.init；轮询批次到 done。
                ok_resp = await exec_a.post(
                    f"/api/v1/nodes/{node_id}/env/init", json={"artifactIds": [artifact_id]}
                )
                assert ok_resp.status_code == 200, ok_resp.text
                batch = ok_resp.json()
                assert batch["status"] == "running" and batch["planned"] == 1
                import asyncio as _asyncio

                payload: dict[str, Any] = {}
                for _ in range(60):
                    await _asyncio.sleep(0.1)
                    st = await exec_a.get(f"/api/v1/nodes/{node_id}/env/init/{batch['batchId']}")
                    assert st.status_code == 200, st.text
                    payload = st.json()
                    if payload["status"] == "done":
                        break
                assert payload["status"] == "done", payload
                assert payload["results"][0]["ok"] is True
                assert payload["results"][0]["artifactId"] == artifact_id
                assert payload["envReport"]["components"][0]["name"] == "nodejs"
                assert len(captured) == 1 and captured[0][0] == "env.init"
                sent = captured[0][1]
                assert sent["component"] == "playwright"
                assert sent["sha256"] == hashlib.sha256(b"pw-bundle").hexdigest()
                assert sent["packagePath"] == f"/api/v1/nodes/env-package-files/{artifact_id}/download"

                # 4. 环境快照归一后 envReport 可能为 None（fake 未上报）——不额外断言。
            finally:
                monkey.undo()
    finally:
        await app.state.runtime.stop()
