"""Tests beyond the four provided cases.

These hit the explicit checklist in ASSIGNMENT.md §10: shapes, floors,
tiers, the max_segments cap, exact-sum, date-by-date simulation (same-day
ordering and a balance that hits exactly zero), the horizon limit, fee
timing, and both Part 2 minima including a guardrail rejection.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from feasibility.engine import evaluate_offer
from feasibility.models import (
    Client,
    CreditorRules,
    LedgerEntry,
    Offer,
    load_case,
)
from feasibility.shapes import build_balloon, build_even, build_staircase
from feasibility.util import round_half_up


# ---------------------------------------------------------------------------
# Small helpers so each test reads as inputs + assertion, not as plumbing.
# ---------------------------------------------------------------------------

def make_client(drafts, draft_amount, *, debits=None, horizon=None):
    """Build a Client whose ledger is just one credit per draft date."""
    ledger = [LedgerEntry(d, draft_amount, "credit") for d in drafts]
    for d, amt in debits or []:
        ledger.append(LedgerEntry(d, amt, "debit"))
    return Client(
        draft_amount_cents=draft_amount,
        draft_day=drafts[0].day,
        first_draft_date=drafts[0],
        last_draft_date=horizon or drafts[-1],
        as_of_date=drafts[0] - timedelta(days=1),
        current_balance_cents=0,
        ledger=ledger,
    )


def make_rules(**overrides):
    defaults = dict(
        max_terms=12, max_payments=12,
        min_payment_cents=2500, max_token_pays=6,
        min_payment_tiers=[],
        even_pays=False, is_ballooning_allowed=False,
        max_segments=2, bank_fee_cents=0, program_fee_pct=0.0,
    )
    defaults.update(overrides)
    return CreditorRules(**defaults)


def make_offer(creditor_bal, *, settlement=1.0, original=None, first_pay=None):
    return Offer(
        creditor="Test",
        current_balance_cents=creditor_bal,
        original_balance_cents=original if original is not None else creditor_bal,
        settlement_pct=settlement,
        first_payment_date=first_pay,
    )


# ---------------------------------------------------------------------------
# round_half_up: the spec is explicit that we must NOT use banker's rounding.
# ---------------------------------------------------------------------------

def test_round_half_up_rounds_away_not_to_even():
    # 0.5 -> 1 (banker's would also give 1 here -- harmless)
    assert round_half_up(0.5, 1) == 1
    # 1.5 -> 2 (banker's also gives 2)
    assert round_half_up(1.5, 1) == 2
    # 2.5 -> 3 (banker's would give 2 -- this is the spec's footgun)
    assert round_half_up(2.5, 1) == 3
    # 0.125 * 80000 = 10000 exactly
    assert round_half_up(0.125, 80000) == 10000
    # 0.5 * 100001 -> 50001 (away from zero on a .5)
    assert round_half_up(0.5, 100001) == 50001


# ---------------------------------------------------------------------------
# Shapes -- direct shape-generator behavior
# ---------------------------------------------------------------------------

def test_even_split_pushes_remainder_to_the_latest_payments():
    payments = build_even(6, 50000)
    assert sum(payments) == 50000
    assert all(payments[i] >= payments[i - 1] for i in range(1, 6))
    assert payments == [8333, 8333, 8333, 8333, 8334, 8334]


def test_balloon_token_cap_bumps_low_rail_above_base():
    rules = make_rules(
        min_payment_cents=1000, max_token_pays=2,
        is_ballooning_allowed=True,
    )
    payments = build_balloon(5, 20000, rules)
    assert payments is not None
    assert sum(payments) == 20000
    # First two positions can sit at base (token-pay budget = 2).
    # Position 3 has exhausted the budget, so it must strictly exceed base.
    assert payments[0] == 1000
    assert payments[1] == 1000
    assert payments[2] > 1000
    # Final payment is the absorbed remainder.
    assert payments[4] >= payments[3]


def test_staircase_respects_max_segments_two():
    rules = make_rules(
        max_terms=12, max_payments=12,
        min_payment_tiers=[(7, 5000)],
        max_segments=2,
    )
    payments = build_staircase(12, 60000, rules)
    assert payments is not None
    assert sum(payments) == 60000
    assert len(set(payments)) <= 2
    # tier floor at position 7+
    assert all(p >= 5000 for p in payments[6:])
    # the canonical split puts max_token_pays positions on the low rail
    assert payments[0:6] == [2500] * 6


# ---------------------------------------------------------------------------
# Exact-sum invariant across all provided cases
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("case", [
    "case1_feasible_even",
    "case3_balloon",
    "case4_tiers",
])
def test_creditor_payments_sum_exactly_to_offer_total(case):
    client, offer, rules = load_case(f"cases/{case}")
    r = evaluate_offer(client, offer, rules)
    assert r.feasible
    total = sum(row.creditor_payment_cents for row in r.schedule)
    assert total == round_half_up(offer.settlement_pct, offer.current_balance_cents)


# ---------------------------------------------------------------------------
# Date-by-date simulation
# ---------------------------------------------------------------------------

def test_same_day_credits_apply_before_debits():
    # Drafts and creditor payments both land at EOM. Without "credits before
    # debits" on the same date, the balance on Jan 31 would be negative.
    drafts = [date(2026, 1, 31), date(2026, 2, 28), date(2026, 3, 31)]
    client = make_client(drafts, 10000)
    offer = make_offer(15000, first_pay=date(2026, 1, 31))
    rules = make_rules(
        max_terms=3, max_payments=3,
        min_payment_cents=1000, max_token_pays=3,
        even_pays=True, max_segments=1,
    )
    r = evaluate_offer(client, offer, rules)
    assert r.feasible
    first = r.schedule[0]
    assert first.date == date(2026, 1, 31)
    # Draft of $100 landed first -> $100; then $50 debit -> $50 balance.
    assert first.balance_cents == 5000


def test_balance_can_land_exactly_at_zero():
    # 3 drafts of $100, offer total $300, fee $0, bank $0. The schedule
    # exactly burns the SDA at every cadence date.
    drafts = [date(2026, 1, 1), date(2026, 2, 1), date(2026, 3, 1)]
    client = make_client(drafts, 10000, horizon=date(2026, 3, 31))
    offer = make_offer(30000, first_pay=date(2026, 1, 31))
    rules = make_rules(
        max_terms=3, max_payments=3, max_segments=1,
        even_pays=True, min_payment_cents=1000, max_token_pays=3,
    )
    r = evaluate_offer(client, offer, rules)
    assert r.feasible
    assert all(row.balance_cents == 0 for row in r.schedule)


def test_balance_never_goes_negative_across_provided_cases():
    for case in ["case1_feasible_even", "case3_balloon", "case4_tiers"]:
        client, offer, rules = load_case(f"cases/{case}")
        r = evaluate_offer(client, offer, rules)
        assert r.feasible
        for row in r.schedule:
            assert row.balance_cents >= 0, (case, row)


# ---------------------------------------------------------------------------
# Horizon caps k even when max_terms is generous
# ---------------------------------------------------------------------------

def test_horizon_shrinks_k_below_max_terms():
    # Creditor would allow up to 12 payments, but the horizon only admits
    # three cadence dates.
    drafts = [date(2026, 1, 1), date(2026, 2, 1), date(2026, 3, 1)]
    client = make_client(drafts, 100000, horizon=date(2026, 3, 31))
    offer = make_offer(60000, first_pay=date(2026, 1, 31))
    rules = make_rules(
        max_terms=12, max_payments=12,
        min_payment_cents=10000, max_token_pays=12,
        even_pays=True, max_segments=1,
    )
    r = evaluate_offer(client, offer, rules)
    assert r.feasible
    creditor_dates = [row.date for row in r.schedule if row.creditor_payment_cents > 0]
    assert len(creditor_dates) <= 3
    assert all(d <= client.last_draft_date for d in creditor_dates)


# ---------------------------------------------------------------------------
# Fee timing: no program fee before first_payment_date
# ---------------------------------------------------------------------------

def test_no_program_fee_before_first_payment_date():
    client, offer, rules = load_case("cases/case1_feasible_even")
    r = evaluate_offer(client, offer, rules)
    assert r.feasible
    for row in r.schedule:
        if row.program_fee_cents > 0:
            assert row.date >= offer.first_payment_date


def test_no_bank_fee_on_fee_only_dates():
    # If a row has program_fee > 0 but creditor_payment == 0, the bank
    # fee must be zero (fee-only month rule).
    client, offer, rules = load_case("cases/case4_tiers")
    r = evaluate_offer(client, offer, rules)
    assert r.feasible
    for row in r.schedule:
        if row.creditor_payment_cents == 0 and row.program_fee_cents > 0:
            assert row.bank_fee_cents == 0


# ---------------------------------------------------------------------------
# Part 2 -- minima, guardrails, and the asymmetry between lump and increment
# ---------------------------------------------------------------------------

def test_lump_and_increment_can_imply_different_totals():
    # In case 2 the lump's implied total is $100 (one credit on Jan 1),
    # while the monthly increment's implied total is $25 x 5 = $125. The
    # increment is forced higher because its later cents arrive too late
    # to relieve the Jan 31 bottleneck.
    client, offer, rules = load_case("cases/case2_infeasible_minima")
    r = evaluate_offer(client, offer, rules)
    assert not r.feasible
    af = r.additional_funds
    lump_total = af.lump_sum.amount_cents
    incr_total = af.monthly_increment.amount_cents * af.monthly_increment.num_drafts
    assert lump_total != incr_total
    assert lump_total == 10000
    assert incr_total == 12500


def test_guardrail_rejects_lump_over_65_percent():
    # Tiny drafts forcing a lump > 65% of offer_total. Monthly increment
    # is well within its cap.
    drafts = [date(2026, m, 1) for m in range(1, 6)]
    client = make_client(drafts, 500, horizon=date(2026, 5, 31))
    offer = make_offer(10000, first_pay=date(2026, 1, 31))
    rules = make_rules(
        max_terms=5, max_payments=5, max_segments=1,
        even_pays=True,
        min_payment_cents=1000, max_token_pays=5,
        program_fee_pct=0.0,
    )
    r = evaluate_offer(client, offer, rules)
    assert not r.feasible

    af = r.additional_funds
    # Schedule needs 5 x $20 = $100 against 5 x $5 drafts -> $75 shortfall.
    assert af.lump_sum.amount_cents == 7500
    assert af.lump_sum.within_guardrail is False
    assert "65%" in af.lump_sum.reason

    # $15 added to every draft (= $20/month each) exactly covers each cadence.
    assert af.monthly_increment.amount_cents == 1500
    assert af.monthly_increment.num_drafts == 5
    assert af.monthly_increment.within_guardrail is True


def test_lump_placement_date_is_earliest_useful():
    client, offer, rules = load_case("cases/case2_infeasible_minima")
    r = evaluate_offer(client, offer, rules)
    af = r.additional_funds
    assert af.lump_sum.date == min(client.first_draft_date, offer.first_payment_date)


# ---------------------------------------------------------------------------
# A tricky case: committed debit must be respected (case 3 has one)
# ---------------------------------------------------------------------------

def test_existing_committed_debit_is_respected():
    client, offer, rules = load_case("cases/case3_balloon")
    r = evaluate_offer(client, offer, rules)
    assert r.feasible
    # The Feb 1 $150 committed debit drives the Feb 28 cadence balance to 0
    # in our schedule. If we had silently dropped it, the balance would be
    # $7500 like every other early month.
    feb = next(row for row in r.schedule if row.date == date(2026, 2, 28))
    assert feb.balance_cents == 0
