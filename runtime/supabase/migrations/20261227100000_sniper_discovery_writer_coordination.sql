-- Prevent Discovery metric refresh from overlapping candidate ingestion.
-- Serialize the two in-process writers, lock candidate rows in mint order, and skip
-- unchanged candidate/metric updates to reduce WAL and row-lock pressure.
BEGIN;
SET LOCAL lock_timeout='2s';
SET LOCAL statement_timeout='15s';

DO $discovery_upsert_order_and_noop_guard$
DECLARE
  v_definition text;
  v_old text;
  v_new text;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_discovery_upsert_batch(jsonb)'::regprocedure
  ) INTO v_definition;

  v_old := $old$begin
  if jsonb_typeof(p_rows) <> 'array' or jsonb_array_length(p_rows) > 250 then$old$;
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'discovery_upsert_shared_lock_anchor_missing';
  END IF;
  v_new := $new$begin
  PERFORM pg_catalog.pg_advisory_xact_lock_shared(83204926::bigint);
  if jsonb_typeof(p_rows) <> 'array' or jsonb_array_length(p_rows) > 250 then$new$;
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);

  v_old := $old$  where x.mint ~ '^[1-9A-HJ-NP-Za-km-z]{32,44}  on conflict (mint) do update set$old$;
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'discovery_upsert_mint_order_anchor_missing';
  END IF;
  v_new := $new$  where x.mint ~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'
  order by x.mint
  on conflict (mint) do update set$new$;
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);

  v_old := $old$    last_seen_at = now(),
    updated_at = now();$old$;
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'discovery_upsert_noop_guard_anchor_missing';
  END IF;
  v_new := $new$    last_seen_at = now(),
    updated_at = now()
  WHERE current.last_seen_at < now() - interval '10 seconds'
     OR current.token_name IS DISTINCT FROM coalesce(excluded.token_name, current.token_name)
     OR current.token_symbol IS DISTINCT FROM coalesce(excluded.token_symbol, current.token_symbol)
     OR current.pair_address IS DISTINCT FROM coalesce(excluded.pair_address, current.pair_address)
     OR current.dex_id IS DISTINCT FROM CASE
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN excluded.dex_id ELSE coalesce(excluded.dex_id, current.dex_id) END
     OR current.quote_mint IS DISTINCT FROM CASE
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN excluded.quote_mint ELSE coalesce(excluded.quote_mint, current.quote_mint) END
     OR current.price_usd IS DISTINCT FROM CASE
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN excluded.price_usd ELSE coalesce(excluded.price_usd, current.price_usd) END
     OR current.liquidity_usd IS DISTINCT FROM CASE
          WHEN excluded.liquidity_observed_at IS NOT NULL AND (
            (excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address)
            OR current.liquidity_observed_at IS NULL
            OR excluded.liquidity_observed_at >= current.liquidity_observed_at
          ) THEN excluded.liquidity_usd
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN 0 ELSE current.liquidity_usd END
     OR current.volume_m5_usd IS DISTINCT FROM CASE
          WHEN 'volume_m5_usd' = any(excluded.market_observed_fields) THEN excluded.volume_m5_usd
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN 0 ELSE current.volume_m5_usd END
     OR current.volume_h1_usd IS DISTINCT FROM CASE
          WHEN 'volume_h1_usd' = any(excluded.market_observed_fields) THEN excluded.volume_h1_usd
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN 0 ELSE current.volume_h1_usd END
     OR current.buys_m5 IS DISTINCT FROM CASE
          WHEN 'buys_m5' = any(excluded.market_observed_fields) THEN excluded.buys_m5
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN 0 ELSE current.buys_m5 END
     OR current.sells_m5 IS DISTINCT FROM CASE
          WHEN 'sells_m5' = any(excluded.market_observed_fields) THEN excluded.sells_m5
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN 0 ELSE current.sells_m5 END
     OR current.change_m5_pct IS DISTINCT FROM CASE
          WHEN 'change_m5_pct' = any(excluded.market_observed_fields) THEN excluded.change_m5_pct
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN 0 ELSE current.change_m5_pct END
     OR current.liquidity_observed_at IS DISTINCT FROM CASE
          WHEN excluded.liquidity_observed_at IS NOT NULL AND (
            (excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address)
            OR current.liquidity_observed_at IS NULL
            OR excluded.liquidity_observed_at >= current.liquidity_observed_at
          ) THEN excluded.liquidity_observed_at
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN NULL ELSE current.liquidity_observed_at END
     OR current.market_observed_fields IS DISTINCT FROM CASE
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN excluded.market_observed_fields
          ELSE array(
            SELECT DISTINCT field
            FROM unnest(current.market_observed_fields || excluded.market_observed_fields) field
            ORDER BY field
          ) END
     OR current.market_cap_usd IS DISTINCT FROM coalesce(excluded.market_cap_usd, current.market_cap_usd)
     OR current.source_keys IS DISTINCT FROM (
          SELECT array_agg(DISTINCT source_key ORDER BY source_key)
          FROM unnest(current.source_keys || excluded.source_keys) source_key
        )
     OR current.source_details IS DISTINCT FROM (current.source_details || excluded.source_details)
     OR current.source_mentions IS DISTINCT FROM greatest(current.source_mentions, excluded.source_mentions);$new$;
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);

  v_old := $old$    source_keys = (select array_agg(distinct s) from unnest(current.source_keys || excluded.source_keys) s),$old$;
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'discovery_upsert_source_key_order_anchor_missing';
  END IF;
  v_new := $new$    source_keys = (select array_agg(distinct s order by s) from unnest(current.source_keys || excluded.source_keys) s),$new$;
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);

  EXECUTE v_definition;
