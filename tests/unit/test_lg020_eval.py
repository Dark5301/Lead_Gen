"""LG-020 B7: recorded research, what it cost, closed_to_us and the answer sheet."""

import json
from collections.abc import Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from pydantic_ai.exceptions import ModelHTTPError

import leadgen.cli.commands.eval as eval_command
from leadgen import cli
from leadgen.config.settings import Settings, get_settings
from leadgen.domain.research import RESEARCH_PIECES
from leadgen.services.deps import PipelineDeps
from leadgen.services.eval_agent_snapshot import (
    AgentRecorder,
    AgentReplay,
    AgentSnapshot,
    SnapshotCompany,
    agent_fingerprint_of,
    merge_agent_snapshots,
    read_snapshot,
)
from leadgen.services.eval_research import (
    AnswerSheet,
    compare_research,
    load_answer_sheet,
)
from leadgen.services.eval_snapshot import EvalSnapshot, SnapshotMergeError
from leadgen.services.evaluation import (
    CATEGORY_EXPECTATION,
    QUOTAS,
    SIZE_RANGES,
    CaseOutcome,
    EvalCase,
    EvalReport,
    load_eval_set,
    max_credits_per_case,
    max_requests_per_case,
    research_lines,
    run_eval,
    score,
)
from tests.support.pipeline import StubSearch
from tests.support.research import (
    FINISH,
    Checker,
    FakeProbe,
    FakeRobots,
    FakeWeb,
    Script,
    ScriptedAgent,
    agent_deps,
    agent_settings,
    fact,
    homepage,
    open_links,
    page,
    search,
    turn,
    verdict,
)

_REPO = Path(__file__).parents[2]
_NOW = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)

QUOTE = "Email your list and we price it by hand"
P21 = "Acme Supply (www.acme.com) of Toledo runs Prophet 21"
GEMINI = {
    "api_key": "sk-test",
    "model": "openai:gemini-helium",
    "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
    "temperature": None,
    "request_timeout_s": 300,
    "agent_retries": 2,
}
CARD = {"names": ["Acme Supply"], "towns": ["Toledo"]}
NOTE = {
    "document_index": 2,
    "name": "Acme Supply",
    "town": "Toledo",
    "website": "www.acme.com",
    "business": "same",
}


def _research() -> list[Script]:
    return [
        turn(
            search("Acme Supply ERP"),
            card=CARD,
            facts=[fact("quoting_ordering", QUOTE, 1)],
        ),
        turn(open_links(1), card=CARD),
        turn(FINISH, card=CARD, page_notes=[NOTE], facts=[fact("software", P21, 2)]),
    ]


def _live(
    settings: Settings,
    script: Sequence[Script],
    *,
    scoring: int = 1,
) -> PipelineDeps:
    """acme.com can be read, closed.com refuses, and the model fails for the rest."""
    return agent_deps(
        settings,
        agent=ScriptedAgent(script),
        checker=Checker(),
        scorer=ScriptedAgent([verdict(QUOTE, 1)] * scoring),
        web=FakeWeb(
            pages=[page("https://acme.com/quote", f"{QUOTE}. Acme Supply of Toledo.")],
            results=[[page("https://www.epicor.com/acme", f"{P21}.")]],
        ),
        robots=FakeRobots(),
        host_probe=FakeProbe(homepage({"/quote": "Request a Quote"}, "Acme Supply")),
    )


class _Closed(FakeRobots):
    async def host(self, host: str) -> Any:
        rules = await super().host(host)
        if host != "closed.com":
            return rules
        return type(rules)("no_answer", rules.rules)


def _offline(settings: Settings, *, scoring: int = 1) -> PipelineDeps:
    """Only the scoring model may be asked."""
    return agent_deps(
        settings,
        agent=ScriptedAgent(),
        scorer=ScriptedAgent([verdict(QUOTE, 1)] * scoring),
        web=StubSearch(),
        host_probe=None,
    )


