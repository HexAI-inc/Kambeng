"""Card donations settle at 6%, and money enters the system in whole dalasi.

All gateway fees come off when a donation is collected: 6% by card, 2% by
Wave. A withdrawal only pays Kambeng's flat D10.
"""

import pytest
from sqlalchemy.future import select

import app.api.routes.payments as payments_router
from app.api.routes.auth import get_current_user
from app.core.config import settings
from app.models.campaign import Campaign, CampaignMode
from app.models.donation import Donation
from app.models.ledger import TransactionLedger, TransactionStatus, TransactionType
from app.models.user import User
from app.services.campaign_audit import build_campaign_audit
from app.services.payment_reconciliation import reconcile_donation_status


async def _seed(db_session, *, provider: str, amount: float, reference: str):
    user = User(
        full_name="Card Donor Owner",
        email=f"{reference.lower()}@example.com",
        wave_number=f"+2207{reference[-6:]}",
        password_hash="x",
        kyc_status="APPROVED",
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)

    campaign = Campaign(
        user_id=user.id,
        title="Card Fee Test",
        slug=f"card-fee-{reference.lower()}",
        description="",
        mode=CampaignMode.ONGOING,
        amount_raised=0.0,
    )
    db_session.add(campaign)
    await db_session.commit()
    await db_session.refresh(campaign)

    donation = Donation(
        campaign_id=campaign.id,
        client_reference=reference,
        amount=amount,
        status="PENDING",
        provider=provider,
    )
    ledger = TransactionLedger(
        campaign_id=campaign.id,
        transaction_type=TransactionType.DONATION,
        status=TransactionStatus.PENDING,
        gross_amount=amount,
        hexai_fee=0.0,
        platform_commission=0.0,
        net_amount=amount,
        external_reference=reference,
        description="Donation initiated",
    )
    db_session.add_all([donation, ledger])
    await db_session.commit()
    return campaign


@pytest.mark.asyncio
async def test_card_donation_records_six_percent(db_session):
    campaign = await _seed(db_session, provider="waychit_card", amount=1000.0, reference="DON-CARD-1")

    await reconcile_donation_status(
        db_session, client_reference="DON-CARD-1", target_status="SUCCEEDED", source="WEBHOOK",
    )

    ledger = (
        await db_session.execute(
            select(TransactionLedger).where(TransactionLedger.external_reference == "DON-CARD-1")
        )
    ).scalars().first()
    assert ledger.hexai_fee == 60.0
    assert ledger.net_amount == 940.0

    donation = (
        await db_session.execute(select(Donation).where(Donation.client_reference == "DON-CARD-1"))
    ).scalars().first()
    assert donation.collection_fee == 60.0

    await db_session.refresh(campaign)
    assert campaign.amount_raised == 940.0


def _fake_gateway(monkeypatch) -> dict:
    sent: dict = {}

    async def fake_initiate_payout(requested_amount, recipient_mobile, payout_reference, recipient_name):
        sent["amount"] = requested_amount
        return {"data": {"transaction_id": "FAKE-TX"}}, requested_amount

    async def fake_verify_recipient(**kwargs):
        return {"data": {"name_match": True, "receive_limit_reached": False}}

    monkeypatch.setattr(payments_router.hexai_service, "initiate_payout", fake_initiate_payout)
    monkeypatch.setattr(payments_router.hexai_service, "verify_payout_recipient", fake_verify_recipient)
    return sent


async def _withdraw(async_client, db_session, campaign, amount):
    from app.main import app as fastapi_app

    owner = await db_session.get(User, campaign.user_id)

    async def _get_user_override():
        return owner

    fastapi_app.dependency_overrides[get_current_user] = _get_user_override
    try:
        return await async_client.post("/api/payments/withdraw", json={"campaign_id": campaign.id, "amount": amount})
    finally:
        fastapi_app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider, credited, received", [("waychit_card", 1880.0, 1870.0), ("wave", 1960.0, 1950.0)])
async def test_a_d2000_donation_from_payment_to_withdrawal(async_client, db_session, monkeypatch, provider, credited, received):
    campaign = await _seed(db_session, provider=provider, amount=2000.0, reference="DON-WHOLE-1")
    await reconcile_donation_status(
        db_session, client_reference="DON-WHOLE-1", target_status="SUCCEEDED", source="WEBHOOK",
    )
    await db_session.refresh(campaign)
    assert campaign.amount_raised == credited

    sent = _fake_gateway(monkeypatch)
    emails: list[str] = []
    monkeypatch.setattr(payments_router, "send_email", lambda to, subject, html, *a, **k: emails.append(html))
    resp = await _withdraw(async_client, db_session, campaign, credited)

    assert resp.status_code == 200, resp.text
    assert sent["amount"] == received
    assert resp.json()["hexai_fee"] == 0.0
    assert resp.json()["platform_commission"] == 10.0
    assert "Platform 10 GMD" in emails[0]
    assert "HexAI 0 GMD" not in emails[0]


