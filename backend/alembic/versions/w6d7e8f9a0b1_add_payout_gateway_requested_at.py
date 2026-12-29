"""add payouts.gateway_requested_at

Revision ID: w6d7e8f9a0b1
Revises: v5c6d7e8f9a0
Create Date: 2026-12-29
"""
from alembic import op
import sqlalchemy as sa

revision = "w6d7e8f9a0b1"
down_revision = "v5c6d7e8f9a0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # A nullable column without a default doesn't rewrite the table. Give up
    # rather than queue every other query on payouts behind a stuck lock.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column("payouts", sa.Column("gateway_requested_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("payouts", "gateway_requested_at")
