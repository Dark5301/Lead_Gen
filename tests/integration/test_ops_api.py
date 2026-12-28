"""LG-011 I2-I5, I13, I14: the UI-facing API."""

import base64
import csv
import io
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import SecretStr
from pydantic_ai.usage import RunUsage
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import event, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from leadgen.config.settings import ApiConfig, Settings
from leadgen.db.engine import session_scope
from leadgen.db.models import ContactAccessEvent, Lead, Run
from leadgen.db.repositories.runs import RunRepository
from leadgen.domain.contacts import (
    ContactAccessAction,
    ContactAccessActor,
    ContactSearchStatus,
)
from leadgen.domain.enums import LeadStatus
from leadgen.domain.schemas import ErrorLogEntry, SectorRunRequest, SeedRunRequest
from leadgen.services.budget import BudgetGuard
from leadgen.services.contacts import enrich_contacts
from leadgen.workers.names import TASK_CONTACTS
from tests.integration.contacts_suite.support import (
    FakeEnricher,
    FakeVerifier,
    candidate,
    contacts_settings,
    seed_lead,
)
from tests.support.infra import UnlimitedBudget
from tests.support.pipeline import RecordingBroker, api_client, make_deps

pytestmark = pytest.mark.asyncio(loop_scope="session")

Factory = async_sessionmaker[AsyncSession]
_KEY = "k" * 32
_EMAIL = "ceo.person@example.com"
_BASE = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def _with_api(settings: Settings, **overrides: Any) -> Settings:
    values: dict[str, Any] = {"api_key": SecretStr(_KEY), **overrides}
    return settings.model_copy(update={"api": ApiConfig(**values)})


async def _make_run(
    factory: Factory,
    request: SeedRunRequest | SectorRunRequest,
    *,
    created_at: datetime,
) -> uuid.UUID:
    async with session_scope(factory) as session:
        run = await RunRepository(session).create(request)
        await session.execute(
            update(Run).where(Run.id == run.id).values(created_at=created_at)
        )
        return run.id


def _seed(*domains: str) -> SeedRunRequest:
    return SeedRunRequest(mode="seed", seed_domains=list(domains))


def _sector() -> SectorRunRequest:
    return SectorRunRequest(
        mode="sector",
        sector="Dental clinics",
        region="Pune",
        keywords=[],
    )


async def _events(factory: Factory) -> list[tuple[str, str, uuid.UUID | None]]:
    async with session_scope(factory) as session:
        rows = (
            await session.scalars(
                select(ContactAccessEvent).order_by(ContactAccessEvent.id)
            )
        ).all()
        return [(r.action.value, r.actor.value, r.contact_id) for r in rows]


# --- I2: GET /v1/runs -------------------------------------------------------


