import uuid
from collections.abc import Sequence
from typing import Final, Literal

from leadgen.domain.enums import LeadStatus, RunStatus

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


class RunNotFoundError(DomainError):
    """Raised when no run exists with the given id."""

    def __init__(self, run_id: uuid.UUID) -> None:
        super().__init__(f"run {run_id} not found")
        self.run_id = run_id


class RunStaleStateError(DomainError):
    """Raised when a run's status changed before our update could apply."""

    def __init__(
        self,
        run_id: uuid.UUID,
        expected: frozenset[RunStatus],
        actual: RunStatus,
    ) -> None:
        super().__init__(
            f"run {run_id} is {actual}, expected one of {sorted(expected)}"
        )
        self.run_id = run_id
        self.expected = expected
        self.actual = actual


class NoValidDomainsError(DomainError):
    """Raised when none of the given seed domains are valid."""

    def __init__(self, rejected: Sequence[str]) -> None:
        super().__init__("no valid seed domains provided")
        self.rejected = list(rejected)


class TooManySeedDomainsError(DomainError):
    """Raised when a new seed run has more domains than one run may process."""

    def __init__(self, count: int, limit: int) -> None:
        super().__init__(
            f"{count} seed domains after normalization and de-duplication; "
            f"the limit is {limit} per run"
        )
        self.count = count
        self.limit = limit


class UpstreamError(DomainError):
    """Raised when an outside service (Tavily, OpenAI, Qdrant) fails."""

    def __init__(
        self,
        *,
        service: Literal["tavily", "embeddings", "qdrant", "llm", "contacts"],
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


class VectorStoreProvenanceError(VectorStoreSchemaError):
    """
    Raised when a collection's recorded embedding provenance does not match the
    config, a non-empty collection has no recorded provenance (unadopted), or a
    legacy record has no embedding host (host_unrecorded).
    """

    def __init__(
        self,
        name: str,
        *,
        reason: Literal["mismatch", "unadopted", "host_unrecorded"] = "mismatch",
    ) -> None:
        if reason == "host_unrecorded":
            message = (
                f"vector collection {name} has no recorded embedding host; "
                f"run: leadgen index adopt --collection {name} --yes"
            )
        else:
            message = f"vector collection provenance mismatch: {name}"
        super().__init__(message)
        self.name = name
        self.reason = reason


class SnapshotMissError(DomainError):
    """Raised by eval replay when the snapshot has no recorded answer for a call."""

    def __init__(
        self,
        kind: Literal["probe", "map", "extract", "search", "evidence"],
        key: str,
    ) -> None:
        super().__init__(f"eval snapshot has no {kind} for {key}")
        self.kind = kind
        self.key = key


class InvalidCursorError(DomainError):
    """
    Raised when a pagination cursor cannot be decoded.
    """

    def __init__(self) -> None:
        super().__init__("invalid cursor")
