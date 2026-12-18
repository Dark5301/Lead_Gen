import json
import uuid
from collections.abc import AsyncIterator

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from leadgen.api.v1.router import router
from leadgen.clients.qdrant import lead_point_id
from leadgen.config.settings import ApiConfig, Settings
from leadgen.db.engine import session_scope
from leadgen.db.models import Lead
from leadgen.db.repositories.contacts import ContactRepository
from leadgen.db.repositories.leads import LeadRepository
from leadgen.domain.schemas import LeadDetail, LeadRead
from leadgen.services.contacts import enrich_contacts
from leadgen.services.deps import PipelineDeps

from .support import (
    FakeEmbedder,
    FakeEnricher,
    FakeHit,
    FakeVectorStore,
    FakeVerifier,
    build_deps,
    candidate,
    contacts_settings,
    seed_lead,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")

Factory = async_sessionmaker[AsyncSession]
_KEY = "k" * 32
_EMAIL = "ceo@example.com"


def _app(deps: PipelineDeps) -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    app.state.pipeline = deps
    return app


def _client(deps: PipelineDeps) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app(deps)), base_url="http://test"
    )


def _settings(base: Settings, *, api_key: str | None) -> Settings:
    api = ApiConfig(api_key=SecretStr(api_key) if api_key else None)
    return contacts_settings(base.model_copy(update={"api": api}))


@pytest_asyncio.fixture(loop_scope="session")
async def seeded(
    worker_settings: Settings, session_factory: Factory, run_id: uuid.UUID
) -> AsyncIterator[tuple[PipelineDeps, uuid.UUID]]:
    lead_id = await seed_lead(session_factory, run_id)
    async with session_scope(session_factory) as session:
        await ContactRepository(session).request(lead_id)
    deps = build_deps(
        _settings(worker_settings, api_key=_KEY),
        session_factory,
        enricher=FakeEnricher(
            [
                candidate("coo@example.com", title="COO", confidence=90, name="Coo P"),
                candidate(_EMAIL, title="CEO", confidence=95, name="Ceo P"),
            ]
        ),
        verifier=FakeVerifier(),
    )
    await enrich_contacts(deps, lead_id)
    yield deps, lead_id


async def test_get_returns_contacts_in_rank_order_with_no_store(
    seeded: tuple[PipelineDeps, uuid.UUID],
) -> None:
    deps, lead_id = seeded
    async with _client(deps) as client:
        response = await client.get(
            f"/v1/leads/{lead_id}/contacts", headers={"X-API-Key": _KEY}
        )
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    body = response.json()
    assert body["lead_id"] == str(lead_id)
    assert body["contacts_status"] == "FOUND"
    items = body["items"]
    assert [i["rank"] for i in items] == [1, 2]
    assert [i["email"] for i in items] == [_EMAIL, "coo@example.com"]
    assert items[0]["verification_status"] == "valid"
    assert items[0]["source_provider"] == "hunter"


