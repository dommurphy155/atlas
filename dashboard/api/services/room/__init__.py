"""Multi-agent room backend (spec §2): dispatcher + safeguards.

Partition A (persistence) and the harness adapters plug into the
``RoomStore`` / ``AgentAdapter`` protocols defined in ``dispatcher``.
"""
from .dispatcher import (
    ActivationContext,
    AgentAdapter,
    AgentDiedError,
    AgentEvent,
    ApprovalRecord,
    ChainRecord,
    DelegationUnavailableError,
    DispatcherConfig,
    InMemoryRoomStore,
    LedgerEntry,
    MessageRecord,
    Room,
    RoomDispatcher,
    RoomStore,
    RoutingResult,
    TaskRecord,
    adapt_store,
    parse_mentions,
)
from .safeguards import (
    CircuitBreaker,
    KillSwitch,
    RememberedApproval,
    RepeatDetector,
    evaluate_action,
    make_remembered,
)

__all__ = [
    "ActivationContext", "AgentAdapter", "AgentDiedError", "AgentEvent",
    "ApprovalRecord", "ChainRecord", "CircuitBreaker",
    "DelegationUnavailableError", "DispatcherConfig", "InMemoryRoomStore",
    "KillSwitch", "LedgerEntry", "MessageRecord", "RememberedApproval",
    "RepeatDetector", "Room", "RoomDispatcher", "RoomStore", "RoutingResult",
    "TaskRecord", "adapt_store", "evaluate_action", "make_remembered",
    "parse_mentions",
]
