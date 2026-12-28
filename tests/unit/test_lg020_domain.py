"""LG-020 batch 1: the checklist, dates on pages, the trust table and settings."""

import re
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from pydantic import HttpUrl, SecretStr, ValidationError

from leadgen.config.settings import (
    BudgetConfig,
    EmbeddingConfig,
    LLMConfig,
    PipelineConfig,
    PostgresConfig,
    QdrantConfig,
    QualificationConfig,
    RedisConfig,
    ResearchConfig,
    Settings,
    TavilyConfig,
    research_llm,
)
from leadgen.domain.company_research import (
    RESEARCH_PIECES,
    PieceVerdict,
    ResearchPiece,
    TrustFact,
    is_estimate,
    is_old,
    settle_piece,
)
from leadgen.domain.enums import (
    RESEARCH_TRANSITIONS,
    ResearchStatus,
    can_transition_research,
)
from leadgen.domain.research_schemas import ResearchedPiece, ResearchFact
from leadgen.domain.schemas import (
    RUN_DOMAIN_LIMIT,
    STORED_RUN_ADAPTER,
    SeedRunParams,
)
from leadgen.utils.page_dates import PageDate, parse_page_date

TODAY = date(2026, 12, 28)
GEMINI_URL = HttpUrl("https://generativelanguage.googleapis.com/v1beta/openai/")


def _when(text: str) -> PageDate:
    found = parse_page_date(text, today=TODAY)
    assert found is not None
    return found


def _fact(
    number: int,
    when: str | None = None,
    *,
    own: bool = False,
    weak: bool = False,
    against: int | None = None,
) -> TrustFact:
    return TrustFact(
        number=number,
        own_site=own,
        date=None if when is None else _when(when),
        weak=weak,
        contradicts=frozenset() if against is None else frozenset({against}),
    )


def _settle(
    piece: ResearchPiece, *facts: TrustFact, closed: bool = True
) -> PieceVerdict:
    return settle_piece(piece, facts, today=TODAY, closed=closed)


# --- dates ---


@pytest.mark.parametrize(
    ("text", "iso"),
    [
        ("2024-03-05", "2024-03-05"),
        ("2024-03", "2024-03"),
        ("March 5, 2024", "2024-03-05"),
        ("Posted on 5 March 2024", "2024-03-05"),
        ("5th of Sept 2024", "2024-09-05"),
        ("Mar. 2024", "2024-03"),
        ("25/03/2024", "2024-03-25"),
        ("(c) 2019", "2019"),
    ],
)
def test_a_date_is_read_as_exactly_as_it_is_written(text: str, iso: str) -> None:
    assert _when(text).iso() == iso


@pytest.mark.parametrize(
    "text", ["3 days ago", "", "Summer", "2031-01-01", "2024-13-40", "Feb 30, 2024"]
)
def test_words_without_a_real_date_give_none(text: str) -> None:
    assert parse_page_date(text, today=TODAY) is None


def test_an_ambiguous_day_and_month_only_give_the_year() -> None:
    assert _when("03/04/2024").iso() == "2024"


def test_newer_needs_dates_that_do_not_overlap() -> None:
    assert _when("March 2024").newer_than(_when("2023"))
    assert not _when("March 2024").newer_than(_when("2024"))
    assert not _when("2024").newer_than(_when("March 2024"))


# --- the trust table ---


def test_there_are_seven_pieces() -> None:
    assert len(RESEARCH_PIECES) == 7


@pytest.mark.parametrize("piece", ["quoting_ordering", "online_ordering"])
def test_the_own_site_wins_on_how_the_company_sells(piece: ResearchPiece) -> None:
    own, outside = _fact(1, own=True), _fact(2, against=1)

    assert _settle(piece, own, outside) == PieceVerdict("found_own_site", (1,))
    assert _settle(piece, outside) == PieceVerdict("found_outside", (2,))


def test_the_own_site_wins_on_staff_and_an_outside_number_is_an_estimate() -> None:
    own, outside = _fact(1, own=True), _fact(2, weak=True, against=1)

    assert _settle("staff_locations", own, outside).kept == (1,)
    assert _settle("staff_locations", outside).state == "found_outside"
    assert is_estimate("staff_locations", own_site=False)
    assert not is_estimate("staff_locations", own_site=True)
    assert not is_estimate("ownership", own_site=False)


