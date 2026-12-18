-- DEX-only exit policy and durable re-entry identity. Legacy Pump settings are untouched.
ALTER TABLE sniper.dex_live_settings
 ADD COLUMN IF NOT EXISTS take_profit_pct numeric NOT NULL DEFAULT 10 CHECK (take_profit_pct>0),
 ADD COLUMN IF NOT EXISTS stop_loss_pct numeric NOT NULL DEFAULT 50 CHECK (stop_loss_pct>0 AND stop_loss_pct<=100),
 ADD COLUMN IF NOT EXISTS allow_reentry boolean NOT NULL DEFAULT true;

CREATE TABLE IF NOT EXISTS sniper.dex_entry_orders (
 order_id uuid PRIMARY KEY,
 telegram_id bigint NOT NULL REFERENCES sniper.user_settings(telegram_id) ON DELETE CASCADE,
 mint text NOT NULL,
 cycle_at timestamptz NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now(),
 UNIQUE(telegram_id,mint,cycle_at)
);
ALTER TABLE sniper.dex_entry_orders ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE sniper.dex_entry_orders FROM PUBLIC,anon,authenticated;
GRANT SELECT,INSERT ON TABLE sniper.dex_entry_orders TO service_role;
CREATE INDEX IF NOT EXISTS dex_live_positions_closed_idx ON sniper.positions(telegram_id,mint,closed_at DESC) WHERE status='closed';

