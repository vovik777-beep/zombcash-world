create or replace function public.sniper_live_dashboard_snapshot(p_telegram_id bigint)
returns jsonb language sql security definer set search_path = ''
as $function$
with wallet as (
 select w.id from sniper.wallets w
 where w.telegram_id=p_telegram_id and w.chain='solana' and w.status='active'
 order by w.created_at desc limit 1
), baseline as (
 select s.baseline_at,s.baseline_lamports,s.coverage_status
 from sniper.wallet_reconciliation_state s join wallet w on w.id=s.wallet_id
 where s.telegram_id=p_telegram_id
), history_rows as (
 select b.baseline_at point_at,0::bigint delta_lamports,'baseline'::text point_type,null::text signature
 from baseline b
 union all
 select pg_catalog.to_timestamp(t.block_time),t.net_lamports,'transaction'::text,t.signature
 from sniper.wallet_transactions t join wallet w on w.id=t.wallet_id cross join baseline b
 where t.telegram_id=p_telegram_id and t.accounting_status='confirmed'
 and t.net_lamports is not null and t.block_time is not null
 and pg_catalog.to_timestamp(t.block_time)>b.baseline_at
), history_balances as (
 select point_at,point_type,signature,
 (select baseline_lamports from baseline)+sum(delta_lamports) over (
 order by point_at,case when point_type='baseline' then 0 else 1 end,coalesce(signature,'')
 rows between unbounded preceding and current row) balance_lamports
 from history_rows
)
select pg_catalog.jsonb_build_object(
 'positions',coalesce((select pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
 'id',p.id,'mint',p.mint,'symbol',p.token_symbol,'status',p.status,
 'entryPrice',p.entry_price,'quantity',p.quantity,'investedSol',p.invested_sol,
 'initialInvestedSol',p.initial_invested_sol,'realizedProceedsSol',p.realized_proceeds_sol,
 'expectedExitSol',p.expected_exit_sol,'lastMarkPrice',p.last_mark_price,
 'grossPnlSol',p.gross_pnl_sol,'totalFeesSol',p.total_fees_sol,
 'netPnlSol',p.net_pnl_sol,'netPnlPct',p.net_pnl_pct,
 'openedAt',p.opened_at,'closedAt',p.closed_at,'lastMarkAt',p.last_mark_at
 ) order by p.opened_at desc) from sniper.positions p join wallet w on w.id=p.wallet_id
 where p.telegram_id=p_telegram_id),'[]'::jsonb),
 'orders',coalesce((select pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
 'id',o.id,'mint',o.mint,'side',o.side,'amount',o.amount,'amountUnit',o.amount_unit,
 'status',o.status,'signature',o.signature,'errorCode',o.error_code,
 'createdAt',o.created_at,'confirmedAt',o.confirmed_at,'fillReconciledAt',o.fill_reconciled_at,
 'walletNetChangeSol',case when wt.net_lamports is null then null else wt.net_lamports::numeric/1000000000 end,
 'walletFeeSol',case when wt.fee_lamports is null then null else wt.fee_lamports::numeric/1000000000 end
 ) order by o.created_at desc) from sniper.live_orders o join wallet w on w.id=o.wallet_id
 left join sniper.wallet_transactions wt on wt.telegram_id=o.telegram_id and wt.wallet_id=o.wallet_id and wt.signature=o.signature
 where o.telegram_id=p_telegram_id),'[]'::jsonb),
 'fills',coalesce((select pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
 'orderId',f.order_id,'positionId',f.position_id,'mint',f.mint,'side',f.side,
 'tokenAmount',f.token_amount,'solAmount',f.sol_amount,'feeSol',f.fee_sol,
 'priceSol',f.price_sol,'blockTime',f.block_time,'signature',o.signature
 ) order by f.block_time desc) from sniper.live_order_fills f join wallet w on w.id=f.wallet_id
 left join sniper.live_orders o on o.id=f.order_id where f.telegram_id=p_telegram_id),'[]'::jsonb),
 'balanceHistory',coalesce((select pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
 'at',(extract(epoch from h.point_at)*1000)::bigint,
 'value',h.balance_lamports::numeric/1000000000,'type',h.point_type,'signature',h.signature
 ) order by h.point_at,h.point_type,coalesce(h.signature,'')) from history_balances h),'[]'::jsonb),
 'history',(select pg_catalog.jsonb_build_object('coverage','since_baseline',
 'baselineAt',b.baseline_at,'baselineSol',b.baseline_lamports::numeric/1000000000,
 'reconciliationStatus',b.coverage_status) from baseline b)
);
$function$;
revoke all on function public.sniper_live_dashboard_snapshot(bigint) from public;
revoke all on function public.sniper_live_dashboard_snapshot(bigint) from anon;
revoke all on function public.sniper_live_dashboard_snapshot(bigint) from authenticated;
grant execute on function public.sniper_live_dashboard_snapshot(bigint) to service_role;
