from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from datetime import UTC, datetime, date, timedelta
import uuid, time
import httpx
from app.models.payout import Payout
from app.models.organization import WithdrawalRequest, WithdrawalRequestStatus
from app.models.user import User
from app.models.ledger import TransactionLedger, TransactionType, TransactionStatus
from app.models.audit_log import AdminAuditLog, AuditActionType
from app.api.routes.auth import get_admin_user, get_current_user, get_current_user_optional
from app.schemas.payout import PayoutRequest, CampaignWithdrawalSummaryResponse, WithdrawalHistoryItem, WithdrawalRequestDecision, WithdrawalRequestRead
from app.core.config import settings
from sqlalchemy import func, update as sa_update

from app.db.database import get_db
from app.models.campaign import Campaign, CampaignStatus
from app.services.campaign_access import can_manage_campaign
from app.services.spending import spending_summary
from app.models.campaign_goal import CampaignGoal, GoalStatus
from app.models.donation import Donation
from app.models.recurring_donation import RecurringDonation
from app.schemas.donation import (
    ApsConfirmRequest,
    ApsConfirmResponse,
    DonationCreate,
    DonationManualApproveRequest,
    DonationManualRejectRequest,
    DonationReconciliationResponse,
)
from app.schemas.recurring_donation import (
    RecurringDonationCreate,
    RecurringDonationRead,
    RecurringDonationUpdate,
    RecurringDonationListResponse,
)
from app.services.gateway_check import (
    GatewayUnavailableError,
    PaymentMismatchError,
    can_still_be_paid,
    payment_outcome,
)
from app.services.hexai_service import HexAIGatewayError, HexAIPaymentService
from app.services.email_service import (
    send_email,
    render_recurring_donation_confirmation_email,
    render_withdrawal_approval_needed_email,
    render_withdrawal_initiated_email,
)
from app.services.payment_reconciliation import (
    DonationNotFoundError,
    DonationTransitionConflictError,
    reconcile_donation_status,
)
from app.services.campaign_audit import adjustments_by_campaign, payout_debit, stored_total_is_backed
from app.services.donation_refunds import refund_donation
from app.services.fees import withdrawal_fee
from app.services.money import floor_dalasi, split_whole_dalasi
from app.services.payout_service import apply_payout_status, normalize_gateway_status
from app.core.logging_config import get_logger

router = APIRouter(prefix="/payments", tags=["Payments"])
hexai_service = HexAIPaymentService()
logger = get_logger("payments")


async def get_campaign_withdrawal_summary(
    db: AsyncSession,
    campaign: Campaign,
) -> tuple[float, float, list[Payout]]:
    payouts_result = await db.execute(
        select(Payout)
        .where(Payout.campaign_id == campaign.id)
        .order_by(Payout.created_at.desc())
    )
    payouts = list(payouts_result.scalars().all())
    # A withdrawal spends its full gross: the HexAI fee and Kambeng's commission
    # come out of the campaign's money too, so deducting only the net would
    # leave them in the balance to be withdrawn again.
    total_withdrawn = sum(payout_debit(payout) for payout in payouts if payout.status == "SUCCEEDED")
    # PENDING payouts are already in flight at the gateway — reserve them so a
    # second withdrawal can't spend the same balance. FAILED releases the hold.
    pending_reserved = sum(payout_debit(payout) for payout in payouts if payout.status == "PENDING")
    # Admin balance adjustments (e.g. an overdraft written off against
    # commissions) add to what can be withdrawn without changing amount_raised.
    adjusted = (await adjustments_by_campaign(db, [campaign.id])).get(campaign.id, 0.0)
    available_balance = campaign.amount_raised - total_withdrawn - pending_reserved + adjusted
    return available_balance, total_withdrawn, payouts


@router.post("/admin/donations/{client_reference}/approve", response_model=DonationReconciliationResponse)
async def approve_pending_donation(
    client_reference: str,
    payload: DonationManualApproveRequest,
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(get_admin_user),
):
    # A donation that failed can only be approved when the gateway has the money.
    donation = (await db.execute(select(Donation).where(Donation.client_reference == client_reference))).scalars().first()
    failed = donation is not None and donation.status == "FAILED"
    if failed:
        try:
            paid = await payment_outcome(donation) == "SUCCEEDED"
        except GatewayUnavailableError:
            raise HTTPException(status_code=503, detail="The gateway did not answer. Try again in a few minutes.")
        except PaymentMismatchError as exc:
            raise HTTPException(status_code=409, detail=f"{exc}.")
        if not paid:
            raise HTTPException(status_code=409, detail="This donation failed and the gateway has no payment for it.")

    try:
        result = await reconcile_donation_status(
            db,
            client_reference=client_reference,
            target_status="SUCCEEDED",
            source="MANUAL_ADMIN",
            reason=payload.reason,
            reviewed_by_admin_id=current_admin.id,
            gateway_confirmed=failed,
        )
    except DonationNotFoundError:
        raise HTTPException(status_code=404, detail="Donation not found")
    except DonationTransitionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    logger.info(
        "Donation manually approved by admin",
        extra={
            "action": "admin_approve_donation",
            "admin_user_id": current_admin.id,
            "client_reference": client_reference,
            "previous_status": result["previous_status"],
            "new_status": result["new_status"],
            "idempotent": result["idempotent"],
        },
    )

    donation = result["donation"]
    audit_row = AdminAuditLog(
        action_type=AuditActionType.DONATION_MANUAL_APPROVED.value,
        performed_by_admin_id=current_admin.id,
        target_entity_type="Donation",
        target_entity_id=getattr(donation, "id", 0),
        campaign_id=getattr(donation, "campaign_id", None),
        description=f"Manual approve for donation {client_reference}",
        details=payload.reason,
        old_value=str(result["previous_status"]),
        new_value=str(result["new_status"]),
    )
    db.add(audit_row)
    await db.commit()

    return DonationReconciliationResponse(
        client_reference=client_reference,
        donation_status=str(result["new_status"]),
        previous_status=str(result["previous_status"]),
        idempotent=bool(result["idempotent"]),
        source=str(result["reconciliation_source"]),
        reason=payload.reason,
        reconciled_by_admin_id=result["reconciled_by_admin_id"],
        reconciled_at=result["reconciled_at"],
    )


