import re
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, HttpUrl, TypeAdapter, ValidationError
from sqlalchemy import CheckConstraint, String

from leadgen.db.models import Lead, Run
from leadgen.domain import schemas
from leadgen.domain.enums import LeadStatus, RunStatus
from leadgen.domain.schemas import (
    DOMAIN_MAX_CHARS,
    DOMAIN_PATTERN,
    MAX_ATTEMPT,
    MAX_DETAIL_ERRORS,
    MAX_ERROR_MESSAGE_CHARS,
    MAX_PAGE_SIZE,
    MODEL_NAME_MAX,
    PROMPT_VERSION_MAX,
    RUN_CREATE_ADAPTER,
    SCORE_MAX,
    SCORE_MIN,
    SHA256_HEX_CHARS,
    CompanyQualification,
    DiscoveryPlan,
    DiscoveryQuery,
    DomainCandidate,
    ErrorLogEntry,
    LeadCounts,
    LeadDetail,
    LeadRead,
    NormalizedDomain,
    Page,
    QualificationResult,
    RunSummary,
    SectorRunRequest,
    SeedRunRequest,
)

_SRC = Path(__file__).resolve().parents[2] / "src"


def _qual(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "company_name": "Acme",
        "estimated_tech_maturity": "Modern",
        "ai_readiness_score": 7,
        "needs_automation": True,
        "pain_points_detected": ["Manual invoicing"],
        "source_quotes": ["We still invoice by hand."],
        "personalized_pitch_angle": "Automate invoicing.",
        "reasoning": "Manual processes are visible.",
    }
    data.update(overrides)
    return data


def _query(text: str = "ai automation agencies") -> dict[str, Any]:
    return {
        "query": text,
        "topic": "general",
        "time_range": None,
        "exclude_domains": [],
        "rationale": "Finds agencies.",
    }


def _error(**overrides: Any) -> ErrorLogEntry:
    data: dict[str, Any] = {
        "at": datetime.now(UTC),
        "stage": "enrichment",
        "error_type": "Timeout",
        "message": "boom",
        "retryable": True,
        "attempt": 1,
    }
    data.update(overrides)
    return ErrorLogEntry(**data)


class _BadStr(Exception):
    def __str__(self) -> str:
        raise RuntimeError("cannot stringify")


# --- module hygiene -------------------------------------------------------


def test_module_is_pure() -> None:
    code = (
        "import sys, leadgen.domain.schemas\n"
        "banned = ('sqlalchemy', 'leadgen.config', 'leadgen.db',\n"
        "          'leadgen.clients', 'leadgen.utils', 'leadgen.workers')\n"
        "bad = [m for m in sys.modules if m.startswith(banned)]\n"
        "print(bad)\n"
        "sys.exit(1 if bad else 0)\n"
    )
    proc = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    )
    assert proc.returncode == 0, proc.stdout


def test_no_model_copy_update_in_src() -> None:
    offenders = [
        str(p)
        for p in _SRC.rglob("*.py")
        if "model_copy(update" in p.read_text(encoding="utf-8")
    ]
    assert offenders == []


def test_constants_are_positive_and_pairs_ordered() -> None:
    ints = {
        n: v
        for n, v in vars(schemas).items()
        if n.isupper() and isinstance(v, int) and not isinstance(v, bool)
    }
    assert all(v > 0 for v in ints.values())
    pairs = [
        ("DOMAIN_MIN_CHARS", "DOMAIN_MAX_CHARS"),
        ("QUERY_MIN_CHARS", "QUERY_MAX_CHARS"),
        ("PARAM_MIN_CHARS", "PARAM_MAX_CHARS"),
        ("KEYWORD_MIN_CHARS", "KEYWORD_MAX_CHARS"),
        ("SEARCH_Q_MIN", "SEARCH_Q_MAX"),
        ("SCORE_MIN", "SCORE_MAX"),
        ("PROMPT_VERSION_MIN", "PROMPT_VERSION_MAX"),
        ("MODEL_NAME_MIN", "MODEL_NAME_MAX"),
    ]
    for low, high in pairs:
        assert ints[low] < ints[high], (low, high)
    assert ints["DEFAULT_RUN_DOMAINS"] <= ints["MAX_RUN_DOMAINS"]
    assert ints["DEFAULT_PAGE_SIZE"] <= ints["MAX_PAGE_SIZE"]
    assert ints["DEFAULT_SEARCH_LIMIT"] <= ints["MAX_SEARCH_LIMIT"]


