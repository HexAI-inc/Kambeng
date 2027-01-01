"""Fee changes: announced to every user 14 days ahead, then started by themselves.

**What the fee is.** The settings hold the starting rates, rounded down. Once an
announced change of a rail has started, it counts instead (`collection_rule`):
its rate, the minimum fee it was announced with, and rounding up. Announcing the
rate a rail already has is therefore a change too, the first time. Nothing has
to run on the day itself: the fee is looked up by date.

**Which date counts for a donation.** The day the donor started the payment
(`Donation.created_at`). Started before the change and paid after it: old fee.

**How the 14 days are kept.** A change is accepted only when its first day is
at least 14 full days away. The emails go out from the worker, and that can
take days when the mail service is down or a daily limit is reached. So:

  - an email is never sent less than 14 full days before the start. If it would
    be, the start first moves to the earliest day that keeps the promise;
  - a change cannot start while an email is still waiting, or when no email got
    through at all.

A start only ever moves later, so nobody pays the new fee sooner than told.

**One email per user.** Each email is a row in `fee_notices`, marked SENDING
before the call. If the worker stops in between, the call is repeated with the
same key, and the mail service does not send a second one. After a day the
service forgets the key, so the row becomes UNCLEAR and is left alone.
"""

import asyncio
import logging
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import and_, case, delete, func, insert, literal, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit_log import AdminAuditLog, AuditActionType
from app.models.fee_change import FeeChange, FeeNotice
from app.models.user import User
from app.services.email_service import (
    deliver_notice,
    render_fee_change_cancelled_email,
    render_fee_change_notice_email,
)
from app.services.email_verification import SEND_INTERVAL_SECONDS
from app.services.fees import RAIL_CARD, RAIL_MOBILE_MONEY, FeeRule, announced_rule, starting_rule

logger = logging.getLogger(__name__)

NOTICE_DAYS = 14
RAIL_NAMES = {RAIL_CARD: "card", RAIL_MOBILE_MONEY: "mobile money"}
EXAMPLE_AMOUNTS = (25, 1000)

# An email without an answer is tried again after this long...
RETRY_UNANSWERED_AFTER = timedelta(minutes=5)
# ...but not once the mail service may have forgotten its key (24 hours).
KEY_LIFETIME = timedelta(hours=23)
MAX_EMAILS_PER_RUN = 1000


class FeeChangeError(ValueError):
    """The change can't be made; the message is for the admin."""


def utc_now() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def first_allowed_start(now: datetime) -> date:
    """The first day that begins at least 14 full days from now. The Gambia is
    on UTC all year, so a day begins at 00:00 UTC."""
    earliest = now + timedelta(days=NOTICE_DAYS)
    day = earliest.date()
    begins = datetime(day.year, day.month, day.day, tzinfo=UTC)
    return day if begins >= earliest else day + timedelta(days=1)


def percent(rate: float) -> float:
    return round(rate * 100, 4)


def percent_text(rate: float) -> str:
    return f"{percent(rate):g}%"


def day_text(day: date) -> str:
    return f"{day.day} {day:%B %Y}"


def old_rule(change: FeeChange) -> FeeRule:
    return FeeRule(change.old_rate, change.old_rounds_up, change.old_minimum_gmd, change.old_minimum_rate)


def new_rule(change: FeeChange) -> FeeRule:
    return FeeRule(change.new_rate, True, change.new_minimum_gmd, change.new_minimum_rate)


def rule_text(rule: FeeRule) -> str:
    """The fee in words, as users read it in the email and on the site."""
    text = f"{percent_text(rule.rate)}, rounded {'up' if rule.rounds_up else 'down'} to a whole dalasi"
    minimum = [f"{rule.minimum_gmd:g} GMD"] if rule.minimum_gmd else []
    if rule.minimum_rate:
        minimum.append(f"{percent_text(rule.minimum_rate)} of the donation")
    return f"{text}, and at least {' plus '.join(minimum)}" if minimum else text


def examples(old: FeeRule, new: FeeRule) -> list[dict[str, float]]:
    """What a campaign gets from a small and a larger donation, before and after."""
    return [
        {"donation": amount, "before": amount - old.fee(amount), "after": amount - new.fee(amount)}
        for amount in EXAMPLE_AMOUNTS
    ]


def has_started(change: FeeChange, now: datetime) -> bool:
    return change.cancelled_at is None and change.announced_at is not None and change.starts_on <= now.date()


