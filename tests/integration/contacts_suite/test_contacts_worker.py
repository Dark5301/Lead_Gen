import logging
import uuid
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from leadgen.clients.tavily import SourceDocument
from leadgen.config.settings import Settings
from leadgen.db.engine import session_scope
from leadgen.db.models import Lead
from leadgen.db.repositories.contacts import ContactRepository
from leadgen.domain.contacts import ContactSearchStatus
from leadgen.domain.enums import LeadStatus
from leadgen.domain.errors import UpstreamError
from leadgen.domain.schemas import CompanyQualification
from leadgen.services import assessment as qualification_service
from leadgen.services import evidence as evidence_service
from leadgen.services.qualification import QualifyOutcome, enrich_and_qualify
from leadgen.workers import names
from leadgen.workers.exceptions import TerminalTaskError
from leadgen.workers.tasks import qualification as qualification_task
from leadgen.workers.tasks.contacts import enrich_contacts_task
from tests.support.pipeline import document

from .support import (
    QUALIFICATION,
    FakeEnricher,
    FakeVerifier,
    build_deps,
    candidate,
    contacts_settings,
    fake_context,
    seed_lead,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")

Factory = async_sessionmaker[AsyncSession]
_EMAIL = "pii.person@example.com"
_NAME = "Pii Person"


def _retryable() -> UpstreamError:
    return UpstreamError(
        service="contacts",
        retryable=True,
        status_code=503,
        error_type="HttpStatusError",
    )


def _terminal() -> UpstreamError:
    return UpstreamError(
        service="contacts",
        retryable=False,
        status_code=400,
        error_type="HttpStatusError",
    )


async def _pending(
    factory: Factory, run_id: uuid.UUID, status: LeadStatus = LeadStatus.QUALIFIED
) -> uuid.UUID:
    lead_id = await seed_lead(factory, run_id, status=status)
    async with session_scope(factory) as session:
        assert await ContactRepository(session).request(lead_id)
    return lead_id


async def _lead(factory: Factory, lead_id: uuid.UUID) -> Lead:
    async with session_scope(factory) as session:
        lead = await session.get(Lead, lead_id)
        assert lead is not None
        return lead


@pytest.mark.parametrize("status", [LeadStatus.QUALIFIED, LeadStatus.INDEXED])
async def test_task_success_keeps_the_lead_status(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    status: LeadStatus,
) -> None:
    lead_id = await _pending(session_factory, run_id, status)
    deps = build_deps(
        contacts_settings(worker_settings),
        session_factory,
        enricher=FakeEnricher([candidate("ceo@example.com")]),
        verifier=FakeVerifier(),
    )
    await enrich_contacts_task(str(lead_id), fake_context(), deps)
    lead = await _lead(session_factory, lead_id)
    assert lead.status == status
    assert lead.contacts_status == ContactSearchStatus.FOUND
    assert lead.error_logs == []


async def test_retryable_failure_then_success(
    worker_settings: Settings, session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await _pending(session_factory, run_id)
    enricher = FakeEnricher([candidate("ceo@example.com")], errors=[_retryable()])
    deps = build_deps(
        contacts_settings(worker_settings),
        session_factory,
        enricher=enricher,
        verifier=FakeVerifier(),
    )

    with pytest.raises(UpstreamError) as info:
        await enrich_contacts_task(str(lead_id), fake_context(retries=0), deps)
    assert info.value.retryable is True
    assert info.value.__cause__ is None

    lead = await _lead(session_factory, lead_id)
    assert lead.status == LeadStatus.QUALIFIED
    assert lead.contacts_status == ContactSearchStatus.SEARCHING
    (entry,) = lead.error_logs
    assert entry["stage"] == "contacts"
    assert entry["retryable"] is True
    assert entry["message"] == "redacted"

    await enrich_contacts_task(str(lead_id), fake_context(retries=1), deps)
    lead = await _lead(session_factory, lead_id)
    assert lead.status == LeadStatus.QUALIFIED
    assert lead.contacts_status == ContactSearchStatus.FOUND
    assert len(lead.error_logs) == 1


async def test_retries_exhausted_fails_only_the_contact_search(
    worker_settings: Settings, session_factory: Factory, run_id: uuid.UUID
) -> None:
    settings = contacts_settings(worker_settings)
    lead_id = await _pending(session_factory, run_id, LeadStatus.INDEXED)
    deps = build_deps(
        settings, session_factory, enricher=FakeEnricher(errors=[_retryable()])
    )
    last = settings.worker.max_retries - 1

    with pytest.raises(TerminalTaskError) as info:
        await enrich_contacts_task(str(lead_id), fake_context(retries=last), deps)
    assert info.value.__cause__ is None
    assert info.value.__suppress_context__ is True

    lead = await _lead(session_factory, lead_id)
    assert lead.status == LeadStatus.INDEXED
    assert lead.contacts_status == ContactSearchStatus.FAILED
    (entry,) = lead.error_logs
    assert entry["stage"] == "contacts"
    assert entry["retryable"] is False
    assert entry["message"] == "redacted"


async def test_terminal_failure_fails_immediately(
    worker_settings: Settings, session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await _pending(session_factory, run_id)
    deps = build_deps(
        contacts_settings(worker_settings),
        session_factory,
        enricher=FakeEnricher(errors=[_terminal()]),
    )
    with pytest.raises(TerminalTaskError):
        await enrich_contacts_task(str(lead_id), fake_context(retries=0), deps)
    lead = await _lead(session_factory, lead_id)
    assert lead.status == LeadStatus.QUALIFIED
    assert lead.contacts_status == ContactSearchStatus.FAILED
    assert lead.error_logs[0]["retryable"] is False


async def test_exception_text_never_reaches_logs_results_or_the_database(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    leaky = f"{_NAME} <{_EMAIL}>"
    lead_id = await _pending(session_factory, run_id)
    deps = build_deps(
        contacts_settings(worker_settings),
        session_factory,
        enricher=FakeEnricher(errors=[TimeoutError(leaky), RuntimeError(leaky)]),
    )

    with pytest.raises(UpstreamError) as retry_info:
        await enrich_contacts_task(str(lead_id), fake_context(retries=0), deps)
    assert _EMAIL not in str(retry_info.value)
    assert _EMAIL not in repr(retry_info.value)
    assert retry_info.value.__cause__ is None

    with pytest.raises(TerminalTaskError) as terminal_info:
        await enrich_contacts_task(str(lead_id), fake_context(retries=1), deps)
    assert _EMAIL not in str(terminal_info.value)
    assert terminal_info.value.__cause__ is None

    lead = await _lead(session_factory, lead_id)
    assert _EMAIL not in str(lead.error_logs)
    assert _NAME not in str(lead.error_logs)
    assert [e["error_type"] for e in lead.error_logs] == [
        "TimeoutError",
        "RuntimeError",
    ]
    assert _EMAIL not in caplog.text
    assert _NAME not in caplog.text


async def test_task_ignores_an_invalid_payload(
    worker_settings: Settings, session_factory: Factory
) -> None:
    deps = build_deps(
        contacts_settings(worker_settings), session_factory, enricher=FakeEnricher()
    )
    await enrich_contacts_task("not-a-uuid", fake_context(), deps)


async def test_task_skips_when_nothing_is_pending(
    worker_settings: Settings, session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await seed_lead(session_factory, run_id)
    enricher = FakeEnricher([candidate("ceo@example.com")])
    deps = build_deps(
        contacts_settings(worker_settings), session_factory, enricher=enricher
    )
    await enrich_contacts_task(str(lead_id), fake_context(), deps)
    assert enricher.calls == 0


class _FakeKicker:
    kicks: ClassVar[list[tuple[str, str]]] = []
    fail_for: ClassVar[frozenset[str]] = frozenset()

    def __class_getitem__(cls, _item: object) -> type[_FakeKicker]:
        return cls

    def __init__(self, task_name: str, *, broker: object, labels: object) -> None:
        self.task_name = task_name

    async def kiq(self, *args: str) -> None:
        if self.task_name in self.fail_for:
            raise ConnectionError("redis down")
        self.kicks.append((self.task_name, args[0]))


@pytest.fixture
def kicker(monkeypatch: pytest.MonkeyPatch) -> type[_FakeKicker]:
    _FakeKicker.kicks = []
    _FakeKicker.fail_for = frozenset()
    monkeypatch.setattr(qualification_task, "AsyncKicker", _FakeKicker)
    return _FakeKicker


def _patch_outcome(monkeypatch: pytest.MonkeyPatch, outcome: QualifyOutcome) -> None:
    async def _fake(_deps: object, _lead_id: uuid.UUID) -> QualifyOutcome:
        return outcome

    monkeypatch.setattr(qualification_task, "enrich_and_qualify", _fake)


def _outcome(lead_id: uuid.UUID, **kwargs: Any) -> QualifyOutcome:
    base: dict[str, Any] = {
        "lead_id": lead_id,
        "status": LeadStatus.QUALIFIED,
        "index_required": True,
        "skipped": False,
        "agent_requests": 1,
        "contacts_required": False,
    }
    return QualifyOutcome(**(base | kwargs))


async def _run_qualify_task(deps: Any, lead_id: uuid.UUID) -> None:
    context = fake_context(task_name=names.TASK_QUALIFY)
    await qualification_task.enrich_and_qualify_task(str(lead_id), context, deps)


async def test_qualify_task_kicks_index_and_contacts_independently(
    monkeypatch: pytest.MonkeyPatch,
    kicker: type[_FakeKicker],
    worker_settings: Settings,
    session_factory: Factory,
) -> None:
    lead_id = uuid.uuid4()
    deps = build_deps(
        contacts_settings(worker_settings), session_factory, enricher=FakeEnricher()
    )
    _patch_outcome(monkeypatch, _outcome(lead_id, contacts_required=True))
    await _run_qualify_task(deps, lead_id)
    assert kicker.kicks == [
        (names.TASK_INDEX, str(lead_id)),
        (names.TASK_CONTACTS, str(lead_id)),
    ]


async def test_qualify_task_makes_zero_contact_kicks_when_not_required(
    monkeypatch: pytest.MonkeyPatch,
    kicker: type[_FakeKicker],
    worker_settings: Settings,
    session_factory: Factory,
) -> None:
    lead_id = uuid.uuid4()
    deps = build_deps(worker_settings, session_factory, enricher=None)
    _patch_outcome(monkeypatch, _outcome(lead_id, contacts_required=False))
    await _run_qualify_task(deps, lead_id)
    assert kicker.kicks == [(names.TASK_INDEX, str(lead_id))]


async def test_failed_contacts_kick_does_not_block_indexing_or_fail_the_task(
    monkeypatch: pytest.MonkeyPatch,
    kicker: type[_FakeKicker],
    worker_settings: Settings,
    session_factory: Factory,
) -> None:
    lead_id = uuid.uuid4()
    kicker.fail_for = frozenset({names.TASK_CONTACTS})
    deps = build_deps(
        contacts_settings(worker_settings), session_factory, enricher=FakeEnricher()
    )
    _patch_outcome(monkeypatch, _outcome(lead_id, contacts_required=True))
    await _run_qualify_task(deps, lead_id)
    assert kicker.kicks == [(names.TASK_INDEX, str(lead_id))]


async def test_contacts_kick_does_not_depend_on_indexing(
    monkeypatch: pytest.MonkeyPatch,
    kicker: type[_FakeKicker],
    worker_settings: Settings,
    session_factory: Factory,
) -> None:
    lead_id = uuid.uuid4()
    kicker.fail_for = frozenset({names.TASK_INDEX})
    deps = build_deps(
        contacts_settings(worker_settings), session_factory, enricher=FakeEnricher()
    )
    _patch_outcome(monkeypatch, _outcome(lead_id, contacts_required=True))

    await _run_qualify_task(deps, lead_id)

    assert kicker.kicks == [(names.TASK_CONTACTS, str(lead_id))]


async def test_both_kicks_fail_task_still_returns(
    monkeypatch: pytest.MonkeyPatch,
    kicker: type[_FakeKicker],
    worker_settings: Settings,
    session_factory: Factory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    lead_id = uuid.uuid4()
    kicker.fail_for = frozenset({names.TASK_INDEX, names.TASK_CONTACTS})
    deps = build_deps(
        contacts_settings(worker_settings), session_factory, enricher=FakeEnricher()
    )
    _patch_outcome(monkeypatch, _outcome(lead_id, contacts_required=True))

    await _run_qualify_task(deps, lead_id)

    assert kicker.kicks == []
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2
    assert all("redis down" not in r.getMessage() for r in caplog.records)
    assert "redis down" not in caplog.text


def _patch_qualification(monkeypatch: pytest.MonkeyPatch, outcome: LeadStatus) -> None:
    async def _research(*_a: Any, **_k: Any) -> list[SourceDocument]:
        return [document("https://example.com/about")]

    async def _run(*_a: Any, **_k: Any) -> SimpleNamespace:
        return SimpleNamespace(
            output=CompanyQualification(**QUALIFICATION),
            requests=1,
            model_name="openai:gpt-test",
        )

    monkeypatch.setattr(evidence_service, "research_company", _research)
    monkeypatch.setattr(evidence_service, "select_documents", lambda docs, **_k: docs)
    monkeypatch.setattr(
        qualification_service,
        "QualificationDeps",
        SimpleNamespace(
            from_documents=lambda **_k: SimpleNamespace(context_sha256="a" * 64)
        ),
    )
    monkeypatch.setattr(qualification_service, "run_qualification", _run)
    monkeypatch.setattr(
        qualification_service, "decide_outcome", lambda *_a, **_k: outcome
    )


@pytest.mark.parametrize(
    ("outcome", "with_enricher", "required", "expected_state"),
    [
        (LeadStatus.QUALIFIED, True, True, ContactSearchStatus.PENDING),
        (LeadStatus.QUALIFIED, False, False, ContactSearchStatus.NOT_REQUESTED),
        (LeadStatus.DISQUALIFIED, True, False, ContactSearchStatus.NOT_REQUESTED),
    ],
)
async def test_qualification_requests_contacts_only_for_qualified_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    outcome: LeadStatus,
    with_enricher: bool,
    required: bool,
    expected_state: ContactSearchStatus,
) -> None:
    _patch_qualification(monkeypatch, outcome)
    lead_id = await seed_lead(session_factory, run_id, status=LeadStatus.DISCOVERED)
    deps = build_deps(
        contacts_settings(worker_settings),
        session_factory,
        enricher=FakeEnricher() if with_enricher else None,
    )
    result = await enrich_and_qualify(deps, lead_id)
    assert result.skipped is False
    assert result.status == outcome
    assert result.contacts_required is required
    lead = await _lead(session_factory, lead_id)
    assert lead.contacts_status == expected_state
