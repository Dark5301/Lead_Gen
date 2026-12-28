import json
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
from leadgen.domain.contacts import ContactSearchStatus
from leadgen.domain.enums import LeadStatus, ResearchStatus, RunStatus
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
    ApiRequest,
    ApiResponse,
    CompanyQualification,
    DiscoveryPlan,
    DiscoveryQuery,
    DomainCandidate,
    ErrorLogEntry,
    InternalContract,
    LeadCounts,
    LeadDetail,
    LeadListParams,
    LeadRead,
    LeadSearchParams,
    LLMContract,
    NormalizedDomain,
    Page,
    QualificationResult,
    QualificationView,
    RunRead,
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


def _result_kwargs(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "qualification": CompanyQualification.model_validate(_qual()),
        "outcome": LeadStatus.QUALIFIED,
        "prompt_version": "v1.2",
        "model_name": "openai:gpt-4o",
        "context_sha256": "a" * 64,
    }
    data.update(overrides)
    return data


def _walk_keys(node: object) -> set[str]:
    """Collect every dict key found anywhere inside a nested dict/list."""
    keys: set[str] = set()
    if isinstance(node, dict):
        for key, value in node.items():
            keys.add(str(key))
            keys |= _walk_keys(value)
    elif isinstance(node, list):
        for item in node:
            keys |= _walk_keys(item)
    return keys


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


def test_scratch_package_is_gone() -> None:
    assert not (_SRC / "leadgen" / "scratch").exists()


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
    assert ints["RUN_DOMAIN_LIMIT"] <= ints["MAX_SEED_DOMAINS"]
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


# --- input hiding (hide_input_in_errors) ----------------------------------

_LEAK_MARKER = "SECRET-INPUT-VALUE"


@pytest.mark.parametrize(
    "tier", [LLMContract, InternalContract, ApiRequest, ApiResponse]
)
def test_every_tier_hides_input_in_errors(tier: type[BaseModel]) -> None:
    assert tier.model_config.get("hide_input_in_errors") is True


def test_validation_errors_never_contain_input_value() -> None:
    attempts: list[tuple[type[BaseModel], dict[str, Any]]] = [
        (CompanyQualification, _qual(ai_readiness_score=_LEAK_MARKER)),
        (ErrorLogEntry, {**_error().model_dump(), "retryable": _LEAK_MARKER}),
        (LeadSearchParams, {"q": _LEAK_MARKER[:2]}),
        (schemas.RunCreateResponse, {"run_id": _LEAK_MARKER}),
    ]
    for model, data in attempts:
        with pytest.raises(ValidationError) as info:
            model.model_validate(data)
        text = str(info.value)
        assert "input_value" not in text, model.__name__
        assert _LEAK_MARKER not in text, model.__name__
        assert _LEAK_MARKER[:2] not in text.replace("Value error", ""), model.__name__


# --- CompanyQualification -------------------------------------------------


def test_company_qualification_schema_is_openai_strict_friendly() -> None:
    schema = CompanyQualification.model_json_schema()
    props = schema["properties"]
    assert schema["additionalProperties"] is False
    assert len(schema["required"]) == 8
    assert set(schema["required"]) == set(props)
    for prop in props.values():
        assert prop.get("description")
    keys = _walk_keys(schema)
    assert "default" not in keys
    assert "prefixItems" not in keys


def test_company_qualification_is_strict() -> None:
    with pytest.raises(ValidationError):
        CompanyQualification.model_validate(_qual(ai_readiness_score="7"))


def test_company_qualification_accepts_json_input() -> None:
    q = CompanyQualification.model_validate_json(
        json.dumps(_qual(ai_readiness_score=8))
    )
    assert q.ai_readiness_score == 8


