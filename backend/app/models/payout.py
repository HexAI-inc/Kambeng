from sqlalchemy import Column, Integer, String, Float, ForeignKey, DateTime
from sqlalchemy.sql import func
from sqlalchemy.orm import relationship
from app.db.database import Base

class Payout(Base):
    __tablename__ = "payouts"

    id = Column(Integer, primary_key=True, index=True)
    campaign_id = Column(Integer, ForeignKey("campaigns.id"))
    
    # HexAI details
    # Also sent as the idempotency-key, so every attempt at this payout must reuse it.
    client_reference = Column(String, unique=True, index=True) # e.g., OUT-12345
    
    # Fee Breakdown fields (NEW)
    gross_amount = Column(Float)  # The total requested withdrawal before fees
    hexai_fee = Column(Float, default=0.0)  # Gateway fee on the payout (0 since all gateway fees are taken at collection)
    platform_commission = Column(Float, default=0.0)  # Platform fixed commission (D10)
    net_amount = Column(Float)  # The actual amount sent to user (gross - hexai_fee - platform_commission)
    
    # Legacy compatibility field (will be deprecated)
    amount = Column(Float, nullable=True)  # The net amount sent to the user (after your 2% fee)

    # HPG's own transaction id for this payout (from /payouts/send's
    # response) — needed to call /payouts/{id}/reverse, since that endpoint
    # takes HPG's id, not our client_reference.
    gateway_transaction_id = Column(String, nullable=True)
    reversed_at = Column(DateTime(timezone=True), nullable=True)
    # When we last asked HPG to send this payout, set before the call. With no
    # gateway_transaction_id it means HPG's answer never arrived. Null on
    # payouts older than this column.
    gateway_requested_at = Column(DateTime(timezone=True), nullable=True)

    # Promotions engine — set if a campaign/withdrawal-level fee waiver
    # (Founding Campaigns, referral reward, NGO onboarding, rebate) applied.
    # use_alter breaks the payouts<->promo_applications FK cycle, same as
    # donations.promo_application_id (see that model for the full note).
    promo_application_id = Column(
        Integer,
        ForeignKey("promo_applications.id", use_alter=True, name="fk_payouts_promo_application_id"),
        nullable=True,
    )

    status = Column(String, default="PENDING") # PENDING, SUCCEEDED, FAILED

    # Who moved the money and where it went. For organization campaigns the
    # recipient is the organization's verified payout number, not the
    # requester's, and a second manager may have approved it.
    recipient_wave_number = Column(String, nullable=True)
    requested_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    approved_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    # Set once the "post your receipts" reminder has gone out for this payout.
    receipt_reminder_sent_at = Column(DateTime(timezone=True), nullable=True)
    
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    # Relationships
    campaign = relationship("Campaign", back_populates="payouts")