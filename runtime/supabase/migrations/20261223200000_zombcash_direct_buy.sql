-- One explicit, fixed-mint ZOMBCASH BUY lane.
-- Candidate/market filters are bypassed only for this mint and only through the
-- service-role wrapper below. Shared wallet, sizing, slot, duplicate, daily-loss,
-- order-ledger and reconciliation gates remain in sniper_live_order_prepare.

ALTER TABLE sniper.user_settings
  ADD COLUMN IF NOT EXISTS buy_zombcash boolean NOT NULL DEFAULT false;

DO $migration$
DECLARE
  definition text;
  original text;
  changed text;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_user_settings_strategy_update(bigint,jsonb)'::regprocedure
  ) INTO definition;

  original := definition;
  definition := replace(definition,
    '''creatorPolicy'',''requireSocials'',''excludeMayhem'',
      ''minPriceMovePct'',''idleExitSeconds''',
    '''creatorPolicy'',''requireSocials'',''excludeMayhem'',''buyZombieCash'',
      ''minPriceMovePct'',''idleExitSeconds'''
  );
  definition := replace(definition,
    '  IF p_settings ? ''excludeMayhem'' AND pg_catalog.jsonb_typeof(p_settings->''excludeMayhem'') <> ''boolean'' THEN\n    RAISE EXCEPTION ''invalid_exclude_mayhem'';\n  END IF;',
    '  IF p_settings ? ''excludeMayhem'' AND pg_catalog.jsonb_typeof(p_settings->''excludeMayhem'') <> ''boolean'' THEN\n    RAISE EXCEPTION ''invalid_exclude_mayhem'';\n  END IF;\n  IF p_settings ? ''buyZombieCash'' AND pg_catalog.jsonb_typeof(p_settings->''buyZombieCash'') <> ''boolean'' THEN\n    RAISE EXCEPTION ''invalid_buy_zombcash'';\n  END IF;'
  );
  definition := replace(definition,
    '    exclude_mayhem = CASE WHEN p_settings ? ''excludeMayhem'' THEN (p_settings->>''excludeMayhem'')::boolean ELSE exclude_mayhem END,',
    '    exclude_mayhem = CASE WHEN p_settings ? ''excludeMayhem'' THEN (p_settings->>''excludeMayhem'')::boolean ELSE exclude_mayhem END,\n    buy_zombcash = CASE WHEN p_settings ? ''buyZombieCash'' THEN (p_settings->>''buyZombieCash'')::boolean ELSE buy_zombcash END,'
  );
  definition := replace(definition,
    '''excludeMayhem'',v_row.exclude_mayhem,',
    '''excludeMayhem'',v_row.exclude_mayhem,\n    ''buyZombieCash'',v_row.buy_zombcash,'
  );
  IF definition = original OR position('buyZombieCash' in definition) = 0
     OR position('buy_zombcash = CASE' in definition) = 0
     OR position('invalid_buy_zombcash' in definition) = 0 THEN
    RAISE EXCEPTION 'could_not_patch_sniper_user_settings_strategy_update';
  END IF;
  EXECUTE definition;

  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_user_settings_get(bigint)'::regprocedure
  ) INTO definition;
  original := definition;
  definition := replace(definition,
    '''exclude_mayhem'',s.exclude_mayhem,''creator_policy''',
    '''exclude_mayhem'',s.exclude_mayhem,''buy_zombcash'',s.buy_zombcash,''creator_policy'''
  );
  definition := replace(definition,
    '''require_socials'',false,''exclude_mayhem'',true,''creator_policy'',''any''',
    '''require_socials'',false,''exclude_mayhem'',true,''buy_zombcash'',false,''creator_policy'',''any'''
  );
  IF definition = original OR position('buy_zombcash' in definition) = 0 THEN
    RAISE EXCEPTION 'could_not_patch_sniper_user_settings_get';
  END IF;
  EXECUTE definition;
END;
$migration$;

-- Permit the shared order-preparation function to skip strategic market gates
-- only when either the existing Boost lane or this fixed-mint direct lane has
-- explicitly authorized the current transaction.
DO $migration$
DECLARE
  definition text;
  original text;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_live_order_prepare(bigint,uuid,text,text,numeric,text)'::regprocedure
  ) INTO definition;
  original := definition;
  definition := replace(
    definition,
    'IF pg_catalog.current_setting(''app.sniper_boost_listing_authorized'', true) IS DISTINCT FROM ''on'' THEN',
    'IF pg_catalog.current_setting(''app.sniper_boost_listing_authorized'', true) IS DISTINCT FROM ''on'' AND pg_catalog.current_setting(''app.sniper_zombcash_direct_authorized'', true) IS DISTINCT FROM ''on'' THEN'
  );
  IF definition = original THEN
    RAISE EXCEPTION 'expected_live_order_prepare_market_gate_not_found';
  END IF;
  EXECUTE definition;
END;
$migration$;

CREATE OR REPLACE FUNCTION public.sniper_live_zombcash_direct_order_prepare(
  p_telegram_id bigint,
  p_client_order_id uuid,
  p_mint text,
  p_side text,
  p_amount numeric,
  p_amount_unit text
) RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  settings_row sniper.user_settings%ROWTYPE;
  result jsonb;
BEGIN
  IF p_mint IS DISTINCT FROM '6cCBF9gtyp3c6VmyxUWzETk3yFmxhjvPm15cxicfpump'
     OR p_side IS DISTINCT FROM 'buy'
     OR p_amount_unit IS DISTINCT FROM 'sol'
     OR p_client_order_id IS NULL
     OR p_telegram_id IS NULL OR p_telegram_id <= 0
     OR p_amount IS NULL OR p_amount <= 0 THEN
    RAISE EXCEPTION 'invalid_zombcash_direct_order';
  END IF;

  SELECT * INTO settings_row
  FROM sniper.user_settings
  WHERE telegram_id = p_telegram_id
  FOR UPDATE;

  IF NOT FOUND OR settings_row.buy_zombcash IS DISTINCT FROM true THEN
    RAISE EXCEPTION 'zombcash_direct_buy_not_enabled';
  END IF;
  IF settings_row.mode IS DISTINCT FROM 'live'
     OR settings_row.enabled IS DISTINCT FROM true
     OR settings_row.live_armed IS DISTINCT FROM true THEN
    RAISE EXCEPTION 'live_trading_not_armed';
  END IF;
  IF p_amount IS DISTINCT FROM settings_row.max_trade_sol THEN
    RAISE EXCEPTION 'zombcash_direct_amount_mismatch';
  END IF;

  PERFORM pg_catalog.set_config('app.sniper_zombcash_direct_authorized','on',true);
  result := public.sniper_live_order_prepare(
    p_telegram_id,p_client_order_id,p_mint,p_side,p_amount,p_amount_unit
  );
  RETURN result;
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_zombcash_direct_order_prepare(bigint,uuid,text,text,numeric,text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_zombcash_direct_order_prepare(bigint,uuid,text,text,numeric,text) TO service_role;

NOTIFY pgrst, 'reload schema';