async def test_run_listing_pages_newest_first_with_counts(
    monkeypatch: pytest.MonkeyPatch,
    worker_settings: Settings,
    session_factory: Factory,
    engine: AsyncEngine,
) -> None:
    oldest = await _make_run(session_factory, _seed("a.com", "b.com"), created_at=_BASE)
    # Two runs with the same timestamp: the id breaks the tie.
    tied = [
        await _make_run(
            session_factory, _sector(), created_at=_BASE + timedelta(hours=1)
        )
        for _ in range(2)
    ]
    newest = await _make_run(
        session_factory, _seed("c.com"), created_at=_BASE + timedelta(hours=2)
    )
    await seed_lead(session_factory, oldest, domain="a.com")
    await seed_lead(
        session_factory, oldest, domain="b.com", status=LeadStatus.DISCOVERED
    )
    await seed_lead(session_factory, newest, domain="c.com", status=LeadStatus.INDEXED)
    async with session_scope(session_factory) as session:
        await RunRepository(session).mark_failed(
            newest,
            ErrorLogEntry(
                at=datetime.now(UTC),
                stage="discovery",
                error_type="UpstreamError",
                message="llm upstream error",
                retryable=False,
                attempt=1,
            ),
        )
    expected = [newest, *sorted(tied, reverse=True), oldest]
    deps = make_deps(_with_api(worker_settings), session_factory)

    selects: list[str] = []

    def count(_c: object, _cur: object, statement: str, *_rest: object) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            selects.append(statement)

    async with api_client(monkeypatch, deps, api_key=_KEY) as client:
        event.listen(engine.sync_engine, "before_cursor_execute", count)
        try:
            whole = await client.get("/v1/runs")
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", count)

        seen: list[str] = []
        cursor: str | None = None
        for _ in range(5):
            params: dict[str, Any] = {"limit": 1}
            if cursor is not None:
                params["cursor"] = cursor
            page = (await client.get("/v1/runs", params=params)).json()
            seen.extend(item["id"] for item in page["items"])
            cursor = page["next_cursor"]
            if cursor is None:
                break
        failed = await client.get("/v1/runs", params={"status": "FAILED"})

    assert whole.status_code == 200
    # One query for the page and one grouped query for all counts.
    assert len(selects) == 2
    items = {item["id"]: item for item in whole.json()["items"]}
    assert [item["id"] for item in whole.json()["items"]] == [str(i) for i in expected]
    assert whole.json()["next_cursor"] is None
    assert seen == [str(i) for i in expected]

    first = items[str(oldest)]
    assert first["mode"] == "seed"
    assert first["label"] == "2 seed domains"
    assert first["seed_count"] == 2
    assert first["error_type"] is None
    assert first["lead_counts"]["qualified"] == 1
    assert first["lead_counts"]["discovered"] == 1
    sector = items[str(tied[0])]
    assert sector["label"] == "Dental clinics · Pune"
    assert sector["seed_count"] is None
    assert "company_size" not in sector
    assert sum(sector["lead_counts"].values()) == 0
    assert items[str(newest)]["error_type"] == "UpstreamError"
    assert items[str(newest)]["lead_counts"]["indexed"] == 1
    assert "llm upstream error" not in whole.text
    assert [item["id"] for item in failed.json()["items"]] == [str(newest)]


async def test_run_listing_rejects_bad_cursors_and_requires_the_key(
    monkeypatch: pytest.MonkeyPatch,
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
) -> None:
    await seed_lead(session_factory, run_id, domain="a.com")
    await seed_lead(session_factory, run_id, domain="b.com")
    deps = make_deps(_with_api(worker_settings), session_factory)

    async with api_client(monkeypatch, deps, api_key=_KEY) as client:
        leads = (await client.get("/v1/leads", params={"limit": 1})).json()
        lead_cursor = await client.get(
            "/v1/runs", params={"cursor": leads["next_cursor"]}
        )
        garbage = await client.get(
            "/v1/runs", params={"cursor": base64.urlsafe_b64encode(b"{}").decode()}
        )
        bad_limit = await client.get("/v1/runs", params={"limit": 101})
    async with api_client(monkeypatch, deps) as anonymous:
        denied = await anonymous.get("/v1/runs")

    assert leads["next_cursor"] is not None
    assert lead_cursor.status_code == 400
    assert garbage.status_code == 400
    assert bad_limit.status_code == 422
    assert denied.status_code == 401


# --- I3: lead filters -------------------------------------------------------


async def test_lead_filters_by_run_and_contact_state(
    monkeypatch: pytest.MonkeyPatch,
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
) -> None:
    other = await _make_run(session_factory, _seed("z.com"), created_at=_BASE)
    found = await seed_lead(
        session_factory,
        run_id,
        domain="found.com",
        contacts_status=ContactSearchStatus.FOUND,
    )
    plain = await seed_lead(session_factory, run_id, domain="plain.com")
    elsewhere = await seed_lead(
        session_factory,
        other,
        domain="elsewhere.com",
        contacts_status=ContactSearchStatus.FOUND,
    )
    deps = make_deps(_with_api(worker_settings), session_factory)

    async def ids(client: Any, **params: str) -> set[str]:
        response = await client.get("/v1/leads", params=params)
        assert response.status_code == 200
        return {item["id"] for item in response.json()["items"]}

    async with api_client(monkeypatch, deps, api_key=_KEY) as client:
        by_run = await ids(client, run_id=str(run_id))
        by_state = await ids(client, contacts_status="FOUND")
        both = await ids(client, run_id=str(run_id), contacts_status="FOUND")
        none = await ids(client, run_id=str(uuid.uuid4()))
        bad_state = await client.get("/v1/leads", params={"contacts_status": "X"})
        bad_run = await client.get("/v1/leads", params={"run_id": "x"})
        one = await client.get(f"/v1/leads/{found}")
        detail = await client.get(f"/v1/leads/{found}/detail")

    assert by_run == {str(found), str(plain)}
    assert by_state == {str(found), str(elsewhere)}
    assert both == {str(found)}
    assert none == set()
    assert bad_state.status_code == bad_run.status_code == 422
    assert one.json()["contacts_status"] == "FOUND"
    assert detail.json()["contacts_status"] == "FOUND"


