"""项目列表卡片统计（``GET /api/v1/projects`` 的模块 / 用例数）。

模块数来自需求管理插件的 ``overview``（未删除功能模块总数），用例数来自测试用例插件的
``status``（项目全部版本的用例总数）；都按全部版本口径取数（不传版本过滤参数）。
插件清单声明了批量动作（``overview/counts`` / ``status/counts``）时每个插件一次调用带走全部项目
（WHTEST-2504：逐项目各问一次时 59 个项目要 4 秒多），没声明时（旧版本的插件包）沿用逐项目取数。
插件未启用 / 项目未授权 / 返回值不合法时回落项目行上的存储值；插件异常不能让列表失败。
"""

from __future__ import annotations

import asyncio
from collections import Counter
from types import SimpleNamespace
from typing import Any

import pytest
from wharttest_contracts import (
    EntrySpec,
    PluginManifest,
    Project,
    ProjectMember,
    ProjectPluginPolicy,
    ProjectPluginRule,
    ProjectPolicy,
    RoleRecord,
    ServiceError,
    SourceSpec,
)
from wharttest_kernel.context import Contribution
from wharttest_server.app import create_app
from wharttest_server.asgi_client import AsgiTestClient
from wharttest_server.project_stats import (
    BATCH_PROJECTS,
    REQUIREMENTS_PLUGIN_ID,
    TEST_CASES_PLUGIN_ID,
    collect_project_stats,
)
from wharttest_server.runtime import PlatformRuntime
from wharttest_services.identity import (
    CoreIdentityService,
    RequestIdentityContext,
    bind_request_context,
    reset_request_context,
)


class _FakeStatsRuntime:
    """记录派发调用的假运行时；``batch_actions`` 里登记的 (插件, 动作) 视为清单已声明。"""

    def __init__(
        self,
        entries: list[tuple[str, str]],
        *,
        batch_actions: set[tuple[str, str]] | None = None,
    ) -> None:
        self.host = SimpleNamespace(
            entries=[SimpleNamespace(id=pid, state=state) for pid, state in entries]
        )
        self.batch_actions = batch_actions or set()
        # (plugin_id, method, subpath, query, project_id, host_project_ids)
        self.calls: list[tuple[str, str, str, dict[str, Any], str | None, tuple[str, ...] | None]] = []
        self.responses: dict[tuple[str, str], Any] = {}
        self.batch_responses: dict[tuple[str, str], Any] = {}

    def t1_action_declared(self, plugin_id: str, action: str) -> bool:
        return (plugin_id, action) in self.batch_actions

    async def dispatch_plugin_http(
        self,
        plugin_id: str,
        method: str,
        subpath: str,
        *,
        query: dict[str, Any],
        body: Any,
        headers: dict[str, str],
        project_id: str | None = None,
        host_project_ids: Any = None,
    ) -> Any:
        self.calls.append(
            (
                plugin_id,
                method,
                subpath,
                dict(query),
                project_id,
                tuple(host_project_ids) if host_project_ids is not None else None,
            )
        )
        if host_project_ids is not None:
            raw = self.batch_responses.get((plugin_id, subpath))
        else:
            raw = self.responses.get((plugin_id, project_id or ""))
        if isinstance(raw, BaseException):
            raise raw
        return raw


_BOTH_ACTIVE = [(REQUIREMENTS_PLUGIN_ID, "active"), (TEST_CASES_PLUGIN_ID, "active")]
_BOTH_BATCH = {(REQUIREMENTS_PLUGIN_ID, "overview/counts"), (TEST_CASES_PLUGIN_ID, "status/counts")}


def _projects(*ids: str) -> list[SimpleNamespace]:
    return [SimpleNamespace(id=project_id) for project_id in ids]


