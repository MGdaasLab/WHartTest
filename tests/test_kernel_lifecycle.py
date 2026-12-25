from __future__ import annotations

import asyncio

import pytest
from wharttest_contracts import Bundle, Patch, PluginManifest, Profile
from wharttest_kernel import (
    ActivationError,
    ContributionConflict,
    Host,
    Plugin,
    PluginLoader,
    ServiceConflict,
)


def make_manifest(plugin_id: str, **kwargs) -> PluginManifest:
    return PluginManifest(id=plugin_id, name=plugin_id, **kwargs)


async def test_host_lifecycle_inject_reverse_dispose_and_conflicts():
    cleanups: list[str] = []
    events: list[str] = []
    rendered_pages: list[str] = []

    async def core_setup(ctx, config):
        ctx.provide("projects", {"items": ["p1", "p2"]})
        ctx.contribute("nav.item", id="projects.nav", label="项目", order=10, permission="project.view")

        def render_projects(_host):
            rendered_pages.append("projects")
            return {"title": "项目"}

        ctx.contribute(
            "page.route",
            id="projects.page",
            label="项目",
            order=10,
            permission="project.view",
            data={"_render": render_projects},
        )
        ctx.effect(lambda: cleanups.append("projects"))

    async def module_setup(ctx, config):
        proj = ctx.get("projects")
        assert len(proj["items"]) == 2
        ctx.contribute("dashboard.card", id="func.card", label="功能卡片", order=20, permission="case.view")

        def render_secret_page(_host):
            rendered_pages.append("secret-security-page")
            return {"title": "安全"}

        ctx.contribute(
            "page.route",
            id="security.page",
            label="安全",
            order=30,
            permission="security.view",
            data={"_render": render_secret_page},
        )
        ctx.effect(lambda: cleanups.append("functional"))

    # Note: functional is listed BEFORE projects in bundles to prove activation is driven by inject, not row order!
    registry = {
        "wharttest.module.functional": Plugin(
            make_manifest("wharttest.module.functional", inject=["projects"]),
            module_setup,
        ),
        "wharttest.core.identity": Plugin(
            make_manifest("wharttest.core.identity", kind="core", provides=["projects"]),
            core_setup,
        ),
    }
    profile = Profile(
        name="test",
        bundles=[
            Bundle(id="wharttest.module.functional"),
            Bundle(id="wharttest.core.identity"),
        ],
    )

    host = Host(registry, event_sink=lambda e: events.append(e["event"]))
    await host.load(profile)

    states = {e.id: e.state for e in host.entries}
    assert states == {
        "wharttest.module.functional": "active",
        "wharttest.core.identity": "active",
    }

    # Verify page renderer is ONLY called AFTER permission filter (KERNEL-DESIGN §10)
    def viewer_allow(perm: str | None) -> bool:
        return perm in (None, "project.view")

    snap = host.snapshot(allow=viewer_allow)
    assert [p["id"] for p in snap["pages"]] == ["projects.page"]
    assert "secret-security-page" not in rendered_pages
    # Verify private _render function is stripped from snapshot contributions
    for c in snap["contributions"]:
        assert "_render" not in c["data"]

    # Reverse dispose order: functional activated second (after projects), so it disposes first
    await host.stop()
    assert cleanups == ["functional", "projects"]
    assert all(e.state == "disposed" for e in host.entries)
    assert host.services == {}
    assert host.contributions == []


