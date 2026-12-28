import datetime
import enum
import uuid
from typing import Any, ClassVar

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    MetaData,
    SmallInteger,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy import Enum as SAEnum
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from leadgen.domain.contacts import (
    ContactAccessAction,
    ContactAccessActor,
    ContactProvider,
    ContactSearchStatus,
    ContactSeniority,
    ContactVerificationStatus,
)
from leadgen.domain.enums import LeadStatus, ResearchStatus, RunStatus
from leadgen.domain.site_contacts import (
    MAX_SITE_POSITION,
    SITE_EMAIL_MAX_CHARS,
    SITE_EMAIL_REGEX,
    SITE_NAME_MAX_CHARS,
    SITE_PHONE_REGEX,
    SITE_QUOTE_MAX_CHARS,
    SITE_ROLE_MAX_CHARS,
    SITE_URL_MAX_CHARS,
    SITE_URL_REGEX,
    SITE_VALUE_MAX_CHARS,
)

__all__ = [
    "Base",
    "Contact",
    "ContactAccessEvent",
    "ContactSuppression",
    "Lead",
    "LeadResearch",
    "Run",
    "SiteContact",
    "VectorCollection",
]


def _enum_check(column: str, enum_cls: type[enum.StrEnum]) -> str:
    vals = ", ".join(f"'{m.value}'" for m in enum_cls)
    return f"{column} IN ({vals})"


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(table_name)s_%(column_0_N_name)s",
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
            "pk": "pk_%(table_name)s",
        }
    )

    type_annotation_map: ClassVar[dict[Any, Any]] = {
        datetime.datetime: DateTime(timezone=True),
        dict[str, Any]: JSONB,
        list[dict[str, Any]]: JSONB,
    }


class Run(Base):
    __tablename__ = "runs"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )

    status: Mapped[RunStatus] = mapped_column(
        SAEnum(
            RunStatus,
            name="run_status",
            native_enum=False,
            length=32,
            create_constraint=False,
            validate_strings=True,
            values_callable=lambda e: [m.value for m in e],
        ),
        nullable=False,
        default=RunStatus.PENDING,
        server_default="PENDING",
    )

    input_params: Mapped[dict[str, Any]] = mapped_column(nullable=False)

    error: Mapped[dict[str, Any] | None] = mapped_column()

    created_at: Mapped[datetime.datetime] = mapped_column(
        server_default=func.now(), nullable=False
    )

    # ORM onupdate fires only for ORM-flushed UPDATEs. Core UPDATE statements
    # issued by repositories MUST set updated_at explicitly.
    updated_at: Mapped[datetime.datetime] = mapped_column(
        server_default=func.now(), onupdate=func.now(), nullable=False
    )

    started_at: Mapped[datetime.datetime | None] = mapped_column()

    finished_at: Mapped[datetime.datetime | None] = mapped_column()

    leads: Mapped[list[Lead]] = relationship(
        back_populates="run", lazy="raise", passive_deletes=True
    )

    __table_args__ = (
        CheckConstraint(
            "finished_at IS NULL OR started_at IS NULL OR finished_at >= started_at",
            name="finished_after_started",
        ),
        CheckConstraint(_enum_check("status", RunStatus), name="status_valid"),
        Index("ix_runs_created_at_id", "created_at", "id"),
    )


