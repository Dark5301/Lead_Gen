"""LG-016 B3: which calls company research makes, and what it returns."""

import logging
from collections.abc import Sequence
from typing import Any, cast

import pytest
from pydantic import HttpUrl, SecretStr

from leadgen.agents.deps import QualificationDeps
from leadgen.clients.probe import ProbeKind, ProbeResult
from leadgen.clients.tavily import SourceDocument
from leadgen.config.settings import (
    EmbeddingConfig,
    LLMConfig,
    PipelineConfig,
    PostgresConfig,
    QdrantConfig,
    RedisConfig,
    ResearchConfig,
    Settings,
    TavilyConfig,
)
from leadgen.domain.errors import UpstreamError
from leadgen.domain.schemas import NormalizedDomain
from leadgen.services.assessment import (
    AssessmentDone,
    AssessmentFailed,
    assess_domain,
)
from leadgen.services.deps import PipelineDeps
from leadgen.services.research import ResearchTrace, research_company
from leadgen.utils.text import GAP_MARKER
from tests.support.pipeline import (
    FakeSite,
    QualifyModel,
    SessionFactory,
    document,
    make_deps,
)

_QUOTE = "Fax your purchase order to our order desk."
_NAV = {
    "/rfq": "Request a Quote",
    "/contact": "Contact",
    "/about": "About SENTINEL-LABEL",
}
_PAGES = {
    "https://acme.com/rfq": _QUOTE,
    "https://acme.com/contact": "Call us.",
    "https://acme.com/about": "Since 1950.",
}


def _home(links: dict[str, str] | None = None, *, status: int = 200) -> ProbeResult:
    anchors = "".join(
        f'<a href="{href}">{label}</a>'
        for href, label in (_NAV if links is None else links).items()
    )
    return ProbeResult(
        kind="ok",
        final_domain=None,
        status_code=status,
        body=f"<title>Acme</title><p>SENTINEL-TEXT</p>{anchors}",
        hops=0,
        final_url="https://acme.com/",
    )


def _no_page(kind: ProbeKind = "unreachable") -> ProbeResult:
    return ProbeResult(kind=kind, final_domain=None, status_code=None, body="", hops=0)


def _error(error_type: str, *, retryable: bool = False) -> UpstreamError:
    return UpstreamError(
        service="tavily",
        retryable=retryable,
        status_code=None,
        error_type=error_type,
    )


async def _research(
    site: FakeSite, probe: ProbeResult | None, **cfg: Any
) -> tuple[list[SourceDocument], ResearchTrace]:
    trace = ResearchTrace()
    documents = await research_company(
        site, "acme.com", probe, ResearchConfig(**cfg), trace
    )
    return documents, trace


def _urls(documents: Sequence[SourceDocument]) -> list[str]:
    return [str(d.url) for d in documents]


# --- the calls --------------------------------------------------------------------


async def test_a_homepage_with_enough_links_needs_one_extract() -> None:
    site = FakeSite(pages=_PAGES)

    documents, trace = await _research(site, _home())

    assert site.calls == [("extract", list(_PAGES))]
    assert _urls(documents) == ["https://acme.com/", *_PAGES]
    # Extract gives no titles; the link that led to the page is its title.
    assert [d.title for d in documents] == [
        "Acme",
        "Request a Quote",
        "Contact",
        "About SENTINEL-LABEL",
    ]
    assert (trace.map_ran, trace.fallback_ran, trace.credits) == (False, False, 1)


async def test_map_fills_the_missing_types() -> None:
    site = FakeSite(
        mapped=["https://acme.com/contact-us", "https://acme.com/rfq"],
        pages=_PAGES,
    )

    documents, trace = await _research(site, _home({"/contact": "Contact"}))

    assert site.asked() == ["map", "extract"]
    asked = site.calls[0][1]
    assert asked["url"] == "https://acme.com/"
    assert asked["select_domains"] == (r"^(.+\.)?acme\.com$",)
    assert (asked["max_depth"], asked["limit"]) == (2, 30)
    assert asked["allow_external"] is False
    assert asked["exclude_paths"]
    # The homepage's own contact link is kept; Map only adds the quote page.
    assert site.calls[1][1] == ["https://acme.com/rfq", "https://acme.com/contact"]
    assert [d.title for d in documents] == ["Acme", "", "Contact"]
    assert (trace.map_ran, trace.credits) == (True, 2)


