"""Exact money arithmetic for the ledger: integer minor units (cents), never floats.

Rounding rule (the only one):

* Amounts are entered in whole minor units; an amount with more decimals is refused.
* Dividing an amount uses the largest-remainder method: every part gets its share
  rounded down to a whole cent, and the cents left over go one by one to the parts with
  the largest remainders (equal remainders: the earlier part first). The parts
  therefore always add up to the whole.
* Dividing a lot of ``n`` equal copies gives the first copies one cent more until the
  remainder is used up; copies leave a lot in that order.
* Converting to the base currency rounds a transaction's total once, half up, and then
  divides the converted total as above.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import List, Optional, Sequence, Union

BASE_CURRENCY = "EUR"
MAX_MINOR = 10 ** 12
_NO_MINOR_UNIT = frozenset({"JPY", "KRW"})

AmountInput = Union[str, int, float, Decimal]


class MoneyError(ValueError):
    """An amount or exchange rate that cannot be recorded exactly."""


def exponent(currency: str) -> int:
    return 0 if currency in _NO_MINOR_UNIT else 2


def parse_amount(value: AmountInput, currency: str = BASE_CURRENCY, *, allow_negative: bool = False) -> int:
    """``"12.34"`` -> ``1234``. Refuses fractions of a cent instead of rounding them away."""
    if isinstance(value, bool):
        raise MoneyError("amount must be a number")
    try:
        amount = Decimal(str(value).strip())
    except InvalidOperation:
        raise MoneyError(f"{value!r} is not an amount such as 12.34") from None
    if not amount.is_finite():
        raise MoneyError("amount must be a finite number")
    scaled = amount.scaleb(exponent(currency))
    minor = int(scaled)
    if scaled != minor:
        raise MoneyError(f"{value} has fractions of the smallest {currency} unit; enter the exact line total")
    if minor < 0 and not allow_negative:
        raise MoneyError("amount must not be negative")
    if abs(minor) > MAX_MINOR:
        raise MoneyError("amount is too large")
    return minor


def format_amount(minor: Optional[int], currency: str = BASE_CURRENCY) -> Optional[str]:
    """``1234`` -> ``"12.34"``; ``None`` (unknown) stays ``None``."""
    if minor is None:
        return None
    digits = exponent(currency)
    return f"{Decimal(minor).scaleb(-digits):.{digits}f}"


def parse_rate(value: AmountInput) -> str:
    """Validate an exchange rate (base units per one unit of the currency), kept as text."""
    try:
        rate = Decimal(str(value).strip())
    except InvalidOperation:
        raise MoneyError(f"{value!r} is not an exchange rate") from None
    if not rate.is_finite() or rate <= 0 or rate > 1_000_000:
        raise MoneyError("exchange rate must be a positive number")
    return format(rate, "f")


def convert(minor: int, currency: str, rate: Optional[str]) -> Optional[int]:
    """``minor`` of ``currency`` in base cents, or ``None`` when no rate is known."""
    if currency == BASE_CURRENCY:
        return minor
    if rate is None:
        return None
    base = Decimal(minor).scaleb(exponent(BASE_CURRENCY) - exponent(currency)) * Decimal(rate)
    return int(base.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def split(total: int, weights: Sequence[int]) -> List[int]:
    """Divide ``total`` in proportion to ``weights``; the parts add up to ``total`` exactly.

    All weights zero: equal parts. A negative total (a discount) is divided like its
    absolute value.
    """
    if not weights:
        if total:
            raise MoneyError("nothing to divide the amount over")
        return []
    if any(w < 0 for w in weights):
        raise MoneyError("weights must not be negative")
    weight_sum = sum(weights)
    if weight_sum == 0:
        weights, weight_sum = [1] * len(weights), len(weights)
    sign, size = (-1, -total) if total < 0 else (1, total)
    parts, remainders = [], []
    for index, weight in enumerate(weights):
        quotient, remainder = divmod(size * weight, weight_sum)
        parts.append(quotient)
        remainders.append((-remainder, index))
    for _, index in sorted(remainders)[: size - sum(parts)]:
        parts[index] += 1
    return [sign * part for part in parts]


def portion(total: int, count: int, start: int, stop: int) -> int:
    """What the copies ``start`` (inclusive) to ``stop`` (exclusive) of ``count`` equal copies cost."""
    quotient, remainder = divmod(total, count)
    return (stop - start) * quotient + min(stop, remainder) - min(start, remainder)
