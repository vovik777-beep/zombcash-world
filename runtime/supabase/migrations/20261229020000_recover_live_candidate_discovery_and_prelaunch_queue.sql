-- Recover candidates between Discovery, Live DEX selection and Pre-Launch execution.
-- No BUY authorization, wallet, sizing, slot, TP/SL or order-lifecycle rules are changed.
BEGIN;
SET LOCAL lock_timeout = '3s';

-- DEX Selection: let fresh DexScreener Active / GeckoTerminal discovery records
-- enter the existing Jupiter DEX lane. Keep the same on-chain buyer, flow,
-- concentration, freshness and vertical-reversal checks in the downstream path.
DO $dex_discovery_live_candidates$
DECLARE
  v_definition text;
  v_old text;
  v_new text;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_live_dex_entry_candidates()'::regprocedure
  ) INTO v_definition;

  v_old := E'    AND d.change_m5_pct BETWEEN 0.1 AND 20\n),\nmarket AS MATERIALIZED (';
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'dex_active_signals_anchor_missing';
  END IF;

  v_new := E'    AND d.change_m5_pct BETWEEN 0.1 AND 20\n  UNION ALL\n'
    || E'  (\n'
    || E'  SELECT c.mint,c.pair_address,c.dex_id,c.quote_mint,c.liquidity_usd,\n'
    || E'         c.volume_h1_usd,c.buys_m5,c.sells_m5,c.change_m5_pct,\n'
    || E'         c.last_seen_at AS observed_at,c.market_cap_usd,\n'
    || E'         ''discovery''::text AS signal_lane,l.creator,l.event_at AS launch_event,l.is_mayhem\n'
    || E'  FROM public.sniper_discovery_candidates c\n'
    || E'  LEFT JOIN sniper.launches l ON l.mint=c.mint\n'
    || E'  WHERE c.pair_address IS NOT NULL AND c.dex_id IS NOT NULL\n'
    || E'    AND c.liquidity_usd >= 1500 AND c.volume_h1_usd >= 750\n'
    || E'    AND c.market_observed_fields @> ARRAY[''volume_h1_usd'',''buys_m5'',''sells_m5'',''change_m5_pct'']::text[]\n'
    || E'    AND c.buys_m5 >= 1 AND c.buys_m5 >= c.sells_m5\n'
    || E'    AND c.change_m5_pct BETWEEN 0.1 AND 100\n'
    || E'    AND c.liquidity_observed_at BETWEEN pg_catalog.now()-interval ''180 seconds'' AND pg_catalog.now()+interval ''5 seconds''\n'
    || E'    AND c.last_seen_at BETWEEN pg_catalog.now()-interval ''180 seconds'' AND pg_catalog.now()+interval ''5 seconds''\n'
    || E'    AND EXISTS (\n'
    || E'      SELECT 1 FROM pg_catalog.unnest(c.source_keys) AS sk(source_key)\n'
    || E'      JOIN public.sniper_smart_money_source_settings cfg ON cfg.singleton IS TRUE\n'
    || E'      WHERE sk.source_key IN (''dexscreener_active'',''geckoterminal_new_pools'')\n'
    || E'        AND cfg.discovery_sources #>> ''{dex_selection,enabled}'' = ''true''\n'
    || E'        AND cfg.discovery_sources #>> ARRAY[''dex_selection'',''sources'',sk.source_key] = ''true''\n'
    || E'        AND CASE WHEN pg_catalog.pg_input_is_valid(\n'
    || E'          COALESCE(NULLIF(c.source_details -> sk.source_key ->> ''last_observed_at'',''''), NULLIF(c.source_details -> sk.source_key ->> ''observed_at'','''')), ''timestamptz'')\n'
    || E'          THEN COALESCE(c.source_details -> sk.source_key ->> ''last_observed_at'', c.source_details -> sk.source_key ->> ''observed_at'')::timestamptz\n'
    || E'            BETWEEN pg_catalog.now()-interval ''180 seconds'' AND pg_catalog.now()+interval ''5 seconds''\n'
    || E'          ELSE false END\n'
    || E'    )\n'
    || E'    AND NOT EXISTS (\n'
    || E'      SELECT 1 FROM sniper.dex_signal_observations old\n'
    || E'      WHERE old.mint=c.mint\n'
    || E'        AND old.observed_at BETWEEN pg_catalog.now()-interval ''45 seconds'' AND pg_catalog.now()\n'
    || E'        AND old.liquidity_usd >= 1500 AND old.volume_h1_usd >= 750\n'
    || E'        AND coalesce(old.buys_m5,0) >= 1\n'
    || E'        AND coalesce(old.buys_m5,0) >= coalesce(old.sells_m5,0)\n'
    || E'        AND old.change_m5_pct BETWEEN 0.1 AND 20\n'
    || E'    )\n'
    || E'  ORDER BY c.last_seen_at DESC,c.volume_h1_usd DESC,c.mint\n'
    || E'  LIMIT 50\n'
    || E'  )\n),\nmarket AS MATERIALIZED (';

  v_definition := pg_catalog.replace(v_definition, v_old, v_new);
  EXECUTE v_definition;
