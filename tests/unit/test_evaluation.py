"""LG-013 U32: label validation, scoring (P1-P9), the cost guard and the CLI."""

import json
import re
import tomllib
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, cast

import pytest
from pydantic import ValidationError

import leadgen.cli.commands.eval as eval_command
import leadgen.services.evaluation as evaluation
from leadgen import cli
from leadgen.agents.deps import QualificationDeps
from leadgen.config.settings import ResearchConfig, get_settings
from leadgen.domain.enums import LeadStatus
from leadgen.domain.errors import UpstreamError
from leadgen.domain.schemas import (
    CompanyQualificationV2,
    CompanyQualificationV5,
    NormalizedDomain,
    QualificationResult,
    SourceQuote,
)
from leadgen.services.assessment import (
    Assessment,
    AssessmentDone,
    AssessmentFailed,
)
from leadgen.services.deps import PipelineDeps
from leadgen.services.evaluation import (
    CATEGORIES,
    CATEGORY_EXPECTATION,
    GROUNDING_ERRORS_MAX,
    QUOTAS,
    SIZE_RANGES,
    CaseOutcome,
    EvalCase,
    EvalReport,
    EvalSet,
    coverage_lines,
    coverage_totals,
    load_eval_set,
    max_credits_per_case,
    run_eval,
    score,
)
from leadgen.services.research import ResearchTrace
from tests.support.pipeline import document

_REPO = Path(__file__).parents[2]
_NOTE = "Observed an operating site with a 2026 copyright."


# Categories with a minimum above zero.
_NEEDED = sorted(category for category, minimum in QUOTAS.items() if minimum)


def _size_fields(category: str) -> dict[str, Any]:
    """The size fields a category must have, inside its range."""
    employees = {"positive_target": 100, "mid_size": 300, "too_big": 5000}.get(category)
    if employees is None:
        return {}
    return {
        "employees": employees,
        "employees_year": 2026,
        "size_source": "own page: number of employees",
    }


def _case_dict(domain: str, category: str, *, reviewed: bool = True) -> dict[str, Any]:
    expected, error_type = CATEGORY_EXPECTATION[category]  # type: ignore[index]
    case: dict[str, Any] = {
        "domain": domain,
        "category": category,
        "expected": expected,
        "reviewed": reviewed,
        "verified_on": date(2026, 12, 7),
        "note": _NOTE,
    }
    if error_type is not None:
        case["expected_error_type"] = error_type
    return case | _size_fields(category)


def _full_cases(*, reviewed: bool = True) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    n = 0
    for category, minimum in QUOTAS.items():
        for _ in range(minimum):
            cases.append(_case_dict(f"site{n}.com", category, reviewed=reviewed))
            n += 1
    extra = 30 - len(cases)
    for _ in range(max(extra, 0)):
        cases.append(_case_dict(f"site{n}.com", "positive_target", reviewed=reviewed))
        n += 1
    return cases


def _set(cases: list[dict[str, Any]]) -> EvalSet:
    return EvalSet.model_validate({"schema_version": 1, "case": cases})


# --- labels ------------------------------------------------------------------


def test_a_complete_set_validates_and_normalizes_domains() -> None:
    cases = _full_cases()
    cases[0]["domain"] = "https://WWW.Site0.com/path"

    eval_set = _set(cases)

    assert eval_set.cases[0].domain == "site0.com"
    assert len(eval_set.cases) >= 30


def test_fewer_than_thirty_cases_are_rejected() -> None:
    with pytest.raises(ValidationError, match="at least 30"):
        _set(_full_cases()[:29])


@pytest.mark.parametrize("category", _NEEDED)
def test_each_category_quota_is_enforced(category: str) -> None:
    cases = [c for c in _full_cases() if c["category"] != category]
    # Keep the total above the minimum so only the quota can fail.
    n = 1000
    while len(cases) < 40:
        cases.append(_case_dict(f"filler{n}.com", "positive_target"))
        n += 1
    short = [c for c in cases if c["category"] == category]
    assert len(short) == 0 or category == "positive_target"
    if category == "positive_target":
        cases = [c for c in cases if c["category"] != "positive_target"]
        cases += [_case_dict(f"pos{i}.com", "positive_target") for i in range(9)]
        cases += [_case_dict(f"pad{i}.com", "directory") for i in range(20)]
    with pytest.raises(ValidationError, match="quota"):
        _set(cases)


def test_duplicate_domains_are_rejected_after_normalization() -> None:
    cases = _full_cases()
    cases[1]["domain"] = "http://www.site0.com"

    with pytest.raises(ValidationError, match=r"duplicate domain site0\.com"):
        _set(cases)


def test_an_invalid_domain_is_rejected() -> None:
    cases = _full_cases()
    cases[0]["domain"] = "localhost"

    with pytest.raises(ValidationError, match="not valid"):
        _set(cases)


def test_failed_requires_an_error_type_and_others_forbid_one() -> None:
    parked = _case_dict("a.com", "parked")
    del parked["expected_error_type"]
    with pytest.raises(ValidationError, match="requires expected_error_type"):
        EvalCase.model_validate(parked)

    positive = _case_dict("b.com", "positive_target")
    positive["expected_error_type"] = "ParkedDomain"
    with pytest.raises(ValidationError, match="only for expected FAILED"):
        EvalCase.model_validate(positive)


@pytest.mark.parametrize(
    ("category", "expected", "error_type"),
    [
        ("positive_target", "NOT_QUALIFIED", None),
        ("directory", "QUALIFIED", None),
        ("parked", "FAILED", "DomainRedirected"),
        ("redirect", "FAILED", "ParkedDomain"),
        ("blog_media", "FAILED", "ParkedDomain"),
        ("mid_size", "NOT_QUALIFIED", None),
        ("too_big", "QUALIFIED", None),
        ("manufacturer", "QUALIFIED", None),
        ("vendor", "QUALIFIED", None),
        ("already_automated", "QUALIFIED", None),
    ],
)
def test_a_case_must_match_what_its_category_expects(
    category: str, expected: str, error_type: str | None
) -> None:
    case = _case_dict("a.com", "positive_target") | {
        "category": category,
        "expected": expected,
        "expected_error_type": error_type,
    }
    with pytest.raises(ValidationError, match="must expect"):
        EvalCase.model_validate(case)


def test_unknown_fields_and_short_notes_are_rejected() -> None:
    with pytest.raises(ValidationError):
        EvalCase.model_validate(_case_dict("a.com", "directory") | {"extra": 1})
    with pytest.raises(ValidationError):
        EvalCase.model_validate(_case_dict("a.com", "directory") | {"note": "short"})


