"""Find donations that were paid without us hearing about it.

Normally the gateway sends a message, or the donor's browser comes back to the
site. When neither happens, this job finds the payment. It runs every five
minutes and looks in two ways:

  1. The gateway's list of paid payments of the last day. One request covers
     100 payments, so many donations at the same time are no problem.
  2. One question for each donation that is still open. The gateway then asks
     Wave or the card company itself. New donations come first and are asked
     about in every run, older ones once an hour, then once a day, for a week.

It also looks for refunds we did not hear about, with one request for the
gateway's list of refunded payments.

The gateway accepts 100 requests in 15 minutes from us, donors included, so one
run makes at most MAX_REQUESTS.
"""

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.donation import Donation
from app.services import gateway_check
from app.services.donation_refunds import refund_donation
from app.services.gateway_check import PaymentMismatchError, can_still_be_paid, payment_outcome
from app.services.payment_reconciliation import DonationTransitionConflictError, reconcile_donation_status

logger = logging.getLogger(__name__)

MAX_REQUESTS = 15
MAX_FAILURES = 3
LIST_REACH = timedelta(days=1)
GIVE_UP_AFTER = timedelta(days=7)
# (younger than, ask again after)
ASK_AGAIN = [
    (timedelta(hours=1), timedelta(0)),
    (timedelta(days=1), timedelta(hours=1)),
    (GIVE_UP_AFTER, timedelta(days=1)),
]

# Kept in memory: the worker is one long-running process, and after a restart
# it only asks once more than needed.
_last_asked: dict[str, datetime] = {}
_reported: set[str] = set()


def _utc(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _asked(donation: Donation) -> datetime:
    return _last_asked.get(donation.client_reference, datetime.min.replace(tzinfo=UTC))


def _longest_waiting(donation: Donation) -> tuple[datetime, int]:
    """Sort key: longest since we asked, then newest."""
    return _asked(donation), -donation.id


async def _paid_references(now: datetime, max_requests: int) -> tuple[set[str], int]:
    """References the gateway lists as paid, back to LIST_REACH, and the requests used."""
    references: set[str] = set()
    offset = requests = 0
    while requests < max_requests:
        page = await gateway_check.hexai_service.list_collections(status="SUCCEEDED", limit=100, offset=offset)
        requests += 1
        rows = page.get("data") or []
        references.update(row["client_reference"] for row in rows)
        # Newest first, so the last row tells how far back we are.
        if not rows or _utc(datetime.fromisoformat(rows[-1]["created_at"])) < now - LIST_REACH:
            break
        offset += len(rows)
    return references, requests


def _due(donations: list[Donation], now: datetime) -> list[Donation]:
    """Open donations to ask about now: the youngest group first, and inside a
    group the one that has waited longest."""
    due = []
    for donation in donations:
        if donation.status != "PENDING":
            continue
        age = now - _utc(donation.created_at)
        group, wait = next((group, wait) for group, (limit, wait) in enumerate(ASK_AGAIN) if age <= limit)
        if now - _asked(donation) >= wait:
            due.append((group, *_longest_waiting(donation), donation))
    return [entry[-1] for entry in sorted(due, key=lambda entry: entry[:-1])]


async def _settle(db: AsyncSession, donation: Donation) -> bool:
    """Ask the gateway and record its answer. True when the donation was credited now."""
    reference = donation.client_reference
    try:
        outcome = await payment_outcome(donation)
        if outcome is None or outcome == donation.status:
            return False
        if outcome == "REFUNDED":
            await refund_donation(db, client_reference=reference)
            return False
        result = await reconcile_donation_status(
            db,
            client_reference=reference,
            target_status=outcome,
            source="WEBHOOK",
            reason="scheduled_check",
            gateway_confirmed=True,
        )
        return outcome == "SUCCEEDED" and not result["idempotent"]
    except DonationTransitionConflictError:
        pass  # settled by a message while we were asking
    except PaymentMismatchError as exc:
        if reference not in _reported:
            _reported.add(reference)
            await gateway_check.report_mismatch(db, reference, str(exc))
    return False


async def check_pending_donations() -> int:
    """Scheduled job. Returns how many donations it credited."""
    from app.db.database import AsyncSessionLocal

    now = datetime.now(UTC)
    refunds = await gateway_check.hexai_service.list_collections(status="REFUNDED", limit=100, offset=0)
    refunded = {row["client_reference"] for row in refunds.get("data") or []}
    async with AsyncSessionLocal() as db:
        donations = (
            await db.execute(
                select(Donation).where(
                    or_(
                        and_(Donation.status.in_(["PENDING", "FAILED"]), Donation.created_at >= now - GIVE_UP_AFTER),
                        and_(Donation.status != "REFUNDED", Donation.client_reference.in_(refunded)),
                    )
                )
            )
        ).scalars().all()
    donations = [d for d in donations if can_still_be_paid(d) or d.client_reference in refunded]
    for reference in _last_asked.keys() - {donation.client_reference for donation in donations}:
        del _last_asked[reference]
    if not donations:
        return 0

    # A third for the list, so that it cannot use up the requests for the questions.
    paid, requests = await _paid_references(now, MAX_REQUESTS // 3)
    known = paid | refunded
    listed = sorted((d for d in donations if d.client_reference in known), key=_longest_waiting)
    others = _due([d for d in donations if d.client_reference not in known], now)

    credited = failures = 0
    for donation in (listed + others)[: MAX_REQUESTS - 1 - requests]:
        _last_asked[donation.client_reference] = now
        try:
            async with AsyncSessionLocal() as db:
                credited += await _settle(db, donation)
        except Exception:
            # One donation must not hold up the others. After a few, the
            # gateway is probably down: stop, the next run tries again.
            logger.exception(
                "Could not check a pending donation",
                extra={"action": "pending_donation_check_failed", "client_reference": donation.client_reference},
            )
            failures += 1
            if failures == MAX_FAILURES:
                raise
    logger.info(
        "Pending donations checked",
        extra={"action": "pending_donations_checked", "open": len(donations), "credited": credited, "failures": failures},
    )
    return credited
