-- Manual quote-asset conversions are wallet operations, not new trading positions.
-- Durable signature reservation before any broadcaster receives the signed swap.
CREATE TABLE IF NOT EXISTS sniper.quote_asset_conversions (
  request_id uuid PRIMARY KEY,
  telegram_id bigint NOT NULL,
  wallet_id uuid NOT NULL REFERENCES sniper.wallets(id),
  mint text NOT NULL CHECK (mint ~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'),
  amount numeric NOT NULL CHECK (amount > 0),
  min_out_lamports bigint NOT NULL CHECK (min_out_lamports > 0),
  signature text NOT NULL UNIQUE,
  last_valid_block_height bigint,
  status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','confirmed','failed')),
  received_sol numeric,
  fee_sol numeric,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE sniper.quote_asset_conversions ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON sniper.quote_asset_conversions FROM PUBLIC, anon, authenticated;
CREATE UNIQUE INDEX IF NOT EXISTS sniper_quote_conversion_pending_mint
  ON sniper.quote_asset_conversions(wallet_id,mint) WHERE status='pending';
CREATE INDEX IF NOT EXISTS sniper_quote_conversion_wallet_mint
  ON sniper.quote_asset_conversions(wallet_id,mint,created_at DESC);

CREATE OR REPLACE FUNCTION public.sniper_quote_conversion_info(p_telegram_id bigint,p_mint text)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE w uuid; received numeric; used numeric; latest jsonb; blocked boolean;
BEGIN
  SELECT id INTO w FROM sniper.wallets WHERE telegram_id=p_telegram_id
    AND status='active' AND chain='solana' AND custody_mode='managed'
    ORDER BY created_at DESC LIMIT 1;
  IF w IS NULL THEN RAISE EXCEPTION 'active_managed_wallet_required'; END IF;
  SELECT coalesce(sum(quote_amount),0) INTO received FROM sniper.live_order_fills
   WHERE telegram_id=p_telegram_id AND wallet_id=w AND side='sell' AND quote_mint=p_mint;
  SELECT coalesce(sum(amount),0) INTO used FROM sniper.quote_asset_conversions
   WHERE wallet_id=w AND mint=p_mint AND status='confirmed';
  SELECT pg_catalog.jsonb_build_object('requestId',request_id,'signature',signature,'status',status,
           'amount',amount::text,'receivedSol',received_sol::text,'feeSol',fee_sol::text,
           'lastValidBlockHeight',last_valid_block_height,'createdAt',created_at)
    INTO latest FROM sniper.quote_asset_conversions WHERE wallet_id=w AND mint=p_mint
    ORDER BY (status='pending') DESC,created_at DESC LIMIT 1;
  SELECT EXISTS(SELECT 1 FROM sniper.positions WHERE wallet_id=w AND mint=p_mint
          AND status IN ('open','parked','buy_pending','sell_pending'))
       OR EXISTS(SELECT 1 FROM sniper.live_orders o WHERE wallet_id=w AND mint=p_mint
          AND (o.status IN ('prepared','broadcasting','submitted','unknown')
            OR (o.status='confirmed' AND NOT EXISTS(SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id))))
    INTO blocked;
  RETURN pg_catalog.jsonb_build_object('walletId',w,'received',received::text,
     'available',greatest(0,received-used)::text,'blocked',blocked,'latest',latest);
END; $$;

CREATE OR REPLACE FUNCTION public.sniper_quote_conversion_claim(
 p_telegram_id bigint,p_wallet_id uuid,p_mint text,p_request_id uuid,p_amount numeric,
 p_min_out_lamports bigint,p_signature text,p_last_valid_block_height bigint
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE info jsonb; existing sniper.quote_asset_conversions%rowtype;
BEGIN
  -- Live prepare already locks this wallet; hold the same lock for the claim.
  PERFORM 1 FROM sniper.wallets WHERE id=p_wallet_id AND telegram_id=p_telegram_id
    AND status='active' AND custody_mode='managed' FOR UPDATE;
  IF NOT FOUND THEN RAISE EXCEPTION 'active_managed_wallet_required'; END IF;
  IF p_amount<=0 OR p_min_out_lamports<=0 OR p_signature !~ '^[1-9A-HJ-NP-Za-km-z]{80,100}$'
    OR p_mint='So11111111111111111111111111111111111111112' THEN
    RAISE EXCEPTION 'invalid_quote_conversion';
  END IF;
  SELECT * INTO existing FROM sniper.quote_asset_conversions WHERE request_id=p_request_id;
  -- An existing reservation must NEVER authorize another submission.
  IF FOUND THEN RETURN false; END IF;
  info := public.sniper_quote_conversion_info(p_telegram_id,p_mint);
  IF info->>'walletId'<>p_wallet_id::text OR (info->>'blocked')::boolean
      OR info->'latest'->>'status'='pending' OR (info->>'available')::numeric<p_amount THEN
    RETURN false;
  END IF;
  INSERT INTO sniper.quote_asset_conversions(request_id,telegram_id,wallet_id,mint,amount,min_out_lamports,signature,last_valid_block_height)
  VALUES(p_request_id,p_telegram_id,p_wallet_id,p_mint,p_amount,p_min_out_lamports,p_signature,p_last_valid_block_height);
  RETURN true;
END; $$;

CREATE OR REPLACE FUNCTION public.sniper_quote_conversion_finish(
 p_telegram_id bigint,p_request_id uuid,p_signature text,p_status text,
 p_received_sol numeric,p_fee_sol numeric
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
  IF p_status NOT IN ('confirmed','failed') OR (p_status='confirmed' AND
     (p_received_sol IS NULL OR p_received_sol<0 OR p_fee_sol IS NULL OR p_fee_sol<0)) THEN
    RAISE EXCEPTION 'invalid_quote_conversion_result';
  END IF;
  UPDATE sniper.quote_asset_conversions SET status=p_status,received_sol=p_received_sol,fee_sol=p_fee_sol,updated_at=pg_catalog.now()
   WHERE request_id=p_request_id AND telegram_id=p_telegram_id AND signature=p_signature AND status='pending';
  RETURN FOUND;
END; $$;
-- Do not let a concurrent regular BUY/SELL reuse a mint reserved by conversion.
-- This only affects a mint with an unfinished explicit wallet conversion.
CREATE OR REPLACE FUNCTION sniper.prevent_live_order_during_quote_conversion()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
  PERFORM 1 FROM sniper.wallets WHERE id=NEW.wallet_id FOR UPDATE;
  IF EXISTS(SELECT 1 FROM sniper.quote_asset_conversions
      WHERE wallet_id=NEW.wallet_id AND mint=NEW.mint AND status='pending') THEN
    RAISE EXCEPTION 'manual_quote_conversion_pending';
  END IF;
  RETURN NEW;
END; $$;
DROP TRIGGER IF EXISTS sniper_quote_conversion_order_guard ON sniper.live_orders;
CREATE TRIGGER sniper_quote_conversion_order_guard BEFORE INSERT ON sniper.live_orders
FOR EACH ROW EXECUTE FUNCTION sniper.prevent_live_order_during_quote_conversion();

REVOKE ALL ON FUNCTION public.sniper_quote_conversion_info(bigint,text) FROM PUBLIC,anon,authenticated;
REVOKE ALL ON FUNCTION public.sniper_quote_conversion_claim(bigint,uuid,text,uuid,numeric,bigint,text,bigint) FROM PUBLIC,anon,authenticated;
REVOKE ALL ON FUNCTION public.sniper_quote_conversion_finish(bigint,uuid,text,text,numeric,numeric) FROM PUBLIC,anon,authenticated;
REVOKE ALL ON FUNCTION sniper.prevent_live_order_during_quote_conversion() FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_quote_conversion_info(bigint,text) TO service_role;
GRANT EXECUTE ON FUNCTION public.sniper_quote_conversion_claim(bigint,uuid,text,uuid,numeric,bigint,text,bigint) TO service_role;
GRANT EXECUTE ON FUNCTION public.sniper_quote_conversion_finish(bigint,uuid,text,text,numeric,numeric) TO service_role;
