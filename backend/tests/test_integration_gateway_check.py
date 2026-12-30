"""What the gateway answers decides whether a donation is paid, not the message."""

import hashlib
import hmac
import json

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from app.api.routes import payments
from app.api.routes.auth import get_admin_user
from app.core.config import settings
from app.main import app as fastapi_app
from app.models.audit_log import AdminAuditLog
from app.models.campaign import Campaign, CampaignMode
from app.models.donation import Donation
from app.models.ledger import TransactionLedger, TransactionStatus, TransactionType
from app.models.payout import Payout
from app.models.user import User
from app.services import gateway_check
from app.services.hexai_service import HexAIGatewayError
from app.services.payment_reconciliation import DonationTransitionConflictError, reconcile_donation_status

UNKNOWN = HexAIGatewayError(404, "unknown_error", "Transaction not found or unauthorized")


@pytest.fixture
def mails(monkeypatch):
    sent = []
    monkeypatch.setattr(gateway_check, "send_email", lambda to, subject, body: sent.append((to, subject, body)) or True)
    return sent


@pytest.fixture
def gateway(monkeypatch):
    """Set `answer` to what the gateway says about the payment. `asked` lists the questions."""

    class Gateway:
        answer = None
        asked = []

        def says(self, status, amount="1000.00", currency="GMD"):
            self.answer = {"status": "success", "data": {"status": status, "amount": amount, "currency": currency}}

    gateway = Gateway()
    gateway.asked = []

    async def get_collection_status(reference):
        gateway.asked.append(reference)
        if isinstance(gateway.answer, Exception):
            raise gateway.answer
        return gateway.answer

    monkeypatch.setattr(gateway_check.hexai_service, "get_collection_status", get_collection_status)
    monkeypatch.setattr(payments, "HEXAI_POLL_SECONDS", 0)
    return gateway


@pytest_asyncio.fixture
async def campaign(db_session):
    admin = User(full_name="Admin", email="admin@example.com", wave_number="+2207000001", password_hash="x", role="ADMIN")
    owner = User(full_name="Awa", email="awa@example.com", wave_number="+2207000002", password_hash="x")
    db_session.add_all([admin, owner])
    await db_session.commit()
    campaign = Campaign(user_id=owner.id, title="Well", slug="well", description="", mode=CampaignMode.ONGOING, amount_raised=0.0)
    db_session.add(campaign)
    await db_session.commit()
    db_session.add(Donation(campaign_id=campaign.id, client_reference="DON-1", amount=1000.0, status="PENDING", provider="wave"))
    await db_session.commit()
    return campaign


async def _send(client, event="payment.succeeded", reference="DON-1", headers=None, **data):
    status = "SUCCEEDED" if event.endswith("succeeded") else "FAILED"
    body = json.dumps({"event": event, "data": {
        "reference": reference, "amount": "1000.00", "currency": "GMD", "status": status, "environment": "LIVE", **data,
    }}).encode()
    signature = hmac.new(b"test-webhook-secret", body, hashlib.sha256).hexdigest()
    return await client.post("/api/webhooks/hexai", content=body, headers={"x-hexai-signature": signature, **(headers or {})})


async def _state(db_session, campaign):
    await db_session.refresh(campaign)
    donation = (await db_session.execute(select(Donation).execution_options(populate_existing=True))).scalars().one()
    return donation.status, campaign.amount_raised