END;
$discovery_upsert_order_and_noop_guard$;

DO $discovery_metrics_noop_guard$
DECLARE
  v_definition text;
  v_old text;
  v_new text;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_discovery_refresh_metrics()'::regprocedure
  ) INTO v_definition;

  v_old := $old$  where c.mint=b.mint;$old$;
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'discovery_metrics_update_anchor_missing';
  END IF;
  v_new := $new$  where c.mint=b.mint
    AND (
      c.independent_buyers_5m IS DISTINCT FROM coalesce(m.buyers_5m,0)
      OR c.independent_buyers_15m IS DISTINCT FROM coalesce(m.buyers_15m,0)
      OR c.buy_sol_5m IS DISTINCT FROM coalesce(m.buy_sol_5m,0)
      OR c.sell_sol_5m IS DISTINCT FROM coalesce(m.sell_sol_5m,0)
      OR c.max_buyer_share_5m IS DISTINCT FROM coalesce(w.max_share,0)
      OR c.last_trade_at IS DISTINCT FROM m.last_trade_at
      OR c.shadow_eligible IS DISTINCT FROM (
        c.liquidity_usd >= 5000 and c.volume_h1_usd >= 3000 and c.buys_m5 >= 4
        and c.buys_m5 > c.sells_m5
        and coalesce(m.buy_sol_5m,0) >= 1.5 * greatest(coalesce(m.sell_sol_5m,0),0.001)
        and coalesce(w.max_share,0) <= 0.65
        and c.change_m5_pct > 0 and c.change_m5_pct <= 25
      )
      OR c.shadow_score IS DISTINCT FROM (
        least(c.buys_m5,30)
        + least(c.liquidity_usd/1000,30) + least(c.volume_h1_usd/1000,20)
        + greatest(0,least(c.change_m5_pct,15))
        - greatest(0,coalesce(w.max_share,0)-0.50)*100
      )
      OR c.status IS DISTINCT FROM CASE WHEN (
        c.liquidity_usd >= 5000 and c.volume_h1_usd >= 3000 and c.buys_m5 >= 4
        and c.buys_m5 > c.sells_m5
        and coalesce(m.buy_sol_5m,0) >= 1.5 * greatest(coalesce(m.sell_sol_5m,0),0.001)
        and coalesce(w.max_share,0) <= 0.65
        and c.change_m5_pct > 0 and c.change_m5_pct <= 25
      ) THEN 'shadow_eligible' ELSE 'shadow_watch' END
    );$new$;
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);

  v_old := $old$  from stale s where c.mint=s.mint;$old$;
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'discovery_stale_update_anchor_missing';
  END IF;
  v_new := $new$  from stale s
  where c.mint=s.mint
    AND (c.shadow_eligible IS DISTINCT FROM false OR c.status IS DISTINCT FROM 'shadow_watch');$new$;
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);

  EXECUTE v_definition;
END;
$discovery_metrics_noop_guard$;

DO $discovery_refresh_state_deduplicate$
DECLARE
  v_definition text;
  v_old text;
  v_new text;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_discovery_metrics_refresh_job()'::regprocedure
  ) INTO v_definition;

  v_old := $old$  v_count := public.sniper_discovery_refresh_metrics();
  UPDATE public.sniper_discovery_state
     SET last_metrics_refresh_at = pg_catalog.clock_timestamp(),
         updated_at = pg_catalog.clock_timestamp()
   WHERE state_key = 'metrics';
  RETURN v_count;$old$;
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'discovery_refresh_duplicate_state_update_anchor_missing';
  END IF;
  v_new := $new$  v_count := public.sniper_discovery_refresh_metrics();
  RETURN v_count;$new$;
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);

  EXECUTE v_definition;