@router.post("/admin/donations/{client_reference}/reject", response_model=DonationReconciliationResponse)
async def reject_pending_donation(
    client_reference: str,
    payload: DonationManualRejectRequest,
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(get_admin_user),
):
    try:
        result = await reconcile_donation_status(
            db,
            client_reference=client_reference,
            target_status="FAILED",
            source="MANUAL_ADMIN",
            reason=payload.reason,
            reviewed_by_admin_id=current_admin.id,
        )
    except DonationNotFoundError:
        raise HTTPException(status_code=404, detail="Donation not found")
    except DonationTransitionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    logger.info(
        "Donation manually rejected by admin",
        extra={
            "action": "admin_reject_donation",
            "admin_user_id": current_admin.id,
            "client_reference": client_reference,
            "previous_status": result["previous_status"],
            "new_status": result["new_status"],
            "idempotent": result["idempotent"],
            "reason": payload.reason,
        },
    )

    donation = result["donation"]
    audit_row = AdminAuditLog(
        action_type=AuditActionType.DONATION_MANUAL_REJECTED.value,
        performed_by_admin_id=current_admin.id,
        target_entity_type="Donation",
        target_entity_id=getattr(donation, "id", 0),
        campaign_id=getattr(donation, "campaign_id", None),
        description=f"Manual reject for donation {client_reference}",
        details=payload.reason,
        old_value=str(result["previous_status"]),
        new_value=str(result["new_status"]),
    )
    db.add(audit_row)
    await db.commit()

    return DonationReconciliationResponse(
        client_reference=client_reference,
        donation_status=str(result["new_status"]),
        previous_status=str(result["previous_status"]),
        idempotent=bool(result["idempotent"]),
        source=str(result["reconciliation_source"]),
        reason=payload.reason,
        reconciled_by_admin_id=result["reconciled_by_admin_id"],
        reconciled_at=result["reconciled_at"],
    )

@router.post("/donate")
async def initiate_donation(
    donation_in: DonationCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_current_user_optional),
):
    """Initiates a donation via the HexAI Payment Gateway (Wave by default,
    or Waychit Card via `provider`). Works anonymously; a logged-in donor
    gets the donation linked to their account for giving history."""
    
    # 1. Verify the campaign exists and is active
    result = await db.execute(select(Campaign).where(Campaign.id == donation_in.campaign_id))
    campaign = result.scalars().first()
    
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found")
    if campaign.status != CampaignStatus.ACTIVE:
        raise HTTPException(status_code=400, detail="This campaign is no longer accepting donations.")

    goal = None
    if donation_in.goal_id is not None:
        goal_result = await db.execute(select(CampaignGoal).where(CampaignGoal.id == donation_in.goal_id))
        goal = goal_result.scalars().first()
        if not goal or goal.campaign_id != campaign.id:
            raise HTTPException(status_code=400, detail="Selected goal does not belong to this campaign")
        if goal.status != GoalStatus.ACTIVE:
            raise HTTPException(status_code=400, detail="Selected goal is not accepting funding")

    # 2. Generate a unique client reference (Made it 10 chars just to be ultra-safe)
    client_reference = f"DON-{uuid.uuid4().hex[:10].upper()}"

    # 3. Call HexAI Gateway FIRST (Don't touch the database yet!)
    frontend_base = settings.FRONTEND_URL.rstrip("/")
    success_url = f"{frontend_base}/payment/success?ref={client_reference}&slug={campaign.slug}"
    error_url = f"{frontend_base}/payment/failed?ref={client_reference}&slug={campaign.slug}"

    # HPG expects rail identifiers uppercase (WAVE|APS|WAYCHIT_CARD); omit
    # entirely for "wave" so the gateway's own default applies unchanged.
    gateway_provider = donation_in.provider.upper() if donation_in.provider and donation_in.provider != "wave" else None

    try:
        hexai_response = await hexai_service.initiate_donation(
            amount=donation_in.amount,
            client_reference=client_reference,
            customer_name=donation_in.donor_name or "Anonymous Donor",
            success_url=success_url,
            error_url=error_url,
            provider=gateway_provider,
            customer_mobile=donation_in.customer_mobile if donation_in.provider == "aps" else None,
            customer_email=donation_in.customer_email,
        )
    except HexAIGatewayError as exc:
        # Gateway-side validation (e.g. a missing required field) — surface
        # the real message rather than a flattened 500.
        raise HTTPException(status_code=400, detail=exc.message)
    except httpx.TransportError as exc:
        # The donor has no payment link or code yet, so nothing can be paid.
        logger.warning(
            "Gateway did not answer a new payment in time",
            extra={"action": "initiate_donation_timeout", "client_reference": client_reference, "error": repr(exc)},
        )
        raise HTTPException(
            status_code=503,
            detail="The payment service is slow at the moment. No money has been taken. Please wait a minute, then try again.",
        ) from exc
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    gateway_data = hexai_response.get("data", {})
    next_action = gateway_data.get("next_action") or {}

    # 4. If HexAI succeeds, NOW we save the PENDING donation to the DB
    new_donation = Donation(
        campaign_id=campaign.id,
        goal_id=goal.id if goal else None,
        user_id=current_user.id if current_user else None,
        client_reference=client_reference,
        amount=donation_in.amount,
        donor_name=donation_in.donor_name,
        donor_email=donation_in.customer_email,
        message=donation_in.message,
        graduating_class=donation_in.graduating_class if campaign.class_board_enabled else None,
        status="PENDING",
        provider=donation_in.provider or "wave",
        gateway_transaction_id=gateway_data.get("transaction_id"),
        gateway_request_token=next_action.get("request_token"),
    )
    db.add(new_donation)

    # Mirror donation initiation in the transaction ledger so admin reports
    # can see pending donations before webhook confirmation.
    donation_ledger_entry = TransactionLedger(
        campaign_id=campaign.id,
        transaction_type=TransactionType.DONATION,
        status=TransactionStatus.PENDING,
        gross_amount=donation_in.amount,
        hexai_fee=0.0,
        platform_commission=0.0,
        net_amount=donation_in.amount,
        external_reference=client_reference,
        description=f"Donation initiated by {donation_in.donor_name or 'Anonymous'}",
        created_by_user_id=None,
        confirmed_at=None,
    )
    db.add(donation_ledger_entry)

    await db.commit()
    logger.info(
        "Donation initiated",
        extra={
            "action": "initiate_donation",
            "donor_name": donation_in.donor_name,
            "amount": donation_in.amount,
            "campaign_id": campaign.id,
            "goal_id": goal.id if goal else None,
            "client_reference": client_reference,
        },
    )

    return {
        "client_reference": client_reference,
        "redirect_url": gateway_data.get("redirect_url"),
        # APS has no redirect — the frontend switches to an OTP-entry step
        # when it sees this instead of a redirect_url.
        "otp_required": next_action.get("type") == "confirm_otp",
        "campaign_slug": campaign.slug,
    }


