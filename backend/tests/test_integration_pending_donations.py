"""Paid donations are found when no message arrives and the donor does not come back."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio

from app.api.routes import payments
from app.db import database
from app.models.campaign import Campaign, CampaignMode
from app.models.donation import Donation
from app.models.user import User
from app.services import gateway_check, pending_donations
from app.services.hexai_service import HexAIGatewayError
from app.services.payment_reconciliation import reconcile_donation_status
from app.services.pending_donations import MAX_REQUESTS, check_pending_donations
from app.workers import scheduler_worker

NOW = datetime.now(UTC)


@pytest.fixture
def mails(monkeypatch):
    sent = []
    monkeypatch.setattr(gateway_check, "send_email", lambda to, subject, body: sent.append((to, subject)) or True)
    monkeypatch.setattr("app.services.email_service.send_email", lambda to, subject, body: sent.append((to, subject)) or True)
    return sent


@pytest.fixture
def gateway(monkeypatch, integration_session_factory):
    """`paid` is what the payment company knows. `listed` is what the gateway's list shows."""

    class Gateway:
        paid: dict = {}
        listed: list = []
        down = False
        asked: list = []
        pages: list = []
        refund_lists = 0

    gateway = Gateway()
    gateway.paid, gateway.listed, gateway.asked, gateway.pages = {}, [], [], []

    async def get_collection_status(reference):
        gateway.asked.append(reference)
        if gateway.down:
            raise httpx.ReadTimeout("")
        amount = gateway.paid.get(reference)
        if isinstance(amount, Exception):
            raise amount
        return {"data": {"status": "SUCCEEDED" if amount else "PENDING", "amount": amount or "100.00", "currency": "GMD"}}

    async def list_collections(*, status, limit, offset):
        if status == "REFUNDED":
            gateway.refund_lists += 1
            return {"data": []}
        assert status == "SUCCEEDED"
        gateway.pages.append(offset)
        return {"data": gateway.listed[offset:offset + limit]}

    monkeypatch.setattr(gateway_check.hexai_service, "get_collection_status", get_collection_status)
    monkeypatch.setattr(gateway_check.hexai_service, "list_collections", list_collections)
    monkeypatch.setattr(database, "AsyncSessionLocal", integration_session_factory)
    pending_donations._last_asked.clear()
    pending_donations._reported.clear()
    payments._asked_hexai_at.clear()
    return gateway


@pytest_asyncio.fixture
async def campaign(db_session):
    db_session.add(User(full_name="Admin", email="admin@example.com", wave_number="+2207000001", password_hash="x", role="ADMIN"))
    campaign = Campaign(user_id=1, title="Well", slug="well", description="", mode=CampaignMode.ONGOING, amount_raised=0.0)
    db_session.add(campaign)
    await db_session.commit()
    return campaign


async def _donate(db, campaign, reference, age=timedelta(minutes=2), **values):
    donation = Donation(
        campaign_id=campaign.id, client_reference=reference, amount=100.0,
        created_at=NOW - age, **{"status": "PENDING", "provider": "wave", **values},
    )
    db.add(donation)
    await db.commit()
    return donation


def _row(reference, age=timedelta(minutes=2)):
    return {"client_reference": reference, "status": "SUCCEEDED", "created_at": (NOW - age).isoformat().replace("+00:00", "Z")}


@pytest.mark.asyncio
@pytest.mark.parametrize("listed", [True, False])
async def test_a_paid_donation_is_credited_without_message_or_browser(db_session, campaign, gateway, listed):
    donation = await _donate(db_session, campaign, "DON-1")
    waiting = await _donate(db_session, campaign, "DON-2")
    gateway.paid["DON-1"] = "100.00"
    gateway.listed = [_row("DON-1")] if listed else []

    assert await check_pending_donations() == 1
    await db_session.refresh(donation)
    await db_session.refresh(waiting)
    await db_session.refresh(campaign)
    assert (donation.status, donation.reconciliation_reason) == ("SUCCEEDED", "scheduled_check")
    assert waiting.status == "PENDING"
    assert campaign.amount_raised == 98.0

    assert await check_pending_donations() == 0
    await db_session.refresh(campaign)
    assert campaign.amount_raised == 98.0


@pytest.mark.asyncio
async def test_a_message_that_arrives_while_the_job_asks_credits_once(db_session, campaign, gateway, integration_session_factory, monkeypatch):
    await _donate(db_session, campaign, "DON-1")
    gateway.paid["DON-1"] = "100.00"
    ask = gateway_check.hexai_service.get_collection_status

    async def message_first(reference):
        answer = await ask(reference)
        async with integration_session_factory() as other:
            await reconcile_donation_status(other, client_reference=reference, target_status="SUCCEEDED", source="WEBHOOK")
        return answer

    monkeypatch.setattr(gateway_check.hexai_service, "get_collection_status", message_first)
    assert await check_pending_donations() == 0
    await db_session.refresh(campaign)
    assert campaign.amount_raised == 98.0


