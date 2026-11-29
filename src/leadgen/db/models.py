import datetime
import enum
import uuid
from typing import Any, ClassVar

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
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

from leadgen.domain.enums import LeadStatus, RunStatus

__all__ = ["Base", "Lead", "Run"]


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
    )
