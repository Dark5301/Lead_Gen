import uuid

from leadgen.domain.enums import LeadStatus


class DomainError(Exception):
    """Base class for all domain-specific errors."""


class InvalidTransitionError(DomainError):
    """Raised when a lead status change is not allowed by the transition rules."""


class LeadNotFoundError(DomainError):
    """Raised when no lead exists with the given id."""

    def __init__(self, lead_id: uuid.UUID) -> None:
        super().__init__(f"lead {lead_id} not found")
        self.lead_id = lead_id


class StaleStateError(DomainError):
    """Raised when a lead's status changed before our update could apply."""

    def __init__(
        self,
        lead_id: uuid.UUID,
        expected: frozenset[LeadStatus],
        actual: LeadStatus,
    ) -> None:
        super().__init__(
            f"lead {lead_id} is {actual}, expected one of {sorted(expected)}"
        )
        self.lead_id = lead_id
        self.expected = expected
        self.actual = actual