@router.post("/aps/confirm", response_model=ApsConfirmResponse)
async def confirm_aps_donation(
    payload: ApsConfirmRequest,
    db: AsyncSession = Depends(get_db),
):
    """Step 3 of the APS wallet+OTP flow: charge the wallet with the code the
    donor was texted. Synchronous — HPG's response is authoritative, so we
    reconcile immediately rather than waiting on the backup webhook."""
    result = await db.execute(select(Donation).where(Donation.client_reference == payload.client_reference))
    donation = result.scalars().first()
    if not donation:
        raise HTTPException(status_code=404, detail="Donation not found")
    if donation.provider != "aps":
        raise HTTPException(status_code=400, detail="This donation was not initiated via APS")
    if not donation.gateway_transaction_id or not donation.gateway_request_token:
        raise HTTPException(status_code=400, detail="No pending OTP confirmation for this donation")
    if donation.status != "PENDING":
        # Already resolved (e.g. by the backup webhook) — report the current
        # state instead of erroring, so a slow/duplicate confirm is harmless.
        return ApsConfirmResponse(status=donation.status, client_reference=donation.client_reference)

    try:
        confirm_response = await hexai_service.confirm_collection(
            transaction_id=donation.gateway_transaction_id,
            otp=payload.otp,
            request_token=donation.gateway_request_token,
        )
    except HexAIGatewayError as exc:
        # Wrong/expired OTP etc — surface HPG's message so the donor can retry.
        raise HTTPException(status_code=400, detail=exc.message)
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        raise HTTPException(
            status_code=503,
            detail="The payment service cannot be reached. No money has been taken. Please try again in a minute.",
        ) from exc
    except httpx.TransportError as exc:
        # The code was sent, so the wallet may have been charged. The donation
        # stays open; the message or the scheduled check settles it.
        logger.warning(
            "Gateway did not answer a payment code in time",
            extra={"action": "aps_confirm_timeout", "client_reference": payload.client_reference, "error": repr(exc)},
        )
        return ApsConfirmResponse(status="PENDING", client_reference=payload.client_reference)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    gateway_status = str(confirm_response.get("data", {}).get("status") or "").upper()
    if gateway_status not in ("SUCCEEDED", "FAILED"):
        raise HTTPException(status_code=502, detail=f"Unexpected status from gateway: {gateway_status or 'none'}")

    try:
        reconciled = await reconcile_donation_status(
            db,
            client_reference=payload.client_reference,
            target_status=gateway_status,
            source="APS_CONFIRM",
            reason="aps_otp_confirmed",
        )
    except DonationNotFoundError:
        raise HTTPException(status_code=404, detail="Donation not found")
    except DonationTransitionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    logger.info(
        "APS donation confirmed",
        extra={
            "action": "aps_confirm",
            "client_reference": payload.client_reference,
            "status": gateway_status,
        },
    )
    return ApsConfirmResponse(status=reconciled["new_status"], client_reference=payload.client_reference)
    
    
    
def resolve_payout_destination(campaign: Campaign, owner: User) -> tuple[str, str | None, str | None]:
    """(wave number, recipient name, reason withdrawals are blocked or None).

    Organization campaigns pay the number declared in the approved
    organization verification; everything else pays the owner. Requires
    campaign.organization to be loaded (it is selectin)."""
    organization = campaign.organization if campaign.organization_id else None
    if organization is None:
        return owner.wave_number, owner.full_name, None
    if not organization.is_verified:
        return owner.wave_number, owner.full_name, (
            f"This campaign raises money for {organization.name}. Withdrawals open once the organization is verified "
            f"(current status: {organization.verification_status}). Submit its evidence from Dashboard → KYC → Organizations."
        )
    number = organization.payout_wave_number or owner.wave_number
    name = organization.name if organization.payout_account_holder == "ORGANIZATION" else owner.full_name
    return number, name, None


async def _load_campaign_for_withdrawal(db: AsyncSession, campaign_id: int, user: User) -> Campaign:
    """Campaign + the checks every withdrawal path shares: the user's own KYC,
    permission to manage the campaign, and (for organizations) verification."""
    if user.kyc_status != "APPROVED":
        raise HTTPException(
            status_code=403,
            detail=f"KYC verification required to withdraw funds. Current status: {user.kyc_status}. Please submit and wait for approval."
        )

    result = await db.execute(select(Campaign).where(Campaign.id == campaign_id))
    campaign = result.scalars().first()
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found")

    # The owner, or — for organization campaigns — any of its managers.
    # Platform admins deliberately can't move campaign money.
    if not can_manage_campaign(campaign, user, allow_admin=False):
        raise HTTPException(status_code=403, detail="Only the campaign's managers can withdraw funds")

    # Organization campaigns also need the organization verified — personal
    # KYC proves who the representative is, not that they may hold the
    # organization's money.
    _, _, org_block = resolve_payout_destination(campaign, user)
    if org_block:
        raise HTTPException(status_code=403, detail=org_block)
    return campaign


async def _check_balance(db: AsyncSession, campaign: Campaign, amount: float) -> None:
    # A stored total the donation records don't support (e.g. a donation
    # credited twice) must not be withdrawable — hold it for admin review.
    if not await stored_total_is_backed(db, campaign):
        logger.error(
            "Withdrawal blocked: campaign total exceeds its records",
            extra={"action": "withdrawal_blocked_unbacked_total", "campaign_id": campaign.id, "amount_raised": campaign.amount_raised},
        )
        raise HTTPException(
            status_code=409,
            detail="This campaign's balance is being reviewed by Kambeng before withdrawals can continue. Please contact support.",
        )
    available_balance, _, _ = await get_campaign_withdrawal_summary(db, campaign)
    if amount > available_balance:
        raise HTTPException(
            status_code=400,
            detail=f"Insufficient funds. You only have {floor_dalasi(max(available_balance, 0)):.0f} GMD available."
        )


