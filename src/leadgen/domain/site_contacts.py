"""
Contact details published on a qualified lead's own website (LG-015).

Two kinds, kept apart from the decision-makers in ``contacts``:

- company channels (email, phone, contact page), found by deterministic rules;
- people named on the site, each backed by a verbatim quote.

The patterns below are the single source for both the Python check that runs
before every insert and the CHECK constraints on ``site_contacts``.
"""

import re
from dataclasses import dataclass
from typing import Final, Literal, get_args

type SiteContactKind = Literal["email", "phone", "contact_page", "person"]
type SiteChannelKind = Literal["email", "phone", "contact_page"]

SITE_CONTACT_KINDS: Final[tuple[str, ...]] = get_args(SiteContactKind.__value__)

MAX_SITE_EMAILS: Final[int] = 5
MAX_SITE_PHONES: Final[int] = 5
MAX_SITE_PAGES: Final[int] = 1
MAX_SITE_CHANNELS: Final[int] = MAX_SITE_EMAILS + MAX_SITE_PHONES + MAX_SITE_PAGES
MAX_SITE_PEOPLE: Final[int] = 10
# Positions count from 1 within each kind; people are the largest kind.
MAX_SITE_POSITION: Final[int] = MAX_SITE_PEOPLE

SITE_VALUE_MAX_CHARS: Final[int] = 2048
SITE_URL_MAX_CHARS: Final[int] = 2048
SITE_NAME_MAX_CHARS: Final[int] = 200
SITE_ROLE_MAX_CHARS: Final[int] = 200
SITE_QUOTE_MAX_CHARS: Final[int] = 500
SITE_EMAIL_MAX_CHARS: Final[int] = 254

# Postgres ARE and Python re agree on all three.
SITE_EMAIL_REGEX: Final[str] = (
    r"^(?=.{1,254}$)[a-z0-9._%+-]{1,64}@"
    r"([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,63}$"
)
SITE_PHONE_REGEX: Final[str] = r"^\+?\(?[0-9][0-9 ().-]{5,30}$"
SITE_URL_REGEX: Final[str] = r"^https?://"

_EMAIL_RE: Final = re.compile(SITE_EMAIL_REGEX)
_PHONE_RE: Final = re.compile(SITE_PHONE_REGEX)
_URL_RE: Final = re.compile(SITE_URL_REGEX)


class InvalidSiteContactError(ValueError):
    """An item that the ``site_contacts`` CHECK constraints would refuse.

    ``reason`` names the rule, never the data.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True, repr=False)
class SiteContactItem:
    """One row to save. ``repr`` is off: the fields hold personal data."""

    kind: SiteContactKind
    source_url: str
    value: str | None = None
    full_name: str | None = None
    role: str | None = None
    quote: str | None = None
    email: str | None = None

    def __repr__(self) -> str:
        return f"SiteContactItem(kind={self.kind!r})"


def _require(ok: bool, reason: str) -> None:
    if not ok:
        raise InvalidSiteContactError(reason)


def _valid_email(email: str) -> bool:
    return email == email.lower() and _EMAIL_RE.fullmatch(email) is not None


def _non_blank(text: str | None, max_chars: int) -> bool:
    return text is not None and bool(text.strip()) and len(text) <= max_chars


def _fields(item: SiteContactItem) -> tuple[str | None, ...]:
    return (
        item.source_url,
        item.value,
        item.full_name,
        item.role,
        item.quote,
        item.email,
    )


def check_site_item(item: SiteContactItem) -> None:
    """Apply the CHECK constraints of ``site_contacts`` in Python.

    Raises InvalidSiteContactError naming the first rule that fails.
    """
    _require(item.kind in SITE_CONTACT_KINDS, "kind_valid")
    # Postgres text cannot hold NUL, so the insert would fail for the whole batch.
    _require(all("\x00" not in f for f in _fields(item) if f is not None), "nul_free")
    _require(
        len(item.source_url) <= SITE_URL_MAX_CHARS
        and _URL_RE.match(item.source_url) is not None,
        "source_url_shape",
    )
    if item.kind == "person":
        _require(item.value is None, "person_shape")
        _require(_non_blank(item.full_name, SITE_NAME_MAX_CHARS), "person_shape")
        _require(_non_blank(item.role, SITE_ROLE_MAX_CHARS), "person_shape")
        _require(_non_blank(item.quote, SITE_QUOTE_MAX_CHARS), "person_shape")
        _require(item.email is None or _valid_email(item.email), "email_normalized")
        return

    _require(
        item.value is not None
        and bool(item.value.strip())
        and len(item.value) <= SITE_VALUE_MAX_CHARS
        and item.full_name is None
        and item.role is None
        and item.quote is None
        and item.email is None,
        "channel_shape",
    )
    value = item.value or ""
    if item.kind == "email":
        _require(_valid_email(value), "email_normalized")
    elif item.kind == "phone":
        _require(_PHONE_RE.fullmatch(value) is not None, "phone_shape")
    else:
        _require(_URL_RE.match(value) is not None, "url_shape")


__all__ = [
    "MAX_SITE_CHANNELS",
    "MAX_SITE_EMAILS",
    "MAX_SITE_PAGES",
    "MAX_SITE_PEOPLE",
    "MAX_SITE_PHONES",
    "MAX_SITE_POSITION",
    "SITE_CONTACT_KINDS",
    "SITE_EMAIL_MAX_CHARS",
    "SITE_EMAIL_REGEX",
    "SITE_NAME_MAX_CHARS",
    "SITE_PHONE_REGEX",
    "SITE_QUOTE_MAX_CHARS",
    "SITE_ROLE_MAX_CHARS",
    "SITE_URL_MAX_CHARS",
    "SITE_URL_REGEX",
    "SITE_VALUE_MAX_CHARS",
    "InvalidSiteContactError",
    "SiteChannelKind",
    "SiteContactItem",
    "SiteContactKind",
    "check_site_item",
]
