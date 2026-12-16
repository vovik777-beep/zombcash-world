CREATE TABLE IF NOT EXISTS sniper.feed_observations (
    provider text NOT NULL,
    signature text NOT NULL,
    mint text NOT NULL,
    side text NOT NULL CHECK (side IN ('buy','sell')),
    pool text,
    slot bigint,
    event_at timestamptz NOT NULL,
    received_at timestamptz NOT NULL,
    sol_amount numeric,
    token_amount numeric,
    price_sol numeric,
    trader text,
    source_mode text,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (provider, signature, mint, side)
);

CREATE INDEX IF NOT EXISTS feed_observations_mint_event_idx
    ON sniper.feed_observations (mint, event_at DESC);
CREATE INDEX IF NOT EXISTS feed_observations_provider_received_idx
    ON sniper.feed_observations (provider, received_at DESC);

CREATE OR REPLACE FUNCTION public.sniper_feed_observations_upsert(p_events jsonb)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
    v_count integer := 0;
BEGIN
    IF jsonb_typeof(p_events) <> 'array' THEN
        RAISE EXCEPTION 'p_events must be a JSON array';
    END IF;

    INSERT INTO sniper.feed_observations (
        provider, signature, mint, side, pool, slot, event_at, received_at,
        sol_amount, token_amount, price_sol, trader, source_mode
    )
    SELECT
        'corto',
        left(x->>'signature', 128),
        x->>'mint',
        x->>'side',
        left(x->>'pool', 48),
        NULLIF(x->>'slot','')::bigint,
        to_timestamp((x->>'event_at_ms')::double precision / 1000.0),
        to_timestamp((x->>'received_at_ms')::double precision / 1000.0),
        NULLIF(x->>'sol_amount','')::numeric,
        NULLIF(x->>'token_amount','')::numeric,
        NULLIF(x->>'price_sol','')::numeric,
        left(x->>'trader',64),
        left(x->>'source_mode',32)
    FROM jsonb_array_elements(p_events) x
    WHERE x->>'provider' = 'corto'
      AND x->>'side' IN ('buy','sell')
      AND length(x->>'mint') BETWEEN 32 AND 44
      AND length(x->>'signature') BETWEEN 1 AND 128
      AND (x->>'event_at_ms') ~ '^[0-9]+$'
      AND (x->>'received_at_ms') ~ '^[0-9]+$'
      AND NULLIF(x->>'price_sol','') IS NOT NULL
    ON CONFLICT (provider, signature, mint, side) DO UPDATE SET
        event_at = EXCLUDED.event_at,
        received_at = LEAST(sniper.feed_observations.received_at, EXCLUDED.received_at),
        sol_amount = COALESCE(EXCLUDED.sol_amount, sniper.feed_observations.sol_amount),
        token_amount = COALESCE(EXCLUDED.token_amount, sniper.feed_observations.token_amount),
        price_sol = COALESCE(EXCLUDED.price_sol, sniper.feed_observations.price_sol),
        trader = COALESCE(EXCLUDED.trader, sniper.feed_observations.trader),
        pool = COALESCE(EXCLUDED.pool, sniper.feed_observations.pool),
        slot = COALESCE(EXCLUDED.slot, sniper.feed_observations.slot),
        source_mode = COALESCE(EXCLUDED.source_mode, sniper.feed_observations.source_mode);

    GET DIAGNOSTICS v_count = ROW_COUNT;
    RETURN jsonb_build_object('upserted', v_count);
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_feed_observations_upsert(jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_feed_observations_upsert(jsonb) TO service_role;
GRANT SELECT, INSERT, UPDATE ON sniper.feed_observations TO service_role;