@pytest.mark.asyncio
async def test_old_unpaid_donations_do_not_hold_up_a_new_one(db_session, campaign, gateway):
    new = await _donate(db_session, campaign, "NEW")
    for i in range(3 * MAX_REQUESTS):
        await _donate(db_session, campaign, f"OLD-{i}", age=timedelta(days=2))
    gateway.paid["NEW"] = "100.00"
    # Asked about a moment ago, and the old ones never.
    pending_donations._last_asked["NEW"] = datetime.now(UTC)

    assert await check_pending_donations() == 1
    await db_session.refresh(new)
    assert new.status == "SUCCEEDED"
    assert gateway.asked[0] == "NEW"


@pytest.mark.asyncio
async def test_every_open_donation_gets_its_turn_within_the_request_limit(db_session, campaign, gateway):
    for i in range(20):
        await _donate(db_session, campaign, f"OLD-{i}", age=timedelta(days=2))
    for run in range(1, 4):
        await check_pending_donations()
        assert len(gateway.asked) + len(gateway.pages) + gateway.refund_lists <= run * MAX_REQUESTS
    # Each was asked about once; again only after a day.
    assert sorted(gateway.asked) == sorted({f"OLD-{i}" for i in range(20)})


@pytest.mark.asyncio
async def test_many_new_donations_take_turns(db_session, campaign, gateway):
    for i in range(20):
        await _donate(db_session, campaign, f"NEW-{i}")
    await check_pending_donations()
    await check_pending_donations()
    assert set(gateway.asked) == {f"NEW-{i}" for i in range(20)}


@pytest.mark.asyncio
async def test_a_busy_day_is_read_page_by_page_but_not_without_end(db_session, campaign, gateway):
    donation = await _donate(db_session, campaign, "DON-1", age=timedelta(hours=5))
    pending_donations._last_asked["DON-1"] = datetime.now(UTC)  # only the list can find it now
    gateway.paid["DON-1"] = "100.00"
    gateway.listed = [_row(f"X-{i}") for i in range(150)] + [_row("DON-1", timedelta(hours=5))] + [_row(f"Y-{i}", timedelta(days=2)) for i in range(500)]
    assert await check_pending_donations() == 1
    assert gateway.pages == [0, 100]
    await db_session.refresh(donation)
    assert donation.status == "SUCCEEDED"

    await _donate(db_session, campaign, "DON-2")
    gateway.listed, gateway.pages[:] = [_row(f"X-{i}") for i in range(5000)], []
    await check_pending_donations()
    assert len(gateway.pages) == MAX_REQUESTS // 3


@pytest.mark.asyncio
async def test_what_the_job_leaves_alone(db_session, campaign, gateway):
    await _donate(db_session, campaign, "REJECTED", status="FAILED", reconciliation_source="MANUAL_ADMIN")
    await _donate(db_session, campaign, "TOO-OLD", age=timedelta(days=8))
    gateway.paid.update({"REJECTED": "100.00", "TOO-OLD": "100.00"})
    gateway.listed = [_row("REJECTED"), _row("TOO-OLD")]
    assert await check_pending_donations() == 0
    assert gateway.asked == []


@pytest.mark.asyncio
async def test_a_payment_that_does_not_fit_is_reported_once_and_not_credited(db_session, campaign, gateway, mails):
    donation = await _donate(db_session, campaign, "DON-1")
    good = await _donate(db_session, campaign, "DON-0")
    gateway.paid.update({"DON-1": "1.00", "DON-0": "100.00"})
    await check_pending_donations()
    await check_pending_donations()
    await db_session.refresh(donation)
    await db_session.refresh(good)
    assert (donation.status, good.status) == ("PENDING", "SUCCEEDED")
    assert mails == [("admin@example.com", "Kambeng: check payment DON-1")]


@pytest.mark.asyncio
async def test_one_bad_answer_does_not_stop_the_run_but_a_dead_gateway_does(db_session, campaign, gateway):
    for i in range(6):
        await _donate(db_session, campaign, f"DON-{i}")
    gateway.paid["DON-5"] = HexAIGatewayError(500, "x", "x")
    gateway.paid["DON-0"] = "100.00"
    assert await check_pending_donations() == 1

    gateway.asked.clear()
    gateway.down = True
    with pytest.raises(gateway_check.GatewayUnavailableError):
        await check_pending_donations()
    assert len(gateway.asked) == pending_donations.MAX_FAILURES


