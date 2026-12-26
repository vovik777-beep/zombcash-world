-- Batched short-window trade-flow snapshot for stagnant live exits.
-- One RPC per exit sweep; reads only the existing 3-hour token_trades retention.
CREATE OR REPLACE FUNCTION public.sniper_live_exit_momentum(p_mints text[])
RETURNS TABLE (
  mint text,
  buy_count bigint,
  unique_buyers bigint,
  sell_count bigint,
  buy_sol numeric,
  sell_sol numeric,
  first_price_sol numeric,
  last_price_sol numeric
)
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
  WITH requested AS (
    SELECT DISTINCT unnest(coalesce(p_mints, ARRAY[]::text[])) AS mint
  ),
  recent AS (
    SELECT t.mint, lower(t.side) AS side, t.trader,
           t.sol_amount, t.price_sol, t.event_at
    FROM sniper.token_trades t
    JOIN requested r ON r.mint=t.mint
    WHERE t.event_at >= clock_timestamp() - interval '30 seconds'
      AND lower(t.side) IN ('buy','sell')
  ),
  aggregated AS (
    SELECT mint,
      count(*) FILTER (WHERE side='buy') AS buy_count,
      count(DISTINCT trader) FILTER (WHERE side='buy' AND nullif(trader,'') IS NOT NULL) AS unique_buyers,
      count(*) FILTER (WHERE side='sell') AS sell_count,
      coalesce(sum(sol_amount) FILTER (WHERE side='buy'),0) AS buy_sol,
      coalesce(sum(sol_amount) FILTER (WHERE side='sell'),0) AS sell_sol,
      (array_agg(price_sol ORDER BY event_at ASC) FILTER (WHERE price_sol>0))[1] AS first_price_sol,
      (array_agg(price_sol ORDER BY event_at DESC) FILTER (WHERE price_sol>0))[1] AS last_price_sol
    FROM recent
    GROUP BY mint
  )
  SELECT r.mint,coalesce(a.buy_count,0),coalesce(a.unique_buyers,0),
         coalesce(a.sell_count,0),coalesce(a.buy_sol,0),coalesce(a.sell_sol,0),
         a.first_price_sol,a.last_price_sol
  FROM requested r LEFT JOIN aggregated a USING(mint);
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_exit_momentum(text[]) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_exit_momentum(text[]) TO service_role;
