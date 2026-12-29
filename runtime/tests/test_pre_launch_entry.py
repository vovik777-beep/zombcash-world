import unittest
from datetime import datetime, timezone
from types import SimpleNamespace

from pre_launch_shredstream import pump_curve_execution_ready
from pre_launch_entry import (
    PreLaunchCreate, build_source_attribution, build_live_candidate_attribution,
    build_pre_launch_market_snapshot, parse_pre_launch_create, pre_launch_enabled,
    pre_launch_market_flow_allowed, technical_execution_ready,
)


def event(kind="PumpFunCreate", mint="Mint111", signature="sig-create", slot=123,
          bonding_curve="Curve111", creator="Creator111"):
    metadata = SimpleNamespace(signature=signature, slot=slot)
    data = SimpleNamespace(metadata=metadata, mint=mint,
                           bonding_curve=bonding_curve, creator=creator)
    return SimpleNamespace(type=SimpleNamespace(value=kind), data=data)


class PreLaunchEntryTests(unittest.TestCase):
    def setUp(self):
        self.good_flow = {
            "independent_buyers_5s": 3, "independent_buy_sol_3s": 1.0,
            "independent_buy_sol_5s": 1.5, "sell_sol_5s": 0.2,
            "top_wallet_share": 0.40,
        }

    def test_switch_is_fail_closed(self):
        self.assertFalse(pre_launch_enabled({}))
        self.assertFalse(pre_launch_enabled({"pre_launch_entry": {"enabled": 1}}))
        self.assertTrue(pre_launch_enabled({"pre_launch_entry": {"enabled": True}}))
        self.assertFalse(pre_launch_enabled({"pre_launch_entry": {"enabled": False}}))

    def test_accepts_create_and_create_v2_only(self):
        self.assertEqual(parse_pre_launch_create(event()).creation_slot, 123)
        self.assertEqual(parse_pre_launch_create(event("PumpFunCreateV2")).mint, "Mint111")
        self.assertIsNone(parse_pre_launch_create(event("PumpFunBuy")))

    def test_rejects_missing_chain_identity(self):
        self.assertIsNone(parse_pre_launch_create(event(signature="")))
        self.assertIsNone(parse_pre_launch_create(event(slot=0)))
        self.assertIsNone(parse_pre_launch_create(event(mint="")))

    def test_market_flow_requires_all_prelaunch_thresholds(self):
        self.assertTrue(pre_launch_market_flow_allowed(self.good_flow))
        mutations = [
            {"independent_buyers_5s": 2},
            {"independent_buy_sol_3s": 0.999},
            {"independent_buy_sol_5s": 1.499},
            {"sell_sol_5s": 1.5},
            {"top_wallet_share": 0.401},
            {"top_wallet_share": -0.01},
        ]
        for change in mutations:
            self.assertFalse(pre_launch_market_flow_allowed({**self.good_flow, **change}), change)

    def test_market_flow_rejects_missing_nan_and_infinite_values(self):
        for key in ("independent_buy_sol_3s", "independent_buy_sol_5s", "sell_sol_5s", "top_wallet_share"):
            for value in (None, "bad", float("nan"), float("inf")):
                self.assertFalse(pre_launch_market_flow_allowed({**self.good_flow, key: value}), (key, value))
        self.assertFalse(pre_launch_market_flow_allowed(None))
        self.assertFalse(pre_launch_market_flow_allowed({**self.good_flow, "independent_buyers_5s": "bad"}))

    def test_market_snapshot_is_complete_and_json_safe(self):
        snapshot = build_pre_launch_market_snapshot(
            self.good_flow, captured_at=datetime(2026, 12, 29, tzinfo=timezone.utc)
        )
        self.assertEqual(snapshot["independent_buyers_5s"], 3)
        self.assertEqual(snapshot["minimum_buy_sol_3s"], 1.0)
        self.assertEqual(snapshot["maximum_top_wallet_share"], 0.40)
        self.assertEqual(snapshot["captured_at"], "2026-12-29T00:00:00+00:00")

    def test_snapshot_rejects_unqualified_flow(self):
        with self.assertRaises(ValueError):
            build_pre_launch_market_snapshot({**self.good_flow, "independent_buyers_5s": 2})

    def test_technical_execution_gates_remain_independent(self):
        base = dict(mint="Mint111", bonding_curve="Curve111", route_ready=True,
                    quote_fresh=True, wallet_ready=True, live_armed=True,
                    order_state_clear=True)
        self.assertTrue(technical_execution_ready(**base))
        for key in base:
            candidate = dict(base)
            candidate[key] = False if isinstance(candidate[key], bool) else ""
            self.assertFalse(technical_execution_ready(**candidate), key)

    def test_curve_readiness_is_technical_and_fail_closed(self):
        ready = {"address": "Curve111", "complete": False,
                 "real_token_reserves": 10, "real_quote_reserves": 20}
        self.assertTrue(pump_curve_execution_ready(ready, "Curve111"))
        self.assertFalse(pump_curve_execution_ready(ready, "DifferentCurve"))
        self.assertFalse(pump_curve_execution_ready({**ready, "complete": True}, "Curve111"))
        self.assertFalse(pump_curve_execution_ready({**ready, "real_token_reserves": 0}, "Curve111"))
        self.assertFalse(pump_curve_execution_ready({**ready, "real_quote_reserves": 0}, "Curve111"))
        self.assertFalse(pump_curve_execution_ready(None, "Curve111"))

    def test_live_candidate_attribution_preserves_real_create_source(self):
        received_at_ms = 1_798_500_000_000
        attr = build_live_candidate_attribution(
            {"event_source": "pumpdev", "pre_launch_received_at_ms": received_at_ms},
            mint="Mint111", signature="sig-create", creation_slot=123,
            received_at_ms=received_at_ms,
        )
        self.assertEqual(attr["candidate_feed"], "sniper_pre_launch_ready_targets")
        self.assertEqual(attr["source_keys"], ["pre_launch:pumpdev"])
        self.assertEqual(attr["source_status"], "attributed")
        self.assertEqual(attr["source_details"]["pre_launch:pumpdev"]["event_source"], "pumpdev")
        self.assertEqual(attr["source_details"]["pre_launch:pumpdev"]["creation_slot"], 123)

    def test_live_candidate_attribution_does_not_invent_unknown_source(self):
        attr = build_live_candidate_attribution(
            {}, mint="Mint111", signature="sig-create", creation_slot=123, received_at_ms=None,
        )
        self.assertEqual(attr["source_keys"], [])
        self.assertEqual(attr["source_status"], "unattributed")
        self.assertEqual(attr["event_source"], "unknown")

    def test_attribution_carries_creation_identity_and_unknown_block0_cost(self):
        create = parse_pre_launch_create(event())
        attr = build_source_attribution(create, event_source="shredstream")
        self.assertEqual(attr["strategy"], "pre_launch_entry")
        self.assertEqual(attr["creation_slot"], 123)
        self.assertEqual(attr["creation_signature"], "sig-create")
        self.assertEqual(attr["event_type"], "CREATE")
        self.assertEqual(attr["event_source"], "shredstream")
        self.assertIsNone(attr["block0_applicable"])
        self.assertIsNone(attr["block0_fee_sol"])
        self.assertEqual(attr["block0_fee_status"], "awaiting_confirmed_transaction")


if __name__ == "__main__":
    unittest.main()
