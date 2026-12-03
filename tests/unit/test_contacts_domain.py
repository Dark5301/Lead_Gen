import random
import string
from typing import Literal

import pytest

from leadgen.domain.contacts import (
    CONTACT_TRANSITIONS,
    TERMINAL_CONTACT_STATES,
    ContactSearchStatus,
    ContactSeniority,
    can_transition_contact,
)
from leadgen.domain.personas import match_title, persona_for
from leadgen.utils.emails import (
    ROLE_LOCAL_PARTS,
    WEBMAIL_DOMAINS,
    email_matches_domain,
    is_role_inbox,
    normalize_email,
)

Size = Literal["smb", "mid_market", "enterprise"]


def test_transitions_cover_every_status_and_terminals_are_final() -> None:
    assert set(CONTACT_TRANSITIONS) == set(ContactSearchStatus)
    assert {
        ContactSearchStatus.FOUND,
        ContactSearchStatus.NONE_FOUND,
        ContactSearchStatus.FAILED,
    } == TERMINAL_CONTACT_STATES
    assert can_transition_contact(
        ContactSearchStatus.NOT_REQUESTED, ContactSearchStatus.PENDING
    )
    assert not can_transition_contact(
        ContactSearchStatus.PENDING, ContactSearchStatus.FOUND
    )
    assert not can_transition_contact(
        ContactSearchStatus.FOUND, ContactSearchStatus.SEARCHING
    )


@pytest.mark.parametrize(
    ("size", "title", "tier"),
    [
        ("smb", "Owner", 1),
        ("smb", "Co-Founder & CEO", 1),
        ("smb", "Chief Executive Officer", 1),
        ("smb", "Chief Operating Officer", 2),
        ("smb", "CTO", 3),
        ("mid_market", "COO", 1),
        ("mid_market", "Vice President, Operations", 1),
        ("mid_market", "CEO", 2),
        ("mid_market", "Director of Engineering", 3),
        ("enterprise", "VP Operations", 1),
        ("enterprise", "Head of Automation", 1),
        ("enterprise", "CIO", 2),
        ("enterprise", "Senior Director Engineering", 3),
    ],
)
def test_persona_matrix_matches_each_tier(size: Size, title: str, tier: int) -> None:
    matched = match_title(title, persona_for(size))
    assert matched is not None
    assert matched[0] == tier


@pytest.mark.parametrize("size", ["smb", "mid_market", "enterprise"])
@pytest.mark.parametrize(
    "title",
    [
        "Intern",
        "Executive Assistant to the CEO",
        "Former CEO",
        "ex-CTO",
        "Board Advisor",
        "Recruiter",
        "Marketing Intern",
    ],
)
def test_persona_matrix_rejects_excluded_titles(size: Size, title: str) -> None:
    assert match_title(title, persona_for(size)) is None


@pytest.mark.parametrize("size", ["smb", "mid_market", "enterprise"])
def test_persona_matrix_rejects_no_match(size: Size) -> None:
    assert match_title("Receptionist Lead", persona_for(size)) is None


def test_enterprise_ceo_is_rejected() -> None:
    assert match_title("CEO", persona_for("enterprise")) is None


def test_none_company_size_uses_the_any_persona() -> None:
    assert persona_for(None) is persona_for("any")
    assert match_title("Founder", persona_for(None)) is not None


def test_seniority_of_matched_rule() -> None:
    matched = match_title("Co-Founder", persona_for("smb"))
    assert matched is not None
    assert matched[1].seniority is ContactSeniority.FOUNDER


@pytest.mark.parametrize("local", sorted(ROLE_LOCAL_PARTS))
def test_every_role_local_part_is_a_role_inbox(local: str) -> None:
    assert is_role_inbox(f"{local}@example.com")
    assert is_role_inbox(f"{local.upper()}@example.com")
    assert is_role_inbox(f"{local}+tag@example.com")


def test_personal_inbox_is_not_a_role_inbox() -> None:
    assert not is_role_inbox("jane.doe@example.com")


def test_webmail_domains_are_not_company_domains() -> None:
    email = "jane@gmail.com"
    assert normalize_email(email) == email
    assert email_matches_domain(email, "example.com") is False
    assert "gmail.com" in WEBMAIL_DOMAINS


def test_subdomain_email_matches_root_domain() -> None:
    assert email_matches_domain("jane@mail.example.com", "example.com")


def test_foreign_domain_email_does_not_match() -> None:
    assert not email_matches_domain("jane@other.com", "example.com")


def test_normalize_email_lowercases_and_strips() -> None:
    assert normalize_email("  Jane.Doe@Example.COM ") == "jane.doe@example.com"


@pytest.mark.parametrize(
    "raw",
    ["", "@", "a@", "@b.com", "no-at-sign", "a@b", "a b@c.com", "a@@b.com", "x" * 300],
)
def test_normalize_email_rejects_bad_input(raw: str) -> None:
    assert normalize_email(raw) is None


def test_normalize_email_fuzz_corpus_never_raises() -> None:
    rng = random.Random(1234)  # noqa: S311
    alphabet = string.printable + "éßñ中\u0000‮"
    for _ in range(2000):
        raw = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 80)))
        result = normalize_email(raw)
        assert result is None or isinstance(result, str)
