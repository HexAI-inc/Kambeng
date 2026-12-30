"""What each rail charges, and what Kambeng charges on top.

**Collections (money in).** The gateway takes all of its fees here, once. The
rate depends on the rail: mobile money (Wave, APS) costs 2%, and card payments
run over Waychit and cost 6%, both rounded down to the dalasi.

**Payouts (money out).** The gateway does not charge for a payout, so
`withdrawal_fee` is 0. The settings stay in case that changes; a percentage is
rounded up to the dalasi and `HEXAI_MINIMUM_WITHDRAWAL_FEE_GMD` is its floor.

**Kambeng's own commission** is a flat D10 per organizer withdrawal, per the
TOR — it is not a percentage. It is the only deduction at withdrawal, applied
in payments.py (the promotions engine can waive it for a campaign).

**Fees change with notice.** The settings hold the starting rates. After that
an admin announces a change and it starts by itself on its date (see
app/services/fee_changes.py). From the first change of a rail its fee rounds
up and has a minimum, so a campaign is never credited more than the gateway
holds for it.

**Past donations keep their fee.** The fee is stored on the donation when it is
credited (`Donation.collection_fee`). Anything that looks at a credited
donation later must use `recorded_collection_fee`, never the current rate.

Every figure here comes back as a whole dalasi. See app/services/money.py
for the rounding rules.
"""

from dataclasses import dataclass

from app.core.config import settings
from app.models.donation import Donation
from app.services.money import ceil_dalasi, floor_dalasi

# Donation.provider values that run over the card rail. "waychit_card" is what
# the API accepts today; the others are tolerated so an older row or a renamed
# rail can't silently fall back to the cheaper mobile-money rate.
CARD_PROVIDERS = {"waychit_card", "waychit", "card"}

RAIL_CARD = "card"
RAIL_MOBILE_MONEY = "mobile_money"

# Rates for donations credited before the fee was stored on the donation, always
# rounded down. They are history: do not change them when a rate changes.
PAST_CARD_COLLECTION_FEE_PERCENT = 0.06
PAST_COLLECTION_FEE_PERCENT = 0.02


def is_card_provider(provider: str | None) -> bool:
    return (provider or "").strip().lower() in CARD_PROVIDERS


def rail_of(provider: str | None) -> str:
    return RAIL_CARD if is_card_provider(provider) else RAIL_MOBILE_MONEY


@dataclass(frozen=True)
class FeeRule:
    """How the fee on a donation is worked out: a share of the gift, or the
    minimum fee when that is higher, in whole dalasi."""

    rate: float  # 0.06 is 6%
    rounds_up: bool = False
    minimum_gmd: float = 0.0
    minimum_rate: float = 0.0  # added to minimum_gmd, as a share of the gift

    def fee(self, amount: float) -> float:
        fee = max(amount * self.rate, self.minimum_gmd + amount * self.minimum_rate)
        return min(ceil_dalasi(fee) if self.rounds_up else floor_dalasi(fee), float(amount))


def starting_rule(rail: str) -> FeeRule:
    """The rate from the settings, rounded down. It counts until the first
    announced change of this rail starts; ask fee_changes.collection_rule for
    the rule in force."""
    if rail == RAIL_CARD:
        return FeeRule(settings.HEXAI_CARD_COLLECTION_FEE_PERCENT)
    return FeeRule(settings.HEXAI_COLLECTION_FEE_PERCENT)


def announced_rule(rail: str, rate: float) -> FeeRule:
    """What a newly announced rate comes with: the rail's minimum fee, and
    rounding up."""
    if rail == RAIL_CARD:
        return FeeRule(rate, True, settings.HEXAI_CARD_MINIMUM_COLLECTION_FEE_GMD, settings.HEXAI_CARD_MINIMUM_COLLECTION_FEE_PERCENT)
    return FeeRule(rate, True, settings.HEXAI_MINIMUM_COLLECTION_FEE_GMD, settings.HEXAI_MINIMUM_COLLECTION_FEE_PERCENT)


def recorded_collection_fee(donation: Donation) -> float:
    """The fee a credited donation was charged, whatever the rates are today."""
    if donation.collection_fee is not None:
        return donation.collection_fee
    rate = PAST_CARD_COLLECTION_FEE_PERCENT if is_card_provider(donation.provider) else PAST_COLLECTION_FEE_PERCENT
    return FeeRule(rate).fee(donation.amount)


def withdrawal_fee(amount: float) -> float:
    """The gateway's cut of a payout, in whole dalasi. 0 with the default
    settings; otherwise the percentage rounded up, never below the minimum."""
    percentage_fee = ceil_dalasi(amount * settings.HEXAI_WITHDRAWAL_FEE_PERCENT)
    return max(percentage_fee, settings.HEXAI_MINIMUM_WITHDRAWAL_FEE_GMD)
