import unittest
import asyncio

from sniper_signal_capture import SignalCapturePolicy, wake_exit_for_persisted_sells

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

    def test_first_buy_keeps_subscription_and_raw_capture_for_full_four_second_window(self):
        self.assertTrue(self.policy.register_launch(self.launch()))
        self.assertTrue(self.policy.needs_subscription(MINT))
        self.assertIsNotNone(self.policy.first_buy(self.trade()))
        self.assertIsNone(self.policy.first_buy(self.trade(signature="second", solAmount=10)))
        self.assertTrue(self.policy.needs_subscription(MINT))
        self.assertTrue(self.policy.raw_wanted(MINT))
        self.assertTrue(self.policy.first_buy_window_open(MINT))
        self.now += 3500
        self.assertTrue(self.policy.raw_wanted(MINT))
        self.now += 501
        self.assertFalse(self.policy.needs_subscription(MINT))
        self.assertFalse(self.policy.raw_wanted(MINT))
        self.assertFalse(self.policy.first_buy_window_open(MINT))

    def test_each_unique_buy_in_first_window_can_trigger_candidate_recheck_once(self):
        self.assertTrue(self.policy.register_launch(self.launch()))
        first = self.trade(signature="first")
        self.assertIsNotNone(self.policy.first_buy(first))
        second = self.trade(signature="second", solAmount=0.01)
        self.assertTrue(self.policy.claim_first_window_buy(second))
        self.assertFalse(self.policy.claim_first_window_buy(second))
        self.assertTrue(self.policy.claim_first_window_buy(self.trade(signature="third")))
        self.assertFalse(self.policy.claim_first_window_buy(self.trade(signature="creator", trader=CREATOR)))
        self.assertFalse(self.policy.claim_first_window_buy(self.trade(signature="late", eventAt=NOW + 4001)))
        self.now += 4001
        self.assertFalse(self.policy.claim_first_window_buy(self.trade(signature="fourth")))

    def test_prelaunch_create_capture_survives_existing_first_buy_claim(self):
        self.state["discoverySourceSettings"] = {
            "new_launches": {"enabled": True, "sources": {}},
            "pre_launch_entry": {"enabled": True, "sources": {}},
        }
        launch = self.launch()
        self.assertTrue(self.policy.register_launch(launch))
        self.policy.first[MINT] = {"signature": "first-buy-already-captured"}
        self.assertFalse(self.policy.register_launch(launch))
        self.assertTrue(self.policy.register_pre_launch(launch))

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

    def test_positions_protected_independent_of_entry_switches(self):
        self.state["_shrineProtectedMints"] = (MINT,)
        self.switches["new_launches"] = False
        self.switches["dex_selection"] = False
        self.assertTrue(self.policy.raw_wanted(MINT))
        self.assertTrue(self.policy.needs_subscription(MINT))
        self.assertTrue(self.policy.register_launch(self.launch(eventType="migration")))
        self.assertFalse(self.policy.raw_wanted(OTHER))

    def test_persisted_sell_wake_only_for_fresh_position_events_and_debounced(self):
        wake = asyncio.Event()
        state = {"_liveExitWakeEvent": wake, "_shrineProtectedMints": {MINT}}
        sell = self.trade(side="sell")
        for event in (self.trade(), self.trade(side="sell", mint=OTHER),
                      self.trade(side="sell", signature=None),
                      self.trade(side="sell", eventAt=NOW - 5001),
                      self.trade(side="sell", eventAt=NOW + 1)):
            self.assertFalse(wake_exit_for_persisted_sells(state, [event], now_ms=NOW, monotonic=10))
            self.assertFalse(wake.is_set())
        self.assertTrue(wake_exit_for_persisted_sells(state, [sell], now_ms=NOW, monotonic=10))
        self.assertTrue(wake.is_set())
        wake.clear()
        self.assertFalse(wake_exit_for_persisted_sells(state, [sell], now_ms=NOW, monotonic=10.5))
        self.assertFalse(wake.is_set())
        self.assertTrue(wake_exit_for_persisted_sells(state, [sell], now_ms=NOW, monotonic=11))
        self.assertEqual(state["livePersistedSellWakeSignals"], 2)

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
