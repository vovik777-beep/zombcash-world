-- Reduce false-positive sensitivity of the live Flash Dump flow triggers.
-- Keep the post-entry mark-based 10% drawdown guard unchanged.
BEGIN;
SET LOCAL lock_timeout='3s';

DO $migration$
DECLARE
  v_definition text;
  v_creator_old text := 't.sol_amount>=0.25';
  v_creator_new text := 't.sol_amount>=0.50';
  v_flow_old text := 'WHERE flow.sell_sol>=0.20';
  v_flow_new text := 'WHERE flow.sell_sol>=0.30';
  v_ratio_old text := 'flow.sell_sol>=1.5*greatest(flow.buy_sol,0.001)';
  v_ratio_new text := 'flow.sell_sol>=2.0*greatest(flow.buy_sol,0.001)';
BEGIN
  v_definition := pg_catalog.pg_get_functiondef('public.sniper_live_flash_dump_mints()'::regprocedure);

  -- Fail closed if the deployed function has drifted or any replacement is ambiguous.
  IF pg_catalog.strpos(v_definition, v_creator_old)=0
     OR pg_catalog.strpos(pg_catalog.substr(v_definition, pg_catalog.strpos(v_definition,v_creator_old)+pg_catalog.length(v_creator_old)),v_creator_old)>0 THEN
    RAISE EXCEPTION 'Flash Dump creator threshold shape changed or is ambiguous';
  END IF;
  IF pg_catalog.strpos(v_definition, v_flow_old)=0
     OR pg_catalog.strpos(pg_catalog.substr(v_definition, pg_catalog.strpos(v_definition,v_flow_old)+pg_catalog.length(v_flow_old)),v_flow_old)>0 THEN
    RAISE EXCEPTION 'Flash Dump sell-flow threshold shape changed or is ambiguous';
  END IF;
  IF pg_catalog.strpos(v_definition, v_ratio_old)=0
     OR pg_catalog.strpos(pg_catalog.substr(v_definition, pg_catalog.strpos(v_definition,v_ratio_old)+pg_catalog.length(v_ratio_old)),v_ratio_old)>0 THEN
    RAISE EXCEPTION 'Flash Dump sell/buy ratio shape changed or is ambiguous';
  END IF;

  v_definition := pg_catalog.replace(v_definition,v_creator_old,v_creator_new);
  v_definition := pg_catalog.replace(v_definition,v_flow_old,v_flow_new);
  v_definition := pg_catalog.replace(v_definition,v_ratio_old,v_ratio_new);

  IF pg_catalog.strpos(v_definition,v_creator_new)=0
     OR pg_catalog.strpos(v_definition,v_flow_new)=0
     OR pg_catalog.strpos(v_definition,v_ratio_new)=0
     OR pg_catalog.strpos(v_definition,'max(m.price_sol)*0.90')=0 THEN
    RAISE EXCEPTION 'Flash Dump threshold validation failed or 10%% mark guard changed';
  END IF;

  EXECUTE v_definition;
END;
$migration$;

COMMIT;
