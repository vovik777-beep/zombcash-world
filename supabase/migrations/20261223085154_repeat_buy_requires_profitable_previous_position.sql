-- Enforce repeat BUY only after the latest closed position is strictly profitable.

CREATE OR REPLACE FUNCTION public.sniper_repeat_buy_allowed(p_telegram_id bigint, p_mint text)
 RETURNS boolean
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  SELECT NOT EXISTS (
    SELECT 1
    FROM sniper.positions p
    WHERE p.telegram_id=p_telegram_id
      AND p.mint=p_mint
      AND p.status='closed'
      AND coalesce(p.net_pnl_sol,0) <= 0
      AND NOT EXISTS (
        SELECT 1
        FROM sniper.positions newer
        WHERE newer.telegram_id=p.telegram_id
          AND newer.mint=p.mint
          AND newer.status='closed'
          AND (
            coalesce(newer.closed_at,newer.updated_at,newer.opened_at,newer.created_at),
            newer.id
          ) > (
            coalesce(p.closed_at,p.updated_at,p.opened_at,p.created_at),
            p.id
          )
      )
  );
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
  AND public.sniper_repeat_buy_allowed(s.telegram_id,c.mint)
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

CREATE OR REPLACE FUNCTION public.sniper_live_dex_entry_candidates()
 RETURNS TABLE(telegram_id bigint, mint text, launch_at timestamp with time zone, entry_at timestamp with time zone, entry_price_sol numeric, entry_trader text, max_trade_sol numeric, max_slippage_bps integer)
 LANGUAGE sql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
WITH active_signals AS MATERIALIZED (
  SELECT d.*, CASE WHEN l.source='dexscreener' THEN 'trending'::text ELSE 'dex'::text END AS signal_lane, l.creator, l.event_at AS launch_event, l.is_mayhem
  FROM sniper.dex_signal_observations d
  LEFT JOIN sniper.launches l ON l.mint=d.mint
  WHERE d.observed_at BETWEEN pg_catalog.now()-interval '45 seconds' AND pg_catalog.now()
    AND d.liquidity_usd >= 2000
    AND d.volume_h1_usd >= 1500
    AND coalesce(d.buys_m5,0) >= 2
    AND coalesce(d.buys_m5,0) >= coalesce(d.sells_m5,0)
    AND d.change_m5_pct BETWEEN 0.3 AND 12
),
market AS MATERIALIZED (
  SELECT d.*, f.*,
    (SELECT t.market_cap_sol*sp.price_usd
       FROM sniper.token_trades t
       CROSS JOIN LATERAL (
         SELECT price_usd FROM sniper.sol_usd_price
         WHERE price_usd>0 ORDER BY updated_at DESC LIMIT 1
       ) sp
      WHERE t.mint=d.mint
        AND t.market_cap_sol>0
        AND t.event_at BETWEEN pg_catalog.now()-interval '30 seconds' AND pg_catalog.now()
      ORDER BY t.event_at DESC,t.id DESC LIMIT 1
    ) AS trade_market_cap_usd
  FROM active_signals d
  CROSS JOIN LATERAL (
    SELECT
      count(DISTINCT t.trader) FILTER (WHERE t.side='buy' AND t.trader IS DISTINCT FROM d.creator AND t.sol_amount>=0.001) AS buyers,
      count(*) FILTER (WHERE t.side='buy' AND t.trader IS DISTINCT FROM d.creator) AS buys,
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side='buy' AND t.trader IS DISTINCT FROM d.creator),0) AS buy_sol,
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side='sell'),0) AS sell_sol,
      coalesce(max(t.wallet_buy),0) AS top_buy,
      (array_agg(t.event_at ORDER BY t.event_at DESC,t.id DESC) FILTER (WHERE t.side='buy' AND t.trader IS DISTINCT FROM d.creator))[1] AS last_at,
            (array_agg(t.trader ORDER BY t.event_at DESC,t.id DESC) FILTER (WHERE t.side='buy' AND t.trader IS DISTINCT FROM d.creator))[1] AS last_trader,
      (array_agg(t.price_sol ORDER BY t.event_at DESC,t.id DESC) FILTER (WHERE t.side='buy' AND t.trader IS DISTINCT FROM d.creator))[1] AS last_price,
      min(t.event_at) FILTER (WHERE t.side='buy' AND t.trader IS DISTINCT FROM d.creator) AS first_buy_at,
      (array_agg(t.price_sol ORDER BY t.event_at,t.id) FILTER (WHERE t.side='buy' AND t.trader IS DISTINCT FROM d.creator))[1] AS initial_buy_price
    FROM (
      SELECT t.*,
        sum(t.sol_amount) FILTER (WHERE t.side='buy' AND t.trader IS DISTINCT FROM d.creator) OVER (PARTITION BY t.trader) AS wallet_buy
      FROM sniper.token_trades t
      WHERE t.mint=d.mint
        AND t.event_at BETWEEN pg_catalog.now()-interval '30 seconds' AND pg_catalog.now()
        AND t.received_at BETWEEN pg_catalog.now()-interval '35 seconds' AND pg_catalog.now()
        AND t.received_at-t.event_at BETWEEN interval '-2 seconds' AND interval '20 seconds'
        AND t.price_sol>0 AND t.sol_amount>0 AND t.token_amount>0 AND t.trader IS NOT NULL
    ) t
  ) f
  WHERE f.buyers>=2
    AND f.buy_sol>=greatest(0.02::numeric,1.5*f.sell_sol)
    AND f.top_buy<=0.65*f.buy_sol
    AND f.last_trader IS DISTINCT FROM d.creator
    AND f.last_at>=pg_catalog.now()-interval '10 seconds'
    AND f.initial_buy_price>0
    AND f.last_price BETWEEN f.initial_buy_price*1.005 AND f.initial_buy_price*1.12
    AND (d.signal_lane <> 'trending' OR (
      f.buy_sol >= 1.5*f.sell_sol
      AND f.last_price BETWEEN f.initial_buy_price*1.008 AND f.initial_buy_price*1.12
    ))
)
SELECT s.telegram_id,d.mint,coalesce(c.closed_at,d.launch_event,d.observed_at),
       d.last_at,d.last_price,d.last_trader,s.max_trade_sol,s.max_slippage_bps
