"""A fee goes up only after every user has had 14 full days' notice."""

from datetime import UTC, date, datetime, timedelta

import pytest
import pytest_asyncio
from resend.exceptions import ResendError
from sqlalchemy import select

import app.services.email_service as email_service
import app.services.fee_changes as fee_changes
from app.api.routes.auth import get_admin_user
from app.core.config import settings
from app.main import app as fastapi_app
from app.models.campaign import Campaign, CampaignMode
from app.models.donation import Donation
from app.models.fee_change import FeeChange, FeeNotice
from app.models.user import User
from app.services.campaign_audit import build_campaign_audit
from app.services.fees import FeeRule
from app.services.payment_reconciliation import reconcile_donation_status

SAVED = datetime(2027, 1, 1, 10, 0, tzinfo=UTC)
FIRST_DAY = date(2027, 1, 16)  # 15 January begins only 13 days and 14 hours later


class Clock:
    def __init__(self):
        self.now = SAVED

    def __call__(self):
        return self.now


class Mailbox:
    """The mail service. It remembers keys, as the real one does for a day."""

    def __init__(self):
        self.delivered: list[tuple[str, str, str]] = []
        self.keys: set[str] = set()
        self.answers: dict[str, tuple[str, str | None]] = {}
        self.before_answer = None

    def __call__(self, to, subject, html, key):
        answer = self.answers.get(to, ("sent", None))
        if answer[0] in ("sent", "unclear") and key not in self.keys:
            self.keys.add(key)
            self.delivered.append((to, subject, html))
        if self.before_answer:
            self.before_answer()
        return answer

    def to(self, email):
        return [subject for to, subject, _ in self.delivered if to == email]


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(fee_changes, "utc_now", clock)
    return clock


@pytest.fixture
def mailbox(monkeypatch):
    mailbox = Mailbox()
    monkeypatch.setattr(fee_changes, "deliver_notice", mailbox)
    return mailbox


@pytest_asyncio.fixture
async def users(db_session):
    def user(name, number, **extra):
        return User(full_name=name, email=f"{name}@example.com", wave_number=f"+22070000{number}", password_hash="x", **extra)

    users = [user("admin", "01", role="ADMIN"), user("awa", "02"), user("binta", "03"), user("left", "04", is_active=False)]
    db_session.add_all(users)
    await db_session.commit()
    fastapi_app.dependency_overrides[get_admin_user] = lambda: users[0]
    yield users
    fastapi_app.dependency_overrides.pop(get_admin_user, None)


async def _announce(client, starts_on=FIRST_DAY, percent=7, rail="card"):
    return await client.post(
        "/api/admin/fee-changes", json={"rail": rail, "new_percent": percent, "starts_on": str(starts_on)}
    )


async def _run_worker(db_session):
    await fee_changes.process_fee_notices(db_session, pause_seconds=0)


async def _listed(client):
    return (await client.get("/api/admin/fee-changes")).json()["items"][0]


async def _donate(db_session, campaign, reference, started, provider="waychit_card", amount=1000.0):
    db_session.add(Donation(
        campaign_id=campaign.id, client_reference=reference, amount=amount, status="PENDING",
        provider=provider, created_at=started,
    ))
    await db_session.commit()


async def _pay(db_session, reference):
    result = await reconcile_donation_status(
        db_session, client_reference=reference, target_status="SUCCEEDED", source="WEBHOOK"
    )
    return result["donation"].collection_fee


@pytest_asyncio.fixture
async def campaign(db_session, users):
    campaign = Campaign(user_id=users[1].id, title="Well", slug="well", description="", mode=CampaignMode.ONGOING, amount_raised=0.0)
    db_session.add(campaign)
    await db_session.commit()
    return campaign


# --- The date -------------------------------------------------------------


@pytest.mark.parametrize("now, first", [
    (datetime(2027, 1, 1, 0, 0, tzinfo=UTC), date(2027, 1, 15)),
    (datetime(2027, 1, 1, 0, 0, 1, tzinfo=UTC), date(2027, 1, 16)),
    (datetime(2027, 1, 1, 23, 59, tzinfo=UTC), date(2027, 1, 16)),
])
def test_the_first_day_leaves_14_full_days(now, first):
    assert fee_changes.first_allowed_start(now) == first


