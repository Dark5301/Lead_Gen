"""
Choose which pages of a company's site to read (LG-016). Pure: no I/O, no model.

A page is chosen by the words in its link label and its URL path. At most one
page per type, in a fixed order of priority.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Final
from urllib.parse import unquote, urlsplit

from leadgen.domain.research import PAGE_TYPES, PageType
from leadgen.domain.schemas import MAX_SOURCE_URL_CHARS, NormalizedDomain
from leadgen.utils.domains import is_platform_domain, normalize_domain
from leadgen.utils.html_text import Link
from leadgen.utils.text import normalize_for_match
from leadgen.utils.urls import url_key

# Per type, the most telling words first: "request a quote" beats "quote". Each
# phrase also matches written as one word ("requestaquote").
PAGE_KEYWORDS: Final[dict[PageType, tuple[str, ...]]] = {
    "quote": (
        "request a quote",
        "request quote",
        "get a quote",
        "quote request",
        "request for quote",
        "request for quotation",
        "rfq",
        "request pricing",
        "request a price",
        "price request",
        "quote",
        "quotes",
        "quotation",
        "quotations",
    ),
    "ordering": (
        "how to order",
        "ordering information",
        "ordering",
        "order form",
        "place an order",
        "purchase orders",
        "purchase order",
        "order online",
        "terms of sale",
        "terms and conditions",
        "terms conditions",
        "shipping",
        "terms",
    ),
    "credit": (
        "credit application",
        "credit app",
        "apply for credit",
        "account application",
        "open an account",
        "open account",
        "new account",
        "new customer",
        "forms",
    ),
    "careers": (
        "careers",
        "career",
        "jobs",
        "job openings",
        "employment",
        "join our team",
        "were hiring",
        "we are hiring",
        "now hiring",
        "work with us",
    ),
    "contact": ("contact us", "contact", "contacts", "get in touch"),
    "about": (
        "about us",
        "about",
        "who we are",
        "our company",
        "company profile",
        "our story",
        "our history",
        "history",
        "company",
    ),
    "integration": (
        "edi",
        "punchout",
        "punch out",
        "api",
        "integrations",
        "integration",
        "developers",
        "developer",
    ),
}

# Junk wherever it appears in a label or a path segment.
_JUNK_PHRASES: Final[tuple[str, ...]] = (
    "log in",
    "login",
    "sign in",
    "signin",
    "sign up",
    "signup",
    "log out",
    "logout",
    "my account",
    "my orders",
    "order status",
    "order history",
    "order tracking",
    "track order",
    "track your order",
    "track my order",
    "wishlist",
    "wish list",
    "privacy",
    "cookie",
    "cookies",
    "sitemap",
    "site map",
    "terms of use",
    "term of use",
    "terms of service",
    "password",
)
# Junk when a path segment contains the word: articles, not the company's pages.
_JUNK_PATH_WORDS: Final[tuple[str, ...]] = (
    "blog",
    "blogs",
    "news",
    "article",
    "articles",
)
# Junk only as a whole segment or a whole label ("cart", not "cart parts").
_JUNK_NAMES: Final[frozenset[str]] = frozenset(
    {"cart", "basket", "checkout", "account", "register", "search", "blog", "news"}
)
# What follows one of these is a product, whatever its name contains ("contact
# cleaner", "shipping labels").
_CATALOG_SEGMENTS: Final[frozenset[str]] = frozenset(
    {"product", "products", "collection", "collections", "category", "categories"}
)
_MEDIA_RE: Final = re.compile(
    r"\.(?:jpe?g|png|gif|svg|webp|avif|bmp|ico|tiff?|mp[34]|m4[av]|mov|avi|webm|wav|"
    r"zip|css|js|json|xml|ics|vcf)$",
    re.IGNORECASE,
)
# Regexes for Tavily Map, so its small limit is not spent on these pages.
MAP_EXCLUDE_PATHS: Final[tuple[str, ...]] = (
    "/(log-?in|sign-?in|sign-?up|register|account|my-?account)(/.*)?$",
    "/(cart|basket|checkout|wish-?list|search)(/.*)?$",
    "/(blog|blogs|news|articles?)(/.*)?$",
    "/(products?|collections?|category|categories)/.+",
)

# A longer label or path segment is a headline or a card, not a menu entry.
_MAX_WORDS: Final[int] = 8
_EXTENSION_RE: Final = re.compile(r"\.[A-Za-z0-9]{1,5}$")
_CAMEL_RE: Final = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_NOT_WORD_RE: Final = re.compile(r"[^\w]+|_+")


@dataclass(frozen=True, slots=True)
class PickedPage:
    type: PageType
    url: str
    label: str = field(repr=False)


def _words(text: str) -> str:
    """Lowercase words separated by single spaces."""
    flat = normalize_for_match(text).replace("'", "").replace("&", " and ")
    return " ".join(_NOT_WORD_RE.sub(" ", flat).split())


def _segments(path: str) -> list[str]:
    """The words of each path segment; camel case is split, the extension dropped."""
    parts = [part for part in unquote(path).split("/") if part]
    if parts:
        parts[-1] = _EXTENSION_RE.sub("", parts[-1])
    return [words for part in parts if (words := _words(_CAMEL_RE.sub(" ", part)))]


def _has(words: str, phrase: str) -> bool:
    padded = f" {words} "
    return f" {phrase} " in padded or f" {phrase.replace(' ', '')} " in padded


def _short(words: str) -> bool:
    return len(words.split()) <= _MAX_WORDS


def _is_junk(path: str, segments: Sequence[str], label: str) -> bool:
    if _MEDIA_RE.search(path) or label in _JUNK_NAMES:
        return True
    if any(
        _has(text, phrase) for text in (*segments, label) for phrase in _JUNK_PHRASES
    ):
        return True
    return (
        any(segment in _JUNK_NAMES for segment in segments)
        or any(_has(s, word) for s in segments for word in _JUNK_PATH_WORDS)
        or any(parent in _CATALOG_SEGMENTS for parent, _ in pairwise(segments))
    )


@dataclass(frozen=True, slots=True)
class _Candidate:
    """A link that may be picked, with its words ready to match."""

    link: Link
    key: str
    position: int
    external: bool
    label: str
    segments: tuple[str, ...]

    def rank(
        self, page_type: PageType
    ) -> tuple[bool, bool, int, bool, int, int] | None:
        """Lower is better; None when the link is not a page of this type."""
        if self.external and page_type != "careers":
            return None
        ranks: list[tuple[bool, bool, int, bool, int, int]] = []
        for index, phrase in enumerate(PAGE_KEYWORDS[page_type]):
            by_label = _short(self.label) and _has(self.label, phrase)
            # Only its label says that a page elsewhere is this company's.
            matched = [
                not self.external and _short(segment) and _has(segment, phrase)
                for segment in self.segments
            ]
            if by_label or any(matched):
                ranks.append(
                    (
                        self.external,
                        # A match in a folder only: "/about-us/our-work/relief".
                        not (by_label or matched[-1]),
                        index,
                        not by_label,
                        len(self.segments),
                        self.position,
                    )
                )
        return min(ranks, default=None)


def _candidates(
    links: Sequence[Link], domain: NormalizedDomain, excluded: set[str]
) -> list[_Candidate]:
    found: list[_Candidate] = []
    for position, link in enumerate(links):
        key = url_key(link.url)
        if key in excluded or len(link.url) > MAX_SOURCE_URL_CHARS:
            continue
        site = normalize_domain(link.url)
        if site is None or (site != domain and is_platform_domain(site)):
            continue
        path = urlsplit(link.url).path
        segments = _segments(path)
        label = _words(link.label)
        if _is_junk(path, segments, label):
            continue
        found.append(
            _Candidate(link, key, position, site != domain, label, tuple(segments))
        )
    return found


def own_site_links(
    links: Sequence[Link], *, domain: NormalizedDomain, max_links: int
) -> tuple[Link, ...]:
    """
    The links worth reading on the company's own site (LG-020), without a second
    copy of a page: no logins, carts, articles, single products or files.
    """
    found: dict[str, Link] = {}
    for candidate in _candidates(links, domain, {domain}):
        if not candidate.external:
            found.setdefault(candidate.key, candidate.link)
    return tuple(found.values())[:max_links]


def page_type(url: str, label: str, *, domain: NormalizedDomain) -> PageType | None:
    """What kind of page this is, by its words; None when it is none of ours."""
    for candidate in _candidates([Link(url, label)], domain, set()):
        for kind in PAGE_TYPES:
            if candidate.rank(kind) is not None:
                return kind
    return None


def pick_pages(
    links: Sequence[Link],
    *,
    domain: NormalizedDomain,
    max_pages: int,
    homepage_url: str | None = None,
    already: Sequence[PickedPage] = (),
) -> tuple[PickedPage, ...]:
    """
    At most ``max_pages`` pages, one per type, in order of priority.

    Pages in ``already`` keep their place and their type; ``links`` only fills
    the types that are still missing. A link with no label is matched by its
    path alone. Only a careers page may be on another domain, as hosted job
    pages are, and then its label must say so.
    """
    picked = {page.type: page for page in already}
    used = {url_key(page.url) for page in already} | {domain}
    if homepage_url is not None:
        used.add(url_key(homepage_url))
    candidates = _candidates(links, domain, used)

    for page_type in PAGE_TYPES:
        if len(picked) >= max_pages:
            break
        if page_type in picked:
            continue
        ranked = [
            (rank, candidate)
            for candidate in candidates
            if candidate.key not in used
            and (rank := candidate.rank(page_type)) is not None
        ]
        if not ranked:
            continue
        _, best = min(ranked, key=lambda entry: entry[0])
        used.add(best.key)
        picked[page_type] = PickedPage(page_type, best.link.url, best.link.label)

    return tuple(picked[t] for t in PAGE_TYPES if t in picked)


__all__ = [
    "MAP_EXCLUDE_PATHS",
    "PAGE_KEYWORDS",
    "PickedPage",
    "own_site_links",
    "page_type",
    "pick_pages",
]
