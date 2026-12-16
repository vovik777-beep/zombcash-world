-- These maintenance RPCs are for the trusted bot backend only.
REVOKE ALL ON FUNCTION public.sniper_live_auto_park_repeated_6024() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_auto_park_repeated_6024() TO service_role;

REVOKE ALL ON FUNCTION public.sniper_live_sell_blocked_mints() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_sell_blocked_mints() TO service_role;
