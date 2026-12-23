-- Update readiness assertions for the separated standard Pump and accelerated First Launch lanes.
BEGIN;
SET LOCAL lock_timeout='3s';

DO $migration$
DECLARE
  v_definition text;
  v_old_declaration text;
  v_new_declaration text;
  v_old_capture_lookup text;
  v_new_capture_lookup text;
  v_old_entry_check text;
  v_new_entry_check text;
BEGIN
  v_definition := pg_catalog.pg_get_functiondef('public.sniper_live_engine_health()'::regprocedure);

  v_old_declaration := '  v_first_buy_source text;' || E'\n';
  v_new_declaration := '  v_first_buy_source text;' || E'\n' ||
                       '  v_first_launch_event_source text;' || E'\n';
  IF pg_catalog.strpos(v_definition, v_old_declaration) = 0 THEN
    RAISE EXCEPTION 'sniper_live_engine_health declaration shape changed';
  END IF;
  v_definition := pg_catalog.replace(v_definition, v_old_declaration, v_new_declaration);

  v_old_capture_lookup := $old$  SELECT p.prosrc INTO v_first_buy_source
  FROM pg_catalog.pg_proc p
  WHERE p.oid = pg_catalog.to_regprocedure('sniper.first_launch_buy_candidates()');

$old$;
  v_new_capture_lookup := $new$  SELECT p.prosrc INTO v_first_buy_source
  FROM pg_catalog.pg_proc p
  WHERE p.oid = pg_catalog.to_regprocedure('sniper.first_launch_buy_candidates()');

  SELECT p.prosrc INTO v_first_launch_event_source
  FROM pg_catalog.pg_proc p
  WHERE p.oid = pg_catalog.to_regprocedure('public.sniper_first_launch_event_candidates(jsonb,text)');

$new$;
  IF pg_catalog.strpos(v_definition, v_old_capture_lookup) = 0 THEN
    RAISE EXCEPTION 'sniper_live_engine_health First Launch lookup shape changed';
  END IF;
  v_definition := pg_catalog.replace(v_definition, v_old_capture_lookup, v_new_capture_lookup);

  v_old_entry_check := $old$  v_entry_ok :=
    pg_catalog.strpos(coalesce(v_paper_source, ''), 'min_buy_count') > 0
    AND pg_catalog.to_regprocedure('sniper.first_buy_only_active()') IS NOT NULL
    AND pg_catalog.strpos(coalesce(v_entry_source, ''), 'sniper.first_buy_only_active()') > 0
    AND pg_catalog.strpos(coalesce(v_entry_source, ''), 'sniper.first_launch_buy_candidates()') > 0
    AND pg_catalog.strpos(coalesce(v_entry_source, ''), 'sniper.legacy_live_entry_candidates_before_first_buy()') > 0
    AND pg_catalog.strpos(coalesce(v_first_buy_source, ''), 'f.buys_m5') = 0
    AND pg_catalog.strpos(coalesce(v_first_buy_source, ''), 'f.sells_m5') = 0
    AND pg_catalog.strpos(coalesce(v_first_buy_source, ''), 's.min_buy_count') = 0
    AND pg_catalog.strpos(coalesce(v_legacy_source, ''), 'count(DISTINCT t.trader)') > 0
    AND pg_catalog.strpos(coalesce(v_legacy_source, ''), 's.min_buy_count') > 0
    AND pg_catalog.strpos(coalesce(v_legacy_source, ''), 's.buy_window_seconds') > 0
    AND pg_catalog.strpos(coalesce(v_legacy_source, ''), 't.trader IS DISTINCT FROM e.creator') > 0;$old$;
  v_new_entry_check := $new$  v_entry_ok :=
    pg_catalog.strpos(coalesce(v_paper_source, ''), 'min_buy_count') > 0
    AND pg_catalog.to_regprocedure('sniper.first_buy_only_active()') IS NOT NULL
    -- Standard Pump RPC must remain legacy-only.
    AND pg_catalog.strpos(coalesce(v_entry_source, ''), 'sniper.legacy_live_entry_candidates_before_first_buy()') > 0
    AND pg_catalog.strpos(coalesce(v_entry_source, ''), 'sniper.first_launch_buy_candidates()') = 0
    -- The accelerated event RPC alone invokes the First Launch candidate gate.
    AND pg_catalog.strpos(coalesce(v_first_launch_event_source, ''), 'sniper.first_launch_buy_candidates()') > 0
    -- The accelerated gate has its own three-second transaction-concentration check,
    -- not the legacy min-buy-count / rolling-market-activity rules.
    AND pg_catalog.strpos(coalesce(v_first_buy_source, ''), 'max_buy_share') > 0
    AND pg_catalog.strpos(coalesce(v_first_buy_source, ''), '0.50') > 0
    AND pg_catalog.strpos(coalesce(v_first_buy_source, ''), 'f.buys_m5') = 0
    AND pg_catalog.strpos(coalesce(v_first_buy_source, ''), 'f.sells_m5') = 0
    AND pg_catalog.strpos(coalesce(v_first_buy_source, ''), 's.min_buy_count') = 0
    -- Ordinary Pump keeps its original breadth / window / creator protections.
    AND pg_catalog.strpos(coalesce(v_legacy_source, ''), 'count(DISTINCT t.trader)') > 0
    AND pg_catalog.strpos(coalesce(v_legacy_source, ''), 's.min_buy_count') > 0
    AND pg_catalog.strpos(coalesce(v_legacy_source, ''), 's.buy_window_seconds') > 0
    AND pg_catalog.strpos(coalesce(v_legacy_source, ''), 't.trader IS DISTINCT FROM e.creator') > 0;$new$;
  IF pg_catalog.strpos(v_definition, v_old_entry_check) = 0 THEN
    RAISE EXCEPTION 'sniper_live_engine_health entry check shape changed';
  END IF;
  EXECUTE pg_catalog.replace(v_definition, v_old_entry_check, v_new_entry_check);
END;
$migration$;

COMMIT;
