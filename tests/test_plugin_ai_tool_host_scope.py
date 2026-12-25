"""aiTool 通道的 `_host` 富化（WHTEST-2289）。

页面动作由 dispatch_plugin_http 注入项目出网白名单与按 environmentId 解析的项目环境；模型
工具调用直连 worker、不经 dispatch。这里钉住宿主侧富化函数与 invoker 接线：

- 富化按清单声明开（outbound:http → 项目策略白名单；environment:read → AI 只读环境摘要整表
  + 按调用参数解析环境）；
- 白名单读不到就等于没有（守卫缺省拒绝），摘要读不到 / 数据源缺失回空表，环境
  environment_not_found 不注入交给插件旧库兜底，其它错误原样上抛；
- invoker 把富化结果并进钉住的 `_host`（富化键覆盖、钉住键保留）。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from wharttest_ai import (
    PLATFORM_TOOL_REGISTRY,
    get_platform_tool,
    make_plugin_ai_tool_name,
    plugin_tool_host_context,
    register_active_plugin_ai_tools,
)
from wharttest_contracts import ServiceError
from wharttest_server.plugin_ai_service import enrich_plugin_ai_tool_host_scope

PLUGIN_ID = "com.wharttest.api-testing"


def _manifest(capabilities: list[str], scope: str = "project") -> Any:
    return SimpleNamespace(capabilities=capabilities, client=SimpleNamespace(scope=scope))


def _rt(
    *,
    manifest: Any,
    allowed_targets: Any = ("127.0.0.0/8", "localhost"),
    resolve: Any = None,
    policy_error: Exception | None = None,
    describe: Any = None,
) -> Any:
    async def _resolve(tenant_id: str, project_id: str, environment_id: str) -> dict[str, Any]:
        if resolve is not None:
            return resolve(tenant_id, project_id, environment_id)
        return {"id": environment_id, "name": "解析出的环境", "baseUrl": "https://sut.test"}

    async def _describe(tenant_id: str, project_id: str) -> dict[str, Any]:
        if describe is not None:
            return describe(tenant_id, project_id)
        return {"items": []}

    def _policy(project_id: str) -> Any:
        if policy_error is not None:
            raise policy_error
        return SimpleNamespace(outbound=SimpleNamespace(allowed_targets=allowed_targets))

    host = SimpleNamespace(entries=[SimpleNamespace(id=PLUGIN_ID, manifest=manifest)])
    return SimpleNamespace(
        host=host,
        core=SimpleNamespace(
            identity=SimpleNamespace(get_project_policy=_policy),
            project_config=SimpleNamespace(resolve_environment_runtime=_resolve, describe_environments_for_ai=_describe),
        ),
    )


async def test_enriches_outbound_targets_and_environment_for_a_capable_plugin() -> None:
    rt = _rt(manifest=_manifest(["outbound:http", "environment:read"]))
    scope = {"tenantId": "t-1", "projectId": "p-1", "userId": "u-1", "userDisplayName": "Tester"}
    extra = await enrich_plugin_ai_tool_host_scope(rt, PLUGIN_ID, scope, {"environmentId": " env-9 "})
    assert extra == {
        "outboundTargets": ["127.0.0.0/8", "localhost"],
        # 摘要数据源缺失（裁剪运行时）时回空表，不阻塞富化的其余键。
        "environmentSummaries": [],
        "environment": {"id": "env-9", "name": "解析出的环境", "baseUrl": "https://sut.test"},
    }
    # 富化只产增量，合并由 invoker 完成：钉住的回合坐标不被改动。
    assert "outboundTargets" not in scope and "environment" not in scope


async def test_environment_summaries_are_injected_for_the_read_capability() -> None:
    """get_environment 读的 `_host.environmentSummaries` 必须随 environment:read 注入。

    没有它，aiTool 通道（平台对话 / 外部 agent 经平台 MCP）的只读环境查询对所有项目都回
    「未注入环境摘要」空表——只有插件 AI 任务回合那条路钉过摘要，其余通道全部落空。
    """
    describe_calls: list[tuple[str, str]] = []

    def _describe(tenant_id: str, project_id: str) -> dict[str, Any]:
        describe_calls.append((tenant_id, project_id))
        return {
            "items": [
                {"id": "env-1", "name": "测试环境", "baseUrl": "https://sut.test", "isDefault": True},
                {"id": "", "name": "无 id 的脏行"},  # 缺 id 的行被服务端摘要透传前的过滤丢弃
            ]
        }

    rt = _rt(manifest=_manifest(["environment:read"]), describe=_describe)
    extra = await enrich_plugin_ai_tool_host_scope(
        rt, PLUGIN_ID, {"tenantId": "t-2", "projectId": "p-9"}, {}
    )
    assert [item["id"] for item in extra["environmentSummaries"]] == ["env-1"]
    assert describe_calls == [("t-2", "p-9")]
    # 未声明能力的清单不注入摘要。
    bare = _rt(manifest=_manifest([]), describe=_describe)
    assert await enrich_plugin_ai_tool_host_scope(bare, PLUGIN_ID, {"tenantId": "t-1", "projectId": "p-1"}, {}) == {}


async def test_environment_summary_source_failure_yields_empty_table() -> None:
    def _describe(_tenant: str, _project: str) -> dict[str, Any]:
        raise ServiceError("project_not_found", "项目不存在。")

    rt = _rt(manifest=_manifest(["environment:read"]), describe=_describe)
    extra = await enrich_plugin_ai_tool_host_scope(rt, PLUGIN_ID, {"tenantId": "t-1", "projectId": "p-1"}, {})
    assert extra == {"environmentSummaries": []}


async def test_policy_read_failure_means_no_whitelist_not_a_wrong_one() -> None:
    rt = _rt(manifest=_manifest(["outbound:http"]), policy_error=RuntimeError("policy store boom"))
    extra = await enrich_plugin_ai_tool_host_scope(
        rt, PLUGIN_ID, {"tenantId": "t-1", "projectId": "p-1"}, {}
    )
    assert extra == {"outboundTargets": []}  # 缺省拒绝，绝不错发半份名单


async def test_non_project_or_undeclared_plugins_get_nothing() -> None:
    scope = {"tenantId": "t-1", "projectId": "p-1"}
    # 平台级插件（client.scope != project）两个开关都不开。
    platform = _rt(manifest=_manifest(["outbound:http", "environment:read"], scope="platform"))
    assert (
        await enrich_plugin_ai_tool_host_scope(platform, PLUGIN_ID, scope, {"environmentId": "e"})
        == {}
    )
    # 未声明能力的清单同样不富化。
    bare = _rt(manifest=_manifest([]))
    assert (
        await enrich_plugin_ai_tool_host_scope(bare, PLUGIN_ID, scope, {"environmentId": "e"}) == {}
    )
    # 清单找不到 / 项目上下文缺失：直接 None（不富化，worker 侧守卫缺省拒绝）。
    ghost = _rt(manifest=_manifest(["outbound:http"]))
    assert await enrich_plugin_ai_tool_host_scope(ghost, "com.wharttest.other", scope, {}) is None
    assert await enrich_plugin_ai_tool_host_scope(ghost, PLUGIN_ID, {"tenantId": "t-1"}, {}) is None


async def test_environment_not_found_is_skipped_but_other_errors_short_circuit() -> None:
    def _resolve(_tenant: str, _project: str, environment_id: str) -> dict[str, Any]:
        if environment_id == "env-legacy":
            raise ServiceError("environment_not_found", "环境不存在。")
        raise ServiceError("environment_secret_unavailable", "数据库密钥不可用。")

    rt = _rt(manifest=_manifest(["environment:read"]), resolve=_resolve)
    scope = {"tenantId": "t-1", "projectId": "p-1"}
    # 老插件旧库环境的 id：不注入，交给插件按旧数据兜底（与页面 dispatch 同口径）。
    legacy = await enrich_plugin_ai_tool_host_scope(
        rt, PLUGIN_ID, scope, {"environmentId": "env-legacy"}
    )
    assert legacy == {"environmentSummaries": []}
    # 其它环境错误（密钥不可用等）原样上抛，与页面同一短路。
    try:
        await enrich_plugin_ai_tool_host_scope(rt, PLUGIN_ID, scope, {"environmentId": "env-broken"})
    except ServiceError as exc:
        assert exc.code == "environment_secret_unavailable"
    else:  # pragma: no cover - 断言失败兜底
        raise AssertionError("environment_secret_unavailable must short-circuit")


async def test_no_environment_id_in_payload_never_resolves() -> None:
    resolved: list[str] = []

    async def _resolve(_tenant: str, _project: str, environment_id: str) -> dict[str, Any]:
        resolved.append(environment_id)
        return {"id": environment_id}

    rt = _rt(manifest=_manifest(["environment:read"]), resolve=_resolve)
    extra = await enrich_plugin_ai_tool_host_scope(
        rt, PLUGIN_ID, {"tenantId": "t-1", "projectId": "p-1"}, {}
    )
    # 没选环境就不解密：与页面 dispatch 同一触发条件（payload 带 environmentId 才解析）。
    assert extra == {"environmentSummaries": []} and resolved == []


async def test_enriches_environment_summaries_for_interactive_chat_tools() -> None:
    summaries = [
        {
            "id": "env-1",
            "name": "测试环境",
            "baseUrl": "https://sut.test",
            "isDefault": True,
            "variables": [{"key": "API_PREFIX", "value": "/api"}],
            "headerNames": ["Authorization"],
        }
    ]

    async def _describe(_tenant: str, _project: str) -> dict[str, Any]:
        return {"items": summaries}

    rt = _rt(manifest=_manifest(["environment:read"]))
    rt.core.project_config.describe_environments_for_ai = _describe
    scope = {"tenantId": "t-1", "projectId": "p-1", "userId": "u-1"}

    extra = await enrich_plugin_ai_tool_host_scope(rt, PLUGIN_ID, scope, {})
    assert extra == {
        "environmentSummaries": [{**summaries[0], "globalVariables": []}]
    }

    # 非项目级或未声明 environment:read 的插件不注入环境摘要。
    platform = _rt(manifest=_manifest(["environment:read"], scope="platform"))
    platform.core.project_config.describe_environments_for_ai = _describe
    assert await enrich_plugin_ai_tool_host_scope(platform, PLUGIN_ID, scope, {}) == {}

    bare = _rt(manifest=_manifest(["outbound:http"]))
    bare.core.project_config.describe_environments_for_ai = _describe
    bare_extra = await enrich_plugin_ai_tool_host_scope(bare, PLUGIN_ID, scope, {})
    assert "environmentSummaries" not in bare_extra
    assert bare_extra == {"outboundTargets": ["127.0.0.0/8", "localhost"]}


# ---------- invoker 接线：富化并进钉住的 `_host` ----------


class _CaptureClient:
    def __init__(self) -> None:
        self.payloads: list[dict[str, Any]] = []

    async def invoke(
        self, action: str, payload: dict[str, Any], tenant: str = "t-1", timeout: float = 60.0
    ) -> dict[str, Any]:
        self.payloads.append(payload)
        return {"ok": True}


async def _enricher(
    plugin_id: str, host_scope: dict[str, Any], payload: dict[str, Any]
) -> dict[str, Any] | None:
    return {"outboundTargets": ["127.0.0.0/8"], "environment": {"id": "env-9"}}


async def test_invoker_merges_enrichment_into_the_pinned_host_scope() -> None:
    manifest = _manifest(["outbound:http", "environment:read"])
    # 注册循环按清单 ai_tools 声明装配：给桩一个最小声明，富化断言才能落到真实 invoker 上。
    manifest.ai_tools = [
        SimpleNamespace(
            name="probe",
            mode="read",
            action="probe",
            description="probe",
            input_schema={"type": "object"},
        )
    ]
    client = _CaptureClient()
    host = SimpleNamespace(
        entries=[SimpleNamespace(id=PLUGIN_ID, state="active", manifest=manifest)],
        contributions=[SimpleNamespace(plugin_id=PLUGIN_ID, point="t1.client", value=client)],
    )
    tool_name = make_plugin_ai_tool_name(PLUGIN_ID, "probe")
    registered = register_active_plugin_ai_tools(
        host,
        action_authorizer=lambda _pid, _action: True,
        host_scope_enricher=_enricher,
    )
    try:
        assert tool_name in registered
        tool = get_platform_tool(tool_name)
        pinned = {"tenantId": "t-1", "projectId": "p-1", "userId": "u-1", "userDisplayName": "Tester"}
        with plugin_tool_host_context(pinned):
            result = await tool.handler(tool.input_model.model_validate({"environmentId": "env-9"}))
        assert result == {"ok": True}
    finally:
        PLATFORM_TOOL_REGISTRY.remove_all_for_owner("manifest_ai", PLUGIN_ID)
    sent = client.payloads[0]
    # 富化键进了 `_host`，钉住的回合键原样保留，模型带的裸参数不受影响。
    assert sent["_host"]["outboundTargets"] == ["127.0.0.0/8"]
    assert sent["_host"]["environment"] == {"id": "env-9"}
    assert sent["_host"]["userId"] == "u-1" and sent["_host"]["tenantId"] == "t-1"
    assert sent["environmentId"] == "env-9"


async def test_invoker_checks_project_plugin_access_with_tool_mode() -> None:
    manifest = _manifest(["environment:read"])
    manifest.ai_tools = [
        SimpleNamespace(
            name="probe_read", mode="read", action="probe-read", description="read",
            input_schema={"type": "object"},
        ),
        SimpleNamespace(
            name="probe_write", mode="write", action="probe-write", description="write",
            input_schema={"type": "object"},
        ),
    ]
    client = _CaptureClient()
    host = SimpleNamespace(
        entries=[SimpleNamespace(id=PLUGIN_ID, state="active", manifest=manifest)],
        contributions=[SimpleNamespace(plugin_id=PLUGIN_ID, point="t1.client", value=client)],
    )
    calls: list[tuple[str, str, str]] = []

    async def deny_project(plugin_id: str, method: str, host_scope: dict[str, Any]) -> None:
        calls.append((plugin_id, method, str(host_scope.get("projectId") or "")))
        raise ServiceError("plugin_denied_by_project", "插件未在当前项目中授权使用")

    read_name = make_plugin_ai_tool_name(PLUGIN_ID, "probe_read")
    write_name = make_plugin_ai_tool_name(PLUGIN_ID, "probe_write")
    registered = register_active_plugin_ai_tools(
        host,
        action_authorizer=lambda _pid, _action: True,
        project_access_authorizer=deny_project,
    )
    try:
        assert read_name in registered and write_name in registered
        read_tool = get_platform_tool(read_name)
        write_tool = get_platform_tool(write_name)
        pinned = {"tenantId": "t-1", "projectId": "p-deny", "userId": "u-1"}
        with plugin_tool_host_context(pinned):
            read_result = await read_tool.handler(read_tool.input_model.model_validate({}))
            write_result = await write_tool.handler(write_tool.input_model.model_validate({}))
        assert read_result["ok"] is False and read_result["code"] == "plugin_denied_by_project"
        assert write_result["ok"] is False and write_result["code"] == "plugin_denied_by_project"
        assert calls == [(PLUGIN_ID, "GET", "p-deny"), (PLUGIN_ID, "POST", "p-deny")]
        assert client.payloads == []
    finally:
        PLATFORM_TOOL_REGISTRY.remove_all_for_owner("manifest_ai", PLUGIN_ID)
