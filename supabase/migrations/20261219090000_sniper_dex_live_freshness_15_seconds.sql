DO $$
DECLARE
  v_definition text;
  v_before integer;
BEGIN
  v_definition := pg_catalog.pg_get_functiondef('public.sniper_live_dex_entry_candidates()'::regprocedure);
  v_before := (length(v_definition) - length(replace(v_definition, 'interval ''5 seconds''', ''))) / length('interval ''5 seconds''');
  IF v_before <> 3 THEN
    RAISE EXCEPTION 'Expected 3 five-second DEX freshness guards, found %; migration stopped', v_before;
  END IF;
  v_definition := replace(v_definition, 'interval ''5 seconds''', 'interval ''15 seconds''');
  EXECUTE v_definition;
END $$;
