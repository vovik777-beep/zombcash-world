import asyncio
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from sniper_discovery_feed import _queue_discovery_subscriptions, _rank_dex_discovery_watch_targets, _bounded_dex_watch_poll_delay, _DISCOVERY_SUBSCRIPTION_UNTIL, _GMGN_SUBSCRIPTION_TIMES, _OTHER_SUBSCRIPTION_TIMES, _remember, _gmgn_fallback_candidate, _enrich_candidates, _discovery_settings_normalize, discovery_source_enabled, _load_dex_sources, _load_dexscreener_active, _load_gecko_new_pools, _load_dexscreener_trending_5m, _load_geckoterminal_trending_5m, _bounded_dex_watch_worker, _parse_dexscreener_trending_html, _extract_dexscreener_trending_pair_ids, _load_telegram_rss, _load_gmgn_events, _persist_discovery_batch, _discovery_row_fingerprint, _DISCOVERY_INGEST_RECENT, _rotate_dex_watch_targets, DEX_DISCOVERY_WATCH_SHORTLIST


def test_remember_stamps_each_source_observation_independently():
    bucket = {}
    mint = "So11111111111111111111111111111111111111112"

    _remember(bucket, mint, "dex_latest_boost", {"amount": 10})

    detail = bucket[mint]["details"]["dex_latest_boost"]
    observed_at = datetime.fromisoformat(detail["observed_at"])
    assert observed_at.tzinfo is not None
    assert observed_at.utcoffset() == timezone.utc.utcoffset(observed_at)
    assert detail["amount"] == 10


def test_remember_keeps_observed_at_stable_for_identical_payload():
    bucket = {}
    mint = "So11111111111111111111111111111111111111112"

    _remember(bucket, mint, "dex_latest_boost", {"amount": 10})
    first = bucket[mint]["details"]["dex_latest_boost"]["observed_at"]
    _remember(bucket, mint, "dex_latest_boost", {"amount": 10})

    assert bucket[mint]["details"]["dex_latest_boost"]["observed_at"] == first


def test_discovery_ingest_serializes_and_dedupes_overlapping_batches():
    async def run():
        _DISCOVERY_INGEST_RECENT.clear()
        calls = []

        async def request(method, path, payload=None):
            calls.append(payload["p_rows"])
            await asyncio.sleep(0.02)
            return len(payload["p_rows"])

        row = {
            "mint": "So11111111111111111111111111111111111111112",
            "source_keys": ["gmgn_cto"],
            "source_details": {"gmgn_cto": {"event_id": "evt-1", "observed_at": "2026-12-27T12:00:00+00:00"}},
            "liquidity_usd": 12000,
            "market_observed_fields": ["liquidity_usd"],
        }
        first, second = await asyncio.gather(
            _persist_discovery_batch(request, [row]),
            _persist_discovery_batch(request, [row]),
        )
        assert sorted((first, second)) == [0, 1]
        assert len(calls) == 1

        changed = {
            **row,
            "source_keys": ["gmgn_cto", "geckoterminal_new_pools"],
            "source_details": {
                **row["source_details"],
                "geckoterminal_new_pools": {"pool": "pool-1", "observed_at": "2026-12-27T12:00:01+00:00"},
            },
        }
        assert await _persist_discovery_batch(request, [changed]) == 1
        assert len(calls) == 2

    asyncio.run(run())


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


