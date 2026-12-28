"""
Website contacts of a qualified lead (LG-015): best effort, never the outcome.

Runs inside ``enrich_and_qualify`` after the qualification is saved, while the
fetched pages are still in memory. Any failure is logged by error type only and
changes nothing about the lead: not its status, outcome, attempts or error log.
Personal data never reaches a log line, a span attribute or an exception text.
"""

import asyncio
import logging
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from pydantic_ai.usage import RunUsage

from leadgen.agents.site_people import SitePeopleDeps, run_site_people
from leadgen.clients.tavily import SourceDocument
from leadgen.db.engine import session_scope
from leadgen.db.repositories.contacts import ContactRepository, sha256_hex
from leadgen.db.repositories.site_contacts import SiteContactRepository
from leadgen.domain.quotes import clean_quote_text
from leadgen.domain.schemas import NormalizedDomain, SitePeopleOutput
from leadgen.domain.site_contacts import (
    MAX_SITE_PEOPLE,
    InvalidSiteContactError,
    SiteContactItem,
    check_site_item,
)
from leadgen.services.deps import PipelineDeps
from leadgen.services.enrichment import select_documents
from leadgen.utils.domains import normalize_domain
from leadgen.utils.emails import is_role_inbox
from leadgen.utils.site_contacts import extract_channels, find_domain_emails
from leadgen.utils.text import normalize_for_quote, quote_in_context

SITE_CONTACTS_TIMEOUT_S: Final[float] = 210.0
SITE_PEOPLE_TIMEOUT_S: Final[float] = 180.0
MAX_SITE_PEOPLE_DOCUMENTS: Final[int] = 15
MIN_NAME_WORDS: Final[int] = 2
MAX_NAME_WORDS: Final[int] = 6
_NAME_FORBIDDEN_RE: Final = re.compile(r"[0-9@]")

_logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True, repr=False)
class GroundedPerson:
    full_name: str
    role: str
    quote: str
    source_url: str
    email: str | None

    def __repr__(self) -> str:
        return "GroundedPerson()"


def _plausible_name(name: str) -> bool:
    words = name.split()
    return (
        MIN_NAME_WORDS <= len(words) <= MAX_NAME_WORDS
        and _NAME_FORBIDDEN_RE.search(name) is None
    )


def _person_email(quote: str, domain: NormalizedDomain) -> str | None:
    """The one personal email the quote itself shows on the lead's domain."""
    emails = [e for e in find_domain_emails(quote, domain) if not is_role_inbox(e)]
    return emails[0] if len(emails) == 1 else None


def ground_people(
    output: SitePeopleOutput,
    deps: SitePeopleDeps,
) -> list[GroundedPerson]:
    """
    Keep only people whose quote is verbatim in the document it cites and names
    both the person and the role. Everything else is dropped, not retried.
    """
    kept: list[GroundedPerson] = []
    names: set[str] = set()
    for person in output.people:
        if person.document_index >= len(deps.documents):
            continue
        document = deps.documents[person.document_index]
        if not document.is_first_party:
            continue
        if not quote_in_context(person.quote, document.normalized_text):
            continue
        quote = normalize_for_quote(person.quote)
        full_name = clean_quote_text(person.full_name)
        role = clean_quote_text(person.role)
        name_key = normalize_for_quote(full_name)
        role_key = normalize_for_quote(role)
        if not name_key or not role_key:
            continue
        # A heading such as "Vice-President, Inside Sales" is not a name.
        if name_key in role_key or role_key in name_key:
            continue
        if name_key not in quote or role_key not in quote:
            continue
        if not _plausible_name(full_name) or name_key in names:
            continue
        names.add(name_key)
        kept.append(
            GroundedPerson(
                full_name=full_name,
                role=role,
                quote=clean_quote_text(person.quote),
                source_url=document.url,
                email=_person_email(person.quote, deps.domain),
            )
        )
        if len(kept) >= MAX_SITE_PEOPLE:
            break
    return kept


async def _find_people(
    deps: PipelineDeps,
    domain: NormalizedDomain,
    documents: Sequence[SourceDocument],
) -> list[GroundedPerson] | None:
    """The people on these pages; None when nobody looked for them."""
    agent = deps.site_people_agent
    if agent is None:
        return None
    if await deps.budget.is_exhausted("llm"):
        _logger.info("site people skipped reason=budget")
        return None
    selected = select_documents(documents, max_documents=MAX_SITE_PEOPLE_DOCUMENTS)
    if not selected:
        return []
    people_deps = SitePeopleDeps.from_documents(domain=domain, documents=selected)
    usage = RunUsage()
    try:
        async with asyncio.timeout(SITE_PEOPLE_TIMEOUT_S), deps.llm_semaphore:
            run = await run_site_people(
                agent,
                model=deps.model,
                cfg=deps.settings.llm,
                deps=people_deps,
                usage=usage,
            )
    finally:
        # Counted even when the run failed: the requests were made.
        await deps.budget.record_llm(deps.settings.llm.model, usage)
    return ground_people(run.output, people_deps)