@pytest.mark.parametrize(
    ("category", "employees", "allowed"),
    [
        ("positive_target", 19, False),
        ("positive_target", 20, True),
        ("positive_target", 250, True),
        ("positive_target", 251, False),
        ("mid_size", 250, False),
        ("mid_size", 251, True),
        ("mid_size", 500, True),
        ("mid_size", 501, False),
        ("too_big", 500, False),
        ("too_big", 501, True),
        ("manufacturer", 1, True),
        ("vendor", 90_000, True),
    ],
)
def test_the_size_must_be_in_the_range_of_the_category(
    category: str, employees: int, allowed: bool
) -> None:
    case = _case_dict("a.com", category) | {
        "employees": employees,
        "employees_year": 2026,
        "size_source": "own page",
    }
    if allowed:
        assert EvalCase.model_validate(case).employees == employees
        return
    with pytest.raises(ValidationError, match=f"category {category} needs") as caught:
        EvalCase.model_validate(case)
    # The rule names its limits, never the rejected value.
    assert f" {employees} " not in str(caught.value)


@pytest.mark.parametrize("category", ["positive_target", "manufacturer"])
@pytest.mark.parametrize("missing", ["employees", "employees_year", "size_source"])
def test_the_size_fields_come_together_or_not_at_all(
    category: str, missing: str
) -> None:
    case = _case_dict("a.com", category) | {
        "employees": 100,
        "employees_year": 2026,
        "size_source": "a source that stays private",
    }
    del case[missing]

    with pytest.raises(ValidationError, match="together or not at all") as caught:
        EvalCase.model_validate(case)
    assert "stays private" not in str(caught.value)


@pytest.mark.parametrize("category", sorted(SIZE_RANGES))
def test_three_categories_require_a_size(category: str) -> None:
    case = _case_dict("a.com", category)
    for key in ("employees", "employees_year", "size_source"):
        del case[key]

    with pytest.raises(ValidationError, match=f"{category} requires employees"):
        EvalCase.model_validate(case)
    # Every other category may leave it out.
    assert EvalCase.model_validate(_case_dict("a.com", "vendor")).employees is None


@pytest.mark.parametrize(
    "wrong",
    [
        {"employees": 0},
        {"employees_year": 1999},
        {"employees_year": 2101},
        {"size_source": "page"},
        {"size_source": "x" * 301},
    ],
)
def test_the_size_fields_have_limits(wrong: dict[str, Any]) -> None:
    size = {"employees": 5, "employees_year": 2026, "size_source": "own page"}
    good = _case_dict("a.com", "vendor") | size
    assert EvalCase.model_validate(good).size_source == "own page"

    with pytest.raises(ValidationError):
        EvalCase.model_validate(good | wrong)


def test_the_category_minimums() -> None:
    assert QUOTAS == {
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
        # LG-020: none is needed, and none is in the labels file.
        "closed_to_us": 0,
    }
    assert set(CATEGORIES) == set(QUOTAS) == set(CATEGORY_EXPECTATION)


@pytest.mark.parametrize("category", _NEEDED)
def test_one_case_below_a_minimum_is_rejected(category: str) -> None:
    cases = _full_cases()
    cases.remove(next(c for c in cases if c["category"] == category))

    with pytest.raises(ValidationError, match=f"quota not met: {category}"):
        _set(cases)


def test_select_filters_by_category_and_limit() -> None:
    eval_set = _set(_full_cases())

    assert {c.category for c in eval_set.select(category="parked")} == {"parked"}
    assert len(eval_set.select(limit=5)) == 5
    assert len(eval_set.select(category="directory", limit=2)) == 2
    assert len(eval_set.select()) == len(eval_set.cases)


def test_the_repository_labels_file_validates() -> None:
    """The proposed labels must always satisfy the rules, reviewed or not."""
    eval_set = load_eval_set(_REPO / "eval" / "labels.toml")

    assert Counter(c.category for c in eval_set.cases) == {
        "positive_target": 14,
        "mid_size": 2,
        "too_big": 9,
        "manufacturer": 5,
        "vendor": 4,
        "already_automated": 2,
        "not_a_fit": 4,
        "blog_media": 3,
        "directory": 4,
        "parked": 3,
        "redirect": 3,
        "registered_agent_or_placeholder": 3,
        "closed_to_us": 5,
    }
    assert all(c.note and c.verified_on <= date.today() for c in eval_set.cases)
    companyname = next(c for c in eval_set.cases if c.domain == "companyname.com")
    assert companyname.category == "redirect"
    assert companyname.expected_error_type == "DomainRedirected"


def test_the_repository_labels_file_has_only_expected_keys() -> None:
    raw = tomllib.loads((_REPO / "eval" / "labels.toml").read_text(encoding="utf-8"))

    assert set(raw) == {"schema_version", "case"}
    assert all(
        set(case)
        <= {
            "domain",
            "category",
            "expected",
            "expected_error_type",
            "reviewed",
            "verified_on",
            "note",
            "employees",
            "employees_year",
            "size_source",
        }
        for case in raw["case"]
    )


def test_the_readme_records_24_labelled_domains() -> None:
    readme = (_REPO / "eval" / "README.md").read_text(encoding="utf-8")
    blocks = re.findall(r"```sh\n(.*?)```", readme, flags=re.DOTALL)
    (command,) = [b for b in blocks if "--record eval/snapshots/lg017" in b]

    domains = re.findall(r"--domain (\S+)", command)

    assert len(domains) == len(set(domains)) == 24
    labelled = {c.domain for c in load_eval_set(_REPO / "eval" / "labels.toml").cases}
    assert set(domains) <= labelled


# --- scoring -----------------------------------------------------------------


def _outcome(
    domain: str,
    category: str,
    status: str,
    *,
    error_type: str | None = None,
    first_party: int = 0,
    total: int = 0,
    name: str | None = None,
    reviewed: bool = True,
    grounding_error: bool = False,
    employees: int | None = None,
    locations: int | None = None,
) -> CaseOutcome:
    expected, expected_error = CATEGORY_EXPECTATION[category]  # type: ignore[index]
    return CaseOutcome.model_validate(
        {
            "domain": domain,
            "category": category,
            "expected": expected,
            "expected_error_type": expected_error,
            "reviewed": reviewed,
            "status": status,
            "error_type": error_type,
            "score": 8 if status in ("QUALIFIED", "DISQUALIFIED") else None,
            "quotes_total": total,
            "quotes_first_party": first_party,
            "company_name": name,
            "grounding_error": grounding_error,
            "visible_employees": employees,
            "visible_locations": locations,
        }
    )


