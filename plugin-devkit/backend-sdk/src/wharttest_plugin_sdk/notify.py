"""Plugin notification events pulled by the host via ``notifications/drain``.

T1 workers do not push frames on stdout: the host polls the optional ``notifications/drain``
method on its own schedule and delivers queued business events (``docs/NOTIFICATIONS.md`` §11).
Workers only put events into a bounded in-memory queue; the main loop drains it when asked.
This module mirrors the wire contract validation so invalid events fail fast in development
instead of being rejected / discarded by the host's ingest gate.
"""

from __future__ import annotations

import json
import re
import threading
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .host import HostContext

MAX_NOTIFICATION_EVENTS_PER_BATCH = 100
DEFAULT_QUEUE_CAPACITY = 200
DEFAULT_DRAIN_BUDGET_BYTES = 256 * 1024
MAX_FACTS = 12
MAX_FACT_CHARS = 120
MAX_TARGET_NAME_CHARS = 500

_EVENT_KEY_RE = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z0-9_]+)+\Z")
_INSTANCE_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:\-]{0,119}\Z")
_LINK_QUERY_RE = re.compile(r"^[?#][A-Za-z0-9._~%!$&'()*+,;=:@/\-]*\Z")
_FACT_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}\Z")


def _wire_text(value: Any) -> str:
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def _clean_facts(facts: Any) -> dict[str, str]:
    if facts is None:
        return {}
    if not isinstance(facts, Mapping):
        raise ValueError("notification facts must be a mapping")
    out: dict[str, str] = {}
    for key, value in facts.items():
        fact_key = str(key)
        if not _FACT_KEY_RE.match(fact_key):
            continue
        if isinstance(value, bool):
            out[fact_key] = "true" if value else "false"
        elif isinstance(value, (str, int, float)):
            out[fact_key] = str(value)[:MAX_FACT_CHARS]
    if len(out) > MAX_FACTS:
        raise ValueError(f"notification accepts at most {MAX_FACTS} facts")
    return out


@dataclass(frozen=True)
class NotificationEvent:
    """One event declared in the manifest's ``notifications.events`` catalogue."""

    event: str
    instance_key: str
    project_id: str = ""
    actor_id: str = ""
    target_id: str = ""
    target_name: str = ""
    link_query: str = ""
    facts: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        event = _wire_text(self.event).strip()
        if len(event) > 64 or not _EVENT_KEY_RE.match(event):
            raise ValueError(f"Invalid notification event key {self.event!r}")
        instance_key = _wire_text(self.instance_key)
        if not _INSTANCE_KEY_RE.match(instance_key):
            raise ValueError(f"Invalid notification instanceKey {self.instance_key!r}")
        project_id = _wire_text(self.project_id)
        actor_id = _wire_text(self.actor_id)
        if len(project_id) > 64 or len(actor_id) > 64:
            raise ValueError("notification projectId / actorId must be at most 64 characters")
        target_id = _wire_text(self.target_id)
        target_name = _wire_text(self.target_name)
        if len(target_id) > 128 or len(target_name) > MAX_TARGET_NAME_CHARS:
            raise ValueError("notification targetId / targetName is too long")
        link_query = _wire_text(self.link_query)
        if link_query and (len(link_query) > 200 or not _LINK_QUERY_RE.match(link_query)):
            raise ValueError(f"Invalid notification linkQuery {link_query!r}")
        facts = _clean_facts(self.facts)
        object.__setattr__(self, "event", event)
        object.__setattr__(self, "instance_key", instance_key)
        object.__setattr__(self, "project_id", project_id)
        object.__setattr__(self, "actor_id", actor_id)
        object.__setattr__(self, "target_id", target_id)
        object.__setattr__(self, "target_name", target_name)
        object.__setattr__(self, "link_query", link_query)
        object.__setattr__(self, "facts", facts)

    @classmethod
    def from_mapping(cls, record: Mapping[str, Any]) -> NotificationEvent:
        """Build from a wire-style (camelCase) or snake_case mapping."""
        if not isinstance(record, Mapping):
            raise ValueError("notification event must be a mapping")

        def pick(camel: str, snake: str) -> Any:
            return record[camel] if camel in record else record.get(snake)

        return cls(
            event=_wire_text(pick("event", "event")),
            instance_key=_wire_text(pick("instanceKey", "instance_key")),
            project_id=_wire_text(pick("projectId", "project_id")),
            actor_id=_wire_text(pick("actorId", "actor_id")),
            target_id=_wire_text(pick("targetId", "target_id")),
            target_name=_wire_text(pick("targetName", "target_name")),
            link_query=_wire_text(pick("linkQuery", "link_query")),
            facts=pick("facts", "facts") or {},
        )

    def to_wire(self) -> dict[str, Any]:
        """Serialise to the exact camelCase payload the host ingests."""
        return {
            "event": self.event,
            "instanceKey": self.instance_key,
            "projectId": self.project_id,
            "actorId": self.actor_id,
            "targetId": self.target_id,
            "targetName": self.target_name,
            "linkQuery": self.link_query,
            "facts": dict(self.facts),
        }


