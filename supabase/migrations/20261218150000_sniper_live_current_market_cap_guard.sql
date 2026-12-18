-- Use the latest on-chain trade price for the live market-cap gate.
-- Pump.fun tokens have a fixed 1B token supply; launch-time cap is only a snapshot.
DO $migration$
DECLARE
  definition text;
  old_block text := $old$
gated_qualified AS (
  SELECT q.* FROM qualified q
  WHERE q.launch_at < pg_catalog.now() - interval '30 minutes'
     OR EXISTS (
       SELECT 1 FROM sniper.sol_usd_price fx
       JOIN sniper.launches cap_launch ON cap_launch.mint=q.mint
       WHERE fx.singleton_id=1
         AND fx.updated_at >= pg_catalog.now() - interval '60 seconds'
         AND fx.price_usd > 0
         AND cap_launch.market_cap_sol IS NOT NULL
         AND cap_launch.market_cap_sol > 0
         AND cap_launch.market_cap_sol * fx.price_usd <= 3000
     )
)
$old$;
  new_block text := $new$
gated_qualified AS (
  SELECT q.* FROM qualified q
  WHERE q.launch_at < pg_catalog.now() - interval '30 minutes'
     OR EXISTS (
       SELECT 1
       FROM sniper.sol_usd_price fx
       JOIN sniper.launches cap_launch ON cap_launch.mint=q.mint
       CROSS JOIN LATERAL (
         SELECT t.price_sol, t.market_cap_sol
         FROM sniper.token_trades t
         WHERE t.mint=q.mint
           AND t.price_sol > 0
           AND t.event_at >= pg_catalog.now() - interval '5 seconds'
           AND t.event_at <= pg_catalog.now() + interval '2 seconds'
           AND t.received_at >= pg_catalog.now() - interval '5 seconds'
           AND t.received_at <= pg_catalog.now() + interval '2 seconds'
           AND t.received_at-t.event_at <= interval '5 seconds'
         ORDER BY t.event_at DESC, t.id DESC
         LIMIT 1
       ) current_trade
       WHERE fx.singleton_id=1
         AND fx.updated_at >= pg_catalog.now() - interval '60 seconds'
         AND fx.price_usd > 0
         AND (
           (current_trade.market_cap_sol > 0
             AND current_trade.market_cap_sol * fx.price_usd <= 3000)
           OR
           (cap_launch.pool='pump'
             AND current_trade.market_cap_sol IS NULL
             AND current_trade.price_sol * 1000000000 * fx.price_usd <= 3000)
         )
     )
)
$new$;
BEGIN
  SELECT pg_get_functiondef('public.sniper_live_entry_candidates()'::regprocedure)
    INTO definition;

  -- Persist the requested single-independent-buyer threshold in every path.
  definition := replace(definition,
    'greatest(3,coalesce(e.min_buy_count,3))',
    'greatest(1,coalesce(e.min_buy_count,1))');
  definition := replace(definition,
    'greatest(3,coalesce(m.min_buy_count,3))',
    'greatest(1,coalesce(m.min_buy_count,1))');

  IF position(old_block in definition) > 0 THEN
    definition := replace(definition, old_block, new_block);
  ELSIF position('current_trade.price_sol * 1000000000 * fx.price_usd <= 3000' in definition) = 0 THEN
    RAISE EXCEPTION 'Expected market-cap gate not found; refusing unsafe replacement';
  END IF;

  IF position('greatest(3,coalesce(e.min_buy_count,3))' in definition) > 0
     OR position('greatest(3,coalesce(m.min_buy_count,3))' in definition) > 0 THEN
    RAISE EXCEPTION 'Three-buyer floor remains in live entry function';
  END IF;

  EXECUTE definition;
END;
$migration$;
