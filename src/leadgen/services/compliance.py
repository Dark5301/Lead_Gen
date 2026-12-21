"""Pure compliance rules: excluded domains and disqualifying phrases."""

from collections.abc import Collection, Sequence
from urllib.parse import urlsplit

from leadgen.clients.tavily import SourceDocument
from leadgen.domain.schemas import NormalizedDomain
from leadgen.utils.blocked_domains import BLOCKED_DOMAINS
from leadgen.utils.domains import PLATFORM_DOMAINS, normalize_domain
from leadgen.utils.text import normalize_for_compliance


def is_excluded(domain: str, excludes: Collection[str]) -> bool:
    """True when ``domain`` is an excluded domain or a subdomain of one."""
    labels = domain.split(".")
    return any(".".join(labels[i:]) in excludes for i in range(len(labels) - 1))


def excluded_domains(configured: Collection[str]) -> frozenset[str]:
    """What can never be a lead: platforms, the block list and the configured list."""
    return PLATFORM_DOMAINS | BLOCKED_DOMAINS | frozenset(configured)


def _is_first_party(document: SourceDocument, lead_domain: NormalizedDomain) -> bool:
    host = urlsplit(str(document.url)).hostname
    return host is not None and normalize_domain(host) == lead_domain


def match_disqualifiers(
    documents: Sequence[SourceDocument],
    *,
    lead_domain: NormalizedDomain,
    tokens: Sequence[str],
    min_matches: int,
) -> tuple[str, ...]:
    """
    Find disqualifying phrases on the lead's own pages.

    Pages from other sites are ignored: what a third party writes about a
    company must not disqualify it. Phrases match whole words only. Returns the
    distinct matched tokens when there are at least ``min_matches`` of them,
    otherwise an empty tuple.
    """
    if not tokens:
        return ()
    haystacks = [
        f" {normalize_for_compliance(f'{doc.title} {doc.text}')} "
        for doc in documents
        if _is_first_party(doc, lead_domain)
    ]
    matched: list[str] = []
    for token in tokens:
        needle = normalize_for_compliance(token)
        if needle and any(f" {needle} " in haystack for haystack in haystacks):
            matched.append(token)
    return tuple(matched) if len(matched) >= min_matches else ()


__all__ = ["excluded_domains", "is_excluded", "match_disqualifiers"]
