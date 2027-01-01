"""A donation refunded by the gateway comes off its campaign, once."""

import hashlib
import hmac
import html as html_module
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

import app.services.donation_refunds as donation_refunds
from app.api.routes import gateway_audit, payments
from app.api.routes.auth import get_admin_user, get_current_user
from app.db import database
from app.main import app as fastapi_app
from app.models.campaign import Campaign, CampaignMode, CampaignStatus
from app.models.campaign_goal import CampaignGoal, GoalStatus
from app.models.donation import Donation
from app.models.ledger import TransactionLedger, TransactionStatus, TransactionType
from app.models.payout import Payout
from app.models.promotion import PromoApplication, Promotion, PromoType
from app.models.user import User
from app.services import gateway_check, pending_donations
from app.services.campaign_audit import build_campaign_audit
from app.services.growth_metrics import build_growth_metrics
from app.services.hexai_service import HexAIGatewayError

PAID = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
REFUNDED = "2026-12-20T10:00:01.000Z"


@pytest.fixture
def mails(monkeypatch):
    sent = []
    monkeypatch.setattr(donation_refunds, "send_email", lambda to, subject, html: sent.append((to, subject, html)) or True)
    return sent


@pytest.fixture(autouse=True)
def gateway(monkeypatch):
    """What the gateway itself has: reference -> (status, amount), or an error.
    `_event` keeps it in step with the messages; a test can set it apart."""
    record = {}

    async def get_collection_status(reference):
        payment = record[reference]
        if isinstance(payment, Exception):
            raise payment
        return {"data": {"status": payment[0], "amount": payment[1], "currency": "GMD"}}

    async def list_collections(*, status=None, limit, offset):
        rows = [
            {"client_reference": reference, "status": state, "amount": amount, "currency": "GMD", "created_at": PAID.isoformat()}
            for reference, (state, amount) in record.items() if status in (None, state)
        ]
        return {"data": rows[offset:offset + limit]}

    monkeypatch.setattr(gateway_check.hexai_service, "get_collection_status", get_collection_status)
    monkeypatch.setattr(gateway_check.hexai_service, "list_collections", list_collections)
    monkeypatch.setattr(gateway_audit, "gateway_payments", gateway_check.gateway_payments)
    monkeypatch.setattr(payments, "HEXAI_POLL_SECONDS", 0)
    monkeypatch.setitem(globals(), "_RECORD", record)
    pending_donations._last_asked.clear()
    pending_donations._reported.clear()
    return record


@pytest_asyncio.fixture
async def people(db_session):
    admin = User(full_name="Admin", email="admin@example.com", wave_number="+2207000001", password_hash="x", role="ADMIN")
    owner = User(full_name="Awa", email="awa@example.com", wave_number="+2207000002", password_hash="x", kyc_status="APPROVED")
    db_session.add_all([admin, owner])
    await db_session.commit()
    fastapi_app.dependency_overrides[get_admin_user] = lambda: admin
    fastapi_app.dependency_overrides[get_current_user] = lambda: owner
    yield admin, owner
    fastapi_app.dependency_overrides.pop(get_admin_user, None)
    fastapi_app.dependency_overrides.pop(get_current_user, None)


@pytest_asyncio.fixture
async def campaign(db_session, people):
    campaign = Campaign(user_id=people[1].id, title="Well", slug="well", description="", mode=CampaignMode.ONGOING, amount_raised=0.0)
    db_session.add(campaign)
    await db_session.commit()
    return campaign


_RECORD: dict = {}


async def _event(client, event, reference, **data):
    if event == "payment.refunded":
        _RECORD[reference] = ("REFUNDED", _RECORD.get(reference, (None, "1000.00"))[1])
    elif event == "payment.succeeded":
        _RECORD.setdefault(reference, ("SUCCEEDED", data.get("amount", "1000.00")))
    response = await _send(client, event, reference, **data)
    assert response.status_code == 200, response.text