@pytest.mark.asyncio
async def test_a_start_less_than_14_full_days_away_is_refused(async_client, db_session, users, clock, mailbox):
    resp = await _announce(async_client, date(2027, 1, 15))
    assert resp.status_code == 400
    assert "16 January 2027" in resp.json()["detail"]
    assert (await db_session.execute(select(FeeNotice))).scalars().all() == []

    assert (await _announce(async_client, FIRST_DAY)).status_code == 201


@pytest.mark.asyncio
async def test_only_an_admin_can_announce(async_client, db_session):
    assert (await _announce(async_client)).status_code == 401
    assert (await async_client.get("/api/admin/fee-changes")).status_code == 401
    assert (await async_client.post("/api/admin/fee-changes/1/cancel")).status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize("percent", [-1, 100, 7.123])
async def test_a_rate_that_makes_no_sense_is_refused(async_client, users, clock, mailbox, percent):
    assert (await _announce(async_client, percent=percent)).status_code in (400, 422)


@pytest.mark.asyncio
async def test_a_second_change_of_the_same_rail_has_to_wait(async_client, users, clock, mailbox):
    assert (await _announce(async_client)).status_code == 201
    assert (await _announce(async_client)).status_code == 400
    assert (await _announce(async_client, date(2027, 3, 1), percent=8)).status_code == 400
    assert (await _announce(async_client, percent=3, rail="mobile_money")).status_code == 201


# --- The emails -----------------------------------------------------------


@pytest.mark.asyncio
async def test_every_active_user_gets_one_email(async_client, db_session, users, clock, mailbox):
    await _announce(async_client)
    for _ in range(3):
        await _run_worker(db_session)

    assert sorted(to for to, _, _ in mailbox.delivered) == ["admin@example.com", "awa@example.com", "binta@example.com"]
    _, subject, html = mailbox.delivered[0]
    assert subject == "The fee on card donations changes on 16 January 2027"
    for text in (
        "6%, rounded down to a whole dalasi",
        "7%, rounded up to a whole dalasi, and at least 1 GMD plus 5% of the donation",
        "a donation of 25 GMD", "22 GMD instead of 24 GMD",
        "a donation of 1,000 GMD", "930 GMD instead of 940 GMD",
    ):
        assert text in html

    change = await _listed(async_client)
    assert change["status"] == "ANNOUNCED"
    assert change["announcement"] == {"sent": 3, "refused": 0, "unclear": 0, "waiting": 0}


@pytest.mark.asyncio
async def test_a_worker_that_stops_in_the_middle_does_not_send_twice(async_client, db_session, users, clock, mailbox):
    await _announce(async_client)

    def stop():
        raise KeyboardInterrupt

    mailbox.before_answer = stop
    with pytest.raises(KeyboardInterrupt):
        await _run_worker(db_session)
    await db_session.rollback()
    assert len(mailbox.delivered) == 1

    mailbox.before_answer = None
    await _run_worker(db_session)  # too early for the one without an answer
    assert (await _listed(async_client))["announcement"]["waiting"] == 1
    clock.now += timedelta(minutes=10)
    await _run_worker(db_session)

    assert len(mailbox.delivered) == 3
    assert (await _listed(async_client))["announcement"]["sent"] == 3


