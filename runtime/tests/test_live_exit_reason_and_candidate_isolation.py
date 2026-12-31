from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_stagnant_negative_flow_is_allowed_by_python_and_sql():
    lifecycle = (ROOT / "sniper_live_lifecycle.py").read_text()
    migration = (ROOT / "supabase/migrations/20261229030000_allow_stagnant_negative_flow_sell.sql").read_text()
    assert '"stagnant_negative_flow"' in lifecycle
    assert "'stagnant_negative_flow'" in migration
    assert "side = 'sell'" in migration
    assert "status = 'prepared'" in migration


def test_duplicate_mint_guard_does_not_block_other_account_candidates():
    engine = (ROOT / "sniper_live_engine.py").read_text()
    start = engine.index('if "live_max_open_positions_reached" in detail:')
    duplicate_start = engine.index('if (\n                "live_position_already_open" in detail', start)
    duplicate_end = engine.index('if "boost_listing_candidate_not_currently_authorized" in detail:', duplicate_start)
    capacity_branch = engine[start:duplicate_start]
    duplicate_branch = engine[duplicate_start:duplicate_end]
    assert 'blocked_users.add(telegram_id)' in capacity_branch
    assert 'blocked_users.add(telegram_id)' not in duplicate_branch
    assert 'live_position_already_open' in duplicate_branch
    assert 'live_buy_already_pending_or_unreconciled' in duplicate_branch


def test_preflighted_sell_accepts_only_concrete_shrine_pool_address():
    lifecycle = (ROOT / "sniper_live_lifecycle.py").read_text()
    assert 're.fullmatch(r"shrine:[1-9A-HJ-NP-Za-km-z]{32,44}", pool)' in lifecycle
    assert 'pool not in {"auto", "pump", "pump-amm", "raydium", "shrine", "jupiter"} and not shrine_pool_route' in lifecycle
