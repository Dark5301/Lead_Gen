from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType
from typing import Final


class LeadStatus(StrEnum):
    DISCOVERED = "DISCOVERED"
    ENRICHING = "ENRICHING"
    QUALIFIED = "QUALIFIED"
    DISQUALIFIED = "DISQUALIFIED"
    INDEXED = "INDEXED"
    FAILED = "FAILED"


class RunStatus(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


LEAD_TRANSITIONS: Final[Mapping[LeadStatus, frozenset[LeadStatus]]] = MappingProxyType(
    {
        LeadStatus.DISCOVERED: frozenset({LeadStatus.ENRICHING, LeadStatus.FAILED}),
        LeadStatus.ENRICHING: frozenset(
            {LeadStatus.QUALIFIED, LeadStatus.DISQUALIFIED, LeadStatus.FAILED}
        ),
        LeadStatus.QUALIFIED: frozenset({LeadStatus.INDEXED, LeadStatus.FAILED}),
        LeadStatus.DISQUALIFIED: frozenset(),
        LeadStatus.INDEXED: frozenset(),
        LeadStatus.FAILED: frozenset(),
    }
)

if set(LEAD_TRANSITIONS) != set(LeadStatus):
    raise RuntimeError("LEAD_TRANSITIONS must cover every LeadStatus")

TERMINAL_LEAD_STATES: Final[frozenset[LeadStatus]] = frozenset(
    status for status, targets in LEAD_TRANSITIONS.items() if not targets
)


def can_transition(src: LeadStatus, dst: LeadStatus) -> bool:
    """Check if a lead can transition from src to dst."""
    return dst in LEAD_TRANSITIONS[src]


RUN_TRANSITIONS: Final[Mapping[RunStatus, frozenset[RunStatus]]] = MappingProxyType(
    {
        RunStatus.PENDING: frozenset({RunStatus.RUNNING, RunStatus.FAILED}),
        RunStatus.RUNNING: frozenset({RunStatus.COMPLETED, RunStatus.FAILED}),
        RunStatus.COMPLETED: frozenset(),
        RunStatus.FAILED: frozenset(),
    }
)

if set(RUN_TRANSITIONS) != set(RunStatus):
    raise RuntimeError("RUN_TRANSITIONS must cover every RunStatus")

TERMINAL_RUN_STATES: Final[frozenset[RunStatus]] = frozenset(
    status for status, targets in RUN_TRANSITIONS.items() if not targets
)


def can_transition_run(src: RunStatus, dst: RunStatus) -> bool:
    """Check if a run can transition from src to dst."""
    return dst in RUN_TRANSITIONS[src]