@pytest.mark.asyncio
async def test_a_second_worker_leaves_an_email_on_its_way_alone(async_client, db_session, users, clock, monkeypatch):
    calls = []
    monkeypatch.setattr(fee_changes, "deliver_notice", lambda *args: calls.append(args) or ("unclear", "timeout"))
    await _announce(async_client)
    notice_id = await fee_changes._next_notice_id(db_session)
    await fee_changes._send_notice(db_session, notice_id)
    await fee_changes._send_notice(db_session, notice_id)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_an_unanswered_email_is_not_repeated_after_a_day(async_client, db_session, users, clock, mailbox):
    await _announce(async_client, date(2027, 2, 1))
    mailbox.answers["awa@example.com"] = ("unclear", "timeout")
    await _run_worker(db_session)
    clock.now += timedelta(days=2)
    mailbox.keys.clear()
    mailbox.answers.clear()
    await _run_worker(db_session)
    await _run_worker(db_session)

    assert len(mailbox.to("awa@example.com")) == 1
    change = await _listed(async_client)
    assert change["announcement"] == {"sent": 2, "refused": 0, "unclear": 1, "waiting": 0}


@pytest.mark.asyncio
async def test_a_refused_address_is_counted_and_does_not_hold_the_rest(async_client, db_session, users, clock, mailbox):
    db_session.add(User(full_name="No Address", email=None, wave_number="+2207000009", password_hash="x"))
    await db_session.commit()
    mailbox.answers["awa@example.com"] = ("refused", "Invalid address")
    await _announce(async_client)
    await _run_worker(db_session)

    change = await _listed(async_client)
    assert change["status"] == "ANNOUNCED"
    assert change["announcement"] == {"sent": 2, "refused": 2, "unclear": 0, "waiting": 0}
    assert {p["problem"] for p in change["problems"]} == {"Invalid address", "No email address"}


@pytest.mark.asyncio
async def test_the_start_moves_when_the_emails_go_out_late(async_client, db_session, users, clock, mailbox):
    await _announce(async_client)
    mailbox.answers = {f"{name}@example.com": ("failed", "daily quota exceeded") for name in ("admin", "awa", "binta")}
    await _run_worker(db_session)
    change = await _listed(async_client)
    assert change["status"] == "SENDING_EMAILS"
    assert change["problems"][0]["problem"] == "daily quota exceeded"

    clock.now = SAVED + timedelta(days=3)
    mailbox.answers = {}
    await _run_worker(db_session)
    change = await _listed(async_client)
    assert (change["planned_start"], change["starts_on"]) == ("2027-01-16", "2027-01-19")
    assert len(mailbox.delivered) == 3
    assert all("19 January 2027" in subject for _, subject, _ in mailbox.delivered)


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [("failed", "quota"), ("refused", "bad")])
async def test_a_change_nobody_was_told_about_does_not_start(async_client, db_session, users, clock, mailbox, answer):
    await _announce(async_client)
    mailbox.answers = {f"{name}@example.com": answer for name in ("admin", "awa", "binta")}
    await _run_worker(db_session)
    clock.now = datetime(2027, 1, 20, tzinfo=UTC)
    assert await fee_changes.collection_rule(db_session, "card") == FeeRule(0.06)
    fees = (await async_client.get("/api/fees")).json()
    assert fees["card"]["percent"] == 6
    assert fees["upcoming"][0]["starts_on"] == "2027-02-03"


# --- The rate -------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_new_rate_starts_by_itself(async_client, db_session, users, campaign, clock, mailbox):
    last_minute = datetime(2027, 1, 15, 23, 59, tzinfo=UTC)
    first_minute = datetime(2027, 1, 16, 0, 0, tzinfo=UTC)
    await _donate(db_session, campaign, "DON-PAID-BEFORE", SAVED)
    assert await _pay(db_session, "DON-PAID-BEFORE") == 60.0

    await _announce(async_client)
    await _run_worker(db_session)
    await _donate(db_session, campaign, "DON-LAST-MINUTE", last_minute)
    await _donate(db_session, campaign, "DON-FIRST-MINUTE", first_minute)
    await _donate(db_session, campaign, "DON-WAVE", first_minute, provider="wave")
    clock.now = first_minute + timedelta(hours=1)

    # Started before the change and paid after it: the old rate.
    assert await _pay(db_session, "DON-LAST-MINUTE") == 60.0
    assert await _pay(db_session, "DON-FIRST-MINUTE") == 70.0
    assert await _pay(db_session, "DON-WAVE") == 20.0

    await db_session.refresh(campaign)
    assert campaign.amount_raised == 940 + 940 + 930 + 980
    report = await build_campaign_audit(db_session, include_matched=True)
    assert report["campaigns"][0]["issues"] == []
    assert report["summary"]["fee_rate_card"] == 0.07


