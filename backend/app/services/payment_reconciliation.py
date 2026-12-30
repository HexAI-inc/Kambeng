import logging
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.campaign import Campaign, CampaignMode, CampaignStatus
from app.models.campaign_goal import CampaignGoal, GoalStatus
from app.models.donation import Donation
from app.models.ledger import TransactionLedger, TransactionStatus
from app.services.fee_changes import collection_rule
from app.services.fees import rail_of
from app.services.money import floor_dalasi

logger = logging.getLogger(__name__)

ResolutionSource = Literal["WEBHOOK", "MANUAL_ADMIN", "APS_CONFIRM"]
TerminalDonationStatus = Literal["SUCCEEDED", "FAILED"]


class DonationNotFoundError(LookupError):
    pass


class DonationTransitionConflictError(ValueError):
    pass


def _now_utc() -> datetime:
    return datetime.now(UTC)


async def reconcile_donation_status(
    db: AsyncSession,
    *,
    client_reference: str,
    target_status: TerminalDonationStatus,
    source: ResolutionSource,
    reason: str | None = None,
    reviewed_by_admin_id: int | None = None,
    gateway_confirmed: bool = False,
) -> dict[str, object]:
    """Settle a donation. SUCCEEDED is final. FAILED becomes SUCCEEDED only with
    `gateway_confirmed`: the donor tried again, and the gateway itself has just
    told us the payment is there (see gateway_check.payment_outcome)."""
    # Callers often load the donation before reconciling (e.g. the status poll
    # checks it is PENDING, then waits on HexAI). populate_existing makes every
    # locked read below return the committed row, not that stale session copy —
    # otherwise a webhook landing in between gets credited a second time.
    donation_result = await db.execute(
        select(Donation).where(Donation.client_reference == client_reference).with_for_update().execution_options(populate_existing=True)
    )
    donation = donation_result.scalars().first()
    if donation is None:
        raise DonationNotFoundError(f"Donation {client_reference!r} was not found")

    ledger_result = await db.execute(
        select(TransactionLedger).where(TransactionLedger.external_reference == client_reference).with_for_update().execution_options(populate_existing=True)
    )
    ledger = ledger_result.scalars().first()

    previous_status = donation.status
    idempotent = previous_status == target_status

    # Campaign events detected during this reconciliation, notified after commit
    campaign_just_completed: Campaign | None = None
    goal_just_completed: tuple[Campaign, str] | None = None

    paid_after_all = (
        previous_status == "FAILED"
        and target_status == "SUCCEEDED"
        and gateway_confirmed
        # What an admin rejected, only an admin can approve.
        and (source == "MANUAL_ADMIN" or donation.reconciliation_source != "MANUAL_ADMIN")
    )
    if previous_status in {"SUCCEEDED", "FAILED", "REFUNDED"} and previous_status != target_status and not paid_after_all:
        raise DonationTransitionConflictError(
            f"Donation {client_reference!r} is already finalized as {previous_status}"
        )

    if not idempotent:
        # Read the fee rule before the donation changes, so it is saved in one go.
        rule = await collection_rule(db, rail_of(donation.provider), at=donation.created_at)
        reconciled_at = _now_utc()
        donation.status = target_status
        donation.reconciliation_source = source
        donation.reconciliation_reason = reason.strip() if reason and reason.strip() else None
        donation.reconciled_by_admin_id = reviewed_by_admin_id if source == "MANUAL_ADMIN" else None
        donation.reconciled_at = reconciled_at

        if ledger is not None:
            ledger.status = TransactionStatus.SUCCEEDED if target_status == "SUCCEEDED" else TransactionStatus.FAILED
            ledger.confirmed_at = reconciled_at
            ledger.reconciliation_source = source
            ledger.reconciliation_reason = reason.strip() if reason and reason.strip() else None
            ledger.reconciled_by_admin_id = reviewed_by_admin_id if source == "MANUAL_ADMIN" else None
            ledger.reconciled_at = reconciled_at
            reason_suffix = f" - {reason.strip()}" if reason and reason.strip() else ""
            ledger.description = (
                (ledger.description or "Donation")
                + f" ({'confirmed' if target_status == 'SUCCEEDED' else 'rejected'} by {source.lower()}{reason_suffix})"
            )

        if target_status == "SUCCEEDED":
            # HexAI deducts their collection fee before crediting our account.
            # Record net_received (what actually lands in our HexAI wallet) so that
            # available_balance = amount_raised - net_payouts is accurate.
            #
            # The rate is the rail's, not a flat platform number, and it is the
            # one in force when the donor started the payment: a donation
            # started before a fee change keeps the old rate even when it is
            # paid after it. The fee is a whole dalasi, rounded as that rule
            # says. It is stored on the donation, so a later rate change never
            # alters what this one was charged.
            collection_fee = rule.fee(donation.amount)
            net_received = floor_dalasi(donation.amount - collection_fee)
            donation.collection_fee = collection_fee

            # Update ledger to reflect the actual net amount and fee breakdown
            # — this always reflects the real settlement with HexAI, regardless
            # of any promo top-up credited to the campaign below.
            if ledger is not None:
                ledger.hexai_fee = collection_fee
                ledger.net_amount = net_received

            campaign_result = await db.execute(select(Campaign).where(Campaign.id == donation.campaign_id).with_for_update().execution_options(populate_existing=True))
            campaign = campaign_result.scalars().first()

            # Promotions engine: fee-free-day/first-donation absorption (Kambeng
            # eats the collection fee) and matched-donation top-ups (Kambeng or
            # sponsor pool) both credit the campaign beyond net_received.
            promo_credit = 0.0
            if campaign is not None:
                from app.services.promotions import apply_donation_promos

                promo_outcome = await apply_donation_promos(db, campaign, donation, collection_fee=collection_fee)
                promo_credit = promo_outcome.fee_waived_amount + promo_outcome.match_amount

            if campaign is not None:
                campaign.amount_raised += net_received + promo_credit
                if campaign.mode == CampaignMode.TARGET and campaign.target_amount:
                    if campaign.amount_raised >= campaign.target_amount and campaign.status != CampaignStatus.CLOSED:
                        campaign.status = CampaignStatus.CLOSED
                        campaign_just_completed = campaign

                        from app.services.promotions import process_completion_rebate

                        await process_completion_rebate(db, campaign)

            if donation.goal_id is not None:
                goal_result = await db.execute(select(CampaignGoal).where(CampaignGoal.id == donation.goal_id).with_for_update().execution_options(populate_existing=True))
                goal = goal_result.scalars().first()
                if goal is not None:
                    goal.amount_raised += net_received + promo_credit
                    if goal.amount_raised >= goal.target_amount and goal.status != GoalStatus.COMPLETED:
                        goal.status = GoalStatus.COMPLETED
                        if campaign is not None:
                            goal_just_completed = (campaign, goal.title)

    await db.commit()

    # Notify campaign followers — email failures must never break reconciliation
    if campaign_just_completed is not None or goal_just_completed is not None:
        from app.services.marketing_service import notify_campaign_completed, notify_campaign_milestone

        try:
            if campaign_just_completed is not None:
                await notify_campaign_completed(db, campaign_just_completed)
            elif goal_just_completed is not None:
                milestone_campaign, milestone_name = goal_just_completed
                await notify_campaign_milestone(db, milestone_campaign, milestone_name)
        except Exception:
            logger.exception(
                "Failed to send campaign event emails", extra={"client_reference": client_reference}
            )

    return {
        "donation": donation,
        "ledger": ledger,
        "idempotent": idempotent,
        "previous_status": previous_status,
        "new_status": donation.status,
        "reconciliation_source": donation.reconciliation_source,
        "reconciliation_reason": donation.reconciliation_reason,
        "reconciled_by_admin_id": donation.reconciled_by_admin_id,
        "reconciled_at": donation.reconciled_at,
    }

