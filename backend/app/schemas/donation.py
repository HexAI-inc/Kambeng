from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

from app.schemas.money import DonationAmount
from typing import Literal, Optional
from datetime import datetime

# Gateway-supported rails for /collections/initiate (see HPG API reference).
DonationProvider = Literal["wave", "waychit_card", "aps"]

# Waychit Card requires a customer_email on the gateway's side (an identity
# step) — confirmed via its explicit error ("Waychit card sessions require
# a customer email"), undocumented in HPG's public API reference. APS does
# NOT require it (confirmed) — its "authorize-customer ... Validation
# errors" failure was something else (see customer_mobile handling below).
PROVIDERS_REQUIRING_EMAIL = {"waychit_card"}

class DonationBase(BaseModel):
    amount: float = Field(..., gt=0, description="Donation amount must be greater than 0")
    donor_name: Optional[str] = "Anonymous"
    message: Optional[str] = None

class DonationCreate(DonationBase):
    # Whole dalasi only — see app/schemas/money.py. Overridden here rather
    # than on DonationBase so DonationRead can still serialize legacy rows.
    amount: DonationAmount = Field(..., gt=0, description="Donation amount in whole dalasi, at least the platform minimum")
    campaign_id: int
    goal_id: Optional[int] = None
    # "Class of 2009" — kept only when the campaign has its class board on.
    # Up to a few years ahead so current pupils can give too.
    graduating_class: Optional[int] = Field(default=None, ge=1940, le=datetime.now().year + 8)
    provider: Optional[DonationProvider] = None
    # Required only for provider="aps" — APS texts the OTP to this number.
    customer_mobile: Optional[str] = Field(default=None, max_length=20)
    # Required for provider in {"aps", "waychit_card"} — see note above.
    customer_email: Optional[EmailStr] = None

    @field_validator("provider")
    @classmethod
    def normalize_provider(cls, value: str | None) -> str | None:
        return value.lower() if value else None

    @model_validator(mode="after")
    def require_mobile_for_aps(self) -> "DonationCreate":
        if self.provider == "aps" and not (self.customer_mobile or "").strip():
            raise ValueError("customer_mobile is required for APS donations")
        return self

    @model_validator(mode="after")
    def require_email_for_card(self) -> "DonationCreate":
        if self.provider in PROVIDERS_REQUIRING_EMAIL and not self.customer_email:
            raise ValueError(f"customer_email is required for {self.provider} donations")
        return self


class ApsConfirmRequest(BaseModel):
    client_reference: str
    otp: str = Field(..., min_length=4, max_length=10)


class ApsConfirmResponse(BaseModel):
    status: str  # SUCCEEDED | FAILED | PENDING (no answer yet)
    client_reference: str

class DonationRead(DonationBase):
    id: int
    campaign_id: int
    goal_id: Optional[int] = None
    graduating_class: Optional[int] = None
    client_reference: str # The DON-12345 reference sent to HexAI
    status: str # PENDING, SUCCEEDED, FAILED, REFUNDED
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class PublicDonor(BaseModel):
    """Set only when the donor gave under their own account name."""
    id: int
    handle: Optional[str] = None
    avatar_url: Optional[str] = None


class PublicDonationRead(BaseModel):
    """A successful donation as shown on the public campaign page."""
    id: int
    amount: float
    donor_name: Optional[str] = None
    message: Optional[str] = None
    graduating_class: Optional[int] = None
    created_at: datetime
    donor: Optional[PublicDonor] = None


class DonationManualApproveRequest(BaseModel):
    reason: Optional[str] = None


class DonationManualRejectRequest(BaseModel):
    reason: str = Field(..., min_length=2, description="Reason why the payment is being rejected")


class DonationReconciliationResponse(BaseModel):
    client_reference: str
    donation_status: str
    previous_status: str
    idempotent: bool
    source: str
    reason: Optional[str] = None
    reconciled_by_admin_id: Optional[int] = None
    reconciled_at: Optional[datetime] = None