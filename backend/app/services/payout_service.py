"""Sending payouts, and their shared status transitions.

The transitions are used by the HexAI webhook, the status checks against HPG
and the admin manual override — so every path applies identical, idempotent
state changes and notifications.

A payout is saved as PENDING before HPG is asked to send it. HPG's answer can
get lost, so only HPG saying so makes a payout FAILED: a refusal, a FAILED
status, or no record of it well after we asked.
"""

import logging

from sqlalchemy import func, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from datetime import UTC, datetime, timedelta

from app.core.config import settings
from app.models.campaign import Campaign
from app.models.ledger import TransactionLedger, TransactionStatus
from app.models.payout import Payout
from app.models.user import User
from app.services.email_service import (
    render_withdrawal_confirmed_email,
    render_withdrawal_failed_email,
    send_email,
)
from app.services.hexai_service import HexAIGatewayError, HexAIPaymentService
from app.services.promotions import release_withdrawal_waiver

logger = logging.getLogger(__name__)

# Gateway wording varies (and has changed before); accept every spelling that
# unambiguously means "money moved" or "money did not move".
_SUCCESS_STATUSES = {"SUCCEEDED", "SUCCESS", "SUCCESSFUL", "COMPLETED", "COMPLETE", "PAID", "DELIVERED"}
_FAILURE_STATUSES = {"FAILED", "FAILURE", "CANCELLED", "CANCELED", "REJECTED", "DECLINED", "EXPIRED"}

# A request HPG hasn't answered may still be on its way in, so HPG having no
# record of a payout only means something this long after we last asked for it.
ABSENT_AFTER = timedelta(minutes=10)
# The background check waits longer, leaving the organizer time to press
# Withdraw again and resume the same payout.
GIVE_UP_AFTER = timedelta(hours=1)


def normalize_gateway_status(raw_status: object) -> str | None:
    """Map a gateway status string to our terminal states.
    Returns "SUCCEEDED", "FAILED", or None when the status is non-terminal
    (pending/processing) or unrecognised."""
    if not isinstance(raw_status, str):
        return None
    status = raw_status.strip().upper()
    if status in _SUCCESS_STATUSES:
        return "SUCCEEDED"
    if status in _FAILURE_STATUSES:
        return "FAILED"
    return None


async def apply_payout_status(
    db: AsyncSession,
    payout: Payout,
    new_status: str,
    source: str,
    *,
    notify: bool = True,
) -> bool:
    """Transition a payout to SUCCEEDED/FAILED and notify the campaign owner.
    Idempotent: returns False (no commit) when the payout is already in the
    target state. `source` is recorded in logs (WEBHOOK / VERIFY / MANUAL)."""
    if new_status not in {"SUCCEEDED", "FAILED"}:
        raise ValueError(f"Unsupported payout status: {new_status}")

    # Callers load the payout and then wait on HPG; another path may have
    # settled it meanwhile.
    await db.refresh(payout, with_for_update=True)
    if payout.status == new_status:
        logger.info(
            "Payout already in target state",
            extra={
                "action": "payout_status_idempotent",
                "client_reference": payout.client_reference,
                "payout_status": new_status,
                "source": source,
            },
        )
        return False

    previous = payout.status
    payout.status = new_status

    # Keep the WITHDRAWAL ledger row in sync — admin revenue stats sum the
    # ledger, so leaving it PENDING undercounts platform revenue.
    ledger_result = await db.execute(
        select(TransactionLedger).where(TransactionLedger.external_reference == payout.client_reference)
    )
    ledger = ledger_result.scalars().first()
    if ledger is not None:
        ledger.status = TransactionStatus.SUCCEEDED if new_status == "SUCCEEDED" else TransactionStatus.FAILED
        ledger.confirmed_at = datetime.now(UTC) if new_status == "SUCCEEDED" else None
        ledger.reconciliation_source = source
        ledger.reconciled_at = datetime.now(UTC)

    await db.commit()

    logger.info(
        "Payout status applied",
        extra={
            "action": "payout_status_applied",
            "client_reference": payout.client_reference,
            "previous_status": previous,
            "payout_status": new_status,
            "source": source,
        },
    )

    if notify:
        await _notify_campaign_owner(db, payout, new_status)
    return True


