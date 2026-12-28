"""LG-015 B2: only a lead that passed shows its pitch."""

import csv
import io
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from leadgen.domain.contacts import ContactSearchStatus
from leadgen.domain.enums import LeadStatus, ResearchStatus
from leadgen.domain.schemas import PITCH_STATUSES, LeadDetail, LeadRead
from leadgen.services.exports import CSV_COLUMNS, render_csv

_NOW = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
_PITCH = "Automate the quote desk."
_QUALIFICATION: dict[str, Any] = {
    "company_name": "Akron Bearing",
    "estimated_tech_maturity": "Legacy",
    "ai_readiness_score": 4,
    "needs_automation": True,
    "pain_points_detected": ["Quotes by phone"],
    "source_quotes": ["Call our inside sales team for a quote on any bearing."],
    "personalized_pitch_angle": _PITCH,
    "reasoning": "Below the threshold.",
}


def _lead(status: LeadStatus, **extra: Any) -> dict[str, Any]:
    return {
        "id": uuid.uuid4(),
        "run_id": None,
        "domain": "akronbearing.com",
        "status": status,
        "ai_readiness_score": 4,
        "qualification": dict(_QUALIFICATION),
        "created_at": _NOW,
        "updated_at": _NOW,
        "indexed_at": None,
        "contacts_status": ContactSearchStatus.NOT_REQUESTED,
        "research_status": ResearchStatus.IDLE,
        **extra,
    }


def test_the_pitch_statuses_are_qualified_and_indexed() -> None:
    assert {LeadStatus.QUALIFIED, LeadStatus.INDEXED} == PITCH_STATUSES


@pytest.mark.parametrize("status", list(LeadStatus))
def test_the_api_shows_the_pitch_only_for_a_lead_that_passed(
    status: LeadStatus,
) -> None:
    read = LeadRead.model_validate(_lead(status))

    assert read.qualification is not None
    expected = _PITCH if status in PITCH_STATUSES else None
    assert read.qualification.personalized_pitch_angle == expected
    # Everything else stays visible, the reasoning in particular.
    assert read.qualification.reasoning == "Below the threshold."
    assert read.qualification.company_name == "Akron Bearing"
    assert read.qualification.source_quotes[0].text.startswith("Call our inside")


def test_the_detail_view_hides_it_too_and_serialises_null() -> None:
    detail = LeadDetail.model_validate(
        _lead(
            LeadStatus.DISQUALIFIED,
            attempt_count=1,
            prompt_version="v3",
            model_name="openai:gpt-4o-mini",
            error_logs=[],
        )
    )

    dumped = detail.model_dump(mode="json")
    assert dumped["qualification"]["personalized_pitch_angle"] is None
    # Validating the dump again (as a response model does) changes nothing.
    assert LeadDetail.model_validate(dumped) == detail


def test_a_lead_without_qualification_is_unchanged() -> None:
    read = LeadRead.model_validate(_lead(LeadStatus.DISCOVERED, qualification=None))

    assert read.qualification is None


def _csv_row(status: LeadStatus) -> dict[str, str]:
    row = {
        "lead_id": uuid.uuid4(),
        "domain": "akronbearing.com",
        "status": status,
        "ai_readiness_score": 4,
        "company_name": "Akron Bearing",
        "estimated_tech_maturity": "Legacy",
        "needs_automation": "true",
        "pain_points_detected": '["Quotes by phone"]',
        "personalized_pitch_angle": _PITCH,
        "contacts_status": ContactSearchStatus.NOT_REQUESTED,
        "research_status": ResearchStatus.IDLE,
        "run_id": None,
        "created_at": _NOW,
        "indexed_at": None,
    }
    content = render_csv([row]).decode("utf-8-sig")
    header, values = list(csv.reader(io.StringIO(content, newline="")))
    assert header == list(CSV_COLUMNS)
    return dict(zip(header, values, strict=True))


@pytest.mark.parametrize("status", list(LeadStatus))
def test_the_csv_pitch_cell_is_empty_unless_the_lead_passed(
    status: LeadStatus,
) -> None:
    row = _csv_row(status)

    assert row["personalized_pitch_angle"] == (
        _PITCH if status in PITCH_STATUSES else ""
    )
    assert row["company_name"] == "Akron Bearing"