async def test_get_empty_list_for_lead_without_contacts(
    worker_settings: Settings, session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await seed_lead(session_factory, run_id)
    deps = build_deps(
        _settings(worker_settings, api_key=_KEY), session_factory, enricher=None
    )
    async with _client(deps) as client:
        response = await client.get(
            f"/v1/leads/{lead_id}/contacts", headers={"X-API-Key": _KEY}
        )
    assert response.status_code == 200
    assert response.json() == {
        "lead_id": str(lead_id),
        "contacts_status": "NOT_REQUESTED",
        "items": [],
        # LG-015: what the lead's website publishes; empty for older leads.
        "website": {"channels": [], "people": []},
    }


async def test_get_unknown_lead_is_404_and_bad_id_is_422(
    seeded: tuple[PipelineDeps, uuid.UUID],
) -> None:
    deps, _ = seeded
    headers = {"X-API-Key": _KEY}
    async with _client(deps) as client:
        missing = await client.get(
            f"/v1/leads/{uuid.uuid4()}/contacts", headers=headers
        )
        invalid = await client.get("/v1/leads/not-a-uuid/contacts", headers=headers)
    assert missing.status_code == 404
    assert invalid.status_code == 422


async def test_forbidden_when_no_api_key_is_configured(
    worker_settings: Settings, session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await seed_lead(session_factory, run_id)
    deps = build_deps(
        _settings(worker_settings, api_key=None), session_factory, enricher=None
    )
    contact_id = uuid.uuid4()
    async with _client(deps) as client:
        for headers in ({}, {"X-API-Key": _KEY}):
            got = await client.get(f"/v1/leads/{lead_id}/contacts", headers=headers)
            deleted = await client.delete(
                f"/v1/leads/{lead_id}/contacts/{contact_id}", headers=headers
            )
            assert got.status_code == 403
            assert deleted.status_code == 403
            assert (
                got.json() == deleted.json() == {"detail": "contacts require api key"}
            )


@pytest.mark.parametrize("headers", [{}, {"X-API-Key": "wrong" * 8}])
async def test_auth_matrix_when_key_is_configured(
    seeded: tuple[PipelineDeps, uuid.UUID], headers: dict[str, str]
) -> None:
    deps, lead_id = seeded
    async with _client(deps) as client:
        got = await client.get(f"/v1/leads/{lead_id}/contacts", headers=headers)
        deleted = await client.delete(
            f"/v1/leads/{lead_id}/contacts/{uuid.uuid4()}", headers=headers
        )
    assert got.status_code == 401
    assert deleted.status_code == 401
    assert _EMAIL not in got.text


async def test_delete_removes_the_contact_and_blocks_reinsert_on_rerun(
    seeded: tuple[PipelineDeps, uuid.UUID], session_factory: Factory
) -> None:
    deps, lead_id = seeded
    headers = {"X-API-Key": _KEY}
    async with _client(deps) as client:
        listing = await client.get(f"/v1/leads/{lead_id}/contacts", headers=headers)
        victim = next(i for i in listing.json()["items"] if i["email"] == _EMAIL)

        gone = await client.delete(
            f"/v1/leads/{lead_id}/contacts/{victim['id']}", headers=headers
        )
        assert gone.status_code == 204
        assert gone.content == b""
        again = await client.delete(
            f"/v1/leads/{lead_id}/contacts/{victim['id']}", headers=headers
        )
        assert again.status_code == 404
        other_lead = await client.delete(
            f"/v1/leads/{uuid.uuid4()}/contacts/{victim['id']}", headers=headers
        )
        assert other_lead.status_code == 404

        async with session_scope(session_factory) as session:
            await session.execute(
                text("UPDATE leads SET contacts_status = 'SEARCHING' WHERE id = :id"),
                {"id": lead_id},
            )
        await enrich_contacts(deps, lead_id)

        after = await client.get(f"/v1/leads/{lead_id}/contacts", headers=headers)
    assert _EMAIL not in [i["email"] for i in after.json()["items"]]
    assert [i["rank"] for i in after.json()["items"]] == [1]


async def test_lead_response_models_carry_no_contact_data(
    seeded: tuple[PipelineDeps, uuid.UUID], session_factory: Factory
) -> None:
    _, lead_id = seeded
    async with session_scope(session_factory) as session:
        lead = await session.get(Lead, lead_id)
        assert lead is not None
        for model in (LeadRead, LeadDetail):
            payload = model.model_validate(lead, from_attributes=True).model_dump_json()
            assert _EMAIL not in payload
            assert "coo@example.com" not in payload
            assert "Ceo P" not in payload
            assert set(json.loads(payload)) >= {"id"}
    for model in (LeadRead, LeadDetail):
        fields = set(model.model_fields)
        assert not fields & {"email", "full_name", "phone", "linkedin_url", "contacts"}


async def test_openapi_exposes_contact_schemas_only_on_contact_routes(
    seeded: tuple[PipelineDeps, uuid.UUID],
) -> None:
    deps, _ = seeded
    spec = _app(deps).openapi()
    for path, item in spec["paths"].items():
        dumped = json.dumps(item)
        if path.endswith("/contacts/request"):
            assert "ContactRequestResponse" in dumped
            assert "ContactRead" not in dumped
        elif "/contacts" in path:
            assert "ContactList" in dumped or "204" in dumped
        else:
            assert "ContactRead" not in dumped
            assert "ContactList" not in dumped


async def test_lead_endpoints_never_return_contact_pii(
    seeded: tuple[PipelineDeps, uuid.UUID], session_factory: Factory
) -> None:
    seeded_deps, lead_id = seeded
    async with session_scope(session_factory) as session:
        lead = (await LeadRepository(session).get_many([lead_id]))[0]
        domain = lead.domain
        await LeadRepository(session).mark_indexed(
            lead_id, qdrant_point_id=lead_point_id(domain)
        )
    deps = build_deps(
        seeded_deps.settings,
        session_factory,
        enricher=None,
        embedder=FakeEmbedder(),
        vector_store=FakeVectorStore([FakeHit(lead_id)]),
    )
    forbidden = (_EMAIL, "coo@example.com", "Ceo P", "Coo P", "linkedin.com/in")
    paths = (
        "/v1/leads",
        "/v1/leads/search?q=automation",
        f"/v1/leads/{lead_id}",
        f"/v1/leads/{lead_id}/detail",
    )
    async with _client(deps) as client:
        for path in paths:
            response = await client.get(path, headers={"X-API-Key": _KEY})
            assert response.status_code == 200, path
            assert str(lead_id) in response.text, path
            for needle in forbidden:
                assert needle not in response.text, (path, needle)
