"""
Which websites to show the research agent first and last (LG-020). Pure: no I/O.

A hand-written list, apart from BLOCKED_DOMAINS and PLATFORM_DOMAINS on purpose: it
only orders search results and says which pages copy company data. It blocks nothing.
"""

from typing import Final, Literal
from urllib.parse import urlsplit

type SourceRank = Literal["good", "neutral", "weak"]

# Makers of business software and their customer stories, trade press, press releases,
# hiring pages and official registers.
GOOD_SOURCES: Final[frozenset[str]] = frozenset(
    {
        # Software makers
        "epicor.com",
        "infor.com",
        "iptor.com",
        "netsuite.com",
        "sage.com",
        "avalara.com",
        "sap.com",
        "acumatica.com",
        "syspro.com",
        "ecisolutions.com",
        "ddisystem.com",
        "distone.com",
        "vai.net",
        "aptean.com",
        "ifs.com",
        "qad.com",
        "odoo.com",
        "cin7.com",
        "unleashedsoftware.com",
        "fishbowlinventory.com",
        "kerridgecs.com",
        "orderwise.co.uk",
        "theaccessgroup.com",
        "pronto.net",
        "myob.com",
        "optimizely.com",
        "bigcommerce.com",
        "shopify.com",
        "unilogcorp.com",
        "spscommerce.com",
        "truecommerce.com",
        "billtrust.com",
        "esker.com",
        "phocassoftware.com",
        "conexiom.com",
        "prokeep.com",
        "proton.ai",
        "microsoft.com",
        "advantive.com",
        "sana-commerce.com",
        "oroinc.com",
        "tecsys.com",
        # Trade press and associations
        "mdm.com",
        "inddist.com",
        "industrialsupplymagazine.com",
        "tedmag.com",
        "contractorsupplymagazine.com",
        "supplyht.com",
        "phcppros.com",
        "achrnews.com",
        "thefabricator.com",
        "fastenernewsdesk.com",
        "fastenerandfixing.com",
        "powertransmission.com",
        "naw.org",
        "ptda.org",
        "nahad.org",
        "isapartners.org",
        # Press releases
        "prnewswire.com",
        "businesswire.com",
        "globenewswire.com",
        # Job boards and hiring pages
        "ziprecruiter.com",
        "seek.com.au",
        "seek.co.nz",
        "reed.co.uk",
        "totaljobs.com",
        "cv-library.co.uk",
        "jobbank.gc.ca",
        "monster.com",
        "careerbuilder.com",
        "simplyhired.com",
        "jora.com",
        "bamboohr.com",
        "workable.com",
        "applytojob.com",
        "paylocity.com",
        # Registers
        "company-information.service.gov.uk",
        "abr.business.gov.au",
        "asic.gov.au",
        "companiesoffice.govt.nz",
        "ised-isde.canada.ca",
        "sec.gov",
    }
)

# Sites that copy company data. They cannot settle who owns a company, and a number
# of people from them is only an estimate.
WEAK_SOURCES: Final[frozenset[str]] = frozenset(
    {
        "rocketreach.co",
        "seamless.ai",
        "leadiq.com",
        "apollo.io",
        "signalhire.com",
        "lusha.com",
        "owler.com",
        "datanyze.com",
        "manta.com",
        "yellowpages.com",
        "yellowpages.ca",
        "superpages.com",
        "yell.com",
        "mapquest.com",
        "ensun.io",
        "bitscale.ai",
        "dnb.com",
        "kompass.com",
        "contactout.com",
        "adapt.io",
        "uplead.com",
        "wiza.co",
        "growjo.com",
        "zippia.com",
        "buzzfile.com",
        "bizapedia.com",
        "chamberofcommerce.com",
        "hotfrog.com",
        "thomasnet.com",
        "iqsdirectory.com",
        "industrynet.com",
        "globalspec.com",
        "macraesbluebook.com",
        "craft.co",
        "pitchbook.com",
        "tracxn.com",
        "cbinsights.com",
        "6sense.com",
        "enlyft.com",
        "tavily.com",
        "all.biz",
    }
)


def _host(url: str) -> str:
    try:
        host = urlsplit(url if "://" in url else f"//{url}").hostname
    except ValueError:
        return ""
    return (host or "").rstrip(".")


def _listed(host: str, sources: frozenset[str]) -> bool:
    """Whole labels only: "sage.com" is www.sage.com, but never message.com."""
    labels = host.split(".")
    return any(".".join(labels[i:]) in sources for i in range(len(labels)))


def source_rank(url: str) -> SourceRank:
    """How much to trust the site of ``url``, an address or a host name."""
    host = _host(url)
    if _listed(host, GOOD_SOURCES):
        return "good"
    return "weak" if _listed(host, WEAK_SOURCES) else "neutral"


__all__ = ["GOOD_SOURCES", "WEAK_SOURCES", "SourceRank", "source_rank"]