def test_all_exports_exist_and_cover_constants_and_models() -> None:
    exported = set(schemas.__all__)
    assert all(hasattr(schemas, name) for name in exported)
    constants = {n for n in vars(schemas) if n.isupper() and n != "UTC"}
    models = {
        n
        for n, v in vars(schemas).items()
        if isinstance(v, type)
        and issubclass(v, BaseModel)
        and v.__module__ == schemas.__name__
    }
    assert (constants | models) <= exported


# --- CompanyQualification -------------------------------------------------


def test_company_qualification_schema_is_openai_strict_friendly() -> None:
    schema = CompanyQualification.model_json_schema()
    props = schema["properties"]
    assert set(schema["required"]) == set(props)
    for prop in props.values():
        assert "default" not in prop
        assert "prefixItems" not in prop
        assert prop.get("description")


def test_company_qualification_is_strict() -> None:
    with pytest.raises(ValidationError):
        CompanyQualification.model_validate(_qual(ai_readiness_score="7"))


def test_needs_automation_requires_pain_points() -> None:
    with pytest.raises(ValidationError):
        CompanyQualification.model_validate(_qual(pain_points_detected=[]))
    ok = CompanyQualification.model_validate(
        _qual(needs_automation=False, pain_points_detected=[])
    )
    assert ok.pain_points_detected == []


def test_duplicate_pain_points_and_quotes_rejected() -> None:
    with pytest.raises(ValidationError):
        CompanyQualification.model_validate(
            _qual(pain_points_detected=["Slow billing", "slow BILLING"])
        )
    with pytest.raises(ValidationError):
        CompanyQualification.model_validate(
            _qual(source_quotes=["we  invoice\nby hand", "we invoice by hand"])
        )


def test_company_qualification_round_trip_and_frozen() -> None:
    q = CompanyQualification.model_validate(_qual())
    assert CompanyQualification.model_validate(q.model_dump(mode="json")) == q
    with pytest.raises(ValidationError):
        q.company_name = "Other"  # type: ignore[misc]


def test_company_qualification_rejects_extra_and_bad_score() -> None:
    with pytest.raises(ValidationError):
        CompanyQualification.model_validate(_qual(extra_field=1))
    with pytest.raises(ValidationError):
        CompanyQualification.model_validate(_qual(ai_readiness_score=11))


def test_validator_errors_do_not_echo_input() -> None:
    secret = "SECRET-PAIN-POINT"
    with pytest.raises(ValidationError) as info:
        CompanyQualification.model_validate(
            _qual(pain_points_detected=[secret, secret.lower()])
        )
    messages = [e["msg"] for e in info.value.errors()]
    assert messages
    assert all(secret.casefold() not in m.casefold() for m in messages)


# --- NormalizedDomain / discovery ----------------------------------------


@pytest.mark.parametrize("value", ["acme.com", "acme.co.in", "a-b.example.org"])
def test_normalized_domain_accepts(value: str) -> None:
    assert TypeAdapter(NormalizedDomain).validate_python(value) == value


@pytest.mark.parametrize(
    "value", ["acme", "-acme.com", " acme.com", "ACME.com", "https://acme.com"]
)
def test_normalized_domain_rejects(value: str) -> None:
    with pytest.raises(ValidationError):
        TypeAdapter(NormalizedDomain).validate_python(value)


def test_discovery_query_time_range_required_but_nullable() -> None:
    DiscoveryQuery.model_validate(_query())
    data = _query()
    del data["time_range"]
    with pytest.raises(ValidationError):
        DiscoveryQuery.model_validate(data)


