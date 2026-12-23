-- Allow First Launch candidates when launch discovery has not populated pool yet.
-- Pump-specific event/source validation remains in the surrounding launch ingestion path.
BEGIN;
SET LOCAL lock_timeout='3s';

DO $migration$
DECLARE
  v_definition text;
  v_old_predicate text := E'    AND l.pool=''pump''\n';
BEGIN
  v_definition := pg_catalog.pg_get_functiondef('sniper.first_launch_buy_candidates()'::regprocedure);
  IF pg_catalog.strpos(v_definition, v_old_predicate) = 0 THEN
    RAISE EXCEPTION 'first_launch_buy_candidates pool predicate shape changed';
  END IF;
  v_definition := pg_catalog.replace(v_definition, v_old_predicate, '');
  EXECUTE v_definition;
END;
$migration$;

COMMIT;
