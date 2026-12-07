"""LG-011 U12: error clamping, contact invariants and new DTOs."""

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from leadgen.domain.contacts import (
    OPERATOR_RESET_FROM,
    PURGE_RESET_FROM,
    ContactAccessAction,
    ContactAccessActor,
    ContactSearchStatus,
    ContactVerificationStatus,
)
from leadgen.domain.errors import VectorStoreProvenanceError, VectorStoreSchemaError
from leadgen.domain.schemas import (
    MAX_ATTEMPT,
    MAX_ERROR_TYPE_CHARS,
    ErrorLogEntry,
    LeadDetail,
    LeadListParams,
    LeadRead,
    VerifiedContact,
)


@pytest.mark.parametrize(
    ("attempt", "expected"), [(-5, 0), (0, 0), (3, 3), (10**9, MAX_ATTEMPT)]
)
def test_redacted_clamps_the_attempt(attempt: int, expected: int) -> None:
    entry = ErrorLogEntry.redacted(
        stage="contacts", exc=ValueError("secret"), retryable=False, attempt=attempt
    )

    assert entry.attempt == expected
    assert entry.message == "redacted"


def test_redacted_clamps_the_error_type_and_never_reads_the_message() -> None:
    class _Unprintable(Exception):
        def __str__(self) -> str:
            raise AssertionError("the exception text was read")

    long_name = type("E" * 500, (_Unprintable,), {})

    entry = ErrorLogEntry.redacted(
        stage="contacts", exc=long_name(), retryable=True, attempt=1
    )

    assert entry.error_type == "E" * MAX_ERROR_TYPE_CHARS


def _contact(**overrides: Any) -> VerifiedContact:
    values: dict[str, Any] = {
        "full_name": "Jane Doe",
        "title": "CEO",
        "seniority": "C_LEVEL",
        "persona_tier": 1,
        "email": "jane.doe@example.com",
        "verification_status": ContactVerificationStatus.VALID,
        "source_provider": "hunter",
        "verified_at": datetime.now(UTC),
    }
    values.update(overrides)
    return VerifiedContact.model_validate(values, strict=False)


def test_a_verified_contact_is_accepted() -> None:
    assert _contact().verification_status is ContactVerificationStatus.VALID
    unverified = _contact(
        verification_status=ContactVerificationStatus.UNVERIFIED, verified_at=None
    )
    assert unverified.verified_at is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"verification_status": ContactVerificationStatus.INVALID},
        {"verification_status": ContactVerificationStatus.UNVERIFIED},
        {"verified_at": None},
    ],
)
def test_inconsistent_verification_is_rejected(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError) as info:
        _contact(**overrides)

    assert "jane.doe" not in str(info.value)


def test_reset_sets() -> None:
    assert {
        ContactSearchStatus.FOUND,
        ContactSearchStatus.NONE_FOUND,
        ContactSearchStatus.FAILED,
    } == OPERATOR_RESET_FROM
    assert {ContactSearchStatus.FOUND} == PURGE_RESET_FROM
    assert [a.value for a in ContactAccessAction] == [
        "LIST",
        "DELETE",
        "REQUEST",
        "PURGE",
        "BACKFILL",
    ]
    assert [a.value for a in ContactAccessActor] == ["api", "cli", "worker"]


def test_provenance_error_message_is_fixed() -> None:
    error = VectorStoreProvenanceError("qualified_leads", reason="unadopted")

    assert isinstance(error, VectorStoreSchemaError)
    assert str(error) == "vector collection provenance mismatch: qualified_leads"
    assert error.reason == "unadopted"
    assert VectorStoreProvenanceError("x").reason == "mismatch"


def test_lead_read_carries_the_contact_state_once() -> None:
    assert "contacts_status" in LeadRead.model_fields
    assert "contacts_status" not in vars(LeadDetail).get("__annotations__", {})
    assert "contacts_status" in LeadDetail.model_fields


def test_lead_filters() -> None:
    run_id = uuid.uuid4()

    params = LeadListParams.model_validate(
        {"run_id": str(run_id), "contacts_status": "FOUND"}
    )

    assert params.run_id == run_id
    assert params.contacts_status is ContactSearchStatus.FOUND
    with pytest.raises(ValidationError):
        LeadListParams.model_validate({"contacts_status": "MAYBE"})


def test_host_unrecorded_error_tells_the_operator_to_adopt() -> None:
    error = VectorStoreProvenanceError("qualified_leads", reason="host_unrecorded")

    assert error.reason == "host_unrecorded"
    assert error.name == "qualified_leads"
    assert str(error) == (
        "vector collection qualified_leads has no recorded embedding host; "
        "run: leadgen index adopt --collection qualified_leads --yes"
    )