@pytest.mark.asyncio
async def test_a_confirmed_payment_is_credited_once(async_client, db_session, campaign, gateway, mails):
    gateway.says("SUCCEEDED")
    for _ in range(2):
        assert (await _send(async_client)).status_code == 200
    assert await _state(db_session, campaign) == ("SUCCEEDED", 980.0)
    assert gateway.asked == ["DON-1"]  # a settled donation needs no second question
    assert mails == []


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["payment.succeeded", "payment.failed"])
@pytest.mark.parametrize("data, headers", [
    ({"environment": "SANDBOX"}, {}),
    ({}, {"X-Hexai-Sandbox": "true"}),
    ({"environment": None}, {"X-Hexai-Sandbox": "true"}),
    ({"environment": "sandbox"}, {}),
    ({"environment": "TEST"}, {}),
])
async def test_a_test_message_changes_nothing_in_production(
    async_client, db_session, campaign, gateway, mails, monkeypatch, event, data, headers
):
    monkeypatch.setattr(settings, "ENVIRONMENT", "prod")
    gateway.says("SUCCEEDED")
    response = await _send(async_client, event, headers=headers, **data)
    assert response.status_code == 200
    assert await _state(db_session, campaign) == ("PENDING", 0.0)
    assert gateway.asked == []


@pytest.mark.asyncio
async def test_a_test_message_does_not_settle_a_withdrawal_in_production(async_client, db_session, campaign, monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "prod")
    payout = Payout(campaign_id=campaign.id, client_reference="PAYOUT-1", gross_amount=500, amount=490, net_amount=490, status="PENDING")
    db_session.add(payout)
    await db_session.commit()
    for event in ("payout.failed", "payout.succeeded"):
        await _send(async_client, event, "PAYOUT-1", headers={"X-Hexai-Sandbox": "true"}, environment="SANDBOX")
    await db_session.refresh(payout)
    assert payout.status == "PENDING"


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["payment.succeeded", "payment.failed"])
async def test_an_unmarked_message_about_an_unpaid_donation_changes_nothing(async_client, db_session, campaign, gateway, mails, event):
    gateway.says("PENDING")
    assert (await _send(async_client, event, environment=None)).status_code == 200
    assert await _state(db_session, campaign) == ("PENDING", 0.0)
    assert mails == []


@pytest.mark.asyncio
@pytest.mark.parametrize("answer, reason", [
    (("SUCCEEDED", "10.00", "GMD"), "The gateway has 10.00 GMD, the donation is 1,000.00 GMD"),
    (("SUCCEEDED", "1000.00", "XOF"), "The gateway has 1000.00 XOF"),
    (("SUCCEEDED", None, None), "The gateway has None None"),
    (UNKNOWN, "The gateway does not know this payment"),
])
async def test_a_payment_that_does_not_fit_is_refused_and_reported(
    async_client, db_session, campaign, gateway, mails, answer, reason
):
    if isinstance(answer, Exception):
        gateway.answer = answer
    else:
        gateway.says(*answer)
    assert (await _send(async_client)).status_code == 200
    assert await _state(db_session, campaign) == ("PENDING", 0.0)
    [(to, subject, body)] = mails
    assert (to, subject) == ("admin@example.com", "Kambeng: check payment DON-1")
    assert reason in body


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", [
    httpx.ReadTimeout(""),
    HexAIGatewayError(429, "rate_limited", "Too many requests"),
    HexAIGatewayError(500, "unknown_error", "Failed to fetch payment status"),
])
async def test_no_answer_asks_for_the_message_again(async_client, db_session, campaign, gateway, mails, problem):
    gateway.answer = problem
    assert (await _send(async_client)).status_code == 503
    assert await _state(db_session, campaign) == ("PENDING", 0.0)
    gateway.says("SUCCEEDED")
    assert (await _send(async_client)).status_code == 200
    assert await _state(db_session, campaign) == ("SUCCEEDED", 980.0)


