-- Recover First Launch strategy from its explicit candidate-feed and route
-- identifiers; do not infer strategies for unattributed legacy positions.
BEGIN;
SET LOCAL lock_timeout = '3s';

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

  IF NULLIF(NEW.source_attribution ->> 'strategy', '') IS NULL
     AND NEW.source_attribution ->> 'candidate_feed' = 'sniper_first_launch_event_candidates'
     AND NEW.source_attribution ->> 'execution_route' = 'first_launch_pumpportal' THEN
    NEW.source_attribution := NEW.source_attribution || jsonb_build_object('strategy', 'first_launch');
  END IF;

  IF NEW.history_entry_strategy IS NULL THEN
    NEW.history_entry_strategy := NULLIF(NEW.source_attribution ->> 'strategy', '');
  END IF;
  RETURN NEW;
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_position_copy_source_attribution()
  FROM PUBLIC, anon, authenticated;

UPDATE sniper.live_orders o
   SET source_attribution = COALESCE(o.source_attribution, '{}'::jsonb)
                            || jsonb_build_object('strategy', 'first_launch')
 WHERE o.side = 'buy'
   AND o.source_attribution ->> 'candidate_feed' = 'sniper_first_launch_event_candidates'
   AND o.source_attribution ->> 'execution_route' = 'first_launch_pumpportal'
   AND NULLIF(o.source_attribution ->> 'strategy', '') IS NULL;

UPDATE sniper.positions p
   SET source_attribution = COALESCE(p.source_attribution, '{}'::jsonb)
                            || jsonb_build_object('strategy', 'first_launch'),
       history_entry_strategy = 'first_launch'
 WHERE p.history_entry_strategy IS NULL
   AND p.source_attribution ->> 'candidate_feed' = 'sniper_first_launch_event_candidates'
   AND p.source_attribution ->> 'execution_route' = 'first_launch_pumpportal'
   AND NULLIF(p.source_attribution ->> 'strategy', '') IS NULL;

NOTIFY pgrst, 'reload schema';
COMMIT;
