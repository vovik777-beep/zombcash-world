from pathlib import Path


def test_first_launch_candidate_diagnostics_is_bounded_and_read_only():
    migration = Path(__file__).parents[2] / "supabase" / "migrations" / "20261230040000_sniper_first_launch_candidate_diagnostics.sql"
    sql = migration.read_text(encoding="utf-8").lower()
    assert "security definer" in sql
    assert "limit greatest(1,least(coalesce(p_limit,32),32))" in sql
    assert "revoke all on function public.sniper_first_launch_candidate_diagnostics(integer)" in sql
    assert "grant execute on function public.sniper_first_launch_candidate_diagnostics(integer) to service_role" in sql
    for condition in (
        "first_buy_only_active", "event_fresh", "received_fresh", "non_mayhem", "tape_started",
        "tape_window_complete", "tape_all_buys_priced",
        "first_window_concentration_ok", "independent_buyers_ok",
        "net_buy_flow_ok", "top_wallet_share_ok", "latest_trade_ok",
        "creator_buy_cap_ok", "wallet_ok", "no_position",
        "no_nonretryable_buy", "attempts_ok", "slot_ok",
    ):
        assert condition in sql
    assert "insert into " not in sql
    assert "update " not in sql
    assert "delete from " not in sql


def test_dex_deferred_fairness_keeps_existing_bounded_caps():
    migration = Path(__file__).parents[2] / "supabase" / "migrations" / "20261230041000_sniper_dex_watch_deferred_fairness.sql"
    sql = migration.read_text(encoding="utf-8").lower()
    assert "limit 48" in sql
    assert "returns table(mint text, source_key text)" in sql
    assert "live_effective_open_limit" in sql
    assert "buy_has_ambiguous_failure" in sql
    assert "dex_cycle_can_prepare" in sql
