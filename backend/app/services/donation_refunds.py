"""A donation that went back to the donor.

The gateway makes the refund and tells us with a `payment.refunded` event. We
then take back everything the donation gave its campaign: its net amount, a fee
Kambeng covered, and a match (which returns to its pool).

**Reports.** The payment stays in the figures of its own day, marked as
refunded. The refund lowers the figures of the day it was made. In the ledger
both the payment and its refund are REVERSED: together they are zero, so a
total that counts SUCCEEDED rows needs neither.

**Money already withdrawn.** The campaign's balance then goes below zero and
stays there, visibly. No withdrawal is possible, new donations fill the gap
first, or an admin writes it off against commissions. Admins get an email at
once, and the daily money audit repeats it until the balance is back at zero.
"""

import asyncio
import logging
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.campaign import Campaign, CampaignMode, CampaignStatus
from app.models.campaign_goal import CampaignGoal, GoalStatus
from app.models.donation import Donation
from app.models.ledger import TransactionLedger, TransactionStatus, TransactionType
from app.models.promotion import PromoApplication, Promotion
from app.models.user import User
from app.services.campaign_audit import FLAG_THRESHOLD, campaign_money, donation_net
from app.services.email_service import render_refund_needs_admin_email, send_email
from app.services.payment_reconciliation import DonationNotFoundError

logger = logging.getLogger(__name__)


class RefundAmountError(ValueError):
    """The refund is not for the whole donation, which is all we can book."""


def refund_moment(value: object, donation: Donation) -> datetime:
    """When the gateway made the refund. Now, when it doesn't say or can't be right."""
    now = datetime.now(UTC)
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return now
    moment = moment if moment.tzinfo else moment.replace(tzinfo=UTC)
    paid = donation.created_at
    paid = paid if paid is None or paid.tzinfo else paid.replace(tzinfo=UTC)
    return now if moment > now or (paid is not None and moment < paid) else moment


async def refund_donation(
    db: AsyncSession, *, client_reference: str, amount: float | None = None, completed_at: object = None
) -> bool:
    """Book a refund the gateway has made. False when it was booked before."""

    def locked(query):
        return query.with_for_update().execution_options(populate_existing=True)

    donation = (await db.execute(locked(select(Donation).where(Donation.client_reference == client_reference)))).scalars().first()
    if donation is None:
        raise DonationNotFoundError(f"Donation {client_reference!r} was not found")
    if donation.status == "REFUNDED":
        return False
    if amount is not None and abs(amount - donation.amount) >= 0.01:
        raise RefundAmountError(f"{amount:,.2f} GMD was refunded of a donation of {donation.amount:,.2f} GMD")

    credited = donation.status == "SUCCEEDED"
    donation.status = "REFUNDED"
    donation.refunded_at = refund_moment(completed_at, donation)

    campaign = (await db.execute(locked(select(Campaign).where(Campaign.id == donation.campaign_id)))).scalars().first()
    taken_back = 0.0
    if credited:
        taken_back = donation_net(donation) + await _reverse_promos(db, donation)
        if campaign is not None:
            reached = bool(campaign.target_amount) and campaign.amount_raised >= campaign.target_amount
            # Below zero only if the stored total was already too low, which the
            # money audit reports; the public total never shows a minus.
            campaign.amount_raised = max(campaign.amount_raised - taken_back, 0.0)
            # A campaign only closes by reaching its target, so this one opens again.
            if campaign.mode == CampaignMode.TARGET and campaign.status == CampaignStatus.CLOSED and reached:
                if campaign.amount_raised < campaign.target_amount:
                    campaign.status = CampaignStatus.ACTIVE
        if donation.goal_id is not None:
            goal = (await db.execute(locked(select(CampaignGoal).where(CampaignGoal.id == donation.goal_id)))).scalars().first()
            if goal is not None:
                reached = goal.amount_raised >= goal.target_amount
                goal.amount_raised = max(goal.amount_raised - taken_back, 0.0)
                if goal.status == GoalStatus.COMPLETED and reached and goal.amount_raised < goal.target_amount:
                    goal.status = GoalStatus.ACTIVE

    await _reverse_ledger(db, donation)
    await db.commit()

    logger.info(
        "Donation refunded",
        extra={
            "action": "donation_refunded",
            "client_reference": client_reference,
            "campaign_id": donation.campaign_id,
            "taken_back": taken_back,
        },
    )
    if campaign is not None and taken_back:
        balance = (await campaign_money(db, campaign))["balance"]
        if balance < -FLAG_THRESHOLD:
            await tell_admins(
                db,
                subject=f"Refunded donation was already withdrawn: {campaign.title}",
                problem=f"The campaign “{campaign.title}” has withdrawn {-balance:,.0f} GMD more than it now holds.",
                facts=[
                    ("Donation", f"{donation.amount:,.0f} GMD, {client_reference}"),
                    ("Taken off the campaign", f"{taken_back:,.0f} GMD"),
                    ("Balance now", f"{balance:,.0f} GMD"),
                ],
                next_step="New donations fill the gap first. You can also write it off against commissions in "
                "Reconciliations. The daily money audit repeats this until the balance is back at zero.",
            )
    return True


