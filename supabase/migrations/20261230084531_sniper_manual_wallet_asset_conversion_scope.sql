set local lock_timeout='3s';
-- Keep manual wallet sales separate from trading proceeds and protect concurrent operations.
alter table sniper.quote_asset_conversions add column if not exists asset_scope text not null default 'sale_receipt' check(asset_scope in ('sale_receipt','wallet_asset'));
CREATE OR REPLACE FUNCTION public.sniper_quote_conversion_info(p_telegram_id bigint, p_mint text)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE w uuid; received numeric; used numeric; latest jsonb; blocked boolean; scope text;
BEGIN
  SELECT id INTO w FROM sniper.wallets WHERE telegram_id=p_telegram_id
    AND status='active' AND chain='solana' AND custody_mode='managed'
    ORDER BY created_at DESC LIMIT 1;
  IF w IS NULL THEN RAISE EXCEPTION 'active_managed_wallet_required'; END IF;
  SELECT coalesce(sum(quote_amount),0) INTO received FROM sniper.live_order_fills
   WHERE telegram_id=p_telegram_id AND wallet_id=w AND side='sell' AND quote_mint=p_mint;
  SELECT coalesce(sum(amount),0) INTO used FROM sniper.quote_asset_conversions
   WHERE wallet_id=w AND mint=p_mint AND status='confirmed' AND asset_scope='sale_receipt';
  SELECT pg_catalog.jsonb_build_object('requestId',request_id,'signature',signature,'status',status,
           'amount',amount::text,'receivedSol',received_sol::text,'feeSol',fee_sol::text,
           'lastValidBlockHeight',last_valid_block_height,'createdAt',created_at,'assetScope',asset_scope)
    INTO latest FROM sniper.quote_asset_conversions WHERE wallet_id=w AND mint=p_mint
    ORDER BY (status='pending') DESC,created_at DESC LIMIT 1;
  SELECT EXISTS(SELECT 1 FROM sniper.positions WHERE wallet_id=w AND mint=p_mint
          AND status IN ('open','parked','buy_pending','sell_pending','closing'))
       OR EXISTS(SELECT 1 FROM sniper.live_orders o WHERE wallet_id=w AND mint=p_mint
          AND (o.status IN ('prepared','broadcasting','submitted','unknown')
            OR (o.status='confirmed' AND NOT EXISTS(SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id))))
       OR EXISTS(SELECT 1 FROM sniper.wallet_burns b WHERE b.wallet_id=w AND b.mint=p_mint AND b.status IN ('prepared','broadcasting','submitted','unknown'))
       OR EXISTS(SELECT 1 FROM sniper.wallet_withdrawals x WHERE x.wallet_id=w AND x.status IN ('prepared','broadcasting','submitted','unknown'))
       OR (received>0 AND EXISTS(SELECT 1 FROM sniper.positions p WHERE p.wallet_id=w AND p.mint=p_mint AND p.status='closed'))
    INTO blocked;
  scope := CASE WHEN received>0 THEN 'sale_receipt' ELSE 'wallet_asset' END;
  RETURN pg_catalog.jsonb_build_object('walletId',w,'received',received::text,
     'assetScope',scope,'available',greatest(0,received-used)::text,'blocked',blocked,'latest',latest);
END; $function$
;
CREATE OR REPLACE FUNCTION public.sniper_wallet_asset_conversion_claim(p_telegram_id bigint, p_wallet_id uuid, p_mint text, p_request_id uuid, p_amount numeric, p_min_out_lamports bigint, p_signature text, p_last_valid_block_height bigint, p_asset_scope text)
 RETURNS boolean
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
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
  IF info->>'assetScope' IS DISTINCT FROM p_asset_scope OR info->>'walletId'<>p_wallet_id::text OR (info->>'blocked')::boolean
      OR info->'latest'->>'status'='pending' OR (info->>'assetScope'='sale_receipt' AND (info->>'available')::numeric<p_amount) THEN
    RETURN false;
  END IF;
  INSERT INTO sniper.quote_asset_conversions(request_id,telegram_id,wallet_id,mint,amount,min_out_lamports,signature,last_valid_block_height,asset_scope)
  VALUES(p_request_id,p_telegram_id,p_wallet_id,p_mint,p_amount,p_min_out_lamports,p_signature,p_last_valid_block_height,info->>'assetScope');
  RETURN true;