@router.post("/withdraw")
async def withdraw_funds(
        payout_req: PayoutRequest,
        db: AsyncSession = Depends(get_db),
        current_user: User = Depends(get_current_user) # 👈 Requires login!
    ):
    """Campaigners use this to withdraw funds to their Wave account.

    For an organization with an approval threshold, a withdrawal above it
    becomes a WithdrawalRequest instead (status PENDING_APPROVAL) and no
    money moves until another manager approves it."""
    campaign = await _load_campaign_for_withdrawal(db, payout_req.campaign_id, current_user)
    await _check_balance(db, campaign, payout_req.amount)

    organization = campaign.organization if campaign.organization_id else None
    if organization is not None:
        pending = (await db.execute(
            select(WithdrawalRequest).where(
                WithdrawalRequest.campaign_id == campaign.id,
                WithdrawalRequest.status == WithdrawalRequestStatus.PENDING.value,
            )
        )).scalars().first()
        if pending:
            raise HTTPException(
                status_code=409,
                detail="A withdrawal for this campaign is already waiting for approval. Approve, reject or cancel it first.",
            )

        threshold = organization.approval_threshold
        if threshold is not None and payout_req.amount > threshold:
            request = WithdrawalRequest(
                campaign_id=campaign.id,
                organization_id=organization.id,
                amount=payout_req.amount,
                requested_by_user_id=current_user.id,
            )
            db.add(request)
            await db.commit()
            await db.refresh(request)
            await notify_approvers(db, request, campaign, organization, current_user)
            logger.info(
                "Withdrawal awaiting approval",
                extra={"action": "withdrawal_request_created", "user_id": current_user.id, "campaign_id": campaign.id,
                       "request_id": request.id, "amount": payout_req.amount, "threshold": threshold},
            )
            return {
                "status": "PENDING_APPROVAL",
                "message": f"Withdrawals above {threshold:,.0f} GMD need a second manager of {organization.name} to approve. They've been notified.",
                "request_id": request.id,
                "gross_amount": payout_req.amount,
            }

    return await execute_withdrawal(db, campaign, payout_req.amount, requested_by=current_user)


async def execute_withdrawal(
    db: AsyncSession,
    campaign: Campaign,
    amount: float,
    *,
    requested_by: User,
    approved_by: User | None = None,
) -> dict:
    """Send the payout. Callers have already run _load_campaign_for_withdrawal
    and _check_balance for the requester (and the approver, when there is one)."""
    owner = (await db.execute(select(User).where(User.id == campaign.user_id))).scalars().first() or requested_by
    # Money never goes to whoever clicked: it goes to the organization's
    # verified payout number, or else the campaign owner's own number.
    payee = owner
    if campaign.organization_id and campaign.organization.owner_user_id != owner.id:
        payee = (await db.execute(
            select(User).where(User.id == campaign.organization.owner_user_id)
        )).scalars().first() or owner
    payout_number, payout_name, _ = resolve_payout_destination(campaign, payee)

    # 4. Calculate fee breakdown — check for an active fee waiver first
    # (Founding Campaigns / NGO onboarding / referral reward). See
    # app/services/promotions.py for the priority order (no stacking).
    from app.services.promotions import resolve_withdrawal_fee_waiver

    # Fees are whole dalasi, rounded down (app/services/money.py): with a whole
    # gross in, the net below comes out whole too, and gross == net + fees
    # holds exactly.
    gross_amount = amount
    hexai_fee = withdrawal_fee(gross_amount)
    standard_commission = floor_dalasi(settings.PLATFORM_FIXED_COMMISSION_GMD)

    waiver = await resolve_withdrawal_fee_waiver(db, campaign, owner)
    platform_commission = floor_dalasi(standard_commission * (1 - (waiver.waiver_pct / 100 if waiver.applies else 0.0)))
    fee_waived_amount = round(standard_commission - platform_commission, 2)
    net_amount = gross_amount - hexai_fee - platform_commission

    # Ensure the fees leave something to send (checked before rounding, so a
    # gross smaller than the fees can't reach the whole-dalasi split).
    if net_amount < 1:
        raise HTTPException(
            status_code=400,
            detail=f"Withdrawal amount too small. After {hexai_fee + platform_commission:.0f} GMD in fees you would receive less than 1 GMD. Minimum withdrawal: {hexai_fee + platform_commission + 1:.0f} GMD"
        )

    # 4.5 The payment rail refuses payouts carrying butut precision — a net of
    # 134.06 is rejected where 134.00 settles — so floor the payout to a whole
    # dalasi. A whole gross and whole fees already give a whole net, so this
    # normally changes nothing; it stays as the guarantee. Where it does bite
    # (a legacy fractional balance), the remainder is not lost: the same amount
    # comes off the gross, so it stays in the campaign's available balance
    # (which is computed from net_amount) and goes out with the next withdrawal.
    amount_requested = gross_amount
    net_amount, sub_dalasi_remainder = split_whole_dalasi(net_amount)
    gross_amount = round(gross_amount - sub_dalasi_remainder, 2)

    # 5. Generate Payout Reference
    client_reference = f"PAYOUT-{int(time.time() * 1000)}"

    # 5.5 Format the Phone Number for Wave (+220)
    formatted_mobile = payout_number.strip()
    if not formatted_mobile.startswith("+220"):
        # If they entered 07834351, strip the 0. Otherwise just prepend +220.
        formatted_mobile = f"+220{formatted_mobile.lstrip('0')}"

    # 5.6 Pre-flight: verify the recipient is a registered Wave user before
    # sending, to avoid a failed payout to an unregistered number. Fails
    # open on any gateway/network error — this is a safety net, not a
    # blocker for real money movement — and only hard-blocks on the one
    # unambiguous signal (receive limit reached); a name mismatch alone
    # can be legitimate (nicknames, formatting) so it's logged, not blocked.
    verify_data: dict = {}
    try:
        verification = await hexai_service.verify_payout_recipient(
            mobile=formatted_mobile, name=payout_name, amount=net_amount,
        )
        verify_data = verification.get("data", {})
    except Exception as exc:
        logger.warning(
            "Recipient verification unavailable — proceeding with payout anyway",
            extra={"action": "payout_verify_recipient_failed", "user_id": requested_by.id, "error": str(exc)},
        )

    if verify_data.get("receive_limit_reached"):
        raise HTTPException(status_code=400, detail="This Wave number has reached its receive limit for this amount.")
    if verify_data.get("name_match") is False:
        logger.warning(
            "Payout recipient name mismatch — proceeding anyway",
            extra={"action": "payout_verify_name_mismatch", "user_id": requested_by.id, "gateway_name": verify_data.get("name")},
        )

    # 6. Process Payout with HexAI
    try:
        hexai_response, hexai_net_amount = await hexai_service.initiate_payout(
            requested_amount=net_amount,  # Send the net amount after Kambeng fees
            recipient_mobile=formatted_mobile,
            payout_reference=client_reference,
            recipient_name=payout_name,
        )
    except HexAIGatewayError as e:
        # 4xx from the gateway is a permanent validation failure (e.g.
        # amount_not_whole) — resending the same request cannot succeed, so
        # pass it straight back to the caller instead of masking it as a 500.
        http_status = 400 if 400 <= e.status_code < 500 else 502
        logger.warning(
            "Payout rejected by gateway",
            extra={
                "action": "payout_gateway_rejected",
                "user_id": requested_by.id,
                "client_reference": client_reference,
                "gateway_code": e.code,
                "gateway_status": e.status_code,
            },
        )
        raise HTTPException(status_code=http_status, detail=f"Payout Gateway Error: {e.message}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Payout Gateway Error: {str(e)}")

    # 7. Save payout as PENDING — webhook/poll will mark it SUCCEEDED or FAILED
    new_payout = Payout(
        campaign_id=campaign.id,
        client_reference=client_reference,
        gross_amount=gross_amount,
        hexai_fee=hexai_fee,
        platform_commission=platform_commission,
        net_amount=net_amount,
        amount=net_amount,
        status="PENDING",
        gateway_transaction_id=(hexai_response or {}).get("data", {}).get("transaction_id"),
        recipient_wave_number=formatted_mobile,
        requested_by_user_id=requested_by.id,
        approved_by_user_id=approved_by.id if approved_by else None,
    )
    db.add(new_payout)

    # 8. Record in ledger as PENDING
    ledger_entry = TransactionLedger(
        campaign_id=campaign.id,
        transaction_type=TransactionType.WITHDRAWAL,
        status=TransactionStatus.PENDING,
        gross_amount=gross_amount,
        hexai_fee=hexai_fee,
        platform_commission=platform_commission,
        net_amount=net_amount,
        external_reference=client_reference,
        description=f"Withdrawal to {formatted_mobile}",
        created_by_user_id=requested_by.id,
        confirmed_at=None,
    )
    db.add(ledger_entry)
    await db.flush()

    if waiver.applies:
        from app.services.promotions import record_withdrawal_waiver_application

        await record_withdrawal_waiver_application(
            db,
            result=waiver,
            campaign=campaign,
            owner=owner,
            payout=new_payout,
            fee_waived_amount=fee_waived_amount,
        )

    await db.commit()
    logger.info(
        "Withdrawal initiated",
        extra={
            "action": "withdraw_funds",
            "user_id": requested_by.id,
            "email": requested_by.email,
            "campaign_id": campaign.id,
            "gross_amount": gross_amount,
            "net_amount": net_amount,
            "payout_id": new_payout.id,
            "client_reference": client_reference,
            "promo_fee_waived": fee_waived_amount,
        },
    )

    # 9. Send initiation email (fire-and-forget)
    try:
        dashboard_link = f"{settings.FRONTEND_URL.rstrip('/')}/dashboard/my-campaigns/{campaign.id}/withdrawals"
        send_email(
            requested_by.email,
            f"Withdrawal of {gross_amount:,.0f} GMD initiated — {campaign.title}",
            render_withdrawal_initiated_email(
                full_name=requested_by.full_name or requested_by.email,
                campaign_title=campaign.title,
                gross_amount=gross_amount,
                hexai_fee=hexai_fee,
                platform_fee=platform_commission,
                net_amount=net_amount,
                wave_number=formatted_mobile,
                reference=client_reference,
            ),
        )
    except Exception:
        pass

    return {
        "message": "Withdrawal initiated. Funds are on their way to your Wave account.",
        "client_reference": client_reference,
        "amount_requested": amount_requested,
        "gross_amount": gross_amount,
        "hexai_fee": hexai_fee,
        "platform_commission": platform_commission,
        "promo_fee_waived": fee_waived_amount,
        # Kept in the campaign balance because payouts must be whole dalasi.
        "sub_dalasi_carried_forward": sub_dalasi_remainder,
        "net_received": net_amount,
        "wave_number": formatted_mobile,
        "status": "PENDING",
    }


