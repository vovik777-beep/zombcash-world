-- Reduce the two observed hot paths and close unintended SECURITY DEFINER RPC exposure.
-- Keep lock acquisition bounded so index DDL fails fast rather than blocking trade ingestion.
SET LOCAL lock_timeout = '2s';
SET LOCAL statement_timeout = '30s';

-- Dashboard history reads confirmed wallet transactions after the reconciliation
-- baseline and currently sorts/window-aggregates the full range before LIMIT 500.
-- This partial covering index narrows by wallet and time and keeps the history
-- projection available from the index.
CREATE INDEX IF NOT EXISTS wallet_transactions_dashboard_history_cover_idx
    ON sniper.wallet_transactions (wallet_id, telegram_id, block_time DESC)
    INCLUDE (net_lamports, signature)
    WHERE accounting_status = 'confirmed'
      AND net_lamports IS NOT NULL
      AND block_time IS NOT NULL;

-- Discovery refresh joins active candidates to recent trades by mint/time and
-- groups by trader/side/amount. The existing mint+event_at index does not cover
-- trader or the aggregation payload.
CREATE INDEX IF NOT EXISTS token_trades_mint_event_trader_cover_idx
    ON sniper.token_trades (mint, event_at DESC, trader)
    INCLUDE (side, sol_amount)
    WHERE trader IS NOT NULL AND trader <> '';

-- These are trigger entry points, not public RPC endpoints. Trigger execution
-- does not require granting EXECUTE to API roles. SECURITY INVOKER is sufficient:
-- application writes run as service_role, and database maintenance as postgres.
ALTER FUNCTION public.sniper_block_orders_during_parked_burn() SECURITY INVOKER;
ALTER FUNCTION public.sniper_block_withdrawals_during_parked_burn() SECURITY INVOKER;
REVOKE ALL ON FUNCTION public.sniper_block_orders_during_parked_burn() FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.sniper_block_withdrawals_during_parked_burn() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_block_orders_during_parked_burn() TO service_role;
GRANT EXECUTE ON FUNCTION public.sniper_block_withdrawals_during_parked_burn() TO service_role;

-- pg_stat_statements showed every observed invocation came from service_role.
-- Remove inherited public access while preserving the runtime's cleanup call.
REVOKE ALL ON FUNCTION public.sniper_launch_prune(integer) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_launch_prune(integer) TO service_role;
