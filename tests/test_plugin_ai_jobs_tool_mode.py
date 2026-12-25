"""Tool mode of server-driven plugin AI jobs (`aiJobs.tools`).

In tool mode the model writes the plugin's data itself, through the plugin's own declared
`aiTools`, instead of answering with text that `parse` validates and `apply` persists
(docs/FRONTEND-PLUGIN-CONTRACT.md §8.4). The trust boundary that opens is pinned here:

- manifest: only the plugin's own `aiTools`, each mapped to an action that carries a permission
  (a write tool behind a read-only permission is refused at load time);
- job tools: the calling identity holds that permission, the project lets the plugin be written
  to, the tool is registered, and a tool-approval rule that forbids the tool or demands a human
  approval wins — only the default "写操作需审批" ask is lifted, because the job owner started
  the job from the plugin page on purpose;
- the T2 bridge path is untouched: no job tools there and write tools are never attached;
- every `aiTools` model call is authorized against `entry.actionPermissions` (the invoker talks
  to the worker directly and never passes the HTTP gate);
- the runner reports a tool batch as done and settles without `parse` / `apply`.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from agentscope.permission import PermissionBehavior
from fastapi.testclient import TestClient
from pydantic import ValidationError
from test_plugin_ai_jobs_runner import _FakeRuntime, _FakeWorker, _scope, _wait_until
from wharttest_ai import (
    is_non_interactive_tool_context,
    plugin_tool_host_context,
    toolkit_bridge,
)
from wharttest_ai.plugin_ai_tools import DynamicPluginToolInput, register_active_plugin_ai_tools
from wharttest_ai.tools import PLATFORM_TOOL_REGISTRY, ToolDefinition, get_platform_tool
from wharttest_contracts import PluginAiJobsSpec, PluginAiToolSpec, PluginManifest, ServiceError
from wharttest_server import plugin_ai_jobs, plugin_ai_service
from wharttest_server.app import create_app
from wharttest_server.plugin_ai_service import (
    job_tools_allowed,
    prepare_plugin_ai_turn,
    resolve_bridge_job_tools,
    run_plugin_ai_turn,
)
from wharttest_server.runtime import PlatformRuntime
from wharttest_services.identity import (
    RequestIdentityContext,
    bind_request_context,
    reset_request_context,
)

PID = "com.wharttest.test-cases"
VIEW = "project.view"
WRITE = "project.write"
READ_TOOL = "wharttest__plugin_com_wharttest_test_cases__list_test_cases"
WRITE_TOOL = "wharttest__plugin_com_wharttest_test_cases__create_test_case"
UPDATE_TOOL = "wharttest__plugin_com_wharttest_test_cases__update_test_case"

# The job bookkeeping actions every server-driven job needs; tool mode has no parse / apply.
JOB_ACTIONS = {
    "ai/job-create": VIEW,
    "ai/job-resume": VIEW,
    "ai/job-cancel": VIEW,
    "ai/job-get": VIEW,
    "ai/job-heartbeat": VIEW,
    "ai/job-interrupt": VIEW,
    "ai/prepare-generate": VIEW,
    "ai/job-batch": VIEW,
    "ai/job-discard": VIEW,
}
TOOL_ACTIONS = {"cases/list": VIEW, "ai/create-case": WRITE, "cases/update": WRITE}
TOOLS = [
    {"name": "list_test_cases", "action": "cases/list", "mode": "read"},
    {"name": "create_test_case", "action": "ai/create-case", "mode": "write"},
    {"name": "update_test_case", "action": "cases/update", "mode": "write"},
]
TOOL_JOB = {"driver": "server", "tools": ["list_test_cases", "create_test_case"], "maxToolIters": 60}


def _manifest(**overrides: Any) -> PluginManifest:
    data: dict[str, Any] = {
        "manifestVersion": 1,
        "id": PID,
        "name": "Test Cases",
        "version": "0.1.0",
        "kind": "module",
        "tier": "T1",
        "distribution": "binary",
        "data": {"class": "none"},
        "entry": {
            "transport": "jsonrpc",
            "command": ["python", "-u", "worker.py"],
            "actionPermissions": {**JOB_ACTIONS, **TOOL_ACTIONS},
        },
        "aiTools": TOOLS,
        "aiJobs": TOOL_JOB,
    }
    data.update(overrides)
    return PluginManifest.model_validate(data)


# ---------- manifest contract ----------


def test_tool_mode_manifest_names_its_own_tools_and_needs_no_parse_or_apply() -> None:
    manifest = _manifest()
    assert manifest.ai_jobs is not None
    assert manifest.ai_jobs.tools == ["list_test_cases", "create_test_case"]
    assert manifest.ai_jobs.max_tool_iters == 60
    dumped = manifest.model_dump(by_alias=True)["aiJobs"]
    assert dumped["tools"] == ["list_test_cases", "create_test_case"]
    assert dumped["maxToolIters"] == 60
    # Defaults: a plain server-driven job is JSON mode with the documented iteration allowance.
    dumped_all = _manifest().model_dump(by_alias=True)
    dumped_all["entry"]["actionPermissions"].update(
        {"ai/parse-generate": VIEW, "cases/apply-ai": WRITE}
    )
    plain = PluginManifest.model_validate({**dumped_all, "aiJobs": {"driver": "server"}})
    assert plain.ai_jobs is not None and plain.ai_jobs.tools == []
    assert plain.ai_jobs.max_tool_iters == 40
    assert plain.model_dump(by_alias=True)["aiJobs"]["maxToolIters"] == 40


def test_json_mode_still_requires_parse_and_apply_but_tool_mode_does_not() -> None:
    # JSON mode has both steps, so both actions must carry a permission (the existing rule).
    with pytest.raises(ValidationError, match="aiJobs actions must be declared"):
        _manifest(aiJobs={"driver": "server"})
    # Tool mode has neither step: nothing to parse, nothing to apply.
    assert _manifest().ai_jobs is not None


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"aiJobs": {**TOOL_JOB, "tools": ["steal_cases"]}}, "not declared in this plugin's aiTools"),
        (
            {
                "aiTools": [*TOOLS, {"name": "orphan_tool", "action": "cases/orphan", "mode": "read"}],
                "aiJobs": {**TOOL_JOB, "tools": ["orphan_tool"]},
            },
            "not covered by entry.actionPermissions",
        ),
        (
            {
                # A write tool behind a read-only permission would let a viewer write through the model.
                "entry": {
                    "transport": "jsonrpc",
                    "command": ["python", "-u", "worker.py"],
                    "actionPermissions": {**JOB_ACTIONS, **TOOL_ACTIONS, "ai/create-case": VIEW},
                },
            },
            "is a write tool but",
        ),
        ({"aiJobs": {**TOOL_JOB, "tools": ["list_test_cases", "list_test_cases"]}}, "Duplicate"),
        ({"aiJobs": {**TOOL_JOB, "tools": ["List Cases"]}}, "Invalid aiJobs.tools entry"),
    ],
)
def test_tool_mode_refuses_what_it_cannot_gate(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        _manifest(**overrides)


@pytest.mark.parametrize("value", [5, 201, 0])
def test_tool_iteration_allowance_is_bounded(value: int) -> None:
    with pytest.raises(ValidationError):
        _manifest(aiJobs={**TOOL_JOB, "maxToolIters": value})


@pytest.mark.parametrize("key", ["maxToolIters", "max_tool_iters"])
def test_tool_iteration_allowance_accepts_both_spellings(key: str) -> None:
    for value in (6, 200):
        manifest = _manifest(aiJobs={**TOOL_JOB, key: value})
        assert manifest.ai_jobs is not None and manifest.ai_jobs.max_tool_iters == value


# ---------- job tools: which ones a job turn may call ----------


class _Runtime:
    """Just enough runtime for tool resolution: permissions, the project's write policy, the
    model, and the tool approval rules."""

    def __init__(
        self,
        *,
        denied: set[str] | None = None,
        readonly: bool = False,
        rules: dict[str, Any] | None = None,
        supports_tools: bool = True,
    ) -> None:
        self.host = SimpleNamespace(entries=[])
        self.denied = denied or set()
        self.readonly = readonly
        self.post_checks: list[str] = []
        self.asked: list[str] = []
        model: dict[str, Any] = {"id": "m-1", "name": "default", "modelId": "default"}
        if not supports_tools:
            model["supportsTools"] = False
        self.core = SimpleNamespace(
            identity=SimpleNamespace(
                current_display_name="Tester",
                get_project_policy=lambda _pid: SimpleNamespace(model_dump=lambda **_kw: {}),
            ),
            project_config=SimpleNamespace(),
            ai_gateway=SimpleNamespace(
                resolve_chat_model=lambda _mid, *, project_policy, project_models: model,
                get_tool_approval_rules=lambda: rules
                or {"defaultPolicy": "写操作需审批", "rules": []},
                platform_tools=lambda: [],
            ),
        )

    def allowed(self, permission: str | None) -> bool:
        self.asked.append(str(permission))
        return bool(permission) and permission not in self.denied

    def check_project_plugin_access(
        self,
        plugin_id: str,
        *,
        method: str = "GET",
        project_id: str | None = None,
        nav_overrides: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        if method != "POST":
            return
        self.post_checks.append(plugin_id)
        if self.readonly:
            raise ServiceError("plugin_readonly_in_project", "此项目把该插件设成了只读", 403)


def _registry(
    monkeypatch: pytest.MonkeyPatch,
    *,
    missing: set[str] | None = None,
    owner: str = PID,
    action: str | None = None,
) -> None:
    registered = {
        READ_TOOL: ("读", "never", "list_test_cases"),
        WRITE_TOOL: ("写", "never", "create_test_case"),
    }
    gone = missing or set()
    overridden_action = action

    def get(name: str) -> Any:
        if name in gone or name not in registered:
            return None
        mode, approval, tool_action = registered[name]
        return SimpleNamespace(
            mode=mode, approval=approval, action=overridden_action or tool_action
        )

    def owner_of(name: str) -> str:
        return owner if name in registered and name not in gone else ""

    monkeypatch.setattr(plugin_ai_service, "get_platform_tool", get)
    monkeypatch.setattr(plugin_ai_service, "get_platform_tool_owner", owner_of)


async def _resolve(rt: Any, manifest: PluginManifest, spec: Any = None) -> list[str]:
    assert manifest.ai_jobs is not None
    return await resolve_bridge_job_tools(
        rt,
        caller_pid=PID,
        caller_manifest=manifest,
        project_id="proj-1",
        spec=spec or manifest.ai_jobs,
        project_policy=rt.core.identity.get_project_policy("proj-1"),
    )


async def test_job_tools_are_the_plugins_own_and_clear_every_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _registry(monkeypatch)
    rt = _Runtime()
    assert await _resolve(rt, _manifest()) == [READ_TOOL, WRITE_TOOL]
    # Each tool's action permission is asked of the calling identity …
    assert set(rt.asked) == {VIEW, WRITE}
    # … and the project's write policy is checked for the write tool only.
    assert rt.post_checks == [PID]


async def test_a_tool_without_its_permission_fails_the_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _registry(monkeypatch)
    rt = _Runtime(denied={WRITE})
    with pytest.raises(ServiceError) as exc:
        await _resolve(rt, _manifest())
    assert exc.value.code == "permission_denied"
    # A read-only job (lookup tool only) does not need the write permission.
    assert await _resolve(
        rt, _manifest(aiJobs={"driver": "server", "tools": ["list_test_cases"]})
    ) == [READ_TOOL]


async def test_a_readonly_project_refuses_write_tools_but_not_read_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _registry(monkeypatch)
    rt = _Runtime(readonly=True)
    with pytest.raises(ServiceError) as exc:
        await _resolve(rt, _manifest())
    assert exc.value.code == "plugin_readonly_in_project"
    assert await _resolve(
        rt, _manifest(aiJobs={"driver": "server", "tools": ["list_test_cases"]})
    ) == [READ_TOOL]


async def test_an_unregistered_tool_fails_instead_of_downgrading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _registry(monkeypatch, missing={WRITE_TOOL})
    with pytest.raises(ServiceError) as exc:
        await _resolve(_Runtime(), _manifest())
    assert exc.value.code == "plugin_ai_tools_unavailable"


async def test_a_same_named_tool_of_another_plugin_is_never_attached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Registry names collapse `.` / `-`, so two plugin ids can map to one tool name. The active
    # registration must belong to the calling plugin, with the manifest's action and mode.
    _registry(monkeypatch, owner="com-wharttest-test-cases")
    with pytest.raises(ServiceError) as exc:
        await _resolve(_Runtime(), _manifest())
    assert exc.value.code == "plugin_ai_tools_misconfigured"
    _registry(monkeypatch, action="steal_cases")
    with pytest.raises(ServiceError) as exc:
        await _resolve(_Runtime(), _manifest())
    assert exc.value.code == "plugin_ai_tools_misconfigured"


class _PolicyRuntime(_Runtime):
    """A runtime whose project policy / exposure table is under test."""

    def __init__(self, *, policy: dict[str, Any], exposed: dict[str, bool]) -> None:
        super().__init__()
        self.core.identity = SimpleNamespace(
            current_display_name="Tester",
            get_project_policy=lambda _pid: SimpleNamespace(model_dump=lambda **_kw: policy),
        )
        self.core.ai_gateway.platform_tools = lambda: [
            {"name": name, "exposed": value} for name, value in exposed.items()
        ]


async def test_project_mcp_policy_gates_job_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    _registry(monkeypatch)
    blocked = _PolicyRuntime(
        policy={"mcp": {"mode": "custom", "platformToolMode": "none"}}, exposed={}
    )
    with pytest.raises(ServiceError) as exc:
        await _resolve(blocked, _manifest())
    assert exc.value.code == "plugin_ai_tools_blocked"


async def test_an_unexposed_tool_is_refused_instead_of_silently_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _registry(monkeypatch)
    rt = _PolicyRuntime(policy={}, exposed={WRITE_TOOL: False, READ_TOOL: True})
    with pytest.raises(ServiceError) as exc:
        await _resolve(rt, _manifest())
    assert exc.value.code == "plugin_ai_tools_blocked"


@pytest.mark.parametrize(
    ("rules", "code", "state"),
    [
        # The default "写操作需审批" ask is the one thing a job lifts: its owner started it.
        ({"defaultPolicy": "写操作需审批", "rules": []}, "", ""),
        ({"defaultPolicy": "写操作需审批", "rules": [{"tool": WRITE_TOOL, "policy": "自动通过"}]}, "", ""),
        ({"defaultPolicy": "写操作需审批", "rules": [{"tool": "ai/create-case", "policy": "自动通过"}]}, "", ""),
        # Anything an admin configured explicitly wins: a job cannot answer an approval prompt.
        (
            {"defaultPolicy": "写操作需审批", "rules": [{"tool": WRITE_TOOL, "policy": "禁止"}]},
            "plugin_ai_tools_blocked",
            "禁止",
        ),
        # The runtime wrapper keys rules by the aiTool name too; the precheck must see them.
        (
            {"defaultPolicy": "写操作需审批", "rules": [{"tool": "create_test_case", "policy": "禁止"}]},
            "plugin_ai_tools_blocked",
            "禁止",
        ),
        (
            {"defaultPolicy": "写操作需审批", "rules": [{"tool": WRITE_TOOL, "policy": "需审批"}]},
            "plugin_ai_tools_blocked",
            "需审批",
        ),
        ({"defaultPolicy": "全部需审批", "rules": []}, "plugin_ai_tools_blocked", "需审批"),
    ],
)
async def test_tool_approval_rules_win_over_the_job(
    monkeypatch: pytest.MonkeyPatch, rules: dict[str, Any], code: str, state: str
) -> None:
    _registry(monkeypatch)
    rt = _Runtime(rules=rules)
    if not code:
        assert await _resolve(rt, _manifest()) == [READ_TOOL, WRITE_TOOL]
        return
    with pytest.raises(ServiceError) as exc:
        await _resolve(rt, _manifest())
    assert exc.value.code == code and state in exc.value.message


async def test_a_read_tool_with_an_explicit_rule_blocks_the_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Read tools are prechecked too: an explicit deny / ask cannot be answered by a job."""
    _registry(monkeypatch)
    rules = {"defaultPolicy": "写操作需审批", "rules": [{"tool": READ_TOOL, "policy": "禁止"}]}
    with pytest.raises(ServiceError) as exc:
        await _resolve(_Runtime(rules=rules), _manifest())
    assert exc.value.code == "plugin_ai_tools_blocked" and "禁止" in exc.value.message