def _items(
    channels: Sequence[SiteContactItem], people: Sequence[GroundedPerson]
) -> list[SiteContactItem]:
    return [
        *channels,
        *(
            SiteContactItem(
                kind="person",
                source_url=p.source_url,
                full_name=p.full_name,
                role=p.role,
                quote=p.quote,
                email=p.email,
            )
            for p in people
        ),
    ]


def _channel_items(
    documents: Sequence[SourceDocument], domain: NormalizedDomain
) -> list[SiteContactItem]:
    """The company channels on the lead's own pages, not checked yet."""
    pages = [(str(d.url), d.text) for d in documents]
    return [
        SiteContactItem(kind=c.kind, source_url=c.source_url, value=c.value)
        for c in extract_channels(pages, domain)
    ]


def _checked(items: Sequence[SiteContactItem]) -> list[SiteContactItem]:
    """Drop each item the table would refuse, alone, so the rest still saves."""
    valid: list[SiteContactItem] = []
    for item in items:
        try:
            check_site_item(item)
        except InvalidSiteContactError as exc:
            _logger.warning(
                "site contact dropped kind=%s error_type=%s reason=%s",
                item.kind,
                type(exc).__name__,
                exc.reason,
            )
            continue
        valid.append(item)
    return valid


def own_phones(
    documents: Sequence[SourceDocument], domain: NormalizedDomain
) -> list[SiteContactItem]:
    """The phone rows ``capture_site_contacts`` would save for these pages."""
    return [i for i in _checked(_channel_items(documents, domain)) if i.kind == "phone"]


def _item_email(item: SiteContactItem) -> str | None:
    return item.value if item.kind == "email" else item.email


async def _save(
    deps: PipelineDeps, lead_id: uuid.UUID, items: Sequence[SiteContactItem]
) -> list[SiteContactItem]:
    """Replace the lead's website contacts; returns what was saved."""
    digests = {
        sha256_hex(email) for item in items if (email := _item_email(item)) is not None
    }
    async with session_scope(deps.session_factory) as session:
        suppressed = await ContactRepository(session).suppressed_among(digests)
        kept: list[SiteContactItem] = []
        for item in items:
            email = _item_email(item)
            if email is None or sha256_hex(email) not in suppressed:
                kept.append(item)
            elif item.kind == "person":
                # A suppressed address is never saved; the person still is.
                kept.append(
                    SiteContactItem(
                        kind="person",
                        source_url=item.source_url,
                        full_name=item.full_name,
                        role=item.role,
                        quote=item.quote,
                    )
                )
        await SiteContactRepository(session).replace(lead_id, kept)
    return kept


async def _capture(
    deps: PipelineDeps,
    lead_id: uuid.UUID,
    domain: NormalizedDomain,
    documents: Sequence[SourceDocument],
    *,
    keep_old: bool,
) -> tuple[int, int] | None:
    """Rows saved (channels, people); None when the old ones were kept."""
    # The caller passes first-party pages only; checked again all the same.
    own = [d for d in documents if normalize_domain(str(d.url)) == domain]
    if not own:
        return None if keep_old else (0, 0)

    channels = _channel_items(own, domain)

    people: list[GroundedPerson] | None = None
    try:
        people = await _find_people(deps, domain, own)
    except Exception as exc:
        _logger.warning("site people skipped error_type=%s", type(exc).__name__)

    items = _checked(_items(channels, people or []))
    if keep_old and (people is None or not items):
        return None
    saved = await _save(deps, lead_id, items)
    return (
        sum(item.kind != "person" for item in saved),
        sum(item.kind == "person" for item in saved),
    )


async def capture_site_contacts(
    deps: PipelineDeps,
    lead_id: uuid.UUID,
    domain: NormalizedDomain,
    documents: Sequence[SourceDocument],
    *,
    keep_old: bool = False,
) -> None:
    """
    Save what the lead's own pages publish. Never raises (except cancellation).

    ``keep_old`` is for a lead that has website contacts already (LG-020): they are
    replaced only when the people search worked too and something was found.
    """
    try:
        async with asyncio.timeout(SITE_CONTACTS_TIMEOUT_S):
            saved = await _capture(deps, lead_id, domain, documents, keep_old=keep_old)
    except Exception as exc:
        _logger.warning(
            "site contacts skipped lead_id=%s error_type=%s",
            lead_id,
            type(exc).__name__,
        )
        return
    if saved is None:
        _logger.info("site contacts kept lead_id=%s", lead_id)
        return
    channels, people = saved
    _logger.info(
        "site contacts saved lead_id=%s channels=%d people=%d",
        lead_id,
        channels,
        people,
    )


__all__ = [
    "SITE_CONTACTS_TIMEOUT_S",
    "SITE_PEOPLE_TIMEOUT_S",
    "GroundedPerson",
    "capture_site_contacts",
    "ground_people",
    "own_phones",
]
