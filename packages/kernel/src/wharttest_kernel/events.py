from __future__ import annotations

import inspect
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from wharttest_contracts import EventEnvelope


@dataclass
class OutboxRecord:
    envelope: EventEnvelope
    dispatched_at: str | None = None


class OutboxBus:
    """Transactional event outbox + idempotent consumer dispatcher (CONTRACTS-v1 C7)."""

    def __init__(self) -> None:
        self.records: list[OutboxRecord] = []
        self._consumers: dict[str, list[tuple[str, Callable[[EventEnvelope], Any]]]] = {}
        self._processed_events: set[tuple[str, str]] = set()
        self._sequences: dict[str, int] = {}

    def subscribe(
        self,
        event_type: str,
        consumer_id: str,
        handler: Callable[[EventEnvelope], Any],
    ) -> Callable[[], None]:
        qualified = event_type if "@" in event_type else f"{event_type}@1"
        bucket = self._consumers.setdefault(qualified, [])
        pair = (consumer_id, handler)
        bucket.append(pair)

        def unsubscribe() -> None:
            if pair in bucket:
                bucket.remove(pair)

        return unsubscribe

    def append(
        self,
        event_type: str,
        payload: dict[str, Any],
        *,
        tenant_id: str = "t-1",
        project_id: str | None = None,
        aggregate_id: str = "",
        version: int = 1,
        trace_id: str | None = None,
    ) -> EventEnvelope:
        base_type = event_type.split("@")[0]
        if "@" in event_type:
            version = int(event_type.split("@")[1])
        agg_key = f"{tenant_id}:{base_type}:{aggregate_id}"
        seq = self._sequences.get(agg_key, 0) + 1
        self._sequences[agg_key] = seq

        envelope = EventEnvelope(
            type=base_type,
            version=version,
            tenant_id=tenant_id,
            project_id=project_id,
            aggregate_id=aggregate_id,
            sequence=seq,
            payload=payload,
            **({"trace_id": trace_id} if trace_id else {}),
        )
        envelope.validate_payload_schema()
        self.records.append(OutboxRecord(envelope=envelope))
        return envelope

    async def dispatch_pending(self) -> int:
        """Dispatch all undispatched outbox events; guarantee idempotency per (consumer_id, event_id)."""
        dispatched_count = 0
        for record in self.records:
            if record.dispatched_at is not None:
                continue
            env = record.envelope
            handlers = list(self._consumers.get(env.qualified_type, []))
            for consumer_id, handler in handlers:
                dedup_key = (consumer_id, env.event_id)
                if dedup_key in self._processed_events:
                    continue
                res = handler(env)
                if inspect.isawaitable(res):
                    await res
                self._processed_events.add(dedup_key)
            record.dispatched_at = datetime.now(UTC).isoformat()
            dispatched_count += 1
        return dispatched_count