class GeckoReserveLiquidityFallbackTests(unittest.TestCase):
    def _bucket(self, *, pool="pair-1", reserve=2400, observed_age=5, changed_age=120):
        now = datetime.now(timezone.utc)
        return {
            MINT: {
                "sources": {"geckoterminal_new_pools"},
                "details": {
                    "geckoterminal_new_pools": {
                        "pool": pool,
                        "reserve_usd": reserve,
                        # Payload-change time can be old while the same pool is
                        # freshly observed again; freshness must use last_observed_at.
                        "observed_at": (now - __import__("datetime").timedelta(seconds=changed_age)).isoformat(),
                        "last_observed_at": (now - __import__("datetime").timedelta(seconds=observed_age)).isoformat(),
                    }
                },
            }
        }

    def _pair(self, liquidity_marker=None):
        pair = {
            "chainId": "solana",
            "baseToken": {"address": MINT, "name": "Token", "symbol": "TKN"},
            "quoteToken": {"symbol": "SOL"},
            "pairAddress": "pair-1",
            "dexId": "raydium",
            "txns": {"m5": {"buys": 2, "sells": 1}},
        }
        if liquidity_marker is not None:
            pair["liquidity"] = {"usd": liquidity_marker}
        return pair

    def _enrich(self, bucket, pair):
        async def read_pair(*args, **kwargs):
            return [pair]
        with patch("sniper_discovery_feed._json", read_pair), \
             patch("sniper_discovery_feed.DEX_SOURCE_BACKOFF_UNTIL", 0), \
             patch("sniper_discovery_feed.prewarm_discovered_lp"):
            return asyncio.run(_enrich_candidates(None, bucket))[0]

    def test_uses_fresh_reserve_only_for_exact_selected_pool(self):
        bucket = self._bucket()
        row = self._enrich(bucket, self._pair())
        self.assertEqual(row["liquidity_usd"], 2400)
        self.assertEqual(
            row["liquidity_observed_at"],
            bucket[MINT]["details"]["geckoterminal_new_pools"]["last_observed_at"],
        )

    def test_rejects_reserve_from_a_different_pool(self):
        bucket = self._bucket(pool="another-pool")
        row = self._enrich(bucket, self._pair())
        self.assertIsNone(row["liquidity_usd"])
        self.assertIsNone(row["liquidity_observed_at"])

    def test_rejects_stale_last_observation_even_if_payload_change_time_is_fresh(self):
        bucket = self._bucket(observed_age=46, changed_age=1)
        row = self._enrich(bucket, self._pair())
        self.assertIsNone(row["liquidity_usd"])
        self.assertIsNone(row["liquidity_observed_at"])

    def test_dexscreener_measured_zero_is_not_overwritten_by_gecko_reserve(self):
        bucket = self._bucket()
        row = self._enrich(bucket, self._pair(liquidity_marker=0))
        self.assertEqual(row["liquidity_usd"], 0)
        self.assertIsNotNone(row["liquidity_observed_at"])

    def test_missing_gecko_reserve_is_not_treated_as_zero(self):
        bucket = self._bucket(reserve=None)
        row = self._enrich(bucket, self._pair())
        self.assertIsNone(row["liquidity_usd"])
        self.assertIsNone(row["liquidity_observed_at"])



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


def test_boost_listing_collector_skips_all_provider_calls_when_branch_is_off():
    settings = _discovery_settings_normalize({"boost_listing": {"enabled": False}})
    stats = {}

    async def unexpected_request(*args, **kwargs):
        raise AssertionError("disabled Boost/Listing source made a provider request")

    with patch("sniper_discovery_feed._json", side_effect=unexpected_request):
        asyncio.run(_load_dex_sources(None, {}, stats, {"discoverySourceSettings": settings}))

    assert stats == {
        "dex_latest_boost": "disabled",
        "dex_top_boost": "disabled",
        "dex_latest_ads": "disabled",
    }


def test_geckoterminal_collector_skips_provider_call_when_source_is_off():
    settings = _discovery_settings_normalize({
        "dex_selection": {"enabled": True, "sources": {"geckoterminal_new_pools": False}},
    })
    stats = {}
    asyncio.run(_load_gecko_new_pools(None, {}, stats, {"discoverySourceSettings": settings}))
    assert stats["geckoterminal_new_pools"] == "disabled"


def test_public_telegram_collector_skips_provider_calls_when_branch_is_off():
    settings = _discovery_settings_normalize({"telegram_social": {"enabled": False}})
    stats = {}
    asyncio.run(_load_telegram_rss(None, {}, stats, {"discoverySourceSettings": settings}))
    assert stats["telegram_public"] == "disabled"
    assert all(value == "disabled" for key, value in stats.items() if key.startswith("telegram:"))


