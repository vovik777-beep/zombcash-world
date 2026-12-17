-- Expose all tracked Live positions that may be exited manually.
-- The API still verifies the authenticated account, managed wallet, confirmed
-- chain balance, pending-order lock, fresh quote and unsigned simulation.
-- No untracked wallet mint is made sellable by this function.
CREATE OR REPLACE FUNCTION public.sniper_live_parked_positions(p_telegram_id bigint)
RETURNS jsonb
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path TO ''
AS $function$
  SELECT coalesce(
    pg_catalog.jsonb_agg(
      pg_catalog.jsonb_build_object(
        'position_id',p.id,
        'telegram_id',p.telegram_id,
        'wallet_id',p.wallet_id,
        'mint',p.mint,
        'token_symbol',p.token_symbol,
        'quantity',p.quantity,
        'invested_sol',p.invested_sol,
        'realized_proceeds_sol',p.realized_proceeds_sol,
        'total_fees_sol',p.total_fees_sol,
        'net_pnl_sol',p.net_pnl_sol,
        'position_status',p.status,
        'parked_at',p.parked_at,
        'parked_reason',p.parked_reason,
        'last_exit_order_id',p.last_exit_order_id,
        'latest_sell_status',o.status,
        'latest_sell_error_code',o.error_code,
        'latest_sell_signature',o.signature,
        'latest_sell_created_at',o.created_at,
        'latest_sell_fill_exists',coalesce(o.fill_exists,false)
      ) ORDER BY coalesce(p.parked_at,p.opened_at) DESC NULLS LAST
    ),
    '[]'::jsonb
  )
  FROM sniper.positions p
  LEFT JOIN LATERAL (
    SELECT lo.status,lo.error_code,lo.signature,lo.created_at,
           EXISTS(SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=lo.id) AS fill_exists
      FROM sniper.live_orders lo
     WHERE lo.telegram_id=p.telegram_id
       AND lo.wallet_id=p.wallet_id
       AND lo.mint=p.mint
       AND lo.side='sell'
     ORDER BY lo.created_at DESC,lo.id DESC
     LIMIT 1
  ) o ON true
  WHERE p.telegram_id=p_telegram_id
    AND p.status IN ('open','parked')
    AND p.quantity > 0;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_parked_positions(bigint) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_parked_positions(bigint) TO service_role;