async def _send(client, event, reference, **data):
    body = json.dumps({"event": event, "data": {"reference": reference, "currency": "GMD", **data}}).encode()
    signature = hmac.new(b"test-webhook-secret", body, hashlib.sha256).hexdigest()
    return await client.post(
        "/api/webhooks/hexai", content=body, headers={"x-hexai-signature": signature, "content-type": "application/json"}
    )


async def _refund(client, reference="DON-1", amount="1000.00", **data):
    await _event(client, "payment.refunded", reference, **{"amount": amount, "status": "REFUNDED", "completed_at": REFUNDED, **data})


async def _start(db_session, campaign, reference="DON-1", amount=1000.0, **extra):
    db_session.add_all([
        Donation(campaign_id=campaign.id, client_reference=reference, amount=amount, status="PENDING", provider="wave", created_at=PAID, **extra),
        TransactionLedger(
            campaign_id=campaign.id, transaction_type=TransactionType.DONATION, status=TransactionStatus.PENDING,
            gross_amount=amount, net_amount=amount, external_reference=reference, created_at=PAID,
        ),
    ])
    await db_session.commit()


async def _paid(client, db_session, campaign, reference="DON-1", amount=1000.0, **extra):
    await _start(db_session, campaign, reference, amount, **extra)
    await _event(client, "payment.succeeded", reference, amount=f"{amount:.2f}", status="SUCCEEDED")


async def _withdraw(db_session, campaign, amount, status="SUCCEEDED"):
    db_session.add(Payout(
        campaign_id=campaign.id, client_reference=f"PAYOUT-{amount}", gross_amount=amount, platform_commission=10, net_amount=amount - 10, status=status,
    ))
    await db_session.commit()


async def _issues(db_session):
    return {row["campaign_id"]: row["issues"] for row in (await build_campaign_audit(db_session))["campaigns"]}


async def _balance(client, campaign):
    return (await client.get(f"/api/payments/withdraw/summary/{campaign.id}")).json()["available_balance"]


@pytest.mark.asyncio
async def test_a_refund_comes_off_once(async_client, db_session, campaign, mails):
    await _paid(async_client, db_session, campaign)
    await _paid(async_client, db_session, campaign, "DON-2", 500.0)
    await db_session.refresh(campaign)
    assert campaign.amount_raised == 1470.0

    await _refund(async_client)
    await _refund(async_client)
    await db_session.refresh(campaign)
    assert campaign.amount_raised == 490.0

    donation = (await db_session.execute(select(Donation).where(Donation.client_reference == "DON-1"))).scalars().one()
    await db_session.refresh(donation)
    assert donation.status == "REFUNDED"
    assert donation.refunded_at.replace(tzinfo=UTC) == datetime(2026, 12, 20, 10, 0, 1, tzinfo=UTC)
    refunds = select(TransactionLedger).where(TransactionLedger.transaction_type == TransactionType.REFUND)
    assert len((await db_session.execute(refunds)).scalars().all()) == 1
    assert await _issues(db_session) == {}
    assert mails == []  # nothing was withdrawn, so nobody has to act

    public = (await async_client.get("/api/campaigns/well/donations")).json()
    assert [row["amount"] for row in public] == [500.0]


@pytest.mark.asyncio
async def test_a_late_payment_event_does_not_credit_it_again(async_client, db_session, campaign, mails, gateway):
    await _paid(async_client, db_session, campaign)
    await _refund(async_client)
    gateway["DON-1"] = httpx.ReadTimeout("")  # settled, so nobody has to ask
    for event, status in (("payment.succeeded", "SUCCEEDED"), ("payment.failed", "FAILED")):
        await _event(async_client, event, "DON-1", status=status)
    await db_session.refresh(campaign)
    assert campaign.amount_raised == 0.0
    assert (await async_client.get("/api/payments/donations/DON-1/status")).json()["status"] == "REFUNDED"


