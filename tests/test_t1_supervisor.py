from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest
from wharttest_contracts import JsonRpcErrorCode
from wharttest_kernel import CapabilityBroker, CapabilityDeniedError, T1RpcError, T1Supervisor
from wharttest_services import InMemoryDataStore

pytestmark = pytest.mark.heavy

# 官方 Jira 同步插件已从基座删除；T1 监督器/协议是内核能力，用通用测试 worker 验证。
WORKER_SCRIPT = Path(__file__).resolve().parent / "fixtures" / "t1_jsonrpc_worker.py"
WORKER_PLUGIN_ID = "com.acme.t1.sync-worker"


async def test_t1_call_wait_for_lock_false_yields_immediately(tmp_path: Path) -> None:
    """drain 的尽力让路（WHTEST-938）：锁被业务调用占着时 ``wait_for_lock=False`` 立刻抛错、
    不进入锁等待；锁空闲时与常规调用一致。"""
    data_store = InMemoryDataStore()
    supervisor = T1Supervisor(broker=CapabilityBroker(), data_store=data_store)
    client = await supervisor.spawn_stdio_worker(
        WORKER_PLUGIN_ID,
        WORKER_SCRIPT,
        tenant="t-1",
    )
    try:
        health = await client.call("health", {}, timeout=5.0)
        assert health["ok"] is True

        # 手动占住锁，模拟一次业务调用在途（busy 预检尚未看到的竞态窗口）。
        await client._lock.acquire()
        try:
            started = time.monotonic()
            with pytest.raises(T1RpcError) as exc_info:
                await client.call("health", wait_for_lock=False, timeout=5.0)
            assert exc_info.value.rpc_code == JsonRpcErrorCode.TIMEOUT
            assert "skipped: worker busy" in str(exc_info.value)
            assert time.monotonic() - started < 1.0, "必须立刻让路，不进入锁等待"
        finally:
            client._lock.release()

        # 锁空闲：wait_for_lock=False 与常规调用一致。
        health = await client.call("health", wait_for_lock=False, timeout=5.0)
        assert health["ok"] is True
    finally:
        await supervisor.stop_all()
        assert client.process.returncode is not None


async def test_t1_supervisor_handshake_invoke_timeout_and_datastore():
    data_store = InMemoryDataStore()
    broker = CapabilityBroker()
    supervisor = T1Supervisor(broker=broker, data_store=data_store)

    client = await supervisor.spawn_stdio_worker(
        WORKER_PLUGIN_ID,
        WORKER_SCRIPT,
        capabilities=[
            "net:outbound:sync.customer.example.com",
            "data:store:sync_history",
        ],
        tenant="t-1",
    )
    try:
        assert client.hello_result is not None
        assert client.hello_result.status == "accept"
        assert client.pid is not None and client.pid > 0

        health = await client.health()
        assert health["ok"] is True
        assert health["hasToken"] is True

        # Invoke sync and verify host data:store proxy persistence
        sync_res = await client.sync("PROJ-SEC", tenant="t-1")
        assert sync_res["synced"] == 3
        assert sync_res["project"] == "PROJ-SEC"

        stored = data_store.get("t-1", WORKER_PLUGIN_ID, "sync_history", "PROJ-SEC")
        assert stored is not None
        assert stored["synced"] == 3
        # Cross-tenant data:store lookup must return None
        assert data_store.get("t-2", WORKER_PLUGIN_ID, "sync_history", "PROJ-SEC") is None

        # Unapproved capability is rejected by CapabilityBroker before RPC call
        with pytest.raises(CapabilityDeniedError):
            await client.invoke("sync", {"project": "QA"}, required_capability="secret:read:prod.db")

        # Timeout handling (-32004)
        with pytest.raises(T1RpcError) as exc_info:
            await client.invoke("slow", {"sleep": 1.0}, timeout=0.1)
        assert exc_info.value.rpc_code == JsonRpcErrorCode.TIMEOUT
    finally:
        await supervisor.stop_all()
        assert client.process.returncode is not None


async def test_t1_protocol_version_mismatch_rejected():
    supervisor = T1Supervisor()
    with pytest.raises(T1RpcError) as exc_info:
        await supervisor.spawn_stdio_worker(
            WORKER_PLUGIN_ID,
            WORKER_SCRIPT,
            protocol_version="wharttest.rpc/999",
        )
    assert exc_info.value.rpc_code == JsonRpcErrorCode.PROTOCOL_VERSION_MISMATCH