def test_job_tools_allowed_follows_every_declared_tool() -> None:
    manifest = _manifest()
    spec = manifest.ai_jobs
    assert job_tools_allowed(_Runtime(), caller_manifest=manifest, spec=spec) is True
    assert job_tools_allowed(_Runtime(denied={VIEW}), caller_manifest=manifest, spec=spec) is False
    assert (
        job_tools_allowed(_Runtime(denied={WRITE}), caller_manifest=manifest, spec=spec) is False
    )
    # A tool the manifest does not declare cannot be checked, so it is not allowed.
    assert (
        job_tools_allowed(
            _Runtime(), caller_manifest=manifest, spec=SimpleNamespace(tools=["ghost_tool"])
        )
        is False
    )


# ---------- the turn: what the model is given ----------


async def _prepare(rt: Any, manifest: PluginManifest, *, tool_mode: bool, **body: Any) -> Any:
    kwargs: dict[str, Any] = {}
    if tool_mode:
        kwargs = {
            "ai_job": manifest.ai_jobs,
            "job_context": {"jobId": "j-1", "batchIndex": 2, "driverId": "runner-1"},
        }
    return await prepare_plugin_ai_turn(
        rt,
        plugin_id=PID,
        tenant_id="t-1",
        user_id="u-1",
        project_id="proj-1",
        body={"prompt": "为下面两条需求补充测试用例", "enablePluginReadTools": True, **body},
        plugin_manifest=manifest,
        **kwargs,
    )