# --- I4: CSV export ---------------------------------------------------------


def _rows(content: bytes) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(content.decode("utf-8-sig"), newline="")))


async def test_export_headers_filters_and_no_contact_data(
    monkeypatch: pytest.MonkeyPatch,
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
) -> None:
    lead_id = await seed_lead(
        session_factory,
        run_id,
        domain="example.com",
        contacts_status=ContactSearchStatus.PENDING,
    )
    await seed_lead(
        session_factory, run_id, domain="other.com", status=LeadStatus.DISCOVERED
    )
    settings = contacts_settings(_with_api(worker_settings))
    deps = make_deps(
        settings,
        session_factory,
        enricher=FakeEnricher(
            [candidate(_EMAIL, name="Zebulon Quist", phone="+14155550123")]
        ),
        verifier=FakeVerifier(),
    )
    assert (await enrich_contacts(deps, lead_id)).saved_count == 1
    async with session_scope(session_factory) as session:
        await session.execute(
            text(
                "UPDATE leads SET qualification = jsonb_set(qualification, "
                "'{company_name}', '\"=cmd()\"') WHERE id = :id"
            ),
            {"id": lead_id},
        )

    async with api_client(monkeypatch, deps, api_key=_KEY) as client:
        everything = await client.get("/v1/leads/export")
        filtered = await client.get(
            "/v1/leads/export", params={"status": "QUALIFIED", "min_score": 8}
        )
        invalid = await client.get("/v1/leads/export", params={"status": "NOPE"})
    async with api_client(monkeypatch, deps) as anonymous:
        denied = await anonymous.get("/v1/leads/export")

    assert everything.status_code == 200
    assert everything.headers["content-type"] == "text/csv; charset=utf-8"
    assert re.fullmatch(
        r'attachment; filename="leads-\d{8}T\d{6}Z\.csv"',
        everything.headers["content-disposition"],
    )
    assert everything.headers["cache-control"] == "no-store"
    assert everything.headers["x-export-rows"] == "2"
    assert everything.headers["x-export-truncated"] == "false"
    assert everything.content.startswith(b"\xef\xbb\xbf")
    for secret in (_EMAIL, "Zebulon", "Quist", "+14155550123", "invoices by hand"):
        assert secret not in everything.text
    [row] = _rows(filtered.content)
    assert row["lead_id"] == str(lead_id)
    assert row["company_name"] == "'=cmd()"
    # Read out of the qualification by Postgres, as text.
    assert row["needs_automation"] == "true"
    assert row["pain_points"] == "Invoices are processed by hand"
    assert row["estimated_tech_maturity"] == "Legacy"
    assert row["contacts_status"] == "FOUND"
    assert invalid.status_code == 422
    assert denied.status_code == 401


async def test_export_reports_truncation(
    monkeypatch: pytest.MonkeyPatch,
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
) -> None:
    async with session_scope(session_factory) as session:
        session.add_all(Lead(domain=f"d{n}.com", run_id=run_id) for n in range(101))
    deps = make_deps(_with_api(worker_settings, export_max_rows=100), session_factory)

    async with api_client(monkeypatch, deps, api_key=_KEY) as client:
        response = await client.get("/v1/leads/export")

    assert response.headers["x-export-rows"] == "100"
    assert response.headers["x-export-truncated"] == "true"
    assert len(_rows(response.content)) == 100


# --- I5: GET /v1/meta -------------------------------------------------------