END;
$discovery_refresh_state_deduplicate$;

COMMIT;

  on conflict (mint) do update set$old$;
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'discovery_upsert_mint_order_anchor_missing';
  END IF;
  v_new := $new$  where x.mint ~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'
  order by x.mint
  on conflict (mint) do update set$new$;
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);

  v_old := $old$    last_seen_at = now(),
    updated_at = now();$old$;
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'discovery_upsert_noop_guard_anchor_missing';
  END IF;
  v_new := $new$    last_seen_at = now(),
    updated_at = now()
  WHERE current.last_seen_at < now() - interval '10 seconds'
     OR current.token_name IS DISTINCT FROM coalesce(excluded.token_name, current.token_name)
     OR current.token_symbol IS DISTINCT FROM coalesce(excluded.token_symbol, current.token_symbol)
     OR current.pair_address IS DISTINCT FROM coalesce(excluded.pair_address, current.pair_address)
     OR current.dex_id IS DISTINCT FROM CASE
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN excluded.dex_id ELSE coalesce(excluded.dex_id, current.dex_id) END
     OR current.quote_mint IS DISTINCT FROM CASE
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN excluded.quote_mint ELSE coalesce(excluded.quote_mint, current.quote_mint) END
     OR current.price_usd IS DISTINCT FROM CASE
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN excluded.price_usd ELSE coalesce(excluded.price_usd, current.price_usd) END
     OR current.liquidity_usd IS DISTINCT FROM CASE
          WHEN excluded.liquidity_observed_at IS NOT NULL AND (
            (excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address)
            OR current.liquidity_observed_at IS NULL
            OR excluded.liquidity_observed_at >= current.liquidity_observed_at
          ) THEN excluded.liquidity_usd
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN 0 ELSE current.liquidity_usd END
     OR current.volume_m5_usd IS DISTINCT FROM CASE
          WHEN 'volume_m5_usd' = any(excluded.market_observed_fields) THEN excluded.volume_m5_usd
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN 0 ELSE current.volume_m5_usd END
     OR current.volume_h1_usd IS DISTINCT FROM CASE
          WHEN 'volume_h1_usd' = any(excluded.market_observed_fields) THEN excluded.volume_h1_usd
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN 0 ELSE current.volume_h1_usd END
     OR current.buys_m5 IS DISTINCT FROM CASE
          WHEN 'buys_m5' = any(excluded.market_observed_fields) THEN excluded.buys_m5
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN 0 ELSE current.buys_m5 END
     OR current.sells_m5 IS DISTINCT FROM CASE
          WHEN 'sells_m5' = any(excluded.market_observed_fields) THEN excluded.sells_m5
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN 0 ELSE current.sells_m5 END
     OR current.change_m5_pct IS DISTINCT FROM CASE
          WHEN 'change_m5_pct' = any(excluded.market_observed_fields) THEN excluded.change_m5_pct
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN 0 ELSE current.change_m5_pct END
     OR current.liquidity_observed_at IS DISTINCT FROM CASE
          WHEN excluded.liquidity_observed_at IS NOT NULL AND (
            (excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address)
            OR current.liquidity_observed_at IS NULL
            OR excluded.liquidity_observed_at >= current.liquidity_observed_at
          ) THEN excluded.liquidity_observed_at
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN NULL ELSE current.liquidity_observed_at END
     OR current.market_observed_fields IS DISTINCT FROM CASE
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN excluded.market_observed_fields
          ELSE array(
            SELECT DISTINCT field
            FROM unnest(current.market_observed_fields || excluded.market_observed_fields) field
            ORDER BY field
          ) END
     OR current.market_cap_usd IS DISTINCT FROM coalesce(excluded.market_cap_usd, current.market_cap_usd)
     OR current.source_keys IS DISTINCT FROM (
          SELECT array_agg(DISTINCT source_key ORDER BY source_key)
          FROM unnest(current.source_keys || excluded.source_keys) source_key
        )
     OR current.source_details IS DISTINCT FROM current.source_details || excluded.source_details
     OR current.source_mentions IS DISTINCT FROM greatest(current.source_mentions, excluded.source_mentions);$new$;
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);

  v_old := $old$    source_keys = (select array_agg(distinct s) from unnest(current.source_keys || excluded.source_keys) s),$old$;
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'discovery_upsert_source_key_order_anchor_missing';
  END IF;
  v_new := $new$    source_keys = (select array_agg(distinct s order by s) from unnest(current.source_keys || excluded.source_keys) s),$new$;
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);

  EXECUTE v_definition;
