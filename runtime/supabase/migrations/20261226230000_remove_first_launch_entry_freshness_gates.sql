-- Remove only the two stale-event age gates from First Launch candidate eligibility.
-- Preserve the 3-second BUY window, concentration cap, creator cap and execution guards.
BEGIN;
SET LOCAL lock_timeout='3s';

DO $migration$
DECLARE
  v_definition text;
  v_received constant text := '    AND f.received_at BETWEEN now()-interval ''35 seconds'' AND now()+interval ''5 seconds''' || E'\n';
  v_event constant text := '    AND f.event_at BETWEEN now()-interval ''12 seconds'' AND now()' || E'\n';
BEGIN
  SELECT pg_get_functiondef('sniper.first_launch_buy_candidates()'::regproc)
    INTO v_definition;

  IF position(v_received IN v_definition)=0 AND position(v_event IN v_definition)=0 THEN
    RAISE NOTICE 'First Launch freshness predicates already absent';
    RETURN;
  END IF;

  IF length(v_definition)-length(replace(v_definition,v_received,'')) <> length(v_received)
     OR length(v_definition)-length(replace(v_definition,v_event,'')) <> length(v_event) THEN
    RAISE EXCEPTION 'Expected First Launch freshness predicates not found exactly once; refusing partial change';
  END IF;

  v_definition := replace(v_definition,v_received,'');
  v_definition := replace(v_definition,v_event,'');
  EXECUTE v_definition;
END
$migration$;

COMMIT;