CREATE OR REPLACE FUNCTION public.sniper_live_dex_entry_candidates()
RETURNS TABLE(telegram_id bigint,mint text,launch_at timestamptz,entry_at timestamptz,entry_price_sol numeric,entry_trader text,max_trade_sol numeric,max_slippage_bps integer)
LANGUAGE sql SECURITY DEFINER SET search_path TO '' AS $fn$
WITH active_signals AS MATERIALIZED (
  SELECT d.*,l.creator,l.event_at AS launch_event,l.is_mayhem
  FROM sniper.dex_signal_observations d
  LEFT JOIN sniper.launches l ON l.mint=d.mint
  WHERE d.observed_at BETWEEN pg_catalog.now()-interval '45 seconds' AND pg_catalog.now()
    AND d.liquidity_usd>=5000 AND d.volume_h1_usd>=5000
), market AS MATERIALIZED (
  SELECT d.*,f.* FROM active_signals d
  CROSS JOIN LATERAL (
    SELECT
      count(DISTINCT t.trader) FILTER (WHERE t.side='buy' AND t.trader IS DISTINCT FROM d.creator AND t.sol_amount>=0.001) AS buyers,
      count(*) FILTER(WHERE t.side='buy' AND t.trader IS DISTINCT FROM d.creator) AS buys,
      count(DISTINCT round(t.sol_amount,3)) FILTER(WHERE t.side='buy' AND t.trader IS DISTINCT FROM d.creator) AS buy_sizes,
      coalesce(sum(t.sol_amount) FILTER(WHERE t.side='buy' AND t.trader IS DISTINCT FROM d.creator),0) AS buy_sol,
      coalesce(sum(t.sol_amount) FILTER(WHERE t.side='sell'),0) AS sell_sol,
      coalesce(max(t.wallet_buy),0) AS top_buy,
      (array_agg(t.event_at ORDER BY t.event_at DESC,t.id DESC))[1] AS last_at,
      (array_agg(t.side ORDER BY t.event_at DESC,t.id DESC))[1] AS last_side,
      (array_agg(t.trader ORDER BY t.event_at DESC,t.id DESC))[1] AS last_trader,
      (array_agg(t.price_sol ORDER BY t.event_at DESC,t.id DESC))[1] AS last_price,
      min(t.event_at) FILTER(WHERE t.side='buy' AND t.trader IS DISTINCT FROM d.creator) AS first_buy_at,
      (array_agg(t.price_sol ORDER BY t.event_at,t.id) FILTER(WHERE t.side='buy' AND t.trader IS DISTINCT FROM d.creator))[1] AS initial_buy_price
    FROM (
      SELECT t.*,sum(t.sol_amount) FILTER(WHERE t.side='buy' AND t.trader IS DISTINCT FROM d.creator) OVER(PARTITION BY t.trader) AS wallet_buy
      FROM sniper.token_trades t
      WHERE t.mint=d.mint AND t.event_at BETWEEN pg_catalog.now()-interval '5 seconds' AND pg_catalog.now()
        AND t.received_at BETWEEN pg_catalog.now()-interval '5 seconds' AND pg_catalog.now()
        AND t.received_at-t.event_at BETWEEN interval '-2 seconds' AND interval '5 seconds'
        AND t.price_sol>0 AND t.sol_amount>0 AND t.token_amount>0 AND t.trader IS NOT NULL
    )t
  ) f
  WHERE f.buyers>=3 AND f.buy_sol>=greatest(0.3::numeric,1.5*f.sell_sol)
    AND f.top_buy<=0.65*f.buy_sol AND f.buy_sizes*2>f.buys AND f.buyers*2>=f.buys
    AND f.last_side='buy' AND f.last_trader IS DISTINCT FROM d.creator
    AND f.last_at>=pg_catalog.now()-interval '2 seconds'
    AND f.initial_buy_price>0 AND f.last_price BETWEEN f.initial_buy_price*1.005 AND f.initial_buy_price*1.12
)
SELECT s.telegram_id,d.mint,coalesce(c.closed_at,d.launch_event,d.observed_at),d.last_at,d.last_price,d.last_trader,s.max_trade_sol,s.max_slippage_bps
FROM sniper.dex_live_settings opt
JOIN sniper.user_settings s ON s.telegram_id=opt.telegram_id
JOIN sniper.wallets w ON w.telegram_id=s.telegram_id AND w.status='active' AND w.custody_mode='managed' AND w.vault_secret_id IS NOT NULL
CROSS JOIN market d
LEFT JOIN LATERAL (
  SELECT max(p.closed_at) AS closed_at FROM sniper.positions p
  WHERE p.telegram_id=s.telegram_id AND p.mint=d.mint AND p.status='closed'
) c ON true
WHERE opt.enabled AND s.enabled AND s.live_armed AND s.mode='live' AND s.live_confirmed_at IS NOT NULL
  AND s.max_trade_sol>0 AND s.max_trade_sol<=opt.max_lot_sol
  AND d.buyers>=greatest(3,coalesce(s.min_buy_count,1))
  AND (NOT s.exclude_mayhem OR d.is_mayhem IS NOT TRUE)
  AND (NOT s.require_socials OR EXISTS(SELECT 1 FROM sniper.token_social_status ss WHERE ss.mint=d.mint AND ss.has_socials IS TRUE))
  AND NOT (s.creator_policy='first' AND (d.creator IS NULL OR (SELECT count(*) FROM sniper.launches h WHERE h.creator=d.creator)>1))
  AND NOT (s.creator_policy='repeat' AND (d.creator IS NULL OR (SELECT count(*) FROM sniper.launches h WHERE h.creator=d.creator)<=1))
  AND (c.closed_at IS NULL OR (opt.allow_reentry AND d.first_buy_at>c.closed_at))
  AND NOT EXISTS(SELECT 1 FROM sniper.positions p WHERE p.telegram_id=s.telegram_id AND p.mint=d.mint
        AND p.status IN ('buy_pending','open','sell_pending','parked'))
  AND NOT EXISTS(SELECT 1 FROM sniper.live_orders o WHERE o.telegram_id=s.telegram_id AND o.mint=d.mint AND o.side='buy'
        AND (o.status IN ('prepared','broadcasting','submitted','unknown') OR
             (o.status='confirmed' AND NOT EXISTS(SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id))))
  AND NOT EXISTS(SELECT 1 FROM sniper.dex_entry_orders r WHERE r.telegram_id=s.telegram_id AND r.mint=d.mint
        AND r.cycle_at=coalesce(c.closed_at,'epoch'::timestamptz))
  AND ((SELECT count(*) FROM sniper.positions p WHERE p.telegram_id=s.telegram_id AND p.status IN ('buy_pending','open','sell_pending'))+
       (SELECT count(*) FROM sniper.live_orders o WHERE o.telegram_id=s.telegram_id AND o.side='buy' AND
        (o.status IN ('prepared','broadcasting','submitted','unknown') OR (o.status='confirmed' AND NOT EXISTS(SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id)))))<s.max_open_positions
ORDER BY d.last_at DESC,d.buy_sol-d.sell_sol DESC,d.mint
LIMIT 20;
$fn$;


-- Fail closed for deployments of the earlier, unlabelled DEX executor.
CREATE OR REPLACE FUNCTION public.sniper_live_dex_entry_allowed(p_telegram_id bigint,p_mint text,p_amount numeric)
RETURNS boolean LANGUAGE sql SECURITY DEFINER SET search_path TO '' AS $fn$ SELECT false; $fn$;

CREATE OR REPLACE FUNCTION public.sniper_live_dex_entry_allowed_v2(p_telegram_id bigint,p_mint text,p_amount numeric)
RETURNS boolean LANGUAGE sql SECURITY DEFINER SET search_path TO '' AS $fn$
SELECT EXISTS(SELECT 1 FROM public.sniper_live_dex_entry_candidates() d
  WHERE d.telegram_id=p_telegram_id AND d.mint=p_mint AND d.max_trade_sol=p_amount);