@pytest.mark.asyncio
async def test_a_refund_that_overtakes_the_payment_event(async_client, db_session, campaign, mails):
    """Never credited, so nothing to take back, and it must not be credited later."""
    await _paid(async_client, db_session, campaign, "DON-2", 500.0)
    await _start(db_session, campaign)
    await _refund(async_client)
    await _event(async_client, "payment.succeeded", "DON-1", status="SUCCEEDED")
    await db_session.refresh(campaign)
    assert campaign.amount_raised == 490.0
    assert await _issues(db_session) == {}


@pytest.mark.asyncio
async def test_the_status_check_books_a_refund_too(async_client, db_session, campaign, mails, gateway):
    gateway["DON-1"] = ("REFUNDED", "1000.00")
    await _start(db_session, campaign)
    assert (await async_client.get("/api/payments/donations/DON-1/status")).json()["status"] == "REFUNDED"
    await db_session.refresh(campaign)
    assert campaign.amount_raised == 0.0
    # Booked as a refund, with its own ledger row, and not only relabelled.
    refunds = select(TransactionLedger).where(TransactionLedger.transaction_type == TransactionType.REFUND)
    assert len((await db_session.execute(refunds)).scalars().all()) == 1


# --- The gateway is asked before a refund is booked ---------------------------


async def _message(client, amount="1000.00"):
    return await _send(client, "payment.refunded", "DON-1", amount=amount, status="REFUNDED", completed_at=REFUNDED)


@pytest.mark.asyncio
@pytest.mark.parametrize("record, reason", [
    (("SUCCEEDED", "1000.00"), "record does not show this refund"),
    (("REFUND_PENDING", "1000.00"), "record does not show this refund"),
    (("REFUNDED", "400.00"), "The gateway has 400.00 GMD, the donation is 1,000.00 GMD"),
    (HexAIGatewayError(404, "x", "x"), "does not know this payment"),
])
async def test_a_refund_the_gateway_does_not_confirm_changes_nothing(async_client, db_session, campaign, mails, gateway, record, reason):
    await _paid(async_client, db_session, campaign)
    gateway["DON-1"] = record
    assert (await _message(async_client)).status_code == 200
    await db_session.refresh(campaign)
    assert campaign.amount_raised == 980.0
    [(_, subject, html)] = mails
    assert subject == "A refund could not be booked"
    assert reason in html_module.unescape(html)


@pytest.mark.asyncio
async def test_a_refund_waits_until_the_gateway_answers(async_client, db_session, campaign, mails, gateway):
    await _paid(async_client, db_session, campaign)
    gateway["DON-1"] = httpx.ReadTimeout("")
    assert (await _message(async_client)).status_code == 503  # the gateway sends it again
    await db_session.refresh(campaign)
    assert (campaign.amount_raised, mails) == (980.0, [])
    gateway["DON-1"] = ("REFUNDED", "1000.00")
    assert (await _message(async_client)).status_code == 200
    # Booked: a repeat does not need the gateway any more.
    gateway["DON-1"] = httpx.ReadTimeout("")
    assert (await _message(async_client)).status_code == 200
    await db_session.refresh(campaign)
    assert (campaign.amount_raised, mails) == (0.0, [])


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["PENDING", "FAILED"])
async def test_a_late_payment_message_for_a_refunded_payment(async_client, db_session, campaign, mails, gateway, status):
    await _start(db_session, campaign)
    donation = (await db_session.execute(select(Donation))).scalars().one()
    donation.status = status
    await db_session.commit()
    gateway["DON-1"] = ("REFUNDED", "1000.00")
    assert (await _send(async_client, "payment.succeeded", "DON-1", amount="1000.00", status="SUCCEEDED")).status_code == 200
    await db_session.refresh(donation)
    await db_session.refresh(campaign)
    assert (donation.status, campaign.amount_raised, mails) == ("REFUNDED", 0.0, [])


