"""An amount of money read from text, only when the text leaves no doubt about it."""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

_CODES = r"USD|EUR|GBP|INR|JPY|CAD|AUD|CHF|SGD|AED"
_CURRENCY = rf"(?:(?:US|CA|AU|A|C|S)?\$|[€£₹¥]|\b(?:{_CODES})\b|\bRs\.?(?=\s?\d))"
_FIGURE = r"\d[\d.,]*"
_AMOUNT = re.compile(rf"(?P<before>{_CURRENCY})\s?(?P<a>{_FIGURE})|(?P<b>{_FIGURE})\s?(?P<after>{_CURRENCY})")
# "1,234.50", "1,00,000", "20". Not "20,50" or "1.234": there a comma or a point can mean either thing.
_PLAIN = re.compile(r"\d+(?:\.\d{2})?|\d{1,3}(?:,\d{2,3})*,\d{3}(?:\.\d{2})?")
# "$5 a month" is not a payment of $5.
_REPEATS = re.compile(
    r"/\s?(?:mo|yr|wk|month|year|week|day)|\b(?:per|a|each|every)\s+(?:month|year|week|day)|monthly|yearly|annual|weekly",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Money:
    """A value in one currency, named as the text named it: "$" may be any dollar, so it equals only "$"."""

    currency: str
    value: Decimal

    def __str__(self) -> str:
        return f"{self.currency} {self.value}"

    @classmethod
    def stored(cls, text: str) -> Money | None:
        """What `str()` wrote, or None for ""."""
        currency, _, value = text.partition(" ")
        return cls(currency, Decimal(value)) if value else None

    def covers(self, other: Money) -> bool:
        """Whether *other* is at most this much, in the same currency."""
        return self.currency == other.currency and other.value <= self.value


def read_amount(text: str) -> Money | None:
    """The one amount *text* names, or None: no amount, two of them, a figure that reads two ways, a subscription."""
    found = list(_AMOUNT.finditer(text))
    if len(found) != 1 or _REPEATS.search(text):
        return None
    figure = (found[0]["a"] or found[0]["b"]).rstrip(".,")
    if not _PLAIN.fullmatch(figure):
        return None
    return Money(found[0]["before"] or found[0]["after"], Decimal(figure.replace(",", "")))


def without_amounts(text: str) -> str:
    """*text* with each amount as "<amount>", so "Pay $20.00" and "Pay $35.00" read as the same control."""
    return _AMOUNT.sub("<amount>", text)
