"""
Deterministic extraction of company channels from first-party page text.

Pure functions: no I/O and no model. Every value returned appears literally in
the text (emails, phones) or is the URL of a fetched page (contact page). No
address is ever built or guessed.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final
from urllib.parse import urlsplit

from leadgen.domain.schemas import NormalizedDomain
from leadgen.domain.site_contacts import (
    MAX_SITE_EMAILS,
    MAX_SITE_PAGES,
    MAX_SITE_PHONES,
    SiteChannelKind,
)
from leadgen.utils.domains import normalize_domain
from leadgen.utils.emails import WEBMAIL_DOMAINS, email_matches_domain, normalize_email

PHONE_MIN_DIGITS: Final[int] = 10
PHONE_MAX_DIGITS: Final[int] = 15
# How far before a number, on its line, to look for its label ("Fax:", "Tel").
_LABEL_WINDOW_CHARS: Final[int] = 24

_EMAIL_RE: Final = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]{1,64}@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+"
)
# A formatted number: optional "+cc", optional "(area)", then at least two digit
# groups joined by one space, dot or dash. Bare digit runs never match.
_PHONE_RE: Final = re.compile(
    r"(?<![\w+/.-])"
    r"(?:\+\d{1,3}[ .-]?)?"
    r"(?:\(\d{1,5}\)[ .-]?)?"
    r"\d{1,5}(?:[ .-]\d{1,5}){1,5}"
    r"(?![\w/]|[.-]\d)"
)
_PHONE_LABEL_RE: Final = re.compile(
    r"\b(?:phone|telephone|tel|call|mobile|cell|toll[- ]?free|ph|whatsapp)\b"
)
_FAX_RE: Final = re.compile(r"\bfax\b")
# The usual North American layout, 3-3-4: "800-686-9540", "330.555.1234".
_NANP_RE: Final = re.compile(r"\d{3}[ .-]\d{3}[ .-]\d{4}")
# Two numbers that end in the same 10 digits are one number written twice
# ("+1 330 555 1234" and "(330) 555-1234").
_SAME_NUMBER_DIGITS: Final[int] = 10
_CONTACT_PATH_RE: Final = re.compile(
    r"(?:^|/)(?:contact|contacts|contact-us|contactus|contact_us|get-in-touch)"
    r"(?:[/._-]|$)"
)
_QUOTE_PATH_RE: Final = re.compile(
    r"(?:^|/)(?:request-a-quote|request-quote|requestaquote|get-a-quote|quote|"
    r"quote-request|rfq)(?:[/._-]|$)"
)


@dataclass(frozen=True, slots=True, repr=False)
class SiteChannel:
    """One company channel and the first page it was seen on."""

    kind: SiteChannelKind
    value: str
    source_url: str

    def __repr__(self) -> str:
        return f"SiteChannel(kind={self.kind!r})"


def find_domain_emails(text: str, lead_domain: NormalizedDomain) -> list[str]:
    """Emails written in ``text`` on the lead's own domain, normalized, in order."""
    found: list[str] = []
    for match in _EMAIL_RE.finditer(text):
        email = normalize_email(match.group(0))
        if email is None or email in found:
            continue
        host = email.rpartition("@")[2]
        if host in WEBMAIL_DOMAINS or not email_matches_domain(email, lead_domain):
            continue
        found.append(email)
    return found


def _last_label(text: str, start: int) -> str | None:
    """'fax' or 'phone': the label written closest before the number, if any."""
    window = text[max(0, start - _LABEL_WINDOW_CHARS) : start].lower()
    # A label on the line above belongs to another number.
    window = window.rpartition("\n")[2]
    fax = [m.start() for m in _FAX_RE.finditer(window)]
    phone = [m.start() for m in _PHONE_LABEL_RE.finditer(window)]
    if not fax and not phone:
        return None
    return "fax" if max(fax, default=-1) > max(phone, default=-1) else "phone"


def _looks_like_phone(raw: str, label: str | None) -> bool:
    """
    A number counts only when its shape or its label says it is a phone:
    a "+" country code, an "(area)" code, the 3-3-4 layout, or a phone label.
    Part numbers, dates and codes have none of these.
    """
    return (
        raw.startswith(("+", "("))
        or _NANP_RE.fullmatch(raw) is not None
        or label == "phone"
    )


def find_phones(text: str) -> list[str]:
    """Formatted phone numbers in ``text``, as display strings, in order."""
    found: list[str] = []
    numbers_seen: set[str] = set()
    for match in _PHONE_RE.finditer(text):
        raw = match.group(0)
        digits = re.sub(r"\D", "", raw)
        if not PHONE_MIN_DIGITS <= len(digits) <= PHONE_MAX_DIGITS:
            continue
        # Round figures ("1 000 000 000 parts") are not numbers to call.
        number = digits[-_SAME_NUMBER_DIGITS:]
        if digits.endswith("000000") or number in numbers_seen:
            continue
        label = _last_label(text, match.start())
        if label == "fax" or not _looks_like_phone(raw, label):
            continue
        numbers_seen.add(number)
        found.append(" ".join(raw.split()))
    return found


def page_kind(url: str) -> str | None:
    """'contact' or 'quote' when the URL's path is such a page, else None."""
    path = urlsplit(url).path.lower()
    if _CONTACT_PATH_RE.search(path):
        return "contact"
    if _QUOTE_PATH_RE.search(path):
        return "quote"
    return None


def extract_channels(
    pages: Sequence[tuple[str, str]],
    lead_domain: NormalizedDomain,
) -> list[SiteChannel]:
    """
    Company channels from first-party pages given as ``(url, text)``.

    Pages on another domain are ignored. Role inboxes are kept: here they are
    the company's published channel, not a decision-maker.
    """
    own = [(url, text) for url, text in pages if normalize_domain(url) == lead_domain]

    emails: list[SiteChannel] = []
    phones: list[SiteChannel] = []
    seen_emails: set[str] = set()
    seen_phones: set[str] = set()
    for url, text in own:
        for email in find_domain_emails(text, lead_domain):
            if email not in seen_emails and len(emails) < MAX_SITE_EMAILS:
                seen_emails.add(email)
                emails.append(SiteChannel("email", email, url))
        for phone in find_phones(text):
            number = re.sub(r"\D", "", phone)[-_SAME_NUMBER_DIGITS:]
            if number not in seen_phones and len(phones) < MAX_SITE_PHONES:
                seen_phones.add(number)
                phones.append(SiteChannel("phone", phone, url))

    contact = [url for url, _ in own if page_kind(url) == "contact"]
    quote = [url for url, _ in own if page_kind(url) == "quote"]
    pages_found = [SiteChannel("contact_page", url, url) for url in contact + quote]

    return [*emails, *phones, *pages_found[:MAX_SITE_PAGES]]


__all__ = [
    "PHONE_MAX_DIGITS",
    "PHONE_MIN_DIGITS",
    "SiteChannel",
    "extract_channels",
    "find_domain_emails",
    "find_phones",
    "page_kind",
]