FROM sniper.dex_live_settings opt
JOIN sniper.user_settings s ON s.telegram_id=opt.telegram_id
JOIN sniper.wallets w ON w.telegram_id=s.telegram_id
  AND w.status='active' AND w.custody_mode='managed' AND w.vault_secret_id IS NOT NULL
CROSS JOIN market d
LEFT JOIN LATERAL (
  SELECT max(p.closed_at) AS closed_at
  FROM sniper.positions p
  WHERE p.telegram_id=s.telegram_id AND p.mint=d.mint AND p.status='closed'
) c ON true
WHERE opt.enabled AND s.enabled AND s.live_armed AND s.mode='live'
  AND s.live_confirmed_at IS NOT NULL
  AND s.max_trade_sol>0 AND s.max_trade_sol<=opt.max_lot_sol
  AND d.buyers>=greatest(2,coalesce(s.min_buy_count,1))
  AND (NOT s.exclude_mayhem OR d.is_mayhem IS NOT TRUE)
  AND (NOT s.require_socials OR EXISTS (
    SELECT 1 FROM sniper.token_social_status ss WHERE ss.mint=d.mint AND ss.has_socials IS TRUE
  ))
  AND NOT (s.creator_policy='first' AND (
    d.creator IS NULL OR (SELECT count(*) FROM sniper.launches h WHERE h.creator=d.creator)>1
  ))
  AND NOT (s.creator_policy='repeat' AND (
    d.creator IS NULL OR (SELECT count(*) FROM sniper.launches h WHERE h.creator=d.creator)<=1
  ))
  AND (c.closed_at IS NULL OR (opt.allow_reentry AND d.first_buy_at>c.closed_at))
  AND public.sniper_repeat_buy_allowed(s.telegram_id,d.mint)
  AND NOT EXISTS (
    SELECT 1 FROM (
      SELECT p.net_pnl_sol,p.closed_at FROM sniper.positions p
      WHERE p.telegram_id=s.telegram_id AND p.mint=d.mint AND p.status='closed' AND p.closed_at IS NOT NULL
      ORDER BY p.closed_at DESC,p.id DESC LIMIT 2
    ) recent
    HAVING count(*)=2 AND bool_and(coalesce(recent.net_pnl_sol,0)<0)
      AND max(recent.closed_at)>pg_catalog.now()-interval '5 minutes'
  )
  AND NOT EXISTS (
    SELECT 1 FROM sniper.positions p
    WHERE p.telegram_id=s.telegram_id AND p.mint=d.mint
      AND p.status IN ('buy_pending','open','sell_pending','parked')
  )
  AND NOT EXISTS (
    SELECT 1 FROM sniper.live_orders o
    WHERE o.telegram_id=s.telegram_id AND o.mint=d.mint AND o.side='buy'
      AND (o.status IN ('prepared','broadcasting','submitted','unknown')
        OR (o.status='confirmed' AND NOT EXISTS (
          SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
        )))
  )
  AND NOT EXISTS (
    SELECT 1 FROM sniper.dex_entry_orders r
    WHERE r.telegram_id=s.telegram_id AND r.mint=d.mint
      AND r.cycle_at=coalesce(c.closed_at,'epoch'::timestamptz)
  )
  AND (
    (SELECT count(*) FROM sniper.positions p
     WHERE p.telegram_id=s.telegram_id AND p.status IN ('buy_pending','open','sell_pending'))
    +
    (SELECT count(*) FROM sniper.live_orders o
     WHERE o.telegram_id=s.telegram_id AND o.side='buy'
       AND (o.status IN ('prepared','broadcasting','submitted','unknown')
         OR (o.status='confirmed' AND NOT EXISTS (
           SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
         ))))
  )<s.max_open_positions