def _good_outcomes() -> list[CaseOutcome]:
    outcomes: list[CaseOutcome] = []
    for i in range(10):
        outcomes.append(
            _outcome(
                f"p{i}.com",
                "positive_target",
                "QUALIFIED",
                first_party=3,
                total=3,
                name=f"Pos {i}",
            )
        )
    outcomes += [_outcome(f"n{i}.com", "not_a_fit", "DISQUALIFIED") for i in range(4)]
    outcomes += [
        _outcome(f"k{i}.com", "parked", "FAILED", error_type="ParkedDomain")
        for i in range(3)
    ]
    outcomes += [
        _outcome(f"r{i}.com", "redirect", "FAILED", error_type="DomainRedirected")
        for i in range(3)
    ]
    outcomes += [_outcome(f"d{i}.com", "directory", "DISQUALIFIED") for i in range(4)]
    outcomes += [_outcome(f"m{i}.com", "mid_size", "QUALIFIED") for i in range(2)]
    outcomes += [
        _outcome(f"w{i}x.com", category, "DISQUALIFIED")
        for i, category in enumerate(
            ("too_big", "manufacturer", "vendor", "already_automated")
        )
    ]
    return outcomes


def _report(outcomes: list[CaseOutcome], **overrides: Any) -> EvalReport:
    fields: dict[str, Any] = {
        "prompt_version": "v2",
        "cases_planned": len(outcomes),
        "filtered": False,
        "outcomes": outcomes,
        "tavily_credits": 0,
        "llm_requests": 0,
        "aborted": None,
    }
    return EvalReport.model_validate(fields | overrides)


def _passed(verdict: evaluation.EvalVerdict) -> dict[str, bool]:
    return {c.id: c.passed for c in verdict.criteria}


def test_a_clean_run_passes_every_criterion() -> None:
    verdict = score(_report(_good_outcomes()))

    assert verdict.verdict == "PASS"
    assert verdict.reasons == []
    assert _passed(verdict) == dict.fromkeys(
        ("P1", "P2", "P3", "P4", "P5", "P6", "P7", "P8", "P9"), True
    )


def test_p1_fails_on_the_wrong_error_type() -> None:
    outcomes = _good_outcomes()
    outcomes[14] = _outcome("k0.com", "parked", "FAILED", error_type="DomainRedirected")

    verdict = score(_report(outcomes))

    assert verdict.verdict == "FAIL"
    assert not _passed(verdict)["P1"]
    assert "k0.com" in next(c for c in verdict.criteria if c.id == "P1").detail


def test_p1_fails_when_a_parked_case_is_not_failed_at_all() -> None:
    outcomes = _good_outcomes()
    outcomes[14] = _outcome("k0.com", "parked", "QUALIFIED", first_party=1, total=1)

    assert not _passed(score(_report(outcomes)))["P1"]


def test_p2_fails_when_a_real_company_hits_an_identity_check() -> None:
    outcomes = _good_outcomes()
    outcomes[0] = _outcome(
        "p0.com", "positive_target", "FAILED", error_type="UnsafeAddress"
    )

    verdict = score(_report(outcomes))

    assert not _passed(verdict)["P2"]
    assert not _passed(verdict)["P3"] or _passed(verdict)["P3"]  # recall also dips


def test_p2_ignores_non_identity_failures() -> None:
    outcomes = _good_outcomes()
    outcomes[10] = _outcome("n0.com", "not_a_fit", "FAILED", error_type="NoEvidence")

    assert _passed(score(_report(outcomes)))["P2"]


@pytest.mark.parametrize(("qualified", "passes"), [(7, True), (6, False)])
def test_p3_recall_threshold_is_seventy_percent(qualified: int, passes: bool) -> None:
    outcomes = _good_outcomes()
    for i in range(qualified, 10):
        outcomes[i] = _outcome(f"p{i}.com", "positive_target", "DISQUALIFIED")

    assert _passed(score(_report(outcomes)))["P3"] is passes


def test_p4_precision_threshold_is_eighty_percent() -> None:
    outcomes = _good_outcomes()
    # 10 true positives plus 2 wrong QUALIFIED: 10/12 = 0.83 passes.
    outcomes += [
        _outcome(f"x{i}.com", "not_a_fit", "QUALIFIED", first_party=1, total=1)
        for i in range(2)
    ]
    assert _passed(score(_report(outcomes)))["P4"]
    # Three wrong: 10/13 = 0.77 fails.
    outcomes.append(
        _outcome("x9.com", "not_a_fit", "QUALIFIED", first_party=1, total=1)
    )
    assert not _passed(score(_report(outcomes)))["P4"]


@pytest.mark.parametrize(
    "category", ["directory", "registered_agent_or_placeholder", "blog_media"]
)
def test_p5_fails_when_an_unwanted_category_qualifies(category: str) -> None:
    outcomes = _good_outcomes()
    outcomes.append(_outcome("bad.com", category, "QUALIFIED", first_party=1, total=1))

    assert not _passed(score(_report(outcomes)))["P5"]


def test_p6_needs_ninety_percent_first_party_quotes() -> None:
    outcomes = _good_outcomes()
    # 30 quotes in total: 27 first-party is exactly 0.90 and passes.
    outcomes[0] = _outcome(
        "p0.com", "positive_target", "QUALIFIED", first_party=0, total=3, name="Pos 0"
    )
    assert _passed(score(_report(outcomes)))["P6"]
    # 24 of 30 is 0.80 and fails.
    outcomes[1] = _outcome(
        "p1.com", "positive_target", "QUALIFIED", first_party=0, total=3, name="Pos 1"
    )
    assert not _passed(score(_report(outcomes)))["P6"]


def test_p6_fails_on_prompt_v1_even_with_good_counts() -> None:
    verdict = score(_report(_good_outcomes(), prompt_version="v1"))

    assert not _passed(verdict)["P6"]
    assert verdict.verdict == "FAIL"


def test_p7_fails_when_a_company_name_keeps_a_legal_suffix() -> None:
    outcomes = _good_outcomes()
    outcomes[0] = _outcome(
        "p0.com",
        "positive_target",
        "QUALIFIED",
        first_party=3,
        total=3,
        name="Acme Holdings LLC",
    )

    assert not _passed(score(_report(outcomes)))["P7"]


def _detail(verdict: evaluation.EvalVerdict, cid: str) -> str:
    return next(c.detail for c in verdict.criteria if c.id == cid)


@pytest.mark.parametrize(
    "category", ["mid_size", "too_big", "manufacturer", "vendor", "already_automated"]
)
def test_p2_covers_every_kind_of_real_company(category: str) -> None:
    outcomes = _good_outcomes()
    outcomes.append(_outcome("real.com", category, "FAILED", error_type="ParkedDomain"))

    verdict = score(_report(outcomes))

    assert not _passed(verdict)["P2"]
    assert "real.com" in _detail(verdict, "P2")


def test_p3_counts_only_the_positive_targets() -> None:
    # 11 of 15 is 0.73 and passes, 10 of 15 is 0.67 and fails; mid_size is no help.
    outcomes = _good_outcomes()
    outcomes += [
        _outcome(f"q{i}.com", "positive_target", "DISQUALIFIED") for i in range(4)
    ]
    more = _outcome("q9.com", "positive_target", "QUALIFIED", first_party=1, total=1)
    assert _passed(score(_report([*outcomes, more])))["P3"]
    less = _outcome("q9.com", "positive_target", "DISQUALIFIED")
    assert not _passed(score(_report([*outcomes, less])))["P3"]


