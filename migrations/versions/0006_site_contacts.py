"""site contacts

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-18 12:00:00

A new table only: no existing row or column changes, so the upgrade is safe
while the previous version is still running.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0006"
down_revision: str | Sequence[str] | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_EMAIL_RE = (
    "^(?=.{1,254}$)[a-z0-9._%+-]{1,64}@"
    "([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\\.)+[a-z0-9-]{2,63}$"
)
# Written out here on purpose: a migration must not change when the app does.
# tests/integration/test_lg015_site_contacts.py checks they match the model.
_CHECKS: dict[str, str] = {
    "kind_valid": "kind IN ('email', 'phone', 'contact_page', 'person')",
    "source_url_shape": "source_url ~ '^https?://'",
    "position_range": "position BETWEEN 1 AND 10",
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
        f"(kind <> 'email' OR (value = lower(value) AND value ~ '{_EMAIL_RE}'))"
        f" AND (email IS NULL OR (email = lower(email) AND email ~ '{_EMAIL_RE}'))"
    ),
    "phone_shape": "kind <> 'phone' OR value ~ '^\\+?\\(?[0-9][0-9 ().-]{5,30}$'",
    "url_shape": "kind <> 'contact_page' OR value ~ '^https?://'",
}


def upgrade() -> None:
    op.create_table(
        "site_contacts",
        sa.Column(
            "id",
            sa.Uuid(),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("lead_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("value", sa.String(length=2048), nullable=True),
        sa.Column("full_name", sa.String(length=200), nullable=True),
        sa.Column("role", sa.String(length=200), nullable=True),
        sa.Column("quote", sa.String(length=500), nullable=True),
        sa.Column("email", sa.String(length=254), nullable=True),
        sa.Column("source_url", sa.String(length=2048), nullable=False),
        sa.Column("position", sa.SmallInteger(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        *(
            sa.CheckConstraint(sql, name=op.f(f"ck_site_contacts_{name}"))
            for name, sql in _CHECKS.items()
        ),
        sa.ForeignKeyConstraint(
            ["lead_id"],
            ["leads.id"],
            name=op.f("fk_site_contacts_lead_id_leads"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_site_contacts")),
        sa.UniqueConstraint(
            "lead_id",
            "kind",
            "position",
            name=op.f("uq_site_contacts_lead_id_kind_position"),
        ),
    )
    op.create_index(
        "ix_site_contacts_created_at", "site_contacts", ["created_at"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_site_contacts_created_at", table_name="site_contacts")
    op.drop_table("site_contacts")
