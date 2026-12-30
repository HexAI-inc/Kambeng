"""What the gateway answers decides whether a donation is paid, not the message."""

import hashlib
import hmac
import json

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from app.core.config import settings
from app.models.campaign import Campaign, CampaignMode
from app.models.donation import Donation
from app.models.payout import Payout
from app.models.user import User
from app.services import gateway_check
from app.services.hexai_service import HexAIGatewayError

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