async def notify_approvers(
    db: AsyncSession, request: WithdrawalRequest, campaign: Campaign, organization, requester: User,
) -> None:
    """Email every other manager that a withdrawal is waiting for them."""
    approver_ids = organization.active_manager_ids() - {requester.id}
    if not approver_ids:
        return
    users = (await db.execute(select(User).where(User.id.in_(approver_ids)))).scalars().all()
    link = f"{settings.FRONTEND_URL.rstrip('/')}/dashboard/my-campaigns/{campaign.id}/withdrawals"
    for user in users:
        if not user.email:
            continue
        try:
            send_email(
                user.email,
                f"Approval needed: {request.amount:,.0f} GMD from {campaign.title}",
                render_withdrawal_approval_needed_email(
                    full_name=user.full_name or user.email,
                    requester_name=requester.full_name or requester.email,
                    organization_name=organization.name,
                    campaign_title=campaign.title,
                    amount=request.amount,
                    review_link=link,
                ),
            )
        except Exception:
            logger.exception("Failed to send withdrawal approval email", extra={"request_id": request.id, "user_id": user.id})


def _request_read(request: WithdrawalRequest, viewer: User, organization) -> WithdrawalRequestRead:
    pending = request.status == WithdrawalRequestStatus.PENDING.value
    is_manager = viewer.id in organization.active_manager_ids()
    return WithdrawalRequestRead(
        id=request.id,
        campaign_id=request.campaign_id,
        amount=request.amount,
        status=request.status,
        requested_by_user_id=request.requested_by_user_id,
        requested_by_name=request.requested_by.full_name if request.requested_by else None,
        decided_by_name=request.decided_by.full_name if request.decided_by else None,
        decided_at=request.decided_at,
        note=request.note,
        payout_id=request.payout_id,
        created_at=request.created_at,
        can_approve=pending and is_manager and viewer.id != request.requested_by_user_id,
        can_cancel=pending and viewer.id == request.requested_by_user_id,
    )


async def _load_request(db: AsyncSession, request_id: int) -> WithdrawalRequest:
    request = (await db.execute(
        select(WithdrawalRequest).where(WithdrawalRequest.id == request_id).execution_options(populate_existing=True)
    )).scalars().first()
    if not request:
        raise HTTPException(status_code=404, detail="Withdrawal request not found")
    return request