async def test_a_job_turn_attaches_exactly_its_tools_and_approves_only_the_write_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _registry(monkeypatch)
    rt = _Runtime()
    manifest = _manifest()
    setup = await _prepare(rt, manifest, tool_mode=True)
    assert setup.job_tools == [READ_TOOL, WRITE_TOOL]
    # Exactly the declared tools: the plugin's other tools (update_test_case) stay out.
    assert setup.session_input.mcp_tools == [READ_TOOL, WRITE_TOOL]
    assert setup.tools_enabled is True
    metadata = setup.session_input.metadata
    assert metadata["maxIters"] == 60
    assert metadata["autoApprovedTools"] == [WRITE_TOOL]
    assert READ_TOOL not in metadata["autoApprovedTools"]
    assert metadata["disableSkills"] is True
    assert "可用工具（" in metadata["systemPrompt"]
    assert READ_TOOL in metadata["systemPrompt"] and WRITE_TOOL in metadata["systemPrompt"]
    # The batch the tool calls belong to travels in the trusted host scope, not in the request.
    assert setup.host_tool_scope["aiJob"] == {
        "jobId": "j-1",
        "batchIndex": 2,
        "driverId": "runner-1",
    }
    assert "aiJob" not in setup.session_input.metadata


async def test_a_blocked_tool_fails_before_any_token_is_spent(monkeypatch: pytest.MonkeyPatch) -> None:
    _registry(monkeypatch)
    rt = _Runtime(rules={"defaultPolicy": "写操作需审批", "rules": [{"tool": WRITE_TOOL, "policy": "禁止"}]})
    with pytest.raises(ServiceError) as exc:
        await _prepare(rt, _manifest(), tool_mode=True)
    assert exc.value.code == "plugin_ai_tools_blocked"


