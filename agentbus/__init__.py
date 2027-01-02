"""agentbus — Agent-Native headless task framework and MCP coordination bus."""

from __future__ import annotations

from agentbus.events import DomainEvent, EventBus
from agentbus.store import BoardStore, DEFAULT_BASE_DIR

__all__ = ["BoardStore", "DEFAULT_BASE_DIR", "DomainEvent", "EventBus", "__version__"]
__version__ = "0.2.1"