@pytest.mark.parametrize(
    "probe",
    [None, _no_page(), _home(status=403), _home(status=404)],
    ids=["no-probe", "unreachable", "403", "404"],
)
async def test_without_a_usable_homepage_map_finds_the_pages(
    probe: ProbeResult | None,
) -> None:
    site = FakeSite(mapped=list(_PAGES), pages=_PAGES)

    documents, _ = await _research(site, probe)

    assert site.asked() == ["map", "extract"]
    assert _urls(documents) == list(_PAGES)


async def test_one_fallback_search_when_the_site_gives_too_little() -> None:
    site = FakeSite(
        found=[
            document("http://www.acme.com/#top", "the homepage again"),
            document("https://directory.test/acme"),
        ]
    )

    documents, trace = await _research(site, _home())

    assert site.asked() == ["extract", "search"]
    assert site.calls[-1][1] == ("acme.com", "basic", True, ())
    assert _urls(documents) == ["https://acme.com/", "https://directory.test/acme"]
    assert trace.fallback_ran
    assert trace.extract_failed == 3
    # No page was extracted, so only the search was paid for.
    assert trace.credits == 1


async def test_the_thresholds_come_from_the_settings() -> None:
    site = FakeSite(pages=_PAGES)

    await _research(site, _home(), map_threshold=4, fallback_min_documents=5)

    assert site.asked() == ["map", "extract", "search"]


# --- errors -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "error_type", ["ForbiddenError", "InvalidAPIKeyError", "MissingAPIKeyError"]
)
@pytest.mark.parametrize("call", ["map", "extract", "search"])
async def test_a_refused_account_stops_research_despite_a_homepage(
    call: str, error_type: str
) -> None:
    error = _error(error_type)
    site = FakeSite(
        mapped=error if call == "map" else (),
        pages=error if call == "extract" else {},
        found=error if call == "search" else (),
    )
    model = QualifyModel({})
    deps = _deps(site, _home({"/contact": "Contact"}), model=model)

    with pytest.raises(UpstreamError) as info:
        await assess_domain(deps, "acme.com")

    assert info.value is error
    assert site.asked()[-1] == call
    assert model.calls == 0


@pytest.mark.parametrize("retryable", [False, True])
async def test_a_failed_map_is_not_fatal(retryable: bool) -> None:
    site = FakeSite(mapped=_error("Boom", retryable=retryable), pages=_PAGES)

    documents, trace = await _research(site, _home({"/rfq": "RFQ"}))

    assert _urls(documents) == ["https://acme.com/", "https://acme.com/rfq"]
    assert (trace.map_error, trace.credits) == ("Boom", 1)


async def test_a_bad_extract_request_leaves_the_homepage() -> None:
    site = FakeSite(pages=_error("BadRequestError"), found=[document("https://b.test")])

    documents, trace = await _research(site, _home())

    assert _urls(documents) == ["https://acme.com/", "https://b.test/"]
    assert trace.extract_error == "BadRequestError"


@pytest.mark.parametrize("call", ["extract", "search"])
async def test_a_retryable_error_is_left_to_the_task_queue(call: str) -> None:
    error = _error("UsageLimitExceededError", retryable=True)
    site = FakeSite(
        pages=error if call == "extract" else {},
        found=error if call == "search" else (),
    )

    with pytest.raises(UpstreamError) as info:
        await _research(site, _home())

    assert info.value is error


async def test_a_failed_fallback_matters_only_without_documents() -> None:
    error = _error("BadRequestError")

    documents, trace = await _research(FakeSite(found=error), _home())

    assert _urls(documents) == ["https://acme.com/"]
    assert trace.fallback_error == "BadRequestError"
    with pytest.raises(UpstreamError) as info:
        await _research(FakeSite(found=error), None)
    assert info.value is error


# --- the assessment -------------------------------------------------------------------


class _FixedProbe:
    def __init__(self, result: ProbeResult) -> None:
        self._result = result

    async def probe(self, domain: NormalizedDomain) -> ProbeResult:
        return self._result

    async def aclose(self) -> None:
        return None


