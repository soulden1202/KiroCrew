"""Credit amounts added and compared as the decimals the engine reports.

A credit amount arrives as a float, and floats add with binary rounding: 0.7 + 0.1 is
0.7999999999999999, below a cap of 0.8. Each float is read here as its shortest text
(``repr``), so sums and comparisons are exact in decimal. Standard library only, so the
ACP readers and :mod:`kiro_crew.llm_helpers` both import it without a cycle.
"""

from __future__ import annotations

import math
from decimal import Decimal


def add_credits(total: float, more: float) -> float:
    """``total + more`` summed in decimal, or *total* unchanged when the sum is not finite."""
    try:
        added = float(Decimal(repr(total)) + Decimal(repr(more)))
    except ArithmeticError:  # inf + -inf
        return total
    return added if math.isfinite(added) else total


def single_attempt(max_credits: float | None) -> bool:
    """Whether a request capped at *max_credits* is sent once, with no retry after an error.

    A failed attempt has already been billed, so a capped request ends on its first
    failure and its caller decides whether to ask again. ``POST /v1/responses``
    (``dashboard.turn_credit_cap``) and ``ctx.members.run`` both ask here.
    """
    return max_credits is not None


def credits_reached(spent: float, cap: float) -> bool:
    """Whether *spent* is at *cap* or over it, compared in decimal with no tolerance."""
    try:
        return Decimal(repr(spent)) >= Decimal(repr(cap))
    except ArithmeticError:  # a NaN is never at a cap
        return False
