from datetime import UTC, datetime

import pytest
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from leadgen.db.repositories.leads import _append_error_expr
from leadgen.domain.enums import LeadStatus
from leadgen.domain.schemas import (
    CompanyQualification,
    ErrorLogEntry,
    QualificationResult,
)


def _qualification() -> CompanyQualification:
    return CompanyQualification(
        company_name="Acme",
        estimated_tech_maturity="Modern",
        ai_readiness_score=8,
        needs_automation=False,
        pain_points_detected=[],
        source_quotes=["Quote one."],
        personalized_pitch_angle="Pitch.",
        reasoning="Because.",
    )


def test_append_error_expr_compiles_to_jsonb_concat() -> None:
    entry = ErrorLogEntry(
        at=datetime.now(UTC),
        stage="enrichment",
        error_type="Timeout",
        message="boom",
        retryable=True,
        attempt=1,
    )
    expr = _append_error_expr(entry)
    sql = str(expr.compile(dialect=postgresql.dialect()))  # type: ignore[no-untyped-call]
    assert "||" in sql
    assert "error_logs" in sql


def test_qualification_result_rejects_non_terminal_outcome() -> None:
    with pytest.raises(ValidationError):
        QualificationResult(
            qualification=_qualification(),
            outcome=LeadStatus.INDEXED,  # type: ignore[arg-type]
            prompt_version="v1",
            model_name="openai:gpt-4o",
            context_sha256="a" * 64,
        )
