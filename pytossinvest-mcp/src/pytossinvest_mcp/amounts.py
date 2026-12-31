"""Decimal arithmetic for order checks and balances, independent of caller precision."""
from decimal import Decimal, Inexact, localcontext

from pytossinvest.money import to_decimal

MAX_ORDER_CHARS = 30
# A product of two wire values can have twice the digits. Adding two such
# products at opposite ends of the decimal point also needs room for a carry.
_PRECISION = 4 * MAX_ORDER_CHARS + 1


def product(price: str | Decimal, quantity: str | Decimal) -> Decimal:
    with localcontext(prec=_PRECISION) as ctx:
        ctx.traps[Inexact] = True
        return to_decimal(price) * to_decimal(quantity)


def add(left: Decimal, right: Decimal) -> Decimal:
    with localcontext(prec=_PRECISION) as ctx:
        ctx.traps[Inexact] = True
        return left + right


def subtract(left: Decimal, right: Decimal) -> Decimal:
    return add(left, right.copy_negate())
