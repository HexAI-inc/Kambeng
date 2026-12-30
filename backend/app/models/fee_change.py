from datetime import UTC, datetime

from sqlalchemy import Boolean, Column, Date, DateTime, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint

from app.db.database import Base


def _now() -> datetime:
    return datetime.now(UTC)


class FeeChange(Base):
    """A new collection fee for one rail, announced to every user before it
    starts. The rules live in app/services/fee_changes.py."""

    __tablename__ = "fee_changes"

    id = Column(Integer, primary_key=True, index=True)
    rail = Column(String, nullable=False)  # card | mobile_money
    # Both sides are kept as announced (see fees.FeeRule), so a later change of
    # the settings can't alter what users were told. A new fee always rounds up.
    old_rate = Column(Float, nullable=False)  # 0.06 is 6%
    old_rounds_up = Column(Boolean, nullable=False)
    old_minimum_gmd = Column(Float, nullable=False)
    old_minimum_rate = Column(Float, nullable=False)
    new_rate = Column(Float, nullable=False)
    new_minimum_gmd = Column(Float, nullable=False)
    new_minimum_rate = Column(Float, nullable=False)
    # The day the admin chose, and the day it really starts (00:00 in The
    # Gambia). The second one moves later when the emails take too long.
    planned_start = Column(Date, nullable=False)
    starts_on = Column(Date, nullable=False)
    # Set when every notice has been dealt with. The fee cannot start before.
    announced_at = Column(DateTime(timezone=True), nullable=True)
    cancelled_at = Column(DateTime(timezone=True), nullable=True)
    created_by_admin_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    created_at = Column(DateTime(timezone=True), default=_now, nullable=False)

    __table_args__ = (
        # A form sent twice must not announce the same change twice.
        Index(
            "uq_fee_changes_rail_starts_on",
            "rail",
            "starts_on",
            unique=True,
            postgresql_where=cancelled_at.is_(None),
            sqlite_where=cancelled_at.is_(None),
        ),
    )


class FeeNotice(Base):
    """One email to one user about a fee change."""

    __tablename__ = "fee_notices"

    id = Column(Integer, primary_key=True, index=True)
    fee_change_id = Column(Integer, ForeignKey("fee_changes.id"), nullable=False)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    kind = Column(String, nullable=False)  # ANNOUNCE | CANCEL
    # WAITING, SENDING, SENT, REFUSED (the address was not accepted), or
    # UNCLEAR (no answer from the mail service; not sent again).
    status = Column(String, nullable=False, default="WAITING")
    # The start day written in the email.
    told_start = Column(Date, nullable=True)
    first_attempt_at = Column(DateTime(timezone=True), nullable=True)
    last_attempt_at = Column(DateTime(timezone=True), nullable=True)
    sent_at = Column(DateTime(timezone=True), nullable=True)
    problem = Column(Text, nullable=True)

    __table_args__ = (
        UniqueConstraint("fee_change_id", "user_id", "kind", name="uq_fee_notices_change_user_kind"),
        Index("ix_fee_notices_status", "status"),
    )
