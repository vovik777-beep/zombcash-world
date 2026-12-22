-- Preserve last measured pair metrics when discovery has only a social signal.
-- Keep the legacy NOT NULL metric columns for UI/Paper compatibility;
-- the observed fields and liquidity timestamp distinguish unknown from real zero.
-- No existing row is backfilled as fresh: its last_seen_at may be a GMGN fallback.
BEGIN;
SET LOCAL lock_timeout = '3s';
ALTER TABLE public.sniper_discovery_candidates
  ADD COLUMN IF NOT EXISTS liquidity_observed_at timestamptz,
  ADD COLUMN IF NOT EXISTS market_observed_fields text[] NOT NULL DEFAULT '{}'::text[];

CREATE OR REPLACE FUNCTION public.sniper_discovery_upsert_batch(p_rows jsonb)
 RETURNS integer
 LANGUAGE plpgsql
 SET search_path TO 'public', 'pg_temp'
AS $function$
declare
  v_count integer := 0;
begin
  if jsonb_typeof(p_rows) <> 'array' or jsonb_array_length(p_rows) > 250 then
    raise exception 'invalid_discovery_batch';
  end if;
  insert into public.sniper_discovery_candidates as current (
    mint, token_name, token_symbol, pair_address, dex_id, quote_mint,
    price_usd, liquidity_usd, volume_m5_usd, volume_h1_usd,
    buys_m5, sells_m5, change_m5_pct, market_cap_usd,
    source_keys, source_details, source_mentions, last_seen_at, updated_at,
    market_observed_fields, liquidity_observed_at
  )
  select
    x.mint, left(x.token_name, 96), left(x.token_symbol, 24),
    nullif(left(x.pair_address, 128),''), nullif(left(x.dex_id, 48),''), nullif(left(x.quote_mint, 64),''),
    x.price_usd, greatest(coalesce(x.liquidity_usd,0),0),
    greatest(coalesce(x.volume_m5_usd,0),0), greatest(coalesce(x.volume_h1_usd,0),0),
    greatest(coalesce(x.buys_m5,0),0), greatest(coalesce(x.sells_m5,0),0),
    coalesce(x.change_m5_pct,0), x.market_cap_usd,
    coalesce(x.source_keys, '{}'), coalesce(x.source_details, '{}'::jsonb),
    greatest(coalesce(x.source_mentions,0),0), now(), now(),
    array_remove(array[
      case when (nullif(x.pair_address,'') is not null) and x.liquidity_usd >= 0 then 'liquidity_usd'::text end,
      case when (nullif(x.pair_address,'') is not null or 'volume_m5_usd' = any(coalesce(x.market_observed_fields,'{}'::text[]))) and x.volume_m5_usd >= 0 then 'volume_m5_usd'::text end,
      case when (nullif(x.pair_address,'') is not null) and x.volume_h1_usd >= 0 then 'volume_h1_usd'::text end,
      case when (nullif(x.pair_address,'') is not null) and x.buys_m5 >= 0 then 'buys_m5'::text end,
      case when (nullif(x.pair_address,'') is not null) and x.sells_m5 >= 0 then 'sells_m5'::text end,
      case when (nullif(x.pair_address,'') is not null or 'change_m5_pct' = any(coalesce(x.market_observed_fields,'{}'::text[]))) and x.change_m5_pct is not null then 'change_m5_pct'::text end
    ], null),
    case when (nullif(x.pair_address,'') is not null) and x.liquidity_usd >= 0 then least(coalesce(x.liquidity_observed_at,now()),now()) end
  from jsonb_to_recordset(p_rows) as x(
    mint text, token_name text, token_symbol text, pair_address text, dex_id text,
    quote_mint text, price_usd numeric, liquidity_usd numeric, volume_m5_usd numeric,
    volume_h1_usd numeric, buys_m5 integer, sells_m5 integer, change_m5_pct numeric,
    market_cap_usd numeric, source_keys text[], source_details jsonb, source_mentions integer,
    market_observed_fields text[], liquidity_observed_at timestamptz
  )
  where x.mint ~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'
  on conflict (mint) do update set
    token_name = coalesce(excluded.token_name, current.token_name),
    token_symbol = coalesce(excluded.token_symbol, current.token_symbol),
    pair_address = coalesce(excluded.pair_address, current.pair_address),
    dex_id = case when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then excluded.dex_id else coalesce(excluded.dex_id, current.dex_id) end,
    quote_mint = case when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then excluded.quote_mint else coalesce(excluded.quote_mint, current.quote_mint) end,
    price_usd = case when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then excluded.price_usd else coalesce(excluded.price_usd, current.price_usd) end,
    liquidity_usd = case
      when excluded.liquidity_observed_at is not null and ((excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address) or current.liquidity_observed_at is null or excluded.liquidity_observed_at >= current.liquidity_observed_at) then excluded.liquidity_usd
      when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then 0
      else current.liquidity_usd end,
    volume_m5_usd = case when 'volume_m5_usd' = any(excluded.market_observed_fields) then excluded.volume_m5_usd
      when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then 0 else current.volume_m5_usd end,
    volume_h1_usd = case when 'volume_h1_usd' = any(excluded.market_observed_fields) then excluded.volume_h1_usd
      when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then 0 else current.volume_h1_usd end,
    buys_m5 = case when 'buys_m5' = any(excluded.market_observed_fields) then excluded.buys_m5
      when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then 0 else current.buys_m5 end,
    sells_m5 = case when 'sells_m5' = any(excluded.market_observed_fields) then excluded.sells_m5
      when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then 0 else current.sells_m5 end,
    change_m5_pct = case when 'change_m5_pct' = any(excluded.market_observed_fields) then excluded.change_m5_pct
      when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then 0 else current.change_m5_pct end,
    liquidity_observed_at = case
      when excluded.liquidity_observed_at is not null and ((excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address) or current.liquidity_observed_at is null or excluded.liquidity_observed_at >= current.liquidity_observed_at) then excluded.liquidity_observed_at
      when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then null
      else current.liquidity_observed_at end,
    market_observed_fields = case when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then excluded.market_observed_fields
      else array(select distinct field from unnest(current.market_observed_fields || excluded.market_observed_fields) field order by field) end,
    market_cap_usd = coalesce(excluded.market_cap_usd, current.market_cap_usd),
    source_keys = (select array_agg(distinct s) from unnest(current.source_keys || excluded.source_keys) s),
    source_details = current.source_details || excluded.source_details,
    source_mentions = greatest(current.source_mentions, excluded.source_mentions),
    last_seen_at = now(),
    updated_at = now();
  get diagnostics v_count = row_count;
  return v_count;
