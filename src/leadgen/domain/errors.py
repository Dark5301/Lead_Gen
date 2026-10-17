class DomainError(Exception):
    """Base class for all domain-specific errors."""


class InvalidTransitionError(DomainError):
    """Raised when a lead status change is not allowed by the transition rules."""


class StaleStateError(DomainError):
    """Raised when the database state has changed since it was last read."""
