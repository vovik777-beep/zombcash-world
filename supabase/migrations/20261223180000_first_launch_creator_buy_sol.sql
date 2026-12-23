-- Persist the creator's explicit SOL spend from the launch/create event.
-- The token amount (initial_buy) remains untouched and keeps its existing meaning.
-- First Launch reads this persisted field; no provider/RPC request is added to BUY.
BEGIN;
SET LOCAL lock_timeout='3s';

ALTER TABLE sniper.launches
  ADD COLUMN IF NOT EXISTS creator_buy_sol numeric;

DO $migration$
DECLARE
  v_definition text;
  v_old text;
  v_new text;
BEGIN
  v_definition := pg_catalog.pg_get_functiondef('public.sniper_launch_upsert(jsonb)'::regprocedure);

  v_old := 'v_status text; v_initial_buy numeric; v_market_cap numeric; v_v_sol numeric; v_v_tokens numeric;';
  v_new := 'v_status text; v_initial_buy numeric; v_creator_buy_sol numeric; v_market_cap numeric; v_v_sol numeric; v_v_tokens numeric;';
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'sniper_launch_upsert declaration anchor missing; refusing rewrite';
  END IF;
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);

  v_old := 'v_initial_buy := nullif(p_event->>''initialBuy'','''')::numeric;';
  v_new := v_old || E'\n  v_creator_buy_sol := nullif(p_event->>''creatorBuySol'','''')::numeric;\n  IF v_creator_buy_sol IS NOT NULL AND v_creator_buy_sol <= 0 THEN v_creator_buy_sol := NULL; END IF;';
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'sniper_launch_upsert initial_buy anchor missing; refusing rewrite';
  END IF;
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);

  v_old := 'source,status,initial_buy,market_cap_sol,v_sol_in_bonding_curve';
  v_new := 'source,status,initial_buy,creator_buy_sol,market_cap_sol,v_sol_in_bonding_curve';
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'sniper_launch_upsert insert columns anchor missing; refusing rewrite';
  END IF;
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);

  v_old := 'v_status,v_initial_buy,v_market_cap,v_v_sol';
  v_new := 'v_status,v_initial_buy,v_creator_buy_sol,v_market_cap,v_v_sol';
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'sniper_launch_upsert insert values anchor missing; refusing rewrite';
  END IF;
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);

  v_old := 'initial_buy=coalesce(excluded.initial_buy,sniper.launches.initial_buy),';
  v_new := v_old || E'\n    creator_buy_sol=coalesce(excluded.creator_buy_sol,sniper.launches.creator_buy_sol),';
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'sniper_launch_upsert conflict anchor missing; refusing rewrite';
  END IF;
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);

  EXECUTE v_definition;
END;
$migration$;

DO $migration$
DECLARE
  v_definition text;
  v_old text;
  v_new text;
BEGIN
  v_definition := pg_catalog.pg_get_functiondef('sniper.first_launch_buy_candidates()'::regprocedure);

  v_old := $old$
    -- Creator BUY volume, deduplicated by transaction signature, must be <= 3 SOL.
    AND coalesce((
      SELECT sum(dev_signature_buys.signature_sol)
      FROM (
        SELECT t.signature, max(t.sol_amount)::numeric AS signature_sol
        FROM sniper.token_trades t
        WHERE t.mint=f.mint
          AND t.trader=l.creator
          AND t.side='buy'
          AND t.signature IS NOT NULL
          AND t.event_at >= first_trade.first_buy_at
          AND t.event_at <= first_trade.first_buy_at + interval '3 seconds'
          AND t.event_at <= pg_catalog.clock_timestamp()
        GROUP BY t.signature
      ) dev_signature_buys
    ), 0) <= 3.0
$old$;

  v_new := $new$
    -- Prefer the creator's SOL spend captured directly from the create event.
    -- If the provider omitted it, retain the existing bounded trade-history fallback.
    AND (
      (l.creator_buy_sol > 0 AND l.creator_buy_sol < 17.0)
      OR (
        l.creator_buy_sol IS NULL
        AND coalesce((
          SELECT sum(dev_signature_buys.signature_sol)
          FROM (
            SELECT t.signature, max(t.sol_amount)::numeric AS signature_sol
            FROM sniper.token_trades t
            WHERE t.mint=f.mint
              AND t.trader=l.creator
              AND t.side='buy'
              AND t.signature IS NOT NULL
              AND t.event_at >= first_trade.first_buy_at
              AND t.event_at <= first_trade.first_buy_at + interval '3 seconds'
              AND t.event_at <= pg_catalog.clock_timestamp()
            GROUP BY t.signature
          ) dev_signature_buys
        ), 0) < 17.0
      )
    )
$new$;

  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'First Launch 3 SOL creator-volume predicate not found; refusing rewrite';
  END IF;
  IF pg_catalog.strpos(v_definition, 'l.creator_buy_sol') > 0 THEN
    RAISE EXCEPTION 'First Launch creator_buy_sol predicate already exists; refusing duplicate rewrite';
  END IF;

  v_definition := pg_catalog.replace(v_definition, v_old, v_new);
  EXECUTE v_definition;
END;
$migration$;

COMMIT;