async def test_a_model_without_tool_support_refuses_a_tool_mode_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _registry(monkeypatch)
    with pytest.raises(ServiceError) as exc:
        await _prepare(_Runtime(supports_tools=False), _manifest(), tool_mode=True)
    assert exc.value.code == "plugin_ai_tools_unsupported"


async def test_the_bridge_turn_is_untouched_by_tool_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    _registry(monkeypatch)
    setup = await _prepare(_Runtime(), _manifest(), tool_mode=False)
    # The page-driven call keeps its old shape: read-only lookup tools (the caller's own read
    # tools included), no write tool, no automatic approval, 6 rounds, no job scope.
    assert setup.job_tools == []
    assert setup.session_input.mcp_tools == [READ_TOOL]
    metadata = setup.session_input.metadata
    assert "autoApprovedTools" not in metadata
    assert metadata["maxIters"] == 6
    assert "可用只读查阅工具（" in metadata["systemPrompt"]
    assert "aiJob" not in setup.host_tool_scope


async def test_a_request_body_cannot_approve_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    _registry(monkeypatch)
    # `autoApprovedTools` in a body is just an ignored key: the metadata is built by the host.
    setup = await _prepare(_Runtime(), _manifest(), tool_mode=False, autoApprovedTools=[WRITE_TOOL])
    assert "autoApprovedTools" not in setup.session_input.metadata


class _FakeTurnSession:
    def __init__(self, events: list[tuple[str, dict[str, Any]]], seen: list[bool]) -> None:
        self._events = events
        self._seen = seen

    async def run_turn(self, _input: Any) -> Any:
        self._seen.append(is_non_interactive_tool_context())
        for event_type, data in self._events:
            yield SimpleNamespace(type=event_type, data=data)

    async def close(self) -> None:
        return None


class _FakeAgentRunner:
    def __init__(self, events: list[tuple[str, dict[str, Any]]], seen: list[bool]) -> None:
        self._events = events
        self._seen = seen

    async def create_session(self, _input: Any) -> _FakeTurnSession:
        return _FakeTurnSession(self._events, self._seen)