def _args(quote: str) -> dict[str, Any]:
    return {
        "company_name": "Acme",
        "estimated_tech_maturity": "Legacy",
        "source_quotes": [quote],
        "pain_points_detected": ["Faxed orders"],
        "needs_automation": True,
        "ai_readiness_score": 8,
        "personalized_pitch_angle": "Automate order entry.",
        "reasoning": "Fax orders are quoted.",
    }


def _deps(
    site: FakeSite,
    probe: ProbeResult,
    *,
    model: QualifyModel | None = None,
    pipeline: PipelineConfig | None = None,
) -> PipelineDeps:
    settings = Settings(
        _env_file=None,
        postgres=PostgresConfig(dsn=SecretStr("postgresql+asyncpg://u:p@localhost/db")),
        redis=RedisConfig(url=SecretStr("redis://localhost:6379/0")),
        tavily=TavilyConfig(api_key=SecretStr("tvly-test")),
        llm=LLMConfig(api_key=SecretStr("sk-test")),
        embedding=EmbeddingConfig(api_key=SecretStr("sk-embed"), dimension=64),
        qdrant=QdrantConfig(
            url=HttpUrl("http://localhost:6333"), api_key=SecretStr("q-test")
        ),
        pipeline=pipeline or PipelineConfig(),
    )
    return make_deps(
        settings,
        cast("SessionFactory", object()),
        search=site,
        model=(model or QualifyModel(_args(_QUOTE))).build(),
        host_probe=_FixedProbe(probe),
    )


async def test_the_assessment_fills_the_trace_and_logs_no_page_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    trace = ResearchTrace()

    assessment = await assess_domain(
        _deps(FakeSite(pages=_PAGES), _home()), "acme.com", trace=trace
    )

    assert isinstance(assessment, AssessmentDone)
    assert trace.homepage_used
    assert trace.page_types == ("quote", "contact", "about")
    assert "company research homepage=True picked=quote,contact,about" in caplog.text
    for private in ("SENTINEL", _QUOTE, "Since 1950"):
        assert private not in caplog.text
        assert private not in repr(trace)


@pytest.mark.parametrize(
    ("probe", "error_type", "message"),
    [
        (
            _no_page(),
            "SiteUnreachable",
            "site could not be reached and no pages were found",
        ),
        (_home(status=403), "NoEvidence", "no usable documents"),
    ],
)
async def test_no_documents_says_why(
    probe: ProbeResult, error_type: str, message: str
) -> None:
    assessment = await assess_domain(_deps(FakeSite(), probe), "acme.com")

    assert assessment == AssessmentFailed(error_type, message)


async def test_a_disqualifier_deep_in_a_page_is_still_seen() -> None:
    pages = _PAGES | {"https://acme.com/about": "x " * 10_000 + "online gambling"}
    deps = _deps(
        FakeSite(pages=pages),
        _home(),
        pipeline=PipelineConfig(disqualifier_tokens=("gambling",)),
    )

    assessment = await assess_domain(deps, "acme.com")

    assert isinstance(assessment, AssessmentFailed)
    assert assessment.error_type == "ComplianceExcluded"


async def test_the_model_reads_trimmed_pages_and_contacts_read_whole_ones() -> None:
    nav = "Products\nBrands\nLocations\n"
    body = " ".join(f"word{n}" for n in range(3000))
    pages = {
        "https://acme.com/rfq": f"{nav}{_QUOTE}",
        "https://acme.com/contact": f"{nav}Call us.",
        "https://acme.com/about": f"{nav}{body}",
    }
    evidence: list[QualificationDeps] = []

    assessment = await assess_domain(
        _deps(FakeSite(pages=pages), _home()), "acme.com", on_evidence=evidence.append
    )

    assert isinstance(assessment, AssessmentDone)
    context = evidence[0].context
    assert context.count("Brands") == 1
    assert GAP_MARKER in context
    assert len(context) < 9000
    texts = {str(d.url): d.text for d in assessment.site_documents}
    assert texts["https://acme.com/contact"] == f"{nav}Call us."
    assert 7900 <= len(texts["https://acme.com/about"]) <= 8000
    assert texts["https://acme.com/about"].startswith(nav)
