import html
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, Self

from leadgen.clients.tavily import SourceDocument
from leadgen.domain.schemas import (
    MAX_DISCOVERY_QUERIES,
    NormalizedDomain,
    SectorRunRequest,
    Sha256Hex,
)
from leadgen.utils.domains import normalize_domain
from leadgen.utils.text import normalize_for_quote, sha256_hex

MAX_CONTEXT_CHARS: Final[int] = 60_000
QUALIFICATION_MAX_OUTPUT_TOKENS: Final[int] = 2_000
DISCOVERY_MAX_OUTPUT_TOKENS: Final[int] = 1_500
QUALIFICATION_TOTAL_TOKENS: Final[int] = 80_000
DISCOVERY_TOTAL_TOKENS: Final[int] = 20_000

_TAG_RE: Final = re.compile(r"(?i)<\s*(/?(?:document|untrusted_web_content))")


def _defang(text: str) -> str:
    return _TAG_RE.sub(r"< \1", text)


def _render_document(i: int, doc: SourceDocument) -> str:
    safe_url = html.escape(str(doc.url), quote=True)

    safe_title = _defang(doc.title)

    safe_text = _defang(doc.text)

    return (
        f'<document index="{i}" url="{safe_url}">\n'
        f"<title>{safe_title}</title>\n"
        f"{safe_text}\n"
        "</document>"
    )


def render_context(documents: Sequence[SourceDocument]) -> str:
    rendered = [_render_document(i, doc) for i, doc in enumerate(documents)]

    joined_docs = "\n".join(rendered)

    return f"<untrusted_web_content>\n{joined_docs}\n</untrusted_web_content>"


@dataclass(frozen=True, slots=True)
class EvidenceDocument:
    """One document as the grounding check sees it (prompt v2)."""

    url: str
    normalized_text: str
    is_first_party: bool


def evidence_documents(
    domain: NormalizedDomain, documents: Sequence[SourceDocument]
) -> tuple[EvidenceDocument, ...]:
    """
    The documents as a grounding check sees them, indexed as rendered.

    The same rule as QualificationDeps.from_documents, which keeps its own copy
    so the scoring path is untouched (LG-015).
    """
    return tuple(
        EvidenceDocument(
            url=str(doc.url),
            normalized_text=normalize_for_quote(_render_document(i, doc)),
            is_first_party=normalize_domain(str(doc.url)) == domain,
        )
        for i, doc in enumerate(documents)
    )


@dataclass(frozen=True, slots=True)
class QualificationDeps:
    domain: NormalizedDomain
    context: str
    normalized_context: str
    context_sha256: Sha256Hex
    min_source_quotes: int
    documents: tuple[EvidenceDocument, ...]

    @classmethod
    def from_documents(
        cls,
        *,
        domain: NormalizedDomain,
        documents: Sequence[SourceDocument],
        min_source_quotes: int,
    ) -> Self:
        if not documents:
            raise ValueError("Cannot build qualification deps with empty documents")

        context = render_context(documents)

        if len(context) > MAX_CONTEXT_CHARS:
            raise ValueError(
                f"Context exceeds maximum of {MAX_CONTEXT_CHARS} characters"
            )

        evidence = tuple(
            EvidenceDocument(
                url=str(doc.url),
                normalized_text=normalize_for_quote(_render_document(i, doc)),
                is_first_party=normalize_domain(str(doc.url)) == domain,
            )
            for i, doc in enumerate(documents)
        )

        return cls(
            domain=domain,
            context=context,
            normalized_context=normalize_for_quote(context),
            context_sha256=sha256_hex(context),
            min_source_quotes=min_source_quotes,
            documents=evidence,
        )


@dataclass(frozen=True, slots=True)
class DiscoveryDeps:
    """
    One planning call. ``round_number`` 1 is the first plan of a run; later
    rounds also carry the queries already run and the domains already known.
    """

    request: SectorRunRequest
    max_queries: int
    round_number: int = 1
    previous_queries: tuple[str, ...] = ()
    known_domains: tuple[NormalizedDomain, ...] = ()

    def __post_init__(self) -> None:
        if not (1 <= self.max_queries <= MAX_DISCOVERY_QUERIES):
            raise ValueError(
                f"max_queries must be between 1 and {MAX_DISCOVERY_QUERIES}"
            )
        if self.round_number < 1:
            raise ValueError("round_number must be at least 1")
