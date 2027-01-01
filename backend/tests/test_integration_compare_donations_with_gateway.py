import pytest

from app.models.donation import Donation
from scripts import compare_donations_with_gateway as script


@pytest.mark.asyncio
async def test_it_lists_every_difference_and_changes_nothing(db_session, monkeypatch, capsys):
    db_session.add_all([
        Donation(campaign_id=1, client_reference=ref, amount=100.0, status=status)
        for ref, status in [("OK", "SUCCEEDED"), ("OPEN", "PENDING"), ("GHOST", "SUCCEEDED"), ("UNPAID", "SUCCEEDED"),
                            ("LATE", "FAILED"), ("OTHER", "SUCCEEDED"), ("BACK", "SUCCEEDED"), ("BOOKED", "REFUNDED")]
    ])
    await db_session.commit()
    rows = [("OK", "SUCCEEDED", "100"), ("OPEN", "PENDING", "100"), ("UNPAID", "PENDING", "100"),
            ("LATE", "SUCCEEDED", "100"), ("LATE", "FAILED", "100"), ("OTHER", "SUCCEEDED", "10"),
            ("BACK", "REFUNDED", "100"), ("BOOKED", "REFUNDED", "100")]
    rows = [{"client_reference": r, "status": s, "amount": a, "currency": "GMD"} for r, s, a in rows]

    async def list_collections(*, limit, offset):
        return {"data": rows[offset:offset + 4]}  # two pages

    class Session:
        async def __aenter__(self):
            return db_session

        async def __aexit__(self, *_):
            pass

    monkeypatch.setattr("app.services.gateway_check.hexai_service.list_collections", list_collections)
    monkeypatch.setattr(script, "AsyncSessionLocal", Session)
    assert await script.compare() == 5
    lines = [" ".join(line.split(" campaign")[0].split()) for line in capsys.readouterr().out.splitlines()[:5]]
    assert lines == [
        "PAID HERE, NOT THERE GHOST", "PAID HERE, NOT THERE UNPAID", "PAID THERE, NOT HERE LATE", "AMOUNT DIFFERS OTHER",
        "REFUNDED THERE ONLY BACK",
    ]
    assert not db_session.dirty
