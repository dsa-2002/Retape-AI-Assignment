# Settlement Feasibility & Fee Engine — Take-home

Welcome, and thanks for taking the time. The full problem is in
[`ASSIGNMENT.md`](./ASSIGNMENT.md). This README is just orientation.

## The task in one line

Given a client's escrow account, a settlement offer, and a creditor's rules,
decide whether the offer is affordable (and schedule it, collecting our fee as
early as allowed) or — if not — compute the minimum extra funding needed.

## Setup

```bash
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
```

## Layout

```
hiring_takehome/
├── ASSIGNMENT.md            # full specification — read this
├── feasibility/
│   ├── models.py            # data models, JSON loaders, date/EOM helpers (provided)
│   └── engine.py            # >>> implement evaluate_offer here <<< (+ Result shape)
├── cases/                   # four example cases (client.json / offer.json / creditor_rules.json)
│   ├── case1_feasible_even
│   ├── case2_infeasible_minima
│   ├── case3_balloon
│   └── case4_tiers
├── tests/
│   ├── test_smoke.py        # scaffolding sanity tests (pass out of the box)
│   └── test_cases.py        # example expectations — make these pass, then add your own
├── run.py                   # python run.py cases/<case>
└── requirements.txt
```

## Run

```bash
# evaluate a single case (prints the Result as JSON)
python run.py cases/case1_feasible_even

# tests
pytest -q
```

Out of the box, `tests/test_smoke.py` passes and `tests/test_cases.py` fails —
the latter is your target. Go beyond those four cases with your own tests.

## What to submit

Your implementation, your tests, and a short README section describing:
- your approach and the alternatives you considered,
- **your interpretation of the payment shapes** (even / staircase / balloon — we
  left these loosely defined on purpose),
- assumptions you made, and known edge cases / limitations.

Budget ~5–6 hours. Prefer a correct, well-tested core over breadth. When in
doubt, write down your assumption and keep going.

---

## Implementation notes

### Approach

The problem decomposes into four pieces. The code keeps them in separate
files so each one is small and individually testable.

1. **Pick the payment shape from the creditor flags** (`feasibility/shapes.py`).
   `even_pays` → `"even"`. Else `is_ballooning_allowed` → `"balloon"`. Else
   `"staircase"`. The shape is not searched for — it is a direct function of
   the inputs.

2. **Build the canonical creditor-payment vector for a given `k`**
   (`feasibility/shapes.py`). The economic objective — "collect the program
   fee as early as possible" — translates into the operational rule "keep
   creditor payments as low as the floors allow early on, and push the slack
   to the end". Under that rule each shape has a closed form, so I don't have
   to enumerate arbitrary integer compositions:

   - *even* — `divmod(offer_total, k)` with the remainder cents distributed
     onto the latest payments (the literal §5.7 reading).
   - *balloon* — every position except the last sits at its position floor;
     the last absorbs the remainder. Token-pay cap and tier floors apply
     position-by-position, so if `k - 1 > max_token_pays` the low rail
     naturally steps up by one cent above base for the excess positions
     (a small staircase before the lump).
   - *staircase under `max_segments = S`* — a two-rail (low, high) layout.
     I iterate over the candidate low value `a` from smallest to largest;
     for each `a` I take the longest low rail `j` that is compatible with
     the token-pay cap and any tier floor inside positions 1..j; then I
     solve `j·a + (k - j)·b = offer_total` for the high rail and check that
     `b` clears the tier floor at position `k`. Smallest-`a`-first reflects
     the objective: the cheaper the early payments, the more cash is left
     to absorb the program fee. Two levels is always within `S ≥ 2`, so I
     don't fan out further — the objective doesn't reward it.

3. **Simulate the SDA date-by-date** (`feasibility/simulate.py`). I merge
   the existing ledger (credits dated after `as_of_date`, plus any committed
   debits) with the new creditor payments, bank fees, and optionally
   program fees, then walk the dates in order with credits-before-debits
   on each date.

4. **Greedy-allocate the program fee** (`feasibility/simulate.py`). With
   the creditor schedule fixed, computing the fee allocation that
   maximizes earliest collection is a standard left-to-right greedy: at
   each cadence date `d ≥ first_payment_date`, take
   `min(remaining_fee, min_{t ≥ d} balance_without_fee[t])`, subtract
   from every later balance, continue. If anything is left after the last
   eligible cadence date ≤ horizon, the schedule isn't feasible.

