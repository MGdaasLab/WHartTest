"""宿主实现的插件 AI 工具（清单 aiTools ``provider: host``）。

- 声明仍在插件清单（aiTools + ``entry.actionPermissions``），实现与写路径在宿主
  （``plugin_ai_host_tools``）：同一道权限门，载荷里的 ``_host`` 在 invoker 处剥离；
- ``set_environment_variables`` 只写环境级变量：键名 / 值规则与环境保存同源、已有同名变量
  要显式 ``overwrite``、写路径与项目配置页面同源（同一个服务方法 + recheck 复查）；
- invoker 分发：``provider: host`` 的清单工具走 ``host_action_invoker``；宿主没提供实现时
  不注册（fail-closed）；纯宿主工具的插件没有 T1 通道也能注册；
- 工具模式挂载：宿主工具不进 ``aiJobs.tools`` 的全有全无预检，由
  ``resolve_bridge_job_tools`` 按发起人权限逐个附加（缺权限的用户照常生成）。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError
from wharttest_ai.plugin_ai_tools import (
    make_plugin_ai_tool_name,
    register_active_plugin_ai_tools,
)
from wharttest_ai.tools import (
    PLATFORM_TOOL_REGISTRY,
    get_platform_tool,
    get_platform_tool_owner,
)
from wharttest_contracts import PluginAiToolSpec, PluginManifest, ServiceError
from wharttest_server.plugin_ai_host_tools import invoke_host_plugin_action
from wharttest_server.plugin_ai_service import resolve_bridge_job_tools

PID = "com.wharttest.api-testing"
HOST_ACTION = "environment.set-variables"
HOST_TOOL = {
    "name": "set_environment_variables",
    "description": "把运行时值写进指定环境的变量。",
    "action": HOST_ACTION,
    "mode": "write",
    "provider": "host",
    "inputSchema": {
        "type": "object",
        "required": ["environmentId", "items"],
        "properties": {
            "environmentId": {"type": "string"},
            "items": {"type": "array"},
            "overwrite": {"type": "boolean"},
        },
    },
}
READ_TOOL = {"name": "list_apis", "action": "ai/list-apis", "mode": "read"}
HOST_SCOPE = {
    "tenantId": "t-1",
    "projectId": "p-1",
    "userId": "u-1",
    "userDisplayName": "测试者",
}


def _manifest(**overrides: Any) -> PluginManifest:
    data: dict[str, Any] = {
        "manifestVersion": 1,
        "id": PID,
        "name": "接口测试",
        "version": "0.1.0",
        "kind": "module",
        "tier": "T1",
        "distribution": "binary",
        "data": {"class": "none"},
        "entry": {
            "transport": "jsonrpc",
            "command": ["python", "-u", "worker.py"],
            "actionPermissions": {
                HOST_ACTION: "project.environment.manage",
                "ai/list-apis": "project.view",
            },
        },
        "aiTools": [READ_TOOL, HOST_TOOL],
    }
    data.update(overrides)
    return PluginManifest.model_validate(data)


class _FakeEntry:
    def __init__(self, manifest: Any) -> None:
        self.id = PID
        self.state = "active"
        self.manifest = manifest


class _FakeContrib:
    plugin_id = PID
    point = "t1.client"
    value = object()


class _FakeHost:
    def __init__(self, manifest: Any, *, with_t1: bool = True) -> None:
        self.entries = [_FakeEntry(manifest)]
        self.contributions = [_FakeContrib()] if with_t1 else []


class _FakeIdentity:
    current_tenant_id = "t-1"

    def get_project(self, project_id: str) -> Any:
        return SimpleNamespace(status="active")


class _FakeConfig:
    def __init__(self, environments: list[dict[str, Any]], *, fail: Exception | None = None) -> None:
        self.environments = environments
        self.fail = fail
        self.updates: list[dict[str, Any]] = []

    async def list_environments(self, tenant_id: str, project_id: str) -> dict[str, Any]:
        return {"items": self.environments, "total": len(self.environments), "global": {"variables": []}}

    async def update_environment(
        self,
        tenant_id: str,
        project_id: str,
        actor: tuple[str, str],
        environment_id: str,
        body: Any,
        *,
        recheck: Any,
    ) -> dict[str, Any]:
        self.updates.append(
            {
                "tenant": tenant_id,
                "project": project_id,
                "actor": actor,
                "environmentId": environment_id,
                "body": body,
                "recheck": recheck,
            }
        )
        if self.fail is not None:
            raise self.fail
        return {"id": environment_id}


def _rt(config: Any) -> SimpleNamespace:
    return SimpleNamespace(core=SimpleNamespace(project_config=config, identity=_FakeIdentity()))


def _env(variables: list[dict[str, str]] | None = None) -> dict[str, Any]:
    return {"id": "env-1", "name": "测试环境", "variables": variables if variables is not None else [{"key": "keep", "value": "k"}]}


def _register(
    manifest: PluginManifest,
    handler: Any,
    *,
    with_t1: bool = True,
    allowed: Any = None,
) -> list[str]:
    registered = register_active_plugin_ai_tools(
        _FakeHost(manifest, with_t1=with_t1),
        action_authorizer=allowed or (lambda pid, action: True),
        host_context_resolver=lambda: dict(HOST_SCOPE),
        host_action_invoker=handler,
    )
    return registered


# ---------- 契约：provider 字段 ----------


def test_ai_tool_spec_provider_defaults_to_t1_and_accepts_host() -> None:
    spec = PluginAiToolSpec.model_validate({"name": "a_tool", "action": "x/y"})
    assert spec.provider == "t1"
    host = PluginAiToolSpec.model_validate({"name": "a_tool", "action": "x/y", "provider": "host"})
    assert host.provider == "host"
    with pytest.raises(ValidationError):
        PluginAiToolSpec.model_validate({"name": "a_tool", "action": "x/y", "provider": "kernel"})


# ---------- invoker 分发 ----------


def test_host_tool_registers_routes_to_the_handler_and_strips_model_host() -> None:
    calls: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = []

    async def handler(
        plugin_id: str, action: str, payload: dict[str, Any], host_scope: dict[str, Any]
    ) -> dict[str, Any]:
        calls.append((plugin_id, action, payload, host_scope))
        return {"ok": True}

    registered = _register(_manifest(), handler)
    full_name = make_plugin_ai_tool_name(PID, "set_environment_variables")
    assert registered == [make_plugin_ai_tool_name(PID, "list_apis"), full_name]
    try:
        tool = get_platform_tool(full_name)
        assert tool is not None and tool.mode == "写"
        res = asyncio.run(
            tool.handler(
                tool.input_model.model_validate(
                    {
                        "environmentId": "env-1",
                        "items": [{"key": "token", "value": "v"}],
                        "_host": {"userId": "intruder"},
                    }
                )
            )
        )
        assert res["ok"] is True
        plugin_id, action, payload, host_scope = calls[0]
        assert (plugin_id, action) == (PID, HOST_ACTION)
        # 模型塞进来的 `_host` 在 invoker 处剥掉；宿主作用域来自服务端钉住的上下文
        assert "_host" not in payload
        assert host_scope["userId"] == "u-1" and host_scope["projectId"] == "p-1"
    finally:
        PLATFORM_TOOL_REGISTRY.remove_all_for_owner("manifest_ai", PID)


def test_host_tool_passes_the_same_permission_gate() -> None:
    calls: list[str] = []

    def handler(*_args: Any) -> dict[str, Any]:
        calls.append("called")
        return {"ok": True}

    _register(_manifest(), handler, allowed=lambda pid, action: False)
    full_name = make_plugin_ai_tool_name(PID, "set_environment_variables")
    try:
        tool = get_platform_tool(full_name)
        res = asyncio.run(
            tool.handler(tool.input_model.model_validate({"environmentId": "e", "items": []}))
        )
        assert res["ok"] is False and res["code"] == "permission_denied"
        assert calls == []
    finally:
        PLATFORM_TOOL_REGISTRY.remove_all_for_owner("manifest_ai", PID)


def test_host_tool_without_a_host_implementation_is_not_registered() -> None:
    manifest = _manifest()
    registered = register_active_plugin_ai_tools(
        _FakeHost(manifest),
        action_authorizer=lambda pid, action: True,
        host_action_invoker=None,
    )
    # 宿主工具跳过（fail-closed），t1 工具照常注册
    assert registered == [make_plugin_ai_tool_name(PID, "list_apis")]
    PLATFORM_TOOL_REGISTRY.remove_all_for_owner("manifest_ai", PID)


def test_plugin_with_only_host_tools_needs_no_t1_channel() -> None:
    calls: list[str] = []

    def handler(*_args: Any) -> dict[str, Any]:
        calls.append("called")
        return {"ok": True}

    manifest = _manifest(aiTools=[HOST_TOOL])
    registered = _register(manifest, handler, with_t1=False)
    assert registered == [make_plugin_ai_tool_name(PID, "set_environment_variables")]
    PLATFORM_TOOL_REGISTRY.remove_all_for_owner("manifest_ai", PID)
    assert calls == []


# ---------- set_environment_variables（宿主处理器） ----------


def _run(config: Any, payload: dict[str, Any]) -> dict[str, Any]:
    return asyncio.run(invoke_host_plugin_action(_rt(config), PID, HOST_ACTION, payload, dict(HOST_SCOPE)))


def test_unknown_host_action_is_refused() -> None:
    res = asyncio.run(invoke_host_plugin_action(_rt(_FakeConfig([])), PID, "other.do", {}, dict(HOST_SCOPE)))
    assert res["ok"] is False and res["code"] == "invalid_input"


def test_missing_environment_id_or_project_is_refused() -> None:
    config = _FakeConfig([_env()])
    res = _run(config, {"items": [{"key": "token", "value": "v"}]})
    assert res["ok"] is False and res["code"] == "invalid_input"
    res = _run(config, {"environmentId": "env-1", "items": [{"key": "token", "value": "v"}]})
    assert res["ok"] is True  # 正常路径，确认夹具本身可用
    no_project = asyncio.run(
        invoke_host_plugin_action(
            _rt(config), PID, HOST_ACTION, {"environmentId": "env-1", "items": [{"key": "a", "value": "b"}]}, {"tenantId": "t-1"}
        )
    )
    assert no_project["ok"] is False and no_project["code"] == "project_required"


@pytest.mark.parametrize(
    "items",
    [
        [],
        "not-a-list",
        [{"key": "1bad", "value": "v"}],
        [{"key": "token"}, {"key": "token", "value": "x"}],
        [{"key": "token", "value": 1}],
        [{"key": "token", "value": "v" * 4097}],
        [{"key": "a", "value": "1"}, {"key": "A", "value": "2"}],
        [{"key": f"k{i}", "value": "v"} for i in range(21)],
    ],
)
def test_invalid_items_are_refused_with_a_model_readable_message(items: Any) -> None:
    config = _FakeConfig([_env()])
    res = _run(config, {"environmentId": "env-1", "items": items})
    assert res["ok"] is False and res["code"] == "invalid_input"
    assert res["message"]


def test_unknown_environment_is_refused() -> None:
    config = _FakeConfig([_env()])
    res = _run(config, {"environmentId": "env-x", "items": [{"key": "token", "value": "v"}]})
    assert res["ok"] is False and res["code"] == "environment_not_found"


def test_new_variables_append_and_reach_the_service_with_recheck_and_actor() -> None:
    config = _FakeConfig([_env()])
    res = _run(
        config,
        {"environmentId": "env-1", "items": [{"key": "token", "value": "tok"}, {"key": "another", "value": "v"}]},
    )
    assert res["ok"] is True and res["created"] == ["token", "another"] and res["updated"] == []
    update = config.updates[0]
    assert update["environmentId"] == "env-1"
    assert update["body"] == {"variables": [{"key": "keep", "value": "k"}, {"key": "token", "value": "tok"}, {"key": "another", "value": "v"}]}
    assert update["actor"] == ("u-1", "测试者")
    # recheck 是入口级复查（可见 → 归档），调用不抛即通过
    assert update["recheck"]() == "t-1"


def test_existing_variable_requires_explicit_overwrite() -> None:
    config = _FakeConfig([_env()])
    res = _run(config, {"environmentId": "env-1", "items": [{"key": "keep", "value": "new"}]})
    assert res["ok"] is False and res["code"] == "variable_exists"
    assert res["existing"] == ["keep"]
    assert config.updates == []
    res = _run(config, {"environmentId": "env-1", "items": [{"key": "keep", "value": "new"}], "overwrite": True})
    assert res["ok"] is True and res["updated"] == ["keep"] and res["created"] == []
    merged = config.updates[0]["body"]["variables"]
    assert merged == [{"key": "keep", "value": "new"}]


def test_same_variable_name_is_matched_case_insensitively() -> None:
    config = _FakeConfig([_env(variables=[{"key": "Token", "value": "old"}])])
    res = _run(config, {"environmentId": "env-1", "items": [{"key": "token", "value": "new"}]})
    assert res["ok"] is False and res["code"] == "variable_exists"
    res = _run(config, {"environmentId": "env-1", "items": [{"key": "token", "value": "new"}], "overwrite": True})
    assert res["ok"] is True
    # 覆盖保留测试人员起的原键名拼写，只在原位替换值
    assert config.updates[-1]["body"]["variables"] == [{"key": "Token", "value": "new"}]


def test_service_errors_surface_with_their_code() -> None:
    config = _FakeConfig([_env()], fail=ServiceError("invalid_variables", "变量名不合法", http_status=400))
    res = _run(config, {"environmentId": "env-1", "items": [{"key": "token", "value": "v"}]})
    assert res["ok"] is False and res["code"] == "invalid_variables"
    bare = _rt(SimpleNamespace(core=SimpleNamespace(identity=_FakeIdentity())))
    res = asyncio.run(invoke_host_plugin_action(bare, PID, HOST_ACTION, {"environmentId": "e", "items": [{"key": "a", "value": "b"}]}, dict(HOST_SCOPE)))
    assert res["ok"] is False and res["code"] == "environment_unavailable"


# ---------- 工具模式挂载：按发起人权限附加，不进全有全无预检 ----------


def _job_tools(rt: Any, manifest: PluginManifest, tools: list[str]) -> list[str]:
    return asyncio.run(
        resolve_bridge_job_tools(
            rt,
            caller_pid=PID,
            caller_manifest=manifest,
            project_id=None,
            spec=SimpleNamespace(tools=tools),
        )
    )


def test_job_tools_append_host_tool_when_the_owner_holds_the_permission() -> None:
    manifest = _manifest()
    _register(manifest, lambda *args: {"ok": True})
    try:
        rt = SimpleNamespace(allowed=lambda permission: True)
        names = _job_tools(rt, manifest, ["list_apis"])
        assert make_plugin_ai_tool_name(PID, "list_apis") in names
        assert make_plugin_ai_tool_name(PID, "set_environment_variables") in names
    finally:
        PLATFORM_TOOL_REGISTRY.remove_all_for_owner("manifest_ai", PID)


def test_job_tools_skip_host_tool_when_the_owner_lacks_the_permission() -> None:
    manifest = _manifest()
    _register(manifest, lambda *args: {"ok": True})
    try:
        # list_apis 的 project.view 放行，environment.set-variables 的 manage 点拒绝：
        # 只跳过宿主工具，任务照常挂载其余工具（不降级为整批失败）。
        rt = SimpleNamespace(allowed=lambda permission: permission != "project.environment.manage")
        names = _job_tools(rt, manifest, ["list_apis"])
        assert make_plugin_ai_tool_name(PID, "list_apis") in names
        assert make_plugin_ai_tool_name(PID, "set_environment_variables") not in names
    finally:
        PLATFORM_TOOL_REGISTRY.remove_all_for_owner("manifest_ai", PID)


def test_job_tool_owner_mismatch_is_refused_for_host_tools_too() -> None:
    """注册归属 / action 不一致按 misconfigured 逻辑跳过：绝不挂别的插件同名工具。

    注册全名归一化插件 ID（`.` / `-` 归一成 `_`），只差标点的两个插件 ID 才会撞同一个名字。
    """
    manifest = _manifest()
    other_pid = "com.wharttest.api_testing"
    register_active_plugin_ai_tools(
        SimpleNamespace(
            entries=[SimpleNamespace(id=other_pid, state="active", manifest=manifest)],
            contributions=[SimpleNamespace(plugin_id=other_pid, point="t1.client", value=object())],
        ),
        action_authorizer=lambda pid, action: True,
        host_context_resolver=lambda: dict(HOST_SCOPE),
        host_action_invoker=lambda *args: {"ok": True},
    )
    try:
        rt = SimpleNamespace(allowed=lambda permission: True)
        names = _job_tools(rt, manifest, [])
        # 宿主工具注册在 other_pid 名下，本插件的附加段按归属校验跳过
        assert make_plugin_ai_tool_name(PID, "set_environment_variables") not in names
        assert get_platform_tool_owner(make_plugin_ai_tool_name(PID, "set_environment_variables")) == other_pid
    finally:
        PLATFORM_TOOL_REGISTRY.remove_all_for_owner("manifest_ai", other_pid)