# --- the worker ---------------------------------------------------------------


def test_the_job_runs_every_five_minutes():
    job = {job.id: job for job in scheduler_worker.build_job_registry()}["check_pending_donations"]
    first = job.trigger.get_next_fire_time(None, NOW)
    assert job.trigger.get_next_fire_time(first, first + timedelta(seconds=1)) - first == timedelta(minutes=5)
    assert job.timeout_seconds < 300


@pytest.mark.asyncio
async def test_admins_hear_about_a_job_that_does_not_finish(db_session, campaign, mails, monkeypatch, integration_session_factory):
    monkeypatch.setattr(database, "AsyncSessionLocal", integration_session_factory)
    clock = [1000.0]
    monkeypatch.setattr(scheduler_worker, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    works = False

    async def func():
        if not works:
            raise RuntimeError("gateway down")

    job = scheduler_worker.Job(id="x", name="Check", func=func, trigger=None, max_attempts=1, alert_after_seconds=900)
    runner = scheduler_worker.JobRunner(jobs={"x": job}, _started=clock[0])
    consumer = asyncio.create_task(runner.consume(0))

    async def tick(seconds):
        clock[0] += seconds
        await runner.enqueue("x")
        await runner.queue.join()
        await asyncio.gather(*runner._alerts)
        return len(mails)

    try:
        assert await tick(300) == 0
        assert await tick(600) == 1  # nothing finished for 15 minutes
        assert mails[0] == ("admin@example.com", 'Kambeng: "Check" is not finishing')
        assert await tick(300) == 1  # not again at every run
        assert await tick(6 * 3600) == 2
        works = True
        await tick(300)
        assert await tick(300) == 2  # finished: quiet
        works = False
        assert await tick(1000) == 3  # a new problem is told at once
    finally:
        consumer.cancel()


# --- the donor's side ---------------------------------------------------------


@pytest.mark.asyncio
async def test_the_payment_page_may_ask_often_without_using_up_the_gateway(async_client, db_session, campaign, gateway, monkeypatch):
    await _donate(db_session, campaign, "DON-1")
    await _donate(db_session, campaign, "DON-2")
    clock = [1000.0]
    monkeypatch.setattr(payments, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    async def status(reference):
        return (await async_client.get(f"/api/payments/donations/{reference}/status")).json()["status"]

    for _ in range(3):
        assert await status("DON-1") == "PENDING"
    await status("DON-2")
    assert gateway.asked == ["DON-1", "DON-2"]
    gateway.paid["DON-1"] = "100.00"
    clock[0] += 15
    assert await status("DON-1") == "SUCCEEDED"


@pytest.mark.asyncio
@pytest.mark.parametrize("error, code, status", [
    (httpx.ReadTimeout(""), 200, "PENDING"),
    (httpx.RemoteProtocolError(""), 200, "PENDING"),
    (httpx.ConnectTimeout(""), 503, None),
])
async def test_no_answer_to_a_payment_code_leaves_the_donation_open(async_client, db_session, campaign, gateway, monkeypatch, error, code, status):
    donation = await _donate(
        db_session, campaign, "DON-1", provider="aps", gateway_transaction_id="t", gateway_request_token="r",
    )

    async def confirm(**_):
        raise error

    monkeypatch.setattr(payments.hexai_service, "confirm_collection", confirm)
    response = await async_client.post("/api/payments/aps/confirm", json={"client_reference": "DON-1", "otp": "1234"})
    assert (response.status_code, response.json().get("status")) == (code, status)
    await db_session.refresh(donation)
    assert donation.status == "PENDING"


@pytest.mark.asyncio
async def test_a_slow_gateway_asks_the_donor_to_wait(async_client, campaign, monkeypatch):
    async def initiate(**_):
        raise httpx.ReadTimeout("")

    monkeypatch.setattr(payments.hexai_service, "initiate_donation", initiate)
    response = await async_client.post("/api/payments/donate", json={"campaign_id": campaign.id, "amount": 100})
    assert response.status_code == 503
    assert "No money has been taken. Please wait a minute" in response.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("call", ["initiate", "confirm"])
async def test_payment_calls_wait_longer_than_five_seconds(monkeypatch, call):
    seen = []
    client = httpx.AsyncClient

    def handler(request):
        seen.append(request.extensions["timeout"]["read"])
        return httpx.Response(200, json={"data": {}})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handler), base_url="http://x", **kw))
    service = payments.HexAIPaymentService()
    service.base_url = "http://x"
    if call == "initiate":
        await service.initiate_donation(100, "DON-1", "Awa", "https://a", "https://b")
    else:
        await service.confirm_collection("t", "1", "r")
    assert seen == [45]
