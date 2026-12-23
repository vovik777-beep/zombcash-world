-- Do not consume a repeat-cycle retry while all Live slots are occupied.
-- The worker will see the closed position again once capacity is available.
CREATE OR REPLACE FUNCTION public.sniper_zombcash_repeat_buy_candidates()
RETURNS TABLE (telegram_id bigint, position_id uuid, mint text)
LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, sniper
AS $$
 select p.telegram_id,p.id,p.mint
 from sniper.positions p
 join sniper.user_settings s on s.telegram_id=p.telegram_id
 left join sniper.zombcash_repeat_buy_cycles c on c.position_id=p.id
 where p.mint='6cCBF9gtyp3c6VmyxUWzETk3yFmxhjvPm15cxicfpump'
   and p.status='closed' and p.quantity=0 and p.closed_at is not null
   and coalesce(p.source_attribution->'source_keys','[]'::jsonb) ? 'zombcash_direct'
   and s.buy_zombcash is true and s.enabled is true and s.live_armed is true and s.mode='live'
   and (c.position_id is null or (c.state='failed' and c.attempt_count<3 and c.updated_at < now()-interval '60 seconds'))
   and (
     (select count(*) from sniper.positions pslot
       where pslot.telegram_id=p.telegram_id
         and pslot.status in ('buy_pending','open','sell_pending'))
     +
     (select count(*) from sniper.live_orders oslot
       where oslot.telegram_id=p.telegram_id and oslot.side='buy'
         and (oslot.status in ('prepared','broadcasting','submitted','unknown')
           or (oslot.status='confirmed' and not exists(
             select 1 from sniper.live_order_fills f where f.order_id=oslot.id
           )))
     )
   ) < s.max_open_positions
   and not exists(select 1 from sniper.positions p2 where p2.telegram_id=p.telegram_id and p2.mint=p.mint and p2.status in ('open','active') and coalesce(p2.quantity,0)>0)
   and not exists(select 1 from sniper.live_orders o where o.telegram_id=p.telegram_id and o.mint=p.mint and o.status in ('prepared','broadcasting','submitted','unknown'))
 order by p.closed_at asc limit 25;
$$;
revoke all on function public.sniper_zombcash_repeat_buy_candidates() from public,anon,authenticated;
grant execute on function public.sniper_zombcash_repeat_buy_candidates() to service_role;
notify pgrst,'reload schema';