async def test_duplicate_service_and_contribution_conflicts():
    async def p1_setup(ctx, _cfg):
        ctx.provide("dup_svc", 1)
        ctx.contribute("nav.item", id="dup.id", label="A")

    async def p2_setup(ctx, _cfg):
        ctx.provide("dup_svc", 2)

    async def p3_setup(ctx, _cfg):
        ctx.contribute("nav.item", id="dup.id", label="B")

    reg = {
        "p1": Plugin(make_manifest("p1", provides=["dup_svc"]), p1_setup),
        "p2": Plugin(make_manifest("p2", provides=["dup_svc"]), p2_setup),
        "p3": Plugin(make_manifest("p3"), p3_setup),
    }
    host = Host(reg)
    await host.load(Profile(name="conflict", bundles=[Bundle(id="p1"), Bundle(id="p2"), Bundle(id="p3")]))
    states = {e.id: e.state for e in host.entries}
    assert states["p1"] == "active"
    assert states["p2"] == "failed"
    assert states["p3"] == "failed"

    # Direct context conflict assertions
    ctx = host.contexts[0]
    with pytest.raises(ServiceConflict):
        ctx.provide("dup_svc", 99)
    with pytest.raises(ContributionConflict):
        ctx.contribute("nav.item", id="dup.id", label="Duplicate")
    await host.stop()


async def test_pending_dependency_timeout_and_required_plugin_failure():
    events: list[str] = []

    async def waiting_setup(ctx, _cfg):
        ctx.get("non_existent_service")

    # Optional plugin with missing inject: emits plugin.pending during startup window, ends in failed(dependency_timeout)
    reg_opt = {"opt.plugin": Plugin(make_manifest("opt.plugin", inject=["non_existent_service"]), waiting_setup)}
    host_opt = Host(reg_opt, event_sink=lambda e: events.append(e["event"]))
    await host_opt.load(Profile(name="opt", bundles=[Bundle(id="opt.plugin")]))
    assert "plugin.pending" in events
    assert host_opt.entries[0].state == "failed"
    assert "dependency_timeout" in host_opt.entries[0].reason

    # Required plugin with missing inject raises ActivationError
    reg_req = {
        "req.plugin": Plugin(
            make_manifest("req.plugin", inject=["non_existent_service"], required=True),
            waiting_setup,
        )
    }
    host_req = Host(reg_req)
    with pytest.raises(ActivationError) as exc_info:
        await host_req.load(Profile(name="req", bundles=[Bundle(id="req.plugin")]))
    assert exc_info.value.reason_code == "dependency_timeout"


async def test_activation_timeout_and_doctor_cycle_detection():
    async def slow_setup(_ctx, _cfg):
        await asyncio.sleep(0.5)

    reg = {"slow.plugin": Plugin(make_manifest("slow.plugin"), slow_setup)}
    host = Host(reg, activation_timeout=0.05)
    await host.load(Profile(name="timeout", bundles=[Bundle(id="slow.plugin")]))
    assert host.entries[0].state == "failed"
    assert "activation_timeout" in host.entries[0].reason

    # Doctor cycle detection: A -> B -> A
    async def noop(_ctx, _cfg):
        return None

    cycle_reg = {
        "plugin.a": Plugin(make_manifest("plugin.a", provides=["svc.a"], inject=["svc.b"]), noop),
        "plugin.b": Plugin(make_manifest("plugin.b", provides=["svc.b"], inject=["svc.a"]), noop),
    }
    loader = PluginLoader()
    report = loader.doctor(cycle_reg)
    assert report.healthy is False
    assert len(report.dependency_cycles) >= 1
    assert any(f.code == "inject_cycle" for f in report.findings)


