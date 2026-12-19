-- Move DexScreener-origin Trending qualification out of the Pump/new-launch
-- candidate function and into the dedicated DEX entry lane.
-- Existing Buy/Sell protections are preserved: Trending remains >=1.5x,
-- while the common DEX on-chain floor remains >=1.0x plus concentration,
-- freshness, independent-buyer and mint/account safety gates.

DO $migration$
DECLARE
  v_launch text;
  v_dex text;
BEGIN
  SELECT pg_get_functiondef('public.sniper_live_entry_candidates()'::regprocedure) INTO v_launch;
  SELECT pg_get_functiondef('public.sniper_live_dex_entry_candidates()'::regprocedure) INTO v_dex;
  IF position('trending_signal AS (' in v_launch)=0 THEN
    RAISE EXCEPTION 'Unexpected launch function; aborting';
  END IF;
  v_launch := regexp_replace(v_launch,
    E',\\s*trending_signal AS \\(.*?\\),\\s*(-- Extra opt-in path:)',
    E',\n\\1','s');
  v_launch := regexp_replace(v_launch,
    E'\\s+UNION ALL\\s+SELECT t\\.\\* FROM trending_signal t\\s+WHERE NOT EXISTS \\(SELECT 1 FROM early_signal e WHERE e\\.telegram_id=t\\.telegram_id AND e\\.mint=t\\.mint\\)\\s+AND NOT EXISTS \\(SELECT 1 FROM momentum_signal m WHERE m\\.telegram_id=t\\.telegram_id AND m\\.mint=t\\.mint\\)\\s+AND NOT EXISTS \\(SELECT 1 FROM impulse_signal i WHERE i\\.telegram_id=t\\.telegram_id AND i\\.mint=t\\.mint\\)\\s*',
    E'\n','s');
  IF position('trending_signal' in v_launch)>0 THEN
    RAISE EXCEPTION 'Trending branch removal incomplete';
  END IF;
  v_launch := replace(v_launch,
    'JOIN sniper.launches l ON l.mint=fm.mint',
    'JOIN sniper.launches l ON l.mint=fm.mint AND l.source IS DISTINCT FROM ''dexscreener''');

  v_dex := replace(v_dex,
    'SELECT d.*, l.creator, l.event_at AS launch_event, l.is_mayhem',
    'SELECT d.*, CASE WHEN l.source=''dexscreener'' THEN ''trending''::text ELSE ''dex''::text END AS signal_lane, l.creator, l.event_at AS launch_event, l.is_mayhem');
  v_dex := replace(v_dex,
    'AND f.last_price BETWEEN f.initial_buy_price*1.005 AND f.initial_buy_price*1.12',
    'AND f.last_price BETWEEN f.initial_buy_price*1.005 AND f.initial_buy_price*1.12
    AND (d.signal_lane <> ''trending'' OR (
      f.buy_sol >= 1.5*f.sell_sol
      AND f.last_price BETWEEN f.initial_buy_price*1.015 AND f.initial_buy_price*1.12
    ))');
  IF position('signal_lane' in v_dex)=0
     OR position('d.signal_lane <> ''trending''' in v_dex)=0
     OR position('l.source IS DISTINCT FROM ''dexscreener''' in v_launch)=0 THEN
    RAISE EXCEPTION 'Post-transform validation failed';
  END IF;
  EXECUTE v_launch;
  EXECUTE v_dex;
END
$migration$;

COMMENT ON FUNCTION public.sniper_live_entry_candidates() IS
'Pump/new-launch candidate lane only. DexScreener-origin candidates are routed through sniper_live_dex_entry_candidates.';
COMMENT ON FUNCTION public.sniper_live_dex_entry_candidates() IS
'Dedicated DEX lane. DexScreener-origin Trending signals use the same DEX observation, on-chain flow, concentration, freshness and account safety gates, plus their preserved 1.5x Buy/Sell and +1.5% momentum thresholds.';
