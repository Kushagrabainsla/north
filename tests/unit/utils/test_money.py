"""An amount is read only when the text leaves no doubt: a rule compares it with your limit."""

from __future__ import annotations

from decimal import Decimal

import pytest

from utils.money import Money, read_amount, without_amounts


@pytest.mark.parametrize(
    ("text", "currency", "value"),
    [
        ("Pay $20.00", "$", "20.00"),
        ("Place order: US$1,234.50", "US$", "1234.50"),
        ("Pay ₹1,00,000", "₹", "100000"),
        ("Pay Rs. 499", "Rs.", "499"),
        ("Pay 35 EUR now", "EUR", "35"),
        ("Total €20.", "€", "20"),
    ],
)
def test_one_plain_amount_is_read(text: str, currency: str, value: str) -> None:
    assert read_amount(text) == Money(currency, Decimal(value))


@pytest.mark.parametrize(
    "text",
    [
        "Pay now",
        "Pay 20",  # of what?
        "$5 off, pay $20",
        "Pay 20,50 €",  # a comma that may be a decimal point
        "Pay €1.234",
        "Subscribe for $5 a month",
        "$60/yr",
    ],
)
def test_anything_less_certain_is_no_amount(text: str) -> None:
    assert read_amount(text) is None


def test_a_limit_covers_only_its_own_currency() -> None:
    limit = Money("$", Decimal(20))
    assert limit.covers(Money("$", Decimal("20.00")))
    assert not limit.covers(Money("$", Decimal("20.01")))
    assert not limit.covers(Money("US$", Decimal(5)))
    assert Money.stored(str(limit)) == limit and Money.stored("") is None


def test_two_prices_on_one_button_are_the_same_kind() -> None:
    assert without_amounts('Click "Pay $20.00"') == without_amounts('Click "Pay $5,000"') == 'Click "Pay <amount>"'
