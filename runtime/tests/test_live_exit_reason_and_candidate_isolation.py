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
    block = engine.split('if "live_max_open_positions_reached" in detail:', 1)[1]
    duplicate = block.split('if "boost_listing_candidate_not_currently_authorized" in detail:', 1)[0]
    assert 'blocked_users.add(telegram_id)' not in duplicate
    assert 'live_position_already_open' in duplicate
    assert 'live_buy_already_pending_or_unreconciled' in duplicate