end;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_live_boost_listing_entry_candidates()
 RETURNS TABLE(telegram_id bigint, mint text, launch_at timestamp with time zone, entry_at timestamp with time zone, entry_price_sol numeric, entry_trader text, max_trade_sol numeric, max_slippage_bps integer)
 LANGUAGE sql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
WITH source_candidates AS MATERIALIZED (
  SELECT c.mint, c.first_seen_at, c.last_seen_at, c.source_keys,
         l.event_at AS launch_event, l.is_mayhem
  FROM public.sniper_discovery_candidates c
  LEFT JOIN sniper.launches l ON l.mint = c.mint
  WHERE c.liquidity_usd >= 100
    -- An alert is not proof of current liquidity. Use the same age window
    -- as the source candidate, including when a recent verified value was cached.
    AND c.liquidity_observed_at BETWEEN pg_catalog.now() - interval '180 seconds'
                                   AND pg_catalog.now() + interval '5 seconds'
    AND c.last_seen_at BETWEEN pg_catalog.now() - interval '180 seconds'
                           AND pg_catalog.now() + interval '5 seconds'
    AND EXISTS (
      SELECT 1
      FROM pg_catalog.unnest(c.source_keys) AS sk(source_key)
      WHERE (
        sk.source_key = ANY (ARRAY[
          'dex_latest_boost','dex_top_boost','dex_latest_ads',
          'geckoterminal_new_pools'
        ]::text[])
        OR sk.source_key LIKE 'telegram:%'
      )
      AND CASE
        WHEN pg_catalog.pg_input_is_valid(
          NULLIF(c.source_details -> sk.source_key ->> 'observed_at', ''),
          'timestamptz'
        )
        THEN (c.source_details -> sk.source_key ->> 'observed_at')::timestamptz
             BETWEEN pg_catalog.now() - interval '180 seconds'
                 AND pg_catalog.now() + interval '5 seconds'
        ELSE false
      END
    )
)
SELECT s.telegram_id, c.mint,
       coalesce(c.launch_event, c.first_seen_at),
       c.last_seen_at,
       NULL::numeric,
       NULL::text,
       s.max_trade_sol,
       s.max_slippage_bps