async def test_a_job_turn_is_non_interactive_and_a_denied_call_fails_the_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A background job cannot answer an approval prompt: ASK fails closed, and a denied write
    fails the batch instead of settling it as applied with nothing written."""
    _registry(monkeypatch)
    rt = _Runtime()
    seen: list[bool] = []
    rt.agent_runner = _FakeAgentRunner(
        [("tool.result", {"status": "denied", "tool": WRITE_TOOL, "displayName": "create_test_case"})],
        seen,
    )
    setup = await _prepare(rt, _manifest(), tool_mode=True)
    with pytest.raises(ServiceError) as exc:
        await run_plugin_ai_turn(rt, setup)
    assert exc.value.code == "plugin_ai_tools_blocked"
    assert WRITE_TOOL in exc.value.message
    assert seen == [True]


async def test_a_bridge_turn_with_a_denied_tool_is_not_a_job_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _registry(monkeypatch)
    rt = _Runtime()
    seen: list[bool] = []
    rt.agent_runner = _FakeAgentRunner(
        [("tool.result", {"status": "denied", "tool": READ_TOOL, "displayName": "list_test_cases"})],
        seen,
    )
    setup = await _prepare(rt, _manifest(), tool_mode=False)
    result = await run_plugin_ai_turn(rt, setup)
    assert result["ok"] is True
    assert seen == [False]


# ---------- toolkit: the lifted ask is the default one only ----------


def _write_tool() -> ToolDefinition:
    return ToolDefinition(
        name=WRITE_TOOL,
        domain="plugin_test_cases",
        action="create_test_case",
        description="Create a test case",
        input_model=DynamicPluginToolInput,
        handler=lambda _payload: None,
        mode="写",
    )


def _wrap(tool: ToolDefinition, approval_config: dict[str, Any], *, auto_approved: bool) -> Any:
    wrapped, _meta = toolkit_bridge._wrap_platform_tool(
        tool,
        approval_config=approval_config,
        ai_gateway=None,
        auto_approved=auto_approved,
    )
    return wrapped._base_decision


@pytest.mark.parametrize(
    ("approval_config", "auto_approved", "expected"),
    [
        ({"defaultPolicy": "写操作需审批", "rules": []}, False, PermissionBehavior.ASK),
        ({"defaultPolicy": "写操作需审批", "rules": []}, True, PermissionBehavior.ALLOW),
        (
            {"defaultPolicy": "写操作需审批", "rules": [{"tool": WRITE_TOOL, "policy": "禁止"}]},
            True,
            PermissionBehavior.DENY,
        ),
        (
            {"defaultPolicy": "写操作需审批", "rules": [{"tool": WRITE_TOOL, "policy": "需审批"}]},
            True,
            PermissionBehavior.ASK,
        ),
        ({"defaultPolicy": "全部需审批", "rules": []}, True, PermissionBehavior.ASK),
        ({"defaultPolicy": "全部自动通过", "rules": []}, False, PermissionBehavior.ALLOW),
    ],
)
def test_automatic_approval_lifts_the_default_write_ask_and_nothing_else(
    approval_config: dict[str, Any], auto_approved: bool, expected: PermissionBehavior
) -> None:
    assert _wrap(_write_tool(), approval_config, auto_approved=auto_approved).behavior is expected


def test_toolkit_builder_approves_only_the_named_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, bool]] = []
    real = toolkit_bridge._wrap_platform_tool

    def spy(tool_def: ToolDefinition, **kwargs: Any) -> Any:
        seen.append((tool_def.name, kwargs.get("auto_approved", False)))
        return real(tool_def, **kwargs)

    monkeypatch.setattr(toolkit_bridge, "_wrap_platform_tool", spy)
    monkeypatch.setattr(toolkit_bridge, "build_builtin_platform_tools", lambda **_kw: [_write_tool()])
    monkeypatch.setattr(toolkit_bridge, "build_skill_admin_tools", lambda **_kw: [])
    monkeypatch.setattr("wharttest_ai.mcp_bridge.build_external_mcp_clients", lambda **_kw: [])
    toolkit_bridge.build_agent_toolkit(allowed_tools=[WRITE_TOOL], disable_skills=True)
    toolkit_bridge.build_agent_toolkit(
        allowed_tools=[WRITE_TOOL], disable_skills=True, auto_approved_tools=frozenset({WRITE_TOOL})
    )
    # First build (a chat turn or the bridge): not approved. Second (a job turn): approved.
    assert seen == [(WRITE_TOOL, False), (WRITE_TOOL, True)]


# ---------- aiTools calls pass the same permission gate as the page ----------


class _Client:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any], str]] = []

    async def invoke(
        self, action: str, payload: dict[str, Any], tenant: str = "t-1", timeout: float = 5.0
    ) -> dict[str, Any]:
        self.calls.append((action, payload, tenant))
        return {"ok": True, "action": action}


@pytest.fixture()
def demo_plugin() -> Any:
    """An active plugin with one write aiTool and a running worker; cleaned out of the registry."""
    host = SimpleNamespace(
        entries=[
            SimpleNamespace(
                id="custom.demo",
                state="active",
                manifest=SimpleNamespace(
                    name="Demo",
                    ai_tools=[
                        PluginAiToolSpec(name="create_case", action="cases/create", mode="write")
                    ],
                ),
            )
        ],
        contributions=[],
    )
    try:
        yield host
    finally:
        PLATFORM_TOOL_REGISTRY.remove_all_for_owner("manifest_ai", "custom.demo")


async def _call(name: str, **payload: Any) -> Any:
    tool = get_platform_tool(name)
    assert tool is not None
    return await tool.handler(tool.input_model.model_validate(payload))


def test_registering_ai_tools_requires_an_authorizer(demo_plugin: Any) -> None:
    # Mandatory by signature: there is no "forgot to wire the gate" mode.
    with pytest.raises(TypeError):
        register_active_plugin_ai_tools(demo_plugin)  # type: ignore[call-arg]


async def test_an_ai_tool_call_the_identity_may_not_run_never_reaches_the_worker(
    demo_plugin: Any,
) -> None:
    client = _Client()
    demo_plugin.contributions = [SimpleNamespace(plugin_id="custom.demo", point="t1.client", value=client)]
    (name,) = register_active_plugin_ai_tools(
        demo_plugin,
        action_authorizer=lambda pid, action: False,
        host_context_resolver=lambda: {"tenantId": "t-1", "projectId": "p-1", "userId": "u-9"},
    )
    assert name == "wharttest__plugin_custom_demo__create_case"
    denied = await _call(name, action="cases/create", title="x")
    assert denied["ok"] is False and denied["code"] == "permission_denied"
    assert client.calls == []


async def test_an_allowed_ai_tool_call_gets_the_server_scope_and_drops_the_models_own(
    demo_plugin: Any,
) -> None:
    client = _Client()
    demo_plugin.contributions = [SimpleNamespace(plugin_id="custom.demo", point="t1.client", value=client)]
    (name,) = register_active_plugin_ai_tools(
        demo_plugin,
        action_authorizer=lambda pid, action: (pid, action) == ("custom.demo", "cases/create"),
        host_context_resolver=lambda: {
            "tenantId": "t-1",
            "projectId": "p-1",
            "userId": "u-9",
            "userDisplayName": "Nine",
        },
    )
    forged = {"tenantId": "t-evil", "projectId": "p-evil", "userId": "u-admin"}
    result = await _call(name, action="cases/create", title="x", _host=forged)
    assert result["ok"] is True
    [(action, payload, tenant)] = client.calls
    assert action == "cases/create"
    # `_host` is the host's verdict about who is calling, never what the model wrote.
    assert payload["_host"] == {
        "tenantId": "t-1",
        "projectId": "p-1",
        "userId": "u-9",
        "userDisplayName": "Nine",
    }
    assert "title" in payload and tenant == "t-1"


async def test_an_authorizer_that_breaks_closes_the_gate(demo_plugin: Any) -> None:
    client = _Client()
    demo_plugin.contributions = [SimpleNamespace(plugin_id="custom.demo", point="t1.client", value=client)]

    def broken(pid: str, action: str) -> bool:
        raise RuntimeError("identity store down")

    (name,) = register_active_plugin_ai_tools(demo_plugin, action_authorizer=broken)
    assert (await _call(name, action="cases/create"))["code"] == "permission_denied"
    assert client.calls == []


def test_action_permission_resolves_like_the_http_gate() -> None:
    entry = SimpleNamespace(
        manifest=SimpleNamespace(
            entry=SimpleNamespace(action_permissions={"Cases/Create": " project.write ", "lookup": VIEW})
        )
    )
    contrib = SimpleNamespace(permission="plugin.use")
    resolve = PlatformRuntime._t1_action_permission
    # Declared per action (keys and values are normalized the way the HTTP gate does it).
    assert resolve(entry, contrib, "cases/create") == "project.write"
    # An undeclared action under a declared table needs plugin.manage, not the broad fallback.
    assert resolve(entry, contrib, "cases/delete") == "plugin.manage"
    # A wildcard row covers the rest.
    entry.manifest.entry.action_permissions["*"] = "project.view"
    assert resolve(entry, contrib, "cases/delete") == "project.view"
    # No table at all: the contribution's own permission (None = the manifest's any-of).
    assert resolve(SimpleNamespace(manifest=SimpleNamespace(entry=None)), contrib, "x") == "plugin.use"
    assert resolve(SimpleNamespace(manifest=None), SimpleNamespace(permission=None), "x") is None


# ---------- runner: a tool batch has no parse / apply ----------


class _ToolWorker(_FakeWorker):
    """The runner suite's fake worker, plus tool mode's "the batch's turn is over" report."""

    # Real tool records carry `saved`; a job left over from before the plugin declared tools
    # settles with JSON drafts that do not (WHTEST-1443), optionally alongside real records.
    draft_saved: bool = True
    extra_drafts: int = 0

    def __init__(self) -> None:
        super().__init__()
        self.settled: list[dict[str, Any]] = []

    async def invoke(
        self, action: str, payload: dict[str, Any], tenant: str = "t-1", timeout: float = 5.0
    ) -> dict[str, Any]:
        if action == "ai/job-batch" and payload.get("status") == "done":
            self.calls.append(action)
            index = int(payload["batchIndex"])
            self.settled.append({"index": index, "driverId": str(payload.get("driverId"))})
            self.job["batches"][index]["status"] = "done"
            # What the tools wrote is already filed under the batch by the worker itself.
            if self.draft_saved:
                self.items.extend({"title": f"case-{n}", "saved": True} for n in range(3))
            else:
                self.items.extend({"title": f"case-{n}"} for n in range(3))
            self.items.extend({"title": f"draft-{n}"} for n in range(self.extra_drafts))
            return {"ok": True, "job": self.view()}
        return await super().invoke(action, payload, tenant, timeout)


class _ToolRuntime(_FakeRuntime):
    """The runner suite's fake runtime, with the manifest parts tool mode reads."""

    def __init__(self, worker: _ToolWorker, spec: Any) -> None:
        super().__init__(worker, spec)
        manifest = self.host.entries[0].manifest
        manifest.ai_tools = [
            SimpleNamespace(name="list_test_cases", action="cases/list", mode="read"),
            SimpleNamespace(name="create_test_case", action="ai/create-case", mode="write"),
        ]
        manifest.entry.action_permissions.update({"cases/list": VIEW, "ai/create-case": WRITE})


