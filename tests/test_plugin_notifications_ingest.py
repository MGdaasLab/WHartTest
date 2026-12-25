"""插件事件接入（``plugin_notifications``）回归（NOTIFICATIONS.md §11）。

直接驱动 ``rt.plugin_notifications``：host / supervisor client 用最小假对象顶替
（``SimpleNamespace`` + ``monkeypatch``，用完自动还原），清单从真实 bundled-plugins 读出
并按契约模型解析（顺带验证清单声明本身合法）；项目与成员用身份服务的现成接口建。
全程内存模式（conftest 已设 ``WHARTTEST_MEMORY_ONLY=1``、免登录管理员），不碰 PG。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from httpx import ASGITransport, AsyncClient
from wharttest_contracts import (
    JsonRpcErrorCode,
    PluginManifest,
    ProjectCreateRequest,
    ProjectMemberAddRequest,
    ServiceError,
)
from wharttest_kernel import T1RpcError
from wharttest_server import create_app
from wharttest_server import plugin_notifications as ingest_module
from wharttest_server.plugin_notifications import POLL_INTERVAL_ENV, poll_interval
from wharttest_services.notifications import catalog as catalog_registry
from wharttest_services.notifications.catalog import (
    catalog_payload,
    event_spec,
    specs_from_manifest,
    unregister_plugin_events,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
API_TESTING_ID = "com.wharttest.api-testing"
TEST_CASES_ID = "com.wharttest.test-cases"
ADMIN_ID = "u-admin"


@pytest.fixture(autouse=True)
def _catalog_registry_guard() -> Iterator[None]:
    """事件目录是模块级全局登记表：用例前后快照 / 原样还原。

    往外不漏：reconcile() 登记的真实插件 id 在用例结束后抹掉，无论用例成败；
    也不放大别人的污染：还原到「本用例开始前」的状态，别的文件漏进来的登记不归这里清理。
    """
    with catalog_registry._REGISTRY_LOCK:
        saved = dict(catalog_registry._PLUGIN_EVENTS)
    yield
    with catalog_registry._REGISTRY_LOCK:
        catalog_registry._PLUGIN_EVENTS.clear()
        catalog_registry._PLUGIN_EVENTS.update(saved)
        catalog_registry._rebuild_events_by_key()


def _manifest(plugin_dir: str) -> PluginManifest:
    path = REPO_ROOT / "bundled-plugins" / plugin_dir / "wharttest.plugin.yaml"
    return PluginManifest.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


async def _noop_call(
    method: str, params: dict[str, Any] | None = None, *, timeout: float = 5.0
) -> dict[str, Any]:
    return {"events": [], "dropped": 0}


@pytest.fixture
async def env(monkeypatch: pytest.MonkeyPatch) -> Any:
    app = create_app()
    rt = app.state.runtime
    # 默认给 api-testing 一个在册 client：handle 直调的用例大多需要它（client 缺失时整批丢弃）；
    # client_missing 用例显式删掉，tick 用例按需覆盖。
    rt.supervisor.clients[API_TESTING_ID] = SimpleNamespace(
        tenant="t-1", supports_method=lambda method: True, busy=False, call=_noop_call
    )
    # 链接里的 slug 取自 composition；本文件的 host 是最小假对象、建不出 composition，默认按「composition
    # 里没有这个页面」走清单 path 推导（内置插件的 slug 就等于它）。要验 composition slug 的用例自行覆盖。
    monkeypatch.setattr(rt, "project_plugin_page_slugs", lambda **_kwargs: {})
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield SimpleNamespace(app=app, rt=rt, client=client)
    # 手动放进 supervisor.clients 的假 client 一并收掉（app 本身按用例丢弃，这里是显式化）；
    # 事件目录的全局兜底由 _catalog_registry_guard 负责，这里 stop 只是让本运行时自己先注销。
    rt.supervisor.clients.pop(API_TESTING_ID, None)
    await rt.plugin_notifications.stop()
    unregister_plugin_events(API_TESTING_ID)
    unregister_plugin_events(TEST_CASES_ID)


def _install_host(
    monkeypatch: pytest.MonkeyPatch,
    rt: Any,
    manifests: dict[str, PluginManifest],
    *,
    states: dict[str, str] | None = None,
) -> None:
    entries = [
        SimpleNamespace(
            id=plugin_id,
            state=(states or {}).get(plugin_id, "active"),
            manifest=manifest,
        )
        for plugin_id, manifest in manifests.items()
    ]
    monkeypatch.setattr(rt, "host", SimpleNamespace(entries=entries), raising=False)


def _install_client(
    rt: Any,
    plugin_id: str,
    *,
    response: dict[str, Any] | None = None,
    error: Exception | None = None,
    busy: bool = False,
    supports: bool = True,
    tenant: str = "t-1",
) -> list[tuple[str, Any]]:
    calls: list[tuple[str, Any]] = []

    async def _call(
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 5.0,
        wait_for_lock: bool = True,
    ) -> dict[str, Any]:
        calls.append((method, params))
        if error is not None:
            raise error
        return response if response is not None else {"events": [], "dropped": 0}

    rt.supervisor.clients[plugin_id] = SimpleNamespace(
        tenant=tenant,
        supports_method=lambda method: supports,
        busy=busy,
        call=_call,
    )
    return calls


def _install_scope_fakes(
    monkeypatch: pytest.MonkeyPatch,
    rt: Any,
    *,
    project_scoped: bool,
    deny: bool = False,
) -> None:
    """项目级 / 平台级与放行 / 拒绝用受控假实现固定下来（真实运行时没有已安装的项目级插件）。"""
    monkeypatch.setattr(
        rt,
        "is_project_scoped_plugin",
        lambda plugin_id, *, tenant_id=None, overrides=None: project_scoped,
        raising=False,
    )

    def _check(
        plugin_id: str,
        *,
        method: str = "GET",
        project_id: str | None = None,
        nav_overrides: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        if deny:
            raise ServiceError("plugin_denied_by_project", "插件未授权", http_status=403)

    monkeypatch.setattr(rt, "check_project_plugin_access", _check, raising=False)


def _event(**overrides: Any) -> dict[str, Any]:
    event: dict[str, Any] = {
        "event": "run.finished",
        "instanceKey": "run:RUN-1",
        "projectId": "",
        "actorId": ADMIN_ID,
        "targetId": "r-1024",
        "targetName": "回归冒烟",
        "linkQuery": "?run=RUN-1",
        # "undeclared" 不在清单声明里，宿主要把它丢掉。
        "facts": {"status": "failed", "passed": "3", "undeclared": "x"},
    }
    event.update(overrides)
    return event


async def _inbox(client: AsyncClient, **params: Any) -> dict[str, Any]:
    resp = await client.get("/api/v1/notifications/me", params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _make_project(rt: Any, key: str, *, archived: bool = False) -> str:
    rt.core.identity.create_project(ProjectCreateRequest(name=key, key=key))
    if archived:
        rt.core.identity.archive_project(key)
    return key


# ---------------------------------------------------------------------------
# (a) 合法事件被接受并进管理员收件箱
# ---------------------------------------------------------------------------


async def test_valid_event_is_admitted_and_reaches_admin_inbox(env: Any, monkeypatch: Any) -> None:
    _install_host(monkeypatch, env.rt, {API_TESTING_ID: _manifest("api-testing")})
    _install_scope_fakes(monkeypatch, env.rt, project_scoped=True, deny=False)
    project_id = _make_project(env.rt, "proj-ingest-a")
    ingestor = env.rt.plugin_notifications
    # 生产流程里 tick() 先对齐事件目录再拉取；这里同样先 reconcile，让事件键进目录。
    ingestor.reconcile()

    result = await ingestor.handle(
        API_TESTING_ID, {"events": [_event(projectId=project_id)], "dropped": 0}
    )
    assert result == {"accepted": 1, "rejected": 0}

    inbox = await _inbox(env.client)
    assert inbox["total"] == 1
    item = inbox["items"][0]
    assert item["event"] == f"{API_TESTING_ID}/run.finished"
    assert item["link"] == f"/app/projects/{project_id}/p/api-testing?run=RUN-1"
    assert item["payload"]["origin"] == "personal"
    assert item["payload"]["pluginId"] == API_TESTING_ID
    assert item["title"] == "执行结束：回归冒烟"
    # 正文按声明的中英事实标签渲染，没声明的 "undeclared" 不出现。
    assert "状态：failed" in item["body"]
    assert item["payload"]["facts"] == {"status": "failed", "passed": "3"}


# ---------------------------------------------------------------------------
# (b2) 链接：只落到插件页面本身 + 查询串（NOTIFICATIONS.md §11.3 第 6 条）
# ---------------------------------------------------------------------------


async def _admit_one(
    env: Any,
    monkeypatch: Any,
    *,
    project_scoped: bool,
    event: dict[str, Any],
    manifest: PluginManifest | None = None,
) -> dict[str, Any]:
    """过闸入箱，按实例键取回收件箱里的那一条（默认流转发给发起人，即免登录管理员）。"""
    _install_host(monkeypatch, env.rt, {API_TESTING_ID: manifest or _manifest("api-testing")})
    _install_scope_fakes(monkeypatch, env.rt, project_scoped=project_scoped)
    ingestor = env.rt.plugin_notifications
    ingestor.reconcile()
    result = await ingestor.handle(API_TESTING_ID, {"events": [event], "dropped": 0})
    assert result == {"accepted": 1, "rejected": 0}, ingestor.rejected
    instance_key = f"{API_TESTING_ID}/run.finished:{event['instanceKey']}"
    inbox = await _inbox(env.client)
    return next(item for item in inbox["items"] if item["payload"]["instanceKey"] == instance_key)


def _with_link(manifest: PluginManifest, link: str) -> PluginManifest:
    next(e for e in manifest.notifications.events if e.key == "run.finished").link = link
    return manifest


async def test_project_link_is_page_route_with_composition_slug(
    env: Any, monkeypatch: Any
) -> None:
    """项目级链接是 /app/projects/<projectId>/p/<slug>：slug 取 composition，不按清单 path 的末段猜。"""
    project_id = _make_project(env.rt, "proj-link-slug")
    asked: list[str] = []

    def _slugs(*, project_id: str, nav_overrides: Any) -> dict[str, str]:
        asked.append(project_id)
        # 显式 slug / 撞名改写后的值，与清单 path（/api-testing）的末段不同。
        return {"com.wharttest.api-testing.page": "acme-api-testing"}

    monkeypatch.setattr(env.rt, "project_plugin_page_slugs", _slugs)
    item = await _admit_one(
        env, monkeypatch, project_scoped=True, event=_event(projectId=project_id)
    )
    assert item["link"] == f"/app/projects/{project_id}/p/acme-api-testing?run=RUN-1"
    assert asked == [project_id]


async def test_project_link_falls_back_to_manifest_path_without_composition(
    env: Any, monkeypatch: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """composition 里没有这个页面、或构建不出来：按清单 path 推导 slug，通知本体照发。"""
    project_id = _make_project(env.rt, "proj-link-fallback")
    # 页面不在 composition 里（夹具默认回空表）：静默降级。
    item = await _admit_one(
        env,
        monkeypatch,
        project_scoped=True,
        event=_event(instanceKey="run:r-1", projectId=project_id),
    )
    assert item["link"] == f"/app/projects/{project_id}/p/api-testing?run=RUN-1"

    # 构建 composition 时出错：只告警，不丢通知。
    def _boom(**_kwargs: Any) -> dict[str, str]:
        raise RuntimeError("composition 炸了")

    monkeypatch.setattr(env.rt, "project_plugin_page_slugs", _boom)
    with caplog.at_level(logging.WARNING, logger="wharttest_server.plugin_notifications"):
        item = await _admit_one(
            env,
            monkeypatch,
            project_scoped=True,
            event=_event(instanceKey="run:r-2", projectId=project_id),
        )
    assert item["link"] == f"/app/projects/{project_id}/p/api-testing?run=RUN-1"
    assert any("slug 解析失败" in record.getMessage() for record in caplog.records)


async def test_event_without_link_has_no_link(env: Any, monkeypatch: Any) -> None:
    """没声明 link 的事件没有跳转：不能拼出 /app/projects/<projectId>、/app 这类不可路由的地址。"""
    manifest = _with_link(_manifest("api-testing"), "")
    project_id = _make_project(env.rt, "proj-link-none")
    item = await _admit_one(
        env,
        monkeypatch,
        project_scoped=True,
        manifest=manifest,
        event=_event(instanceKey="run:r-1", projectId=project_id),
    )
    assert item["link"] == ""
    item = await _admit_one(
        env, monkeypatch, project_scoped=False, manifest=manifest, event=_event(instanceKey="run:r-2")
    )
    assert item["link"] == ""


async def test_subpath_link_lands_on_page_root(env: Any, monkeypatch: Any) -> None:
    """link 写成页面下的子路径：前端没有插件内子路由，只落到页面根（两种作用域一致）。"""
    manifest = _with_link(_manifest("api-testing"), "/api-testing/runs")
    project_id = _make_project(env.rt, "proj-link-subpath")
    item = await _admit_one(
        env,
        monkeypatch,
        project_scoped=True,
        manifest=manifest,
        event=_event(projectId=project_id),
    )
    assert item["link"] == f"/app/projects/{project_id}/p/api-testing?run=RUN-1"
    item = await _admit_one(
        env, monkeypatch, project_scoped=False, manifest=manifest, event=_event(instanceKey="run:r-2")
    )
    assert item["link"] == "/app/api-testing?run=RUN-1"


async def test_platform_link_is_page_route_plus_query(env: Any, monkeypatch: Any) -> None:
    item = await _admit_one(env, monkeypatch, project_scoped=False, event=_event(linkQuery=""))
    assert item["link"] == "/app/api-testing"
    item = await _admit_one(
        env, monkeypatch, project_scoped=False, event=_event(instanceKey="run:r-2")
    )
    assert item["link"] == "/app/api-testing?run=RUN-1"


async def test_anchor_link_query_never_enters_link(env: Any, monkeypatch: Any) -> None:
    """`#/…` 会被前端当成 hash 路由解析：锚点不进链接，插件不能借它把人带到别的站内页面。"""
    project_id = _make_project(env.rt, "proj-link-anchor")
    for index, anchor in enumerate(("#/app/settings/users", "#run")):
        item = await _admit_one(
            env,
            monkeypatch,
            project_scoped=True,
            event=_event(
                instanceKey=f"run:p{index}", projectId=project_id, linkQuery=anchor
            ),
        )
        assert item["link"] == f"/app/projects/{project_id}/p/api-testing"
        item = await _admit_one(
            env,
            monkeypatch,
            project_scoped=False,
            event=_event(instanceKey=f"run:s{index}", linkQuery=anchor),
        )
        assert item["link"] == "/app/api-testing"


# ---------------------------------------------------------------------------
# (b) 逐条拒绝并按原因计数，收件箱不变
# ---------------------------------------------------------------------------


async def _total(env: Any) -> int:
    return int((await _inbox(env.client))["total"])


async def test_rejects_undeclared_event(env: Any, monkeypatch: Any) -> None:
    _install_host(monkeypatch, env.rt, {API_TESTING_ID: _manifest("api-testing")})
    _install_scope_fakes(monkeypatch, env.rt, project_scoped=False)
    before = await _total(env)

    result = await env.rt.plugin_notifications.handle(
        API_TESTING_ID,
        {"events": [_event(event="run.crashed", linkQuery="")], "dropped": 0},
    )
    assert result == {"accepted": 0, "rejected": 1}
    assert env.rt.plugin_notifications.rejected["undeclared_event"] == 1
    assert await _total(env) == before


async def test_rejects_project_required_for_project_scoped_plugin(
    env: Any, monkeypatch: Any
) -> None:
    _install_host(monkeypatch, env.rt, {API_TESTING_ID: _manifest("api-testing")})
    _install_scope_fakes(monkeypatch, env.rt, project_scoped=True)

    result = await env.rt.plugin_notifications.handle(
        API_TESTING_ID, {"events": [_event(projectId="")], "dropped": 0}
    )
    assert result == {"accepted": 0, "rejected": 1}
    assert env.rt.plugin_notifications.rejected["project_required"] == 1


async def test_rejects_project_unavailable_for_missing_or_archived_project(
    env: Any, monkeypatch: Any
) -> None:
    _install_host(monkeypatch, env.rt, {API_TESTING_ID: _manifest("api-testing")})
    _install_scope_fakes(monkeypatch, env.rt, project_scoped=True)
    ingestor = env.rt.plugin_notifications

    result = await ingestor.handle(
        API_TESTING_ID, {"events": [_event(projectId="proj-ghost")], "dropped": 0}
    )
    assert result == {"accepted": 0, "rejected": 1}
    assert ingestor.rejected["project_unavailable"] == 1

    archived = _make_project(env.rt, "proj-archived", archived=True)
    result = await ingestor.handle(
        API_TESTING_ID, {"events": [_event(projectId=archived)], "dropped": 0}
    )
    assert result == {"accepted": 0, "rejected": 1}
    assert ingestor.rejected["project_unavailable"] == 2


async def test_rejects_project_plugin_denied(env: Any, monkeypatch: Any) -> None:
    _install_host(monkeypatch, env.rt, {API_TESTING_ID: _manifest("api-testing")})
    _install_scope_fakes(monkeypatch, env.rt, project_scoped=True, deny=True)
    project_id = _make_project(env.rt, "proj-denied")

    result = await env.rt.plugin_notifications.handle(
        API_TESTING_ID, {"events": [_event(projectId=project_id)], "dropped": 0}
    )
    assert result == {"accepted": 0, "rejected": 1}
    assert env.rt.plugin_notifications.rejected["project_plugin_denied"] == 1


async def test_rejects_unknown_or_disabled_actor(env: Any, monkeypatch: Any) -> None:
    _install_host(monkeypatch, env.rt, {API_TESTING_ID: _manifest("api-testing")})
    _install_scope_fakes(monkeypatch, env.rt, project_scoped=False)
    ingestor = env.rt.plugin_notifications

    result = await ingestor.handle(
        API_TESTING_ID, {"events": [_event(actorId="u-ghost", linkQuery="")], "dropped": 0}
    )
    assert result == {"accepted": 0, "rejected": 1}
    assert ingestor.rejected["actor_unknown"] == 1

    # 已停用的成员同样拒绝（测试线程上直接造一条停用用户）。
    env.rt.core.identity._users["u-suspended"] = {
        "id": "u-suspended",
        "tenantId": "t-1",
        "status": "disabled",
        "displayName": "停用成员",
    }
    result = await ingestor.handle(
        API_TESTING_ID, {"events": [_event(actorId="u-suspended", linkQuery="")], "dropped": 0}
    )
    assert result == {"accepted": 0, "rejected": 1}
    assert ingestor.rejected["actor_unknown"] == 2


async def test_rejects_inactive_plugin(env: Any, monkeypatch: Any) -> None:
    manifest = _manifest("api-testing")
    _install_scope_fakes(monkeypatch, env.rt, project_scoped=False)
    ingestor = env.rt.plugin_notifications

    # 插件条目存在但不是 active。
    _install_host(
        monkeypatch, env.rt, {API_TESTING_ID: manifest}, states={API_TESTING_ID: "stopped"}
    )
    result = await ingestor.handle(
        API_TESTING_ID, {"events": [_event(linkQuery="")], "dropped": 0}
    )
    assert result == {"accepted": 0, "rejected": 1}
    assert ingestor.rejected["plugin_inactive"] == 1

    # host 里根本没有这个插件。
    _install_host(monkeypatch, env.rt, {})
    result = await ingestor.handle(
        API_TESTING_ID, {"events": [_event(linkQuery="")], "dropped": 0}
    )
    assert result == {"accepted": 0, "rejected": 1}
    assert ingestor.rejected["plugin_inactive"] == 2


async def test_admit_error_counts_gate_error_and_continues(env: Any, monkeypatch: Any) -> None:
    """闸内未预期异常只丢弃当前这条并留痕，同批剩余事件照常入箱。"""
    _install_host(monkeypatch, env.rt, {API_TESTING_ID: _manifest("api-testing")})
    _install_scope_fakes(monkeypatch, env.rt, project_scoped=False)
    ingestor = env.rt.plugin_notifications
    ingestor.reconcile()
    real_admit = ingestor._admit
    calls = {"n": 0}

    def _flaky_admit(plugin_id: str, item: Any, *, tenant_id: str, nav_overrides: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("闸内炸一下")
        return real_admit(plugin_id, item, tenant_id=tenant_id, nav_overrides=nav_overrides)

    monkeypatch.setattr(ingestor, "_admit", _flaky_admit)
    result = await ingestor.handle(
        API_TESTING_ID,
        {
            "events": [
                _event(instanceKey="run:r-1", linkQuery=""),
                _event(instanceKey="run:r-2", linkQuery=""),
            ],
            "dropped": 0,
        },
    )
    assert result == {"accepted": 1, "rejected": 1}
    assert ingestor.rejected["gate_error"] == 1
    assert (await _inbox(env.client))["total"] == 1


async def test_non_default_tenant_worker_reaches_its_tenant_inbox(
    env: Any, monkeypatch: Any
) -> None:
    """非默认租户（t-2）的 worker 上报本租户项目事件：走真实作用域 / 授权链路入闸。

    闸内的身份服务调用（项目归属、项目策略、授权复核）以 worker 的租户为准——轮询任务
    没有请求上下文，current_tenant_id 恒回落默认租户；闸跑完后必须恢复原值。
    """
    rt = env.rt
    identity = rt.core.identity
    manifest = _manifest("api-testing")
    _install_host(monkeypatch, rt, {API_TESTING_ID: manifest})
    # 内存模式注册表里没有预置插件：放一个带真实清单的条目（随用例丢弃），
    # 让真实的作用域判定（client.scope: project）与项目策略授权链路跑通。
    rt.registry[API_TESTING_ID] = SimpleNamespace(manifest=manifest)
    rt.supervisor.clients[API_TESTING_ID] = SimpleNamespace(
        tenant="t-2", supports_method=lambda method: True, busy=False, call=_noop_call
    )

    # t-2 的成员与项目：真实模型 + 真实服务调用（测试线程上临时切租户，用完还原）。
    identity._users["u-t2"] = {
        "id": "u-t2",
        "tenantId": "t-2",
        "email": "t2@example.com",
        "displayName": "乙租户成员",
        "role": "member",
        "status": "active",
    }
    saved_tenant = identity.current_tenant_id
    identity.current_tenant_id = "t-2"
    try:
        created = identity.create_project(
            ProjectCreateRequest(
                name="乙租户项目",
                key="proj-t2",
                members=[ProjectMemberAddRequest(name="乙租户成员")],
            )
        )
        assert created.tenant_id == "t-2"
        identity.update_project_plugin_rule("proj-t2", API_TESTING_ID, enabled=True)
    finally:
        identity.current_tenant_id = saved_tenant
    assert identity.current_tenant_id == "t-1", "测试自身的租户切换也要还原"

    ingestor = rt.plugin_notifications
    ingestor.reconcile()
    result = await ingestor.handle(
        API_TESTING_ID,
        {"events": [_event(projectId="proj-t2", actorId="u-t2")], "dropped": 0},
    )
    assert result == {"accepted": 1, "rejected": 0}, ingestor.rejected
    assert identity.current_tenant_id == "t-1", "闸跑完后身份服务的当前租户要恢复原值"

    service = rt.core.notifications
    inbox = await service.inbox_async(tenant_id="t-2", user_id="u-t2")
    assert inbox["total"] == 1, "事件要进 t-2 发起人的收件箱"
    item = inbox["items"][0]
    assert item["event"] == f"{API_TESTING_ID}/run.finished"
    assert item["payload"]["projectId"] == "proj-t2"
    assert item["link"] == "/app/projects/proj-t2/p/api-testing?run=RUN-1"
    # 默认租户的收件箱不受影响。
    own = await service.inbox_async(tenant_id="t-1", user_id=ADMIN_ID)
    assert own["total"] == 0


async def test_rejects_project_of_other_tenant(env: Any, monkeypatch: Any) -> None:
    """项目必须属于本租户：跨租户 projectId 两种造法都按 project_unavailable 拒绝。"""
    _install_host(monkeypatch, env.rt, {API_TESTING_ID: _manifest("api-testing")})
    _install_scope_fakes(monkeypatch, env.rt, project_scoped=True)
    ingestor = env.rt.plugin_notifications
    cross = SimpleNamespace(id="proj-t9", tenant_id="t-9", name="别租户项目", status="active")

    # 造法一：放进身份服务的项目表——真实 get_project 按租户隔离（404）拒绝。
    env.rt.core.identity._projects["proj-t9"] = cross
    result = await ingestor.handle(
        API_TESTING_ID, {"events": [_event(projectId="proj-t9")], "dropped": 0}
    )
    assert result == {"accepted": 0, "rejected": 1}
    assert ingestor.rejected["project_unavailable"] == 1
    del env.rt.core.identity._projects["proj-t9"]

    # 造法二：让 get_project 返回跨租户项目（纵深防御层）——闸内的租户复核兜底拒绝。
    monkeypatch.setattr(
        env.rt.core.identity, "get_project", lambda *args, **kwargs: cross, raising=False
    )
    result = await ingestor.handle(
        API_TESTING_ID, {"events": [_event(projectId="proj-t9")], "dropped": 0}
    )
    assert result == {"accepted": 0, "rejected": 1}
    assert ingestor.rejected["project_unavailable"] == 2


async def test_missing_client_drops_whole_batch(env: Any, monkeypatch: Any) -> None:
    """拉取与处理之间 client 消失：整批按 client_missing 丢弃，不回退默认租户。"""
    _install_host(monkeypatch, env.rt, {API_TESTING_ID: _manifest("api-testing")})
    _install_scope_fakes(monkeypatch, env.rt, project_scoped=True)
    del env.rt.supervisor.clients[API_TESTING_ID]
    result = await env.rt.plugin_notifications.handle(
        API_TESTING_ID, {"events": [_event(projectId="proj-x")], "dropped": 0}
    )
    assert result == {"accepted": 0, "rejected": 1}
    assert env.rt.plugin_notifications.rejected["client_missing"] == 1


async def test_rejects_project_id_for_platform_scoped_plugin(env: Any, monkeypatch: Any) -> None:
    _install_host(monkeypatch, env.rt, {API_TESTING_ID: _manifest("api-testing")})
    _install_scope_fakes(monkeypatch, env.rt, project_scoped=False)
    project_id = _make_project(env.rt, "proj-unexpected")

    result = await env.rt.plugin_notifications.handle(
        API_TESTING_ID, {"events": [_event(projectId=project_id)], "dropped": 0}
    )
    assert result == {"accepted": 0, "rejected": 1}
    assert env.rt.plugin_notifications.rejected["project_unexpected"] == 1


# ---------------------------------------------------------------------------
# (c) 清洗与整批校验
# ---------------------------------------------------------------------------


async def test_cleans_facts_and_truncates_values(env: Any, monkeypatch: Any) -> None:
    _install_host(monkeypatch, env.rt, {API_TESTING_ID: _manifest("api-testing")})
    _install_scope_fakes(monkeypatch, env.rt, project_scoped=False)
    ingestor = env.rt.plugin_notifications
    ingestor.reconcile()

    result = await ingestor.handle(
        API_TESTING_ID,
        {
            "events": [
                _event(
                    linkQuery="",
                    targetName="  多  行\t文本\n混合  ",
                    facts={"status": "a\nb\tc  d", "passed": "x" * 200},
                )
            ],
            "dropped": 0,
        },
    )
    assert result == {"accepted": 1, "rejected": 0}
    item = (await _inbox(env.client))["items"][0]
    # 清洗后的对象名进标题；收件箱行的 target 字段是收件人显示名，不是事件对象名。
    # 清洗语义是「先删控制字符、再把 ASCII 空白压成单空格」：\t / \n 不产生词边界。
    assert item["title"] == "执行结束：多 行文本混合"
    assert item["payload"]["facts"]["status"] == "abc d"
    assert len(item["payload"]["facts"]["passed"]) == 120


async def test_rejects_link_outside_plugin_page_routes(env: Any, monkeypatch: Any) -> None:
    """事件 link 必须落在本插件自己的页面路由上（契约层与接入闸各校验一次）。

    这里把已加载清单对象的事件 link 改成别家路径（绕过契约校验），宿主闸要按
    link_outside_plugin 兜底拒绝。
    """
    _install_scope_fakes(monkeypatch, env.rt, project_scoped=False)
    manifest = _manifest("api-testing")
    # The plugin declares more than one event now; target the one this test dispatches instead
    # of assuming it is the first entry.
    event = next(e for e in manifest.notifications.events if e.key == "run.finished")
    event.link = "/elsewhere"
    _install_host(monkeypatch, env.rt, {API_TESTING_ID: manifest})
    ingestor = env.rt.plugin_notifications
    before = await _total(env)

    result = await ingestor.handle(
        API_TESTING_ID, {"events": [_event(linkQuery="")], "dropped": 0}
    )
    assert result == {"accepted": 0, "rejected": 1}
    assert ingestor.rejected["link_outside_plugin"] == 1
    assert await _total(env) == before


async def test_invalid_link_query_drops_whole_batch(env: Any, monkeypatch: Any) -> None:
    _install_host(monkeypatch, env.rt, {API_TESTING_ID: _manifest("api-testing")})
    _install_scope_fakes(monkeypatch, env.rt, project_scoped=False)
    before = await _total(env)

    result = await env.rt.plugin_notifications.handle(
        API_TESTING_ID,
        # linkQuery 只允许查询串 / 锚点；带路径的值在契约层就拒，整批按 invalid_batch 丢弃。
        {"events": [_event(linkQuery="/evil?x=1")], "dropped": 0},
    )
    assert result == {"accepted": 0, "rejected": 1}
    assert env.rt.plugin_notifications.rejected["invalid_batch"] == 1
    assert await _total(env) == before


# ---------------------------------------------------------------------------
# (d) 幂等在通知服务：同一 instanceKey 交两次收件箱只有一条
# ---------------------------------------------------------------------------


async def test_duplicate_instance_key_is_not_delivered_twice(env: Any, monkeypatch: Any) -> None:
    _install_host(monkeypatch, env.rt, {API_TESTING_ID: _manifest("api-testing")})
    _install_scope_fakes(monkeypatch, env.rt, project_scoped=True)
    project_id = _make_project(env.rt, "proj-idem")
    ingestor = env.rt.plugin_notifications
    ingestor.reconcile()
    batch = {"events": [_event(projectId=project_id)], "dropped": 0}

    first = await ingestor.handle(API_TESTING_ID, batch)
    second = await ingestor.handle(API_TESTING_ID, batch)
    assert first == {"accepted": 1, "rejected": 0}
    assert second == {"accepted": 1, "rejected": 0}
    assert (await _inbox(env.client))["total"] == 1


# ---------------------------------------------------------------------------
# (e) 批量上限与限频：单批 100 条封顶（契约层整批拒），300 条/分钟跨批累计
# ---------------------------------------------------------------------------


async def test_batch_over_100_events_is_rejected_wholesale(env: Any, monkeypatch: Any) -> None:
    """应答里 events 超过契约上限（100 条）：整批按 invalid_batch 丢弃，收件箱不变。"""
    _install_host(monkeypatch, env.rt, {API_TESTING_ID: _manifest("api-testing")})
    _install_scope_fakes(monkeypatch, env.rt, project_scoped=False)
    ingestor = env.rt.plugin_notifications
    before = await _total(env)
    events = [_event(instanceKey=f"run:r-{index}", linkQuery="") for index in range(101)]

    result = await ingestor.handle(API_TESTING_ID, {"events": events, "dropped": 0})
    assert result == {"accepted": 0, "rejected": 1}
    assert ingestor.rejected["invalid_batch"] == 1
    assert await _total(env) == before


async def test_rate_limit_drops_events_beyond_300_per_minute(env: Any, monkeypatch: Any) -> None:
    """单批最多 100 条（契约层），限频是跨批累计：三批 100 条后窗口满，再来的按 rate_limited 丢弃。"""
    _install_host(monkeypatch, env.rt, {API_TESTING_ID: _manifest("api-testing")})
    _install_scope_fakes(monkeypatch, env.rt, project_scoped=False)
    ingestor = env.rt.plugin_notifications
    ingestor.reconcile()
    for batch_index in range(3):
        events = [
            _event(instanceKey=f"run:r-{batch_index * 100 + index}", linkQuery="")
            for index in range(100)
        ]
        result = await ingestor.handle(API_TESTING_ID, {"events": events, "dropped": 0})
        assert result == {"accepted": 100, "rejected": 0}, batch_index

    # 同一分钟里窗口已满：再来一条也按 rate_limited 丢弃。
    follow = await ingestor.handle(
        API_TESTING_ID, {"events": [_event(instanceKey="run:r-follow", linkQuery="")], "dropped": 0}
    )
    assert follow == {"accepted": 0, "rejected": 1}
    assert ingestor.rejected["rate_limited"] == 1


# ---------------------------------------------------------------------------
# (f) reconcile：事件目录随 worker 生命周期对齐
# ---------------------------------------------------------------------------


async def test_reconcile_registers_and_unregisters_with_host_entries(
    env: Any, monkeypatch: Any
) -> None:
    _install_host(
        monkeypatch,
        env.rt,
        {API_TESTING_ID: _manifest("api-testing"), TEST_CASES_ID: _manifest("test-cases")},
    )
    ingestor = env.rt.plugin_notifications
    ingestor.reconcile()

    assert event_spec(f"{API_TESTING_ID}/run.finished") is not None
    assert event_spec(f"{TEST_CASES_ID}/cases.generated") is not None
    payload = catalog_payload()
    groups = {group["key"]: group for group in payload["groups"]}
    assert f"plugin:{API_TESTING_ID}" in groups
    assert groups[f"plugin:{API_TESTING_ID}"]["label"]["zh"] == "接口测试"

    # 声明没变不重复登记：给真登记包一层计数，再 reconcile 一轮必须零调用。
    calls: list[str] = []
    real_register = ingest_module.register_plugin_events

    def _counting_register(plugin_id: str, plugin_name: str, specs: Any) -> None:
        calls.append(plugin_id)
        real_register(plugin_id, plugin_name, specs)

    monkeypatch.setattr(ingest_module, "register_plugin_events", _counting_register)
    ingestor.reconcile()
    assert calls == []

    # 插件停用后事件从目录里消失（引用它的规则与订阅不在这里管）；还在服役的照常保留。
    monkeypatch.setattr(
        env.rt,
        "host",
        SimpleNamespace(
            entries=[
                SimpleNamespace(id=API_TESTING_ID, state="stopped", manifest=_manifest("api-testing")),
                SimpleNamespace(id=TEST_CASES_ID, state="active", manifest=_manifest("test-cases")),
            ]
        ),
        raising=False,
    )
    ingestor.reconcile()
    # 注销宽限（WHTEST-940）：停用一拍只记缺席，第二拍才真正注销。
    assert event_spec(f"{API_TESTING_ID}/run.finished") is not None
    ingestor.reconcile()
    assert event_spec(f"{API_TESTING_ID}/run.finished") is None
    assert event_spec(f"{TEST_CASES_ID}/cases.generated") is not None
    assert ingestor.registered_plugin_ids == (TEST_CASES_ID,)


async def test_reconcile_uses_nav_slot_label_en_for_group_label(
    env: Any, monkeypatch: Any
) -> None:
    """英文界面下分组名用导航槽位的 data.labelEn；没有就回退中文名。"""
    _install_host(monkeypatch, env.rt, {API_TESTING_ID: _manifest("api-testing")})
    ingestor = env.rt.plugin_notifications
    ingestor.reconcile()

    payload = catalog_payload()
    # next 带默认值：登记失败（如目录被占满）时给出可读断言，而不是协程里的 StopIteration
    # 被 Python 包成难懂的 RuntimeError。
    group = next((g for g in payload["groups"] if g["key"] == f"plugin:{API_TESTING_ID}"), None)
    assert group is not None, f"插件分组 plugin:{API_TESTING_ID} 未登记进目录"
    assert group["label"]["zh"] == "接口测试"
    assert group["label"]["en"] == "API Testing"


async def test_reconcile_reregisters_when_english_name_changes(
    env: Any, monkeypatch: Any
) -> None:
    """槽位里的 labelEn 改了（哪怕声明没变）也要重新登记。"""
    manifest = _manifest("api-testing")
    _install_host(monkeypatch, env.rt, {API_TESTING_ID: manifest})
    ingestor = env.rt.plugin_notifications
    ingestor.reconcile()

    calls: list[str] = []
    real_register = ingest_module.register_plugin_events

    def _counting_register(
        plugin_id: str, plugin_name: str, specs: Any, *, plugin_name_en: str = ""
    ) -> None:
        calls.append(plugin_name_en)
        real_register(plugin_id, plugin_name, specs, plugin_name_en=plugin_name_en)

    monkeypatch.setattr(ingest_module, "register_plugin_events", _counting_register)
    nav_slot = next(
        (
            slot
            for slot in manifest.client.slots
            if str(slot.contract).split("@", 1)[0] in ("project.nav.item", "nav.item")
        ),
        None,
    )
    assert nav_slot is not None, "清单里没有导航槽位可改"
    nav_slot.data["labelEn"] = "API Tests"
    ingestor.reconcile()

    assert calls == ["API Tests"], "英文名变了要重新登记"
    payload = catalog_payload()
    group = next((g for g in payload["groups"] if g["key"] == f"plugin:{API_TESTING_ID}"), None)
    assert group is not None, f"插件分组 plugin:{API_TESTING_ID} 未登记进目录"
    assert group["label"]["en"] == "API Tests"


# ---------------------------------------------------------------------------
# (g) tick：让路（不支持该方法 / 忙）与单 worker 故障隔离
# ---------------------------------------------------------------------------


async def test_tick_skips_unsupported_and_busy_and_survives_worker_errors(
    env: Any, monkeypatch: Any
) -> None:
    _install_host(
        monkeypatch,
        env.rt,
        {API_TESTING_ID: _manifest("api-testing"), TEST_CASES_ID: _manifest("test-cases")},
    )
    _install_scope_fakes(monkeypatch, env.rt, project_scoped=False)
    calls_unsupported = _install_client(rt=env.rt, plugin_id="com.wharttest.other", supports=False)
    calls_busy = _install_client(env.rt, API_TESTING_ID, busy=True)
    calls_crashed = _install_client(
        env.rt, "com.wharttest.voice-input", error=RuntimeError("worker crashed")
    )
    calls_healthy = _install_client(
        env.rt,
        TEST_CASES_ID,
        response={
            "events": [
                {
                    "event": "cases.generated",
                    "instanceKey": "gen:g-1",
                    "actorId": ADMIN_ID,
                    "targetName": "登录模块",
                    "facts": {"accepted": "5"},
                }
            ],
            "dropped": 0,
        },
    )

    await env.rt.plugin_notifications.tick()

    assert calls_unsupported == []
    assert calls_busy == []
    assert len(calls_crashed) == 1
    assert len(calls_healthy) == 1
    assert (await _inbox(env.client))["total"] == 1


# ---------------------------------------------------------------------------
# (g2) 让路的竞态窗口（WHTEST-938）与 reload 窗口（WHTEST-940）
# ---------------------------------------------------------------------------


async def test_tick_yields_to_locked_worker_without_waiting(env: Any, monkeypatch: Any) -> None:
    """busy 预检漏掉的竞态窗口：锁被业务调用占着但 busy 尚为 False，drain 用
    wait_for_lock=False 立刻让路、tick 不抛错，其他 worker 照常（WHTEST-938）。"""
    _install_host(
        monkeypatch,
        env.rt,
        {API_TESTING_ID: _manifest("api-testing"), TEST_CASES_ID: _manifest("test-cases")},
    )
    _install_scope_fakes(monkeypatch, env.rt, project_scoped=False)
    ingestor = env.rt.plugin_notifications
    ingestor.reconcile()

    lock = asyncio.Lock()
    await lock.acquire()  # 模拟一次业务调用正持锁（busy 预检还没看到它）

    drain_calls: list[dict[str, Any]] = []

    async def locked_call(
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 5.0,
        wait_for_lock: bool = True,
    ) -> dict[str, Any]:
        drain_calls.append({"method": method, "wait_for_lock": wait_for_lock})
        if lock.locked() and not wait_for_lock:
            raise T1RpcError(
                JsonRpcErrorCode.TIMEOUT, "T1 call skipped: worker busy", plugin_id=API_TESTING_ID
            )
        return {"events": [], "dropped": 0}

    env.rt.supervisor.clients[API_TESTING_ID] = SimpleNamespace(
        tenant="t-1", supports_method=lambda method: True, busy=False, call=locked_call
    )
    healthy_calls = _install_client(
        env.rt,
        TEST_CASES_ID,
        response={
            "events": [
                {
                    "event": "cases.generated",
                    "instanceKey": "gen:g-2",
                    "actorId": ADMIN_ID,
                    "facts": {"accepted": "1"},
                }
            ],
            "dropped": 0,
        },
    )

    # wait_for 兜底：万一让路语义没生效也不会把用例挂死。
    await asyncio.wait_for(ingestor.tick(), timeout=5)
    assert drain_calls == [{"method": "notifications/drain", "wait_for_lock": False}]
    assert len(healthy_calls) == 1, "其他 worker 照常拉取"
    assert (await _inbox(env.client))["total"] == 1
    lock.release()


async def test_tick_pauses_while_runtime_is_reloading(env: Any, monkeypatch: Any) -> None:
    """reload 窗口内暂停整个节拍：不对齐目录、不拉取 worker（WHTEST-940）。"""
    _install_host(monkeypatch, env.rt, {API_TESTING_ID: _manifest("api-testing")})
    _install_scope_fakes(monkeypatch, env.rt, project_scoped=False)
    ingestor = env.rt.plugin_notifications
    ingestor.reconcile()
    assert event_spec(f"{API_TESTING_ID}/run.finished") is not None
    calls = _install_client(env.rt, API_TESTING_ID)

    monkeypatch.setattr(env.rt, "_reloading", True, raising=False)
    await asyncio.wait_for(ingestor.tick(), timeout=5)

    assert calls == [], "reload 进行中不能调用 worker"
    assert event_spec(f"{API_TESTING_ID}/run.finished") is not None, "窗口内目录不能被动"


async def test_unregister_waits_two_absent_ticks(env: Any, monkeypatch: Any) -> None:
    """已登记插件从 entries 消失：连续两个节拍才注销，单拍瞬态不动目录（WHTEST-940）。"""
    api_manifest, cases_manifest = _manifest("api-testing"), _manifest("test-cases")
    _install_host(
        monkeypatch,
        env.rt,
        {API_TESTING_ID: api_manifest, TEST_CASES_ID: cases_manifest},
    )
    ingestor = env.rt.plugin_notifications
    ingestor.reconcile()
    assert event_spec(f"{API_TESTING_ID}/run.finished") is not None

    # 第一拍缺席：宽限，目录仍在。
    _install_host(monkeypatch, env.rt, {TEST_CASES_ID: cases_manifest})
    ingestor.reconcile()
    assert event_spec(f"{API_TESTING_ID}/run.finished") is not None
    assert ingestor.registered_plugin_ids == (API_TESTING_ID, TEST_CASES_ID)

    # 第二拍缺席：注销。
    ingestor.reconcile()
    assert event_spec(f"{API_TESTING_ID}/run.finished") is None
    assert ingestor.registered_plugin_ids == (TEST_CASES_ID,)


async def test_absence_counter_resets_on_reappearance(env: Any, monkeypatch: Any) -> None:
    """缺席一拍后重新出现：缺席计数清零，下一轮缺席要重新数满两拍才注销。"""
    api_manifest, cases_manifest = _manifest("api-testing"), _manifest("test-cases")
    both = {API_TESTING_ID: api_manifest, TEST_CASES_ID: cases_manifest}
    only_cases = {TEST_CASES_ID: cases_manifest}
    _install_host(monkeypatch, env.rt, both)
    ingestor = env.rt.plugin_notifications
    ingestor.reconcile()

    _install_host(monkeypatch, env.rt, only_cases)
    ingestor.reconcile()  # 缺席第 1 拍
    _install_host(monkeypatch, env.rt, both)
    ingestor.reconcile()  # 重新出现，计数清零
    _install_host(monkeypatch, env.rt, only_cases)
    ingestor.reconcile()  # 再次缺席第 1 拍：仍在宽限内
    assert event_spec(f"{API_TESTING_ID}/run.finished") is not None

    ingestor.reconcile()  # 再次缺席第 2 拍：这才注销
    assert event_spec(f"{API_TESTING_ID}/run.finished") is None


async def test_zero_dispatch_counts_as_dispatch_dropped(env: Any, monkeypatch: Any) -> None:
    """事件键不在目录（登记失败 / reload 注销窗口）时零分发：按 dispatch_dropped 计数，
    不计 accepted（WHTEST-939）。"""
    _install_host(monkeypatch, env.rt, {API_TESTING_ID: _manifest("api-testing")})
    _install_scope_fakes(monkeypatch, env.rt, project_scoped=False)
    ingestor = env.rt.plugin_notifications
    ingestor.reconcile()
    unregister_plugin_events(API_TESTING_ID)
    before = await _total(env)

    result = await ingestor.handle(
        API_TESTING_ID, {"events": [_event(linkQuery="")], "dropped": 0}
    )
    assert result == {"accepted": 0, "rejected": 1}
    assert ingestor.rejected["dispatch_dropped"] == 1
    assert await _total(env) == before


# ---------------------------------------------------------------------------
# (g3) reload 收尾立即对齐事件目录（停用插件后通知策略不再残留到下一个节拍）
# ---------------------------------------------------------------------------


def _seed_registered(ingestor: Any) -> None:
    """模拟「插件启用期间已被轮询登记」：不替换 rt.host，保证后面的真实 reload 能跑。"""
    manifest = _manifest("api-testing")
    ingest_module.register_plugin_events(
        API_TESTING_ID, "接口测试", specs_from_manifest(manifest.notifications.events)
    )
    ingestor._registered[API_TESTING_ID] = "seeded"
    ingestor._absent[API_TESTING_ID] = 0


async def test_reconcile_final_unregisters_absent_plugin_at_once(
    env: Any, monkeypatch: Any
) -> None:
    """``final=True`` 不走注销宽限：装载结果里消失的插件当场注销；新出现的照常登记。"""
    api_manifest, cases_manifest = _manifest("api-testing"), _manifest("test-cases")
    _install_host(
        monkeypatch,
        env.rt,
        {API_TESTING_ID: api_manifest, TEST_CASES_ID: cases_manifest},
    )
    ingestor = env.rt.plugin_notifications
    ingestor.reconcile()
    assert ingestor.registered_plugin_ids == (API_TESTING_ID, TEST_CASES_ID)

    # 装载结果里只剩 test-cases：先走一拍宽限（还在），再 final 对齐当场注销、不留缺席计数。
    _install_host(monkeypatch, env.rt, {TEST_CASES_ID: cases_manifest})
    ingestor.reconcile()
    assert event_spec(f"{API_TESTING_ID}/run.finished") is not None
    ingestor.reconcile(final=True)
    assert ingestor.registered_plugin_ids == (TEST_CASES_ID,)
    assert event_spec(f"{API_TESTING_ID}/run.finished") is None
    assert API_TESTING_ID not in ingestor._absent

    # final 对齐也照常登记新出现的插件（reload 启用插件的场景）。
    _install_host(
        monkeypatch,
        env.rt,
        {API_TESTING_ID: api_manifest, TEST_CASES_ID: cases_manifest},
    )
    ingestor.reconcile(final=True)
    assert set(ingestor.registered_plugin_ids) == {API_TESTING_ID, TEST_CASES_ID}
    assert event_spec(f"{API_TESTING_ID}/run.finished") is not None


async def test_reload_completion_aligns_catalog_immediately(env: Any) -> None:
    """reload 收尾立即对齐：管理接口返回时通知策略、目录与个人设置读到的已是最终态。"""
    ingestor = env.rt.plugin_notifications
    _seed_registered(ingestor)
    # 默认 3 秒间隔，用例几毫秒跑完，节拍不会落进来（夹具收尾会 stop）。
    await ingestor.start()

    items = (await env.client.get("/api/v1/notifications/policy")).json()["items"]
    assert any(item["key"] == f"{API_TESTING_ID}/run.finished" for item in items)

    # 不调 tick、不 sleep：对齐只能来自 reload 收尾那一次调用。
    await env.rt.reload()

    assert ingestor.registered_plugin_ids == ()
    assert event_spec(f"{API_TESTING_ID}/run.finished") is None
    items = (await env.client.get("/api/v1/notifications/policy")).json()["items"]
    assert all(item["key"] != f"{API_TESTING_ID}/run.finished" for item in items)
    meta = (await env.client.get("/api/v1/notifications/meta")).json()
    assert all(group["key"] != f"plugin:{API_TESTING_ID}" for group in meta["events"]["groups"])
    prefs = (await env.client.get("/api/v1/notifications/me/preferences")).json()
    assert all(item["key"] != f"{API_TESTING_ID}/run.finished" for item in prefs["events"])


async def test_reload_completion_does_not_align_when_polling_is_not_running(env: Any) -> None:
    """轮询任务没启动时 reload 收尾不动目录（这里用默认间隔、不调 start；间隔为 0 时
    ``start()`` 本就不拉起任务，``test_zero_interval_disables_polling`` 已覆盖，同理）。

    没启动的轮询任务不认领登记——已登记的条目没有谁会在停机时替它注销，保留是刻意的。
    """
    ingestor = env.rt.plugin_notifications
    _seed_registered(ingestor)

    await env.rt.reload()

    assert ingestor.registered_plugin_ids == (API_TESTING_ID,)
    assert event_spec(f"{API_TESTING_ID}/run.finished") is not None


async def test_reload_completion_survives_align_failure(
    env: Any, monkeypatch: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """对齐失败只告警：reload 仍按成功收尾（_reload_incomplete 复位），不影响启停接口。"""
    ingestor = env.rt.plugin_notifications
    _seed_registered(ingestor)
    await ingestor.start()

    def _boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("catalog align exploded")

    monkeypatch.setattr(ingestor, "reconcile", _boom)
    with caplog.at_level(logging.WARNING, logger="wharttest_server.plugin_notifications"):
        await env.rt.reload()

    assert env.rt._reload_incomplete is False
    assert any(
        record.levelno == logging.WARNING and "对齐插件事件目录失败" in record.getMessage()
        for record in caplog.records
    )


# ---------------------------------------------------------------------------
# (h) 生命周期与轮询间隔
# ---------------------------------------------------------------------------


def test_poll_interval_warns_on_negative_value(
    monkeypatch: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """负数与非数字同口径：先告警再回默认（.env.example 承诺「非法值回默认并告警」）。"""
    monkeypatch.setenv(POLL_INTERVAL_ENV, "-3")
    with caplog.at_level(logging.WARNING, logger="wharttest_server.plugin_notifications"):
        assert poll_interval() == 3.0
    assert any(
        record.levelno == logging.WARNING and "按默认" in record.getMessage()
        for record in caplog.records
    ), "负数间隔必须写一条告警"


def test_poll_interval_rejects_non_finite_and_oversized(
    monkeypatch: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """nan / inf / 1e999 / 超过一小时：都是非法值，告警后回默认（WHTEST-937）。"""
    with caplog.at_level(logging.WARNING, logger="wharttest_server.plugin_notifications"):
        for raw in ("nan", "inf", "-inf", "1e999", "4000"):
            caplog.clear()
            monkeypatch.setenv(POLL_INTERVAL_ENV, raw)
            assert poll_interval() == 3.0, raw
            assert any(
                record.levelno == logging.WARNING and "不是合法的秒数" in record.getMessage()
                for record in caplog.records
            ), f"{raw} 必须写一条告警"


async def test_poll_interval_env_handling(monkeypatch: Any) -> None:
    monkeypatch.delenv(POLL_INTERVAL_ENV, raising=False)
    assert poll_interval() == 3.0
    for raw in ("abc", "-2", " "):
        monkeypatch.setenv(POLL_INTERVAL_ENV, raw)
        assert poll_interval() == 3.0, raw
    monkeypatch.setenv(POLL_INTERVAL_ENV, "0")
    assert poll_interval() == 0.0
    monkeypatch.setenv(POLL_INTERVAL_ENV, "7.5")
    assert poll_interval() == 7.5


async def test_start_is_idempotent_and_stop_unregisters(env: Any, monkeypatch: Any) -> None:
    _install_host(monkeypatch, env.rt, {API_TESTING_ID: _manifest("api-testing")})
    ingestor = ingest_module.PluginNotificationIngestor(env.rt, interval=0.01)
    await ingestor.start()
    task = ingestor._task
    assert task is not None
    await ingestor.start()
    assert ingestor._task is task

    ingestor.reconcile()
    assert event_spec(f"{API_TESTING_ID}/run.finished") is not None
    await ingestor.stop()
    assert ingestor._task is None
    assert event_spec(f"{API_TESTING_ID}/run.finished") is None
    assert ingestor.registered_plugin_ids == ()


async def test_zero_interval_disables_polling(env: Any, monkeypatch: Any) -> None:
    monkeypatch.setenv(POLL_INTERVAL_ENV, "0")
    ingestor = ingest_module.PluginNotificationIngestor(env.rt)
    assert ingestor.enabled is False
    await ingestor.start()
    assert ingestor._task is None
    await asyncio.sleep(0)
    assert ingestor._task is None


# ---------------------------------------------------------------------------
# (i) 事件循环线程上不做同步 IO：同步权威读一旦被调用就炸
# ---------------------------------------------------------------------------


async def test_gate_never_reads_nav_store_synchronously(env: Any, monkeypatch: Any) -> None:
    _install_host(monkeypatch, env.rt, {API_TESTING_ID: _manifest("api-testing")})
    _install_scope_fakes(monkeypatch, env.rt, project_scoped=True)
    env.rt.plugin_notifications.reconcile()
    project_id = _make_project(env.rt, "proj-no-sync-io")

    def _boom(tenant_id: str) -> dict[str, dict[str, Any]]:
        raise AssertionError("接入闸在事件循环上做了同步导航覆盖读（list_for_tenant_authoritative）")

    monkeypatch.setattr(env.rt.plugin_nav_store, "list_for_tenant_authoritative", _boom)

    result = await env.rt.plugin_notifications.handle(
        API_TESTING_ID, {"events": [_event(projectId=project_id)], "dropped": 0}
    )
    assert result == {"accepted": 1, "rejected": 0}
