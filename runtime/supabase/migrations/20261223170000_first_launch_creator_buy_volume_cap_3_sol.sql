-- Reject First Launch candidates when the creator's cumulative BUY volume
-- in the complete first three-second window is 3 SOL or more.
-- Deduplicate token_trades by signature because one on-chain BUY can be ingested
-- more than once by overlapping trade providers.
BEGIN;
SET LOCAL lock_timeout='3s';

DO $migration$
DECLARE
  v_definition text;
  v_anchor text := '    AND concentration.max_buy_share <= 0.50';
  v_replacement text := $predicate$    AND concentration.max_buy_share <= 0.50
    -- Total creator BUY volume across the complete first three-second window
    -- must be strictly below 3 SOL. Count each transaction signature once.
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
    ), 0::numeric) < 3::numeric
    -- Fail closed if a creator BUY in the window has no positive SOL amount.
    AND NOT EXISTS (
      SELECT 1
      FROM sniper.token_trades t
      WHERE t.mint=f.mint
        AND t.trader=l.creator
        AND t.side='buy'
        AND t.signature IS NOT NULL
        AND t.event_at >= first_trade.first_buy_at
        AND t.event_at <= first_trade.first_buy_at + interval '3 seconds'
        AND t.event_at <= pg_catalog.clock_timestamp()
      GROUP BY t.signature
      HAVING max(t.sol_amount) IS NULL OR max(t.sol_amount) <= 0
    )$predicate$;
BEGIN
  v_definition := pg_catalog.pg_get_functiondef('sniper.first_launch_buy_candidates()'::regprocedure);

  IF pg_catalog.strpos(v_definition, v_anchor) = 0 THEN
    RAISE EXCEPTION 'First Launch concentration predicate not found; refusing unsafe rewrite';
  END IF;
  IF pg_catalog.strpos(v_definition, 'dev_signature_buys.signature_sol') > 0 THEN
    RAISE EXCEPTION 'First Launch Dev 3 SOL cap already exists; refusing duplicate rewrite';
  END IF;

  v_definition := pg_catalog.replace(v_definition, v_anchor, v_replacement);
  EXECUTE v_definition;
END;
$migration$;

COMMIT;
