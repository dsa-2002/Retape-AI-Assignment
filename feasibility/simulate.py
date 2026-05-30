"""Date-by-date SDA simulation and program-fee allocator.

The simulation has two jobs:

1. Walk the merged ledger (existing credits/debits + new creditor payments +
   new bank fees + any program fee) chronologically, applying every credit
   before any debit on the same date, and report the running balance at
   every relevant date.
2. Greedy-allocate the program fee across cadence dates so it lands as
   early as possible without ever driving the SDA negative.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from typing import Iterable

from feasibility.models import (
    Client,
    LedgerEntry,
    Offer,
    default_first_payment_date,
    monthly_payment_dates,
)


def first_payment_date(offer: Offer, client: Client) -> date:
    return offer.first_payment_date or default_first_payment_date(client)


def cadence_through_horizon(offer: Offer, client: Client) -> list[date]:
    """Every cadence date from ``first_payment_date`` through ``last_draft_date``."""
    start = first_payment_date(offer, client)
    horizon = client.last_draft_date
    if start > horizon:
        return []
    # Generate enough months to comfortably cover the horizon, then trim.
    span = (horizon.year - start.year) * 12 + (horizon.month - start.month) + 2
    candidates = monthly_payment_dates(start, max(1, span))
    return [d for d in candidates if d <= horizon]


def simulate(
    client: Client,
    creditor_debits: dict[date, int],
    bank_debits: dict[date, int],
    program_fees: dict[date, int],
    tracked_dates: Iterable[date] | None = None,
    extra_credits: list[LedgerEntry] | None = None,
    future_draft_bonus: int = 0,
) -> dict[date, int]:
    """Return end-of-day balances at every relevant date.

    The merged timeline is built from:

    - ledger credits dated after ``as_of_date`` (each bumped by
      ``future_draft_bonus`` -- this is how the monthly increment search
      adds X to every future draft),
    - ledger debits dated after ``as_of_date`` (untouched -- they are
      committed payments from other settled debts),
    - any ``extra_credits`` (e.g. a lump-sum injection),
    - the new ``creditor_debits``, ``bank_debits``, and ``program_fees``.

    Same-day ordering: every credit lands before any debit on that date.
    """
    credits: defaultdict[date, int] = defaultdict(int)
    debits: defaultdict[date, int] = defaultdict(int)

    for e in client.ledger:
        if e.date <= client.as_of_date:
            continue
        if e.type == "credit":
            credits[e.date] += e.amount_cents + future_draft_bonus
        else:
            debits[e.date] += e.amount_cents

    if extra_credits:
        for e in extra_credits:
            credits[e.date] += e.amount_cents

    for d, v in creditor_debits.items():
        debits[d] += v
    for d, v in bank_debits.items():
        debits[d] += v
    for d, v in program_fees.items():
        debits[d] += v

    relevant: set[date] = set(credits) | set(debits)
    if tracked_dates:
        relevant.update(tracked_dates)

    balance = client.current_balance_cents
    out: dict[date, int] = {}
    for d in sorted(relevant):
        balance += credits.get(d, 0)
        balance -= debits.get(d, 0)
        out[d] = balance
    return out


def allocate_fee(
    bal_no_fee: dict[date, int],
    cadence: list[date],
    first_pay: date,
    fee_total: int,
    horizon: date,
) -> dict[date, int] | None:
    """Front-loaded program-fee allocation.

    Walks cadence dates from ``first_pay`` to ``horizon`` left-to-right; at
    each date we take as much fee as the minimum future balance can absorb
    without going negative. Returns ``None`` if any fee cents are left over
    after the horizon, or if the schedule was already negative somewhere.
    """
    if any(d <= horizon and v < 0 for d, v in bal_no_fee.items()):
        return None

    if fee_total <= 0:
        return {}

    eligible = [d for d in cadence if first_pay <= d <= horizon]
    if not eligible:
        return None

    dates_sorted = sorted(bal_no_fee)
    bal = dict(bal_no_fee)

    fees: dict[date, int] = {}
    remaining = fee_total
    for d in eligible:
        if remaining == 0:
            break
        # The most we can take on date d is the minimum balance at any
        # tracked date from d through the horizon -- that's exactly the
        # binding non-negativity constraint.
        future_min = None
        for t in dates_sorted:
            if t < d:
                continue
            if t > horizon:
                break
            if future_min is None or bal[t] < future_min:
                future_min = bal[t]
        if not future_min or future_min <= 0:
            continue
        take = min(remaining, future_min)
        fees[d] = take
        remaining -= take
        for t in dates_sorted:
            if t >= d:
                bal[t] -= take

    return fees if remaining == 0 else None
