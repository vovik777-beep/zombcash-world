-- Lower the young-token live entry market-cap ceiling from $3,000 to $2,000.
-- Preserve the fresh-trade price calculation and all other entry gates.
DO $migration$
DECLARE
  definition text;
  replaced integer := 0;
BEGIN
  SELECT pg_get_functiondef('public.sniper_live_entry_candidates()'::regprocedure)
    INTO definition;

  IF position('current_trade.market_cap_sol * fx.price_usd <= 3000' in definition) > 0 THEN
    definition := replace(definition,
      'current_trade.market_cap_sol * fx.price_usd <= 3000',
      'current_trade.market_cap_sol * fx.price_usd <= 2000');
    replaced := replaced + 1;
  END IF;

  IF position('current_trade.price_sol * 1000000000 * fx.price_usd <= 3000' in definition) > 0 THEN
    definition := replace(definition,
      'current_trade.price_sol * 1000000000 * fx.price_usd <= 3000',
      'current_trade.price_sol * 1000000000 * fx.price_usd <= 2000');
    replaced := replaced + 1;
  END IF;

  IF replaced = 0 THEN
    IF position('current_trade.market_cap_sol * fx.price_usd <= 2000' in definition) = 0
       OR position('current_trade.price_sol * 1000000000 * fx.price_usd <= 2000' in definition) = 0 THEN
      RAISE EXCEPTION 'Expected $3,000 market-cap gate not found; refusing unsafe replacement';
    END IF;
  END IF;

  IF position('current_trade.market_cap_sol * fx.price_usd <= 3000' in definition) > 0
     OR position('current_trade.price_sol * 1000000000 * fx.price_usd <= 3000' in definition) > 0 THEN
    RAISE EXCEPTION 'Old $3,000 market-cap threshold remains';
  END IF;

  EXECUTE definition;
END;
$migration$;
