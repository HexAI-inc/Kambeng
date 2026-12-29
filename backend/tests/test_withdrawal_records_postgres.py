"""Withdrawals against a real PostgreSQL, with requests that really overlap.

SQLite ignores SELECT ... FOR UPDATE, so these need a throwaway database:

    docker run -d --name kambeng-test-db -e POSTGRES_PASSWORD=postgres \
        -e POSTGRES_DB=kambeng_test -p 127.0.0.1:55451:5432 postgres:16-alpine
    TEST_POSTGRES_URL=postgresql+asyncpg://postgres:postgres@127.0.0.1:55451/kambeng_test pytest

Everything in that database is wiped: the schema is rebuilt from the Alembic
migrations, the way production's is.
"""

import asyncio
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from conftest import seed_backing_donation
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.future import select

import app.api.routes.payments as payments_router
from app.api.routes.auth import get_current_user
from app.db.database import get_db
from app.main import app as fastapi_app
from app.models.campaign import Campaign, CampaignMode
from app.models.payout import Payout
from app.models.user import User
from app.services.payout_service import apply_payout_status, settle_payout

POSTGRES_URL = os.environ.get("TEST_POSTGRES_URL", "")
pytestmark = pytest.mark.skipif(not POSTGRES_URL, reason="TEST_POSTGRES_URL is not set")


@pytest_asyncio.fixture
async def pg_sessions():
    engine = create_async_engine(POSTGRES_URL)
    async with engine.begin() as conn:
        await conn.execute(text("DROP SCHEMA public CASCADE"))
        await conn.execute(text("CREATE SCHEMA public"))
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=Path(__file__).resolve().parents[1],
        env={**os.environ, "DATABASE_URL": POSTGRES_URL},
        check=True,
        capture_output=True,
    )
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest_asyncio.fixture
async def pg_client(pg_sessions):
    async def _get_db():
        async with pg_sessions() as session:
            yield session

    fastapi_app.dependency_overrides[get_db] = _get_db
    async with AsyncClient(transport=ASGITransport(app=fastapi_app), base_url="http://test") as client:
        yield client
    fastapi_app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def campaign(pg_sessions):
    """A campaign holding 1,000 GMD; requests are made as its owner."""
    async with pg_sessions() as session:
        user = User(
            full_name="Owner", email="owner@example.com", wave_number="+2207000999",
            password_hash="x", kyc_status="APPROVED",
        )
        session.add(user)
        await session.commit()
        row = Campaign(
            user_id=user.id, title="Camp", slug="camp", description="", mode=CampaignMode.ONGOING, amount_raised=1000.0,
        )
        session.add(row)
        await session.commit()
        await seed_backing_donation(session, row)

    async def _current_user():
        return user

    fastapi_app.dependency_overrides[get_current_user] = _current_user
    return row


@pytest.fixture
def gateway(monkeypatch):
    """HPG, slow enough that requests sent together overlap. Records what it was asked to pay."""
    paid: list[dict] = []

    async def verify_payout_recipient(**kwargs):
        await asyncio.sleep(0.1)
        return {"data": {"name_match": True}}

    async def initiate_payout(requested_amount, recipient_mobile, payout_reference, recipient_name):
        paid.append({"reference": payout_reference, "amount": requested_amount})
        await asyncio.sleep(0.2)
        return {"data": {"transaction_id": f"tx-{payout_reference}", "status": "PROCESSING"}}, requested_amount

    # Hold the gap between checking the balance and saving the withdrawal open,
    # so requests that aren't kept apart are certain to meet in it.
    check_balance = payments_router._check_balance

    async def slow_check_balance(*args):
        await check_balance(*args)
        await asyncio.sleep(0.2)

    monkeypatch.setattr(payments_router, "_check_balance", slow_check_balance)
    monkeypatch.setattr(payments_router.hexai_service, "verify_payout_recipient", verify_payout_recipient)
    monkeypatch.setattr(payments_router.hexai_service, "initiate_payout", initiate_payout)
    return paid


async def _payouts(pg_sessions) -> list[Payout]:
    async with pg_sessions() as session:
        return list((await session.execute(select(Payout).order_by(Payout.id))).scalars().all())


