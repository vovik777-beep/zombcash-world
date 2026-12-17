from pathlib import Path


def test_manual_sell_positions_rpc_includes_open_and_parked_only():
    migration = Path(__file__).parents[1] / "supabase" / "migrations" / "20261217240000_sniper_manual_sell_open_and_parked_positions.sql"
    sql = migration.read_text(encoding="utf-8")
    assert "p.status IN ('open','parked')" in sql
    assert "p.quantity > 0" in sql
    assert "'position_status',p.status" in sql
    assert "GRANT EXECUTE ON FUNCTION public.sniper_live_parked_positions(bigint) TO service_role" in sql
    assert "p.status IN ('open','parked','sell_pending')" not in sql