def expected_start(change: FeeChange, now: datetime) -> date:
    """The day to show people. A change whose emails are still waiting on its
    start day has not started, and will get a later day."""
    if change.announced_at is None and change.cancelled_at is None and change.starts_on <= now.date():
        return first_allowed_start(now)
    return change.starts_on


async def collection_rule(db: AsyncSession, rail: str, at: datetime | None = None) -> FeeRule:
    """The fee in force on this rail at a moment (default: now)."""
    moment = _aware(at) if at else utc_now()
    change = (
        await db.execute(
            select(FeeChange)
            .where(
                FeeChange.rail == rail,
                FeeChange.cancelled_at.is_(None),
                FeeChange.announced_at.is_not(None),
                FeeChange.starts_on <= moment.astimezone(UTC).date(),
            )
            .order_by(FeeChange.starts_on.desc(), FeeChange.id.desc())
            .limit(1)
        )
    ).scalars().first()
    return new_rule(change) if change else starting_rule(rail)


async def upcoming_changes(db: AsyncSession, now: datetime | None = None) -> list[FeeChange]:
    now = now or utc_now()
    changes = (
        await db.execute(
            select(FeeChange)
            .where(
                FeeChange.cancelled_at.is_(None),
                or_(FeeChange.announced_at.is_(None), FeeChange.starts_on > now.date()),
            )
            .order_by(FeeChange.starts_on, FeeChange.id)
        )
    ).scalars().all()
    return list(changes)


async def schedule_fee_change(
    db: AsyncSession, *, rail: str, new_rate: float, starts_on: date, admin: User
) -> FeeChange:
    """Save the change and queue one email for every active user.

    The new fee also brings the rail's minimum fee and rounding up."""
    now = utc_now()
    name = RAIL_NAMES[rail]
    if any(change.rail == rail for change in await upcoming_changes(db, now)):
        raise FeeChangeError(f"A change of the {name} fee is already announced. Cancel it first, or wait until it starts.")
    old = await collection_rule(db, rail, at=now)
    new = announced_rule(rail, new_rate)
    if old == new:
        raise FeeChangeError(f"The {name} fee is already {rule_text(old)}.")
    first_day = first_allowed_start(now)
    if starts_on < first_day:
        raise FeeChangeError(
            f"Users get {NOTICE_DAYS} full days' notice. The first possible start is {day_text(first_day)}."
        )

    change = FeeChange(
        rail=rail,
        old_rate=old.rate,
        old_rounds_up=old.rounds_up,
        old_minimum_gmd=old.minimum_gmd,
        old_minimum_rate=old.minimum_rate,
        new_rate=new.rate,
        new_minimum_gmd=new.minimum_gmd,
        new_minimum_rate=new.minimum_rate,
        planned_start=starts_on,
        starts_on=starts_on,
        created_by_admin_id=admin.id,
        created_at=now,
    )
    db.add(change)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise FeeChangeError(f"A change of the {name} fee on {day_text(starts_on)} is already saved.")

    has_address = func.coalesce(User.email, "") != ""
    await db.execute(
        insert(FeeNotice).from_select(
            ["fee_change_id", "user_id", "kind", "status", "problem"],
            select(
                literal(change.id),
                User.id,
                literal("ANNOUNCE"),
                case((has_address, "WAITING"), else_="REFUSED"),
                case((has_address, None), else_="No email address"),
            ).where(User.is_active.is_(True)),
        )
    )
    db.add(_audit(change, admin, AuditActionType.FEE_CHANGE_SCHEDULED, f"Announced a new {name} fee from {day_text(starts_on)}"))
    await db.commit()
    return change


async def cancel_fee_change(db: AsyncSession, change_id: int, admin: User) -> FeeChange:
    """Stop a change before it starts. Users who were told get one more email."""
    change = await _locked_change(db, change_id)
    if change is None:
        raise LookupError("Fee change not found")
    if change.cancelled_at is not None:
        raise FeeChangeError("This change is already cancelled.")
    if has_started(change, utc_now()):
        raise FeeChangeError("This change has already started. Announce a new change instead.")

    change.cancelled_at = utc_now()
    await db.execute(
        delete(FeeNotice)
        .where(FeeNotice.fee_change_id == change.id, FeeNotice.status == "WAITING")
        .execution_options(synchronize_session=False)
    )
    await _queue_cancel_notices(db, change)
    db.add(_audit(
        change, admin, AuditActionType.FEE_CHANGE_CANCELLED,
        f"Cancelled the new {RAIL_NAMES[change.rail]} fee from {day_text(change.starts_on)}",
    ))
    await db.commit()
    return change


