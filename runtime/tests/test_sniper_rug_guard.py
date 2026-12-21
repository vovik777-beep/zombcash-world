import unittest
from sniper_rug_guard import RugGuard, DUMP_BLOCK_MS, DRAIN_BLOCK_MS

MINT = "5qErNMKHiYvixh69V1aw8Dazzg6bvUN41ojcozUppump"
CREATOR = "2W8h4sKW7CXc3E3ErfQmjMJD2G8Jxzfe9ZmtXqqQgDuA"
OTHER = "Az8u8yBpY2mgch5DH4sQd1RFgTRg6eabKwtDPK5Vpump"
POOL = "4pgMRZ4Ueo6YgwP7En9QzL9HP98rk7Bn8Jn9X2pZpump"
SOL = "So11111111111111111111111111111111111111112"


class RugGuardTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000_000
        self.guard = RugGuard(clock=lambda: self.now)
        self.serial = 0

    def trade(self, *, side="buy", sol=1, price=0.01, source="shrine", wallet=OTHER, event_at=None, sig=None):
        self.serial += 1
        self.guard.observe_trade({
            "mint": MINT, "source": source, "side": side, "signature": sig or str(self.serial),
            "solAmount": sol, "tokenAmount": sol / price, "trader": wallet,
            "eventAt": self.now if event_at is None else event_at,
        })

    def launch(self, creator=CREATOR, event_type="create"):
        self.guard.observe_launch({"mint": MINT, "creator": creator, "eventType": event_type})

    def pair(self, a, b, usd=5000, pool=POOL):
        return {"chainId": "solana", "pairAddress": pool,
                "baseToken": {"address": MINT}, "quoteToken": {"address": SOL},
                "liquidity": {"base": a, "quote": b, "usd": usd}}

    def test_creator_sell_plus_material_drop(self):
        self.launch()
        self.trade()
        self.now += 1000
        self.trade(side="sell", price=0.007, wallet=CREATOR, sol=0.3)
        self.assertEqual(self.guard.reason(MINT), "creator_dump")
        self.now += DUMP_BLOCK_MS
        self.assertIsNone(self.guard.reason(MINT))

    def test_creator_sell_without_collapse_or_tiny_print_passes(self):
        self.launch()
        self.trade()
        self.now += 1000
        self.trade(side="sell", price=0.009, wallet=CREATOR)
        self.now += 1000
        self.trade(side="sell", price=0.002, wallet=CREATOR, sol=0.01)
        self.assertIsNone(self.guard.reason(MINT))

    def test_unknown_creator_still_detects_extreme_market_dump(self):
        self.trade()
        self.now += 1000
        self.trade(side="sell", price=0.004)
        self.assertEqual(self.guard.reason(MINT), "market_dump")

    def test_ordinary_sell_not_creator_and_migration_not_creator(self):
        self.launch(OTHER, "migration")
        self.trade()
        self.now += 1000
        self.trade(side="sell", price=0.007, wallet=OTHER)
        self.assertIsNone(self.guard.reason(MINT))

    def test_late_replayed_cross_provider_and_old_peak_do_not_trigger(self):
        self.launch()
        self.trade(source="shrine", sig="one")
        self.now += 1000
        self.trade(side="sell", price=0.001, source="pumpportal", wallet=CREATOR)
        self.trade(side="sell", price=0.001, source="shrine", event_at=self.now-1000, sig="one")
        self.assertIsNone(self.guard.reason(MINT))
        self.now += 20_000
        self.trade(side="sell", price=0.002, wallet=CREATOR)
        self.assertIsNone(self.guard.reason(MINT))

    def test_two_sided_same_pool_drain_not_price_change(self):
        self.guard.observe_pairs([self.pair(1000, 100)], MINT)
        self.now += 30_000
        self.guard.observe_pairs([self.pair(2000, 25, 1000)], MINT)
        self.assertIsNone(self.guard.reason(MINT))
        self.now += 30_000
        self.guard.observe_pairs([self.pair(400, 5, 80)], MINT)
        self.assertEqual(self.guard.reason(MINT), "liquidity_drain")
        self.now += DRAIN_BLOCK_MS
        self.assertIsNone(self.guard.reason(MINT))

    def test_api_missing_data_new_pool_or_price_only_not_rug(self):
        self.guard.observe_pairs([self.pair(1000, 100)], MINT)
        self.now += 1000
        self.guard.observe_pairs([], MINT)
        self.guard.observe_pairs([self.pair(None, None, 0)], MINT)
        self.guard.observe_pairs([self.pair(1000, 100, 10)], MINT)
        self.now += 1000
        self.guard.observe_pairs([self.pair(2, 1, 100, pool=OTHER)], MINT)
        self.assertIsNone(self.guard.reason(MINT))

    def test_most_liquid_pair_wins(self):
        self.guard.observe_pairs([self.pair(1000, 100), self.pair(100, 10, 600, pool=OTHER)], MINT)
        self.now += 1000
        self.guard.observe_pairs([self.pair(1000, 100), self.pair(1, 1, 5, pool=OTHER)], MINT)
        self.assertIsNone(self.guard.reason(MINT))

    def test_invalid_old_data_and_capacity(self):
        self.trade(event_at=self.now-60_000)
        self.assertEqual(self.guard.snapshot()["tracked_mints"], 0)
        guard = RugGuard(capacity=1, clock=lambda: self.now)
        guard.observe_launch({"mint": MINT, "creator": CREATOR, "eventType": "create"})
        guard.observe_launch({"mint": OTHER, "creator": CREATOR, "eventType": "create"})
        self.assertEqual(guard.snapshot()["tracked_mints"], 1)
        self.assertNotIn(MINT, guard.mints)

    def test_conflicting_creator_is_not_used(self):
        self.launch()
        self.launch(OTHER)
        self.trade()
        self.now += 1000
        self.trade(side="sell", price=0.007, wallet=CREATOR)
        self.assertIsNone(self.guard.reason(MINT))

    def test_explicit_zero_reserves_detected_but_not_stale_pair(self):
        self.guard.observe_pairs([self.pair(1000, 100)], MINT)
        self.now += 181_000
        self.guard.observe_pairs([self.pair(0, 0, 0)], MINT)
        self.assertIsNone(self.guard.reason(MINT))
        self.now += 1000
        self.guard.observe_pairs([self.pair(1000, 100)], MINT)
        self.now += 1000
        self.guard.observe_pairs([self.pair(0, 0, 0)], MINT)
        self.assertEqual(self.guard.reason(MINT), "liquidity_drain")

    def test_helius_source_alias_preserved(self):
        event = {"mint": MINT, "source": "helius_standard_ws", "side": "buy", "signature": "a",
                 "solAmount": 1, "tokenAmount": 100, "eventAt": self.now}
        self.guard.observe_trade(event, source="helius")
        self.now += 1000
        self.guard.observe_trade(dict(event, side="sell", signature="b", tokenAmount=300,
                                     eventAt=self.now), source="helius")
        self.assertEqual(self.guard.reason(MINT), "market_dump")

if __name__ == "__main__":
    unittest.main()
