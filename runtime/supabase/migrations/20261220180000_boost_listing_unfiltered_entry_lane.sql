-- Boost / Listing candidates are discovery-driven. They do not require a launch row
-- or an independent on-chain BUY, but the order prepare path revalidates the
-- exact candidate and retains all common risk/idempotency checks.
CREATE OR REPLACE FUNCTION public.sniper_live_boost_listing_entry_candidates()
RETURNS TABLE(
  telegram_id bigint, mint text, launch_at timestamptz, entry_at timestamptz,
  entry_price_sol numeric, entry_trader text, max_trade_sol numeric,
  max_slippage_bps integer
)
LANGUAGE sql SECURITY DEFINER SET search_path TO ''
AS $function$
WITH source_candidates AS MATERIALIZED (
  SELECT c.mint, c.first_seen_at, c.last_seen_at, c.source_keys,
         l.event_at AS launch_event, l.is_mayhem
  FROM public.sniper_discovery_candidates c
  LEFT JOIN sniper.launches l ON l.mint = c.mint
  WHERE c.last_seen_at BETWEEN pg_catalog.now() - interval '180 seconds'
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
  AND NOT EXISTS (
    SELECT 1 FROM sniper.positions p
    WHERE p.telegram_id=s.telegram_id AND p.mint=c.mint
      AND p.status IN ('buy_pending','open','sell_pending','parked')
  )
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

-- The wrapper is the only route that can set the transaction-local bypass.
-- It rechecks current lane membership before invoking the shared order guard.
CREATE OR REPLACE FUNCTION public.sniper_live_boost_listing_order_prepare(
  p_telegram_id bigint, p_client_order_id uuid, p_mint text,
  p_side text, p_amount numeric, p_amount_unit text
)
RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $function$
DECLARE result jsonb;
BEGIN
  IF p_side IS DISTINCT FROM 'buy' OR p_amount_unit IS DISTINCT FROM 'sol'
     OR NOT EXISTS (
       SELECT 1 FROM public.sniper_live_boost_listing_entry_candidates() b
       WHERE b.telegram_id=p_telegram_id AND b.mint=p_mint
         AND b.max_trade_sol=p_amount
     ) THEN
    RAISE EXCEPTION 'boost_listing_entry_not_authorized';
  END IF;
  PERFORM pg_catalog.set_config('app.sniper_boost_listing_authorized','on',true);
  result := public.sniper_live_order_prepare(
    p_telegram_id,p_client_order_id,p_mint,p_side,p_amount,p_amount_unit
  );
  RETURN result;
END;
$function$;



-- Keep Boost / Listing distinguishable from ordinary DEX and Smart Money rows.
CREATE OR REPLACE FUNCTION public.sniper_live_entry_candidates_mux()
RETURNS TABLE(
  telegram_id bigint, mint text, launch_at timestamptz, entry_at timestamptz,
  entry_price_sol numeric, entry_trader text, max_trade_sol numeric,
  max_slippage_bps integer, execution_route text
)
LANGUAGE sql SECURITY DEFINER SET search_path TO ''
AS $function$
WITH dex AS MATERIALIZED (
  SELECT * FROM public.sniper_live_dex_entry_candidates() WITH ORDINALITY
),
pump AS MATERIALIZED (
  SELECT * FROM public.sniper_live_entry_candidates() WITH ORDINALITY
),
smart_money AS MATERIALIZED (
  SELECT * FROM public.sniper_live_smart_money_entry_candidates() WITH ORDINALITY
),
boost_listing AS MATERIALIZED (
  SELECT * FROM public.sniper_live_boost_listing_entry_candidates() WITH ORDINALITY
),
merged AS (
  SELECT p.telegram_id,p.mint,p.launch_at,p.entry_at,p.entry_price_sol,p.entry_trader,
         p.max_trade_sol,p.max_slippage_bps,'pump'::text execution_route,p.ordinality
  FROM pump p
  WHERE NOT EXISTS (SELECT 1 FROM dex d WHERE d.telegram_id=p.telegram_id AND d.mint=p.mint)
    AND NOT EXISTS (SELECT 1 FROM smart_money sm WHERE sm.telegram_id=p.telegram_id AND sm.mint=p.mint)
    AND NOT EXISTS (SELECT 1 FROM boost_listing bl WHERE bl.telegram_id=p.telegram_id AND bl.mint=p.mint)
  UNION ALL
  SELECT sm.telegram_id,sm.mint,sm.launch_at,sm.entry_at,sm.entry_price_sol,sm.entry_trader,
         sm.max_trade_sol,sm.max_slippage_bps,'jupiter'::text,sm.ordinality
  FROM smart_money sm
  WHERE NOT EXISTS (SELECT 1 FROM pump p WHERE p.telegram_id=sm.telegram_id AND p.mint=sm.mint)
    AND NOT EXISTS (SELECT 1 FROM boost_listing bl WHERE bl.telegram_id=sm.telegram_id AND bl.mint=sm.mint)
  UNION ALL
  SELECT d.telegram_id,d.mint,d.launch_at,d.entry_at,d.entry_price_sol,d.entry_trader,
         d.max_trade_sol,d.max_slippage_bps,'jupiter'::text,d.ordinality
  FROM dex d
  WHERE NOT EXISTS (SELECT 1 FROM pump p WHERE p.telegram_id=d.telegram_id AND p.mint=d.mint)
    AND NOT EXISTS (SELECT 1 FROM smart_money sm WHERE sm.telegram_id=d.telegram_id AND sm.mint=d.mint)
    AND NOT EXISTS (SELECT 1 FROM boost_listing bl WHERE bl.telegram_id=d.telegram_id AND bl.mint=d.mint)
  UNION ALL
  SELECT bl.telegram_id,bl.mint,bl.launch_at,bl.entry_at,bl.entry_price_sol,bl.entry_trader,
         bl.max_trade_sol,bl.max_slippage_bps,'boost_listing'::text,bl.ordinality
  FROM boost_listing bl
  WHERE NOT EXISTS (SELECT 1 FROM pump p WHERE p.telegram_id=bl.telegram_id AND p.mint=bl.mint)
    AND NOT EXISTS (SELECT 1 FROM smart_money sm WHERE sm.telegram_id=bl.telegram_id AND sm.mint=bl.mint)
    AND NOT EXISTS (SELECT 1 FROM dex d WHERE d.telegram_id=bl.telegram_id AND d.mint=bl.mint)
)
SELECT m.telegram_id,m.mint,m.launch_at,m.entry_at,m.entry_price_sol,m.entry_trader,
       m.max_trade_sol,m.max_slippage_bps,m.execution_route
FROM merged m
ORDER BY m.ordinality,m.execution_route DESC
LIMIT 100;
$function$;

-- Wrap only the strategic market-signal checks in the shared BUY prepare
-- function. All wallet, idempotency, sizing, slot, duplicate-position and
-- daily-loss checks remain outside this block and always execute.
DO $migration$
DECLARE
  definition text;
  start_at integer;
  end_at integer;
  end_offset integer;
  old_block text;
  new_block text;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_live_order_prepare(bigint,uuid,text,text,numeric,text)'::regprocedure
  ) INTO definition;

  start_at := pg_catalog.strpos(definition, '    -- No extra RPC or intentional wait: check the same live market gate');
  end_offset := pg_catalog.strpos(pg_catalog.substr(definition, start_at), E'  ELSE\n    PERFORM 1 FROM sniper.positions');
  IF start_at = 0 OR end_offset <= 0 THEN
    RAISE EXCEPTION 'unexpected_sniper_live_order_prepare_definition';
  END IF;
  end_at := start_at + end_offset - 1;
  IF end_at <= start_at THEN
    RAISE EXCEPTION 'unexpected_sniper_live_order_prepare_definition';
  END IF;

  old_block := pg_catalog.substr(definition, start_at, end_at - start_at);
  new_block :=
    E'    IF pg_catalog.current_setting(''app.sniper_boost_listing_authorized'', true) IS DISTINCT FROM ''on'' THEN\n'
    || old_block ||
    E'    END IF;\n';
  definition := pg_catalog.overlay(
    definition placing new_block from start_at for end_at - start_at
  );
  EXECUTE definition;
END;
$migration$;

REVOKE ALL ON FUNCTION public.sniper_live_boost_listing_order_prepare(bigint,uuid,text,text,numeric,text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_boost_listing_order_prepare(bigint,uuid,text,text,numeric,text) TO service_role;
REVOKE ALL ON FUNCTION public.sniper_live_boost_listing_entry_candidates() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_boost_listing_entry_candidates() TO service_role;

NOTIFY pgrst, 'reload schema';