async def _reverse_promos(db: AsyncSession, donation: Donation) -> float:
    """What promotions added to this donation. A match goes back to its pool."""
    applications = (
        await db.execute(
            select(PromoApplication).where(PromoApplication.donation_id == donation.id, PromoApplication.reversed.is_(False))
        )
    ).scalars().all()
    total = 0.0
    for application in applications:
        application.reversed = True
        matched = application.match_contributed_amount or 0.0
        total += (application.fee_waived_amount or 0.0) + matched
        if matched:
            promo = (
                await db.execute(
                    select(Promotion).where(Promotion.id == application.promotion_id).with_for_update().execution_options(populate_existing=True)
                )
            ).scalars().first()
            if promo is not None:
                promo.match_pool_remaining = (promo.match_pool_remaining or 0.0) + matched
    return total


async def _reverse_ledger(db: AsyncSession, donation: Donation) -> None:
    """Mark the payment (and its match) as reversed, and add the refund as its
    own row with negative amounts, on the day of the refund."""
    references = (donation.client_reference, f"{donation.client_reference}-MATCH")
    rows = (
        await db.execute(select(TransactionLedger).where(TransactionLedger.external_reference.in_(references)).with_for_update())
    ).scalars().all()
    for row in rows:
        row.status = TransactionStatus.REVERSED
        db.add(
            TransactionLedger(
                campaign_id=row.campaign_id,
                transaction_type=TransactionType.REFUND,
                status=TransactionStatus.REVERSED,
                gross_amount=-row.gross_amount,
                hexai_fee=-(row.hexai_fee or 0.0),
                net_amount=-row.net_amount,
                external_reference=f"{row.external_reference}-REFUND",
                description=f"Refund of {row.external_reference}",
                reconciliation_source="WEBHOOK",
                created_at=donation.refunded_at,
                confirmed_at=donation.refunded_at,
            )
        )


async def tell_admins(db: AsyncSession, *, subject: str, problem: str, facts: list[tuple[str, str]], next_step: str) -> None:
    logger.error(problem, extra={"action": "refund_needs_admin", "facts": dict(facts)})
    emails = (
        await db.execute(select(User.email).where(User.role == "ADMIN", User.is_active.is_(True), User.email.isnot(None)))
    ).scalars().all()
    html = render_refund_needs_admin_email(
        problem=problem, facts=facts, next_step=next_step, link=f"{settings.FRONTEND_URL.rstrip('/')}/admin/reconciliations"
    )
    for email in emails:
        await asyncio.to_thread(send_email, email, subject, html)