async def send_payout(db: AsyncSession, payout: Payout, gateway: HexAIPaymentService, *, recipient_name: str | None) -> bool:
    """Ask HPG to send a payout already committed as PENDING.

    Returns whether HPG confirmed it. False means the answer is unknown: the
    payout stays PENDING and keeps its hold on the balance. Raises
    HexAIGatewayError, with the payout marked FAILED, only when HPG refused."""
    try:
        response, _ = await gateway.initiate_payout(
            requested_amount=payout.net_amount,
            recipient_mobile=payout.recipient_wave_number,
            payout_reference=payout.client_reference,
            recipient_name=recipient_name,
        )
    except Exception as exc:
        refused = _is_refusal(exc)
        logger.warning(
            "Payout refused by gateway" if refused else "Payout sent but not confirmed by gateway",
            extra={
                "action": "payout_gateway_rejected" if refused else "payout_unconfirmed",
                "client_reference": payout.client_reference,
                "gateway_code": getattr(exc, "code", None),
                "gateway_status": getattr(exc, "status_code", None),
                "error": str(exc) or type(exc).__name__,
            },
        )
        if not refused:
            return False
        await release_withdrawal_waiver(db, payout)
        # No email: whoever asked gets the refusal as the response.
        await apply_payout_status(db, payout, "FAILED", source="GATEWAY", notify=False)
        raise

    await _record_gateway_answer(db, payout, _gateway_fields(response), source="GATEWAY")
    return True


def _is_refusal(exc: Exception) -> bool:
    """Whether HPG definitely did not take the payout. HPG answers 4xx before
    it records anything; a 5xx can come after. 408 says nothing about what
    arrived, and 409 (idempotency_key_reused) means a payout does exist."""
    return isinstance(exc, HexAIGatewayError) and 400 <= exc.status_code < 500 and exc.status_code not in (408, 409)


def _gateway_fields(body: object) -> dict:
    """The transaction in an HPG response, with or without its `data` wrapper."""
    if not isinstance(body, dict):
        return {}
    data = body.get("data")
    return data if isinstance(data, dict) else body


async def _record_gateway_answer(db: AsyncSession, payout: Payout, record: dict, *, source: str) -> bool:
    """Store HPG's transaction id and apply its status when terminal.
    Returns whether the payout's status changed."""
    transaction_id = record.get("transaction_id") or record.get("id")
    if transaction_id and not payout.gateway_transaction_id:
        payout.gateway_transaction_id = str(transaction_id)
        await db.commit()
    new_status = normalize_gateway_status(record.get("status"))
    if new_status is None:
        return False
    return await apply_payout_status(db, payout, new_status, source=source)


async def lookup_payout(payout: Payout, gateway: HexAIPaymentService) -> dict | None:
    """HPG's record of a payout, or None when HPG has none. Raises when HPG
    can't be asked — that is not the same as having no record."""
    if not payout.gateway_transaction_id:
        return await gateway.find_payout(payout.client_reference)
    try:
        body = await gateway.get_payout_status(payout.gateway_transaction_id)
    except HexAIGatewayError as exc:
        if exc.status_code == 404:
            return None
        raise
    return _gateway_fields(body) or None


async def settle_payout(
    db: AsyncSession, payout: Payout, gateway: HexAIPaymentService, *, source: str, absent_after: timedelta = ABSENT_AFTER,
) -> tuple[dict | None, bool]:
    """Bring a payout in line with HPG's record of it.
    Returns (HPG's record or None, whether the payout's status changed)."""
    record = await lookup_payout(payout, gateway)
    if record is not None:
        return record, await _record_gateway_answer(db, payout, record, source=source)
    return None, await _fail_if_never_received(db, payout, source=source, absent_after=absent_after)


async def _fail_if_never_received(db: AsyncSession, payout: Payout, *, source: str, absent_after: timedelta) -> bool:
    # Claimed atomically: a webhook may have settled the payout, or a retry
    # sent it again, since HPG was asked.
    if not await _claim_unanswered(db, payout, absent_after):
        return False
    await release_withdrawal_waiver(db, payout)
    return await apply_payout_status(db, payout, "FAILED", source=source)