END;
$discovery_upsert_order_and_noop_guard$;

CREATE OR REPLACE FUNCTION public.sniper_discovery_ingest_batch(p_rows jsonb)
RETURNS integer
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = public, sniper, pg_temp
AS $function$
BEGIN
  -- Shared lock allows ingest batches to coexist, but blocks the exclusive
  -- metrics refresh for the duration of this transaction.
  PERFORM pg_catalog.pg_advisory_xact_lock_shared(83204926::bigint);
  RETURN public.sniper_discovery_upsert_batch(p_rows);
END;
$function$;

DO $discovery_metrics_noop_guard$
DECLARE
  v_definition text;
  v_old text;
  v_new text;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_discovery_refresh_metrics()'::regprocedure
  ) INTO v_definition;

  v_old := $old$  where c.mint=b.mint;$old$;
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'discovery_metrics_update_anchor_missing';
  END IF;
  v_new := $new$  where c.mint=b.mint
    AND (
      c.independent_buyers_5m IS DISTINCT FROM coalesce(m.buyers_5m,0)
      OR c.independent_buyers_15m IS DISTINCT FROM coalesce(m.buyers_15m,0)
      OR c.buy_sol_5m IS DISTINCT FROM coalesce(m.buy_sol_5m,0)
      OR c.sell_sol_5m IS DISTINCT FROM coalesce(m.sell_sol_5m,0)
      OR c.max_buyer_share_5m IS DISTINCT FROM coalesce(w.max_share,0)
      OR c.last_trade_at IS DISTINCT FROM m.last_trade_at
      OR c.shadow_eligible IS DISTINCT FROM (
        c.liquidity_usd >= 5000 and c.volume_h1_usd >= 3000 and c.buys_m5 >= 4
        and c.buys_m5 > c.sells_m5
        and coalesce(m.buy_sol_5m,0) >= 1.5 * greatest(coalesce(m.sell_sol_5m,0),0.001)
        and coalesce(w.max_share,0) <= 0.65
        and c.change_m5_pct > 0 and c.change_m5_pct <= 25
      )
      OR c.shadow_score IS DISTINCT FROM (
        least(c.buys_m5,30)
        + least(c.liquidity_usd/1000,30) + least(c.volume_h1_usd/1000,20)
        + greatest(0,least(c.change_m5_pct,15))
        - greatest(0,coalesce(w.max_share,0)-0.50)*100
      )
      OR c.status IS DISTINCT FROM CASE WHEN (
        c.liquidity_usd >= 5000 and c.volume_h1_usd >= 3000 and c.buys_m5 >= 4
        and c.buys_m5 > c.sells_m5
        and coalesce(m.buy_sol_5m,0) >= 1.5 * greatest(coalesce(m.sell_sol_5m,0),0.001)
        and coalesce(w.max_share,0) <= 0.65
        and c.change_m5_pct > 0 and c.change_m5_pct <= 25
      ) THEN 'shadow_eligible' ELSE 'shadow_watch' END
    );$new$;
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);

  v_old := $old$  from stale s where c.mint=s.mint;$old$;
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'discovery_stale_update_anchor_missing';
  END IF;
  v_new := $new$  from stale s
  where c.mint=s.mint
    AND (c.shadow_eligible IS DISTINCT FROM false OR c.status IS DISTINCT FROM 'shadow_watch');$new$;
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);

  EXECUTE v_definition;
END;
$discovery_metrics_noop_guard$;

DO $discovery_refresh_state_deduplicate$
DECLARE
  v_definition text;
  v_old text;
  v_new text;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_discovery_metrics_refresh_job()'::regprocedure
  ) INTO v_definition;

  v_old := $old$  v_count := public.sniper_discovery_refresh_metrics();
  UPDATE public.sniper_discovery_state
     SET last_metrics_refresh_at = pg_catalog.clock_timestamp(),
         updated_at = pg_catalog.clock_timestamp()
   WHERE state_key = 'metrics';
  RETURN v_count;$old$;
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'discovery_refresh_duplicate_state_update_anchor_missing';
  END IF;
  v_new := $new$  v_count := public.sniper_discovery_refresh_metrics();
  RETURN v_count;$new$;
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);

  EXECUTE v_definition;
END;
$discovery_refresh_state_deduplicate$;

COMMIT;
