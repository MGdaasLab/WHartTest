"""转交占位行的终态必达：对话回合结束时，平台让来源插件收口这次转交登记的「进行中」占位行。

插件页把 AI 任务转交给对话执行（需求拆分 / 评审 / 对照、UI 自动化的生成 / 修复）时，先在自己的
后端登记一行占位（page-run，``handoffPending``），再 ``host.openChat``；回合里的工具认领它、
续租、收尾回写终态。会话在工具认领之前就结束（AI 对话面板里停止、模型出错、模型没有调用任务
工具、工具在校验阶段就失败）时，此前没有任何一方会碰那一行：页面的「AI 拆解中 / AI 审核中 /
生成中」只能等 150 秒租期过期，期间同一范围的再次发起被拒「已在另一页面或对话进行中」。

宿主建转交会话时带上占位引用（``handoff.ref`` → 会话 ``handoffRef``）；回合一结束，平台以会话
发起人的身份让来源插件按引用收口占位行（``ai/page-run-settle``），再经实时通道唤醒发起人的
插件页重读。全程尽力而为：占位通道不可用时行仍按租期过期，不影响对话回合自身的收尾。
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from test_chat_refresh_during_generation_whtest994 import (  # noqa: F401 - chat_app 是夹具
    _event,
    _GatedSession,
    _login,
    _Runner,
    _StreamCall,
    chat_app,
)
from wharttest_contracts import ServiceError
from wharttest_server.chat_handoff_settle import (
    SETTLE_ACTION,
    handoff_settle_request,
    settle_handoff_for_session,
    settle_handoff_placeholders,
    turn_parked_on_approval,
)
from wharttest_services.identity import current_request_context

PLUGIN = "com.wharttest.requirements"
REF = "handoff-3f2a1c4e-5b6d-4e7f-9a0b-1c2d3e4f5a6b"


def _handoff_session(**over: Any) -> dict[str, Any]:
    return {
        "id": "sess-1",
        "handoff": True,
        "sourcePlugin": PLUGIN,
        "handoffRef": REF,
        "ownerUserId": "u-1",
        "tenantId": "t-1",
        "projectId": "p-1",
        **over,
    }


class _Runtime:
    """记录派发调用（含调用时刻的请求身份）与实时通道投递的最小运行时。"""

    def __init__(self) -> None:
        self.core = SimpleNamespace(
            identity=SimpleNamespace(
                _users={"u-1": {"displayName": "Tester", "role": "member", "email": "", "orgId": ""}}
            )
        )
        self.dispatched: list[dict[str, Any]] = []
        self.published: list[tuple[Any, ...]] = []
        self.dispatch_error: Exception | None = None
        self.chat_events = SimpleNamespace(publish=lambda *args: self.published.append(args))

    async def dispatch_plugin_http(
        self,
        plugin_id: str,
        method: str,
        action: str,
        *,
        query: dict[str, Any],
        body: Any,
        headers: dict[str, str],
        project_id: str | None = None,
    ) -> dict[str, Any]:
        context = current_request_context()
        self.dispatched.append(
            {
                "pluginId": plugin_id,
                "method": method,
                "action": action,
                "query": dict(query or {}),
                "body": dict(body or {}),
                "headers": dict(headers or {}),
                "projectId": project_id,
                "user": context.user_id if context else None,
                "tenant": context.tenant_id if context else None,
            }
        )
        if self.dispatch_error is not None:
            raise self.dispatch_error
        return {"ok": True, "settled": 1}


# ---------- 纯函数：哪些回合要收口、收成什么 ----------


@pytest.mark.parametrize(
    ("terminal", "status", "unadopted_only"),
    [("stopped", "cancelled", False), ("failed", "failed", False), ("done", "failed", True)],
)
def test_handoff_turn_end_maps_to_a_settle_request(terminal: str, status: str, unadopted_only: bool) -> None:
    request = handoff_settle_request(_handoff_session(), terminal)
    assert request == {
        "pluginId": PLUGIN,
        "handoffId": REF,
        "status": status,
        "error": request["error"],
        "unadoptedOnly": unadopted_only,
    }
    assert request["error"]


@pytest.mark.parametrize(
    "terminal", ["", "awaiting_approval", "completed", "DONE", "interrupted"]
)
def test_turn_that_is_not_over_never_settles_placeholders(terminal: str) -> None:
    """awaiting_approval（终态为空）不是结束：工具还停在审批上，占位行必须原样留着。"""
    assert handoff_settle_request(_handoff_session(), terminal) is None


@pytest.mark.parametrize(
    "over",
    [
        {"handoff": False},
        {"sourcePlugin": ""},
        {"handoffRef": ""},
        {"handoffRef": "   "},
    ],
)
def test_turn_without_a_placeholder_link_never_settles(over: dict[str, Any]) -> None:
    # 普通对话回合、旧宿主建的转交会话（没有占位引用）：没有可收口的行。
    assert handoff_settle_request(_handoff_session(**over), "stopped") is None


# ---------- 钩子：以会话发起人身份派发并唤醒插件页 ----------


async def test_settle_dispatches_as_the_session_owner_and_wakes_the_plugin_page() -> None:
    rt = _Runtime()
    assert await settle_handoff_placeholders(rt, session=_handoff_session(), terminal="stopped") is True
    assert len(rt.dispatched) == 1
    call = rt.dispatched[0]
    assert (call["pluginId"], call["method"], call["action"]) == (PLUGIN, "POST", SETTLE_ACTION)
    assert call["projectId"] == "p-1"
    # 占位行按发起人隔离（worker 的 owner 取宿主注入的 userId）：必须以会话发起人身份派发。
    assert (call["user"], call["tenant"]) == ("u-1", "t-1")
    body = call["body"]
    assert body["handoffId"] == REF
    assert body["status"] == "cancelled"
    assert body["unadoptedOnly"] is False
    assert "重新发起" in body["error"]
    # 收口后经实时通道唤醒发起人的插件页重读占位（不再等 60 秒轮询 / 租期）。
    assert rt.published == [
        ("t-1", "u-1", "plugin_data_changed", {"pluginId": PLUGIN, "tool": "page_run_settle"})
    ]
    # 派发后请求身份复位，不泄漏到后续收尾。
    assert current_request_context() is None or current_request_context().user_id != "u-1"


async def test_done_turn_only_settles_unadopted_placeholders() -> None:
    rt = _Runtime()
    await settle_handoff_placeholders(rt, session=_handoff_session(), terminal="done")
    body = rt.dispatched[0]["body"]
    assert body["status"] == "failed"
    assert body["unadoptedOnly"] is True


async def test_settle_is_best_effort_when_the_plugin_channel_fails() -> None:
    rt = _Runtime()
    rt.dispatch_error = ServiceError("plugin_worker_unavailable", "插件工作进程不可用。", 503)
    # 收口失败只告警：行按租期过期，对话回合自身的收尾不受影响，也不投唤醒事件。
    assert await settle_handoff_placeholders(rt, session=_handoff_session(), terminal="stopped") is False
    assert rt.published == []
    assert current_request_context() is None or current_request_context().user_id != "u-1"


@pytest.mark.parametrize("over", [{"ownerUserId": ""}, {"projectId": ""}])
async def test_settle_needs_the_owner_and_the_project(over: dict[str, Any]) -> None:
    rt = _Runtime()
    assert await settle_handoff_placeholders(rt, session=_handoff_session(**over), terminal="stopped") is False
    assert rt.dispatched == []


async def test_turn_parked_on_tool_approval_does_not_settle() -> None:
    """转交会话里的写工具默认需要审批：回合停在审批上时对话流同样以 done 收尾（登记表终态是 done），
    但任务工具还没执行——这时收口会把占位行在用户批准之前判成「没执行」。批准后回合续跑、由工具
    认领并收口；驳回后工具不执行，续跑的那一段照常触发收口。"""
    rt = _Runtime()
    rt.core.chat = SimpleNamespace(
        get_session=lambda *_args, **_kwargs: _handoff_session()
    )
    parked = SimpleNamespace(
        terminal="done",
        events=[{"type": "start"}, {"type": "approval_requested"}, {"type": "done"}],
    )
    assert turn_parked_on_approval(parked) is True
    await settle_handoff_for_session(rt, session_id="sess-1", scope={}, turn=parked)
    assert rt.dispatched == []  # 停在审批上：占位行原样留给即将执行的工具
    assert rt.published == []

    # 续跑的那一段真正结束（没有新的审批请求）：这才收口。
    finished = SimpleNamespace(terminal="done", events=[{"type": "start"}, {"type": "done"}])
    assert turn_parked_on_approval(finished) is False
    await settle_handoff_for_session(rt, session_id="sess-1", scope={}, turn=finished)
    assert rt.dispatched[0]["body"]["unadoptedOnly"] is True

    # 发过审批请求但被用户停止 / 执行失败：不再是等待审批态，必须立即收口占位行。
    for term, expected_status in (("stopped", "cancelled"), ("failed", "failed")):
        rt.dispatched.clear()
        ended = SimpleNamespace(
            terminal=term,
            events=[{"type": "start"}, {"type": "approval_requested"}, {"type": term}],
        )
        assert turn_parked_on_approval(ended) is False
        await settle_handoff_for_session(rt, session_id="sess-1", scope={}, turn=ended)
        assert len(rt.dispatched) == 1
        assert rt.dispatched[0]["body"]["status"] == expected_status
        assert rt.dispatched[0]["body"]["unadoptedOnly"] is False

    # 没有事件日志的回合对象（防御）：按没停在审批上处理。
    assert turn_parked_on_approval(SimpleNamespace(terminal="done")) is False


async def test_stop_requested_forces_cancelled_settle_even_if_terminal_is_done() -> None:
    """运行期吞掉 CancelledError 并以 done 收尾（含已发 approval_requested 的场景）：
    只要用户显式点过停止（stop_requested=True），仍必须按 cancelled + unadoptedOnly=False 强制收口。"""
    rt = _Runtime()
    rt.core.chat = SimpleNamespace(
        get_session=lambda *_args, **_kwargs: _handoff_session()
    )
    absorbed = SimpleNamespace(
        terminal="done",
        stop_requested=True,
        events=[{"type": "start"}, {"type": "approval_requested"}, {"type": "done"}],
    )
    await settle_handoff_for_session(rt, session_id="sess-1", scope={}, turn=absorbed)
    assert len(rt.dispatched) == 1
    assert rt.dispatched[0]["body"]["status"] == "cancelled"
    assert rt.dispatched[0]["body"]["unadoptedOnly"] is False


def test_stop_endpoint_settles_placeholder_when_no_active_turn_in_hub(
    monkeypatch: pytest.MonkeyPatch,
    chat_app: Any,  # noqa: F811 - 借用 WHTEST-994 套件的应用夹具
) -> None:
    """模拟「等待首个事件前 3 秒点停止」或「审批等待期补停」：turn_hub 中已无在表回合
    （stopped=false），POST /stop 对转交会话仍必须立即派发 ai/page-run-settle（cancelled）。"""
    with TestClient(chat_app) as admin:
        _login(admin)
        rt = chat_app.state.runtime
        project_id = _project_and_model(admin, "handoff-stop-empty")
        dispatched: list[dict[str, Any]] = []
        monkeypatch.setattr(rt, "dispatch_plugin_http", _capture_settle(dispatched))

        created = admin.post(
            "/api/v1/chat/sessions",
            json={
                "currentProjectId": project_id,
                "handoff": {"pluginId": PLUGIN, "tools": [], "ref": "handoff-early-stop"},
            },
        )
        assert created.status_code == 200, created.text
        sid = created.json()["id"]

        stopped = admin.post(f"/api/v1/chat/sessions/{sid}/stop")
        assert stopped.status_code == 200, stopped.text
        assert stopped.json() == {"stopped": False}
        assert len(dispatched) == 1
        assert dispatched[0]["kwargs"]["project_id"] == project_id
        assert dispatched[0]["kwargs"]["body"]["handoffId"] == "handoff-early-stop"
        assert dispatched[0]["kwargs"]["body"]["status"] == "cancelled"
        assert dispatched[0]["kwargs"]["body"]["unadoptedOnly"] is False


def test_requirements_store_settle_deletes_split_job_immediately(tmp_path: Any) -> None:
    """真 SQLite 闭环：split_job 无论是未认领（handoffPending=True）还是已被工具认领，
    收到 cancelled + unadopted_only=False 后都立即删行，list_page_runs 立刻清空。"""
    import importlib.util
    import sys
    from pathlib import Path

    req_backend = Path(__file__).resolve().parents[1] / "bundled-plugins" / "requirements" / "backend"
    if str(req_backend) not in sys.path:
        sys.path.insert(0, str(req_backend))
    spec = importlib.util.spec_from_file_location("req_store_settle_test", req_backend / "store.py")
    assert spec is not None and spec.loader is not None
    req_store_mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = req_store_mod
    spec.loader.exec_module(req_store_mod)

    store = req_store_mod.RequirementsStore(tmp_path / "req.sqlite3")
    for idx, pending in enumerate((True, False), start=1):
        ref = f"handoff-real-{idx}"
        run_key = f"doc-1:v1:all:{idx}"
        store.acquire_page_run(
            "t-1",
            "p-1",
            "u-1",
            kind="split_job",
            run_key=run_key,
            progress={"handoffId": ref, **({"handoffPending": True} if pending else {})},
        )
        assert len(store.list_page_runs("t-1", "p-1", "u-1", kind="split_job")) == 1
        settled = store.settle_page_runs_by_handoff(
            "t-1",
            "p-1",
            "u-1",
            handoff_id=ref,
            status="cancelled",
            error="对话已停止",
            unadopted_only=False,
        )
        assert len(settled) == 1
        assert store.list_page_runs("t-1", "p-1", "u-1", kind="split_job") == []


def test_plugin_bridge_open_chat_forwards_handoff_ref() -> None:
    """回归钉子：两个插件的 public/bridge.js 在 host.openChat 中都必须透传 ref，
    否则宿主另生随机 handoffId，与占位行 progress.handoffId 永久失配（停在工具前无法收口）。"""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    for rel in (
        "bundled-plugins/requirements/frontend/public/bridge.js",
        "bundled-plugins/ui-automation/frontend/public/bridge.js",
    ):
        source = (root / rel).read_text(encoding="utf-8")
        assert "payload.ref = ref.trim()" in source, f"{rel} 缺少 ref 透传"
        assert "async function openChat(" in source
        fn_sig = source.split("async function openChat(", 1)[1].split(")", 1)[0]
        assert "ref" in fn_sig, f"{rel} openChat 参数解构缺少 ref"


# ---------- 路由级：AI 对话面板里停掉转交会话 ----------


def test_stopping_a_handoff_turn_settles_the_source_plugin_placeholders(
    monkeypatch: pytest.MonkeyPatch,
    chat_app: Any,  # noqa: F811 - 借用 WHTEST-994 套件的应用夹具（见文件头 import）
) -> None:
    """转交会话还没等到任务工具认领就被停止：收口请求带着 cancelled 发给来源插件（以发起人身份）。"""
    with TestClient(chat_app) as admin:
        _login(admin)
        rt = chat_app.state.runtime
        project = admin.post("/api/v1/projects", json={"name": "转交收口", "key": "handoff-settle"})
        assert project.status_code in (200, 201), project.text
        project_id = project.json()["id"]
        gate = asyncio.Event()
        runner = _Runner(
            _GatedSession(
                [_event("text.delta", delta="先看一下文档…")],
                [_event("turn.finished", status="completed", finishedReason="completed")],
                gate,
            )
        )
        monkeypatch.setattr(rt, "agent_runner", runner)
        admin.post(
            "/api/v1/ai/models",
            json={
                "id": "m-settle",
                "name": "Stub settle",
                "provider": "OpenAI",
                "vendor": "openai-completions",
                "modelId": "stub-model",
                "modelType": "chat",
                "baseUrl": "https://api.example.test/v1",
                "apiKey": "sk-test",
                "enabled": True,
                "isDefault": True,
            },
        )
        created = admin.post(
            "/api/v1/chat/sessions",
            json={
                "currentProjectId": project_id,
                "handoff": {"pluginId": PLUGIN, "tools": [], "ref": REF},
            },
        )
        assert created.status_code == 200, created.text
        sid = created.json()["id"]
        dispatched: list[dict[str, Any]] = []
        identity_at_dispatch: list[Any] = []

        async def _capture(*args: Any, **kwargs: Any) -> dict[str, Any]:
            if args[2:3] != (SETTLE_ACTION,):
                raise AssertionError(f"回合收尾不应派发别的插件动作：{args[:3]}")
            dispatched.append({"args": args, "kwargs": kwargs})
            identity_at_dispatch.append(current_request_context())
            return {"ok": True, "settled": 1}

        monkeypatch.setattr(rt, "dispatch_plugin_http", _capture)

        call = _StreamCall(
            admin,
            chat_app,
            chat_app.state.captured_streams,
            method="POST",
            path=f"/api/v1/chat/sessions/{sid}/messages/stream",
            body={"content": "拆分需求", "model": "m-settle"},
            hold_after=lambda ev: any(e.get("type") == "delta" for e in ev),
        )
        call.wait_for("应已收到首段增量", lambda ev: any(e.get("type") == "delta" for e in ev))
        call.disconnect()
        call.finish()

        stopped = admin.post(f"/api/v1/chat/sessions/{sid}/stop")
        assert stopped.status_code == 200, stopped.text
        assert stopped.json() == {"stopped": True}

        _wait_until(lambda: dispatched, "回合结束后应向来源插件发出占位收口")
        assert dispatched[0]["args"][:3] == (PLUGIN, "POST", SETTLE_ACTION)
        kwargs = dispatched[0]["kwargs"]
        assert kwargs["project_id"] == project_id
        assert kwargs["body"]["handoffId"] == REF
        assert kwargs["body"]["status"] == "cancelled"
        assert kwargs["body"]["unadoptedOnly"] is False
        assert identity_at_dispatch[0] is not None
        assert identity_at_dispatch[0].user_id == "u-admin"

    # 停止之后回合真正收尾：占位收口只发一次。
    time.sleep(0.3)
    assert len(dispatched) == 1


def test_turn_parked_on_tool_approval_waits_but_a_finished_turn_settles(
    monkeypatch: pytest.MonkeyPatch,
    chat_app: Any,  # noqa: F811 - 借用 WHTEST-994 套件的应用夹具（见文件头 import）
) -> None:
    """转交会话里的写工具默认需要审批——这是常规路径：回合停在审批上时对话流同样以 done 收尾
    （登记表看到的终态就是 done），但任务工具还没执行。这时不能收口占位（用户批准后工具才认领）；
    回合真正结束（没有待审批）才收口没人认领的占位。"""
    with TestClient(chat_app) as admin:
        _login(admin)
        rt = chat_app.state.runtime
        project_id = _project_and_model(admin, "handoff-approval")
        dispatched: list[dict[str, Any]] = []
        monkeypatch.setattr(rt, "dispatch_plugin_http", _capture_settle(dispatched))

        parked = _run_handoff_turn(
            admin,
            chat_app,
            monkeypatch,
            project_id,
            ref="handoff-parked",
            head=[
                _event(
                    "approval.requested",
                    requestId="apr-1",
                    tool="wharttest__requirement_generate",
                    displayName="需求拆解",
                    arguments={"documentId": "doc-1"},
                    toolCallId="tc-1",
                ),
                _event("turn.finished", status="awaiting_approval", finishedReason="awaiting_approval"),
            ],
        )
        detail = admin.get(f"/api/v1/chat/sessions/{parked}").json()
        assert detail["messages"][-1]["role"] == "assistant"
        time.sleep(0.6)
        assert dispatched == []  # 停在审批上：占位行原样留给批准后才会执行的工具

        _run_handoff_turn(
            admin,
            chat_app,
            monkeypatch,
            project_id,
            ref="handoff-finished",
            head=[
                _event("text.delta", delta="已处理"),
                _event("turn.finished", status="completed", finishedReason="completed"),
            ],
        )
        _wait_until(lambda: dispatched, "回合真正结束后应向来源插件发出占位收口")
        kwargs = dispatched[0]["kwargs"]
        assert kwargs["body"]["handoffId"] == "handoff-finished"
        assert kwargs["body"]["status"] == "failed"
        assert kwargs["body"]["unadoptedOnly"] is True


def _project_and_model(admin: TestClient, key: str) -> str:
    """建一个项目与桩模型（转交会话要落在项目里：占位行按「租户 × 项目 × 发起人」隔离）。"""
    project = admin.post("/api/v1/projects", json={"name": "转交收口", "key": key})
    assert project.status_code in (200, 201), project.text
    admin.post(
        "/api/v1/ai/models",
        json={
            "id": "m-settle",
            "name": "Stub settle",
            "provider": "OpenAI",
            "vendor": "openai-completions",
            "modelId": "stub-model",
            "modelType": "chat",
            "baseUrl": "https://api.example.test/v1",
            "apiKey": "sk-test",
            "enabled": True,
            "isDefault": True,
        },
    )
    return project.json()["id"]


def _capture_settle(dispatched: list[dict[str, Any]]) -> Any:
    """替换运行时的插件派发：回合收尾只应派发占位收口这一件事，别的动作直接判失败。"""
    async def _capture(*args: Any, **kwargs: Any) -> dict[str, Any]:
        if args[2:3] != (SETTLE_ACTION,):
            raise AssertionError(f"回合收尾不应派发别的插件动作：{args[:3]}")
        dispatched.append({"args": args, "kwargs": kwargs})
        return {"ok": True, "settled": 1}

    return _capture


def _run_handoff_turn(
    admin: TestClient,
    app: Any,
    monkeypatch: pytest.MonkeyPatch,
    project_id: str,
    *,
    ref: str,
    head: list[Any],
) -> str:
    """建一条转交会话并把一轮（桩事件流跑到底，自然结束）走完，返回会话 id。"""
    rt = app.state.runtime
    gate = asyncio.Event()
    monkeypatch.setattr(rt, "agent_runner", _Runner(_GatedSession(head, [], gate)))
    created = admin.post(
        "/api/v1/chat/sessions",
        json={"currentProjectId": project_id, "handoff": {"pluginId": PLUGIN, "tools": [], "ref": ref}},
    )
    assert created.status_code == 200, created.text
    sid = created.json()["id"]
    call = _StreamCall(
        admin,
        app,
        app.state.captured_streams,
        method="POST",
        path=f"/api/v1/chat/sessions/{sid}/messages/stream",
        body={"content": "拆分需求", "model": "m-settle"},
    )
    assert admin.portal is not None
    admin.portal.call(gate.set)
    call.finish()
    call.disconnect()
    return sid


def _wait_until(predicate: Any, what: str, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError(f"{what}：{timeout}s 内未发生")
