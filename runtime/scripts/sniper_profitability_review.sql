-- Read-only historical attribution; run manually in a SQL editor with privileged read access.
-- The NULL max_jump_pct row is the matched baseline. Missing feed history is
-- counted separately, never estimated. Candidate prices must have been received
-- before order preparation; fill price and final P/L are outcomes, not features.
-- This is conditional selection among actually executed orders, NOT a full
-- market replay; it cannot estimate replacement trades, fill probability,
-- wallet-level failed-transaction fees, or future returns.
with sample as materialized (
select p.id,p.mint,p.opened_at,p.closed_at,p.entry_price,p.initial_invested_sol,p.net_pnl_sol,
       o.created_at as decision_at,l.creator
from sniper.positions p
join sniper.live_orders o on o.id=p.entry_order_id and o.side='buy'
left join sniper.launches l on l.mint=p.mint
where p.status='closed' and p.closed_at>=now()-interval '3 hours'
  and p.entry_price>0 and p.initial_invested_sol>0
order by p.closed_at desc limit 200
), observed as (
select s.*, f.price_sol as first_buy_price, f.event_at as first_buy_at, t.price_sol as signal_price, t.event_at as latest_buy_at
from sample s
left join lateral (
 select x.price_sol,x.event_at from sniper.token_trades x where x.mint=s.mint and x.side='buy'
 and x.trader is not null and x.trader is distinct from s.creator
 and x.price_sol>0 and x.sol_amount>0 and x.token_amount>0
 and x.event_at between s.decision_at-interval '30 minutes' and s.decision_at
 and x.received_at<=s.decision_at order by x.event_at,x.id limit 1
) f on true
left join lateral (
 select x.price_sol,x.event_at from sniper.token_trades x where x.mint=s.mint and x.side='buy'
 and x.trader is not null and x.trader is distinct from s.creator
 and x.price_sol>0 and x.sol_amount>0 and x.token_amount>0
 and x.event_at between s.decision_at-interval '5 seconds' and s.decision_at
 and x.received_at<=s.decision_at order by x.event_at desc,x.id desc limit 1
) t on true
), scored as (
select *,100*(signal_price/nullif(first_buy_price,0)-1) as pre_entry_jump_pct,
100*(entry_price/nullif(signal_price,0)-1) as observed_fill_drift_pct,
case when decision_at>=now()-interval '45 minutes' then 'recent' else 'older' end as period
from observed
), thresholds as (select * from (values (NULL::numeric),(5),(10),(15),(20),(30)) v(max_jump_pct))
select period,max_jump_pct,count(*) candidate_sample, count(pre_entry_jump_pct) matched,
count(*) filter(where (pre_entry_jump_pct is not null and (max_jump_pct is null or pre_entry_jump_pct<=max_jump_pct))) kept,
count(*) filter(where (pre_entry_jump_pct is not null and (max_jump_pct is null or pre_entry_jump_pct<=max_jump_pct)) and net_pnl_sol>0) wins,
round(sum(net_pnl_sol) filter(where (pre_entry_jump_pct is not null and (max_jump_pct is null or pre_entry_jump_pct<=max_jump_pct))),6) retained_pnl,
round(sum(net_pnl_sol) filter(where pre_entry_jump_pct>max_jump_pct),6) excluded_pnl,
round(sum(initial_invested_sol) filter(where (pre_entry_jump_pct is not null and (max_jump_pct is null or pre_entry_jump_pct<=max_jump_pct))),6) capital,
round((percentile_cont(.5) within group(order by observed_fill_drift_pct))::numeric,2) median_fill_drift
from scored cross join thresholds group by period,max_jump_pct order by period,max_jump_pct
