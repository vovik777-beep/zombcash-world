-- Raise the existing First Launch creator BUY volume ceiling from 1 SOL
-- to 3 SOL across the complete first three-second window.
BEGIN;
SET LOCAL lock_timeout='3s';

DO $migration$
DECLARE
  v_definition text;
  v_old_comment text := '    -- Creator BUY volume, deduplicated by transaction signature, must be < 1 SOL.';
  v_new_comment text := '    -- Creator BUY volume, deduplicated by transaction signature, must be <= 3 SOL.';
  v_old_limit text := '    ), 0) < 1.0';
  v_new_limit text := '    ), 0) <= 3.0';
BEGIN
  v_definition := pg_catalog.pg_get_functiondef('sniper.first_launch_buy_candidates()'::regprocedure);
  IF pg_catalog.strpos(v_definition, v_old_comment) = 0 OR pg_catalog.strpos(v_definition, v_old_limit) = 0 THEN
    RAISE EXCEPTION 'Expected existing 1 SOL creator limit not found; refusing rewrite';
  END IF;
  v_definition := pg_catalog.replace(v_definition, v_old_comment, v_new_comment);
  v_definition := pg_catalog.replace(v_definition, v_old_limit, v_new_limit);
  EXECUTE v_definition;
END;
$migration$;

COMMIT;