async def test_t1_respawn_closes_previous_worker_and_drains_stderr(tmp_path: Path):
    """同插件重复 spawn 必须关闭旧 worker（不泄漏子进程/管道）；stderr 泛洪不阻塞握手。

    worker 在进入协议循环前向 stderr 写出超过 64KB 管道缓冲的内容：宿主不排空
    stderr 会导致子进程卡在写管道上、握手超时。
    """
    data_store = InMemoryDataStore()
    supervisor = T1Supervisor(broker=CapabilityBroker(), data_store=data_store)
    first = await supervisor.spawn_stdio_worker(
        WORKER_PLUGIN_ID,
        WORKER_SCRIPT,
        capabilities=["net:outbound:sync.customer.example.com", "data:store:sync_history"],
    )
    first_pid = first.pid
    assert first_pid is not None and first_pid > 0
    try:
        second = await supervisor.spawn_stdio_worker(
            WORKER_PLUGIN_ID,
            WORKER_SCRIPT,
            capabilities=["net:outbound:sync.customer.example.com", "data:store:sync_history"],
        )
        assert second is not first
        assert supervisor.clients[WORKER_PLUGIN_ID] is second
        # 旧 worker 已被关闭：进程退出，不再残留；新 worker 正常服务。
        assert first.process.returncode is not None
        assert second.process.returncode is None
        health = await second.health()
        assert health["ok"] is True
    finally:
        await supervisor.stop_all()
    assert second.process.returncode is not None
    assert supervisor.clients == {}


async def test_t1_stderr_flood_before_handshake_does_not_deadlock(tmp_path: Path):
    """stderr 泛洪（>64KB）worker：宿主排空 stderr，握手与停机都不会卡死。"""
    flood_worker = tmp_path / "t1_stderr_flood_worker.py"
    flood_worker.write_text(
        "import runpy, sys\n"
        "sys.stderr.write('x' * (200 * 1024) + '\\n')\n"
        "sys.stderr.flush()\n"
        f"runpy.run_path({str(WORKER_SCRIPT)!r}, run_name='__main__')\n",
        encoding="utf-8",
    )
    supervisor = T1Supervisor()
    client = await supervisor.spawn_stdio_worker(WORKER_PLUGIN_ID, flood_worker)
    try:
        health = await client.health()
        assert health["ok"] is True
    finally:
        # 若 stderr 未被排空，worker 卡在写管道上，这里的优雅停机会超时挂起。
        await supervisor.stop_all()
    assert client.process.returncode is not None


async def test_t1_capability_token_auto_renews_after_ttl_and_rejects_revoked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """900s 后继续 invoke 应自动续签并推 renew 给 worker；但被主动 revoke 的令牌绝不续签。"""
    import wharttest_kernel.rpc as rpc_mod

    base_now = 1_700_000_000
    clock = {"now": float(base_now)}
    monkeypatch.setattr(rpc_mod.time, "time", lambda: clock["now"])

    broker = CapabilityBroker()
    supervisor = T1Supervisor(broker=broker, data_store=InMemoryDataStore())
    client = await supervisor.spawn_stdio_worker(
        WORKER_PLUGIN_ID,
        WORKER_SCRIPT,
        capabilities=["data:store:sync_history"],
        tenant="t-9",
    )
    try:
        old_token = client.capability_token
        clock["now"] = float(base_now + 901)

        res = await client.invoke("sync", {"project": "RENEWED"}, tenant="t-9")
        assert res["project"] == "RENEWED"
        assert res["synced"] == 3
        assert client.capability_token != old_token

        # 显式吊销最新令牌的 jti 后，再次 invoke 必须被拒绝而非重新签发
        claims = broker.inspect_token_claims(client.capability_token, expected_plugin_id=WORKER_PLUGIN_ID)
        broker.revoke_token(claims.jti)
        with pytest.raises(Exception) as exc_info:
            await client.invoke("sync", {"project": "REVOKED"}, tenant="t-9")
        assert getattr(exc_info.value, "code", "") == "capability_token_revoked"
    finally:
        await supervisor.stop_all()


