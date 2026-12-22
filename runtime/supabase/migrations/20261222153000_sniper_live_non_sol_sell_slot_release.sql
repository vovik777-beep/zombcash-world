-- Allow a confirmed SELL paid in a non-SOL quote asset to reconcile its
-- token fill and close the trading position. Quote amount/mint are persisted
-- by sniper_live_position_apply_fill_with_quote in the same transaction.
-- Zero-SOL BUYs remain rejected; unresolved orders are not auto-closed.

CREATE OR REPLACE FUNCTION public.sniper_live_position_apply_fill(
  p_order_id uuid,
  p_token_amount numeric,
  p_sol_amount numeric,
  p_fee_sol numeric DEFAULT 0,
  p_chain_slot bigint DEFAULT NULL,
  p_block_time timestamptz DEFAULT NULL
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
declare
  v_order sniper.live_orders%rowtype;
  v_position sniper.positions%rowtype;
  v_fill sniper.live_order_fills%rowtype;
  v_wallet_id uuid;
  v_max_slippage_bps integer;
  v_position_id uuid;
  v_price numeric;
  v_remaining_quantity numeric;
  v_allocated_cost numeric;
  v_remaining_invested numeric;
  v_realized_proceeds numeric;
  v_initial_invested numeric;
  v_total_fees numeric;
  v_expected_exit numeric;
  v_gross_pnl numeric;
  v_net_pnl numeric;
  v_net_pct numeric;
  v_closed boolean;
  v_block_time timestamptz;
begin
  if p_order_id is null
     or p_token_amount is null or p_token_amount <= 0
     or p_sol_amount is null or p_sol_amount < 0
     or (p_sol_amount = 0 and p_fee_sol is not null and p_fee_sol < 0)
     or p_fee_sol is null or p_fee_sol < 0 then
    raise exception 'invalid_live_fill';
  end if;

  if p_sol_amount = 0 and exists (
    select 1 from sniper.live_orders o
     where o.id = p_order_id and o.side <> 'sell'
  ) then
    raise exception 'zero_sol_proceeds_sell_only';
  end if;

  select * into v_order
    from sniper.live_orders
   where id = p_order_id
   for update;
  if not found or v_order.status <> 'confirmed' or v_order.signature is null then
    raise exception 'live_order_not_confirmed';
  end if;

  select * into v_fill
    from sniper.live_order_fills
   where order_id = p_order_id;
  if found then
    return pg_catalog.jsonb_build_object(
      'duplicate',true,'orderId',v_fill.order_id,
      'positionId',v_fill.position_id,'side',v_fill.side,
      'tokenAmount',v_fill.token_amount,'solAmount',v_fill.sol_amount
    );
  end if;

  v_wallet_id := v_order.wallet_id;
  if v_wallet_id is null then
    raise exception 'live_order_wallet_missing';
  end if;

  select max_slippage_bps into v_max_slippage_bps
    from sniper.user_settings
   where telegram_id = v_order.telegram_id;
  if v_order.side = 'buy'
     and p_sol_amount > v_order.amount * (1 + (coalesce(v_max_slippage_bps,300)::numeric / 10000)) then
    raise exception 'live_fill_exceeds_slippage_limit';
  end if;
  if v_order.side = 'sell' and p_token_amount > v_order.amount then
    raise exception 'live_fill_exceeds_order_amount';
  end if;

  v_price := p_sol_amount / p_token_amount;
  v_block_time := coalesce(p_block_time,pg_catalog.now());

  if v_order.side = 'buy' then
    if exists (
      select 1 from sniper.positions p
       where p.telegram_id = v_order.telegram_id
         and p.wallet_id = v_wallet_id
         and p.mint = v_order.mint
         and p.status in ('buy_pending','open','sell_pending')
    ) then
      raise exception 'live_position_already_open';
    end if;

    insert into sniper.positions (
      telegram_id,wallet_id,mint,status,entry_price,quantity,invested_sol,
      initial_invested_sol,realized_proceeds_sol,expected_exit_sol,
      gross_pnl_sol,total_fees_sol,net_pnl_sol,net_pnl_pct,
      opened_at,entry_order_id,last_mark_price,last_mark_at
    ) values (
      v_order.telegram_id,v_wallet_id,v_order.mint,'open',v_price,p_token_amount,p_sol_amount,
      p_sol_amount,0,p_sol_amount,
      0,p_fee_sol,-p_fee_sol,(-p_fee_sol / p_sol_amount) * 100,
      v_block_time,p_order_id,v_price,v_block_time
    )
    returning id into v_position_id;
    v_remaining_quantity := p_token_amount;
    v_remaining_invested := p_sol_amount;
    v_realized_proceeds := 0;
    v_total_fees := p_fee_sol;
    v_gross_pnl := 0;
    v_net_pnl := -p_fee_sol;
    v_net_pct := (-p_fee_sol / p_sol_amount) * 100;
    v_expected_exit := p_sol_amount;
    v_closed := false;
  elsif v_order.side = 'sell' then
    select * into v_position
      from sniper.positions p
     where p.telegram_id = v_order.telegram_id
       and p.wallet_id = v_wallet_id
       and p.mint = v_order.mint
       and p.status = 'open'
     order by p.opened_at desc
     limit 1
     for update;
    if not found then raise exception 'live_position_not_open'; end if;
    if p_token_amount > v_position.quantity then
      raise exception 'live_fill_exceeds_position_quantity';
    end if;

    v_allocated_cost := v_position.invested_sol * (p_token_amount / v_position.quantity);
    v_remaining_quantity := v_position.quantity - p_token_amount;
    v_remaining_invested := greatest(0,v_position.invested_sol - v_allocated_cost);
    v_realized_proceeds := coalesce(v_position.realized_proceeds_sol,0) + p_sol_amount;
    v_initial_invested := coalesce(v_position.initial_invested_sol,v_position.invested_sol);
    v_total_fees := coalesce(v_position.total_fees_sol,0) + p_fee_sol;
    v_closed := v_remaining_quantity = 0;
    v_expected_exit := case
      when v_closed then 0
      else v_remaining_quantity * coalesce(v_position.last_mark_price,v_position.entry_price)
    end;
    v_gross_pnl := v_realized_proceeds + v_expected_exit - v_initial_invested;
    v_net_pnl := v_gross_pnl - v_total_fees;
    v_net_pct := case when v_initial_invested > 0 then (v_net_pnl / v_initial_invested) * 100 else 0 end;
    v_position_id := v_position.id;

    update sniper.positions
       set quantity = v_remaining_quantity,
           invested_sol = v_remaining_invested,
           realized_proceeds_sol = v_realized_proceeds,
           expected_exit_sol = v_expected_exit,
           gross_pnl_sol = v_gross_pnl,
           total_fees_sol = v_total_fees,
           net_pnl_sol = v_net_pnl,
           net_pnl_pct = v_net_pct,
           last_exit_order_id = p_order_id,
           status = case when v_closed then 'closed' else 'open' end,
           closed_at = case when v_closed then v_block_time else null end,
           updated_at = pg_catalog.now()
     where id = v_position_id;
  else
    raise exception 'invalid_live_order_side';
  end if;

  insert into sniper.live_order_fills (
    order_id,position_id,telegram_id,wallet_id,mint,side,
    token_amount,sol_amount,fee_sol,price_sol,chain_slot,block_time
  ) values (
    p_order_id,v_position_id,v_order.telegram_id,v_wallet_id,v_order.mint,v_order.side,
    p_token_amount,p_sol_amount,p_fee_sol,v_price,
    coalesce(p_chain_slot,v_order.chain_slot),v_block_time
  );

  return pg_catalog.jsonb_build_object(
    'orderId',p_order_id,
    'positionId',v_position_id,
    'side',v_order.side,
    'status',case when v_closed then 'closed' else 'open' end,
    'tokenAmount',p_token_amount,
    'solAmount',p_sol_amount,
    'priceSol',v_price,
    'feeSol',p_fee_sol,
    'remainingQuantity',v_remaining_quantity,
    'remainingInvestedSol',v_remaining_invested,
    'expectedExitSol',v_expected_exit,
    'grossPnlSol',v_gross_pnl,
    'netPnlSol',v_net_pnl,
    'netPnlPct',v_net_pct
  );
end;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_position_apply_fill(uuid,numeric,numeric,numeric,bigint,timestamptz) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_position_apply_fill(uuid,numeric,numeric,numeric,bigint,timestamptz) TO service_role;
