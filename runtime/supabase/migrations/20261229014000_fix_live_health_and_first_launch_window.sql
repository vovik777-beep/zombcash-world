-- First Launch's four-second observation, signature concentration, wallet
-- concentration and buy freshness must match the production readiness contract.
-- Preserve all other selection, execution, slot and legacy/Paper protections.
DO $migration$
DECLARE
  v_candidate text;
  v_health text;
  v_old text;
  v_new text;
  v_count integer;
  v_i integer;
  v_old_gates constant text[] := ARRAY[
    $gate$quality.top_wallet_share <= 0.25$gate$,
    $gate$quality.latest_trade_at >= pg_catalog.clock_timestamp()-interval '2 seconds'$gate$
  ];
  v_new_gates constant text[] := ARRAY[
    $gate$quality.top_wallet_share <= 0.40$gate$,
    $gate$quality.latest_trade_at >= pg_catalog.clock_timestamp()-interval '4 seconds'$gate$
  ];
  v_old_health constant text := $old$    AND pg_catalog.strpos(coalesce(v_first_buy_source, ''), '0.50') > 0$old$;
  v_new_health constant text := $new$    AND pg_catalog.strpos(coalesce(v_first_buy_source, ''), 'concentration.max_buy_share <= 0.40') > 0
    AND pg_catalog.strpos(coalesce(v_first_buy_source, ''), 'pg_catalog.clock_timestamp() >= first_trade.first_buy_at + interval ''4 seconds''') > 0
    AND pg_catalog.strpos(coalesce(v_first_buy_source, ''), 'quality.top_wallet_share <= 0.40') > 0
    AND pg_catalog.strpos(coalesce(v_first_buy_source, ''), 'quality.latest_trade_at >= pg_catalog.clock_timestamp()-interval ''4 seconds''') > 0
    AND pg_catalog.strpos(coalesce(v_first_buy_source, ''), 'quality.independent_buyers_5s >= 2') > 0
    AND pg_catalog.strpos(coalesce(v_first_buy_source, ''), 'quality.independent_buy_sol_5s > quality.sell_sol_5s') > 0
    AND pg_catalog.strpos(coalesce(v_first_buy_source, ''), 'quality.latest_trade_side=''buy''') > 0
    AND pg_catalog.strpos(coalesce(v_first_buy_source, ''), 'quality.latest_trade_trader IS DISTINCT FROM l.creator') > 0$new$;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'sniper.first_launch_buy_candidates()'::pg_catalog.regprocedure
  ) INTO v_candidate;
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_live_engine_health()'::pg_catalog.regprocedure
  ) INTO v_health;

  IF pg_catalog.strpos(v_candidate, 'concentration.max_buy_share <= 0.40') = 0
     OR pg_catalog.strpos(v_candidate, $gate$pg_catalog.clock_timestamp() >= first_trade.first_buy_at + interval '4 seconds'$gate$) = 0
     OR pg_catalog.strpos(v_candidate, 'live_entry_flow_quality_v2') = 0 THEN
    RAISE EXCEPTION 'First Launch definition drift: expected four-second 40%% concentration gate';
  END IF;

  FOR v_i IN 1..pg_catalog.array_length(v_old_gates, 1) LOOP
    v_old := v_old_gates[v_i];
    v_new := v_new_gates[v_i];
    v_count := (pg_catalog.length(v_candidate) -
                pg_catalog.length(pg_catalog.replace(v_candidate, v_old, ''))) /
                pg_catalog.length(v_old);
    IF v_count = 1 AND pg_catalog.strpos(v_candidate, v_new) = 0 THEN
      v_candidate := pg_catalog.replace(v_candidate, v_old, v_new);
    ELSIF v_count <> 0 OR pg_catalog.strpos(v_candidate, v_new) = 0 THEN
      RAISE EXCEPTION 'First Launch quality definition drift; refusing unrelated function replacement: %', v_old;
    END IF;
  END LOOP;

  v_count := (pg_catalog.length(v_health) -
              pg_catalog.length(pg_catalog.replace(v_health, v_old_health, ''))) /
              pg_catalog.length(v_old_health);
  IF v_count = 1 AND pg_catalog.strpos(v_health, v_new_health) = 0 THEN
    v_health := pg_catalog.replace(v_health, v_old_health, v_new_health);
    v_health := pg_catalog.replace(v_health, 'three-second transaction-concentration check',
                                   'four-second transaction-concentration check');
  ELSIF v_count <> 0 OR pg_catalog.strpos(v_health, v_new_health) = 0 THEN
    RAISE EXCEPTION 'Live health definition drift; refusing unrelated function replacement';
  END IF;

  EXECUTE v_candidate;
  EXECUTE v_health;

  -- The migration is atomic: never leave a changed filter with a false health
  -- gate. Do not mask failures of separate readiness checks.
  IF (public.sniper_live_engine_health()->'checks'->>'entry_buy_count_filter')
     IS DISTINCT FROM 'true' THEN
    RAISE EXCEPTION 'First Launch readiness contract did not pass after migration';
  END IF;
END
$migration$;