@pytest.mark.asyncio
async def test_the_settings_count_until_the_first_change_starts(async_client, db_session, users, clock, mailbox, monkeypatch):
    monkeypatch.setattr(settings, "HEXAI_CARD_COLLECTION_FEE_PERCENT", 0.05)
    await _announce(async_client)
    await _run_worker(db_session)
    old, new = "5%, rounded down to a whole dalasi", "7%, rounded up to a whole dalasi, and at least 1 GMD plus 5% of the donation"
    assert (await async_client.get("/api/fees")).json() == {
        "card": {"percent": 5, "fee": old},
        "mobile_money": {"percent": 2, "fee": "2%, rounded down to a whole dalasi"},
        "withdrawal_fee_gmd": 10,
        "upcoming": [{
            "rail": "card", "old_percent": 5, "new_percent": 7, "old_fee": old, "new_fee": new, "starts_on": "2027-01-16",
            "examples": [{"donation": 25, "before": 24, "after": 22}, {"donation": 1000, "before": 950, "after": 930}],
        }],
    }
    clock.now = datetime(2027, 1, 16, tzinfo=UTC)
    fees = (await async_client.get("/api/fees")).json()
    assert (fees["card"], fees["upcoming"]) == ({"percent": 7, "fee": new}, [])
    assert (await _listed(async_client))["status"] == "STARTED"

    # What was announced stays: new settings count from the next announcement.
    monkeypatch.setattr(settings, "HEXAI_CARD_MINIMUM_COLLECTION_FEE_GMD", 3.0)
    assert (await async_client.get("/api/fees")).json()["card"]["fee"] == new

    # A later change starts from the rate in force, not from the settings.
    assert (await _announce(async_client, date(2027, 3, 1), percent=8)).json()["old_percent"] == 7


@pytest.mark.asyncio
async def test_rounding_up_is_announced_for_mobile_money_too(async_client, db_session, users, campaign, clock, mailbox):
    """The percentage stays 2%, but a small gift loses more, so users are told."""
    preview = await async_client.get("/api/admin/fee-changes/preview", params={"rail": "mobile_money", "new_percent": 2})
    assert preview.json()["examples"] == [
        {"donation": 25, "before": 25, "after": 24}, {"donation": 1000, "before": 980, "after": 980},
    ]
    assert (await _announce(async_client, percent=2, rail="mobile_money")).status_code == 201
    await _run_worker(db_session)
    html = mailbox.delivered[0][2]
    assert "2%, rounded up to a whole dalasi, and at least 1 GMD" in html
    assert "24 GMD instead of 25 GMD" in html
    assert "still gets 980 GMD" in html

    first_minute = datetime(2027, 1, 16, 0, 0, tzinfo=UTC)
    await _donate(db_session, campaign, "DON-OLD", SAVED, provider="wave", amount=125.0)
    await _donate(db_session, campaign, "DON-NEW", first_minute, provider="wave", amount=125.0)
    await _donate(db_session, campaign, "DON-SMALL", first_minute, provider="wave", amount=10.0)
    await _donate(db_session, campaign, "DON-CARD", first_minute, amount=25.0)
    clock.now = first_minute
    assert await _pay(db_session, "DON-OLD") == 2.0
    assert await _pay(db_session, "DON-NEW") == 3.0
    assert await _pay(db_session, "DON-SMALL") == 1.0
    assert await _pay(db_session, "DON-CARD") == 1.0  # the card fee was not announced
    report = await build_campaign_audit(db_session, include_matched=True)
    assert report["campaigns"][0]["issues"] == []

    # The same fee again is no change.
    assert (await _announce(async_client, date(2027, 3, 1), percent=2, rail="mobile_money")).status_code == 400


# --- Cancelling -----------------------------------------------------------


