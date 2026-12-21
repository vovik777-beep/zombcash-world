from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_boost_listing_and_telegram_social_live_lane_require_at_least_100_usd_liquidity():
    migration = ROOT / "supabase" / "migrations" / "20261221190000_boost_listing_min_liquidity_100.sql"
    sql = migration.read_text(encoding="utf-8")

    assert "sniper_live_boost_listing_entry_candidates()" in sql
    assert "c.liquidity_usd >= 100" in sql
    assert "Telegram-only Social" in sql
    assert "Missing liquidity is rejected" in sql
    assert "order-prepare wrapper" in sql
    assert "NOTIFY pgrst" in sql
