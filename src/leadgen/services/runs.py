import base64
import uuid
from datetime import datetime
from typing import Literal

from pydantic import AwareDatetime

from leadgen.db.engine import session_scope
from leadgen.db.repositories.runs import RunRepository
from leadgen.domain.errors import (
    InvalidCursorError,
    NoValidDomainsError,
    TooManySeedDomainsError,
)
from leadgen.domain.schemas import (
    MAX_RAW_DOMAIN_CHARS,
    RUN_DOMAIN_LIMIT,
    InternalContract,
    NormalizedDomain,
    Page,
    RunCreateResponse,
    RunListItem,
    RunListParams,
    RunRead,
    RunSummary,
    SectorRunRequest,
    SeedRunRequest,
)
from leadgen.services.compliance import excluded_domains, is_excluded
from leadgen.services.deps import PipelineDeps
from leadgen.utils.domains import normalize_domain, normalize_many
from leadgen.utils.text import truncate


class _RunCursor(InternalContract):
    c: AwareDatetime
    i: uuid.UUID
    # Marks the cursor as a run cursor, so a lead cursor is rejected here.
    k: Literal["run"]


def encode_run_cursor(created_at: datetime, run_id: uuid.UUID) -> str:
    payload = _RunCursor(c=created_at, i=run_id, k="run").model_dump_json()
    return base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")


def decode_run_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    padded = cursor + "=" * (-len(cursor) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded)
        parsed = _RunCursor.model_validate_json(raw)
    except ValueError as exc:
        raise InvalidCursorError from exc
    return parsed.c, parsed.i


def _split_excluded(
    seeds: list[str], excludes: frozenset[str]
) -> tuple[list[NormalizedDomain], list[str]]:
    """
    Normalize seeds; invalid and excluded inputs are both rejected.

    Raises TooManySeedDomainsError when more than RUN_DOMAIN_LIMIT domains
    remain after normalization and de-duplication, before exclusions.
    """
    accepted, rejected = normalize_many(seeds)
    if len(accepted) > RUN_DOMAIN_LIMIT:
        raise TooManySeedDomainsError(len(accepted), RUN_DOMAIN_LIMIT)
    for raw in seeds:
        domain = normalize_domain(raw)
        if domain is not None and is_excluded(domain, excludes):
            rejected.append(truncate(raw, MAX_RAW_DOMAIN_CHARS))
    accepted = [d for d in accepted if not is_excluded(d, excludes)]
    return accepted, rejected


async def create_run(
    deps: PipelineDeps,
    request: SeedRunRequest | SectorRunRequest,
) -> RunCreateResponse:
    if isinstance(request, SeedRunRequest):
        accepted, rejected = _split_excluded(
            request.seed_domains,
            excluded_domains(deps.settings.pipeline.exclude_domains),
        )
        if not accepted:
            raise NoValidDomainsError(rejected)
        accepted_count = len(accepted)
    else:
        accepted_count = 0
        rejected = []

    async with session_scope(deps.session_factory) as session:
        run = await RunRepository(session).create(request)

    return RunCreateResponse(
        run_id=run.id,
        status=run.status,
        accepted_count=accepted_count,
        rejected_inputs=rejected,
    )


async def get_run(
    deps: PipelineDeps,
    run_id: uuid.UUID,
) -> RunRead | None:
    async with session_scope(deps.session_factory) as session:
        repo = RunRepository(session)
        run = await repo.get(run_id)

        if run is None:
            return None

        counts = await repo.lead_counts(run_id)

    return RunRead(
        run=RunSummary.model_validate(run),
        lead_counts=counts,
    )


async def list_runs(deps: PipelineDeps, params: RunListParams) -> Page[RunListItem]:
    after = decode_run_cursor(params.cursor) if params.cursor is not None else None

    async with session_scope(deps.session_factory) as session:
        repo = RunRepository(session)
        rows = await repo.list_page(
            status=params.status, limit=params.limit, after=after
        )
        page = rows[: params.limit]
        counts = await repo.lead_counts_many([run.id for run in page])
        items = [
            RunListItem.from_summary(RunSummary.model_validate(run), counts[run.id])
            for run in page
        ]

    next_cursor: str | None = None
    if len(rows) > params.limit:
        last = page[-1]
        next_cursor = encode_run_cursor(last.created_at, last.id)

    return Page[RunListItem](items=items, next_cursor=next_cursor)