ORDER BY CASE WHEN coalesce(d.market_cap_usd,d.trade_market_cap_usd) BETWEEN 100000 AND 150000 THEN 0 ELSE 1 END,
         d.last_at DESC,d.buy_sol-d.sell_sol DESC,d.mint
LIMIT 50;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_live_smart_money_entry_candidates()
 RETURNS TABLE(telegram_id bigint, mint text, launch_at timestamp with time zone, entry_at timestamp with time zone, entry_price_sol numeric, entry_trader text, max_trade_sol numeric, max_slippage_bps integer)
 LANGUAGE sql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
with source_gate as materialized (
  select coalesce((select s.enabled from public.sniper_smart_money_source_settings s where s.singleton is true limit 1), false) as enabled
),
eligible_discovery as materialized (
  select dc.* from public.sniper_discovery_candidates dc
  where dc.shadow_eligible is true and dc.status = 'shadow_eligible'
    and dc.last_seen_at >= pg_catalog.now() - interval '10 minutes'
    and dc.liquidity_usd >= 5000 and dc.volume_h1_usd >= 3000
    and dc.buys_m5 >= 4 -- TODO: independent_buyers_5m gate temporarily disabled; review after observation
    and dc.buys_m5 > dc.sells_m5
    -- TEMP DISABLED: buy_sol_5m gate; TODO review after practical observation.
    and dc.max_buyer_share_5m <= 0.65
    and dc.change_m5_pct > 0 and dc.change_m5_pct <= 25
),
recent_wallet_buys as materialized (
  select distinct on (t.mint) t.mint,t.event_at,t.received_at,t.price_sol,t.trader
  from sniper.token_trades t
  join public.sniper_smart_money_wallet_scores ws
    on ws.wallet=t.trader and ws.qualified is true
   and ws.updated_at >= pg_catalog.now() - interval '10 minutes'
  join eligible_discovery dc on dc.mint=t.mint
  cross join source_gate sg
  where sg.enabled is true and t.side='buy' and t.trader <> 'BwWK17cbHxwWBKZkUYvzxLcNQ1YVyaFezduWbtm2de6s'
    and t.price_sol>0 and t.sol_amount>0 and t.token_amount>0 and t.trader is not null
    and t.event_at between pg_catalog.now()-interval '15 seconds' and pg_catalog.now()+interval '5 seconds'
    and t.received_at between pg_catalog.now()-interval '15 seconds' and pg_catalog.now()+interval '5 seconds'
    and t.received_at-t.event_at between interval '-2 seconds' and interval '15 seconds'
  order by t.mint,t.event_at desc,t.id desc
)
select s.telegram_id,b.mint,coalesce(c.closed_at,l.event_at,dc.first_seen_at,b.event_at),
       b.event_at,b.price_sol,b.trader,s.max_trade_sol,s.max_slippage_bps
from recent_wallet_buys b
join eligible_discovery dc on dc.mint=b.mint
join sniper.user_settings s on s.mode='live' and s.enabled is true
  and s.live_armed is true and s.live_confirmed_at is not null and s.max_trade_sol>0
join sniper.dex_live_settings opt on opt.telegram_id=s.telegram_id
  and opt.enabled is true and s.max_trade_sol<=opt.max_lot_sol
join sniper.wallets w on w.telegram_id=s.telegram_id and w.status='active'
  and w.custody_mode='managed' and w.vault_secret_id is not null
