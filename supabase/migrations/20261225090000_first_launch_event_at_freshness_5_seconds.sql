CREATE OR REPLACE FUNCTION sniper.first_launch_buy_candidates()
 RETURNS TABLE(telegram_id bigint, mint text, launch_at timestamp with time zone, entry_at timestamp with time zone, entry_price_sol numeric, entry_trader text, max_trade_sol numeric, max_slippage_bps integer)
 LANGUAGE sql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
  SELECT
    s.telegram_id,
    f.mint,
    f.launch_at,
    f.event_at,
    f.price_sol,
    f.trader,
    s.max_trade_sol,
    s.max_slippage_bps
  FROM sniper.first_launch_buys f
  JOIN sniper.launches l
    ON l.mint=f.mint
   AND l.creator=f.creator
  JOIN sniper.user_settings s
    ON s.enabled IS TRUE
   AND s.mode='live'
   AND s.live_armed IS TRUE
   AND s.live_confirmed_at IS NOT NULL
  CROSS JOIN LATERAL (
    SELECT min(t.event_at) AS first_buy_at
    FROM sniper.token_trades t
    WHERE t.mint=f.mint
      AND t.side='buy'
      AND t.signature IS NOT NULL
  ) first_trade
  CROSS JOIN LATERAL (
    SELECT count(DISTINCT t.signature)::integer AS buy_count
    FROM sniper.token_trades t
    WHERE t.mint=f.mint
      AND t.side='buy'
      AND t.signature IS NOT NULL
      AND t.event_at >= first_trade.first_buy_at
      AND t.event_at <= first_trade.first_buy_at + interval '3 seconds'
      AND t.event_at <= pg_catalog.clock_timestamp()
  ) trade_window
  CROSS JOIN LATERAL (
    SELECT
      count(*) FILTER (WHERE signature_sol > 0)::integer AS priced_buy_count,
      CASE
        WHEN coalesce(sum(signature_sol),0) > 0
          THEN max(signature_sol) / sum(signature_sol)
        ELSE 1::numeric
      END AS max_buy_share
    FROM (
      SELECT t.signature, max(t.sol_amount)::numeric AS signature_sol
      FROM sniper.token_trades t
      WHERE t.mint=f.mint
        AND t.side='buy'
        AND t.signature IS NOT NULL
        AND t.event_at >= first_trade.first_buy_at
        AND t.event_at <= first_trade.first_buy_at + interval '3 seconds'
        AND t.event_at <= pg_catalog.clock_timestamp()
      GROUP BY t.signature
    ) signature_buys
  ) concentration
  WHERE sniper.first_buy_only_active()
    AND coalesce((
      SELECT discovery_sources #>> '{new_launches,enabled}'
      FROM public.sniper_smart_money_source_settings
      WHERE singleton
    ), 'true')='true'
    AND l.is_mayhem IS NOT TRUE
    AND first_trade.first_buy_at IS NOT NULL
    AND pg_catalog.clock_timestamp() >= first_trade.first_buy_at
    AND pg_catalog.clock_timestamp() >= first_trade.first_buy_at + interval '3 seconds'
    AND concentration.priced_buy_count = trade_window.buy_count
    AND concentration.max_buy_share <= 0.50
    AND (
      (l.creator_buy_sol > 0 AND l.creator_buy_sol < 15.0)
      OR (
        l.creator_buy_sol IS NULL
        AND coalesce((
          SELECT sum(dev_signature_buys.signature_sol)
          FROM (
            SELECT t.signature, max(t.sol_amount)::numeric AS signature_sol
            FROM sniper.token_trades t
            WHERE t.mint=f.mint
              AND t.trader=l.creator
              AND t.side='buy'
              AND t.signature IS NOT NULL
              AND t.event_at >= first_trade.first_buy_at
              AND t.event_at <= first_trade.first_buy_at + interval '3 seconds'
              AND t.event_at <= pg_catalog.clock_timestamp()
            GROUP BY t.signature
          ) dev_signature_buys
        ), 0) < 15.0
      )
    )
    AND f.received_at BETWEEN now()-interval '25 seconds' AND now()+interval '5 seconds'
    AND f.event_at BETWEEN now()-interval '5 seconds' AND now()
    AND f.price_sol > 0
    AND EXISTS (
      SELECT 1
      FROM sniper.wallets w
      WHERE w.telegram_id=s.telegram_id
        AND w.status='active'
        AND w.custody_mode='managed'
        AND w.vault_secret_id IS NOT NULL
    )
    AND NOT EXISTS (
      SELECT 1
      FROM sniper.positions p
      WHERE p.telegram_id=s.telegram_id
        AND p.mint=f.mint
    )
    AND NOT EXISTS (
      SELECT 1
      FROM sniper.live_orders o
      WHERE o.telegram_id=s.telegram_id
        AND o.mint=f.mint
        AND o.side='buy'
    )
    AND (
      SELECT count(*)
      FROM sniper.positions p
      WHERE p.telegram_id=s.telegram_id
        AND p.status IN ('buy_pending','open','sell_pending')
    ) + (
      SELECT count(*)
      FROM sniper.live_orders o
      WHERE o.telegram_id=s.telegram_id
        AND o.side='buy'
        AND (
          o.status IN ('prepared','broadcasting','submitted','unknown')
          OR (
            o.status='confirmed'
            AND NOT EXISTS (
              SELECT 1 FROM sniper.live_order_fills ff WHERE ff.order_id=o.id
            )
          )
        )
    ) < s.max_open_positions
  ORDER BY f.event_at ASC, f.received_at ASC, f.mint ASC
  LIMIT 100;
$function$;
