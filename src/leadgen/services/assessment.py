from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from leadgen.agents.deps import QualificationDeps
from leadgen.agents.qualification import (
    CitedOutput,
    run_cited_qualification,
    run_qualification,
)
from leadgen.clients.probe import ProbeResult
from leadgen.clients.tavily import SourceDocument
from leadgen.config.settings import QualificationConfig, ResearchConfig
from leadgen.domain.policies import decide_outcome, rejection_reasons
from leadgen.domain.schemas import (
    MAX_ERROR_MESSAGE_CHARS,
    MAX_QUOTE_CHARS,
    MAX_SOURCE_URL_CHARS,
    CheckedSize,
    CompanyQualificationV2,
    CompanyQualificationV5,
    CompanyQualificationV5Output,
    NormalizedDomain,
    QualificationResult,
    SourceQuote,
    StatedSizeCitation,
    StoredQualification,
)
from leadgen.services.compliance import match_disqualifiers
from leadgen.services.deps import (
    PipelineDeps,
    QualifierV1,
    QualifierV2,
    QualifierV3,
    QualifierV5,
)
from leadgen.services.enrichment import select_documents
from leadgen.services.identity import judge_identity
from leadgen.services.research import ResearchTrace, research_company
from leadgen.utils.domains import normalize_domain
from leadgen.utils.size_check import is_stated
from leadgen.utils.text import strip_legal_suffix, truncate
from leadgen.utils.trim import strip_gap_markers, trim_pages


@dataclass(frozen=True, slots=True)
class AssessmentFailed:
    error_type: str
    message: str


@dataclass(frozen=True, slots=True)
class AssessmentDone:
    result: QualificationResult
    agent_requests: int
    # The fetched pages on the lead's own domain, for its website contacts
    # (LG-015 B4). Nothing in the qualification reads them.
    site_documents: tuple[SourceDocument, ...] = ()
    # Domains the homepage links to, for the duplicate check only (LG-017).
    linked_domains: frozenset[NormalizedDomain] = field(
        default_factory=frozenset, repr=False
    )


type Assessment = AssessmentFailed | AssessmentDone


def _checked_size(
    citation: StatedSizeCitation | None, qdeps: QualificationDeps
) -> CheckedSize | None:
    """The size when one of the company's own pages really states it, else None."""
    if citation is None or not 0 <= citation.document_index < len(qdeps.documents):
        return None
    document = qdeps.documents[citation.document_index]
    text = citation.text.strip()
    if (
        not document.is_first_party
        # The stored form refuses a longer quote.
        or len(text) > MAX_QUOTE_CHARS
        or not is_stated(citation.count, text, document.normalized_text)
    ):
        return None
    return CheckedSize(count=citation.count, text=text, url=document.url)


def _resolve_citations(
    out: CitedOutput, qdeps: QualificationDeps
) -> CompanyQualificationV2:
    """Python, not the model, decides where each quote came from."""
    quotes = [
        SourceQuote(
            text=citation.text,
            url=qdeps.documents[citation.document_index].url,
            is_first_party=qdeps.documents[citation.document_index].is_first_party,
        )
        for citation in out.source_quotes
    ]
    stored = CompanyQualificationV2(
        company_name=out.company_name,
        estimated_tech_maturity=out.estimated_tech_maturity,
        source_quotes=quotes,
        pain_points_detected=out.pain_points_detected,
        needs_automation=out.needs_automation,
        ai_readiness_score=out.ai_readiness_score,
        personalized_pitch_angle=out.personalized_pitch_angle,
        reasoning=out.reasoning,
    )
    if not isinstance(out, CompanyQualificationV5Output):
        return stored
    return CompanyQualificationV5(
        **dict(stored),
        business_type=out.business_type,
        stated_employees=_checked_size(out.stated_employees, qdeps),
        stated_locations=_checked_size(out.stated_locations, qdeps),
        # Filled in by _with_reasons once the name is final.
        rejection_reasons=[],
    )


def _clean_company_name(q: StoredQualification) -> StoredQualification:
    cleaned = strip_legal_suffix(q.company_name)
    if cleaned == q.company_name:
        return q
    # A model copy with updates skips validation, so rebuild and revalidate.
    return type(q).model_validate(q.model_dump() | {"company_name": cleaned})


def _with_reasons(
    q: StoredQualification, cfg: QualificationConfig
) -> StoredQualification:
    """A v5 qualification remembers why it was refused; older forms cannot."""
    if not isinstance(q, CompanyQualificationV5):
        return q
    reasons = rejection_reasons(
        q,
        min_score=cfg.min_ai_readiness_score,
        require_needs_automation=cfg.require_needs_automation,
        min_source_quotes=cfg.min_source_quotes,
    )
    return type(q).model_validate(q.model_dump() | {"rejection_reasons": list(reasons)})


