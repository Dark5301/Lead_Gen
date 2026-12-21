"""LG-017 S2 B5: the signals of a possible duplicate, and what they never reveal."""

import logging
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import cast

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import SecretStr

import leadgen.services.duplicates as duplicates
from leadgen.clients.probe import ProbeResult
from leadgen.config.settings import (
    LLMConfig,
    PipelineConfig,
    QualificationConfig,
    ResearchConfig,
    Settings,
    TavilyConfig,
)
from leadgen.db.repositories.duplicates import DuplicateCandidate
from leadgen.domain.schemas import NormalizedDomain
from leadgen.services.assessment import AssessmentDone, assess_domain
from leadgen.services.deps import PipelineDeps
from leadgen.services.duplicates import (
    DuplicateSignals,
    choose_original,
    find_signals,
    name_key,
)
from leadgen.services.evaluation import EvalCase, run_eval
from leadgen.services.research import ResearchTrace
from leadgen.utils.domains import domains_in_text, domains_of_urls
from tests.support.pipeline import (
    FakeSite,
    QualifyModel,
    SessionFactory,
    document,
    make_deps,
)

_T0 = datetime(2026, 12, 1, tzinfo=UTC)
_LINKED = "sentinel-linked.com"


@pytest.mark.parametrize(
    ("name", "key"),
    [
        ("EPCO Sales, LLC", "epcosales"),
        ("epco sales", "epcosales"),
        ("E.P.C.O. Sales Inc.", "epcosales"),
        ("Müller & Söhne GmbH", "müllersöhne"),
        ("3M", None),
        ("A-1", None),
        ("ABC", "abc"),
        ("", None),
    ],
)
def test_name_key(name: str, key: str | None) -> None:
    assert name_key(name) == key


def test_domains_in_text() -> None:
    text = (
        "Visit https://www.epco.co/line-card?x=1 or shop.other.com.au, "
        "mail jane.smith@mail.third.com. Version 2.10, e.g. nothing."
    )

    assert domains_in_text(text) >= {"epco.co", "other.com.au", "third.com"}
    assert not any("smith" in domain for domain in domains_in_text(text))


def test_domains_of_urls_keeps_only_registrable_domains() -> None:
    urls = [
        "https://www.epco.co/a?token=secret",
        "https://shop.epco.co/b",
        "https://10.0.0.1/",
        "http://[broken",
        "https:///nothing",
    ]

    assert domains_of_urls(urls) == {"epco.co"}


def test_signals_come_from_the_leads_own_pages_only() -> None:
    signals = find_signals(
        "acme.com",
        "Acme LLC",
        [
            document("https://acme.com/a", "Call (330) 555-1234. See www.epco.co."),
            document("https://acme.com/b", "Tel +1 330 555 1234, info@acme.com"),
            document("https://dir.test/x", "Call 216-555-0142. See other.com."),
        ],
        ["acme.com", "linked.com"],
    )

    assert signals is not None
    assert signals.name == "acme"
    assert signals.numbers == {"3305551234"}
    assert signals.linked == {"epco.co", "linked.com"}
    assert [(p.kind, p.value) for p in signals.phones] == [("phone", "(330) 555-1234")]
    assert repr(signals) == "DuplicateSignals()"


