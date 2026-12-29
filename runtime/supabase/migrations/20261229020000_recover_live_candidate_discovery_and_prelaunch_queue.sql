-- Recover active DexScreener/GeckoTerminal candidates in the existing DEX lane.
-- Pre-Launch flow ranking and completion-driven bounded preflight are already
-- present in Production; this migration preserves them and only updates source
-- freshness/route ownership plus DEX discovery breadth.
BEGIN;
SET LOCAL lock_timeout = '3s';

-- The existing DEX mux already consumes dex_discovery_market_candidates().
-- Refresh provider-presence timestamps separately from payload-change time,
-- widen discovery-only profile freshness, and increase the bounded intake.
DO $dex_discovery_market_candidates$
DECLARE
  v_definition text;
  v_old text;
  v_new text;
  v_count integer;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'sniper.dex_discovery_market_candidates()'::regprocedure
  ) INTO v_definition;

  v_old := 'c.source_details->sk->>''observed_at''';
  v_new := 'COALESCE(c.source_details->sk->>''last_observed_at'',c.source_details->sk->>''observed_at'')';
  v_count := (pg_catalog.length(v_definition) - pg_catalog.length(
    pg_catalog.replace(v_definition, v_old, '')
  )) / pg_catalog.length(v_old);
  IF v_count <> 2 THEN
    RAISE EXCEPTION 'dex_discovery_observed_at_anchor_count_%', v_count;
  END IF;
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);

  v_old := 'BETWEEN pg_catalog.now()-interval ''45 seconds'' AND pg_catalog.now()+interval ''5 seconds''';
  v_count := (pg_catalog.length(v_definition) - pg_catalog.length(
    pg_catalog.replace(v_definition, v_old, '')
  )) / pg_catalog.length(v_old);
  IF v_count <> 3 THEN
    RAISE EXCEPTION 'dex_discovery_freshness_anchor_count_%', v_count;
  END IF;
  v_definition := pg_catalog.replace(
    v_definition, v_old,
    'BETWEEN pg_catalog.now()-interval ''180 seconds'' AND pg_catalog.now()+interval ''5 seconds'''
  );

  v_old := 'c.change_m5_pct BETWEEN 0.1 AND 20';
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'dex_discovery_m5_anchor_missing';
  END IF;
  v_definition := pg_catalog.replace(v_definition, v_old, 'c.change_m5_pct BETWEEN 0.1 AND 100');

  v_old := 'LIMIT 12;';
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'dex_discovery_limit_anchor_missing';
  END IF;
  v_definition := pg_catalog.replace(v_definition, v_old, 'LIMIT 50;');

  EXECUTE v_definition;
END;
$dex_discovery_market_candidates$;

-- DEX Selection owns DexScreener Active and GeckoTerminal discovery candidates.
-- Telegram-only Boost/Listing must not capture them ahead of DEX flow guards.
-- Explicit Boost/Ads sources continue to retain their existing priority.
DO $boost_listing_dex_ownership$
DECLARE
  v_definition text;
  v_old text;
  v_new text;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'sniper.mux_boost_candidates(bigint[])'::regprocedure
  ) INTO v_definition;

  v_old := E'          ''dex_latest_boost'',''dex_top_boost'',''dex_latest_ads'',
          ''geckoterminal_new_pools''';
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'boost_gecko_source_overlap_anchor_missing';
  END IF;
  v_new := E'          ''dex_latest_boost'',''dex_top_boost'',''dex_latest_ads''';
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);

  v_old := E'    AND c.last_seen_at BETWEEN pg_catalog.now() - interval ''180 seconds''
                           AND pg_catalog.now() + interval ''5 seconds''
    AND EXISTS (';
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'boost_dex_selection_route_anchor_missing';
  END IF;
  v_new := E'    AND c.last_seen_at BETWEEN pg_catalog.now() - interval ''180 seconds''
                           AND pg_catalog.now() + interval ''5 seconds''
'
    || E'    AND NOT (
'
    || E'      EXISTS (
'
    || E'        SELECT 1 FROM pg_catalog.unnest(c.source_keys) AS dsk(source_key)
'
    || E'        JOIN public.sniper_smart_money_source_settings cfg ON cfg.singleton IS TRUE
'
    || E'        WHERE dsk.source_key IN (''dexscreener_active'',''geckoterminal_new_pools'')
'
    || E'          AND cfg.discovery_sources #>> ''{dex_selection,enabled}'' = ''true''
'
    || E'          AND cfg.discovery_sources #>> ARRAY[''dex_selection'',''sources'',dsk.source_key] = ''true''
'
    || E'          AND CASE
'
    || E'            WHEN pg_catalog.pg_input_is_valid(NULLIF(c.source_details -> dsk.source_key ->> ''last_observed_at'',''''), ''timestamptz'')
'
    || E'            THEN (c.source_details -> dsk.source_key ->> ''last_observed_at'')::timestamptz BETWEEN pg_catalog.now()-interval ''180 seconds'' AND pg_catalog.now()+interval ''5 seconds''
'
    || E'            WHEN pg_catalog.pg_input_is_valid(NULLIF(c.source_details -> dsk.source_key ->> ''observed_at'',''''), ''timestamptz'')
'
    || E'            THEN (c.source_details -> dsk.source_key ->> ''observed_at'')::timestamptz BETWEEN pg_catalog.now()-interval ''180 seconds'' AND pg_catalog.now()+interval ''5 seconds''
'
    || E'            ELSE false END
'
    || E'      )
'
    || E'      AND NOT EXISTS (
'
    || E'        SELECT 1 FROM pg_catalog.unnest(c.source_keys) AS bsk(source_key)
'
    || E'        WHERE bsk.source_key = ANY (ARRAY[''dex_latest_boost'',''dex_top_boost'',''dex_latest_ads'']::text[])
'
    || E'          AND CASE
'
    || E'            WHEN pg_catalog.pg_input_is_valid(NULLIF(c.source_details -> bsk.source_key ->> ''last_observed_at'',''''), ''timestamptz'')
'
    || E'            THEN (c.source_details -> bsk.source_key ->> ''last_observed_at'')::timestamptz BETWEEN pg_catalog.now()-interval ''180 seconds'' AND pg_catalog.now()+interval ''5 seconds''
'
    || E'            WHEN pg_catalog.pg_input_is_valid(NULLIF(c.source_details -> bsk.source_key ->> ''observed_at'',''''), ''timestamptz'')
'
    || E'            THEN (c.source_details -> bsk.source_key ->> ''observed_at'')::timestamptz BETWEEN pg_catalog.now()-interval ''180 seconds'' AND pg_catalog.now()+interval ''5 seconds''
'
    || E'            ELSE false END
'
    || E'      )
'
    || E'    )
'
    || E'    AND EXISTS (';
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);

  -- Use the provider's latest observation to keep unchanged profile rows fresh.
  v_old := 'c.source_details -> sk.source_key ->> ''observed_at''';
  v_new := 'COALESCE(c.source_details -> sk.source_key ->> ''last_observed_at'', c.source_details -> sk.source_key ->> ''observed_at'')';
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);

  EXECUTE v_definition;
