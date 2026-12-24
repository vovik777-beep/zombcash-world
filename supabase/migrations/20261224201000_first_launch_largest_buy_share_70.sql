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
  v_old_comment constant text := '-- Largest individual BUY transaction must be <= 50% of total BUY volume.';
  v_new_comment constant text := '-- Largest individual BUY transaction must be <= 70% of total BUY volume.';
  v_original text;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'sniper.first_launch_buy_candidates()'::regprocedure
  ) INTO v_definition;
  v_original := v_definition;

  IF pg_catalog.strpos(v_definition, v_new) > 0 THEN
    -- The direct Production adjustment may already have changed the predicate.
    v_definition := replace(v_definition, v_old_comment, v_new_comment);
    IF v_definition IS DISTINCT FROM v_original THEN
      EXECUTE v_definition;
    END IF;
  ELSIF length(v_definition) - length(replace(v_definition, v_old, '')) = length(v_old) THEN
    v_definition := replace(v_definition, v_old, v_new);
    v_definition := replace(v_definition, v_old_comment, v_new_comment);
    EXECUTE v_definition;
  ELSE
    RAISE EXCEPTION
      'Expected exactly one First Launch 50%% concentration predicate; refusing unrelated function replacement';
  END IF;
END
$migration$;

COMMIT;