def _case(domain: str, category: str = "positive_target", **more: Any) -> EvalCase:
    expected, error_type = CATEGORY_EXPECTATION[category]  # type: ignore[index]
    data: dict[str, Any] = {
        "domain": domain,
        "category": category,
        "expected": expected,
        "expected_error_type": error_type,
        "reviewed": True,
        "verified_on": date(2026, 12, 28),
        "note": "Observed on the live site.",
    }
    limits = SIZE_RANGES.get(category)  # type: ignore[call-overload]
    if limits is not None:
        data |= {
            "employees": limits[0],
            "employees_year": 2026,
            "size_source": "own page",
        }
    return EvalCase.model_validate(data | more)


async def _record(
    script: Sequence[Script] | None = None, *domains: str
) -> tuple[AgentSnapshot, EvalReport]:
    settings = agent_settings()
    deps = _live(settings, _research() if script is None else script)
    assert deps.researcher is not None
    recorder = AgentRecorder(deps)
    report = await run_eval(
        deps,
        [_case(domain) for domain in domains or ("acme.com",)],
        source="record",
        gather=recorder.gather,
    )
    snapshot = recorder.build(
        fingerprint=agent_fingerprint_of(settings), recorded_at=_NOW
    )
    read = read_snapshot(snapshot.model_dump_json().encode())
    assert isinstance(read, AgentSnapshot)
    return read, report


# --- recording and replaying finished evidence ------------------------------------


async def test_a_replay_judges_the_same_evidence_without_research() -> None:
    snapshot, recorded = await _record()
    [live] = recorded.outcomes
    assert live.status == "QUALIFIED"
    assert live.research is not None
    assert live.research.pieces["software"] == "found_outside"

    settings = agent_settings()
    replayed = await run_eval(
        _offline(settings),
        [_case("acme.com")],
        source="replay",
        gather=AgentReplay(snapshot).gather,
    )

    [again] = replayed.outcomes
    assert again.context_sha256 == live.context_sha256 is not None
    skipped = {"llm"}
    assert again.model_dump(exclude=skipped) == live.model_dump(exclude=skipped)
    assert replayed.coverage == recorded.coverage
    # Three turns and two fact checks were asked for once, in the recording.
    assert (recorded.llm_requests, replayed.llm_requests) == (6, 1)


async def test_what_is_recorded_for_a_company() -> None:
    snapshot, _ = await _record()

    [company] = snapshot.companies
    assert (company.robots.kind, company.robots.homepage) == ("no_rules", "allowed")
    assert company.probe is not None
    assert company.probe.status_code == 200
    assert company.record is not None
    assert company.evidence is not None
    assert [str(d.url) for d in company.evidence.documents] == [
        "https://acme.com/",
        "https://acme.com/quote",
        "https://www.epicor.com/acme",
    ]
    assert not company.incomplete


async def test_a_refusal_is_recorded_and_replayed() -> None:
    settings = agent_settings()
    deps = agent_deps(
        settings,
        robots=_Closed(),
        host_probe=FakeProbe(homepage()),
    )
    recorder = AgentRecorder(deps)
    cases = [_case("closed.com")]
    live = await run_eval(deps, cases, gather=recorder.gather)
    snapshot = recorder.build(
        fingerprint=agent_fingerprint_of(settings), recorded_at=_NOW
    )

    replayed = await run_eval(
        _offline(settings), cases, gather=AgentReplay(snapshot).gather
    )

    [company] = snapshot.companies
    assert (company.robots.homepage, company.probe) == ("no_answer", None)
    for report in (live, replayed):
        [outcome] = report.outcomes
        assert (outcome.status, outcome.error_type) == ("FAILED", "SiteUnreachable")
        assert (outcome.research, report.tavily_credits) == (None, 0)