left join sniper.launches l on l.mint=b.mint
left join lateral (
  select max(p.closed_at) as closed_at from sniper.positions p
  where p.telegram_id=s.telegram_id and p.mint=b.mint and p.status='closed'
) c on true
where (not s.exclude_mayhem or l.is_mayhem is not true)
  and (not s.require_socials or exists(select 1 from sniper.token_social_status ss where ss.mint=b.mint and ss.has_socials is true))
  and not (s.creator_policy='first' and (l.creator is null or (select count(*) from sniper.launches h where h.creator=l.creator)>1))
  and not (s.creator_policy='repeat' and (l.creator is null or (select count(*) from sniper.launches h where h.creator=l.creator)<=1))
  and (c.closed_at is null or (opt.allow_reentry is true and b.event_at>c.closed_at))
  and public.sniper_repeat_buy_allowed(s.telegram_id,b.mint)
  and not exists (
    select 1 from (
      select p.net_pnl_sol,p.closed_at from sniper.positions p
      where p.telegram_id=s.telegram_id and p.mint=b.mint and p.status='closed' and p.closed_at is not null
      order by p.closed_at desc,p.id desc limit 2
    ) recent
    having count(*)=2 and bool_and(coalesce(recent.net_pnl_sol,0)<0)
      and max(recent.closed_at)>pg_catalog.now()-interval '5 minutes'
  )
  and not exists (
    select 1 from sniper.positions p where p.telegram_id=s.telegram_id and p.mint=b.mint
      and p.status in ('buy_pending','open','sell_pending','parked')
  )
  and not exists (
    select 1 from sniper.live_orders o where o.telegram_id=s.telegram_id and o.mint=b.mint and o.side='buy'
      and (o.status in ('prepared','broadcasting','submitted','unknown')
        or (o.status='confirmed' and not exists(select 1 from sniper.live_order_fills f where f.order_id=o.id)))
  )
  and not exists (
    select 1 from sniper.dex_entry_orders r where r.telegram_id=s.telegram_id and r.mint=b.mint
      and r.cycle_at=coalesce(c.closed_at,'epoch'::timestamptz)
  )
  and (
    (select count(*) from sniper.positions p where p.telegram_id=s.telegram_id and p.status in ('buy_pending','open','sell_pending'))
    +
    (select count(*) from sniper.live_orders o where o.telegram_id=s.telegram_id and o.side='buy'
      and (o.status in ('prepared','broadcasting','submitted','unknown')
        or (o.status='confirmed' and not exists(select 1 from sniper.live_order_fills f where f.order_id=o.id))))
  ) < s.max_open_positions
order by b.event_at desc,dc.shadow_score desc nulls last,b.mint
limit 50;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_live_order_prepare(p_telegram_id bigint, p_client_order_id uuid, p_mint text, p_side text, p_amount numeric, p_amount_unit text)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE
  v_settings sniper.user_settings%rowtype;
  v_order sniper.live_orders%rowtype;
  v_wallet_id uuid;
  v_open_count integer;
  v_pending_buys integer;
  v_daily_loss numeric;
  v_available_tokens numeric;
  v_market_now timestamptz;
  v_latest_side text;
  v_latest_trader text;
  v_creator text;
  v_buy_sol numeric;
  v_sell_sol numeric;
