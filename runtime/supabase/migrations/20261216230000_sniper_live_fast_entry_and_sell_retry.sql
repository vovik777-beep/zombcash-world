-- Use each user's configured early-entry window and never permanently park a position
-- after a deterministic failed SELL simulation/transaction. A failed transaction
-- is terminal (not pending); retry only after fresh balance/quote preflight.
CREATE OR REPLACE FUNCTION public.sniper_live_entry_candidates()
RETURNS TABLE(
  telegram_id bigint, mint text, launch_at timestamptz, entry_at timestamptz,
  entry_price_sol numeric, entry_trader text, max_trade_sol numeric, max_slippage_bps integer
)
LANGUAGE sql SECURITY DEFINER SET search_path TO ''
AS $function$
  SELECT
    s.telegram_id,
    l.mint,
    first_buy.first_buy_at,
    first_buy.first_buy_at,
    first_buy.first_buy_price,
    first_buy.first_buy_trader,
    s.max_trade_sol,
    s.max_slippage_bps
  FROM sniper.user_settings s
  JOIN sniper.wallets w
    ON w.telegram_id = s.telegram_id
   AND w.status = 'active'
   AND w.custody_mode = 'managed'
   AND w.vault_secret_id IS NOT NULL
  JOIN sniper.launches l
    ON l.received_at >= pg_catalog.now() - interval '24 hours'
   AND l.event_at <= pg_catalog.now() + interval '5 seconds'
  CROSS JOIN LATERAL (
    SELECT t.event_at AS first_buy_at,
           t.received_at AS first_buy_received_at,
           t.price_sol AS first_buy_price,
           t.trader AS first_buy_trader,
           t.sol_amount AS first_buy_sol
      FROM sniper.token_trades t
     WHERE t.mint = l.mint
       AND t.side = 'buy'
       AND t.price_sol > 0
       AND t.sol_amount >= 0.001
       AND (l.creator IS NULL OR t.trader IS DISTINCT FROM l.creator)
     ORDER BY t.event_at ASC, t.id ASC
     LIMIT 1
  ) first_buy
  WHERE s.mode = 'live'
    AND s.enabled = true
    AND s.live_armed = true
    AND s.live_confirmed_at IS NOT NULL
    AND first_buy.first_buy_sol >= 0.001
    AND first_buy.first_buy_at >= pg_catalog.now()
        - pg_catalog.make_interval(secs => greatest(1, least(coalesce(s.buy_window_seconds, 60), 120)))
    AND first_buy.first_buy_received_at >= pg_catalog.now()
        - pg_catalog.make_interval(secs => greatest(1, least(coalesce(s.buy_window_seconds, 60), 120)))
    AND first_buy.first_buy_received_at <= pg_catalog.now() + interval '5 seconds'
    AND (l.creator IS NULL OR first_buy.first_buy_trader IS DISTINCT FROM l.creator)
    AND (
      NOT s.require_socials
      OR EXISTS (
        SELECT 1 FROM sniper.token_social_status ss
         WHERE ss.mint = l.mint AND ss.has_socials IS TRUE
      )
    )
    AND NOT EXISTS (
      SELECT 1 FROM sniper.positions p
       WHERE p.telegram_id = s.telegram_id AND p.mint = l.mint
    )
    AND NOT EXISTS (
      SELECT 1 FROM sniper.live_orders o
       WHERE o.telegram_id = s.telegram_id
         AND o.mint = l.mint
         AND o.side = 'buy'
         AND o.status IN ('prepared', 'broadcasting', 'submitted', 'unknown')
    )
    AND (
      SELECT count(*) FROM sniper.positions p
       WHERE p.telegram_id = s.telegram_id
         AND p.status IN ('buy_pending', 'open', 'sell_pending')
    ) + (
      SELECT count(*) FROM sniper.live_orders o
       WHERE o.telegram_id = s.telegram_id
         AND o.side = 'buy'
         AND (
           o.status IN ('prepared', 'broadcasting', 'submitted', 'unknown')
           OR (
             o.status = 'confirmed'
             AND NOT EXISTS (
               SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id = o.id
             )
           )
         )
    ) < s.max_open_positions
    AND NOT (
      s.creator_policy = 'first'
      AND l.creator IS NOT NULL
      AND (SELECT count(*) FROM sniper.launches history WHERE history.creator = l.creator) > 1
    )
    AND NOT (
      s.creator_policy = 'repeat'
      AND (
        l.creator IS NULL
        OR (SELECT count(*) FROM sniper.launches history WHERE history.creator = l.creator) <= 1
      )
    )
  ORDER BY first_buy.first_buy_at ASC
  LIMIT 100;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_live_exit_retry_allowed(
  p_order_id uuid,
  p_cooldown_seconds integer DEFAULT 30
)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $function$
DECLARE
  v_status text;
  v_side text;
  v_created_at timestamptz;
  v_error_code text;
BEGIN
  IF p_order_id IS NULL THEN RETURN true; END IF;

  SELECT o.status, o.side, o.created_at, o.error_code
    INTO v_status, v_side, v_created_at, v_error_code
    FROM sniper.live_orders o
   WHERE o.id = p_order_id;

  IF NOT FOUND OR v_side <> 'sell' THEN RETURN false; END IF;

  -- Confirmed fills are safe to continue only after the fill ledger has applied them.
  IF v_status = 'confirmed' THEN
    RETURN EXISTS (SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id = p_order_id);
  END IF;

  -- Pump 6024 is deterministic for this route/position and previously caused
  -- repeated failed SELL creation. Keep automation paused for this error.
  -- Owner-requested manual close has a separate, tightly scoped RPC gate and
  -- must pass a new unsigned simulation before any transaction can be sent.
  IF v_status = 'failed'
     AND v_error_code = 'pump_program_overflow_6024_after_fresh_quote' THEN
    RETURN false;
  END IF;

  -- Other terminal failed orders may retry after fresh balance and quote checks.
  IF v_status = 'failed' THEN RETURN true; END IF;

  -- Unknown/in-flight transactions remain protected against duplicate sells.
  -- Retry is permitted only after the recent-blockhash safety window expires;
  -- caller must independently verify the current on-chain token balance.
  IF v_status = 'unknown'
     AND v_created_at < pg_catalog.now() - interval '180 seconds' THEN
    RETURN true;
  END IF;

  RETURN false;
END;
$function$;

COMMENT ON FUNCTION public.sniper_live_exit_retry_allowed(uuid, integer) IS
'Allows immediate retry after terminal failed SELL (fresh chain balance and quote required); keeps in-flight/unknown SELLs protected until blockhash expiry and reconciliation.';
