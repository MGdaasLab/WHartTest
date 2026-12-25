"""Typed view of the host context the supervisor injects into every T1 invoke.

The host strips any client-forged ``_host`` and injects an authoritative one per call. Its keys
are camelCase wire fields; plugins consume them through the snake_case attributes below. All
fields are optional on the wire, and malformed optional values are dropped fail-closed (an
unparseable allowlist becomes empty = deny-all; an incomplete AI job context reads as ``None``).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .outbound import OutboundAllowlist, parse_allowlist

DEFAULT_TENANT = "t-1"
DEFAULT_AI_CONCURRENCY = 8
AI_CONCURRENCY_MAX = 1024


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _int_value(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned.lstrip("+-").isdigit():
            try:
                return int(cleaned)
            except ValueError:
                return None
    return None


def _positive_int(value: Any) -> int | None:
    number = _int_value(value)
    return number if number is not None and number > 0 else None


@dataclass(frozen=True)
class AiLimits:
    """Model-derived prompt / output budgets the host publishes as ``_host.aiLimits``.

    Values are advisory budgets derived from the active model configuration; absent or
    non-positive entries are ``None`` so a plugin can use its own design fallback.
    """

    context_window_tokens: int | None = None
    max_prompt_chars: int | None = None
    max_system_chars: int | None = None
    max_output_tokens: int | None = None
    concurrency: int | None = None

    @classmethod
    def from_raw(cls, raw: Any) -> AiLimits | None:
        if not isinstance(raw, Mapping):
            return None
        concurrency = _int_value(raw.get("concurrency"))
        if concurrency is not None:
            concurrency = max(1, min(AI_CONCURRENCY_MAX, concurrency))
        return cls(
            context_window_tokens=_positive_int(raw.get("contextWindowTokens")),
            max_prompt_chars=_positive_int(raw.get("maxPromptChars")),
            max_system_chars=_positive_int(raw.get("maxSystemChars")),
            max_output_tokens=_positive_int(raw.get("maxOutputTokens")),
            concurrency=concurrency,
        )

    def concurrency_or(self, default: int = DEFAULT_AI_CONCURRENCY) -> int:
        """Effective concurrency hint, clamped to the platform's 1..1024 range."""
        value = self.concurrency if self.concurrency is not None else _int_value(default)
        if value is None:
            value = DEFAULT_AI_CONCURRENCY
        return max(1, min(AI_CONCURRENCY_MAX, value))


@dataclass(frozen=True)
class AiJobContext:
    """Server-pinned coordinates of a tool call made inside a server-driven ``aiJobs`` turn.

    Only the host's job runner injects ``_host.aiJob``. A malformed or incomplete object is
    ignored (``None``) rather than partially trusted.
    """

    job_id: str
    batch_index: int
    driver_id: str = ""

    @classmethod
    def from_raw(cls, raw: Any) -> AiJobContext | None:
        if not isinstance(raw, Mapping):
            return None
        job_id = _text(raw.get("jobId"))
        batch_index = raw.get("batchIndex")
        if (
            not job_id
            or isinstance(batch_index, bool)
            or not isinstance(batch_index, int)
            or batch_index < 0
        ):
            return None
        return cls(
            job_id=job_id,
            batch_index=batch_index,
            driver_id=_text(raw.get("driverId")),
        )


@dataclass(frozen=True)
class HostContext:
    """Authoritative per-invoke context injected by the host as ``payload["_host"]``."""

    tenant_id: str = DEFAULT_TENANT
    project_id: str = ""
    user_id: str = ""
    user_display_name: str = ""
    # True only when the supervisor injected a non-empty authoritative ``_host`` object.
    has_host: bool = False
    ai_limits: AiLimits | None = None
    ai_job: AiJobContext | None = None
    # True when ``_host.aiJob`` was present but unparseable / incomplete: ``ai_job`` is then
    # ``None`` too, so callers that must fail closed can tell "outside a job" from "bad job".
    ai_job_invalid: bool = False
    outbound_targets: tuple[str, ...] = ()
    environment: Mapping[str, Any] | None = None
    execution_nodes: tuple[Mapping[str, Any], ...] = ()
    execution_node: Mapping[str, Any] | None = None
    caller_plugin_id: str | None = None
    interop_export: str | None = None
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_payload(
        cls,
        payload: Mapping[str, Any] | None,
        *,
        default_tenant: str = DEFAULT_TENANT,
    ) -> HostContext:
        """Parse ``_host`` out of an invoke payload.

        The host always injects ``_host`` for HTTP actions and AI jobs; when it is absent
        (direct tool calls in tests, legacy payloads) the identity falls back to
        *default_tenant* and an optional top-level ``projectId``.
        """
        body: Mapping[str, Any] = payload if isinstance(payload, Mapping) else {}
        raw_host = body.get("_host")
        host: Mapping[str, Any] = raw_host if isinstance(raw_host, Mapping) else {}
        has_host = bool(host)

        tenant = _text(host.get("tenantId")) or _text(default_tenant) or DEFAULT_TENANT
        project = _text(host.get("projectId"))
        if not host:
            project = project or _text(body.get("projectId"))

        raw_targets = host.get("outboundTargets")
        targets: tuple[str, ...] = ()
        if isinstance(raw_targets, (list, tuple)):
            targets = tuple(
                dict.fromkeys(target for item in raw_targets if (target := _text(item)))
            )

        raw_environment = host.get("environment")
        environment = dict(raw_environment) if isinstance(raw_environment, Mapping) else None

        raw_nodes = host.get("executionNodes")
        nodes: tuple[Mapping[str, Any], ...] = ()
        if isinstance(raw_nodes, (list, tuple)):
            nodes = tuple(dict(item) for item in raw_nodes if isinstance(item, Mapping))
        raw_node = host.get("executionNode")
        node = dict(raw_node) if isinstance(raw_node, Mapping) else None
        raw_ai_job = host.get("aiJob")
        ai_job = AiJobContext.from_raw(raw_ai_job)

        return cls(
            tenant_id=tenant,
            project_id=project,
            user_id=_text(host.get("userId")),
            user_display_name=_text(host.get("userDisplayName")),
            has_host=has_host,
            ai_limits=AiLimits.from_raw(host.get("aiLimits")),
            ai_job=ai_job,
            ai_job_invalid=raw_ai_job is not None and ai_job is None,
            outbound_targets=targets,
            environment=environment,
            execution_nodes=nodes,
            execution_node=node,
            caller_plugin_id=_text(host.get("callerPluginId")) or None,
            interop_export=_text(host.get("interopExport")) or None,
            raw=dict(host),
        )

    @property
    def outbound_allowlist(self) -> OutboundAllowlist:
        """Compiled ``outbound:http`` allowlist; empty means deny every target."""
        return parse_allowlist(self.outbound_targets)

    @property
    def actor_name(self) -> str:
        """Display name with a fall back to the user id (empty when neither is present)."""
        return self.user_display_name or self.user_id
