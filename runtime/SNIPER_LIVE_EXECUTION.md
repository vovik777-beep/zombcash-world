# Live execution and strategy controls

**Live only.** Does not require the Paper ingestion/batch migration. No user data,
private analytics, trade sizes, risk settings, or secrets are included.

## Changes

- Fresh price-trigger exits and flash-dump exits take priority over routine stale
  recovery. At most two stale recovery preflights per sweep, with process-local
  fairness; stale orders are neither parked nor discarded by this scheduler.
  This can defer routine stale-position retries intentionally.
- Re-check a price-trigger on the fresh snapshot under the per-position lock.
  A missing/reversed/expired price signal is not automatically broadcast.
- Do not probe unsupported provider route aliases; skip a route if its verified
  total real SOL reserve cannot cover the existing network-fee floor. Other
  venues remain available.
- Scale a mark-based expected SELL fallback by the actual remaining target
  quantity; a failed/malformed ledger refresh is an unknown outcome, not a
  confirmed close.
- Existing configured minimum BUY count becomes enforceable: 1 preserves the
  first external BUY path; higher values require distinct qualifying external
  buyers with fresh receive/event times. Already-attempted mints are not
  returned repeatedly (the deterministic first-buy order cannot be replayed).
- Current capacity and daily-loss order-prepare gates remain authoritative.
  Known SQL risk-gate exceptions are exposed as safe codes to stop screening
  other candidates for the same user. No risk values are changed by this PR.
- The new service-role-only automatic exit snapshot selects only positive-
  quantity open positions. Manual/reconciliation snapshot is left unchanged,
  including parked holdings.

## Staged rollout and evaluation

Apply the SQL migration to staging first. Validate the service-role RPC returns
only open positions, the legacy/manual snapshot still includes any eligible
parked holdings, and the first-buy and minimum distinct buyer policies follow
the configured value. Enable SNIPER_LIVE_ACTIVE_EXIT_SNAPSHOT_ENABLED=true
**only after** the new RPC is readable in staging and in the target environment.
Without the flag the worker uses the previous snapshot plus fresh-first
scheduling. If the RPC is enabled but unavailable, the exit sweep reports an
error instead of silently switching to a broader snapshot.

Keep the configured concurrency limit; do not increase exposure or default
trade size to fill empty slots. Test quality/risk setting changes separately
from execution updates against the confirmed Live ledger, with entry-age and
network-failure attribution, realized net P/L, win rate, average win/loss,
confirmed fees, exposure, and drawdown. A current mark is not realized P/L;
parked-mark valuations may be stale, and failed on-chain transactions can pay
network fees. Reconcile wallet movements separately (deposits/withdrawals
are not strategy profits). A higher distinct-buyer threshold is a hypothesis,
not proven an improvement. No forced trade or deployment is part of this PR.

Compare results with a chronological holdout and no increased capital, then
evaluate a separately approved limited-size Live rollout. Stop-loss and daily
loss thresholds are operator decisions; code cannot guarantee a realized stop
price or positive P/L when liquidity disappears.

## Confirmed entry-price attribution and offline evaluation

The live entry worker passes the selected feed tick's reference price through
to confirmed BUY fill accounting. A single execution-drift metric compares
the ledger's actual SOL/token ratio with that reference in basis points.
It uses only existing data and makes no additional RPC or database call.
Missing, invalid and non-finite reference/amount data are ignored. The
metric is diagnostic (not the provider's quoted slippage); it includes
movement and execution effects between the reference tick and settlement.
Asynchronous recovery fills without a captured reference remain unaffected.

Run `runtime/scripts/sniper_profitability_review.sql` manually for a
read-only historical comparison of candidate price appreciation cutoffs,
using only trades observed by order preparation time as input. The baseline
and chronological holdout both report sample coverage and net P/L of
actually executed selected trades. Do not treat fewer trades or smaller
absolute losses as proof of positive expectancy; account separately for
failed-transaction fees and unavailable replacement trades. No live trading
threshold, risk setting, sizing, slot limit, retry policy or timing changes.
