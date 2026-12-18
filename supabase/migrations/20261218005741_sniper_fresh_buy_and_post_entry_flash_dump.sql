SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '15s';
CREATE OR REPLACE FUNCTION public.sniper_live_entry_candidates()
 RETURNS TABLE(telegram_id bigint, mint text, launch_at timestamp with time zone, entry_at timestamp with time zone, entry_price_sol numeric, entry_trader text, max_trade_sol numeric, max_slippage_bps integer)
 LANGUAGE sql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
WITH fresh_mints AS MATERIALIZED (
  SELECT DISTINCT t.mint FROM sniper.token_trades t
  WHERE t.received_at >= pg_catalog.now()-interval '25 seconds'
    AND t.received_at <= pg_catalog.now()+interval '5 seconds'
    AND t.event_at >= pg_catalog.now()-interval '25 seconds'
    AND t.event_at <= pg_catalog.now()+interval '5 seconds'
    AND t.received_at-t.event_at <= interval '25 seconds'
),
eligible AS (
  SELECT
    s.telegram_id, s.max_trade_sol, s.max_slippage_bps,
    s.min_buy_count, s.buy_window_seconds,
    s.exclude_mayhem, s.require_socials, s.creator_policy,
    l.mint, l.creator, l.event_at AS launch_at
  FROM sniper.user_settings s
  JOIN sniper.wallets w
    ON w.telegram_id=s.telegram_id
   AND w.status='active'
   AND w.custody_mode='managed'
   AND w.vault_secret_id IS NOT NULL
  JOIN fresh_mints fm ON TRUE
  JOIN sniper.launches l ON l.mint=fm.mint
  WHERE s.mode='live'
    AND s.enabled IS TRUE
    AND s.live_armed IS TRUE
    AND s.live_confirmed_at IS NOT NULL
    AND (NOT s.exclude_mayhem OR l.is_mayhem IS NOT TRUE)
    AND (NOT s.require_socials OR EXISTS (
      SELECT 1 FROM sniper.token_social_status ss
      WHERE ss.mint=l.mint AND ss.has_socials IS TRUE
    ))
    AND NOT EXISTS (
      SELECT 1 FROM sniper.positions p
      WHERE p.telegram_id=s.telegram_id AND p.mint=l.mint
    )
    AND NOT EXISTS (
      SELECT 1 FROM sniper.live_orders o
      WHERE o.telegram_id=s.telegram_id AND o.mint=l.mint AND o.side='buy'
    )
    AND (
      (SELECT count(*) FROM sniper.positions p
       WHERE p.telegram_id=s.telegram_id
         AND p.status IN ('buy_pending','open','sell_pending'))
      +
      (SELECT count(*) FROM sniper.live_orders o
       WHERE o.telegram_id=s.telegram_id AND o.side='buy'
         AND (o.status IN ('prepared','broadcasting','submitted','unknown')
           OR (o.status='confirmed' AND NOT EXISTS (
             SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
           )))
      )
    ) < s.max_open_positions
    AND NOT (s.creator_policy='first' AND l.creator IS NOT NULL
      AND (SELECT count(*) FROM sniper.launches h WHERE h.creator=l.creator)>1)
    AND NOT (s.creator_policy='repeat' AND (l.creator IS NULL
      OR (SELECT count(*) FROM sniper.launches h WHERE h.creator=l.creator)<=1))
),
early_base AS (
  SELECT e.*, fb.event_at AS first_buy_at, fb.received_at AS first_buy_received_at,
         fb.price_sol AS first_buy_price, fb.trader AS first_buy_trader
  FROM eligible e
  CROSS JOIN LATERAL (
    SELECT t.event_at,t.received_at,t.price_sol,t.trader
    FROM sniper.token_trades t
    WHERE t.mint=e.mint AND t.side='buy'
      AND t.price_sol>0 AND t.sol_amount>0 AND t.token_amount>0
      AND t.trader IS NOT NULL
      AND (e.creator IS NULL OR t.trader IS DISTINCT FROM e.creator)
    ORDER BY t.event_at,t.id
    LIMIT 1
  ) fb
  WHERE fb.event_at BETWEEN pg_catalog.now()-interval '25 seconds'
                        AND pg_catalog.now()
    AND fb.received_at>=pg_catalog.now()-interval '25 seconds'
    AND fb.received_at<=pg_catalog.now()+interval '5 seconds'
    AND fb.received_at-fb.event_at<=interval '25 seconds'
),
early_signal AS (
  SELECT
    e.telegram_id,e.mint,e.launch_at,
    sig.entry_at,sig.entry_price,sig.entry_trader,
    e.max_trade_sol,e.max_slippage_bps,e.first_buy_at
  FROM early_base e
  CROSS JOIN LATERAL (
    SELECT
      (array_agg(t.event_at ORDER BY t.event_at DESC,t.id DESC))[1] AS entry_at,
      (array_agg(t.price_sol ORDER BY t.event_at DESC,t.id DESC))[1] AS entry_price,
      (array_agg(t.trader ORDER BY t.event_at DESC,t.id DESC))[1] AS entry_trader,
      count(DISTINCT t.trader) FILTER (WHERE t.side='buy' AND t.trader IS NOT NULL
        AND t.price_sol>0 AND t.sol_amount>=0.001
        AND (e.creator IS NULL OR t.trader IS DISTINCT FROM e.creator)) AS buyers,
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side='buy'
        AND (e.creator IS NULL OR t.trader IS DISTINCT FROM e.creator)),0) AS buy_sol,
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side='sell'),0) AS sell_sol,
      max(t.event_at) AS latest_event,
      (array_agg(t.side ORDER BY t.event_at DESC,t.id DESC))[1] AS latest_side,
      coalesce(max(per_buyer.buy_sol) FILTER (WHERE e.creator IS NULL OR t.trader IS DISTINCT FROM e.creator),0) AS top_buyer_sol
    FROM sniper.token_trades t
    LEFT JOIN LATERAL (
      SELECT sum(x.sol_amount) AS buy_sol
      FROM sniper.token_trades x
      WHERE x.mint=e.mint AND x.side='buy' AND x.trader=t.trader
        AND x.event_at>=e.first_buy_at
        AND x.event_at<=e.first_buy_at+pg_catalog.make_interval(secs=>greatest(5,coalesce(e.buy_window_seconds,15)))
        AND x.received_at>=pg_catalog.now()-interval '25 seconds'
        AND x.received_at<=pg_catalog.now()+interval '5 seconds'
    ) per_buyer ON t.side='buy' AND t.trader IS NOT NULL
    WHERE t.mint=e.mint
      AND t.event_at>=e.first_buy_at
      AND t.event_at<=e.first_buy_at+pg_catalog.make_interval(secs=>greatest(5,coalesce(e.buy_window_seconds,15)))
      AND t.event_at<=pg_catalog.now()+interval '5 seconds'
      AND t.received_at>=pg_catalog.now()-interval '25 seconds'
      AND t.received_at<=pg_catalog.now()+interval '5 seconds'
      AND t.received_at-t.event_at<=interval '25 seconds'
      AND (t.side='sell' OR e.creator IS NULL OR t.trader IS DISTINCT FROM e.creator)
  ) sig
  WHERE sig.buyers>=greatest(3,coalesce(e.min_buy_count,3))
    AND sig.buy_sol>=greatest(0.01::numeric,2*sig.sell_sol)
    AND sig.top_buyer_sol<=0.60*sig.buy_sol
    AND sig.latest_side='buy'
    AND sig.entry_price>0
),
momentum_base AS (
  SELECT e.*,
    stats.buyers,stats.buy_sol,stats.sell_sol,stats.top_buyer_sol,
    stats.latest_side,stats.entry_at,stats.entry_price,stats.entry_trader,
    stats.baseline_price
  FROM early_base e
  CROSS JOIN LATERAL (
    SELECT
      count(DISTINCT t.trader) FILTER (WHERE t.side='buy' AND t.trader IS NOT NULL
        AND t.price_sol>0 AND t.sol_amount>=0.001
        AND (e.creator IS NULL OR t.trader IS DISTINCT FROM e.creator)) AS buyers,
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side='buy'
        AND (e.creator IS NULL OR t.trader IS DISTINCT FROM e.creator)),0) AS buy_sol,
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side='sell'),0) AS sell_sol,
      coalesce(max(concentration.buy_sol) FILTER (WHERE e.creator IS NULL OR t.trader IS DISTINCT FROM e.creator),0) AS top_buyer_sol,
      (array_agg(t.side ORDER BY t.event_at DESC,t.id DESC))[1] AS latest_side,
      (array_agg(t.event_at ORDER BY t.event_at DESC,t.id DESC))[1] AS entry_at,
      (array_agg(t.price_sol ORDER BY t.event_at DESC,t.id DESC))[1] AS entry_price,
      (array_agg(t.trader ORDER BY t.event_at DESC,t.id DESC))[1] AS entry_trader,
      (array_agg(t.price_sol ORDER BY t.event_at,t.id)
        FILTER (WHERE t.side='buy' AND t.price_sol>0
          AND (e.creator IS NULL OR t.trader IS DISTINCT FROM e.creator)))[1] AS baseline_price
    FROM sniper.token_trades t
    LEFT JOIN LATERAL (
      SELECT sum(x.sol_amount) AS buy_sol
      FROM sniper.token_trades x
      WHERE x.mint=e.mint AND x.side='buy' AND x.trader=t.trader
        AND x.event_at>=e.first_buy_at
        AND x.received_at>=pg_catalog.now()-interval '25 seconds'
        AND x.received_at<=pg_catalog.now()+interval '5 seconds'
        AND x.received_at-x.event_at<=interval '25 seconds'
    ) concentration ON t.side='buy' AND t.trader IS NOT NULL
    WHERE t.mint=e.mint
      AND t.event_at>=e.first_buy_at
      AND t.event_at<=pg_catalog.now()+interval '5 seconds'
      AND t.received_at>=pg_catalog.now()-interval '25 seconds'
      AND t.received_at<=pg_catalog.now()+interval '5 seconds'
      AND t.received_at-t.event_at<=interval '25 seconds'
  ) stats
),
momentum_signal AS (
  SELECT
    m.telegram_id,m.mint,m.launch_at,m.entry_at,
    m.entry_price,m.entry_trader,m.max_trade_sol,m.max_slippage_bps,m.first_buy_at
  FROM momentum_base m
  WHERE m.buyers>=greatest(3,coalesce(m.min_buy_count,3))
    AND m.buy_sol>=greatest(0.03::numeric,1.5*m.sell_sol)
    AND m.top_buyer_sol<=0.70*m.buy_sol
    AND m.latest_side='buy'
    AND m.baseline_price>0
    AND m.entry_price BETWEEN m.baseline_price*1.02 AND m.baseline_price*1.40
),
qualified AS (
  SELECT * FROM early_signal
  UNION ALL
  SELECT m.* FROM momentum_signal m
  WHERE NOT EXISTS (
    SELECT 1 FROM early_signal e
    WHERE e.telegram_id=m.telegram_id AND e.mint=m.mint
  )
)
-- The first independent purchase still defines a 25-second eligibility window.
-- At dispatch, require an actually recent, independent BUY and reject a material
-- selling wave already in progress. Never carry the last BUY from a completed
-- first-minute aggregation past a newer SELL or a quiet market.
SELECT q.telegram_id,q.mint,q.launch_at,live.entry_at,live.entry_price,
       live.entry_trader,q.max_trade_sol,q.max_slippage_bps
