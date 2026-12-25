"""WHTEST-1250：长任务会话在所属项目失效后给出准确状态，不再被通用 404 打断。

现象：长任务会话（几十步终端 / 读文件工具调用）续跑时 ``POST …/messages/stream`` 回
``{"code": "project_not_found", "message": "Project 'proj-…' not found in tenant 't-1'."}``，
右栏上下文面板显示「上下文加载失败：对象不存在或已被删除（HTTP 404）」。

根因：对话各接口把**会话上保存的 projectId** 交给身份服务 ``get_project`` 硬解析，项目一旦被删除
（或用户被移出成员名单）就把身份服务的通用 404 原样抛给对话。项目删除不级联清理会话，平台层新建的
会话又会默认绑到「服务端当前有效项目」上，所以长任务会话很容易活过自己的项目；任务跑得越久，
中间发生项目删除 / 成员变更的概率越大。

契约：
- 专题会话以自己的项目为准，客户端过期的项目参数（已删除的 ``currentProjectId``）视同没带。
- 项目已删除：这一轮不绑定项目、按平台层口径继续（策略取当前有效项目，工具作用域保持中立），
  出站 ``projectContext.state = "deleted"``，不再带失效的 ``projectId``。
- 项目还在但当前用户已无权（被移出成员名单）：续聊与审批照旧拒绝，错误码从笼统的
  ``project_not_found`` 变为 ``session_project_unavailable``；会话与上下文照常可读，状态 ``revoked``。
- 已归档照常带项目上下文，状态 ``archived``。
- 安全边界不放松：新建会话显式指定不存在 / 跨租户的项目仍 404 ``project_not_found``；
  失效项目的策略与工具作用域不再下发，降级也不放宽模型范围；失效项目上下文里的审批一律不放行。
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import wharttest_server
from fastapi.testclient import TestClient
from wharttest_ai.project_tool_scope import (
    authorized_projects_for_plugin_tool,
    normalize_chat_tool_scopes,
    resolve_plugin_tool_target_project,
)
from wharttest_contracts import CreateSessionInput, RuntimeEvent, TurnInput
from wharttest_server.chat_scope import (
    PROJECT_ACTIVE,
    PROJECT_ARCHIVED,
    PROJECT_DELETED,
    PROJECT_REVOKED,
    build_chat_project_tool_scopes,
)
from wharttest_services.identity.common import (
    RequestIdentityContext,
    bind_request_context,
    reset_request_context,
)

ADMIN_EMAIL = "admin@admin.com"
ADMIN_PWD = "123456"
MEMBER_PWD = "StaleProject#2026"
MEMBER_EMAIL = "whtest1250-member@example.com"
MEMBER_NAME = "失效项目成员"
MODEL_ID = "m-1250"
OTHER_MODEL_ID = "m-1250-other"
LONG_TASK_STEPS = 12
PROBE_TOOL = "wharttest__probe-not-optin__read_items"


class _LongTaskSession:
    def __init__(
        self,
        inp: CreateSessionInput,
        *,
        steps: int,
        after_step: Callable[[int], None] | None,
        fire_at: int,
        record: list[dict[str, Any]],
    ) -> None:
        self._inp = inp
        self._steps = steps
        self._after_step = after_step
        self._fire_at = fire_at
        self._record = record
        self.native_session_id = f"native-1250-{len(record) + 1}"

    async def run_turn(self, ti: TurnInput) -> AsyncIterator[RuntimeEvent]:
        self._record.append(
            {
                "prompt": ti.prompt,
                "history": copy.deepcopy(self._inp.metadata.get("history")),
            }
        )
        for idx in range(self._steps):
            yield RuntimeEvent(
                type="tool.result",
                session_id=self.native_session_id,
                at="now",
                data={
                    "toolCallId": f"call-{idx}",
                    "tool": "wharttest__node_execute",
                    "displayName": "终端执行（PowerShell）",
                    "status": "done",
                    "output": "ok",
                },
            )
            # 「任务进行中」的外部变化：消费者处理完这一步工具结果后再触发，回合继续往下跑。
            if self._after_step is not None and idx == self._fire_at:
                self._after_step(idx)
        yield RuntimeEvent(
            type="text.delta",
            session_id=self.native_session_id,
            at="now",
            data={"delta": "任务已继续完成"},
        )
        yield RuntimeEvent(
            type="turn.finished",
            session_id=self.native_session_id,
            at="now",
            data={"status": "completed"},
        )

    async def close(self) -> None:
        return None


class _LongTaskRunner:
    """长任务替身：一轮先跑若干步终端工具再给结论，记录每个 AgentScope 会话的输入与带上来的历史。"""

    def __init__(
        self,
        *,
        steps: int = 2,
        after_step: Callable[[int], None] | None = None,
        fire_at: int = -1,
    ) -> None:
        self.steps = steps
        self._after_step = after_step
        self._fire_at = fire_at
        self.inputs: list[CreateSessionInput] = []
        self.turns: list[dict[str, Any]] = []

    async def create_session(self, inp: CreateSessionInput) -> _LongTaskSession:
        self.inputs.append(inp)
        return _LongTaskSession(
            inp,
            steps=self.steps,
            after_step=self._after_step,
            fire_at=self._fire_at,
            record=self.turns,
        )

    async def close_all(self) -> None:
        return None


def _login(client: TestClient, email: str, password: str) -> None:
    resp = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


def _register_model(
    client: TestClient, model_id: str = MODEL_ID, *, is_default: bool = True
) -> None:
    resp = client.post(
        "/api/v1/ai/models",
        json={
            "id": model_id,
            "name": f"Stub {model_id}",
            "provider": "OpenAI",
            "vendor": "openai-completions",
            "modelId": f"stub-{model_id}",
            "modelType": "chat",
            "baseUrl": "https://api.example.test/v1",
            "apiKey": "sk-test-1250",
            "enabled": True,
            "isDefault": is_default,
        },
    )
    assert resp.status_code in (200, 201), resp.text


def _restrict_project_models(client: TestClient, project_id: str) -> None:
    """给项目一份「只允许 MODEL_ID」的模型策略：用来验证项目的策略确实下发、失效后确实不再下发。"""
    resp = client.put(
        f"/api/v1/projects/{project_id}/policy",
        json={"models": {"mode": "custom", "allowedModelIds": [MODEL_ID]}},
    )
    assert resp.status_code == 200, resp.text


def _new_session(
    client: TestClient,
    title: str,
    project_id: str | None = None,
    *,
    layer: str | None = None,
) -> dict[str, Any]:
    """按页面的口径新建会话（带 layer 与 currentProjectId）：给了项目就是项目层，否则平台层。"""
    body: dict[str, Any] = {
        "title": title,
        "autoTitle": False,
        "layer": layer or ("project" if project_id else "platform"),
        "currentProjectId": project_id or "",
    }
    resp = client.post("/api/v1/chat/sessions", json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _stream(
    client: TestClient, session_id: str, body: dict[str, Any]
) -> tuple[int, list[Any], Any]:
    """发一轮流式消息：非 200 回 JSON 错误体（对话被拦在最前面的样子），200 回 SSE 事件列表。"""
    url = f"/api/v1/chat/sessions/{session_id}/messages/stream"
    with client.stream("POST", url, json=body) as resp:
        status = resp.status_code
        if status != 200:
            resp.read()
            return status, [], resp.json()
        events = [json.loads(line[6:]) for line in resp.iter_lines() if line.startswith("data: ")]
    return status, events, None


def _models_policy(inp: CreateSessionInput) -> dict[str, Any]:
    return dict(inp.metadata["projectPolicy"]["models"])


def _visible_project_ids(client: TestClient) -> set[str]:
    return {p["id"] for p in client.get("/api/v1/projects").json()["items"]}


def _boot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    return wharttest_server.create_app(database_url=":memory:", require_auth=True)


def _quiet_memory(client: TestClient) -> None:
    """关掉主会话自动记忆沉淀：后台一次性调用不该混进本用例对替身输入的断言。"""
    resp = client.post("/api/v1/chat/memories/auto-memory", json={"enabled": False})
    assert resp.status_code == 200, resp.text


@contextmanager
def _as_user(rt: Any, email: str, tenant_id: str = "t-1") -> Iterator[None]:
    users = rt.core.identity._users  # noqa: SLF001 - test helper
    user = next(u for u in users.values() if u.get("email") == email)
    tok = bind_request_context(
        RequestIdentityContext(
            user_id=str(user["id"]),
            tenant_id=tenant_id,
            role=str(user.get("role") or ""),
            display_name=str(user.get("displayName") or ""),
            email=str(user.get("email") or ""),
        )
    )
    try:
        yield
    finally:
        reset_request_context(tok)


def test_long_task_keeps_going_after_its_project_disappears_whtest1250(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """修复前复现：长任务跑到一半项目被删，上下文面板与「继续」都是 404 project_not_found。"""
    app = _boot(tmp_path, monkeypatch)
    rt = app.state.runtime
    identity = rt.core.identity

    def _drop_project(_idx: int) -> None:
        identity.delete_project("whtest1250-long")

    runner = _LongTaskRunner(steps=LONG_TASK_STEPS, after_step=_drop_project, fire_at=6)
    monkeypatch.setattr(rt, "agent_runner", runner)

    with TestClient(app) as admin:
        _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        _register_model(admin)
        _quiet_memory(admin)
        created_project = admin.post(
            "/api/v1/projects", json={"name": "长任务项目", "key": "whtest1250-long"}
        )
        assert created_project.status_code == 200, created_project.text
        pid = created_project.json()["id"]
        _restrict_project_models(admin, pid)

        sess = _new_session(admin, "读取需求文档生成测试用例", pid)
        sid = sess["id"]
        assert sess["projectId"] == pid and sess["layer"] == "project"

        # 长任务：几十步工具调用，跑到一半项目被删——这一轮照常跑完，不因项目上下文变化被打断。
        status, events, error = _stream(
            admin, sid, {"content": "读取需求文档生成测试用例", "model": MODEL_ID}
        )
        assert status == 200, error
        assert [e["type"] for e in events].count("tool_call") == LONG_TASK_STEPS
        done = events[-1]
        assert done["type"] == "done" and done["assistantMessage"]["content"] == "任务已继续完成"
        first_turn_input = runner.inputs[-1]
        assert first_turn_input.project_id == pid
        assert _models_policy(first_turn_input)["mode"] == "custom"

        # 右栏上下文面板：不再 404（修复前：project_not_found →「对象不存在或已被删除」），并说明原属项目已失效。
        ctx = admin.get(f"/api/v1/chat/context?session_id={sid}")
        assert ctx.status_code == 200, f"上下文加载失败：{ctx.text}"
        assert ctx.json()["projectContext"] == {
            "state": "deleted",
            "projectId": pid,
            "projectName": None,
        }
        assert ctx.json()["groups"]

        # 出站会话按当前有效的上下文给：不带失效的 projectId，专题会话按平台层，历史一条不少。
        detail = admin.get(f"/api/v1/chat/sessions/{sid}")
        assert detail.status_code == 200, detail.text
        assert "projectId" not in detail.json() and detail.json()["layer"] == "platform"
        assert detail.json()["projectContext"]["state"] == "deleted"
        assert [m["role"] for m in detail.json()["messages"]] == ["user", "assistant"]
        assert len(detail.json()["messages"][-1]["toolCalls"]) == LONG_TASK_STEPS
        listed = admin.get("/api/v1/chat/sessions").json()["items"]
        item = next(s for s in listed if s["id"] == sid)
        assert "projectId" not in item and item["projectContext"]["state"] == "deleted"

        # 降级不是放宽：策略取「平台层口径」= 此刻当前有效项目的策略，而不是平台默认的全量模型。
        _register_model(admin, OTHER_MODEL_ID, is_default=False)
        kept = admin.post(
            "/api/v1/projects", json={"name": "仍在的项目", "key": "whtest1250-kept"}
        ).json()["id"]
        _restrict_project_models(admin, kept)
        assert admin.post(f"/api/v1/projects/{kept}/select").status_code == 200

        # 「继续」：按平台层续跑，早期对话作为历史完整带给模型。
        status, events, error = _stream(
            admin,
            sid,
            {"content": "继续", "model": MODEL_ID, "layer": "platform", "currentProjectId": ""},
        )
        assert status == 200, f"续跑被项目解析拦截：{error}"
        done = events[-1]
        assert done["type"] == "done"
        assert [m["role"] for m in done["session"]["messages"]] == [
            "user",
            "assistant",
            "user",
            "assistant",
        ]
        assert done["session"]["projectContext"] == {
            "state": "deleted",
            "projectId": pid,
            "projectName": None,
        }
        assert [h["role"] for h in runner.turns[-1]["history"]] == ["user", "assistant"]

        # 不绑定项目：已删项目的策略不再下发，工具作用域保持中立、也不静默改投别的项目。
        resumed = runner.inputs[-1]
        assert resumed.project_id == ""
        assert resumed.metadata["layer"] == "platform"
        resumed_models = _models_policy(resumed)
        assert resumed_models["mode"] == "custom"
        assert resumed_models["allowedModelIds"] == [MODEL_ID]
        scopes = resumed.metadata["projectToolScopes"]
        assert scopes["currentProjectId"] == ""
        assert pid not in {p["id"] for p in scopes["projects"]}
        # 当前有效项目范围外的模型照旧拒绝：借一条失效会话用不上更多模型。
        status, _events, error = _stream(admin, sid, {"content": "换个模型", "model": OTHER_MODEL_ID})
        assert status == 403 and error["code"] == "model_not_allowed_in_project"

        # 非流式应答与标题总结同一口径：不再被项目 404 拦在最前面。
        plain = admin.post(
            f"/api/v1/chat/sessions/{sid}/messages", json={"content": "非流式续聊", "model": MODEL_ID}
        )
        assert plain.status_code == 200, plain.text
        assert plain.json()["session"]["projectContext"]["state"] == "deleted"
        title = admin.post(
            f"/api/v1/chat/sessions/{sid}/summarize-title", json={"onlyIfPending": True}
        )
        assert title.status_code == 200, title.text

        # 待审批的工具调用属于已失效的项目上下文：一律不放行，更不会改投别的项目执行。
        for suffix in ("/approvals/req-not-exist/stream", "/approvals/req-not-exist"):
            approve = admin.post(f"/api/v1/chat/sessions/{sid}{suffix}", json={"decision": "allow"})
            assert approve.status_code == 404, approve.text
            assert approve.json()["code"] == "session_project_unavailable"

    # 存储里的绑定原样保留（历史事实），出站与续跑按当前有效的上下文走。
    stored = next(s for s in rt.core.chat._sessions if s["id"] == sid)  # noqa: SLF001 - test helper
    assert stored["projectId"] == pid and stored["layer"] == "project"


def test_switching_project_and_archiving_do_not_break_a_session_whtest1250(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """逐个排除：任务进行中切换顶栏项目、会话所属项目被归档、当前项目指针失效，都不是 404 的来源。"""
    app = _boot(tmp_path, monkeypatch)
    rt = app.state.runtime
    runner = _LongTaskRunner(steps=2)
    monkeypatch.setattr(rt, "agent_runner", runner)

    with TestClient(app) as admin:
        _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        _register_model(admin)
        _quiet_memory(admin)
        project_a = admin.post(
            "/api/v1/projects", json={"name": "会话所属项目", "key": "whtest1250-owner"}
        ).json()["id"]
        project_b = admin.post(
            "/api/v1/projects", json={"name": "顶栏切过去的项目", "key": "whtest1250-switched"}
        ).json()["id"]
        _restrict_project_models(admin, project_a)
        sess = _new_session(admin, "长任务", project_a)
        sid = sess["id"]
        assert sess["projectContext"] == {
            "state": "active",
            "projectId": project_a,
            "projectName": "会话所属项目",
        }

        # 假设 1：任务进行中用户在顶栏切换了项目。会话仍按自己的项目解析策略与模型，
        # 工具的默认落点跟随用户正在浏览的项目（WHTEST-773 既有口径）。
        status, events, error = _stream(
            admin,
            sid,
            {"content": "继续", "model": MODEL_ID, "layer": "project", "currentProjectId": project_b},
        )
        assert status == 200, error
        switched = runner.inputs[-1]
        assert switched.project_id == project_a
        assert _models_policy(switched)["mode"] == "custom"
        assert switched.metadata["projectToolScopes"]["currentProjectId"] == project_b
        assert events[-1]["session"]["projectContext"]["state"] == "active"

        # 假设 2：会话所属项目被归档。归档不是删除：照常带项目上下文，状态如实标为 archived。
        archived = admin.post(f"/api/v1/projects/{project_a}/archive")
        assert archived.status_code == 200, archived.text
        status, events, error = _stream(admin, sid, {"content": "继续", "model": MODEL_ID})
        assert status == 200, error
        assert runner.inputs[-1].project_id == project_a
        assert events[-1]["session"]["projectContext"] == {
            "state": "archived",
            "projectId": project_a,
            "projectName": "会话所属项目",
        }
        ctx = admin.get(f"/api/v1/chat/context?session_id={sid}")
        assert ctx.status_code == 200 and ctx.json()["projectContext"]["state"] == "archived"

        # 假设 3：服务端当前项目指针指向了已删除的项目。指针会被清空，新会话只会绑到仍然可见的项目。
        assert admin.post(f"/api/v1/projects/{project_b}/select").status_code == 200
        assert admin.delete(f"/api/v1/projects/{project_b}").status_code == 200
        assert rt.core.identity.current_project_id == ""
        fresh = _new_session(admin, "指针失效后新建")
        # WHTEST-1306：平台层新建对话（_new_session 未带项目时按页面口径发 layer=platform）不绑定
        # 任何项目——不再回落到第一个可见项目；指针失效照旧不破坏创建。
        assert "projectId" not in fresh and fresh["layer"] == "platform"
        status, _events, error = _stream(admin, fresh["id"], {"content": "你好", "model": MODEL_ID})
        assert status == 200, error

    stored = next(s for s in rt.core.chat._sessions if s["id"] == sid)  # noqa: SLF001 - test helper
    assert stored["projectId"] == project_a


def test_stale_client_project_params_do_not_break_existing_sessions_whtest1250(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """假设 4：前端在续跑 / 重试 / 刷新恢复时带了过期的项目上下文。已有会话以自己为准，过期参数视同没带。"""
    app = _boot(tmp_path, monkeypatch)
    rt = app.state.runtime
    runner = _LongTaskRunner(steps=1)
    monkeypatch.setattr(rt, "agent_runner", runner)

    with TestClient(app) as admin:
        _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        _register_model(admin)
        _quiet_memory(admin)
        project_a = admin.post(
            "/api/v1/projects", json={"name": "会话所属项目", "key": "whtest1250-own"}
        ).json()["id"]
        doomed = admin.post(
            "/api/v1/projects", json={"name": "页面还停着的已删项目", "key": "whtest1250-doomed"}
        ).json()["id"]
        _restrict_project_models(admin, project_a)
        assert admin.delete(f"/api/v1/projects/{doomed}").status_code == 200

        # 专题会话：过期的 currentProjectId 不能改绑，策略仍按会话自己的项目，工具默认落点也是它。
        sid = _new_session(admin, "绑定项目 A", project_a)["id"]
        status, _events, error = _stream(
            admin,
            sid,
            {"content": "继续", "model": MODEL_ID, "layer": "project", "currentProjectId": doomed},
        )
        assert status == 200, error
        bound = runner.inputs[-1]
        assert bound.project_id == project_a and _models_policy(bound)["mode"] == "custom"
        assert bound.metadata["projectToolScopes"]["currentProjectId"] == project_a
        assert doomed not in {p["id"] for p in bound.metadata["projectToolScopes"]["projects"]}

        # 主会话归属用户级：过期的项目当作没带，回落服务端当前有效项目。
        main_sid = admin.get("/api/v1/chat/main-session").json()["id"]
        status, _events, error = _stream(
            admin,
            main_sid,
            {"content": "继续", "model": MODEL_ID, "layer": "project", "currentProjectId": doomed},
        )
        assert status == 200, error
        assert runner.inputs[-1].project_id in _visible_project_ids(admin)


def test_cross_tenant_binding_degrades_without_leaking_the_foreign_project_whtest1250(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """假设 5：项目在另一个租户。会话上残留跨租户项目 id 时按平台层继续，对方项目的一切都不下发。"""
    app = _boot(tmp_path, monkeypatch)
    rt = app.state.runtime
    runner = _LongTaskRunner(steps=1)
    monkeypatch.setattr(rt, "agent_runner", runner)

    with TestClient(app) as admin:
        _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        _register_model(admin)
        _quiet_memory(admin)
        sess = _new_session(admin, "跨租户残留")
        stored = next(s for s in rt.core.chat._sessions if s["id"] == sess["id"])  # noqa: SLF001
        stored["projectId"] = "other-tenant-proj"
        stored["layer"] = "project"

        ctx = admin.get(f"/api/v1/chat/context?session_id={sess['id']}")
        assert ctx.status_code == 200, ctx.text
        assert ctx.json()["projectContext"] == {
            "state": "deleted",
            "projectId": "other-tenant-proj",
            "projectName": None,
        }
        status, _events, error = _stream(admin, sess["id"], {"content": "继续", "model": MODEL_ID})
        assert status == 200, error
        degraded = runner.inputs[-1]
        assert degraded.project_id == "" and _models_policy(degraded)["mode"] == "all"
        scopes = degraded.metadata["projectToolScopes"]
        assert "other-tenant-proj" not in {p["id"] for p in scopes["projects"]}


def test_project_scope_stays_fail_closed_whtest1250(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """安全边界不放松：显式指定不存在 / 跨租户 / 已无权访问的项目仍 404；被移出项目后续聊与审批照旧拒绝。"""
    app = _boot(tmp_path, monkeypatch)
    rt = app.state.runtime
    runner = _LongTaskRunner(steps=1)
    monkeypatch.setattr(rt, "agent_runner", runner)

    with TestClient(app) as admin, TestClient(app) as member:
        _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        _register_model(admin)
        _quiet_memory(admin)
        role = admin.post(
            "/api/v1/roles",
            json={
                "name": "对话成员",
                "code": "whtest1250_member",
                "permissions": ["project.view", "approval.decide"],
                "assignable": True,
            },
        )
        assert role.status_code == 200, role.text
        invited = admin.post(
            "/api/v1/users/invite",
            json={
                "email": MEMBER_EMAIL,
                "displayName": MEMBER_NAME,
                "role": role.json()["id"],
                "initialPassword": MEMBER_PWD,
            },
        )
        assert invited.status_code == 200, invited.text
        users = rt.core.identity._users  # noqa: SLF001 - test helper
        admin_name = str(users["u-admin"]["displayName"])
        shared = admin.post(
            "/api/v1/projects",
            json={
                "name": "成员共享项目",
                "key": "whtest1250-shared",
                "members": [
                    {"name": MEMBER_NAME, "role": "member"},
                    {"name": admin_name, "role": "member"},
                ],
            },
        )
        assert shared.status_code == 200, shared.text
        shared_id = shared.json()["id"]
        _restrict_project_models(admin, shared_id)
        doomed = admin.post(
            "/api/v1/projects", json={"name": "待删项目", "key": "whtest1250-doomed"}
        ).json()["id"]
        assert admin.delete(f"/api/v1/projects/{doomed}").status_code == 200

        # 新建会话（含首条消息直接新建、快捷对话）：显式项目必须真实可用，跨租户与不存在同一口径。
        for bad_pid in (doomed, "other-tenant-proj", "no-such-project"):
            denied = admin.post(
                "/api/v1/chat/sessions",
                json={"title": "越权新建", "autoTitle": False, "currentProjectId": bad_pid},
            )
            assert denied.status_code == 404, denied.text
            assert denied.json()["code"] == "project_not_found"
        status, _events, error = _stream(
            admin,
            "sess-never-created",
            {"content": "你好", "model": MODEL_ID, "currentProjectId": "other-tenant-proj"},
        )
        assert status == 404 and error["code"] == "project_not_found"
        quick = admin.post(
            "/api/v1/chat/quick", json={"question": "你好", "currentProjectId": "other-tenant-proj"}
        )
        assert quick.status_code == 404 and quick.json()["code"] == "project_not_found"

        # 成员在项目里建的会话：项目在时带项目策略。
        _login(member, MEMBER_EMAIL, MEMBER_PWD)
        member_sid = _new_session(member, "成员的长任务", shared_id)["id"]
        status, _events, error = _stream(
            member, member_sid, {"content": "读取需求文档", "model": MODEL_ID}
        )
        assert status == 200, error
        assert runner.inputs[-1].project_id == shared_id
        assert _models_policy(runner.inputs[-1])["mode"] == "custom"

        # 被移出成员名单：项目还在，会话不能绕开它继续——续聊与审批都拒绝，但错误码说清了原因，
        # 会话与上下文照常可读（状态 revoked），不会再拿失效项目去拉私有模型。
        removed = admin.delete(f"/api/v1/projects/{shared_id}/members/{MEMBER_NAME}")
        assert removed.status_code == 200, removed.text
        assert member.get(f"/api/v1/projects/{shared_id}").status_code == 404
        revoked_context = {
            "state": "revoked",
            "projectId": shared_id,
            "projectName": None,
        }
        ctx = member.get(f"/api/v1/chat/context?session_id={member_sid}")
        assert ctx.status_code == 200, ctx.text
        assert ctx.json()["projectContext"] == revoked_context
        detail = member.get(f"/api/v1/chat/sessions/{member_sid}")
        assert detail.status_code == 200 and "projectId" not in detail.json()
        assert detail.json()["projectContext"] == revoked_context
        assert [m["role"] for m in detail.json()["messages"]] == ["user", "assistant"]

        created_before = len(runner.inputs)
        for path in ("/messages/stream", "/messages"):
            blocked = member.post(
                f"/api/v1/chat/sessions/{member_sid}{path}",
                json={"content": "继续", "model": MODEL_ID},
            )
            assert blocked.status_code == 404, blocked.text
            assert blocked.json()["code"] == "session_project_unavailable"
        for path in ("/approvals/req-not-exist/stream", "/approvals/req-not-exist"):
            blocked = member.post(
                f"/api/v1/chat/sessions/{member_sid}{path}", json={"decision": "allow"}
            )
            assert blocked.status_code == 404, blocked.text
            assert blocked.json()["code"] == "session_project_unavailable"
        assert len(runner.inputs) == created_before
        # 而他不能再在这个项目里新建会话。
        denied = member.post(
            "/api/v1/chat/sessions",
            json={"title": "已无权访问", "autoTitle": False, "currentProjectId": shared_id},
        )
        assert denied.status_code == 404 and denied.json()["code"] == "project_not_found"

        # 钉在失效项目上的插件工具调用照旧被拒，不会落到别的项目上执行。
        with _as_user(rt, ADMIN_EMAIL):
            raw = build_chat_project_tool_scopes(rt, neutral=True)
        scopes = normalize_chat_tool_scopes(raw)
        assert scopes is not None and doomed not in {p.id for p in scopes.projects}
        target, denied_tool = resolve_plugin_tool_target_project(
            doomed,
            tool_name=PROBE_TOOL,
            tool_mode="读",
            scopes=scopes,
            authorized=authorized_projects_for_plugin_tool(PROBE_TOOL, "读", scopes),
        )
        assert target is None and denied_tool is not None
        assert denied_tool["code"] == "project_not_accessible"


def test_contract_doc_states_the_session_project_context_whtest1250() -> None:
    """契约文档「会话的项目上下文」小节与实现同口径：状态枚举与错误码不许各写一套。"""
    repo_root = Path(__file__).resolve().parents[1]
    contracts = (repo_root / "docs/核心契约规范.md").read_text(encoding="utf-8")
    marker = "会话的项目上下文（WHTEST-1250"
    assert marker in contracts, "CONTRACTS-v1.md 找不到「会话的项目上下文」小节"
    section = contracts.split(marker, 1)[1].split("\n---", 1)[0]
    documented = set(re.findall(r"`(active|archived|deleted|revoked)`", section))
    assert documented == {PROJECT_ACTIVE, PROJECT_ARCHIVED, PROJECT_DELETED, PROJECT_REVOKED}
    for keyword in ("projectContext", "session_project_unavailable", "project_not_found"):
        assert keyword in section, keyword
    # 「会话以自己的项目为准、过期参数视同没带」与「失效项目上下文里的审批不放行」都要写明。
    assert "视同没带" in section and "审批不放行" in section
