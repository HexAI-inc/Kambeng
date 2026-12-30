"""Ask the gateway about a payment before its donation changes.

A gateway message only tells us to look. What the gateway answers to our own
key decides whether a donation is paid, and for how much.
"""

import asyncio
import html
import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.donation import Donation
from app.models.user import User
from app.services.email_service import send_email
from app.services.hexai_service import HexAIGatewayError, HexAIPaymentService
from app.services.payout_service import normalize_gateway_status

logger = logging.getLogger(__name__)
hexai_service = HexAIPaymentService()


class GatewayUnavailableError(Exception):
    """The gateway gave no usable answer. Nothing may change; ask again later."""


class PaymentMismatchError(Exception):
    """The gateway's record of this payment does not fit the donation."""


def payment_fits(payment: dict, donation: Donation) -> bool:
    """Same amount, in dalasi."""
    try:
        return payment.get("currency") == "GMD" and abs(float(payment.get("amount")) - donation.amount) < 0.01
    except (TypeError, ValueError):
        return False


async def payment_outcome(donation: Donation) -> str | None:
    """"SUCCEEDED" or "FAILED" as the gateway has it, None while it is still open."""
    try:
        answer = await hexai_service.get_collection_status(donation.client_reference)
    except HexAIGatewayError as exc:
        if exc.status_code == 404:
            raise PaymentMismatchError("The gateway does not know this payment") from exc
        raise GatewayUnavailableError(str(exc)) from exc
    except Exception as exc:  # timeouts, dropped connections, unreadable answers
        raise GatewayUnavailableError(str(exc) or type(exc).__name__) from exc

    payment = answer.get("data") or answer
    outcome = normalize_gateway_status(payment.get("status"))
    if outcome == "SUCCEEDED" and not payment_fits(payment, donation):
        raise PaymentMismatchError(
            f"The gateway has {payment.get('amount')} {payment.get('currency')}, the donation is {donation.amount:,.2f} GMD"
        )
    return outcome


def can_still_be_paid(donation: Donation) -> bool:
    """Whether a payment may still credit this donation without an admin.
    After a failed attempt the donor can try again on the same payment page. A
    donation an admin rejected stays rejected until an admin approves it."""
    return donation.status == "PENDING" or (
        donation.status == "FAILED" and donation.reconciliation_source != "MANUAL_ADMIN"
    )


async def gateway_payments() -> dict[str, dict]:
    """Every payment the gateway has, by our reference. The paid one wins if a
    reference repeats. One request for each 100 payments."""
    payments: dict[str, dict] = {}
    offset = 0
    while rows := (await hexai_service.list_collections(limit=100, offset=offset)).get("data") or []:
        for row in rows:
            known = payments.get(row["client_reference"])
            if known is None or normalize_gateway_status(known["status"]) != "SUCCEEDED":
                payments[row["client_reference"]] = row
        offset += len(rows)
    return payments


async def report_mismatch(db: AsyncSession, client_reference: str, reason: str) -> None:
    """Tell the admins about a payment that was not credited because it does not fit."""
    logger.error(
        "Payment does not match its donation",
        extra={"action": "donation_payment_mismatch", "client_reference": client_reference, "reason": reason},
    )
    emails = (
        await db.execute(select(User.email).where(User.role == "ADMIN", User.is_active.is_(True), User.email.isnot(None)))
    ).scalars().all()
    body = (
        f"<p>Donation {html.escape(client_reference)} was not credited. {html.escape(reason)}.</p>"
        f"<p>Compare it with the gateway's record at {settings.FRONTEND_URL}/admin/gateway</p>"
    )
    for email in emails:
        await asyncio.to_thread(send_email, email, f"Kambeng: check payment {client_reference}", body)