async def _claim_pending(db: AsyncSession, request: WithdrawalRequest, new_status: str, user: User, note: str | None = None) -> None:
    """Move PENDING -> new_status atomically, so two managers acting at once
    can't both approve (and pay out) the same request."""
    result = await db.execute(
        sa_update(WithdrawalRequest)
        .where(WithdrawalRequest.id == request.id, WithdrawalRequest.status == WithdrawalRequestStatus.PENDING.value)
        .values(status=new_status, decided_by_user_id=user.id, decided_at=datetime.now(UTC), note=note)
    )
    if result.rowcount != 1:
        await db.rollback()
        raise HTTPException(status_code=409, detail="This request has already been decided.")
    await db.commit()
    await db.refresh(request)


@router.get("/withdrawal-requests", response_model=list[WithdrawalRequestRead])
async def list_withdrawal_requests(
    campaign_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    campaign = (await db.execute(select(Campaign).where(Campaign.id == campaign_id))).scalars().first()
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found")
    if not can_manage_campaign(campaign, current_user, allow_admin=False):
        raise HTTPException(status_code=403, detail="Only the campaign's managers can view withdrawal requests")
    if not campaign.organization_id:
        return []
    requests = (await db.execute(
        select(WithdrawalRequest)
        .where(WithdrawalRequest.campaign_id == campaign.id)
        .order_by(WithdrawalRequest.created_at.desc())
        .limit(50)
    )).scalars().all()
    return [_request_read(r, current_user, campaign.organization) for r in requests]


@router.post("/withdrawal-requests/{request_id}/approve")
async def approve_withdrawal_request(
    request_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """A second manager approves; the payout is sent immediately."""
    request = await _load_request(db, request_id)
    if request.status != WithdrawalRequestStatus.PENDING.value:
        raise HTTPException(status_code=409, detail="This request has already been decided.")
    if request.requested_by_user_id == current_user.id:
        raise HTTPException(status_code=403, detail="A different manager has to approve your withdrawal.")

    # The approver passes every check the requester did: own KYC, manager of
    # this organization, organization still verified.
    campaign = await _load_campaign_for_withdrawal(db, request.campaign_id, current_user)
    organization = campaign.organization
    if request.requested_by_user_id not in organization.active_manager_ids():
        raise HTTPException(status_code=409, detail="The person who asked for this withdrawal is no longer a manager. Reject it instead.")
    await _check_balance(db, campaign, request.amount)

    requester = (await db.execute(select(User).where(User.id == request.requested_by_user_id))).scalars().first()
    await _claim_pending(db, request, WithdrawalRequestStatus.APPROVED.value, current_user)
    try:
        result = await execute_withdrawal(db, campaign, request.amount, requested_by=requester, approved_by=current_user)
    except HTTPException as exc:
        await db.rollback()
        request.status = WithdrawalRequestStatus.FAILED.value
        request.note = str(exc.detail)[:500]
        await db.commit()
        raise

    payout = (await db.execute(select(Payout).where(Payout.client_reference == result["client_reference"]))).scalars().first()
    request.payout_id = payout.id if payout else None
    await db.commit()
    logger.info(
        "Withdrawal request approved",
        extra={"action": "withdrawal_request_approved", "request_id": request.id, "approver_id": current_user.id,
               "requester_id": request.requested_by_user_id, "campaign_id": campaign.id},
    )
    return {**result, "request_id": request.id, "approved_by": current_user.full_name}


@router.post("/withdrawal-requests/{request_id}/reject", response_model=WithdrawalRequestRead)
async def reject_withdrawal_request(
    request_id: int,
    body: WithdrawalRequestDecision,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    request = await _load_request(db, request_id)
    campaign = (await db.execute(select(Campaign).where(Campaign.id == request.campaign_id))).scalars().first()
    if request.requested_by_user_id == current_user.id:
        raise HTTPException(status_code=403, detail="Cancel your own request instead of rejecting it.")
    if not can_manage_campaign(campaign, current_user, allow_admin=False):
        raise HTTPException(status_code=403, detail="Only the organization's managers can reject withdrawals")
    await _claim_pending(db, request, WithdrawalRequestStatus.REJECTED.value, current_user, note=(body.note or "").strip() or None)

    requester = request.requested_by
    if requester and requester.email:
        try:
            send_email(
                requester.email,
                f"Withdrawal not approved — {campaign.title}",
                f"<p>{current_user.full_name or 'Another manager'} didn't approve your withdrawal of "
                f"{request.amount:,.0f} GMD from <strong>{campaign.title}</strong>.</p>"
                + (f"<p>Reason: {request.note}</p>" if request.note else ""),
            )
        except Exception:
            logger.exception("Failed to send withdrawal rejection email", extra={"request_id": request.id})
    return _request_read(request, current_user, campaign.organization)


@router.post("/withdrawal-requests/{request_id}/cancel", response_model=WithdrawalRequestRead)
async def cancel_withdrawal_request(
    request_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    request = await _load_request(db, request_id)
    if request.requested_by_user_id != current_user.id:
        raise HTTPException(status_code=403, detail="Only the person who asked can cancel a withdrawal request")
    await _claim_pending(db, request, WithdrawalRequestStatus.CANCELLED.value, current_user)
    campaign = (await db.execute(select(Campaign).where(Campaign.id == request.campaign_id))).scalars().first()
    return _request_read(request, current_user, campaign.organization)


HEXAI_POLL_SECONDS = 15
_asked_hexai_at: dict[str, float] = {}


def _may_ask_hexai(client_reference: str) -> bool:
    now = time.monotonic()
    for reference in [r for r, asked in _asked_hexai_at.items() if now - asked >= HEXAI_POLL_SECONDS]:
        del _asked_hexai_at[reference]
    if client_reference in _asked_hexai_at:
        return False
    _asked_hexai_at[client_reference] = now
    return True


@router.get("/donations/{client_reference}/status")
async def get_donation_status(
    client_reference: str,
    db: AsyncSession = Depends(get_db),
):
    """
    Public endpoint — lets the payment success page check donation state.

    If the donation is not paid yet, this also queries HexAI directly
    and reconciles immediately if HexAI considers it terminal (SUCCEEDED
    or FAILED). This is the fallback for when the webhook is delayed or
    was never delivered.

    The page asks every few seconds. HexAI is asked at most once in
    HEXAI_POLL_SECONDS for each donation, to stay within its request limit.
    """
    from app.services.payment_reconciliation import (
        reconcile_donation_status,
        DonationNotFoundError,
        DonationTransitionConflictError,
    )

    result = await db.execute(select(Donation).where(Donation.client_reference == client_reference))
    donation = result.scalars().first()
    if not donation:
        raise HTTPException(status_code=404, detail="Donation not found")

    # Not paid yet as far as we know: ask HexAI for the real status and
    # reconcile on the spot. FAILED too, because the donor may have tried again.
    if can_still_be_paid(donation) and _may_ask_hexai(client_reference):
        try:
            outcome = await payment_outcome(donation)
            if outcome == "REFUNDED":
                await refund_donation(db, client_reference=client_reference)
                await db.refresh(donation)
            elif outcome is not None and outcome != donation.status:
                await reconcile_donation_status(
                    db,
                    client_reference=client_reference,
                    target_status=outcome,
                    source="WEBHOOK",
                    reason="hexai_poll_confirmed" if outcome == "SUCCEEDED" else "hexai_poll_failed",
                    gateway_confirmed=True,
                )
                await db.refresh(donation)

            logger.info(
                "HexAI poll completed",
                extra={
                    "action": "hexai_poll",
                    "client_reference": client_reference,
                    "hexai_status": outcome,
                    "donation_status": donation.status,
                },
            )
        except DonationNotFoundError:
            pass  # edge case; leave donation as PENDING
        except DonationTransitionConflictError:
            pass  # already terminal — refresh to pick it up
        except PaymentMismatchError as exc:
            logger.error(
                "Payment does not match its donation",
                extra={"action": "donation_payment_mismatch", "client_reference": client_reference, "reason": str(exc)},
            )
        except Exception as exc:
            # HexAI unreachable — log and fall through; return current DB state
            logger.warning(
                "HexAI poll failed",
                extra={"action": "hexai_poll_error", "client_reference": client_reference, "error": str(exc)},
            )

    campaign_result = await db.execute(select(Campaign).where(Campaign.id == donation.campaign_id))
    campaign = campaign_result.scalars().first()

    return {
        "client_reference": client_reference,
        "status": donation.status,
        "amount": donation.amount,
        "campaign_id": donation.campaign_id,
        "campaign_slug": campaign.slug if campaign else None,
        "campaign_title": campaign.title if campaign else None,
    }


@router.get("/withdraw/status/{client_reference}")
async def get_payout_status(
    client_reference: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Check withdrawal status. If still PENDING, polls HexAI directly and
    reconciles + sends email if the payout has reached a terminal state.
    """
    result = await db.execute(select(Payout).where(Payout.client_reference == client_reference))
    payout = result.scalars().first()
    if not payout:
        raise HTTPException(status_code=404, detail="Payout not found")

    # Ownership check — only the campaign owner can query their payout
    if payout.campaign_id:
        campaign_result = await db.execute(select(Campaign).where(Campaign.id == payout.campaign_id))
        campaign = campaign_result.scalars().first()
        if campaign and not can_manage_campaign(campaign, current_user, allow_admin=False):
            raise HTTPException(status_code=403, detail="Not authorised to view this payout")
    else:
        campaign = None

    if payout.status == "PENDING" and payout.gateway_transaction_id:
        try:
            hexai_data = await hexai_service.get_payout_status(payout.gateway_transaction_id)
            hexai_status = (
                (hexai_data or {}).get("data", {}).get("status")
                or (hexai_data or {}).get("status")
                or ""
            )

            # Shared transition: updates payout + ledger, notifies the owner
            new_status = normalize_gateway_status(hexai_status)
            if new_status:
                await apply_payout_status(db, payout, new_status, source="POLL")
                logger.info(
                    "Payout poll reconciled",
                    extra={
                        "action": "payout_poll",
                        "client_reference": client_reference,
                        "hexai_status": hexai_status,
                        "new_status": new_status,
                    },
                )
        except Exception as exc:
            logger.warning(
                "Payout poll failed",
                extra={"action": "payout_poll_error", "client_reference": client_reference, "error": str(exc)},
            )

    return {
        "client_reference": client_reference,
        "status": payout.status,
        "gross_amount": payout.gross_amount,
        "net_amount": payout.net_amount,
        "hexai_fee": payout.hexai_fee,
        "platform_commission": payout.platform_commission,
        "campaign_id": payout.campaign_id,
        "campaign_title": campaign.title if campaign else None,
    }


@router.get("/withdraw/summary/{campaign_id}", response_model=CampaignWithdrawalSummaryResponse)
async def get_withdrawal_summary(
    campaign_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Campaign).where(Campaign.id == campaign_id))
    campaign = result.scalars().first()

    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found")

    if not can_manage_campaign(campaign, current_user, allow_admin=False):
        raise HTTPException(status_code=403, detail="Only the campaign's managers can view withdrawal history")

    available_balance, total_withdrawn, payouts = await get_campaign_withdrawal_summary(db, campaign)
    payout_number, _, org_block = resolve_payout_destination(campaign, current_user)
    spending = await spending_summary(db, campaign.id)

    return CampaignWithdrawalSummaryResponse(
        campaign_id=campaign.id,
        campaign_title=campaign.title,
        payout_wave_number=payout_number,
        organization_name=campaign.organization.name if campaign.organization_id else None,
        organization_verification_status=campaign.organization.verification_status if campaign.organization_id else None,
        withdrawal_blocked_reason=org_block,
        approval_threshold=campaign.organization.approval_threshold if campaign.organization_id else None,
        spent_accounted_for=spending["accounted_for"],
        spent_unaccounted=spending["unaccounted"],
        amount_raised=campaign.amount_raised,
        total_withdrawn=total_withdrawn,
        available_balance=available_balance,
        withdrawal_history=[
            WithdrawalHistoryItem(
                id=payout.id,
                client_reference=payout.client_reference,
                gross_amount=payout.gross_amount or 0.0,
                hexai_fee=payout.hexai_fee or 0.0,
                platform_commission=payout.platform_commission or 0.0,
                net_amount=payout.net_amount or payout.amount or 0.0,
                status=payout.status,
                created_at=payout.created_at,
            )
            for payout in payouts
        ],
    )


@router.get("/donations/me")
async def list_my_donations(
    skip: int = 0,
    limit: int = 50,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The logged-in user's giving history (donations made while signed in)."""
    result = await db.execute(
        select(Donation, Campaign)
        .join(Campaign, Donation.campaign_id == Campaign.id)
        .where(Donation.user_id == current_user.id)
        .order_by(Donation.created_at.desc())
        .offset(skip)
        .limit(limit)
    )
    rows = result.all()
    return [
        {
            "id": donation.id,
            "client_reference": donation.client_reference,
            "amount": donation.amount,
            "status": donation.status,
            "message": donation.message,
            "created_at": donation.created_at.isoformat() if donation.created_at else None,
            "campaign_id": campaign.id,
            "campaign_title": campaign.title,
            "campaign_slug": campaign.slug,
        }
        for donation, campaign in rows
    ]


# ===== Recurring Donation Endpoints =====

def calculate_next_charge_date(anchor_date: date, frequency: str) -> date:
    """Calculate the next charge date based on anchor date and frequency."""
    today = date.today()
    current_iteration = anchor_date
    
    if frequency == "WEEKLY":
        delta = timedelta(weeks=1)
    elif frequency == "QUARTERLY":
        delta = timedelta(days=91)  # Approximately 3 months
    elif frequency == "ANNUAL":
        delta = timedelta(days=365)
    else:  # MONTHLY (default)
        # Calculate month difference
        if anchor_date.month == 12:
            next_date = anchor_date.replace(year=anchor_date.year + 1, month=1)
        else:
            next_date = anchor_date.replace(month=anchor_date.month + 1)
        # Handle day overflow (e.g., Jan 31 -> Feb 28)
        if next_date.day != anchor_date.day:
            next_date = next_date.replace(day=1) - timedelta(days=1)
        return next_date if next_date > today else calculate_next_charge_date(next_date, frequency)
    
    # For non-monthly frequencies
    while current_iteration <= today:
        current_iteration += delta
    return current_iteration


@router.post("/donations/recurring", response_model=RecurringDonationRead)
async def create_recurring_donation(
    payload: RecurringDonationCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Create a new recurring donation for a campaign."""
    
    # 1. Verify campaign exists and is active
    result = await db.execute(select(Campaign).where(Campaign.id == payload.campaign_id))
    campaign = result.scalars().first()
    
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found")
    if campaign.status != CampaignStatus.ACTIVE:
        raise HTTPException(status_code=400, detail="This campaign is not accepting donations")
    
    # 2. Set anchor date (default to today)
    anchor_date = payload.anchor_date or date.today()
    
    # 3. Calculate next charge date
    next_charge_date = calculate_next_charge_date(anchor_date, payload.frequency.value)
    
    # 4. Create recurring donation record
    recurring_donation = RecurringDonation(
        user_id=current_user.id,
        campaign_id=payload.campaign_id,
        amount=payload.amount,
        frequency=payload.frequency.value,
        anchor_date=anchor_date,
        next_charge_date=next_charge_date,
        is_active=True,
    )
    db.add(recurring_donation)
    await db.commit()
    await db.refresh(recurring_donation)

    send_email(
        current_user.email,
        f"Recurring donation set up for {campaign.title}",
        render_recurring_donation_confirmation_email(
            current_user.full_name or "there",
            campaign.title,
            recurring_donation.amount,
            recurring_donation.frequency,
            recurring_donation.next_charge_date.isoformat(),
        ),
    )
    
    logger.info(
        "Recurring donation created",
        extra={
            "action": "create_recurring_donation",
            "user_id": current_user.id,
            "campaign_id": payload.campaign_id,
            "amount": payload.amount,
            "frequency": payload.frequency.value,
            "recurring_donation_id": recurring_donation.id,
        },
    )
    
    return recurring_donation


@router.get("/donations/recurring", response_model=RecurringDonationListResponse)
async def list_recurring_donations(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """List all recurring donations for the current user."""
    
    result = await db.execute(
        select(RecurringDonation).where(RecurringDonation.user_id == current_user.id)
    )
    recurring_donations = result.scalars().all()
    
    return RecurringDonationListResponse(
        total=len(recurring_donations),
        recurring_donations=recurring_donations,
    )


@router.patch("/donations/recurring/{recurring_donation_id}", response_model=RecurringDonationRead)
async def update_recurring_donation(
    recurring_donation_id: int,
    payload: RecurringDonationUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Update an existing recurring donation (amount, frequency, or pause status)."""
    
    result = await db.execute(
        select(RecurringDonation).where(
            RecurringDonation.id == recurring_donation_id,
            RecurringDonation.user_id == current_user.id,
        )
    )
    recurring_donation = result.scalars().first()
    
    if not recurring_donation:
        raise HTTPException(status_code=404, detail="Recurring donation not found")
    
    # Update fields if provided
    if payload.amount is not None:
        recurring_donation.amount = payload.amount
    
    if payload.frequency is not None:
        recurring_donation.frequency = payload.frequency.value
        # Recalculate next charge date with new frequency
        recurring_donation.next_charge_date = calculate_next_charge_date(
            recurring_donation.anchor_date, payload.frequency.value
        )
    
    if payload.is_active is not None:
        recurring_donation.is_active = payload.is_active
        if not payload.is_active and recurring_donation.paused_at is None:
            recurring_donation.paused_at = datetime.now(UTC)
    
    recurring_donation.updated_at = datetime.now(UTC)
    await db.commit()
    await db.refresh(recurring_donation)
    
    logger.info(
        "Recurring donation updated",
        extra={
            "action": "update_recurring_donation",
            "user_id": current_user.id,
            "recurring_donation_id": recurring_donation_id,
            "updates": {
                "amount": payload.amount,
                "frequency": payload.frequency.value if payload.frequency else None,
                "is_active": payload.is_active,
            },
        },
    )
    
    return recurring_donation


@router.delete("/donations/recurring/{recurring_donation_id}")
async def cancel_recurring_donation(
    recurring_donation_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Cancel a recurring donation."""
    
    result = await db.execute(
        select(RecurringDonation).where(
            RecurringDonation.id == recurring_donation_id,
            RecurringDonation.user_id == current_user.id,
        )
    )
    recurring_donation = result.scalars().first()
    
    if not recurring_donation:
        raise HTTPException(status_code=404, detail="Recurring donation not found")
    
    recurring_donation.is_active = False
    recurring_donation.cancelled_at = datetime.now(UTC)
    recurring_donation.cancellation_reason = "User requested cancellation"
    await db.commit()
    
    logger.info(
        "Recurring donation cancelled",
        extra={
            "action": "cancel_recurring_donation",
            "user_id": current_user.id,
            "recurring_donation_id": recurring_donation_id,
        },
    )
    
    return {"message": "Recurring donation cancelled successfully"}