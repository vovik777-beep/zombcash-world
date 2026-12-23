-- First Launch: cap the creator's aggregate BUY volume over the complete
-- three-second launch window at strictly less than 1 SOL.
BEGIN;
SET LOCAL lock_timeout='3s';

DO $migration$
DECLARE
  v_definition text;
  v_old text := 'AND concentration.max_buy_share <= 0.50';
  v_new text := $replacement$AND concentration.max_buy_share <= 0.50
    -- Creator BUY volume, deduplicated by transaction signature, must be < 1 SOL.
    AND coalesce((
      SELECT sum(dev_signature_buys.signature_sol)
      FROM (
        SELECT t.signature, max(t.sol_amount)::numeric AS signature_sol
        FROM sniper.token_trades t
        WHERE t.mint=f.mint
          AND t.trader=l.creator
          AND t.side='buy'
          AND t.signature IS NOT NULL
          AND t.event_at >= first_trade.first_buy_at
          AND t.event_at <= first_trade.first_buy_at + interval '3 seconds'
          AND t.event_at <= pg_catalog.clock_timestamp()
        GROUP BY t.signature
      ) dev_signature_buys
    ), 0) < 1.0$replacement$;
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