FROM sniper.boost_listing_live_settings opt
JOIN sniper.user_settings s ON s.telegram_id = opt.telegram_id
JOIN sniper.wallets w ON w.telegram_id = s.telegram_id
  AND w.status = 'active' AND w.custody_mode = 'managed'
  AND w.vault_secret_id IS NOT NULL
CROSS JOIN source_candidates c
WHERE opt.enabled IS TRUE
  AND s.enabled IS TRUE AND s.mode = 'live' AND s.live_armed IS TRUE
  AND s.live_confirmed_at IS NOT NULL
  AND s.max_trade_sol > 0 AND s.max_trade_sol <= opt.max_lot_sol
  AND (NOT s.exclude_mayhem OR c.is_mayhem IS NOT TRUE)
  -- Any unresolved position blocks the mint.
  AND NOT EXISTS (
    SELECT 1 FROM sniper.positions p
    WHERE p.telegram_id=s.telegram_id AND p.mint=c.mint
      AND p.status IN ('buy_pending','open','sell_pending','parked')
  )
  -- Only the latest position outcome controls the loss block. A latest loss
  -- blocks re-entry for five minutes from close; after that, re-entry is allowed.
  AND NOT EXISTS (
    SELECT 1 FROM sniper.positions p
    WHERE p.telegram_id=s.telegram_id AND p.mint=c.mint
      AND p.status='closed' AND p.net_pnl_sol < 0
      AND coalesce(p.closed_at,p.updated_at,p.opened_at,p.created_at)
          >= pg_catalog.now() - interval '5 minutes'
      AND NOT EXISTS (
        SELECT 1 FROM sniper.positions newer
        WHERE newer.telegram_id=p.telegram_id AND newer.mint=p.mint
          AND (
            coalesce(newer.closed_at,newer.updated_at,newer.opened_at,newer.created_at),
            newer.id
          ) > (
            coalesce(p.closed_at,p.updated_at,p.opened_at,p.created_at),
            p.id
          )
      )
  )
  -- Keep protection for a BUY that has not reached a reconciled terminal fill.
  AND NOT EXISTS (
    SELECT 1 FROM sniper.live_orders o
    WHERE o.telegram_id=s.telegram_id AND o.mint=c.mint AND o.side='buy'
      AND (
        o.status IN ('prepared','broadcasting','submitted','unknown')
        OR (o.status='confirmed' AND NOT EXISTS (
          SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
        ))
      )
  )
  AND (
    SELECT count(*) FROM sniper.positions p
    WHERE p.telegram_id=s.telegram_id
      AND p.status IN ('buy_pending','open','sell_pending')
  ) + (
    SELECT count(*) FROM sniper.live_orders o
    WHERE o.telegram_id=s.telegram_id AND o.side='buy'
      AND (
        o.status IN ('prepared','broadcasting','submitted','unknown')
        OR (o.status='confirmed' AND NOT EXISTS (
          SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
        ))
      )
  ) < s.max_open_positions
ORDER BY c.last_seen_at DESC, c.mint
LIMIT 50;
$function$;

-- Transactional regression checks: the synthetic row is rolled back inside
-- this block; no test candidate can be published or survive the migration.
DO $test$
DECLARE
  v_mint text := repeat('Z',44);
  v_old_at timestamptz := now() - interval '181 seconds';
  v_row public.sniper_discovery_candidates%rowtype;