@pytest.mark.asyncio
async def test_the_gateways_answer_counts_when_the_message_says_otherwise(async_client, db_session, campaign, gateway, mails):
    gateway.says("SUCCEEDED")
    assert (await _send(async_client, "payment.failed")).status_code == 200
    assert await _state(db_session, campaign) == ("SUCCEEDED", 980.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("answer, status, raised", [
    (("SUCCEEDED",), "SUCCEEDED", 980.0),
    (("EXPIRED",), "FAILED", 0.0),
    (("PENDING",), "PENDING", 0.0),
    (("SUCCEEDED", "10.00"), "PENDING", 0.0),
])
async def test_the_payment_page_uses_the_same_check(async_client, db_session, campaign, gateway, answer, status, raised):
    gateway.says(*answer)
    response = await async_client.get("/api/payments/donations/DON-1/status")
    assert response.json()["status"] == status
    assert await _state(db_session, campaign) == (status, raised)


@pytest.mark.asyncio
async def test_a_gateway_error_keeps_its_status(monkeypatch):
    """404 means "unknown payment" and must not look like an outage."""
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(404, json={"status": "error", "message": "Transaction not found"})))
    monkeypatch.setattr("app.services.hexai_service.httpx.AsyncClient", lambda: client)
    monkeypatch.setattr(gateway_check.hexai_service, "headers", {})
    with pytest.raises(gateway_check.PaymentMismatchError):
        await gateway_check.payment_outcome(Donation(client_reference="DON-1", amount=1000.0))


# --- Paid after a failed try -------------------------------------------------


@pytest_asyncio.fixture
async def failed(async_client, db_session, campaign, gateway):
    """The donor's first try failed."""
    db_session.add(TransactionLedger(
        campaign_id=campaign.id, transaction_type=TransactionType.DONATION, status=TransactionStatus.PENDING,
        gross_amount=1000.0, net_amount=1000.0, external_reference="DON-1",
    ))
    await db_session.commit()
    gateway.says("FAILED")
    await _send(async_client, "payment.failed")
    assert await _state(db_session, campaign) == ("FAILED", 0.0)
    gateway.asked.clear()


@pytest_asyncio.fixture
async def admin(db_session, campaign):
    admin = (await db_session.execute(select(User).where(User.role == "ADMIN"))).scalars().one()
    fastapi_app.dependency_overrides[get_admin_user] = lambda: admin
    yield admin
    fastapi_app.dependency_overrides.pop(get_admin_user, None)


@pytest.mark.asyncio
async def test_failed_then_paid_is_credited_once(async_client, db_session, campaign, gateway, mails, failed):
    gateway.says("SUCCEEDED")
    for _ in range(3):
        assert (await _send(async_client)).status_code == 200
    assert await _state(db_session, campaign) == ("SUCCEEDED", 980.0)
    ledger = (await db_session.execute(select(TransactionLedger).execution_options(populate_existing=True))).scalars().one()
    assert (ledger.status, ledger.net_amount, ledger.hexai_fee) == (TransactionStatus.SUCCEEDED, 980.0, 20.0)
    assert mails == []


@pytest.mark.asyncio
async def test_paid_then_failed_changes_nothing(async_client, db_session, campaign, gateway, mails):
    gateway.says("SUCCEEDED")
    await _send(async_client)
    await _send(async_client, "payment.failed")
    assert await _state(db_session, campaign) == ("SUCCEEDED", 980.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["FAILED", "PENDING"])
async def test_a_failed_donation_needs_the_gateways_word(async_client, db_session, campaign, gateway, mails, failed, status):
    gateway.says(status)
    assert (await _send(async_client)).status_code == 200
    assert await _state(db_session, campaign) == ("FAILED", 0.0)


@pytest.mark.asyncio
async def test_a_failed_donation_is_final_without_that_word(db_session, failed):
    with pytest.raises(DonationTransitionConflictError):
        await reconcile_donation_status(db_session, client_reference="DON-1", target_status="SUCCEEDED", source="WEBHOOK")


@pytest.mark.asyncio
async def test_no_answer_about_a_failed_donation_asks_again(async_client, db_session, campaign, gateway, mails, failed):
    gateway.answer = httpx.ConnectError("down")
    assert (await _send(async_client)).status_code == 503
    assert await _state(db_session, campaign) == ("FAILED", 0.0)


@pytest.mark.asyncio
async def test_the_payment_page_notices_a_second_try(async_client, db_session, campaign, gateway, failed):
    gateway.says("SUCCEEDED")
    assert (await async_client.get("/api/payments/donations/DON-1/status")).json()["status"] == "SUCCEEDED"
    assert await _state(db_session, campaign) == ("SUCCEEDED", 980.0)


