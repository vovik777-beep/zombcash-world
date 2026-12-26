-- Recover early-entry candidate throughput without weakening execution safety.
-- Keep DEV, Mayhem, liquidity verification, route simulation, cost caps, slots,
-- source attribution and all SELL logic unchanged.
BEGIN;
SET LOCAL lock_timeout='3s';
SET LOCAL statement_timeout='20s';

DO $entry_recovery$
DECLARE
  v_dex text;
  v_dex_new text;
  v_boost text;
  v_boost_new text;
  v_mux text;
  v_mux_new text;
  v_first_rpc text;
  v_first_rpc_new text;
  v_first_candidates text;
  v_first_candidates_new text;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_live_dex_entry_candidates()'::pg_catalog.regprocedure
  ) INTO v_dex;
  v_dex_new := v_dex;

  -- Ease only the early signal thresholds. Keep two independent buyers,
  -- buy-side dominance, fresh last BUY, and the 20% upper impulse ceiling.
  IF pg_catalog.strpos(v_dex, 'd.liquidity_usd >= 2000') = 0
     OR pg_catalog.strpos(v_dex, 'd.volume_h1_usd >= 1500') = 0
     OR pg_catalog.strpos(v_dex, 'coalesce(d.buys_m5,0) >= 2') = 0
     OR pg_catalog.strpos(v_dex, 'd.change_m5_pct BETWEEN 0.3 AND 12') = 0
     OR pg_catalog.strpos(v_dex, 'f.buy_sol>=greatest(0.02::numeric,1.5*f.sell_sol)') = 0
     OR pg_catalog.strpos(v_dex, 'f.top_buy<=0.65*f.buy_sol') = 0
     OR pg_catalog.strpos(v_dex, 'f.last_price BETWEEN f.initial_buy_price*1.005 AND f.initial_buy_price*1.12') = 0
     OR pg_catalog.strpos(v_dex, 'f.buy_sol >= 1.5*f.sell_sol') = 0
     OR pg_catalog.strpos(v_dex, 'f.last_price BETWEEN f.initial_buy_price*1.008 AND f.initial_buy_price*1.12') = 0 THEN
    RAISE EXCEPTION 'Unexpected DEX candidate definition; refusing threshold update';
  END IF;

  v_dex_new := pg_catalog.replace(v_dex_new, 'd.liquidity_usd >= 2000', 'd.liquidity_usd >= 1500');
  v_dex_new := pg_catalog.replace(v_dex_new, 'd.volume_h1_usd >= 1500', 'd.volume_h1_usd >= 750');
  v_dex_new := pg_catalog.replace(v_dex_new, 'coalesce(d.buys_m5,0) >= 2', 'coalesce(d.buys_m5,0) >= 1');
  v_dex_new := pg_catalog.replace(v_dex_new, 'd.change_m5_pct BETWEEN 0.3 AND 12', 'd.change_m5_pct BETWEEN 0.1 AND 20');
  v_dex_new := pg_catalog.replace(v_dex_new,
    'f.buy_sol>=greatest(0.02::numeric,1.5*f.sell_sol)',
    'f.buy_sol>=greatest(0.01::numeric,1.25*f.sell_sol)');
  v_dex_new := pg_catalog.replace(v_dex_new, 'f.top_buy<=0.65*f.buy_sol', 'f.top_buy<=0.80*f.buy_sol');
  v_dex_new := pg_catalog.replace(v_dex_new,
    'f.last_price BETWEEN f.initial_buy_price*1.005 AND f.initial_buy_price*1.12',
    'f.last_price BETWEEN f.initial_buy_price*1.002 AND f.initial_buy_price*1.20');
  v_dex_new := pg_catalog.replace(v_dex_new,
    'f.buy_sol >= 1.5*f.sell_sol', 'f.buy_sol >= 1.25*f.sell_sol');
  v_dex_new := pg_catalog.replace(v_dex_new,
    'f.last_price BETWEEN f.initial_buy_price*1.008 AND f.initial_buy_price*1.12',
    'f.last_price BETWEEN f.initial_buy_price*1.002 AND f.initial_buy_price*1.20');

  IF v_dex_new = v_dex
     OR pg_catalog.strpos(v_dex_new, 'd.liquidity_usd >= 1500') = 0
     OR pg_catalog.strpos(v_dex_new, 'd.volume_h1_usd >= 750') = 0
     OR pg_catalog.strpos(v_dex_new, 'coalesce(d.buys_m5,0) >= 1') = 0
     OR pg_catalog.strpos(v_dex_new, 'f.buyers>=2') = 0
     OR pg_catalog.strpos(v_dex_new, 'f.top_buy<=0.80*f.buy_sol') = 0 THEN
    RAISE EXCEPTION 'DEX candidate threshold update did not validate';
  END IF;
  EXECUTE v_dex_new;

  -- Boost/Listing previously exposed last_seen_at as entry_at even though its
  -- SQL authorization also required a fresh liquidity observation. Return the
  -- older timestamp so the worker can reject expiry before calling order-prepare.
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_live_boost_listing_entry_candidates()'::pg_catalog.regprocedure
  ) INTO v_boost;
  IF pg_catalog.strpos(v_boost, 'SELECT c.mint, c.first_seen_at, c.last_seen_at, c.source_keys,') = 0
     OR pg_catalog.strpos(v_boost, E'       c.last_seen_at,\n       NULL::numeric,') = 0 THEN
    RAISE EXCEPTION 'Unexpected Boost/Listing candidate projection';
  END IF;
  -- Carry liquidity_observed_at out of the CTE; the deployed function
  -- filtered on the base table but then referenced the missing CTE column
  -- in its outer SELECT, causing every Boost/Listing candidate RPC to return HTTP 400.
  v_boost_new := pg_catalog.replace(
    v_boost,
    'SELECT c.mint, c.first_seen_at, c.last_seen_at, c.source_keys,',
    'SELECT c.mint, c.first_seen_at, c.last_seen_at, c.liquidity_observed_at, c.source_keys,'
  );
  v_boost_new := pg_catalog.replace(
    v_boost_new,
    E'       c.last_seen_at,\n       NULL::numeric,',
    E'       least(c.last_seen_at, c.liquidity_observed_at),\n       NULL::numeric,'
  );
  IF v_boost_new = v_boost
     OR pg_catalog.strpos(v_boost_new, 'least(c.last_seen_at, c.liquidity_observed_at)') = 0 THEN
    RAISE EXCEPTION 'Boost/Listing freshness projection update failed';
  END IF;
  EXECUTE v_boost_new;

  -- MUX provenance must continue to include source signals observed by
  -- last_seen_at, not by the older liquidity timestamp used for freshness.
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_live_entry_candidates_mux_v2()'::pg_catalog.regprocedure
  ) INTO v_mux;
  IF pg_catalog.length(v_mux) - pg_catalog.length(pg_catalog.replace(v_mux, '<= m.entry_at', ''))
       <> 2 * pg_catalog.length('<= m.entry_at') THEN
    RAISE EXCEPTION 'Unexpected source-aware MUX timestamp predicates';
  END IF;
  v_mux_new := pg_catalog.replace(
    v_mux,
    '<= m.entry_at',
    '<= CASE WHEN m.execution_route = ''boost_listing'' THEN dcc.last_seen_at ELSE m.entry_at END'
  );
  IF v_mux_new = v_mux
     OR pg_catalog.strpos(v_mux_new, 'THEN dcc.last_seen_at ELSE m.entry_at END') = 0 THEN
    RAISE EXCEPTION 'Source-aware MUX freshness rewrite failed';
  END IF;
  EXECUTE v_mux_new;

  -- First Launch waits for the full three-second BUY observation window.
  -- Allow queue/DB scheduling delay while retaining a tight event-age ceiling.
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_first_launch_event_candidates(jsonb,text)'::pg_catalog.regprocedure
  ) INTO v_first_rpc;
  IF pg_catalog.strpos(v_first_rpc, 'clock_timestamp()-interval ''25 seconds''') = 0 THEN
    RAISE EXCEPTION 'Unexpected First Launch event-ingest freshness predicate';
  END IF;
  v_first_rpc_new := pg_catalog.replace(
    v_first_rpc,
    'clock_timestamp()-interval ''25 seconds''',
    'clock_timestamp()-interval ''35 seconds'''
  );
  IF v_first_rpc_new = v_first_rpc THEN
    RAISE EXCEPTION 'First Launch event-ingest freshness update failed';
  END IF;
  EXECUTE v_first_rpc_new;

  SELECT pg_catalog.pg_get_functiondef(
    'sniper.first_launch_buy_candidates()'::pg_catalog.regprocedure
  ) INTO v_first_candidates;
  IF pg_catalog.strpos(v_first_candidates, 'f.received_at BETWEEN now()-interval ''25 seconds'' AND now()+interval ''5 seconds''') = 0
     OR pg_catalog.strpos(v_first_candidates, 'f.event_at BETWEEN now()-interval ''5 seconds'' AND now()') = 0 THEN
    RAISE EXCEPTION 'Unexpected First Launch candidate time windows';
  END IF;
  v_first_candidates_new := pg_catalog.replace(
    v_first_candidates,
    'f.received_at BETWEEN now()-interval ''25 seconds'' AND now()+interval ''5 seconds''',
    'f.received_at BETWEEN now()-interval ''35 seconds'' AND now()+interval ''5 seconds'''
  );
  v_first_candidates_new := pg_catalog.replace(
    v_first_candidates_new,
    'f.event_at BETWEEN now()-interval ''5 seconds'' AND now()',
    'f.event_at BETWEEN now()-interval ''12 seconds'' AND now()'
  );
  IF v_first_candidates_new = v_first_candidates
     OR pg_catalog.strpos(v_first_candidates_new, 'f.event_at BETWEEN now()-interval ''12 seconds'' AND now()') = 0 THEN
    RAISE EXCEPTION 'First Launch candidate time-window update failed';
  END IF;
  EXECUTE v_first_candidates_new;
END
$entry_recovery$;

COMMIT;
