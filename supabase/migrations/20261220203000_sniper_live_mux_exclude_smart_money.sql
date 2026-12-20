-- Remove the legacy Smart Money branch from the primary Live candidate mux.
-- Smart Money ingestion/scoring/copying belongs to the separate Neon database.

CREATE OR REPLACE FUNCTION public.sniper_live_entry_candidates_mux()
RETURNS TABLE(
  telegram_id bigint,
  mint text,
  launch_at timestamptz,
  entry_at timestamptz,
  entry_price_sol numeric,
  entry_trader text,
  max_trade_sol numeric,
  max_slippage_bps integer,
  execution_route text
)
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
WITH dex AS MATERIALIZED (
  SELECT * FROM public.sniper_live_dex_entry_candidates() WITH ORDINALITY
),
pump AS MATERIALIZED (
  SELECT * FROM public.sniper_live_entry_candidates() WITH ORDINALITY
),
merged AS (
  SELECT p.telegram_id,p.mint,p.launch_at,p.entry_at,p.entry_price_sol,p.entry_trader,
         p.max_trade_sol,p.max_slippage_bps,'pump'::text AS execution_route,p.ordinality
  FROM pump p
  WHERE NOT EXISTS (
    SELECT 1 FROM dex d WHERE d.telegram_id=p.telegram_id AND d.mint=p.mint
  )
  UNION ALL
  SELECT d.telegram_id,d.mint,d.launch_at,d.entry_at,d.entry_price_sol,d.entry_trader,
         d.max_trade_sol,d.max_slippage_bps,'jupiter'::text,d.ordinality
  FROM dex d
  WHERE NOT EXISTS (
    SELECT 1 FROM pump p WHERE p.telegram_id=d.telegram_id AND p.mint=d.mint
  )
)
SELECT m.telegram_id,m.mint,m.launch_at,m.entry_at,m.entry_price_sol,m.entry_trader,
       m.max_trade_sol,m.max_slippage_bps,m.execution_route
FROM merged m
ORDER BY m.ordinality,m.execution_route DESC
LIMIT 100;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_entry_candidates_mux() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_entry_candidates_mux() TO service_role;
NOTIFY pgrst, 'reload schema';