def test_discovery_plan_rejects_duplicate_queries() -> None:
    with pytest.raises(ValidationError):
        DiscoveryPlan.model_validate(
            {
                "queries": [
                    _query("AI Automation Agencies"),
                    _query("ai automation agencies"),
                ]
            }
        )
    with pytest.raises(ValidationError):
        DiscoveryPlan.model_validate({"queries": []})


# --- internal contracts ---------------------------------------------------


def test_domain_candidate_origin_rules() -> None:
    url = HttpUrl("https://example.com/post")
    DomainCandidate(domain="acme.com", origin="seed")
    DomainCandidate(
        domain="acme.com",
        origin="search",
        source_url=url,
        source_query="ai automation agencies",
    )
    with pytest.raises(ValidationError):
        DomainCandidate(domain="acme.com", origin="search")
    with pytest.raises(ValidationError):
        DomainCandidate(domain="acme.com", origin="seed", source_url=url)


def test_domain_candidate_equality_and_hash_use_domain_only() -> None:
    a = DomainCandidate(domain="acme.com", origin="seed")
    b = DomainCandidate(
        domain="acme.com",
        origin="search",
        source_url=HttpUrl("https://example.com"),
        source_query="ai automation agencies",
    )
    assert a == b
    assert len({a, b}) == 1
    assert a != DomainCandidate(domain="other.com", origin="seed")
    assert a.__eq__("acme.com") is NotImplemented


def test_qualification_result_valid_and_bad_outcome() -> None:
    base: dict[str, Any] = {
        "qualification": CompanyQualification.model_validate(_qual()),
        "prompt_version": "v1.2",
        "model_name": "openai:gpt-4o",
        "context_sha256": "a" * 64,
    }
    QualificationResult(outcome=LeadStatus.QUALIFIED, **base)
    with pytest.raises(ValidationError):
        QualificationResult(
            outcome=LeadStatus.FAILED,  # type: ignore[arg-type]
            **base,
        )
    with pytest.raises(ValidationError):
        QualificationResult(
            outcome=LeadStatus.QUALIFIED, **{**base, "context_sha256": "xyz"}
        )


def test_error_log_entry_requires_utc_and_parses_iso() -> None:
    parsed = _error(at="2026-10-18T10:00:00Z")
    assert parsed.at.utcoffset() is not None
    with pytest.raises(ValidationError):
        _error(at="2026-10-18T10:00:00+05:30")
    with pytest.raises(ValidationError):
        _error(at="2026-10-18T10:00:00")


def test_from_exception_clamps_and_truncates() -> None:
    entry = ErrorLogEntry.from_exception(
        stage="indexing",
        exc=ValueError("x" * (MAX_ERROR_MESSAGE_CHARS + 50)),
        retryable=False,
        attempt=MAX_ATTEMPT + 5,
    )
    assert entry.error_type == "ValueError"
    assert len(entry.message) == MAX_ERROR_MESSAGE_CHARS
    assert entry.attempt == MAX_ATTEMPT
    low = ErrorLogEntry.from_exception(
        stage="indexing", exc=ValueError("a"), retryable=True, attempt=-3
    )
    assert low.attempt == 0


def test_from_exception_survives_unrepresentable_str() -> None:
    entry = ErrorLogEntry.from_exception(
        stage="discovery", exc=_BadStr(), retryable=True, attempt=1
    )
    assert entry.message == "<unrepresentable exception>"


# --- API DTOs -------------------------------------------------------------


def test_run_create_adapter_discriminates_on_mode() -> None:
    seed = RUN_CREATE_ADAPTER.validate_python(
        {"mode": "seed", "seed_domains": ["Acme.com"]}
    )
    assert isinstance(seed, SeedRunRequest)
    assert seed.max_domains == schemas.DEFAULT_RUN_DOMAINS
    sector = RUN_CREATE_ADAPTER.validate_python(
        {"mode": "sector", "sector": "logistics", "region": "India"}
    )
    assert isinstance(sector, SectorRunRequest)
    assert sector.keywords == []
    assert sector.company_size is None
    with pytest.raises(ValidationError):
        RUN_CREATE_ADAPTER.validate_python({"mode": "other"})
    with pytest.raises(ValidationError):
        RUN_CREATE_ADAPTER.validate_python({"mode": "seed", "seed_domains": []})


