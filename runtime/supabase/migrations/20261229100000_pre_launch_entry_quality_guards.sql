-- Pre-Launch-only quality thresholds and a last-moment market-flow recheck.
-- Does not modify shared entry-quality helpers, SELL, exits, or other strategies.
BEGIN;
SET LOCAL lock_timeout = '3s';

CREATE OR REPLACE FUNCTION sniper.pre_launch_entry_flow_quality(
  p_mint text, p_creator text, p_check_at timestamptz
)
RETURNS TABLE(
  independent_buyers_5s integer,
  independent_buy_sol_3s numeric,
  independent_buy_sol_5s numeric,
  sell_sol_5s numeric,
  top_wallet_share numeric
)
LANGUAGE sql STABLE SET search_path TO ''
AS $function$
  WITH recent AS MATERIALIZED (
    SELECT t.trader,t.side,t.sol_amount,t.event_at
    FROM sniper.token_trades t
    WHERE t.mint=p_mint
      AND t.signature IS NOT NULL
      AND t.trader IS NOT NULL AND t.trader<>''
      AND t.event_at BETWEEN p_check_at-interval '5 seconds' AND p_check_at
      AND t.received_at BETWEEN p_check_at-interval '5 seconds' AND p_check_at
      AND t.price_sol>0 AND t.sol_amount>0 AND t.token_amount>0
  ), wallets AS (
    SELECT r.trader,
           sum(r.sol_amount) AS buy_sol,
           coalesce(sum(r.sol_amount) FILTER (
             WHERE r.event_at>=p_check_at-interval '3 seconds'
           ),0) AS recent_sol
    FROM recent r
    WHERE r.side='buy' AND r.trader IS DISTINCT FROM p_creator
    GROUP BY r.trader
    HAVING sum(r.sol_amount)>=0.001
  )
  SELECT count(*)::integer,
         coalesce(sum(w.recent_sol),0),
         coalesce(sum(w.buy_sol),0),
         (SELECT coalesce(sum(r.sol_amount),0) FROM recent r WHERE r.side='sell'),
         coalesce(max(w.buy_sol)/nullif(sum(w.buy_sol),0),1)
  FROM wallets w;
$function$;
REVOKE ALL ON FUNCTION sniper.pre_launch_entry_flow_quality(text,text,timestamptz)
  FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION sniper.pre_launch_entry_flow_quality(text,text,timestamptz)
  TO service_role;

CREATE OR REPLACE FUNCTION public.sniper_pre_launch_entry_flow_check(
  p_mint text, p_creator text
)
RETURNS TABLE(
  independent_buyers_5s integer,
  independent_buy_sol_3s numeric,
  independent_buy_sol_5s numeric,
  sell_sol_5s numeric,
  top_wallet_share numeric
)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO ''
AS $function$
  SELECT * FROM sniper.pre_launch_entry_flow_quality(
    p_mint,p_creator,statement_timestamp()
  );
$function$;
REVOKE ALL ON FUNCTION public.sniper_pre_launch_entry_flow_check(text,text)
  FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_pre_launch_entry_flow_check(text,text)
  TO service_role;