def test_gmgn_collector_skips_database_read_when_source_is_off():
    settings = _discovery_settings_normalize({
        "telegram_social": {"enabled": True, "sources": {"gmgn_telegram": False}},
    })
    stats = {}

    async def unexpected_request(*args, **kwargs):
        raise AssertionError("disabled GMGN source queried the event table")

    asyncio.run(_load_gmgn_events(unexpected_request, {}, stats, {"discoverySourceSettings": settings}))
    assert stats["gmgn_telegram"] == "disabled"
    assert stats["gmgn_unique_mints"] == 0


def test_new_launch_sources_can_be_disabled_independently():
    settings = _discovery_settings_normalize({
        "new_launches": {"enabled": True, "sources": {
            "pumpdev": False, "pumpportal_launches": True,
        }},
    })
    state = {"discoverySourceSettings": settings}
    assert not discovery_source_enabled(state, "new_launches", "pumpdev")
    assert discovery_source_enabled(state, "new_launches", "pumpportal_launches")


def test_remember_refreshes_last_observed_without_rewriting_change_timestamp():
    bucket = {}
    mint = "11111111111111111111111111111111"
    _remember(bucket, mint, "dexscreener_active", {"url": "https://dexscreener.com/solana/test"})
    first = dict(bucket[mint]["details"]["dexscreener_active"])
    _remember(bucket, mint, "dexscreener_active", {"url": "https://dexscreener.com/solana/test"})
    second = bucket[mint]["details"]["dexscreener_active"]
    assert second["observed_at"] == first["observed_at"]
    assert second["last_observed_at"] >= first["last_observed_at"]
    assert _discovery_row_fingerprint({
        "mint": mint,
        "source_keys": ["dexscreener_active"],
        "source_details": {"dexscreener_active": first},
    }) == _discovery_row_fingerprint({
        "mint": mint,
        "source_keys": ["dexscreener_active"],
        "source_details": {"dexscreener_active": second},
    })


def test_dexscreener_active_collector_adds_latest_and_recent_solana_profiles():
    mint_recent = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
    calls = []

    async def read_profiles(session, url, **kwargs):
        calls.append(url)
        if url.endswith("/token-profiles/latest/v1"):
            return [
                {"chainId": "solana", "tokenAddress": MINT, "url": "https://dexscreener.com/solana/latest"},
                {"chainId": "ethereum", "tokenAddress": "0x" + "1" * 40},
                {"chainId": "solana", "tokenAddress": "not-a-mint"},
            ]
        assert url.endswith("/token-profiles/recent-updates/v1")
        return [
            {"chainId": "solana", "tokenAddress": mint_recent, "url": "https://dexscreener.com/solana/recent"},
        ]

    bucket, stats, state = {}, {}, {}
    with patch("sniper_discovery_feed._json", read_profiles):
        asyncio.run(_load_dexscreener_active(None, bucket, stats, state))

    assert stats["dexscreener_active"] == 2
    assert stats["dexscreener_active_latest"] == 1
    assert stats["dexscreener_active_recent_updates"] == 1
    assert set(bucket) == {MINT, mint_recent}
    assert "dexscreener_active" in bucket[MINT]["sources"]
    assert "dexscreener_profiles_flow" in bucket[MINT]["sources"]
    assert bucket[MINT]["details"]["dexscreener_active"]["url"].endswith("/latest")
    assert bucket[MINT]["details"]["dexscreener_profiles_flow"]["discovery_lane"] == "flow_only"
    assert bucket[MINT]["details"]["dexscreener_profiles_flow"]["rank"] == 1
    assert stats["dexscreener_profiles_flow"] == 2
    assert bucket[mint_recent]["details"]["dexscreener_active"]["profile_feeds"] == ["recent_updates"]

    # A second 30-second discovery sweep must not poll recent-updates again.
    calls.clear()
    with patch("sniper_discovery_feed._json", read_profiles):
        asyncio.run(_load_dexscreener_active(None, bucket, stats, state))
    assert calls == ["https://api.dexscreener.com/token-profiles/latest/v1"]
    assert stats["dexscreener_active_recent_updates"] == 0


