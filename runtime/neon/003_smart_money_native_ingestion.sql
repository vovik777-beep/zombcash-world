-- Native Smart Money observations and wallet scoring in Neon.
-- This does not change Supabase or the existing Sniper trade persistence path.
CREATE TABLE IF NOT EXISTS analytics.smart_money_trade_observations (
  signature text PRIMARY KEY,
  mint text NOT NULL,
  wallet text NOT NULL,
  side text NOT NULL CHECK (side IN ('buy','sell')),
  sol_amount numeric NOT NULL CHECK (sol_amount > 0),
  token_amount numeric NOT NULL CHECK (token_amount > 0),
  event_at timestamptz NOT NULL,
  source text NOT NULL DEFAULT 'unknown',
  received_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS smart_money_observations_wallet_time_idx
  ON analytics.smart_money_trade_observations(wallet,event_at DESC);
CREATE INDEX IF NOT EXISTS smart_money_observations_mint_time_idx
  ON analytics.smart_money_trade_observations(mint,event_at DESC);
CREATE INDEX IF NOT EXISTS smart_money_observations_recent_idx
  ON analytics.smart_money_trade_observations(event_at DESC);

CREATE TABLE IF NOT EXISTS analytics.smart_money_wallet_scores (
  wallet text PRIMARY KEY,
  closed_mints integer NOT NULL DEFAULT 0,
  winning_mints integer NOT NULL DEFAULT 0,
  losing_mints integer NOT NULL DEFAULT 0,
  estimated_realized_pnl_sol numeric NOT NULL DEFAULT 0,
  win_rate numeric NOT NULL DEFAULT 0,
  score numeric NOT NULL DEFAULT 0,
  qualified boolean NOT NULL DEFAULT false,
  last_trade_at timestamptz,
  updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS smart_money_wallet_scores_rank_idx
  ON analytics.smart_money_wallet_scores(qualified,score DESC,updated_at DESC);

CREATE OR REPLACE FUNCTION analytics.refresh_smart_money_scores()
RETURNS TABLE(source_observations integer, qualified_wallets integer, copy_signals integer)
LANGUAGE plpgsql
AS $$
DECLARE
  v_observations integer := 0;
  v_wallets integer := 0;
  v_signals integer := 0;
BEGIN
  UPDATE analytics.smart_money_wallet_scores SET qualified=false WHERE qualified=true;

  WITH per_mint AS (
    SELECT wallet,mint,
      sum(token_amount) FILTER (WHERE side='buy') AS bought_tokens,
      sum(sol_amount) FILTER (WHERE side='buy') AS buy_sol,
      sum(token_amount) FILTER (WHERE side='sell') AS sold_tokens,
      sum(sol_amount) FILTER (WHERE side='sell') AS sell_sol,
      max(event_at) AS last_trade_at
    FROM (
      SELECT wallet,mint,side,sol_amount,token_amount,event_at
      FROM analytics.smart_money_trade_observations
      WHERE event_at >= now()-interval '30 days'
      ORDER BY event_at DESC
      LIMIT 250000
    ) recent
    GROUP BY wallet,mint
    HAVING sum(token_amount) FILTER (WHERE side='buy') > 0
       AND sum(token_amount) FILTER (WHERE side='sell') > 0
  ), closed AS (
    SELECT wallet,mint,last_trade_at,
      least(bought_tokens,sold_tokens) *
      (sell_sol/nullif(sold_tokens,0)-buy_sol/nullif(bought_tokens,0)) AS pnl
    FROM per_mint
  ), ranked AS (
    SELECT wallet,count(*)::integer AS closed_mints,
      count(*) FILTER (WHERE pnl>0)::integer AS wins,
      count(*) FILTER (WHERE pnl<0)::integer AS losses,
      sum(pnl) AS pnl,max(last_trade_at) AS last_trade_at
    FROM closed GROUP BY wallet
  ), upserted AS (
    INSERT INTO analytics.smart_money_wallet_scores
      (wallet,closed_mints,winning_mints,losing_mints,estimated_realized_pnl_sol,
       win_rate,score,qualified,last_trade_at,updated_at)
    SELECT wallet,closed_mints,wins,losses,pnl,
      wins::numeric/greatest(closed_mints,1),
      round((wins::numeric/greatest(closed_mints,1))*100
        + least(closed_mints,200)*0.1
        + greatest(least(pnl,1),-1)*10,2),
      closed_mints>=30
        AND wins::numeric/greatest(closed_mints,1)>=0.55
        AND pnl>0,
      last_trade_at,now()
    FROM ranked
    ON CONFLICT(wallet) DO UPDATE SET
      closed_mints=EXCLUDED.closed_mints,winning_mints=EXCLUDED.winning_mints,
      losing_mints=EXCLUDED.losing_mints,estimated_realized_pnl_sol=EXCLUDED.estimated_realized_pnl_sol,
      win_rate=EXCLUDED.win_rate,score=EXCLUDED.score,qualified=EXCLUDED.qualified,
      last_trade_at=EXCLUDED.last_trade_at,updated_at=EXCLUDED.updated_at
    RETURNING 1
  )
  SELECT count(*)::integer INTO v_wallets FROM upserted;

  INSERT INTO analytics.smart_money_copy_signals
    (signature,wallet,mint,event_at,wallet_score,wallet_win_rate,
     market_liquidity_usd,market_volume_h1_usd,status,source_created_at)
  SELECT o.signature,o.wallet,o.mint,o.event_at,s.score,s.win_rate,0,0,'shadow_only',now()
  FROM analytics.smart_money_trade_observations o
  JOIN analytics.smart_money_wallet_scores s ON s.wallet=o.wallet AND s.qualified
  WHERE o.side='buy' AND o.event_at>=now()-interval '180 seconds'
  ON CONFLICT(signature) DO NOTHING;
  GET DIAGNOSTICS v_signals = ROW_COUNT;

  DELETE FROM analytics.smart_money_trade_observations
   WHERE event_at < now()-interval '30 days';
  SELECT count(*)::integer INTO v_observations
    FROM analytics.smart_money_trade_observations
   WHERE event_at >= now()-interval '30 days';

  RETURN QUERY SELECT v_observations,v_wallets,v_signals;
END;
$$;

REVOKE ALL ON analytics.smart_money_trade_observations,
  analytics.smart_money_wallet_scores FROM PUBLIC;
