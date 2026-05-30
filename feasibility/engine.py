"""Settlement feasibility & fee engine.

Top-level orchestrator. Picks the payment shape from the creditor flags,
hands the work over to ``shapes`` to build a canonical creditor-payment
vector, then to ``simulate`` to walk the SDA date-by-date and place the
program fee as early as possible. When no schedule is feasible, falls back
to a pair of bisection searches over (a) a single lump-sum injection and
(b) a uniform monthly increment to every future draft.

See ASSIGNMENT.md for the full spec; design notes are in the README.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from feasibility.models import (
    Client,
    CreditorRules,
    LedgerEntry,
    Offer,
    monthly_payment_dates,
)
from feasibility.shapes import (
    build_balloon,
    build_even,
    build_staircase,
    pick_shape,
    validate_vector,
)
from feasibility.simulate import (
    allocate_fee,
    cadence_through_horizon,
    first_payment_date,
    simulate,
)
from feasibility.util import round_half_up


# ---------------------------------------------------------------------------
# Output shape (serialized form documented in ASSIGNMENT.md §9)
# ---------------------------------------------------------------------------

@dataclass
class ScheduleRow:
    date: date
    creditor_payment_cents: int
    program_fee_cents: int
    bank_fee_cents: int
    balance_cents: int


@dataclass
class FundsOption:
    amount_cents: int
    within_guardrail: bool
    reason: str
    date: date | None = None
    num_drafts: int | None = None


@dataclass
class AdditionalFunds:
    lump_sum: FundsOption
    monthly_increment: FundsOption


@dataclass
class Result:
    feasible: bool
    pay_shape_used: str | None = None
    schedule: list[ScheduleRow] | None = None
    additional_funds: AdditionalFunds | None = None

    def to_dict(self) -> dict:
        out: dict = {"feasible": self.feasible, "pay_shape_used": self.pay_shape_used}
        out["schedule"] = (
            [
                {
                    "date": r.date.isoformat(),
                    "creditor_payment_cents": r.creditor_payment_cents,
                    "program_fee_cents": r.program_fee_cents,
                    "bank_fee_cents": r.bank_fee_cents,
                    "balance_cents": r.balance_cents,
                }
                for r in self.schedule
            ]
            if self.schedule is not None
            else None
        )
        if self.additional_funds is None:
            out["additional_funds"] = None
        else:
            def opt(o: FundsOption) -> dict:
                d = {
                    "amount_cents": o.amount_cents,
                    "within_guardrail": o.within_guardrail,
                    "reason": o.reason,
                }
                if o.date is not None:
                    d["date"] = o.date.isoformat()
                if o.num_drafts is not None:
                    d["num_drafts"] = o.num_drafts
                return d

            out["additional_funds"] = {
                "lump_sum": opt(self.additional_funds.lump_sum),
                "monthly_increment": opt(self.additional_funds.monthly_increment),
            }
        return out


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def evaluate_offer(client: Client, offer: Offer, rules: CreditorRules) -> Result:
    """Evaluate a single offer. See ASSIGNMENT.md for the spec."""
    offer_total = round_half_up(offer.settlement_pct, offer.current_balance_cents)
    fee_total = round_half_up(rules.program_fee_pct, offer.original_balance_cents)
    shape = pick_shape(rules)

    rows = _solve(client, offer, rules, offer_total, fee_total, shape)
    if rows is not None:
        return Result(feasible=True, pay_shape_used=shape, schedule=rows)

    af = _minima(client, offer, rules, offer_total, fee_total, shape)
    return Result(feasible=False, additional_funds=af)


# ---------------------------------------------------------------------------
# Schedule search
# ---------------------------------------------------------------------------

def _payments_for(shape: str, k: int, offer_total: int, rules: CreditorRules) -> list[int] | None:
    if shape == "even":
        v = build_even(k, offer_total)
    elif shape == "balloon":
        v = build_balloon(k, offer_total, rules)
    else:
        v = build_staircase(k, offer_total, rules)
    if v is None or not validate_vector(v, rules, offer_total):
        return None
    return v


def _solve(
    client: Client,
    offer: Offer,
    rules: CreditorRules,
    offer_total: int,
    fee_total: int,
    shape: str,
    extra_credits: list[LedgerEntry] | None = None,
    draft_bonus: int = 0,
) -> list[ScheduleRow] | None:
    """Try ``k`` values from largest to smallest. Return the first feasible schedule.

    Largest-k-first is consistent with the front-loaded fee objective: more
    cadence dates means more places to absorb program fee, and (for balloon
    and staircase) the largest k pushes the most cash to the back.
    """
    horizon = client.last_draft_date
    first_pay = first_payment_date(offer, client)
    cad_all = cadence_through_horizon(offer, client)
    k_cap = min(len(cad_all), rules.max_payments, rules.max_terms)

    for k in range(k_cap, 0, -1):
        cad_k = monthly_payment_dates(first_pay, k)
        # Defensive -- k_cap already filters by horizon, but cheap to verify.
        if cad_k and cad_k[-1] > horizon:
            continue

        payments = _payments_for(shape, k, offer_total, rules)
        if payments is None:
            continue

        creditor_debits = {d: p for d, p in zip(cad_k, payments) if p > 0}
        bank_debits = {d: rules.bank_fee_cents for d in creditor_debits}

        bal_no_fee = simulate(
            client,
            creditor_debits=creditor_debits,
            bank_debits=bank_debits,
            program_fees={},
            tracked_dates=cad_all,
            extra_credits=extra_credits,
            future_draft_bonus=draft_bonus,
        )
        if any(d <= horizon and v < 0 for d, v in bal_no_fee.items()):
            continue

        fees = allocate_fee(bal_no_fee, cad_all, first_pay, fee_total, horizon)
        if fees is None:
            continue

        bal_final = simulate(
            client,
            creditor_debits=creditor_debits,
            bank_debits=bank_debits,
            program_fees=fees,
            tracked_dates=cad_all,
            extra_credits=extra_credits,
            future_draft_bonus=draft_bonus,
        )
        return _rows(cad_k, payments, rules.bank_fee_cents, fees, bal_final, horizon)

    return None


def _rows(
    cad_k: list[date],
    payments: list[int],
    bank_fee_cents: int,
    fees: dict[date, int],
    bal: dict[date, int],
    horizon: date,
) -> list[ScheduleRow]:
    pay_by_date = dict(zip(cad_k, payments))
    activity = set(pay_by_date) | set(fees)
    out: list[ScheduleRow] = []
    for d in sorted(activity):
        if d > horizon:
            continue
        cp = pay_by_date.get(d, 0)
        out.append(
            ScheduleRow(
                date=d,
                creditor_payment_cents=cp,
                program_fee_cents=fees.get(d, 0),
                bank_fee_cents=bank_fee_cents if cp > 0 else 0,
                balance_cents=bal[d],
            )
        )
    return out


# ---------------------------------------------------------------------------
# Part 2: minimum extra funding
# ---------------------------------------------------------------------------

_BISECT_HARD_CAP = 10_000_000_000  # 100 million dollars in cents; safety only


def _bisect_min(feasible_fn, start_hi: int) -> int | None:
    """Smallest non-negative int for which ``feasible_fn`` returns True.

    Assumes monotone feasibility -- once it's feasible at some value, it
    stays feasible for any larger value.
    """
    if feasible_fn(0):
        return 0
    hi = max(1, start_hi)
    while not feasible_fn(hi):
        hi *= 2
        if hi > _BISECT_HARD_CAP:
            return None
    lo = 1
    while lo < hi:
        mid = (lo + hi) // 2
        if feasible_fn(mid):
            hi = mid
        else:
            lo = mid + 1
    return lo


def _minima(
    client: Client,
    offer: Offer,
    rules: CreditorRules,
    offer_total: int,
    fee_total: int,
    shape: str,
) -> AdditionalFunds:
    lump_date = min(client.first_draft_date, first_payment_date(offer, client))

    def lump_feasible(L: int) -> bool:
        extra = [LedgerEntry(lump_date, L, "credit")] if L > 0 else None
        return _solve(
            client, offer, rules, offer_total, fee_total, shape,
            extra_credits=extra,
        ) is not None

    def monthly_feasible(X: int) -> bool:
        return _solve(
            client, offer, rules, offer_total, fee_total, shape,
            draft_bonus=X,
        ) is not None

    start_hi = max(offer_total + fee_total, 1)
    L = _bisect_min(lump_feasible, start_hi)
    X = _bisect_min(monthly_feasible, start_hi)
    n_drafts = sum(
        1 for e in client.ledger if e.type == "credit" and e.date > client.as_of_date
    )

    lump_cap = round_half_up(0.65, offer_total)
    incr_cap = max(10000, round_half_up(0.40, client.draft_amount_cents))

    L_amt = L if L is not None else 0
    X_amt = X if X is not None else 0
    L_ok = L is not None and L_amt <= lump_cap
    X_ok = X is not None and X_amt <= incr_cap

    if L is None:
        L_reason = "no lump sum within search bounds makes this offer feasible"
    elif not L_ok:
        L_reason = (
            f"lump sum {L_amt} cents exceeds 65% of offer total ({lump_cap} cents)"
        )
    else:
        L_reason = ""

    if X is None:
        X_reason = "no monthly increment within search bounds makes this offer feasible"
    elif not X_ok:
        X_reason = (
            f"monthly increment {X_amt} cents exceeds "
            f"max(10000, 40% of draft amount) = {incr_cap} cents"
        )
    else:
        X_reason = ""

    return AdditionalFunds(
        lump_sum=FundsOption(
            amount_cents=L_amt,
            within_guardrail=L_ok,
            reason=L_reason,
            date=lump_date,
        ),
        monthly_increment=FundsOption(
            amount_cents=X_amt,
            within_guardrail=X_ok,
            reason=X_reason,
            num_drafts=n_drafts,
        ),
    )