def test_p4_leaves_out_mid_size_cases() -> None:
    outcomes = _good_outcomes()
    outcomes += [_outcome(f"mm{i}.com", "mid_size", "QUALIFIED") for i in range(10)]

    verdict = score(_report(outcomes))

    assert verdict.verdict == "PASS"
    assert "(10/10)" in _detail(verdict, "P4")


def test_an_excused_giant_leaves_p4_and_p9_alone_and_is_noted() -> None:
    outcomes = _good_outcomes()
    outcomes += [
        _outcome("quiet.com", "too_big", "QUALIFIED"),
        _outcome("small-looking.com", "too_big", "QUALIFIED", employees=80),
    ]

    verdict = score(_report(outcomes))

    assert verdict.verdict == "PASS"
    assert "(10/10)" in _detail(verdict, "P4")
    assert verdict.notes == [
        "2 too_big QUALIFIED but excused, no page states a size over the limit: "
        "quiet.com, small-looking.com"
    ]


def test_a_visible_giant_counts_against_p4_and_p9() -> None:
    outcomes = _good_outcomes()
    outcomes += [
        _outcome(f"giant{i}.com", "too_big", "QUALIFIED", employees=9000)
        for i in range(3)
    ]

    verdict = score(_report(outcomes))

    assert not _passed(verdict)["P4"]
    assert "(10/13)" in _detail(verdict, "P4")
    assert not _passed(verdict)["P9"]
    assert "giant0.com, giant1.com, giant2.com" in _detail(verdict, "P9")
    assert verdict.notes == []


@pytest.mark.parametrize(
    ("employees", "locations", "passes"),
    [
        (500, None, True),
        (501, None, False),
        (None, 49, True),
        (None, 50, False),
        (500, 49, True),
        (80, 50, False),
        (501, 7, False),
    ],
)
def test_p9_starts_exactly_over_the_size_limits(
    employees: int | None, locations: int | None, passes: bool
) -> None:
    outcomes = [
        *_good_outcomes(),
        _outcome(
            "g.com", "too_big", "QUALIFIED", employees=employees, locations=locations
        ),
    ]

    verdict = score(_report(outcomes))

    assert _passed(verdict)["P9"] is passes
    # Either excused and noted, or counted: never both, never neither.
    assert bool(verdict.notes) is passes


def test_a_visible_giant_that_is_not_qualified_is_fine() -> None:
    outcomes = [
        *_good_outcomes(),
        _outcome("g.com", "too_big", "DISQUALIFIED", employees=9000),
    ]

    assert score(_report(outcomes)).verdict == "PASS"


@pytest.mark.parametrize(
    ("qualified", "passes"),
    [
        ((), True),
        (("vendor",), True),
        (("vendor", "vendor"), False),
        (("manufacturer", "already_automated"), False),
    ],
)
def test_p8_allows_one_company_of_the_wrong_kind(
    qualified: tuple[str, ...], passes: bool
) -> None:
    outcomes = _good_outcomes()
    outcomes += [
        _outcome(f"w{i}.com", category, "QUALIFIED")
        for i, category in enumerate(qualified)
    ]

    verdict = score(_report(outcomes))

    assert _passed(verdict)["P8"] is passes
    assert _passed(verdict)["P4"]
    assert all(f"w{i}.com" in _detail(verdict, "P8") for i in range(len(qualified)))


@pytest.mark.parametrize("category", ["too_big", "vendor", "mid_size"])
def test_an_error_in_a_new_group_counts_as_not_qualified(category: str) -> None:
    outcomes = [
        *_good_outcomes(),
        _outcome("e.com", category, "ERROR", error_type="UpstreamError", employees=900),
    ]

    verdict = score(_report(outcomes))

    assert verdict.verdict == "INCOMPLETE"
    assert verdict.reasons == ["1 cases ended in a provider error"]
    assert all(_passed(verdict).values())


def test_a_mid_size_case_that_was_not_qualified_is_only_noted() -> None:
    outcomes = _good_outcomes()
    outcomes += [
        _outcome("mm1.com", "mid_size", "DISQUALIFIED"),
        _outcome("mm2.com", "mid_size", "FAILED", error_type="NoEvidence"),
    ]

    verdict = score(_report(outcomes))

    assert verdict.verdict == "PASS"
    assert verdict.notes == [
        "2 mid_size not QUALIFIED: mm1.com (DISQUALIFIED), mm2.com (FAILED)"
    ]


def test_unreviewed_cases_of_the_new_groups_are_not_scored() -> None:
    outcomes = _good_outcomes()
    outcomes += [
        _outcome("u1.com", "too_big", "QUALIFIED", employees=9000, reviewed=False),
        _outcome("u2.com", "too_big", "QUALIFIED", reviewed=False),
        _outcome("u3.com", "vendor", "QUALIFIED", reviewed=False),
        _outcome("u4.com", "vendor", "QUALIFIED", reviewed=False),
        _outcome("u5.com", "mid_size", "DISQUALIFIED", reviewed=False),
    ]

    verdict = score(_report(outcomes))

    assert verdict.reasons == ["5 unreviewed cases"]
    assert all(_passed(verdict).values())
    assert verdict.notes == []


def test_unreviewed_cases_make_the_verdict_incomplete_and_are_not_scored() -> None:
    outcomes = _good_outcomes()
    outcomes.append(
        _outcome(
            "u.com", "directory", "QUALIFIED", first_party=1, total=1, reviewed=False
        )
    )

    verdict = score(_report(outcomes))

    assert verdict.verdict == "INCOMPLETE"
    assert "1 unreviewed cases" in verdict.reasons
    # The unreviewed QUALIFIED directory is not counted against P5.
    assert _passed(verdict)["P5"]


def test_a_filtered_or_partial_or_errored_or_aborted_run_is_incomplete() -> None:
    base = _good_outcomes()

    assert score(_report(base, filtered=True)).verdict == "INCOMPLETE"
    assert score(_report(base, cases_planned=len(base) + 1)).verdict == "INCOMPLETE"
    assert score(_report(base, aborted="llm requests 9 exceed 8")).verdict == (
        "INCOMPLETE"
    )
    errored = [
        *base,
        _outcome("e.com", "directory", "ERROR", error_type="UpstreamError"),
    ]
    verdict = score(_report(errored))
    assert verdict.verdict == "INCOMPLETE"
    assert any("provider error" in r for r in verdict.reasons)


# --- L5 amendment: one grounding error per run (LG-014-F1/S2) ------------------


def _grounding(domain: str, category: str = "positive_target") -> CaseOutcome:
    return _outcome(
        domain, category, "ERROR", error_type="UpstreamError", grounding_error=True
    )