END;
$dex_discovery_live_candidates$;

-- Route DEX-selection discoveries through the DEX/Jupiter lane rather than
-- allowing a Telegram co-source to silently capture the mint in Boost/Listing.
-- Explicit Boost/Ads sources retain their existing priority.
DO $dex_selection_route_ownership$
DECLARE
  v_definition text;
  v_old text;
  v_new text;
  v_count integer;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_live_boost_listing_entry_candidates()'::regprocedure
  ) INTO v_definition;

  v_old := E'      AND CASE\n'
    || E'        WHEN pg_catalog.pg_input_is_valid(\n'
    || E'          NULLIF(c.source_details -> sk.source_key ->> ''observed_at'', ''''),\n'
    || E'          ''timestamptz''\n'
    || E'        )\n'
    || E'        THEN (c.source_details -> sk.source_key ->> ''observed_at'')::timestamptz\n'
    || E'             BETWEEN pg_catalog.now() - interval ''180 seconds''\n'
    || E'                 AND pg_catalog.now() + interval ''5 seconds''\n'
    || E'        ELSE false\n'
    || E'      END\n'
    || E'    )';
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'boost_source_freshness_anchor_missing';
  END IF;
  v_new := E'      AND CASE\n'
    || E'        WHEN pg_catalog.pg_input_is_valid(NULLIF(c.source_details -> sk.source_key ->> ''last_observed_at'', ''''), ''timestamptz'')\n'
    || E'        THEN (c.source_details -> sk.source_key ->> ''last_observed_at'')::timestamptz\n'
    || E'             BETWEEN pg_catalog.now() - interval ''180 seconds'' AND pg_catalog.now() + interval ''5 seconds''\n'
    || E'        WHEN pg_catalog.pg_input_is_valid(NULLIF(c.source_details -> sk.source_key ->> ''observed_at'', ''''), ''timestamptz'')\n'
    || E'        THEN (c.source_details -> sk.source_key ->> ''observed_at'')::timestamptz\n'
    || E'             BETWEEN pg_catalog.now() - interval ''180 seconds'' AND pg_catalog.now() + interval ''5 seconds''\n'
    || E'        ELSE false\n'
    || E'      END\n'
    || E'    )';
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);

  v_old := E'          ''dex_latest_boost'',''dex_top_boost'',''dex_latest_ads'',\n          ''geckoterminal_new_pools''\n';
  v_new := E'          ''dex_latest_boost'',''dex_top_boost'',''dex_latest_ads''\n';
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'boost_gecko_source_overlap_anchor_missing';
  END IF;
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);

  v_old := E'    AND c.last_seen_at BETWEEN pg_catalog.now() - interval ''180 seconds''\n                           AND pg_catalog.now() + interval ''5 seconds''\n    AND EXISTS (';
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'boost_dex_selection_route_anchor_missing';
  END IF;
  v_new := E'    AND c.last_seen_at BETWEEN pg_catalog.now() - interval ''180 seconds''\n                           AND pg_catalog.now() + interval ''5 seconds''\n'
    || E'    AND NOT (\n'
    || E'      EXISTS (\n'
    || E'        SELECT 1 FROM pg_catalog.unnest(c.source_keys) AS dsk(source_key)\n'
    || E'        JOIN public.sniper_smart_money_source_settings cfg ON cfg.singleton IS TRUE\n'
    || E'        WHERE dsk.source_key IN (''dexscreener_active'',''geckoterminal_new_pools'')\n'
    || E'          AND cfg.discovery_sources #>> ''{dex_selection,enabled}'' = ''true''\n'
    || E'          AND cfg.discovery_sources #>> ARRAY[''dex_selection'',''sources'',dsk.source_key] = ''true''\n'
    || E'          AND CASE\n'
    || E'            WHEN pg_catalog.pg_input_is_valid(NULLIF(c.source_details -> dsk.source_key ->> ''last_observed_at'',''''), ''timestamptz'')\n'
    || E'            THEN (c.source_details -> dsk.source_key ->> ''last_observed_at'')::timestamptz BETWEEN pg_catalog.now()-interval ''180 seconds'' AND pg_catalog.now()+interval ''5 seconds''\n'
    || E'            WHEN pg_catalog.pg_input_is_valid(NULLIF(c.source_details -> dsk.source_key ->> ''observed_at'',''''), ''timestamptz'')\n'
    || E'            THEN (c.source_details -> dsk.source_key ->> ''observed_at'')::timestamptz BETWEEN pg_catalog.now()-interval ''180 seconds'' AND pg_catalog.now()+interval ''5 seconds''\n'
    || E'            ELSE false END\n'
    || E'      )\n'
    || E'      AND NOT EXISTS (\n'
    || E'        SELECT 1 FROM pg_catalog.unnest(c.source_keys) AS bsk(source_key)\n'
    || E'        WHERE bsk.source_key = ANY (ARRAY[''dex_latest_boost'',''dex_top_boost'',''dex_latest_ads'']::text[])\n'
    || E'          AND CASE\n'
    || E'            WHEN pg_catalog.pg_input_is_valid(NULLIF(c.source_details -> bsk.source_key ->> ''last_observed_at'',''''), ''timestamptz'')\n'
    || E'            THEN (c.source_details -> bsk.source_key ->> ''last_observed_at'')::timestamptz BETWEEN pg_catalog.now()-interval ''180 seconds'' AND pg_catalog.now()+interval ''5 seconds''\n'
    || E'            WHEN pg_catalog.pg_input_is_valid(NULLIF(c.source_details -> bsk.source_key ->> ''observed_at'',''''), ''timestamptz'')\n'
    || E'            THEN (c.source_details -> bsk.source_key ->> ''observed_at'')::timestamptz BETWEEN pg_catalog.now()-interval ''180 seconds'' AND pg_catalog.now()+interval ''5 seconds''\n'
    || E'            ELSE false END\n'
    || E'      )\n'
    || E'    )\n'
    || E'    AND EXISTS (';
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);

  EXECUTE v_definition;
END;
$dex_selection_route_ownership$;

-- Discovery provenance can be newer than the matching on-chain BUY trade.
-- Retain provider observations from the current candidate snapshot and use the
-- last-observed timestamp for freshness; this does not change order eligibility.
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

-- Pre-Launch: preserve the 15-second event freshness and every existing
-- market-quality gate, but rank the ready batch by measured flow quality.
-- The worker preflights at most four candidates concurrently and submits
-- orders sequentially through the existing canonical lifecycle.
DO $pre_launch_quality_rank$
DECLARE
  v_definition text;
  v_old text;
  v_new text;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_pre_launch_ready_targets(integer)'::regprocedure
  ) INTO v_definition;

  v_old := E'SELECT e.*\n    FROM fresh e\n    CROSS JOIN LATERAL sniper.live_entry_flow_quality(e.mint,e.creator,statement_timestamp()) s';
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'pre_launch_market_ready_metrics_anchor_missing';
  END IF;
  v_new := E'SELECT e.*, s.independent_buyers_5s, s.independent_buy_sol_3s,\n'
    || E'           s.independent_buy_sol_5s, s.sell_sol_5s, s.top_wallet_share\n'
    || E'    FROM fresh e\n'
    || E'    CROSS JOIN LATERAL sniper.live_entry_flow_quality(e.mint,e.creator,statement_timestamp()) s';
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);

  v_old := 'row_number() OVER(PARTITION BY u.telegram_id ORDER BY e.received_at DESC,e.id DESC) AS user_rank';
  v_new := 'row_number() OVER(PARTITION BY u.telegram_id ORDER BY e.independent_buyers_5s DESC, e.independent_buy_sol_3s DESC, e.independent_buy_sol_5s DESC, e.top_wallet_share ASC, e.sell_sol_5s ASC, e.received_at DESC,e.id DESC) AS user_rank';
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'pre_launch_quality_rank_anchor_missing';
  END IF;
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);


  EXECUTE v_definition;
END;
$pre_launch_quality_rank$;

NOTIFY pgrst, 'reload schema';
COMMIT;
-- Recover candidates between Discovery, Live DEX selection and Pre-Launch execution.
-- No BUY authorization, wallet, sizing, slot, TP/SL or order-lifecycle rules are changed.
BEGIN;
SET LOCAL lock_timeout = '3s';

-- DEX Selection: let fresh DexScreener Active / GeckoTerminal discovery records
-- enter the existing Jupiter DEX lane. Keep the same on-chain buyer, flow,
-- concentration, freshness and vertical-reversal checks in the downstream path.
DO $dex_discovery_live_candidates$
DECLARE
  v_definition text;
  v_old text;
  v_new text;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_live_dex_entry_candidates()'::regprocedure
  ) INTO v_definition;

  v_old := E'    AND d.change_m5_pct BETWEEN 0.1 AND 20\n),\nmarket AS MATERIALIZED (';
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'dex_active_signals_anchor_missing';
  END IF;

  v_new := E'    AND d.change_m5_pct BETWEEN 0.1 AND 20\n  UNION ALL\n'
    || E'  (\n'
    || E'  SELECT c.mint,c.pair_address,c.dex_id,c.quote_mint,c.liquidity_usd,\n'
    || E'         c.volume_h1_usd,c.buys_m5,c.sells_m5,c.change_m5_pct,\n'
    || E'         c.last_seen_at AS observed_at,c.market_cap_usd,\n'
    || E'         ''discovery''::text AS signal_lane,l.creator,l.event_at AS launch_event,l.is_mayhem\n'
    || E'  FROM public.sniper_discovery_candidates c\n'
    || E'  LEFT JOIN sniper.launches l ON l.mint=c.mint\n'
    || E'  WHERE c.pair_address IS NOT NULL AND c.dex_id IS NOT NULL\n'
    || E'    AND c.liquidity_usd >= 1500 AND c.volume_h1_usd >= 750\n'
    || E'    AND c.market_observed_fields @> ARRAY[''volume_h1_usd'',''buys_m5'',''sells_m5'',''change_m5_pct'']::text[]\n'
    || E'    AND c.buys_m5 >= 1 AND c.buys_m5 >= c.sells_m5\n'
    || E'    AND c.change_m5_pct BETWEEN 0.1 AND 100\n'
    || E'    AND c.liquidity_observed_at BETWEEN pg_catalog.now()-interval ''180 seconds'' AND pg_catalog.now()+interval ''5 seconds''\n'
    || E'    AND c.last_seen_at BETWEEN pg_catalog.now()-interval ''180 seconds'' AND pg_catalog.now()+interval ''5 seconds''\n'
    || E'    AND EXISTS (\n'
    || E'      SELECT 1 FROM pg_catalog.unnest(c.source_keys) AS sk(source_key)\n'
    || E'      JOIN public.sniper_smart_money_source_settings cfg ON cfg.singleton IS TRUE\n'
    || E'      WHERE sk.source_key IN (''dexscreener_active'',''geckoterminal_new_pools'')\n'
    || E'        AND cfg.discovery_sources #>> ''{dex_selection,enabled}'' = ''true''\n'
    || E'        AND cfg.discovery_sources #>> ARRAY[''dex_selection'',''sources'',sk.source_key] = ''true''\n'
    || E'        AND CASE WHEN pg_catalog.pg_input_is_valid(\n'
    || E'          COALESCE(NULLIF(c.source_details -> sk.source_key ->> ''last_observed_at'',''''), NULLIF(c.source_details -> sk.source_key ->> ''observed_at'','''')), ''timestamptz'')\n'
    || E'          THEN COALESCE(c.source_details -> sk.source_key ->> ''last_observed_at'', c.source_details -> sk.source_key ->> ''observed_at'')::timestamptz\n'
    || E'            BETWEEN pg_catalog.now()-interval ''180 seconds'' AND pg_catalog.now()+interval ''5 seconds''\n'
    || E'          ELSE false END\n'
    || E'    )\n'
    || E'    AND NOT EXISTS (\n'
    || E'      SELECT 1 FROM sniper.dex_signal_observations old\n'
    || E'      WHERE old.mint=c.mint\n'
    || E'        AND old.observed_at BETWEEN pg_catalog.now()-interval ''45 seconds'' AND pg_catalog.now()\n'
    || E'        AND old.liquidity_usd >= 1500 AND old.volume_h1_usd >= 750\n'
    || E'        AND coalesce(old.buys_m5,0) >= 1\n'
    || E'        AND coalesce(old.buys_m5,0) >= coalesce(old.sells_m5,0)\n'
    || E'        AND old.change_m5_pct BETWEEN 0.1 AND 20\n'
    || E'    )\n'
    || E'  ORDER BY c.last_seen_at DESC,c.volume_h1_usd DESC,c.mint\n'
    || E'  LIMIT 50\n'
    || E'  )\n),\nmarket AS MATERIALIZED (';

  v_definition := pg_catalog.replace(v_definition, v_old, v_new);
  EXECUTE v_definition;
END;
$dex_discovery_live_candidates$;

-- Route DEX-selection discoveries through the DEX/Jupiter lane rather than
-- allowing a Telegram co-source to silently capture the mint in Boost/Listing.
-- Explicit Boost/Ads sources retain their existing priority.
DO $dex_selection_route_ownership$
DECLARE
  v_definition text;
  v_old text;
  v_new text;
  v_count integer;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_live_boost_listing_entry_candidates()'::regprocedure
  ) INTO v_definition;

  v_old := E'      AND CASE\n'
    || E'        WHEN pg_catalog.pg_input_is_valid(\n'
    || E'          NULLIF(c.source_details -> sk.source_key ->> ''observed_at'', ''''),\n'
    || E'          ''timestamptz''\n'
    || E'        )\n'
    || E'        THEN (c.source_details -> sk.source_key ->> ''observed_at'')::timestamptz\n'
    || E'             BETWEEN pg_catalog.now() - interval ''180 seconds''\n'
    || E'                 AND pg_catalog.now() + interval ''5 seconds''\n'
    || E'        ELSE false\n'
    || E'      END\n'
    || E'    )';
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'boost_source_freshness_anchor_missing';
  END IF;
  v_new := E'      AND CASE\n'
    || E'        WHEN pg_catalog.pg_input_is_valid(NULLIF(c.source_details -> sk.source_key ->> ''last_observed_at'', ''''), ''timestamptz'')\n'
    || E'        THEN (c.source_details -> sk.source_key ->> ''last_observed_at'')::timestamptz\n'
    || E'             BETWEEN pg_catalog.now() - interval ''180 seconds'' AND pg_catalog.now() + interval ''5 seconds''\n'
    || E'        WHEN pg_catalog.pg_input_is_valid(NULLIF(c.source_details -> sk.source_key ->> ''observed_at'', ''''), ''timestamptz'')\n'
    || E'        THEN (c.source_details -> sk.source_key ->> ''observed_at'')::timestamptz\n'
    || E'             BETWEEN pg_catalog.now() - interval ''180 seconds'' AND pg_catalog.now() + interval ''5 seconds''\n'
    || E'        ELSE false\n'
    || E'      END\n'
    || E'    )';
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);

  v_old := E'          ''dex_latest_boost'',''dex_top_boost'',''dex_latest_ads'',\n          ''geckoterminal_new_pools''\n';
  v_new := E'          ''dex_latest_boost'',''dex_top_boost'',''dex_latest_ads''\n';
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'boost_gecko_source_overlap_anchor_missing';
  END IF;
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);

  v_old := E'    AND c.last_seen_at BETWEEN pg_catalog.now() - interval ''180 seconds''\n                           AND pg_catalog.now() + interval ''5 seconds''\n    AND EXISTS (';
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'boost_dex_selection_route_anchor_missing';
  END IF;
  v_new := E'    AND c.last_seen_at BETWEEN pg_catalog.now() - interval ''180 seconds''\n                           AND pg_catalog.now() + interval ''5 seconds''\n'
    || E'    AND NOT (\n'
    || E'      EXISTS (\n'
    || E'        SELECT 1 FROM pg_catalog.unnest(c.source_keys) AS dsk(source_key)\n'
    || E'        JOIN public.sniper_smart_money_source_settings cfg ON cfg.singleton IS TRUE\n'
    || E'        WHERE dsk.source_key IN (''dexscreener_active'',''geckoterminal_new_pools'')\n'
    || E'          AND cfg.discovery_sources #>> ''{dex_selection,enabled}'' = ''true''\n'
    || E'          AND cfg.discovery_sources #>> ARRAY[''dex_selection'',''sources'',dsk.source_key] = ''true''\n'
    || E'          AND CASE\n'
    || E'            WHEN pg_catalog.pg_input_is_valid(NULLIF(c.source_details -> dsk.source_key ->> ''last_observed_at'',''''), ''timestamptz'')\n'
    || E'            THEN (c.source_details -> dsk.source_key ->> ''last_observed_at'')::timestamptz BETWEEN pg_catalog.now()-interval ''180 seconds'' AND pg_catalog.now()+interval ''5 seconds''\n'
    || E'            WHEN pg_catalog.pg_input_is_valid(NULLIF(c.source_details -> dsk.source_key ->> ''observed_at'',''''), ''timestamptz'')\n'
    || E'            THEN (c.source_details -> dsk.source_key ->> ''observed_at'')::timestamptz BETWEEN pg_catalog.now()-interval ''180 seconds'' AND pg_catalog.now()+interval ''5 seconds''\n'
    || E'            ELSE false END\n'
    || E'      )\n'
    || E'      AND NOT EXISTS (\n'
    || E'        SELECT 1 FROM pg_catalog.unnest(c.source_keys) AS bsk(source_key)\n'
    || E'        WHERE bsk.source_key = ANY (ARRAY[''dex_latest_boost'',''dex_top_boost'',''dex_latest_ads'']::text[])\n'
    || E'          AND CASE\n'
    || E'            WHEN pg_catalog.pg_input_is_valid(NULLIF(c.source_details -> bsk.source_key ->> ''last_observed_at'',''''), ''timestamptz'')\n'
    || E'            THEN (c.source_details -> bsk.source_key ->> ''last_observed_at'')::timestamptz BETWEEN pg_catalog.now()-interval ''180 seconds'' AND pg_catalog.now()+interval ''5 seconds''\n'
    || E'            WHEN pg_catalog.pg_input_is_valid(NULLIF(c.source_details -> bsk.source_key ->> ''observed_at'',''''), ''timestamptz'')\n'
    || E'            THEN (c.source_details -> bsk.source_key ->> ''observed_at'')::timestamptz BETWEEN pg_catalog.now()-interval ''180 seconds'' AND pg_catalog.now()+interval ''5 seconds''\n'
    || E'            ELSE false END\n'
    || E'      )\n'
    || E'    )\n'
    || E'    AND EXISTS (';
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);

  EXECUTE v_definition;
