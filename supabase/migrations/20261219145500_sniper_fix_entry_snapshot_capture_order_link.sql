-- Fix entry snapshot capture for positions whose order UUID is not mirrored
-- in sniper.dex_entry_orders. The position's entry_order_id is the DEX-entry marker.
CREATE OR REPLACE FUNCTION sniper.capture_dex_entry_snapshot()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_market_cap_sol numeric;
  v_sol_usd numeric;
  v_liquidity_usd numeric;
  v_entry_at timestamptz;
BEGIN
  IF NEW.entry_order_id IS NULL THEN RETURN NEW; END IF;
  v_entry_at := coalesce(NEW.opened_at, pg_catalog.now());

  SELECT t.market_cap_sol INTO v_market_cap_sol
  FROM sniper.token_trades t
  WHERE t.mint = NEW.mint AND lower(t.side) = 'buy' AND t.market_cap_sol > 0
    AND t.event_at BETWEEN v_entry_at - interval '15 seconds' AND v_entry_at + interval '2 seconds'
  ORDER BY abs(extract(epoch FROM (t.event_at - v_entry_at))), t.received_at DESC, t.id DESC
  LIMIT 1;

  SELECT s.price_usd INTO v_sol_usd
  FROM sniper.sol_usd_price s
  WHERE s.price_usd > 0 AND s.updated_at <= v_entry_at + interval '5 seconds'
  ORDER BY s.updated_at DESC LIMIT 1;

  SELECT d.liquidity_usd INTO v_liquidity_usd
  FROM sniper.dex_signal_observations d
  WHERE d.mint = NEW.mint
    AND d.observed_at BETWEEN v_entry_at - interval '90 seconds' AND v_entry_at + interval '5 seconds'
  ORDER BY abs(extract(epoch FROM (d.observed_at - v_entry_at))), d.observed_at DESC
  LIMIT 1;

  NEW.entry_market_cap_usd := CASE WHEN v_market_cap_sol > 0 AND v_sol_usd > 0
    THEN v_market_cap_sol * v_sol_usd ELSE NULL END;
  NEW.entry_liquidity_usd := v_liquidity_usd;
  NEW.entry_fee_sol := coalesce(NEW.total_fees_sol, 0);
  NEW.entry_cost_sol := coalesce(NEW.initial_invested_sol, NEW.invested_sol, 0)
                        + coalesce(NEW.total_fees_sol, 0);
  NEW.entry_snapshot_at := v_entry_at;
  RETURN NEW;
END;
$function$;

-- Backfill only where the original entry-time source data is still available.
UPDATE sniper.positions p
SET entry_market_cap_usd = (
      SELECT t.market_cap_sol * s.price_usd
      FROM sniper.token_trades t
      CROSS JOIN LATERAL (
        SELECT sp.price_usd FROM sniper.sol_usd_price sp
        WHERE sp.price_usd > 0
          AND sp.updated_at <= coalesce(p.opened_at, p.created_at) + interval '5 seconds'
        ORDER BY sp.updated_at DESC LIMIT 1
      ) s
      WHERE t.mint = p.mint AND lower(t.side) = 'buy' AND t.market_cap_sol > 0
        AND t.event_at BETWEEN coalesce(p.opened_at, p.created_at) - interval '15 seconds'
                           AND coalesce(p.opened_at, p.created_at) + interval '2 seconds'
      ORDER BY abs(extract(epoch FROM (t.event_at - coalesce(p.opened_at, p.created_at)))),
               t.received_at DESC, t.id DESC
      LIMIT 1
    ),
    entry_liquidity_usd = (
      SELECT d.liquidity_usd FROM sniper.dex_signal_observations d
      WHERE d.mint = p.mint
        AND d.observed_at BETWEEN coalesce(p.opened_at, p.created_at) - interval '90 seconds'
                              AND coalesce(p.opened_at, p.created_at) + interval '5 seconds'
      ORDER BY abs(extract(epoch FROM (d.observed_at - coalesce(p.opened_at, p.created_at)))),
               d.observed_at DESC
      LIMIT 1
    ),
    entry_fee_sol = coalesce(p.total_fees_sol, 0),
    entry_cost_sol = coalesce(p.initial_invested_sol, p.invested_sol, 0) + coalesce(p.total_fees_sol, 0),
    entry_snapshot_at = coalesce(p.opened_at, p.created_at)
WHERE p.entry_order_id IS NOT NULL AND p.entry_snapshot_at IS NULL;
