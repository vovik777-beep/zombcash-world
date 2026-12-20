from pathlib import Path


ROOT = Path(__file__).parents[1]


def test_burn_is_not_restricted_by_live_or_paper_mode():
    module = (ROOT / "sniper_wallet_burn.py").read_text(encoding="utf-8")
    migration = (ROOT / "supabase" / "migrations" / "20261220210000_sniper_wallet_parked_burn.sql").read_text(encoding="utf-8")
    assert "pause_live_sniper_before_burn" not in module
    assert "pause_live_sniper_before_burn" not in migration
    assert "sniper_user_settings_get" not in module


def test_burn_amount_must_equal_tracked_parked_quantity():
    module = (ROOT / "sniper_wallet_burn.py").read_text(encoding="utf-8")
    migration = (ROOT / "supabase" / "migrations" / "20261220210000_sniper_wallet_parked_burn.sql").read_text(encoding="utf-8")
    assert "amount_raw = ledger_raw" in module
    assert "chain_raw < ledger_raw" in module
    assert "p_amount_raw <> trunc(v_position.quantity * power(10::numeric, p_decimals))" in migration
    assert "parked_burn_must_equal_tracked_quantity" in migration


def test_untracked_wallet_surplus_is_never_burned():
    module = (ROOT / "sniper_wallet_burn.py").read_text(encoding="utf-8")
    assert "amount_raw = min(chain_raw, ledger_raw)" not in module
    assert "never any untracked surplus in the wallet" in module


def test_unknown_sell_preflight_never_authorizes_burn():
    module = (ROOT / "sniper_wallet_burn.py").read_text(encoding="utf-8")
    assert 'if str(exc) == "live_sell_no_safe_chunk":' in module
    assert 'raise BurnError("sell_route_check_inconclusive")' in module
    assert 'raise BurnError("safe_sell_route_available")' in module
