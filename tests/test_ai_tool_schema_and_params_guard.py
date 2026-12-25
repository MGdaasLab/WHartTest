"""Guard tests preventing strict LLM gateways (Zhipu / OpenAI / Anthropic) 400s
caused by invalid tool schemas, overlong tool names, or out-of-spec reasoning params.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import httpx
import mcp.types
import pytest
from agentscope.message import UserMsg
from agentscope.model import (
    AnthropicChatModel,
    DashScopeChatModel,
    DeepSeekChatModel,
    OpenAIChatModel,
    OpenAIResponseModel,
)
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import Toolkit
from wharttest_ai import platform_tool_bus
from wharttest_ai.builtin_tools import build_builtin_platform_tools
from wharttest_ai.mcp_bridge import PolicyAwareMCPTool
from wharttest_ai.memory_middleware import build_memory_tools
from wharttest_ai.models import build_chat_model
from wharttest_ai.node_backend import build_node_execution_tools
from wharttest_ai.plugin_ai_tools import (
    build_plugin_ai_tool_definition,
    make_plugin_ai_tool_name,
)
from wharttest_ai.plugin_builder_tools import build_plugin_builder_tools
from wharttest_ai.project_environments_tools import build_project_environments_tool
from wharttest_ai.project_tool_scope import (
    ChatToolScopes,
    ProjectScopeEntry,
    build_accessible_projects_tool,
)
from wharttest_ai.requirement_tools import build_requirement_tools
from wharttest_ai.schema_sanitize import (
    sanitize_tool_name,
    sanitize_tool_schema,
    validate_tool_schema,
)
from wharttest_ai.skill_admin_tools import build_skill_admin_tools
from wharttest_ai.skill_bridge import WHartTestSkillLoader, build_skill_runtime_tools
from wharttest_ai.sop import build_sop_lookup_tool, build_sop_save_tool
from wharttest_ai.subagent_tools import build_subagent_tools
from wharttest_ai.test_case_tools import build_test_case_tools
from wharttest_ai.toolkit_bridge import _wrap_platform_tool
from wharttest_ai.ui_automation_tools import build_ui_automation_tools
from wharttest_ai.wakeup_tools import build_wakeup_tools
from wharttest_contracts import PluginAiToolSpec


@pytest.mark.asyncio
async def test_all_registered_and_built_tools_pass_strict_gateway_schema_validation() -> None:
    """Every tool across all 16 builders (including projectId injection and node tools)
    must produce a strict-gateway-valid wire schema via AgentScope Toolkit."""
    dummy = SimpleNamespace()
    scopes = ChatToolScopes(
        projects=(ProjectScopeEntry(id="p-1", name="P1", description="desc", policy={}),),
        current_project_id="p-1",
        current_project_name="P1",
        tenant_id="t-1",
        user_id="u-1",
        user_display_name="tester",
    )
    skill_loader = WHartTestSkillLoader(ai_gateway=None)

    all_defs = []
    for entry in platform_tool_bus().list_tools():
        all_defs.append(("tool_bus", platform_tool_bus().get(entry["name"])))
    for tool in build_builtin_platform_tools(ai_gateway=None):
        all_defs.append(("builtin", tool))
    for tool in build_memory_tools(memory_service=dummy, tenant_id="t-1", user_id="u-1"):
        all_defs.append(("memory", tool))
    for tool in build_plugin_builder_tools(studio=dummy, runtime=dummy, tenant_id="t-1", user_id="u-1"):
        all_defs.append(("plugin_builder", tool))
    all_defs.append(("project_env", build_project_environments_tool(scopes=scopes)))
    all_defs.append(("accessible_projects", build_accessible_projects_tool(scopes=scopes)))
    for tool in build_requirement_tools(deps=dummy):
        all_defs.append(("requirement", tool))
    for tool in build_skill_admin_tools(ai_gateway=None):
        all_defs.append(("skill_admin", tool))
    for tool in build_skill_runtime_tools(
        loader=skill_loader,
        node_backend=dummy,
        node_info={"nodeId": "n-1", "osName": "linux"},
    ):
        all_defs.append(("skill_runtime", tool))
    for tool in build_sop_lookup_tool(resolve=lambda _: None):
        all_defs.append(("sop_lookup", tool))
    for tool in build_sop_save_tool(save=lambda **_: {}):
        all_defs.append(("sop_save", tool))
    for tool in build_subagent_tools(native_session_id="s-1", chat_model=dummy):
        all_defs.append(("subagent", tool))
    for tool in build_test_case_tools(deps=dummy):
        all_defs.append(("test_case", tool))
    for tool in build_ui_automation_tools(deps=dummy):
        all_defs.append(("ui_automation", tool))
    for tool in build_wakeup_tools(wakeup_service=dummy, tenant_id="t-1", user_id="u-1"):
        all_defs.append(("wakeup", tool))

    class _DummyNodeGateway:
        def resolve_node(self, node_id: str | None = None, tenant_id: str = "t-1", user_id: str | None = None, **_: Any) -> Any:
            _ = (node_id, tenant_id, user_id)
            return SimpleNamespace(
                node_id="n-1",
                name="node1",
                status="online",
                os_name="linux",
                workdir="/tmp",
                shells=["bash"],
                capabilities=["exec", "fs"],
                arch="amd64",
                hostname="host1",
                version="1.0",
                read_only=False,
                allowed_paths=["/tmp"],
                to_public_dict=lambda: {"nodeId": "n-1", "osName": "linux"},
            )

    node_tools, _, _ = build_node_execution_tools(
        node_gateway=_DummyNodeGateway(),
        node_id="n-1",
        tenant_id="t-1",
        approval_config={},
        auto_select_allowed=True,
    )
    assert len(node_tools) >= 4

    wrapped = list(node_tools)
    seen = {t.name for t in wrapped}
    for _, td in all_defs:
        if td.name in seen:
            continue
        seen.add(td.name)
        tool_obj, _ = _wrap_platform_tool(td, approval_config={}, ai_gateway=None)
        wrapped.append(tool_obj)

    tk = Toolkit(tools=wrapped)
    wire_schemas = await tk.get_tool_schemas()
    assert len(wire_schemas) >= 45

    violations: list[str] = []
    for item in wire_schemas:
        violations.extend(validate_tool_schema(item))
    assert violations == [], violations

    # Confirm wharttest__sop_save had its $defs/$ref flattened across ALL model protocols.
    sop_save_schema = next(
        s for s in wire_schemas if s["function"]["name"] == "wharttest__sop_save"
    )
    assert "$defs" not in sop_save_schema["function"]["parameters"]

    # Also verify project-scoped plugin tools after inject_project_id_schema().
    scoped_wrapped = [
        _wrap_platform_tool(
            td,
            approval_config={},
            ai_gateway=None,
            scoped_plugin_ctx=(scopes, list(scopes.projects)),
        )[0]
        for src, td in all_defs
        if src in ("requirement", "ui_automation", "test_case")
    ]
    tk_scoped = Toolkit(tools=scoped_wrapped)
    scoped_violations: list[str] = []
    for item in await tk_scoped.get_tool_schemas():
        scoped_violations.extend(validate_tool_schema(item))
    assert scoped_violations == [], scoped_violations


def test_sanitize_tool_schema_and_name_defends_strict_gateways() -> None:
    """Dirty schemas (tuple/list descriptions, $ref/$defs, cyclic refs, missing items,
    unknown required keys) and >64-char names must be sanitized without breaking valid
    fields literally named ``description``."""
    dirty = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$defs": {
            "Step": {
                "type": "object",
                "properties": {
                    "description": {"type": "string", "description": ("步骤描述",)},
                    "tags": {"type": "array"},
                },
                "required": ["description", "ghost_field"],
            },
            "Loop": {
                "type": "object",
                "properties": {"next": {"$ref": "#/$defs/Loop"}},
            },
        },
        "type": "object",
        "properties": {
            "description": {"type": "string", "description": ["业务字段本身叫 description"]},
            "steps": {"type": "array", "items": {"$ref": "#/$defs/Step"}},
            "loop": {"$ref": "#/$defs/Loop"},
        },
        "required": ["description", "nonexistent"],
    }

    cleaned = sanitize_tool_schema(dirty)
    assert "$schema" not in cleaned
    assert "$defs" not in cleaned
    # The user property literally named "description" must stay intact as a schema dict.
    assert cleaned["properties"]["description"]["type"] == "string"
    assert cleaned["properties"]["description"]["description"] == "业务字段本身叫 description"
    assert cleaned["required"] == ["description"]
    step_props = cleaned["properties"]["steps"]["items"]["properties"]
    assert step_props["description"]["description"] == "步骤描述"
    assert step_props["tags"]["items"] == {}
    assert cleaned["properties"]["steps"]["items"]["required"] == ["description"]
    assert validate_tool_schema({"type": "function", "function": {"name": "demo", "description": "ok", "parameters": cleaned}}) == []

    # Short valid names stay untouched; >64 char names deterministically shrink to ≤64 chars at wire boundary.
    short = "wharttest__plugin_demo__run"
    assert sanitize_tool_name(short) == short
    long_registry_name = make_plugin_ai_tool_name(
        "com.enterprise.quality.automation.very_long_plugin_identifier",
        "generate_comprehensive_regression_report_v2",
    )
    assert len(long_registry_name) > 64  # Internal platform registry ID stays lossless & stable.
    assert len(sanitize_tool_name(long_registry_name)) <= 64
    assert sanitize_tool_name(long_registry_name) == sanitize_tool_name(long_registry_name)

    # Plugin AI tool definition sanitizes dirty manifest inputSchema; _wrap_platform_tool enforces ≤64 wire name.
    spec = PluginAiToolSpec(
        name="generate_comprehensive_regression_report_v2",
        action="run",
        description="desc",
        mode="read",
        inputSchema=dirty,
    )
    td = build_plugin_ai_tool_definition(
        plugin_id="com.enterprise.quality.automation.very_long_plugin_id",
        spec=spec,
        invoker=lambda _a, _p: None,  # type: ignore[arg-type,return-value]
    )
    wrapped_plugin_tool, wrapped_plugin_meta = _wrap_platform_tool(td, approval_config={}, ai_gateway=None)
    assert len(wrapped_plugin_tool.name) <= 64
    assert wrapped_plugin_meta.display_name == td.name
    assert isinstance(wrapped_plugin_tool.description, str) and wrapped_plugin_tool.description.strip()
    assert validate_tool_schema(
        {
            "type": "function",
            "function": {
                "name": wrapped_plugin_tool.name,
                "description": wrapped_plugin_tool.description,
                "parameters": wrapped_plugin_tool.input_schema,
            },
        }
    ) == []

    # External MCP tool with >64-char name, empty description, and dirty inputSchema.
    raw_mcp_name = "extremely_verbose_external_mcp_tool_name_that_exceeds_sixty_four_characters"
    raw_tool = mcp.types.Tool(
        name=raw_mcp_name,
        description="",
        inputSchema=dirty,
    )
    mcp_tool = PolicyAwareMCPTool(
        mcp_name="enterprise_taskboard_server",
        tool=raw_tool,
        session=SimpleNamespace(),
        base_decision=PermissionDecision(behavior=PermissionBehavior.ALLOW, message="allow"),
    )
    assert len(mcp_tool.name) <= 64
    assert mcp_tool._tool.name == raw_mcp_name  # Remote server still receives the original tool name.
    assert mcp_tool.description.strip() != ""
    assert validate_tool_schema({"type": "function", "function": {"name": mcp_tool.name, "description": mcp_tool.description, "parameters": mcp_tool.input_schema}}) == []


def test_sanitize_cleans_subtrees_under_properties_named_after_map_keywords() -> None:
    """Rd6Wvf: a property *named* ``definitions`` / ``$defs`` / ``patternProperties`` is a user
    field whose value is a plain schema — map-key detection must be structural (key is a map
    keyword AND we stand on a schema node), not key-name based, or the subtree's non-str
    ``description``, unknown ``required``, missing array ``items`` and ``$ref`` inlining all
    leak to strict gateways."""
    dirty = {
        "type": "object",
        "properties": {
            "definitions": {
                "type": "string",
                "description": ("值描述",),
                "$ref": "#/$defs/Target",
            },
            "$defs": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name", "ghost"],
            },
            "patternProperties": {"type": "array"},
        },
        "required": ["definitions"],
        # Genuine keywords keep working: root $defs is inlined and dropped.
        "$defs": {"Target": {"type": "string", "maxLength": 5}},
    }

    cleaned = sanitize_tool_schema(dirty)
    props = cleaned["properties"]
    # Property named "definitions": description coerced, $ref inlined (not dropped as a keyword).
    assert props["definitions"] == {"type": "string", "description": "值描述", "maxLength": 5}
    # Property named "$defs": unknown required keys pruned, schema shape intact.
    assert props["$defs"]["required"] == ["name"]
    assert props["$defs"]["properties"]["name"] == {"type": "string"}
    # Property named "patternProperties": array items fixed.
    assert props["patternProperties"] == {"type": "array", "items": {}}
    assert cleaned["required"] == ["definitions"]
    assert validate_tool_schema(
        {"type": "function", "function": {"name": "demo", "description": "ok", "parameters": cleaned}}
    ) == []

    # Genuine patternProperties keyword still walks its regex→schema map as schemas.
    genuine = {
        "type": "object",
        "patternProperties": {"^x$": {"type": "array", "description": ("正则值描述",)}} ,
    }
    cleaned_genuine = sanitize_tool_schema(genuine)
    assert cleaned_genuine["patternProperties"]["^x$"] == {
        "type": "array",
        "description": "正则值描述",
        "items": {},
    }

    # The validator uses the same structural rule: an unsanitized subtree under a property named
    # "definitions" is no longer skipped, so it reports the violation instead of waving it through.
    raw = {
        "type": "function",
        "function": {
            "name": "raw",
            "description": "ok",
            "parameters": {
                "type": "object",
                "properties": {"definitions": {"type": "object", "description": ("元组",)}} ,
            },
        },
    }
    assert any(".definitions.description must be str" in v for v in validate_tool_schema(raw))


def test_toolkit_meta_registers_wire_name_for_overlong_tool_ids() -> None:
    """GVLPiB: >64-char tool IDs are truncated + hashed at the LLM boundary, so ``tool_meta``
    must be keyed by the model-facing wire name too (extra-tool mount path), otherwise runtime
    attribution and approval pinning lookups miss."""
    from wharttest_ai import build_agent_toolkit
    from wharttest_ai.plugin_ai_tools import build_plugin_ai_tool_definition

    long_name = make_plugin_ai_tool_name(
        "com.enterprise.quality.automation.very_long_plugin_identifier",
        "generate_comprehensive_regression_report_v2",
    )
    assert len(long_name) > 64
    td = build_plugin_ai_tool_definition(
        plugin_id="com.enterprise.quality.automation.very_long_plugin_identifier",
        spec=PluginAiToolSpec(
            name="generate_comprehensive_regression_report_v2",
            action="run",
            description="desc",
            mode="read",
            inputSchema={"type": "object", "properties": {"q": {"type": "string"}}},
        ),
        invoker=lambda _a, _p: None,  # type: ignore[arg-type,return-value]
    )
    assert td.name == long_name

    built = build_agent_toolkit(extra_tools=[td])
    wire_name = sanitize_tool_name(long_name)
    assert wire_name != long_name and len(wire_name) <= 64
    wire_meta = built.tool_meta.get(wire_name)
    assert wire_meta is not None and wire_meta.display_name == long_name
    assert built.tool_meta.get(long_name) is wire_meta


def test_reasoning_level_guards_prevent_strict_gateway_400() -> None:
    """Verify reasoning level clamping, DeepSeek non-reasoning guard, Responses max mapping,
    and third-party OpenAI-compatible max -> high fallback."""
    # 1. Non-reasoning DeepSeek model (reasoningLevels=["off"]) must NOT emit thinking_enable=False.
    ds_non_reason = build_chat_model(
        {
            "provider": "DeepSeek",
            "modelId": "deepseek-chat",
            "baseUrl": "https://api.deepseek.com/v1",
            "apiKey": "sk-ds",
            "reasoningLevels": ["off"],
        },
        thinking_level="off",
    )
    assert isinstance(ds_non_reason, DeepSeekChatModel)
    assert ds_non_reason.parameters.thinking_enable is None
    assert ds_non_reason.parameters.reasoning_effort is None

    # 2. Zhipu / third-party OpenAI-compatible model declaring ["low", "high", "max"]:
    #    - runtime fallback "medium" (undeclared) clamps to declared default or closest declared ("low")
    #    - "max" maps safely to "high" (not OpenAI-only "xhigh")
    zhipu_cfg = {
        "provider": "Zhipu",
        "modelId": "glm-5.3-flash",
        "baseUrl": "https://open.bigmodel.cn/api/paas/v4",
        "apiKey": "sk-zhipu",
        "reasoningLevels": ["low", "high", "max"],
    }
    m_medium = build_chat_model(zhipu_cfg, thinking_level="medium")
    assert isinstance(m_medium, OpenAIChatModel)
    assert m_medium.parameters.reasoning_effort == "low"

    m_medium_with_default = build_chat_model(
        {**zhipu_cfg, "defaultReasoningLevel": "high"},
        thinking_level="medium",
    )
    assert m_medium_with_default.parameters.reasoning_effort == "high"

    m_max_zhipu = build_chat_model(zhipu_cfg, thinking_level="max")
    assert m_max_zhipu.parameters.reasoning_effort == "high"

    # 3. Official OpenAI endpoint (or model declaring xhigh / levelMapping) still gets "xhigh".
    m_max_openai = build_chat_model(
        {
            "provider": "OpenAI",
            "modelId": "gpt-5.2",
            "baseUrl": "https://api.openai.com/v1",
            "apiKey": "sk-openai",
            "reasoningLevels": ["off", "low", "medium", "high", "max"],
        },
        thinking_level="max",
    )
    assert m_max_openai.parameters.reasoning_effort == "xhigh"

    # 4. OpenAI Responses API maps "max" to valid Responses enum "xhigh" (never invalid "max").
    m_resp_max = build_chat_model(
        {
            "provider": "OpenAI",
            "vendor": "openai-responses",
            "modelId": "gpt-5",
            "baseUrl": "https://api.openai.com/v1",
            "apiKey": "sk-openai",
            "reasoningLevels": ["off", "low", "medium", "high", "max"],
        },
        thinking_level="max",
    )
    assert isinstance(m_resp_max, OpenAIResponseModel)
    assert m_resp_max.parameters.reasoning_effort == "xhigh"


@pytest.mark.asyncio
async def test_reject_summary_hooks_installed_on_all_protocols() -> None:
    """DeepSeek / DashScope / Anthropic / Responses attach wharttest_request_summary on 400
    without leaking message text or API keys."""

    async def _reject_400(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"message": "invalid parameter"}})

    cases = [
        (
            {
                "provider": "DeepSeek",
                "modelId": "deepseek-reasoner",
                "baseUrl": "https://api.deepseek.com/v1",
                "apiKey": "sk-secret-ds",
                "reasoningLevels": ["off", "high"],
            },
            DeepSeekChatModel,
        ),
        (
            {
                "provider": "DashScope",
                "modelId": "qwen3-max",
                "baseUrl": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                "apiKey": "sk-secret-qwen",
                "reasoningLevels": ["off", "high"],
            },
            DashScopeChatModel,
        ),
        (
            {
                "provider": "Anthropic",
                "vendor": "anthropic",
                "modelId": "claude-sonnet-4-6",
                "baseUrl": "https://api.anthropic.com",
                "apiKey": "sk-secret-ant",
                "reasoningLevels": ["off", "high"],
            },
            AnthropicChatModel,
        ),
        (
            {
                "provider": "OpenAI",
                "vendor": "openai-responses",
                "modelId": "gpt-5",
                "baseUrl": "https://api.openai.com/v1",
                "apiKey": "sk-secret-oai",
                "reasoningLevels": ["off", "high"],
            },
            OpenAIResponseModel,
        ),
    ]

    secret_msg = "TOP_SECRET_USER_PROMPT_SHOULD_NOT_APPEAR"
    oai_client = httpx.AsyncClient(transport=httpx.MockTransport(_reject_400))
    try:
        import httpx2  # type: ignore[import-not-found]

        async def _reject_400_httpx2(_request: Any) -> Any:
            return httpx2.Response(400, json={"error": {"message": "invalid parameter"}})

        anth_client: Any = httpx2.AsyncClient(transport=httpx2.MockTransport(_reject_400_httpx2))
    except ImportError:
        anth_client = oai_client
    try:
        for cfg, expected_cls in cases:
            use_client = anth_client if expected_cls is AnthropicChatModel else oai_client
            model = build_chat_model(cfg, stream=False, thinking_level="high", http_client=use_client)
            assert isinstance(model, expected_cls)
            with pytest.raises(Exception) as exc_info:
                await model(messages=[UserMsg(name="user", content=secret_msg)])
            summary = getattr(exc_info.value, "wharttest_request_summary", None)
            assert isinstance(summary, dict) and summary, (cfg["provider"], exc_info.value)
            assert summary.get("messageCount", 0) >= 1
            assert secret_msg not in str(summary)
            assert cfg["apiKey"] not in str(summary)
    finally:
        await oai_client.aclose()
        if anth_client is not oai_client:
            await anth_client.aclose()