class _DownBudget(UnlimitedBudget):
    async def usage(self) -> list[Any]:
        raise RedisConnectionError("down")


async def test_meta_shape_has_no_secrets(
    monkeypatch: pytest.MonkeyPatch,
    worker_settings: Settings,
    session_factory: Factory,
    redis_client: Redis,
) -> None:
    settings = contacts_settings(_with_api(worker_settings))
    budget = BudgetGuard(redis_client, settings.budget)
    await budget.reserve("hunter_search")
    for model in ("openai:gemini-helium", "openai:other"):
        await budget.record_llm(
            model, RunUsage(requests=1, input_tokens=1_000_000, output_tokens=0)
        )
    deps = make_deps(settings, session_factory, redis=redis_client, budget=budget)

    async with api_client(monkeypatch, deps, api_key=_KEY) as client:
        response = await client.get("/v1/meta")
    async with api_client(monkeypatch, deps) as anonymous:
        denied = await anonymous.get("/v1/meta")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert set(body) == {
        "environment",
        "version",
        "llm_model",
        "embedding_model",
        "collection_name",
        "contacts_enabled",
        "contacts_verifier",
        "contacts_retention_days",
        "budgets",
        "llm_spend",
        "balances",
    }
    assert body["contacts_enabled"] is True
    assert body["contacts_retention_days"] == 365
    meters = {item["meter"]: item for item in body["budgets"]}
    assert set(meters) == {"hunter_search", "hunter_verify", "tavily", "llm"}
    assert meters["hunter_search"]["used"] == 1
    assert meters["hunter_search"]["cap"] == 100
    assert meters["tavily"]["cap"] is None
    assert [(m["model"], m["dollars"]) for m in body["llm_spend"]] == [
        ("gemini-helium", 1.5),
        ("other", None),
    ]
    assert [(b["service"], b["known"]) for b in body["balances"]] == [
        ("tavily", False),
        ("hunter", False),
    ]
    for secret in (
        _KEY,
        "sk-test",
        "tvly-test",
        "qdrant-test",
        "hunter-test-key",
        "postgresql",
        "redis://",
    ):
        assert secret not in response.text
    assert denied.status_code == 401


async def test_meta_without_redis_has_null_budgets(
    monkeypatch: pytest.MonkeyPatch,
    worker_settings: Settings,
    session_factory: Factory,
) -> None:
    deps = make_deps(_with_api(worker_settings), session_factory, budget=_DownBudget())

    async with api_client(monkeypatch, deps, api_key=_KEY) as client:
        response = await client.get("/v1/meta")

    assert response.status_code == 200
    assert response.json()["budgets"] is None
    assert response.json()["llm_spend"] is None


# --- I13 and I14: contact requests and the access audit ---------------------


async def _contact_state(factory: Factory, lead_id: uuid.UUID) -> tuple[str, int, int]:
    async with session_scope(factory) as session:
        lead = await session.get(Lead, lead_id)
        assert lead is not None
        return lead.contacts_status.value, lead.contacts_attempts, lead.contacts_kicks


@pytest.mark.parametrize(
    "previous",
    [
        ContactSearchStatus.NOT_REQUESTED,
        ContactSearchStatus.FOUND,
        ContactSearchStatus.NONE_FOUND,
        ContactSearchStatus.FAILED,
    ],
)
async def test_contact_request_opens_or_reopens_a_search(
    monkeypatch: pytest.MonkeyPatch,
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    previous: ContactSearchStatus,
) -> None:
    lead_id = await seed_lead(
        session_factory, run_id, contacts_status=previous, contacts_attempts=4
    )
    deps = make_deps(
        contacts_settings(_with_api(worker_settings)),
        session_factory,
        enricher=FakeEnricher(),
    )
    broker = RecordingBroker()

    async with api_client(monkeypatch, deps, broker=broker, api_key=_KEY) as client:
        response = await client.post(f"/v1/leads/{lead_id}/contacts/request")

    assert response.status_code == 202
    assert response.json() == {"lead_id": str(lead_id), "contacts_status": "PENDING"}
    assert await _contact_state(session_factory, lead_id) == ("PENDING", 0, 0)
    assert [m.task_name for m in broker.sent] == [TASK_CONTACTS]
    assert await _events(session_factory) == [("REQUEST", "api", None)]


