from __future__ import annotations

from typing import Any, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field


class PluginInstallRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    plugin_id: str = Field(validation_alias=AliasChoices("plugin_id", "pluginId"), serialization_alias="pluginId")
    version: str = "1.0.0"
    package_url: str = Field(
        default="",
        validation_alias=AliasChoices("package_url", "packageUrl"),
        serialization_alias="packageUrl",
    )
    distribution: Literal["binary", "source"] = "binary"
    tier: Literal["T0", "T1", "T2"] = "T1"
    signed: bool = True
    has_python_source_in_wheel: bool = False


class PluginConfigPatchRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    project_id: str = Field(
        default="p-1",
        validation_alias=AliasChoices("project_id", "projectId"),
        serialization_alias="projectId",
    )
    config: dict[str, Any] = Field(default_factory=dict)
    disabled: bool | None = None


class PluginUninstallRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    retention: Literal["keep", "export", "purge"] = "keep"


class JobStatusResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    job_id: str = Field(validation_alias=AliasChoices("job_id", "jobId"), serialization_alias="jobId")
    plugin_id: str = Field(validation_alias=AliasChoices("plugin_id", "pluginId"), serialization_alias="pluginId")
    operation: Literal["install", "upgrade", "uninstall"]
    state: Literal["queued", "running", "succeeded", "failed"] = "succeeded"
    rollback_snapshot: str | None = Field(
        default=None,
        validation_alias=AliasChoices("rollback_snapshot", "rollbackSnapshot"),
        serialization_alias="rollbackSnapshot",
    )
    message: str = ""


class PluginDiagnosticsResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    plugin_id: str = Field(validation_alias=AliasChoices("plugin_id", "pluginId"), serialization_alias="pluginId")
    state: str
    tier: str
    distribution: str
    compatible: bool = True
    missing_services: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("missing_services", "missingServices"),
        serialization_alias="missingServices",
    )
    missing_exports: list[dict[str, Any]] = Field(
        default_factory=list,
        validation_alias=AliasChoices("missing_exports", "missingExports"),
        serialization_alias="missingExports",
    )
    service_providers: dict[str, str] = Field(
        default_factory=dict,
        validation_alias=AliasChoices("service_providers", "serviceProviders"),
        serialization_alias="serviceProviders",
    )
    reason: str = ""
    logs: list[str] = Field(default_factory=list)
