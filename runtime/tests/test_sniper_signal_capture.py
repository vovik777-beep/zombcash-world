import unittest

from sniper_signal_capture import SignalCapturePolicy

MINT = "A" * 32
CREATOR = "B" * 32
BUYER = "C" * 32
OTHER = "D" * 32
NOW = 1_800_000_000_000


class SignalCaptureTests(unittest.TestCase):
    def setUp(self):
        self.now = NOW
        self.state = {"firstBuyOnlyEnabled": True, "dexLiveCaptureEnabled": False}
        self.switches = {}
        self.policy = SignalCapturePolicy(self.state, self.source_on, now_ms=lambda: self.now)

    def source_on(self, state, branch, source=None):
        return self.switches.get(branch, True) and self.switches.get((branch, source), True)

    def launch(self, **updates):
        return {"mint": MINT, "creator": CREATOR, "eventAt": NOW - 1000,
                "eventType": "create", "source": "shrine", **updates}

    def trade(self, **updates):
        return {"mint": MINT, "side": "buy", "trader": BUYER,
                "signature": "first", "eventAt": NOW, "solAmount": 0.001,
                "tokenAmount": 1000, "priceSol": 0.000001, **updates}

    def test_weak_first_buy_consumes_signal_and_stops_raw_subscription(self):
        self.assertTrue(self.policy.register_launch(self.launch()))
        self.assertTrue(self.policy.needs_subscription(MINT))
        self.assertIsNotNone(self.policy.first_buy(self.trade()))
        self.assertIsNone(self.policy.first_buy(self.trade(signature="second", solAmount=10)))
        self.assertFalse(self.policy.needs_subscription(MINT))
        self.assertFalse(self.policy.raw_wanted(MINT))

    def test_creation_and_creator_buy_not_independent_buy(self):
        self.assertTrue(self.policy.register_launch(self.launch()))
        self.assertIsNone(self.policy.first_buy(self.trade(trader=CREATOR)))
        self.assertIsNone(self.policy.first_buy(self.trade(side="sell")))
        self.assertIsNotNone(self.policy.first_buy(self.trade()))

    def test_first_claim_deduplicated_between_sources(self):
        self.policy.register_launch(self.launch())
        self.assertIsNotNone(self.policy.first_buy(self.trade()))
        self.assertFalse(self.policy.register_launch(self.launch(source="pumpdev")))
        self.assertIsNone(self.policy.first_buy(self.trade(signature="different")))

    def test_rejects_stale_trade_invalid_amount_unknown_launch(self):
        self.assertIsNone(self.policy.first_buy(self.trade()))
        self.policy.register_launch(self.launch())
        self.assertIsNone(self.policy.first_buy(self.trade(eventAt=NOW - 25001)))
        self.assertIsNone(self.policy.first_buy(self.trade(solAmount=float("nan"))))
        self.assertIsNone(self.policy.first_buy(self.trade(priceSol=0)))
        self.assertIsNotNone(self.policy.first_buy(self.trade()))

    def test_disabled_new_launches_and_dex_do_not_collect(self):
        self.switches["new_launches"] = False
        self.assertFalse(self.policy.register_launch(self.launch()))
        self.assertFalse(self.policy.add_dex(MINT))
        self.assertFalse(self.policy.raw_wanted(MINT))

    def test_only_active_dex_short_window(self):
        self.state["dexLiveCaptureEnabled"] = True
        self.assertTrue(self.policy.add_dex(MINT))
        self.assertTrue(self.policy.raw_wanted(MINT))
        self.now += 45_001
        self.assertFalse(self.policy.raw_wanted(MINT))
        self.assertTrue(self.policy.add_dex(MINT))
        self.switches["dex_selection"] = False
        self.assertFalse(self.policy.raw_wanted(MINT))

    def test_dex_capture_has_a_total_window_cap_and_restarts_after_leaving_shortlist(self):
        self.state["dexLiveCaptureEnabled"] = True
        policy = SignalCapturePolicy(
            self.state, self.source_on, now_ms=lambda: self.now, dex_max_window_ms=100_000
        )

        self.assertTrue(policy.add_dex(MINT))
        self.now += 40_000
        self.assertTrue(policy.add_dex(MINT))
        self.now += 40_000
        self.assertTrue(policy.add_dex(MINT))
        self.now += 20_001

        self.assertFalse(policy.add_dex(MINT))
        self.assertFalse(policy.raw_wanted(MINT))

        policy.sync_dex_shortlist([])
        self.assertTrue(policy.add_dex(MINT))
        self.assertTrue(policy.raw_wanted(MINT))

    def test_dex_shortlist_removes_raw_subscription_before_ttl(self):
        self.state["dexLiveCaptureEnabled"] = True
        self.assertTrue(self.policy.add_dex(MINT))
        self.assertTrue(self.policy.raw_wanted(MINT))

        self.policy.sync_dex_shortlist([])
        self.assertFalse(self.policy.raw_wanted(MINT))

    def test_positions_protected_independent_of_entry_switches(self):
        self.state["_shrineProtectedMints"] = (MINT,)
        self.switches["new_launches"] = False
        self.switches["dex_selection"] = False
        self.assertTrue(self.policy.raw_wanted(MINT))
        self.assertTrue(self.policy.needs_subscription(MINT))
        self.assertTrue(self.policy.register_launch(self.launch(eventType="migration")))
        self.assertFalse(self.policy.raw_wanted(OTHER))

    def test_legacy_mode_behaves_as_before(self):
        self.state["firstBuyOnlyEnabled"] = False
        self.assertTrue(self.policy.raw_wanted(MINT))
        self.assertTrue(self.policy.needs_subscription(MINT))
        self.assertTrue(self.policy.register_launch(self.launch()))
        self.assertIsNone(self.policy.first_buy(self.trade()))

    def test_old_and_synthetic_launches_not_candidates(self):
        self.assertFalse(self.policy.register_launch(self.launch(eventAt=NOW-60001)))
        self.assertFalse(self.policy.register_launch(self.launch(source="dexscreener")))
        self.assertFalse(self.policy.register_launch(self.launch(creator=None)))


if __name__ == "__main__":
    unittest.main()