async def test_full_balance_requested_twice_at_once_pays_once(pg_client, pg_sessions, campaign, gateway):
    body = {"campaign_id": campaign.id, "amount": 1000}
    await asyncio.gather(*(pg_client.post("/api/payments/withdraw", json=body) for _ in range(5)))

    assert len(gateway) == 1
    assert [p.gross_amount for p in await _payouts(pg_sessions)] == [1000.0]


async def test_different_amounts_at_once_stay_within_the_balance(pg_client, pg_sessions, campaign, gateway):
    responses = await asyncio.gather(*(
        pg_client.post("/api/payments/withdraw", json={"campaign_id": campaign.id, "amount": amount})
        for amount in (600, 700, 800)
    ))

    assert sorted(r.status_code for r in responses) == [200, 400, 400]
    assert len(gateway) == 1
    assert len(await _payouts(pg_sessions)) == 1


async def test_withdrawal_is_saved_before_the_gateway_is_called(pg_client, pg_sessions, campaign, gateway, monkeypatch):
    seen: list[str] = []

    async def initiate_payout(requested_amount, recipient_mobile, payout_reference, recipient_name):
        # A separate connection only sees what has been committed.
        seen.extend(p.client_reference for p in await _payouts(pg_sessions) if p.status == "PENDING")
        assert payout_reference in seen
        raise httpx.ReadTimeout("no reply")

    monkeypatch.setattr(payments_router.hexai_service, "initiate_payout", initiate_payout)
    response = await pg_client.post("/api/payments/withdraw", json={"campaign_id": campaign.id, "amount": 1000})

    assert response.status_code == 200, response.text
    assert len(seen) == 1
    summary = await pg_client.get(f"/api/payments/withdraw/summary/{campaign.id}")
    assert summary.json()["available_balance"] == 0


async def _unanswered_payout(pg_client, pg_sessions, campaign, monkeypatch) -> Payout:
    """A withdrawal the gateway never answered, long enough ago to act on."""
    working = payments_router.hexai_service.initiate_payout

    async def no_answer(**kwargs):
        raise httpx.ConnectTimeout("no route")

    monkeypatch.setattr(payments_router.hexai_service, "initiate_payout", no_answer)
    await pg_client.post("/api/payments/withdraw", json={"campaign_id": campaign.id, "amount": 1000})
    monkeypatch.setattr(payments_router.hexai_service, "initiate_payout", working)
    async with pg_sessions() as session:
        await session.execute(update(Payout).values(gateway_requested_at=datetime.now(UTC) - timedelta(minutes=11)))
        await session.commit()
    return (await _payouts(pg_sessions))[0]


async def test_retries_at_once_send_the_payout_again_only_once(pg_client, pg_sessions, campaign, gateway, monkeypatch):
    payout = await _unanswered_payout(pg_client, pg_sessions, campaign, monkeypatch)

    async def no_record(reference):
        await asyncio.sleep(0.1)
        return None

    monkeypatch.setattr(payments_router.hexai_service, "find_payout", no_record)
    body = {"campaign_id": campaign.id, "amount": 1000}
    responses = await asyncio.gather(*(pg_client.post("/api/payments/withdraw", json=body) for _ in range(5)))

    assert {r.json()["client_reference"] for r in responses} == {payout.client_reference}
    assert [sent["reference"] for sent in gateway] == [payout.client_reference]


async def test_webhook_during_a_status_check_is_not_overwritten(pg_client, pg_sessions, campaign, gateway, monkeypatch):
    payout = await _unanswered_payout(pg_client, pg_sessions, campaign, monkeypatch)

    async def confirmed_meanwhile(reference):
        async with pg_sessions() as other:
            await apply_payout_status(other, await other.get(Payout, payout.id), "SUCCEEDED", source="WEBHOOK")
        return None

    monkeypatch.setattr(payments_router.hexai_service, "find_payout", confirmed_meanwhile)
    async with pg_sessions() as session:
        loaded = await session.get(Payout, payout.id)
        _, applied = await settle_payout(session, loaded, payments_router.hexai_service, source="POLL")

    assert applied is False
    assert [p.status for p in await _payouts(pg_sessions)] == ["SUCCEEDED"]
