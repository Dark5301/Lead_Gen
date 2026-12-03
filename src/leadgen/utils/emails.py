import re
from typing import Final

from leadgen.domain.schemas import DOMAIN_PATTERN, EMAIL_MAX_CHARS, NormalizedDomain
from leadgen.utils.domains import normalize_domain

WEBMAIL_DOMAINS: Final[frozenset[str]] = frozenset(
    {
        "126.com",
        "163.com",
        "aol.com",
        "gmail.com",
        "gmx.com",
        "gmx.net",
        "googlemail.com",
        "hotmail.com",
        "icloud.com",
        "live.com",
        "mac.com",
        "mail.com",
        "me.com",
        "msn.com",
        "outlook.com",
        "proton.me",
        "protonmail.com",
        "qq.com",
        "rediffmail.com",
        "yahoo.com",
        "ymail.com",
    }
)


ROLE_LOCAL_PARTS: Final[frozenset[str]] = frozenset(
    {
        "abuse",
        "accounting",
        "accounts",
        "admin",
        "administrator",
        "billing",
        "careers",
        "contact",
        "customerservice",
        "do-not-reply",
        "donotreply",
        "enquiries",
        "enquiry",
        "feedback",
        "finance",
        "general",
        "hello",
        "help",
        "hostmaster",
        "hr",
        "info",
        "inquiries",
        "inquiry",
        "it",
        "jobs",
        "legal",
        "mail",
        "marketing",
        "media",
        "newsletter",
        "no-reply",
        "noreply",
        "notifications",
        "office",
        "ops",
        "orders",
        "partners",
        "payroll",
        "postmaster",
        "press",
        "privacy",
        "reception",
        "recruiting",
        "root",
        "sales",
        "security",
        "service",
        "support",
        "team",
        "webmaster",
    }
)


_LOCAL_PART_RE: Final[re.Pattern[str]] = re.compile(r"[a-z0-9._%+-]{1,64}")
_DOMAIN_RE: Final[re.Pattern[str]] = re.compile(DOMAIN_PATTERN)


def normalize_email(raw: str) -> str | None:
    email = raw.strip().lower()

    if len(email) > EMAIL_MAX_CHARS:
        return None

    local, separator, domain = email.rpartition("@")

    if not separator or not _LOCAL_PART_RE.fullmatch(local):
        return None

    if not _DOMAIN_RE.fullmatch(domain) or normalize_domain(domain) is None:
        return None

    return email


def is_role_inbox(email: str) -> bool:
    local = email.lower().rpartition("@")[0]
    return local.partition("+")[0] in ROLE_LOCAL_PARTS


def email_matches_domain(email: str, lead_domain: NormalizedDomain) -> bool:
    return normalize_domain(email.rpartition("@")[2]) == lead_domain


__all__ = [
    "ROLE_LOCAL_PARTS",
    "WEBMAIL_DOMAINS",
    "email_matches_domain",
    "is_role_inbox",
    "normalize_email",
]
