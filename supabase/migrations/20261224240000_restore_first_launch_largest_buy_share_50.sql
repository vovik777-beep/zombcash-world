-- Restore the Production First Launch concentration threshold to 50%.
-- Change only the largest individual BUY share predicate; preserve every
-- other First Launch gate, event window, and creator-volume rule.
BEGIN;
SET LOCAL lock_timeout='3s';

DO $migration$
DECLARE
  v_definition text;
  v_old constant text := 'AND concentration.max_buy_share <= 0.70';
  v_new constant text := 'AND concentration.max_buy_share <= 0.50';
  v_old_comment constant text := '-- Largest individual BUY transaction must be <= 70% of total BUY volume.';
  v_new_comment constant text := '-- Largest individual BUY transaction must be <= 50% of total BUY volume.';
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'sniper.first_launch_buy_candidates()'::regprocedure
  ) INTO v_definition;

  IF length(v_definition) - length(replace(v_definition, v_old, '')) = length(v_old) THEN
    v_definition := replace(v_definition, v_old, v_new);
    v_definition := replace(v_definition, v_old_comment, v_new_comment);
    EXECUTE v_definition;
  ELSIF position(v_new in v_definition) > 0 THEN
    -- Idempotent when the Production function is already back at 50%.
    NULL;
  ELSE
    RAISE EXCEPTION
      'Expected exactly one First Launch 70%% concentration predicate; refusing unrelated function replacement';
  END IF;
END
$migration$;

COMMIT;