$fn$;

CREATE OR REPLACE FUNCTION public.sniper_live_dex_order_prepare(
 p_telegram_id bigint,p_client_order_id uuid,p_mint text,p_side text,p_amount numeric,p_amount_unit text)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $fn$
DECLARE result jsonb; cycle timestamptz;
BEGIN
 IF p_side IS DISTINCT FROM 'buy' OR p_amount_unit IS DISTINCT FROM 'sol' THEN RAISE EXCEPTION 'invalid_dex_buy_request'; END IF;
 -- Serialize with every existing Pump/manual order prepare for this account.
 PERFORM 1 FROM sniper.user_settings s WHERE s.telegram_id=p_telegram_id FOR UPDATE;
 IF NOT public.sniper_live_dex_entry_allowed_v2(p_telegram_id,p_mint,p_amount) THEN
   RAISE EXCEPTION 'dex_entry_not_authorized';
 END IF;
 SELECT coalesce(max(p.closed_at),'epoch'::timestamptz) INTO cycle FROM sniper.positions p
  WHERE p.telegram_id=p_telegram_id AND p.mint=p_mint AND p.status='closed';
 result := public.sniper_live_order_prepare(p_telegram_id,p_client_order_id,p_mint,p_side,p_amount,p_amount_unit);
 INSERT INTO sniper.dex_entry_orders(order_id,telegram_id,mint,cycle_at)
 VALUES((result->>'orderId')::uuid,p_telegram_id,p_mint,cycle)
 ON CONFLICT(order_id) DO NOTHING;
 RETURN result;
END $fn$;

-- Enrich the existing JSON snapshot without altering the legacy typed RPC.
CREATE OR REPLACE FUNCTION public.sniper_live_auto_exit_positions()
RETURNS jsonb LANGUAGE sql SECURITY DEFINER SET search_path TO '' AS $fn$
 SELECT coalesce(jsonb_agg(to_jsonb(op) ||
  CASE WHEN r.order_id IS NOT NULL THEN jsonb_build_object('execution_route','jupiter',
    'take_profit_pct',coalesce(d.take_profit_pct,10),'stop_loss_pct',coalesce(d.stop_loss_pct,50),'idle_exit_seconds',0)
  ELSE '{}'::jsonb END),'[]'::jsonb)
 FROM public.sniper_live_open_positions_v2() op
 JOIN sniper.positions p ON p.id=op.position_id AND p.telegram_id=op.telegram_id AND p.wallet_id=op.wallet_id
 LEFT JOIN sniper.dex_entry_orders r ON r.order_id=p.entry_order_id AND r.telegram_id=p.telegram_id AND r.mint=p.mint
 LEFT JOIN sniper.dex_live_settings d ON d.telegram_id=p.telegram_id
 WHERE p.status='open' AND p.quantity>0 AND op.quantity>0;
$fn$;

CREATE OR REPLACE FUNCTION public.sniper_live_all_exit_positions_dex_aware()
RETURNS jsonb LANGUAGE sql SECURITY DEFINER SET search_path TO '' AS $fn$
 SELECT coalesce(jsonb_agg(to_jsonb(op) ||
  CASE WHEN r.order_id IS NOT NULL THEN jsonb_build_object('execution_route','jupiter',
    'take_profit_pct',coalesce(d.take_profit_pct,10),'stop_loss_pct',coalesce(d.stop_loss_pct,50),'idle_exit_seconds',0)
  ELSE '{}'::jsonb END),'[]'::jsonb)
 FROM public.sniper_live_open_positions_v2() op
 JOIN sniper.positions p ON p.id=op.position_id AND p.telegram_id=op.telegram_id AND p.wallet_id=op.wallet_id
 LEFT JOIN sniper.dex_entry_orders r ON r.order_id=p.entry_order_id AND r.telegram_id=p.telegram_id AND r.mint=p.mint
 LEFT JOIN sniper.dex_live_settings d ON d.telegram_id=p.telegram_id
 WHERE p.quantity>0 AND op.quantity>0;
$fn$;

REVOKE EXECUTE ON FUNCTION public.sniper_live_dex_entry_allowed_v2(bigint,text,numeric),
 public.sniper_live_dex_order_prepare(bigint,uuid,text,text,numeric,text),
 public.sniper_live_all_exit_positions_dex_aware() FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_dex_entry_allowed_v2(bigint,text,numeric),
 public.sniper_live_dex_order_prepare(bigint,uuid,text,text,numeric,text),
 public.sniper_live_all_exit_positions_dex_aware() TO service_role;
