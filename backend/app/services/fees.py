"""What each rail charges, and what Kambeng charges on top.

**Collections (money in).** The gateway takes all of its fees here, once. The
rate depends on the rail: mobile money (Wave, APS) costs 2%, and card payments
run over Waychit and cost 7% (5% for the card rail plus Kambeng's 2% rate).
These are floored, so the sub-dalasi difference comes out of the platform's
margin.

**Payouts (money out).** The gateway does not charge for a payout, so
`withdrawal_fee` is 0. The settings stay in case that changes; a percentage is
rounded up to the dalasi and `HEXAI_MINIMUM_WITHDRAWAL_FEE_GMD` is its floor.

**Kambeng's own commission** is a flat D10 per organizer withdrawal, per the
TOR — it is not a percentage. It is the only deduction at withdrawal, applied
in payments.py (the promotions engine can waive it for a campaign).

**Past donations keep their fee.** The fee is stored on the donation when it is
credited (`Donation.collection_fee`). Anything that looks at a credited
donation later must use `recorded_collection_fee`, never the current rate.

Every figure here comes back as a whole dalasi. See app/services/money.py
for the rounding rules.
"""

from app.core.config import settings
from app.models.donation import Donation
from app.services.money import ceil_dalasi, floor_dalasi

# Donation.provider values that run over the card rail. "waychit_card" is what
# the API accepts today; the others are tolerated so an older row or a renamed
# rail can't silently fall back to the cheaper mobile-money rate.
CARD_PROVIDERS = {"waychit_card", "waychit", "card"}

# Rates for donations credited before the fee was stored on the donation. They
# are history: do not change them when a rate changes.
PAST_CARD_COLLECTION_FEE_PERCENT = 0.06
PAST_COLLECTION_FEE_PERCENT = 0.02


def is_card_provider(provider: str | None) -> bool:
    return (provider or "").strip().lower() in CARD_PROVIDERS


def collection_fee_percent(provider: str | None) -> float:
    """The gateway's cut of a collection, as a rate, for this rail."""
    if is_card_provider(provider):
        return settings.HEXAI_CARD_COLLECTION_FEE_PERCENT
    return settings.HEXAI_COLLECTION_FEE_PERCENT


def _whole_fee(amount: float, rate: float) -> float:
    return min(floor_dalasi(amount * rate), float(amount))


def collection_fee(amount: float, provider: str | None) -> float:
    """The gateway's cut of a donation credited now, in whole dalasi."""
    return _whole_fee(amount, collection_fee_percent(provider))


def recorded_collection_fee(donation: Donation) -> float:
    """The fee a credited donation was charged, whatever the rates are today."""
    if donation.collection_fee is not None:
        return donation.collection_fee
    rate = PAST_CARD_COLLECTION_FEE_PERCENT if is_card_provider(donation.provider) else PAST_COLLECTION_FEE_PERCENT
    return _whole_fee(donation.amount, rate)


def withdrawal_fee(amount: float) -> float:
    """The gateway's cut of a payout, in whole dalasi. 0 with the default
    settings; otherwise the percentage rounded up, never below the minimum."""
    percentage_fee = ceil_dalasi(amount * settings.HEXAI_WITHDRAWAL_FEE_PERCENT)
    return max(percentage_fee, settings.HEXAI_MINIMUM_WITHDRAWAL_FEE_GMD)
