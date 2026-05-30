"""Payment-vector generators for each shape.

Three creditor flags decide the shape:

* ``even_pays``          -> every payment as equal as possible
* ``is_ballooning_allowed`` -> last payment absorbs the remainder
* otherwise                -> a staircase with at most ``max_segments`` levels

Within a shape, the operational rule that falls out of the "collect the
program fee as early as possible" objective is: keep creditor payments as
low as the floors allow early on, and push the slack to the end. That
gives us a closed-form vector for each shape -- no search through
arbitrary integer compositions.
"""

from __future__ import annotations

from feasibility.models import CreditorRules


def pick_shape(rules: CreditorRules) -> str:
    if rules.even_pays:
        return "even"
    if rules.is_ballooning_allowed:
        return "balloon"
    return "staircase"


def _tier_floor(position: int, rules: CreditorRules) -> int:
    """Highest min_payment_tier floor applicable at this 1-based position."""
    floor = 0
    for from_n, mn in rules.min_payment_tiers:
        if position >= from_n:
            floor = max(floor, mn)
    return floor


def floor_at(position: int, rules: CreditorRules, tokens_used: int) -> int:
    """Minimum cents required at a 1-based position.

    The floor is the max of: base min, applicable tier floor, and -- if the
    token-pay cap is already exhausted -- a one-cent bump above base so the
    payment isn't yet another "token pay".
    """
    base = rules.min_payment_cents
    floor = max(base, _tier_floor(position, rules))
    if floor == base and tokens_used >= rules.max_token_pays:
        floor = base + 1
    return floor


def build_even(k: int, offer_total: int) -> list[int] | None:
    """Even split. Remainder cents go onto the latest payments."""
    if k <= 0:
        return None
    q, r = divmod(offer_total, k)
    return [q] * (k - r) + [q + 1] * r


def build_balloon(k: int, offer_total: int, rules: CreditorRules) -> list[int] | None:
    """Low rail at each position's floor; last payment absorbs the rest."""
    if k <= 0:
        return None
    if k == 1:
        return [offer_total] if offer_total >= floor_at(1, rules, 0) else None

    payments: list[int] = []
    tokens = 0
    for i in range(1, k):
        f = floor_at(i, rules, tokens)
        payments.append(f)
        if f == rules.min_payment_cents:
            tokens += 1

    last = offer_total - sum(payments)
    f_last = floor_at(k, rules, tokens)
    if last < payments[-1] or last < f_last:
        # The remainder is too small to keep the sequence non-decreasing or
        # to meet the floor at position k. Caller will try a different k.
        return None
    payments.append(last)
    return payments


def build_staircase(k: int, offer_total: int, rules: CreditorRules) -> list[int] | None:
    """Staircase with at most ``max_segments`` distinct levels.

    For ``max_segments == 1`` this is the uniform schedule (requires exact
    division). For ``max_segments >= 2`` we use a two-level layout (low
    rail + high rail). Two levels is always within the cap; we don't
    enumerate further fan-out because the objective doesn't reward it
    -- one long low rail followed by one high rail defers the most cash.
    """
    if k <= 0 or rules.max_segments < 1:
        return None
    if k == 1:
        return [offer_total]
    if rules.max_segments == 1:
        if offer_total % k != 0:
            return None
        a = offer_total // k
        if a == rules.min_payment_cents and k > rules.max_token_pays:
            return None
        for i in range(1, k + 1):
            if a < max(rules.min_payment_cents, _tier_floor(i, rules)):
                return None
        return [a] * k

    base = rules.min_payment_cents
    avg = offer_total // k
    late_floor = _tier_floor(k, rules)

    # Front-loaded fee collection wants the SMALLEST low-rail value first --
    # less creditor cash going out early leaves more headroom for the fee.
    # Given a chosen low value `a`, take the LONGEST low rail compatible with
    # the token cap and tier floors, so we defer as much creditor cash as we
    # can into the high rail at the back.
    for a in range(base, avg + 1):
        max_j = _longest_low_rail(a, k, rules)
        if max_j < 1:
            continue
        for j in range(max_j, 0, -1):
            denom = k - j
            rem = offer_total - j * a
            if rem < denom:
                break
            if rem % denom != 0:
                continue
            b = rem // denom
            if b < a or b < late_floor:
                continue
            return [a] * j + [b] * denom
    return None


def _longest_low_rail(a: int, k: int, rules: CreditorRules) -> int:
    """How many leading positions can sit at value ``a``.

    Bounded by (a) the token-pay cap when ``a == base_min`` and (b) the
    position at which the tier floor first exceeds ``a``.
    """
    cap = k - 1
    if a == rules.min_payment_cents:
        cap = min(cap, rules.max_token_pays)
    for pos in range(1, k):
        if _tier_floor(pos, rules) > a:
            cap = min(cap, pos - 1)
            break
    return cap


def validate_vector(payments: list[int], rules: CreditorRules, offer_total: int) -> bool:
    """Defensive check that a payment vector satisfies the hard constraints."""
    if not payments or sum(payments) != offer_total:
        return False
    for i in range(1, len(payments)):
        if payments[i] < payments[i - 1]:
            return False
    tokens = 0
    for i, p in enumerate(payments, start=1):
        if p < floor_at(i, rules, tokens):
            return False
        if p == rules.min_payment_cents:
            tokens += 1
    return tokens <= rules.max_token_pays