def test_failing_signals_are_logged_by_type_only(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(_text: str) -> frozenset[str]:
        raise RuntimeError("330-555-1234")

    monkeypatch.setattr(duplicates, "domains_in_text", broken)

    assert find_signals("a.com", "A", [document("https://a.com/", "x")], ()) is None
    assert "RuntimeError" in caplog.text
    assert "555" not in caplog.text


# --- which lead is the original -------------------------------------------------


def _candidate(
    domain: str = "epco.co",
    name: str = "Other",
    *,
    phone: bool = False,
    age: int = 0,
    duplicate_of: uuid.UUID | None = None,
) -> DuplicateCandidate:
    return DuplicateCandidate(
        id=uuid.uuid4(),
        domain=domain,
        company_name=name,
        created_at=_T0 - timedelta(days=age),
        duplicate_of=duplicate_of,
        same_phone=phone,
    )


_SIGNALS = DuplicateSignals(
    name="epcosales",
    numbers=frozenset({"3305551234"}),
    linked=frozenset({"epco.co"}),
    phones=(),
)


@pytest.mark.parametrize(
    ("phone", "name", "domain", "marked"),
    [
        (True, "EPCO Sales LLC", "x.com", True),
        (True, "Other", "epco.co", True),
        (False, "EPCO Sales LLC", "epco.co", True),
        (True, "EPCO Sales LLC", "epco.co", True),
        (True, "Other", "x.com", False),
        (False, "EPCO Sales LLC", "x.com", False),
        (False, "Other", "epco.co", False),
        (False, "Other", "x.com", False),
    ],
)
def test_two_of_three_signals(
    phone: bool, name: str, domain: str, marked: bool
) -> None:
    other = _candidate(domain, name, phone=phone)

    assert choose_original(_SIGNALS, [other]) == (other.id if marked else None)


def test_two_short_names_are_not_a_signal() -> None:
    signals = DuplicateSignals(
        name=name_key("3M"), numbers=frozenset({"1"}), linked=frozenset(), phones=()
    )

    assert choose_original(signals, [_candidate(name="3M", phone=True)]) is None


def test_more_signals_win_then_the_older_lead() -> None:
    three = _candidate(name="EPCO Sales", phone=True)
    older = _candidate(phone=True, age=9)
    newer = _candidate(phone=True, age=5)

    assert choose_original(_SIGNALS, [older, newer, three]) == three.id
    assert choose_original(_SIGNALS, [newer, older]) == older.id


def test_a_match_that_is_a_duplicate_points_to_its_original() -> None:
    original = uuid.uuid4()

    match = _candidate(phone=True, duplicate_of=original)

    assert choose_original(_SIGNALS, [match]) == original


# --- the homepage's links stay private ------------------------------------------


class _Probe:
    async def probe(self, domain: NormalizedDomain) -> ProbeResult:
        return ProbeResult(
            kind="ok",
            final_domain=None,
            status_code=200,
            body=(
                "<title>Acme</title><p>Fax your purchase order to our order desk.</p>"
                f'<a href="https://www.{_LINKED}/deep/path">Our sister company</a>'
                '<a href="/about">About</a>'
            ),
            hops=0,
            final_url=f"https://{domain}/",
        )

    async def aclose(self) -> None:
        return None


def _deps() -> PipelineDeps:
    settings = Settings.model_construct(
        pipeline=PipelineConfig(),
        research=ResearchConfig(),
        tavily=TavilyConfig(api_key=SecretStr("test")),
        qualification=QualificationConfig(prompt_version="v1"),
        llm=LLMConfig(api_key=SecretStr("test")),
    )
    return make_deps(
        settings,
        cast("SessionFactory", object()),
        search=FakeSite(),
        host_probe=_Probe(),
        model=QualifyModel(
            {
                "company_name": "Acme",
                "estimated_tech_maturity": "Legacy",
                "source_quotes": ["Fax your purchase order"],
                "pain_points_detected": ["Faxed orders"],
                "needs_automation": True,
                "ai_readiness_score": 8,
                "personalized_pitch_angle": "Automate.",
                "reasoning": "Fax.",
            }
        ).build(),
    )


async def test_the_homepages_links_reach_the_assessment_as_domains_only() -> None:
    found = ResearchTrace()

    done = await assess_domain(_deps(), "acme.com", trace=found)

    assert isinstance(done, AssessmentDone)
    assert done.linked_domains == {_LINKED, "acme.com"}
    assert _LINKED not in repr(found)
    assert _LINKED not in repr(done)


async def test_linked_domains_never_reach_a_report_a_log_or_a_span(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer", lambda *_a, **_k: provider.get_tracer("t"))
    case = EvalCase(
        domain="acme.com",
        category="directory",
        expected="NOT_QUALIFIED",
        reviewed=True,
        verified_on=date(2026, 12, 1),
        note="A made-up company.",
    )

    with (
        caplog.at_level(logging.DEBUG),
        provider.get_tracer("t").start_as_current_span("task"),
    ):
        report = await run_eval(_deps(), [case])

    assert report.outcomes[0].status == "QUALIFIED"
    assert exporter.get_finished_spans()
    for shown in (
        report.model_dump_json(),
        caplog.text,
        *(span.to_json() for span in exporter.get_finished_spans()),
    ):
        assert "sentinel" not in shown