END;
$boost_listing_dex_ownership$;

-- The candidate mux may match an on-chain trade before a provider re-observation.
-- Keep last-seen discovery provenance for Jupiter and Boost/Listing lanes.
DO $dex_source_attribution_window$
DECLARE
  v_definition text;
  v_old text;
  v_new text;
  v_count integer;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_live_entry_candidates_mux_v2()'::regprocedure
  ) INTO v_definition;

  v_old := 'COALESCE(raw.detail ->> ''source_message_at'', raw.detail ->> ''observed_at'')';
  v_new := 'COALESCE(raw.detail ->> ''source_message_at'', raw.detail ->> ''last_observed_at'', raw.detail ->> ''observed_at'')';
  v_count := (pg_catalog.length(v_definition) - pg_catalog.length(
    pg_catalog.replace(v_definition, v_old, '')
  )) / pg_catalog.length(v_old);
  IF v_count <> 8 THEN
    RAISE EXCEPTION 'dex_source_last_observed_anchor_count_%', v_count;
  END IF;
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);

  v_old := 'CASE WHEN m.execution_route = ''boost_listing'' THEN dcc.last_seen_at ELSE m.entry_at END';
  v_new := 'CASE WHEN m.execution_route IN (''boost_listing'',''jupiter'') THEN dcc.last_seen_at ELSE m.entry_at END';
  v_count := (pg_catalog.length(v_definition) - pg_catalog.length(
    pg_catalog.replace(v_definition, v_old, '')
  )) / pg_catalog.length(v_old);
  IF v_count <> 2 THEN
    RAISE EXCEPTION 'dex_source_attribution_window_anchor_count_%', v_count;
  END IF;
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);

  EXECUTE v_definition;
END;
$dex_source_attribution_window$;

-- Pre-Launch ready-target ranking and its 15-second freshness gate are already
-- deployed. Assert those protections remain in place; do not rewrite the worker
-- or increase its existing bounded completion-driven concurrency.
DO $pre_launch_quality_is_already_ranked$
DECLARE
  v_definition text;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_pre_launch_ready_targets(integer)'::regprocedure
  ) INTO v_definition;
  IF pg_catalog.strpos(v_definition, 'independent_buyers_5s DESC') = 0
     OR pg_catalog.strpos(v_definition, 'independent_buy_sol_3s DESC') = 0
     OR pg_catalog.strpos(v_definition, 'top_wallet_share ASC') = 0
     OR pg_catalog.strpos(v_definition, 'interval ''15 seconds''') = 0 THEN
    RAISE EXCEPTION 'pre_launch_quality_rank_or_freshness_missing';
  END IF;
END;
$pre_launch_quality_is_already_ranked$;

NOTIFY pgrst, 'reload schema';
COMMIT;