def _trimmed(
    documents: Sequence[SourceDocument], domain: NormalizedDomain, cfg: ResearchConfig
) -> list[SourceDocument]:
    """The documents as the model reads them; a page with nothing left is gone."""
    texts = trim_pages(
        [d.text for d in documents],
        [normalize_domain(str(d.url)) == domain for d in documents],
        head_chars=cfg.trim_head_chars,
        window_chars=cfg.trim_window_chars,
        max_chars=cfg.trim_max_chars_per_page,
    )
    return [
        d.revised(title=strip_gap_markers(d.title), text=text)
        for d, text in zip(documents, texts, strict=True)
        if text
    ]


async def assess_domain(
    deps: PipelineDeps,
    domain: NormalizedDomain,
    *,
    on_evidence: Callable[[QualificationDeps], None] | None = None,
    trace: ResearchTrace | None = None,
) -> Assessment:
    """
    Judge one domain end to end. Reads and calls providers; never touches the
    database, so the evaluation suite can run it without writing anything.

    ``on_evidence`` is handed the evidence the model is about to see, and
    ``trace`` is filled with what research did. Only the evaluation suite uses
    them; production callers leave them unset.
    """
    settings = deps.settings
    pipeline_cfg = settings.pipeline

    trace = ResearchTrace() if trace is None else trace

    probe: ProbeResult | None = None
    if deps.host_probe is not None:
        probe = await deps.host_probe.probe(domain)
        failure = judge_identity(domain, probe)
        if failure is not None:
            return AssessmentFailed(failure.error_type, failure.message)

    documents = await research_company(
        deps.search_client, domain, probe, settings.research, trace
    )

    # Whole pages: a phrase that rules a company out must not be cut away first.
    matched = match_disqualifiers(
        documents,
        lead_domain=domain,
        tokens=pipeline_cfg.disqualifier_tokens,
        min_matches=pipeline_cfg.disqualifier_min_matches,
    )
    if matched:
        message = "disqualifier tokens: " + ", ".join(matched)
        # Many long tokens could exceed what an error entry holds.
        return AssessmentFailed("ComplianceExcluded", message[:MAX_ERROR_MESSAGE_CHARS])

    # A URL the stored form cannot hold would fail validation after the LLM call.
    documents = [d for d in documents if len(str(d.url)) <= MAX_SOURCE_URL_CHARS]
    selected = select_documents(
        _trimmed(documents, domain, settings.research),
        max_documents=pipeline_cfg.enrichment_max_documents,
    )
    if not selected:
        if probe is not None and probe.kind == "unreachable":
            return AssessmentFailed(
                "SiteUnreachable", "site could not be reached and no pages were found"
            )
        return AssessmentFailed("NoEvidence", "no usable documents")
    trace.used(str(d.url) for d in selected)

    qdeps = QualificationDeps.from_documents(
        domain=domain,
        documents=selected,
        min_source_quotes=settings.qualification.min_source_quotes,
    )
    if on_evidence is not None:
        on_evidence(qdeps)

    stored: StoredQualification
    async with deps.llm_semaphore:
        match deps.qualifier:
            case QualifierV1(agent=agent):
                run_v1 = await run_qualification(
                    agent, model=deps.model, cfg=settings.llm, deps=qdeps
                )
                stored = run_v1.output
                requests, model_name = run_v1.requests, run_v1.model_name
            case QualifierV2(agent=agent_v2):
                run_v2 = await run_cited_qualification(
                    agent_v2, model=deps.model, cfg=settings.llm, deps=qdeps
                )
                stored = _resolve_citations(run_v2.output, qdeps)
                requests, model_name = run_v2.requests, run_v2.model_name
            case QualifierV3(agent=agent_v3):
                run_v3 = await run_cited_qualification(
                    agent_v3, model=deps.model, cfg=settings.llm, deps=qdeps
                )
                stored = _resolve_citations(run_v3.output, qdeps)
                requests, model_name = run_v3.requests, run_v3.model_name
            case QualifierV5(agent=agent_v5):
                run_v5 = await run_cited_qualification(
                    agent_v5, model=deps.model, cfg=settings.llm, deps=qdeps
                )
                stored = _resolve_citations(run_v5.output, qdeps)
                requests, model_name = run_v5.requests, run_v5.model_name

    await deps.budget.record("llm", requests)

    stored = _clean_company_name(stored)

    stored = _with_reasons(stored, settings.qualification)

    outcome = decide_outcome(
        stored,
        min_score=settings.qualification.min_ai_readiness_score,
        require_needs_automation=settings.qualification.require_needs_automation,
        min_source_quotes=settings.qualification.min_source_quotes,
    )

    return AssessmentDone(
        result=QualificationResult(
            qualification=stored,
            outcome=outcome,
            prompt_version=settings.qualification.prompt_version,
            model_name=model_name,
            context_sha256=qdeps.context_sha256,
        ),
        agent_requests=requests,
        # Website contacts read the pages themselves, not the trimmed evidence.
        site_documents=tuple(
            d.revised(text=truncate(d.text, settings.tavily.max_chars_per_source))
            for d in documents
            if normalize_domain(str(d.url)) == domain
        ),
        linked_domains=trace.linked_domains,
    )
