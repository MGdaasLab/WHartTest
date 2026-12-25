"""L1 Core LLM Chat, Context & Memory Drawer, System Prompts & Quick Chat Service (`wharttest_services.chat`).

Submodule layout:
- ``common``: constants, image/title/prompt sanitizers, and token/policy helpers.
- ``sessions``: ``ChatSessionsMixin`` — session bootstrap, visibility, stats/token normalization, CRUD, and title summary.
- ``turns``: ``ChatTurnsMixin`` — server-side model policy resolution, tool cards, SOP reference/map wiring, streaming/non-streaming turns, and stop persistence.
- ``approvals``: ``ChatApprovalsMixin`` — in-chat tool approval reconciliation, fail-closed policy re-check, streaming resume, and reissue.
- ``context_memory_prompts``: ``ChatContextMemoryPromptsMixin`` — context window, project memories, system prompts, and Quick Chat Q&A.
- ``one_shot``: ``ChatOneShotMixin`` — one-shot model calls (no session, no tools) for non-conversation callers.

``CoreChatService`` is defined directly in this ``__init__.py`` so ``CoreChatService.__module__``
remains ``"wharttest_services.chat"`` for 100% forward and backward L1 pickle snapshot compatibility.
"""

from __future__ import annotations

from .approvals import ChatApprovalsMixin
from .auto_approval import ChatAutoApprovalMixin
from .common import (
    CLIENT_MODEL_OVERRIDE_FIELDS,
    CONTEXT_CAPACITY_K,
    DEFAULT_APPROVAL_TTL_SECONDS,
    DEFAULT_CHAT_SYSTEM_PROMPT,
    DEFAULT_MAIN_SESSION_SYSTEM_PROMPT,
    DEFAULT_PLATFORM_SYSTEM_PROMPT,
    DEFAULT_TURN_TIMEOUT_SECONDS,
    MAX_AGENT_ITERS,
    MAX_CHAT_IMAGE_BYTES,
    MAX_CHAT_IMAGES_PER_MESSAGE,
    MAX_CHAT_IMAGES_TOTAL_BYTES,
    PENDING_APPROVAL_CONTENT,
    PROMPT_TYPES,
    TITLE_SUMMARY_SYSTEM_PROMPT,
    default_agent_iters,
    format_token_count,
    parse_token_count,
    resolve_session_origin,
    turn_timeout_seconds,
)
from .context_memory_prompts import ChatContextMemoryPromptsMixin
from .one_shot import ChatOneShotMixin
from .sessions import ChatSessionsMixin
from .turns import ChatTurnsMixin


class CoreChatService(
    ChatSessionsMixin,
    ChatTurnsMixin,
    ChatApprovalsMixin,
    ChatAutoApprovalMixin,
    ChatContextMemoryPromptsMixin,
    ChatOneShotMixin,
):
    """Authoritative service for LLM Chat, Context & Memory Drawer, System Prompts & Quick Chat."""


__all__ = [
    "CLIENT_MODEL_OVERRIDE_FIELDS",
    "CONTEXT_CAPACITY_K",
    "CoreChatService",
    "DEFAULT_APPROVAL_TTL_SECONDS",
    "DEFAULT_CHAT_SYSTEM_PROMPT",
    "DEFAULT_MAIN_SESSION_SYSTEM_PROMPT",
    "DEFAULT_PLATFORM_SYSTEM_PROMPT",
    "DEFAULT_TURN_TIMEOUT_SECONDS",
    "MAX_AGENT_ITERS",
    "MAX_CHAT_IMAGE_BYTES",
    "MAX_CHAT_IMAGES_PER_MESSAGE",
    "MAX_CHAT_IMAGES_TOTAL_BYTES",
    "PENDING_APPROVAL_CONTENT",
    "PROMPT_TYPES",
    "TITLE_SUMMARY_SYSTEM_PROMPT",
    "default_agent_iters",
    "format_token_count",
    "parse_token_count",
    "resolve_session_origin",
    "turn_timeout_seconds",
]
