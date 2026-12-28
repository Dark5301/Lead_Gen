"""
Record and replay what the research agent found (LG-020, snapshot schema 3).

A free-searching agent asks something else every time, so single Tavily answers
cannot be replayed. This keeps the finished evidence of each company instead. A
replay judges that evidence: no research, no network and the same
``context_sha256``. The CLI reads and writes the file; this module never touches
the filesystem, Postgres or Qdrant.
"""

import dataclasses
from collections.abc import Sequence
from datetime import datetime
from typing import Annotated, Final, Literal, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    model_validator,
)

from leadgen.agents.fact_check import FACT_CHECK_PROMPT_VERSION
from leadgen.agents.research import RESEARCH_PROMPT_VERSION
from leadgen.clients.probe import RobotsKind
from leadgen.clients.tavily import SourceDocument
from leadgen.config.settings import Settings
from leadgen.domain.errors import SnapshotMissError, UpstreamError
from leadgen.domain.research import PageType
from leadgen.domain.research_schemas import ResearchRecord
from leadgen.domain.schemas import NormalizedDomain
from leadgen.services.deps import PipelineDeps
from leadgen.services.eval_snapshot import (
    EvalSnapshot,
    RecordingProbe,
    SnapshotMergeError,
    SnapshotProbe,
)
from leadgen.services.evidence import AssessmentFailed, Evidence, gather_evidence
from leadgen.services.research import ResearchTrace
from leadgen.services.robots import RobotsVerdict

AGENT_SNAPSHOT_SCHEMA_VERSION: Final[int] = 3


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class AgentFingerprint(_Model):
    """
    How the evidence was gathered. Snapshots are combined only when this is equal.

    A replay does not compare it with the settings: finished evidence is judged as
    it is, whatever the settings of today would have found.
    """

    research_model: str
    check_model: str
    reasoning_effort: str | None
    research_prompt: str
    fact_check_prompt: str
    max_credits: int
    max_pages: int
    map_threshold: int
    map_limit: int
    map_depth: int
    probe_body_max_bytes: int
    trim_head_chars: int
    trim_window_chars: int
    trim_max_chars_per_page: int
    max_documents: int


class SnapshotRobots(_Model):
    """What the company's own robots.txt said."""

    kind: RobotsKind
    homepage: RobotsVerdict


class SnapshotCoverage(_Model):
    """What the first pass did, for the coverage table of a replay."""

    homepage_used: bool
    page_types: tuple[PageType, ...]
    map_ran: bool
    map_error: str | None
    extract_failed: int
    extract_error: str | None
    credits: int


class SnapshotEvidence(_Model):
    documents: Annotated[tuple[SourceDocument, ...], Field(min_length=1)]
    site_documents: tuple[SourceDocument, ...]
    linked_domains: tuple[NormalizedDomain, ...]


class SnapshotFailure(_Model):
    """Why the company was not judged, such as SiteRefused."""

    error_type: Annotated[str, Field(min_length=1, max_length=100)]
    message: str


class SnapshotProviderError(_Model):
    service: Literal["tavily", "embeddings", "qdrant", "llm", "contacts"]
    retryable: bool
    status_code: int | None
    error_type: Annotated[str, Field(min_length=1, max_length=100)]


class SnapshotCompany(_Model):
    domain: NormalizedDomain
    robots: SnapshotRobots
    # None when robots.txt already said no.
    probe: SnapshotProbe | None
    coverage: SnapshotCoverage
    # None when the research did not start, or a provider failed.
    record: ResearchRecord | None
    evidence: SnapshotEvidence | None = None
    failure: SnapshotFailure | None = None
    error: SnapshotProviderError | None = None

    @model_validator(mode="after")
    def exactly_one(self) -> Self:
        if [self.evidence, self.failure, self.error].count(None) != 2:
            raise ValueError("a company holds exactly one of evidence, failure, error")
        if self.evidence is not None and self.record is None:
            raise ValueError("evidence needs its research record")
        return self

    @property
    def incomplete(self) -> bool:
        """Research was cut short or a provider failed: worth recording again."""
        return self.error is not None or (
            self.record is not None and self.record.cut_short
        )


