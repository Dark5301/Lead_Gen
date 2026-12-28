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


class ResearchStatus(StrEnum):
    """Where "Research again" stands for one lead (LG-020). Not the lead's status."""

    IDLE = "IDLE"
    WAITING = "WAITING"
    RUNNING = "RUNNING"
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


RESEARCH_TRANSITIONS: Final[Mapping[ResearchStatus, frozenset[ResearchStatus]]] = (
    MappingProxyType(
        {
            ResearchStatus.IDLE: frozenset({ResearchStatus.WAITING}),
            ResearchStatus.WAITING: frozenset(
                {ResearchStatus.RUNNING, ResearchStatus.FAILED}
            ),
            # Back to WAITING when the sweeper takes over from a lost worker.
            ResearchStatus.RUNNING: frozenset(
                {ResearchStatus.IDLE, ResearchStatus.WAITING, ResearchStatus.FAILED}
            ),
            ResearchStatus.FAILED: frozenset({ResearchStatus.WAITING}),
        }
    )
)

if set(RESEARCH_TRANSITIONS) != set(ResearchStatus):
    raise RuntimeError("RESEARCH_TRANSITIONS must cover every ResearchStatus")

# A lead that is being researched again; at most RESEARCH_AGAIN_LIMIT of these.
RESEARCH_IN_FLIGHT: Final[frozenset[ResearchStatus]] = frozenset(
    {ResearchStatus.WAITING, ResearchStatus.RUNNING}
)
RESEARCH_AGAIN_LIMIT: Final[int] = 10

# "Research again" replaces the result of a finished lead: from any of these
# straight to QUALIFIED or DISQUALIFIED. This bypasses LEAD_TRANSITIONS on purpose,
# like domain.contacts.OPERATOR_RESET_FROM does for contacts: the lead keeps its old
# status until the new result is ready, so it never passes through ENRICHING.
RESEARCH_REPLACE_FROM: Final[frozenset[LeadStatus]] = frozenset(
    {
        LeadStatus.QUALIFIED,
        LeadStatus.INDEXED,
        LeadStatus.DISQUALIFIED,
        LeadStatus.FAILED,
    }
)


def can_transition_research(src: ResearchStatus, dst: ResearchStatus) -> bool:
    """Check if "Research again" can move from src to dst."""
    return dst in RESEARCH_TRANSITIONS[src]
