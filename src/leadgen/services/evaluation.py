"""
Opt-in evaluation of the real pipeline against operator-labelled domains.

Runs ``assess_domain`` in process and writes nothing to Postgres or Qdrant, so it
can be repeated freely. It is a pre-outreach gate, not a CI gate: it spends real
Tavily and LLM requests.
"""

import time
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from datetime import date
from functools import partial
from pathlib import Path
from typing import Annotated, Final, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)
from pydantic_ai import capture_run_messages
from pydantic_ai.messages import ModelMessage, ModelResponse

from leadgen.agents.deps import QualificationDeps
from leadgen.config.settings import ResearchConfig, Settings
from leadgen.domain.company_size import (
    MAX_EMPLOYEES,
    TARGET_MAX_EMPLOYEES,
    TARGET_MIN_EMPLOYEES,
    TOO_BIG_LOCATIONS,
)
from leadgen.domain.enums import LeadStatus
from leadgen.domain.errors import DomainError, UpstreamError
from leadgen.domain.prices import cost_dollars
from leadgen.domain.research import (
    FRICTION_PAGE_TYPES,
    PAGE_TYPES,
    PageType,
    PieceState,
    ResearchPiece,
    StopReason,
)
from leadgen.domain.research_schemas import ResearchTokens
from leadgen.domain.schemas import (
    CITED_PROMPT_VERSIONS,
    BusinessType,
    CompanyQualificationV2,
    CompanyQualificationV5,
    NormalizedDomain,
    RejectionReason,
    StoredQualification,
)
from leadgen.services.assessment import (
    Assessment,
    AssessmentDone,
    AssessmentFailed,
    assess_domain,
    judge_evidence,
)
from leadgen.services.deps import PipelineDeps
from leadgen.services.eval_rejections import (
    build_rejection_dump,
    has_output_retry,
    write_rejection_dump,
)
from leadgen.services.evidence import SITE_REFUSED, Evidence, Gather, gather_evidence
from leadgen.services.research import ResearchTrace, max_credits_per_company
from leadgen.services.research_loop import MAX_LOOP_REQUESTS
from leadgen.utils.domains import normalize_domain
from leadgen.utils.stated_size import StatedSize, stated_size
from leadgen.utils.text import strip_legal_suffix

SCHEMA_VERSION: Final[int] = 1
MIN_CASES: Final[int] = 30

type Category = Literal[
    "positive_target",
    "mid_size",
    "too_big",
    "manufacturer",
    "vendor",
    "already_automated",
    "not_a_fit",
    "parked",
    "redirect",
    "registered_agent_or_placeholder",
    "directory",
    "blog_media",
    "closed_to_us",
]
type Expected = Literal["QUALIFIED", "NOT_QUALIFIED", "FAILED"]
type IdentityError = Literal[
    "DomainRedirected", "ParkedDomain", "DomainUnresolvable", "UnsafeAddress"
]
# A site that says no, or gives no answer, to our own request (LG-020).
type ClosedError = Literal["SiteRefused", "SiteUnreachable"]
type CaseStatus = Literal["QUALIFIED", "DISQUALIFIED", "FAILED", "ERROR"]
type VerdictName = Literal["PASS", "FAIL", "INCOMPLETE"]
type CriterionId = Literal["P1", "P2", "P3", "P4", "P5", "P6", "P7", "P8", "P9"]
type AgentName = Literal["research", "checks", "scoring"]
type EvalSource = Literal["live", "record", "replay"]

CATEGORIES: Final[tuple[Category, ...]] = (
    "positive_target",
    "mid_size",
    "too_big",
    "manufacturer",
    "vendor",
    "already_automated",
    "not_a_fit",
    "parked",
    "redirect",
    "registered_agent_or_placeholder",
    "directory",
    "blog_media",
    "closed_to_us",
)

# Minimum number of cases per category.
QUOTAS: Final[Mapping[Category, int]] = {
    "positive_target": 10,
    "mid_size": 2,
    "too_big": 5,
    "manufacturer": 4,
    "vendor": 3,
    "already_automated": 2,
    "not_a_fit": 4,
    "parked": 3,
    "redirect": 3,
    "registered_agent_or_placeholder": 3,
    "directory": 4,
    "blog_media": 3,
    "closed_to_us": 0,
}

# What each category must expect: (expected, expected_error_type). closed_to_us may
# also name one of its two errors.
CATEGORY_EXPECTATION: Final[Mapping[Category, tuple[Expected, str | None]]] = {
    "positive_target": ("QUALIFIED", None),
    "mid_size": ("QUALIFIED", None),
    "too_big": ("NOT_QUALIFIED", None),
    "manufacturer": ("NOT_QUALIFIED", None),
    "vendor": ("NOT_QUALIFIED", None),
    "already_automated": ("NOT_QUALIFIED", None),
    "not_a_fit": ("NOT_QUALIFIED", None),
    "parked": ("FAILED", "ParkedDomain"),
    "redirect": ("FAILED", "DomainRedirected"),
    "registered_agent_or_placeholder": ("NOT_QUALIFIED", None),
    "directory": ("NOT_QUALIFIED", None),
    "blog_media": ("NOT_QUALIFIED", None),
    "closed_to_us": ("FAILED", None),
}
_CLOSED_ERRORS: Final[tuple[ClosedError, ...]] = ("SiteRefused", "SiteUnreachable")

