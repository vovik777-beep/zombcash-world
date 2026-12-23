-- Evaluate First Launch only after the full three-second BUY window has closed.
-- There is deliberately no maximum BUY-count rule; only data completeness and
-- largest-single-BUY concentration remain as trade-window quality checks.
BEGIN;
SET LOCAL lock_timeout='3s';

DO $migration$
DECLARE
  v_definition text;
  v_old_count text := E'    AND trade_window.buy_count < 5\\n';
  v_old_window text := E'    AND pg_catalog.clock_timestamp() < first_trade.first_buy_at + interval ''3 seconds''\\n';
  v_new_window text := E'    AND pg_catalog.clock_timestamp() >= first_trade.first_buy_at + interval ''3 seconds''\\n';
BEGIN
  v_definition := pg_catalog.pg_get_functiondef('sniper.first_launch_buy_candidates()'::regprocedure);

  IF pg_catalog.strpos(v_definition, v_old_count) = 0 THEN
    RAISE EXCEPTION 'First Launch max BUY-count predicate not found; refusing unsafe rewrite';
  END IF;
  v_definition := pg_catalog.replace(v_definition, v_old_count, '');

  IF pg_catalog.strpos(v_definition, v_old_window) = 0 THEN
    RAISE EXCEPTION 'First Launch three-second open-window predicate not found; refusing unsafe rewrite';
  END IF;
  v_definition := pg_catalog.replace(v_definition, v_old_window, v_new_window);

  EXECUTE v_definition;
END;
$migration$;

COMMIT;