import asyncio
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from sniper_discovery_feed import (_remember, _gmgn_fallback_candidate, _enrich_candidates,\n    _discovery_settings_normalize, discovery_source_enabled)


def test_remember_stamps_each_source_observation_independently():
    bucket = {}
    mint = "So11111111111111111111111111111111111111112"

    _remember(bucket, mint, "dex_latest_boost", {"amount": 10})

    detail = bucket[mint]["details"]["dex_latest_boost"]
    observed_at = datetime.fromisoformat(detail["observed_at"])
    assert observed_at.tzinfo is not None
    assert observed_at.utcoffset() == timezone.utc.utcoffset(observed_at)
    assert detail["amount"] == 10


def test_remember_does_not_replace_newer_telegram_message_with_older_one():
    bucket = {}
    mint = "So11111111111111111111111111111111111111112"
    newer = "2026-12-20T12:00:00+00:00"
    older = "2026-12-20T11:59:00+00:00"

    _remember(bucket, mint, "telegram:example", {"source_message_at": newer, "excerpt": "new"})
    first = dict(bucket[mint]["details"]["telegram:example"])
    _remember(bucket, mint, "telegram:example", {"source_message_at": older, "excerpt": "old"})

    assert bucket[mint]["details"]["telegram:example"] == first


MINT = "So11111111111111111111111111111111111111112"


def _gmgn_bucket(metrics=None):
    return {MINT: {"sources": {"gmgn_signal", "telegram:gmgn"},
                   "details": {"gmgn_signal": {"metrics": metrics or {}}}}}


class DiscoveryMissingMarketTests(unittest.TestCase):
    def test_gmgn_fallback_distinguishes_missing_and_measured_zero(self):
        row = _gmgn_fallback_candidate(MINT, _gmgn_bucket()[MINT])
        for key in ("liquidity_usd", "volume_m5_usd", "volume_h1_usd", "buys_m5", "sells_m5", "change_m5_pct"):
            assert row[key] is None
        assert row["market_observed_fields"] == []
        row = _gmgn_fallback_candidate(MINT, _gmgn_bucket({"volume_5m_usd": 0, "price_change_5m_pct": -2})[MINT])
        assert row["liquidity_usd"] is None
        assert row["volume_m5_usd"] == 0 and row["change_m5_pct"] == -2
        assert set(row["market_observed_fields"]) == {"volume_m5_usd", "change_m5_pct"}


    def test_dex_429_fallback_does_not_fabricate_liquidity(self):
        async def rate_limited(*args, **kwargs):
            raise RuntimeError("429")
        with patch("sniper_discovery_feed._json", rate_limited), patch("sniper_discovery_feed.DEX_SOURCE_BACKOFF_UNTIL", 0):
            rows = asyncio.run(_enrich_candidates(None, _gmgn_bucket()))
        assert len(rows) == 1
        assert rows[0]["liquidity_usd"] is None and rows[0]["pair_address"] is None


    def test_partial_pair_missing_liquidity_vs_measured_zero(self):
        async def read_pair(*args, **kwargs):
            return [{"chainId": "solana", "baseToken": {"address": MINT},
                     "quoteToken": {"symbol": "SOL"}, "pairAddress": "pair", "dexId": "raydium",
                     "txns": {"m5": {"buys": 0}}}]
        with patch("sniper_discovery_feed._json", read_pair), patch("sniper_discovery_feed.DEX_SOURCE_BACKOFF_UNTIL", 0), patch("sniper_discovery_feed.prewarm_discovered_lp"):
            row = asyncio.run(_enrich_candidates(None, _gmgn_bucket()))[0]
        assert row["liquidity_usd"] is None and row["liquidity_observed_at"] is None
        assert row["buys_m5"] == 0 and row["sells_m5"] is None
        async def zero_pair(*args, **kwargs):
            rows = await read_pair()
            rows[0]["liquidity"] = {"usd": 0}
            return rows
        with patch("sniper_discovery_feed._json", zero_pair), patch("sniper_discovery_feed.DEX_SOURCE_BACKOFF_UNTIL", 0), patch("sniper_discovery_feed.prewarm_discovered_lp"):
            row = asyncio.run(_enrich_candidates(None, _gmgn_bucket()))[0]
        assert row["liquidity_usd"] == 0 and row["liquidity_observed_at"] is not None



def test_discovery_branch_switch_disables_all_sources_in_that_branch():
    settings = _discovery_settings_normalize({
        "boost_listing": {"enabled": False, "sources": {"dex_latest_boost": True}},
    })
    state = {"discoverySourceSettings": settings}
    assert discovery_source_enabled(state, "boost_listing") is False
    assert discovery_source_enabled(state, "boost_listing", "dex_latest_boost") is False
    assert discovery_source_enabled(state, "telegram_social", "gmgn_telegram") is True


def test_discovery_source_switches_are_independent_within_branch():
    settings = _discovery_settings_normalize({
        "boost_listing": {"enabled": True, "sources": {
            "dex_latest_boost": False, "dex_top_boost": True, "dex_latest_ads": True,
        }},
    })
    state = {"discoverySourceSettings": settings}
    assert discovery_source_enabled(state, "boost_listing", "dex_latest_boost") is False
    assert discovery_source_enabled(state, "boost_listing", "dex_top_boost") is True
    assert discovery_source_enabled(state, "boost_listing", "dex_latest_ads") is True


def test_telegram_channel_switch_is_independent_from_other_channels():
    settings = _discovery_settings_normalize({
        "telegram_social": {"enabled": True, "sources": {
            "telegram_public": True,
            "telegram_channels": {"solanatokensnew": False},
        }},
    })
    state = {"discoverySourceSettings": settings}
    assert discovery_source_enabled(state, "telegram_social", "telegram_public") is True
    assert discovery_source_enabled(state, "telegram_social", "telegram:solanatokensnew") is False
    assert discovery_source_enabled(state, "telegram_social", "telegram:pumpfunnewpools") is True