async def test_t1_rpc_skips_mismatched_id_and_terminates_corrupted_worker(tmp_path: Path) -> None:
    """失配 id 的残留响应帧应跳过；坏 JSON / 超大帧应清理 worker 并报 PARSE_ERROR。"""
    mismatch_worker = tmp_path / "mismatch_worker.py"
    mismatch_worker.write_text(
        "import json, sys\n"
        "for raw in sys.stdin:\n"
        "    req = json.loads(raw)\n"
        "    rid = req['id']\n"
        "    method = req['method']\n"
        "    if method == 'hello':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{'status':'accept','pluginVersion':'1.0.0','methods':['hello','health','shutdown']}}), flush=True)\n"
        "    elif method == 'health':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':9999,'result':{'stale':True}}), flush=True)\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{'ok':True,'real':True}}), flush=True)\n"
        "    elif method == 'shutdown':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{'ok':True}}), flush=True)\n"
        "        break\n",
        encoding="utf-8",
    )
    supervisor = T1Supervisor()
    client = await supervisor.spawn_stdio_worker("com.acme.mismatch", mismatch_worker)
    try:
        res = await client.health()
        assert res == {"ok": True, "real": True}
    finally:
        await supervisor.stop_all()

    bad_json_worker = tmp_path / "bad_json_worker.py"
    bad_json_worker.write_text(
        "import json, sys\n"
        "for raw in sys.stdin:\n"
        "    req = json.loads(raw)\n"
        "    rid = req['id']\n"
        "    if req['method'] == 'hello':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{'status':'accept','pluginVersion':'1.0.0','methods':['hello','health']}}), flush=True)\n"
        "    else:\n"
        "        print('{not-valid-json', flush=True)\n",
        encoding="utf-8",
    )
    bad_client = await supervisor.spawn_stdio_worker("com.acme.badjson", bad_json_worker)
    try:
        with pytest.raises(T1RpcError) as exc_info:
            await bad_client.health()
        assert exc_info.value.rpc_code == JsonRpcErrorCode.PARSE_ERROR
        assert bad_client.process.returncode is not None
    finally:
        await supervisor.stop_all()

    oversized_worker = tmp_path / "oversized_worker.py"
    oversized_worker.write_text(
        "import json, sys\n"
        "for raw in sys.stdin:\n"
        "    req = json.loads(raw)\n"
        "    rid = req['id']\n"
        "    if req['method'] == 'hello':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{'status':'accept','pluginVersion':'1.0.0','methods':['hello','health']}}), flush=True)\n"
        "    else:\n"
        "        sys.stdout.write('x' * (1100 * 1024) + '\\n')\n"
        "        sys.stdout.flush()\n",
        encoding="utf-8",
    )
    oversized_client = await supervisor.spawn_stdio_worker("com.acme.oversized", oversized_worker)
    try:
        with pytest.raises(T1RpcError) as exc_info:
            await oversized_client.health()
        assert exc_info.value.rpc_code == JsonRpcErrorCode.PARSE_ERROR
        assert oversized_client.process.returncode is not None
    finally:
        await supervisor.stop_all()


