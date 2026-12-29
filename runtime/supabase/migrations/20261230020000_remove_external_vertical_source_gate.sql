-- Remove only the external source_details +300% (5m/1h) vertical-spike gate.
-- Keep first-independent-BUY 4x entry protection and live tape reversal detection.
BEGIN;
SET LOCAL lock_timeout='3s';

DO $migration$
DECLARE
  v_definition text;
  v_source_cte constant text := $old$
  WITH source_nodes AS (
    SELECT value AS node
      FROM jsonb_path_query(
        coalesce(p_source_details,'{}'::jsonb),
        '$.** ? (@.metrics.price_change_5m_pct >= 300 || @.metrics.price_change_1h_pct >= 300)'
      ) AS q(value)
  ), source_spike AS (
    SELECT EXISTS (
      SELECT 1 FROM source_nodes n
       WHERE coalesce(
         nullif(n.node->>'observed_at','')::timestamptz,
         nullif(n.node->>'source_message_at','')::timestamptz,
         nullif(n.node->>'timestamp','')::timestamptz
       ) BETWEEN pg_catalog.now()-interval '30 minutes'
         AND pg_catalog.now()+interval '5 seconds'
    ) AS triggered
  ), candidate_entry_input AS (
$old$;
  v_candidate_cte constant text := $new$
  WITH candidate_entry_input AS (
$new$;
  v_old_decision constant text := $old$
    SELECT source_spike.triggered AS source_triggered,
           entry_spike.triggered AS entry_triggered,
           coalesce(tape_risk.triggered,false) AS tape_triggered,
           candidate_entry.event_at IS NOT NULL AS has_candidate,
           open_lot.has_open
      FROM source_spike CROSS JOIN entry_spike CROSS JOIN candidate_entry
           CROSS JOIN tape_risk CROSS JOIN open_lot
$old$;
  v_new_decision constant text := $new$
    SELECT entry_spike.triggered AS entry_triggered,
           coalesce(tape_risk.triggered,false) AS tape_triggered,
           candidate_entry.event_at IS NOT NULL AS has_candidate,
           open_lot.has_open
      FROM entry_spike CROSS JOIN candidate_entry
           CROSS JOIN tape_risk CROSS JOIN open_lot
$new$;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_live_vertical_reversal_guard(text,jsonb)'::regprocedure
  ) INTO v_definition;

  IF position('source_nodes AS' IN v_definition)=0
     OR position('source_spike.triggered AS source_triggered' IN v_definition)=0
     OR position('recent_source_reported_300pct_plus_5m_or_1h_runup' IN v_definition)=0 THEN
    RAISE EXCEPTION 'Expected external source vertical gate not found; refusing function replacement';
  END IF;

  v_definition := replace(v_definition, v_source_cte, v_candidate_cte);
  v_definition := replace(v_definition, v_old_decision, v_new_decision);
  v_definition := replace(v_definition,
    'AND (decision.source_triggered OR decision.entry_triggered OR decision.tape_triggered)',
    'AND (decision.entry_triggered OR decision.tape_triggered)');
  v_definition := replace(v_definition,
    'WHEN decision.has_candidate AND decision.source_triggered THEN ''recent_source_reported_300pct_plus_5m_or_1h_runup''',
    '');

  IF position('source_nodes AS' IN v_definition)>0
     OR position('source_spike' IN v_definition)>0
     OR position('source_triggered' IN v_definition)>0
     OR position('recent_source_reported_300pct_plus_5m_or_1h_runup' IN v_definition)>0
     OR position('entry_price_4x_from_first_independent_buy' IN v_definition)=0
     OR position('post_spike_momentum_fade' IN v_definition)=0
     OR position('emergency_exit' IN v_definition)=0 THEN
    RAISE EXCEPTION 'Vertical guard rewrite validation failed; refusing function replacement';
  END IF;

  EXECUTE v_definition;
END
$migration$;

NOTIFY pgrst, 'reload schema';
COMMIT;