class AgentSnapshot(_Model):
    schema_version: Literal[3]
    recorded_at: AwareDatetime
    fingerprint: AgentFingerprint
    companies: list[SnapshotCompany]
    # The domains the recording run covered, in run order. None when unknown.
    selection: tuple[NormalizedDomain, ...] | None = None

    @model_validator(mode="after")
    def unique_domains(self) -> Self:
        domains = [c.domain for c in self.companies]
        if len(domains) != len(set(domains)):
            raise ValueError("duplicate company domain")
        return self


def agent_fingerprint_of(settings: Settings) -> AgentFingerprint:
    research = settings.research
    return AgentFingerprint(
        research_model=research.model or settings.llm.model,
        check_model=settings.llm.model,
        reasoning_effort=settings.llm.reasoning_effort,
        research_prompt=RESEARCH_PROMPT_VERSION,
        fact_check_prompt=FACT_CHECK_PROMPT_VERSION,
        max_credits=research.max_credits,
        max_pages=research.max_pages,
        map_threshold=research.map_threshold,
        map_limit=research.map_limit,
        map_depth=research.map_depth,
        probe_body_max_bytes=research.probe_body_max_bytes,
        trim_head_chars=research.trim_head_chars,
        trim_window_chars=research.trim_window_chars,
        trim_max_chars_per_page=research.trim_max_chars_per_page,
        max_documents=settings.pipeline.enrichment_max_documents,
    )


class _Version(BaseModel):
    model_config = ConfigDict(extra="ignore", hide_input_in_errors=True)

    schema_version: int = 0


def read_snapshot(raw: bytes) -> EvalSnapshot | AgentSnapshot:
    """A snapshot of either schema. Raises ValidationError."""
    try:
        version = _Version.model_validate_json(raw).schema_version
    except ValidationError:
        version = 0
    if version == AGENT_SNAPSHOT_SCHEMA_VERSION:
        return AgentSnapshot.model_validate_json(raw)
    return EvalSnapshot.model_validate_json(raw)


def merge_agent_snapshots(
    snapshots: Sequence[AgentSnapshot],
) -> tuple[AgentSnapshot, list[NormalizedDomain]]:
    """
    One snapshot with every company, and the companies that were replaced.

    A company in two snapshots is an error, with one exception: a research that was
    cut short, or ended in a provider error, gives way to a later snapshot. That is
    what recording it again with ``--domain`` is for.
    """
    if not snapshots:
        raise SnapshotMergeError("there are no snapshots to combine")
    first = snapshots[0]
    found: dict[str, SnapshotCompany] = {}
    replaced: list[NormalizedDomain] = []
    for number, snapshot in enumerate(snapshots, start=1):
        differing = [
            name
            for name in AgentFingerprint.model_fields
            if getattr(first.fingerprint, name) != getattr(snapshot.fingerprint, name)
        ]
        if differing:
            raise SnapshotMergeError(
                f"snapshot {number} was recorded with other settings: "
                + ", ".join(differing)
            )
        for company in snapshot.companies:
            earlier = found.get(company.domain)
            if earlier is not None:
                if not earlier.incomplete:
                    raise SnapshotMergeError(
                        f"the research of {company.domain} is in more than one "
                        f"snapshot (again in snapshot {number})"
                    )
                replaced.append(company.domain)
            found[company.domain] = company

    selection: tuple[NormalizedDomain, ...] | None = None
    if all(s.selection is not None for s in snapshots):
        selection = tuple(
            dict.fromkeys(d for s in snapshots for d in (s.selection or ()))
        )
    merged = AgentSnapshot(
        schema_version=3,
        recorded_at=max(s.recorded_at for s in snapshots),
        fingerprint=first.fingerprint,
        companies=list(found.values()),
        selection=selection,
    )
    return merged, list(dict.fromkeys(replaced))


