"""插件 AI 工具循环轮数（maxIters，t-934）回归单测。

prepare_plugin_ai_turn：body.maxIters 显式指定夹 1-12；非法 / 缺省回落 6（带工具）/ 2（不带）。

注：本文件原覆盖的 elementLookup 双模式提示词与 list_ui_pages 只读工具链路，已随页面
元素库整体下线（t-1094）删除；探页（ai/probe-page）的内存快照契约见
test_ui_automation_probe_page.py。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from wharttest_server import plugin_ai_service

pytestmark = pytest.mark.heavy

# 任一注册只读工具名即可：这里的桩只关心「带工具时 maxIters 缺省为 6」，不依赖具体工具。
_FAKE_READ_TOOL = "wharttest__ui_case_generate"


# ---------- prepare_plugin_ai_turn：body.maxIters 显式 / 夹取 / 缺省 ----------


class _Identity:
    current_display_name = "Tester"

    def get_project_policy(self, _project_id: str) -> Any:
        return SimpleNamespace(model_dump=lambda **_kwargs: {})


class _Gateway:
    def resolve_chat_model(
        self,
        _model_id: Any,
        *,
        project_policy: Any,
        project_models: Any,
    ) -> dict[str, Any]:
        return {"id": "m-1", "name": "platform-default", "modelId": "platform-default"}


async def _unreached(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
    raise AssertionError("model_project_id is None; the project model pool must not be consulted")


def _runtime() -> Any:
    return SimpleNamespace(
        core=SimpleNamespace(
            identity=_Identity(),
            ai_gateway=_Gateway(),
            project_config=SimpleNamespace(list_project_models_runtime=_unreached),
        )
    )


async def _prepare(body: dict[str, Any], *, monkeypatch: pytest.MonkeyPatch | None = None) -> Any:
    if monkeypatch is not None:
        # 工具挂载的 fail-closed 链路由 test_plugin_bridge_ai_tools.py 覆盖；这里只关心
        # tools_enabled 对 maxIters 缺省口径的影响。
        monkeypatch.setattr(
            plugin_ai_service, "resolve_bridge_read_tools", lambda rt, **_kw: [_FAKE_READ_TOOL]
        )
        monkeypatch.setattr(plugin_ai_service, "_is_registered_read_tool", lambda _name: True)
    return await plugin_ai_service.prepare_plugin_ai_turn(
        _runtime(),
        plugin_id="com.wharttest.ui-automation",
        tenant_id="t-1",
        user_id="u-1",
        project_id="p-1",
        body={"prompt": "hello", **body},
        plugin_manifest=SimpleNamespace(name="UI Automation"),
    )


def _max_iters(setup: Any) -> Any:
    return setup.session_input.metadata["maxIters"]


async def test_default_max_iters_is_2_without_tools() -> None:
    setup = await _prepare({})
    assert setup.tools_enabled is False
    assert _max_iters(setup) == 2


async def test_default_max_iters_is_6_with_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    setup = await _prepare({"enablePluginReadTools": True}, monkeypatch=monkeypatch)
    assert setup.tools_enabled is True
    assert _max_iters(setup) == 6


async def test_explicit_max_iters_is_honored_with_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    setup = await _prepare({"enablePluginReadTools": True, "maxIters": 10}, monkeypatch=monkeypatch)
    assert _max_iters(setup) == 10


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(0, 1), (-3, 1), (1, 1), (12, 12), (99, 12), (10.9, 10)],
)
async def test_explicit_max_iters_is_clamped_to_1_12(raw: float, expected: int) -> None:
    setup = await _prepare({"maxIters": raw})
    assert _max_iters(setup) == expected


@pytest.mark.parametrize("raw", ["8", True, False, [8]])
async def test_invalid_max_iters_falls_back_to_tools_default(
    monkeypatch: pytest.MonkeyPatch, raw: Any
) -> None:
    without = await _prepare({"maxIters": raw})
    assert _max_iters(without) == 2
    with_tools = await _prepare({"enablePluginReadTools": True, "maxIters": raw}, monkeypatch=monkeypatch)
    assert _max_iters(with_tools) == 6
