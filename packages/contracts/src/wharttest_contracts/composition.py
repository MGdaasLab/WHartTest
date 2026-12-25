from __future__ import annotations

from typing import Any

from pydantic import AliasChoices, BaseModel, ConfigDict, Field


class CompositionUser(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    id: str
    display_name: str = Field(
        validation_alias=AliasChoices("display_name", "displayName"),
        serialization_alias="displayName",
    )


class CompositionTenant(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    id: str
    name: str


class CompositionProject(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    id: str
    name: str


class MenuItem(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    id: str
    label: str
    path: str
    order: int = 100


class RouteItem(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    path: str
    page: str
    contract: str = "page.route@1"


class SlotItem(BaseModel):
    """Slot entry in Composition v1 (CONTRACTS-v1 C1).
    Must NOT carry 'permission' or 'when'.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    id: str
    label: str = ""
    order: int = 100
    contract: str
    path: str | None = None
    data: dict[str, Any] | None = None


class CompositionResponse(BaseModel):
    """Authoritative Composition v1 response (CONTRACTS-v1 C1).
    Must NOT expose permissions, features, entitlementHints, raw license claims, or role names.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    schema_version: int = Field(
        default=1,
        validation_alias=AliasChoices("schema_version", "schemaVersion"),
        serialization_alias="schemaVersion",
    )
    etag: str
    generated_at: str = Field(
        validation_alias=AliasChoices("generated_at", "generatedAt"),
        serialization_alias="generatedAt",
    )
    expires_at: str = Field(
        validation_alias=AliasChoices("expires_at", "expiresAt"),
        serialization_alias="expiresAt",
    )
    user: CompositionUser
    tenant: CompositionTenant
    project: CompositionProject
    menu: list[MenuItem] = Field(default_factory=list)
    routes: list[RouteItem] = Field(default_factory=list)
    slots: dict[str, list[SlotItem]] = Field(default_factory=dict)
    ui_capabilities: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("ui_capabilities", "uiCapabilities"),
        serialization_alias="uiCapabilities",
    )