@pytest.mark.asyncio
async def test_the_job_finds_a_refund_without_a_message(
    async_client, db_session, campaign, mails, gateway, monkeypatch, integration_session_factory
):
    monkeypatch.setattr(database, "AsyncSessionLocal", integration_session_factory)
    await _paid(async_client, db_session, campaign)  # weeks ago
    await _paid(async_client, db_session, campaign, "DON-2", 500.0)
    gateway["DON-1"] = ("REFUNDED", "1000.00")
    gateway["DON-9"] = ("REFUNDED", "70.00")  # not ours to book

    report = (await async_client.get("/api/admin/gateway/reconciliation")).json()
    assert [(d["client_reference"], d["local_status"], d["gateway_status"]) for d in report["discrepancies"]] == [
        ("DON-1", "SUCCEEDED", "REFUNDED")
    ]
    for _ in range(2):
        assert await pending_donations.check_pending_donations() == 0
        await db_session.refresh(campaign)
        assert campaign.amount_raised == 490.0
    donation = (await db_session.execute(select(Donation).where(Donation.client_reference == "DON-1"))).scalars().one()
    await db_session.refresh(donation)
    assert (donation.status, donation.refunded_at.date()) == ("REFUNDED", datetime.now(UTC).date())
    assert (await async_client.get("/api/admin/gateway/reconciliation")).json()["discrepancies"] == []
    assert await _issues(db_session) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("payout_status", ["SUCCEEDED", "PENDING"])
async def test_a_refund_of_withdrawn_money_is_shown_and_an_admin_is_told(async_client, db_session, campaign, mails, payout_status):
    await _paid(async_client, db_session, campaign)
    await _withdraw(db_session, campaign, 900, payout_status)
    await _refund(async_client)
    await _refund(async_client)

    assert await _balance(async_client, campaign) == -900.0
    assert await _issues(db_session) == {campaign.id: ["overdrawn"]}
    [(to, subject, html)] = mails
    assert (to, subject) == ("admin@example.com", "Refunded donation was already withdrawn: Well")
    assert "900 GMD more than it now holds" in html and "DON-1" in html

    # New donations fill the gap before anything can be withdrawn again.
    await _paid(async_client, db_session, campaign, "DON-3", 500.0)
    assert await _balance(async_client, campaign) == -410.0
    refused = await async_client.post("/api/payments/withdraw", json={"campaign_id": campaign.id, "amount": 20})
    assert refused.status_code == 400
    assert "0 GMD available" in refused.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("reference, amount, reason", [
    ("DON-UNKNOWN", "1000.00", "was not found"),
    ("DON-1", "400.00", "400.00 GMD was refunded of a donation of 1,000.00 GMD"),
    ("DON-1", "a lot", "could not convert"),
])
async def test_a_refund_that_cannot_be_booked_changes_nothing_and_an_admin_is_told(
    async_client, db_session, campaign, mails, reference, amount, reason
):
    await _paid(async_client, db_session, campaign)
    await _refund(async_client, reference, amount)
    await db_session.refresh(campaign)
    assert campaign.amount_raised == 980.0
    [(_, subject, html)] = mails
    assert subject == "A refund could not be booked"
    assert reason in html


@pytest.mark.asyncio
async def test_a_refused_refund_changes_nothing(async_client, db_session, campaign, mails):
    await _paid(async_client, db_session, campaign)
    await _event(async_client, "payment.refund_failed", "DON-1", amount="1000.00", status="SUCCEEDED")
    await db_session.refresh(campaign)
    assert campaign.amount_raised == 980.0
    assert (await async_client.get("/api/payments/donations/DON-1/status")).json()["status"] == "SUCCEEDED"


@pytest.mark.asyncio
async def test_the_fee_it_was_charged_is_what_comes_off(async_client, db_session, campaign, mails):
    await _paid(async_client, db_session, campaign)
    donation = (await db_session.execute(select(Donation))).scalars().one()
    donation.collection_fee = 50.0
    campaign.amount_raised = 950.0
    await db_session.commit()
    await _refund(async_client)
    await db_session.refresh(campaign)
    assert campaign.amount_raised == 0.0