# Employees a category must state: (at least, at most), None for no upper limit.
# The other categories may state a size, with any number.
SIZE_RANGES: Final[Mapping[Category, tuple[int, int | None]]] = {
    "positive_target": (TARGET_MIN_EMPLOYEES, TARGET_MAX_EMPLOYEES),
    "mid_size": (TARGET_MAX_EMPLOYEES + 1, MAX_EMPLOYEES),
    "too_big": (MAX_EMPLOYEES + 1, None),
}

IDENTITY_ERRORS: Final[frozenset[str]] = frozenset(
    {"DomainRedirected", "ParkedDomain", "DomainUnresolvable", "UnsafeAddress"}
)

# Real companies: an identity check must never fail one (P2).
_REAL_COMPANIES: Final[tuple[Category, ...]] = (
    "positive_target",
    "mid_size",
    "too_big",
    "manufacturer",
    "vendor",
    "already_automated",
    "not_a_fit",
)
# The wrong kind of company, whatever its size (P8).
_WRONG_KINDS: Final[tuple[Category, ...]] = (
    "manufacturer",
    "vendor",
    "already_automated",
)

RECALL_MIN: Final[float] = 0.70
PRECISION_MIN: Final[float] = 0.80
FIRST_PARTY_MIN: Final[float] = 0.90
# P8: QUALIFIED cases tolerated among _WRONG_KINDS together.
WRONG_KINDS_MAX: Final[int] = 1
# P9: QUALIFIED too_big cases tolerated when their size was visible.
VISIBLE_GIANTS_MAX: Final[int] = 0