def test_one_grounding_error_is_tolerated_and_counts_as_a_miss() -> None:
    outcomes = _good_outcomes()
    outcomes[0] = _grounding("p0.com")

    verdict = score(_report(outcomes))

    assert verdict.verdict == "PASS"
    assert verdict.reasons == []
    assert len(verdict.notes) == 1
    assert "p0.com" in verdict.notes[0]
    # Not qualified: it stays in the recall denominator.
    p3 = next(c for c in verdict.criteria if c.id == "P3")
    assert "(9/10)" in p3.detail


def test_a_grounding_error_can_still_fail_recall() -> None:
    outcomes = _good_outcomes()
    outcomes[0] = _grounding("p0.com")
    for i in (1, 2, 3):
        outcomes[i] = _outcome(f"p{i}.com", "positive_target", "DISQUALIFIED")

    verdict = score(_report(outcomes))

    assert verdict.verdict == "FAIL"
    assert not _passed(verdict)["P3"]


def test_two_grounding_errors_make_the_run_incomplete() -> None:
    outcomes = _good_outcomes()
    outcomes[0] = _grounding("p0.com")
    outcomes[1] = _grounding("p1.com")

    verdict = score(_report(outcomes))

    assert verdict.verdict == "INCOMPLETE"
    assert verdict.reasons == ["2 cases failed output grounding (at most 1 allowed)"]
    assert verdict.notes == []


def test_another_provider_error_still_makes_the_run_incomplete() -> None:
    outcomes = _good_outcomes()
    outcomes[0] = _grounding("p0.com")
    outcomes[1] = _outcome(
        "p1.com", "positive_target", "ERROR", error_type="UpstreamError"
    )

    verdict = score(_report(outcomes))

    assert verdict.verdict == "INCOMPLETE"
    assert verdict.reasons == ["1 cases ended in a provider error"]


def test_a_grounding_error_never_excuses_a_leaked_category() -> None:
    outcomes = _good_outcomes()
    outcomes[0] = _grounding("p0.com")
    outcomes.append(
        _outcome("leak.com", "blog_media", "QUALIFIED", first_party=2, total=2)
    )

    verdict = score(_report(outcomes))

    assert verdict.verdict == "FAIL"
    assert not _passed(verdict)["P5"]
    assert GROUNDING_ERRORS_MAX == 1


def test_a_run_without_errors_has_no_notes() -> None:
    assert score(_report(_good_outcomes())).notes == []


def test_a_filtered_run_is_never_scored() -> None:
    # Even a flawless selection must not yield PASS: it is a partial set.
    verdict = score(_report(_good_outcomes(), filtered=True))

    assert verdict.verdict == "INCOMPLETE"
    assert verdict.criteria == []
    assert verdict.reasons == ["filtered selection: not scored"]


def test_a_group_without_reviewed_cases_fails_its_criterion() -> None:
    only_directories = [_outcome("d.com", "directory", "DISQUALIFIED")]

    passed = _passed(score(_report(only_directories)))

    assert not passed["P1"]
    assert not passed["P3"]
    assert not passed["P4"]
    assert not passed["P6"]
    assert not passed["P8"]
    assert not passed["P9"]


# --- run_eval ----------------------------------------------------------------


class _NoDatabase:
    """Any use of the session factory fails the test: eval must not write."""

    def __call__(self, *_a: object, **_k: object) -> None:
        raise AssertionError("evaluation must not use the database")

    def __getattr__(self, name: str) -> None:
        raise AssertionError(f"evaluation must not use the database ({name})")


def _deps(*, retries: int = 2, version: str = "v2") -> PipelineDeps:
    settings = SimpleNamespace(
        research=ResearchConfig(),
        llm=SimpleNamespace(
            agent_retries=retries,
            model="openai:gpt-4o-mini",
            reasoning_effort=None,
        ),
        qualification=SimpleNamespace(prompt_version=version),
    )
    return cast(
        "PipelineDeps",
        SimpleNamespace(settings=settings, session_factory=_NoDatabase()),
    )


def _done(
    outcome: LeadStatus,
    *,
    first_party: int = 2,
    third_party: int = 1,
    name: str = "Acme",
    requests: int = 1,
) -> AssessmentDone:
    quotes = [
        SourceQuote(text=f"first {i}", url="https://a.com/x", is_first_party=True)
        for i in range(first_party)
    ] + [
        SourceQuote(text=f"third {i}", url="https://b.test/x", is_first_party=False)
        for i in range(third_party)
    ]
    qualification = CompanyQualificationV2(
        company_name=name,
        estimated_tech_maturity="Legacy",
        source_quotes=quotes,
        pain_points_detected=["Manual"],
        needs_automation=True,
        ai_readiness_score=8,
        personalized_pitch_angle="Pitch",
        reasoning="Reason",
    )
    assert outcome in (LeadStatus.QUALIFIED, LeadStatus.DISQUALIFIED)
    return AssessmentDone(
        result=QualificationResult(
            qualification=qualification,
            outcome=outcome,
            prompt_version="v2",
            model_name="openai:gpt-4o-mini",
            context_sha256="a" * 64,
        ),
        agent_requests=requests,
    )


def _patch_assess(
    monkeypatch: pytest.MonkeyPatch,
    answer: Callable[[NormalizedDomain], Assessment | Exception],
    *,
    credits: int = 2,
) -> list[NormalizedDomain]:
    seen: list[NormalizedDomain] = []

    async def fake(
        deps: PipelineDeps,
        domain: NormalizedDomain,
        *,
        trace: ResearchTrace,
        **_: object,
    ) -> Assessment:
        seen.append(domain)
        trace.credits += credits
        result = answer(domain)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(evaluation, "assess_domain", fake)
    return seen


def _cases(*domains_categories: tuple[str, str]) -> list[EvalCase]:
    return [
        EvalCase.model_validate(_case_dict(domain, category))
        for domain, category in domains_categories
    ]


async def test_run_eval_maps_each_assessment_to_an_outcome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def answer(domain: NormalizedDomain) -> Assessment:
        if domain == "a.com":
            return _done(LeadStatus.QUALIFIED)
        if domain == "b.com":
            return _done(LeadStatus.DISQUALIFIED, first_party=0, third_party=2)
        if domain == "c.com":
            return AssessmentFailed("ParkedDomain", "parked or for-sale page")
        return AssessmentFailed("NoEvidence", "no usable documents")

    seen = _patch_assess(monkeypatch, answer)
    cases = _cases(
        ("a.com", "positive_target"),
        ("b.com", "not_a_fit"),
        ("c.com", "parked"),
        ("d.com", "directory"),
    )

    report = await run_eval(_deps(), cases)

    assert seen == ["a.com", "b.com", "c.com", "d.com"]
    by_domain = {o.domain: o for o in report.outcomes}
    assert by_domain["a.com"].status == "QUALIFIED"
    assert (by_domain["a.com"].quotes_total, by_domain["a.com"].quotes_first_party) == (
        3,
        2,
    )
    assert by_domain["a.com"].company_name == "Acme"
    assert by_domain["a.com"].score == 8
    assert by_domain["b.com"].status == "DISQUALIFIED"
    assert by_domain["c.com"].status == "FAILED"
    assert by_domain["c.com"].error_type == "ParkedDomain"
    assert by_domain["d.com"].error_type == "NoEvidence"
    assert report.prompt_version == "v2"
    assert report.cases_planned == 4
    assert report.aborted is None
    # What each case's research spent, whatever came of it.
    assert report.tavily_credits == 8
    assert report.llm_requests == 2


