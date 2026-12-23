-- First Launch: cap the creator's aggregate BUY volume over the complete
-- three-second launch window at strictly less than 1 SOL.
BEGIN;
SET LOCAL lock_timeout='3s';

DO $migration$
DECLARE
  v_definition text;
  v_old text := E'    -- Largest individual BUY transaction must be <= 50% of total BUY volume.\\n    AND concentration.max_buy_share <= 0.50';
  v_new text := E'    -- Largest individual BUY transaction must be <= 50% of total BUY volume.\\n    AND concentration.max_buy_share <= 0.50\\n    -- Creator BUY volume, deduplicated by transaction signature, must be < 1 SOL.\\n    AND coalesce((\\n      SELECT sum(dev_signature_buys.signature_sol)\\n      FROM (\\n        SELECT t.signature, max(t.sol_amount)::numeric AS signature_sol\\n        FROM sniper.token_trades t\\n        WHERE t.mint=f.mint\\n          AND t.trader=l.creator\\n          AND t.side=''buy''\\n          AND t.signature IS NOT NULL\\n          AND t.event_at >= first_trade.first_buy_at\\n          AND t.event_at <= first_trade.first_buy_at + interval ''3 seconds''\\n          AND t.event_at <= pg_catalog.clock_timestamp()\\n        GROUP BY t.signature\\n      ) dev_signature_buys\\n    ), 0) < 1.0';
BEGIN
  v_definition := pg_catalog.pg_get_functiondef('sniper.first_launch_buy_candidates()'::regprocedure);

  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'First Launch concentration predicate not found; refusing unsafe rewrite';
  END IF;
  IF pg_catalog.strpos(v_definition, 'dev_signature_buys') > 0 THEN
    RAISE EXCEPTION 'First Launch creator-volume predicate already exists';
  END IF;

  v_definition := pg_catalog.replace(v_definition, v_old, v_new);
  EXECUTE v_definition;
END;
$migration$;

COMMIT;
