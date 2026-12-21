"""LG-017 S2 B4: domains that can never be a lead, and where the list is used."""

from datetime import date
from typing import cast

import pytest
from pydantic import SecretStr

from leadgen.config.settings import (
    LLMConfig,
    PipelineConfig,
    QualificationConfig,
    ResearchConfig,
    Settings,
    TavilyConfig,
)
from leadgen.services.compliance import excluded_domains, is_excluded
from leadgen.services.evaluation import EvalCase, run_eval
from leadgen.services.runs import _split_excluded
from leadgen.utils.blocked_domains import BLOCKED_DOMAINS
from leadgen.utils.domains import (
    PLATFORM_DOMAINS,
    is_platform_domain,
    normalize_domain,
)
from tests.support.pipeline import (
    FakeSearch,
    QualifyModel,
    SessionFactory,
    document,
    make_deps,
)


def test_the_list_has_the_agreed_size() -> None:
    assert len(BLOCKED_DOMAINS) == 92


@pytest.mark.parametrize("domain", sorted(BLOCKED_DOMAINS))
def test_every_entry_is_already_normalized(domain: str) -> None:
    # Another spelling would never match a normalized search result.
    assert normalize_domain(domain) == domain


def test_the_list_never_reaches_page_picking() -> None:
    assert not BLOCKED_DOMAINS & PLATFORM_DOMAINS
    assert not any(is_platform_domain(domain) for domain in BLOCKED_DOMAINS)


def test_the_exclusions_are_platforms_the_list_and_the_settings() -> None:
    assert excluded_domains(("mine.com",)) == (
        PLATFORM_DOMAINS | BLOCKED_DOMAINS | {"mine.com"}
    )


@pytest.mark.parametrize(
    ("domain", "blocked"),
    [
        ("grainger.com", True),
        ("shop.grainger.com", True),
        ("grainger.com.au", False),
        ("notgrainger.com", False),
    ],
)
def test_a_domain_and_its_subdomains_are_blocked(domain: str, blocked: bool) -> None:
    assert is_excluded(domain, excluded_domains(())) is blocked


def test_a_blocked_seed_is_rejected_like_a_platform_seed() -> None:
    seeds = ["acme.com", "https://www.grainger.com/x", "linkedin.com"]

    accepted, rejected = _split_excluded(seeds, excluded_domains(()))

    assert accepted == ["acme.com"]
    assert rejected == seeds[1:]


async def test_the_evaluation_still_judges_a_blocked_domain() -> None:
    text = "Fax your purchase order to our order desk."
    model = QualifyModel(
        {
            "company_name": "Thomasnet",
            "estimated_tech_maturity": "Legacy",
            "source_quotes": ["Fax your purchase order"],
            "pain_points_detected": ["Faxed orders"],
            "needs_automation": True,
            "ai_readiness_score": 3,
            "personalized_pitch_angle": "Automate.",
            "reasoning": "Fax.",
        }
    )
    settings = Settings.model_construct(
        pipeline=PipelineConfig(),
        research=ResearchConfig(),
        qualification=QualificationConfig(prompt_version="v1"),
        llm=LLMConfig(api_key=SecretStr("test")),
        tavily=TavilyConfig(api_key=SecretStr("test")),
    )
    deps = make_deps(
        settings,
        cast("SessionFactory", object()),
        search=FakeSearch([document("https://thomasnet.com/about", text)]),
        model=model.build(),
    )
    case = EvalCase(
        domain="thomasnet.com",
        category="directory",
        expected="NOT_QUALIFIED",
        reviewed=True,
        verified_on=date(2026, 12, 1),
        note="A supplier directory, not a distributor.",
    )

    report = await run_eval(deps, [case])

    assert [o.status for o in report.outcomes] == ["DISQUALIFIED"]
    assert model.calls == 1