@pytest.mark.asyncio
async def test_a_match_goes_back_to_its_pool(async_client, db_session, campaign, mails):
    match = Promotion(
        slug="match", name="Match", promo_type=PromoType.MATCHED_DONATION.value, match_pool_total=1500.0,
        match_pool_remaining=1500.0, match_ratio=1.0, starts_at=PAID - timedelta(days=1),
    )
    free = Promotion(slug="free", name="Free day", promo_type=PromoType.DONOR_FEE_FREE_DAY.value, starts_at=PAID - timedelta(days=1))
    db_session.add_all([match, free])
    await db_session.commit()
    await _paid(async_client, db_session, campaign)
    await db_session.refresh(campaign)
    await db_session.refresh(match)
    assert (campaign.amount_raised, match.match_pool_remaining) == (2000.0, 500.0)

    await _refund(async_client)
    await db_session.refresh(campaign)
    await db_session.refresh(match)
    assert (campaign.amount_raised, match.match_pool_remaining) == (0.0, 1500.0)
    applications = (await db_session.execute(select(PromoApplication).execution_options(populate_existing=True))).scalars().all()
    assert [a.reversed for a in applications] == [True, True]
    assert await _issues(db_session) == {}
    # Nothing SUCCEEDED is left in the ledger, and the reversed rows add up to zero.
    rows = (await db_session.execute(select(TransactionLedger).execution_options(populate_existing=True))).scalars().all()
    assert {row.status for row in rows} == {TransactionStatus.REVERSED}
    assert len(rows) == 4 and sum(row.net_amount for row in rows) == 0


@pytest.mark.asyncio
async def test_a_campaign_and_goal_open_again_below_their_target(async_client, db_session, campaign, mails):
    campaign.mode, campaign.target_amount = CampaignMode.TARGET, 1200.0
    goal = CampaignGoal(campaign_id=campaign.id, title="Pump", target_amount=900.0, status=GoalStatus.ACTIVE)
    db_session.add(goal)
    await db_session.commit()
    await _paid(async_client, db_session, campaign, "DON-1", 1000.0, goal_id=goal.id)
    await _paid(async_client, db_session, campaign, "DON-2", 300.0)
    await db_session.refresh(campaign)
    await db_session.refresh(goal)
    assert (campaign.status, goal.status) == (CampaignStatus.CLOSED, GoalStatus.COMPLETED)

    await _refund(async_client)
    await db_session.refresh(campaign)
    await db_session.refresh(goal)
    assert (campaign.status, campaign.amount_raised) == (CampaignStatus.ACTIVE, 294.0)
    assert (goal.status, goal.amount_raised) == (GoalStatus.ACTIVE, 0.0)


@pytest.mark.asyncio
async def test_a_campaign_that_completes_again_gets_its_rebate_once(async_client, db_session, campaign, mails):
    campaign.mode, campaign.target_amount = CampaignMode.TARGET, 1200.0
    db_session.add(Promotion(
        slug="done", name="Completed", promo_type=PromoType.MILESTONE_COMPLETION_REBATE.value, rebate_pct=50.0, starts_at=PAID,
    ))
    await _withdraw(db_session, campaign, 20)
    await _paid(async_client, db_session, campaign, "DON-1", 1000.0)
    await _paid(async_client, db_session, campaign, "DON-2", 300.0)
    rebates = select(PromoApplication.fee_waived_amount)
    assert (await db_session.execute(rebates)).scalars().all() == [5.0]

    await _refund(async_client)
    await db_session.refresh(campaign)
    assert campaign.status == CampaignStatus.ACTIVE
    await _paid(async_client, db_session, campaign, "DON-3", 1000.0)
    await db_session.refresh(campaign)
    assert campaign.status == CampaignStatus.CLOSED
    assert (await db_session.execute(rebates)).scalars().all() == [5.0]


