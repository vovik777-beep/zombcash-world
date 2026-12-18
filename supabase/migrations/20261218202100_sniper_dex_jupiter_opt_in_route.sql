-- Separate DEX discovery/entry route. Default-off per-account opt-in; Pump RPC is unchanged.
CREATE TABLE IF NOT EXISTS sniper.dex_live_settings (
  telegram_id bigint PRIMARY KEY REFERENCES sniper.user_settings(telegram_id) ON DELETE CASCADE,
  enabled boolean NOT NULL DEFAULT false,
  max_lot_sol numeric(18,9) NOT NULL DEFAULT 0.02 CHECK (max_lot_sol>0 AND max_lot_sol<=0.02),
  updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS sniper.dex_signal_observations (
  mint text PRIMARY KEY,
  pair_address text NOT NULL,
  dex_id text NOT NULL CHECK (dex_id IN ('raydium','orca','meteora','pumpswap','pump-amm')),
  quote_mint text NOT NULL CHECK (quote_mint IN ('So11111111111111111111111111111111111111112','EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v')),
  liquidity_usd numeric NOT NULL CHECK (liquidity_usd>=5000),
  volume_h1_usd numeric NOT NULL CHECK (volume_h1_usd>=5000),
  buys_m5 integer NOT NULL CHECK (buys_m5>=3),
  sells_m5 integer NOT NULL CHECK (sells_m5>=0),
  change_m5_pct numeric NOT NULL CHECK (change_m5_pct BETWEEN 0.5 AND 40),
  observed_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE sniper.dex_live_settings ENABLE ROW LEVEL SECURITY;
ALTER TABLE sniper.dex_signal_observations ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE sniper.dex_live_settings,sniper.dex_signal_observations FROM PUBLIC,anon,authenticated;
GRANT SELECT,INSERT,UPDATE ON TABLE sniper.dex_live_settings TO service_role;
GRANT SELECT,INSERT,UPDATE,DELETE ON TABLE sniper.dex_signal_observations TO service_role;
CREATE INDEX IF NOT EXISTS sniper_dex_signal_observed_at_idx ON sniper.dex_signal_observations(observed_at DESC);
CREATE OR REPLACE FUNCTION public.sniper_dex_signal_upsert_batch(p_rows jsonb)
RETURNS integer LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $fn$
DECLARE n integer;
BEGIN
  IF jsonb_typeof(p_rows) IS DISTINCT FROM 'array' OR jsonb_array_length(p_rows)>25 THEN
    RAISE EXCEPTION 'invalid_dex_signal_batch';
  END IF;
  INSERT INTO sniper.dex_signal_observations(mint,pair_address,dex_id,quote_mint,liquidity_usd,volume_h1_usd,buys_m5,sells_m5,change_m5_pct,observed_at)
  SELECT DISTINCT ON (x.mint) x.mint,x.pair_address,x.dex_id,x.quote_mint,x.liquidity_usd,x.volume_h1_usd,x.buys_m5,x.sells_m5,x.change_m5_pct,pg_catalog.now()
  FROM jsonb_to_recordset(p_rows) AS x(mint text,pair_address text,dex_id text,quote_mint text,liquidity_usd numeric,volume_h1_usd numeric,buys_m5 integer,sells_m5 integer,change_m5_pct numeric)
  WHERE x.mint ~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$' AND x.pair_address ~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'
    AND x.mint IS DISTINCT FROM x.quote_mint
    AND x.dex_id IN ('raydium','orca','meteora','pumpswap','pump-amm')
    AND x.quote_mint IN ('So11111111111111111111111111111111111111112','EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v')
    AND x.liquidity_usd>=5000 AND x.volume_h1_usd>=5000 AND x.buys_m5>=3 AND x.sells_m5>=0
    AND x.buys_m5>=1.2*greatest(1,x.sells_m5) AND x.change_m5_pct BETWEEN 0.5 AND 40
  ORDER BY x.mint,x.liquidity_usd DESC
  ON CONFLICT(mint) DO UPDATE SET pair_address=EXCLUDED.pair_address,dex_id=EXCLUDED.dex_id,quote_mint=EXCLUDED.quote_mint,
    liquidity_usd=EXCLUDED.liquidity_usd,volume_h1_usd=EXCLUDED.volume_h1_usd,buys_m5=EXCLUDED.buys_m5,
    sells_m5=EXCLUDED.sells_m5,change_m5_pct=EXCLUDED.change_m5_pct,observed_at=EXCLUDED.observed_at;
  GET DIAGNOSTICS n=ROW_COUNT;
  DELETE FROM sniper.dex_signal_observations WHERE observed_at<pg_catalog.now()-interval '10 minutes';
  RETURN n;
END $fn$;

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
SELECT s.telegram_id,d.mint,coalesce(d.launch_event,d.observed_at),d.last_at,d.last_price,d.last_trader,s.max_trade_sol,s.max_slippage_bps
FROM sniper.dex_live_settings opt
JOIN sniper.user_settings s ON s.telegram_id=opt.telegram_id
JOIN sniper.wallets w ON w.telegram_id=s.telegram_id AND w.status='active' AND w.custody_mode='managed' AND w.vault_secret_id IS NOT NULL
CROSS JOIN market d
WHERE opt.enabled AND s.enabled AND s.live_armed AND s.mode='live' AND s.live_confirmed_at IS NOT NULL
  AND s.max_trade_sol>0 AND s.max_trade_sol<=opt.max_lot_sol
  AND d.buyers>=greatest(3,coalesce(s.min_buy_count,1))
  AND (NOT s.exclude_mayhem OR d.is_mayhem IS NOT TRUE)
  AND (NOT s.require_socials OR EXISTS(SELECT 1 FROM sniper.token_social_status ss WHERE ss.mint=d.mint AND ss.has_socials IS TRUE))
  AND NOT (s.creator_policy='first' AND (d.creator IS NULL OR (SELECT count(*) FROM sniper.launches h WHERE h.creator=d.creator)>1))
  AND NOT (s.creator_policy='repeat' AND (d.creator IS NULL OR (SELECT count(*) FROM sniper.launches h WHERE h.creator=d.creator)<=1))
  AND NOT EXISTS(SELECT 1 FROM sniper.positions p WHERE p.telegram_id=s.telegram_id AND p.mint=d.mint)
  AND NOT EXISTS(SELECT 1 FROM sniper.live_orders o WHERE o.telegram_id=s.telegram_id AND o.mint=d.mint AND o.side='buy')
  AND ((SELECT count(*) FROM sniper.positions p WHERE p.telegram_id=s.telegram_id AND p.status IN ('buy_pending','open','sell_pending'))+
       (SELECT count(*) FROM sniper.live_orders o WHERE o.telegram_id=s.telegram_id AND o.side='buy' AND
        (o.status IN ('prepared','broadcasting','submitted','unknown') OR (o.status='confirmed' AND NOT EXISTS(SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id)))))<s.max_open_positions
ORDER BY d.last_at DESC,d.buy_sol-d.sell_sol DESC,d.mint
LIMIT 20;
$fn$;

CREATE OR REPLACE FUNCTION public.sniper_live_dex_entry_allowed(p_telegram_id bigint,p_mint text,p_amount numeric)
RETURNS boolean LANGUAGE sql SECURITY DEFINER SET search_path TO '' AS $fn$
SELECT EXISTS(SELECT 1 FROM public.sniper_live_dex_entry_candidates() d
  WHERE d.telegram_id=p_telegram_id AND d.mint=p_mint AND d.max_trade_sol=p_amount);
$fn$;

-- Keep the legacy Pump RPC untouched; interleave qualifying DEX rows without adding a second hot-path request.
CREATE OR REPLACE FUNCTION public.sniper_live_entry_candidates_mux()
RETURNS TABLE(telegram_id bigint,mint text,launch_at timestamptz,entry_at timestamptz,entry_price_sol numeric,entry_trader text,max_trade_sol numeric,max_slippage_bps integer,execution_route text)
LANGUAGE sql SECURITY DEFINER SET search_path TO '' AS $fn$
WITH dex AS MATERIALIZED (SELECT * FROM public.sniper_live_dex_entry_candidates() WITH ORDINALITY),
pump AS MATERIALIZED (SELECT * FROM public.sniper_live_entry_candidates() WITH ORDINALITY),
merged AS (
 SELECT p.telegram_id,p.mint,p.launch_at,p.entry_at,p.entry_price_sol,p.entry_trader,p.max_trade_sol,p.max_slippage_bps,'pump'::text AS execution_route,p.ordinality
 FROM pump p WHERE NOT EXISTS(SELECT 1 FROM dex d WHERE d.telegram_id=p.telegram_id AND d.mint=p.mint)
 UNION ALL
 SELECT d.telegram_id,d.mint,d.launch_at,d.entry_at,d.entry_price_sol,d.entry_trader,d.max_trade_sol,d.max_slippage_bps,'jupiter'::text,d.ordinality FROM dex d
)
SELECT m.telegram_id,m.mint,m.launch_at,m.entry_at,m.entry_price_sol,m.entry_trader,m.max_trade_sol,m.max_slippage_bps,m.execution_route
FROM merged m ORDER BY m.ordinality,m.execution_route DESC LIMIT 100;
$fn$;
REVOKE EXECUTE ON FUNCTION public.sniper_dex_signal_upsert_batch(jsonb),public.sniper_live_dex_entry_candidates(),public.sniper_live_dex_entry_allowed(bigint,text,numeric),public.sniper_live_entry_candidates_mux() FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_dex_signal_upsert_batch(jsonb),public.sniper_live_dex_entry_candidates(),public.sniper_live_dex_entry_allowed(bigint,text,numeric),public.sniper_live_entry_candidates_mux() TO service_role;
