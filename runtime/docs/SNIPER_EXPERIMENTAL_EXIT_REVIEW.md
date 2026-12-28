# Experimental exit runner and attribution review

**Review branch only.** Neither experiment is enabled by default. No production
settings, database migrations, order size configuration, or wallet actions are
changed by this patch.

## Hypothesis

A small number of high-return positions may carry much of the gross winning P/L.
Increasing take-profit alone is not an adequate response; large losing positions
and positions that briefly reach a profit then reverse can erase those gains.

With `SNIPER_EXPERIMENTAL_EXIT_RUNNER=1` explicitly set for a reviewed deployment:
- Preserve existing configured hard stops and all flash-dump, idle, SELL retry,
  reconciliation, fee-floor and position-lock safeguards.
- Introduce an experimental early-loss trigger at a marked -20% before the
  first profit target, without relaxing a tighter configured stop.
- Reuse the existing durable partial exit stages for eligible Jupiter positions,
  otherwise fall back to the old policy. Two stages dispose of 30% and 60%
  cumulatively, retaining 40% for a runner. Pump and Boost retain their stage targets.
- At stage 2, trail the marked peak by max(existing 8-10 point distance, 20% of
  peak gain capped at 40 points), protected by the first-target floor.
- Keep near-target profit lock before both stages are completed.
- An exit signal is not an executed fill. Fees, slippage, pool collapse and
  token-account constraints can invalidate the theoretical trigger.

Only when `SNIPER_EXPERIMENTAL_NO_DOUBLE_LOT=1` is explicitly set, the exact
GeckoTerminal + GMGN CTO combination loses its unconditional priority and
double-lot privilege. Its ordinary existing profitability ranking remains.
Order preparation, SQL authorization and actual configured lot are unchanged.

## Verification before activation

1. Run `runtime/scripts/sniper_attribution_exit_review.sql` manually against a
   read-only production connection. It computes exact normalized source cohorts
   and earlier-vs-recent holdout outcomes without joining market-wide trades.
   It is an audit, not a selection rule or a claim of future profit.
2. Keep both flags unset in the live host until explicit approval. Do not toggle
   the runner while positions are open; stage semantics would change mid-position.
3. Run unit tests and full runtime CI. Use a small, independently defined
   prospective sample and compare net P/L, profit factor, realized vs observed
   peaks, failed SELLs, fees and time in position.
4. Evaluate actual route quotes and partial-fill fees. The retained past price
   marks may be incomplete; a peak is not evidence a counterfactual sale filled.
5. If reviewed for rollout, make experiment settings independent, record entry
   and exit policy versions, establish a pre-approved daily loss limit, and stop
   the experiment on predetermined adverse results. Roll back by unsetting the
   flags, only after reconciliation of open positions.
