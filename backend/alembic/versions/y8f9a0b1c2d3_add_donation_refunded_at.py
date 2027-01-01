"""Remember when a donation was refunded

Revision ID: y8f9a0b1c2d3
Revises: x7e8f9a0b1c2
"""

from alembic import op
import sqlalchemy as sa

revision = "y8f9a0b1c2d3"
down_revision = "x7e8f9a0b1c2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("donations", sa.Column("refunded_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("donations", "refunded_at")
