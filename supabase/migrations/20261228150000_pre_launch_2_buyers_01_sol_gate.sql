-- Pre-Launch-only market gate adjustment.
-- Keep the same 5s buyer window and 3s volume window; lower only thresholds.
DO $migration$
DECLARE
  v_def text;
  v_new text;
BEGIN
  SELECT pg_get_functiondef('public.sniper_pre_launch_ready_targets(integer)'::regprocedure)
    INTO v_def;
  v_new := replace(v_def,
    's.independent_buyers_5s >= 3 AND s.independent_buy_sol_3s >= 1',
    's.independent_buyers_5s >= 2 AND s.independent_buy_sol_3s >= 0.1');
  IF v_new = v_def THEN
    RAISE EXCEPTION 'ready_targets threshold pattern not found; aborting';
  END IF;
  EXECUTE v_new;

  SELECT pg_get_functiondef('public.sniper_live_pre_launch_order_prepare(bigint,uuid,text,numeric)'::regprocedure)
    INTO v_def;
  v_new := v_def;
  v_new := replace(v_new,
    'IF coalesce(v_independent_buyers,0) < 3 THEN',
    'IF coalesce(v_independent_buyers,0) < 2 THEN');
  v_new := replace(v_new,
    'required:3,window_seconds:5',
    'required:2,window_seconds:5');
  v_new := replace(v_new,
    'IF coalesce(v_independent_buy_sol,0) < 1 THEN',
    'IF coalesce(v_independent_buy_sol,0) < 0.1 THEN');
  v_new := replace(v_new,
    'required:1_SOL,window_seconds:3',
    'required:0.1_SOL,window_seconds:3');
  v_new := replace(v_new,
    '''requiredIndependentBuyers5s'', 3',
    '''requiredIndependentBuyers5s'', 2');
  v_new := replace(v_new,
    '''requiredIndependentBuyVolume3sSol'', 1',
    '''requiredIndependentBuyVolume3sSol'', 0.1');
  IF v_new = v_def OR position(' < 3 THEN' in v_new) > 0
     OR position(' < 1 THEN' in v_new) > 0
     OR position('required:3' in v_new) > 0
     OR position('required:1_SOL' in v_new) > 0 THEN
    RAISE EXCEPTION 'order_prepare threshold replacements incomplete; aborting';
  END IF;
  EXECUTE v_new;
END
$migration$;
