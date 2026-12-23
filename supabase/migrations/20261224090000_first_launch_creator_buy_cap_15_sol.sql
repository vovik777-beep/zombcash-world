-- Tighten the First Launch creator BUY spend guard from <17 SOL to <15 SOL.
-- Applies to both the persisted create-event amount and the trade-history fallback.
BEGIN;
SET LOCAL lock_timeout='3s';

DO $migration$
DECLARE
  v_definition text;
  v_old_event text := 'l.creator_buy_sol < 17.0';
  v_new_event text := 'l.creator_buy_sol < 15.0';
  v_old_fallback text := '), 0) < 17.0';
  v_new_fallback text := '), 0) < 15.0';
BEGIN
  v_definition := pg_catalog.pg_get_functiondef('sniper.first_launch_buy_candidates()'::regprocedure);

  IF pg_catalog.strpos(v_definition, v_old_event) = 0 THEN
    RAISE EXCEPTION 'First Launch creator_buy_sol 17 SOL guard not found; refusing rewrite';
  END IF;
  IF pg_catalog.strpos(v_definition, v_old_fallback) = 0 THEN
    RAISE EXCEPTION 'First Launch creator trade-history 17 SOL guard not found; refusing rewrite';
  END IF;
  IF pg_catalog.strpos(v_definition, v_new_event) > 0
     OR pg_catalog.strpos(v_definition, v_new_fallback) > 0 THEN
    RAISE EXCEPTION 'First Launch 15 SOL creator guard already present; refusing ambiguous rewrite';
  END IF;

  v_definition := pg_catalog.replace(v_definition, v_old_event, v_new_event);
  v_definition := pg_catalog.replace(v_definition, v_old_fallback, v_new_fallback);
  EXECUTE v_definition;
END;
$migration$;

COMMIT;
