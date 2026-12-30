import asyncio
import unittest
from unittest.mock import AsyncMock

from sniper_lp_guard import (
    LPGuard, Report, RateLimited, parse_report, LOCKED, UNLOCKED, UNKNOWN, PENDING,
    QUEUE_LIMIT, is_pumpfun_mint,
)

MINT = "5qErNMKHiYvixh69V1aw8Dazzg6bvUN41ojcozUppump"
QUOTE = "So11111111111111111111111111111111111111112"
POOL = "11111111111111111111111111111111"
POOL2 = "22222222222222222222222222222222"


def market(pct=100, pool=POOL, **lp):
    return {"pubkey": pool, "marketType": "raydium",
            "lp": {"baseMint": MINT, "quoteMint": QUOTE, "lpLockedPct": pct, **lp}}


def report(*markets):
    return {"mint": MINT, "markets": list(markets)}


def route(pool=POOL):
    return {"routePlan": [{"swapInfo": {
        "ammKey": pool, "inputMint": QUOTE, "outputMint": MINT,
    }}]}


class Reports(unittest.TestCase):
    def test_pumpfun_mint_detection_is_narrow_and_case_sensitive(self):
        self.assertTrue(is_pumpfun_mint(MINT))
        self.assertFalse(is_pumpfun_mint(MINT[:-4] + "PUMP"))
        self.assertFalse(is_pumpfun_mint("So11111111111111111111111111111111111111112"))
        self.assertFalse(is_pumpfun_mint("not-a-real-address-pump"))
        self.assertFalse(is_pumpfun_mint(MINT + "extra"))
        self.assertFalse(is_pumpfun_mint(None))

    def test_all_reported_pools_must_be_locked(self):
        self.assertEqual(parse_report(report(market()), MINT), Report(LOCKED, frozenset({POOL})))
        self.assertEqual(parse_report(report(market(), market(99.99, pool=POOL2)), MINT).status, UNLOCKED)
        self.assertEqual(parse_report(report(market(0)), MINT).status, UNLOCKED)
        self.assertEqual(parse_report(report(market(100, lpUnlocked=1)), MINT).status, UNLOCKED)

    def test_missing_or_invalid_pool_data_never_passes(self):
        cases = [None, {}, report(), report(market(None)), report(market(float("nan"))),
                 report(market(True)), report(market(110)), report(market(100, lpTotalSupply=0)),
                 report(market(), {"pubkey": POOL2}), {"mint": QUOTE, "markets": [market()]}]
        for case in cases:
            with self.subTest(case=case):
                self.assertEqual(parse_report(case, MINT).status, UNKNOWN)

    def test_unknown_reports_include_actionable_reason(self):
        cases = [
            (None, "payload_invalid"),
            ({}, "mint_mismatch"),
            ({"mint": MINT}, "markets_missing"),
            ({"mint": MINT, "markets": []}, "markets_empty"),
            (report({"pubkey": POOL, "marketType": "raydium"}), "lp_data_missing"),
        ]
        for payload, reason in cases:
            with self.subTest(reason=reason):
                result = parse_report(payload, MINT)
                self.assertEqual(result.status, UNKNOWN)
                self.assertEqual(result.reason, reason)

    def test_old_pump_curve_is_not_a_migrated_pool(self):
        curve = {"pubkey": POOL2, "marketType": "pumpfun"}
        curve_only = parse_report(report(curve), MINT)
        self.assertEqual(curve_only.status, UNKNOWN)
        self.assertEqual(curve_only.reason, "curve_only_markets")
        result = parse_report(report(curve, market()), MINT)
        self.assertEqual(result, Report(LOCKED, frozenset({POOL})))
        self.assertEqual(parse_report(report(curve, market(0)), MINT).status, UNLOCKED)


