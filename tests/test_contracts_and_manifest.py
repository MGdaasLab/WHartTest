from __future__ import annotations

import zipfile
from pathlib import Path

import pytest
from pydantic import ValidationError
from wharttest_contracts import (
    CompositionResponse,
    DataSpec,
    PluginManifest,
    SlotItem,
    SourceSpec,
    load_permission_registry,
    load_service_registry,
)
from wharttest_kernel import ManifestError, PluginLoader


def test_composition_v1_forbids_permission_and_license_leakage():
    # Valid Composition v1
    comp = CompositionResponse.model_validate(
        {
            "schemaVersion": 1,
            "etag": "c-1-abc",
            "generatedAt": "2026-11-17T12:00:00Z",
            "expiresAt": "2026-11-17T12:05:00Z",
            "user": {"id": "u-1", "displayName": "张三"},
            "tenant": {"id": "t-1", "name": "默认租户"},
            "project": {"id": "p-1", "name": "示例项目"},
            "menu": [{"id": "projects", "label": "项目", "path": "/projects", "order": 10}],
            "routes": [{"path": "/projects", "page": "projects.page", "contract": "page.route@1"}],
            "slots": {
                "nav.item": [{"id": "projects.nav", "order": 10, "contract": "nav.item@1"}],
            },
            "uiCapabilities": ["export", "ai.chat"],
        }
    )
    assert comp.schema_version == 1

    # C1 Rule 2: Must forbid permissions/features/entitlementHints in CompositionResponse
    with pytest.raises(ValidationError):
        CompositionResponse.model_validate(
            {
                **comp.model_dump(by_alias=True),
                "permissions": ["project.view"],
            }
        )

    # C1 Rule 4: SlotItem must forbid 'permission' and 'when'
    with pytest.raises(ValidationError):
        SlotItem.model_validate(
            {
                "id": "projects.nav",
                "order": 10,
                "contract": "nav.item@1",
                "permission": "project.view",
            }
        )


def test_manifest_v1_source_and_data_ownership_rules():
    # C6.7 & C14: Source plugin in T0 is strictly rejected
    with pytest.raises(ValidationError, match="Source distribution is forbidden in T0"):
        PluginManifest(
            id="io.github.user.bad-t0",
            name="Bad T0 Source",
            kind="integration",
            tier="T0",
            distribution="source",
            source=SourceSpec(
                repo="https://github.com/user/bad",
                ref="v1.0.0",
                checksum="sha256:1234",
            ),
        )

    # Source plugin in T1 without source spec is rejected
    with pytest.raises(ValidationError, match="requires 'source' specification"):
        PluginManifest(
            id="io.github.user.missing-source",
            name="Missing Source Spec",
            kind="integration",
            tier="T1",
            distribution="source",
        )

    # Valid T1 source plugin defaults to free license and data.class='none'
    t1_source = PluginManifest(
        id="io.github.user.good-t1",
        name="Good T1 Source",
        kind="integration",
        tier="T1",
        distribution="source",
        source=SourceSpec(
            repo="https://github.com/user/good",
            ref="v1.0.0",
            checksum="sha256:1234",
        ),
    )
    assert t1_source.license is not None and t1_source.license.free is True
    assert t1_source.effective_data_class == "none"

    # C6.4: primary data class only allowed for kind='core'
    with pytest.raises(ValidationError, match="data.class='primary' is only allowed for kind='core'"):
        PluginManifest(
            id="wharttest.module.bad",
            name="Bad Module",
            kind="module",
            tier="T0",
            data=DataSpec(data_class="primary"),
        )

    # C6.4: T1 plugin cannot own auxiliary schema
    with pytest.raises(ValidationError, match="only allowed for tier='T0'"):
        PluginManifest(
            id="wharttest.integration.bad-t1",
            name="Bad T1 Auxiliary",
            kind="integration",
            tier="T1",
            data=DataSpec(data_class="auxiliary"),
        )

    # C6.3: Wildcard capability is forbidden
    with pytest.raises(ValidationError, match="Wildcard capability is forbidden"):
        PluginManifest(
            id="wharttest.module.wildcard",
            name="Wildcard Cap",
            kind="module",
            tier="T0",
            capabilities=["net:outbound:*"],
        )


