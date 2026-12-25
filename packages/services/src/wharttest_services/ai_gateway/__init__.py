"""L1 Core AI Gateway Service (`wharttest_services.ai_gateway`).

Submodule layout:
- ``common``: provider presets, module routing specs, HTTP probe helper, and policy/model parsers.
- ``models``: ``AiGatewayModelsMixin`` — state bootstrap, model pool CRUD, policy resolution, and connection probes.
- ``routing_telemetry``: ``AiGatewayRoutingTelemetryMixin`` — AI/tool usage stats, 7-day trends, and module routing.
- ``quickchat_avatars``: ``AiGatewayQuickchatAvatarsMixin`` — Quick Chat avatars/modes.
- ``external_mcp``: ``AiGatewayExternalMcpMixin`` — remote HTTP/SSE MCP registry, OAuth 2.1 + PKCE, and tool invocation.
- ``platform_mcp_approvals``: ``AiGatewayPlatformMcpApprovalsMixin`` — Platform MCP JSON-RPC Server and tool approval rules.
- ``skills``: ``AiGatewaySkillsMixin`` — local Skill packages, multi-file archive/folder imports, and SkillHub integration.

``CoreAiGatewayService`` is defined directly in this ``__init__.py`` so
``CoreAiGatewayService.__module__ == "wharttest_services.ai_gateway"`` remains identical for 100%
forward and backward L1 pickle snapshot compatibility.
"""

from __future__ import annotations

import time as time

from ..skillhub import SkillHubClient
from .common import (
    MODULE_ROUTING_KEYS,
    MODULE_ROUTING_SPECS,
    MODULE_ROUTING_UNCONFIGURED,
    PROVIDER_REASONING_PRESETS,
    _http_request,
    default_module_routing,
    filter_module_routing_state,
    upgrade_legacy_model_records,
)
from .external_mcp import AiGatewayExternalMcpMixin, default_oauth_state
from .model_catalog import (
    DEFAULT_MODEL_CATALOG_URL,
    ModelCatalogService,
    format_exact_token_count,
    parse_models_dev_payload,
)
from .model_pool_facade import AiGatewayModelPoolMixin
from .models import AiGatewayModelsMixin
from .platform_mcp_approvals import (
    _PLATFORM_MCP_RATE_WINDOWS,
    AiGatewayPlatformMcpApprovalsMixin,
)
from .quickchat_avatars import (
    _AVATAR_UNSET,
    AVATAR_ICONS,
    AVATAR_RENDER_TYPES,
    AVATAR_SHAPES,
    BUILTIN_QUICKCHAT_AVATARS,
    MAX_AVATAR_CODE_BYTES,
    MAX_AVATAR_IMAGE_URL_BYTES,
    MIN_AVATAR_SIZE,
    AiGatewayQuickchatAvatarsMixin,
)
from .routing_telemetry import AiGatewayRoutingTelemetryMixin
from .skills import (
    MAX_SKILL_PACKAGE_FILES,
    MAX_SKILL_PACKAGE_UNCOMPRESSED_BYTES,
    SKILLHUB_NAMESPACE_FAIL_TTL_SECONDS,
    SKILLHUB_NAMESPACE_TTL_SECONDS,
    AiGatewaySkillsMixin,
    _extract_skill_zip,
)


class CoreAiGatewayService(
    AiGatewayModelsMixin,
    AiGatewayModelPoolMixin,
    AiGatewayRoutingTelemetryMixin,
    AiGatewayQuickchatAvatarsMixin,
    AiGatewayExternalMcpMixin,
    AiGatewayPlatformMcpApprovalsMixin,
    AiGatewaySkillsMixin,
):
    """L1 Core AI Gateway Service: LLM Models, Reasoning Levels, Module Routing,
    Quick Chat Config, External/Platform MCP Servers, Skills & Tool Approvals.
    """


__all__ = [
    "AVATAR_ICONS",
    "AVATAR_RENDER_TYPES",
    "AVATAR_SHAPES",
    "BUILTIN_QUICKCHAT_AVATARS",
    "CoreAiGatewayService",
    "DEFAULT_MODEL_CATALOG_URL",
    "MAX_AVATAR_CODE_BYTES",
    "MAX_AVATAR_IMAGE_URL_BYTES",
    "MAX_SKILL_PACKAGE_FILES",
    "MAX_SKILL_PACKAGE_UNCOMPRESSED_BYTES",
    "MIN_AVATAR_SIZE",
    "MODULE_ROUTING_KEYS",
    "MODULE_ROUTING_SPECS",
    "MODULE_ROUTING_UNCONFIGURED",
    "ModelCatalogService",
    "PROVIDER_REASONING_PRESETS",
    "SKILLHUB_NAMESPACE_FAIL_TTL_SECONDS",
    "SKILLHUB_NAMESPACE_TTL_SECONDS",
    "SkillHubClient",
    "_AVATAR_UNSET",
    "_PLATFORM_MCP_RATE_WINDOWS",
    "_extract_skill_zip",
    "_http_request",
    "default_module_routing",
    "default_oauth_state",
    "filter_module_routing_state",
    "format_exact_token_count",
    "parse_models_dev_payload",
    "upgrade_legacy_model_records",
]
