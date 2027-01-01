"""What becomes of a withdrawal when the gateway's answer is late, lost or a refusal."""

import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from conftest import seed_backing_donation
from fake_gateway import FakeGateway
from sqlalchemy import update
from sqlalchemy.future import select

from app.api.routes.auth import get_admin_user, get_current_user
from app.main import app as fastapi_app
from app.models.audit_log import AdminAuditLog
from app.models.campaign import Campaign, CampaignMode
from app.models.ledger import TransactionLedger, TransactionStatus
from app.models.payout import Payout
from app.models.promotion import PromoApplication, Promotion, PromoType
from app.models.referral import Referral, ReferralType
from app.models.user import User
from app.services.payout_service import settle_unanswered_payouts


@pytest.fixture(params=[False, True], ids=["gateway-ignores-key", "gateway-stores-key"])
def gateway(request, monkeypatch):
    return FakeGateway(monkeypatch, stores_key=request.param)


@pytest_asyncio.fixture
async def campaign(db_session, async_client):
    """A campaign holding 1,000 GMD; requests are made as its owner."""
    user = User(
        full_name="Owner", email="owner@example.com", wave_number="+2207000999",
        password_hash="x", kyc_status="APPROVED", role="ADMIN",
    )
    db_session.add(user)
    await db_session.commit()
    row = Campaign(
        user_id=user.id, title="Camp", slug="camp", description="", mode=CampaignMode.ONGOING, amount_raised=1000.0,
    )
    db_session.add(row)
    await db_session.commit()
    await seed_backing_donation(db_session, row)

    async def _current_user():
        return user

    fastapi_app.dependency_overrides[get_current_user] = _current_user
    fastapi_app.dependency_overrides[get_admin_user] = _current_user
    return row


@pytest.fixture
def withdraw(async_client, campaign):
    async def _withdraw(amount=1000):
        return await async_client.post("/api/payments/withdraw", json={"campaign_id": campaign.id, "amount": amount})

    return _withdraw


@pytest.fixture
def available(async_client, campaign):
    async def _available():
        return (await async_client.get(f"/api/payments/withdraw/summary/{campaign.id}")).json()["available_balance"]

    return _available


async def _payouts(db_session) -> list[Payout]:
    await db_session.commit()
    return list((await db_session.execute(
        select(Payout).order_by(Payout.id).execution_options(populate_existing=True)
    )).scalars().all())


async def _age(db_session, **age):
    """Pretend the gateway was last asked this long ago."""
    await db_session.execute(update(Payout).values(gateway_requested_at=datetime.now(UTC) - timedelta(**age)))
    await db_session.commit()


@pytest.fixture
def run_scheduled_check(integration_session_factory):
    async def _run() -> int:
        async with integration_session_factory() as session:
            return await settle_unanswered_payouts(session)

    return _run


async def _webhook(async_client, reference: str, status: str):
    raw = json.dumps({"event": "payout.succeeded", "data": {"reference": reference, "status": status}}).encode()
    signature = hmac.new(b"test-webhook-secret", raw, hashlib.sha256).hexdigest()
    return await async_client.post("/api/webhooks/hexai", content=raw, headers={"x-hexai-signature": signature})


async def test_accepted_withdrawal_sends_its_reference_as_the_key(gateway, withdraw, db_session):
    response = await withdraw()

    assert response.status_code == 200, response.text
    [payout] = await _payouts(db_session)
    assert payout.gateway_transaction_id == "tx-1"
    assert gateway.sent == [{"key": payout.client_reference, "reference": payout.client_reference, "amount": "970.00"}]


async def test_lost_reply_stays_pending_and_is_settled_by_the_webhook(gateway, withdraw, available, async_client, db_session):
    gateway.send_fault = "lost_reply"
    response = await withdraw()

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "PENDING"
    assert "hasn't confirmed" in response.json()["message"]
    assert await available() == 0

    assert (await _webhook(async_client, response.json()["client_reference"], "SUCCEEDED")).status_code == 200
    [payout] = await _payouts(db_session)
    assert payout.status == "SUCCEEDED"
    ledger = (await db_session.execute(select(TransactionLedger))).scalars().one()
    assert ledger.status == TransactionStatus.SUCCEEDED


async def test_retry_after_a_lost_reply_finds_the_first_payout(gateway, withdraw, db_session):
    gateway.send_fault = "lost_reply"
    first = await withdraw()
    gateway.send_fault = None
    second = await withdraw()

    assert second.status_code == 200, second.text
    assert second.json()["client_reference"] == first.json()["client_reference"]
    assert len(gateway.sent) == 1 and len(gateway.payouts) == 1
    [payout] = await _payouts(db_session)
    assert payout.gateway_transaction_id == "tx-1"