@pytest.mark.parametrize(
    ("status", "contacts_status", "enabled", "detail"),
    [
        (LeadStatus.QUALIFIED, ContactSearchStatus.NOT_REQUESTED, False, "disabled"),
        (LeadStatus.QUALIFIED, ContactSearchStatus.PENDING, True, "in progress"),
        (LeadStatus.INDEXED, ContactSearchStatus.SEARCHING, True, "in progress"),
        (LeadStatus.DISCOVERED, ContactSearchStatus.NOT_REQUESTED, True, "eligible"),
    ],
)
async def test_contact_request_conflicts(
    monkeypatch: pytest.MonkeyPatch,
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    status: LeadStatus,
    contacts_status: ContactSearchStatus,
    enabled: bool,
    detail: str,
) -> None:
    lead_id = await seed_lead(
        session_factory, run_id, status=status, contacts_status=contacts_status
    )
    settings = _with_api(worker_settings)
    deps = make_deps(
        contacts_settings(settings) if enabled else settings,
        session_factory,
        enricher=FakeEnricher() if enabled else None,
    )
    broker = RecordingBroker()

    async with api_client(monkeypatch, deps, broker=broker, api_key=_KEY) as client:
        response = await client.post(f"/v1/leads/{lead_id}/contacts/request")

    assert response.status_code == 409
    assert detail in response.json()["detail"]
    assert broker.sent == []
    assert await _events(session_factory) == []


async def test_contact_request_missing_forbidden_and_kick_failure(
    monkeypatch: pytest.MonkeyPatch,
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
) -> None:
    lead_id = await seed_lead(session_factory, run_id)
    deps = make_deps(
        contacts_settings(_with_api(worker_settings)),
        session_factory,
        enricher=FakeEnricher(),
    )
    open_deps = make_deps(
        contacts_settings(worker_settings), session_factory, enricher=FakeEnricher()
    )

    async with api_client(monkeypatch, open_deps) as anonymous:
        forbidden = await anonymous.post(f"/v1/leads/{lead_id}/contacts/request")
    async with api_client(
        monkeypatch, deps, broker=RecordingBroker(fail=True), api_key=_KEY
    ) as client:
        missing = await client.post(f"/v1/leads/{uuid.uuid4()}/contacts/request")
        accepted = await client.post(f"/v1/leads/{lead_id}/contacts/request")

    assert forbidden.status_code == 403
    assert missing.status_code == 404
    assert accepted.status_code == 202
    assert (await _contact_state(session_factory, lead_id))[0] == "PENDING"


async def test_list_and_delete_are_audited_without_personal_data(
    monkeypatch: pytest.MonkeyPatch,
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
) -> None:
    lead_id = await seed_lead(
        session_factory, run_id, contacts_status=ContactSearchStatus.PENDING
    )
    deps = make_deps(
        contacts_settings(_with_api(worker_settings)),
        session_factory,
        enricher=FakeEnricher([candidate(_EMAIL)]),
        verifier=FakeVerifier(),
    )
    await enrich_contacts(deps, lead_id)

    async with api_client(monkeypatch, deps, api_key=_KEY) as client:
        listed = await client.get(f"/v1/leads/{lead_id}/contacts")
        contact_id = listed.json()["items"][0]["id"]
        unknown = await client.get(f"/v1/leads/{uuid.uuid4()}/contacts")
        deleted = await client.delete(f"/v1/leads/{lead_id}/contacts/{contact_id}")
        again = await client.delete(f"/v1/leads/{lead_id}/contacts/{contact_id}")

    assert unknown.status_code == 404
    assert deleted.status_code == 204
    assert again.status_code == 404
    assert await _events(session_factory) == [
        (ContactAccessAction.LIST.value, ContactAccessActor.API.value, None),
        ("DELETE", "api", uuid.UUID(contact_id)),
    ]
    async with session_scope(session_factory) as session:
        dump = await session.scalar(
            text("SELECT string_agg(e::text, ' ') FROM contact_access_events e")
        )
    assert _EMAIL not in str(dump)
