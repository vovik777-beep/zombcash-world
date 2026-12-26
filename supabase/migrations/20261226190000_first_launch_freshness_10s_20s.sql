-- Tighten First Launch event and receipt freshness without changing the
-- three-second BUY observation window or any concentration/creator/safety gate.
BEGIN;
SET LOCAL lock_timeout='3s';
SET LOCAL statement_timeout='15s';

DO $migration$
DECLARE
  v_definition text;
BEGIN
  -- Reject delayed trade events at ingestion: event_at may be at most 10s old
  -- and may be up to 5s ahead to tolerate provider clock skew.
  v_definition := pg_catalog.pg_get_functiondef(
    'public.sniper_first_launch_event_candidates(jsonb,text)'::regprocedure
  );
  IF pg_catalog.strpos(v_definition, 'clock_timestamp()-interval ''35 seconds''') = 0
     OR pg_catalog.strpos(v_definition, 'clock_timestamp()+interval ''2 seconds''') = 0 THEN
    RAISE EXCEPTION 'First Launch event-ingest freshness contract changed; refusing rewrite';
  END IF;
  v_definition := pg_catalog.replace(
    v_definition,
    'clock_timestamp()-interval ''35 seconds''',
    'clock_timestamp()-interval ''10 seconds'''
  );
  v_definition := pg_catalog.replace(
    v_definition,
    'clock_timestamp()+interval ''2 seconds''',
    'clock_timestamp()+interval ''5 seconds'''
  );
  EXECUTE v_definition;

  -- Candidate eligibility is checked again after the full 3s observation
  -- window. received_at limits ingestion/queue age independently of event age.
  v_definition := pg_catalog.pg_get_functiondef(
    'sniper.first_launch_buy_candidates()'::regprocedure
  );
  IF pg_catalog.strpos(v_definition, 'AND f.price_sol > 0') = 0
     OR pg_catalog.strpos(v_definition, 'AND f.event_at BETWEEN') > 0
     OR pg_catalog.strpos(v_definition, 'AND f.received_at BETWEEN') > 0 THEN
    RAISE EXCEPTION 'First Launch candidate freshness insertion point changed; refusing rewrite';
  END IF;
  v_definition := pg_catalog.replace(
    v_definition,
    'AND f.price_sol > 0',
    'AND f.price_sol > 0
    AND f.event_at BETWEEN pg_catalog.clock_timestamp()-interval ''10 seconds''
                       AND pg_catalog.clock_timestamp()+interval ''5 seconds''
    AND f.received_at BETWEEN pg_catalog.clock_timestamp()-interval ''20 seconds''
                          AND pg_catalog.clock_timestamp()+interval ''5 seconds'''
  );
  EXECUTE v_definition;
END;
$migration$;

COMMIT;
