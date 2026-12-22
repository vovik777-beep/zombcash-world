-- Durable, bounded retry bookkeeping for first-BUY market-data enrichment.
-- This does not capture trades, alter candidate filters, or touch order execution.
BEGIN;
SET LOCAL lock_timeout='3s';

ALTER TABLE sniper.first_launch_buys
  ADD COLUMN IF NOT EXISTS enrichment_attempts integer NOT NULL DEFAULT 0,
  ADD COLUMN IF NOT EXISTS enrichment_last_attempt_at timestamptz;

CREATE OR REPLACE FUNCTION public.sniper_first_launch_enrichment_claim_batch(p_limit integer DEFAULT 16)
RETURNS TABLE(
  mint text, signature text, creator text, trader text, launch_source text,
  launch_at timestamptz, event_at timestamptz, sol_amount numeric,
  price_sol numeric, market_cap_sol numeric
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
  IF NOT sniper.first_buy_only_active() THEN RETURN; END IF;
  IF p_limit IS NULL OR p_limit<1 OR p_limit>16 THEN
    RAISE EXCEPTION 'invalid_first_launch_enrichment_limit';
  END IF;
  RETURN QUERY
  WITH due AS (
    SELECT f.mint
    FROM sniper.first_launch_buys f
    WHERE f.aggregator_at IS NULL
      AND f.received_at>=clock_timestamp()-interval '25 seconds'
      AND f.event_at>=clock_timestamp()-interval '25 seconds'
      AND f.event_at<=clock_timestamp()+interval '2 seconds'
      AND f.enrichment_attempts<4
      AND (f.enrichment_last_attempt_at IS NULL
           OR f.enrichment_last_attempt_at<=clock_timestamp()-interval '3 seconds')
    ORDER BY f.received_at DESC
    LIMIT p_limit
    FOR UPDATE SKIP LOCKED
  ), claimed AS (
    UPDATE sniper.first_launch_buys f
    SET enrichment_attempts=f.enrichment_attempts+1,
        enrichment_last_attempt_at=clock_timestamp()
    FROM due
    WHERE f.mint=due.mint
    RETURNING f.mint,f.signature,f.creator,f.trader,f.launch_source,
              f.launch_at,f.event_at,f.sol_amount,f.price_sol,f.market_cap_sol
  )
  SELECT c.mint,c.signature,c.creator,c.trader,c.launch_source,
         c.launch_at,c.event_at,c.sol_amount,c.price_sol,c.market_cap_sol
  FROM claimed c;
END;
$$;

REVOKE ALL ON FUNCTION public.sniper_first_launch_enrichment_claim_batch(integer) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_first_launch_enrichment_claim_batch(integer) TO service_role;
COMMIT;
