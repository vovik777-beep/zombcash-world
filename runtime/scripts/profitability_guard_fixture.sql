CREATE ROLE service_role NOLOGIN;
CREATE SCHEMA sniper;
CREATE TABLE sniper.live_orders(
 id uuid PRIMARY KEY, telegram_id bigint, mint text, side text, status text,
 created_at timestamptz DEFAULT clock_timestamp(), updated_at timestamptz DEFAULT clock_timestamp(),
 source_attribution jsonb
);
CREATE TABLE sniper.positions(mint text,telegram_id bigint,status text,source_attribution jsonb, history_entry_strategy text);
CREATE TABLE sniper.live_order_fills(order_id uuid);
CREATE TABLE sniper.launches(mint text,creator text);
CREATE TABLE sniper.token_trades(id bigint,mint text,trader text,side text,sol_amount numeric,price_sol numeric,token_amount numeric,signature text,event_at timestamptz,received_at timestamptz);
CREATE TABLE public.sniper_discovery_candidates(
 mint text,last_seen_at timestamptz,liquidity_observed_at timestamptz,liquidity_usd numeric,
 market_observed_fields text[],market_cap_usd numeric,buys_m5 bigint,sells_m5 bigint,change_m5_pct numeric,volume_m5_usd numeric
);
CREATE FUNCTION sniper.live_entry_flow_quality_v2(text,text,timestamptz)
 RETURNS TABLE(independent_buyers_5s integer,independent_buy_sol_3s numeric,independent_buy_sol_5s numeric,sell_sol_5s numeric,top_wallet_share numeric,latest_trade_at timestamptz,latest_trade_side text,latest_trade_trader text)
 LANGUAGE sql AS $$ SELECT 2,0.1::numeric,0.5::numeric,0.1::numeric,0.5::numeric,$3,'buy'::text,'t'::text $$;
