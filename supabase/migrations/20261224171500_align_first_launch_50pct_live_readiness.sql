-- Align the Live readiness validator with the active First Launch 50% concentration gate.
-- This changes only the validator's expected literal; no candidate or risk predicate changes.
BEGIN;
SET LOCAL lock_timeout='3s';

DO $migration$
DECLARE
  v_definition text;
  v_old constant text := '''0.70''';
  v_new constant text := '''0.50''';
  v_count integer;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_live_engine_health()'::regprocedure
  ) INTO v_definition;

  v_count := (
    length(v_definition) - length(replace(v_definition, v_old, ''))
  ) / length(v_old);

  IF v_count = 1 THEN
    v_definition := replace(v_definition, v_old, v_new);
    EXECUTE v_definition;
  ELSIF v_count = 0 AND position(v_new in v_definition) > 0 THEN
    NULL; -- Idempotent: already aligned.
  ELSE
    RAISE EXCEPTION
      'Expected exactly one stale 70%% readiness assertion; refusing unrelated function replacement';
  END IF;
END
$migration$;

COMMIT;