class Lead(Base):
    __tablename__ = "leads"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )

    run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("runs.id", ondelete="SET NULL"), index=True
    )

    domain: Mapped[str] = mapped_column(String(253), nullable=False)

    status: Mapped[LeadStatus] = mapped_column(
        SAEnum(
            LeadStatus,
            name="lead_status",
            native_enum=False,
            length=32,
            create_constraint=False,
            validate_strings=True,
            values_callable=lambda e: [m.value for m in e],
        ),
        nullable=False,
        default=LeadStatus.DISCOVERED,
        server_default="DISCOVERED",
    )

    qualification: Mapped[dict[str, Any] | None] = mapped_column()

    ai_readiness_score: Mapped[int | None] = mapped_column(SmallInteger)

    prompt_version: Mapped[str | None] = mapped_column(String(32))

    model_name: Mapped[str | None] = mapped_column(String(100))

    context_sha256: Mapped[str | None] = mapped_column(String(64))

    qdrant_point_id: Mapped[uuid.UUID | None] = mapped_column()

    attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )

    # error_logs entry contract (append-only, never mutate in place):
    #   at          ISO-8601 UTC timestamp
    #   stage       pipeline stage that failed
    #   error_type  exception or error class name
    #   message     at most 2000 chars, never secrets
    #   retryable   bool
    #   attempt     int
    # Repositories append via: error_logs = error_logs || :entry::jsonb
    error_logs: Mapped[list[dict[str, Any]]] = mapped_column(
        nullable=False, server_default=text("'[]'::jsonb")
    )

    created_at: Mapped[datetime.datetime] = mapped_column(
        server_default=func.now(), nullable=False
    )

    # ORM onupdate fires only for ORM-flushed UPDATEs. Core UPDATE statements
    # issued by repositories MUST set updated_at explicitly.
    updated_at: Mapped[datetime.datetime] = mapped_column(
        server_default=func.now(), onupdate=func.now(), nullable=False
    )

    indexed_at: Mapped[datetime.datetime | None] = mapped_column()

    contacts_status: Mapped[ContactSearchStatus] = mapped_column(
        SAEnum(
            ContactSearchStatus,
            name="contact_search_status",
            native_enum=False,
            length=32,
            create_constraint=False,
            validate_strings=True,
            values_callable=lambda e: [m.value for m in e],
        ),
        nullable=False,
        default=ContactSearchStatus.NOT_REQUESTED,
        server_default="NOT_REQUESTED",
    )

    contacts_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )

    contacts_updated_at: Mapped[datetime.datetime] = mapped_column(
        server_default=func.now(), nullable=False
    )

    # Sweeper re-kicks of a PENDING contact search; reset by every new request.
    contacts_kicks: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=0, server_default="0"
    )

    # Set when this looks like the same company as an older lead (LG-017). Its
    # contact search is then never requested automatically.
    duplicate_of: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("leads.id", ondelete="SET NULL"), index=True
    )

    # "Research again" (LG-020). Every column has a server default or is nullable, so
    # the version before 0008 can still write leads.
    research_status: Mapped[ResearchStatus] = mapped_column(
        SAEnum(
            ResearchStatus,
            name="research_status",
            native_enum=False,
            length=16,
            create_constraint=False,
            validate_strings=True,
            values_callable=lambda e: [m.value for m in e],
        ),
        nullable=False,
        default=ResearchStatus.IDLE,
        server_default="IDLE",
    )

    # Names one click; the credits and evidence of its attempts are kept under it.
    research_id: Mapped[uuid.UUID | None] = mapped_column()

    research_attempts: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=0, server_default="0"
    )

    research_updated_at: Mapped[datetime.datetime] = mapped_column(
        server_default=func.now(), nullable=False
    )

    research_error_type: Mapped[str | None] = mapped_column(String(200))

    run: Mapped[Run | None] = relationship(back_populates="leads", lazy="raise")

    __table_args__ = (
        UniqueConstraint("domain"),
        CheckConstraint(_enum_check("status", LeadStatus), name="status_valid"),
        CheckConstraint(
            "domain = lower(domain) AND domain ~ "
            r"'^(?=.{1,253}$)"
            r"([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
            r"[a-z0-9-]{2,63}$'",
            name="domain_normalized",
        ),
        CheckConstraint(
            "ai_readiness_score IS NULL OR ai_readiness_score BETWEEN 1 AND 10",
            name="score_range",
        ),
        CheckConstraint(
            "status NOT IN ('QUALIFIED','DISQUALIFIED','INDEXED') OR ("
            "qualification IS NOT NULL "
            "AND ai_readiness_score IS NOT NULL "
            "AND prompt_version IS NOT NULL)",
            name="qualification_present",
        ),
        CheckConstraint(
            "status <> 'INDEXED' OR ("
            "qdrant_point_id IS NOT NULL AND indexed_at IS NOT NULL)",
            name="indexed_consistency",
        ),
        CheckConstraint("attempt_count >= 0", name="attempt_nonneg"),
        CheckConstraint(
            "jsonb_typeof(error_logs) = 'array'", name="error_logs_is_array"
        ),
        Index("ix_leads_status_updated_at", "status", "updated_at"),
        Index(
            "ix_leads_qualified_score",
            "ai_readiness_score",
            postgresql_where=text("status IN ('QUALIFIED', 'INDEXED')"),
        ),
        Index("ix_leads_created_at_id", "created_at", "id"),
        CheckConstraint(
            _enum_check("contacts_status", ContactSearchStatus),
            name="contacts_status_valid",
        ),
        CheckConstraint("contacts_attempts >= 0", name="contacts_attempts_nonneg"),
        CheckConstraint("contacts_kicks >= 0", name="contacts_kicks_nonneg"),
        CheckConstraint(
            "contacts_status = 'NOT_REQUESTED' OR qualification IS NOT NULL",
            name="contacts_requires_qualification",
        ),
        CheckConstraint("duplicate_of <> id", name="duplicate_of_other"),
        Index(
            "ix_leads_contacts_status_contacts_updated_at",
            "contacts_status",
            "contacts_updated_at",
            postgresql_where=text("contacts_status IN ('PENDING','SEARCHING')"),
        ),
        CheckConstraint(
            _enum_check("research_status", ResearchStatus),
            name="research_status_valid",
        ),
        CheckConstraint("research_attempts >= 0", name="research_attempts_nonneg"),
        CheckConstraint(
            "research_status NOT IN ('WAITING','RUNNING') OR research_id IS NOT NULL",
            name="research_in_flight_has_id",
        ),
        Index(
            "ix_leads_research_status_research_updated_at",
            "research_status",
            "research_updated_at",
            postgresql_where=text("research_status IN ('WAITING','RUNNING')"),
        ),
    )