def test_collect_project_stats_queries_all_versions_and_merges_providers() -> None:
    """插件没有声明批量动作：沿用逐项目取数，两个提供方都按全部版本口径（不传版本参数）。"""
    runtime = _FakeStatsRuntime(_BOTH_ACTIVE)
    runtime.responses = {
        (REQUIREMENTS_PLUGIN_ID, "p1"): {"ok": True, "moduleCount": 56},
        (REQUIREMENTS_PLUGIN_ID, "p2"): ServiceError(
            "plugin_denied_by_project", "denied", http_status=403
        ),
        (TEST_CASES_PLUGIN_ID, "p2"): {"ok": True, "counts": {"cases": 493}},
        (TEST_CASES_PLUGIN_ID, "p1"): {"ok": True, "counts": {"cases": 0}},
    }

    stats = asyncio.run(collect_project_stats(runtime, _projects("p1", "p2")))  # type: ignore[arg-type]

    assert stats == {
        "p1": {"modules": 56, "cases": 0},
        "p2": {"cases": 493},
    }
    assert runtime.calls == [
        (REQUIREMENTS_PLUGIN_ID, "GET", "overview", {}, "p1", None),
        (REQUIREMENTS_PLUGIN_ID, "GET", "overview", {}, "p2", None),
        (TEST_CASES_PLUGIN_ID, "GET", "status", {}, "p1", None),
        (TEST_CASES_PLUGIN_ID, "GET", "status", {}, "p2", None),
    ]


def test_collect_project_stats_ignores_invalid_payloads_and_plugin_failures() -> None:
    runtime = _FakeStatsRuntime(
        _BOTH_ACTIVE + [("com.acme.inactive", "disabled")]
    )
    runtime.responses = {
        (REQUIREMENTS_PLUGIN_ID, "p1"): {"ok": True, "moduleCount": True},
        (REQUIREMENTS_PLUGIN_ID, "p2"): {"ok": False, "moduleCount": 5},
        (REQUIREMENTS_PLUGIN_ID, "p3"): RuntimeError("worker crashed"),
        (TEST_CASES_PLUGIN_ID, "p1"): {"ok": True, "counts": {"cases": "12"}},
        (TEST_CASES_PLUGIN_ID, "p2"): {"ok": True, "counts": {"cases": -1}},
        (TEST_CASES_PLUGIN_ID, "p3"): {"ok": True, "counts": {"cases": 7}},
    }

    stats = asyncio.run(collect_project_stats(runtime, _projects("p1", "p2", "p3")))  # type: ignore[arg-type]

    assert stats == {"p3": {"cases": 7}}
    assert {call[0] for call in runtime.calls} == {
        REQUIREMENTS_PLUGIN_ID,
        TEST_CASES_PLUGIN_ID,
    }


def test_collect_project_stats_skips_inactive_plugins() -> None:
    runtime = _FakeStatsRuntime([(REQUIREMENTS_PLUGIN_ID, "disabled")], batch_actions=_BOTH_BATCH)

    stats = asyncio.run(collect_project_stats(runtime, _projects("p1")))  # type: ignore[arg-type]

    assert stats == {}
    assert runtime.calls == []


def test_collect_project_stats_batches_one_call_per_plugin() -> None:
    """清单声明了批量动作：每个插件一次调用带走全部项目；空白项目 id 不进清单。"""
    runtime = _FakeStatsRuntime(_BOTH_ACTIVE, batch_actions=_BOTH_BATCH)
    runtime.batch_responses = {
        (REQUIREMENTS_PLUGIN_ID, "overview/counts"): {
            "ok": True,
            "counts": {"p1": 56, "p2": 0, "p3": 3, "not-asked": 99},
        },
        (TEST_CASES_PLUGIN_ID, "status/counts"): {
            "ok": True,
            "counts": {"p1": 493, "p2": 120},
        },
    }

    stats = asyncio.run(
        collect_project_stats(runtime, _projects("p1", "p2", "p3", ""))  # type: ignore[arg-type]
    )

    assert stats == {
        "p1": {"modules": 56, "cases": 493},
        "p2": {"modules": 0, "cases": 120},
        # 插件没答 p3 的用例数：这一项沿用存储值；模块数答了就用插件的。
        "p3": {"modules": 3},
    }
    assert runtime.calls == [
        (
            REQUIREMENTS_PLUGIN_ID,
            "GET",
            "overview/counts",
            {},
            "p1",
            ("p1", "p2", "p3"),
        ),
        (TEST_CASES_PLUGIN_ID, "GET", "status/counts", {}, "p1", ("p1", "p2", "p3")),
    ]


