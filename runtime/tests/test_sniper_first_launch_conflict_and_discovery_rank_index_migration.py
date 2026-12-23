from pathlib import Path


def test_first_launch_rpc_uses_named_conflict_constraint():
    root = Path(__file__).resolve().parents[2]
    migration = root / "supabase" / "migrations" / (
        "20261223080300_fix_first_launch_event_candidates_and_discovery_rank_index.sql"
    )
    sql = migration.read_text(encoding="utf-8")
    assert "ON CONFLICT ON CONSTRAINT first_launch_buys_pkey DO NOTHING" in sql
    assert "ON CONFLICT(mint) DO NOTHING" not in sql


def test_discovery_candidate_rank_index_matches_live_query_order():
    root = Path(__file__).resolve().parents[2]
    migration = root / "supabase" / "migrations" / (
        "20261223080300_fix_first_launch_event_candidates_and_discovery_rank_index.sql"
    )
    sql = migration.read_text(encoding="utf-8")
    assert "sniper_discovery_candidates_rank_idx" in sql
    assert "(shadow_eligible DESC, shadow_score DESC, last_seen_at DESC, mint)" in sql
