DO $$
DECLARE
  v_definition text;
  v_before integer;
BEGIN
  v_definition := pg_catalog.pg_get_functiondef('public.sniper_live_dex_entry_candidates()'::regprocedure);
  v_before := (length(v_definition) - length(replace(v_definition, 'interval ''2 seconds''', ''))) / length('interval ''2 seconds''');
  IF v_before <> 1 THEN
    RAISE EXCEPTION 'Expected exactly one 2-second latest-trade guard, found %; migration stopped', v_before;
  END IF;
  v_definition := replace(v_definition, 'interval ''2 seconds''', 'interval ''15 seconds''');
  EXECUTE v_definition;
END $$;
