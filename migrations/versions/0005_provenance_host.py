"""provenance host

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-07 10:00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0005"
down_revision: str | Sequence[str] | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_HOST_SHAPE = (
    "embedding_host IS NULL OR embedding_host ~ '^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$'"
)


def upgrade() -> None:
    op.add_column(
        "vector_collections",
        sa.Column("embedding_host", sa.String(length=253), nullable=True),
    )
    op.create_check_constraint(
        op.f("ck_vector_collections_embedding_host_shape"),
        "vector_collections",
        _HOST_SHAPE,
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("ck_vector_collections_embedding_host_shape"),
        "vector_collections",
        type_="check",
    )
    op.drop_column("vector_collections", "embedding_host")
