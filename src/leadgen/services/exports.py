"""Server-side CSV export of lead fields. Contacts are never exported."""

import csv
import io
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from leadgen.db.engine import session_scope
from leadgen.db.models import Lead
from leadgen.db.repositories.leads import LeadRepository
from leadgen.domain.schemas import LeadExportParams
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
)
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
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _row(lead: Lead) -> list[str]:
    qualification = lead.qualification or {}
    pain_points = qualification.get("pain_points_detected") or []
    values: tuple[object, ...] = (
        lead.id,
        lead.domain,
        lead.status.value,
        lead.ai_readiness_score,
        qualification.get("company_name"),
        qualification.get("estimated_tech_maturity"),
        qualification.get("needs_automation"),
        PAIN_POINT_SEPARATOR.join(str(point) for point in pain_points),
        qualification.get("personalized_pitch_angle"),
        lead.contacts_status.value,
        lead.run_id,
        lead.created_at.isoformat(),
        None if lead.indexed_at is None else lead.indexed_at.isoformat(),
    )
    return [_safe_cell(_text(value)) for value in values]


def render_csv(leads: Sequence[Lead]) -> bytes:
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
    kept = leads[:max_rows]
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
