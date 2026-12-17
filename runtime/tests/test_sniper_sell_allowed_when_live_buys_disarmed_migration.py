from pathlib import Path


def test_disarming_live_buys_does_not_block_sell_orders():
    migration = Path(__file__).parents[1] / "supabase" / "migrations" / (
        "20261217230000_sniper_allow_sell_when_live_buys_disarmed.sql"
    )
    sql = migration.read_text(encoding="utf-8").lower()

    assert "p_side='buy' and (not v_settings.live_armed or v_settings.live_confirmed_at is null)" in sql
    assert "if not found or not v_settings.enabled or v_settings.mode<>'live'" in sql
    assert "or not v_settings.live_armed or v_settings.live_confirmed_at is null then" not in sql
    assert "if p_side='buy' then" in sql
    assert "else\n    perform 1 from sniper.positions" in sql
