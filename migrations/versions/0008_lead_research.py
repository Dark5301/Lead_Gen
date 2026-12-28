"""lead research

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-28 12:00:00

One new table, and columns on ``leads`` that are nullable or have a server default:
the version before this one can still insert and update leads, so going back to its
code needs no downgrade (see docs/runbooks/gcp_vm.md).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0008"
down_revision: str | Sequence[str] | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "lead_research",
        sa.Column(
            "id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False
        ),
        sa.Column("lead_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("trigger", sa.String(length=8), nullable=False),
        sa.Column("mode", sa.String(length=8), nullable=False),
        sa.Column("pieces", postgresql.JSONB(), nullable=True),
        sa.Column(
            "searches",
            postgresql.JSONB(),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "domains",
            postgresql.JSONB(),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("credits_used", sa.SmallInteger(), nullable=True),
        sa.Column("credits_at_last_fact", sa.SmallInteger(), nullable=True),
        sa.Column("stop_reason", sa.String(length=32), nullable=True),
        sa.Column("model", sa.String(length=100), nullable=True),
        sa.Column("prompt_version", sa.String(length=32), nullable=True),
        sa.Column("research_input_tokens", sa.Integer(), nullable=True),
        sa.Column("research_output_tokens", sa.Integer(), nullable=True),
        sa.Column("check_model", sa.String(length=100), nullable=True),
        sa.Column("check_input_tokens", sa.Integer(), nullable=True),
        sa.Column("check_output_tokens", sa.Integer(), nullable=True),
        sa.Column("status_before", sa.String(length=32), nullable=False),
        sa.Column("score_before", sa.SmallInteger(), nullable=True),
        sa.Column("status_after", sa.String(length=32), nullable=False),
        sa.Column("score_after", sa.SmallInteger(), nullable=True),
        sa.CheckConstraint(
            "trigger IN ('run', 'again')", name=op.f("ck_lead_research_trigger_valid")
        ),
        sa.CheckConstraint(
            "mode IN ('pages', 'agent')", name=op.f("ck_lead_research_mode_valid")
        ),
        sa.CheckConstraint(
            "mode <> 'agent' OR (pieces IS NOT NULL AND credits_used IS NOT NULL"
            " AND stop_reason IS NOT NULL AND model IS NOT NULL"
            " AND prompt_version IS NOT NULL)",
            name=op.f("ck_lead_research_agent_complete"),
        ),
        sa.ForeignKeyConstraint(
            ["lead_id"],
            ["leads.id"],
            name=op.f("fk_lead_research_lead_id_leads"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_lead_research")),
    )
    op.create_index(
        "ix_lead_research_lead_id_created_at",
        "lead_research",
        ["lead_id", "created_at"],
        unique=False,
    )

    op.add_column(
        "leads",
        sa.Column(
            "research_status",
            sa.String(length=16),
            server_default="IDLE",
            nullable=False,
        ),
    )
    op.add_column("leads", sa.Column("research_id", sa.Uuid(), nullable=True))
    op.add_column(
        "leads",
        sa.Column(
            "research_attempts", sa.SmallInteger(), server_default="0", nullable=False
        ),
    )
    op.add_column(
        "leads",
        sa.Column(
            "research_updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    op.add_column(
        "leads", sa.Column("research_error_type", sa.String(length=200), nullable=True)
    )
    op.create_check_constraint(
        op.f("ck_leads_research_status_valid"),
        "leads",
        "research_status IN ('IDLE', 'WAITING', 'RUNNING', 'FAILED')",
    )
    op.create_check_constraint(
        op.f("ck_leads_research_attempts_nonneg"), "leads", "research_attempts >= 0"
    )
    op.create_check_constraint(
        op.f("ck_leads_research_in_flight_has_id"),
        "leads",
        "research_status NOT IN ('WAITING','RUNNING') OR research_id IS NOT NULL",
    )
    op.create_index(
        "ix_leads_research_status_research_updated_at",
        "leads",
        ["research_status", "research_updated_at"],
        unique=False,
        postgresql_where=sa.text("research_status IN ('WAITING','RUNNING')"),
    )


def downgrade() -> None:
    op.drop_index("ix_leads_research_status_research_updated_at", table_name="leads")
    for name in (
        "research_in_flight_has_id",
        "research_attempts_nonneg",
        "research_status_valid",
    ):
        op.drop_constraint(op.f(f"ck_leads_{name}"), "leads", type_="check")
    for column in (
        "research_error_type",
        "research_updated_at",
        "research_attempts",
        "research_id",
        "research_status",
    ):
        op.drop_column("leads", column)
    op.drop_index("ix_lead_research_lead_id_created_at", table_name="lead_research")
    op.drop_table("lead_research")
