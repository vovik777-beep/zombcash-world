-- Production migration applied as 20261219180754.
-- Protect the exit path from unsigned-preflight stalls and invalid disabled-account attempts.
SET LOCAL lock_timeout='3s';

CREATE OR REPLACE FUNCTION public.sniper_live_exit_retry_allowed(p_order_id uuid, p_cooldown_seconds integer DEFAULT 30)
 RETURNS boolean
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE
  v_status text;
  v_side text;
  v_created_at timestamptz;
  v_error_code text;
  v_updated_at timestamptz;
  v_signature text;
  v_cooldown_seconds integer := greatest(1, least(coalesce(p_cooldown_seconds, 30), 900));
BEGIN
  IF p_order_id IS NULL THEN RETURN true; END IF;

  SELECT o.status, o.side, o.created_at, o.error_code, o.updated_at, o.signature
    INTO v_status, v_side, v_created_at, v_error_code, v_updated_at, v_signature
    FROM sniper.live_orders o
   WHERE o.id = p_order_id;

  IF NOT FOUND OR v_side <> 'sell' THEN RETURN false; END IF;

  IF v_status = 'confirmed' THEN
    RETURN EXISTS (
      SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id = p_order_id
    );
  END IF;

  -- The reconciler has already waited 180s and observed no signature or
  -- getTransaction result. Do not make this terminal SELL wait the remainder
  -- of a generic 300s rejection cooldown. Re-preflight and balance checks
  -- remain mandatory in the caller; all other failure paths retain cooldown.
  IF v_status = 'failed'
     AND v_error_code = 'signature_absent_after_blockhash_expiry'
     AND v_signature IS NOT NULL THEN
    RETURN v_created_at <= pg_catalog.now() - interval '180 seconds'
       AND v_updated_at <= pg_catalog.now() - interval '5 seconds';
  END IF;

  -- Only a signed SELL proven failed at confirmed/finalized commitment may
  -- recover early. Limit fast recovery to one per mint/wallet per rolling
  -- minute; repeated failures retain the existing generic cooldown.
  IF v_status = 'failed'
     AND v_error_code = 'confirmed_sell_chain_failure'
     AND v_signature IS NOT NULL
     AND v_updated_at <= pg_catalog.now() - interval '5 seconds'
     AND (SELECT count(*)
          FROM sniper.live_orders recent
          JOIN sniper.live_orders target ON target.id=p_order_id
          WHERE recent.telegram_id=target.telegram_id
            AND recent.wallet_id=target.wallet_id
            AND recent.mint=target.mint
            AND recent.side='sell'
            AND recent.status='failed'
            AND recent.error_code='confirmed_sell_chain_failure'
            AND recent.updated_at>=pg_catalog.now()-interval '60 seconds'
         ) <= 1 THEN
    RETURN true;
  END IF;

  -- Both codes are thrown by unsigned simulation before signing or sending.
  -- No chain outcome is possible when this exact preflight error has no signature.
  -- Allow bounded re-quote/balance-checked retries; never shorten unknown/signed gates.
  IF v_status = 'failed'
     AND v_signature IS NULL
     AND v_error_code IN ('shrine_sell_preflight_failed','jupiter_sell_preflight_failed')
     AND v_updated_at <= pg_catalog.now() - interval '15 seconds'
     AND (SELECT count(*)
          FROM sniper.live_orders recent
          JOIN sniper.live_orders target ON target.id=p_order_id
          WHERE recent.telegram_id=target.telegram_id
            AND recent.wallet_id=target.wallet_id
            AND recent.mint=target.mint
            AND recent.side='sell'
            AND recent.status='failed'
            AND recent.signature IS NULL
            AND recent.error_code IN ('shrine_sell_preflight_failed','jupiter_sell_preflight_failed')
            AND recent.updated_at>=pg_catalog.now()-interval '60 seconds') <= 2 THEN
    RETURN true;
  END IF;

  IF v_status = 'failed'
     AND v_error_code = 'pump_program_overflow_6024_after_fresh_quote' THEN
    -- Automatic retries are allowed only after the caller's full cooldown;
    -- PR #176 adds fresh multi-pool simulation before any new broadcast.
    RETURN v_created_at <= pg_catalog.now()
      - pg_catalog.make_interval(secs => v_cooldown_seconds);
  END IF;

  IF v_status = 'failed' THEN
    RETURN v_created_at <= pg_catalog.now()
      - pg_catalog.make_interval(secs => v_cooldown_seconds);
  END IF;

  IF v_status = 'unknown'
     AND v_created_at < pg_catalog.now() - interval '180 seconds' THEN
    RETURN true;
  END IF;

  RETURN false;
END;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_live_auto_exit_positions()
 RETURNS jsonb
 LANGUAGE sql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
 SELECT coalesce(jsonb_agg(to_jsonb(op) ||
  CASE WHEN r.order_id IS NOT NULL THEN jsonb_build_object('execution_route','jupiter',
    'take_profit_pct',coalesce(d.take_profit_pct,10),'stop_loss_pct',coalesce(d.stop_loss_pct,50),'idle_exit_seconds',CASE WHEN p.last_mark_at BETWEEN pg_catalog.now()-interval '20 seconds' AND pg_catalog.now()+interval '5 seconds' THEN coalesce(d.idle_exit_seconds,300) ELSE 0 END)
  ELSE '{}'::jsonb END),'[]'::jsonb)
 FROM public.sniper_live_open_positions_v2() op
 JOIN sniper.positions p ON p.id=op.position_id AND p.telegram_id=op.telegram_id AND p.wallet_id=op.wallet_id
 LEFT JOIN sniper.dex_entry_orders r ON r.order_id=p.entry_order_id AND r.telegram_id=p.telegram_id AND r.mint=p.mint
 LEFT JOIN sniper.dex_live_settings d ON d.telegram_id=p.telegram_id
 WHERE p.status='open' AND p.quantity>0 AND op.quantity>0 AND op.enabled IS TRUE AND op.mode='live';
$function$;

CREATE OR REPLACE FUNCTION public.sniper_live_all_exit_positions_dex_aware()
 RETURNS jsonb
 LANGUAGE sql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
 SELECT coalesce(jsonb_agg(to_jsonb(op) ||
  CASE WHEN r.order_id IS NOT NULL THEN jsonb_build_object('execution_route','jupiter',
    'take_profit_pct',coalesce(d.take_profit_pct,10),'stop_loss_pct',coalesce(d.stop_loss_pct,50),'idle_exit_seconds',CASE WHEN p.last_mark_at BETWEEN pg_catalog.now()-interval '20 seconds' AND pg_catalog.now()+interval '5 seconds' THEN coalesce(d.idle_exit_seconds,300) ELSE 0 END)
  ELSE '{}'::jsonb END),'[]'::jsonb)
 FROM public.sniper_live_open_positions_v2() op
 JOIN sniper.positions p ON p.id=op.position_id AND p.telegram_id=op.telegram_id AND p.wallet_id=op.wallet_id
 LEFT JOIN sniper.dex_entry_orders r ON r.order_id=p.entry_order_id AND r.telegram_id=p.telegram_id AND r.mint=p.mint
 LEFT JOIN sniper.dex_live_settings d ON d.telegram_id=p.telegram_id
 WHERE p.quantity>0 AND op.quantity>0 AND op.enabled IS TRUE AND op.mode='live';
$function$;
