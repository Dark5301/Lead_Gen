import asyncio
import uuid
from collections.abc import Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

from pydantic import SecretStr
from redis.asyncio import Redis
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from taskiq import Context, TaskiqMessage

from leadgen.clients.contacts import CandidateSearch
from leadgen.config.settings import ContactsConfig, Settings
from leadgen.db.engine import session_scope
from leadgen.db.models import Lead, Run
from leadgen.domain.contacts import (
    ContactSearchStatus,
    ContactVerificationStatus,
    hunter_search_credits,
)
from leadgen.domain.enums import LeadStatus
from leadgen.domain.personas import PersonaSpec
from leadgen.domain.schemas import ContactCandidate, NormalizedDomain
from leadgen.services.budget import BudgetGuard
from leadgen.services.deps import PipelineDeps, QualifierV1
from tests.support.infra import UnlimitedBudget, memory_redis

SessionFactory = async_sessionmaker[AsyncSession]

QUALIFICATION: dict[str, Any] = {
    "company_name": "Example Dental",
    "estimated_tech_maturity": "Legacy",
    "ai_readiness_score": 8,
    "needs_automation": True,
    "pain_points_detected": ["Invoices are processed by hand"],
    "source_quotes": ["process invoices by hand"],
    "personalized_pitch_angle": "Automate invoice handling to save hours.",
    "reasoning": "The site says invoices are handled manually in spreadsheets.",
}


def candidate(
    email: str,
    *,
    title: str = "CEO",
    confidence: int | None = 90,
    name: str = "Jane Doe",
    phone: str | None = None,
    linkedin: str | None = None,
) -> ContactCandidate:
    return ContactCandidate(
        full_name=name,
        title=title,
        email=email,
        phone=phone,
        linkedin_url=linkedin,
        provider_confidence=confidence,
    )


class FakeEnricher:
    def __init__(
        self,
        candidates: list[ContactCandidate] | None = None,
        errors: list[Exception] | None = None,
        billed: int | None = None,
    ) -> None:
        self.candidates = candidates or []
        self.billed = billed
        self.errors = list(errors or [])
        self.calls = 0
        self.personas: list[PersonaSpec] = []

    async def find_candidates(
        self, domain: NormalizedDomain, *, persona: PersonaSpec
    ) -> CandidateSearch:
        self.calls += 1
        self.personas.append(persona)
        if self.errors:
            raise self.errors.pop(0)
        billed = (
            hunter_search_credits(len(self.candidates))
            if self.billed is None
            else self.billed
        )
        return CandidateSearch(candidates=list(self.candidates), billed=billed)

    async def aclose(self) -> None:
        return None


class FakeVerifier:
    def __init__(
        self,
        statuses: dict[str, ContactVerificationStatus] | None = None,
        default: ContactVerificationStatus = ContactVerificationStatus.VALID,
    ) -> None:
        self.statuses = statuses or {}
        self.default = default
        self.calls: list[str] = []

    async def verify(self, email: str) -> ContactVerificationStatus:
        self.calls.append(email)
        return self.statuses.get(email, self.default)

    async def aclose(self) -> None:
        return None


class FakeEmbedder:
    @property
    def dimension(self) -> int:
        return 4

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return [[0.0] * 4 for _ in texts]

    async def aclose(self) -> None:
        return None


@dataclass(frozen=True)
class FakeHit:
    lead_id: uuid.UUID


class FakeVectorStore:
    def __init__(self, hits: Sequence[FakeHit] = ()) -> None:
        self.hits = list(hits)

    async def search(
        self,
        vector: Sequence[float],
        *,
        limit: int,
        min_score: int | None = None,
    ) -> list[FakeHit]:
        return list(self.hits)

    async def aclose(self) -> None:
        return None


def contacts_settings(base: Settings, **overrides: Any) -> Settings:
    cfg = ContactsConfig(
        enabled=True, hunter_api_key=SecretStr("hunter-test-key"), **overrides
    )
    return base.model_copy(update={"contacts": cfg})


def build_deps(
    settings: Settings,
    session_factory: SessionFactory,
    *,
    enricher: Any | None,
    verifier: Any | None = None,
    embedder: Any | None = None,
    vector_store: Any | None = None,
    redis: Redis | None = None,
    budget: BudgetGuard | None = None,
) -> PipelineDeps:
    unused: Any = object()
    return PipelineDeps(
        settings=settings,
        session_factory=session_factory,
        search_client=unused,
        embedder=embedder or unused,
        vector_store=vector_store or unused,
        model=unused,
        discovery_agent=unused,
        qualifier=QualifierV1(unused),
        llm_semaphore=asyncio.Semaphore(1),
        redis=redis or memory_redis(),
        budget=budget or UnlimitedBudget(),
        contact_enricher=enricher,
        email_verifier=verifier,
        _closer=AsyncExitStack(),
    )


async def seed_lead(
    session_factory: SessionFactory,
    run_id: uuid.UUID,
    *,
    domain: str = "example.com",
    status: LeadStatus = LeadStatus.QUALIFIED,
    contacts_status: ContactSearchStatus = ContactSearchStatus.NOT_REQUESTED,
    contacts_attempts: int = 0,
    company_size: str | None = None,
) -> uuid.UUID:
    needs_qualification = status in (
        LeadStatus.QUALIFIED,
        LeadStatus.DISQUALIFIED,
        LeadStatus.INDEXED,
    )
    lead = Lead(
        run_id=run_id,
        domain=domain,
        status=status,
        contacts_status=contacts_status,
        contacts_attempts=contacts_attempts,
    )
    if needs_qualification:
        # Only set when present: a Python None would be stored as JSON null.
        lead.qualification = dict(QUALIFICATION)
        lead.ai_readiness_score = 8
        lead.prompt_version = "v1"
    if status is LeadStatus.INDEXED:
        lead.qdrant_point_id = uuid.uuid4()
        lead.indexed_at = datetime.now(UTC)
    async with session_scope(session_factory) as session:
        session.add(lead)
        await session.flush()
        lead_id = lead.id
        if company_size is not None:
            run = await session.get(Run, run_id)
            assert run is not None
            await session.execute(
                update(Run)
                .where(Run.id == run_id)
                .values(input_params={**run.input_params, "company_size": company_size})
            )
    return lead_id


def fake_context(
    *, retries: int = 0, task_name: str = "leadgen.enrich_contacts"
) -> Context:
    message = TaskiqMessage(
        task_id=str(uuid.uuid4()),
        task_name=task_name,
        labels={"_retries": retries},
        args=[],
        kwargs={},
    )
    return cast("Context", SimpleNamespace(message=message, broker=SimpleNamespace()))
