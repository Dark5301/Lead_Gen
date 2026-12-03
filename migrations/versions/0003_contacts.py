"""contacts

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-03 21:00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CONTACTS_STATUS_VALUES = (
    "contacts_status IN "
    "('NOT_REQUESTED', 'PENDING', 'SEARCHING', 'FOUND', 'NONE_FOUND', 'FAILED')"
)
_CONTACTS_REQUIRES_QUALIFICATION = (
    "contacts_status = 'NOT_REQUESTED' OR qualification IS NOT NULL"
)
_CONTACTS_PENDING_OR_SEARCHING = "contacts_status IN ('PENDING','SEARCHING')"


def upgrade() -> None:
    op.add_column(
        "leads",
        sa.Column(
            "contacts_status",
            sa.Enum(
                "NOT_REQUESTED",
                "PENDING",
                "SEARCHING",
                "FOUND",
                "NONE_FOUND",
                "FAILED",
                name="contact_search_status",
                native_enum=False,
                length=32,
            ),
            server_default="NOT_REQUESTED",
            nullable=False,
        ),
    )
    op.add_column(
        "leads",
        sa.Column(
            "contacts_attempts",
            sa.Integer(),
            server_default="0",
            nullable=False,
        ),
    )
    op.add_column(
        "leads",
        sa.Column(
            "contacts_updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    op.create_check_constraint(
        op.f("ck_leads_contacts_status_valid"), "leads", _CONTACTS_STATUS_VALUES
    )
    op.create_check_constraint(
        op.f("ck_leads_contacts_attempts_nonneg"), "leads", "contacts_attempts >= 0"
    )
    op.create_check_constraint(
        op.f("ck_leads_contacts_requires_qualification"),
        "leads",
        _CONTACTS_REQUIRES_QUALIFICATION,
    )
    op.create_index(
        "ix_leads_contacts_status_contacts_updated_at",
        "leads",
        ["contacts_status", "contacts_updated_at"],
        unique=False,
        postgresql_where=sa.text(_CONTACTS_PENDING_OR_SEARCHING),
    )

    op.create_table(
        "contacts",
        sa.Column(
            "id",
            sa.Uuid(),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("lead_id", sa.Uuid(), nullable=False),
        sa.Column("full_name", sa.String(length=200), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column(
            "seniority",
            sa.Enum(
                "OWNER",
                "FOUNDER",
                "C_LEVEL",
                "VP",
                "HEAD",
                "DIRECTOR",
                name="contact_seniority",
                native_enum=False,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("persona_tier", sa.SmallInteger(), nullable=False),
        sa.Column("email", sa.String(length=254), nullable=False),
        sa.Column("phone", sa.String(length=16), nullable=True),
        sa.Column("linkedin_url", sa.String(length=300), nullable=True),
        sa.Column(
            "verification_status",
            sa.Enum(
                "valid",
                "catch_all",
                "invalid",
                "unknown",
                "unverified",
                name="contact_verification_status",
                native_enum=False,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column(
            "source_provider",
            sa.Enum(
                "hunter",
                name="contact_provider",
                native_enum=False,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("provider_confidence", sa.SmallInteger(), nullable=True),
        sa.Column("rank", sa.SmallInteger(), nullable=False),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(verification_status = 'unverified') = (verified_at IS NULL)",
            name=op.f("ck_contacts_verified_consistency"),
        ),
        sa.CheckConstraint(
            "btrim(full_name) <> '' AND btrim(title) <> ''",
            name=op.f("ck_contacts_name_nonblank"),
        ),
        sa.CheckConstraint(
            "email = lower(email) AND email ~ "
            "'^(?=.{1,254}$)[a-z0-9._%+-]{1,64}@"
            "([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\\.)+[a-z0-9-]{2,63}$'",
            name=op.f("ck_contacts_email_normalized"),
        ),
        sa.CheckConstraint(
            "linkedin_url IS NULL OR linkedin_url ~ "
            "'^https://([a-z]{2,3}\\.)?linkedin\\.com/in/[A-Za-z0-9_%-]{3,100}/?$'",
            name=op.f("ck_contacts_linkedin_shape"),
        ),
        sa.CheckConstraint(
            "phone IS NULL OR phone ~ '^\\+[1-9][0-9]{6,14}$'",
            name=op.f("ck_contacts_phone_e164"),
        ),
        sa.CheckConstraint(
            "seniority IN ('OWNER', 'FOUNDER', 'C_LEVEL', 'VP', 'HEAD', 'DIRECTOR')",
            name=op.f("ck_contacts_seniority_valid"),
        ),
        sa.CheckConstraint(
            "source_provider IN ('hunter')",
            name=op.f("ck_contacts_source_provider_valid"),
        ),
        sa.CheckConstraint(
            "verification_status IN "
            "('valid', 'catch_all', 'invalid', 'unknown', 'unverified')",
            name=op.f("ck_contacts_verification_status_valid"),
        ),
        sa.CheckConstraint(
            "verification_status IN ('valid','catch_all','unknown','unverified')",
            name=op.f("ck_contacts_persistable_status"),
        ),
        sa.CheckConstraint(
            "persona_tier BETWEEN 1 AND 3", name=op.f("ck_contacts_tier_range")
        ),
        sa.CheckConstraint(
            "provider_confidence IS NULL OR provider_confidence BETWEEN 0 AND 100",
            name=op.f("ck_contacts_confidence_range"),
        ),
        sa.CheckConstraint("rank BETWEEN 1 AND 5", name=op.f("ck_contacts_rank_range")),
        sa.ForeignKeyConstraint(
            ["lead_id"],
            ["leads.id"],
            name=op.f("fk_contacts_lead_id_leads"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_contacts")),
        sa.UniqueConstraint("lead_id", "email", name=op.f("uq_contacts_lead_id_email")),
        sa.UniqueConstraint("lead_id", "rank", name=op.f("uq_contacts_lead_id_rank")),
    )

    op.create_table(
        "contact_suppressions",
        sa.Column("email_sha256", sa.String(length=64), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "email_sha256 ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_contact_suppressions_sha256_hex"),
        ),
        sa.PrimaryKeyConstraint("email_sha256", name=op.f("pk_contact_suppressions")),
    )


def downgrade() -> None:
    op.drop_table("contact_suppressions")
    op.drop_table("contacts")
    op.drop_index(
        "ix_leads_contacts_status_contacts_updated_at",
        table_name="leads",
        postgresql_where=sa.text(_CONTACTS_PENDING_OR_SEARCHING),
    )
    op.drop_constraint(
        op.f("ck_leads_contacts_requires_qualification"), "leads", type_="check"
    )
    op.drop_constraint(
        op.f("ck_leads_contacts_attempts_nonneg"), "leads", type_="check"
    )
    op.drop_constraint(op.f("ck_leads_contacts_status_valid"), "leads", type_="check")
    op.drop_column("leads", "contacts_updated_at")
    op.drop_column("leads", "contacts_attempts")
    op.drop_column("leads", "contacts_status")