async def test_t1_stderr_rate_limit_and_truncation(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """高频超长 stderr 日志应截断并限流，同时完整排空且不堵死 worker。"""
    import logging

    noisy_worker = tmp_path / "noisy_worker.py"
    noisy_worker.write_text(
        "import json, sys\n"
        "for i in range(80):\n"
        "    sys.stderr.write(f'{i}:' + ('A' * 900) + '\\n')\n"
        "sys.stderr.flush()\n"
        "for raw in sys.stdin:\n"
        "    req = json.loads(raw)\n"
        "    rid = req['id']\n"
        "    m = req['method']\n"
        "    if m == 'hello':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{'status':'accept','pluginVersion':'1.0.0','methods':['hello','health','shutdown']}}), flush=True)\n"
        "    elif m == 'health':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{'ok':True}}), flush=True)\n"
        "    elif m == 'shutdown':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{'ok':True}}), flush=True)\n"
        "        break\n",
        encoding="utf-8",
    )
    supervisor = T1Supervisor()
    with caplog.at_level(logging.WARNING, logger="wharttest_kernel.rpc"):
        client = await supervisor.spawn_stdio_worker("com.acme.noisy", noisy_worker)
        try:
            assert (await client.health())["ok"] is True
        finally:
            await supervisor.stop_all()
    warn_msgs = [r.getMessage() for r in caplog.records if "stderr" in r.getMessage()]
    assert any("已抑制" in m or "共抑制" in m for m in warn_msgs), warn_msgs
    assert all(len(m) < 620 for m in warn_msgs), [len(m) for m in warn_msgs]


async def test_t1_renew_skips_workers_without_renew_method_and_keeps_token_on_renew_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3 未在 hello.methods 声明 renew 的 worker 不应收到 renew RPC；声明后 renew 失败不应覆盖未过期原令牌。"""
    import wharttest_kernel.rpc as rpc_mod

    # 1. Worker adhering strictly to base C11 methods without `renew`
    base_worker = tmp_path / "base_c11_worker.py"
    base_worker.write_text(
        "import json, sys\n"
        "seen = []\n"
        "for raw in sys.stdin:\n"
        "    req = json.loads(raw)\n"
        "    rid = req['id']\n"
        "    m = req['method']\n"
        "    seen.append(m)\n"
        "    if m == 'hello':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{'status':'accept','pluginVersion':'1.0.0','methods':['hello','health','invoke','cancel','shutdown']}}), flush=True)\n"
        "    elif m == 'invoke':\n"
        "        params = req.get('params') or {}\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{'seen':seen,'hasToken':bool(params.get('capabilityToken'))}}), flush=True)\n"
        "    elif m == 'shutdown':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{'ok':True}}), flush=True)\n"
        "        break\n"
        "    else:\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':rid,'error':{'code':-32601,'message':f'unexpected {m}'}}), flush=True)\n",
        encoding="utf-8",
    )

    base_now = 1_700_000_000
    clock = {"now": float(base_now)}
    monkeypatch.setattr(rpc_mod.time, "time", lambda: clock["now"])

    supervisor = T1Supervisor(broker=CapabilityBroker(), data_store=InMemoryDataStore())
    client = await supervisor.spawn_stdio_worker("com.acme.baserpc", base_worker)
    try:
        clock["now"] = float(base_now + 901)
        res = await client.invoke("sync", {})
        assert res["hasToken"] is True
        assert "renew" not in res["seen"]
    finally:
        await supervisor.stop_all()

    # 2. Worker advertising `renew` that fails renew inside the 60s refresh margin (token still valid)
    clock["now"] = float(base_now)
    flaky_worker = tmp_path / "flaky_renew_worker.py"
    flaky_worker.write_text(
        "import json, sys\n"
        "for raw in sys.stdin:\n"
        "    req = json.loads(raw)\n"
        "    rid = req['id']\n"
        "    m = req['method']\n"
        "    if m == 'hello':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{'status':'accept','pluginVersion':'1.0.0','methods':['hello','health','invoke','renew','shutdown']}}), flush=True)\n"
        "    elif m == 'renew':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':rid,'error':{'code':-32004,'message':'transient renew error'}}), flush=True)\n"
        "    elif m == 'invoke':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{'ok':True,'token':(req.get('params') or {}).get('capabilityToken')}}), flush=True)\n"
        "    elif m == 'shutdown':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':rid,'result':{'ok':True}}), flush=True)\n"
        "        break\n",
        encoding="utf-8",
    )
    flaky_client = await supervisor.spawn_stdio_worker("com.acme.flakyrenew", flaky_worker)
    try:
        orig_token = flaky_client.capability_token
        clock["now"] = float(base_now + 860)  # inside 60s margin, but old token not yet expired
        res = await flaky_client.invoke("sync", {})
        assert res["ok"] is True
        assert flaky_client.capability_token == orig_token
        assert res["token"] == orig_token
    finally:
        await supervisor.stop_all()


async def test_conformance_stops_t1_subprocess_when_host_load_raises(tmp_path: Path) -> None:
    """#2 required 插件导致 host.load 抛 ActivationError 时，conformance 必须清理由 dep 启动的 T1 子进程。"""
    from wharttest_contracts import PluginManifest
    from wharttest_kernel import Plugin, PluginLoader, run_plugin_conformance

    t1_dir = tmp_path / "dep_t1"
    t1_dir.mkdir()
    (t1_dir / "wharttest.plugin.yaml").write_text(
        """manifestVersion: 1
id: com.acme.conft1
name: Conformance T1 Dep
version: 1.0.0
apiVersion: "1.x"
kind: integration
tier: T1
distribution: source
source:
  repo: https://github.com/acme/conft1
  ref: v1.0.0
  lockfile: uv.lock
  build: python
  license: Apache-2.0
  checksum: sha256:0000000000000000000000000000000000000000000000000000000000000000
provides:
  - t1.dep.service
entry:
  command: ["python", "-u", "worker.py"]
data:
  class: none
""",
        encoding="utf-8",
    )
    (t1_dir / "worker.py").write_text(WORKER_SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
    dep_plugin = PluginLoader().load_from_directory(t1_dir)

    async def _fail_required(_ctx: Any, _cfg: dict[str, Any]) -> None:
        raise RuntimeError("boom in required plugin")

    bad_required = Plugin(
        manifest=PluginManifest(
            id="com.acme.badreq",
            name="Bad Required",
            version="1.0.0",
            tier="T0",
            kind="module",
            required=True,
        ),
        setup=_fail_required,
    )

    spawned: list[Any] = []
    orig_spawn = T1Supervisor.spawn_stdio_worker

    async def _track_spawn(self: T1Supervisor, *args: Any, **kwargs: Any) -> Any:
        client = await orig_spawn(self, *args, **kwargs)
        spawned.append(client)
        return client

    from wharttest_kernel import KernelError

    T1Supervisor.spawn_stdio_worker = _track_spawn  # type: ignore[method-assign]
    try:
        with pytest.raises(KernelError):
            await run_plugin_conformance(bad_required, dependency_plugins=[dep_plugin])
    finally:
        T1Supervisor.spawn_stdio_worker = orig_spawn  # type: ignore[method-assign]

    assert len(spawned) == 1
    assert spawned[0].process.returncode is not None, "ActivationError 退出后不得泄漏 T1 子进程"