def test_lead_counts_from_mapping_zero_fills() -> None:
    counts = LeadCounts.from_mapping({LeadStatus.QUALIFIED: 3})
    assert counts.qualified == 3
    assert counts.discovered == 0
    assert counts.failed == 0


def test_lead_detail_keeps_only_last_errors() -> None:
    now = datetime.now(UTC)
    errors = [_error(attempt=i % MAX_ATTEMPT, message=f"e{i}") for i in range(150)]
    detail = LeadDetail.model_validate(
        {
            "id": uuid.uuid4(),
            "run_id": None,
            "domain": "acme.com",
            "status": LeadStatus.DISCOVERED,
            "ai_readiness_score": None,
            "qualification": None,
            "created_at": now,
            "updated_at": now,
            "indexed_at": None,
            "attempt_count": 0,
            "prompt_version": None,
            "model_name": None,
            "error_logs": errors,
        }
    )
    assert len(detail.error_logs) == MAX_DETAIL_ERRORS
    assert detail.error_logs[-1].message == "e149"


def test_page_generic_limits_and_required_cursor() -> None:
    page = Page[int](items=[1, 2], next_cursor=None)
    assert page.items == [1, 2]
    with pytest.raises(ValidationError):
        Page[int](items=list(range(MAX_PAGE_SIZE + 1)), next_cursor=None)
    with pytest.raises(ValidationError):
        Page[int].model_validate({"items": []})


def test_run_status_enum_round_trips_in_responses() -> None:
    resp = schemas.RunCreateResponse(
        run_id=uuid.uuid4(),
        status=RunStatus.PENDING,
        accepted_count=1,
        rejected_inputs=[],
    )
    assert resp.status is RunStatus.PENDING


# --- DB drift guards ------------------------------------------------------


_DB_LOOKAHEAD = f"(?=.{{1,{DOMAIN_MAX_CHARS}}}$)"


def _lead_check_sql(name: str) -> str:
    for arg in Lead.__table_args__:
        if isinstance(arg, CheckConstraint) and name in str(arg.name):
            return str(arg.sqltext)
    raise AssertionError(f"no check constraint named {name}")


def _lead_str_len(column: str) -> int | None:
    col_type = Lead.__table__.columns[column].type
    assert isinstance(col_type, String)
    return col_type.length


def test_domain_pattern_matches_db_regex_minus_lookahead() -> None:
    sql = _lead_check_sql("domain_normalized")
    found = re.search(r"'(\^.*\$)'", sql)
    assert found is not None
    db_regex = found.group(1)
    assert db_regex.startswith("^" + _DB_LOOKAHEAD)
    assert db_regex.replace(_DB_LOOKAHEAD, "", 1) == DOMAIN_PATTERN


def test_db_column_lengths_match_schema_constants() -> None:
    assert _lead_str_len("domain") == DOMAIN_MAX_CHARS
    assert _lead_str_len("prompt_version") == PROMPT_VERSION_MAX
    assert _lead_str_len("model_name") == MODEL_NAME_MAX
    assert _lead_str_len("context_sha256") == SHA256_HEX_CHARS


def test_db_score_range_matches_schema_constants() -> None:
    sql = _lead_check_sql("score_range")
    assert f"BETWEEN {SCORE_MIN} AND {SCORE_MAX}" in sql


def test_run_summary_mirrors_run_columns() -> None:
    columns = {c.name for c in Run.__table__.columns}
    assert set(RunSummary.model_fields) == columns


def test_lead_models_only_use_existing_lead_columns() -> None:
    columns = {c.name for c in Lead.__table__.columns}
    assert set(LeadRead.model_fields) <= columns
    assert set(LeadDetail.model_fields) <= columns


def test_error_log_entry_matches_documented_contract() -> None:
    assert set(ErrorLogEntry.model_fields) == {
        "at",
        "stage",
        "error_type",
        "message",
        "retryable",
        "attempt",
    }
    assert MAX_ERROR_MESSAGE_CHARS == 2000
