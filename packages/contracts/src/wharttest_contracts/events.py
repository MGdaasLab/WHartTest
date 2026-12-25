from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from pydantic import AliasChoices, BaseModel, ConfigDict, Field

STANDARD_EVENTS: dict[str, set[str]] = {
    "requirement.created": {"requirementId", "projectId", "title", "status"},
    "case.updated": {"caseId", "requirementId", "version"},
    "execution.queued": {"executionId", "executor", "planId"},
    "execution.finished": {"executionId", "status", "resultSummary", "artifactRefs"},
    "defect.created": {"defectId", "executionId", "severity"},
    "plugin.installed": {"pluginId", "version", "reason"},
    "plugin.failed": {"pluginId", "version", "reason"},
    "license.updated": {"tenantId", "entitlementVersion", "plugins"},
}


class EventEnvelope(BaseModel):
    """Domain event envelope v1 (CONTRACTS-v1 C7)."""

    model_config = ConfigDict(populate_by_name=True)

    event_id: str = Field(
        default_factory=lambda: f"evt-{uuid4().hex[:12]}",
        validation_alias=AliasChoices("event_id", "eventId"),
        serialization_alias="eventId",
    )
    type: str
    version: int = 1
    occurred_at: str = Field(
        default_factory=lambda: datetime.now(UTC).isoformat(),
        validation_alias=AliasChoices("occurred_at", "occurredAt"),
        serialization_alias="occurredAt",
    )
    tenant_id: str = Field(
        default="t-default",
        validation_alias=AliasChoices("tenant_id", "tenantId"),
        serialization_alias="tenantId",
    )
    project_id: str | None = Field(
        default=None,
        validation_alias=AliasChoices("project_id", "projectId"),
        serialization_alias="projectId",
    )
    aggregate_id: str = Field(
        default="",
        validation_alias=AliasChoices("aggregate_id", "aggregateId"),
        serialization_alias="aggregateId",
    )
    sequence: int = 1
    payload: dict[str, Any] = Field(default_factory=dict)
    trace_id: str = Field(
        default_factory=lambda: f"tr-{uuid4().hex[:10]}",
        validation_alias=AliasChoices("trace_id", "traceId"),
        serialization_alias="traceId",
    )

    @property
    def qualified_type(self) -> str:
        base = self.type.split("@")[0]
        return f"{base}@{self.version}"

    def validate_payload_schema(self) -> None:
        base_type = self.type.split("@")[0]
        required_keys = STANDARD_EVENTS.get(base_type)
        if required_keys is not None:
            missing = required_keys - set(self.payload.keys())
            if missing:
                raise ValueError(f"Event {self.qualified_type} missing required payload fields: {sorted(missing)}")
