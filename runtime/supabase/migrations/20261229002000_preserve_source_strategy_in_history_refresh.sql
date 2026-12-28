-- Keep explicit strategy attribution authoritative when history metadata refreshes.
-- Route fallbacks remain for legacy rows that have no explicit strategy.
BEGIN;
SET LOCAL lock_timeout = '3s';

CREATE OR REPLACE FUNCTION public.sniper_position_history_metadata_refresh(p_position_id uuid)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
BEGIN
  UPDATE sniper.positions p
     SET history_token_name = (
           SELECT coalesce(l.token_name, l.token_symbol) FROM sniper.launches l
           WHERE l.mint = p.mint ORDER BY l.event_at DESC NULLS LAST LIMIT 1
         ),
         history_token_symbol = (
           SELECT l.token_symbol FROM sniper.launches l
           WHERE l.mint = p.mint ORDER BY l.event_at DESC NULLS LAST LIMIT 1
         ),
         history_entry_strategy = CASE
           WHEN NULLIF(p.source_attribution ->> 'strategy', '') IS NOT NULL
             THEN NULLIF(p.source_attribution ->> 'strategy', '')
           WHEN p.source_attribution ->> 'candidate_feed' = 'sniper_first_launch_event_candidates'
             AND p.source_attribution ->> 'execution_route' = 'first_launch_pumpportal'
             THEN 'first_launch'
           WHEN p.source_attribution ->> 'execution_route' = 'jupiter' THEN 'dex'
           WHEN p.source_attribution ->> 'execution_route' = 'pump' THEN 'pump'
           WHEN p.source_attribution ->> 'execution_route' = 'boost_listing' THEN 'boost_listing'
           WHEN EXISTS (SELECT 1 FROM sniper.dex_entry_orders dr
                        WHERE dr.order_id = p.entry_order_id AND dr.telegram_id = p.telegram_id) THEN 'dex'
           ELSE NULL
         END,
         history_dex_idle_exit_seconds = CASE
           WHEN EXISTS (SELECT 1 FROM sniper.dex_entry_orders dr
                        WHERE dr.order_id = p.entry_order_id AND dr.telegram_id = p.telegram_id)
           THEN coalesce((SELECT ds.idle_exit_seconds
                          FROM sniper.dex_live_settings ds WHERE ds.telegram_id = p.telegram_id), 60)
           ELSE NULL
         END
   WHERE p.id = p_position_id;
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_position_history_metadata_refresh(uuid)
  FROM PUBLIC, anon, authenticated;

-- The prior source_attribution update invokes the AFTER trigger above, which
-- refreshes the history strategy. Backfill directly as well, limited to rows
-- carrying explicit source metadata so unrelated legacy rows remain untouched.
UPDATE sniper.positions p
   SET history_entry_strategy = COALESCE(
         NULLIF(p.source_attribution ->> 'strategy', ''),
         CASE
           WHEN p.source_attribution ->> 'candidate_feed' = 'sniper_first_launch_event_candidates'
             AND p.source_attribution ->> 'execution_route' = 'first_launch_pumpportal'
             THEN 'first_launch'
         END
       )
 WHERE p.history_entry_strategy IS DISTINCT FROM COALESCE(
         NULLIF(p.source_attribution ->> 'strategy', ''),
         CASE
           WHEN p.source_attribution ->> 'candidate_feed' = 'sniper_first_launch_event_candidates'
             AND p.source_attribution ->> 'execution_route' = 'first_launch_pumpportal'
             THEN 'first_launch'
         END
       )
   AND (
     NULLIF(p.source_attribution ->> 'strategy', '') IS NOT NULL
     OR (
       p.source_attribution ->> 'candidate_feed' = 'sniper_first_launch_event_candidates'
       AND p.source_attribution ->> 'execution_route' = 'first_launch_pumpportal'
     )
   );

NOTIFY pgrst, 'reload schema';
COMMIT;