async def test_retry_sends_again_with_the_same_key_once_the_gateway_has_no_record(gateway, withdraw, db_session):
    gateway.send_fault = "lost_request"
    first = await withdraw()
    gateway.send_fault = None

    # Too soon: the first request could still be on its way in.
    assert (await withdraw()).json()["status"] == "PENDING"
    assert len(gateway.sent) == 1

    await _age(db_session, minutes=11)
    again = await withdraw()
    assert again.status_code == 200, again.text
    assert again.json()["client_reference"] == first.json()["client_reference"]
    assert [s["key"] for s in gateway.sent] == [first.json()["client_reference"]] * 2
    assert len(gateway.payouts) == 1
    assert len(await _payouts(db_session)) == 1


async def test_payout_the_gateway_never_got_is_released_by_a_status_check(gateway, withdraw, available, async_client, db_session):
    gateway.send_fault = "lost_request"
    reference = (await withdraw()).json()["client_reference"]
    status_url = f"/api/payments/withdraw/status/{reference}"

    assert (await async_client.get(status_url)).json()["status"] == "PENDING"
    assert await available() == 0

    await _age(db_session, minutes=11)
    assert (await async_client.get(status_url)).json()["status"] == "FAILED"
    assert await available() == 1000


async def test_unreachable_gateway_is_not_taken_for_no_record(
    gateway, withdraw, available, run_scheduled_check, async_client, db_session,
):
    gateway.send_fault = "lost_reply"
    reference = (await withdraw()).json()["client_reference"]
    await _age(db_session, days=2)
    gateway.lookup_fault = 500

    assert (await async_client.get(f"/api/payments/withdraw/status/{reference}")).json()["status"] == "PENDING"
    assert (await withdraw()).json()["status"] == "PENDING"
    [payout] = await _payouts(db_session)
    assert (await async_client.post(f"/api/admin/payouts/{payout.id}/verify")).status_code == 502
    assert await run_scheduled_check() == 0
    assert await available() == 0
    assert len(gateway.sent) == 1


async def test_scheduled_check_settles_unanswered_payouts(gateway, withdraw, run_scheduled_check, db_session):
    gateway.send_fault = "lost_reply"
    await withdraw(400)
    gateway.send_fault = "lost_request"
    await withdraw(500)
    gateway.payouts[0]["status"] = "SUCCEEDED"

    await _age(db_session, minutes=30)
    assert await run_scheduled_check() == 1
    assert [p.status for p in await _payouts(db_session)] == ["SUCCEEDED", "PENDING"]

    await _age(db_session, minutes=61)
    assert await run_scheduled_check() == 1
    assert [p.status for p in await _payouts(db_session)] == ["SUCCEEDED", "FAILED"]


@pytest.mark.parametrize("code", [408, 409, 500, 502, 504])
async def test_errors_that_do_not_rule_out_a_payout_keep_it_pending(gateway, withdraw, available, code):
    gateway.send_fault = code
    response = await withdraw()

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "PENDING"
    assert await available() == 0


async def test_refusal_fails_the_payout_and_gives_back_what_it_used(gateway, withdraw, available, campaign, db_session):
    promo = Promotion(slug="referral", name="Referral", promo_type=PromoType.ORGANISER_REFERRAL.value, fee_waiver_pct=100.0)
    db_session.add_all([promo, Referral(
        referrer_user_id=campaign.user_id, referred_user_id=campaign.user_id,
        referral_type=ReferralType.ORGANISER_REFERRAL.value, referral_code="TEST01",
    )])
    await db_session.commit()

    gateway.send_fault = 400
    response = await withdraw()
    assert response.status_code == 400
    assert response.json()["detail"] == "Payout Gateway Error: Test fault"
    [payout] = await _payouts(db_session)
    assert payout.status == "FAILED"
    assert await available() == 1000
    assert (await db_session.execute(select(PromoApplication))).scalars().one().reversed is True

    # A new attempt is a new payout with a new key, and the waiver still applies.
    gateway.send_fault = None
    response = await withdraw()
    assert response.status_code == 200, response.text
    assert response.json()["platform_commission"] == 0
    assert gateway.sent[0]["key"] != gateway.sent[1]["key"]


async def test_new_withdrawal_of_the_same_amount_is_a_separate_payout(gateway, withdraw):
    first, second = await withdraw(300), await withdraw(300)

    assert first.json()["client_reference"] != second.json()["client_reference"]
    assert len(gateway.payouts) == 2


# --- Commission withdrawals: the same rules ------------------------------------


