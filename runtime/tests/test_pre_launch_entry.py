import unittest
from types import SimpleNamespace

from pre_launch_shredstream import pump_curve_execution_ready

from pre_launch_entry import (
    PreLaunchCreate,
    build_source_attribution,
    build_live_candidate_attribution,
    pre_launch_claim_retry_once,
    pre_launch_verified_proofs_get,
    pre_launch_verified_proofs_put,
    parse_pre_launch_create,
    pre_launch_enabled,
    technical_execution_ready,
)


def event(kind="PumpFunCreate", mint="Mint111", signature="sig-create", slot=123,
          bonding_curve="Curve111", creator="Creator111"):
    metadata = SimpleNamespace(signature=signature, slot=slot)
    data = SimpleNamespace(metadata=metadata, mint=mint,
                           bonding_curve=bonding_curve, creator=creator)
    return SimpleNamespace(type=SimpleNamespace(value=kind), data=data)


class PreLaunchEntryTests(unittest.TestCase):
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

    def test_no_token_quality_filters(self):
        self.assertTrue(technical_execution_ready(
            mint="Mint111", bonding_curve="Curve111", route_ready=True,
            quote_fresh=True, wallet_ready=True, live_armed=True,
            order_state_clear=True,
        ))

    def test_every_technical_gate_is_required(self):
        base = dict(mint="Mint111", bonding_curve="Curve111", route_ready=True,
                    quote_fresh=True, wallet_ready=True, live_armed=True,
                    order_state_clear=True)
        for key in base:
            candidate = dict(base)
            candidate[key] = False if isinstance(candidate[key], bool) else ""
            self.assertFalse(technical_execution_ready(**candidate), key)

    def test_curve_readiness_is_technical_and_fail_closed(self):
        ready = {
            "address": "Curve111",
            "complete": False,
            "real_token_reserves": 10,
            "real_quote_reserves": 20,
        }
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

    def test_shrine_launchpad_attribution_keeps_each_protocol_separate(self):
        received_at_ms = 1_798_500_000_000
        for protocol in ("BONK", "STONKFUN", "METEORA_DBC"):
            with self.subTest(protocol=protocol):
                key = f"pre_launch:shrine:{protocol.lower()}"
                attr = build_live_candidate_attribution(
                    {
                        "event_source": "shrine", "launch_protocol": protocol,
                        "launchpad": protocol, "quote_mint": "So11111111111111111111111111111111111111112",
                    },
                    mint="Mint111", signature="sig-create", creation_slot=123,
                    received_at_ms=received_at_ms,
                )
                self.assertEqual(attr["source_keys"], [key])
                self.assertEqual(attr["source_details"][key]["launch_protocol"], protocol.lower())
                self.assertEqual(attr["source_details"][key]["launchpad"], protocol)

    def test_meteora_dbc_sub_launchpads_are_attributed_separately(self):
        received_at_ms = 1_798_500_000_000
        attr = build_live_candidate_attribution(
            {
                "event_source": "shrine", "launch_protocol": "METEORA_DBC",
                "launchpad": "MOONSHOT",
            },
            mint="Mint111", signature="sig-create", creation_slot=123,
            received_at_ms=received_at_ms,
        )
        self.assertEqual(attr["source_keys"], ["pre_launch:shrine:meteora_dbc:moonshot"])
        self.assertEqual(
            attr["source_details"]["pre_launch:shrine:meteora_dbc:moonshot"]["launchpad"],
            "MOONSHOT",
        )

    def test_pumpdata_create_source_is_attributed(self):
        received_at_ms = 1_798_500_000_000
        attr = build_live_candidate_attribution(
            {"event_source": "pumpdata"}, mint="Mint111", signature="sig-create",
            creation_slot=123, received_at_ms=received_at_ms,
        )
        self.assertEqual(attr["source_keys"], ["pre_launch:pumpdata"])
        self.assertEqual(attr["source_status"], "attributed")

    def test_verified_chain_proofs_are_reused_only_for_same_create_and_within_ttl(self):
        state = {}
        self.assertTrue(pre_launch_verified_proofs_put(
            state, mint="Mint111", signature="sig-create", creator="Creator111",
            exclude_mayhem=True, mayhem_status=False, creator_is_top20_holder=True,
            checked_at=100.0,
        ))
        proof = pre_launch_verified_proofs_get(
            state, mint="Mint111", signature="sig-create", creator="Creator111",
            exclude_mayhem=True, now_monotonic=109.9,
        )
        self.assertIsNotNone(proof)
        self.assertFalse(proof["mayhem_status"])
        self.assertTrue(proof["creator_is_top20_holder"])
        self.assertIsNone(pre_launch_verified_proofs_get(
            state, mint="Mint111", signature="different-create", creator="Creator111",
            exclude_mayhem=True, now_monotonic=105.0,
        ))
        self.assertIsNone(pre_launch_verified_proofs_get(
            state, mint="Mint111", signature="sig-create", creator="Creator111",
            exclude_mayhem=True, now_monotonic=110.1,
        ))

    def test_unverified_or_rejected_chain_proofs_are_never_cached(self):
        state = {}
        self.assertFalse(pre_launch_verified_proofs_put(
            state, mint="Mint111", signature="sig-create", creator="Creator111",
            exclude_mayhem=True, mayhem_status=None, creator_is_top20_holder=True,
            checked_at=100.0,
        ))
        self.assertFalse(pre_launch_verified_proofs_put(
            state, mint="Mint111", signature="sig-create", creator="Creator111",
            exclude_mayhem=True, mayhem_status=False, creator_is_top20_holder=False,
            checked_at=100.0,
        ))
        self.assertIsNone(pre_launch_verified_proofs_get(
            state, mint="Mint111", signature="sig-create", creator="Creator111",
            exclude_mayhem=True, now_monotonic=101.0,
        ))

    def test_preflight_retry_budget_allows_one_retry_only_while_fresh(self):
        now_ms = 1_798_500_000_000
        state = {}
        self.assertTrue(pre_launch_claim_retry_once(
            state, 123, 456, now_ms - 1000, now_ms=now_ms,
        ))
        self.assertFalse(pre_launch_claim_retry_once(
            state, 123, 456, now_ms - 1000, now_ms=now_ms + 100,
        ))
        self.assertTrue(pre_launch_claim_retry_once(
            state, 124, 456, now_ms - 1000, now_ms=now_ms,
        ))

    def test_preflight_retry_budget_rejects_stale_or_near_expiry_events(self):
        now_ms = 1_798_500_000_000
        self.assertTrue(pre_launch_claim_retry_once(
            {}, 123, 456, now_ms - 25_000, now_ms=now_ms,
        ))
        self.assertFalse(pre_launch_claim_retry_once(
            {}, 123, 456, now_ms - 27_000, now_ms=now_ms,
        ))
        self.assertFalse(pre_launch_claim_retry_once(
            {}, 123, 456, now_ms - 31_000, now_ms=now_ms,
        ))
        self.assertFalse(pre_launch_claim_retry_once(
            {}, 123, 456, now_ms + 11_000, now_ms=now_ms,
        ))
        self.assertFalse(pre_launch_claim_retry_once(
            {}, 123, 456, True, now_ms=now_ms,
        ))

    def test_live_candidate_attribution_does_not_invent_unknown_source(self):
        attr = build_live_candidate_attribution(
            {}, mint="Mint111", signature="sig-create", creation_slot=123,
            received_at_ms=None,
        )
        self.assertEqual(attr["candidate_feed"], "sniper_pre_launch_ready_targets")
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
