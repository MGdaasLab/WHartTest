from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import AliasChoices, BaseModel, ConfigDict, Field

RuntimeEventType = Literal[
    "turn.started",
    "text.delta",
    "thinking.delta",
    "tool.call",
    "tool.progress",
    "tool.result",
    "approval.requested",
    "usage",
    # The turn is waiting for a free slot at its model's concurrency gate; data.ahead is how many
    # turns are still in front of it (emitted each time that changes, before any turn output).
    "model.queued",
    "turn.finished",
    "error",
]


class CreateSessionInput(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    tenant_id: str = Field(validation_alias=AliasChoices("tenant_id", "tenantId"), serialization_alias="tenantId")
    project_id: str = Field(validation_alias=AliasChoices("project_id", "projectId"), serialization_alias="projectId")
    preset_id: str = Field(
        default="security-web-scan",
        validation_alias=AliasChoices("preset_id", "presetId"),
        serialization_alias="presetId",
    )
    model_profile: str = Field(
        default="default",
        validation_alias=AliasChoices("model_profile", "modelProfile"),
        serialization_alias="modelProfile",
    )
    mcp_tools: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("mcp_tools", "mcpTools"),
        serialization_alias="mcpTools",
    )
    metadata: dict[str, Any] = Field(default_factory=dict)


class TurnInput(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    prompt: str
    tool_calls: list[dict[str, Any]] = Field(
        default_factory=list,
        validation_alias=AliasChoices("tool_calls", "toolCalls"),
        serialization_alias="toolCalls",
    )
    context: dict[str, Any] = Field(default_factory=dict)


class RuntimeEvent(BaseModel):
    """AgentScope runtime event (CONTRACTS-v1 C9)."""

    model_config = ConfigDict(populate_by_name=True)

    type: RuntimeEventType
    session_id: str = Field(validation_alias=AliasChoices("session_id", "sessionId"), serialization_alias="sessionId")
    at: str
    data: dict[str, Any] = Field(default_factory=dict)


@runtime_checkable
class Session(Protocol):
    """AgentScope session protocol (CONTRACTS-v1 C9)."""

    native_session_id: str

    def run_turn(self, input: TurnInput) -> AsyncIterator[RuntimeEvent]: ...
    async def approve(self, request_id: str, decision: Literal["allow", "deny"]) -> None: ...
    async def cancel(self) -> None: ...
    async def close(self) -> None: ...


@runtime_checkable
class AgentScopeRunner(Protocol):
    """Sole Agent execution layer protocol (CONTRACTS-v1 C9)."""

    async def create_session(self, input: CreateSessionInput) -> Session: ...
    async def resume_session(self, native_session_id: str) -> Session: ...


class OneShotInput(BaseModel):
    """One-shot model call input (in-process contract, never serialized on the wire).

    Output budget and timeout are the model configuration's, not the caller's: the model pool is
    the single place they are configured, so a caller cannot quietly cap a call below it.
    """

    system_prompt: str
    prompt: str


class OneShotOutput(BaseModel):
    """One-shot model call output: the text and its usage.

    ``model_id`` is the id content-addressed caches key on; ``model_name`` is for display.
    """

    text: str
    model_id: str
    model_name: str
    input_tokens: int = 0
    output_tokens: int = 0


@runtime_checkable
class OneShotGenerator(Protocol):
    """Sole outlet for one-shot model calls (CONTRACTS-v1 C9): no session state, no tools.

    ``model_key()`` is the model id for cache keys. Ask it first, before deciding what a cache
    is missing: it raises ``ServiceError`` when no usable model is configured for the project
    or the runtime is not ready, so the caller never does work it cannot address.
    """

    def model_key(self) -> str: ...

    async def __call__(self, input: OneShotInput) -> OneShotOutput: ...
