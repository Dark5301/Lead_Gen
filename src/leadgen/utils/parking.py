"""Recognize parked and for-sale domain pages (LG-013, R16). Pure: no I/O."""

import re
from typing import Final

from leadgen.utils.domains import normalize_domain
from leadgen.utils.text import normalize_for_compliance

PARKING_DOMAINS: Final[frozenset[str]] = frozenset(
    {
        "sedoparking.com",
        "sedo.com",
        "bodis.com",
        "parkingcrew.net",
        "parklogic.com",
        "above.com",
        "dan.com",
        "afternic.com",
        "hugedomains.com",
        "undeveloped.com",
        "domainmarket.com",
        "buydomains.com",
        "brandbucket.com",
        "atom.com",
        "squadhelp.com",
        "sav.com",
        "perfectdomain.com",
    }
)

# Compared after normalize_for_compliance, so case and punctuation do not matter.
PARKING_PHRASES: Final[tuple[str, ...]] = (
    "this domain is for sale",
    "domain is for sale",
    "buy this domain",
    "this domain may be for sale",
    "domain name is for sale",
    "make an offer on this domain",
    "this domain is parked",
    "parked free",
    "domain parking",
    "related searches",
    "sponsored listings",
    "inquire about this domain",
    "get this domain",
    "future home of something quite cool",
    "this web page is parked",
)

# How much of a page the parked check reads. Fixed, so reading more of a page as
# evidence never changes which sites count as parked (LG-016).
PARKING_CHECK_BYTES: Final[int] = 65_536

# One phrase alone is never enough: a shop that sells "domain" products stays clean.
MIN_PARKING_PHRASES: Final[int] = 2

_NORMALIZED_PHRASES: Final[tuple[str, ...]] = tuple(
    normalize_for_compliance(phrase) for phrase in PARKING_PHRASES
)
_URL_ATTRIBUTE: Final = re.compile(
    r"""(?:src|href)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'<>]+))""",
    re.IGNORECASE,
)


def _attribute_hosts_a_parking_domain(body: str) -> bool:
    for match in _URL_ATTRIBUTE.finditer(body):
        url = next(group for group in match.groups() if group is not None).strip()
        if url.startswith("//"):
            url = f"https:{url}"
        if "://" not in url:
            continue  # a relative URL points at the page's own host
        try:
            domain = normalize_domain(url)
        except ValueError:
            continue
        if domain in PARKING_DOMAINS:
            return True
    return False


def looks_parked(body: str) -> bool:
    """
    True when the page embeds a parking provider or says it is parked twice over.

    A ``src``/``href`` pointing at a parking provider's registrable domain is
    enough; otherwise at least two distinct parking phrases must appear.
    """
    if _attribute_hosts_a_parking_domain(body):
        return True
    padded = f" {normalize_for_compliance(body)} "
    found = sum(1 for phrase in _NORMALIZED_PHRASES if f" {phrase} " in padded)
    return found >= MIN_PARKING_PHRASES
