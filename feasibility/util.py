"""Small numeric helpers.

The spec is explicit: every ``round(...)`` is round-half-up, and we must NOT
rely on Python's built-in ``round`` which is half-to-even. Keep this in one
place so nobody accidentally reaches for the wrong rounding.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal


def round_half_up(pct: float, amount_cents: int) -> int:
    """Return ``round_half_up(pct * amount_cents)`` as an int."""
    # Build via str() so we don't inherit the binary-float wobble (e.g.
    # 0.1 + 0.2). The percentages in the inputs are short decimal literals,
    # so str() is faithful here.
    product = Decimal(str(pct)) * Decimal(amount_cents)
    return int(product.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
