"""LG-017 S2 B6: old and new leads side by side in the API and the CSV."""

import csv
import io
import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pydantic import SecretStr
from sqlalchemy import event, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from leadgen.clients.qdrant import LeadHit
from leadgen.config.settings import ApiConfig, Settings
from leadgen.db.engine import session_scope
from leadgen.db.models import Lead
from leadgen.domain.enums import LeadStatus
from leadgen.domain.schemas import CompanyQualificationV5
from tests.integration.contacts_suite.support import QUALIFICATION, seed_lead
from tests.support.pipeline import MemoryQdrant, MemoryStore, api_client, make_deps

pytestmark = pytest.mark.asyncio(loop_scope="session")

Factory = async_sessionmaker[AsyncSession]
_KEY = "k" * 32
_QUOTE = "SENTINEL-QUOTE 1,200 employees"
_OLD = {
    "business_type": None,
    "size_label": None,
    "stated_employees": None,
    "stated_locations": None,
    "rejection_reasons": None,
    "possible_duplicate_of": None,
}


class _Hits(MemoryStore):
    """A vector store that finds the given leads."""

    def __init__(self, ids: list[uuid.UUID]) -> None:
        super().__init__(MemoryQdrant(), "leads")
        self.ids = ids

    async def search(self, *_a: Any, **_k: Any) -> list[LeadHit]:
        # Only the id is read.
        return [cast("LeadHit", SimpleNamespace(lead_id=i)) for i in self.ids]


async def _seed_v5(
    factory: Factory,
    run_id: uuid.UUID,
    domain: str,
    *,
    status: LeadStatus = LeadStatus.INDEXED,
    duplicate_of: uuid.UUID | None = None,
    **fields: Any,
) -> uuid.UUID:
    lead_id = await seed_lead(factory, run_id, domain=domain, status=status)
    stored = CompanyQualificationV5.model_validate(
        QUALIFICATION
        | {
            "source_quotes": [
                {"text": "a quote", "url": "https://a.com/", "is_first_party": True}
            ],
            "business_type": "distributor",
            "stated_employees": None,
            "stated_locations": None,
            "rejection_reasons": [],
        }
        | fields
    )
    async with session_scope(factory) as session:
        await session.execute(
            update(Lead)
            .where(Lead.id == lead_id)
            .values(
                qualification=stored.model_dump(mode="json"),
                prompt_version="v5",
                duplicate_of=duplicate_of,
            )
        )
    return lead_id


async def test_old_and_new_leads_in_lists_search_detail_and_csv(
    monkeypatch: pytest.MonkeyPatch,
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
) -> None:
    old = await seed_lead(
        session_factory, run_id, domain="old.com", status=LeadStatus.INDEXED
    )
    rejected = await _seed_v5(
        session_factory,
        run_id,
        "big.com",
        status=LeadStatus.DISQUALIFIED,
        business_type="manufacturer",
        stated_employees={
            "count": 1200,
            "text": _QUOTE,
            "url": "https://big.com/about",
        },
        rejection_reasons=["manufacturer", "too_big"],
    )
    marked = await _seed_v5(
        session_factory,
        run_id,
        "epco-sales.com",
        duplicate_of=old,
        stated_locations={"count": 17, "text": "17 branches", "url": "https://e.co/"},
    )
    new = {
        str(rejected): {
            "business_type": "manufacturer",
            "size_label": "too_big",
            "stated_employees": 1200,
            "stated_locations": None,
            "rejection_reasons": ["manufacturer", "too_big"],
            "possible_duplicate_of": None,
        },
        str(marked): {
            "business_type": "distributor",
            "size_label": "unknown",
            "stated_employees": None,
            "stated_locations": 17,
            "rejection_reasons": [],
            "possible_duplicate_of": {"id": str(old), "domain": "old.com"},
        },
        str(old): _OLD,
    }
    settings = worker_settings.model_copy(
        update={"api": ApiConfig(api_key=SecretStr(_KEY))}
    )
    deps = make_deps(settings, session_factory, store=_Hits([marked, old, rejected]))

    async with api_client(monkeypatch, deps, api_key=_KEY) as client:
        listed = await client.get("/v1/leads")
        found = await client.get("/v1/leads/search", params={"q": "hoses"})
        exported = await client.get("/v1/leads/export")
        one = await client.get(f"/v1/leads/{marked}")
        details = {
            lead_id: (await client.get(f"/v1/leads/{lead_id}/detail")).json()
            for lead_id in new
        }

    def shown(item: dict[str, Any]) -> dict[str, Any]:
        return {key: item[key] for key in _OLD}

    assert listed.status_code == found.status_code == exported.status_code == 200
    assert {i["id"]: shown(i) for i in listed.json()["items"]} == new
    # In the order of relevance, and only INDEXED leads.
    assert [i["id"] for i in found.json()["items"]] == [str(marked), str(old)]
    assert all(shown(i) == new[i["id"]] for i in found.json()["items"])
    assert shown(one.json()) == new[str(marked)]
    assert {lead_id: shown(d) for lead_id, d in details.items()} == new

    # The quotes behind the sizes are in the detail only.
    assert details[str(rejected)]["stated_employees_quote"] == {
        "text": _QUOTE,
        "url": "https://big.com/about",
    }
    assert details[str(marked)]["stated_employees_quote"] is None
    assert details[str(old)]["stated_locations_quote"] is None
    for response in (listed, found, exported):
        assert "SENTINEL" not in response.text
        assert "17 branches" not in response.text

    rows = {
        row["domain"]: row
        for row in csv.DictReader(io.StringIO(exported.content.decode("utf-8-sig")))
    }
    assert {key: rows["big.com"][key] for key in _OLD} == {
        "business_type": "manufacturer",
        "size_label": "too_big",
        "stated_employees": "1200",
        "stated_locations": "",
        "rejection_reasons": "manufacturer | too_big",
        "possible_duplicate_of": "",
    }
    assert rows["epco-sales.com"]["size_label"] == "unknown"
    assert rows["epco-sales.com"]["stated_locations"] == "17"
    assert rows["epco-sales.com"]["possible_duplicate_of"] == "old.com"
    assert {rows["old.com"][key] for key in _OLD} == {""}


async def test_a_list_asks_for_the_originals_once(
    monkeypatch: pytest.MonkeyPatch,
    worker_settings: Settings,
    session_factory: Factory,
    engine: AsyncEngine,
    run_id: uuid.UUID,
) -> None:
    async def statements() -> int:
        seen: list[str] = []

        def record(*args: Any) -> None:
            if "FROM leads" in args[2]:
                seen.append(args[2])

        event.listen(engine.sync_engine, "before_cursor_execute", record)
        try:
            assert (await client.get("/v1/leads")).status_code == 200
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", record)
        return len(seen)

    originals = [
        await seed_lead(session_factory, run_id, domain=f"o{n}.com") for n in range(3)
    ]
    settings = worker_settings.model_copy(
        update={"api": ApiConfig(api_key=SecretStr(_KEY))}
    )
    deps = make_deps(settings, session_factory)
    async with api_client(monkeypatch, deps, api_key=_KEY) as client:
        assert await statements() == 1
        for n, original in enumerate(originals):
            await _seed_v5(session_factory, run_id, f"d{n}.com", duplicate_of=original)
        assert await statements() == 2
