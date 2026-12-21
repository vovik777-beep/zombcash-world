from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_boost_listing_live_lane_requires_at_least_100_usd_liquidity():
    migration = ROOT / "supabase" / "migrations" / "20261221190000_boost_listing_min_liquidity_100.sql"
    sql = migration.read_text(encoding="utf-8")

    assert "sniper_live_boost_listing_entry_candidates()" in sql
    assert "dex_latest_boost" in sql and "dex_top_boost" in sql
    assert "geckoterminal_new_pools" in sql
    assert "c.liquidity_usd >= 100" in sql
    assert "Telegram-only Social signals remain exempt" in sql
    assert "NULL does not satisfy it" in sql
    assert "sniper_live_boost_listing_order_prepare" in sql
    assert "NOTIFY pgrst" in sql