@pytest_asyncio.fixture
async def commissions(db_session, campaign, monkeypatch):
    """1,000 GMD of commissions; the campaign's owner is also the admin."""
    monkeypatch.setattr("app.core.config.settings.ADMIN_COMMISSION_WAVE_NUMBER", "")
    db_session.add(Payout(
        campaign_id=campaign.id, client_reference="PAYOUT-EARNED", gross_amount=0, net_amount=0, platform_commission=1000, status="SUCCEEDED",
    ))
    await db_session.commit()


@pytest.fixture
def withdraw_commissions(async_client, commissions):
    async def _withdraw(amount=1000):
        return await async_client.post("/api/admin/commissions/withdraw", json={"amount": amount})

    return _withdraw


@pytest.fixture
def commissions_left(async_client, commissions):
    async def _left():
        return (await async_client.get("/api/admin/commissions")).json()["available_commissions"]

    return _left


async def _commission_payouts(db_session) -> list[Payout]:
    return [p for p in await _payouts(db_session) if p.campaign_id is None]


async def test_commission_withdrawal_is_sent_with_its_reference_as_the_key(gateway, withdraw_commissions, commissions_left, db_session):
    response = await withdraw_commissions(400)

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "PENDING" and "initiated to +2207000999" in response.json()["message"]
    [payout] = await _commission_payouts(db_session)
    assert (payout.gateway_transaction_id, payout.gross_amount, payout.net_amount) == ("tx-1", 400, 392)
    assert gateway.sent == [{"key": payout.client_reference, "reference": payout.client_reference, "amount": "392.00"}]
    audit = (await db_session.execute(
        select(AdminAuditLog).where(AdminAuditLog.action_type == "COMMISSION_WITHDRAWAL_INITIATED")
    )).scalars().one()
    assert (audit.target_entity_id, audit.new_value) == (payout.id, payout.client_reference)
    assert await commissions_left() == 600

    too_much = await withdraw_commissions(601)
    assert (too_much.status_code, too_much.json()["detail"]) == (400, "Insufficient available commissions. Available: 600 GMD")
    assert len(gateway.sent) == 1


@pytest.mark.parametrize("fault", ["lost_reply", 408, 409, 500, 502])
async def test_commission_withdrawal_without_a_clear_answer_stays_pending(
    gateway, withdraw_commissions, commissions_left, async_client, db_session, fault,
):
    gateway.send_fault = fault
    response = await withdraw_commissions()

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "PENDING"
    assert "hasn't confirmed" in response.json()["message"]
    assert await commissions_left() == 0

    assert (await _webhook(async_client, response.json()["withdrawal_id"], "SUCCEEDED")).status_code == 200
    assert [p.status for p in await _commission_payouts(db_session)] == ["SUCCEEDED"]
    assert await commissions_left() == 0


async def test_asking_again_continues_the_same_commission_withdrawal(gateway, withdraw_commissions, db_session):
    gateway.send_fault = "lost_request"
    first = (await withdraw_commissions()).json()["withdrawal_id"]
    gateway.send_fault = None

    assert (await withdraw_commissions()).json()["withdrawal_id"] == first  # too soon to send again
    assert len(gateway.sent) == 1
    await db_session.execute(
        update(Payout).where(Payout.campaign_id.is_(None)).values(gateway_requested_at=datetime.now(UTC) - timedelta(minutes=11))
    )
    await db_session.commit()
    again = (await withdraw_commissions()).json()
    assert again["withdrawal_id"] == first and "initiated" in again["message"]
    assert [s["key"] for s in gateway.sent] == [first, first]
    assert len(gateway.payouts) == len(await _commission_payouts(db_session)) == 1


async def test_commission_withdrawal_the_gateway_never_got_is_released(gateway, withdraw_commissions, commissions_left, run_scheduled_check, db_session):
    gateway.send_fault = "lost_request"
    await withdraw_commissions()
    await _age(db_session, minutes=61)
    assert await run_scheduled_check() == 1
    assert await commissions_left() == 1000


async def test_refused_commission_withdrawal_gives_the_amount_back(gateway, withdraw_commissions, commissions_left, db_session):
    gateway.send_fault = 400
    response = await withdraw_commissions()

    assert (response.status_code, response.json()["detail"]) == (400, "HexAI payout failed: Test fault")
    assert [p.status for p in await _commission_payouts(db_session)] == ["FAILED"]
    assert await commissions_left() == 1000

    gateway.send_fault = None
    assert (await withdraw_commissions()).status_code == 200
    assert gateway.sent[0]["key"] != gateway.sent[1]["key"]