BEGIN
  IF EXISTS (SELECT 1 FROM public.sniper_discovery_candidates WHERE mint=v_mint) THEN
    RAISE EXCEPTION 'discovery regression fixture already exists';
  END IF;
  BEGIN
    PERFORM public.sniper_discovery_upsert_batch(jsonb_build_array(jsonb_build_object(
      'mint',v_mint,'source_keys',jsonb_build_array('telegram:gmgn'),
      'liquidity_usd',0,'volume_h1_usd',0,'buys_m5',0,'sells_m5',0)));
    SELECT * INTO STRICT v_row FROM public.sniper_discovery_candidates WHERE mint=v_mint;
    IF v_row.liquidity_observed_at IS NOT NULL OR 'liquidity_usd'=any(v_row.market_observed_fields) THEN
      RAISE EXCEPTION 'fallback must not establish liquidity';
    END IF;
    PERFORM public.sniper_discovery_upsert_batch(jsonb_build_array(jsonb_build_object(
      'mint',v_mint,'source_keys',jsonb_build_array('telegram:gmgn'),'pair_address','pair-a',
      'liquidity_usd',5000,'liquidity_observed_at',v_old_at,'volume_m5_usd',120,'volume_h1_usd',8000,'buys_m5',12,'sells_m5',3,'change_m5_pct',2)));
    -- Old runtime still sends synthetic zeroes; new runtime sends null.
    PERFORM public.sniper_discovery_upsert_batch(jsonb_build_array(jsonb_build_object(
      'mint',v_mint,'source_keys',jsonb_build_array('telegram:gmgn'),
      'liquidity_usd',0,'volume_m5_usd',0,'volume_h1_usd',0,'buys_m5',0,'sells_m5',0,'change_m5_pct',0)));
    PERFORM public.sniper_discovery_upsert_batch(jsonb_build_array(jsonb_build_object(
      'mint',v_mint,'source_keys',jsonb_build_array('telegram:gmgn'),'liquidity_usd',null,
      'volume_h1_usd',null,'buys_m5',null,'sells_m5',null)));
    SELECT * INTO STRICT v_row FROM public.sniper_discovery_candidates WHERE mint=v_mint;
    IF v_row.liquidity_usd<>5000 OR v_row.liquidity_observed_at IS DISTINCT FROM v_old_at
       OR v_row.volume_m5_usd<>120 OR v_row.volume_h1_usd<>8000 OR v_row.buys_m5<>12
       OR v_row.sells_m5<>3 OR v_row.change_m5_pct<>2 THEN
      RAISE EXCEPTION 'fallback erased or refreshed measured metrics';
    END IF;
    -- A partial same-pair response can explicitly report zero buys. It does
    -- not refresh unknown liquidity or overwrite another missing field.
    PERFORM public.sniper_discovery_upsert_batch(jsonb_build_array(jsonb_build_object(
      'mint',v_mint,'source_keys',jsonb_build_array('telegram:gmgn'),'pair_address','pair-a',
      'liquidity_usd',null,'buys_m5',0)));
    SELECT * INTO STRICT v_row FROM public.sniper_discovery_candidates WHERE mint=v_mint;
    IF v_row.liquidity_usd<>5000 OR v_row.liquidity_observed_at IS DISTINCT FROM v_old_at
       OR v_row.buys_m5<>0 OR v_row.sells_m5<>3 THEN
      RAISE EXCEPTION 'partial pair data did not preserve unknown metrics';
    END IF;
    -- Genuine provider zero must replace the previous positive reserve.
    PERFORM public.sniper_discovery_upsert_batch(jsonb_build_array(jsonb_build_object(
      'mint',v_mint,'source_keys',jsonb_build_array('telegram:gmgn'),'pair_address','pair-a','liquidity_usd',0)));
    -- A delayed older positive measurement must not resurrect liquidity.
    PERFORM public.sniper_discovery_upsert_batch(jsonb_build_array(jsonb_build_object(
      'mint',v_mint,'source_keys',jsonb_build_array('telegram:gmgn'),'pair_address','pair-a',
      'liquidity_usd',5000,'liquidity_observed_at',v_old_at)));
    SELECT * INTO STRICT v_row FROM public.sniper_discovery_candidates WHERE mint=v_mint;
    IF v_row.liquidity_usd<>0 OR v_row.liquidity_observed_at IS DISTINCT FROM now() THEN
      RAISE EXCEPTION 'measured zero was not preserved';
    END IF;
    -- A different pool without liquidity cannot inherit the old pool's reserve.
    PERFORM public.sniper_discovery_upsert_batch(jsonb_build_array(jsonb_build_object(
      'mint',v_mint,'source_keys',jsonb_build_array('telegram:gmgn'),'pair_address','pair-a','liquidity_usd',5000)));
    PERFORM public.sniper_discovery_upsert_batch(jsonb_build_array(jsonb_build_object(
      'mint',v_mint,'source_keys',jsonb_build_array('telegram:gmgn'),'pair_address','pair-b','liquidity_usd',null)));
    SELECT * INTO STRICT v_row FROM public.sniper_discovery_candidates WHERE mint=v_mint;
    IF v_row.liquidity_usd<>0 OR v_row.liquidity_observed_at IS NOT NULL OR v_row.pair_address<>'pair-b' THEN
      RAISE EXCEPTION 'new pool inherited stale liquidity';
    END IF;
    RAISE SQLSTATE 'PZ001' USING MESSAGE='rollback discovery regression fixture';
  EXCEPTION WHEN SQLSTATE 'PZ001' THEN
    NULL;
  END;
END;
$test$;

COMMIT;
