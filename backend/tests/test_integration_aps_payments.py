import pytest
from sqlalchemy.future import select

from app.models.campaign import Campaign, CampaignMode, CampaignStatus
from app.models.donation import Donation
from app.models.user import User
from app.services.admin_overview import campaign_overview
from app.services.payment_reconciliation import reconcile_donation_status
import app.api.routes.payments as payments_router


async def _seed_campaign(db_session, *, slug="aps-camp"):
    owner = User(full_name="APS Owner", email=f"owner-{slug}@example.com", wave_number=f"+22071{abs(hash(slug)) % 100000:05d}", password_hash="x")
    db_session.add(owner)
    await db_session.commit()
    await db_session.refresh(owner)

    campaign = Campaign(user_id=owner.id, title=f"Camp {slug}", slug=slug, description="d", mode=CampaignMode.ONGOING, status=CampaignStatus.ACTIVE)
    db_session.add(campaign)
    await db_session.commit()
    await db_session.refresh(campaign)
    return campaign


async def _aps_donation(db_session, campaign, reference, *, status, amount=50.0):
    """A row as the APS flow left it before APS was removed."""
    donation = Donation(
        campaign_id=campaign.id, client_reference=reference, amount=amount, status=status,
        provider="aps", gateway_transaction_id="txn-old", gateway_request_token="rt_old",
    )
    db_session.add(donation)
    await db_session.commit()
    return donation


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [{}, {"customer_mobile": "7123456"}])
async def test_a_new_aps_donation_is_refused(async_client, db_session, monkeypatch, extra):
    campaign = await _seed_campaign(db_session, slug="aps-refused")

    async def gateway_must_not_be_called(**kwargs):
        raise AssertionError("the gateway was called")

    monkeypatch.setattr(payments_router.hexai_service, "initiate_donation", gateway_must_not_be_called)

    resp = await async_client.post(
        "/api/payments/donate",
        json={"campaign_id": campaign.id, "amount": 50.0, "provider": "aps", **extra},
    )
    assert resp.status_code == 400
    # A plain string: the quick pay page shows `detail` to the donor as it is.
    assert resp.json()["detail"] == "APS payments are no longer available. Please donate with Wave or card."
    assert (await db_session.execute(select(Donation))).scalars().all() == []


@pytest.mark.asyncio
async def test_the_aps_confirm_step_is_gone(async_client, db_session):
    campaign = await _seed_campaign(db_session, slug="aps-open")
    donation = await _aps_donation(db_session, campaign, "DON-APSOPEN", status="PENDING")

    resp = await async_client.post("/api/payments/aps/confirm", json={"client_reference": "DON-APSOPEN", "otp": "123456"})
    assert resp.status_code == 404

    await db_session.refresh(donation)
    assert donation.status == "PENDING"


@pytest.mark.asyncio
async def test_old_aps_donations_still_show_and_count(db_session):
    campaign = await _seed_campaign(db_session, slug="aps-history")
    campaign.amount_raised = 490.0
    await _aps_donation(db_session, campaign, "DON-APSOLD", amount=500.0, status="SUCCEEDED")
    await _aps_donation(db_session, campaign, "DON-APSUNPAID", amount=400.0, status="PENDING")

    overview = await campaign_overview(db_session, campaign.id)
    stats = overview["donation_stats"]
    assert [d["provider"] for d in overview["donations"]] == ["aps", "aps"]
    assert stats["gross"] == 500.0
    assert stats["net"] == 490.0  # still the 2% it was charged
    assert stats["by_provider"] == [{"provider": "aps", "count": 1, "gross": 500.0}]
    assert overview["money"]["issues"] == []


@pytest.mark.asyncio
async def test_an_old_aps_donation_can_still_be_settled(db_session):
    """The gateway's word on a donation started before the removal still
    counts, whichever way it arrives."""
    campaign = await _seed_campaign(db_session, slug="aps-late")
    await _aps_donation(db_session, campaign, "DON-APSLATE", amount=500.0, status="PENDING")

    await reconcile_donation_status(
        db_session, client_reference="DON-APSLATE", target_status="SUCCEEDED", source="WEBHOOK",
    )
    await db_session.refresh(campaign)
    assert campaign.amount_raised == 490.0


@pytest.mark.asyncio
async def test_waychit_card_donate_without_email_is_rejected(async_client, db_session):
    campaign = await _seed_campaign(db_session, slug="card-no-email")
    resp = await async_client.post(
        "/api/payments/donate",
        json={"campaign_id": campaign.id, "amount": 50.0, "provider": "waychit_card"},
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_gateway_validation_error_surfaces_as_clean_400(async_client, db_session, monkeypatch):
    """Mirrors the real production error: HPG rejects the initiate call
    (e.g. missing a field it silently requires) — must come back as a
    readable 400, not a flattened 500."""
    campaign = await _seed_campaign(db_session, slug="gateway-error")

    async def fake_initiate_donation(**kwargs):
        from app.services.hexai_service import HexAIGatewayError
        raise HexAIGatewayError(status_code=400, code="waychit_api_error", message="Waychit card sessions require a customer email.")

    monkeypatch.setattr(payments_router.hexai_service, "initiate_donation", fake_initiate_donation)

    resp = await async_client.post(
        "/api/payments/donate",
        json={"campaign_id": campaign.id, "amount": 50.0, "provider": "waychit_card", "customer_email": "d@example.com"},
    )
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Waychit card sessions require a customer email."
