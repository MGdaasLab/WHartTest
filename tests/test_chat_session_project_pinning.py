"""会话钉住创建时项目的回归测试（t-1011）。

缺陷：会话在 A 项目创建并向 AI 发布生成用例任务；生成中用户把「当前项目」切到 B，
该会话后续的工具调用与落库全部解析到了 B。正确行为：会话钉住创建时的项目 A，
会话内工具调用 / 插件动作解析项目永远落 A，与用户当前项目切换解耦。

覆盖：
1. 端到端（非流式 + 流式）：A 项目建会话 → 绑定项目=A → 中途把当前项目切到 B →
   会话内领域工具解析的项目仍为 A。探针工具与 ui_automation / requirement /
   test_case 领域工具完全同构：handler 调服务端注入的领域项目解析器。
2. 新会话跟随当前项目：B 当前项目下新建会话 → 绑定=B。
3. 存量无绑定会话（旧快照缺 projectId 键）回退动态解析：解析到当前有效项目，不 404。
4. 解析器优先级与钉住上下文基元的单元测试。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel
from wharttest_ai import ToolDefinition
from wharttest_ai.tools import PLATFORM_TOOL_REGISTRY
from wharttest_contracts import ServiceError
from wharttest_server.app import create_app
from wharttest_server.chat_scope import (
    current_chat_turn_project_id,
    pin_chat_turn_project,
    pinned_chat_turn_stream,
)
from wharttest_server.runtime.lifecycle_loader import RuntimeLifecycleLoaderMixin

PROBE_OWNER = "t1011-pin-probe"
PROBE_TOOL_NAME = "wharttest__pin_probe_resolve_project"


class _ProbeInput(BaseModel):
    query: str = ""


def _register_probe_tool(rt: Any, invocations: list[dict[str, Any]]) -> None:
    """注册领域工具形状的探针：与领域工具同构，handler 调服务端注入的项目解析器。"""

    def _handler(payload: _ProbeInput) -> dict[str, Any]:
        _ = payload
        tenant_id, project_id, project_name = rt._resolve_domain_project_context(None)
        invocations.append(
            {
                "tenantId": tenant_id,
                "projectId": project_id,
                "projectName": project_name,
                "turnProject": current_chat_turn_project_id(),
            }
        )
        return {"ok": True, "projectId": project_id}

    td = ToolDefinition(
        name=PROBE_TOOL_NAME,
        domain="projects",
        action="resolve_project",
        description="解析当前会话所属项目（t-1011 回归探针）",
        input_model=_ProbeInput,
        handler=_handler,
        approval="never",
        mode="读",
    )
    PLATFORM_TOOL_REGISTRY.push_owned("builtin", PROBE_OWNER, f"domain:{PROBE_TOOL_NAME}", td)
    rt.agent_runner.tool_bus.register(td)


def _cleanup_probe_tool(rt: Any) -> None:
    PLATFORM_TOOL_REGISTRY.remove_all_for_owner("builtin", PROBE_OWNER)
    rt.agent_runner.tool_bus.unregister(PROBE_TOOL_NAME)


def _chat_completion(message: dict[str, Any], *, finish_reason: str = "stop") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "cmpl-pin",
            "object": "chat.completion",
            "created": 1,
            "model": "gpt-pin-test",
            "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        },
    )


def _make_mock_llm(rt: Any, mode: dict[str, int]) -> None:
    """两步脚本：第一步调探针工具，第二步收尾；每轮开始前把 step 归零。"""

    def _llm_handler(request: httpx.Request) -> httpx.Response:
        json.loads(request.content.decode("utf-8"))
        mode["step"] += 1
        if mode["step"] == 1:
            return _chat_completion(
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_pin_probe",
                            "type": "function",
                            "function": {
                                "name": PROBE_TOOL_NAME,
                                "arguments": json.dumps({"query": "pin"}),
                            },
                        }
                    ],
                },
                finish_reason="tool_calls",
            )
        return _chat_completion({"role": "assistant", "content": "已解析会话所属项目。"})

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_llm_handler))
    rt.agent_runner._http_client_factory = lambda: mock_client


def _setup_app(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> tuple[TestClient, Any, dict[str, int]]:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime
    mode: dict[str, int] = {"step": 0}
    _make_mock_llm(rt, mode)
    client = TestClient(app)
    resp = client.post("/api/v1/auth/login", json={"email": "admin@admin.com", "password": "123456"})
    assert resp.status_code == 200, resp.text
    model_resp = client.post(
        "/api/v1/ai/models",
        json={
            "id": "m-pin",
            "name": "PinModel",
            "provider": "OpenAI",
            "vendor": "openai-completions",
            "modelId": "gpt-pin-test",
            "modelType": "chat",
            "baseUrl": "https://api.pin.test/v1",
            "apiKey": "sk-pin-test",
            "enabled": True,
            "isDefault": True,
            "stream": False,
        },
    )
    assert model_resp.status_code == 200, model_resp.text
    return client, rt, mode


def _create_project(client: TestClient, key: str, name: str) -> str:
    resp = client.post(
        "/api/v1/projects",
        json={"name": name, "key": key, "description": f"desc-{key}"},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["id"]


def test_session_pins_creation_project_non_stream_after_switch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """端到端（非流式）：A 建会话 → 切到 B → 会话内工具解析项目仍为 A。"""
    invocations: list[dict[str, Any]] = []
    client, rt, mode = _setup_app(monkeypatch, tmp_path)
    try:
        with client:
            _register_probe_tool(rt, invocations)
            proj_a = _create_project(client, "proj-pin-a", "钉住项目 A")
            proj_b = _create_project(client, "proj-pin-b", "钉住项目 B")

            # 当前项目=A 时新建会话：会话绑定项目必须=A（创建时钉住并持久化）。
            assert client.post(f"/api/v1/projects/{proj_a}/select").status_code == 200
            sess = client.post("/api/v1/chat/sessions", json={"title": "钉住测试"}).json()
            sid = sess["id"]
            assert sess["projectId"] == proj_a, sess
            fetched = client.get(f"/api/v1/chat/sessions/{sid}").json()
            assert fetched["projectId"] == proj_a, fetched

            # 中途把当前项目切到 B。
            assert client.post(f"/api/v1/projects/{proj_b}/select").status_code == 200
            cur = client.get("/api/v1/projects/me/current").json()
            assert cur["projectId"] == proj_b, cur

            # 会话内工具调用：解析的项目仍为创建时的 A。
            mode["step"] = 0
            resp = client.post(
                f"/api/v1/chat/sessions/{sid}/messages",
                json={"content": "解析一下当前会话项目", "model": "m-pin"},
            )
            assert resp.status_code == 200, resp.text
            assert invocations, "探针工具没有被调用"
            assert invocations[-1]["projectId"] == proj_a, invocations
            assert invocations[-1]["turnProject"] == proj_a, invocations
    finally:
        _cleanup_probe_tool(rt)


def test_session_pins_creation_project_stream_after_switch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """端到端（流式）：回合由后台任务驱动（真实缺陷形态），工具解析项目仍为 A。"""
    invocations: list[dict[str, Any]] = []
    client, rt, mode = _setup_app(monkeypatch, tmp_path)
    try:
        with client:
            _register_probe_tool(rt, invocations)
            proj_a = _create_project(client, "proj-pin-sa", "钉住项目 SA")
            proj_b = _create_project(client, "proj-pin-sb", "钉住项目 SB")

            assert client.post(f"/api/v1/projects/{proj_a}/select").status_code == 200
            sess = client.post("/api/v1/chat/sessions", json={"title": "流式钉住"}).json()
            sid = sess["id"]
            assert sess["projectId"] == proj_a, sess
            assert client.post(f"/api/v1/projects/{proj_b}/select").status_code == 200

            mode["step"] = 0
            resp = client.post(
                f"/api/v1/chat/sessions/{sid}/messages/stream",
                json={"content": "流式解析会话项目", "model": "m-pin"},
            )
            assert resp.status_code == 200, resp.text
            assert invocations, "探针工具没有被调用"
            assert invocations[-1]["projectId"] == proj_a, invocations
            assert invocations[-1]["turnProject"] == proj_a, invocations
    finally:
        _cleanup_probe_tool(rt)


def test_new_session_follows_current_project(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """新会话归属逻辑不变：B 当前项目下新建会话 → 绑定=B。"""
    client, rt, _mode = _setup_app(monkeypatch, tmp_path)
    try:
        with client:
            proj_a = _create_project(client, "proj-follow-a", "跟随项目 A")
            proj_b = _create_project(client, "proj-follow-b", "跟随项目 B")

            assert client.post(f"/api/v1/projects/{proj_a}/select").status_code == 200
            sess_a = client.post("/api/v1/chat/sessions", json={"title": "A 里新建"}).json()
            assert sess_a["projectId"] == proj_a, sess_a

            assert client.post(f"/api/v1/projects/{proj_b}/select").status_code == 200
            sess_b = client.post("/api/v1/chat/sessions", json={"title": "B 里新建"}).json()
            assert sess_b["projectId"] == proj_b, sess_b
    finally:
        _cleanup_probe_tool(rt)


def test_legacy_session_without_binding_falls_back_to_dynamic_resolution(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """存量无绑定会话（旧快照缺 projectId 键）回退动态解析：解析到当前有效项目，不 404。"""
    invocations: list[dict[str, Any]] = []
    client, rt, mode = _setup_app(monkeypatch, tmp_path)
    try:
        with client:
            _register_probe_tool(rt, invocations)
            proj_b = _create_project(client, "proj-legacy-b", "回退项目 B")
            assert client.post(f"/api/v1/projects/{proj_b}/select").status_code == 200

            # 直接经服务层造一个无 projectId 键的存量会话（旧快照恢复形态）。
            legacy = rt.core.chat.create_session(
                {"title": "存量无绑定会话"},
                owner_user_id="u-admin",
                tenant_id="t-1",
            )
            sid = legacy["id"]
            assert "projectId" not in legacy, legacy

            mode["step"] = 0
            resp = client.post(
                f"/api/v1/chat/sessions/{sid}/messages",
                json={"content": "解析一下当前项目", "model": "m-pin"},
            )
            assert resp.status_code == 200, resp.text
            assert invocations, "探针工具没有被调用"
            assert invocations[-1]["projectId"] == proj_b, invocations
            assert invocations[-1]["turnProject"] == proj_b, invocations
    finally:
        _cleanup_probe_tool(rt)


# ---------------------------------------------------------------------------
# 解析器优先级与钉住基元的单元测试
# ---------------------------------------------------------------------------


class _StubIdentity:
    def __init__(self, projects: dict[str, str]) -> None:
        self._projects = projects
        self.current_tenant_id = "t-1"

    def get_project(self, pid: str) -> Any:
        if pid not in self._projects:
            raise ServiceError("project_not_found", "项目不存在", http_status=404)
        return SimpleNamespace(id=pid, name=self._projects[pid])


class _StubRuntime:
    def __init__(self, projects: dict[str, str], effective: str) -> None:
        self.core = SimpleNamespace(identity=_StubIdentity(projects))
        self._effective = effective

    def effective_project_id(self) -> str:
        return self._effective


def _resolve(rt: Any, requested: str | None = None) -> tuple[str, str, str]:
    return RuntimeLifecycleLoaderMixin._resolve_domain_project_context(rt, requested)


def test_resolver_prefers_pinned_turn_project_over_effective() -> None:
    """钉住值优先于服务端当前有效项目：会话钉住 A、当前指针在 B 时解析到 A。"""
    stub = _StubRuntime({"proj-a": "项目 A", "proj-b": "项目 B"}, effective="proj-b")
    with pin_chat_turn_project("proj-a"):
        tenant_id, pid, name = _resolve(stub, None)
    assert (tenant_id, pid, name) == ("t-1", "proj-a", "项目 A")


def test_resolver_explicit_requested_wins_over_pin() -> None:
    """模型显式传 projectId 时仍然按显式值解析（现行语义不变）。"""
    stub = _StubRuntime({"proj-a": "项目 A", "proj-c": "项目 C"}, effective="proj-b")
    with pin_chat_turn_project("proj-a"):
        _t, pid, name = _resolve(stub, "proj-c")
    assert (pid, name) == ("proj-c", "项目 C")


def test_resolver_without_pin_falls_back_to_effective() -> None:
    """无钉住值（存量无绑定会话 / 平台 MCP 直调）回落动态解析，现行兼容口径。"""
    stub = _StubRuntime({"proj-b": "项目 B"}, effective="proj-b")
    _t, pid, _name = _resolve(stub, None)
    assert pid == "proj-b"


def test_resolver_no_project_anywhere_raises_project_required() -> None:
    """平台层会话（无绑定也无有效项目）报 project_required，不猜第一个可见项目当写目标。"""
    stub = _StubRuntime({"proj-a": "项目 A"}, effective="")
    with pytest.raises(ServiceError) as exc_info:
        _resolve(stub, None)
    assert exc_info.value.code == "project_required"


def test_resolver_pinned_invisible_project_fails_closed() -> None:
    """钉住的项目已不可见：按 404 fail-closed，绝不静默改投别的项目。"""
    stub = _StubRuntime({"proj-b": "项目 B"}, effective="proj-b")
    with pin_chat_turn_project("proj-gone"):
        with pytest.raises(ServiceError) as exc_info:
            _resolve(stub, None)
    assert exc_info.value.code == "project_not_found"


def test_pin_context_manager_set_reset_and_nesting() -> None:
    """钉住基元：进入设置、退出复位、嵌套覆盖后恢复外层值；空串等价于清除钉住。"""
    assert current_chat_turn_project_id() == ""
    with pin_chat_turn_project("proj-a"):
        assert current_chat_turn_project_id() == "proj-a"
        with pin_chat_turn_project("proj-b"):
            assert current_chat_turn_project_id() == "proj-b"
        assert current_chat_turn_project_id() == "proj-a"
        with pin_chat_turn_project(None):
            assert current_chat_turn_project_id() == ""
        assert current_chat_turn_project_id() == "proj-a"
    assert current_chat_turn_project_id() == ""


@pytest.mark.asyncio
async def test_pinned_stream_wrapper_pins_only_during_iteration() -> None:
    """流包装：内层取事件期间钉住，事件交付给消费方时已复位。"""

    async def _inner() -> AsyncIterator[int]:
        for i in range(3):
            seen_during_iteration.append(current_chat_turn_project_id())
            yield i

    seen_during_iteration: list[str] = []
    seen_by_consumer: list[str] = []
    events: list[int] = []
    async for event in pinned_chat_turn_stream(_inner(), project_id="proj-a"):
        seen_by_consumer.append(current_chat_turn_project_id())
        events.append(event)
    assert events == [0, 1, 2]
    assert seen_during_iteration == ["proj-a"] * 3
    assert seen_by_consumer == ["", "", ""]
    assert current_chat_turn_project_id() == ""