END; $function$
;
CREATE OR REPLACE FUNCTION public.sniper_wallet_asset_origins(p_telegram_id bigint, p_wallet_id uuid, p_mints text[])
 RETURNS jsonb
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
with selected_wallet as (
  select id, telegram_id from sniper.wallets
  where id=p_wallet_id and telegram_id=p_telegram_id
    and status='active' and chain='solana' and custody_mode='managed'
), mints as (
  select distinct m.mint
  from selected_wallet w cross join unnest(p_mints) m(mint)
  where cardinality(p_mints)<=1000 and m.mint ~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'
), positions as (
  select p.mint, bool_or(p.status in ('open','parked','buy_pending','sell_pending','closing')) as active,
    bool_or(p.status='closed') as closed
  from sniper.positions p join selected_wallet w on p.wallet_id=w.id and p.telegram_id=w.telegram_id
  join mints m on m.mint=p.mint group by p.mint
), receipts as (
  select f.quote_mint mint, sum(f.quote_amount) received
  from sniper.live_order_fills f join selected_wallet w on f.wallet_id=w.id and f.telegram_id=w.telegram_id
  join mints m on m.mint=f.quote_mint where f.side='sell' and f.quote_amount>0 group by f.quote_mint
), conversions as (
  select c.mint, coalesce(sum(c.amount) filter(where c.status='confirmed' and c.asset_scope='sale_receipt'),0) used,
    bool_or(c.status='pending') pending
  from sniper.quote_asset_conversions c join selected_wallet w on c.wallet_id=w.id and c.telegram_id=w.telegram_id
  join mints m on m.mint=c.mint group by c.mint
), evidence as (
  select e.* from sniper.wallet_asset_origin_evidence e join selected_wallet w on e.wallet_id=w.id
   join mints m on m.mint=e.mint where e.consumed_at is null
), pending_orders as (
  select distinct o.mint from sniper.live_orders o join selected_wallet w on o.wallet_id=w.id
   join mints m on m.mint=o.mint where (o.status in ('prepared','broadcasting','submitted','unknown')
     or (o.status='confirmed' and not exists(select 1 from sniper.live_order_fills f where f.order_id=o.id)))
), details as (
  select m.mint, coalesce(p.active,false) active, coalesce(p.closed,false) closed,
    coalesce(r.received,0) received, greatest(0,coalesce(r.received,0)-coalesce(c.used,0)) available,
    coalesce(c.pending,false) pending, e.origin evidence_origin,e.amount_raw,e.decimals,e.token_account,e.evidence_signature,e.head_signature,e.observed_at,
    (po.mint is not null) unsettled,
    exists(select 1 from sniper.wallet_burns b join selected_wallet w on w.id=b.wallet_id where b.mint=m.mint and b.status in ('prepared','broadcasting','submitted','unknown')) burn_pending
  from mints m left join positions p using(mint) left join receipts r using(mint) left join conversions c using(mint) left join evidence e using(mint) left join pending_orders po using(mint)
)
select coalesce(jsonb_agg(jsonb_build_object(
  'mint', mint,
  'origin', case
    when active or unsettled then 'active_position'
    when mint='So11111111111111111111111111111111111111112' then 'wrapped_sol'
    when closed and received>0 then 'mixed'
    when received>0 then 'sale_receipt'
    when evidence_origin is not null then evidence_origin
    when closed then 'closed_position_residual'
    else 'unverified' end,
  'received',received::text,'available',available::text,'pending',pending,
  'evidenceRaw',amount_raw::text,'evidenceDecimals',decimals,'evidenceAccount',token_account,
  'burnPending',burn_pending,'evidenceSignature',evidence_signature,'evidenceHead',head_signature,'evidenceAt',observed_at
) order by mint),'[]'::jsonb) from details;
$function$
;
create or replace function sniper.prevent_withdrawal_during_wallet_conversion()
returns trigger language plpgsql security definer set search_path='' as $$
begin
  perform 1 from sniper.wallets where id=new.wallet_id for update;
  if exists(select 1 from sniper.quote_asset_conversions c where c.wallet_id=new.wallet_id and c.status='pending' and (new.kind='sol' or c.mint=new.mint)) then
    raise exception 'manual_quote_conversion_pending';
  end if;
  return new;
end $$;
revoke all on function sniper.prevent_withdrawal_during_wallet_conversion() from public,anon,authenticated;
drop trigger if exists prevent_withdrawal_during_wallet_conversion on sniper.wallet_withdrawals;
create trigger prevent_withdrawal_during_wallet_conversion before insert on sniper.wallet_withdrawals for each row execute function sniper.prevent_withdrawal_during_wallet_conversion();
revoke all on function public.sniper_quote_conversion_info(bigint,text), public.sniper_wallet_asset_conversion_claim(bigint,uuid,text,uuid,numeric,bigint,text,bigint,text), public.sniper_wallet_asset_origins(bigint,uuid,text[]) from public,anon,authenticated;
grant execute on function public.sniper_quote_conversion_info(bigint,text), public.sniper_wallet_asset_conversion_claim(bigint,uuid,text,uuid,numeric,bigint,text,bigint,text), public.sniper_wallet_asset_origins(bigint,uuid,text[]) to service_role;
