from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field

Rail = Literal["card", "mobile_money"]


class FeeExample(BaseModel):
    donation: float
    before: float
    after: float


class FeeComparison(BaseModel):
    """The fee of a rail before and after a change. The texts are ready to show."""

    rail: Rail
    old_percent: float
    new_percent: float
    old_fee: str
    new_fee: str
    examples: list[FeeExample]


class UpcomingFeeChange(FeeComparison):
    starts_on: date


class RailFee(BaseModel):
    percent: float
    fee: str


class FeesResponse(BaseModel):
    card: RailFee
    mobile_money: RailFee
    withdrawal_fee_gmd: float
    upcoming: list[UpcomingFeeChange]


class FeeChangeCreate(BaseModel):
    rail: Rail
    new_percent: Decimal = Field(..., ge=0, lt=100, decimal_places=2, description="7 means 7%")
    starts_on: date


class NoticeCounts(BaseModel):
    sent: int
    refused: int
    unclear: int
    waiting: int


class NoticeProblem(BaseModel):
    email: str | None
    problem: str


class FeeChangeRead(UpcomingFeeChange):
    id: int
    planned_start: date
    status: Literal["SENDING_EMAILS", "ANNOUNCED", "STARTED", "CANCELLED"]
    created_at: datetime
    created_by: str | None
    announcement: NoticeCounts
    cancellation: NoticeCounts
    problems: list[NoticeProblem]


class FeeChangeList(BaseModel):
    first_allowed_start: date
    active_users: int
    items: list[FeeChangeRead]