class LeadResearch(Base):
    """
    One finished research of a lead (LG-020): the seven pieces with their checked
    facts, the searches and what they cost.

    Never holds page text or the name of a person; served by the lead detail only.
    """

    __tablename__ = "lead_research"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )

    lead_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("leads.id", ondelete="CASCADE"), nullable=False
    )

    created_at: Mapped[datetime.datetime] = mapped_column(
        server_default=func.now(), nullable=False
    )

    trigger: Mapped[str] = mapped_column(String(8), nullable=False)

    mode: Mapped[str] = mapped_column(String(8), nullable=False)

    # Null for a research in pages mode, which has no pieces.
    pieces: Mapped[dict[str, Any] | None] = mapped_column()

    searches: Mapped[list[dict[str, Any]]] = mapped_column(
        nullable=False, server_default=text("'[]'::jsonb")
    )

    domains: Mapped[list[dict[str, Any]]] = mapped_column(
        nullable=False, server_default=text("'[]'::jsonb")
    )

    credits_used: Mapped[int | None] = mapped_column(SmallInteger)

    credits_at_last_fact: Mapped[int | None] = mapped_column(SmallInteger)

    stop_reason: Mapped[str | None] = mapped_column(String(32))

    model: Mapped[str | None] = mapped_column(String(100))

    prompt_version: Mapped[str | None] = mapped_column(String(32))

    research_input_tokens: Mapped[int | None] = mapped_column(Integer)

    research_output_tokens: Mapped[int | None] = mapped_column(Integer)

    check_model: Mapped[str | None] = mapped_column(String(100))

    check_input_tokens: Mapped[int | None] = mapped_column(Integer)

    check_output_tokens: Mapped[int | None] = mapped_column(Integer)

    status_before: Mapped[str] = mapped_column(String(32), nullable=False)

    score_before: Mapped[int | None] = mapped_column(SmallInteger)

    status_after: Mapped[str] = mapped_column(String(32), nullable=False)

    score_after: Mapped[int | None] = mapped_column(SmallInteger)

    __table_args__ = (
        CheckConstraint("trigger IN ('run', 'again')", name="trigger_valid"),
        CheckConstraint("mode IN ('pages', 'agent')", name="mode_valid"),
        CheckConstraint(
            "mode <> 'agent' OR (pieces IS NOT NULL AND credits_used IS NOT NULL"
            " AND stop_reason IS NOT NULL AND model IS NOT NULL"
            " AND prompt_version IS NOT NULL)",
            name="agent_complete",
        ),
        Index("ix_lead_research_lead_id_created_at", "lead_id", "created_at"),
    )

    def __repr__(self) -> str:
        return f"LeadResearch(id={self.id!r}, lead_id={self.lead_id!r})"