FROM qualified q
JOIN sniper.launches current_launch ON current_launch.mint=q.mint
CROSS JOIN LATERAL (
  SELECT
    (array_agg(t.event_at ORDER BY t.event_at DESC,t.id DESC))[1] entry_at,
    (array_agg(t.price_sol ORDER BY t.event_at DESC,t.id DESC))[1] entry_price,
    (array_agg(t.trader ORDER BY t.event_at DESC,t.id DESC))[1] entry_trader,
    (array_agg(t.side ORDER BY t.event_at DESC,t.id DESC))[1] latest_side,
    coalesce(sum(t.sol_amount) FILTER (WHERE t.side='buy'
      AND (current_launch.creator IS NULL OR t.trader IS DISTINCT FROM current_launch.creator)),0) buy_sol,
    coalesce(sum(t.sol_amount) FILTER (WHERE t.side='sell'),0) sell_sol
  FROM sniper.token_trades t
  WHERE t.mint=q.mint
    AND t.event_at>=greatest(q.first_buy_at,pg_catalog.now()-interval '5 seconds')
    AND t.event_at<=pg_catalog.now()
    AND t.received_at>=pg_catalog.now()-interval '5 seconds'
    AND t.received_at<=pg_catalog.now()+interval '5 seconds'
    AND t.price_sol>0 AND t.sol_amount>0 AND t.token_amount>0
) live
WHERE live.latest_side='buy'
  AND live.entry_trader IS NOT NULL
  AND (current_launch.creator IS NULL OR live.entry_trader IS DISTINCT FROM current_launch.creator)
  AND NOT (live.sell_sol>=0.20 AND live.sell_sol>=1.5*greatest(live.buy_sol,0.001))