@pytest.mark.asyncio
async def test_a_suspended_campaign_stays_suspended(async_client, db_session, campaign, mails):
    campaign.mode, campaign.target_amount = CampaignMode.TARGET, 900.0
    await db_session.commit()
    await _paid(async_client, db_session, campaign)
    campaign.status = CampaignStatus.SUSPENDED
    await db_session.commit()
    await _refund(async_client)
    await db_session.refresh(campaign)
    assert campaign.status == CampaignStatus.SUSPENDED


# --- Reports ----------------------------------------------------------------


def _month(back):
    now = datetime.now(UTC)
    index = now.year * 12 + now.month - 1 - back
    return datetime(index // 12, index % 12 + 1, 15, 12, tzinfo=UTC)


@pytest.mark.asyncio
async def test_a_refund_lowers_the_month_it_was_made(async_client, db_session, campaign, mails):
    await _paid(async_client, db_session, campaign, donor_email="a@example.com")
    await _paid(async_client, db_session, campaign, "DON-2", 300.0, donor_email="b@example.com")
    donations = (await db_session.execute(select(Donation).order_by(Donation.id))).scalars().all()
    donations[0].created_at, donations[1].created_at = _month(3), _month(1)
    await db_session.commit()

    before = await build_growth_metrics(db_session, months=6)
    await _refund(async_client, completed_at=_month(1).isoformat())
    db_session.expire_all()
    after = await build_growth_metrics(db_session, months=6)

    old, new = ({row["month"]: row for row in report["monthly"]} for report in (before, after))
    paid, refunded = (f"{m:%Y-%m}" for m in (_month(3), _month(1)))
    assert new[paid] == old[paid]
    assert (old[refunded]["gmv"], new[refunded]["gmv"], new[refunded]["refunded"]) == (300, -700, 1000)
    assert new[refunded]["donations"] == 1
    headline = after["headline"]
    assert (headline["gmv_total"], headline["donations_count"], headline["refunded_total"]) == (300, 1, 1000)
    assert headline["gmv_total"] == sum(row["gmv"] for row in after["monthly"])
    assert headline["payment_success_rate_pct"] == 100.0


@pytest.mark.asyncio
async def test_the_ledger_books_the_refund_on_its_own_day(async_client, db_session, campaign, mails):
    await _paid(async_client, db_session, campaign)
    await _refund(async_client)
    rows = {row["external_reference"]: row for row in (await async_client.get("/api/admin/reports/transactions")).json()}
    payment, refund = rows["DON-1"], rows["DON-1-REFUND"]
    assert (payment["status"], payment["net_amount"], payment["created_at"][:10]) == ("REVERSED", 980, "2026-12-01")
    assert (refund["transaction_type"], refund["status"]) == ("REFUND", "REVERSED")
    assert (refund["gross_amount"], refund["net_amount"], refund["created_at"][:10]) == (-1000, -980, "2026-12-20")
    summary = (await async_client.get("/api/admin/reports/summary")).json()
    assert summary["total_donations"] == 0
    listed = (await async_client.get("/api/admin/donations/successful")).json()
    assert [(row["status"], row["refunded_at"][:10]) for row in listed] == [("REFUNDED", "2026-12-20")]


@pytest.mark.parametrize("value, kept", [
    ("2026-12-20T10:00:01.000Z", True),
    ("2026-11-30T10:00:01.000Z", False),  # before it was paid
    ("2099-01-01T00:00:00.000Z", False),
    (None, False),
    ("soon", False),
])
def test_the_day_of_the_refund(value, kept):
    moment = donation_refunds.refund_moment(value, Donation(created_at=PAID))
    if kept:
        assert moment == datetime(2026, 12, 20, 10, 0, 1, tzinfo=UTC)
    else:
        assert abs(moment - datetime.now(UTC)) < timedelta(minutes=1)