def _audit(change: FeeChange, admin: User, action: AuditActionType, description: str) -> AdminAuditLog:
    return AdminAuditLog(
        action_type=action.value,
        performed_by_admin_id=admin.id,
        target_entity_type="FeeChange",
        target_entity_id=change.id,
        description=description,
        old_value=rule_text(old_rule(change)),
        new_value=rule_text(new_rule(change)),
    )


async def _locked_change(db: AsyncSession, change_id: int) -> FeeChange | None:
    return (
        await db.execute(
            select(FeeChange).where(FeeChange.id == change_id).with_for_update().execution_options(populate_existing=True)
        )
    ).scalars().first()


async def _queue_cancel_notices(db: AsyncSession, change: FeeChange) -> None:
    """One cancel email for everyone who was told, or may have been."""
    queued = select(FeeNotice.user_id).where(FeeNotice.fee_change_id == change.id, FeeNotice.kind == "CANCEL")
    await db.execute(
        insert(FeeNotice).from_select(
            ["fee_change_id", "user_id", "kind", "status", "told_start"],
            select(FeeNotice.fee_change_id, FeeNotice.user_id, literal("CANCEL"), literal("WAITING"), FeeNotice.told_start).where(
                FeeNotice.fee_change_id == change.id,
                FeeNotice.kind == "ANNOUNCE",
                FeeNotice.status.in_(["SENT", "UNCLEAR"]),
                FeeNotice.user_id.not_in(queued),
            ),
        )
    )


def _keep_notice_period(change: FeeChange, now: datetime) -> None:
    earliest = first_allowed_start(now)
    if change.cancelled_at is None and change.starts_on < earliest:
        logger.warning(
            "Fee change start moved so users keep their notice period",
            extra={"action": "fee_change_moved", "fee_change_id": change.id, "from": str(change.starts_on), "to": str(earliest)},
        )
        change.starts_on = earliest


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------


async def send_fee_notices() -> None:
    """Scheduled job: send the waiting emails, then release finished changes."""
    from app.db.database import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        await process_fee_notices(db)


async def process_fee_notices(db: AsyncSession, pause_seconds: float = SEND_INTERVAL_SECONDS) -> None:
    for _ in range(MAX_EMAILS_PER_RUN):
        notice_id = await _next_notice_id(db)
        if notice_id is None:
            break
        if not await _send_notice(db, notice_id):
            break  # the mail service has a problem; the next run tries again
        await asyncio.sleep(pause_seconds)
    await _finish_changes(db)


async def _next_notice_id(db: AsyncSession) -> int | None:
    # The one tried longest ago goes last, so one bad row can't block the rest.
    return (
        await db.execute(
            select(FeeNotice.id)
            .where(
                or_(
                    FeeNotice.status == "WAITING",
                    and_(FeeNotice.status == "SENDING", FeeNotice.last_attempt_at < utc_now() - RETRY_UNANSWERED_AFTER),
                )
            )
            .order_by(FeeNotice.last_attempt_at.asc().nulls_first(), FeeNotice.id)
            .limit(1)
        )
    ).scalar_one_or_none()


async def _locked_notice(db: AsyncSession, notice_id: int) -> tuple[FeeChange, FeeNotice] | None:
    """The change is always locked before its notice, here and when cancelling."""
    change_id = (await db.execute(select(FeeNotice.fee_change_id).where(FeeNotice.id == notice_id))).scalar_one_or_none()
    if change_id is None:
        return None
    change = await _locked_change(db, change_id)
    notice = (
        await db.execute(
            select(FeeNotice).where(FeeNotice.id == notice_id).with_for_update().execution_options(populate_existing=True)
        )
    ).scalars().first()
    return (change, notice) if change is not None and notice is not None else None