END;
$dex_selection_route_ownership$;

-- Discovery provenance can be newer than the matching on-chain BUY trade.
-- Retain provider observations from the current candidate snapshot and use the
-- last-observed timestamp for freshness; this does not change order eligibility.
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

-- Pre-Launch: preserve the 15-second event freshness and every existing
-- market-quality gate, but rank the ready batch by measured flow quality.
-- The worker preflights at most four candidates concurrently and submits
-- orders sequentially through the existing canonical lifecycle.
DO $pre_launch_quality_rank$
DECLARE
  v_definition text;
  v_old text;
  v_new text;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_pre_launch_ready_targets(integer)'::regprocedure
  ) INTO v_definition;

  v_old := E'SELECT e.*\n    FROM fresh e\n    CROSS JOIN LATERAL sniper.live_entry_flow_quality(e.mint,e.creator,statement_timestamp()) s';
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'pre_launch_market_ready_metrics_anchor_missing';
  END IF;
  v_new := E'SELECT e.*, s.independent_buyers_5s, s.independent_buy_sol_3s,\n'
    || E'           s.independent_buy_sol_5s, s.sell_sol_5s, s.top_wallet_share\n'
    || E'    FROM fresh e\n'
    || E'    CROSS JOIN LATERAL sniper.live_entry_flow_quality(e.mint,e.creator,statement_timestamp()) s';
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);

  v_old := 'row_number() OVER(PARTITION BY u.telegram_id ORDER BY e.received_at DESC,e.id DESC) AS user_rank';
  v_new := 'row_number() OVER(PARTITION BY u.telegram_id ORDER BY e.independent_buyers_5s DESC, e.independent_buy_sol_3s DESC, e.independent_buy_sol_5s DESC, e.top_wallet_share ASC, e.sell_sol_5s ASC, e.received_at DESC,e.id DESC) AS user_rank';
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'pre_launch_quality_rank_anchor_missing';
  END IF;
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);


  EXECUTE v_definition;
END;
$pre_launch_quality_rank$;

NOTIFY pgrst, 'reload schema';
COMMIT;