async def test_a_provider_error_is_recorded_and_raised_again() -> None:
    snapshot, live = await _record([ModelHTTPError(400, "test")])

    [company] = snapshot.companies
    assert company.error is not None
    assert company.error.service == "llm"
    assert company.incomplete
    replayed = await run_eval(
        _offline(agent_settings()),
        [_case("acme.com")],
        gather=AgentReplay(snapshot).gather,
    )
    assert [o.status for r in (live, replayed) for o in r.outcomes] == ["ERROR"] * 2


async def test_a_company_that_is_not_recorded_is_a_gap() -> None:
    snapshot, _ = await _record()

    assert AgentReplay(snapshot).gaps(["acme.com", "b.com"]) == ["evidence:b.com"]


async def test_a_company_holds_exactly_one_result() -> None:
    snapshot, _ = await _record()
    company = snapshot.companies[0].model_dump(mode="json")
    failure = {"error_type": "SiteRefused", "message": "no"}

    for broken in (
        company | {"evidence": None},
        company | {"failure": failure},
        company | {"record": None},
    ):
        with pytest.raises(ValidationError):
            SnapshotCompany.model_validate_json(json.dumps(broken))
    twice = snapshot.model_dump(mode="json")
    twice["companies"] *= 2
    with pytest.raises(ValidationError, match="duplicate company domain"):
        AgentSnapshot.model_validate_json(json.dumps(twice))


def test_another_schema_is_refused_as_before() -> None:
    for raw in (b'{"schema_version": 1}', b"{}", b'{"schema_version": "x"}'):
        with pytest.raises(ValidationError, match="reads snapshot schema 2"):
            read_snapshot(raw)
    small = (_REPO / "tests/golden/pages_snapshot_v2.json").read_bytes()
    assert isinstance(read_snapshot(small), EvalSnapshot)


# --- combining --------------------------------------------------------------------


def _renamed(snapshot: AgentSnapshot, domain: str, **record: Any) -> AgentSnapshot:
    data = snapshot.model_dump(mode="json")
    data["companies"][0]["domain"] = domain
    data["companies"][0]["record"] |= record
    return AgentSnapshot.model_validate_json(json.dumps(data))


async def test_snapshots_of_different_companies_are_combined() -> None:
    first, _ = await _record()

    merged, replaced = merge_agent_snapshots([first, _renamed(first, "b.com")])

    assert [c.domain for c in merged.companies] == ["acme.com", "b.com"]
    assert replaced == []


async def test_only_research_that_was_cut_short_gives_way_to_a_later_one() -> None:
    whole, _ = await _record()
    cut = _renamed(whole, "acme.com", stop_reason="time")

    merged, replaced = merge_agent_snapshots([cut, whole])

    assert merged.companies == whole.companies
    assert replaced == ["acme.com"]
    for order in ([whole, cut], [whole, whole]):
        with pytest.raises(SnapshotMergeError, match=r"acme\.com is in more than one"):
            merge_agent_snapshots(order)


async def test_research_with_other_settings_is_not_combined() -> None:
    first, _ = await _record()
    data = _renamed(first, "b.com").model_dump(mode="json")
    data["fingerprint"]["research_model"] = "openai:gemini-4-neon"
    other = AgentSnapshot.model_validate_json(json.dumps(data))

    with pytest.raises(SnapshotMergeError, match="other settings: research_model"):
        merge_agent_snapshots([first, other])


def test_the_model_of_the_recording_is_the_one_that_ran() -> None:
    unset = agent_fingerprint_of(agent_settings())
    neon = agent_settings(
        llm=GEMINI, research={"mode": "agent", "model": "openai:gemini-4-neon"}
    )

    assert unset.research_model == unset.check_model
    assert agent_fingerprint_of(neon).research_model == "openai:gemini-4-neon"


# --- the report -------------------------------------------------------------------