def test_collect_project_stats_batch_chunks_long_project_lists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """项目数超过一批的上限时按上限分批，每批一次调用；每批只认自己这一批的项目。"""
    from wharttest_server import project_stats

    monkeypatch.setattr(project_stats, "BATCH_PROJECTS", 2)
    runtime = _FakeStatsRuntime(
        [(REQUIREMENTS_PLUGIN_ID, "active")],
        batch_actions={(REQUIREMENTS_PLUGIN_ID, "overview/counts")},
    )
    runtime.batch_responses = {
        (REQUIREMENTS_PLUGIN_ID, "overview/counts"): {
            "ok": True,
            "counts": {f"p{i}": i for i in range(5)},
        }
    }

    stats = asyncio.run(
        collect_project_stats(runtime, _projects("p0", "p1", "p2", "p3", "p4"))  # type: ignore[arg-type]
    )

    assert stats == {f"p{i}": {"modules": i} for i in range(5)}
    assert [(call[4], call[5]) for call in runtime.calls] == [
        ("p0", ("p0", "p1")),
        ("p2", ("p2", "p3")),
        ("p4", ("p4",)),
    ]
    assert BATCH_PROJECTS == 200


def test_collect_project_stats_batch_failure_keeps_stored_values_without_retry() -> None:
    """批量失败（业务错误 / 插件故障 / 返回不合形）时这个提供方本轮不贡献统计，也不逐项目重试。"""
    runtime = _FakeStatsRuntime(
        _BOTH_ACTIVE,
        batch_actions={
            (REQUIREMENTS_PLUGIN_ID, "overview/counts"),
            (TEST_CASES_PLUGIN_ID, "status/counts"),
        },
    )
    runtime.batch_responses = {
        (REQUIREMENTS_PLUGIN_ID, "overview/counts"): ServiceError(
            "plugin_not_active", "gone", http_status=404
        ),
        (TEST_CASES_PLUGIN_ID, "status/counts"): RuntimeError("worker crashed"),
    }
    # 逐项目路径若被走到会命中这些应答；结果里不能出现它们。
    runtime.responses = {
        (REQUIREMENTS_PLUGIN_ID, "p1"): {"ok": True, "moduleCount": 5},
        (TEST_CASES_PLUGIN_ID, "p1"): {"ok": True, "counts": {"cases": 6}},
    }

    stats = asyncio.run(collect_project_stats(runtime, _projects("p1")))  # type: ignore[arg-type]

    assert stats == {}
    assert [(call[0], call[2]) for call in runtime.calls] == [
        (REQUIREMENTS_PLUGIN_ID, "overview/counts"),
        (TEST_CASES_PLUGIN_ID, "status/counts"),
    ]


def test_collect_project_stats_batch_ignores_invalid_counts() -> None:
    runtime = _FakeStatsRuntime(
        _BOTH_ACTIVE,
        batch_actions={
            (REQUIREMENTS_PLUGIN_ID, "overview/counts"),
            (TEST_CASES_PLUGIN_ID, "status/counts"),
        },
    )
    runtime.batch_responses = {
        # 布尔、负数、字符串一律无效；只答了部分项目时其余沿用存储值。
        (REQUIREMENTS_PLUGIN_ID, "overview/counts"): {
            "ok": True,
            "counts": {"p1": True, "p2": -1, "p3": "7", "p4": 0},
        },
        (TEST_CASES_PLUGIN_ID, "status/counts"): {"ok": True, "counts": {"p1": 1.5}},
    }

    stats = asyncio.run(collect_project_stats(runtime, _projects("p1", "p2", "p3", "p4")))  # type: ignore[arg-type]

    assert stats == {"p4": {"modules": 0}}


