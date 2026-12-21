"""LG-011 U8: CSV byte order mark, column order and formula injection."""

import csv
import io
import json
import uuid
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from sqlalchemy import Select
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from leadgen.db.repositories.leads import LeadRepository
from leadgen.domain.contacts import ContactSearchStatus
from leadgen.domain.enums import LeadStatus
from leadgen.domain.schemas import CompanyQualificationV2, SourceQuote
from leadgen.services.exports import CSV_COLUMNS, render_csv

_LEAD_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
_CREATED = datetime(2026, 12, 4, 10, 30, tzinfo=UTC)
_QUALIFICATION_KEYS = (
    "company_name",
    "estimated_tech_maturity",
    "needs_automation",
    "pain_points_detected",
    "personalized_pitch_angle",
)
_QUALIFICATION: dict[str, Any] = {
    "company_name": "Acme, Inc.",
    "estimated_tech_maturity": "Legacy",
    "needs_automation": True,
    "pain_points_detected": ["Manual invoices", "No CRM"],
    "personalized_pitch_angle": 'Say "hello"\nto automation',
}


def _lead(
    *, qualification: dict[str, Any] | None = _QUALIFICATION, **overrides: Any
) -> dict[str, Any]:
    """A row as ``export_rows`` returns it: JSON values come back as text."""
    row: dict[str, Any] = {
        "lead_id": _LEAD_ID,
        "domain": "acme.com",
        "status": LeadStatus.QUALIFIED,
        "ai_readiness_score": 8,
        "contacts_status": ContactSearchStatus.FOUND,
        "run_id": None,
        "created_at": _CREATED,
        "indexed_at": None,
    }
    for key in _QUALIFICATION_KEYS:
        value = (qualification or {}).get(key)
        if value is not None and not isinstance(value, str):
            value = json.dumps(value)
        row[key] = value
    row.update(overrides)
    return row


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
        "business_type",
        "stated_employees",
        "stated_locations",
        "size_label",
        "rejection_reasons",
        "possible_duplicate_of",
    )


def test_byte_order_mark_and_crlf_line_ends() -> None:
    content = render_csv([])

    assert content.startswith(b"\xef\xbb\xbflead_id,domain,")
    assert content.endswith(b"possible_duplicate_of\r\n")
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
        # LG-017: this lead was judged before prompt v5.
        *[""] * 6,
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


@pytest.mark.parametrize(
    ("employees", "locations", "label"),
    [
        ("1200", None, "too_big"),
        ("300", "60", "larger_than_ideal"),
        ("120", None, "in_range"),
        (None, "17", "unknown"),
        (None, None, "unknown"),
    ],
)
def test_a_v5_lead_fills_the_last_columns(
    employees: str | None, locations: str | None, label: str
) -> None:
    lead = _lead(
        business_type="manufacturer",
        stated_employees=employees,
        stated_locations=locations,
        rejection_reasons='["manufacturer", "low_score"]',
        possible_duplicate_of="epco.co",
    )

    row = _parse(render_csv([lead]))[1]

    assert row[13:] == [
        "manufacturer",
        employees or "",
        locations or "",
        label,
        "manufacturer | low_score",
        "epco.co",
    ]


def test_the_new_cells_cannot_hold_a_formula_either() -> None:
    lead = _lead(
        business_type="=A1",
        rejection_reasons='["=A1"]',
        possible_duplicate_of="=A1",
    )

    row = _parse(render_csv([lead]))[1]

    assert (row[13], row[17], row[18]) == ("'=A1", "'=A1", "'=A1")


class _Rows:
    def mappings(self) -> _Rows:
        return self

    def all(self) -> list[object]:
        return []


class _CapturingSession:
    def __init__(self) -> None:
        self.statements: list[Select[Any]] = []

    async def execute(self, statement: Select[Any]) -> _Rows:
        self.statements.append(statement)
        return _Rows()


async def test_the_export_query_reads_only_the_exported_values() -> None:
    session = _CapturingSession()

    await LeadRepository(cast("AsyncSession", session)).export_rows(
        status=None, min_score=None, run_id=None, contacts_status=None, limit=5
    )

    [statement] = session.statements
    dialect = postgresql.dialect()  # type: ignore[no-untyped-call]
    sql = str(statement.compile(dialect=dialect))
    assert "->>" in sql
    assert "leads.error_logs" not in sql
    assert [column.name for column in statement.selected_columns] == [
        "lead_id",
        "domain",
        "status",
        "ai_readiness_score",
        "contacts_status",
        "run_id",
        "created_at",
        "indexed_at",
        *_QUALIFICATION_KEYS,
        "business_type",
        "rejection_reasons",
        "stated_employees",
        "stated_locations",
        "possible_duplicate_of",
    ]


def test_a_v2_qualification_exports_the_same_columns() -> None:
    """LG-013 U34: v2 rows differ only in ``source_quotes``, which is not exported."""
    v2 = CompanyQualificationV2(
        company_name="Acme",
        estimated_tech_maturity="Legacy",
        source_quotes=[
            SourceQuote(
                text="We still invoice by hand.",
                url="https://acme.com/about",
                is_first_party=True,
            )
        ],
        pain_points_detected=["Manual invoices", "No CRM"],
        needs_automation=True,
        ai_readiness_score=8,
        personalized_pitch_angle="Automate invoicing",
        reasoning="Manual process.",
    ).model_dump(mode="json")

    header, row = _parse(render_csv([_lead(qualification=v2)]))

    assert len(header) == len(CSV_COLUMNS) == 19
    assert header == list(CSV_COLUMNS)
    assert row[4] == "Acme"
    assert row[5] == "Legacy"
    assert row[7] == "Manual invoices | No CRM"
    assert "acme.com/about" not in ",".join(row)