def test_software_trusts_dated_outside_pages_then_the_own_site() -> None:
    old_story, new_story = _fact(1, "2024-01-05"), _fact(2, "2026-02-01", against=1)
    own, undated = _fact(3, own=True, against=1), _fact(4, against=3)

    assert _settle("software", old_story, new_story).kept == (2,)
    assert _settle("software", old_story, own) == PieceVerdict("found_outside", (1,))
    assert _settle("software", own, undated) == PieceVerdict("found_own_site", (3,))


@pytest.mark.parametrize("piece", ["ownership", "hiring", "signs_of_change"])
def test_the_newest_dated_source_wins(piece: ResearchPiece) -> None:
    older, newer = _fact(1, "2026-02-01", own=True), _fact(2, "2026-09-01", against=1)
    undated = _fact(3, own=True, against=2)

    assert _settle(piece, older, newer) == PieceVerdict("found_outside", (2,))
    assert _settle(piece, newer, undated) == PieceVerdict("found_outside", (2,))


@pytest.mark.parametrize("piece", RESEARCH_PIECES)
def test_an_undated_page_never_beats_a_dated_one(piece: ResearchPiece) -> None:
    dated, undated = _fact(1, "2026-09-01"), _fact(2, own=True, against=1)

    verdict = _settle(piece, dated, undated)

    assert 1 in verdict.kept


@pytest.mark.parametrize("piece", RESEARCH_PIECES)
def test_what_the_table_cannot_settle_is_conflicting(piece: ResearchPiece) -> None:
    one, two = _fact(1), _fact(2, against=1)

    assert _settle(piece, one, two) == PieceVerdict("conflicting", (1, 2))
    # Also while the agent is still looking.
    assert _settle(piece, one, two, closed=False).state == "conflicting"


def test_a_weak_source_cannot_settle_ownership() -> None:
    weak = _fact(1, "2026-09-01", weak=True)

    assert _settle("ownership", weak, closed=False).state is None
    assert _settle("ownership", weak) == PieceVerdict("not_found", (1,))
    assert _settle("ownership", weak, _fact(2)).state == "found_outside"


@pytest.mark.parametrize(
    ("piece", "recent", "stale"),
    [
        ("hiring", "2026-01-15", "2025-12-01"),
        ("signs_of_change", "2025-01-15", "2024-12-01"),
    ],
)
def test_an_old_job_ad_or_change_does_not_settle(
    piece: ResearchPiece, recent: str, stale: str
) -> None:
    assert _settle(piece, _fact(1, recent)).state == "found_outside"
    assert _settle(piece, _fact(1, stale), closed=False).state is None
    assert _settle(piece, _fact(1, stale)) == PieceVerdict("not_found", (1,))
    assert is_old(piece, _when(stale), TODAY)


def test_nothing_shows_that_an_undated_change_is_recent() -> None:
    assert _settle("signs_of_change", _fact(1, own=True), closed=False).state is None
    assert _settle("hiring", _fact(1), closed=False).state is None
    assert _settle("hiring", _fact(1, own=True)).state == "found_own_site"


def test_old_software_is_kept_and_marked() -> None:
    old = _fact(1, "2019")

    assert _settle("software", old) == PieceVerdict("found_outside", (1,))
    assert is_old("software", old.date, TODAY)
    assert not is_old("software", _when("2024-06"), TODAY)
    assert not is_old("software", None, TODAY)


def test_a_piece_without_facts_stays_open_until_it_is_closed() -> None:
    assert _settle("software", closed=False).state is None
    assert _settle("software") == PieceVerdict("not_found", ())


def test_a_contradiction_of_an_unknown_fact_changes_nothing() -> None:
    assert _settle("software", _fact(1, own=True, against=9)).state == "found_own_site"


def test_a_state_needs_its_facts() -> None:
    fact = ResearchFact(
        claim="Runs an ERP",
        quote="We run an ERP",
        url="https://a.com/",
        own_site=True,
        date=None,
        estimate=False,
        old=False,
    )
    ResearchedPiece(state="found_own_site", facts=(fact,))
    ResearchedPiece(state="not_found")
    with pytest.raises(ValidationError):
        ResearchedPiece(state="found_outside")
    with pytest.raises(ValidationError):
        ResearchedPiece(state="conflicting", facts=(fact,))


