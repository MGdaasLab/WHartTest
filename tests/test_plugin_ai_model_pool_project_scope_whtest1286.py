"""WHTEST-1286 回归：项目级私有模型池只按「显式项目」过滤模型解析。

`prepare_plugin_ai_turn` 的 `project_id` 允许回落到运行时的有效项目（策略 / 对话归属），但
`list_project_models_runtime` 的过滤项目必须是单独的显式参数：T2 桥令牌里的项目或服务端任务
所属项目。否则脚本 / 直连调用会随着「当前有效项目」漂移到该项目的模型池，甚至
`model_not_configured`——重构前这种情况始终按平台默认模型解析。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from wharttest_server.plugin_ai_service import prepare_plugin_ai_turn


class _Identity:
    current_display_name = "Tester"

    def get_project_policy(self, _project_id: str) -> Any:
        return SimpleNamespace(model_dump=lambda **_kwargs: {})


class _ProjectConfig:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def list_project_models_runtime(
        self, tenant_id: str, project_id: str
    ) -> list[dict[str, Any]]:
        self.calls.append((tenant_id, project_id))
        return [{"id": "pm-1", "modelType": "chat", "enabled": True, "apiKey": "k"}]


class _Gateway:
    def __init__(self) -> None:
        self.project_models: list[list[dict[str, Any]] | None] = []

    def resolve_chat_model(
        self,
        _model_id: Any,
        *,
        project_policy: Any,
        project_models: Any,
    ) -> dict[str, Any]:
        self.project_models.append(project_models)
        return {"id": "m-1", "name": "platform-default", "modelId": "platform-default"}


def _runtime() -> tuple[Any, _ProjectConfig, _Gateway]:
    project_config = _ProjectConfig()
    gateway = _Gateway()
    rt = SimpleNamespace(
        core=SimpleNamespace(
            identity=_Identity(),
            project_config=project_config,
            ai_gateway=gateway,
        ),
        host=SimpleNamespace(entries=[]),
    )
    return rt, project_config, gateway


async def _prepare(rt: Any, *, project_id: str, model_project_id: str | None) -> Any:
    return await prepare_plugin_ai_turn(
        rt,
        plugin_id="com.demo.plugin",
        tenant_id="t-1",
        user_id="u-1",
        project_id=project_id,
        model_project_id=model_project_id,
        body={"prompt": "hello"},
        plugin_manifest=SimpleNamespace(name="Demo"),
    )


async def test_whtest_1286_fallback_project_does_not_filter_the_model_pool() -> None:
    rt, project_config, gateway = _runtime()

    setup = await _prepare(rt, project_id="p-effective", model_project_id=None)

    assert project_config.calls == []
    assert gateway.project_models == [None]
    # The fallback project still scopes project policy / chat recording, just not the model pool.
    assert setup.project_id == "p-effective"
    assert setup.session_input.project_id == "p-effective"


async def test_whtest_1286_explicit_project_filters_the_model_pool() -> None:
    rt, project_config, gateway = _runtime()

    await _prepare(rt, project_id="p-explicit", model_project_id="p-explicit")

    assert project_config.calls == [("t-1", "p-explicit")]
    assert [models[0]["id"] for models in gateway.project_models if models] == ["pm-1"]
