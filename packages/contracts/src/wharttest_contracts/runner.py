from __future__ import annotations

from typing import Any

from pydantic import AliasChoices, BaseModel, ConfigDict, Field


class RunnerRegisterRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    registration_token: str = Field(
        validation_alias=AliasChoices("registration_token", "registrationToken"),
        serialization_alias="registrationToken",
    )
    name: str = "local-runner"
    os: str = "windows"
    capabilities: list[str] = Field(default_factory=lambda: ["web.playwright", "api.pytest"])
    tenant_id: str = Field(
        default="t-1",
        validation_alias=AliasChoices("tenant_id", "tenantId"),
        serialization_alias="tenantId",
    )
    protocol_version: str = Field(
        default="wharttest.runner/1",
        validation_alias=AliasChoices("protocol_version", "protocolVersion"),
        serialization_alias="protocolVersion",
    )


class RunnerRegisterResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    runner_id: str = Field(validation_alias=AliasChoices("runner_id", "runnerId"), serialization_alias="runnerId")
    credential_token: str = Field(
        validation_alias=AliasChoices("credential_token", "credentialToken"),
        serialization_alias="credentialToken",
    )
    expires_at: str = Field(validation_alias=AliasChoices("expires_at", "expiresAt"), serialization_alias="expiresAt")
    heartbeat_seconds: int = Field(
        default=5,
        validation_alias=AliasChoices("heartbeat_seconds", "heartbeatSeconds"),
        serialization_alias="heartbeatSeconds",
    )
    lease_ttl_seconds: int = Field(
        default=15,
        validation_alias=AliasChoices("lease_ttl_seconds", "leaseTtlSeconds"),
        serialization_alias="leaseTtlSeconds",
    )
    protocol_version: str = Field(
        default="wharttest.runner/1",
        validation_alias=AliasChoices("protocol_version", "protocolVersion"),
        serialization_alias="protocolVersion",
    )


class RunnerHeartbeatRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    runner_id: str = Field(validation_alias=AliasChoices("runner_id", "runnerId"), serialization_alias="runnerId")
    active_leases: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("active_leases", "activeLeases"),
        serialization_alias="activeLeases",
    )
    cancelled_acks: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("cancelled_acks", "cancelledAcks"),
        serialization_alias="cancelledAcks",
    )


class RunnerHeartbeatResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    ok: bool = True
    cancel_requested: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("cancel_requested", "cancelRequested"),
        serialization_alias="cancelRequested",
    )
    server_time: str = Field(validation_alias=AliasChoices("server_time", "serverTime"), serialization_alias="serverTime")


class LeaseAcquireRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    runner_id: str = Field(validation_alias=AliasChoices("runner_id", "runnerId"), serialization_alias="runnerId")
    capabilities: list[str] = Field(default_factory=list)
    tenant_id: str = Field(
        default="t-1",
        validation_alias=AliasChoices("tenant_id", "tenantId"),
        serialization_alias="tenantId",
    )
    project_id: str | None = Field(
        default=None,
        validation_alias=AliasChoices("project_id", "projectId"),
        serialization_alias="projectId",
    )


class LeasePayload(BaseModel):
    """Lease grant with monotonic leaseEpoch (CONTRACTS-v1 C8)."""

    model_config = ConfigDict(populate_by_name=True)

    lease_id: str = Field(validation_alias=AliasChoices("lease_id", "leaseId"), serialization_alias="leaseId")
    execution_id: str = Field(
        validation_alias=AliasChoices("execution_id", "executionId"),
        serialization_alias="executionId",
    )
    runner_id: str = Field(validation_alias=AliasChoices("runner_id", "runnerId"), serialization_alias="runnerId")
    executor: str
    lease_epoch: int = Field(
        default=1,
        validation_alias=AliasChoices("lease_epoch", "leaseEpoch", "epoch"),
        serialization_alias="leaseEpoch",
    )
    expires_at: str = Field(validation_alias=AliasChoices("expires_at", "expiresAt"), serialization_alias="expiresAt")
    heartbeat_seconds: int = Field(
        default=5,
        validation_alias=AliasChoices("heartbeat_seconds", "heartbeatSeconds"),
        serialization_alias="heartbeatSeconds",
    )
    payload: dict[str, Any] = Field(default_factory=dict)


class LeaseRenewRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    lease_id: str = Field(validation_alias=AliasChoices("lease_id", "leaseId"), serialization_alias="leaseId")
    runner_id: str = Field(validation_alias=AliasChoices("runner_id", "runnerId"), serialization_alias="runnerId")
    lease_epoch: int = Field(
        validation_alias=AliasChoices("lease_epoch", "leaseEpoch", "epoch"),
        serialization_alias="leaseEpoch",
    )


class LeaseReleaseRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    lease_id: str = Field(validation_alias=AliasChoices("lease_id", "leaseId"), serialization_alias="leaseId")
    runner_id: str = Field(validation_alias=AliasChoices("runner_id", "runnerId"), serialization_alias="runnerId")
    lease_epoch: int = Field(
        validation_alias=AliasChoices("lease_epoch", "leaseEpoch", "epoch"),
        serialization_alias="leaseEpoch",
    )
    status: str = "finished"
    result_summary: dict[str, Any] = Field(
        default_factory=dict,
        validation_alias=AliasChoices("result_summary", "resultSummary"),
        serialization_alias="resultSummary",
    )
    artifact_refs: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("artifact_refs", "artifactRefs"),
        serialization_alias="artifactRefs",
    )


class ArtifactRegisterRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    tenant_id: str = Field(
        default="t-1",
        validation_alias=AliasChoices("tenant_id", "tenantId"),
        serialization_alias="tenantId",
    )
    execution_id: str = Field(
        validation_alias=AliasChoices("execution_id", "executionId"),
        serialization_alias="executionId",
    )
    filename: str
    size: int
    mime: str = "application/octet-stream"
    hash: str
    content_b64: str | None = None