5. **Search `k` largest-to-smallest**. More cadence dates means more
   places to absorb the program fee, and (for balloon and staircase) the
   largest `k` defers the most cash. So I try `k` from
   `min(max_payments, max_terms, # cadence dates ≤ horizon)` downward and
   return the first feasible schedule.

6. **Part 2 — minimum extra funding** (`feasibility/engine.py`). Two
   independent bisection searches over integer cents:

   - *Lump sum L*: placed on `min(first_draft_date, first_payment_date)` —
     the earliest natural date where extra cash can sit and be useful.
     Bisect for the smallest L that makes the same shape-driven schedule
     feasible.
   - *Monthly increment X*: added to every credit ledger entry dated after
     `as_of_date` (i.e. every future draft). Bisect for the smallest X.
     `N` is the count of those drafts.

   Then apply both guardrails (`L ≤ 0.65 × offer_total`,
   `X ≤ max(10000, 0.40 × draft_amount_cents)`) and report
   `within_guardrail` plus a short reason on failure.

### Alternatives considered

- **ILP / OR-Tools.** The structure is constrained enough by the flags +
  objective that a closed-form vector per shape is straightforward;
  introducing an ILP would have obscured the reasoning and added a
  dependency for no win on this size of problem.
- **Brute-enumerating payment compositions** of `offer_total` over `k`
  positions. Combinatorial and unnecessary once the objective ("low early,
  high late") gives a deterministic canonical answer per shape.
- **An LP for fee allocation.** Greedy is provably optimal here — the only
  thing the fee can do is debit on a cadence date, the balance constraint
  is monotone in the cumulative fee, so "take as much as the future allows
  now" can't be beaten.
- **Analytical formulas for L and X.** Workable, but `k` itself can shift
  as funding rises, which makes the closed form annoying for staircase /
  balloon. Bisection (~25 iterations × a sub-millisecond feasibility check)
  is uniformly fast and easy to read.

### Shape interpretation (the open-ended bit)

- **Even.** Two distinct values at most, the higher ones at the end — the
  literal reading of §5.7. Token pays and tier floors are still checked
  by `validate_vector`, so an "even" split that violates them is rejected
  and the engine tries a different `k`.
- **Balloon.** The low rail sits at each position's floor. The token-pay
  cap can bump a slice of the low rail by one cent (so a balloon may
  actually include a small two-cent staircase before the final lump);
  tier floors that activate within the low rail simply raise that segment
  to the tier value. The last payment absorbs whatever is left, provided
  it doesn't dip below its predecessor or its own position floor — when
  it would, that `k` is dropped and the engine tries another.
- **Staircase.** Two levels only. `a` (the low rail) is searched smallest
  to largest; for each `a` the low rail length `j` is the largest value
  compatible with the token-pay cap and any tier floor inside positions
  1..j. The high rail `b` is whatever divides cleanly to hit `offer_total`
  exactly. Steps are placed where the floors / token cap force them to
  be, not by a separate optimization. For `max_segments ≥ 2` I always
  use two levels — fanning out further doesn't help the objective.

### Assumptions

- Future drafts == credit ledger entries dated after `as_of_date` (this is
  what the spec says explicitly: "the credits in the ledger ARE the
  drafts"). The monthly increment search bumps each such credit by `X`.
- The lump sum is placed on `min(first_draft_date, first_payment_date)` —
  the earliest natural date that lets it sit before any creditor payment.
- `min_payment_tiers` is read as-is (no sorting). Tiers are applied
  cumulatively via `max` so order doesn't matter.
- `max_terms` and `max_payments` bind identically (the spec calls them
  redundant); I take `min(...)` of both.
- `round_half_up` is implemented with `decimal.Decimal(str(...))` so the
  short decimal literals in the JSON inputs round exactly as the spec
  requires.

### Known limits / edge cases

- I don't try multiple distinct `k` per shape to pick the "fee-earliest"
  among feasible ones — the largest-`k`-first heuristic is good enough for
  the four cases and matches the stated objective for the dominant
  factor (more cadence dates = more fee landing slots). A second pass
  could compare cumulative fee curves across feasible `k` and pick the
  lex-best.
- The staircase search doesn't enumerate three- or four-level fan-outs
  under `max_segments ≥ 3` — it always returns a two-level schedule.
  Documented above; if a creditor profile ever wanted more granular
  steps, this is the place to extend.
- A "fee-only month before the first creditor payment" is not considered
  because §5.6 forbids it ("none before the first creditor payment date").
- Bisection bounds are loose (doubles up to a 10 B-cent hard cap). A
  pathological input that needs more would return `within_guardrail = False`
  with an explanatory reason rather than looping.
