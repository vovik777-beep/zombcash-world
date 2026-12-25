from pathlib import Path


def test_first_launch_has_global_priority_in_live_mux_v2_migration():
    migration = Path(
        "runtime/supabase/migrations/20261223120000_first_launch_global_mux_v2_priority.sql"
    ).read_text(encoding="utf-8")

    assert "sniper_live_entry_candidates_mux_v2()" in migration
    assert "p.ordinality, 1 AS route_priority" in migration
    assert "CASE WHEN sniper.first_buy_only_active() THEN 4 ELSE 1 END AS route_priority" in migration
    assert "refusing unsafe rewrite" in migration
    assert "refusing ambiguous rewrite" in migration