async def _claim_unanswered(db: AsyncSession, payout: Payout, absent_after: timedelta) -> bool:
    """Take a payout HPG never answered, if it is old enough, by restarting its
    clock. Only one caller can win. The row stays locked until the commit."""
    now = datetime.now(UTC)
    result = await db.execute(
        update(Payout)
        .where(
            Payout.id == payout.id,
            Payout.status == "PENDING",
            Payout.gateway_transaction_id.is_(None),
            Payout.gateway_requested_at <= now - absent_after,
        )
        .values(gateway_requested_at=now)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


async def lock_commissions(db: AsyncSession) -> None:
    """Hold back other commission withdrawals until this transaction ends. They
    are worked out from many rows, so there is no single row to lock."""
    if db.get_bind().dialect.name == "postgresql":
        await db.execute(select(func.pg_advisory_xact_lock(func.hashtext("commission-withdrawals"))))


async def find_unanswered_payout(
    db: AsyncSession, *, campaign_id: int | None, gross_amount: float, recipient_wave_number: str,
) -> Payout | None:
    """The same withdrawal, already sent to HPG but never answered."""
    return (await db.execute(
        select(Payout).where(
            Payout.campaign_id == campaign_id,
            Payout.gross_amount == gross_amount,
            Payout.recipient_wave_number == recipient_wave_number,
            Payout.status == "PENDING",
            Payout.gateway_transaction_id.is_(None),
            Payout.gateway_requested_at.isnot(None),
        ).order_by(Payout.id)
    )).scalars().first()


async def resume_payout(db: AsyncSession, payout: Payout, gateway: HexAIPaymentService, *, recipient_name: str | None) -> bool:
    """The organizer asked again for a payout HPG never answered: find out what
    became of it, and send the same payout again (same reference and key) only
    if HPG never got it. Returns whether HPG has it; raises like send_payout."""
    try:
        record = await lookup_payout(payout, gateway)
    except Exception as exc:
        logger.warning(
            "Payout lookup failed",
            extra={"action": "payout_lookup_failed", "client_reference": payout.client_reference, "error": str(exc)},
        )
        return False
    if record is not None:
        await _record_gateway_answer(db, payout, record, source="POLL")
        return True
    claimed = await _claim_unanswered(db, payout, ABSENT_AFTER)
    await db.commit()
    if not claimed:
        return False
    return await send_payout(db, payout, gateway, recipient_name=recipient_name)


async def settle_unanswered_payouts(db: AsyncSession | None = None, gateway: HexAIPaymentService | None = None) -> int:
    """Scheduled job: ask HPG about payouts whose answer never arrived."""
    from app.db.database import AsyncSessionLocal

    if db is None:
        async with AsyncSessionLocal() as session:
            return await settle_unanswered_payouts(session, gateway)

    gateway = gateway or HexAIPaymentService()
    payout_ids = (await db.execute(
        select(Payout.id).where(
            Payout.status == "PENDING",
            Payout.gateway_transaction_id.is_(None),
            Payout.gateway_requested_at <= datetime.now(UTC) - timedelta(minutes=1),
        ).order_by(Payout.id)
    )).scalars().all()
    settled = 0
    for payout_id in payout_ids:
        try:
            payout = await db.get(Payout, payout_id, populate_existing=True)
            _, applied = await settle_payout(db, payout, gateway, source="WORKER", absent_after=GIVE_UP_AFTER)
            settled += applied
        except Exception:
            await db.rollback()
            logger.exception(
                "Failed to settle payout", extra={"action": "payout_settle_failed", "payout_id": payout_id},
            )
    return settled


async def _notify_campaign_owner(db: AsyncSession, payout: Payout, new_status: str) -> None:
    if not payout.campaign_id:
        return
    try:
        camp_result = await db.execute(select(Campaign).where(Campaign.id == payout.campaign_id))
        campaign = camp_result.scalars().first()
        if not campaign:
            return
        # Whoever asked for the withdrawal (a manager, for organizations).
        user_result = await db.execute(select(User).where(User.id == (payout.requested_by_user_id or campaign.user_id)))
        user = user_result.scalars().first()
        if not user or not user.email:
            return

        dashboard_link = f"{settings.FRONTEND_URL.rstrip('/')}/dashboard"
        if new_status == "SUCCEEDED":
            send_email(
                user.email,
                f"Withdrawal confirmed — {payout.net_amount:,.0f} GMD sent",
                render_withdrawal_confirmed_email(
                    full_name=user.full_name or user.email,
                    campaign_title=campaign.title,
                    net_amount=payout.net_amount or 0.0,
                    wave_number=payout.recipient_wave_number or user.wave_number,
                    reference=payout.client_reference,
                    dashboard_link=dashboard_link,
                    update_link=f"{settings.FRONTEND_URL.rstrip('/')}/dashboard/my-campaigns/{campaign.id}/updates",
                ),
            )
        else:
            send_email(
                user.email,
                f"Withdrawal failed — {campaign.title}",
                render_withdrawal_failed_email(
                    full_name=user.full_name or user.email,
                    campaign_title=campaign.title,
                    gross_amount=payout.gross_amount or 0.0,
                    wave_number=payout.recipient_wave_number or user.wave_number,
                    reference=payout.client_reference,
                    dashboard_link=dashboard_link,
                ),
            )
    except Exception:
        logger.exception(
            "Failed to send payout notification email",
            extra={"action": "payout_email_failed", "client_reference": payout.client_reference},
        )