def test_dexscreener_trending_backoff_does_not_block_profile_flow():
    async def read_profiles(session, url, **kwargs):
        return [{"chainId": "solana", "tokenAddress": MINT, "url": "https://dexscreener.com/solana/token"}]
    bucket, stats = {}, {}
    state = {"_dexscreenerRecentUpdatesNextAt": 200}
    with patch("sniper_discovery_feed.DEX_TRENDING_BACKOFF_UNTIL", 400), \
         patch("sniper_discovery_feed.DEX_SOURCE_BACKOFF_UNTIL", 0), \
         patch("sniper_discovery_feed.time.monotonic", return_value=100), \
         patch("sniper_discovery_feed._json", read_profiles):
        asyncio.run(_load_dexscreener_active(None, bucket, stats, state))
    assert "dexscreener_profiles_flow" in bucket[MINT]["sources"]
    assert stats["dexscreener_profiles_flow"] == 1


def test_dexscreener_profiles_flow_can_run_without_legacy_active_lane():
    mint = MINT
    async def read_profiles(session, url, **kwargs):
        return [{"chainId": "solana", "tokenAddress": mint, "url": "https://dexscreener.com/solana/token"}]
    settings = _discovery_settings_normalize({
        "dex_selection": {"enabled": True, "sources": {
            "dexscreener_active": False,
            "dexscreener_profiles_flow": True,
        }},
    })
    bucket, stats = {}, {}
    with patch("sniper_discovery_feed._json", read_profiles), patch(
        "sniper_discovery_feed._source_enabled",
        side_effect=lambda name, default=True: False if name == "SNIPER_SOURCE_DEXSCREENER_ACTIVE" else default,
    ):
        asyncio.run(_load_dexscreener_active(None, bucket, stats, {"discoverySourceSettings": settings}))
    assert "dexscreener_active" not in bucket[mint]["sources"]
    assert "dexscreener_profiles_flow" in bucket[mint]["sources"]
    assert bucket[mint]["details"]["dexscreener_profiles_flow"]["discovery_lane"] == "flow_only"


def test_dexscreener_active_collector_obeys_source_switch():
    settings = _discovery_settings_normalize({
        "dex_selection": {"enabled": True, "sources": {"dexscreener_active": False, "dexscreener_profiles_flow": False}},
    })
    stats = {}

    async def unexpected_request(*args, **kwargs):
        raise AssertionError("disabled DexScreener Active source made a provider request")

    with patch("sniper_discovery_feed._json", side_effect=unexpected_request):
        asyncio.run(_load_dexscreener_active(None, {}, stats, {"discoverySourceSettings": settings}))

    assert stats["dexscreener_active"] == "disabled"


def test_dex_watch_cursor_rotates_past_previously_serviced_targets():
    rows = [{"mint": f"mint-{index}"} for index in range(48)]
    state = {"_dexDiscoveryWatchCursorMint": "mint-3"}
    rotated = _rotate_dex_watch_targets(rows, state)
    assert [row["mint"] for row in rotated[:5]] == [
        "mint-4", "mint-5", "mint-6", "mint-7", "mint-8",
    ]
    assert len(rotated) == 48
    assert DEX_DISCOVERY_WATCH_SHORTLIST == 48