@pytest.mark.parametrize("fails", [False, True])
async def test_run_eval_records_the_size_on_first_party_pages_only(
    monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    evidence = QualificationDeps.from_documents(
        domain="a.com",
        documents=[
            document("https://a.com/about", "Our 1,200 employees work hard."),
            document("https://www.a.com/find", "Visit any of our 60 branches."),
            document("https://news.test/a", "It has 9,000 employees, 700 stores."),
        ],
        min_source_quotes=1,
    )

    async def fake(
        deps: PipelineDeps,
        domain: NormalizedDomain,
        *,
        on_evidence: Callable[[QualificationDeps], None],
        **_: object,
    ) -> Assessment:
        if domain == "b.com":
            return AssessmentFailed("NoEvidence", "no usable documents")
        on_evidence(evidence)
        if fails:
            raise UpstreamError(
                service="llm", retryable=True, status_code=503, error_type="X"
            )
        return _done(LeadStatus.QUALIFIED)

    monkeypatch.setattr(evaluation, "assess_domain", fake)

    report = await run_eval(_deps(), _cases(("a.com", "too_big"), ("b.com", "vendor")))

    seen, unseen = report.outcomes
    assert seen.status == ("ERROR" if fails else "QUALIFIED")
    assert (seen.visible_employees, seen.visible_locations) == (1200, 60)
    assert (unseen.visible_employees, unseen.visible_locations) == (None, None)
    # Numbers only: no page text in the report.
    assert "work hard" not in report.model_dump_json()


def test_a_report_written_before_lg017_still_parses() -> None:
    old = _report(_good_outcomes()).model_dump(mode="json")
    for outcome in old["outcomes"]:
        del outcome["visible_employees"], outcome["visible_locations"]

    parsed = EvalReport.model_validate_json(json.dumps(old))

    assert parsed == _report(_good_outcomes())
    assert parsed.outcomes[0].visible_employees is None


async def test_run_eval_reports_a_provider_error_and_continues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def answer(domain: NormalizedDomain) -> Assessment | Exception:
        if domain == "a.com":
            return UpstreamError(
                service="tavily", retryable=True, status_code=503, error_type="X"
            )
        return _done(LeadStatus.QUALIFIED)

    _patch_assess(monkeypatch, answer)

    report = await run_eval(
        _deps(), _cases(("a.com", "directory"), ("b.com", "positive_target"))
    )

    assert [o.status for o in report.outcomes] == ["ERROR", "QUALIFIED"]
    assert report.outcomes[0].error_type == "UpstreamError"
    assert "503" not in report.model_dump_json()
    assert score(report).verdict == "INCOMPLETE"


@pytest.mark.parametrize(
    ("service", "error_type", "expected"),
    [
        # A rejected output needs a validator retry in the message history, which
        # only a real agent run produces: see tests/unit/test_eval_rejections.py.
        ("llm", "UnexpectedModelBehavior", False),
        ("llm", "RateLimitError", False),
        ("tavily", "UnexpectedModelBehavior", False),
    ],
)
async def test_run_eval_does_not_flag_other_provider_errors_as_grounding(
    monkeypatch: pytest.MonkeyPatch,
    service: Literal["llm", "tavily"],
    error_type: str,
    expected: bool,
) -> None:
    def answer(domain: NormalizedDomain) -> Assessment | Exception:
        return UpstreamError(
            service=service, retryable=False, status_code=429, error_type=error_type
        )

    _patch_assess(monkeypatch, answer)

    report = await run_eval(_deps(), _cases(("a.com", "positive_target")))

    assert report.outcomes[0].status == "ERROR"
    assert report.outcomes[0].grounding_error is expected
    assert "429" not in report.model_dump_json()


async def test_run_eval_aborts_when_llm_requests_exceed_the_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # agent_retries=0 allows 1 request per case; 2 cases allow 2 in total.
    _patch_assess(monkeypatch, lambda _d: _done(LeadStatus.QUALIFIED, requests=3))

    report = await run_eval(
        _deps(retries=0),
        _cases(("a.com", "positive_target"), ("b.com", "positive_target")),
    )

    assert len(report.outcomes) == 1
    assert report.aborted == "llm requests 3 exceed 2"
    verdict = score(report)
    assert verdict.verdict == "INCOMPLETE"
    assert "ran 1 of 2 cases" in verdict.reasons


async def test_run_eval_aborts_when_tavily_credits_exceed_the_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A case can cost 3 (map) + 1 (extract) + 1 (search) credits by default.
    assert max_credits_per_case(ResearchConfig()) == 5
    _patch_assess(monkeypatch, lambda _d: _done(LeadStatus.QUALIFIED), credits=6)

    report = await run_eval(_deps(), _cases(("a.com", "positive_target")))

    assert report.aborted == "tavily credits 6 exceed 5"


def _covered(domain: str, error_type: str | None = None, **fields: Any) -> CaseOutcome:
    coverage: dict[str, Any] = {
        "homepage_used": False,
        "page_types": (),
        "map_ran": False,
        "map_error": None,
        "extract_failed": 0,
        "extract_error": None,
        "fallback_ran": False,
        "fallback_error": None,
        "tavily_credits": 0,
    }
    status = "QUALIFIED" if error_type is None else "FAILED"
    outcome = _outcome(domain, "positive_target", status, error_type=error_type)
    return CaseOutcome.model_validate(
        outcome.model_dump() | {"coverage": coverage | fields}
    )


def test_coverage_totals_and_table() -> None:
    outcomes = [
        _covered(
            "a.com",
            homepage_used=True,
            page_types=("quote", "contact"),
            extract_failed=2,
            tavily_credits=1,
        ),
        _covered("b.com", page_types=("about",), map_ran=True, tavily_credits=4),
        _covered("c.com", "NoEvidence", map_ran=True, fallback_ran=True),
        _covered("d.com", "SiteUnreachable", map_ran=True, map_error="TimeoutError"),
        _covered("e.com", "ParkedDomain"),
    ]

    totals = coverage_totals(outcomes)

    assert totals.model_dump() == {
        "researched": 4,
        "homepage_used": 1,
        "friction_pages": 1,
        "page_types": {
            "quote": 1,
            "ordering": 0,
            "credit": 0,
            "careers": 0,
            "contact": 1,
            "about": 1,
            "integration": 0,
        },
        "map_ran": 3,
        "fallback_ran": 1,
        "extract_failures": 2,
        "no_evidence": 1,
        "site_unreachable": 1,
        "tavily_credits": 5,
    }
    lines = coverage_lines(_report(outcomes, coverage=totals))
    assert [line.split() for line in lines[2:7]] == [
        ["a.com", "yes", "-", "-", "2", "quote,contact", "-", "QUALIFIED", "-"],
        ["b.com", "-", "yes", "-", "-", "about", "-", "QUALIFIED", "-"],
        ["c.com", "-", "yes", "yes", "-", "-", "-", "NoEvidence", "-"],
        ["d.com", "-", "TimeoutError", "-", "-", "-", "-", "SiteUnreachable", "-"],
        ["e.com", "-", "-", "-", "-", "-", "-", "ParkedDomain", "-"],
    ]
    assert "friction_pages=1" in lines[7]
    assert "NoEvidence=1 SiteUnreachable=1 tavily_credits~5" in lines[9]


@pytest.mark.parametrize(
    ("employees", "locations", "shown"),
    [
        (9000, None, "emp 9000"),
        (None, 200, "loc 200"),
        (9000, 200, "emp 9000, loc 200"),
        (None, None, "-"),
    ],
)
def test_the_coverage_table_shows_the_visible_size(
    employees: int | None, locations: int | None, shown: str
) -> None:
    outcome = CaseOutcome.model_validate(
        _covered("a.com", page_types=("about",)).model_dump()
        | {"visible_employees": employees, "visible_locations": locations}
    )

    header, row = coverage_lines(_report([outcome]))[1:3]

    start = header.index("size")
    assert header[start:].split() == ["size", "result", "reasons"]
    assert row[start : header.index("result")].strip() == shown


def test_the_coverage_table_shows_the_rejection_reasons() -> None:
    rejected = CaseOutcome.model_validate(
        _covered("a.com").model_dump()
        | {
            "status": "DISQUALIFIED",
            "rejection_reasons": ("manufacturer", "low_score"),
        }
    )

    row = coverage_lines(_report([rejected]))[2]

    assert row.split()[-2:] == ["DISQUALIFIED", "manufacturer,low_score"]


async def test_a_v5_result_reports_its_type_sizes_and_reasons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    quote = "PRIVATE-QUOTE 1,200 staff"
    plain = _done(LeadStatus.DISQUALIFIED)
    v5 = CompanyQualificationV5.model_validate(
        plain.result.qualification.model_dump()
        | {
            "business_type": "manufacturer",
            "stated_employees": {
                "count": 1200,
                "text": quote,
                "url": "https://a.com/x",
            },
            "stated_locations": None,
            "rejection_reasons": ["manufacturer", "too_big"],
        }
    )
    done = replace(plain, result=plain.result.model_copy(update={"qualification": v5}))
    _patch_assess(monkeypatch, lambda d: done if d == "a.com" else plain)

    report = await run_eval(
        _deps(), _cases(("a.com", "manufacturer"), ("b.com", "manufacturer"))
    )

    first, second = report.outcomes
    assert first.business_type == "manufacturer"
    assert (first.stated_employees, first.stated_locations) == (1200, None)
    assert first.rejection_reasons == ("manufacturer", "too_big")
    assert second.business_type is None
    assert second.rejection_reasons is None
    assert quote not in report.model_dump_json()
    assert EvalReport.model_validate_json(report.model_dump_json()) == report


def test_coverage_is_not_a_criterion() -> None:
    plain = _good_outcomes()
    covered = [
        CaseOutcome.model_validate(
            o.model_dump() | {"coverage": _covered("x.com").coverage}
        )
        for o in plain
    ]

    assert score(_report(covered)) == score(_report(plain))


async def test_run_eval_never_touches_the_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_assess(monkeypatch, lambda _d: _done(LeadStatus.QUALIFIED))

    report = await run_eval(_deps(), _cases(("a.com", "positive_target")))

    assert len(report.outcomes) == 1


async def test_a_v1_result_counts_no_first_party_quotes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    done = _done(LeadStatus.QUALIFIED)
    v1 = done.result.qualification.model_dump() | {"source_quotes": ["q1", "q2"]}
    from leadgen.domain.schemas import CompanyQualification

    legacy = AssessmentDone(
        result=QualificationResult(
            qualification=CompanyQualification.model_validate(v1),
            outcome=LeadStatus.QUALIFIED,
            prompt_version="v1",
            model_name="openai:gpt-4o-mini",
            context_sha256="a" * 64,
        ),
        agent_requests=1,
    )
    _patch_assess(monkeypatch, lambda _d: legacy)

    report = await run_eval(_deps(version="v1"), _cases(("a.com", "positive_target")))

    assert (report.outcomes[0].quotes_total, report.outcomes[0].quotes_first_party) == (
        2,
        0,
    )


# --- CLI ---------------------------------------------------------------------

_REQUIRED_ENV = {
    "LEADGEN_POSTGRES__DSN": "postgresql+asyncpg://u:hunter2@localhost:1/leadgen",
    "LEADGEN_REDIS__URL": "redis://localhost:1/0",
    "LEADGEN_TAVILY__API_KEY": "tvly-test",
    "LEADGEN_LLM__API_KEY": "sk-test",
    "LEADGEN_EMBEDDING__API_KEY": "sk-test",
    "LEADGEN_QDRANT__URL": "http://localhost:1",
    "LEADGEN_QDRANT__API_KEY": "qdrant-test",
}


@pytest.fixture
def cli_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "configure_telemetry", lambda *_a, **_k: None)
    for key, value in _REQUIRED_ENV.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    return tmp_path