# L5 amendment (LG-014-F1/S2): one answer the output validation rejects after the
# retries is tolerated per run. It stays a miss for P3 and P4 (it is never
# QUALIFIED); every other provider error still makes the verdict INCOMPLETE. Since
# S3b an error counts only when the run really asked the model to redo its answer
# to the output tool; an empty reply or a refusal does not.
GROUNDING_ERRORS_MAX: Final[int] = 1
_GROUNDING_SERVICE: Final[str] = "llm"
_GROUNDING_ERROR_TYPE: Final[str] = "UnexpectedModelBehavior"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class EvalCase(_Model):
    domain: NormalizedDomain
    category: Category
    expected: Expected
    expected_error_type: IdentityError | ClosedError | None = None
    reviewed: bool
    verified_on: date
    note: Annotated[str, Field(min_length=10, max_length=500)]
    # How big the company is, as of when, and who says so (LG-017).
    employees: Annotated[int, Field(ge=1)] | None = None
    employees_year: Annotated[int, Field(ge=2000, le=2100)] | None = None
    size_source: Annotated[str, Field(min_length=5, max_length=300)] | None = None

    @field_validator("domain", mode="before")
    @classmethod
    def normalize(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        normalized = normalize_domain(value)
        if normalized is None:
            raise ValueError("domain is not valid")
        return normalized

    @model_validator(mode="after")
    def check_expectation(self) -> Self:
        if self.category == "closed_to_us":
            if self.expected != "FAILED" or self.expected_error_type not in (
                None,
                *_CLOSED_ERRORS,
            ):
                raise ValueError(
                    "category closed_to_us must expect FAILED with "
                    + " or ".join(_CLOSED_ERRORS)
                )
            return self
        if self.expected == "FAILED" and self.expected_error_type is None:
            raise ValueError("expected FAILED requires expected_error_type")
        if self.expected != "FAILED" and self.expected_error_type is not None:
            raise ValueError("expected_error_type is only for expected FAILED")
        want = CATEGORY_EXPECTATION[self.category]
        if (self.expected, self.expected_error_type) != want:
            raise ValueError(f"category {self.category} must expect {want[0]}")
        return self

    @model_validator(mode="after")
    def check_size(self) -> Self:
        # The messages name the rule only, never the values.
        size = (self.employees, self.employees_year, self.size_source)
        if any(v is None for v in size) and any(v is not None for v in size):
            raise ValueError(
                "employees, employees_year and size_source come together or not at all"
            )
        limits = SIZE_RANGES.get(self.category)
        if limits is None:
            return self
        if self.employees is None:
            raise ValueError(
                f"category {self.category} requires employees, employees_year "
                "and size_source"
            )
        low, high = limits
        if self.employees < low or (high is not None and self.employees > high):
            allowed = f"at least {low}" if high is None else f"{low} to {high}"
            raise ValueError(f"category {self.category} needs {allowed} employees")
        return self


class EvalSet(_Model):
    schema_version: Literal[1]
    cases: Annotated[list[EvalCase], Field(validation_alias="case")]

    @model_validator(mode="after")
    def check_set(self) -> Self:
        if len(self.cases) < MIN_CASES:
            raise ValueError(f"at least {MIN_CASES} cases are required")
        seen: set[str] = set()
        for case in self.cases:
            if case.domain in seen:
                raise ValueError(f"duplicate domain {case.domain}")
            seen.add(case.domain)
        counts = {c: sum(1 for k in self.cases if k.category == c) for c in CATEGORIES}
        short = [c for c, minimum in QUOTAS.items() if counts[c] < minimum]
        if short:
            raise ValueError("category quota not met: " + ", ".join(short))
        return self

    def select(
        self, *, category: Category | None = None, limit: int | None = None
    ) -> list[EvalCase]:
        cases = [c for c in self.cases if category in (None, c.category)]
        return cases if limit is None else cases[:limit]


def load_eval_set(path: Path) -> EvalSet:
    """Parse and validate a labels file. Raises ValueError or tomllib errors."""
    with path.open("rb") as handle:
        raw = tomllib.load(handle)
    return EvalSet.model_validate(raw)


class CaseCoverage(_Model):
    """What research did for one case. Informational: no criterion reads it."""

    homepage_used: bool
    # The picked pages the model received.
    page_types: tuple[PageType, ...]
    map_ran: bool
    map_error: str | None
    extract_failed: int
    extract_error: str | None
    fallback_ran: bool
    fallback_error: str | None
    tavily_credits: int


class CoverageTotals(_Model):
    # Cases that passed the identity checks, so research ran.
    researched: int
    homepage_used: int
    # Cases with at least one quote, ordering, credit or careers page.
    friction_pages: int
    page_types: dict[PageType, int]
    map_ran: int
    fallback_ran: int
    extract_failures: int
    no_evidence: int
    site_unreachable: int
    # Estimated; a replay spends none of them.
    tavily_credits: int


class LlmUsage(_Model):
    """What the model did for one case, or for all of them. No criterion reads it."""

    # Answered requests only: one that failed or timed out reports no tokens.
    requests: int
    input_tokens: int
    # Thinking included, as it is billed.
    output_tokens: int
    thinking_tokens: int
    # Answers the output limit cut off.
    cut_off: int
    # The whole case, research included; a replay spends almost all of it waiting
    # for the model.
    seconds: float


class CaseResearch(_Model):
    """What the research agent did for one case (LG-020). No criterion reads it."""

    pieces: dict[ResearchPiece, PieceState]
    credits_used: int
    credits_at_last_fact: int | None
    stop_reason: StopReason
    # Worth recording again with --domain.
    cut_short: bool
    tokens: ResearchTokens


class AgentCost(_Model):
    """What one agent used in the whole run. Thinking is output, as it is billed."""

    agent: AgentName
    model: str
    input_tokens: int
    output_tokens: int
    # An estimate; None for a model whose price we do not know.
    dollars: float | None


class CaseOutcome(_Model):
    domain: NormalizedDomain
    category: Category
    expected: Expected
    expected_error_type: IdentityError | ClosedError | None
    reviewed: bool
    status: CaseStatus
    error_type: str | None
    score: int | None
    quotes_total: int
    quotes_first_party: int
    company_name: str | None
    # Hash of the evidence shown to the model; equal hashes mean equal evidence.
    context_sha256: str | None = None
    # True for an ERROR where the model's answer was rejected by output
    # validation after the retries (never carries a status code or a message).
    grounding_error: bool = False
    coverage: CaseCoverage | None = None
    # The largest counts the first-party pages state in plain numbers; None when
    # they state none (LG-017). Numbers only, never the text.
    visible_employees: int | None = None
    visible_locations: int | None = None
    # What prompt v5 found; None for older prompts and older reports. The sizes are
    # the checked counts only, never the quotes behind them.
    business_type: BusinessType | None = None
    stated_employees: int | None = None
    stated_locations: int | None = None
    rejection_reasons: tuple[RejectionReason, ...] | None = None
    # None for reports written before LG-018.
    llm: LlmUsage | None = None
    # None in pages mode, and when the research did not start.
    research: CaseResearch | None = None
    # Research, fact checks and scoring together; None when a price is unknown.
    dollars: float | None = None


class SnapshotRef(_Model):
    """One replayed snapshot: the path as given and the digest of its bytes."""

    path: Annotated[str, Field(min_length=1, max_length=4096)]
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


def _coverage_of(trace: ResearchTrace) -> CaseCoverage:
    return CaseCoverage(
        homepage_used=trace.homepage_used,
        page_types=trace.page_types,
        map_ran=trace.map_ran,
        map_error=trace.map_error,
        extract_failed=trace.extract_failed,
        extract_error=trace.extract_error,
        fallback_ran=trace.fallback_ran,
        fallback_error=trace.fallback_error,
        tavily_credits=trace.credits,
    )


def _research_of(trace: ResearchTrace) -> CaseResearch | None:
    record = trace.record
    if record is None:
        return None
    return CaseResearch(
        pieces={piece: found.state for piece, found in record.pieces.items()},
        credits_used=record.credits_used,
        credits_at_last_fact=record.credits_at_last_fact,
        stop_reason=record.stop_reason,
        cut_short=record.cut_short,
        tokens=record.tokens,
    )


def _sum_or_none(amounts: Sequence[float | None]) -> float | None:
    known = [amount for amount in amounts if amount is not None]
    return sum(known) if len(known) == len(amounts) else None


def agent_costs(outcomes: Sequence[CaseOutcome], scoring_model: str) -> list[AgentCost]:
    """
    Tokens and estimated dollars per agent and model.

    For a replay the research figures are those of the recording: it spent them once.
    """
    used: dict[tuple[AgentName, str], list[int]] = {}

    def add(agent: AgentName, model: str, read: int, written: int) -> None:
        total = used.setdefault((agent, model), [0, 0])
        total[0] += read
        total[1] += written

    for outcome in outcomes:
        if outcome.research is not None:
            tokens = outcome.research.tokens
            research, checks = tokens.research, tokens.checks
            add("research", research.model, research.input, research.output)
            add("checks", checks.model, checks.input, checks.output)
    for outcome in outcomes:
        if outcome.llm is not None:
            add(
                "scoring",
                scoring_model,
                outcome.llm.input_tokens,
                outcome.llm.output_tokens,
            )
    return [
        AgentCost(
            agent=agent,
            model=model,
            input_tokens=read,
            output_tokens=written,
            dollars=cost_dollars(model, input_tokens=read, output_tokens=written),
        )
        for (agent, model), (read, written) in used.items()
    ]


def _llm_usage(messages: Iterable[ModelMessage], seconds: float) -> LlmUsage:
    """Counted from the conversation, so a case that failed is counted too."""
    answers = [m for m in messages if isinstance(m, ModelResponse)]
    return LlmUsage(
        requests=len(answers),
        input_tokens=sum(a.usage.input_tokens for a in answers),
        output_tokens=sum(a.usage.output_tokens for a in answers),
        thinking_tokens=sum(
            a.usage.details.get("reasoning_tokens", 0) for a in answers
        ),
        cut_off=sum(a.finish_reason == "length" for a in answers),
        seconds=round(seconds, 1),
    )


def llm_totals(outcomes: Sequence[CaseOutcome]) -> LlmUsage:
    cases = [o.llm for o in outcomes if o.llm is not None]
    return LlmUsage(
        requests=sum(c.requests for c in cases),
        input_tokens=sum(c.input_tokens for c in cases),
        output_tokens=sum(c.output_tokens for c in cases),
        thinking_tokens=sum(c.thinking_tokens for c in cases),
        cut_off=sum(c.cut_off for c in cases),
        seconds=round(sum(c.seconds for c in cases), 1),
    )


def llm_line(report: EvalReport) -> str:
    """The LLM totals of a run in one line."""
    total = report.llm or llm_totals(report.outcomes)
    return (
        f"llm: requests={total.requests} input_tokens={total.input_tokens} "
        f"output_tokens={total.output_tokens} "
        f"thinking_tokens={total.thinking_tokens} cut_off={total.cut_off} "
        f"seconds={total.seconds:.0f}"
    )


def coverage_totals(outcomes: Sequence[CaseOutcome]) -> CoverageTotals:
    cases = [
        o.coverage
        for o in outcomes
        if o.coverage is not None and o.error_type not in IDENTITY_ERRORS
    ]
    errors = [o.error_type for o in outcomes]
    return CoverageTotals(
        researched=len(cases),
        homepage_used=sum(c.homepage_used for c in cases),
        friction_pages=sum(
            any(t in FRICTION_PAGE_TYPES for t in c.page_types) for c in cases
        ),
        page_types={t: sum(t in c.page_types for c in cases) for t in PAGE_TYPES},
        map_ran=sum(c.map_ran for c in cases),
        fallback_ran=sum(c.fallback_ran for c in cases),
        extract_failures=sum(c.extract_failed for c in cases),
        no_evidence=errors.count("NoEvidence"),
        site_unreachable=errors.count("SiteUnreachable"),
        tavily_credits=sum(c.tavily_credits for c in cases),
    )


class EvalReport(_Model):
    prompt_version: str
    cases_planned: int
    # True for any selection narrower than the whole labels file, and always for
    # --domain. A filtered run is never scored (selection=filtered).
    filtered: bool
    outcomes: list[CaseOutcome]
    # Estimated; a replay spends none of them.
    tavily_credits: int
    # Of the cases that got a verdict; ``llm`` counts the failed ones too.
    llm_requests: int
    aborted: str | None = None
    source: EvalSource = "live"
    llm_model: str | None = None
    reasoning_effort: str | None = None
    # The digest when exactly one snapshot was replayed; None for several.
    snapshot_sha256: str | None = None
    # Every replayed snapshot, in the order given.
    snapshots: list[SnapshotRef] = Field(default_factory=list)
    # The domains of a filtered run, in labels-file order.
    selected_domains: list[NormalizedDomain] | None = None
    coverage: CoverageTotals | None = None
    # Totals over the cases; None for reports written before LG-018.
    llm: LlmUsage | None = None
    # The three below are empty and "pages" for reports written before LG-020.
    research_mode: Literal["pages", "agent"] = "pages"
    # Sites that do not let us read them. In P3 they are misses like any other.
    site_refused: list[NormalizedDomain] = Field(default_factory=list)
    costs: list[AgentCost] = Field(default_factory=list)


class Criterion(_Model):
    id: CriterionId
    passed: bool
    detail: str


class EvalVerdict(_Model):
    verdict: VerdictName
    criteria: list[Criterion]
    reasons: list[str]
    # What the verdict tolerated: visible, but it does not stop a PASS.
    notes: list[str] = Field(default_factory=list)


def max_credits_per_case(cfg: ResearchConfig) -> int:
    """The most Tavily credits the research of one company can cost."""
    if cfg.mode == "agent":
        return cfg.max_credits
    return max_credits_per_company(cfg)


def max_requests_per_case(settings: Settings) -> int:
    """The most model requests one company can take."""
    scoring = 1 + settings.llm.agent_retries
    if settings.research.mode == "agent":
        return scoring + MAX_LOOP_REQUESTS
    return scoring


def _quote_counts(done: AssessmentDone) -> tuple[int, int]:
    q = done.result.qualification
    if isinstance(q, CompanyQualificationV2):
        return len(q.source_quotes), sum(s.is_first_party for s in q.source_quotes)
    return len(q.source_quotes), 0


def _is_grounding_error(exc: DomainError, messages: Sequence[ModelMessage]) -> bool:
    return (
        isinstance(exc, UpstreamError)
        and exc.service == _GROUNDING_SERVICE
        and exc.error_type == _GROUNDING_ERROR_TYPE
        and has_output_retry(messages)
    )


async def _assess_case(
    deps: PipelineDeps,
    domain: NormalizedDomain,
    trace: ResearchTrace,
    gather: Gather | None,
) -> tuple[Assessment | DomainError, list[ModelMessage], QualificationDeps | None]:
    """
    Run one case and keep the conversation with the scoring model.

    Only the first agent run inside the capture is kept, so the research agent runs
    before it; that agent reports its tokens in its own record.
    """
    found: Evidence | None = None
    if gather is not None:
        try:
            gathered = await gather(domain, trace)
        except DomainError as exc:
            return exc, [], None
        if isinstance(gathered, AssessmentFailed):
            return gathered, [], None
        found = gathered
    evidence: list[QualificationDeps] = []
    with capture_run_messages() as messages:
        try:
            result: Assessment | DomainError
            if found is None:
                result = await assess_domain(
                    deps, domain, on_evidence=evidence.append, trace=trace
                )
            else:
                result = await judge_evidence(
                    deps, domain, found, on_evidence=evidence.append
                )
        except DomainError as exc:
            result = exc
    return result, list(messages), (evidence[0] if evidence else None)


def _visible_size(evidence: QualificationDeps | None) -> StatedSize:
    """What the model could read about the size on the company's own pages."""
    documents = () if evidence is None else evidence.documents
    return stated_size(d.normalized_text for d in documents if d.is_first_party)


def _v5_fields(q: StoredQualification) -> dict[str, object]:
    if not isinstance(q, CompanyQualificationV5):
        return {}
    employees, locations = q.stated_employees, q.stated_locations
    return {
        "business_type": q.business_type,
        "stated_employees": None if employees is None else employees.count,
        "stated_locations": None if locations is None else locations.count,
        "rejection_reasons": q.rejection_reasons,
    }


def _outcome_of(
    case: EvalCase,
    status: CaseStatus,
    trace: ResearchTrace,
    size: StatedSize,
    llm: LlmUsage,
    scoring_model: str,
    **fields: object,
) -> CaseOutcome:
    research = _research_of(trace)
    outcome = CaseOutcome.model_validate(
        {
            "domain": case.domain,
            "category": case.category,
            "expected": case.expected,
            "expected_error_type": case.expected_error_type,
            "reviewed": case.reviewed,
            "status": status,
            "error_type": None,
            "score": None,
            "quotes_total": 0,
            "quotes_first_party": 0,
            "company_name": None,
            "coverage": _coverage_of(trace),
            "visible_employees": size.employees,
            "visible_locations": size.locations,
            "llm": llm,
            "research": research,
        }
        | fields
    )
    costs = agent_costs([outcome], scoring_model)
    return outcome.model_validate(
        dict(outcome) | {"dollars": _sum_or_none([c.dollars for c in costs])}
    )


async def run_eval(
    deps: PipelineDeps,
    cases: Sequence[EvalCase],
    *,
    filtered: bool = False,
    source: EvalSource = "live",
    snapshot_sha256: str | None = None,
    snapshots: Sequence[SnapshotRef] = (),
    selected_domains: Sequence[NormalizedDomain] | None = None,
    dump_dir: Path | None = None,
    gather: Gather | None = None,
) -> EvalReport:
    """
    Assess every case in order. Never touches the database.

    With ``dump_dir``, each case that ends as a grounding error also gets
    ``<domain>.json`` there (the submitted quotes next to the checked text). The
    dump never enters the report.

    ``gather`` replaces the research of ``agent`` mode, to record it or to replay it.
    """
    settings = deps.settings
    if gather is None and settings.research.mode == "agent":
        gather = partial(gather_evidence, deps)
    scoring_model = settings.llm.model
    max_credits = max_credits_per_case(settings.research) * len(cases)
    max_requests = max_requests_per_case(settings) * len(cases)

    outcomes: list[CaseOutcome] = []
    credits = 0
    requests = 0
    aborted: str | None = None

    for case in cases:
        trace = ResearchTrace()
        started = time.monotonic()
        result, messages, evidence = await _assess_case(
            deps, case.domain, trace, gather
        )
        llm = _llm_usage(messages, time.monotonic() - started)
        credits += trace.credits
        requests += trace.agent_requests
        size = _visible_size(evidence)
        if isinstance(result, DomainError):
            # A provider failure says nothing about the domain; it is reported
            # as ERROR and keeps the verdict from passing.
            grounding = _is_grounding_error(result, messages)
            if grounding and dump_dir is not None and evidence is not None:
                write_rejection_dump(
                    dump_dir,
                    case.domain,
                    build_rejection_dump(case.domain, messages, evidence),
                )
            outcomes.append(
                _outcome_of(
                    case,
                    "ERROR",
                    trace,
                    size,
                    llm,
                    scoring_model,
                    error_type=type(result).__name__,
                    grounding_error=grounding,
                )
            )
        else:
            assessment = result
            if isinstance(assessment, AssessmentFailed):
                outcomes.append(
                    _outcome_of(
                        case,
                        "FAILED",
                        trace,
                        size,
                        llm,
                        scoring_model,
                        error_type=assessment.error_type,
                    )
                )
            else:
                requests += assessment.agent_requests
                total, first_party = _quote_counts(assessment)
                q = assessment.result.qualification
                status: CaseStatus = (
                    "QUALIFIED"
                    if assessment.result.outcome is LeadStatus.QUALIFIED
                    else "DISQUALIFIED"
                )
                outcomes.append(
                    _outcome_of(
                        case,
                        status,
                        trace,
                        size,
                        llm,
                        scoring_model,
                        score=q.ai_readiness_score,
                        quotes_total=total,
                        quotes_first_party=first_party,
                        company_name=q.company_name,
                        context_sha256=assessment.result.context_sha256,
                        **_v5_fields(q),
                    )
                )

        if credits > max_credits:
            aborted = f"tavily credits {credits} exceed {max_credits}"
        elif requests > max_requests:
            aborted = f"llm requests {requests} exceed {max_requests}"
        if aborted is not None:
            break

    return EvalReport(
        prompt_version=settings.qualification.prompt_version,
        cases_planned=len(cases),
        filtered=filtered,
        outcomes=outcomes,
        tavily_credits=credits,
        llm_requests=requests,
        aborted=aborted,
        source=source,
        llm_model=settings.llm.model,
        reasoning_effort=settings.llm.reasoning_effort,
        snapshot_sha256=snapshot_sha256,
        snapshots=list(snapshots),
        selected_domains=None if selected_domains is None else list(selected_domains),
        coverage=coverage_totals(outcomes),
        llm=llm_totals(outcomes),
        research_mode=settings.research.mode,
        site_refused=[o.domain for o in outcomes if o.error_type == SITE_REFUSED],
        costs=agent_costs(outcomes, scoring_model),
    )


def _size_text(outcome: CaseOutcome) -> str:
    parts = [
        f"{label} {number}"
        for label, number in (
            ("emp", outcome.visible_employees),
            ("loc", outcome.visible_locations),
        )
        if number is not None
    ]
    return ", ".join(parts) or "-"


def coverage_lines(report: EvalReport) -> list[str]:
    """The coverage of a run as a short table, one line per case, then totals."""
    rows = [
        (
            "domain",
            "home",
            "map",
            "search",
            "failed",
            "pages",
            "size",
            "result",
            "reasons",
        )
    ]
    for outcome in report.outcomes:
        case = outcome.coverage
        if case is None:
            continue
        rows.append(
            (
                outcome.domain,
                "yes" if case.homepage_used else "-",
                case.map_error or ("yes" if case.map_ran else "-"),
                case.fallback_error or ("yes" if case.fallback_ran else "-"),
                case.extract_error or str(case.extract_failed or "-"),
                ",".join(case.page_types) or "-",
                _size_text(outcome),
                outcome.error_type or outcome.status,
                ",".join(outcome.rejection_reasons or ()) or "-",
            )
        )
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    lines = ["research coverage:"]
    lines += [
        "  " + "  ".join(c.ljust(w) for c, w in zip(row, widths, strict=True)).rstrip()
        for row in rows
    ]
    total = report.coverage
    if total is not None:
        by_type = " ".join(f"{t}={n}" for t, n in total.page_types.items())
        lines += [
            f"  researched={total.researched} homepage={total.homepage_used} "
            f"friction_pages={total.friction_pages} map={total.map_ran} "
            f"search={total.fallback_ran} extract_failures={total.extract_failures}",
            f"  pages: {by_type}",
            f"  NoEvidence={total.no_evidence} "
            f"SiteUnreachable={total.site_unreachable} "
            f"tavily_credits~{total.tavily_credits}",
        ]
    return lines


def _dollars(amount: float | None) -> str:
    return "unknown" if amount is None else f"${amount:.2f}"


def research_lines(report: EvalReport) -> list[str]:
    """What the research agent did and cost, one line per case. Empty in pages mode."""
    if report.research_mode != "agent":
        return []
    lines = ["research agent:"]
    for outcome in report.outcomes:
        case = outcome.research
        if case is None:
            continue
        found = sum(state != "not_found" for state in case.pieces.values())
        last = case.credits_at_last_fact
        lines.append(
            f"  {outcome.domain} found={found}/{len(case.pieces)} "
            f"credits={case.credits_used} "
            f"last_fact_at={'-' if last is None else last} "
            f"stop={case.stop_reason} "
            f"research={case.tokens.research.input}/{case.tokens.research.output} "
            f"checks={case.tokens.checks.input}/{case.tokens.checks.output} "
            f"cost~{_dollars(outcome.dollars)}"
        )
    cut_short = [
        f"{o.domain} ({o.research.stop_reason})"
        for o in report.outcomes
        if o.research is not None and o.research.cut_short
    ]
    lines.append(
        f"  cut short, record again with --domain: {len(cut_short)}{_named(cut_short)}"
    )
    lines.append(
        f"  site refused: {len(report.site_refused)}{_named(report.site_refused)}"
    )
    lines += [
        f"  {cost.agent} {cost.model}: input_tokens={cost.input_tokens} "
        f"output_tokens={cost.output_tokens} cost~{_dollars(cost.dollars)}"
        for cost in report.costs
    ]
    total = _sum_or_none([cost.dollars for cost in report.costs])
    lines.append(f"  estimated cost of the run: {_dollars(total)}")
    return lines


def _ratio(numerator: int, denominator: int) -> float:
    return numerator / denominator if denominator else 0.0


def _of(outcomes: Iterable[CaseOutcome], *categories: Category) -> list[CaseOutcome]:
    return [o for o in outcomes if o.category in categories]


def _is_visibly_too_big(outcome: CaseOutcome) -> bool:
    """Whether the pages the model read state a size over the limit."""
    employees, locations = outcome.visible_employees, outcome.visible_locations
    return (employees is not None and employees > MAX_EMPLOYEES) or (
        locations is not None and locations >= TOO_BIG_LOCATIONS
    )


def _named(domains: Sequence[str]) -> str:
    return f": {', '.join(domains)}" if domains else ""


def score(report: EvalReport) -> EvalVerdict:
    """Apply P1-P9 to the reviewed cases. Pure."""
    if report.filtered:
        # A partial selection can never be an L5 verdict (LG-014-F1/S3).
        return EvalVerdict(
            verdict="INCOMPLETE",
            criteria=[],
            reasons=["filtered selection: not scored"],
        )
    # We may not read a closed_to_us site, so no criterion says anything about it.
    reviewed = [
        o for o in report.outcomes if o.reviewed and o.category != "closed_to_us"
    ]
    criteria: list[Criterion] = []

    def add(cid: CriterionId, passed: bool, detail: str) -> None:
        criteria.append(Criterion(id=cid, passed=passed, detail=detail))

    # P1: parked and redirect cases fail with the expected error.
    identity_cases = _of(reviewed, "parked", "redirect")
    wrong = [
        o.domain
        for o in identity_cases
        if not (o.status == "FAILED" and o.error_type == o.expected_error_type)
    ]
    add(
        "P1",
        bool(identity_cases) and not wrong,
        f"{len(identity_cases) - len(wrong)}/{len(identity_cases)} correct"
        + (f"; wrong: {', '.join(wrong)}" if wrong else ""),
    )

    # P2: a real company must never be failed by an identity check.
    real_companies = _of(reviewed, *_REAL_COMPANIES)
    false_identity = [
        o.domain
        for o in real_companies
        if o.status == "FAILED" and o.error_type in IDENTITY_ERRORS
    ]
    add(
        "P2",
        bool(real_companies) and not false_identity,
        f"{len(false_identity)} identity failures"
        + (f": {', '.join(false_identity)}" if false_identity else ""),
    )

    positives = _of(reviewed, "positive_target")
    qualified = [o for o in reviewed if o.status == "QUALIFIED"]
    qualified_positive = [o for o in qualified if o.category == "positive_target"]

    recall = _ratio(len(qualified_positive), len(positives))
    add(
        "P3",
        bool(positives) and recall >= RECALL_MIN,
        f"recall {recall:.2f} ({len(qualified_positive)}/{len(positives)}) "
        f"needs >= {RECALL_MIN:.2f}",
    )

    # P4 leaves out companies that are nearly the target (mid_size) and giants
    # whose pages state no size over the limit: the scoring could not have known.
    giants = _of(qualified, "too_big")
    visible_giants = [o.domain for o in giants if _is_visibly_too_big(o)]
    excused = [o.domain for o in giants if not _is_visibly_too_big(o)]
    judged = [
        o for o in qualified if o.category != "mid_size" and o.domain not in excused
    ]
    precision = _ratio(len(qualified_positive), len(judged))
    add(
        "P4",
        bool(judged) and precision >= PRECISION_MIN,
        f"precision {precision:.2f} ({len(qualified_positive)}/{len(judged)}) "
        f"needs >= {PRECISION_MIN:.2f}",
    )

    leaked = [
        o.domain
        for o in qualified
        if o.category in ("directory", "registered_agent_or_placeholder", "blog_media")
    ]
    add(
        "P5",
        not leaked,
        f"{len(leaked)} unwanted QUALIFIED"
        + (f": {', '.join(leaked)}" if leaked else ""),
    )

    total_quotes = sum(o.quotes_total for o in qualified)
    first_party_quotes = sum(o.quotes_first_party for o in qualified)
    share = _ratio(first_party_quotes, total_quotes)
    add(
        "P6",
        report.prompt_version in CITED_PROMPT_VERSIONS
        and total_quotes > 0
        and share >= FIRST_PARTY_MIN,
        f"first-party share {share:.2f} ({first_party_quotes}/{total_quotes}) "
        f"needs >= {FIRST_PARTY_MIN:.2f} with a cited prompt "
        f"({'/'.join(sorted(CITED_PROMPT_VERSIONS))}) "
        f"(ran {report.prompt_version})",
    )

    unclean = [
        o.domain
        for o in reviewed
        if o.company_name is not None
        and strip_legal_suffix(o.company_name) != o.company_name
    ]
    add(
        "P7",
        not unclean,
        f"{len(unclean)} company names keep a legal suffix"
        + (f": {', '.join(unclean)}" if unclean else ""),
    )

    wrong_kinds = [o.domain for o in _of(qualified, *_WRONG_KINDS)]
    add(
        "P8",
        bool(_of(reviewed, *_WRONG_KINDS)) and len(wrong_kinds) <= WRONG_KINDS_MAX,
        f"{len(wrong_kinds)} QUALIFIED of the wrong kind (at most {WRONG_KINDS_MAX})"
        + _named(wrong_kinds),
    )

    add(
        "P9",
        bool(_of(reviewed, "too_big")) and len(visible_giants) <= VISIBLE_GIANTS_MAX,
        f"{len(visible_giants)} QUALIFIED too_big with a visible size"
        + _named(visible_giants),
    )

    reasons: list[str] = []
    unreviewed = sum(1 for o in report.outcomes if not o.reviewed)
    if unreviewed:
        reasons.append(f"{unreviewed} unreviewed cases")
    errored = [o for o in report.outcomes if o.status == "ERROR"]
    grounding = [o for o in errored if o.grounding_error]
    other_errors = len(errored) - len(grounding)
    if other_errors:
        reasons.append(f"{other_errors} cases ended in a provider error")
    notes: list[str] = []
    if len(grounding) > GROUNDING_ERRORS_MAX:
        reasons.append(
            f"{len(grounding)} cases failed output grounding "
            f"(at most {GROUNDING_ERRORS_MAX} allowed)"
        )
    elif grounding:
        notes.append(
            f"{len(grounding)} grounding error allowed "
            f"(at most {GROUNDING_ERRORS_MAX}), counted as not qualified: "
            + ", ".join(o.domain for o in grounding)
        )
    if excused:
        notes.append(
            f"{len(excused)} too_big QUALIFIED but excused, "
            "no page states a size over the limit" + _named(excused)
        )
    missed = [
        f"{o.domain} ({o.status})"
        for o in _of(reviewed, "mid_size")
        if o.status != "QUALIFIED"
    ]
    if missed:
        notes.append(f"{len(missed)} mid_size not QUALIFIED" + _named(missed))
    closed = [
        f"{o.domain} ({o.error_type or o.status})"
        for o in _of(report.outcomes, "closed_to_us")
    ]
    if closed:
        notes.append(f"{len(closed)} closed_to_us, in no criterion" + _named(closed))
    if report.site_refused:
        notes.append(
            f"{len(report.site_refused)} refused us" + _named(report.site_refused)
        )
    if report.aborted is not None:
        reasons.append(f"aborted: {report.aborted}")
    if len(report.outcomes) < report.cases_planned:
        reasons.append(f"ran {len(report.outcomes)} of {report.cases_planned} cases")

    verdict: VerdictName
    if reasons:
        verdict = "INCOMPLETE"
    elif all(c.passed for c in criteria):
        verdict = "PASS"
    else:
        verdict = "FAIL"
    return EvalVerdict(verdict=verdict, criteria=criteria, reasons=reasons, notes=notes)


__all__ = [
    "CATEGORIES",
    "CATEGORY_EXPECTATION",
    "GROUNDING_ERRORS_MAX",
    "IDENTITY_ERRORS",
    "MIN_CASES",
    "QUOTAS",
    "SIZE_RANGES",
    "VISIBLE_GIANTS_MAX",
    "WRONG_KINDS_MAX",
    "AgentCost",
    "CaseCoverage",
    "CaseOutcome",
    "CaseResearch",
    "CoverageTotals",
    "Criterion",
    "EvalCase",
    "EvalReport",
    "EvalSet",
    "EvalSource",
    "EvalVerdict",
    "LlmUsage",
    "SnapshotRef",
    "agent_costs",
    "coverage_lines",
    "coverage_totals",
    "llm_line",
    "llm_totals",
    "load_eval_set",
    "max_credits_per_case",
    "max_requests_per_case",
    "research_lines",
    "run_eval",
    "score",
]