def test_manifest_action_permissions_bound():
    """actionPermissions 的体量上限是清单卫生线：96 条放得下，超一条整份拒收。

    插件的域动作随功能自然增长（接口测试插件在数据模型域之前已有 63 条），上限从 64 放宽到 96；
    这里把新线的上下沿钉住，防止无意间退回 64 或被无限放宽。
    """
    base = dict(
        id="com.acme.bound",
        name="Bound",
        kind="module",
        tier="T1",
        data={"class": "none"},
    )

    def entry_with(count: int) -> dict:
        return {
            "transport": "jsonrpc",
            "command": ["python", "-u", "worker.py"],
            "actionPermissions": {f"dom/action-{index}": "project.view" for index in range(count)},
        }

    PluginManifest(**base, entry=entry_with(96))
    with pytest.raises(ValidationError, match="accepts at most 96 entries"):
        PluginManifest(**base, entry=entry_with(97))


def test_ai_jobs_manifest_contract():
    base = dict(
        id="com.acme.ai-jobs",
        name="AI Jobs",
        kind="module",
        tier="T1",
        entry={
            "transport": "jsonrpc",
            "command": ["python", "-u", "worker.py"],
            "actionPermissions": {
                "ai/job-create": "project.view",
                "ai/job-resume": "project.view",
                "ai/job-cancel": "project.view",
                "ai/job-get": "project.view",
                "ai/job-heartbeat": "project.view",
                "ai/job-interrupt": "project.view",
                "ai/prepare-generate": "project.view",
                "ai/parse-generate": "project.view",
                "ai/job-batch": "project.view",
                "ai/job-discard": "project.view",
                "cases/apply-ai": "project.write",
            },
        },
        data={"class": "none"},
    )
    manifest = PluginManifest(**base, aiJobs={"driver": "server"})
    assert manifest.ai_jobs is not None
    assert manifest.ai_jobs.driver == "server"
    # Action names default to the documented convention and serialize as camelCase.
    assert manifest.ai_jobs.start == "ai/job-create"
    payload = manifest.model_dump(by_alias=True)
    assert payload["aiJobs"]["listPending"] == "ai/job-list-pending"
    assert payload["aiJobs"]["markApplied"] == "ai/job-mark-applied"

    # Server-driven jobs need a T1 worker the control plane can drive.
    with pytest.raises(ValidationError, match="only allowed for tier='T1'"):
        PluginManifest(
            id="com.acme.ai-jobs-t2",
            name="AI Jobs T2",
            kind="module",
            tier="T2",
            data={"class": "none"},
            aiJobs={"driver": "server"},
        )
    with pytest.raises(ValidationError, match="aiJobs requires an 'entry'"):
        PluginManifest(
            id="com.acme.ai-jobs-no-entry",
            name="AI Jobs No Entry",
            kind="module",
            tier="T1",
            data={"class": "none"},
            aiJobs={"driver": "server"},
        )
    with pytest.raises(ValidationError, match="Invalid aiJobs action"):
        PluginManifest(**base, aiJobs={"driver": "server", "start": "bad action"})
    # Every declared action carries a permission: the runner bypasses the HTTP gate with the T1
    # client, so an undeclared action must fail closed at manifest load time.
    without_apply = {**base, "entry": {**base["entry"]}}
    without_apply["entry"]["actionPermissions"] = {
        key: value
        for key, value in base["entry"]["actionPermissions"].items()
        if key != "cases/apply-ai"
    }
    with pytest.raises(ValidationError, match="declared in entry.actionPermissions"):
        PluginManifest(**without_apply, aiJobs={"driver": "server"})


def test_binary_wheel_source_scanner_and_dual_source_entry_point(tmp_path: Path):
    loader = PluginLoader()

    # Binary wheel with .pyd only passes
    clean_whl = tmp_path / "clean-1.0.0-cp312-win_amd64.whl"
    with zipfile.ZipFile(clean_whl, "w") as zf:
        zf.writestr("wharttest_plugin/module.cp312-win_amd64.pyd", b"\x00\x01")
        zf.writestr("wharttest.plugin.yaml", "manifestVersion: 1\n")
    ok, forbidden = loader.scan_wheel_no_source(clean_whl)
    assert ok is True
    assert forbidden == []

    # Wheel containing .py or .pyc is rejected by build gate
    dirty_whl = tmp_path / "dirty-1.0.0-py3-none-any.whl"
    with zipfile.ZipFile(dirty_whl, "w") as zf:
        zf.writestr("wharttest_plugin/__init__.py", "print('leak')")
    ok2, forbidden2 = loader.scan_wheel_no_source(dirty_whl)
    assert ok2 is False
    assert "wharttest_plugin/__init__.py" in forbidden2

    # D15: Dual-source entry point mismatch raises ManifestError
    m = PluginManifest(
        id="com.acme.module.functional",
        name="功能测试",
        kind="module",
        tier="T0",
        entry="acme_plugins:functional_module_plugin",
    )
    loader.verify_entry_point_consistency(m, "functional", "acme_plugins:functional_module_plugin")
    with pytest.raises(ManifestError, match="does not match manifest"):
        loader.verify_entry_point_consistency(m, "wrong_name", "acme_plugins:functional_module_plugin")