@pytest.fixture()
def tool_env(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A runner over a tool-mode plugin; the model turn is faked and its inputs captured."""
    worker = _ToolWorker()
    spec = PluginAiJobsSpec(
        driver="server", tools=["list_test_cases", "create_test_case"], max_tool_iters=60
    )
    rt = _ToolRuntime(worker, spec)
    monkeypatch.setattr(plugin_ai_jobs, "_RETRY_DELAYS", (0.0, 0.0, 0.0))
    prepared: list[dict[str, Any]] = []
    turns: list[Any] = []

    async def prepare(_rt: Any, **kwargs: Any) -> Any:
        prepared.append(kwargs)
        return SimpleNamespace(prompt="p")

    async def run(_rt: Any, setup: Any, **_kwargs: Any) -> dict[str, Any]:
        turns.append(setup)
        return {"text": "已创建 3 条用例", "chatSessionId": None}

    monkeypatch.setattr(plugin_ai_jobs, "prepare_plugin_ai_turn", prepare)
    monkeypatch.setattr(plugin_ai_jobs, "run_plugin_ai_turn", run)
    return SimpleNamespace(
        runner=plugin_ai_jobs.PluginAiJobRunner(rt),
        worker=worker,
        rt=rt,
        spec=spec,
        prepared=prepared,
        turns=turns,
    )


async def test_runner_settles_a_tool_batch_without_parse_or_apply(tool_env: Any) -> None:
    env = tool_env
    env.runner.ensure(**_scope())
    await _wait_until(lambda: env.worker.job["applied"] is True)

    assert env.worker.prepared == [0]
    (turn,) = env.turns
    assert turn is not None
    # The turn ran in tool mode, for this batch of this job.
    (kwargs,) = env.prepared
    assert kwargs["ai_job"] is env.spec
    context = kwargs["job_context"]
    assert (context["jobId"], context["batchIndex"]) == ("job-1", 0)
    # The plugin is told the batch's turn is over (same action as a failure, status "done").
    assert env.worker.settled == [{"index": 0, "driverId": context["driverId"]}]
    # Nothing to parse, nothing to apply: the tools already wrote the data.
    assert env.worker.parsed == [] and env.worker.applied_batches == []
    assert "ai/parse-generate" not in env.worker.calls
    assert "cases/apply-ai" not in env.worker.calls
    # Settling counts what the tools wrote; the page reads it as "saved N".
    assert env.worker.job["applied"] is True and env.worker.job["appliedCount"] == 3


async def test_an_unreadable_item_count_still_settles_the_job(tool_env: Any) -> None:
    env = tool_env
    original_view = env.worker.view
    env.worker.view = lambda: {
        **original_view(),
        "progress": {**original_view()["progress"], "itemCount": "not-a-number"},
    }
    env.runner.ensure(**_scope())
    await _wait_until(lambda: env.worker.job["applied"] is True)
    # An abnormal count is treated as zero; the job must still settle instead of hanging.
    assert env.worker.job["appliedCount"] == 0
    assert env.worker._status() == "done"


async def test_a_pre_tool_mode_jobs_drafts_stay_unapplied_with_an_error(tool_env: Any) -> None:
    env = tool_env
    # The batch holds three JSON drafts from before the plugin declared tools: no `saved`.
    env.worker.draft_saved = False
    env.runner.ensure(**_scope())
    await _wait_until(lambda: bool(env.worker.job["applyError"]))
    # The runner refuses to call that "saved 3": the job stays unapplied with an explicit
    # error for the page instead of an empty case list behind a success note (WHTEST-1443).
    assert env.worker.job["applied"] is False
    assert env.worker.job["appliedCount"] == 0
    assert "旧格式" in env.worker.job["applyError"]
    assert env.worker.settled == [{"index": 0, "driverId": env.worker.job["driverId"]}]


async def test_legacy_drafts_alongside_tool_records_settle_to_the_real_count(
    tool_env: Any,
) -> None:
    env = tool_env
    # An upgrade-window job: pending batches re-run in tool mode (3 records), while its
    # already parsed JSON drafts (2) can no longer be saved.
    env.worker.extra_drafts = 2
    env.runner.ensure(**_scope())
    await _wait_until(lambda: bool(env.worker.job["applyError"]))
    assert env.worker.job["applied"] is False
    assert env.worker.job["appliedCount"] == 3
    assert "旧格式" in env.worker.job["applyError"]


async def test_runner_stops_a_tool_mode_job_whose_owner_lacks_a_tool_permission(
    tool_env: Any,
) -> None:
    env = tool_env
    env.rt.denied_permissions.add(WRITE)
    env.runner.ensure(**_scope())
    await _wait_until(lambda: "ai/job-interrupt" in env.worker.calls)
    # No model turn is ever started for someone who could not write the result.
    assert env.worker.prepared == [] and env.turns == []
    assert env.worker._status() == "interrupted"


async def test_a_blocked_tool_fails_its_batch_without_a_retry(
    tool_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tool_env

    async def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise ServiceError("plugin_ai_tools_blocked", "工具被设为「禁止」，后台 AI 任务无法调用它。", 403)

    monkeypatch.setattr(plugin_ai_jobs, "prepare_plugin_ai_turn", refuse)
    env.runner.ensure(**_scope())
    await _wait_until(lambda: env.worker.failed == [0])
    # A blocked tool fails the same way on every attempt: one prepare, no retry, no turn.
    assert env.worker.calls.count("ai/prepare-generate") == 1
    assert "禁止" in env.worker.job["batches"][0]["error"]
    assert env.turns == [] and env.worker.settled == [] and env.worker.parsed == []


# ---------- the wired gate on a real runtime ----------

REQ_PID = "com.wharttest.requirements"
LIST_TOOL = "wharttest__plugin_com_wharttest_requirements__list_requirements"
ADMIN = {"user_id": "u-admin", "tenant_id": "t-1", "role": "admin", "display_name": "Admin", "email": "", "org_id": ""}


def _pinned(scope: dict[str, Any], fn: Any, *args: Any) -> Any:
    """Run `fn` with a pinned host scope and no request identity: how a toolkit wrapper calls a tool
    outside a request."""
    with plugin_tool_host_context(scope):
        return fn(*args)


def _bound(ctx: dict[str, Any], fn: Any, *args: Any) -> Any:
    """Run `fn` under an identity, the way a chat turn or a job run does."""
    token = bind_request_context(RequestIdentityContext(**ctx))
    try:
        return fn(*args)
    finally:
        reset_request_context(token)


def test_on_a_real_runtime_the_gate_follows_who_is_calling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runtime wires `plugin_tool_action_allowed` into every registered plugin tool: a model
    call is allowed exactly what the caller's own `plugin.invoke` would be allowed."""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    repo = Path(__file__).resolve().parents[1]
    app = create_app(
        PlatformRuntime(
            plugins_dir=tmp_path / "plugins", bundled_plugins_dir=repo / "bundled-plugins"
        ),
        require_auth=True,
    )
    with TestClient(app) as client:
        assert (
            client.post(
                "/api/v1/auth/login", json={"email": "admin@admin.com", "password": "123456"}
            ).status_code
            == 200
        )
        assert client.post(f"/api/v1/plugins/{REQ_PID}/enable").status_code == 200
        project = client.post("/api/v1/projects", json={"name": "订单中台", "key": "tool-gate"})
        assert project.status_code == 200, project.text
        project_id = project.json()["id"]
        assert client.post(f"/api/v1/projects/{project_id}/select").status_code == 200
        # Project-scoped plugins opt in per project; the model tool follows the same policy
        # as the plugin's HTTP actions instead of bypassing it.
        opt_in = client.put(
            f"/api/v1/projects/{project_id}/policy/plugins/{REQ_PID}",
            json={"enabled": True},
        )
        assert opt_in.status_code == 200, opt_in.text
        # A role that may look at the project but not write in it.
        role = client.post(
            "/api/v1/roles",
            json={"name": "只读访客", "code": "tool_gate_viewer", "permissions": ["project.view"]},
        )
        assert role.status_code == 200, role.text
        viewer = {
            "user_id": "u-viewer",
            "tenant_id": "t-1",
            "role": "tool_gate_viewer",
            "display_name": "Viewer",
            "email": "",
            "org_id": "",
        }
        runtime = app.state.runtime
        gate = runtime.plugin_tool_action_allowed
        assert client.portal is not None
        portal = client.portal

        # Nobody bound: refused, however the identity service would answer by default.
        assert portal.call(gate, REQ_PID, "requirements/list") is False
        # Outside a request the caller is the user the host pinned for the call — the one the
        # worker is about to see in `_host` — resolved to that user's real role. Unknown user:
        # nobody.
        scope = {"tenantId": "t-1", "projectId": project_id, "userId": "u-admin"}
        assert portal.call(_pinned, scope, gate, REQ_PID, "requirements/list") is True
        nobody = {**scope, "userId": "u-nobody"}
        assert portal.call(_pinned, nobody, gate, REQ_PID, "requirements/list") is False
        # An action outside the plugin's table needs plugin.manage, not the broad fallback.
        assert portal.call(_bound, viewer, gate, REQ_PID, "requirements/not-an-action") is False
        assert portal.call(_bound, ADMIN, gate, REQ_PID, "requirements/not-an-action") is True
        # Viewer: read yes, write no. Admin: both.
        assert portal.call(_bound, viewer, gate, REQ_PID, "requirements/list") is True
        assert portal.call(_bound, viewer, gate, REQ_PID, "requirements/create") is False
        assert portal.call(_bound, ADMIN, gate, REQ_PID, "requirements/create") is True
        # A plugin that is not there is nobody's to call.
        assert portal.call(_bound, ADMIN, gate, "custom.missing", "requirements/list") is False

        # And through the registered tool itself (the read tool the runtime registered on reload).
        tool = get_platform_tool(LIST_TOOL)
        assert tool is not None
        tool_input = tool.input_model.model_validate({"page": 1, "pageSize": 1})
        assert portal.call(tool.handler, tool_input)["code"] == "permission_denied"

        async def _as(ctx: dict[str, Any]) -> Any:
            token = bind_request_context(RequestIdentityContext(**ctx))
            try:
                return await tool.handler(tool_input)
            finally:
                reset_request_context(token)

        # An allowed call goes through to the worker and back. (It runs here without the project
        # scope a toolkit wrapper pins, so it is the admin, whose selected project the host scope
        # resolver reads, who makes the live call.)
        listed = portal.call(_as, ADMIN)
        assert listed["ok"] is True and listed["items"] == []
        # Once the project revokes the plugin, the same model tool is refused by project policy.
        revoked = client.put(
            f"/api/v1/projects/{project_id}/policy/plugins/{REQ_PID}",
            json={"enabled": False},
        )
        assert revoked.status_code == 200, revoked.text
        denied = portal.call(_as, ADMIN)
        assert denied["ok"] is False and denied["code"] == "plugin_denied_by_project"