def test_the_guards_know_what_a_company_can_cost() -> None:
    agent, pages = agent_settings(), agent_settings(research={"mode": "pages"})

    assert max_credits_per_case(agent.research) == 12
    assert max_credits_per_case(pages.research) == 5
    # Two retries of the scoring; at most 40 requests of the loop.
    assert (max_requests_per_case(agent), max_requests_per_case(pages)) == (43, 3)


def _outcome(domain: str, category: str, status: str, **more: Any) -> CaseOutcome:
    expected, error_type = CATEGORY_EXPECTATION[category]  # type: ignore[index]
    return CaseOutcome.model_validate(
        {
            "domain": domain,
            "category": category,
            "expected": expected,
            "expected_error_type": error_type,
            "reviewed": True,
            "status": status,
            "error_type": None,
            "score": None,
            "quotes_total": 0,
            "quotes_first_party": 0,
            "company_name": None,
        }
        | more
    )


def _case_research(stop_reason: str, tokens: int) -> dict[str, Any]:
    count = {"model": "openai:gemini-4-neon", "input": tokens, "output": tokens}
    return {
        "pieces": dict.fromkeys(RESEARCH_PIECES, "not_found")
        | {"software": "found_outside"},
        "credits_used": 9,
        "credits_at_last_fact": 4,
        "stop_reason": stop_reason,
        "cut_short": stop_reason == "time",
        "tokens": {
            "research": count,
            "checks": count | {"model": "openai:gemini-helium"},
        },
    }


def _report(outcomes: list[CaseOutcome], **more: Any) -> EvalReport:
    return EvalReport(
        prompt_version="v5",
        cases_planned=len(outcomes),
        filtered=False,
        outcomes=outcomes,
        tavily_credits=0,
        llm_requests=0,
        research_mode="agent",
        **more,
    )


async def test_the_report_adds_up_tokens_and_dollars() -> None:
    settings = agent_settings(llm=GEMINI)
    deps = _live(settings, _research())

    report = await run_eval(deps, [_case("acme.com")])

    [outcome] = report.outcomes
    assert [c.agent for c in report.costs] == ["research", "checks", "scoring"]
    assert outcome.research is not None
    assert outcome.dollars == pytest.approx(
        sum(c.input_tokens * 1.5 + c.output_tokens * 7.5 for c in report.costs) / 1e6
    )
    assert outcome.dollars


def test_the_printed_lines_name_what_to_record_again() -> None:
    report = _report(
        [
            _outcome(
                "a.com",
                "vendor",
                "DISQUALIFIED",
                research=_case_research("time", 100_000),
                dollars=1.0,
            ),
            _outcome(
                "b.com",
                "vendor",
                "DISQUALIFIED",
                research=_case_research("settled", 5),
            ),
            _outcome("c.com", "vendor", "FAILED", error_type="SiteRefused"),
        ],
        site_refused=["c.com"],
    )

    text = "\n".join(research_lines(report))

    assert "a.com found=1/7 credits=9 last_fact_at=4 stop=time" in text
    assert "research=100000/100000" in text
    assert "cost~$1.00" in text
    assert "cut short, record again with --domain: 1: a.com (time)" in text
    assert "site refused: 1: c.com" in text
    assert research_lines(report.model_copy(update={"research_mode": "pages"})) == []


def test_a_report_written_before_lg020_still_parses() -> None:
    report = _report([_outcome("a.com", "vendor", "DISQUALIFIED")])
    old = report.model_dump(mode="json")
    for name in ("research_mode", "site_refused", "costs"):
        del old[name]
    for name in ("research", "dollars"):
        del old["outcomes"][0][name]

    parsed = EvalReport.model_validate_json(json.dumps(old))

    assert (parsed.research_mode, parsed.costs) == ("pages", [])


# --- closed_to_us -----------------------------------------------------------------


