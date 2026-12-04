"""ops hardening

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-04 19:00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0004"
down_revision: str | Sequence[str] | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ACTION_VALUES = "action IN ('LIST', 'DELETE', 'REQUEST', 'PURGE', 'BACKFILL')"
_ACTOR_VALUES = "actor IN ('api', 'cli', 'worker')"
_NAME_SHAPE = "name ~ '^[a-z][a-z0-9_]{2,62}$'"
_DISTANCE_VALUES = "distance IN ('Cosine', 'Euclid', 'Dot')"


def upgrade() -> None:
    op.create_index(
        "ix_runs_created_at_id",
        "runs",
        ["created_at", "id"],
        unique=False,
    )

    op.add_column(
        "leads",
        sa.Column(
            "contacts_kicks",
            sa.SmallInteger(),
            server_default="0",
            nullable=False,
        ),
    )
    op.create_check_constraint(
        op.f("ck_leads_contacts_kicks_nonneg"), "leads", "contacts_kicks >= 0"
    )

    op.create_table(
        "contact_access_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("lead_id", sa.Uuid(), nullable=False),
        sa.Column("contact_id", sa.Uuid(), nullable=True),
        sa.Column(
            "action",
            sa.Enum(
                "LIST",
                "DELETE",
                "REQUEST",
                "PURGE",
                "BACKFILL",
                name="contact_access_action",
                native_enum=False,
                length=16,
            ),
            nullable=False,
        ),
        sa.Column(
            "actor",
            sa.Enum(
                "api",
                "cli",
                "worker",
                name="contact_access_actor",
                native_enum=False,
                length=16,
            ),
            nullable=False,
        ),
        sa.Column(
            "at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            _ACTION_VALUES, name=op.f("ck_contact_access_events_action_valid")
        ),
        sa.CheckConstraint(
            _ACTOR_VALUES, name=op.f("ck_contact_access_events_actor_valid")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_contact_access_events")),
    )
    op.create_index(
        "ix_contact_access_events_lead_id_at",
        "contact_access_events",
        ["lead_id", "at"],
        unique=False,
    )
    op.create_index(
        "ix_contact_access_events_at",
        "contact_access_events",
        ["at"],
        unique=False,
    )

    op.create_table(
        "vector_collections",
        sa.Column("name", sa.String(length=63), nullable=False),
        sa.Column("embedding_model", sa.String(length=100), nullable=False),
        sa.Column("dimension", sa.Integer(), nullable=False),
        sa.Column("distance", sa.String(length=8), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(_NAME_SHAPE, name=op.f("ck_vector_collections_name_shape")),
        sa.CheckConstraint(
            "dimension BETWEEN 64 AND 4096",
            name=op.f("ck_vector_collections_dimension_range"),
        ),
        sa.CheckConstraint(
            _DISTANCE_VALUES, name=op.f("ck_vector_collections_distance_valid")
        ),
        sa.PrimaryKeyConstraint("name", name=op.f("pk_vector_collections")),
    )


def downgrade() -> None:
    op.drop_table("vector_collections")
    op.drop_index("ix_contact_access_events_at", table_name="contact_access_events")
    op.drop_index(
        "ix_contact_access_events_lead_id_at", table_name="contact_access_events"
    )
    op.drop_table("contact_access_events")
    op.drop_constraint(op.f("ck_leads_contacts_kicks_nonneg"), "leads", type_="check")
    op.drop_column("leads", "contacts_kicks")
    op.drop_index("ix_runs_created_at_id", table_name="runs")
