# Experimental exit runner and attribution review

**Review branch only.** The exit runner remains disabled by default. The
unsupported exact GeckoTerminal + GMGN CTO priority/double-lot override is
removed by default; set `SNIPER_ENABLE_LEGACY_GECKO_GMGN_DOUBLE_LOT=1` only to restore
the legacy behavior. No Production settings, migrations, or wallet actions are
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
- Use a 12% first target for Pump/First Launch, based on the Production finding
  that 150 First Launch, 139 Boost, 104 Pump and 80 Jupiter positions peaked at
  least 12% but ultimately closed non-positive. Boost/Jupiter retain their
  configured per-position target.
- Reuse the existing durable partial exit stages. Two stages dispose of 30% and
  60% cumulatively, retaining 40% for a runner.
- At stage 2, trail the marked peak by max(existing 8-10 point distance, 20% of
  peak gain capped at 40 points), protected by the first-target floor.
- Keep near-target profit lock before both stages are completed.
- An exit signal is not an executed fill. Fees, slippage, pool collapse and
  token-account constraints can invalidate the theoretical trigger.

Production cohort review: the exact GeckoTerminal + GMGN CTO combination was
negative across 130 closed positions in the 7-day review: 98 Boost positions
at -4.00% ROI (profit factor 0.579) and 32 Jupiter positions at -10.51% ROI
(profit factor 0.403). Its unconditional priority and double-lot privilege are
therefore removed by default. Set `SNIPER_ENABLE_LEGACY_GECKO_GMGN_DOUBLE_LOT=1` only
as a rollback to the legacy behavior. The ordinary profitability ranking remains.
Order preparation, SQL authorization and actual configured lot are unchanged.

## Verification before activation

1. Run `runtime/scripts/sniper_attribution_exit_review.sql` manually against a
   read-only production connection. It computes exact normalized source cohorts
   and earlier-vs-recent holdout outcomes without joining market-wide trades.
   It is an audit, not a selection rule or a claim of future profit.
2. Keep `SNIPER_EXPERIMENTAL_EXIT_RUNNER` unset in the live host until a
   prospective review and explicit rollout approval. Do not toggle the runner
   while positions are open; stage semantics would change mid-position.
3. Run unit tests and full runtime CI. Use a small, independently defined
   prospective sample and compare net P/L, profit factor, realized vs observed
   peaks, failed SELLs, fees and time in position.
4. Evaluate actual route quotes and partial-fill fees. The retained past price
   marks may be incomplete; a peak is not evidence a counterfactual sale filled.
5. If reviewed for rollout, make experiment settings independent, record entry
   and exit policy versions, establish a pre-approved daily loss limit, and stop
   the experiment on predetermined adverse results. Roll back by unsetting the
   flags, only after reconciliation of open positions.
