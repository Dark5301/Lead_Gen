"""LG-015 B4: website contacts are captured best effort and kept private."""

import asyncio
import csv
import io
import logging
import uuid
from typing import Any

import pytest
from pydantic import SecretStr
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import delete, insert, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from leadgen.agents.site_people import SITE_PEOPLE_OUTPUT_TOOL, build_site_people_agent
from leadgen.config.settings import ApiConfig, Settings
from leadgen.db.engine import session_scope
from leadgen.db.models import (
    SITE_CONTACT_CHECKS,
    ContactAccessEvent,
    ContactSuppression,
    Lead,
    SiteContact,
)
from leadgen.db.repositories.contacts import sha256_hex
from leadgen.db.repositories.site_contacts import SiteContactRepository
from leadgen.domain.contacts import ContactAccessAction, ContactAccessActor
from leadgen.domain.enums import LeadStatus
from leadgen.domain.site_contacts import (
    InvalidSiteContactError,
    SiteContactItem,
    check_site_item,
)
from leadgen.services import site_contacts as site_service
from leadgen.services.budget import Meter
from leadgen.services.contacts import purge_expired
from leadgen.services.indexing import index_lead
from leadgen.services.qualification import enrich_and_qualify
from tests.integration.contacts_suite.support import seed_lead
from tests.support.infra import UnlimitedBudget
from tests.support.pipeline import (
    EVIDENCE,
    FakeEmbedder,
    FakeSearch,
    MemoryQdrant,
    api_client,
    document,
    make_deps,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")

Factory = async_sessionmaker[AsyncSession]
_KEY = "k" * 32
DOMAIN = "akronbearing.com"
TEAM = (
    f"{EVIDENCE}\n\nOur team\n\n"
    "Quentin Zebediah, Vice-President of Inside Sales, has led the desk since 1998."
)
CONTACT = (
    "## Contact Akron Bearing\n\n**Vice-President, Inside Sales**\n\n"
    "Phone: 800-686-9540 | Fax: 330-555-0199\n"
    "Email sales@akronbearing.com or zebediah.q@akronbearing.com for a quote."
)
THIRD_PARTY = "Akron Bearing: call 216-555-0142 or mail buyer@akronbearing.com."
SECRETS = (
    "Quentin",
    "Zebediah",
    "zebediah.q@akronbearing.com",
    "sales@akronbearing.com",
    "800-686-9540",
    "8006869540",
)
_PEOPLE = {
    "people": [
        {
            "full_name": "Quentin Zebediah",
            "role": "Vice-President of Inside Sales",
            "document_index": 0,
            "quote": (
                "Quentin Zebediah, Vice-President of Inside Sales, has led the desk"
            ),
        },
        {
            # Not on any page: dropped.
            "full_name": "Invented Person",
            "role": "Chief Executive Officer",
            "document_index": 0,
            "quote": "Invented Person, Chief Executive Officer",
        },
    ]
}


def _documents() -> list[Any]:
    return [
        document(f"https://{DOMAIN}/about", TEAM),
        document(f"https://www.{DOMAIN}/contact-us", CONTACT),
        document("https://directory.example/akron", THIRD_PARTY),
    ]


class Model:
    """Answers the qualification and the people agent; records who was asked."""

    def __init__(
        self, qualification: dict[str, Any], people: Any = None, *, delay: float = 0
    ) -> None:
        self.qualification = qualification
        self.people = _PEOPLE if people is None else people
        self.delay = delay
        self.asked: list[str] = []

    def build(self) -> FunctionModel:
        async def respond(
            messages: list[ModelMessage], info: AgentInfo
        ) -> ModelResponse:
            tool = info.output_tools[0].name
            self.asked.append(tool)
            if tool == SITE_PEOPLE_OUTPUT_TOOL:
                if self.delay:
                    await asyncio.sleep(self.delay)
                return ModelResponse(parts=[ToolCallPart(tool, self.people)])
            return ModelResponse(parts=[ToolCallPart(tool, self.qualification)])

        return FunctionModel(respond)


class CountingBudget(UnlimitedBudget):
    def __init__(self, *, llm_spent_after: int | None = None) -> None:
        super().__init__()
        self.llm = 0
        self._spent_after = llm_spent_after

    async def record(self, meter: Meter, amount: int = 1) -> None:
        if meter == "llm":
            self.llm += amount

    async def is_exhausted(self, meter: Meter, need: int = 1) -> bool:
        return (
            meter == "llm"
            and self._spent_after is not None
            and self.llm >= self._spent_after
        )


def _settings(settings: Settings) -> Settings:
    return settings.model_copy(update={"api": ApiConfig(api_key=SecretStr(_KEY))})


def _deps(
    settings: Settings,
    factory: Factory,
    model: Model,
    *,
    budget: UnlimitedBudget | None = None,
    store: Any = None,
    embedder: FakeEmbedder | None = None,
    people: bool = True,
) -> Any:
    return make_deps(
        _settings(settings),
        factory,
        search=FakeSearch(_documents()),
        model=model.build(),
        budget=budget,
        store=store,
        embedder=embedder,
        site_people_agent=(
            build_site_people_agent(settings.llm, "people prompt") if people else None
        ),
    )


async def _rows(factory: Factory, lead_id: uuid.UUID) -> list[SiteContact]:
    async with session_scope(factory) as session:
        return await SiteContactRepository(session).list_for_lead(lead_id)


async def _lead(factory: Factory, lead_id: uuid.UUID) -> Lead:
    async with session_scope(factory) as session:
        lead = await session.get(Lead, lead_id)
        assert lead is not None
        return lead


async def _new_lead(factory: Factory, run_id: uuid.UUID) -> uuid.UUID:
    return await seed_lead(factory, run_id, domain=DOMAIN, status=LeadStatus.DISCOVERED)


def _qualifies(qual_args: dict[str, Any]) -> dict[str, Any]:
    return {**qual_args, "ai_readiness_score": 9}


# --- storage: migration 0006 matches the model and the Python check -----------


async def test_the_table_has_the_named_checks(session_factory: Factory) -> None:
    async with session_scope(session_factory) as session:
        names = set(
            (
                await session.scalars(
                    text(
                        "SELECT conname FROM pg_constraint "
                        "WHERE conrelid = 'site_contacts'::regclass AND contype = 'c'"
                    )
                )
            ).all()
        )
    assert names == {f"ck_site_contacts_{name}" for name in SITE_CONTACT_CHECKS}


_SAMPLES: list[dict[str, Any]] = [
    {"kind": "email", "value": "sales@akronbearing.com"},
    {"kind": "email", "value": "Sales@akronbearing.com"},
    {"kind": "email", "value": "not-an-email"},
    {"kind": "email", "value": "x@y.com", "role": "Sales"},
    {"kind": "phone", "value": "(330) 555-1234"},
    {"kind": "phone", "value": "+91 98765 43210"},
    {"kind": "phone", "value": "800-686-9540"},
    {"kind": "phone", "value": "call us"},
    {"kind": "phone", "value": "((330) 555-1234"},
    {"kind": "contact_page", "value": "https://akronbearing.com/contact"},
    {"kind": "contact_page", "value": "javascript:alert(1)"},
    {"kind": "fax", "value": "330-555-0199"},
    {"kind": "email", "value": " "},
    {"kind": "person", "full_name": "John Smith", "role": "Sales", "quote": "q"},
    {"kind": "person", "full_name": " ", "role": "Sales", "quote": "q"},
    {"kind": "person", "full_name": "John Smith", "role": "Sales", "quote": None},
    {"kind": "person", "full_name": "A B", "role": "R", "quote": "q", "value": "v"},
    {
        "kind": "person",
        "full_name": "A B",
        "role": "R",
        "quote": "q",
        "email": "a.b@akronbearing.com",
    },
    {
        "kind": "person",
        "full_name": "A B",
        "role": "R",
        "quote": "q",
        "email": "A@b.com",
    },
    {"kind": "email", "value": "x@y.com", "source_url": "ftp://a.com"},
]


@pytest.mark.parametrize("sample", _SAMPLES)
async def test_python_and_database_agree(
    session_factory: Factory, run_id: uuid.UUID, sample: dict[str, Any]
) -> None:
    """Whatever the Python check lets through, the CHECK constraints accept."""
    lead_id = await seed_lead(session_factory, run_id, domain=f"{uuid.uuid4().hex}.com")
    row = {"source_url": "https://akronbearing.com/c", **sample}
    try:
        check_site_item(SiteContactItem(**row))
        python_ok = True
    except InvalidSiteContactError:
        python_ok = False

    try:
        async with session_scope(session_factory) as session:
            await session.execute(
                insert(SiteContact).values(lead_id=lead_id, position=1, **row)
            )
        db_ok = True
    except IntegrityError:
        db_ok = False

    assert python_ok == db_ok, (python_ok, db_ok)


async def test_rows_go_with_their_lead(
    session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await seed_lead(session_factory, run_id, domain=DOMAIN)
    async with session_scope(session_factory) as session:
        await SiteContactRepository(session).replace(
            lead_id,
            [
                SiteContactItem(
                    kind="phone", source_url="https://a.com/", value="800-686-9540"
                )
            ],
        )
    async with session_scope(session_factory) as session:
        await session.execute(delete(Lead).where(Lead.id == lead_id))

    assert await _rows(session_factory, lead_id) == []


async def test_one_bad_item_never_loses_the_others(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Approval change 2: each item is checked alone before the insert."""
    lead_id = await seed_lead(session_factory, run_id, domain=DOMAIN)
    deps = make_deps(worker_settings, session_factory)
    items = [
        SiteContactItem(
            kind="email", source_url="https://a.com/", value="sales@akronbearing.com"
        ),
        SiteContactItem(kind="phone", source_url="https://a.com/", value="not a phone"),
        SiteContactItem(
            kind="phone", source_url="https://a.com/", value="800-686-9540"
        ),
    ]
    caplog.set_level(logging.DEBUG, logger="leadgen")

    saved = await site_service._save(deps, lead_id, site_service._checked(items))

    assert [(r.kind, r.value) for r in await _rows(session_factory, lead_id)] == [
        ("email", "sales@akronbearing.com"),
        ("phone", "800-686-9540"),
    ]
    assert len(saved) == 2
    assert "error_type=InvalidSiteContactError reason=phone_shape" in caplog.text
    assert "not a phone" not in caplog.text


# --- capture during enrich_and_qualify ----------------------------------------


async def test_a_qualified_lead_gets_its_website_contacts(
    monkeypatch: pytest.MonkeyPatch,
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    qual_args: dict[str, Any],
) -> None:
    lead_id = await _new_lead(session_factory, run_id)
    model = Model(_qualifies(qual_args))
    budget = CountingBudget()
    deps = _deps(worker_settings, session_factory, model, budget=budget)

    outcome = await enrich_and_qualify(deps, lead_id)

    assert outcome.status is LeadStatus.QUALIFIED
    assert model.asked == ["submit_qualification", SITE_PEOPLE_OUTPUT_TOOL]
    # Both agents' requests are counted in the llm budget.
    assert budget.llm == 2
    rows = await _rows(session_factory, lead_id)
    assert [(r.kind, r.value or r.full_name, r.source_url) for r in rows] == [
        ("email", "sales@akronbearing.com", f"https://www.{DOMAIN}/contact-us"),
        ("email", "zebediah.q@akronbearing.com", f"https://www.{DOMAIN}/contact-us"),
        ("phone", "800-686-9540", f"https://www.{DOMAIN}/contact-us"),
        (
            "contact_page",
            f"https://www.{DOMAIN}/contact-us",
            f"https://www.{DOMAIN}/contact-us",
        ),
        ("person", "Quentin Zebediah", f"https://{DOMAIN}/about"),
    ]
    person = rows[-1]
    assert person.role == "Vice-President of Inside Sales"
    # The page shows no email next to the name, so none is attached or built.
    assert person.email is None

    async with api_client(monkeypatch, deps, api_key=_KEY) as client:
        response = await client.get(f"/v1/leads/{lead_id}/contacts")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    website = response.json()["website"]
    assert [(c["kind"], c["is_role_inbox"]) for c in website["channels"]] == [
        ("email", True),
        ("email", False),
        ("phone", False),
        ("contact_page", False),
    ]
    assert [
        (p["full_name"], p["role"], p["source_url"]) for p in website["people"]
    ] == [
        (
            "Quentin Zebediah",
            "Vice-President of Inside Sales",
            f"https://{DOMAIN}/about",
        )
    ]


async def test_website_contacts_need_the_api_key(
    monkeypatch: pytest.MonkeyPatch,
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
) -> None:
    lead_id = await seed_lead(session_factory, run_id, domain=DOMAIN)
    deps = make_deps(_settings(worker_settings), session_factory)

    async with api_client(monkeypatch, deps) as client:
        response = await client.get(f"/v1/leads/{lead_id}/contacts")

    assert response.status_code == 401


async def test_a_lead_that_does_not_pass_gets_nothing(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    qual_args: dict[str, Any],
) -> None:
    lead_id = await _new_lead(session_factory, run_id)
    model = Model(qual_args)
    deps = _deps(worker_settings, session_factory, model)

    outcome = await enrich_and_qualify(deps, lead_id)

    assert outcome.status is LeadStatus.DISQUALIFIED
    assert model.asked == ["submit_qualification"]
    assert await _rows(session_factory, lead_id) == []


async def _assert_lead_untouched(factory: Factory, lead_id: uuid.UUID) -> None:
    lead = await _lead(factory, lead_id)
    assert lead.status is LeadStatus.QUALIFIED
    assert lead.attempt_count == 1
    assert lead.error_logs == []


async def test_a_failing_people_agent_keeps_the_channels(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    qual_args: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    lead_id = await _new_lead(session_factory, run_id)
    model = Model(_qualifies(qual_args), people={"people": "not a list"})
    budget = CountingBudget()
    deps = _deps(worker_settings, session_factory, model, budget=budget)
    caplog.set_level(logging.DEBUG, logger="leadgen")

    outcome = await enrich_and_qualify(deps, lead_id)

    assert outcome.status is LeadStatus.QUALIFIED
    assert outcome.index_required
    await _assert_lead_untouched(session_factory, lead_id)
    kinds = [r.kind for r in await _rows(session_factory, lead_id)]
    assert "person" not in kinds
    assert "phone" in kinds
    # The failed run's retries were still counted.
    assert budget.llm == 1 + 1 + worker_settings.llm.agent_retries
    assert "site people skipped error_type=UpstreamError" in caplog.text


async def test_a_spent_llm_budget_skips_the_people_step(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    qual_args: dict[str, Any],
) -> None:
    lead_id = await _new_lead(session_factory, run_id)
    model = Model(_qualifies(qual_args))
    deps = _deps(
        worker_settings,
        session_factory,
        model,
        budget=CountingBudget(llm_spent_after=1),
    )

    outcome = await enrich_and_qualify(deps, lead_id)

    assert outcome.status is LeadStatus.QUALIFIED
    assert model.asked == ["submit_qualification"]
    await _assert_lead_untouched(session_factory, lead_id)
    assert "phone" in [r.kind for r in await _rows(session_factory, lead_id)]


async def test_a_failing_write_changes_nothing_about_the_lead(
    monkeypatch: pytest.MonkeyPatch,
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    qual_args: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def broken(self: object, *args: object) -> int:
        raise RuntimeError("Quentin Zebediah sales@akronbearing.com")

    monkeypatch.setattr(SiteContactRepository, "replace", broken)
    lead_id = await _new_lead(session_factory, run_id)
    deps = _deps(worker_settings, session_factory, Model(_qualifies(qual_args)))
    caplog.set_level(logging.DEBUG, logger="leadgen")

    outcome = await enrich_and_qualify(deps, lead_id)

    assert outcome.status is LeadStatus.QUALIFIED
    await _assert_lead_untouched(session_factory, lead_id)
    assert await _rows(session_factory, lead_id) == []
    assert "site contacts skipped" in caplog.text
    assert "error_type=RuntimeError" in caplog.text
    for secret in SECRETS:
        assert secret not in caplog.text


async def test_a_slow_capture_is_cut_off(
    monkeypatch: pytest.MonkeyPatch,
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    qual_args: dict[str, Any],
) -> None:
    monkeypatch.setattr(site_service, "SITE_CONTACTS_TIMEOUT_S", 0.2)
    lead_id = await _new_lead(session_factory, run_id)
    model = Model(_qualifies(qual_args), delay=5)
    deps = _deps(worker_settings, session_factory, model)

    outcome = await enrich_and_qualify(deps, lead_id)

    assert outcome.status is LeadStatus.QUALIFIED
    await _assert_lead_untouched(session_factory, lead_id)
    # LG-017: the phones were saved with the verdict, for the duplicate check. The
    # capture itself added nothing.
    rows = await _rows(session_factory, lead_id)
    assert [(r.kind, r.value) for r in rows] == [("phone", "800-686-9540")]


async def test_suppressed_emails_are_not_saved(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    qual_args: dict[str, Any],
) -> None:
    async with session_scope(session_factory) as session:
        session.add(
            ContactSuppression(email_sha256=sha256_hex("sales@akronbearing.com"))
        )
    lead_id = await _new_lead(session_factory, run_id)
    deps = _deps(worker_settings, session_factory, Model(_qualifies(qual_args)))

    await enrich_and_qualify(deps, lead_id)

    values = [r.value for r in await _rows(session_factory, lead_id)]
    assert "sales@akronbearing.com" not in values
    assert "zebediah.q@akronbearing.com" in values


# --- privacy ------------------------------------------------------------------


async def test_website_contacts_stay_out_of_index_csv_and_logs(
    monkeypatch: pytest.MonkeyPatch,
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    qual_args: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    lead_id = await _new_lead(session_factory, run_id)
    qdrant = MemoryQdrant()
    store = qdrant.store()
    embedder = FakeEmbedder()
    deps = _deps(
        worker_settings,
        session_factory,
        Model(_qualifies(qual_args)),
        store=store,
        embedder=embedder,
    )
    await store.ensure_collection()

    await enrich_and_qualify(deps, lead_id)
    assert len(await _rows(session_factory, lead_id)) == 5
    await index_lead(deps, lead_id)
    async with api_client(monkeypatch, deps, api_key=_KEY) as client:
        export = await client.get("/v1/leads/export")
        detail = await client.get(f"/v1/leads/{lead_id}/detail")

    payloads = repr(list(qdrant.collections["qualified_leads"].values()))
    for secret in SECRETS:
        assert secret not in " ".join(embedder.texts)
        assert secret not in payloads
        assert secret not in export.text
        assert secret not in detail.text
        assert secret not in caplog.text
    header = next(iter(csv.reader(io.StringIO(export.text))))
    assert header[0].endswith("lead_id")


# --- delete, suppress, purge --------------------------------------------------


async def _capture(factory: Factory, settings: Settings, lead_id: uuid.UUID) -> None:
    deps = make_deps(_settings(settings), factory)
    await site_service.capture_site_contacts(deps, lead_id, DOMAIN, _documents())


async def test_deleting_an_item_suppresses_its_email(
    monkeypatch: pytest.MonkeyPatch,
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
) -> None:
    lead_id = await seed_lead(session_factory, run_id, domain=DOMAIN)
    other = await seed_lead(session_factory, run_id, domain="other.com")
    await _capture(session_factory, worker_settings, lead_id)
    email = next(r for r in await _rows(session_factory, lead_id) if r.kind == "email")
    phone = next(r for r in await _rows(session_factory, lead_id) if r.kind == "phone")
    deps = make_deps(_settings(worker_settings), session_factory)

    async with api_client(monkeypatch, deps, api_key=_KEY) as client:
        gone = await client.delete(f"/v1/leads/{lead_id}/contacts/site/{email.id}")
        again = await client.delete(f"/v1/leads/{lead_id}/contacts/site/{email.id}")
        wrong_lead = await client.delete(f"/v1/leads/{other}/contacts/site/{phone.id}")
        phone_gone = await client.delete(
            f"/v1/leads/{lead_id}/contacts/site/{phone.id}"
        )

    assert gone.status_code == 204
    assert gone.headers["cache-control"] == "no-store"
    assert again.status_code == 404
    assert wrong_lead.status_code == 404
    assert phone_gone.status_code == 204
    async with session_scope(session_factory) as session:
        suppressed = set(
            (await session.scalars(select(ContactSuppression.email_sha256))).all()
        )
        events = (
            await session.execute(
                select(ContactAccessEvent.action, ContactAccessEvent.contact_id).where(
                    ContactAccessEvent.lead_id == lead_id
                )
            )
        ).all()
    assert suppressed == {sha256_hex("sales@akronbearing.com")}
    assert (ContactAccessAction.DELETE, email.id) in events
    assert (ContactAccessAction.DELETE, phone.id) in events

    # Captured again, the deleted address is never saved.
    await _capture(session_factory, worker_settings, lead_id)
    assert "sales@akronbearing.com" not in [
        r.value for r in await _rows(session_factory, lead_id)
    ]


async def test_the_purge_removes_old_website_contacts(
    session_factory: Factory, worker_settings: Settings, run_id: uuid.UUID
) -> None:
    old = await seed_lead(session_factory, run_id, domain=DOMAIN)
    fresh = await seed_lead(session_factory, run_id, domain="fresh.com")
    await _capture(session_factory, worker_settings, old)
    async with session_scope(session_factory) as session:
        await SiteContactRepository(session).replace(
            fresh,
            [
                SiteContactItem(
                    kind="phone", source_url="https://fresh.com/", value="800-555-0100"
                )
            ],
        )
        await session.execute(
            update(SiteContact)
            .where(SiteContact.lead_id == old)
            .values(created_at=text("now() - interval '40 days'"))
        )
    count = len(await _rows(session_factory, old))

    nothing = await purge_expired(
        session_factory, retention_days=None, actor=ContactAccessActor.CLI
    )
    assert nothing.site_contacts_deleted == 0
    assert len(await _rows(session_factory, old)) == count

    outcome = await purge_expired(
        session_factory, retention_days=30, actor=ContactAccessActor.CLI
    )

    assert outcome.site_contacts_deleted == count > 0
    assert await _rows(session_factory, old) == []
    assert len(await _rows(session_factory, fresh)) == 1
    async with session_scope(session_factory) as session:
        actions = (
            await session.scalars(
                select(ContactAccessEvent.action).where(
                    ContactAccessEvent.lead_id == old
                )
            )
        ).all()
    assert actions == [ContactAccessAction.PURGE]