class Contact(Base):
    __tablename__ = "contacts"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )

    lead_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("leads.id", ondelete="CASCADE"), nullable=False
    )

    full_name: Mapped[str] = mapped_column(String(200), nullable=False)

    title: Mapped[str] = mapped_column(String(200), nullable=False)

    seniority: Mapped[ContactSeniority] = mapped_column(
        SAEnum(
            ContactSeniority,
            name="contact_seniority",
            native_enum=False,
            length=32,
            create_constraint=False,
            validate_strings=True,
            values_callable=lambda e: [m.value for m in e],
        ),
        nullable=False,
    )

    persona_tier: Mapped[int] = mapped_column(SmallInteger, nullable=False)

    email: Mapped[str] = mapped_column(String(254), nullable=False)

    phone: Mapped[str | None] = mapped_column(String(16))

    linkedin_url: Mapped[str | None] = mapped_column(String(300))

    verification_status: Mapped[ContactVerificationStatus] = mapped_column(
        SAEnum(
            ContactVerificationStatus,
            name="contact_verification_status",
            native_enum=False,
            length=32,
            create_constraint=False,
            validate_strings=True,
            values_callable=lambda e: [m.value for m in e],
        ),
        nullable=False,
    )

    source_provider: Mapped[ContactProvider] = mapped_column(
        SAEnum(
            ContactProvider,
            name="contact_provider",
            native_enum=False,
            length=32,
            create_constraint=False,
            validate_strings=True,
            values_callable=lambda e: [m.value for m in e],
        ),
        nullable=False,
    )

    provider_confidence: Mapped[int | None] = mapped_column(SmallInteger)

    rank: Mapped[int] = mapped_column(SmallInteger, nullable=False)

    verified_at: Mapped[datetime.datetime | None] = mapped_column()

    created_at: Mapped[datetime.datetime] = mapped_column(
        server_default=func.now(), nullable=False
    )

    # ORM onupdate fires only for ORM-flushed UPDATEs. Core UPDATE statements
    # issued by repositories MUST set updated_at explicitly.
    updated_at: Mapped[datetime.datetime] = mapped_column(
        server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("lead_id", "email"),
        UniqueConstraint("lead_id", "rank"),
        CheckConstraint(
            _enum_check("seniority", ContactSeniority), name="seniority_valid"
        ),
        CheckConstraint(
            _enum_check("verification_status", ContactVerificationStatus),
            name="verification_status_valid",
        ),
        CheckConstraint(
            _enum_check("source_provider", ContactProvider),
            name="source_provider_valid",
        ),
        CheckConstraint(
            "verification_status IN ('valid','catch_all','unknown','unverified')",
            name="persistable_status",
        ),
        CheckConstraint(
            "email = lower(email) AND email ~ "
            r"'^(?=.{1,254}$)"
            r"[a-z0-9._%+-]{1,64}@"
            r"([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
            r"[a-z0-9-]{2,63}$'",
            name="email_normalized",
        ),
        CheckConstraint(
            r"phone IS NULL OR phone ~ '^\+[1-9][0-9]{6,14}$'",
            name="phone_e164",
        ),
        CheckConstraint(
            "linkedin_url IS NULL OR linkedin_url ~ "
            r"'^https://([a-z]{2,3}\.)?linkedin\.com/in/[A-Za-z0-9_%-]{3,100}/?$'",
            name="linkedin_shape",
        ),
        CheckConstraint(
            "btrim(full_name) <> '' AND btrim(title) <> ''", name="name_nonblank"
        ),
        CheckConstraint("persona_tier BETWEEN 1 AND 3", name="tier_range"),
        CheckConstraint("rank BETWEEN 1 AND 5", name="rank_range"),
        CheckConstraint(
            "provider_confidence IS NULL OR provider_confidence BETWEEN 0 AND 100",
            name="confidence_range",
        ),
        CheckConstraint(
            "(verification_status = 'unverified') = (verified_at IS NULL)",
            name="verified_consistency",
        ),
    )

    def __repr__(self) -> str:
        return f"Contact(id={self.id!r}, lead_id={self.lead_id!r}, rank={self.rank!r})"