def test_registries_load_and_validate():
    perm_reg = load_permission_registry()
    svc_reg = load_service_registry()
    # 平台基座生效的权限点
    assert "project.view" in perm_reg.points()
    assert "plugin.manage" in perm_reg.points()
    active = {entry.point for entry in perm_reg.permissions if not entry.deprecated}
    assert {"user.manage", "org.manage", "role.manage"}.issubset(active)
    # 已移除业务域只保留 deprecated 占位，不得当作现存能力
    deprecated = {entry.point for entry in perm_reg.permissions if entry.deprecated}
    assert "security.agent" in deprecated
    assert "requirement.view" in deprecated
    assert "execution.run" in deprecated
    # 服务注册表只登记仍可注入的 L1 核心服务
    assert svc_reg.protocol_map()["identity"] == "IdentityService"
    assert svc_reg.protocol_map()["approvals"] == "ApprovalService"
    assert svc_reg.protocol_map()["audit"] == "AuditService"
    assert "requirements" not in svc_reg.names()
    assert "execution" not in svc_reg.names()


def test_overview_metrics_manifest_contract():
    """清单顶层 ``overview.metrics``（前端插件契约 §9）：只许 T1 + entry 的插件声明；id 在插件内唯一、
    形状收口；上限 8 条。数据经 worker 动作 ``overview/metric`` 供数（权限登记由 HTTP 门校验）。"""
    base = dict(
        id="com.acme.metrics",
        name="Metrics",
        kind="module",
        tier="T1",
        entry={
            "transport": "jsonrpc",
            "command": ["python", "-u", "worker.py"],
            "actionPermissions": {"overview/metric": "project.view"},
        },
    )

    # 合法声明：双语名（含可选的分组显示名 name）+ number / series / distribution 三种格式
    manifest = PluginManifest(
        **base,
        overview={
            "name": "任务",
            "nameEn": "Metrics",
            "metrics": [
                {"id": "tasks-total", "format": "number", "name": "任务总数", "nameEn": "Total tasks"},
                {"id": "tasks-by-status", "format": "distribution", "name": "任务状态分布", "nameEn": "Tasks by status"},
            ],
        },
    )
    assert manifest.overview is not None
    assert [metric.id for metric in manifest.overview.metrics] == ["tasks-total", "tasks-by-status"]
    assert manifest.overview.metrics[0].format == "number"
    assert manifest.overview.name == "任务"
    assert manifest.overview.name_en == "Metrics"
    # 缺省（旧清单没有 name）：回落空串，目录组装时再回落清单 name
    legacy = PluginManifest(
        **base,
        overview={"nameEn": "Metrics", "metrics": [{"id": "x", "format": "number", "name": "n", "nameEn": "n en"}]},
    )
    assert legacy.overview.name == ""
    # camelCase 别名同样可写
    aliased = PluginManifest(
        **base,
        overview={"nameEn": "Metrics", "metrics": [{"id": "x", "format": "series", "name": "n", "nameEn": "n en"}]},
    )
    assert aliased.overview.metrics[0].name_en == "n en"

    # 纯前端（T2 / 无 entry）不能声明——指标没有供数方，宁可拒绝也不给一张死卡
    with pytest.raises(ValidationError, match="overview.metrics is only allowed for tier='T1'"):
        PluginManifest(
            id="com.acme.ui-only",
            name="UI Only",
            kind="ui",
            tier="T2",
            overview={"metrics": [{"id": "x", "format": "number", "name": "n"}]},
        )
    with pytest.raises(ValidationError, match="overview.metrics requires an 'entry' specification"):
        PluginManifest(
            id="com.acme.no-entry",
            name="No Entry",
            kind="module",
            tier="T1",
            overview={"metrics": [{"id": "x", "format": "number", "name": "n"}]},
        )

    # id 形状：小写字母数字与连字符 / 下划线；重复 id 拒收；上限 8 条
    with pytest.raises(ValidationError, match="Invalid overview metric id"):
        PluginManifest(**base, overview={"metrics": [{"id": "Total!", "format": "number", "name": "n"}]})
    with pytest.raises(ValidationError, match="Duplicate overview metric id"):
        PluginManifest(
            **base,
            overview={
                "metrics": [
                    {"id": "x", "format": "number", "name": "n1"},
                    {"id": "x", "format": "series", "name": "n2"},
                ]
            },
        )
    with pytest.raises(ValidationError, match="accepts at most 8 entries"):
        PluginManifest(
            **base,
            overview={
                "metrics": [
                    {"id": f"m-{index}", "format": "number", "name": f"n{index}"} for index in range(9)
                ]
            },
        )
    # 名字清洗：空名拒收、Bidi / 控制字符剥掉、超长拒收
    with pytest.raises(ValidationError, match="name must be non-empty"):
        PluginManifest(**base, overview={"metrics": [{"id": "x", "format": "number", "name": "  "}]})
    cleaned = PluginManifest(**base, overview={"metrics": [{"id": "x", "format": "number", "name": "\u200ena"}]})
    assert cleaned.overview.metrics[0].name == "na"
    with pytest.raises(ValidationError, match="maximum length"):
        PluginManifest(**base, overview={"metrics": [{"id": "x", "format": "number", "name": "长" * 41}]})

    # overview 为空对象（无 metrics）放行：与顶层可选语义一致
    empty_overview = PluginManifest(**base, overview={})
    assert empty_overview.overview is not None and empty_overview.overview.metrics == []