ORDER BY q.first_buy_at DESC, live.entry_at DESC, q.mint ASC
LIMIT 100;
$function$
;
CREATE OR REPLACE FUNCTION public.sniper_live_flash_dump_mints()
 RETURNS TABLE(mint text)
 LANGUAGE sql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
  SELECT DISTINCT p.mint
    FROM sniper.positions p
    LEFT JOIN sniper.launches l ON l.mint=p.mint
   WHERE p.status='open' AND p.quantity>0
     AND (
       -- A creator disposing of a material amount shortly after entry is an
       -- immediate risk signal even before the sampled price marks catch up.
       EXISTS (
         SELECT 1 FROM sniper.token_trades t
          WHERE t.mint=p.mint AND t.side='sell'
            AND l.creator IS NOT NULL AND t.trader=l.creator
            AND t.sol_amount>=0.25
            AND t.event_at>=greatest(coalesce(p.opened_at,pg_catalog.now()-interval '20 seconds'),pg_catalog.now()-interval '20 seconds')
            AND t.event_at<=pg_catalog.now()
            AND t.received_at>=pg_catalog.now()-interval '20 seconds'
       )
       OR
       -- Broad dump: only post-entry sells materially exceed post-entry buys.
       -- Earlier sell pressure belongs to entry qualification, not an exit signal.
       EXISTS (
         SELECT 1
           FROM (
             SELECT coalesce(sum(t.sol_amount) FILTER (WHERE t.side='sell'),0) sell_sol,
                    coalesce(sum(t.sol_amount) FILTER (WHERE t.side='buy'),0) buy_sol
               FROM sniper.token_trades t
              WHERE t.mint=p.mint
                AND t.event_at>=greatest(coalesce(p.opened_at,pg_catalog.now()-interval '15 seconds'),pg_catalog.now()-interval '15 seconds')
                AND t.event_at<=pg_catalog.now()
                AND t.received_at>=pg_catalog.now()-interval '20 seconds'
           ) flow
          WHERE flow.sell_sol>=0.20
            AND flow.sell_sol>=1.5*greatest(flow.buy_sol,0.001)
       )
       OR
       -- Existing fast mark-based drawdown guard, anchored after entry.
       EXISTS (
         SELECT 1
           FROM LATERAL (
             SELECT m.price_sol
               FROM sniper.paper_price_marks m
              WHERE m.mint=p.mint AND m.price_sol>0
                AND m.observed_at>=greatest(coalesce(p.opened_at,pg_catalog.now()-interval '15 seconds'),pg_catalog.now()-interval '15 seconds')
                AND m.observed_at<=pg_catalog.now()
              ORDER BY m.observed_at DESC LIMIT 1
           ) current_mark
          WHERE current_mark.price_sol <= (
            SELECT max(m.price_sol)*0.90
              FROM sniper.paper_price_marks m
             WHERE m.mint=p.mint AND m.price_sol>0
               AND m.observed_at>=greatest(coalesce(p.opened_at,pg_catalog.now()-interval '15 seconds'),pg_catalog.now()-interval '15 seconds')
               AND m.observed_at<=pg_catalog.now()
          )
       )
     );
$function$
;
