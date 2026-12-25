"""Shared Pydantic request body models used across FastAPI routers."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel


class ToggleBody(BaseModel):
    enabled: bool


class McpToolsToggleBody(BaseModel):
    enabled: bool
    toolNames: list[str] = []


class OAuthStartBody(BaseModel):
    forceManual: bool = False


class OAuthExchangeBody(BaseModel):
    code: str = ""
    redirectUri: str | None = None


class OAuthTokenBody(BaseModel):
    accessToken: str = ""
    refreshToken: str | None = None
    expiresIn: int | None = None


class ProfileBody(BaseModel):
    name: str


class RoleBody(BaseModel):
    role: str


class InvokeBody(BaseModel):
    payload: dict[str, Any] = {}


class SeatAssignBody(BaseModel):
    userId: str
    tenantId: str = "t-1"


class SeatReclaimBody(BaseModel):
    inactiveDays: int = 60


class LicenseImportBody(BaseModel):
    licBase64: str


class UpgradeBody(BaseModel):
    version: str = "2.0.0"
