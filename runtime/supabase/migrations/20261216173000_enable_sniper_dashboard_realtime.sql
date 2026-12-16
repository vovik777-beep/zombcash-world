-- Publish only the ledger tables needed by the authenticated server-side dashboard stream.
-- The browser never connects to Supabase Realtime directly; the API server subscribes
-- with the service key and applies the authenticated telegram_id filter.
ALTER PUBLICATION supabase_realtime
  ADD TABLE sniper.positions,
             sniper.live_orders,
             sniper.live_order_fills,
             sniper.wallet_transactions,
             sniper.user_settings;
