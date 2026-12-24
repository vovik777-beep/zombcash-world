-- Record the Production-confirmed First Launch concentration threshold.
-- Change only the largest individual BUY share predicate; keep all other
-- First Launch gates and the three-second window untouched.
BEGIN;
SET LOCAL lock_timeout='3s';

DO $migration$
DECLARE
  v_definition text;
  v_old constant text := 'AND concentration.max_buy_share <= 0.50';
  v_new constant text := 'AND concentration.max_buy_share <= 0.70';
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'sniper.first_launch_buy_candidates()'::regprocedure
  ) INTO v_definition;

  IF pg_catalog.position(v_new IN v_definition) > 0 THEN
    -- Already applied (including the direct Production adjustment).
    NULL;
  ELSIF length(v_definition) - length(replace(v_definition, v_old, '')) = length(v_old) THEN
    EXECUTE replace(v_definition, v_old, v_new);
  ELSE
    RAISE EXCEPTION
      'Expected exactly one First Launch 50%% concentration predicate; refusing unrelated function replacement';
  END IF;
END
$migration$;

COMMIT;
