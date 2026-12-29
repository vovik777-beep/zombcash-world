-- Pre-Launch: execute near the observed post-CREATE local low and protect
-- realized opportunity with the existing durable staged-exit state.
BEGIN;
SET LOCAL lock_timeout = '3s';

CREATE OR REPLACE FUNCTION public.sniper_pre_launch_entry_price_gate(
  p_mint text,
  p_created_at timestamptz
)
RETURNS TABLE(
  action text,
  reason text,
  low_price_sol numeric,
  last_price_sol numeric,
  premium_pct numeric,
  last_side text,
  last_event_at timestamptz
)
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
  WITH params AS (
    SELECT p_mint AS mint, p_created_at AS created_at,
           clock_timestamp() AS checked_at
  ),
  tape AS MATERIALIZED (
    SELECT t.id, t.price_sol, lower(t.side) AS side, t.event_at, t.received_at
    FROM sniper.token_trades t
    CROSS JOIN params p
    WHERE t.mint = p.mint
      AND t.price_sol > 0
      AND lower(t.side) IN ('buy', 'sell')
      AND t.event_at >= p.created_at - interval '1 second'
      AND t.event_at <= least(p.checked_at, p.created_at + interval '10 seconds')
      AND t.received_at >= p.created_at - interval '1 second'
      AND t.received_at <= p.checked_at
  ),
  stats AS (
    SELECT
      min(price_sol) AS low_price,
      (array_agg(price_sol ORDER BY event_at DESC, id DESC))[1] AS last_price,
      (array_agg(side ORDER BY event_at DESC, id DESC))[1] AS last_side,
      (array_agg(event_at ORDER BY event_at DESC, id DESC))[1] AS last_event_at
    FROM tape
  ),
  decision AS (
    SELECT
      s.*,
      CASE
        WHEN p.mint IS NULL OR p.mint !~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'
          OR p.created_at IS NULL THEN 'invalid_request'
        WHEN p.created_at < p.checked_at - interval '15 seconds'
          OR p.created_at > p.checked_at + interval '2 seconds' THEN 'create_event_expired'
        WHEN s.low_price IS NULL OR s.last_price IS NULL THEN 'waiting_for_trade_tape'
        WHEN s.last_event_at < p.checked_at - interval '3 seconds' THEN 'trade_tape_stale'
        WHEN s.last_side <> 'buy' THEN 'waiting_for_buy_reclaim'
        WHEN s.last_price > s.low_price * 1.04 THEN 'price_chasing_rejected'
        ELSE 'curve_low_entry_ready'
      END AS reason,
      p.checked_at
    FROM stats s CROSS JOIN params p
  )
  SELECT
    CASE WHEN d.reason = 'curve_low_entry_ready' THEN 'allow' ELSE 'defer' END,
    d.reason,
    d.low_price,
    d.last_price,
    CASE WHEN d.low_price > 0 AND d.last_price IS NOT NULL
      THEN ((d.last_price / d.low_price) - 1) * 100
      ELSE NULL END,
    d.last_side,
    d.last_event_at
  FROM decision d;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_pre_launch_claim_release(
  p_create_id bigint,
  p_telegram_id bigint
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
BEGIN
  DELETE FROM sniper.pre_launch_create_claims
   WHERE create_id = p_create_id
     AND telegram_id = p_telegram_id
     AND completed_at IS NULL;
  RETURN FOUND;
END;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_live_position_entry_strategies()
RETURNS TABLE(position_id uuid, entry_strategy text)
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
  SELECT p.id,
         coalesce(nullif(p.history_entry_strategy, ''),
                  nullif(p.source_attribution ->> 'strategy', '')) AS entry_strategy
    FROM sniper.positions p
   WHERE p.status IN ('open', 'sell_pending')
     AND coalesce(nullif(p.history_entry_strategy, ''),
                  nullif(p.source_attribution ->> 'strategy', '')) IS NOT NULL;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_position_entry_strategies()
  FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_position_entry_strategies()
  TO service_role;

REVOKE ALL ON FUNCTION public.sniper_pre_launch_entry_price_gate(text,timestamptz)
  FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_pre_launch_entry_price_gate(text,timestamptz)
  TO service_role;
REVOKE ALL ON FUNCTION public.sniper_pre_launch_claim_release(bigint,bigint)
  FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_pre_launch_claim_release(bigint,bigint)
  TO service_role;

NOTIFY pgrst, 'reload schema';
COMMIT;
