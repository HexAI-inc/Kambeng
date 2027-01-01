"""A paid donation is saved in one write, before its campaign is read."""

import pytest
from sqlalchemy import event

from app.models.campaign import Campaign, CampaignMode
from app.models.donation import Donation
from app.models.ledger import TransactionLedger, TransactionStatus, TransactionType
from app.models.user import User
from app.services.payment_reconciliation import reconcile_donation_status


@pytest.mark.asyncio
async def test_a_paid_donation_is_saved_in_one_write(db_session):
    owner = User(full_name="Awa", email="awa@example.com", wave_number="+2207000002", password_hash="x")
    db_session.add(owner)
    await db_session.commit()
    campaign = Campaign(user_id=owner.id, title="Well", slug="well", description="", mode=CampaignMode.ONGOING, amount_raised=0.0)
    db_session.add(campaign)
    await db_session.commit()
    donation = Donation(campaign_id=campaign.id, client_reference="DON-1", amount=1000.0, status="PENDING", provider="wave")
    ledger = TransactionLedger(
        campaign_id=campaign.id, transaction_type=TransactionType.DONATION, status=TransactionStatus.PENDING,
        gross_amount=1000.0, net_amount=1000.0, external_reference="DON-1",
    )
    db_session.add_all([donation, ledger])
    await db_session.commit()

    writes = []
    engine = db_session.get_bind()

    def note(conn, cursor, statement, *rest):
        if statement.startswith("UPDATE"):
            writes.append(statement.split()[1])

    event.listen(engine, "before_cursor_execute", note)
    try:
        await reconcile_donation_status(db_session, client_reference="DON-1", target_status="SUCCEEDED", source="WEBHOOK")
    finally:
        event.remove(engine, "before_cursor_execute", note)

    assert sorted(writes) == ["campaigns", "donations", "transaction_ledgers"]
    assert (donation.collection_fee, campaign.amount_raised) == (20.0, 980.0)
