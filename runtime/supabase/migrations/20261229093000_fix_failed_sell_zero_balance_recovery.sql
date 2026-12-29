-- Recover open positions when the latest failed signed SELL is not stored
-- in positions.last_exit_order_id. A later successful partial SELL may have
-- updated that pointer before a subsequent trailing SELL failed.
DO $migration$
DECLARE
  v_def text;
  v_old text;
  v_new text;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_live_failed_signed_sell_orders()'::regprocedure
  ) INTO v_def;

  v_old := $old$
  JOIN sniper.positions p
    ON p.last_exit_order_id = o.id
   AND p.wallet_id = o.wallet_id
   AND p.status IN ('open','sell_pending')
$old$;
  v_new := $new$
  JOIN sniper.positions p
    ON p.telegram_id = o.telegram_id
   AND p.wallet_id = o.wallet_id
   AND p.mint = o.mint
   AND p.status IN ('open','sell_pending')
   AND p.quantity > 0
   AND NOT EXISTS (
     SELECT 1
       FROM sniper.live_orders newer_sell
      WHERE newer_sell.telegram_id = o.telegram_id
        AND newer_sell.wallet_id = o.wallet_id
        AND newer_sell.mint = o.mint
        AND newer_sell.side = 'sell'
        AND newer_sell.created_at > o.created_at
   )
$new$;

  IF pg_catalog.position(v_old IN v_def) = 0 THEN
    RAISE EXCEPTION 'failed_signed_sell_join_pattern_not_found';
  END IF;
  v_def := pg_catalog.replace(v_def, v_old, v_new);
  EXECUTE v_def;

  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_live_position_close_external_zero_balance(uuid,uuid,numeric,numeric,integer,boolean)'::regprocedure
  ) INTO v_def;

  v_old := $old$
     OR v_position.last_exit_order_id IS DISTINCT FROM p_order_id
     OR v_position.telegram_id IS DISTINCT FROM v_order.telegram_id
$old$;
  v_new := $new$
     OR v_position.telegram_id IS DISTINCT FROM v_order.telegram_id
     OR EXISTS (
       SELECT 1
         FROM sniper.live_orders newer_sell
        WHERE newer_sell.telegram_id = v_position.telegram_id
          AND newer_sell.wallet_id = v_position.wallet_id
          AND newer_sell.mint = v_position.mint
          AND newer_sell.side = 'sell'
          AND newer_sell.created_at > v_order.created_at
     )
$new$;

  IF pg_catalog.position(v_old IN v_def) = 0 THEN
    RAISE EXCEPTION 'zero_balance_close_order_pointer_pattern_not_found';
  END IF;
  v_def := pg_catalog.replace(v_def, v_old, v_new);
  EXECUTE v_def;
END;
$migration$;
