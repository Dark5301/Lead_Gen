from datetime import UTC, datetime
from typing import cast

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from leadgen.domain.contacts import ContactVerificationStatus
from leadgen.domain.errors import UpstreamError
from leadgen.domain.personas import CONTACT_PERSONA
from leadgen.domain.schemas import ContactCandidate
from leadgen.services.budget import BudgetGuard
from leadgen.services.contacts import (
    RankedCandidate,
    select_candidates,
    verify_candidates,
)

_DOMAIN = "example.com"
_PERSONA = CONTACT_PERSONA


def _cand(
    email: str,
    title: str = "CEO",
    confidence: int | None = 90,
    name: str = "Jane Doe",
) -> ContactCandidate:
    return ContactCandidate(
        full_name=name,
        title=title,
        email=email,
        provider_confidence=confidence,
    )


def _select(
    items: list[ContactCandidate], *, min_confidence: int = 70, limit: int = 3
) -> list[RankedCandidate]:
    return select_candidates(
        items,
        domain=_DOMAIN,
        persona=_PERSONA,
        min_confidence=min_confidence,
        limit=limit,
    )


def test_ranking_is_by_tier_then_confidence_then_email() -> None:
    ranked = _select(
        [
            _cand("c@example.com", "CTO", 99),
            _cand("b@example.com", "CEO", 80),
            _cand("a@example.com", "CEO", 80),
            _cand("d@example.com", "CEO", 95),
            _cand("e@example.com", "COO", 99),
        ],
        limit=5,
    )
    assert [r.candidate.email for r in ranked] == [
        "d@example.com",
        "a@example.com",
        "b@example.com",
        "e@example.com",
        "c@example.com",
    ]


def test_ranking_is_deterministic_for_any_input_order() -> None:
    items = [
        _cand("x@example.com", "CEO", 80),
        _cand("y@example.com", "CEO", 80),
        _cand("z@example.com", "Owner", 75),
    ]
    forward = [r.candidate.email for r in _select(items)]
    backward = [r.candidate.email for r in _select(list(reversed(items)))]
    assert forward == backward


def test_filters_drop_roles_webmail_foreign_low_confidence_and_bad_titles() -> None:
    ranked = _select(
        [
            _cand("info@example.com"),
            _cand("jane@gmail.com"),
            _cand("jane@other.com"),
            _cand("low@example.com", confidence=10),
            _cand("none@example.com", confidence=None),
            _cand("intern@example.com", title="CEO Intern"),
            _cand("ok@example.com"),
        ]
    )
    assert [r.candidate.email for r in ranked] == ["ok@example.com"]


def test_duplicate_emails_are_collapsed_keeping_the_best() -> None:
    ranked = _select(
        [
            _cand("a@example.com", "CTO", 99),
            _cand("a@example.com", "CEO", 80),
        ]
    )
    assert len(ranked) == 1
    assert ranked[0].tier == 1


def test_limit_caps_the_result() -> None:
    items = [_cand(f"p{i}@example.com", confidence=90 - i) for i in range(6)]
    assert len(_select(items, limit=2)) == 2


class _FakeVerifier:
    def __init__(self, answers: dict[str, ContactVerificationStatus | Exception]):
        self._answers = answers
        self.calls: list[str] = []

    async def verify(self, email: str) -> ContactVerificationStatus:
        self.calls.append(email)
        answer = self._answers[email]
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def aclose(self) -> None:
        return None


def _ranked(*emails: str) -> list[RankedCandidate]:
    return _select([_cand(e, confidence=90 - i) for i, e in enumerate(emails)], limit=5)


async def test_verify_honours_top_n_and_drops_invalid() -> None:
    ranked = _ranked("a@example.com", "b@example.com", "c@example.com")
    verifier = _FakeVerifier(
        {
            "a@example.com": ContactVerificationStatus.INVALID,
            "b@example.com": ContactVerificationStatus.VALID,
        }
    )
    final = await verify_candidates(verifier, ranked, top_n=2)
    assert verifier.calls == ["a@example.com", "b@example.com"]
    assert [f.candidate.email for f in final] == ["b@example.com", "c@example.com"]
    assert final[0].status is ContactVerificationStatus.VALID
    assert final[0].verified_at is not None
    assert final[1].status is ContactVerificationStatus.UNVERIFIED
    assert final[1].verified_at is None


