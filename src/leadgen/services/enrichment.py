import asyncio
from collections.abc import Sequence
from typing import Final

from leadgen.agents.deps import MAX_CONTEXT_CHARS, render_context
from leadgen.clients.tavily import SearchResult, SourceDocument
from leadgen.domain.errors import UpstreamError
from leadgen.domain.schemas import NormalizedDomain
from leadgen.services.deps import SearchClient
from leadgen.utils.text import truncate

ENRICHMENT_QUERIES: Final[tuple[tuple[str, bool], ...]] = (
    ("{domain} company overview services operations", True),
    ("{domain} request a quote order customer service catalog", True),
    ("{domain} careers jobs hiring operations", False),
)


async def gather_documents(
    search_client: SearchClient,
    domain: NormalizedDomain,
    *,
    queries: int,
    max_chars: int,
) -> tuple[list[SourceDocument], int]:
    if not 1 <= queries <= len(ENRICHMENT_QUERIES):
        raise ValueError(f"queries must be between 1 and {len(ENRICHMENT_QUERIES)}")

    templates = ENRICHMENT_QUERIES[:queries]
    results = await asyncio.gather(
        *(
            search_client.search(
                template.format(domain=domain),
                depth="advanced",
                raw=True,
                include_domains=(domain,) if site_only else (),
            )
            for template, site_only in templates
        ),
        return_exceptions=True,
    )

    succeeded: list[SearchResult] = []
    first_error: UpstreamError | None = None
    searches_failed = 0

    for result in results:
        if isinstance(result, BaseException):
            if not isinstance(result, UpstreamError):
                raise result
            if first_error is None:
                first_error = result
            searches_failed += 1
        else:
            succeeded.append(result)

    if not succeeded and first_error is not None:
        raise first_error

    documents: list[SourceDocument] = []
    seen_urls: set[str] = set()

    for result in succeeded:
        for doc in result.documents:
            url = str(doc.url)
            if url in seen_urls:
                continue
            seen_urls.add(url)
            documents.append(doc.revised(text=truncate(doc.text, max_chars)))

    return documents, searches_failed


def select_documents(
    documents: Sequence[SourceDocument],
    *,
    max_documents: int,
) -> list[SourceDocument]:
    if max_documents <= 0:
        return []

    selected: list[SourceDocument] = []
    for doc in documents:
        if len(render_context([*selected, doc])) <= MAX_CONTEXT_CHARS:
            selected.append(doc)
            if len(selected) >= max_documents:
                break

    return selected
