"""Rail fees and the whole-dalasi rounding policy.

Collections: card payments run over Waychit at 6%, mobile money (Wave, APS)
at 2%, both floored. Payouts: the gateway charges nothing, so the only
deduction is Kambeng's flat D10 commission per the TOR.
"""

import pytest

from app.core.config import Settings, settings
from app.models.donation import Donation
from app.services.fees import (
    FeeRule,
    announced_rule,
    rail_of,
    recorded_collection_fee,
    starting_rule,
    withdrawal_fee,
)
from app.services.money import ceil_dalasi, floor_dalasi, require_whole_dalasi, to_bututs


@pytest.mark.parametrize("provider", ["waychit_card", "WAYCHIT_CARD", "card", "waychit"])
def test_card_rails_start_at_six_percent(provider):
    assert rail_of(provider) == "card"
    assert starting_rule("card") == FeeRule(0.06)


@pytest.mark.parametrize("provider", ["wave", "aps", None, ""])
def test_mobile_money_rails_start_at_two_percent(provider):
    assert rail_of(provider) == "mobile_money"
    assert starting_rule("mobile_money") == FeeRule(0.02)


def test_card_and_wave_donation_fees():
    assert FeeRule(0.06).fee(2000) == 120.0
    assert FeeRule(0.06).fee(1000) == 60.0
    assert FeeRule(0.02).fee(1000) == 20.0


@pytest.mark.parametrize("rail, rate", [("card", 0.08), ("card", 0.06), ("mobile_money", 0.02)])
def test_an_announced_fee_covers_the_percentage_and_the_minimum(rail, rate):
    """Whole dalasi, never below either of the two, and never a full dalasi
    more than the higher one."""
    rule = announced_rule(rail, rate)
    for amount in range(10, 5001):
        fee = to_bututs(rule.fee(amount))
        needed = max(to_bututs(amount * rate), to_bututs(rule.minimum_gmd + amount * rule.minimum_rate))
        assert fee % 100 == 0, amount
        assert 0 <= fee - needed < 100, amount


@pytest.mark.parametrize(
    "rail, rate, fees",
    [
        ("card", 0.08, {10: 2, 25: 3, 50: 4, 100: 8, 125: 10, 1000: 80, 2000: 160}),
        ("mobile_money", 0.02, {10: 1, 25: 1, 50: 1, 51: 2, 100: 2, 125: 3, 1000: 20}),
    ],
)
def test_announced_fees(rail, rate, fees):
    assert {amount: announced_rule(rail, rate).fee(amount) for amount in fees} == fees


def test_the_minimum_fee_is_a_setting_per_rail(monkeypatch):
    monkeypatch.setattr(settings, "HEXAI_CARD_MINIMUM_COLLECTION_FEE_GMD", 4.0)
    monkeypatch.setattr(settings, "HEXAI_CARD_MINIMUM_COLLECTION_FEE_PERCENT", 0.0)
    assert announced_rule("card", 0.08).fee(10) == 4.0
    assert announced_rule("mobile_money", 0.02).fee(10) == 1.0


def test_the_starting_fees_round_down():
    # Until the first announced change, 6% of 25 (1.50) is charged as 1.
    assert FeeRule(0.06).fee(25) == 1.0
    assert FeeRule(0.02).fee(125) == 2.0   # 2.50


@pytest.mark.parametrize("gross", [1, 11, 50, 100, 101, 1860, 100000])
def test_there_is_no_gateway_fee_on_a_withdrawal(gross):
    assert withdrawal_fee(gross) == 0.0


def test_withdrawal_fee_settings_still_work(monkeypatch):
    """A percentage is rounded up, and the minimum applies on its own — so
    both settings have to be 0 for a withdrawal to be free of gateway fees."""
    monkeypatch.setattr(settings, "HEXAI_WITHDRAWAL_FEE_PERCENT", 0.02)
    assert withdrawal_fee(20) == 1.0
    assert withdrawal_fee(101) == 3.0
    monkeypatch.setattr(settings, "HEXAI_MINIMUM_WITHDRAWAL_FEE_GMD", 2.0)
    assert withdrawal_fee(20) == 2.0
    monkeypatch.setattr(settings, "HEXAI_WITHDRAWAL_FEE_PERCENT", 0.0)
    assert withdrawal_fee(1860) == 2.0


@pytest.mark.parametrize(
    "amount, provider, fee",
    [(2000, "waychit_card", 120.0), (25, "card", 1.0), (1000, "wave", 20.0), (1000, "aps", 20.0), (1000, None, 20.0)],
)
def test_a_donation_without_a_stored_fee_keeps_the_rate_of_its_time(monkeypatch, amount, provider, fee):
    """Rounded down, as it was charged then."""
    monkeypatch.setattr(settings, "HEXAI_COLLECTION_FEE_PERCENT", 0.03)
    assert recorded_collection_fee(Donation(amount=amount, provider=provider)) == fee


@pytest.mark.parametrize("stored", [0.0, 140.0])
def test_a_stored_fee_is_used_as_it_is(stored):
    assert recorded_collection_fee(Donation(amount=2000, provider="waychit_card", collection_fee=stored)) == stored


def test_a_starting_fee_below_a_dalasi_is_not_charged():
    """Nothing in the system holds bututs, so a sub-dalasi collection fee is
    simply 0."""
    assert FeeRule(0.06).fee(10) == 0.0   # 0.60


def test_whole_gross_and_whole_fees_leave_a_whole_net():
    """The invariant the rest of the system relies on: gross == net + fees."""
    for gross in range(11, 2000):
        hexai = withdrawal_fee(gross)
        net = gross - hexai - 10  # Kambeng's flat D10 commission, per the TOR
        assert net == floor_dalasi(net), f"fractional net for gross {gross}"
        assert gross == net + hexai + 10


def test_rounding_helpers():
    assert floor_dalasi(41.94) == 41.0
    assert floor_dalasi(0.97) == 0.0
    assert ceil_dalasi(1.06) == 2.0
    assert ceil_dalasi(6.0) == 6.0
    assert require_whole_dalasi(134) == 134.0
    with pytest.raises(ValueError, match="whole number of dalasi"):
        require_whole_dalasi(134.06)


def test_default_rates():
    assert settings.HEXAI_COLLECTION_FEE_PERCENT == pytest.approx(0.02)
    assert settings.HEXAI_CARD_COLLECTION_FEE_PERCENT == pytest.approx(0.06)
    assert settings.HEXAI_WITHDRAWAL_FEE_PERCENT == 0.0
    assert settings.HEXAI_MINIMUM_WITHDRAWAL_FEE_GMD == 0.0
    assert settings.PLATFORM_FIXED_COMMISSION_GMD == 10.0


def test_a_zero_in_the_environment_is_read_as_zero(monkeypatch):
    monkeypatch.setenv("HEXAI_WITHDRAWAL_FEE_PERCENT", "0")
    monkeypatch.setenv("HEXAI_MINIMUM_WITHDRAWAL_FEE_GMD", "0")
    fresh = Settings()
    assert fresh.HEXAI_WITHDRAWAL_FEE_PERCENT == 0.0
    assert fresh.HEXAI_MINIMUM_WITHDRAWAL_FEE_GMD == 0.0