@pytest.mark.asyncio
async def test_a_past_card_donation_keeps_its_fee(async_client, db_session, monkeypatch):
    """A D2,000 card donation credited at 6% stays at D1,880 when the rate goes
    up: the audit finds nothing wrong with it and the whole balance can be withdrawn."""
    monkeypatch.setattr(settings, "HEXAI_CARD_COLLECTION_FEE_PERCENT", 0.07)
    campaign = await _seed(db_session, provider="waychit_card", amount=2000.0, reference="DON-PAST-1")
    donation = (
        await db_session.execute(select(Donation).where(Donation.client_reference == "DON-PAST-1"))
    ).scalars().first()
    donation.status = "SUCCEEDED"
    campaign.amount_raised = 1880.0
    await db_session.commit()

    report = await build_campaign_audit(db_session, include_matched=True)
    assert report["campaigns"][0]["expected"] == 1880.0
    assert report["campaigns"][0]["issues"] == []

    sent = _fake_gateway(monkeypatch)
    resp = await _withdraw(async_client, db_session, campaign, 1880.0)
    assert resp.status_code == 200, resp.text
    assert sent["amount"] == 1870.0


@pytest.mark.asyncio
async def test_a_later_rate_change_leaves_credited_donations_alone(db_session, monkeypatch):
    campaign = await _seed(db_session, provider="waychit_card", amount=2000.0, reference="DON-RATE-1")
    await reconcile_donation_status(
        db_session, client_reference="DON-RATE-1", target_status="SUCCEEDED", source="WEBHOOK",
    )
    monkeypatch.setattr(settings, "HEXAI_CARD_COLLECTION_FEE_PERCENT", 0.09)

    report = await build_campaign_audit(db_session, include_matched=True)
    assert report["campaigns"][0]["campaign_id"] == campaign.id
    assert report["campaigns"][0]["expected"] == 1880.0
    assert report["campaigns"][0]["issues"] == []


@pytest.mark.asyncio
async def test_wave_donation_still_records_two_percent(db_session):
    campaign = await _seed(db_session, provider="wave", amount=1000.0, reference="DON-WAVE-1")

    await reconcile_donation_status(
        db_session, client_reference="DON-WAVE-1", target_status="SUCCEEDED", source="WEBHOOK",
    )

    ledger = (
        await db_session.execute(
            select(TransactionLedger).where(TransactionLedger.external_reference == "DON-WAVE-1")
        )
    ).scalars().first()
    assert ledger.hexai_fee == 20.0
    assert ledger.net_amount == 980.0

    await db_session.refresh(campaign)
    assert campaign.amount_raised == 980.0


@pytest.mark.asyncio
async def test_fee_and_credit_stay_whole_dalasi(db_session):
    """6% of 25 is 1.50: the fee rounds down to 1, so the campaign keeps 24 and
    the platform absorbs the 50 bututs Waychit really took."""
    campaign = await _seed(db_session, provider="waychit_card", amount=25.0, reference="DON-CARD-2")

    await reconcile_donation_status(
        db_session, client_reference="DON-CARD-2", target_status="SUCCEEDED", source="WEBHOOK",
    )

    ledger = (
        await db_session.execute(
            select(TransactionLedger).where(TransactionLedger.external_reference == "DON-CARD-2")
        )
    ).scalars().first()
    assert ledger.hexai_fee == 1.0
    assert ledger.net_amount == 24.0

    await db_session.refresh(campaign)
    assert campaign.amount_raised == 24.0


@pytest.mark.asyncio
async def test_fractional_donation_amount_is_rejected(async_client, db_session):
    """Money enters the system in whole dalasi — the API says so plainly."""
    user = User(
        full_name="Fraction Donor",
        email="fraction@example.com",
        wave_number="+2207000123",
        password_hash="x",
        kyc_status="APPROVED",
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)

    campaign = Campaign(
        user_id=user.id, title="Fraction", slug="fraction", description="",
        mode=CampaignMode.ONGOING, amount_raised=0.0,
    )
    db_session.add(campaign)
    await db_session.commit()
    await db_session.refresh(campaign)

    resp = await async_client.post(
        "/api/payments/donate",
        json={"campaign_id": campaign.id, "amount": 134.06, "donor_name": "Fraction"},
    )
    assert resp.status_code == 422, resp.text
    assert "whole number of dalasi" in resp.text


@pytest.mark.asyncio
async def test_donation_below_the_minimum_is_rejected(async_client, db_session, monkeypatch):
    """Below D10 the rail's cut and the per-transaction overhead swallow the
    gift, so the API declines it instead of banking it."""
    user = User(
        full_name="Small Donor",
        email="small@example.com",
        wave_number="+2207000124",
        password_hash="x",
        kyc_status="APPROVED",
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)

    campaign = Campaign(
        user_id=user.id, title="Small", slug="small", description="",
        mode=CampaignMode.ONGOING, amount_raised=0.0,
    )
    db_session.add(campaign)
    await db_session.commit()
    await db_session.refresh(campaign)

    resp = await async_client.post(
        "/api/payments/donate",
        json={"campaign_id": campaign.id, "amount": 9, "donor_name": "Small"},
    )
    assert resp.status_code == 422, resp.text
    assert "smallest donation" in resp.text

    # D10 exactly is fine — the boundary is inclusive.
    import app.api.routes.payments as payments_router

    async def fake_initiate_donation(**kwargs):
        return {"data": {"transaction_id": "FAKE-TX", "redirect_url": "https://example.test/pay"}}

    monkeypatch.setattr(payments_router.hexai_service, "initiate_donation", fake_initiate_donation)

    ok = await async_client.post(
        "/api/payments/donate",
        json={"campaign_id": campaign.id, "amount": 10, "donor_name": "Small"},
    )
    assert ok.status_code == 200, ok.text
