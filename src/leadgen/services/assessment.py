from collections.abc import Callable
from dataclasses import dataclass, field

from pydantic_ai.usage import RunUsage

from leadgen.agents.deps import QualificationDeps
from leadgen.agents.qualification import (
    CitedOutput,
    run_cited_qualification,
    run_qualification,
)
from leadgen.clients.tavily import SourceDocument
from leadgen.config.settings import QualificationConfig
from leadgen.domain.policies import decide_outcome, rejection_reasons
from leadgen.domain.research_schemas import ResearchRecord
from leadgen.domain.schemas import (
    MAX_QUOTE_CHARS,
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
from leadgen.services.deps import (
    PipelineDeps,
    QualifierV1,
    QualifierV2,
    QualifierV3,
    QualifierV5,
)
from leadgen.services.evidence import AssessmentFailed, Evidence, gather_evidence
from leadgen.services.evidence_store import ResearchMemory
from leadgen.services.research import ResearchTrace
from leadgen.utils.size_check import is_stated
from leadgen.utils.text import strip_legal_suffix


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
    # What the research agent did; None in pages mode (LG-020).
    record: ResearchRecord | None = field(default=None, repr=False)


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


async def judge_evidence(
    deps: PipelineDeps,
    domain: NormalizedDomain,
    evidence: Evidence,
    *,
    on_evidence: Callable[[QualificationDeps], None] | None = None,
) -> AssessmentDone:
    """Score finished evidence. Calls the scoring model and nothing else."""
    settings = deps.settings
    qdeps = QualificationDeps.from_documents(
        domain=domain,
        documents=evidence.documents,
        min_source_quotes=settings.qualification.min_source_quotes,
    )
    if on_evidence is not None:
        on_evidence(qdeps)

    stored: StoredQualification
    usage = RunUsage()
    try:
        async with deps.llm_semaphore:
            match deps.qualifier:
                case QualifierV1(agent=agent):
                    run_v1 = await run_qualification(
                        agent,
                        model=deps.model,
                        cfg=settings.llm,
                        deps=qdeps,
                        usage=usage,
                    )
                    stored = run_v1.output
                    requests, model_name = run_v1.requests, run_v1.model_name
                case QualifierV2(agent=agent_v2):
                    run_v2 = await run_cited_qualification(
                        agent_v2,
                        model=deps.model,
                        cfg=settings.llm,
                        deps=qdeps,
                        usage=usage,
                    )
                    stored = _resolve_citations(run_v2.output, qdeps)
                    requests, model_name = run_v2.requests, run_v2.model_name
                case QualifierV3(agent=agent_v3):
                    run_v3 = await run_cited_qualification(
                        agent_v3,
                        model=deps.model,
                        cfg=settings.llm,
                        deps=qdeps,
                        usage=usage,
                    )
                    stored = _resolve_citations(run_v3.output, qdeps)
                    requests, model_name = run_v3.requests, run_v3.model_name
                case QualifierV5(agent=agent_v5):
                    run_v5 = await run_cited_qualification(
                        agent_v5,
                        model=deps.model,
                        cfg=settings.llm,
                        deps=qdeps,
                        usage=usage,
                    )
                    stored = _resolve_citations(run_v5.output, qdeps)
                    requests, model_name = run_v5.requests, run_v5.model_name
    finally:
        # Counted even when the run failed: the requests were made.
        await deps.budget.record_llm(settings.llm.model, usage)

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
        site_documents=evidence.site_documents,
        linked_domains=evidence.linked_domains,
        record=evidence.record,
    )


async def assess_domain(
    deps: PipelineDeps,
    domain: NormalizedDomain,
    *,
    on_evidence: Callable[[QualificationDeps], None] | None = None,
    trace: ResearchTrace | None = None,
    memory: ResearchMemory | None = None,
) -> Assessment:
    """
    Judge one domain end to end. Reads and calls providers; never touches the
    database, so the evaluation suite can run it without writing anything.

    ``on_evidence`` is handed the evidence the model is about to see, and
    ``trace`` is filled with what research did. Only the evaluation suite uses
    them; production callers leave them unset. ``memory`` is for agent mode only.
    """
    evidence = await gather_evidence(
        deps, domain, ResearchTrace() if trace is None else trace, memory
    )
    if isinstance(evidence, AssessmentFailed):
        return evidence
    return await judge_evidence(deps, domain, evidence, on_evidence=on_evidence)


__all__ = [
    "Assessment",
    "AssessmentDone",
    "AssessmentFailed",
    "assess_domain",
    "judge_evidence",
]
