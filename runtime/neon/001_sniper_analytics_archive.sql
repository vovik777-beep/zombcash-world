-- Idempotent Neon analytics archive schema. This database is not an execution ledger.
CREATE SCHEMA IF NOT EXISTS analytics;
REVOKE ALL ON SCHEMA analytics FROM PUBLIC;
CREATE TABLE IF NOT EXISTS analytics.schema_migrations (
  version text PRIMARY KEY, description text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS analytics.sniper_trade_events (
  signature text PRIMARY KEY, mint text NOT NULL, trader text,
  side text NOT NULL CHECK (side IN ('buy','sell')), sol_amount numeric, token_amount numeric,
  price_sol numeric, market_cap_sol numeric, v_sol_in_bonding_curve numeric,
  v_tokens_in_bonding_curve numeric, event_at timestamptz NOT NULL,
  received_at timestamptz NOT NULL, source text NOT NULL DEFAULT 'legacy_unattributed',
  archived_at timestamptz NOT NULL DEFAULT now(), archive_batch_id uuid
);
CREATE INDEX IF NOT EXISTS sniper_trade_events_mint_event_idx ON analytics.sniper_trade_events (mint,event_at DESC);
CREATE INDEX IF NOT EXISTS sniper_trade_events_trader_event_idx ON analytics.sniper_trade_events (trader,event_at DESC) WHERE trader IS NOT NULL;
CREATE INDEX IF NOT EXISTS sniper_trade_events_received_idx ON analytics.sniper_trade_events (received_at DESC);
CREATE TABLE IF NOT EXISTS analytics.sniper_discovery_snapshots (
  snapshot_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, mint text NOT NULL,
  token_name text, token_symbol text, pair_address text, dex_id text, quote_mint text,
  price_usd numeric, liquidity_usd numeric NOT NULL DEFAULT 0, volume_m5_usd numeric NOT NULL DEFAULT 0,
  volume_h1_usd numeric NOT NULL DEFAULT 0, buys_m5 integer NOT NULL DEFAULT 0,
  sells_m5 integer NOT NULL DEFAULT 0, change_m5_pct numeric NOT NULL DEFAULT 0,
  market_cap_usd numeric, source_keys text[] NOT NULL DEFAULT '{}',
  source_details jsonb NOT NULL DEFAULT '{}', source_mentions integer NOT NULL DEFAULT 0,
  independent_buyers_5m integer NOT NULL DEFAULT 0, independent_buyers_15m integer NOT NULL DEFAULT 0,
  buy_sol_5m numeric NOT NULL DEFAULT 0, sell_sol_5m numeric NOT NULL DEFAULT 0,
  max_buyer_share_5m numeric, shadow_eligible boolean NOT NULL DEFAULT false,
  shadow_score numeric NOT NULL DEFAULT 0, status text NOT NULL DEFAULT 'shadow_watch',
  first_seen_at timestamptz, last_seen_at timestamptz, last_trade_at timestamptz,
  source_updated_at timestamptz, captured_at timestamptz NOT NULL DEFAULT now(), archive_batch_id uuid
);
CREATE INDEX IF NOT EXISTS sniper_discovery_snapshots_mint_captured_idx ON analytics.sniper_discovery_snapshots (mint,captured_at DESC);
CREATE INDEX IF NOT EXISTS sniper_discovery_snapshots_captured_idx ON analytics.sniper_discovery_snapshots (captured_at DESC);
CREATE TABLE IF NOT EXISTS analytics.smart_money_trade_observations (
  signature text PRIMARY KEY, mint text NOT NULL, trader text NOT NULL,
  side text NOT NULL CHECK (side IN ('buy','sell')), sol_amount numeric NOT NULL,
  token_amount numeric NOT NULL, event_at timestamptz NOT NULL, received_at timestamptz NOT NULL,
  source text NOT NULL DEFAULT 'unknown', archived_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS smart_money_trade_observations_wallet_time_idx ON analytics.smart_money_trade_observations (trader,event_at DESC);
CREATE INDEX IF NOT EXISTS smart_money_trade_observations_mint_time_idx ON analytics.smart_money_trade_observations (mint,event_at DESC);
CREATE INDEX IF NOT EXISTS smart_money_trade_observations_event_idx ON analytics.smart_money_trade_observations (event_at DESC);
CREATE TABLE IF NOT EXISTS analytics.smart_money_wallet_scores (
  wallet text PRIMARY KEY, closed_mints integer NOT NULL DEFAULT 0,
  winning_mints integer NOT NULL DEFAULT 0, losing_mints integer NOT NULL DEFAULT 0,
  estimated_realized_pnl_sol numeric NOT NULL DEFAULT 0, win_rate numeric NOT NULL DEFAULT 0,
  score numeric NOT NULL DEFAULT 0, qualified boolean NOT NULL DEFAULT false,
  last_trade_at timestamptz, source_updated_at timestamptz NOT NULL, archived_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS smart_money_wallet_scores_rank_idx ON analytics.smart_money_wallet_scores (qualified,score DESC,source_updated_at DESC);
CREATE TABLE IF NOT EXISTS analytics.smart_money_copy_signals (
  signature text PRIMARY KEY, wallet text NOT NULL, mint text NOT NULL, event_at timestamptz NOT NULL,
  wallet_score numeric NOT NULL, wallet_win_rate numeric NOT NULL,
  market_liquidity_usd numeric NOT NULL DEFAULT 0, market_volume_h1_usd numeric NOT NULL DEFAULT 0,
  status text NOT NULL DEFAULT 'shadow_only', source_created_at timestamptz,
  archived_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS smart_money_copy_signals_event_idx ON analytics.smart_money_copy_signals (event_at DESC);
CREATE INDEX IF NOT EXISTS smart_money_copy_signals_wallet_event_idx ON analytics.smart_money_copy_signals (wallet,event_at DESC);
CREATE TABLE IF NOT EXISTS analytics.archive_runs (
  batch_id uuid PRIMARY KEY, source_system text NOT NULL DEFAULT 'supabase_sniper',
  source_table text NOT NULL, started_at timestamptz NOT NULL DEFAULT now(),
  completed_at timestamptz, rows_read bigint NOT NULL DEFAULT 0, rows_inserted bigint NOT NULL DEFAULT 0,
  rows_skipped bigint NOT NULL DEFAULT 0, status text NOT NULL DEFAULT 'started'
  CHECK (status IN ('started','completed','partial','failed')),
  watermark_received_at timestamptz, error_code text
);
INSERT INTO analytics.schema_migrations(version,description)
VALUES ('20261219_001','Initial ZombieCash Sniper analytics archive schema')
ON CONFLICT(version) DO NOTHING;
INSERT INTO analytics.schema_migrations(version,description)
VALUES ('20261219_002','Add Smart Money observation archive table')
ON CONFLICT(version) DO NOTHING;