class _FakeT1Client:
    """T1 worker 的替身：记下每次 invoke 的动作与载荷，按宿主下发的项目清单作答。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def invoke(
        self,
        action: str,
        payload: dict[str, Any] | None = None,
        *,
        tenant: str = "t-1",
        timeout: float = 5.0,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        host = dict((payload or {}).get("_host") or {})
        self.calls.append((action, dict(payload or {})))
        if "projectIds" in host:
            return {"ok": True, "counts": {project_id: 1 for project_id in host["projectIds"]}}
        return {"ok": True, "moduleCount": 1}


def _dispatch_runtime(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> tuple[PlatformRuntime, _FakeT1Client]:
    """内存运行时 + 一个声明了批量动作的 T1 插件（worker 用替身）。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    rt = PlatformRuntime()
    rt.host = type("FakeHost", (), {})()
    client = _FakeT1Client()
    manifest = PluginManifest(
        id=REQUIREMENTS_PLUGIN_ID,
        name="Requirements",
        kind="integration",
        tier="T1",
        distribution="source",
        source=SourceSpec(repo="https://example.com/r", ref="v1", checksum="sha256:00"),
        permissions=["project.view"],
        entry=EntrySpec(
            transport="jsonrpc",
            command=["python", "-u", "backend/worker.py"],
            action_permissions={"overview": "project.view", "overview/counts": "project.view"},
        ),
    )
    rt.registry[REQUIREMENTS_PLUGIN_ID] = type("P", (), {"manifest": manifest})()  # type: ignore[assignment]
    rt.host.entries = [
        type("E", (), {"id": REQUIREMENTS_PLUGIN_ID, "state": "active", "manifest": manifest})()
    ]
    rt.host.contributions = [
        Contribution(
            plugin_id=REQUIREMENTS_PLUGIN_ID,
            point="t1.client",
            id="c",
            label="Requirements",
            value=client,
        )
    ]
    rt._record_event = lambda *_args, **_kwargs: None  # type: ignore[method-assign]
    return rt, client


def _seed_project(
    rt: PlatformRuntime, key: str, *, access: str | None
) -> None:
    """``access`` 为 None 表示项目没有自定义插件规则（默认档）。"""
    identity = rt.core.identity
    identity._projects[key] = Project(id=key, tenant_id="t-1", name=key, owner="段先生")
    if access is not None:
        identity._policy_store()[key] = ProjectPolicy(
            plugins=ProjectPluginPolicy(
                mode="custom",
                plugin_rules={
                    REQUIREMENTS_PLUGIN_ID: ProjectPluginRule(enabled=True, access=access)
                },
            )
        )


def test_t1_action_declared_reads_the_manifest_action_table() -> None:
    """是否声明只看清单 entry.actionPermissions：动作名大小写与首尾斜杠不敏感，``*`` 算全声明。"""
    rt = PlatformRuntime()
    entry = SimpleNamespace(
        id=REQUIREMENTS_PLUGIN_ID,
        state="active",
        manifest=SimpleNamespace(
            entry=SimpleNamespace(
                action_permissions={"Overview/Counts/": "project.view", "": "project.view"}
            )
        ),
    )
    wildcard = SimpleNamespace(
        id=TEST_CASES_PLUGIN_ID,
        state="active",
        manifest=SimpleNamespace(entry=SimpleNamespace(action_permissions={"*": "project.view"})),
    )
    bare = SimpleNamespace(id="com.acme.bare", state="active", manifest=SimpleNamespace(entry=None))
    rt.host = SimpleNamespace(entries=[entry, wildcard, bare])

    assert rt.t1_action_declared(REQUIREMENTS_PLUGIN_ID, "overview/counts") is True
    assert rt.t1_action_declared(REQUIREMENTS_PLUGIN_ID, "OVERVIEW//COUNTS") is False
    assert rt.t1_action_declared(REQUIREMENTS_PLUGIN_ID, "overview") is False
    assert rt.t1_action_declared(TEST_CASES_PLUGIN_ID, "anything") is True
    assert rt.t1_action_declared("com.acme.bare", "overview/counts") is False
    assert rt.t1_action_declared("com.acme.missing", "overview/counts") is False


