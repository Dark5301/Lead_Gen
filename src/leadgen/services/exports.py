"""Server-side CSV export of lead fields. Contacts are never exported."""

import csv
import io
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from leadgen.db.engine import session_scope
from leadgen.db.repositories.leads import LeadRepository
from leadgen.domain.company_size import size_label
from leadgen.domain.schemas import PITCH_STATUSES, LeadExportParams
from leadgen.services.deps import PipelineDeps

CSV_COLUMNS: Final[tuple[str, ...]] = (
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
    # LG-017; empty for a lead judged by prompt v1 to v4.
    "business_type",
    "stated_employees",
    "stated_locations",
    "size_label",
    "rejection_reasons",
    "possible_duplicate_of",
)
# Between the values of a cell that holds a list.
PAIN_POINT_SEPARATOR: Final[str] = " | "
# A spreadsheet may run a cell that starts with one of these as a formula.
_FORMULA_PREFIXES: Final[tuple[str, ...]] = ("=", "+", "-", "@", "\t", "\r")
_UTF8_BOM: Final[bytes] = b"\xef\xbb\xbf"


@dataclass(frozen=True, slots=True)
class LeadExport:
    content: bytes
    rows: int
    truncated: bool


def _safe_cell(value: str) -> str:
    return f"'{value}" if value.startswith(_FORMULA_PREFIXES) else value


def _text(value: object) -> str:
    return "" if value is None else str(value)


def _joined(raw: str | None) -> str:
    """``raw`` is the JSON array as Postgres returns it, in text form."""
    points = [] if raw is None else json.loads(raw) or []
    return PAIN_POINT_SEPARATOR.join(str(point) for point in points)


def _size_label(lead: Mapping[str, Any]) -> str | None:
    if lead.get("business_type") is None:
        # Not judged by prompt v5, which is not the same as "unknown".
        return None
    employees, locations = (
        None if (raw := lead.get(key)) is None else int(raw)
        for key in ("stated_employees", "stated_locations")
    )
    return size_label(employees, locations)


def _row(lead: Mapping[str, Any]) -> list[str]:
    indexed_at = lead["indexed_at"]
    # The pitch of a lead that did not pass is never shown (LG-015 B2).
    pitch = (
        lead["personalized_pitch_angle"] if lead["status"] in PITCH_STATUSES else None
    )
    values: tuple[object, ...] = (
        lead["lead_id"],
        lead["domain"],
        lead["status"].value,
        lead["ai_readiness_score"],
        lead["company_name"],
        lead["estimated_tech_maturity"],
        # Already "true" or "false": Postgres returned the value as text.
        lead["needs_automation"],
        _joined(lead["pain_points_detected"]),
        pitch,
        lead["contacts_status"].value,
        lead["run_id"],
        lead["created_at"].isoformat(),
        None if indexed_at is None else indexed_at.isoformat(),
        lead.get("business_type"),
        lead.get("stated_employees"),
        lead.get("stated_locations"),
        _size_label(lead),
        _joined(lead.get("rejection_reasons")),
        lead.get("possible_duplicate_of"),
    )
    return [_safe_cell(_text(value)) for value in values]


def render_csv(leads: Sequence[Mapping[str, Any]]) -> bytes:
    """UTF-8 with a byte order mark and CRLF line ends, so Excel reads it."""
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(CSV_COLUMNS)
    writer.writerows(_row(lead) for lead in leads)
    return _UTF8_BOM + buffer.getvalue().encode("utf-8")


async def leads_csv(deps: PipelineDeps, params: LeadExportParams) -> LeadExport:
    max_rows = deps.settings.api.export_max_rows
    async with session_scope(deps.session_factory) as session:
        leads = await LeadRepository(session).export_rows(
            status=params.status,
            min_score=params.min_score,
            run_id=params.run_id,
            contacts_status=params.contacts_status,
            limit=max_rows + 1,
        )
    kept = [{str(key): value for key, value in row.items()} for row in leads[:max_rows]]
    return LeadExport(
        content=render_csv(kept), rows=len(kept), truncated=len(leads) > max_rows
    )


__all__ = [
    "CSV_COLUMNS",
    "PAIN_POINT_SEPARATOR",
    "LeadExport",
    "leads_csv",
    "render_csv",
]
