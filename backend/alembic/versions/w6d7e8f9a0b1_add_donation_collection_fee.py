"""store the collection fee on each credited donation

Existing rows stay NULL: they were charged the rates before this change
(see recorded_collection_fee in app/services/fees.py).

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
    op.add_column("donations", sa.Column("collection_fee", sa.Float(), nullable=True))


def downgrade() -> None:
    op.drop_column("donations", "collection_fee")