@pytest.mark.parametrize(
    "overrides",
    [
        {"ai_readiness_score": 0},
        {"ai_readiness_score": SCORE_MAX + 1},
        {"estimated_tech_maturity": "modern"},
        {"source_quotes": []},
        {"source_quotes": [f"quote {i}" for i in range(11)]},
        {"pain_points_detected": ["x" * 501]},
        {"company_name": "   "},
        {"extra_field": 1},
    ],
)
def test_company_qualification_rejects_bad_values(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        CompanyQualification.model_validate(_qual(**overrides))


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
    again = CompanyQualification.model_validate(json.loads(q.model_dump_json()))
    assert again == q
    with pytest.raises(ValidationError):
        q.company_name = "Other"  # type: ignore[misc]


# --- NormalizedDomain / discovery ----------------------------------------


@pytest.mark.parametrize(
    "value",
    ["acme.com", "acme.co.in", "a-b.example.org", "xn--bcher-kva.de", "co1.example"],
)
def test_normalized_domain_accepts(value: str) -> None:
    assert TypeAdapter(NormalizedDomain).validate_python(value) == value


@pytest.mark.parametrize(
    "value",
    [
        "acme",
        "-acme.com",
        " acme.com",
        "ACME.com",
        "https://acme.com",
        "example.com/x",
        "example.com:443",
        "a..com",
        "a" * 250 + ".com",
    ],
)
def test_normalized_domain_rejects(value: str) -> None:
    with pytest.raises(ValidationError):
        TypeAdapter(NormalizedDomain).validate_python(value)


def test_discovery_query_time_range_required_but_nullable() -> None:
    assert DiscoveryQuery.model_validate(_query()).time_range is None
    data = _query()
    del data["time_range"]
    with pytest.raises(ValidationError):
        DiscoveryQuery.model_validate(data)


@pytest.mark.parametrize(
    "overrides",
    [
        {"query": "a" * 7},
        {"query": "a" * 401},
        {"exclude_domains": ["Acme.com"]},
        {"exclude_domains": [f"d{i}.com" for i in range(21)]},
    ],
)
def test_discovery_query_rejects_bad_values(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        DiscoveryQuery.model_validate({**_query(), **overrides})


def test_discovery_plan_rules_and_schema() -> None:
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
    with pytest.raises(ValidationError):
        DiscoveryPlan.model_validate(
            {"queries": [_query(f"search number {i}") for i in range(6)]}
        )
    schema = DiscoveryPlan.model_json_schema()
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["queries"]
    assert "time_range" in schema["$defs"]["DiscoveryQuery"]["required"]
    assert "default" not in _walk_keys(schema)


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


def test_qualification_result_valid() -> None:
    result = QualificationResult(**_result_kwargs())
    assert result.outcome is LeadStatus.QUALIFIED
    assert (
        QualificationResult(**_result_kwargs(outcome=LeadStatus.DISQUALIFIED)).outcome
        is LeadStatus.DISQUALIFIED
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"outcome": LeadStatus.INDEXED},
        {"outcome": LeadStatus.FAILED},
        {"context_sha256": "A" * 64},
        {"context_sha256": "a" * 63},
        {"model_name": "gpt-4o-mini"},
        {"prompt_version": "1"},
    ],
)
def test_qualification_result_rejects_bad_values(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        QualificationResult(**_result_kwargs(**overrides))


def test_error_log_entry_requires_utc_and_parses_iso() -> None:
    parsed = _error(at="2026-10-18T10:00:00Z")
    assert parsed.at.utcoffset() is not None
    with pytest.raises(ValidationError):
        _error(at="2026-10-18T10:00:00+05:30")
    with pytest.raises(ValidationError):
        _error(at="2026-10-18T10:00:00")


def test_error_log_entry_dumps_at_as_iso_string() -> None:
    entry = _error()
    assert isinstance(entry.model_dump(mode="json")["at"], str)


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


# --- API request DTOs -----------------------------------------------------


def test_run_create_adapter_discriminates_on_mode() -> None:
    seed = RUN_CREATE_ADAPTER.validate_python(
        {"mode": "seed", "seed_domains": ["Acme.com"]}
    )
    assert isinstance(seed, SeedRunRequest)
    assert not hasattr(seed, "max_domains")
    sector = RUN_CREATE_ADAPTER.validate_python(
        {"mode": "sector", "sector": "logistics", "region": "India"}
    )
    assert isinstance(sector, SectorRunRequest)
    assert sector.keywords == []
    assert not hasattr(sector, "company_size")
    with pytest.raises(ValidationError):
        RUN_CREATE_ADAPTER.validate_python({"mode": "other"})
    with pytest.raises(ValidationError):
        RUN_CREATE_ADAPTER.validate_python({"mode": "seed", "seed_domains": []})


@pytest.mark.parametrize(
    "payload",
    [
        {"mode": "seed", "seed_domains": ["acme.com"], "unknown": 1},
        {"mode": "sector", "sector": "logistics", "region": "India", "unknown": 1},
        {"mode": "seed", "seed_domains": [f"d{i}.com" for i in range(501)]},
        # LG-015: a new request may no longer name a domain count.
        {"mode": "seed", "seed_domains": ["acme.com"], "max_domains": 10},
        {
            "mode": "sector",
            "sector": "logistics",
            "region": "India",
            "max_domains": 10,
        },
        # LG-017-F1: nor a company size, not even an empty one.
        {
            "mode": "sector",
            "sector": "logistics",
            "region": "India",
            "company_size": "smb",
        },
        {
            "mode": "sector",
            "sector": "logistics",
            "region": "India",
            "company_size": None,
        },
    ],
)
def test_run_create_request_rejects_bad_payloads(payload: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        RUN_CREATE_ADAPTER.validate_python(payload)


def test_run_create_request_coerces_and_round_trips() -> None:
    req = RUN_CREATE_ADAPTER.validate_python(
        {"mode": "seed", "seed_domains": [" acme.com "]}
    )
    assert isinstance(req, SeedRunRequest)
    assert req.seed_domains == ["acme.com"]
    sector = RUN_CREATE_ADAPTER.validate_python(
        {
            "mode": "sector",
            "sector": "logistics",
            "region": "India",
            "keywords": ["freight"],
        }
    )
    for original in (req, sector):
        dumped = RUN_CREATE_ADAPTER.dump_python(original, mode="json")
        assert RUN_CREATE_ADAPTER.validate_python(dumped) == original


def test_lead_search_params_rules() -> None:
    with pytest.raises(ValidationError):
        LeadSearchParams.model_validate({"q": "ab"})
    with pytest.raises(ValidationError):
        LeadSearchParams.model_validate({"q": "automation", "limit": 51})
    assert LeadSearchParams.model_validate({"q": "automation"}).limit == 10


def test_lead_list_params_rules() -> None:
    assert LeadListParams.model_validate({}).limit == 25
    with pytest.raises(ValidationError):
        LeadListParams.model_validate({"limit": 101})
    with pytest.raises(ValidationError):
        LeadListParams.model_validate({"unknown": 1})
    with pytest.raises(ValidationError):
        LeadListParams.model_validate({"cursor": "x" * 201})


# --- API response DTOs ----------------------------------------------------


def test_lead_counts_fields_match_lead_status_and_zero_fill() -> None:
    assert set(LeadCounts.model_fields) == {s.value.lower() for s in LeadStatus}
    zeros = LeadCounts.from_mapping({})
    assert all(getattr(zeros, name) == 0 for name in LeadCounts.model_fields)
    counts = LeadCounts.from_mapping({LeadStatus.QUALIFIED: 3})
    assert counts.qualified == 3
    assert counts.discovered == 0


def test_lead_read_and_detail_from_transient_orm_lead() -> None:
    now = datetime.now(UTC)
    q = CompanyQualification.model_validate(_qual())
    lead = Lead(
        id=uuid.uuid4(),
        run_id=None,
        domain="acme.com",
        status=LeadStatus.QUALIFIED,
        ai_readiness_score=8,
        qualification=q.model_dump(mode="json"),
        created_at=now,
        updated_at=now,
        indexed_at=None,
        contacts_status=ContactSearchStatus.NOT_REQUESTED,
        research_status=ResearchStatus.IDLE,
    )
    read = LeadRead.model_validate(lead)
    assert read.qualification == QualificationView.model_validate(
        q.model_dump(mode="json")
    )
    assert read.status is LeadStatus.QUALIFIED

    detailed = Lead(
        id=uuid.uuid4(),
        run_id=None,
        domain="acme.com",
        status=LeadStatus.QUALIFIED,
        ai_readiness_score=8,
        qualification=q.model_dump(mode="json"),
        created_at=now,
        updated_at=now,
        indexed_at=None,
        attempt_count=3,
        contacts_status=ContactSearchStatus.NOT_REQUESTED,
        research_status=ResearchStatus.IDLE,
        error_logs=[
            _error(attempt=i, message=f"e{i}").model_dump(mode="json")
            for i in range(150)
        ],
    )
    detail = LeadDetail.model_validate(detailed)
    assert detail.attempt_count == 3
    assert len(detail.error_logs) == MAX_DETAIL_ERRORS
    assert detail.error_logs[0].message == "e50"
    assert detail.error_logs[-1].message == "e149"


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
            "contacts_status": ContactSearchStatus.NOT_REQUESTED,
            "research_status": ResearchStatus.IDLE,
            "error_logs": errors,
        }
    )
    assert len(detail.error_logs) == MAX_DETAIL_ERRORS
    assert detail.error_logs[-1].message == "e149"


