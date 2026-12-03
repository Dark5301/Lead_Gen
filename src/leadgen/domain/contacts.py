from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType
from typing import Final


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
    "TERMINAL_CONTACT_STATES",
    "ContactProvider",
    "ContactSearchStatus",
    "ContactSeniority",
    "ContactVerificationStatus",
    "can_transition_contact",
]