def _write_labels(path: Path, cases: list[dict[str, Any]]) -> Path:
    lines = ["schema_version = 1", ""]
    for case in cases:
        lines.append("[[case]]")
        for key, value in case.items():
            if isinstance(value, bool):
                lines.append(f"{key} = {str(value).lower()}")
            elif isinstance(value, int):
                lines.append(f"{key} = {value}")
            elif isinstance(value, date):
                lines.append(f"{key} = {value.isoformat()}")
            else:
                lines.append(f'{key} = "{value}"')
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def test_help_lists_the_eval_command(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["eval", "run", "--help"]) == 0
    assert "--labels" in capsys.readouterr().out


@pytest.mark.parametrize(
    "argv",
    [
        ["eval"],
        ["eval", "run"],
        ["eval", "run", "--labels", "x.toml", "--category", "nonsense"],
    ],
)
def test_bad_eval_usage_exits_2(argv: list[str]) -> None:
    assert cli.main(argv) == 2


def test_a_missing_labels_file_exits_2(
    cli_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["eval", "run", "--labels", str(cli_env / "none.toml")]) == 2
    assert "cannot read labels file" in capsys.readouterr().err


def test_a_malformed_labels_file_exits_2(
    cli_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = cli_env / "bad.toml"
    path.write_text("this is = not [valid", encoding="utf-8")

    assert cli.main(["eval", "run", "--labels", str(path)]) == 2
    assert "not valid TOML" in capsys.readouterr().err


def test_an_invalid_labels_file_exits_2_without_echoing_values(
    cli_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    case = _case_dict("secret-looking-value.com", "directory")
    path = _write_labels(cli_env / "few.toml", [case])

    assert cli.main(["eval", "run", "--labels", str(path)]) == 2

    err = capsys.readouterr().err
    assert "labels file" in err
    assert "at least 30 cases" in err
    assert "secret-looking-value" not in err


def test_an_unreviewed_run_exits_1_with_an_incomplete_report(
    cli_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = _write_labels(cli_env / "labels.toml", _full_cases(reviewed=False))
    calls: dict[str, Any] = {}

    async def fake_build(settings: Any, **kwargs: Any) -> object:
        calls["build"] = kwargs
        return SimpleNamespace(settings=settings)

    async def fake_close(deps: object) -> None:
        calls["closed"] = True

    async def fake_run(
        deps: Any, cases: Any, *, filtered: bool = False, **_: Any
    ) -> EvalReport:
        calls["cases"] = len(cases)
        calls["filtered"] = filtered
        return _report(
            [
                _outcome(c.domain, c.category, "DISQUALIFIED", reviewed=c.reviewed)
                for c in cases
            ]
        )

    monkeypatch.setattr(eval_command, "build_pipeline_deps", fake_build)
    monkeypatch.setattr(eval_command, "close_pipeline_deps", fake_close)
    monkeypatch.setattr(eval_command, "run_eval", fake_run)

    assert cli.main(["eval", "run", "--labels", str(path)]) == 1

    captured = capsys.readouterr()
    document = json.loads(captured.out)
    assert document["verdict"]["verdict"] == "INCOMPLETE"
    assert len(document["report"]["outcomes"]) == calls["cases"] == 46
    assert calls["build"] == {"prepare_store": False}
    assert calls["closed"] is True
    assert calls["filtered"] is False
    assert "hunter2" not in captured.out + captured.err


def test_a_subset_is_marked_filtered(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_labels(cli_env / "labels.toml", _full_cases())
    seen: dict[str, Any] = {}

    async def fake_build(settings: Any, **kwargs: Any) -> object:
        return SimpleNamespace(settings=settings)

    async def fake_close(deps: object) -> None:
        return None

    async def fake_run(
        deps: Any, cases: Any, *, filtered: bool = False, **_: Any
    ) -> EvalReport:
        seen["categories"] = {c.category for c in cases}
        seen["filtered"] = filtered
        return _report([], cases_planned=0, filtered=filtered)

    monkeypatch.setattr(eval_command, "build_pipeline_deps", fake_build)
    monkeypatch.setattr(eval_command, "close_pipeline_deps", fake_close)
    monkeypatch.setattr(eval_command, "run_eval", fake_run)

    code = cli.main(["eval", "run", "--labels", str(path), "--category", "parked"])

    assert code == 1
    assert seen == {"categories": {"parked"}, "filtered": True}
    assert json.loads(capsys.readouterr().out)["report"]["filtered"] is True


def test_a_passing_run_exits_0(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_labels(cli_env / "labels.toml", _full_cases())

    async def fake_build(settings: Any, **kwargs: Any) -> object:
        return SimpleNamespace(settings=settings)

    async def fake_close(deps: object) -> None:
        return None

    async def fake_run(
        deps: Any, cases: Any, *, filtered: bool = False, **_: Any
    ) -> EvalReport:
        return _report(_good_outcomes())

    monkeypatch.setattr(eval_command, "build_pipeline_deps", fake_build)
    monkeypatch.setattr(eval_command, "close_pipeline_deps", fake_close)
    monkeypatch.setattr(eval_command, "run_eval", fake_run)

    assert cli.main(["eval", "run", "--labels", str(path)]) == 0
    assert json.loads(capsys.readouterr().out)["verdict"]["verdict"] == "PASS"


def test_no_cases_selected_exits_2(
    cli_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_labels(cli_env / "labels.toml", _full_cases())

    assert cli.main(["eval", "run", "--labels", str(path), "--limit", "0"]) == 2
    assert "no cases selected" in capsys.readouterr().err


def _patched_cli(
    monkeypatch: pytest.MonkeyPatch, seen: dict[str, Any], *, rejected: int = 0
) -> None:
    async def fake_build(settings: Any, **kwargs: Any) -> object:
        return SimpleNamespace(settings=settings)

    async def fake_close(deps: object) -> None:
        return None

    async def fake_run(
        deps: Any, cases: Any, *, dump_dir: Path | None = None, **_: Any
    ) -> EvalReport:
        seen["dump_dir"] = dump_dir
        outcomes = _good_outcomes()
        for index in range(rejected):
            outcomes[index] = _outcome(
                f"p{index}.com",
                "positive_target",
                "ERROR",
                grounding_error=True,
            )
        return _report(outcomes)

    monkeypatch.setattr(eval_command, "build_pipeline_deps", fake_build)
    monkeypatch.setattr(eval_command, "close_pipeline_deps", fake_close)
    monkeypatch.setattr(eval_command, "run_eval", fake_run)


def test_dump_rejections_creates_the_directory_and_passes_it_on(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_labels(cli_env / "labels.toml", _full_cases())
    seen: dict[str, Any] = {}
    _patched_cli(monkeypatch, seen, rejected=1)
    target = cli_env / "eval" / "rejections" / "run1"

    cli.main(["eval", "run", "--labels", str(path), "--dump-rejections", str(target)])

    captured = capsys.readouterr()
    assert target.is_dir()
    assert seen["dump_dir"] == target
    assert f"rejection dumps written: 1 in {target}" in captured.err
    assert str(target) not in captured.out


def test_without_the_flag_no_dump_directory_is_passed(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write_labels(cli_env / "labels.toml", _full_cases())
    seen: dict[str, Any] = {}
    _patched_cli(monkeypatch, seen)

    cli.main(["eval", "run", "--labels", str(path)])

    assert seen["dump_dir"] is None


def test_an_unusable_dump_directory_exits_2_before_any_work(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_labels(cli_env / "labels.toml", _full_cases())
    seen: dict[str, Any] = {}
    _patched_cli(monkeypatch, seen)
    blocker = cli_env / "a-file"
    blocker.write_text("x", encoding="utf-8")

    code = cli.main(
        ["eval", "run", "--labels", str(path), "--dump-rejections", str(blocker)]
    )

    assert code == 2
    assert "cannot create the rejection dump directory" in capsys.readouterr().err
    assert "dump_dir" not in seen


def test_the_run_help_lists_dump_rejections(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["eval", "run", "--help"]) == 0
    assert "--dump-rejections" in capsys.readouterr().out
