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
- Do not introduce an implicit -20% stop. The configured stop (and existing
  execution buffer) remains authoritative. Flash-dump and profit protection
  are distinct signals and are not replaced by widening a hard stop.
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

## Follow-up: stop review and direction of vertical-reversal ticks

The previous experimental -20% early stop is removed; only the explicitly
configured hard stop (with its existing execution buffer) may produce a
price-based `stop` reason. Profit lock and trailing exits remain independent.

The proposed migration `20261228172100_sniper_vertical_reversal_chronology.sql`
fixes all three existing Vertical Guard signatures. The tape is sorted newest
first; LEAD is the preceding older tick, whereas LAG is the newer tick.
The direction and per-second slope are now consistent. A recovered new high
cannot satisfy the repeated-down-tick reversal, and delayed old events cannot
pass a recent-event guard solely because of a new receive timestamp.
Broad 10 SOL flash-dump detection also requires sell volume to exceed buy
volume. The separate rolling 10% mark drawdown condition is unchanged pending
adequate mark/tape coverage for a comparative test. Jupiter's independent
exit-route policy remains unchanged; do not broaden emergency exits to it
without route-specific review.

Verify the migration fragments before deployment and run
`runtime/scripts/sniper_vertical_reversal_chronology_regression.sql` as a
read-only synthetic regression. The fix must not be treated as proof of
future profitability; it corrects inconsistent direction and stop semantics.