class BoundedDexDiscoveryAdmissionTests(unittest.TestCase):
    def setUp(self):
        _DISCOVERY_SUBSCRIPTION_UNTIL.clear()
        _GMGN_SUBSCRIPTION_TIMES.clear()
        _OTHER_SUBSCRIPTION_TIMES.clear()

    def test_dexscreener_profile_flow_is_admitted_to_bounded_tape(self):
        class Capture:
            def __init__(self):
                self.dex = {}
            def add_dex(self, mint, source):
                self.dex[mint] = (0, source)
                return True

        mint = self._mint(42)
        capture = Capture()
        queue = asyncio.Queue(maxsize=8)
        state = {"firstBuyOnlyEnabled": True, "dexLiveCaptureEnabled": True}
        row = {
            "mint": mint,
            "source_key": "dexscreener_profiles_flow",
            "observed_at": datetime.now(timezone.utc).isoformat(),
            "buys_m5": 3,
            "sells_m5": 1,
        }
        with patch("sniper_discovery_feed.time.monotonic", return_value=100.0), \
             patch("sniper_discovery_feed.time.time", return_value=1000.0):
            queued = _queue_discovery_subscriptions([row], [queue], state, 1, capture_policy=capture)
        self.assertEqual(queued, 1)
        self.assertEqual(queue.qsize(), 1)
        self.assertEqual(capture.dex[mint][1], "dexscreener_profiles_flow")

    def _mint(self, index):
        alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
        return "111111111111111111111111111111" + alphabet[index // 58] + alphabet[index % 58]

    def test_bounded_watch_rpc_uses_buy_low_priority(self):
        from supabase_priority import current_priority_name

        launch_enabled = asyncio.Event()
        launch_enabled.set()
        state = {"firstBuyOnlyEnabled": True, "dexLiveCaptureEnabled": True}
        seen_priorities = []

        async def fake_request(method, path, *, payload=None, params=None):
            seen_priorities.append(current_priority_name())
            return []

        fake_request.db_available = lambda: True
        fake_request.market_storage_available = lambda: True

        async def stop_after_one_poll(_seconds):
            raise asyncio.CancelledError

        with patch("sniper_execution.live_buy_enabled", return_value=True), \
             patch("sniper_execution.live_execution_enabled", return_value=True), \
             patch("sniper_execution.live_execution_ready", return_value=True), \
             patch("sniper_discovery_feed.asyncio.sleep", side_effect=stop_after_one_poll):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(_bounded_dex_watch_worker(
                    launch_enabled, fake_request, [asyncio.Queue()], state,
                    shard_count=1, capture_policy=object(),
                ))
        self.assertEqual(seen_priorities, ["buy_low"])

    def test_watch_targets_rank_by_freshness_then_independent_demand_and_depth(self):
        now = datetime.now(timezone.utc)
        stale_high = {
            "mint": self._mint(1), "source_key": "dexscreener_active",
            "observed_at": (now - __import__("datetime").timedelta(seconds=150)).isoformat(),
            "buys_m5": 100, "sells_m5": 1, "liquidity_usd": 100000, "volume_h1_usd": 500000,
        }
        fresh_low = {
            "mint": self._mint(2), "source_key": "geckoterminal_new_pools",
            "observed_at": (now - __import__("datetime").timedelta(seconds=2)).isoformat(),
            "buys_m5": 2, "sells_m5": 1, "liquidity_usd": 2000, "volume_h1_usd": 1000,
        }
        fresh_high = {
            "mint": self._mint(3), "source_key": "dexscreener_active",
            "observed_at": (now - __import__("datetime").timedelta(seconds=2)).isoformat(),
            "buys_m5": 30, "sells_m5": 4, "liquidity_usd": 20000, "volume_h1_usd": 90000,
        }
        ranked = _rank_dex_discovery_watch_targets([stale_high, fresh_low, fresh_high], now)
        self.assertEqual([row["mint"] for row in ranked], [fresh_high["mint"], fresh_low["mint"], stale_high["mint"]])

    def test_bounded_dex_reuses_idle_gmgn_budget_without_exceeding_global_cap(self):
        class Capture:
            def __init__(self):
                self.dex = {}
            def add_dex(self, mint, source):
                self.dex[mint] = (0, source)
                return True

        queue = asyncio.Queue(maxsize=64)
        queues = [queue]
        capture = Capture()
        state = {"firstBuyOnlyEnabled": True, "dexLiveCaptureEnabled": True}
        rows = [{"mint": self._mint(i), "source_key": "dexscreener_active"} for i in range(48)]
        with patch("sniper_discovery_feed.time.monotonic", side_effect=[100, 105, 110, 115, 120]):
            queued = 0
            for _ in range(5):
                capture.dex.clear()  # model the unchanged 45s capture window expiring between sweeps
                queued += _queue_discovery_subscriptions(
                    rows, queues, state, 1, capture_policy=capture,
                )
        self.assertEqual(queued, 20)
        self.assertEqual(queue.qsize(), 20)
        self.assertEqual(len(_OTHER_SUBSCRIPTION_TIMES), 20)
        self.assertEqual(len(_GMGN_SUBSCRIPTION_TIMES), 0)
        self.assertEqual(len(_OTHER_SUBSCRIPTION_TIMES) + len(_GMGN_SUBSCRIPTION_TIMES), 20)

    def test_bounded_dex_does_not_exceed_existing_global_provider_budget(self):
        class Capture:
            def __init__(self):
                self.dex = {}
            def add_dex(self, mint, source):
                self.dex[mint] = (0, source)
                return True

        _GMGN_SUBSCRIPTION_TIMES.extend([90.0] * 11)
        _OTHER_SUBSCRIPTION_TIMES.extend([90.0] * 19)
        queue = asyncio.Queue(maxsize=64)
        state = {"firstBuyOnlyEnabled": True, "dexLiveCaptureEnabled": True}
        rows = [{"mint": self._mint(i), "source_key": "dexscreener_active"} for i in range(4)]
        with patch("sniper_discovery_feed.time.monotonic", return_value=100.0):
            queued = _queue_discovery_subscriptions(
                rows, [queue], state, 1, capture_policy=Capture(),
            )
        self.assertEqual(queued, 0)
        self.assertEqual(queue.qsize(), 0)
        self.assertEqual(len(_GMGN_SUBSCRIPTION_TIMES) + len(_OTHER_SUBSCRIPTION_TIMES), 30)

    def test_active_tape_limit_defers_without_consuming_more_provider_quota(self):
        class Capture:
            def __init__(self):
                self.dex = {str(i): (200000, "dexscreener_active") for i in range(12)}
            def add_dex(self, mint, source):
                return False

        queue = asyncio.Queue(maxsize=64)
        state = {"firstBuyOnlyEnabled": True, "dexLiveCaptureEnabled": True}
        rows = [{"mint": self._mint(i), "source_key": "dexscreener_active"} for i in range(4)]
        with patch("sniper_discovery_feed.time.monotonic", return_value=100.0):
            queued = _queue_discovery_subscriptions(
                rows, [queue], state, 1, capture_policy=Capture(),
            )
        self.assertEqual(queued, 0)
        self.assertEqual(queue.qsize(), 0)
        self.assertEqual(state["dexDiscoveryWatchDeferredActiveLimit"], 4)
        self.assertEqual(len(_OTHER_SUBSCRIPTION_TIMES), 0)

    def test_bounded_mode_never_subscribes_gmgn_tape(self):
        class Capture:
            def __init__(self):
                self.dex = {}
            def add_dex(self, mint, source):
                self.dex[mint] = (0, source)
                return True

        queue = asyncio.Queue(maxsize=8)
        state = {"firstBuyOnlyEnabled": True, "dexLiveCaptureEnabled": True}
        rows = [{"mint": self._mint(1), "source_key": "gmgn_cto"}]
        with patch("sniper_discovery_feed.time.monotonic", return_value=100.0):
            queued = _queue_discovery_subscriptions(
                rows, [queue], state, 1, capture_policy=Capture(),
            )
            gmgn_queued = _queue_discovery_subscriptions(
                rows, [queue], state, 1, gmgn=True, capture_policy=Capture(),
            )
        self.assertEqual(queued, 0)
        self.assertEqual(gmgn_queued, 0)
        self.assertEqual(queue.qsize(), 0)
        self.assertEqual(len(_OTHER_SUBSCRIPTION_TIMES), 0)
        self.assertEqual(len(_GMGN_SUBSCRIPTION_TIMES), 0)

    def test_saturated_watch_rpc_uses_bounded_backoff(self):
        _OTHER_SUBSCRIPTION_TIMES.extend([90.0] * 20)
        with patch("sniper_discovery_feed.time.monotonic", return_value=100.0):
            self.assertEqual(_bounded_dex_watch_poll_delay(None), 15.0)
        _OTHER_SUBSCRIPTION_TIMES.clear()
        with patch("sniper_discovery_feed.time.monotonic", return_value=100.0):
            self.assertEqual(_bounded_dex_watch_poll_delay(None), 7.5)




class FiveMinuteTrendingDiscoveryTests(unittest.TestCase):
    def test_dexscreener_parser_keeps_only_solana_trending_pairs(self):
        html = '<script>window.__SERVER_DATA = {"pairs":[' + (
            '{"chainId":"solana","baseToken":{"address":"' + MINT + '"},"pairAddress":"pool-sol"},'
            '{"chainId":"ethereum","baseToken":{"address":"0x' + '1' * 40 + '"}}'
        ) + ']};</script>'
        rows = _parse_dexscreener_trending_html(html)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["pairAddress"], "pool-sol")

    def test_dexscreener_parser_accepts_embedded_javascript_object_literal(self):
        html = """<script>window.__SERVER_DATA = {
            route: { data: { dexScreenerData: { pairs: [
                { chainId: 'solana', baseToken: { address: '""" + MINT + """' }, pairAddress: 'pair-sol', },
                { chainId: 'ethereum', baseToken: { address: '0x""" + "1" * 40 + """' } },
            ] } } },
        };</script>"""
        rows = _parse_dexscreener_trending_html(html)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["pairAddress"], "pair-sol")

    def test_gecko_trending_uses_five_minute_rank_and_marks_source_attribute(self):
        stats, bucket, calls = {}, {}, []
        async def read_json(session, url, **kwargs):
            calls.append((url, kwargs))
            return {"data": [{
                "attributes": {"address": "pool-1", "name": "Token / SOL",
                               "reserve_in_usd": "900",
                               "volume_usd": {"m5": "120"},
                               "transactions": {"m5": {"buys": 8, "sells": 3}}},
                "relationships": {"base_token": {"data": {"id": "solana_" + MINT}}},
            }]}
        with patch("sniper_discovery_feed._json", read_json):
            asyncio.run(_load_geckoterminal_trending_5m(None, bucket, stats, {}))
        self.assertEqual(stats["geckoterminal_trending_5m"], 1)
        self.assertEqual(calls[0][1]["params"]["duration"], "5m")
        detail = bucket[MINT]["details"]["geckoterminal_trending_5m"]
        self.assertEqual(detail["discovery_lane"], "trending_5m")
        self.assertEqual(detail["rank"], 1)
        self.assertEqual(detail["buys_5m"], 8)

    def test_trending_sources_can_be_disabled_independently(self):
        settings = _discovery_settings_normalize({
            "dex_selection": {"enabled": True, "sources": {
                "dexscreener_trending_5m": False,
                "geckoterminal_trending_5m": True,
            }},
        })
        state = {"discoverySourceSettings": settings}
        self.assertFalse(discovery_source_enabled(state, "dex_selection", "dexscreener_trending_5m"))
        self.assertTrue(discovery_source_enabled(state, "dex_selection", "geckoterminal_trending_5m"))


    def test_dexscreener_pair_link_fallback_is_bounded_and_deduplicated(self):
        pair_a = "11111111111111111111111111111111"
        pair_b = "22222222222222222222222222222222"
        html = f'<a href="/solana/{pair_a}"></a><a href="/solana/{pair_a}"></a><a href="/solana/{pair_b}"></a>'
        self.assertEqual(_extract_dexscreener_trending_pair_ids(html), [pair_a, pair_b])

    def test_dexscreener_trending_resolves_pair_links_in_one_batch(self):
        pair = "11111111111111111111111111111111"
        calls = []
        class Response:
            status = 200
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return None
            def raise_for_status(self): return None
            async def text(self): return f'<a href="/solana/{pair}"></a>'
        class Session:
            def __init__(self):
                self.requested_urls = []
                self.requested_headers = []
            def get(self, *args, **kwargs):
                self.requested_urls.append(args[0])
                self.requested_headers.append(kwargs.get("headers") or {})
                return Response()
        async def read_json(session, url, **kwargs):
            calls.append(url)
            return {"pairs": [{
                "chainId": "solana", "pairAddress": pair,
                "baseToken": {"address": MINT},
                "dexId": "raydium",
            }]}
        bucket, stats = {}, {}
        session = Session()
        with patch("sniper_discovery_feed._json", read_json), patch("sniper_discovery_feed.time.monotonic", return_value=0):
            asyncio.run(_load_dexscreener_trending_5m(session, bucket, stats, {}))
        self.assertEqual(session.requested_urls[0], "https://dexscreener.com/solana?rankBy=trendingScoreM5&order=desc")
        self.assertIn("Chrome/131.0.0.0", session.requested_headers[0]["User-Agent"])
        self.assertEqual(session.requested_headers[0]["Referer"], "https://dexscreener.com/solana")
        self.assertEqual(stats["dexscreener_trending_5m"], 1)
        self.assertEqual(len(calls), 1)
        self.assertIn(pair, calls[0])
        self.assertEqual(bucket[MINT]["details"]["dexscreener_trending_5m"]["rank"], 1)