async def test_reconcile_keeps_unaffected_plugins_and_restarts_only_changed():
    setups: list[str] = []
    cleanups: list[str] = []

    async def setup(ctx, _cfg):
        setups.append(ctx.plugin_id)
        ctx.effect(lambda pid=ctx.plugin_id: cleanups.append(pid))

    registry = {pid: Plugin(make_manifest(pid), setup) for pid in ("p1", "p2", "p3")}
    host = Host(registry)
    base = Profile(name="p", bundles=[Bundle(id="p1"), Bundle(id="p2")])
    await host.load(base)
    ctx1 = next(c for c in host.contexts if c.plugin_id == "p1")
    ctx2 = next(c for c in host.contexts if c.plugin_id == "p2")

    # 相同组合重载：不重建任何已激活插件。
    await host.reconcile(base)
    assert setups == ["p1", "p2"]
    assert cleanups == []
    assert next(c for c in host.contexts if c.plugin_id == "p1") is ctx1
    assert next(c for c in host.contexts if c.plugin_id == "p2") is ctx2

    # 新增 p3：只激活 p3，p1 / p2 的 context 原样保留（不重启 T1 worker）。
    three = Profile(name="p", bundles=[Bundle(id="p1"), Bundle(id="p2"), Bundle(id="p3")])
    await host.reconcile(three)
    assert setups == ["p1", "p2", "p3"]
    assert cleanups == []
    assert next(c for c in host.contexts if c.plugin_id == "p1") is ctx1
    assert next(c for c in host.contexts if c.plugin_id == "p2") is ctx2
    ctx3 = next(c for c in host.contexts if c.plugin_id == "p3")

    # 改 p2 配置：只重建 p2，p1 / p3 不受影响。
    reconfigured = Profile(
        name="p",
        bundles=[Bundle(id="p1"), Bundle(id="p2", config={"k": "v"}), Bundle(id="p3")],
    )
    await host.reconcile(reconfigured)
    assert setups == ["p1", "p2", "p3", "p2"]
    assert cleanups == ["p2"]
    assert next(c for c in host.contexts if c.plugin_id == "p1") is ctx1
    assert next(c for c in host.contexts if c.plugin_id == "p3") is ctx3
    assert {e.id: e.state for e in host.entries}["p2"] == "active"

    # 停用 p2：只回收 p2，其他插件继续活跃。
    await host.reconcile(reconfigured, overrides=(Patch(id="p2", disabled=True, layer="test"),))
    assert cleanups == ["p2", "p2"]
    states = {e.id: e.state for e in host.entries}
    assert states == {"p1": "active", "p2": "disabled", "p3": "active"}
    assert next(c for c in host.contexts if c.plugin_id == "p1") is ctx1
    assert next(c for c in host.contexts if c.plugin_id == "p3") is ctx3
    await host.stop()


async def test_reconcile_rebuilds_service_dependents_when_provider_changes():
    setups: list[str] = []
    cleanups: list[str] = []

    async def provider_setup(ctx, cfg):
        setups.append(ctx.plugin_id)
        ctx.provide("svc", {"v": cfg.get("v", 1)})
        ctx.effect(lambda pid=ctx.plugin_id: cleanups.append(pid))

    async def consumer_setup(ctx, _cfg):
        setups.append(ctx.plugin_id)
        ctx.get("svc")
        ctx.effect(lambda pid=ctx.plugin_id: cleanups.append(pid))

    registry = {
        "provider": Plugin(make_manifest("provider", provides=["svc"]), provider_setup),
        "consumer": Plugin(make_manifest("consumer", inject=["svc"]), consumer_setup),
    }
    host = Host(registry)
    profile = Profile(name="p", bundles=[Bundle(id="provider"), Bundle(id="consumer")])
    await host.load(profile)
    assert setups == ["provider", "consumer"]

    # provider 配置变化使服务实例被替换：依赖它的 consumer 也必须重建，不能保留旧实例引用。
    await host.reconcile(
        Profile(
            name="p",
            bundles=[Bundle(id="provider", config={"v": 2}), Bundle(id="consumer")],
        )
    )
    assert setups == ["provider", "consumer", "provider", "consumer"]
    assert cleanups == ["consumer", "provider"]
    assert host.services["svc"] == {"v": 2}
    assert {e.id: e.state for e in host.entries} == {"provider": "active", "consumer": "active"}

    # 停用 provider：consumer 因注入服务消失被一并重建，最终按缺依赖收口为 failed。
    await host.reconcile(profile, overrides=(Patch(id="provider", disabled=True, layer="test"),))
    assert cleanups == ["consumer", "provider", "consumer", "provider"]
    assert {e.id: e.state for e in host.entries} == {"provider": "disabled", "consumer": "failed"}
    assert "dependency_timeout" in next(e for e in host.entries if e.id == "consumer").reason
    await host.stop()
