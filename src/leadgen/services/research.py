"""Find the pages that show how a company works (LG-016)."""

import asyncio
from dataclasses import dataclass, field
from urllib.parse import urldefrag

from pydantic import HttpUrl, ValidationError

from leadgen.clients.probe import ProbeResult
from leadgen.clients.tavily import MAX_PAGE_CHARS, TITLE_MAX_CHARS, SourceDocument
from leadgen.utils.html_text import Link, read_html
from leadgen.utils.text import truncate


@dataclass(frozen=True, slots=True)
class Homepage:
    document: SourceDocument = field(repr=False)
    links: tuple[Link, ...] = field(repr=False)


async def read_homepage(probe: ProbeResult | None) -> Homepage | None:
    """
    The homepage the probe already fetched, as evidence, or None.

    Only a 2xx answer counts: the text of a block page or a "not found" page
    says nothing about the company.
    """
    if (
        probe is None
        or probe.kind != "ok"
        or probe.final_url is None
        or probe.status_code is None
        or not 200 <= probe.status_code < 300
    ):
        return None
    # A megabyte of HTML takes a while to parse; keep the event loop free.
    page = await asyncio.to_thread(read_html, probe.body, probe.final_url)
    if not page.text:
        return None
    try:
        url = HttpUrl(urldefrag(probe.final_url).url)
    except ValidationError:
        return None
    return Homepage(
        document=SourceDocument(
            url=url,
            title=truncate(page.title, TITLE_MAX_CHARS),
            text=truncate(page.text, MAX_PAGE_CHARS),
            used_raw=True,
        ),
        links=page.links,
    )


__all__ = ["Homepage", "read_homepage"]