@pytest.mark.parametrize("error_type", [None, "SiteRefused", "SiteUnreachable"])
def test_a_closed_site_is_expected_to_fail(error_type: str | None) -> None:
    case = _case("a.com", "closed_to_us", expected_error_type=error_type)

    assert (case.expected, case.expected_error_type) == ("FAILED", error_type)


@pytest.mark.parametrize(
    "wrong",
    [
        {"expected": "QUALIFIED"},
        {"expected": "NOT_QUALIFIED"},
        {"expected_error_type": "ParkedDomain"},
    ],
)
def test_a_closed_site_expects_nothing_else(wrong: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="closed_to_us must expect FAILED"):
        _case("a.com", "closed_to_us", **wrong)


def test_no_other_category_can_expect_a_refusal() -> None:
    with pytest.raises(ValidationError):
        _case("a.com", "parked", expected_error_type="SiteRefused")


def test_closed_sites_change_no_criterion() -> None:
    """Whatever becomes of them: a "pages" run can still qualify one."""
    usual = [
        *[
            _outcome(
                f"p{n}.com",
                "positive_target",
                "QUALIFIED",
                quotes_total=2,
                quotes_first_party=2,
                company_name="Acme",
            )
            for n in range(4)
        ],
        _outcome("v.com", "vendor", "QUALIFIED", quotes_total=1, quotes_first_party=1),
        _outcome("t.com", "too_big", "DISQUALIFIED"),
        _outcome("x.com", "parked", "FAILED", error_type="ParkedDomain"),
    ]
    closed = [
        _outcome(
            "c1.com",
            "closed_to_us",
            "QUALIFIED",
            quotes_total=9,
            company_name="Acme Inc.",
            visible_employees=9000,
        ),
        _outcome("c2.com", "closed_to_us", "FAILED", error_type="DomainRedirected"),
        _outcome("c3.com", "closed_to_us", "FAILED", error_type="SiteRefused"),
    ]

    without = score(_report(usual))
    with_closed = score(_report([*usual, *closed]))

    assert with_closed.criteria == without.criteria
    assert with_closed.verdict == without.verdict
    [note] = with_closed.notes
    assert note.startswith("3 closed_to_us, in no criterion: c1.com (QUALIFIED), c2")


def test_a_refused_target_is_still_a_miss() -> None:
    refused = _outcome("a.com", "positive_target", "FAILED", error_type="SiteRefused")
    verdict_ = score(_report([refused], site_refused=["a.com"]))

    recall = next(c for c in verdict_.criteria if c.id == "P3")
    identity = next(c for c in verdict_.criteria if c.id == "P2")
    assert "(0/1)" in recall.detail
    assert identity.passed
    assert "1 refused us: a.com" in verdict_.notes


# --- the answer sheet -------------------------------------------------------------


def _answer(answer: str = "present", *accepted: str) -> dict[str, Any]:
    return {
        "answer": answer,
        "accepted": list(accepted),
        "source": "https://acme.com/careers",
        "note": "Seen in a job ad.",
    }


def _sheet(*companies: tuple[str, dict[str, Any]]) -> AnswerSheet:
    return AnswerSheet.model_validate(
        {
            "schema_version": 1,
            "company": [{"domain": d, "pieces": p} for d, p in companies],
        }
    )


def test_the_repository_sheet_is_valid_and_empty() -> None:
    sheet = load_answer_sheet(_REPO / "eval" / "research_answers.toml")

    assert sheet.companies == []


