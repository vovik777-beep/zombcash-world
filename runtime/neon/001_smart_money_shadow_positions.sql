-- Smart Money Shadow Copier: isolated Neon paper ledger.
-- This schema contains virtual positions only; no live orders or wallet custody.
CREATE SCHEMA IF NOT EXISTS analytics;

CREATE TABLE IF NOT EXISTS analytics.smart_money_shadow_positions (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  signal_signature text NOT NULL UNIQUE
    REFERENCES analytics.smart_money_copy_signals(signature) ON DELETE RESTRICT,
  wallet text NOT NULL,
  mint text NOT NULL,
  virtual_notional_sol numeric NOT NULL DEFAULT 1.0 CHECK (virtual_notional_sol > 0),
  entry_price_sol numeric NOT NULL CHECK (entry_price_sol > 0),
  last_price_sol numeric NOT NULL CHECK (last_price_sol > 0),
  peak_price_sol numeric NOT NULL CHECK (peak_price_sol > 0),
  stop_loss_pct numeric NOT NULL DEFAULT 30 CHECK (stop_loss_pct > 0),
  take_profit_pct numeric NOT NULL DEFAULT 30 CHECK (take_profit_pct > 0),
  trailing_distance_pct numeric NOT NULL DEFAULT 15
    CHECK (trailing_distance_pct > 0 AND trailing_distance_pct < 100),
  trailing_armed boolean NOT NULL DEFAULT false,
  trailing_stop_price_sol numeric,
  pnl_pct numeric NOT NULL DEFAULT 0,
  net_pnl_pct numeric NOT NULL DEFAULT 0,
  status text NOT NULL DEFAULT 'open' CHECK (status IN ('open','closed')),
  exit_reason text CHECK (exit_reason IN ('stop_loss','trailing_stop')),
  execution_mode text NOT NULL DEFAULT 'paper' CHECK (execution_mode = 'paper'),
  opened_at timestamptz NOT NULL DEFAULT now(),
  closed_at timestamptz,
  updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS smart_money_shadow_positions_open_idx
  ON analytics.smart_money_shadow_positions(status, opened_at DESC)
  WHERE status='open';
CREATE INDEX IF NOT EXISTS smart_money_shadow_positions_wallet_idx
  ON analytics.smart_money_shadow_positions(wallet, opened_at DESC);

CREATE TABLE IF NOT EXISTS analytics.smart_money_shadow_test_runs (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  run_at timestamptz NOT NULL DEFAULT now(),
  source_observations integer NOT NULL DEFAULT 0,
  qualified_wallets integer NOT NULL DEFAULT 0,
  copy_signals integer NOT NULL DEFAULT 0,
  positions_opened integer NOT NULL DEFAULT 0,
  positions_closed integer NOT NULL DEFAULT 0,
  errors integer NOT NULL DEFAULT 0,
  mode text NOT NULL DEFAULT 'paper' CHECK (mode = 'paper'),
  details jsonb NOT NULL DEFAULT '{}'::jsonb
);

REVOKE ALL ON analytics.smart_money_shadow_positions,
  analytics.smart_money_shadow_test_runs FROM PUBLIC;
