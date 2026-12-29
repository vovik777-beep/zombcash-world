-- Read-only First Launch candidate funnel. Bounded to the newest 32 signals by default.
-- Mirrors the live candidate admission predicates without changing BUY eligibility.
CREATE OR REPLACE FUNCTION public.sniper_first_launch_candidate_diagnostics(p_limit integer DEFAULT 32)
RETURNS jsonb
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path TO ''
AS $function$
WITH recent_signals AS MATERIALIZED (
  SELECT f.*, l.is_mayhem, l.creator_buy_sol, l.source AS registered_launch_source
  FROM sniper.first_launch_buys f
  JOIN sniper.launches l ON l.mint=f.mint AND l.creator=f.creator
  WHERE f.received_at >= pg_catalog.clock_timestamp()-interval '30 seconds'
  ORDER BY f.received_at DESC, f.event_at DESC
  LIMIT greatest(1,least(coalesce(p_limit,32),32))
),
eligible_users AS MATERIALIZED (
  SELECT s.telegram_id,s.max_open_positions
  FROM sniper.user_settings s
  WHERE s.enabled IS TRUE AND s.mode='live' AND s.live_armed IS TRUE
    AND s.live_confirmed_at IS NOT NULL
),
signal_rows AS (
  SELECT
    f.mint,s.telegram_id,f.event_at,f.received_at,f.price_sol,f.trader,
    f.creator,f.is_mayhem,f.creator_buy_sol,f.registered_launch_source,
    s.max_open_positions,
    sniper.first_buy_only_active() AS first_buy_only_active,
    (f.event_at BETWEEN pg_catalog.clock_timestamp()-interval '10 seconds'
                    AND pg_catalog.clock_timestamp()+interval '5 seconds') AS event_fresh,
    (f.received_at BETWEEN pg_catalog.clock_timestamp()-interval '20 seconds'
                       AND pg_catalog.clock_timestamp()+interval '5 seconds') AS received_fresh,
    (f.is_mayhem IS NOT TRUE) AS non_mayhem,
    (coalesce((SELECT discovery_sources #>> '{new_launches,enabled}'
               FROM public.sniper_smart_money_source_settings WHERE singleton),'true')='true') AS source_branch_enabled,
    ft.first_buy_at,
    tw.buy_count,
    conc.priced_buy_count,
    conc.max_buy_share,
    q.independent_buyers_5s,
    q.independent_buy_sol_5s,
    q.sell_sol_5s,
    q.top_wallet_share,
    q.latest_trade_at,
    q.latest_trade_side,
    q.latest_trade_trader,
    cb.creator_window_sol,
    EXISTS (
      SELECT 1 FROM sniper.wallets w
      WHERE w.telegram_id=s.telegram_id AND w.status='active'
        AND w.custody_mode='managed' AND w.vault_secret_id IS NOT NULL
    ) AS wallet_ok,
    NOT EXISTS (
      SELECT 1 FROM sniper.positions p
      WHERE p.telegram_id=s.telegram_id AND p.mint=f.mint
    ) AS no_position,
    NOT EXISTS (
      SELECT 1 FROM sniper.live_orders o
      WHERE o.telegram_id=s.telegram_id AND o.mint=f.mint AND o.side='buy'
        AND NOT sniper.buy_failure_retryable_before_broadcast(o)
    ) AS no_nonretryable_buy,
    (SELECT count(*) FROM sniper.live_orders o
     WHERE o.telegram_id=s.telegram_id AND o.mint=f.mint AND o.side='buy') <= 1 AS attempts_ok,
    (
      (SELECT count(*) FROM sniper.positions p
       WHERE p.telegram_id=s.telegram_id
         AND p.status IN ('buy_pending','open','sell_pending'))
      +
      (SELECT count(*) FROM sniper.live_orders o
       WHERE o.telegram_id=s.telegram_id AND o.side='buy'
         AND (o.status IN ('prepared','broadcasting','submitted','unknown')
           OR (o.status='confirmed' AND NOT EXISTS (
             SELECT 1 FROM sniper.live_order_fills ff WHERE ff.order_id=o.id
           ))))
      < sniper.live_effective_open_limit(s.telegram_id,s.max_open_positions)
    ) AS slot_ok
  FROM recent_signals f
  CROSS JOIN eligible_users s
  CROSS JOIN LATERAL (
    SELECT min(t.event_at) AS first_buy_at
    FROM sniper.token_trades t
    WHERE t.mint=f.mint AND t.side='buy' AND t.signature IS NOT NULL
  ) ft
  CROSS JOIN LATERAL (
    SELECT count(DISTINCT t.signature)::integer AS buy_count
    FROM sniper.token_trades t
    WHERE t.mint=f.mint AND t.side='buy' AND t.signature IS NOT NULL
      AND t.event_at >= ft.first_buy_at
      AND t.event_at <= ft.first_buy_at+interval '4 seconds'
      AND t.event_at <= pg_catalog.clock_timestamp()
  ) tw
  CROSS JOIN LATERAL (
    SELECT
      count(*) FILTER (WHERE signature_sol>0)::integer AS priced_buy_count,
      CASE WHEN coalesce(sum(signature_sol),0)>0
        THEN max(signature_sol)/sum(signature_sol) ELSE 1::numeric END AS max_buy_share
    FROM (
      SELECT t.signature,max(t.sol_amount)::numeric AS signature_sol
      FROM sniper.token_trades t
      WHERE t.mint=f.mint AND t.side='buy' AND t.signature IS NOT NULL
        AND t.event_at >= ft.first_buy_at
        AND t.event_at <= ft.first_buy_at+interval '4 seconds'
        AND t.event_at <= pg_catalog.clock_timestamp()
      GROUP BY t.signature
    ) signature_buys
  ) conc
  CROSS JOIN LATERAL sniper.live_entry_flow_quality_v2(
    f.mint,f.creator,pg_catalog.clock_timestamp()
  ) q
  CROSS JOIN LATERAL (
    SELECT coalesce(sum(signature_sol),0) AS creator_window_sol
    FROM (
      SELECT t.signature,max(t.sol_amount)::numeric AS signature_sol
      FROM sniper.token_trades t
      WHERE t.mint=f.mint AND t.trader=f.creator AND t.side='buy'
        AND t.signature IS NOT NULL
        AND t.event_at >= ft.first_buy_at
        AND t.event_at <= ft.first_buy_at+interval '4 seconds'
        AND t.event_at <= pg_catalog.clock_timestamp()
      GROUP BY t.signature
    ) creator_buys
  ) cb
),
flags AS (
  SELECT r.*,
    (r.first_buy_at IS NOT NULL) AS tape_started,
    (r.first_buy_at IS NOT NULL AND pg_catalog.clock_timestamp() >= r.first_buy_at+interval '4 seconds') AS tape_window_complete,
    (r.first_buy_at IS NOT NULL AND r.priced_buy_count=r.buy_count) AS tape_all_buys_priced,
    (r.max_buy_share<=0.40) AS first_window_concentration_ok,
    (r.independent_buyers_5s>=2) AS independent_buyers_ok,
    (r.independent_buy_sol_5s>r.sell_sol_5s) AS net_buy_flow_ok,
    (r.top_wallet_share<=0.40) AS top_wallet_share_ok,
    (r.latest_trade_at>=pg_catalog.clock_timestamp()-interval '4 seconds'
      AND r.latest_trade_side='buy'
      AND r.latest_trade_trader IS NOT NULL AND r.latest_trade_trader<>''
      AND r.latest_trade_trader IS DISTINCT FROM r.creator) AS latest_trade_ok,
    (
      (r.creator_buy_sol>0 AND r.creator_buy_sol<15.0)
      OR (r.creator_buy_sol IS NULL AND r.creator_window_sol<15.0)
    ) AS creator_buy_cap_ok,
    (r.price_sol>0) AS entry_price_ok
  FROM signal_rows r
),
evaluated AS (
  SELECT f.*,
    CASE
      WHEN NOT f.first_buy_only_active THEN 'first_buy_only_inactive'
      WHEN NOT f.source_branch_enabled THEN 'source_branch_disabled'
      WHEN NOT f.event_fresh THEN 'event_stale'
      WHEN NOT f.received_fresh THEN 'signal_received_stale'
      WHEN NOT f.non_mayhem THEN 'mayhem_rejected'
      WHEN NOT f.tape_started THEN 'trade_tape_missing'
      WHEN NOT f.tape_window_complete THEN 'first_buy_window_not_complete'
      WHEN NOT f.tape_all_buys_priced THEN 'first_window_unpriced_buy'
      WHEN NOT f.first_window_concentration_ok THEN 'first_window_largest_buy_share_over_40pct'
      WHEN NOT f.independent_buyers_ok THEN 'independent_buyers_below_2'
      WHEN NOT f.net_buy_flow_ok THEN 'buy_flow_not_above_sell_flow'
      WHEN NOT f.top_wallet_share_ok THEN 'top_wallet_share_over_40pct'
      WHEN NOT f.latest_trade_ok THEN 'latest_trade_not_fresh_independent_buy'
      WHEN NOT f.creator_buy_cap_ok THEN 'creator_buy_cap_rejected'
      WHEN NOT f.entry_price_ok THEN 'invalid_entry_price'
      WHEN NOT f.wallet_ok THEN 'managed_wallet_unavailable'
      WHEN NOT f.no_position THEN 'position_already_exists'
      WHEN NOT f.no_nonretryable_buy THEN 'nonretryable_buy_order_exists'
      WHEN NOT f.attempts_ok THEN 'buy_attempt_limit_reached'
      WHEN NOT f.slot_ok THEN 'no_open_slot'
      ELSE 'passed'
    END AS first_failed_condition
  FROM flags f
)
SELECT jsonb_build_object(
  'sampled_at',pg_catalog.clock_timestamp(),
  'sample_limit',greatest(1,least(coalesce(p_limit,32),32)),
  'signals', (SELECT count(*) FROM recent_signals),
  'user_signal_rows',count(*),
  'passed',count(*) FILTER (WHERE first_failed_condition='passed'),
  'first_failure_counts',coalesce((
    SELECT jsonb_object_agg(reason,n)
    FROM (
      SELECT first_failed_condition AS reason,count(*) AS n
      FROM evaluated GROUP BY first_failed_condition
    ) failures
  ),'{}'::jsonb),
  'condition_counts',jsonb_build_object(
    'first_buy_only_active',count(*) FILTER (WHERE first_buy_only_active),
    'event_fresh',count(*) FILTER (WHERE event_fresh),
    'received_fresh',count(*) FILTER (WHERE received_fresh),
    'non_mayhem',count(*) FILTER (WHERE non_mayhem),
    'tape_started',count(*) FILTER (WHERE tape_started),
    'tape_window_complete',count(*) FILTER (WHERE tape_window_complete),
    'tape_all_buys_priced',count(*) FILTER (WHERE tape_all_buys_priced),
    'first_window_concentration_ok',count(*) FILTER (WHERE first_window_concentration_ok),
    'independent_buyers_ok',count(*) FILTER (WHERE independent_buyers_ok),
    'net_buy_flow_ok',count(*) FILTER (WHERE net_buy_flow_ok),
    'top_wallet_share_ok',count(*) FILTER (WHERE top_wallet_share_ok),
    'latest_trade_ok',count(*) FILTER (WHERE latest_trade_ok),
    'creator_buy_cap_ok',count(*) FILTER (WHERE creator_buy_cap_ok),
    'entry_price_ok',count(*) FILTER (WHERE entry_price_ok),
    'wallet_ok',count(*) FILTER (WHERE wallet_ok),
    'no_position',count(*) FILTER (WHERE no_position),
    'no_nonretryable_buy',count(*) FILTER (WHERE no_nonretryable_buy),
    'attempts_ok',count(*) FILTER (WHERE attempts_ok),
    'slot_ok',count(*) FILTER (WHERE slot_ok)
  ),
  'candidates',coalesce(jsonb_agg(jsonb_build_object(
    'mint',mint,'telegram_id',telegram_id,'event_at',event_at,'received_at',received_at,
    'first_buy_at',first_buy_at,'buy_count_4s',buy_count,'priced_buy_count_4s',priced_buy_count,
    'largest_buy_share_4s',max_buy_share,'independent_buyers_5s',independent_buyers_5s,
    'independent_buy_sol_5s',independent_buy_sol_5s,'sell_sol_5s',sell_sol_5s,
    'top_wallet_share',top_wallet_share,'latest_trade_at',latest_trade_at,
    'latest_trade_side',latest_trade_side,'creator_buy_sol',creator_buy_sol,
    'creator_window_sol',creator_window_sol,'first_failed_condition',first_failed_condition
  ) ORDER BY received_at DESC),'[]'::jsonb)
)
FROM evaluated;
$function$;

REVOKE ALL ON FUNCTION public.sniper_first_launch_candidate_diagnostics(integer) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_first_launch_candidate_diagnostics(integer) TO service_role;