def test_dispatch_passes_only_authorized_projects_in_host_project_ids(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """多项目调用：清单逐个过项目级插件授权，只有放行的项目进 ``_host.projectIds``。"""
    rt, client = _dispatch_runtime(tmp_path, monkeypatch)
    _seed_project(rt, "p-open", access="full")
    _seed_project(rt, "p-readonly", access="readonly")
    _seed_project(rt, "p-locked", access=None)
    identity = rt.core.identity
    identity._policy_store()["p-locked"] = ProjectPolicy(
        plugins=ProjectPluginPolicy(mode="custom", plugin_rules={})
    )

    seen = asyncio.run(
        rt.dispatch_plugin_http(
            REQUIREMENTS_PLUGIN_ID,
            "GET",
            "overview/counts",
            query={},
            body=None,
            headers={},
            project_id="p-open",
            host_project_ids=["p-open", "p-locked", "p-readonly", ""],
        )
    )

    assert seen == {"ok": True, "counts": {"p-open": 1, "p-readonly": 1}}
    action, payload = client.calls[-1]
    assert action == "overview/counts"
    assert payload["_host"]["projectIds"] == ["p-open", "p-readonly"]
    assert payload["_host"]["projectId"] == "p-open"

    stats = asyncio.run(
        collect_project_stats(rt, _projects("p-open", "p-locked", "p-readonly"))  # type: ignore[arg-type]
    )
    assert stats == {"p-open": {"modules": 1}, "p-readonly": {"modules": 1}}
    assert len(client.calls) == 2


def test_single_project_dispatch_is_unchanged_and_client_cannot_forge_the_list(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """不带清单的调用照旧：单项目授权、``_host`` 里没有 projectIds，客户端自带的 ``_host`` 被剥掉。"""
    rt, client = _dispatch_runtime(tmp_path, monkeypatch)
    _seed_project(rt, "p-open", access="full")
    identity = rt.core.identity
    identity._policy_store()["p-locked"] = ProjectPolicy(
        plugins=ProjectPluginPolicy(mode="custom", plugin_rules={})
    )

    asyncio.run(
        rt.dispatch_plugin_http(
            REQUIREMENTS_PLUGIN_ID,
            "GET",
            "overview/counts",
            query={},
            body={"projectIds": ["p-locked"], "_host": {"projectIds": ["p-locked"]}},
            headers={},
            project_id="p-open",
        )
    )
    _action, payload = client.calls[-1]
    assert "projectIds" not in payload["_host"]
    assert payload["_host"]["projectId"] == "p-open"

    with pytest.raises(ServiceError) as denied:
        asyncio.run(
            rt.dispatch_plugin_http(
                REQUIREMENTS_PLUGIN_ID,
                "GET",
                "overview/counts",
                query={},
                body=None,
                headers={},
                project_id="p-locked",
            )
        )
    assert denied.value.code == "plugin_denied_by_project"
    assert len(client.calls) == 1


def test_multi_project_call_is_refused_for_t0_routes(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """多项目清单只支持 T1 worker 动作：打到 T0 路由插件上直接拒绝，处理器不执行（清单不会被静默丢掉）。"""
    rt, client = _dispatch_runtime(tmp_path, monkeypatch)
    _seed_project(rt, "p-open", access="full")
    invoked: list[dict[str, Any]] = []

    async def handler(ctx: dict[str, Any]) -> dict[str, Any]:
        invoked.append(ctx)
        return {"ok": True}

    rt.host.contexts = []
    rt.host.contributions.append(
        Contribution(
            plugin_id=REQUIREMENTS_PLUGIN_ID,
            point="http.route",
            id="counts-route",
            label="counts",
            permission="project.view",
            data={"path": "overview/counts", "methods": ["GET"]},
            value=handler,
        )
    )

    with pytest.raises(ServiceError) as refused:
        asyncio.run(
            rt.dispatch_plugin_http(
                REQUIREMENTS_PLUGIN_ID,
                "GET",
                "overview/counts",
                query={},
                body=None,
                headers={},
                project_id="p-open",
                host_project_ids=["p-open"],
            )
        )

    assert refused.value.code == "invalid_plugin_action"
    assert invoked == [] and client.calls == []


def test_batch_counts_reach_plain_viewers_and_refuse_users_without_project_view(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """批量动作登记在 project.view 下：只有 project.view 的普通用户照样拿到统计；
    连 project.view 都没有的用户被拒，这一项回落存储值（列表本身不受影响）。"""
    rt, client = _dispatch_runtime(tmp_path, monkeypatch)
    _seed_project(rt, "p-open", access="full")
    identity = rt.core.identity
    for role_id, permissions in (("proj_viewer", ["project.view"]), ("no_view", [])):
        identity._roles[role_id] = RoleRecord(
            id=role_id,
            code=role_id,
            name=role_id,
            role_type="自定义",
            permissions=permissions,
        )

    def stats_as(role: str, user_id: str) -> dict[str, dict[str, int]]:
        token = bind_request_context(
            RequestIdentityContext(
                user_id=user_id,
                tenant_id="t-1",
                role=role,
                display_name=user_id,
                email=f"{user_id}@example.com",
                org_id="",
            )
        )
        try:
            return asyncio.run(
                collect_project_stats(rt, _projects("p-open"))  # type: ignore[arg-type]
            )
        finally:
            reset_request_context(token)

    assert stats_as("proj_viewer", "u-viewer") == {"p-open": {"modules": 1}}
    assert len(client.calls) == 1
    assert stats_as("no_view", "u-blind") == {}
    assert len(client.calls) == 1


def test_filter_projects_plugin_access_reads_nav_overrides_once(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """整批只读一次租户导航配置；空白 id 丢弃（不能落到「当前项目」上）；L1 核心插件不设项目级门。"""
    rt, _client = _dispatch_runtime(tmp_path, monkeypatch)
    _seed_project(rt, "p-open", access="full")
    _seed_project(rt, "p-locked", access=None)
    rt.core.identity._policy_store()["p-locked"] = ProjectPolicy(
        plugins=ProjectPluginPolicy(mode="custom", plugin_rules={})
    )
    nav_reads: list[str] = []
    original = rt.plugin_nav_store.list_for_tenant_async

    async def _counting(tid: str) -> dict[str, Any]:
        nav_reads.append(tid)
        return await original(tid)

    monkeypatch.setattr(rt.plugin_nav_store, "list_for_tenant_async", _counting)

    allowed = asyncio.run(
        rt.filter_projects_plugin_access(
            REQUIREMENTS_PLUGIN_ID, ["p-open", "p-locked", "  ", "p-open"]
        )
    )

    assert allowed == ["p-open", "p-open"]
    assert nav_reads == ["t-1"]
    monkeypatch.setattr(rt, "is_core_plugin", lambda plugin_id: True)
    assert asyncio.run(rt.filter_projects_plugin_access("x", ["a", ""])) == ["a"]


def test_project_list_replaces_counts_from_plugins_and_summary_totals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = PlatformRuntime()
    app = create_app(rt)
    with AsgiTestClient(app) as client:
        assert rt.host is not None
        rt.host.entries.extend(
            [
                SimpleNamespace(id=REQUIREMENTS_PLUGIN_ID, state="active"),
                SimpleNamespace(id=TEST_CASES_PLUGIN_ID, state="active"),
            ]
        )
        module_counts = {"ecommerce": 56, "usercenter": 30, "growth": 12}
        case_counts = {"ecommerce": 493, "usercenter": 120, "payment": 60, "growth": 7}

        async def fake_dispatch(
            plugin_id: str,
            method: str,
            subpath: str,
            *,
            query: dict[str, Any],
            body: Any,
            headers: dict[str, str],
            project_id: str | None = None,
        ) -> Any:
            if plugin_id == REQUIREMENTS_PLUGIN_ID:
                # payment 视为项目未授权插件：统计回落存储值（7 个模块）。
                if project_id not in module_counts:
                    raise ServiceError("plugin_denied_by_project", "denied", http_status=403)
                return {"ok": True, "moduleCount": module_counts[project_id]}
            return {"ok": True, "counts": {"cases": case_counts.get(project_id or "", 0)}}

        monkeypatch.setattr(rt, "dispatch_plugin_http", fake_dispatch)

        res = client.get("/api/v1/projects")
        assert res.status_code == 200
        data = res.json()
        by_id = {item["id"]: item for item in data["items"]}
        assert by_id["ecommerce"]["modulesCount"] == 56
        assert by_id["ecommerce"]["casesCount"] == 493
        assert by_id["usercenter"]["modulesCount"] == 30
        assert by_id["payment"]["modulesCount"] == 7  # 插件拒绝 → 保留存储值
        assert by_id["payment"]["casesCount"] == 60
        # summary 覆盖全部可见项目（含被 keyword 过滤掉的项目）：
        # 模块 = 56 + 30 + 7(payment 存储值) + 12；用例 = 493 + 120 + 60 + 7。
        assert data["summary"]["totalModules"] == 105
        assert data["summary"]["totalCases"] == 680

        filtered = client.get("/api/v1/projects", params={"keyword": "网关"})
        assert filtered.status_code == 200
        only = filtered.json()
        assert [item["id"] for item in only["items"]] == ["payment"]
        assert only["items"][0]["modulesCount"] == 7
        assert only["summary"]["totalModules"] == 105
        assert only["summary"]["totalCases"] == 680


def test_project_list_reuses_the_project_list_and_reads_members_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """项目列表接口自身的重复调用：可见项目列表只装配一次，成员名单一次批量读取。"""
    rt = PlatformRuntime()
    app = create_app(rt)
    with AsgiTestClient(app) as client:
        assert client.post(
            "/api/v1/projects", json={"key": "reuse-a", "name": "复用 A", "description": "x"}
        ).status_code in (200, 201)
        assert client.post(
            "/api/v1/projects", json={"key": "reuse-b", "name": "复用 B", "description": "x"}
        ).status_code in (200, 201)
        identity = rt.core.identity
        counts: Counter[str] = Counter()
        for name in ("list_projects", "get_project_members", "project_members_by_project"):
            original = getattr(identity, name)

            def _counted(*_args: Any, _name: str = name, _original: Any = original, **_kw: Any) -> Any:
                counts[_name] += 1
                return _original(*_args, **_kw)

            monkeypatch.setattr(identity, name, _counted)

        res = client.get("/api/v1/projects")

        assert res.status_code == 200, res.text
        data = res.json()
        assert counts["list_projects"] == 1
        assert counts["get_project_members"] == 0
        assert counts["project_members_by_project"] == 1
        assert set(data["membersByProject"]) == {item["id"] for item in data["items"]}
        assert data["currentProjectId"] == rt.effective_project_id()
        # 带 keyword 过滤时 summary 仍按全部可见项目算（不只是过滤出来的那几个），
        # 列表多装配的那一次是过滤本身需要的。
        counts.clear()
        filtered = client.get("/api/v1/projects", params={"keyword": "复用"})
        assert filtered.status_code == 200
        assert {item["id"] for item in filtered.json()["items"]} == {"reuse-a", "reuse-b"}
        assert filtered.json()["summary"]["totalProjects"] == data["summary"]["totalProjects"]
        assert counts["list_projects"] == 2
        assert counts["project_members_by_project"] == 1


def test_effective_project_id_reuses_the_callers_visible_projects() -> None:
    """传入调用方已有的可见项目列表时，结果与不传时一致（当前项目可见就用它，否则取第一个）。"""
    rt = PlatformRuntime()
    identity = rt.core.identity
    identity._projects["pa"] = Project(id="pa", tenant_id="t-1", name="A", owner="段先生")
    identity._projects["pb"] = Project(id="pb", tenant_id="t-1", name="B", owner="段先生")
    visible = identity.list_projects()

    assert rt.effective_project_id(visible) == rt.effective_project_id()
    identity.current_project_id = "pb"
    assert rt.effective_project_id(visible) == rt.effective_project_id() == "pb"
    assert rt.effective_project_id([identity._projects["pb"], identity._projects["pa"]]) == "pb"
    # 当前项目不在传进来的列表里：取列表的第一个。
    identity.current_project_id = "ecommerce"
    assert rt.effective_project_id([identity._projects["pb"], identity._projects["pa"]]) == "pb"
    assert rt.effective_project_id([identity._projects["pa"]]) == "pa"
    assert rt.effective_project_id([]) == ""


def test_project_members_by_project_matches_single_project_reads() -> None:
    """批量成员名单与逐项目 get_project_members()["items"] 逐项相同（含头像口径），且只回当前用户可见的项目。"""
    svc = CoreIdentityService()
    admin = dict(svc._users["u-admin"])

    def _user(user_id: str, display_name: str, tenant: str = "t-1") -> None:
        svc._users[user_id] = {
            **admin,
            "id": user_id,
            "displayName": display_name,
            "email": f"{user_id}@example.com",
            "tenantId": tenant,
            "status": "active",
        }

    _user("u-zhang", "张三")
    _user("u-li-1", "李四")
    _user("u-li-2", "李四")  # 与 u-li-1 重名：只有姓名的成员行不能挂头像
    _user("u-other", "王五", tenant="t-2")
    svc._projects["pa"] = Project(id="pa", tenant_id="t-1", name="A", owner="张三")
    svc._projects["pb"] = Project(id="pb", tenant_id="t-1", name="B", owner="李四")
    svc._projects["hidden"] = Project(id="hidden", tenant_id="t-1", name="H", owner="李四")
    svc._projects["cross"] = Project(id="cross", tenant_id="t-2", name="C", owner="王五")
    svc._project_members["pa"] = [
        ProjectMember(name="张三", user_id="u-zhang", system_role="管理员", owner=True)
    ]
    legacy_by_name = ProjectMember(name="李四", system_role="成员", owner=True)
    object.__delattr__(legacy_by_name, "user_id")  # 旧快照的成员行没有 user_id 字段
    svc._project_members["pb"] = [legacy_by_name]
    svc._project_members["hidden"] = [ProjectMember(name="李四", user_id="u-li-1", owner=True)]
    svc._project_members["cross"] = [ProjectMember(name="王五", user_id="u-other", owner=True)]

    batch = svc.project_members_by_project([svc._projects[key] for key in ("pa", "pb", "cross")])
    assert list(batch) == ["pa", "pb"]
    for key in ("pa", "pb"):
        assert batch[key] == svc.get_project_members(key)["items"]
    assert batch["pa"][0]["userId"] == "u-zhang"
    assert batch["pa"][0]["avatarSeed"]
    # 重名的遗留成员行：不挂头像，种子回落姓名。
    assert batch["pb"][0]["userId"] == ""
    assert batch["pb"][0]["avatarUrl"] is None and batch["pb"][0]["avatarSeed"] == "李四"

    # 非管理员：只回成员名单里有自己的项目，其余不出现（不可见一律不泄露）。
    svc.current_role = "tester"
    svc.current_user_id = "u-zhang"
    svc.current_display_name = "张三"
    visible = svc.project_members_by_project(
        [svc._projects[key] for key in ("pa", "pb", "hidden")]
    )
    assert list(visible) == ["pa"]
    assert visible["pa"] == svc.get_project_members("pa")["items"]
    with pytest.raises(ServiceError) as hidden:
        svc.get_project_members("hidden")
    assert hidden.value.code == "project_not_found"
    # 已经被删除的项目不在结果里。
    del svc._projects["pa"]
    assert svc.project_members_by_project([Project(id="pa", tenant_id="t-1", name="A")]) == {}