BEGIN
  IF p_telegram_id IS NULL OR p_client_order_id IS NULL
     OR p_mint IS NULL OR pg_catalog.length(p_mint) NOT BETWEEN 32 AND 44
     OR p_mint !~ '^[1-9A-HJ-NP-Za-km-z]+$'
     OR p_side IS NULL OR p_side NOT IN ('buy','sell')
     OR p_amount IS NULL OR p_amount <= 0 OR p_amount >= 1000000000
     OR p_amount_unit IS NULL
     OR (p_side='buy' AND p_amount_unit<>'sol')
     OR (p_side='sell' AND p_amount_unit<>'token') THEN
    RAISE EXCEPTION 'invalid_live_order_request';
  END IF;
  SELECT * INTO v_settings FROM sniper.user_settings WHERE telegram_id=p_telegram_id FOR UPDATE;
  IF NOT FOUND OR NOT v_settings.enabled OR v_settings.mode<>'live'
     OR (p_side='buy' AND (NOT v_settings.live_armed OR v_settings.live_confirmed_at IS NULL)) THEN
    RAISE EXCEPTION 'live_trading_not_armed';
  END IF;
  SELECT id INTO v_wallet_id FROM sniper.wallets
   WHERE telegram_id=p_telegram_id AND status='active'
     AND custody_mode='managed' AND vault_secret_id IS NOT NULL
   ORDER BY created_at DESC LIMIT 1 FOR UPDATE;
  IF v_wallet_id IS NULL THEN RAISE EXCEPTION 'active_managed_wallet_required'; END IF;
  SELECT * INTO v_order FROM sniper.live_orders WHERE client_order_id=p_client_order_id;
  IF FOUND THEN
    IF v_order.telegram_id<>p_telegram_id OR v_order.mint<>p_mint
       OR v_order.side<>p_side OR v_order.amount<>p_amount OR v_order.amount_unit<>p_amount_unit THEN
      RAISE EXCEPTION 'live_order_idempotency_conflict';
    END IF;
    RETURN pg_catalog.jsonb_build_object(
      'orderId',v_order.id,'clientOrderId',v_order.client_order_id,'mint',v_order.mint,
      'side',v_order.side,'amount',v_order.amount,'amountUnit',v_order.amount_unit,
      'status',v_order.status,'signature',v_order.signature,'createdAt',v_order.created_at
    );
  END IF;
  IF p_side='buy' THEN
    IF p_amount>v_settings.max_trade_sol THEN RAISE EXCEPTION 'live_order_exceeds_max_trade'; END IF;
    SELECT count(*)::integer INTO v_open_count FROM sniper.positions p
     WHERE p.telegram_id=p_telegram_id AND p.wallet_id=v_wallet_id
       AND p.status IN ('buy_pending','open','sell_pending');
    SELECT count(*)::integer INTO v_pending_buys FROM sniper.live_orders o
     WHERE o.telegram_id=p_telegram_id AND o.side='buy'
       AND (o.status IN ('prepared','broadcasting','submitted','unknown')
         OR (o.status='confirmed' AND NOT EXISTS (
           SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
         )));
    IF coalesce(v_open_count,0)+coalesce(v_pending_buys,0)>=v_settings.max_open_positions THEN
      RAISE EXCEPTION 'live_max_open_positions_reached';
    END IF;
    IF EXISTS(SELECT 1 FROM sniper.positions p WHERE p.telegram_id=p_telegram_id
      AND p.wallet_id=v_wallet_id AND p.mint=p_mint
      AND p.status IN ('buy_pending','open','sell_pending','parked')) THEN
      RAISE EXCEPTION 'live_position_already_open';
    END IF;
    IF EXISTS(
      SELECT 1 FROM sniper.live_orders o
      WHERE o.telegram_id=p_telegram_id AND o.mint=p_mint AND o.side='buy'
        AND (
          o.status IN ('prepared','broadcasting','submitted','unknown')
          OR (o.status='confirmed' AND NOT EXISTS (
            SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
          ))
        )
    ) THEN
      RAISE EXCEPTION 'live_buy_already_pending_or_unreconciled';
    END IF;
    IF NOT public.sniper_repeat_buy_allowed(p_telegram_id,p_mint) THEN
      RAISE EXCEPTION 'repeat_buy_not_allowed_after_loss_or_unknown';
    END IF;
    SELECT coalesce(sum(p.net_pnl_sol) FILTER(WHERE p.net_pnl_sol<0),0) INTO v_daily_loss
      FROM sniper.positions p WHERE p.telegram_id=p_telegram_id AND p.status='closed'
       AND p.closed_at>=pg_catalog.date_trunc('day',pg_catalog.now());
    IF v_settings.max_daily_loss_sol>0 AND abs(least(0,coalesce(v_daily_loss,0)))>=v_settings.max_daily_loss_sol THEN
      RAISE EXCEPTION 'live_daily_loss_limit_reached';
    END IF;

    IF pg_catalog.current_setting('app.sniper_boost_listing_authorized', true) IS DISTINCT FROM 'on' THEN
    -- No extra RPC or intentional wait: check the same live market gate at
    -- order preparation, after locks and risk checks. Do not reuse a stale
    -- candidate if the last market event has changed to a SELL.
    IF sniper.first_buy_only_active() AND pg_catalog.current_setting('app.sniper_first_buy_dex_route',true) IS DISTINCT FROM 'on' THEN
 IF NOT EXISTS (SELECT 1 FROM sniper.first_launch_buy_candidates() c WHERE c.telegram_id=p_telegram_id AND c.mint=p_mint AND c.max_trade_sol=p_amount) THEN RAISE EXCEPTION 'first_launch_buy_signal_stale_or_unavailable'; END IF;
 ELSE v_market_now := pg_catalog.clock_timestamp();
    SELECT l.creator INTO v_creator FROM sniper.launches l WHERE l.mint=p_mint;
    IF NOT FOUND THEN RAISE EXCEPTION 'live_entry_signal_stale_or_reversed'; END IF;
    -- The last independent BUY is the entry reference. A later SELL must not
    -- erase a still-fresh BUY; sell pressure is evaluated separately below.
    SELECT
      (array_agg(t.side ORDER BY t.event_at DESC,t.id DESC)
        FILTER (WHERE t.side='buy'
          AND (v_creator IS NULL OR t.trader IS DISTINCT FROM v_creator)))[1],
      (array_agg(t.trader ORDER BY t.event_at DESC,t.id DESC)
        FILTER (WHERE t.side='buy'
          AND (v_creator IS NULL OR t.trader IS DISTINCT FROM v_creator)))[1],
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side='buy'
        AND (v_creator IS NULL OR t.trader IS DISTINCT FROM v_creator)),0),
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side='sell'),0)
    INTO v_latest_side,v_latest_trader,v_buy_sol,v_sell_sol
    FROM sniper.token_trades t
    WHERE t.mint=p_mint
      AND t.event_at BETWEEN v_market_now-interval '5 seconds' AND v_market_now
      AND t.received_at BETWEEN v_market_now-interval '5 seconds' AND v_market_now+interval '5 seconds'
      AND t.price_sol>0 AND t.sol_amount>0 AND t.token_amount>0;
    IF v_latest_side IS DISTINCT FROM 'buy' OR v_latest_trader IS NULL
       OR (v_creator IS NOT NULL AND v_latest_trader=v_creator) THEN
      RAISE EXCEPTION 'live_entry_signal_stale_or_reversed';
    END IF;
    IF v_sell_sol>=0.20 AND v_sell_sol>=1.5*greatest(v_buy_sol,0.001) THEN
      RAISE EXCEPTION 'live_entry_sell_pressure';
    END IF;
 END IF;
    END IF;
  ELSE
    PERFORM 1 FROM sniper.positions p WHERE p.telegram_id=p_telegram_id
      AND p.wallet_id=v_wallet_id AND p.mint=p_mint AND p.status IN ('open','parked') FOR UPDATE;
    SELECT coalesce(sum(p.quantity),0) INTO v_available_tokens FROM sniper.positions p
     WHERE p.telegram_id=p_telegram_id AND p.wallet_id=v_wallet_id
       AND p.mint=p_mint AND p.status IN ('open','parked');
    IF coalesce(v_available_tokens,0)<=0 THEN RAISE EXCEPTION 'live_position_not_open'; END IF;
    IF p_amount>v_available_tokens THEN RAISE EXCEPTION 'live_sell_exceeds_available_quantity'; END IF;
    IF EXISTS(SELECT 1 FROM sniper.live_orders o WHERE o.telegram_id=p_telegram_id
      AND o.wallet_id=v_wallet_id AND o.mint=p_mint AND o.side='sell'
      AND o.status IN ('prepared','broadcasting','submitted','unknown'))
      OR EXISTS(SELECT 1 FROM sniper.live_orders o
      WHERE o.telegram_id=p_telegram_id AND o.wallet_id=v_wallet_id
      AND o.mint=p_mint AND o.side='sell' AND o.status='confirmed'
      AND NOT EXISTS(SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id)) THEN
      RAISE EXCEPTION 'live_sell_already_pending';
    END IF;
  END IF;
  INSERT INTO sniper.live_orders(telegram_id,client_order_id,mint,side,amount,amount_unit,wallet_id)
  VALUES(p_telegram_id,p_client_order_id,p_mint,p_side,p_amount,p_amount_unit,v_wallet_id)
  RETURNING * INTO v_order;
  RETURN pg_catalog.jsonb_build_object(
    'orderId',v_order.id,'clientOrderId',v_order.client_order_id,'mint',v_order.mint,
    'side',v_order.side,'amount',v_order.amount,'amountUnit',v_order.amount_unit,
    'status',v_order.status,'signature',v_order.signature,'createdAt',v_order.created_at
  );
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_repeat_buy_allowed(bigint,text) FROM PUBLIC;

GRANT EXECUTE ON FUNCTION public.sniper_repeat_buy_allowed(bigint,text) TO service_role;