def test_run_summary_and_run_read_from_transient_orm_run() -> None:
    now = datetime.now(UTC)
    seed_req = SeedRunRequest(mode="seed", seed_domains=["acme.com"])
    run = Run(
        id=uuid.uuid4(),
        status=RunStatus.PENDING,
        input_params=RUN_CREATE_ADAPTER.dump_python(seed_req, mode="json"),
        error=None,
        created_at=now,
        updated_at=now,
        started_at=None,
        finished_at=None,
    )
    summary = RunSummary.model_validate(run)
    assert summary.input_params.mode == "seed"
    read = RunRead(run=summary, lead_counts=LeadCounts.from_mapping({}))
    assert read.lead_counts.failed == 0


def test_page_generic_limits_and_required_cursor() -> None:
    page = Page[int](items=[1, 2], next_cursor=None)
    assert page.items == [1, 2]
    with pytest.raises(ValidationError):
        Page[int](items=list(range(MAX_PAGE_SIZE + 1)), next_cursor=None)
    with pytest.raises(ValidationError):
        Page[int].model_validate({"items": []})
    with pytest.raises(ValidationError):
        Page[int].model_validate({"items": ["x"], "next_cursor": None})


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
    # Worked out on read by services.leads (LG-017). Any other field that is not a
    # column would always be missing from a stored lead.
    derived = {
        "business_type",
        "size_label",
        "stated_employees",
        "stated_locations",
        "rejection_reasons",
        "possible_duplicate_of",
        "failure_kind",
    }
    quotes = {"stated_employees_quote", "stated_locations_quote"}
    assert set(LeadRead.model_fields) - columns == derived
    # The latest row of lead_research, on the lead's own page only (LG-020).
    detail = quotes | {"research"}
    assert set(LeadDetail.model_fields) - columns == derived | detail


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
