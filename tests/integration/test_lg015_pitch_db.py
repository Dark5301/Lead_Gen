"""LG-015 B2: the API and the CSV hide the pitch of a lead that did not pass."""

import csv
import io
import uuid

import pytest
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from leadgen.config.settings import ApiConfig, Settings
from leadgen.db.engine import session_scope
from leadgen.db.models import Lead
from leadgen.db.repositories.runs import RunRepository
from leadgen.domain.enums import LeadStatus
from leadgen.domain.schemas import SeedRunRequest
from tests.integration.contacts_suite.support import QUALIFICATION, seed_lead
from tests.support.pipeline import api_client, make_deps

pytestmark = pytest.mark.asyncio(loop_scope="session")

Factory = async_sessionmaker[AsyncSession]
_KEY = "k" * 32
_PITCH = QUALIFICATION["personalized_pitch_angle"]


async def _leads(factory: Factory) -> dict[LeadStatus, uuid.UUID]:
    async with session_scope(factory) as session:
        run = await RunRepository(session).create(
            SeedRunRequest(mode="seed", seed_domains=["a.com"])
        )
    return {
        status: await seed_lead(
            factory, run.id, domain=f"{status.value.lower()}.com", status=status
        )
        for status in (
            LeadStatus.QUALIFIED,
            LeadStatus.INDEXED,
            LeadStatus.DISQUALIFIED,
        )
    }


async def test_pitch_is_shown_only_for_leads_that_passed(
    monkeypatch: pytest.MonkeyPatch, worker_settings: Settings, session_factory: Factory
) -> None:
    ids = await _leads(session_factory)
    settings = worker_settings.model_copy(
        update={"api": ApiConfig(api_key=SecretStr(_KEY))}
    )
    deps = make_deps(settings, session_factory)

    async with api_client(monkeypatch, deps, api_key=_KEY) as client:
        listing = (await client.get("/v1/leads")).json()["items"]
        details = {
            status: (await client.get(f"/v1/leads/{lead_id}/detail")).json()
            for status, lead_id in ids.items()
        }
        cards = {
            status: (await client.get(f"/v1/leads/{lead_id}")).json()
            for status, lead_id in ids.items()
        }
        export = await client.get("/v1/leads/export")

    by_status = {item["status"]: item["qualification"] for item in listing}
    for status in ids:
        expected = None if status is LeadStatus.DISQUALIFIED else _PITCH
        for view in (
            by_status[status.value],
            details[status]["qualification"],
            cards[status]["qualification"],
        ):
            assert view["personalized_pitch_angle"] == expected
            assert view["reasoning"] == QUALIFICATION["reasoning"]

    rows = list(csv.DictReader(io.StringIO(export.content.decode("utf-8-sig"))))
    pitches = {row["status"]: row["personalized_pitch_angle"] for row in rows}
    assert pitches == {"QUALIFIED": _PITCH, "INDEXED": _PITCH, "DISQUALIFIED": ""}

    # Stored data is unchanged.
    async with session_scope(session_factory) as session:
        stored = (
            await session.scalars(
                select(Lead.qualification).where(
                    Lead.id == ids[LeadStatus.DISQUALIFIED]
                )
            )
        ).one()
    assert stored is not None
    assert stored["personalized_pitch_angle"] == _PITCH