# --- "Research again" states ---


def test_research_again_moves() -> None:
    assert set(RESEARCH_TRANSITIONS) == set(ResearchStatus)
    assert can_transition_research(ResearchStatus.FAILED, ResearchStatus.WAITING)
    assert not can_transition_research(ResearchStatus.IDLE, ResearchStatus.RUNNING)


# --- settings ---


def _settings(**changes: Any) -> Settings:
    base: dict[str, Any] = {
        "postgres": PostgresConfig(
            dsn=SecretStr("postgresql+asyncpg://user:pass@localhost:5432/leadgen")
        ),
        "redis": RedisConfig(url=SecretStr("redis://localhost:6379/0")),
        "tavily": TavilyConfig(api_key=SecretStr("tvly-test")),
        "llm": LLMConfig(api_key=SecretStr("sk-test")),
        "embedding": EmbeddingConfig(api_key=SecretStr("sk-test")),
        "qdrant": QdrantConfig(
            url=HttpUrl("http://localhost:6333"), api_key=SecretStr("qdrant-test")
        ),
    }
    return Settings(_env_file=None, **(base | changes))


def _gemini() -> LLMConfig:
    return LLMConfig(
        model="openai:gemini-helium",
        api_key=SecretStr("g-test"),
        base_url=GEMINI_URL,
        temperature=None,
        reasoning_effort="high",
        request_timeout_s=300,
    )


def test_the_defaults_keep_todays_research() -> None:
    settings = _settings()

    assert settings.research.mode == "pages"
    assert settings.research.max_credits == 12
    assert settings.research.model is None
    assert research_llm(settings) is settings.llm
    assert settings.llm.max_concurrency == 10


@pytest.mark.parametrize("value", [4, 21])
def test_max_credits_has_bounds(value: int) -> None:
    with pytest.raises(ValidationError):
        ResearchConfig(max_credits=value)


def test_the_research_model_uses_the_llm_connection() -> None:
    settings = _settings(
        llm=_gemini(), research=ResearchConfig(model="openai:gemini-4-neon")
    )

    cfg = research_llm(settings)

    assert cfg.model == "openai:gemini-4-neon"
    assert (cfg.base_url, cfg.api_key) == (settings.llm.base_url, settings.llm.api_key)
    assert cfg.reasoning_effort == "high"


def test_a_research_model_that_does_not_fit_is_refused() -> None:
    # Without a base_url the Google key would be sent to OpenAI.
    with pytest.raises(ValidationError, match=r"research\.model does not fit") as err:
        _settings(research=ResearchConfig(model="openai:gemini-4-neon"))
    assert "sk-test" not in str(err.value)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"pipeline": PipelineConfig(host_probe=False)}, "host_probe"),
        ({"qualification": QualificationConfig(prompt_version="v1")}, "prompt_version"),
        ({"budget": BudgetConfig(tavily_daily=11)}, "tavily_daily"),
        ({"budget": BudgetConfig(tavily_daily=0)}, "tavily_daily"),
    ],
)
def test_agent_mode_refuses_settings_it_cannot_work_with(
    changes: dict[str, Any], message: str
) -> None:
    _settings(**changes)
    with pytest.raises(ValidationError, match=message):
        _settings(research=ResearchConfig(mode="agent"), **changes)


def test_agent_mode_starts_with_enough_credits() -> None:
    _settings(
        research=ResearchConfig(mode="agent"), budget=BudgetConfig(tavily_daily=12)
    )


# --- smaller runs ---


def test_a_stored_run_with_twenty_domains_still_loads() -> None:
    assert RUN_DOMAIN_LIMIT == 10
    seeds = [f"company{i}.com" for i in range(20)]

    params = STORED_RUN_ADAPTER.validate_python({"mode": "seed", "seed_domains": seeds})

    assert isinstance(params, SeedRunParams)
    assert params.seed_domains == seeds


def test_the_migration_writes_every_status_by_hand() -> None:
    root = Path(__file__).resolve().parents[2]
    source = (root / "migrations/versions/0008_lead_research.py").read_text()
    match = re.search(r"research_status IN \(([^)]*)\)\",\n    \)", source)

    assert match is not None
    assert re.findall(r"'(\w+)'", match.group(1)) == [s.value for s in ResearchStatus]