@pytest.mark.parametrize(
    ("pieces", "message"),
    [
        ({"software": _answer("present")}, "at least one accepted phrase"),
        ({"software": _answer("absent", "P21")}, "no accepted phrases"),
        ({"software": _answer("maybe", "P21")}, "answer"),
        ({"payroll": _answer("present", "P21")}, "pieces"),
        ({"software": _answer("present", "P21") | {"source": ""}}, "source"),
        ({}, "pieces"),
    ],
)
def test_a_wrong_answer_is_refused(pieces: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        _sheet(("acme.com", pieces))


def test_a_sheet_names_each_labelled_company_once() -> None:
    pieces = {"software": _answer("present", "P21")}

    with pytest.raises(ValidationError, match=r"duplicate domain acme\.com"):
        _sheet(("acme.com", pieces), ("https://www.acme.com/", pieces))
    assert _sheet(("b.com", pieces)).unknown({"acme.com"}) == ["b.com"]


async def test_each_piece_gets_one_of_five_results() -> None:
    snapshot, _ = await _record()
    sheet = _sheet(
        (
            "acme.com",
            {
                "software": _answer("present", "Epicor", "prophet  21"),
                "quoting_ordering": _answer("present", "fax"),
                "ownership": _answer("present", "family-owned"),
                "hiring": _answer("absent"),
            },
        ),
        ("b.com", {"hiring": _answer("absent")}),
    )

    result = compare_research(sheet, snapshot)

    assert {p.piece: p.match for p in result.pieces} == {
        "software": "matching",
        "quoting_ordering": "not_matching",
        "ownership": "missed",
        "hiring": "rightly_not_found",
    }
    assert result.by_piece["software"]["matching"] == 1
    assert sum(result.by_piece["staff_locations"].values()) == 0
    # Only what a person has to read is repeated.
    assert [bool(p.found) for p in result.pieces] == [True, False, False, False]
    assert [(c.domain, c.reason) for c in result.skipped] == [("b.com", "not recorded")]

    absent = _sheet(("acme.com", {"software": _answer("absent")}))
    [wrong] = compare_research(absent, snapshot).pieces
    assert wrong.match == "wrongly_claimed"
    assert wrong.found[0].url == "https://www.epicor.com/acme"


async def test_a_phrase_counts_only_as_whole_words() -> None:
    snapshot, _ = await _record()

    [piece] = compare_research(
        _sheet(("acme.com", {"software": _answer("present", "Prophet 2")})), snapshot
    ).pieces

    assert piece.match == "not_matching"


# --- the command ------------------------------------------------------------------


_ENV = {
    "LEADGEN_POSTGRES__DSN": "postgresql+asyncpg://u:hunter2@localhost:1/leadgen",
    "LEADGEN_REDIS__URL": "redis://localhost:1/0",
    "LEADGEN_TAVILY__API_KEY": "tvly-test",
    "LEADGEN_LLM__API_KEY": "sk-test",
    "LEADGEN_EMBEDDING__API_KEY": "sk-test",
    "LEADGEN_QDRANT__URL": "http://localhost:1",
    "LEADGEN_QDRANT__API_KEY": "qdrant-test",
    "LEADGEN_QUALIFICATION__PROMPT_VERSION": "v5",
    "LEADGEN_RESEARCH__MODE": "agent",
}


class Pipelines:
    """What each ``eval run`` gets instead of real clients, in order."""

    def __init__(self) -> None:
        self.next: list[PipelineDeps] = []

    async def build(self, settings: Settings, **_: Any) -> PipelineDeps:
        return self.next.pop(0)


@pytest.fixture
def pipelines(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Pipelines:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "configure_telemetry", lambda *_a, **_k: None)
    for key, value in _ENV.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    fake = Pipelines()
    monkeypatch.setattr(eval_command, "build_pipeline_deps", fake.build)

    async def close(deps: object) -> None:
        return None

    monkeypatch.setattr(eval_command, "close_pipeline_deps", close)
    _write_labels(tmp_path / "labels.toml")
    return fake


def _write_labels(path: Path) -> None:
    lines = ["schema_version = 1"]
    names = ["acme.com"] + [f"site{n}.com" for n in range(sum(QUOTAS.values()))]
    for category, minimum in QUOTAS.items():
        for _ in range(minimum):
            case = _case(names.pop(0), category).model_dump(mode="json")
            lines.append("[[case]]")
            for key, value in case.items():
                if value is not None:
                    text = value if key == "verified_on" else json.dumps(value)
                    lines.append(f"{key} = {text}")
    path.write_text("\n".join(lines), encoding="utf-8")


def _run(*extra: str) -> int:
    return cli.main(
        ["eval", "run", "--labels", "labels.toml", "--domain", "acme.com", *extra]
    )


def test_record_replay_and_compare_with_the_answers(
    pipelines: Pipelines, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = agent_settings()
    pipelines.next = [_live(settings, _research()), _offline(settings)]

    assert _run("--record", "snap.json") == 1  # a selection is never scored
    recorded = capsys.readouterr()
    assert "research by agent with model" in recorded.err
    assert "wrote snapshot snap.json companies=1 with_evidence=1 sha256=" in (
        recorded.err
    )
    assert json.loads(Path("snap.json").read_text())["schema_version"] == 3

    assert _run("--replay", "snap.json") == 1
    replayed = capsys.readouterr()
    assert "acme.com found=2/7" in replayed.err
    hashes = [
        json.loads(text)["report"]["outcomes"][0]["context_sha256"]
        for text in (recorded.out, replayed.out)
    ]
    assert hashes[0] == hashes[1] is not None

    Path("answers.toml").write_text(
        """schema_version = 1
[[company]]
domain = "acme.com"
[company.pieces.software]
answer = "present"
accepted = ["Prophet 21"]
source = "https://www.epicor.com/acme"
note = "A customer story."
""",
        encoding="utf-8",
    )
    common = ["eval", "research", "--replay", "snap.json", "--labels", "labels.toml"]
    # No pipeline is left: this command must not ask for one.
    assert cli.main([*common, "--answers", "answers.toml"]) == 0
    compared = capsys.readouterr()
    assert json.loads(compared.out)["by_piece"]["software"]["matching"] == 1
    assert "compared with the answers: 1 companies" in compared.err


def test_schemas_and_modes_do_not_mix(
    pipelines: Pipelines,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = agent_settings()
    pipelines.next = [_live(settings, _research())]
    old = str(_REPO / "tests/golden/pages_snapshot_v2.json")
    assert _run("--record", "snap.json") == 1

    assert _run("--replay", "snap.json", "--replay", old) == 2
    assert "do not mix" in capsys.readouterr().err

    assert _run("--replay", old) == 2
    assert "recorded in pages mode, but research.mode is agent" in (
        capsys.readouterr().err
    )
    assert cli.main(["eval", "research", "--replay", old, "--labels", "labels.toml"])

    monkeypatch.setenv("LEADGEN_RESEARCH__MODE", "pages")
    get_settings.cache_clear()
    assert _run("--replay", "snap.json") == 2
    assert "recorded in agent mode, but research.mode is pages" in (
        capsys.readouterr().err
    )


def test_an_answer_for_a_company_without_a_label_is_refused(
    pipelines: Pipelines, capsys: pytest.CaptureFixture[str]
) -> None:
    Path("answers.toml").write_text(
        """schema_version = 1
[[company]]
domain = "stranger.com"
[company.pieces.hiring]
answer = "absent"
source = "https://stranger.com/"
note = "No careers page."
""",
        encoding="utf-8",
    )

    assert (
        cli.main(
            [
                *["eval", "research", "--replay", "x.json"],
                *["--labels", "labels.toml", "--answers", "answers.toml"],
            ]
        )
        == 2
    )
    assert "stranger.com" in capsys.readouterr().err


def test_the_labels_file_names_the_sites_that_refuse_us() -> None:
    """Only the architect moves a company there, on evidence from a visit (R1)."""
    cases = load_eval_set(_REPO / "eval" / "labels.toml").cases

    assert {c.domain for c in cases if c.category == "closed_to_us"} == {
        "bartlettbearing.com",
        "blackandco.com",
        "bolt.com.au",
        "inlandindustrial.ca",
        "teamarg.com",
    }
