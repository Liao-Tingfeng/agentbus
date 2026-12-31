"""Lightweight transactional Outbox domain event & in-process EventBus (Observer pattern).

Events are emitted ONLY after SQLite transaction commit succeeds. Subscriber errors are
isolated so downstream projections (Observer SSE, E-Ink renderers, external triggers) can
never break or roll back core state transitions.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from typing import Any, Callable, Iterable

log = logging.getLogger("agentbus.events")


@dataclass(frozen=True, slots=True)
class DomainEvent:
    """Immutable audit & outbox record persisted in `events` and broadcast post-commit."""

    id: int | None
    ts: str
    actor: str
    entity_type: str
    entity_id: str
    op: str
    payload: dict[str, Any]
    fingerprint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "ts": self.ts,
            "actor": self.actor,
            "entity_type": self.entity_type,
            "entity_id": self.entity_id,
            "op": self.op,
            "payload": self.payload,
        }


EventHandler = Callable[[DomainEvent], None]


class EventBus:
    """Thread-safe in-process Observer bus with optional entity_type filtering."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._next_token = 1
        self._subs: dict[int, tuple[frozenset[str] | None, EventHandler]] = {}

    def subscribe(
        self,
        handler: EventHandler,
        *,
        entity_types: Iterable[str] | None = None,
    ) -> Callable[[], None]:
        """Register a subscriber and return an idempotent `unsubscribe()` function."""
        filt = frozenset(str(t).strip() for t in entity_types if str(t).strip()) if entity_types else None
        with self._lock:
            token = self._next_token
            self._next_token += 1
            self._subs[token] = (filt, handler)

        def _unsubscribe() -> None:
            with self._lock:
                self._subs.pop(token, None)

        return _unsubscribe

    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subs)

    def publish(self, event: DomainEvent) -> int:
        """Deliver `event` to matching subscribers; returns successful delivery count."""
        with self._lock:
            snapshot = list(self._subs.values())
        delivered = 0
        for filt, handler in snapshot:
            if filt is not None and event.entity_type not in filt:
                continue
            try:
                handler(event)
                delivered += 1
            except Exception:
                log.exception("EventBus subscriber failed for %s/%s:%s", event.entity_type, event.entity_id, event.op)
        return delivered
