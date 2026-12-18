"""LG-015 B3: stored quotes come back cleaned; the stored row is unchanged."""

import pytest
from pydantic import SecretStr
from sqlalchemy import select, update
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
_GOOD = "Our inside sales team quotes every bearing order by phone and email."
_STORED = [
    {
        "text": "**Vice-President, Inside Sales**",
        "url": "https://akronbearing.com/contact",
        "is_first_party": True,
    },
    {
        "text": f"**{_GOOD}**  Call today.",
        "url": "https://akronbearing.com/about",
        "is_first_party": True,
    },
    {
        "text": "**Vice-President/Purchasing/Inside Sales**",
        "url": "https://akronbearing.com/contact",
        "is_first_party": True,
    },
]


async def test_the_api_shows_cleaned_quotes_and_keeps_the_stored_row(
    monkeypatch: pytest.MonkeyPatch, worker_settings: Settings, session_factory: Factory
) -> None:
    async with session_scope(session_factory) as session:
        run = await RunRepository(session).create(
            SeedRunRequest(mode="seed", seed_domains=["akronbearing.com"])
        )
    lead_id = await seed_lead(
        session_factory, run.id, domain="akronbearing.com", status=LeadStatus.INDEXED
    )
    stored = QUALIFICATION | {"source_quotes": _STORED}
    async with session_scope(session_factory) as session:
        await session.execute(
            update(Lead).where(Lead.id == lead_id).values(qualification=stored)
        )
    settings = worker_settings.model_copy(
        update={"api": ApiConfig(api_key=SecretStr(_KEY))}
    )
    deps = make_deps(settings, session_factory)

    async with api_client(monkeypatch, deps, api_key=_KEY) as client:
        detail = (await client.get(f"/v1/leads/{lead_id}/detail")).json()
        listing = (await client.get("/v1/leads")).json()["items"]

    expected = [
        {
            "text": f"{_GOOD} Call today.",
            "url": "https://akronbearing.com/about",
            "is_first_party": True,
        }
    ]
    assert detail["qualification"]["source_quotes"] == expected
    assert listing[0]["qualification"]["source_quotes"] == expected

    async with session_scope(session_factory) as session:
        row = (
            await session.scalars(select(Lead.qualification).where(Lead.id == lead_id))
        ).one()
    assert row is not None
    assert row["source_quotes"] == _STORED
