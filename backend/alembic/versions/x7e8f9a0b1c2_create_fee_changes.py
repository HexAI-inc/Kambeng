"""announced fee changes and the emails about them

Revision ID: x7e8f9a0b1c2
Revises: w6d7e8f9a0b1
Create Date: 2026-12-30
"""
from alembic import op
import sqlalchemy as sa

revision = "x7e8f9a0b1c2"
down_revision = "w6d7e8f9a0b1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "fee_changes",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("rail", sa.String(), nullable=False),
        sa.Column("old_rate", sa.Float(), nullable=False),
        sa.Column("old_rounds_up", sa.Boolean(), nullable=False),
        sa.Column("old_minimum_gmd", sa.Float(), nullable=False),
        sa.Column("old_minimum_rate", sa.Float(), nullable=False),
        sa.Column("new_rate", sa.Float(), nullable=False),
        sa.Column("new_minimum_gmd", sa.Float(), nullable=False),
        sa.Column("new_minimum_rate", sa.Float(), nullable=False),
        sa.Column("planned_start", sa.Date(), nullable=False),
        sa.Column("starts_on", sa.Date(), nullable=False),
        sa.Column("announced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by_admin_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_fee_changes_id", "fee_changes", ["id"])
    op.create_index(
        "uq_fee_changes_rail_starts_on",
        "fee_changes",
        ["rail", "starts_on"],
        unique=True,
        postgresql_where=sa.text("cancelled_at IS NULL"),
        sqlite_where=sa.text("cancelled_at IS NULL"),
    )
    op.create_table(
        "fee_notices",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("fee_change_id", sa.Integer(), sa.ForeignKey("fee_changes.id"), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("told_start", sa.Date(), nullable=True),
        sa.Column("first_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("problem", sa.Text(), nullable=True),
        sa.UniqueConstraint("fee_change_id", "user_id", "kind", name="uq_fee_notices_change_user_kind"),
    )
    op.create_index("ix_fee_notices_id", "fee_notices", ["id"])
    op.create_index("ix_fee_notices_status", "fee_notices", ["status"])


def downgrade() -> None:
    op.drop_table("fee_notices")
    op.drop_table("fee_changes")
