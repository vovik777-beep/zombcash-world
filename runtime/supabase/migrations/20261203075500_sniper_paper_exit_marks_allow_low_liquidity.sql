-- Existing Paper positions must be eligible for exit valuation even when their pool
-- has fallen below the $500 entry-quality threshold. The entry filter is untouched.
-- Rebuild the current function definition and relax ONLY the exit-mark liquidity floor.
DO $migration$
DECLARE
  v_definition text;
BEGIN
  SELECT pg_catalog.pg_get_functiondef('public.sniper_paper_engine_process(text)'::regprocedure)
    INTO v_definition;
  IF v_definition IS NULL OR position('m.liquidity_usd>=500' in v_definition)=0 THEN
    RAISE EXCEPTION 'Expected Paper exit liquidity guard was not found; aborting migration';
  END IF;
  v_definition := replace(v_definition, 'm.liquidity_usd>=500', 'm.liquidity_usd>=1');
  EXECUTE v_definition;
END
$migration$;

COMMENT ON FUNCTION public.sniper_paper_engine_process(text) IS
'Paper position manager. Existing positions may be valued from fresh valid price marks with liquidity >= $1; entry quality gates remain unchanged.';