class NotificationQueue:
    """Thread-safe bounded in-memory queue drained by the host's poll loop.

    Full queues drop the oldest event and increment the ``dropped`` counter returned on the next
    drain (diagnostics only). ``drain`` hands out at most 100 events per batch and stops before
    a serialized-batch byte budget; the first event is always handed out so one oversized event
    can never wedge the queue.
    """

    def __init__(
        self,
        capacity: int = DEFAULT_QUEUE_CAPACITY,
        *,
        drain_budget_bytes: int = DEFAULT_DRAIN_BUDGET_BYTES,
    ) -> None:
        self._capacity = max(1, int(capacity))
        self._drain_budget_bytes = max(1, int(drain_budget_bytes))
        self._items: deque[dict[str, Any]] = deque(maxlen=self._capacity)
        self._dropped = 0
        self._lock = threading.Lock()

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)

    def put(self, event: NotificationEvent | Mapping[str, Any]) -> NotificationEvent:
        """Validate and enqueue one event (raises ``ValueError`` on contract violations)."""
        normalized = event if isinstance(event, NotificationEvent) else NotificationEvent.from_mapping(event)
        wire = normalized.to_wire()
        with self._lock:
            if len(self._items) >= self._capacity:
                self._dropped += 1
            # deque(maxlen=...) evicts the oldest item automatically when full.
            self._items.append(wire)
        return normalized

    def emit(
        self,
        event: str,
        instance_key: str,
        *,
        host: HostContext | None = None,
        project_id: str | None = None,
        actor_id: str | None = None,
        target_id: str = "",
        target_name: str = "",
        link_query: str = "",
        facts: Mapping[str, Any] | None = None,
    ) -> NotificationEvent:
        """Build an event, defaulting project / actor from *host*, and enqueue it."""
        resolved_project = project_id
        if resolved_project is None:
            resolved_project = host.project_id if host is not None else ""
        resolved_actor = actor_id
        if resolved_actor is None:
            resolved_actor = host.user_id if host is not None else ""
        normalized = NotificationEvent(
            event=event,
            instance_key=instance_key,
            project_id=resolved_project,
            actor_id=resolved_actor,
            target_id=target_id,
            target_name=target_name,
            link_query=link_query,
            facts=dict(facts or {}),
        )
        self.put(normalized)
        return normalized

    def drain(
        self,
        limit: int = MAX_NOTIFICATION_EVENTS_PER_BATCH,
        budget_bytes: int | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """Take up to *limit* (capped at 100) events under a serialized byte budget."""
        batch_limit = max(1, min(MAX_NOTIFICATION_EVENTS_PER_BATCH, int(limit)))
        budget = self._drain_budget_bytes if budget_bytes is None else max(1, int(budget_bytes))
        with self._lock:
            taken: list[dict[str, Any]] = []
            size = 0
            while self._items and len(taken) < batch_limit:
                candidate_size = len(
                    json.dumps(self._items[0], ensure_ascii=False, separators=(",", ":")).encode(
                        "utf-8"
                    )
                )
                # Budget is measured in serialized bytes (same unit as the response frame). The
                # first event is unconditional so the queue cannot get stuck behind a huge one.
                if taken and size + candidate_size > budget:
                    break
                size += candidate_size
                taken.append(self._items.popleft())
            dropped = self._dropped
            self._dropped = 0
            return taken, dropped