class Background(unittest.IsolatedAsyncioTestCase):
    async def test_single_flight_and_final_quote_pool_binding(self):
        hold = asyncio.Event()
        async def fetch(mint):
            self.assertEqual(mint, MINT)
            await hold.wait()
            return report(market())
        fetch = AsyncMock(side_effect=fetch)
        guard = LPGuard(fetch=fetch, interval=0)
        for _ in range(20):
            self.assertEqual(guard.check(MINT), PENDING)
        await asyncio.sleep(0)
        fetch.assert_awaited_once()
        self.assertEqual(guard.route_status(MINT, route()), PENDING)
        hold.set()
        await guard.task
        self.assertEqual(guard.check(MINT), LOCKED)
        self.assertEqual(guard.route_status(MINT, route()), LOCKED)
        self.assertEqual(guard.route_status(MINT, route(POOL2)), UNKNOWN)
        self.assertEqual(guard.route_status(MINT, {"routePlan": []}), UNKNOWN)
        self.assertEqual(guard.route_status(MINT, {"routePlan": [
            route()["routePlan"][0], route(POOL2)["routePlan"][0],
        ]}), UNKNOWN)
        fetch.assert_awaited_once()

    async def test_expiry_and_provider_backoff(self):
        clock = [100.]
        guard = LPGuard(fetch=AsyncMock(side_effect=[report(market()), RateLimited()]),
                        interval=0, clock=lambda: clock[0])
        self.assertEqual(guard.check(MINT), PENDING)
        await guard.task
        self.assertEqual(guard.check(MINT), LOCKED)
        clock[0] += 46
        self.assertEqual(guard.route_status(MINT, route()), PENDING)
        await guard.task
        self.assertEqual(guard.check(MINT), UNKNOWN)
        self.assertEqual(guard.check(POOL2), UNKNOWN)
        self.assertEqual(guard.snapshot()["provider_backoff"], 1)
        clock[0] += 16
        self.assertEqual(guard.check(POOL2), UNKNOWN)
        self.assertEqual(guard.fetch.await_count, 2)

    async def test_discovery_warm_queue_priority_promotion_and_exemption(self):
        calls = []
        async def fetch(mint):
            calls.append(mint)
            return None
        guard = LPGuard(fetch=fetch, interval=0)
        self.assertFalse(guard.prewarm(MINT, "pumpfun", POOL))
        self.assertFalse(guard.prewarm(MINT, "raydium", ""))
        self.assertTrue(guard.prewarm(MINT, "raydium", POOL))
        self.assertFalse(guard.prewarm(MINT, "raydium", POOL))
        self.assertTrue(guard.prewarm(POOL2, "pumpswap", POOL))
        self.assertEqual(guard.check(POOL2), PENDING)
        self.assertEqual(guard.check(QUOTE), PENDING)
        await guard.task
        self.assertEqual(calls, [POOL2, QUOTE, MINT])
        stats = guard.snapshot()
        self.assertEqual(stats["prewarm_queued"], 2)
        self.assertEqual(stats["prewarm_promoted"], 1)
        self.assertEqual(stats["prewarm_requests"], 1)

    async def test_real_entry_displaces_speculative_when_queue_full(self):
        guard = LPGuard(fetch=AsyncMock(return_value=None), interval=0)
        self.assertTrue(guard.prewarm(MINT, "raydium", POOL))
        alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
        for i in range(QUEUE_LIMIT):
            self.assertEqual(guard.check("3" * 30 + alphabet[i // 58] + alphabet[i % 58]), PENDING)
        self.assertEqual(len(guard.queue), QUEUE_LIMIT)
        self.assertEqual(len(guard.warm_queue), 0)
        self.assertEqual(guard.snapshot()["prewarm_evicted"], 1)
        await guard.task

    async def test_entry_decisions_are_separate_from_provider_reports(self):
        guard = LPGuard(fetch=AsyncMock(return_value=None), interval=0)
        for status in (UNLOCKED, UNKNOWN, PENDING, "route_unverified", LOCKED):
            guard.record_entry_skip(status)
        for status in (UNLOCKED, UNKNOWN, PENDING, "route_unverified"):
            self.assertEqual(guard.snapshot()["entry_skipped_" + status], 1)
        self.assertEqual(guard.snapshot().get(UNLOCKED, 0), 0)
        guard.record_entry_skip("pending_second_check_bypass")
        self.assertEqual(guard.snapshot()["pending_second_check_bypass"], 1)

    async def test_queue_bounded_no_duplicate_tasks(self):
        guard = LPGuard(fetch=AsyncMock(return_value=None), interval=0)
        self.assertEqual(guard.check(MINT), PENDING)
        for i in range(QUEUE_LIMIT + 10):
            # Valid base58 mints; vary a two-character suffix.
            alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
            mint = "3" * 30 + alphabet[i // 58] + alphabet[i % 58]
            guard.check(mint)
        self.assertEqual(len(guard.queue), QUEUE_LIMIT)
        self.assertGreater(guard.snapshot()["queue_full"], 0)
        await guard.task
        self.assertEqual(guard.fetch.await_count, QUEUE_LIMIT)

if __name__ == "__main__":
    unittest.main()


class DisabledGuard(unittest.IsolatedAsyncioTestCase):
    async def test_disabled_guard_bypasses_checks_without_provider_io_or_unknown_counts(self):
        fetch = AsyncMock(return_value=report(market(0)))
        guard = LPGuard(fetch=fetch, enabled=False)
        self.assertEqual(guard.check(MINT), LOCKED)
        self.assertEqual(guard.check(MINT, enqueue=False), LOCKED)
        self.assertFalse(guard.prewarm(MINT, "raydium", POOL))
        self.assertEqual(await guard.wait_for_pending(MINT), LOCKED)
        self.assertEqual(guard.route_status(MINT, route(POOL2)), LOCKED)
        fetch.assert_not_awaited()
        snapshot = guard.snapshot()
        self.assertFalse(snapshot["enabled"])
        self.assertEqual(snapshot["cache"], 0)
        self.assertEqual(snapshot["queued"], 0)
        self.assertEqual(snapshot.get("unknown", 0), 0)