def test_overview_metric_denominator_references_another_plugins_count() -> None:
    """比率指标的分母（``overview.metrics[].denominator``，前端插件契约 §9）：指向另一个插件的计数指标。

    worker 之间不互通，跨插件的比率由宿主取两边的数后合成，所以分母只在清单里声明、形状收口：
    只能挂在 ``number`` 指标上、插件 id 与指标 id 各按自己的形状校验、不能指向自己。
    """
    from typing import Any

    base = dict(
        id="com.acme.ratio",
        name="Ratio",
        kind="module",
        tier="T1",
        entry={
            "transport": "jsonrpc",
            "command": ["python", "-u", "worker.py"],
            "actionPermissions": {"overview/metric": "project.view"},
        },
    )

    def manifest(metric: dict[str, Any]) -> PluginManifest:
        return PluginManifest(**base, overview={"metrics": [metric]})

    # 合法声明：camelCase 与 snake_case 两种写法都收，读出来是同一个对象
    parsed = manifest(
        {
            "id": "coverage",
            "format": "number",
            "name": "覆盖率",
            "nameEn": "Coverage",
            "denominator": {"pluginId": "com.acme.base", "metric": "total"},
        }
    )
    ref = parsed.overview.metrics[0].denominator
    assert (ref.plugin_id, ref.metric) == ("com.acme.base", "total")
    snaked = manifest(
        {
            "id": "coverage",
            "format": "number",
            "name": "覆盖率",
            "denominator": {"plugin_id": "com.acme.base", "metric": "total"},
        }
    )
    assert snaked.overview.metrics[0].denominator == ref
    # 没声明分母的指标照旧是 None
    assert manifest({"id": "plain", "format": "number", "name": "计数"}).overview.metrics[0].denominator is None

    # 只能挂在 number 上：series / distribution 没有可除的 value
    for fmt in ("series", "distribution"):
        with pytest.raises(ValidationError, match="denominator is only allowed on format='number'"):
            manifest(
                {
                    "id": "x",
                    "format": fmt,
                    "name": "n",
                    "denominator": {"pluginId": "com.acme.base", "metric": "total"},
                }
            )
    # 插件 id：Interop 的 id 形态（小写、点分，不带下划线 / 通配）；指标 id：overview 自己的形态
    with pytest.raises(ValidationError, match="Invalid overview denominator pluginId"):
        manifest(
            {
                "id": "x",
                "format": "number",
                "name": "n",
                "denominator": {"pluginId": "com.acme.bad_one", "metric": "total"},
            }
        )
    with pytest.raises(ValidationError, match="Invalid overview denominator metric"):
        manifest(
            {
                "id": "x",
                "format": "number",
                "name": "n",
                "denominator": {"pluginId": "com.acme.base", "metric": "Total!"},
            }
        )
    # 不能指向自己：那等于让宿主替本插件做除法，指到同一条指标还会和自己递归
    with pytest.raises(ValidationError, match="denominator must reference another plugin"):
        manifest(
            {
                "id": "x",
                "format": "number",
                "name": "n",
                "denominator": {"pluginId": "com.acme.ratio", "metric": "total"},
            }
        )