@pytest.mark.asyncio
async def test_a_donation_an_admin_rejected_waits_for_an_admin(async_client, db_session, campaign, gateway, mails, admin):
    url = "/api/payments/admin/donations/DON-1"
    assert (await async_client.post(f"{url}/reject", json={"reason": "Looks wrong"})).status_code == 200
    gateway.says("SUCCEEDED")
    assert (await _send(async_client)).status_code == 200
    await async_client.get("/api/payments/donations/DON-1/status")
    assert await _state(db_session, campaign) == ("FAILED", 0.0)
    [(to, _, body)] = mails
    assert to == "admin@example.com" and "paid after an admin rejected it" in body

    assert (await async_client.post(f"{url}/approve", json={})).status_code == 200
    assert await _state(db_session, campaign) == ("SUCCEEDED", 980.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("answer, code, detail", [
    ("FAILED", 409, "the gateway has no payment for it"),
    ("PENDING", 409, "the gateway has no payment for it"),
    (UNKNOWN, 409, "does not know this payment"),
    (httpx.ReadTimeout(""), 503, "did not answer"),
])
async def test_an_admin_cannot_approve_a_failed_donation_without_the_payment(
    async_client, db_session, campaign, gateway, failed, admin, answer, code, detail
):
    if isinstance(answer, Exception):
        gateway.answer = answer
    else:
        gateway.says(answer)
    response = await async_client.post("/api/payments/admin/donations/DON-1/approve", json={})
    assert response.status_code == code and detail in response.json()["detail"]
    assert await _state(db_session, campaign) == ("FAILED", 0.0)
    assert (await db_session.execute(select(AdminAuditLog))).scalars().all() == []


@pytest.mark.asyncio
async def test_an_admin_finds_and_fixes_an_old_case(async_client, db_session, campaign, gateway, failed, admin, monkeypatch):
    db_session.add_all([
        Donation(campaign_id=campaign.id, client_reference=f"DON-OLD-{i}", amount=50.0, status="PENDING") for i in range(150)
    ] + [Donation(campaign_id=campaign.id, client_reference="DON-SMALL", amount=50.0, status="FAILED")])
    await db_session.commit()
    rows = [("DON-1", "SUCCEEDED", "1000"), ("DON-1", "FAILED", "1000"), ("DON-SMALL", "SUCCEEDED", "5")]
    rows += [(f"DON-OLD-{i}", "PENDING", "50") for i in range(150) if i != 7] + [("DON-OLD-7", "FAILED", "50")]
    rows = [{"client_reference": r, "status": s, "amount": a, "currency": "GMD"} for r, s, a in rows]

    async def list_collections(*, limit, offset):
        return {"data": rows[offset:offset + limit]}

    monkeypatch.setattr(gateway_check.hexai_service, "list_collections", list_collections)
    report = (await async_client.get("/api/admin/gateway/reconciliation?stale_after_minutes=0")).json()
    assert report["checked"] == 152
    assert {(d["client_reference"], d["local_status"], d["gateway_status"], d["amount_matches"]) for d in report["discrepancies"]} == {
        ("DON-1", "FAILED", "SUCCEEDED", True), ("DON-SMALL", "FAILED", "SUCCEEDED", False), ("DON-OLD-7", "PENDING", "FAILED", True),
    }

    gateway.says("SUCCEEDED")
    assert (await async_client.post("/api/payments/admin/donations/DON-1/approve", json={"reason": "Paid at the second try"})).status_code == 200
    await db_session.refresh(campaign)
    assert campaign.amount_raised == 980.0
    [entry] = (await db_session.execute(select(AdminAuditLog))).scalars().all()
    assert (entry.performed_by_admin_id, entry.old_value, entry.new_value, entry.details) == (
        admin.id, "FAILED", "SUCCEEDED", "Paid at the second try"
    )
