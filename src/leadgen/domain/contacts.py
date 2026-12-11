import math
from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType
from typing import Final

# UpstreamError.error_type values the contact search reacts to.
HUNTER_RATE_LIMITED: Final = "RateLimited"
HUNTER_QUOTA_EXHAUSTED: Final = "QuotaExhausted"

HUNTER_EMAILS_PER_CREDIT: Final[int] = 10


def hunter_search_credits(emails: int) -> int:
    """Hunter bills 1 credit per 1-10 emails returned by one domain search."""
    return math.ceil(emails / HUNTER_EMAILS_PER_CREDIT) if emails > 0 else 0


class ContactSearchStatus(StrEnum):
    NOT_REQUESTED = "NOT_REQUESTED"
    PENDING = "PENDING"
    SEARCHING = "SEARCHING"
    FOUND = "FOUND"
    NONE_FOUND = "NONE_FOUND"
    FAILED = "FAILED"


class ContactSeniority(StrEnum):
    OWNER = "OWNER"
    FOUNDER = "FOUNDER"
    C_LEVEL = "C_LEVEL"
    VP = "VP"
    HEAD = "HEAD"
    DIRECTOR = "DIRECTOR"


class ContactVerificationStatus(StrEnum):
    VALID = "valid"
    CATCH_ALL = "catch_all"
    INVALID = "invalid"
    UNKNOWN = "unknown"
    UNVERIFIED = "unverified"


class ContactProvider(StrEnum):
    HUNTER = "hunter"


class ContactAccessAction(StrEnum):
    LIST = "LIST"
    DELETE = "DELETE"
    REQUEST = "REQUEST"
    PURGE = "PURGE"
    BACKFILL = "BACKFILL"


class ContactAccessActor(StrEnum):
    API = "api"
    CLI = "cli"
    WORKER = "worker"


CONTACT_TRANSITIONS: Final[
    Mapping[ContactSearchStatus, frozenset[ContactSearchStatus]]
] = MappingProxyType(
    {
        ContactSearchStatus.NOT_REQUESTED: frozenset({ContactSearchStatus.PENDING}),
        ContactSearchStatus.PENDING: frozenset(
            {ContactSearchStatus.SEARCHING, ContactSearchStatus.FAILED}
        ),
        ContactSearchStatus.SEARCHING: frozenset(
            {
                ContactSearchStatus.FOUND,
                ContactSearchStatus.NONE_FOUND,
                ContactSearchStatus.FAILED,
            }
        ),
        ContactSearchStatus.FOUND: frozenset(),
        ContactSearchStatus.NONE_FOUND: frozenset(),
        ContactSearchStatus.FAILED: frozenset(),
    }
)

if set(CONTACT_TRANSITIONS) != set(ContactSearchStatus):
    raise RuntimeError(
        "CONTACT_TRANSITIONS must contain all ContactSearchStatus values"
    )

TERMINAL_CONTACT_STATES: Final[frozenset[ContactSearchStatus]] = frozenset(
    status for status, targets in CONTACT_TRANSITIONS.items() if not targets
)


# Resets that bypass CONTACT_TRANSITIONS, like the re-entrant SEARCHING claim.
# An operator request may reopen a finished search (to PENDING).
OPERATOR_RESET_FROM: Final[frozenset[ContactSearchStatus]] = frozenset(
    {
        ContactSearchStatus.FOUND,
        ContactSearchStatus.NONE_FOUND,
        ContactSearchStatus.FAILED,
    }
)
# A retention purge that removes every contact reopens a lead (to NOT_REQUESTED).
PURGE_RESET_FROM: Final[frozenset[ContactSearchStatus]] = frozenset(
    {ContactSearchStatus.FOUND}
)


def can_transition_contact(
    current: ContactSearchStatus,
    new: ContactSearchStatus,
) -> bool:
    """
    Check if a contact search can transition from current to new.
    """
    return new in CONTACT_TRANSITIONS[current]


__all__ = [
    "CONTACT_TRANSITIONS",
    "HUNTER_EMAILS_PER_CREDIT",
    "HUNTER_QUOTA_EXHAUSTED",
    "HUNTER_RATE_LIMITED",
    "OPERATOR_RESET_FROM",
    "PURGE_RESET_FROM",
    "TERMINAL_CONTACT_STATES",
    "ContactAccessAction",
    "ContactAccessActor",
    "ContactProvider",
    "ContactSearchStatus",
    "ContactSeniority",
    "ContactVerificationStatus",
    "can_transition_contact",
    "hunter_search_credits",
]
