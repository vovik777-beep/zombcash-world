-- Keep LIVE exits and reconciliation running after Auto Sniper is stopped.
-- BUY eligibility remains gated by user_settings.enabled; live_armed is retained
-- only while a position or an unresolved order still needs safe completion.

CREATE OR REPLACE FUNCTION public.sniper_user_settings_set_v6(
  p_telegram_id bigint,
  p_enabled boolean,
  p_mode text,
  p_live_confirmation text DEFAULT NULL::text,
  p_paper_capital_sol numeric DEFAULT NULL::numeric,
  p_max_trade_sol numeric DEFAULT NULL::numeric,
  p_take_profit_pct numeric DEFAULT NULL::numeric,
  p_stop_loss_pct numeric DEFAULT NULL::numeric,
  p_min_price_move_pct numeric DEFAULT NULL::numeric,
  p_idle_exit_seconds integer DEFAULT NULL::integer,
  p_paper_fee_bps integer DEFAULT NULL::integer,
  p_paper_network_fee_sol numeric DEFAULT NULL::numeric,
  p_max_open_positions integer DEFAULT NULL::integer,
  p_max_daily_loss_sol numeric DEFAULT NULL::numeric,
  p_min_buy_count integer DEFAULT NULL::integer,
  p_creator_policy text DEFAULT NULL::text,
  p_require_socials boolean DEFAULT NULL::boolean
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_result jsonb;
  v_live_armed boolean := false;
BEGIN
  IF p_mode <> 'live' AND (
    EXISTS (
      SELECT 1
        FROM sniper.positions p
       WHERE p.telegram_id = p_telegram_id
         AND p.status IN ('buy_pending', 'open', 'sell_pending', 'parked')
         AND (p.quantity > 0 OR p.status IN ('buy_pending', 'sell_pending'))
    )
    OR EXISTS (
      SELECT 1
        FROM sniper.live_orders o
       WHERE o.telegram_id = p_telegram_id
         AND (
           o.status IN ('prepared', 'broadcasting', 'submitted', 'unknown')
           OR (
             o.status = 'confirmed'
             AND NOT EXISTS (
               SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id = o.id
             )
           )
         )
    )
  ) THEN
    RAISE EXCEPTION 'live_positions_must_be_closed_before_mode_change';
  END IF;

  v_result := public.sniper_user_settings_set_v5(
    p_telegram_id, p_enabled, p_mode, p_live_confirmation,
    p_paper_capital_sol, p_max_trade_sol, p_take_profit_pct, p_stop_loss_pct,
    p_min_price_move_pct, p_idle_exit_seconds, p_paper_fee_bps,
    p_paper_network_fee_sol, p_max_open_positions, p_max_daily_loss_sol,
    p_min_buy_count, p_creator_policy, p_require_socials
  );

  IF p_mode = 'live' AND p_enabled IS FALSE THEN
    UPDATE sniper.user_settings s
       SET live_armed = (
             EXISTS (
               SELECT 1
                 FROM sniper.positions p
                WHERE p.telegram_id = s.telegram_id
                  AND p.status IN ('buy_pending', 'open', 'sell_pending', 'parked')
                  AND (p.quantity > 0 OR p.status IN ('buy_pending', 'sell_pending'))
             )
             OR EXISTS (
               SELECT 1
                 FROM sniper.live_orders o
                WHERE o.telegram_id = s.telegram_id
                  AND (
                    o.status IN ('prepared', 'broadcasting', 'submitted', 'unknown')
                    OR (
                      o.status = 'confirmed'
                      AND NOT EXISTS (
                        SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id = o.id
                      )
                    )
                  )
             )
           ),
           live_confirmed_at = CASE
             WHEN (
               EXISTS (
                 SELECT 1
                   FROM sniper.positions p
                  WHERE p.telegram_id = s.telegram_id
                    AND p.status IN ('buy_pending', 'open', 'sell_pending', 'parked')
                    AND (p.quantity > 0 OR p.status IN ('buy_pending', 'sell_pending'))
               )
               OR EXISTS (
                 SELECT 1
                   FROM sniper.live_orders o
                  WHERE o.telegram_id = s.telegram_id
                    AND (
                      o.status IN ('prepared', 'broadcasting', 'submitted', 'unknown')
                      OR (
                        o.status = 'confirmed'
                        AND NOT EXISTS (
                          SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id = o.id
                        )
                      )
                    )
               )
             ) THEN pg_catalog.now()
             ELSE NULL
           END,
           updated_at = pg_catalog.now()
     WHERE s.telegram_id = p_telegram_id
     RETURNING s.live_armed INTO v_live_armed;
  ELSE
    v_live_armed := coalesce((v_result ->> 'liveArmed')::boolean, false);
  END IF;

  RETURN coalesce(v_result, '{}'::jsonb)
    || pg_catalog.jsonb_build_object(
      'liveArmed', coalesce(v_live_armed, false),
      'draining', (p_mode = 'live' AND p_enabled IS FALSE AND coalesce(v_live_armed, false))
    );
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_user_settings_set_v6(
  bigint, boolean, text, text, numeric, numeric, numeric, numeric, numeric,
  integer, integer, numeric, integer, numeric, integer, text, boolean
) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_user_settings_set_v6(
  bigint, boolean, text, text, numeric, numeric, numeric, numeric, numeric,
  integer, integer, numeric, integer, numeric, integer, text, boolean
) TO service_role;

CREATE OR REPLACE FUNCTION public.sniper_live_auto_exit_positions()
RETURNS jsonb
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
  SELECT coalesce(jsonb_agg(
    to_jsonb(op) ||
    CASE WHEN r.order_id IS NOT NULL THEN jsonb_build_object(
      'execution_route', 'jupiter',
      'take_profit_pct', coalesce(d.take_profit_pct, 10),
      'stop_loss_pct', coalesce(d.stop_loss_pct, 50),
      'idle_exit_seconds', CASE
        WHEN p.last_mark_at BETWEEN pg_catalog.now() - interval '20 seconds'
                                 AND pg_catalog.now() + interval '5 seconds'
        THEN coalesce(d.idle_exit_seconds, 300)
        ELSE 0
      END
    ) ELSE '{}'::jsonb END
  ), '[]'::jsonb)
  FROM public.sniper_live_open_positions_v2() op
  JOIN sniper.positions p
    ON p.id = op.position_id
   AND p.telegram_id = op.telegram_id
   AND p.wallet_id = op.wallet_id
  LEFT JOIN sniper.dex_entry_orders r
    ON r.order_id = p.entry_order_id
   AND r.telegram_id = p.telegram_id
   AND r.mint = p.mint
  LEFT JOIN sniper.dex_live_settings d
    ON d.telegram_id = p.telegram_id
  WHERE p.status = 'open'
    AND p.quantity > 0
    AND op.quantity > 0
    AND op.live_armed IS TRUE
    AND op.mode = 'live';
$function$;


CREATE OR REPLACE FUNCTION public.sniper_live_parked_recovery_candidates()
RETURNS TABLE(position_id uuid, telegram_id bigint, mint text, quantity numeric)
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
  SELECT p.id, p.telegram_id, p.mint, p.quantity
    FROM sniper.positions p
    JOIN sniper.user_settings s ON s.telegram_id = p.telegram_id
    JOIN sniper.wallets w
      ON w.id = p.wallet_id
     AND w.status = 'active'
     AND w.custody_mode = 'managed'
     AND w.vault_secret_id IS NOT NULL
   WHERE p.status = 'parked'
     AND p.quantity > 0
     AND s.mode = 'live'
     AND s.live_armed IS TRUE
     AND NOT EXISTS (
       SELECT 1
         FROM sniper.live_orders o
        WHERE o.telegram_id = p.telegram_id
          AND o.wallet_id = p.wallet_id
          AND o.mint = p.mint
          AND o.side = 'sell'
          AND (
            o.status IN ('prepared', 'broadcasting', 'submitted', 'unknown')
            OR (
              o.status = 'confirmed'
              AND NOT EXISTS (
                SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id = o.id
              )
            )
          )
     )
   ORDER BY p.parked_at ASC NULLS LAST, p.opened_at ASC
   LIMIT 100;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_live_finalize_drained_users()
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_finalized integer := 0;
BEGIN
  UPDATE sniper.user_settings s
     SET live_armed = false,
         live_confirmed_at = NULL,
         updated_at = pg_catalog.now()
   WHERE s.enabled IS FALSE
     AND s.mode = 'live'
     AND s.live_armed IS TRUE
     AND NOT EXISTS (
       SELECT 1
         FROM sniper.positions p
        WHERE p.telegram_id = s.telegram_id
          AND p.status IN ('buy_pending', 'open', 'sell_pending', 'parked')
          AND (p.quantity > 0 OR p.status IN ('buy_pending', 'sell_pending'))
     )
     AND NOT EXISTS (
       SELECT 1
         FROM sniper.live_orders o
        WHERE o.telegram_id = s.telegram_id
          AND (
            o.status IN ('prepared', 'broadcasting', 'submitted', 'unknown')
            OR (
              o.status = 'confirmed'
              AND NOT EXISTS (
                SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id = o.id
              )
            )
          )
     );

  GET DIAGNOSTICS v_finalized = ROW_COUNT;
  RETURN pg_catalog.jsonb_build_object('finalized', v_finalized);
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_finalize_drained_users()
  FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_finalize_drained_users()
  TO service_role;

COMMENT ON FUNCTION public.sniper_live_finalize_drained_users() IS
  'Disarms stopped Live users only after every open/parked position and unresolved order is cleared.';
