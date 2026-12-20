-- Fully decouple the Smart Money Shadow Copier runtime from Supabase.
CREATE TABLE IF NOT EXISTS analytics.smart_money_copy_signals (
  signature text PRIMARY KEY,
  wallet text NOT NULL,
  mint text NOT NULL,
  event_at timestamptz NOT NULL,
  wallet_score numeric NOT NULL DEFAULT 0,
  wallet_win_rate numeric NOT NULL DEFAULT 0,
  market_liquidity_usd numeric NOT NULL DEFAULT 0,
  market_volume_h1_usd numeric NOT NULL DEFAULT 0,
  status text NOT NULL DEFAULT 'shadow_only',
  source_created_at timestamptz,
  copied_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS smart_money_copy_signals_fresh_idx
  ON analytics.smart_money_copy_signals(status,event_at DESC);

CREATE TABLE IF NOT EXISTS analytics.smart_money_shadow_settings (
  singleton boolean PRIMARY KEY DEFAULT TRUE CHECK (singleton=TRUE),
  enabled boolean NOT NULL DEFAULT FALSE,
  updated_at timestamptz NOT NULL DEFAULT now()
);
INSERT INTO analytics.smart_money_shadow_settings(singleton,enabled)
VALUES(TRUE,FALSE) ON CONFLICT(singleton) DO NOTHING;

REVOKE ALL ON analytics.smart_money_copy_signals,
  analytics.smart_money_shadow_settings FROM PUBLIC;