class ContactSuppression(Base):
    __tablename__ = "contact_suppressions"

    email_sha256: Mapped[str] = mapped_column(String(64), primary_key=True)

    created_at: Mapped[datetime.datetime] = mapped_column(
        server_default=func.now(), nullable=False
    )

    __table_args__ = (
        CheckConstraint("email_sha256 ~ '^[0-9a-f]{64}$'", name="sha256_hex"),
    )


class ContactAccessEvent(Base):
    """
    Append-only audit of contact data access. Holds ids only, never PII.

    No foreign keys: the audit must outlive the lead and contact it names.
    """

    __tablename__ = "contact_access_events"

    id: Mapped[int] = mapped_column(
        BigInteger, Identity(always=False), primary_key=True
    )

    lead_id: Mapped[uuid.UUID] = mapped_column(nullable=False)

    contact_id: Mapped[uuid.UUID | None] = mapped_column()

    action: Mapped[ContactAccessAction] = mapped_column(
        SAEnum(
            ContactAccessAction,
            name="contact_access_action",
            native_enum=False,
            length=16,
            create_constraint=False,
            validate_strings=True,
            values_callable=lambda e: [m.value for m in e],
        ),
        nullable=False,
    )

    actor: Mapped[ContactAccessActor] = mapped_column(
        SAEnum(
            ContactAccessActor,
            name="contact_access_actor",
            native_enum=False,
            length=16,
            create_constraint=False,
            validate_strings=True,
            values_callable=lambda e: [m.value for m in e],
        ),
        nullable=False,
    )

    at: Mapped[datetime.datetime] = mapped_column(
        server_default=func.now(), nullable=False
    )

    __table_args__ = (
        CheckConstraint(
            _enum_check("action", ContactAccessAction), name="action_valid"
        ),
        CheckConstraint(_enum_check("actor", ContactAccessActor), name="actor_valid"),
        Index("ix_contact_access_events_lead_id_at", "lead_id", "at"),
        Index("ix_contact_access_events_at", "at"),
    )