async def test_verified_statuses_are_ordered_valid_catch_all_unknown_unverified() -> (
    None
):
    ranked = _ranked("a@example.com", "b@example.com", "c@example.com", "d@example.com")
    verifier = _FakeVerifier(
        {
            "a@example.com": ContactVerificationStatus.UNKNOWN,
            "b@example.com": ContactVerificationStatus.CATCH_ALL,
            "c@example.com": ContactVerificationStatus.VALID,
        }
    )
    final = await verify_candidates(verifier, ranked, top_n=3)
    assert [f.status for f in final] == [
        ContactVerificationStatus.VALID,
        ContactVerificationStatus.CATCH_ALL,
        ContactVerificationStatus.UNKNOWN,
        ContactVerificationStatus.UNVERIFIED,
    ]


async def test_verifier_none_leaves_everything_unverified() -> None:
    ranked = _ranked("a@example.com", "b@example.com")
    final = await verify_candidates(None, ranked, top_n=3)
    assert [f.candidate.email for f in final] == ["a@example.com", "b@example.com"]
    assert all(f.status is ContactVerificationStatus.UNVERIFIED for f in final)
    assert all(f.verified_at is None for f in final)


async def test_top_n_zero_verifies_nothing() -> None:
    ranked = _ranked("a@example.com")
    verifier = _FakeVerifier({})
    final = await verify_candidates(verifier, ranked, top_n=0)
    assert verifier.calls == []
    assert final[0].status is ContactVerificationStatus.UNVERIFIED


async def test_terminal_verifier_error_gives_unknown() -> None:
    ranked = _ranked("a@example.com")
    err = UpstreamError(
        service="contacts", retryable=False, status_code=400, error_type="X"
    )
    final = await verify_candidates(
        _FakeVerifier({"a@example.com": err}), ranked, top_n=1
    )
    assert final[0].status is ContactVerificationStatus.UNKNOWN
    assert final[0].verified_at is not None
    assert final[0].verified_at <= datetime.now(UTC)


async def test_retryable_verifier_error_is_raised() -> None:
    ranked = _ranked("a@example.com")
    err = UpstreamError(
        service="contacts", retryable=True, status_code=429, error_type="X"
    )
    with pytest.raises(UpstreamError):
        await verify_candidates(_FakeVerifier({"a@example.com": err}), ranked, top_n=1)


# --- LG-013 U30 (R22): the paid search result survives a budget outage ---


class _FlakyBudget:
    """Allows the first reservation, then loses Redis."""

    def __init__(self, *, fail_on: int) -> None:
        self._fail_on = fail_on
        self.calls: list[str] = []

    async def reserve(self, meter: str, units: int = 1) -> bool:
        self.calls.append(meter)
        if len(self.calls) == self._fail_on:
            raise RedisConnectionError("redis is down")
        return True


async def test_a_redis_error_on_the_second_reservation_leaves_the_rest_unverified() -> (
    None
):
    ranked = _ranked("a@example.com", "b@example.com", "c@example.com")
    verifier = _FakeVerifier(
        {e: ContactVerificationStatus.VALID for e in ("a@example.com",)}
    )
    budget = _FlakyBudget(fail_on=2)

    final = await verify_candidates(
        verifier, ranked, top_n=3, budget=cast("BudgetGuard", budget)
    )

    assert verifier.calls == ["a@example.com"]
    assert [item.candidate.email for item in final] == [
        "a@example.com",
        "b@example.com",
        "c@example.com",
    ]
    assert [item.status for item in final] == [
        ContactVerificationStatus.VALID,
        ContactVerificationStatus.UNVERIFIED,
        ContactVerificationStatus.UNVERIFIED,
    ]
    assert final[0].verified_at is not None
    assert all(item.verified_at is None for item in final[1:])
    assert budget.calls == ["hunter_verify", "hunter_verify"]


async def test_a_redis_error_on_the_first_reservation_verifies_nothing() -> None:
    ranked = _ranked("a@example.com", "b@example.com")
    verifier = _FakeVerifier({})

    final = await verify_candidates(
        verifier, ranked, top_n=2, budget=cast("BudgetGuard", _FlakyBudget(fail_on=1))
    )

    assert verifier.calls == []
    assert {item.status for item in final} == {ContactVerificationStatus.UNVERIFIED}
    assert len(final) == 2
