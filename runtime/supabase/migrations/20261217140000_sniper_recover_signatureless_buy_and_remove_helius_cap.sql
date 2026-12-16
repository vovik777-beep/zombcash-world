-- Include signatureless BUY broadcasts in the same cautious chain-history
-- reconciliation path as SELLs. They remain locked until a unique matching
-- confirmed wallet transaction is found; no replacement order is submitted.
CREATE OR REPLACE FUNCTION public.sniper_live_unknown_orders()
RETURNS TABLE(
  order_id uuid,
  telegram_id bigint,
  mint text,
  side text,
  signature text,
  chain_slot bigint,
  created_at timestamp with time zone
)
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
  SELECT o.id,o.telegram_id,o.mint,o.side,o.signature,o.chain_slot,o.created_at
    FROM sniper.live_orders o
   WHERE (
     (o.status = 'unknown' AND (o.signature IS NULL OR o.signature <> ''))
     OR (
       o.status = 'broadcasting'
       AND o.side IN ('buy','sell')
       AND o.signature IS NULL
       AND o.created_at <= pg_catalog.now() - interval '180 seconds'
     )
   )
     AND (
       o.unknown_reconciled_at IS NULL
       OR o.unknown_reconciled_at < pg_catalog.now() - interval '15 seconds'
     )
   ORDER BY coalesce(o.unknown_reconciled_at,o.updated_at) ASC
   LIMIT 10;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_live_order_unknown_reconciliation_touch(p_order_id uuid)
RETURNS void
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
  UPDATE sniper.live_orders
     SET unknown_reconciled_at = pg_catalog.now()
   WHERE id = p_order_id
     AND (
       (status = 'unknown' AND signature IS NOT NULL)
       OR (status = 'broadcasting' AND side IN ('buy','sell') AND signature IS NULL)
     );
$function$;

-- No ZombieCash-side daily/monthly Helius usage cap. The provider's own plan
-- remains authoritative; continue requesting until Helius itself rate-limits.
CREATE OR REPLACE FUNCTION public.sniper_helius_budget_consume(
  p_bytes bigint DEFAULT 0,
  p_lookup boolean DEFAULT false
)
RETURNS jsonb
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
  SELECT pg_catalog.jsonb_build_object(
    'allowed', true,
    'providerQuotaEnforcedRemotely', true,
    'bytesRequested', greatest(0,coalesce(p_bytes,0)),
    'lookupRequested', coalesce(p_lookup,false)
  );
$function$;

REVOKE ALL ON FUNCTION public.sniper_helius_budget_consume(bigint, boolean) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_helius_budget_consume(bigint, boolean) TO service_role;
