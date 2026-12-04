"""LG-011 U8: CSV byte order mark, column order and formula injection."""

import csv
import io
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from leadgen.db.models import Lead
from leadgen.domain.contacts import ContactSearchStatus
from leadgen.domain.enums import LeadStatus
from leadgen.services.exports import CSV_COLUMNS, render_csv

_LEAD_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
_CREATED = datetime(2026, 12, 4, 10, 30, tzinfo=UTC)


def _lead(**overrides: Any) -> Lead:
    values: dict[str, Any] = {
        "id": _LEAD_ID,
        "domain": "acme.com",
        "status": LeadStatus.QUALIFIED,
        "ai_readiness_score": 8,
        "contacts_status": ContactSearchStatus.FOUND,
        "run_id": None,
        "created_at": _CREATED,
        "indexed_at": None,
        "qualification": {
            "company_name": "Acme, Inc.",
            "estimated_tech_maturity": "Legacy",
            "needs_automation": True,
            "pain_points_detected": ["Manual invoices", "No CRM"],
            "source_quotes": ["SECRET-QUOTE"],
            "personalized_pitch_angle": 'Say "hello"\nto automation',
            "reasoning": "SECRET-REASONING",
        },
        "error_logs": [{"message": "SECRET-ERROR"}],
    }
    values.update(overrides)
    return Lead(**values)


def _parse(content: bytes) -> list[list[str]]:
    return list(csv.reader(io.StringIO(content.decode("utf-8-sig"), newline="")))


def test_column_order_is_fixed() -> None:
    assert CSV_COLUMNS == (
        "lead_id",
        "domain",
        "status",
        "ai_readiness_score",
        "company_name",
        "estimated_tech_maturity",
        "needs_automation",
        "pain_points",
        "personalized_pitch_angle",
        "contacts_status",
        "run_id",
        "created_at",
        "indexed_at",
    )


def test_byte_order_mark_and_crlf_line_ends() -> None:
    content = render_csv([])

    assert content.startswith(b"\xef\xbb\xbflead_id,domain,")
    assert content.endswith(b"indexed_at\r\n")
    assert content.count(b"\xef\xbb\xbf") == 1


def test_row_values_and_excluded_fields() -> None:
    content = render_csv([_lead()])

    header, row = _parse(content)
    assert header == list(CSV_COLUMNS)
    assert row == [
        str(_LEAD_ID),
        "acme.com",
        "QUALIFIED",
        "8",
        "Acme, Inc.",
        "Legacy",
        "true",
        "Manual invoices | No CRM",
        'Say "hello"\nto automation',
        "FOUND",
        "",
        _CREATED.isoformat(),
        "",
    ]
    assert b"SECRET" not in content


def test_a_lead_without_qualification_has_empty_cells() -> None:
    lead = _lead(
        status=LeadStatus.DISCOVERED, qualification=None, ai_readiness_score=None
    )

    row = _parse(render_csv([lead]))[1]

    assert row[3:9] == ["", "", "", "", "", ""]


@pytest.mark.parametrize("prefix", ["=", "+", "-", "@", "\t", "\r"])
def test_formula_prefixes_are_neutralised(prefix: str) -> None:
    payload = f"{prefix}HYPERLINK(1)"
    lead = _lead(
        qualification={
            "company_name": payload,
            "pain_points_detected": [payload],
            "personalized_pitch_angle": payload,
        }
    )

    row = _parse(render_csv([lead]))[1]

    assert row[4] == row[7] == row[8] == f"'{payload}"


def test_ordinary_text_is_not_prefixed() -> None:
    row = _parse(render_csv([_lead()]))[1]

    assert not any(cell.startswith("'") for cell in row)