async def _send_notice(db: AsyncSession, notice_id: int) -> bool:
    """Send one email. False when the mail service, not the address, failed."""
    now = utc_now()
    locked = await _locked_notice(db, notice_id)
    if locked is None:  # cancelled a moment ago
        await db.rollback()
        return True
    change, notice = locked

    if notice.status == "SENDING":
        if _aware(notice.last_attempt_at) >= now - RETRY_UNANSWERED_AFTER:
            await db.rollback()  # another worker is sending it
            return True
        announces_a_cancelled_change = notice.kind == "ANNOUNCE" and change.cancelled_at is not None
        if announces_a_cancelled_change or _aware(notice.first_attempt_at) < now - KEY_LIFETIME:
            notice.status = "UNCLEAR"
            await db.commit()
            return True
    elif notice.status == "WAITING":
        notice.status = "SENDING"
        notice.first_attempt_at = now
    else:
        await db.rollback()
        return True

    if notice.kind == "ANNOUNCE":
        _keep_notice_period(change, now)
        # An unanswered email is repeated word for word, or its key is worthless.
        if notice.first_attempt_at == now:
            notice.told_start = change.starts_on
    notice.last_attempt_at = now
    user = await db.get(User, notice.user_id)
    to_email = user.email
    subject, html = _compose(change, notice)
    key = f"fee-change-{change.id}-{notice.kind.lower()}-{notice.user_id}-{notice.told_start}"
    await db.commit()

    outcome, problem = await asyncio.to_thread(deliver_notice, to_email, subject, html, key)

    locked = await _locked_notice(db, notice_id)
    if locked is None:
        await db.rollback()
        return True
    change, notice = locked
    notice.problem = problem
    if outcome == "sent":
        notice.status = "SENT"
        notice.sent_at = utc_now()
        if notice.kind == "ANNOUNCE":
            _keep_notice_period(change, notice.sent_at)
    elif outcome == "refused":
        notice.status = "REFUSED"
    elif outcome == "failed":
        if notice.kind == "ANNOUNCE" and change.cancelled_at is not None:
            await db.delete(notice)
        else:
            notice.status = "WAITING"
    # "unclear" stays SENDING and is repeated with the same key.
    await db.commit()
    if outcome in ("failed", "unclear"):
        logger.error("Fee notice not sent", extra={"action": "fee_notice_failed", "notice_id": notice_id, "problem": problem})
        return False
    return True


def _compose(change: FeeChange, notice: FeeNotice) -> tuple[str, str]:
    rail, start = RAIL_NAMES[change.rail], day_text(notice.told_start)
    old, new = old_rule(change), new_rule(change)
    if notice.kind == "CANCEL":
        return (
            f"The fee on {rail} donations stays the same",
            render_fee_change_cancelled_email(rail, start, rule_text(old)),
        )
    return (
        f"The fee on {rail} donations changes on {start}",
        render_fee_change_notice_email(rail, start, rule_text(old), rule_text(new), examples(old, new)),
    )


async def _finish_changes(db: AsyncSession) -> None:
    """Release changes whose emails are done, and queue cancel emails for
    announcements that were still on their way when a change was cancelled."""
    open_ids = (
        await db.execute(
            select(FeeChange.id).where(or_(FeeChange.announced_at.is_(None), FeeChange.cancelled_at.is_not(None)))
        )
    ).scalars().all()
    for change_id in open_ids:
        change = await _locked_change(db, change_id)
        if change.cancelled_at is not None:
            await _queue_cancel_notices(db, change)
        else:
            counts = (await notice_counts(db, [change.id]))[change.id]["ANNOUNCE"]
            if counts["waiting"] == 0 and counts["sent"] > 0:
                change.announced_at = utc_now()
                # Never start in the past, or in the middle of a day.
                change.starts_on = max(change.starts_on, utc_now().date() + timedelta(days=1))
        await db.commit()


async def notice_counts(db: AsyncSession, change_ids: list[int]) -> dict[int, dict[str, dict[str, int]]]:
    """sent, refused, unclear and waiting, per change and kind of email."""
    counts = {
        change_id: {kind: {"sent": 0, "refused": 0, "unclear": 0, "waiting": 0} for kind in ("ANNOUNCE", "CANCEL")}
        for change_id in change_ids
    }
    rows = await db.execute(
        select(FeeNotice.fee_change_id, FeeNotice.kind, FeeNotice.status, func.count())
        .where(FeeNotice.fee_change_id.in_(change_ids))
        .group_by(FeeNotice.fee_change_id, FeeNotice.kind, FeeNotice.status)
    )
    for change_id, kind, status, count in rows.all():
        counts[change_id][kind]["waiting" if status == "SENDING" else status.lower()] += count
    return counts