class AgentRecorder:
    """Researches live and keeps what came of it, the latest for each company."""

    def __init__(self, deps: PipelineDeps) -> None:
        if deps.researcher is None or deps.host_probe is None:
            raise RuntimeError("recording schema 3 needs research.mode=agent")
        self._robots = deps.researcher.robots
        self._probes: dict[str, SnapshotProbe] = {}
        self._deps = dataclasses.replace(
            deps, host_probe=RecordingProbe(deps.host_probe, self._probes)
        )
        self.companies: dict[str, SnapshotCompany] = {}

    async def gather(
        self, domain: NormalizedDomain, trace: ResearchTrace
    ) -> Evidence | AssessmentFailed:
        try:
            found = await gather_evidence(self._deps, domain, trace)
        except UpstreamError as exc:
            await self._keep(
                domain,
                trace,
                error=SnapshotProviderError(
                    service=exc.service,
                    retryable=exc.retryable,
                    status_code=exc.status_code,
                    error_type=exc.error_type,
                ),
            )
            raise
        if isinstance(found, AssessmentFailed):
            await self._keep(
                domain,
                trace,
                failure=SnapshotFailure(
                    error_type=found.error_type, message=found.message
                ),
            )
        else:
            await self._keep(
                domain,
                trace,
                evidence=SnapshotEvidence(
                    documents=found.documents,
                    site_documents=found.site_documents,
                    linked_domains=tuple(sorted(found.linked_domains)),
                ),
            )
        return found

    async def _keep(
        self,
        domain: NormalizedDomain,
        trace: ResearchTrace,
        *,
        evidence: SnapshotEvidence | None = None,
        failure: SnapshotFailure | None = None,
        error: SnapshotProviderError | None = None,
    ) -> None:
        # Asked before anything else, so this answer is still remembered.
        rules = await self._robots.host(domain)
        self.companies[domain] = SnapshotCompany(
            domain=domain,
            robots=SnapshotRobots(
                kind=rules.kind, homepage=rules.verdict(f"https://{domain}/")
            ),
            probe=self._probes.get(domain),
            coverage=SnapshotCoverage(
                homepage_used=trace.homepage_used,
                page_types=trace.page_types,
                map_ran=trace.map_ran,
                map_error=trace.map_error,
                extract_failed=trace.extract_failed,
                extract_error=trace.extract_error,
                credits=trace.credits,
            ),
            record=trace.record,
            evidence=evidence,
            failure=failure,
            error=error,
        )

    def build(
        self,
        *,
        fingerprint: AgentFingerprint,
        recorded_at: datetime,
        selection: Sequence[NormalizedDomain] | None = None,
    ) -> AgentSnapshot:
        return AgentSnapshot(
            schema_version=3,
            recorded_at=recorded_at,
            fingerprint=fingerprint,
            companies=list(self.companies.values()),
            selection=None if selection is None else tuple(selection),
        )

    def counts(self) -> dict[str, int]:
        """How many companies are recorded so far, and how many can be judged."""
        return {
            "companies": len(self.companies),
            "with_evidence": sum(
                c.evidence is not None for c in self.companies.values()
            ),
        }


class AgentReplay:
    """Hands out recorded evidence; a company that is not recorded is an error."""

    def __init__(self, snapshot: AgentSnapshot) -> None:
        self._companies = {c.domain: c for c in snapshot.companies}

    def gaps(self, domains: Sequence[NormalizedDomain]) -> list[str]:
        return [f"evidence:{d}" for d in domains if d not in self._companies]

    async def gather(
        self, domain: NormalizedDomain, trace: ResearchTrace
    ) -> Evidence | AssessmentFailed:
        company = self._companies.get(domain)
        if company is None:
            raise SnapshotMissError("evidence", domain)
        coverage = company.coverage
        trace.homepage_used = coverage.homepage_used
        trace.page_types = coverage.page_types
        trace.map_ran = coverage.map_ran
        trace.map_error = coverage.map_error
        trace.extract_failed = coverage.extract_failed
        trace.extract_error = coverage.extract_error
        trace.credits = coverage.credits
        trace.record = company.record
        if company.error is not None:
            raise UpstreamError(
                service=company.error.service,
                retryable=company.error.retryable,
                status_code=company.error.status_code,
                error_type=company.error.error_type,
            )
        if company.failure is not None:
            return AssessmentFailed(company.failure.error_type, company.failure.message)
        if company.evidence is None:
            raise SnapshotMissError("evidence", domain)
        return Evidence(
            documents=company.evidence.documents,
            site_documents=company.evidence.site_documents,
            linked_domains=frozenset(company.evidence.linked_domains),
            record=company.record,
        )


__all__ = [
    "AGENT_SNAPSHOT_SCHEMA_VERSION",
    "AgentFingerprint",
    "AgentRecorder",
    "AgentReplay",
    "AgentSnapshot",
    "SnapshotCompany",
    "SnapshotCoverage",
    "SnapshotEvidence",
    "SnapshotFailure",
    "SnapshotProviderError",
    "SnapshotRobots",
    "agent_fingerprint_of",
    "merge_agent_snapshots",
    "read_snapshot",
]
