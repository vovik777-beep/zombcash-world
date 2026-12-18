-- Permit one independent buyer when the configured minimum is one.
-- Multi-buyer concentration limits remain unchanged.
DO $migration$
DECLARE definition text;
BEGIN
  SELECT pg_get_functiondef('public.sniper_live_entry_candidates()'::regprocedure) INTO definition;
  definition := replace(definition,
    'sig.top_buyer_sol<=0.60*sig.buy_sol',
    '(sig.buyers=1 OR sig.top_buyer_sol<=0.60*sig.buy_sol)');
  definition := replace(definition,
    'm.top_buyer_sol<=0.70*m.buy_sol',
    '(m.buyers=1 OR m.top_buyer_sol<=0.70*m.buy_sol)');
  definition := replace(definition,
    'stats.top_buyer_sol<=0.70*stats.buy_sol',
    '(stats.buyers=1 OR stats.top_buyer_sol<=0.70*stats.buy_sol)');
  IF position('sig.buyers=1 OR sig.top_buyer_sol' in definition)=0
     OR position('m.buyers=1 OR m.top_buyer_sol' in definition)=0
     OR position('stats.buyers=1 OR stats.top_buyer_sol' in definition)=0 THEN
    RAISE EXCEPTION 'Single-buyer concentration exception not installed in every path';
  END IF;
  EXECUTE definition;
END;
$migration$;
