import functools
import ipaddress
from collections.abc import Iterable
from typing import Final
from urllib.parse import urlsplit

import idna
from publicsuffixlist import PublicSuffixList
from pydantic import TypeAdapter, ValidationError

from leadgen.domain.schemas import MAX_RAW_DOMAIN_CHARS, NormalizedDomain
from leadgen.utils.text import truncate

PLATFORM_DOMAINS: Final[frozenset[str]] = frozenset(
    {
        "linkedin.com",
        "facebook.com",
        "instagram.com",
        "x.com",
        "twitter.com",
        "youtube.com",
        "tiktok.com",
        "wikipedia.org",
        "crunchbase.com",
        "glassdoor.com",
        "indeed.com",
        "medium.com",
        "substack.com",
        "github.com",
        "g2.com",
        "capterra.com",
        "clutch.co",
        "trustpilot.com",
        "yelp.com",
        "google.com",
        "apple.com",
        "reddit.com",
        "quora.com",
        "bloomberg.com",
        "forbes.com",
        "zoominfo.com",
    }
)

_domain_adapter = TypeAdapter(NormalizedDomain)


@functools.cache
def _psl() -> PublicSuffixList:
    """Return a cached PublicSuffixList instance."""
    return PublicSuffixList()


def warm_psl() -> None:
    """Preload the Public Suffix List into memory cache."""
    _psl()


def normalize_domain(raw: str) -> NormalizedDomain | None:
    """Extract and validate the root domain (eTLD+1) from a raw URL or string."""
    raw = raw.strip()

    if not raw or len(raw) > MAX_RAW_DOMAIN_CHARS:
        return None

    if "://" not in raw:
        raw = f"http://{raw}"

    try:
        parsed = urlsplit(raw)
    except ValueError:
        return None

    host = parsed.hostname

    if not host:
        return None

    host = host.rstrip(".")

    if host == "localhost" or "." not in host:
        return None

    try:
        ipaddress.ip_address(host)
        return None
    except ValueError:
        pass

    try:
        host = idna.encode(host, uts46=True).decode("ascii")
    except idna.IDNAError, UnicodeError:
        return None

    registrable = _psl().privatesuffix(host)

    if registrable is None:
        return None

    try:
        return _domain_adapter.validate_python(registrable)
    except ValidationError:
        return None


def normalize_many(raws: Iterable[str]) -> tuple[list[NormalizedDomain], list[str]]:
    """Batch normalize domains, returning accepted and rejected lists."""
    accepted: list[NormalizedDomain] = []
    rejected: list[str] = []
    seen: set[str] = set()

    for raw in raws:
        domain = normalize_domain(raw)
        if domain and domain not in seen:
            seen.add(domain)
            accepted.append(domain)
        elif not domain:
            rejected.append(truncate(raw, MAX_RAW_DOMAIN_CHARS))

    return accepted, rejected


def is_platform_domain(domain: NormalizedDomain) -> bool:
    """Check if a normalized domain belongs to a major platform or aggregator."""
    return domain in PLATFORM_DOMAINS
