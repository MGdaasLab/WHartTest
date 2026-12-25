"""环境只读工具（get_environment → environment/summary）的服务端注入单测。

host.ai.complete 回合内的 aiTool 调用不经 T1 HTTP dispatch（AgentScope 工具执行器直连
T1 worker），没有按所选 id 解析注入的 _host.environment。对声明 environment:read 的项目级
插件（ui-automation / test-cases / api-testing），prepare_plugin_ai_turn 在本轮工具调用的
可信 _host（host_tool_scope）里钉上 AI 只读环境摘要（describe_environments_for_ai），
模型经插件只读工具主动查询环境地址、变量与测试账号。这里钉住三件事：声明才注入、
整条透传服务层已脱敏的 AI 视图（请求头值 / 函数内容 / 数据库密钥值服务层已剥）、
数据源缺失 / 出错时空表降级不阻塞回合。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from wharttest_contracts import PluginManifest, ServiceError
from wharttest_server.plugin_ai_service import (
    _environment_summaries_for_tools,
    _plugin_wants_environment_read,
    prepare_plugin_ai_turn,
)

PID = "com.wharttest.ui-automation"


def _manifest(*, capabilities: list[str] | None = None, client_scope: str | None = "project") -> PluginManifest:
    data: dict[str, Any] = {
        "manifestVersion": 1,
        "id": PID,
        "name": "UI Automation",
        "version": "0.1.0",
        "kind": "module",
        "tier": "T1",
        "distribution": "binary",
        "data": {"class": "none"},
        "entry": {"transport": "jsonrpc", "command": ["python", "-u", "worker.py"], "actionPermissions": {}},
    }
    if capabilities is not None:
        data["capabilities"] = capabilities
    if client_scope is not None:
        data["client"] = {"runtime": "iframe", "entry": "frontend/dist/index.html", "scope": client_scope}
    return PluginManifest.model_validate(data)


class _Runtime:
    """Just enough runtime for one bridge turn: the model and the environment data source."""

    def __init__(
        self,
        *,
        summaries: Any = None,
        broken: bool = False,
        no_source: bool = False,
        resolved: Any = None,
        resolve_code: str | None = None,
    ) -> None:
        model = {"id": "m-1", "name": "default", "modelId": "default"}
        config: dict[str, Any] = {}
        if no_source:
            config = {}
        elif broken:
            async def _broken(_tenant: str, _project: str) -> dict[str, Any]:
                raise ServiceError("db_unavailable", "环境库暂不可用", http_status=503)

            config = {"describe_environments_for_ai": _broken}
        else:
            async def _source(_tenant: str, _project: str) -> dict[str, Any]:
                return {
                    "items": [
                        {
                            "id": "env-1",
                            "name": "Staging",
                            "baseUrl": "https://sut.test",
                            "isDefault": True,
                            "variables": [{"key": "K", "value": "v"}],
                            "headerNames": ["X-Auth"],
                            "database": {"secretId": "s"},
                            "testAccounts": [{"account": "alice", "password": "p1", "role": "admin"}],
                        }
                    ],
                }

            config = {"describe_environments_for_ai": _source}
        if resolve_code is not None:
            async def _resolve(_tenant: str, _project: str, _env_id: str) -> dict[str, Any]:
                raise ServiceError(resolve_code, "环境不可用", http_status=400)

            config["resolve_environment_runtime"] = _resolve
        elif resolved is not None:
            async def _resolve(_tenant: str, _project: str, env_id: str) -> dict[str, Any]:
                assert env_id == "env-1"
                return resolved

            config["resolve_environment_runtime"] = _resolve
        self.summaries = summaries
        self.core = SimpleNamespace(
            identity=SimpleNamespace(
                current_display_name="Tester",
                get_project_policy=lambda _pid: SimpleNamespace(model_dump=lambda **_kw: {}),
            ),
            project_config=SimpleNamespace(**config),
            ai_gateway=SimpleNamespace(
                resolve_chat_model=lambda _mid, *, project_policy, project_models: model,
            ),
        )


async def _prepare(rt: Any, manifest: PluginManifest) -> Any:
    return await prepare_plugin_ai_turn(
        rt,
        plugin_id=PID,
        tenant_id="t-1",
        user_id="u-1",
        project_id="proj-1",
        body={"prompt": "生成 UI 用例", "enablePluginReadTools": True},
        plugin_manifest=manifest,
    )


def test_capability_gate_needs_declaration_and_project_scope() -> None:
    assert _plugin_wants_environment_read(_manifest(capabilities=["environment:read"])) is True
    assert _plugin_wants_environment_read(_manifest(capabilities=["outbound:http"])) is False
    assert _plugin_wants_environment_read(_manifest(capabilities=["environment:read"], client_scope="platform")) is False
    assert _plugin_wants_environment_read(_manifest(capabilities=["environment:read"], client_scope=None)) is False
    assert _plugin_wants_environment_read(None) is False


async def test_env_declaring_plugin_pins_summaries_into_tool_scope() -> None:
    rt = _Runtime()
    setup = await _prepare(rt, _manifest(capabilities=["environment:read"]))
    pinned = setup.host_tool_scope["environmentSummaries"]
    # 整条透传服务层的脱敏 AI 视图（变量键值 / 请求头名 / 数据库密钥引用都在）；
    # 请求头值、函数内容与数据库账号密码服务层已剥，插件 worker 侧再按各自键位收窄一次。
    # globalVariables 是项目级全局变量段（2026-12-21 起）：每个条目都带，供模型判断
    # {{name}} 引用有没有来源 / 该写到哪一层（运行时合并规则：全局打底、环境同名覆盖）。
    assert pinned == [
        {
            "id": "env-1",
            "name": "Staging",
            "baseUrl": "https://sut.test",
            "isDefault": True,
            "variables": [{"key": "K", "value": "v"}],
            "globalVariables": [],
            "headerNames": ["X-Auth"],
            "database": {"secretId": "s"},
            "testAccounts": [{"account": "alice", "password": "p1", "role": "admin"}],
        }
    ]
    # 摘要只进工具调用的可信 _host：不进 session metadata（不落库 / 不进对话流）。
    assert "environmentSummaries" not in setup.session_input.metadata


async def test_other_plugins_get_no_env_data_in_tool_scope() -> None:
    setup = await _prepare(_Runtime(), _manifest(capabilities=["outbound:http"]))
    assert "environmentSummaries" not in setup.host_tool_scope


async def test_missing_or_broken_source_degrades_to_empty_table() -> None:
    """数据源缺失 / 出错：空表降级，回合照常（worker 查询回可读 environment_missing）。"""
    no_source = await _prepare(_Runtime(no_source=True), _manifest(capabilities=["environment:read"]))
    assert no_source.host_tool_scope["environmentSummaries"] == []
    broken = await _prepare(_Runtime(broken=True), _manifest(capabilities=["environment:read"]))
    assert broken.host_tool_scope["environmentSummaries"] == []


async def test_summaries_helper_tolerates_bad_shapes() -> None:
    async def _weird(_tenant: str, _project: str) -> Any:
        return {"items": ["junk", {"noId": True}, {"id": "env-9", "testAccounts": "junk"}]}

    rt = SimpleNamespace(core=SimpleNamespace(project_config=SimpleNamespace(describe_environments_for_ai=_weird)))
    out = await _environment_summaries_for_tools(rt, "t-1", "proj-1")
    # 形状不对的条目只做最小过滤（非字典 / 缺 id 丢弃）；有 id 的整条透传（globalVariables
    # 是宿主补的全局变量段，缺段时为空表），键位收窄由插件 worker 侧负责。
    assert out == [{"id": "env-9", "testAccounts": "junk", "globalVariables": []}]


async def test_summaries_helper_requires_callable_source() -> None:
    rt = SimpleNamespace(core=SimpleNamespace(project_config=SimpleNamespace()))
    assert await _environment_summaries_for_tools(rt, "t-1", "proj-1") == []
    assert await _environment_summaries_for_tools(SimpleNamespace(core=None), "t-1", "proj-1") == []


# ---------- AI 任务指定的执行环境（body.environmentId → _host.environment） ----------


async def _prepare_with_env(rt: Any, body: dict[str, Any]) -> Any:
    return await prepare_plugin_ai_turn(
        rt,
        plugin_id=PID,
        tenant_id="t-1",
        user_id="u-1",
        project_id="proj-1",
        body=body,
        plugin_manifest=_manifest(capabilities=["environment:read"]),
    )


async def test_job_environment_resolves_into_the_tool_scope() -> None:
    """生成任务指定的执行环境解析成 _host.environment：本轮 aiTool 的自测执行按它跑。"""
    resolved = {"id": "env-1", "name": "Staging", "baseUrl": "https://sut.test"}
    setup = await _prepare_with_env(
        _Runtime(resolved=resolved), {"prompt": "生成", "environmentId": "env-1"}
    )
    assert setup.host_tool_scope["environment"] == resolved
    # 摘要照常注入：模型仍能经 get_environment 读这个环境的变量与测试账号。
    assert setup.host_tool_scope["environmentSummaries"]


async def test_job_environment_not_found_degrades_without_injection() -> None:
    """环境已在项目配置里删掉：跳过注入不阻塞回合（同 runtime.install_dispatch 口径）。"""
    setup = await _prepare_with_env(
        _Runtime(resolve_code="environment_not_found"),
        {"prompt": "生成", "environmentId": "env-gone"},
    )
    assert "environment" not in setup.host_tool_scope


async def test_other_environment_errors_short_circuit_the_turn() -> None:
    """密钥不可用等其它环境错误照常短路（不打哑回合），与 dispatch 同口径。"""
    with pytest.raises(ServiceError) as exc:
        await _prepare_with_env(
            _Runtime(resolve_code="secret_unavailable"),
            {"prompt": "生成", "environmentId": "env-1"},
        )
    assert exc.value.code == "secret_unavailable"


async def test_job_environment_needs_both_the_id_and_the_capability() -> None:
    """没声明 environment:read 或没带 environmentId：都不解析、不注入。"""
    setup = await _prepare_with_env(_Runtime(), {"prompt": "生成"})
    assert "environment" not in setup.host_tool_scope
    other = await prepare_plugin_ai_turn(
        _Runtime(resolved={"id": "env-1"}),
        plugin_id=PID,
        tenant_id="t-1",
        user_id="u-1",
        project_id="proj-1",
        body={"prompt": "生成", "environmentId": "env-1"},
        plugin_manifest=_manifest(capabilities=["outbound:http"]),
    )
    assert "environment" not in other.host_tool_scope