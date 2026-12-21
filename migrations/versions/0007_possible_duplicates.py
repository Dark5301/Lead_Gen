"""possible duplicates

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-21 12:00:00

One nullable column: no existing row changes, so the upgrade is safe while the
previous version is still running.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0007"
down_revision: str | Sequence[str] | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("leads", sa.Column("duplicate_of", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f("fk_leads_duplicate_of_leads"),
        "leads",
        "leads",
        ["duplicate_of"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_check_constraint(
        op.f("ck_leads_duplicate_of_other"), "leads", "duplicate_of <> id"
    )
    op.create_index("ix_leads_duplicate_of", "leads", ["duplicate_of"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_leads_duplicate_of", table_name="leads")
    op.drop_constraint(op.f("ck_leads_duplicate_of_other"), "leads", type_="check")
    op.drop_constraint(
        op.f("fk_leads_duplicate_of_leads"), "leads", type_="foreignkey"
    )
    op.drop_column("leads", "duplicate_of")
