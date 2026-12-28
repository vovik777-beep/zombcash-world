-- Apply the existing vertical-exhaustion decision to Pre-Launch entries and
-- persist strategy attribution in the position history field.
BEGIN;
SET LOCAL lock_timeout = '3s';

CREATE OR REPLACE FUNCTION public.sniper_pre_launch_vertical_reversal_guard(
  p_mint text,
  p_source_details jsonb DEFAULT '{}'::jsonb
)
RETURNS TABLE(action text, reason text)
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
  WITH latest_independent_buy AS MATERIALIZED (
    SELECT jsonb_build_object(
             'event_at', t.event_at,
             'price_sol', t.price_sol
           ) AS candidate_entry
      FROM sniper.token_trades t
     WHERE t.mint = p_mint
       AND t.side = 'buy'
       AND t.signature IS NOT NULL
       AND t.trader IS NOT NULL
       AND t.price_sol > 0
       AND t.event_at BETWEEN pg_catalog.now() - interval '5 seconds' AND pg_catalog.now()
       AND t.received_at BETWEEN pg_catalog.now() - interval '5 seconds' AND pg_catalog.now()
       AND t.trader IS DISTINCT FROM (
         SELECT l.creator
           FROM sniper.launches l
          WHERE l.mint = p_mint
            AND l.creator IS NOT NULL
          ORDER BY l.event_at ASC
          LIMIT 1
       )
     ORDER BY t.event_at DESC, t.id DESC
     LIMIT 1
  ),
  enriched AS (
    SELECT coalesce(p_source_details, '{}'::jsonb)
           || jsonb_build_object(
                '_candidate_entry',
                (SELECT candidate_entry FROM latest_independent_buy)
              ) AS details
  )
  SELECT g.action, g.reason
    FROM enriched e
    CROSS JOIN LATERAL public.sniper_live_vertical_reversal_guard(
      p_mint, e.details
    ) g
   WHERE p_mint IS NOT NULL
     AND p_mint <> ''
     AND pg_catalog.jsonb_typeof(coalesce(p_source_details, '{}'::jsonb)) = 'object';
$function$;

REVOKE ALL ON FUNCTION public.sniper_pre_launch_vertical_reversal_guard(text,jsonb)
  FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_pre_launch_vertical_reversal_guard(text,jsonb)
  TO service_role;

CREATE OR REPLACE FUNCTION public.sniper_live_position_copy_source_attribution()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
BEGIN
  IF NEW.entry_order_id IS NOT NULL THEN
    SELECT COALESCE(o.source_attribution, '{}'::jsonb)
      INTO NEW.source_attribution
      FROM sniper.live_orders o
     WHERE o.id = NEW.entry_order_id
       AND o.side = 'buy'
       AND o.telegram_id = NEW.telegram_id
       AND o.wallet_id = NEW.wallet_id;
    NEW.source_attribution := COALESCE(NEW.source_attribution, '{}'::jsonb);
  END IF;

  -- Persist only the strategy explicitly attached to the entry order.
  -- Never infer a source for legacy rows with empty attribution.
  IF NEW.history_entry_strategy IS NULL THEN
    NEW.history_entry_strategy := NULLIF(NEW.source_attribution ->> 'strategy', '');
  END IF;
  RETURN NEW;
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_position_copy_source_attribution()
  FROM PUBLIC, anon, authenticated;

UPDATE sniper.positions p
   SET history_entry_strategy = NULLIF(p.source_attribution ->> 'strategy', '')
 WHERE p.history_entry_strategy IS NULL
   AND NULLIF(p.source_attribution ->> 'strategy', '') IS NOT NULL;

NOTIFY pgrst, 'reload schema';
COMMIT;