@pytest.mark.asyncio
async def test_cancelling_tells_only_the_users_who_were_told(async_client, db_session, users, clock, mailbox):
    change_id = (await _announce(async_client)).json()["id"]
    mailbox.answers["awa@example.com"] = ("failed", "quota")
    await _run_worker(db_session)
    assert [to for to, _, _ in mailbox.delivered] == ["admin@example.com"]

    resp = await async_client.post(f"/api/admin/fee-changes/{change_id}/cancel")
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "CANCELLED"
    assert resp.json()["announcement"]["waiting"] == 0
    assert resp.json()["cancellation"]["waiting"] == 1
    assert (await async_client.get("/api/fees")).json()["upcoming"] == []

    mailbox.answers = {}
    for _ in range(2):
        await _run_worker(db_session)
    assert mailbox.to("admin@example.com") == [
        "The fee on card donations changes on 16 January 2027", "The fee on card donations stays the same",
    ]
    assert mailbox.to("awa@example.com") == mailbox.to("binta@example.com") == []

    clock.now = datetime(2027, 2, 1, tzinfo=UTC)
    assert await fee_changes.collection_rule(db_session, "card") == FeeRule(0.06)
    assert (await async_client.post(f"/api/admin/fee-changes/{change_id}/cancel")).status_code == 409
    assert (await _announce(async_client, date(2027, 3, 1))).status_code == 201


@pytest.mark.asyncio
async def test_a_user_told_while_the_change_is_cancelled_hears_about_it(
    async_client, db_session, users, clock, mailbox, integration_session_factory
):
    """The announcement was on its way when the admin cancelled."""
    await _announce(async_client)
    mailbox.answers = {"admin@example.com": ("unclear", "timeout")}
    await _run_worker(db_session)
    change = (await db_session.execute(select(FeeChange))).scalars().one()
    await fee_changes.cancel_fee_change(db_session, change.id, users[0])

    mailbox.answers = {}
    clock.now += timedelta(minutes=10)
    for _ in range(2):
        await _run_worker(db_session)
    assert mailbox.to("admin@example.com")[-1] == "The fee on card donations stays the same"
    assert len(mailbox.delivered) == 2


@pytest.mark.asyncio
async def test_a_started_change_cannot_be_cancelled(async_client, db_session, users, clock, mailbox):
    change_id = (await _announce(async_client)).json()["id"]
    await _run_worker(db_session)
    clock.now = datetime(2027, 1, 16, tzinfo=UTC)
    resp = await async_client.post(f"/api/admin/fee-changes/{change_id}/cancel")
    assert resp.status_code == 409
    assert "already started" in resp.json()["detail"]


# --- What the mail service says -------------------------------------------


@pytest.mark.parametrize("code, kind, message, outcome", [
    (422, "validation_error", "Invalid `to` field.", "refused"),
    (422, "validation_error", "Invalid `from` field.", "failed"),
    (400, "validation_error", "API key is invalid", "failed"),
    (403, "validation_error", "The domain is not verified.", "failed"),
    (429, "daily_quota_exceeded", "Daily quota exceeded", "failed"),
    (429, "rate_limit_exceeded", "Too many requests", "failed"),
    (500, "HttpClientError", "Request failed: timeout", "unclear"),
    (409, "concurrent_idempotent_requests", "In progress", "unclear"),
    (409, "invalid_idempotent_request", "Key used before", "sent"),
])
def test_the_answer_of_the_mail_service(monkeypatch, code, kind, message, outcome):
    calls = []

    def send(params, options):
        calls.append((params["to"], options))
        raise ResendError(code=code, error_type=kind, message=message, suggested_action="")

    monkeypatch.setattr(settings, "RESEND_API_KEY", "made-up")
    monkeypatch.setattr(settings, "ENVIRONMENT", "dev")
    monkeypatch.setattr(email_service.resend.Emails, "send", send)
    assert email_service.deliver_notice("awa@example.com", "Hi", "<p>Hi</p>", "key-1")[0] == outcome
    assert calls == [("awa@example.com", {"idempotency_key": "key-1"})]