class TrendingBoundedTapeAdmissionTests(unittest.TestCase):
    def setUp(self):
        _DISCOVERY_SUBSCRIPTION_UNTIL.clear()
        _GMGN_SUBSCRIPTION_TIMES.clear()
        _OTHER_SUBSCRIPTION_TIMES.clear()

    def test_both_five_minute_trending_sources_enter_bounded_raw_tape(self):
        class Capture:
            def __init__(self):
                self.dex = {}
            def add_dex(self, mint, source):
                self.dex[mint] = (200000, source)
                return True

        queue = asyncio.Queue(maxsize=8)
        state = {"firstBuyOnlyEnabled": True, "dexLiveCaptureEnabled": True}
        rows = [
            {"mint": "So11111111111111111111111111111111111111112",
             "source_key": "dexscreener_trending_5m"},
            {"mint": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
             "source_key": "geckoterminal_trending_5m"},
        ]
        capture = Capture()
        with patch("sniper_discovery_feed.time.monotonic", return_value=100.0), \
             patch("sniper_discovery_feed.time.time", return_value=1000.0), \
             patch("sniper_discovery_feed.enqueue_fresh_launch_mint", return_value=True):
            queued = _queue_discovery_subscriptions(rows, [queue], state, 1, capture_policy=capture)

        self.assertEqual(queued, 2)
        self.assertEqual(queue.qsize(), 0)  # enqueue helper was isolated; both mints were admitted.
        self.assertEqual(
            {source for _, source in capture.dex.values()},
            {"dexscreener_trending_5m", "geckoterminal_trending_5m"},
        )
        self.assertEqual(len(_OTHER_SUBSCRIPTION_TIMES), 2)

    def test_trending_source_switch_still_blocks_capture(self):
        class Capture:
            def __init__(self):
                self.dex = {}
            def add_dex(self, mint, source):
                self.dex[mint] = (200000, source)
                return True

        queue = asyncio.Queue(maxsize=8)
        state = {
            "firstBuyOnlyEnabled": True,
            "dexLiveCaptureEnabled": True,
            "discoverySourceSettings": _discovery_settings_normalize({
                "dex_selection": {"enabled": True, "sources": {
                    "dexscreener_trending_5m": False,
                    "geckoterminal_trending_5m": True,
                }},
            }),
        }
        rows = [
            {"mint": "So11111111111111111111111111111111111111112",
             "source_key": "dexscreener_trending_5m"},
            {"mint": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
             "source_key": "geckoterminal_trending_5m"},
        ]
        capture = Capture()
        with patch("sniper_discovery_feed.time.monotonic", return_value=100.0), \
             patch("sniper_discovery_feed.time.time", return_value=1000.0), \
             patch("sniper_discovery_feed.enqueue_fresh_launch_mint", return_value=True):
            queued = _queue_discovery_subscriptions(rows, [queue], state, 1, capture_policy=capture)

        self.assertEqual(queued, 1)
        self.assertEqual({source for _, source in capture.dex.values()}, {"geckoterminal_trending_5m"})
