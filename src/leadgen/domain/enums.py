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

assert set(LEAD_TRANSITIONS) == set(LeadStatus), (  # noqa: S101
    "LEAD_TRANSITIONS must have an entry for every LeadStatus."
)

TERMINAL_LEAD_STATES: Final[frozenset[LeadStatus]] = frozenset(
    status for status, targets in LEAD_TRANSITIONS.items() if not targets
)


def can_transition(src: LeadStatus, dst: LeadStatus) -> bool:
    """Check if a lead can transition from src to dst."""
    return dst in LEAD_TRANSITIONS[src]
