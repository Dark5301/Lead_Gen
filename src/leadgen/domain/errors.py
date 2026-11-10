import uuid
from typing import Final, Literal

from leadgen.domain.enums import LeadStatus

RETRYABLE_HTTP_STATUS: Final[frozenset[int]] = frozenset({429, 500, 502, 503, 504})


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


class UpstreamError(DomainError):
    """Raised when an outside service (Tavily, OpenAI, Qdrant) fails."""

    def __init__(
        self,
        *,
        service: Literal["tavily", "embeddings", "qdrant", "llm"],
        retryable: bool,
        status_code: int | None,
        error_type: str,
    ) -> None:
        super().__init__(
            f"{service} upstream error: {error_type} (status={status_code})"
        )
        self.service = service
        self.retryable = retryable
        self.status_code = status_code
        self.error_type = error_type


class VectorStoreSchemaError(DomainError):
    """
    Raised when the Qdrant collection's vector size or
    distance metric does not match the config.
    """
