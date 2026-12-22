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

    def test_first_buy_is_scoped_per_wallet_and_subscription_stays_for_other_wallets(self):
        self.assertTrue(self.policy.register_launch(self.launch()))
        self.assertTrue(self.policy.needs_subscription(MINT))
        self.assertIsNotNone(self.policy.first_buy(self.trade()))
        self.assertIsNone(self.policy.first_buy(self.trade(signature="second", solAmount=10)))
        self.assertIsNotNone(self.policy.first_buy(self.trade(trader=OTHER, signature="other-wallet")))
        self.assertTrue(self.policy.needs_subscription(MINT))
        self.assertFalse(self.policy.raw_wanted(MINT))

    def test_first_buy_without_canonical_order_is_recorded_but_unverified(self):
        self.policy.register_launch(self.launch())
        captured = self.policy.first_buy(self.trade())
        self.assertIsNotNone(captured)
        self.assertIsNot(captured["trade"].get("orderVerified"), True)
        self.assertIsNot(captured["trade"].get("coverageComplete"), True)
        self.assertIsNone(self.policy.first_buy(self.trade(signature="later", solAmount=10)))
        self.assertIsNotNone(self.policy.first_buy(self.trade(trader=OTHER, signature="other-wallet")))

    def test_canonical_earlier_event_can_replace_later_observation(self):
        launch = self.launch(
            slot=100, transactionIndex=0, eventIndex=0,
            orderVerified=True, coverageComplete=True,
        )
        self.policy.register_launch(launch)
        later = self.trade(
            signature="later", slot=101, transactionIndex=5, eventIndex=0,
            orderVerified=True, coverageComplete=True,
        )
        earlier = self.trade(
            signature="earlier", slot=101, transactionIndex=3, eventIndex=1,
            orderVerified=True, coverageComplete=True,
        )
        self.assertEqual(self.policy.first_buy(later)["trade"]["signature"], "later")
        self.assertEqual(self.policy.first_buy(earlier)["trade"]["signature"], "earlier")
        self.assertIsNone(self.policy.first_buy(self.trade(
            signature="later-again", slot=101, transactionIndex=6, eventIndex=0,
            orderVerified=True, coverageComplete=True,
        )))

    def test_complete_history_can_replace_unverified_first_observation(self):
        self.policy.register_launch(self.launch())
        self.assertIsNotNone(self.policy.first_buy(self.trade(signature="observed-later")))
        verified = self.trade(
            signature="history-earlier", slot=101, transactionIndex=2, eventIndex=0,
            orderVerified=True, coverageComplete=True, historyVerified=True,
        )
        result = self.policy.first_buy(verified)
        self.assertIsNotNone(result)
        self.assertEqual(result["trade"]["signature"], "history-earlier")

    def test_same_event_can_be_upgraded_with_coverage_metadata(self):
        self.policy.register_launch(self.launch(
            slot=100, transactionIndex=0, eventIndex=0,
            orderVerified=True, coverageComplete=False,
        ))
        first = self.trade(
            signature="same", slot=101, transactionIndex=0, eventIndex=1,
            orderVerified=True, coverageComplete=False,
        )
        self.assertIsNotNone(self.policy.first_buy(first))
        upgraded = dict(first, coverageComplete=True)
        self.assertIsNotNone(self.policy.first_buy(upgraded))

    def test_creation_and_creator_buy_not_independent_buy(self):
        self.assertTrue(self.policy.register_launch(self.launch()))
        self.assertIsNone(self.policy.first_buy(self.trade(trader=CREATOR)))
        self.assertIsNone(self.policy.first_buy(self.trade(side="sell")))
        self.assertIsNotNone(self.policy.first_buy(self.trade()))

    def test_first_claim_deduplicated_between_sources(self):
        self.policy.register_launch(self.launch())
        self.assertIsNotNone(self.policy.first_buy(self.trade()))
        self.assertTrue(self.policy.register_launch(self.launch(source="pumpdev")))
        self.assertIsNone(self.policy.first_buy(self.trade(signature="different")))
        self.assertIsNotNone(self.policy.first_buy(self.trade(trader=OTHER, signature="other-wallet")))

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