CREATE OR REPLACE FUNCTION public.sniper_pre_launch_ready_targets(p_limit integer DEFAULT 20)
RETURNS TABLE(
  create_id bigint,mint text,creation_signature text,creation_slot bigint,
  bonding_curve text,creator text,attribution jsonb,telegram_id bigint,max_trade_sol numeric
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $function$
BEGIN
  RETURN QUERY
  WITH eligible_users AS MATERIALIZED (
    SELECT * FROM sniper.pre_launch_admissible_users()
  ), fresh AS MATERIALIZED (
    SELECT e.id,e.mint,e.creation_signature,e.creation_slot,e.bonding_curve,
           e.creator,e.attribution,e.received_at
    FROM sniper.pre_launch_create_events e
    WHERE e.status IN ('curve_ready','queued')
      AND e.received_at>=statement_timestamp()-interval '15 seconds'
      AND EXISTS (
        SELECT 1 FROM eligible_users u
        WHERE NOT EXISTS (
          SELECT 1 FROM sniper.pre_launch_create_claims c
          WHERE c.create_id=e.id AND c.telegram_id=u.telegram_id
            AND (c.completed_at IS NOT NULL
                 OR c.claimed_at>=statement_timestamp()-interval '30 seconds')
        )
      )
    ORDER BY e.received_at DESC,e.id DESC LIMIT 64
  ), market_ready AS MATERIALIZED (
    SELECT e.*,q.independent_buyers_5s,q.independent_buy_sol_3s,
           q.independent_buy_sol_5s,q.top_wallet_share,q.sell_sol_5s
    FROM fresh e
    CROSS JOIN LATERAL sniper.pre_launch_entry_flow_quality(
      e.mint,e.creator,statement_timestamp()
    ) q
    WHERE q.independent_buyers_5s>=3
      AND q.independent_buy_sol_3s>=1.0
      AND q.independent_buy_sol_5s>=1.5
      AND q.independent_buy_sol_5s>q.sell_sol_5s
      AND q.top_wallet_share<=0.40
  ), ranked AS (
    SELECT e.id AS create_id,e.mint,e.creation_signature,e.creation_slot,
           e.bonding_curve,e.creator,
           coalesce(e.attribution,'{}'::jsonb) ||
             jsonb_build_object(
               'exclude_mayhem',u.exclude_mayhem,
               'pre_launch_received_at_ms',(extract(epoch FROM e.received_at)*1000)::bigint,
               'pre_launch_market_snapshot',jsonb_build_object(
                 'captured_at',statement_timestamp(),
                 'independent_buyers_5s',e.independent_buyers_5s,
                 'independent_buy_sol_3s',e.independent_buy_sol_3s,
                 'independent_buy_sol_5s',e.independent_buy_sol_5s,
                 'sell_sol_5s',e.sell_sol_5s,
                 'top_wallet_share',e.top_wallet_share,
                 'minimum_buyers_5s',3,
                 'minimum_buy_sol_3s',1.0,
                 'minimum_buy_sol_5s',1.5,
                 'maximum_top_wallet_share',0.40
               )
             ) AS attribution,
           u.telegram_id,u.max_trade_sol,u.free_slots,
           row_number() OVER(
             PARTITION BY u.telegram_id
             ORDER BY e.independent_buyers_5s DESC,
                      e.independent_buy_sol_3s DESC,
                      e.independent_buy_sol_5s DESC,
                      e.top_wallet_share ASC,e.sell_sol_5s ASC,
                      e.received_at DESC,e.id DESC
           ) AS user_rank,
           e.received_at,e.independent_buyers_5s,e.independent_buy_sol_3s,
           e.independent_buy_sol_5s,e.top_wallet_share,e.sell_sol_5s
    FROM market_ready e CROSS JOIN eligible_users u
    WHERE NOT EXISTS (
      SELECT 1 FROM sniper.pre_launch_create_claims existing
      WHERE existing.create_id=e.id AND existing.telegram_id=u.telegram_id
        AND (existing.completed_at IS NOT NULL
             OR existing.claimed_at>=statement_timestamp()-interval '30 seconds')
    )
    AND NOT EXISTS (
      SELECT 1 FROM sniper.positions p
      WHERE p.telegram_id=u.telegram_id AND p.wallet_id=u.wallet_id AND p.mint=e.mint
        AND p.status IN ('buy_pending','open','sell_pending','parked')
    )
    AND NOT EXISTS (
      SELECT 1 FROM sniper.live_orders o
      WHERE o.telegram_id=u.telegram_id AND o.mint=e.mint AND o.side='buy'
        AND (o.status IN ('prepared','broadcasting','submitted','unknown')
          OR (o.status='confirmed' AND NOT EXISTS(
            SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
          )))
    )
  ), eligible AS (
    SELECT r.* FROM ranked r
    WHERE r.user_rank<=r.free_slots
    ORDER BY r.independent_buyers_5s DESC,r.independent_buy_sol_3s DESC,
             r.independent_buy_sol_5s DESC,r.top_wallet_share ASC,
             r.sell_sol_5s ASC,r.received_at DESC,r.create_id DESC,r.telegram_id
    LIMIT greatest(1,least(coalesce(p_limit,4),4))
  ), claimed AS (
    INSERT INTO sniper.pre_launch_create_claims AS plc(create_id,telegram_id)
    SELECT eligible.create_id,eligible.telegram_id FROM eligible
    ON CONFLICT ON CONSTRAINT pre_launch_create_claims_pkey DO UPDATE
      SET claimed_at=clock_timestamp()
      WHERE plc.completed_at IS NULL
        AND plc.claimed_at<clock_timestamp()-interval '30 seconds'
    RETURNING plc.create_id AS claimed_create_id,plc.telegram_id AS claimed_telegram_id
  )
  SELECT e.create_id,e.mint,e.creation_signature,e.creation_slot,
         e.bonding_curve,e.creator,e.attribution,e.telegram_id,e.max_trade_sol
  FROM eligible e JOIN claimed c
    ON c.claimed_create_id=e.create_id AND c.claimed_telegram_id=e.telegram_id
  ORDER BY e.independent_buyers_5s DESC,e.independent_buy_sol_3s DESC,
           e.independent_buy_sol_5s DESC,e.top_wallet_share ASC,
           e.sell_sol_5s ASC,e.received_at DESC,e.create_id DESC,e.telegram_id;
END;
$function$;
REVOKE ALL ON FUNCTION public.sniper_pre_launch_ready_targets(integer)
  FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_pre_launch_ready_targets(integer)
  TO service_role;

NOTIFY pgrst,'reload schema';
COMMIT;
