from pathlib import Path


def test_live_effective_open_limit_keeps_seven_slot_cap_under_drawdown():
    root = Path(__file__).resolve().parents[2]
    migration = (
        root / "runtime/supabase/migrations/20261229010000_raise_live_effective_open_limit_to_seven.sql"
    ).read_text(encoding="utf-8")
    assert "CREATE OR REPLACE FUNCTION sniper.live_effective_open_limit" in migration
    assert "count(*)>=20" in migration
    assert "sum(net_pnl_sol) < -0.05*sum(initial_invested_sol)" in migration
    assert "THEN least(p_configured,7)" in migration
    assert "THEN least(p_configured,2)" not in migration