# The CHECK constraints of site_contacts. domain.site_contacts.check_site_item
# applies the same rules in Python before every insert (LG-015 B4).
SITE_CONTACT_CHECKS: dict[str, str] = {
    "kind_valid": "kind IN ('email', 'phone', 'contact_page', 'person')",
    "source_url_shape": f"source_url ~ '{SITE_URL_REGEX}'",
    "position_range": f"position BETWEEN 1 AND {MAX_SITE_POSITION}",
    "person_shape": (
        "kind <> 'person' OR (value IS NULL"
        " AND coalesce(btrim(full_name), '') <> ''"
        " AND coalesce(btrim(role), '') <> ''"
        " AND coalesce(btrim(quote), '') <> '')"
    ),
    "channel_shape": (
        "kind = 'person' OR (coalesce(btrim(value), '') <> ''"
        " AND full_name IS NULL AND role IS NULL AND quote IS NULL"
        " AND email IS NULL)"
    ),
    "email_normalized": (
        "(kind <> 'email' OR (value = lower(value)"
        f" AND value ~ '{SITE_EMAIL_REGEX}'))"
        " AND (email IS NULL OR (email = lower(email)"
        f" AND email ~ '{SITE_EMAIL_REGEX}'))"
    ),
    "phone_shape": f"kind <> 'phone' OR value ~ '{SITE_PHONE_REGEX}'",
    "url_shape": f"kind <> 'contact_page' OR value ~ '{SITE_URL_REGEX}'",
}


class SiteContact(Base):
    """
    What a qualified lead's own website publishes (LG-015 B4): company
    channels (email, phone, contact page) and people named with their role.

    Personal data: served only through the contacts API, never exported,
    indexed or logged, and purged with the decision-maker contacts.
    """

    __tablename__ = "site_contacts"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )

    lead_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("leads.id", ondelete="CASCADE"), nullable=False
    )

    kind: Mapped[str] = mapped_column(String(16), nullable=False)

    value: Mapped[str | None] = mapped_column(String(SITE_VALUE_MAX_CHARS))

    full_name: Mapped[str | None] = mapped_column(String(SITE_NAME_MAX_CHARS))

    role: Mapped[str | None] = mapped_column(String(SITE_ROLE_MAX_CHARS))

    quote: Mapped[str | None] = mapped_column(String(SITE_QUOTE_MAX_CHARS))

    email: Mapped[str | None] = mapped_column(String(SITE_EMAIL_MAX_CHARS))

    source_url: Mapped[str] = mapped_column(String(SITE_URL_MAX_CHARS), nullable=False)

    position: Mapped[int] = mapped_column(SmallInteger, nullable=False)

    created_at: Mapped[datetime.datetime] = mapped_column(
        server_default=func.now(), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("lead_id", "kind", "position"),
        *(CheckConstraint(sql, name=name) for name, sql in SITE_CONTACT_CHECKS.items()),
        Index("ix_site_contacts_created_at", "created_at"),
    )

    def __repr__(self) -> str:
        return (
            f"SiteContact(id={self.id!r}, lead_id={self.lead_id!r}, kind={self.kind!r})"
        )


class VectorCollection(Base):
    """Embedding provenance of one Qdrant collection."""

    __tablename__ = "vector_collections"

    name: Mapped[str] = mapped_column(String(63), primary_key=True)

    embedding_model: Mapped[str] = mapped_column(String(100), nullable=False)

    dimension: Mapped[int] = mapped_column(Integer, nullable=False)

    distance: Mapped[str] = mapped_column(String(8), nullable=False)

    embedding_host: Mapped[str | None] = mapped_column(String(253))

    created_at: Mapped[datetime.datetime] = mapped_column(
        server_default=func.now(), nullable=False
    )

    __table_args__ = (
        CheckConstraint("name ~ '^[a-z][a-z0-9_]{2,62}$'", name="name_shape"),
        CheckConstraint("dimension BETWEEN 64 AND 4096", name="dimension_range"),
        CheckConstraint(
            "distance IN ('Cosine', 'Euclid', 'Dot')", name="distance_valid"
        ),
        CheckConstraint(
            "embedding_host IS NULL OR "
            "embedding_host ~ '^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$'",
            name="embedding_host_shape",
        ),
    )
