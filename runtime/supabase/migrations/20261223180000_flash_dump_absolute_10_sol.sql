-- Flash Dump now uses an absolute post-entry sell-flow threshold only.
-- Creator-sale and sell/buy-ratio triggers are removed; 10% mark guard is preserved.
BEGIN;
SET LOCAL lock_timeout='3s';

DO $migration$
DECLARE
  v_definition text;
  v_creator_block text;
  v_flow_old text := 'WHERE flow.sell_sol>=0.30' || E'\n            AND flow.sell_sol>=2.0*greatest(flow.buy_sol,0.001)';
  v_flow_new text := 'WHERE flow.sell_sol>=10.0';
  v_creator_join text := '    LEFT JOIN sniper.launches l ON l.mint=p.mint' || E'\n';
BEGIN
  v_definition := pg_catalog.pg_get_functiondef('public.sniper_live_flash_dump_mints()'::regprocedure);

  v_creator_block := $creator$
       -- A creator disposing of a material amount shortly after entry is an
       -- immediate risk signal even before the sampled price marks catch up.
       EXISTS (
         SELECT 1 FROM sniper.token_trades t
          WHERE t.mint=p.mint AND t.side='sell'
            AND l.creator IS NOT NULL AND t.trader=l.creator
            AND t.sol_amount>=0.50
            AND t.event_at>=greatest(coalesce(p.opened_at,pg_catalog.now()-interval '20 seconds'),pg_catalog.now()-interval '20 seconds')
            AND t.event_at<=pg_catalog.now()
            AND t.received_at>=pg_catalog.now()-interval '20 seconds'
       )
       OR
$creator$;

  -- Fail closed unless the deployed definition matches exactly once.
  IF pg_catalog.strpos(v_definition,v_creator_block)=0
     OR pg_catalog.strpos(pg_catalog.substr(v_definition,pg_catalog.strpos(v_definition,v_creator_block)+pg_catalog.length(v_creator_block)),v_creator_block)>0 THEN
    RAISE EXCEPTION 'Flash Dump creator branch changed or is ambiguous';
  END IF;
  IF pg_catalog.strpos(v_definition,v_creator_join)=0
     OR pg_catalog.strpos(pg_catalog.substr(v_definition,pg_catalog.strpos(v_definition,v_creator_join)+pg_catalog.length(v_creator_join)),v_creator_join)>0 THEN
    RAISE EXCEPTION 'Flash Dump creator join changed or is ambiguous';
  END IF;
  IF pg_catalog.strpos(v_definition,v_flow_old)=0
     OR pg_catalog.strpos(pg_catalog.substr(v_definition,pg_catalog.strpos(v_definition,v_flow_old)+pg_catalog.length(v_flow_old)),v_flow_old)>0 THEN
    RAISE EXCEPTION 'Flash Dump flow threshold changed or is ambiguous';
  END IF;

  v_definition := pg_catalog.replace(v_definition,v_creator_block,'');
  v_definition := pg_catalog.replace(v_definition,v_creator_join,'');
  v_definition := pg_catalog.replace(v_definition,v_flow_old,v_flow_new);

  IF pg_catalog.strpos(v_definition,'l.creator')>0
     OR pg_catalog.strpos(v_definition,'sniper.launches')>0
     OR pg_catalog.strpos(v_definition,'0.50')>0
     OR pg_catalog.strpos(v_definition,'2.0*greatest(flow.buy_sol,0.001)')>0
     OR pg_catalog.strpos(v_definition,'WHERE flow.sell_sol>=10.0')=0
     OR pg_catalog.strpos(v_definition,'max(m.price_sol)*0.90')=0 THEN
    RAISE EXCEPTION 'Flash Dump final validation failed or 10%% mark guard changed';
  END IF;

  EXECUTE v_definition;
END;
$migration$;

COMMIT;
